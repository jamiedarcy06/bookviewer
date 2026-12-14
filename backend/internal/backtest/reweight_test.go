package backtest

import (
	"bookviewer/internal/archive"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"encoding/json"
	"math"
	"testing"
	"time"
)

// A market priced by Pinnacle, Sportradar (via BestBook) and a Kalshi book.
func reweightMarket(now time.Time) domain.Market {
	return domain.Market{ID: "m", Key: "match_winner", Fixture: domain.Fixture{ID: "f", Sport: "nba", NameA: "A", NameB: "B", Start: now.Add(time.Hour)},
		Quotes: map[string]domain.Quote{
			"pinnacle": {Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: 1.95, Label: "A"}, {Odds: 1.87, Label: "B"}}},
			"bestbook": {Observed: now, EVEligible: true, Legs: [3]domain.Leg{
				{ViaBooks: []domain.BookPrice{{Book: "Sportradar", Odds: 1 / .53}}},
				{ViaBooks: []domain.BookPrice{{Book: "Sportradar", Odds: 1 / .47}}}}},
			"kalshi": {Observed: now, EVEligible: true, Legs: [3]domain.Leg{
				{Bid: .48, Ask: .50, Levels: []domain.Level{{Odds: 2, Stake: 500}}},
				{Bid: .50, Ask: .52, Levels: []domain.Level{{Odds: 1 / .52, Stake: 500}}}}},
			"sportsbet": {Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: 2.2, Label: "A"}, {Odds: 1.7, Label: "B"}}},
		}}
}

func weighted(f domain.Fair, venue string) bool {
	for _, s := range f.Sources {
		if s.Venue == venue && s.Weight[0] > 0 {
			return true
		}
	}
	return false
}

func sportradarOff() fair.Config {
	c := fair.Default()
	c.SourceWeights = map[string]float64{"sportradar": 0}
	return c
}

// Recorded with Sportradar off: re-combining the votes under the recorded
// multipliers reproduces the recorded fair bit for bit, and switching it
// back on reproduces the fair the model would have priced with it on.
func TestReweightReproducesBlend(t *testing.T) {
	now := time.Now()
	m := reweightMarket(now)
	recorded := fair.Blend(m, "", now, sportradarOff())
	on := fair.Blend(m, "", now, fair.Default())
	if !recorded.Confident || !weighted(recorded, "kalshi") || weighted(recorded, "sportradar") || !weighted(on, "sportradar") || recorded.Prob == on.Prob {
		t.Fatalf("setup: recorded %+v on %+v", recorded, on)
	}
	votes := archive.Votes(recorded, 2)
	if len(votes) != 3 {
		t.Fatalf("votes %+v", votes)
	}
	// Through JSON, as the index reads them.
	raw, _ := json.Marshal(archive.Quality{Sources: []string{"kalshi", "pinnacle"}, Votes: votes})
	q := NewIndex("x").quality(raw)
	b := &Bet{Market: "match_winner", Side: 0}
	odds := 2.2
	p := &Point{Odds: odds, Net: odds, Fair: recorded.Prob[0], EV: odds*recorded.Prob[0] - 1, Q: q}

	same, ok := newReweighter(nil).point(b, p)
	if !ok || same.Fair != recorded.Prob[0] || same.EV != p.EV {
		t.Fatalf("recorded multipliers: %v %v vs %v", ok, same.Fair, recorded.Prob[0])
	}
	if len(same.Q.Src) != 2 || same.Q.Src[0] != "kalshi" || same.Q.Src[1] != "pinnacle" {
		t.Fatalf("sources %v", same.Q.Src)
	}
	back, ok := newReweighter(map[string]float64{"sportradar": 1}).point(b, p)
	if !ok || back.Fair != on.Prob[0] || math.Abs(back.EV-(odds*on.Prob[0]-1)) > 1e-15 || len(back.Q.Src) != 3 {
		t.Fatalf("sportradar on: %v %v vs %v (%v)", ok, back.Fair, on.Prob[0], back.Q.Src)
	}
	// Only Kalshi left: one exchange is not confident, so the point drops.
	if _, ok := newReweighter(map[string]float64{"pinnacle": 0}).point(b, p); ok {
		t.Fatal("a lone exchange priced a fair")
	}
}

// End to end: a run re-weighting sources re-prices the recorded stretches,
// and an archive without votes refuses the rule.
func TestRunReweight(t *testing.T) {
	now := time.Now()
	m := reweightMarket(now)
	recorded := fair.Blend(m, "", now, sportradarOff())
	raw, _ := json.Marshal(archive.Quality{Votes: archive.Votes(recorded, 2)})
	ix := NewIndex("x")
	bt := bet("a", "sportsbet", "", 0, 0, 8500, "won")
	bt.Market, bt.Line = "match_winner", nil
	bt.Points[0].Fair, bt.Points[0].EV, bt.Points[0].Q = recorded.Prob[0], 2.2*recorded.Prob[0]-1, ix.quality(raw)
	r := DefaultRules()
	r.MinEV = .02
	plain, err := Run([]*Bet{bt}, r)
	if err != nil || len(plain.Bets) != 1 || plain.Reweight != nil {
		t.Fatal(err, plain)
	}
	r.SourceWeights = map[string]float64{"sportradar": 1}
	rw, err := Run([]*Bet{bt}, r)
	if err != nil || rw.Reweight == nil || rw.Reweight.Repriced != 1 || len(rw.Bets) != 1 {
		t.Fatal(err, rw)
	}
	want := fair.Blend(m, "", now, fair.Default()).Prob[0]
	if rw.Bets[0].Fair != want || rw.Bets[0].Fair == plain.Bets[0].Fair {
		t.Fatalf("fair %v want %v (recorded %v)", rw.Bets[0].Fair, want, plain.Bets[0].Fair)
	}
	old := bet("b", "sportsbet", "", 0, 0, 8500, "won")
	if _, err := Run([]*Bet{old}, r); err != errNoVotes {
		t.Fatalf("archive without votes: %v", err)
	}
	r.SourceWeights = map[string]float64{"pinnacle": -1}
	if _, err := Run([]*Bet{bt}, r); err == nil {
		t.Fatal("negative weight accepted")
	}
}
