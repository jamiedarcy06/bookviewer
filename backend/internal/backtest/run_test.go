package backtest

import (
	"math"
	"testing"
)

func bet(id, venue, subject string, side int, line float64, at float64, status string) *Bet {
	l := line
	return &Bet{ID: id, Fixture: "g1", Sport: "nba", Match: "A v B", Market: "nba_player_points", Venue: venue, Subject: subject,
		Side: side, Line: &l, Outcome: subject, Settlement: Settlement{Status: status},
		Points: []Point{{From: at, To: at + 60, Start: 10000, Odds: 2.2, Net: 2.2, Fair: 0.5, EV: 0.1, Limit: math.NaN(), Depth: math.NaN()}}}
}

func ids(res *Result) map[string]bool {
	m := map[string]bool{}
	for _, b := range res.Bets {
		m[b.ID] = true
	}
	return m
}

func TestQuotedProbabilityRange(t *testing.T) {
	r := DefaultRules()
	r.Exposure = "none"
	r.MinProbability, r.MaxProbability = .35, .65
	r.ProbabilityMoneylinesExempt = true
	var bets []*Bet
	for i, p := range []float64{.35, .65, .349, .651} {
		b := bet(string(rune('a'+i)), "tab", "player", 0, 1.5, 8500, "won")
		b.Points[0].Odds = 1 / p
		bets = append(bets, b)
	}
	for _, market := range []string{"match_winner", "epl_result", "ucl_result"} {
		b := bet(market, "tab", "team", 0, 1.5, 8500, "won")
		b.Market, b.Points[0].Odds = market, 5
		bets = append(bets, b)
	}
	// A bet initially outside the band must enter on its later qualifying price.
	later := bet("later", "tab", "player", 0, 1.5, 8500, "won")
	later.Points = append(later.Points, later.Points[0])
	later.Points[0].Odds = 5
	later.Points[1].From, later.Points[1].To = 8560, 8620
	bets = append(bets, later)
	res, err := Run(bets, r)
	if err != nil {
		t.Fatal(err)
	}
	got := ids(res)
	if !got["a"] || !got["b"] || got["c"] || got["d"] || len(got) != 6 {
		t.Fatal(got)
	}
	for _, b := range res.Bets {
		if b.ID == "later" && b.Entry != 8560 {
			t.Fatal("wrong entry time", b)
		}
	}
	r.ProbabilityMoneylinesExempt = false
	res, err = Run(bets, r)
	if err != nil || len(res.Bets) != 3 {
		t.Fatal(res, err)
	}
	r.MinProbability, r.MaxProbability = 0, 0
	res, err = Run(bets, r)
	if err != nil || len(res.Bets) != 8 {
		t.Fatal(res, err)
	}
	for _, bounds := range [][2]float64{{.65, .35}, {-.1, .5}, {0, 1.1}, {math.NaN(), .5}} {
		r.MinProbability, r.MaxProbability = bounds[0], bounds[1]
		if _, err = Run(bets, r); err == nil {
			t.Fatal("accepted invalid bounds", bounds)
		}
	}
}

func TestNetExposure(t *testing.T) {
	bets := []*Bet{
		bet("over1", "tab", "lebron", 0, 25.5, 8500, "won"),
		bet("over2", "sportsbet", "lebron", 0, 26.5, 8600, "won"), // same direction: blocked
		bet("underSame", "tab", "lebron", 1, 27.5, 8700, "lost"),  // hedges tab's own Over: blocked
		bet("under", "unibet", "lebron", 1, 27.5, 8800, "lost"),   // hedge -> net 0
		bet("over3", "pointsbet", "lebron", 0, 24.5, 8900, "won"), // net 0 again: allowed
		bet("reb", "tab", "lebron-reb", 0, 7.5, 8550, "won"),      // other category
		bet("early", "tab", "x", 0, 1.5, 5000, "won"),             // before the 30-min window
	}
	bets[5].Market = "nba_player_rebounds"
	res, err := Run(bets, DefaultRules())
	if err != nil {
		t.Fatal(err)
	}
	got := ids(res)
	for _, id := range []string{"over1", "under", "over3", "reb"} {
		if !got[id] {
			t.Errorf("%s should be taken", id)
		}
	}
	for _, id := range []string{"over2", "underSame", "early"} {
		if got[id] {
			t.Errorf("%s should be blocked", id)
		}
	}
	if res.Summary.Hedges != 1 || len(res.Curve) != 1 || res.Curve[0].Bets != 4 {
		t.Errorf("hedges %d curve %+v", res.Summary.Hedges, res.Curve)
	}
	// Excluded books never bet; "none" takes everything in the window.
	r := DefaultRules()
	r.Exposure = "none"
	r.ExcludeBooks = []string{"tab"}
	res, _ = Run(bets, r)
	if got := ids(res); got["over1"] || !got["over2"] || len(got) != 3 {
		t.Errorf("none/exclude: %v", got)
	}
}

func TestFairLiquidityBarrier(t *testing.T) {
	b := bet("a", "tab", "p", 0, 1.5, 8500, "won")
	b.Points[0].Q = &Quality{Src: []string{"kalshi", "novig"}, Liq: map[string]float64{"kalshi": 500, "novig": 50}, liqSum: 550}
	r := DefaultRules()
	for _, c := range []struct {
		sum, each float64
		n         int
		want      bool
	}{{500, 0, 0, true}, {1000, 0, 0, false}, {0, 250, 1, true}, {0, 250, 2, false}} {
		r.MinFairLiq, r.MinFairLiqEach, r.MinLiqSources = c.sum, c.each, c.n
		res, _ := Run([]*Bet{b}, r)
		if (len(res.Bets) == 1) != c.want {
			t.Errorf("%+v", c)
		}
	}
}

func TestCurveTieOrder(t *testing.T) {
	x := []Selected{{Fixture: "2", Match: "Zeta", Start: 5}, {Fixture: "1", Match: "Alpha", Start: 5}, {Fixture: "3", Match: "Beta", Start: 1}}
	for i := range x {
		p := 1.0
		x[i].Profit, x[i].Status = &p, "void"
	}
	c := curve(x)
	if c[0].Match != "Beta" || c[1].Match != "Alpha" || c[2].Match != "Zeta" || c[2].Equity != 3 {
		t.Errorf("%+v", c)
	}
}
