package fair

import (
	"bookviewer/internal/domain"
	"encoding/json"
	"math"
	"os"
	"testing"
	"time"
)

func sample(now time.Time) domain.Market {
	return domain.Market{ID: "m", Fixture: domain.Fixture{ID: "f", Sport: "nba", NameA: "Boston", NameB: "New York", Start: now.Add(time.Hour)}, Key: "match_winner", Quotes: map[string]domain.Quote{"pinnacle": {Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: 1.91, Label: "Boston"}, {Odds: 1.91, Label: "New York"}}}, "sportsbet": {Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: 2.12, Label: "Boston"}, {Odds: 1.8, Label: "New York"}}}}}
}
func TestEVAndFees(t *testing.T) {
	now := time.Now()
	m := sample(now)
	rows := Evaluate(m, now, Default(), 0)
	if len(rows) != 1 || math.Abs(rows[0].EV-.06) > 1e-10 {
		t.Fatalf("bad EV: %+v", rows)
	}
	if math.Abs(Net("betfair", 2)-1.94) > 1e-12 {
		t.Fatal("commission")
	}
	if math.Abs(Net("polymarket", 2)-1/.5125) > 1e-12 {
		t.Fatal("share fee")
	}
}

func TestOpportunitiesOnlyAustralianBooksAndInternationalPolymarket(t *testing.T) {
	now := time.Now()
	m := sample(now)
	allowed := []string{"betfair", "polymarket", "betr", "betright", "crownbet", "ladbrokes", "palmerbet", "playup", "pointsbet", "sportsbet", "tab", "tabtouch", "tradiebet", "unibet"}
	blocked := []string{"fourcasters", "polymarket_us", "kalshi", "novig", "prophetx", "fanduel", "draftkings", "bovada", "bet365"}
	for _, venue := range append(append([]string{}, allowed...), blocked...) {
		m.Quotes[venue] = m.Quotes["sportsbet"]
	}
	// Keep a single fair reference so every candidate has the same positive EV.
	c := Default()
	c.SourceWeights = map[string]float64{}
	for venue := range exchanges {
		c.SourceWeights[venue] = 0
	}
	seen := map[string]bool{}
	for _, row := range Evaluate(m, now, c, 0) {
		seen[row.Venue] = true
	}
	for _, venue := range allowed {
		if !seen[venue] {
			t.Errorf("allowed venue missing: %s", venue)
		}
	}
	for _, venue := range blocked {
		if seen[venue] {
			t.Errorf("reference/display-only venue produced an opportunity: %s", venue)
		}
	}
}
func TestGuards(t *testing.T) {
	now := time.Now()
	for _, tc := range []struct {
		name   string
		change func(*domain.Market)
	}{{"started", func(m *domain.Market) { m.Fixture.Start = now }}, {"push", func(m *domain.Market) { m.Line = domain.Ptr(3) }}, {"stale", func(m *domain.Market) {
		q := m.Quotes["pinnacle"]
		q.Observed = now.Add(-6 * time.Minute)
		m.Quotes["pinnacle"] = q
	}}, {"disagreement", func(m *domain.Market) { q := m.Quotes["sportsbet"]; q.Legs[0].Odds = 4; m.Quotes["sportsbet"] = q }}} {
		t.Run(tc.name, func(t *testing.T) {
			m := sample(now)
			tc.change(&m)
			if len(Evaluate(m, now, Default(), 0)) != 0 {
				t.Fatal("guard failed")
			}
		})
	}
}
func TestExcludeOwnSource(t *testing.T) {
	now := time.Now()
	m := sample(now)
	delete(m.Quotes, "pinnacle")
	m.Quotes["polymarket"] = domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: 2.1, Bid: .46, Ask: .48}, {Odds: 1.9, Bid: .52, Ask: .54}}}
	f := Blend(m, "polymarket", now, Default())
	if f.Confident {
		t.Fatal("self-referential fair")
	}
}
func TestPythonGoldenParity(t *testing.T) {
	raw, err := os.ReadFile("testdata/python_fairs.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Quotes   map[string]domain.Quote `json:"quotes"`
		Exclude  string                  `json:"exclude"`
		Expected *[3]float64             `json:"expected"`
	}
	if err = json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	checked := 0
	for i, c := range cases {
		// Odds screens voted in the Python model; since 2026-11-10 they don't
		// (see sharpBooks in fair.go), so those cases no longer apply.
		if _, ok := c.Quotes["fourcodds"]; ok {
			continue
		}
		if _, ok := c.Quotes["bestbook"]; ok {
			continue
		}
		checked++
		for v, q := range c.Quotes {
			q.Observed = now
			c.Quotes[v] = q
		}
		// The Python model's exchange cutoff was MaxSpread (10c); the 3c
		// MaxExchangeSpread has its own test.
		cfg := Default()
		cfg.MaxExchangeSpread = cfg.MaxSpread
		f := Blend(domain.Market{Quotes: c.Quotes}, c.Exclude, now, cfg)
		if c.Expected == nil {
			if f.Prob != [3]float64{} {
				t.Fatalf("case %d expected no fair: %+v", i, f)
			}
		} else {
			for side := 0; side < 2; side++ {
				if math.Abs(f.Prob[side]-c.Expected[side]) > 1e-8 {
					t.Fatalf("case %d differs: got %v want %v", i, f.Prob, *c.Expected)
				}
			}
		}
	}
	if checked < 50 {
		t.Fatalf("only %d screen-free parity cases checked", checked)
	}
}
func BenchmarkEvaluate(b *testing.B) {
	now := time.Now()
	m := sample(now)
	c := Default()
	b.ReportAllocs()
	for i := 0; i < b.N; i++ {
		Evaluate(m, now, c, 0)
	}
}

// Myles Turner Over 9.5 (Heat v Bucks, 2026-11-18): Poly US quoted 53/54 off
// $0.005 a side, weight 100, and read the fair alone. At $10 deep the book is
// 50/55, too wide to vote.
func TestDustTopOfBookIsNoPrice(t *testing.T) {
	now := time.Now()
	lv := func(p, stake float64) domain.Level { return domain.Level{Odds: 1 / p, Stake: stake} }
	poly := domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{
		{Odds: 1 / .54, Bid: .53, Ask: .54, Levels: []domain.Level{lv(.54, .0054), lv(.55, 32.45), lv(.56, 232.96)}},
		{Odds: 1 / .47, Bid: .46, Ask: .47, Levels: []domain.Level{lv(.47, .0047), lv(.50, 37.5), lv(.51, 1.02)}},
	}}
	m := domain.Market{ID: "m", Fixture: domain.Fixture{ID: "f", Sport: "nba", Start: now.Add(time.Hour)}, Key: "nba_player_points", Quotes: map[string]domain.Quote{"polymarket_us": poly}}
	f := Blend(m, "", now, Default())
	s := f.Sources[0]
	if s.Weight != [3]float64{} || math.Abs(s.Ask[0]-.55) > 1e-9 || math.Abs(s.Bid[0]-.50) > 1e-9 || math.Abs(s.Ask[1]-.50) > 1e-9 || math.Abs(s.Bid[1]-.45) > 1e-9 || s.Note == "" {
		t.Fatalf("dust read as a price: %+v", s)
	}
	// Real size at the top: unchanged, and it votes.
	for i := range poly.Legs[:2] {
		poly.Legs[i].Levels[0].Stake = 50
	}
	m.Quotes["polymarket_us"] = poly
	s = Blend(m, "", now, Default()).Sources[0]
	if s.Weight[0] == 0 || s.Ask[0] != .54 || s.Bid[0] != .53 || s.Note != "" {
		t.Fatalf("sized top was moved: %+v", s)
	}
	// A ladder without sizes, or another quote's ladder, leaves the quote as is.
	poly.Legs[0].Levels = []domain.Level{lv(.54, 0)}
	poly.Legs[1].Levels = []domain.Level{lv(.40, .001)}
	m.Quotes["polymarket_us"] = poly
	if s = Blend(m, "", now, Default()).Sources[0]; s.Ask != [3]float64{.54, .47} || s.Bid != [3]float64{.53, .46} {
		t.Fatalf("unsized/foreign ladder moved the quote: %+v", s)
	}
	// A ladder that never reaches the floor has no ask (and so no bid opposite).
	poly.Legs[1].Levels = []domain.Level{lv(.47, 1), lv(.48, 2)}
	m.Quotes["polymarket_us"] = poly
	if s = Blend(m, "", now, Default()).Sources[0]; s.Ask[1] != 0 || s.Bid[0] != 0 || s.Weight != [3]float64{} {
		t.Fatalf("thin ladder priced: %+v", s)
	}
}

// A bettable exchange's dust ask is no bet: the opportunity is priced where
// the ladder holds the depth floor, with the stake to there; a ladder that
// never reaches it is no opportunity at all.
func TestBetPriceSkipsDust(t *testing.T) {
	now := time.Now()
	lv := func(p, stake float64) domain.Level { return domain.Level{Odds: 1 / p, Stake: stake} }
	m := sample(now)
	m.Quotes["polymarket"] = domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{
		{Label: "Boston", Odds: 1 / .40, Ask: .40, Levels: []domain.Level{lv(.40, .01), lv(.45, 4), lv(.47, 20)}},
		{Label: "New York", Odds: 1 / .55, Ask: .55, Levels: []domain.Level{lv(.55, .02), lv(.56, 1)}},
	}}
	var got []domain.Opportunity
	for _, r := range Evaluate(m, now, Default(), -1) {
		if r.Venue == "polymarket" {
			got = append(got, r)
		}
	}
	if len(got) != 1 || got[0].Side != 0 || math.Abs(got[0].Odds-1/.47) > 1e-9 || got[0].Depth == nil || math.Abs(*got[0].Depth-24.01) > 1e-9 {
		t.Fatalf("dust priced as a bet: %+v", got)
	}
	// Sportsbooks and sized tops are unchanged.
	if odds, _ := BetPrice("sportsbet", domain.Leg{Odds: 2.1}, Default()); odds != 2.1 {
		t.Fatal("sportsbook repriced")
	}
	if odds, d := BetPrice("polymarket", domain.Leg{Odds: 2.5, Ask: .4, Levels: []domain.Level{lv(.4, 50)}}, Default()); odds != 2.5 || *d != 50 {
		t.Fatal("sized top repriced")
	}
}

// Sportradar switched off in the pricing settings (user's call, 2026-11-22):
// read and shown with weight 0, Base keeping its Pinnacle-equal weight for
// the backtest; the fair is Pinnacle's alone, and Combine reproduces Blend.
func TestPricingSettingsDisableSportradar(t *testing.T) {
	now := time.Now()
	m := sample(now)
	m.Quotes["bestbook"] = domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{
		{ViaBooks: []domain.BookPrice{{Book: "Sportradar", Odds: 1 / .55}}},
		{ViaBooks: []domain.BookPrice{{Book: "Sportradar", Odds: 1 / .45}}},
	}}
	c := Default()
	c.SourceWeights = map[string]float64{"sportradar": 0}
	f := Blend(m, "", now, c)
	var pin, sr domain.Source
	for _, s := range f.Sources {
		switch s.Venue {
		case "pinnacle":
			pin = s
		case "sportradar":
			sr = s
		}
	}
	if sr.Weight != [3]float64{} || sr.Reason != "disabled in pricing settings" || sr.Base == nil || math.Abs(sr.Base[0]-pin.Weight[0]) > 1e-9 || pin.Base != nil {
		t.Fatalf("sportradar %+v pinnacle %+v", sr, pin)
	}
	want := Blend(sample(now), "", now, Default())
	if !f.Confident || f.Prob != want.Prob {
		t.Fatalf("fair %v, Pinnacle alone %v", f.Prob, want.Prob)
	}
	if again := Combine(f.Sources, 2, c); again.Prob != f.Prob || again.Confident != f.Confident || again.Reason != f.Reason {
		t.Fatalf("Combine %+v vs Blend %+v", again, f)
	}
	// Sportradar alone no longer anchors a fair.
	delete(m.Quotes, "pinnacle")
	if f := Blend(m, "", now, c); f.Confident && f.Reason == "" {
		t.Fatalf("Sportradar alone still prices: %+v", f)
	}
}

// Sportradar's no-vig line votes Pinnacle-equal (user's call, 2026-11-20):
// Pinnacle's weight in the same market, else a 3%-hold Pinnacle weight; never
// 1/0%-hold. It anchors on its own, like Pinnacle.
func TestSportradarPinnacleEqual(t *testing.T) {
	now := time.Now()
	m := sample(now) // Pinnacle 1.91/1.91: hold ~4.7%
	m.Quotes["bestbook"] = domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{
		{ViaBooks: []domain.BookPrice{{Book: "Sportradar", Odds: 1 / .55}}},
		{ViaBooks: []domain.BookPrice{{Book: "Sportradar", Odds: 1 / .45}}},
	}}
	f := Blend(m, "", now, Default())
	var pin, sr domain.Source
	for _, s := range f.Sources {
		switch s.Venue {
		case "pinnacle":
			pin = s
		case "sportradar":
			sr = s
		}
	}
	if sr.Via != "bestbook" || pin.Weight[0] <= 0 || math.Abs(sr.Weight[0]-pin.Weight[0]) > 1e-9 {
		t.Fatalf("Sportradar weight %v, Pinnacle %v", sr, pin)
	}
	if math.Abs(f.Prob[0]-Power((.5*pin.Weight[0]+.55*sr.Weight[0])/(2*pin.Weight[0]), (.5*pin.Weight[1]+.45*sr.Weight[1])/(2*pin.Weight[1]))[0]) > 1e-9 {
		t.Fatalf("blend %v", f.Prob)
	}
	delete(m.Quotes, "pinnacle")
	f = Blend(m, "", now, Default())
	if !f.Confident || len(f.Sources) != 1 || math.Abs(f.Sources[0].Weight[0]-1/noVigHold) > 1e-9 || math.Abs(f.Prob[0]-.55) > 1e-9 {
		t.Fatalf("Sportradar alone: %+v", f)
	}
}
