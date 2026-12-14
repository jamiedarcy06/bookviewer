package fair

import (
	"bookviewer/internal/domain"
	"math"
	"testing"
	"time"
)

func TestGenuineThreeWayDevigAndEV(t *testing.T) {
	now := time.Now()
	q := domain.Quote{Fixture: "f", Market: "epl_result", Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Label: "Arsenal", Odds: 2}, {Label: "Chelsea", Odds: 4}, {Label: "Draw", Odds: 3}}}
	m := domain.Market{ID: "m", Key: "epl_result", Fixture: domain.Fixture{ID: "f", Sport: "epl", Start: now.Add(48 * time.Hour)}, Quotes: map[string]domain.Quote{"pinnacle": q}}
	f := Blend(m, "", now, Default())
	if !f.Confident || f.Reason != "" || math.Abs(f.Prob[0]+f.Prob[1]+f.Prob[2]-1) > 1e-12 || f.Prob[2] <= 0 {
		t.Fatal(f)
	}
	want := Power(.5, .25, 1.0/3)
	if f.Prob != want {
		t.Fatalf("not a joint three-way devig: %v != %v", f.Prob, want)
	}
	bet := q
	bet.Legs[2].Odds = 3.5
	m.Quotes["sportsbet"] = bet
	rows := Evaluate(m, now, Default(), 0)
	found := false
	for _, r := range rows {
		if r.Side == 2 {
			found = true
			if r.Outcome != "Draw" || math.Abs(r.EV-(3.5*want[2]-1)) > 1e-12 {
				t.Fatal(r)
			}
		}
	}
	if !found {
		t.Fatal("draw EV missing", rows)
	}
	// Pulling the draw must not turn home/away into a two-way source.
	q.Legs[2].Odds = 0
	m.Quotes["pinnacle"] = q
	if f = Blend(m, "", now, Default()); f.Confident {
		t.Fatal("missing draw treated as a two-way", f)
	}
}
func TestThreeWayExchangeBidIsNotOtherTeamAsk(t *testing.T) {
	now := time.Now()
	q := domain.Quote{Fixture: "f", Market: "epl_result", Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Label: "A", Odds: 2, Bid: .49, Ask: .5}, {Label: "B", Odds: 4, Bid: .24, Ask: .25}, {Label: "Draw", Odds: 4, Bid: .24, Ask: .25}}}
	q.Legs[2].Levels = []domain.Level{{Odds: 4, Stake: .01}, {Odds: 1 / .26, Stake: 50}}
	m := domain.Market{Key: "epl_result", Quotes: map[string]domain.Quote{"kalshi": q, "polymarket": q}}
	f := Blend(m, "", now, Default())
	if !f.Confident {
		t.Fatal(f)
	}
	for _, s := range f.Sources {
		if s.Bid[0] != .49 || s.Bid[1] != .24 {
			t.Fatalf("invented binary complement in a three-way: %+v", s)
		}
	}
	q.Legs[2].Bid = 0
	m.Quotes = map[string]domain.Quote{"kalshi": q}
	if f = Blend(m, "", now, Default()); f.Confident || f.Sources[0].Weight != [3]float64{} {
		t.Fatal("incomplete exchange used", f)
	}
}
