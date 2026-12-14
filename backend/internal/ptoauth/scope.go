package ptoauth

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"
)

type ScopeProgress struct {
	Socket int `json:"socket"`
	RampProgress
	ConcurrentReady int `json:"concurrent_ready"`
}
type ScopeSocket struct {
	Socket int          `json:"socket"`
	Result StreamResult `json:"result"`
	Error  string       `json:"error,omitempty"`
}
type ScopeResult struct {
	SharedKey           bool            `json:"same_signing_key"`
	SharedTicket        bool            `json:"same_session_ticket"`
	AccountBearerUsed   bool            `json:"account_bearer_used"`
	SocketsAttempted    int             `json:"sockets_attempted"`
	PeakConcurrentReady int             `json:"peak_concurrent_ready"`
	AllCompleted        bool            `json:"all_completed"`
	DurationSeconds     float64         `json:"duration_seconds"`
	Milestones          []ScopeProgress `json:"milestones"`
	Sockets             []ScopeSocket   `json:"sockets"`
}

// ScopeProbe holds earlier sockets open while later ones cross the observed
// single-socket boundary. Every socket uses the exact same identity/ticket/IP;
// it does not create accounts/keys, change profile, retry rejected connections,
// or add more than three sockets / 115 unique categories for one game.
func (s *Signer) ScopeProbe(parent context.Context, state *NativeState, ticket string, catalog RampPlan, progress func(ScopeProgress)) (ScopeResult, error) {
	if e := catalog.validate(); e != nil {
		return ScopeResult{}, e
	}
	if len(catalog.Categories) != 115 {
		return ScopeResult{}, errors.New("scope probe requires the captured 115-category catalogue")
	}
	return s.scope(parent, state, ticket, catalog, progress, s.StreamRamp)
}

type scopeRunner func(context.Context, *NativeState, string, RampPlan) (StreamResult, error)

func (s *Signer) scope(parent context.Context, state *NativeState, ticket string, catalog RampPlan, progress func(ScopeProgress), run scopeRunner) (ScopeResult, error) {
	ctx, cancel := context.WithTimeout(parent, 300*time.Second)
	defer cancel()
	started := time.Now()
	result := ScopeResult{SharedKey: true, SharedTicket: true}
	var releaseOnce sync.Once
	release := make(chan struct{})
	releaseAll := func() { releaseOnce.Do(func() { close(release) }) }
	defer releaseAll()
	type event struct {
		socket int
		p      RampProgress
	}
	type finished struct {
		socket int
		r      StreamResult
		err    error
	}
	events := make(chan event, 64)
	done := make(chan finished, 3)
	latest := map[int]int{}
	alive := map[int]bool{}
	outputs := map[int]ScopeSocket{}
	active := 0
	launched := 0
	launch := func(index int) {
		p := catalog
		p.SkipStatus = true
		p.HoldAfterComplete = true
		p.Release = release
		p.StageSeconds = 20
		p.SendIntervalMS = 300
		deadline, _ := ctx.Deadline()
		p.MaximumSeconds = int(time.Until(deadline).Seconds())
		switch index {
		case 1:
			p.Categories = catalog.Categories[:40]
			p.Stages = []int{40}
		case 2:
			p.Categories = catalog.Categories[40:80]
			p.Stages = []int{1, 8, 20, 40}
		case 3:
			p.Categories = catalog.Categories[80:115]
			p.Stages = []int{1, 20, 35}
		}
		p.OnProgress = func(r RampProgress) {
			select {
			case events <- event{index, r}:
			case <-ctx.Done():
			}
		}
		launched++
		active++
		alive[index] = true
		go func() { r, e := run(ctx, state, ticket, p); done <- finished{index, r, e} }()
	}
	launch(1)
	var firstError error
	for active > 0 {
		select {
		case ev := <-events:
			latest[ev.socket] = ev.p.Ready
			sum := 0
			for socket, ready := range latest {
				if alive[socket] {
					sum += ready
				}
			}
			if sum > result.PeakConcurrentReady {
				result.PeakConcurrentReady = sum
			}
			p := ScopeProgress{Socket: ev.socket, RampProgress: ev.p, ConcurrentReady: sum}
			if progress != nil {
				progress(p)
			}
			if ev.p.Phase == "stage_completed" {
				result.Milestones = append(result.Milestones, p)
				if firstError == nil {
					if ev.socket == 1 && ev.p.Target == 40 && launched == 1 {
						launch(2)
					}
					if ev.socket == 2 && ev.p.Target == 40 && launched == 2 {
						launch(3)
					}
					if ev.socket == 3 && ev.p.Target == 35 {
						releaseAll()
					}
				}
			}
		case out := <-done:
			active--
			alive[out.socket] = false
			item := ScopeSocket{Socket: out.socket, Result: out.r}
			if out.err != nil {
				item.Error = safeServerText(out.err.Error())
				if firstError == nil {
					firstError = fmt.Errorf("socket %d: %w", out.socket, out.err)
					cancel()
					releaseAll()
				}
			}
			outputs[out.socket] = item
		case <-ctx.Done():
			if firstError == nil {
				firstError = ctx.Err()
			}
			releaseAll()
			// Drain goroutines rather than spinning on the cancelled context.
			for active > 0 {
				out := <-done
				active--
				alive[out.socket] = false
				item := ScopeSocket{Socket: out.socket, Result: out.r}
				if out.err != nil {
					item.Error = safeServerText(out.err.Error())
				}
				outputs[out.socket] = item
			}
		}
	}
	result.SocketsAttempted = launched
	result.AllCompleted = firstError == nil && launched == 3
	result.DurationSeconds = time.Since(started).Seconds()
	for index := 1; index <= launched; index++ {
		result.Sockets = append(result.Sockets, outputs[index])
		if outputs[index].Result.Ramp == nil || !outputs[index].Result.Ramp.Completed {
			result.AllCompleted = false
		}
	}
	return result, firstError
}
