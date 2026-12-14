package ptoauth

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"testing"
	"time"
)

func scopeCatalogue() RampPlan {
	p := fixturePlan()
	p.Categories = nil
	for n := 0; n < 115; n++ {
		p.Categories = append(p.Categories, fmt.Sprintf("CATEGORY_%d", n))
	}
	p.Stages = []int{40, 80, 115}
	return p
}

func TestScopeHoldsThreeSocketsWithIdenticalIdentityAndDisjointCategories(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	seen := map[string]bool{}
	var guard sync.Mutex
	active, peak := 0, 0
	r, err := s.scope(context.Background(), &state, "same-ticket", scopeCatalogue(), nil, func(ctx context.Context, got *NativeState, ticket string, p RampPlan) (StreamResult, error) {
		if got != &state || ticket != "same-ticket" || !p.SkipStatus || !p.HoldAfterComplete {
			return StreamResult{}, errors.New("changed identity or failed to hold socket")
		}
		guard.Lock()
		active++
		if active > peak {
			peak = active
		}
		for _, cat := range p.Categories {
			if seen[cat] {
				guard.Unlock()
				return StreamResult{}, errors.New("duplicated category")
			}
			seen[cat] = true
		}
		guard.Unlock()
		defer func() { guard.Lock(); active--; guard.Unlock() }()
		for _, n := range p.Stages {
			p.OnProgress(RampProgress{Phase: "stage_completed", Sent: n, Ready: n, Target: n})
		}
		select {
		case <-p.Release:
		case <-ctx.Done():
			return StreamResult{}, ctx.Err()
		}
		return StreamResult{Acknowledged: true, Ramp: &RampResult{Completed: true, Sent: len(p.Categories), Ready: len(p.Categories)}}, nil
	})
	if err != nil || !r.AllCompleted || r.PeakConcurrentReady != 115 || r.SocketsAttempted != 3 || peak != 3 || len(seen) != 115 {
		t.Fatal(r, err, peak, len(seen))
	}
}

func TestScopeStopsAllSocketsAtSharedLimitWithoutLaunchingThird(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	r, err := s.scope(context.Background(), &state, "same-ticket", scopeCatalogue(), nil, func(ctx context.Context, _ *NativeState, _ string, p RampPlan) (StreamResult, error) {
		if p.Categories[0] == "CATEGORY_0" {
			p.OnProgress(RampProgress{Phase: "stage_completed", Sent: 40, Ready: 40, Target: 40})
			select {
			case <-p.Release:
			case <-ctx.Done():
			}
			return StreamResult{Acknowledged: true, Ramp: &RampResult{Completed: true, Ready: 40}}, nil
		}
		return StreamResult{Acknowledged: true, ServerError: "fixture shared limit"}, errors.New("fixture shared limit")
	})
	if err == nil || r.AllCompleted || r.SocketsAttempted != 2 || r.PeakConcurrentReady != 40 {
		t.Fatal(r, err)
	}
}

func TestSharedNativeStateSerializesConcurrentProofIdentities(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	type proofResult struct {
		token string
		err   error
	}
	results := make(chan proofResult, 6)
	for n := 0; n < 6; n++ {
		go func() {
			state.recordSocketOpen()
			token, e := s.NativeProof(ctx, "GET", socketURL, "", &state)
			results <- proofResult{token, e}
		}()
	}
	stamps := map[int64]bool{}
	ids := map[string]bool{}
	for n := 0; n < 6; n++ {
		r := <-results
		if r.err != nil {
			t.Fatal(r.err)
		}
		_, c, _, _ := decodeNativeProof(t, r.token)
		if stamps[c.IssuedMS] || ids[c.ID] {
			t.Fatal("reused a concurrent proof identity")
		}
		stamps[c.IssuedMS] = true
		ids[c.ID] = true
	}
	if len(state.SocketOpens) != 6 {
		t.Fatal("lost actual socket activity")
	}
}
