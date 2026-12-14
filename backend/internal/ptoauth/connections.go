package ptoauth

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"
)

type ConnectionProgress struct {
	Phase        string  `json:"phase"`
	Target       int     `json:"target"`
	Attempted    int     `json:"attempted"`
	Acknowledged int     `json:"acknowledged"`
	Stable       int     `json:"stable"`
	Seconds      float64 `json:"seconds"`
}
type ConnectionResult struct {
	Requested        int                  `json:"requested_connections"`
	Attempted        int                  `json:"attempted_connections"`
	PeakAcknowledged int                  `json:"peak_acknowledged_connections"`
	PeakStable       int                  `json:"peak_stable_connections"`
	FailedSocket     int                  `json:"failed_socket,omitempty"`
	AllCompleted     bool                 `json:"all_completed"`
	SameIdentity     bool                 `json:"same_identity_ticket_profile_ip"`
	InitialActivity  int                  `json:"initial_own_socket_opens_15m"`
	FinalActivity    int                  `json:"final_own_socket_opens_15m"`
	DurationSeconds  float64              `json:"duration_seconds"`
	Milestones       []ConnectionProgress `json:"milestones"`
	Sockets          []ScopeSocket        `json:"sockets"`
}

func (n *NativeState) recentSocketCount() int {
	n.guard.Lock()
	defer n.guard.Unlock()
	count := 0
	for _, ts := range n.SocketOpens {
		if ts > time.Now().Add(-15*time.Minute).UnixMilli() {
			count++
		}
	}
	return count
}

// ConnectionCountProbe measures connection count with one distinct lightweight
// category on each socket. It never rotates identity, suppresses actual activity
// counters, retries a rejection, or starts more than the explicitly requested 46.
func (s *Signer) ConnectionCountProbe(ctx context.Context, state *NativeState, ticket string, catalog RampPlan, maximum int, progress func(ConnectionProgress)) (ConnectionResult, error) {
	if e := catalog.validate(); e != nil {
		return ConnectionResult{}, e
	}
	if maximum < 1 || maximum > 46 || len(catalog.Categories) < maximum {
		return ConnectionResult{}, errors.New("connection probe requires 1-46 connections and enough distinct categories")
	}
	return s.connectionCount(ctx, state, ticket, catalog, maximum, progress, s.StreamRamp, time.Second, 30*time.Second)
}

func (s *Signer) connectionCount(parent context.Context, state *NativeState, ticket string, catalog RampPlan, maximum int, progress func(ConnectionProgress), run scopeRunner, spacing, settle time.Duration) (ConnectionResult, error) {
	ctx, cancel := context.WithTimeout(parent, 300*time.Second)
	defer cancel()
	started := time.Now()
	result := ConnectionResult{Requested: maximum, SameIdentity: true, InitialActivity: state.recentSocketCount()}
	var once sync.Once
	release := make(chan struct{})
	releaseAll := func() { once.Do(func() { close(release) }) }
	defer releaseAll()
	type event struct {
		id int
		p  RampProgress
	}
	type finished struct {
		id  int
		r   StreamResult
		err error
	}
	events := make(chan event, maximum*4)
	done := make(chan finished, maximum)
	alive, acked, stable := map[int]bool{}, map[int]bool{}, map[int]bool{}
	outputs := map[int]ScopeSocket{}
	cohorts := []int{}
	for _, n := range []int{3, 6, 10, 15, 20, 30, 46} {
		if n <= maximum {
			cohorts = append(cohorts, n)
		}
	}
	if len(cohorts) == 0 || cohorts[len(cohorts)-1] != maximum {
		cohorts = append(cohorts, maximum)
	}
	stage, target, active, attempted := 0, cohorts[0], 0, 0
	joining := false
	nextOpen := time.Time{}
	settleUntil := time.Time{}
	released := false
	counts := func() (int, int) {
		a, b := 0, 0
		for id, on := range alive {
			if on && acked[id] {
				a++
			}
			if on && stable[id] {
				b++
			}
		}
		if a > result.PeakAcknowledged {
			result.PeakAcknowledged = a
		}
		if b > result.PeakStable {
			result.PeakStable = b
		}
		return a, b
	}
	launch := func() {
		attempted++
		id := attempted
		active++
		alive[id] = true
		joining = true
		nextOpen = time.Now().Add(spacing)
		p := catalog
		p.Categories = []string{catalog.Categories[id-1]}
		p.Stages = []int{1}
		p.StageSeconds = 15
		p.SendIntervalMS = 300
		p.SkipStatus = true
		p.HoldAfterComplete = true
		p.Release = release
		deadline, _ := ctx.Deadline()
		p.MaximumSeconds = int(time.Until(deadline).Seconds())
		p.OnProgress = func(r RampProgress) {
			select {
			case events <- event{id, r}:
			case <-ctx.Done():
			}
		}
		go func() { r, e := run(ctx, state, ticket, p); done <- finished{id, r, e} }()
	}
	publish := func(phase string) {
		a, b := counts()
		p := ConnectionProgress{Phase: phase, Target: target, Attempted: attempted, Acknowledged: a, Stable: b, Seconds: time.Since(started).Seconds()}
		result.Milestones = append(result.Milestones, p)
		if progress != nil {
			progress(p)
		}
	}
	ticker := time.NewTicker(50 * time.Millisecond)
	defer ticker.Stop()
	var firstError error
loop:
	for active > 0 || attempted == 0 {
		select {
		case now := <-ticker.C:
			if firstError != nil || released {
				continue
			}
			a, b := counts()
			_ = a
			if !settleUntil.IsZero() {
				if !now.Before(settleUntil) {
					publish("final_hold_completed")
					released = true
					releaseAll()
				}
				continue
			}
			if b == target {
				publish("cohort_stable")
				stage++
				if stage == len(cohorts) {
					settleUntil = now.Add(settle)
					publish("final_hold_started")
				} else {
					target = cohorts[stage]
				}
				continue
			}
			if attempted < target && !joining && !now.Before(nextOpen) {
				launch()
			}
		case ev := <-events:
			if !alive[ev.id] {
				continue
			}
			if ev.p.Phase == "observing" || ev.p.Phase == "stage_completed" {
				acked[ev.id] = true
				if ev.id == attempted {
					joining = false
				}
			}
			if ev.p.Phase == "stage_completed" && ev.p.Ready == 1 {
				stable[ev.id] = true
			}
			counts()
		case out := <-done:
			active--
			alive[out.id] = false
			item := ScopeSocket{Socket: out.id, Result: out.r}
			if out.err != nil {
				item.Error = safeServerText(out.err.Error())
			}
			outputs[out.id] = item
			if !released && firstError == nil {
				result.FailedSocket = out.id
				if out.err != nil {
					firstError = fmt.Errorf("socket %d: %w", out.id, out.err)
				} else {
					firstError = fmt.Errorf("socket %d ended before the test completed", out.id)
				}
				publish("stopped")
				cancel()
				releaseAll()
			}
		case <-ctx.Done():
			if firstError == nil {
				firstError = ctx.Err()
			}
			releaseAll()
			for active > 0 {
				out := <-done
				active--
				alive[out.id] = false
				item := ScopeSocket{Socket: out.id, Result: out.r}
				if out.err != nil {
					item.Error = safeServerText(out.err.Error())
				}
				outputs[out.id] = item
			}
			break loop
		}
	}
	result.Attempted = attempted
	result.AllCompleted = firstError == nil && released && result.PeakStable == maximum
	result.DurationSeconds = time.Since(started).Seconds()
	result.FinalActivity = state.recentSocketCount()
	for id := 1; id <= attempted; id++ {
		result.Sockets = append(result.Sockets, outputs[id])
	}
	return result, firstError
}
