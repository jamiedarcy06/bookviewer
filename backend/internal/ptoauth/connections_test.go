package ptoauth

import (
	"context"
	"errors"
	"sync"
	"testing"
	"time"
)

func TestConnectionCountHoldsAllSameIdentitySocketsUntilFinalObservation(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	p := scopeCatalogue()
	var guard sync.Mutex
	active, peak := 0, 0
	seen := map[string]bool{}
	r, e := s.connectionCount(context.Background(), &state, "same-ticket", p, 4, nil, func(ctx context.Context, got *NativeState, ticket string, plan RampPlan) (StreamResult, error) {
		if got != &state || ticket != "same-ticket" || len(plan.Categories) != 1 || !plan.SkipStatus || !plan.HoldAfterComplete {
			return StreamResult{}, errors.New("invalid socket plan or changed identity")
		}
		guard.Lock()
		active++
		if active > peak {
			peak = active
		}
		if seen[plan.Categories[0]] {
			guard.Unlock()
			return StreamResult{}, errors.New("duplicate test category")
		}
		seen[plan.Categories[0]] = true
		guard.Unlock()
		defer func() { guard.Lock(); active--; guard.Unlock() }()
		plan.OnProgress(RampProgress{Phase: "observing", Sent: 1})
		plan.OnProgress(RampProgress{Phase: "stage_completed", Sent: 1, Ready: 1, Target: 1})
		select {
		case <-plan.Release:
		case <-ctx.Done():
			return StreamResult{}, ctx.Err()
		}
		return StreamResult{Acknowledged: true, Ramp: &RampResult{Completed: true, Ready: 1}}, nil
	}, time.Millisecond, time.Millisecond)
	if e != nil || !r.AllCompleted || r.PeakStable != 4 || r.PeakAcknowledged != 4 || r.Attempted != 4 || peak != 4 || len(seen) != 4 {
		t.Fatal(r, e, peak)
	}
}

func TestConnectionCountStopsAfterFirstRejectedSocket(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	p := scopeCatalogue()
	r, e := s.connectionCount(context.Background(), &state, "same-ticket", p, 4, nil, func(ctx context.Context, _ *NativeState, _ string, plan RampPlan) (StreamResult, error) {
		if plan.Categories[0] == "CATEGORY_1" {
			return StreamResult{ServerError: "fixture connection limit"}, errors.New("fixture connection limit")
		}
		plan.OnProgress(RampProgress{Phase: "observing", Sent: 1})
		plan.OnProgress(RampProgress{Phase: "stage_completed", Sent: 1, Ready: 1, Target: 1})
		select {
		case <-plan.Release:
		case <-ctx.Done():
		}
		return StreamResult{Acknowledged: true, Ramp: &RampResult{Completed: true}}, nil
	}, time.Millisecond, time.Millisecond)
	if e == nil || r.AllCompleted || r.Attempted != 2 || r.FailedSocket != 2 {
		t.Fatal("continued after rejection", r, e)
	}
}

func TestConnectionCountCancelledBeforeOpeningStopsLocally(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	r, e := s.connectionCount(ctx, &state, "same-ticket", scopeCatalogue(), 3, nil, func(context.Context, *NativeState, string, RampPlan) (StreamResult, error) {
		t.Fatal("opened a socket after cancellation")
		return StreamResult{}, nil
	}, time.Second, time.Second)
	if e == nil || r.Attempted != 0 {
		t.Fatal(r, e)
	}
}
