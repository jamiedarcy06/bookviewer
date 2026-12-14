package fair

import (
	"bookviewer/internal/domain"
	"testing"
)

func TestRateParts(t *testing.T) {
	m := domain.Market{Key: "nba_total_points", Quotes: map[string]domain.Quote{
		"pinnacle": {Legs: [3]domain.Leg{{Odds: 1.95}, {Odds: 1.95}}},
	}}
	f := domain.Fair{Sources: []domain.Source{
		{Venue: "pinnacle", Mid: [3]float64{.5, .5}, Weight: [3]float64{40, 40}},
		{Venue: "kalshi", Mid: [3]float64{.52, .48}, Bid: [3]float64{.51, .47}, Ask: [3]float64{.53, .49}, Weight: [3]float64{50, 50}},
		{Venue: "novig", Reason: "stale source"},
	}}
	// Bet side 0 at net 2.10 (implied 47.6%): both voters call it +EV and
	// Kalshi's 51c bid crosses it (as does Pinnacle's other side, 48.7%).
	d := 2000.0
	c := Rate(m, f, 0, 2.10, &d)
	if c.Sources != 2 || c.Beats != 2 || c.Agree != 1 || !c.Sharp || len(c.Cross) != 2 || c.Liquid != 25 {
		t.Fatalf("parts: %+v", c)
	}
	if c.Score != 35+15+15+5+25 {
		t.Fatalf("score %v", c.Score)
	}
	// At net 1.99 (50.3%) Pinnacle's 50% no longer agrees, only Kalshi's
	// bid still crosses, and an unknown depth scores the neutral 10.
	c = Rate(m, f, 0, 1.99, nil)
	if c.Beats != 1 || len(c.Cross) != 1 || c.Cross[0] != "kalshi" || c.Liquid != confNoDepth {
		t.Fatalf("parts: %+v", c)
	}
	if want := 64.4; c.Score != want { // 35 x 50/90 + 15 + 15 + 5 + 10
		t.Fatalf("score %v want %v", c.Score, want)
	}
}
