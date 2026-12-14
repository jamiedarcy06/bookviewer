package feeds

// CLV-only gate (2026-12-06, user's call: "schedule turning bookviewer off for
// a number of hours; it should do nothing but get CLV for lines we care
// about"). While a sleep is on, the supervisor runs the backend with
// -clv-only, which installs a gate holding only the games of open bets (the
// bet log's market-linked bets and open mock bets). Every collector builds its
// fixtures through fixture(), so a game outside the gate is never listed:
// nothing fetches, streams, prices or stores it, and the engine holds only
// the handful of markets whose closing lines are being tracked.

import (
	"bookviewer/internal/domain"
	"sync/atomic"
	"time"
)

var gate atomic.Pointer[[]domain.Fixture]

// SetGate restricts collection to fs (an empty, non-nil slice admits
// nothing); nil lifts the gate.
func SetGate(fs []domain.Fixture) {
	if fs == nil {
		gate.Store(nil)
		return
	}
	cp := append([]domain.Fixture{}, fs...)
	gate.Store(&cp)
}

// Gated reports whether a gate is on, and how many games it admits.
func Gated() (bool, int) {
	p := gate.Load()
	if p == nil {
		return false, 0
	}
	return true, len(*p)
}

// admitted is the engine's fixture identity (sport, canonical teams in either
// order, start within 3h; NCAAF placeholders 30h) against the gate.
func admitted(sport, a, b string, start time.Time) bool {
	p := gate.Load()
	if p == nil {
		return true
	}
	tol := 3 * time.Hour
	if sport == "ncaaf" {
		tol = 30 * time.Hour
	}
	for _, f := range *p {
		if f.Sport != sport || f.Start.Sub(start).Abs() > tol {
			continue
		}
		if (f.TeamA == a && f.TeamB == b) || (f.TeamA == b && f.TeamB == a) {
			return true
		}
	}
	return false
}
