package consensus

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"encoding/json"
	"math"
	"strings"
	"testing"
	"time"
)

// wiggins is Andrew Wiggins Over 10.5 points (Rockets v Heat), as the
// archive rebuilt it at the bet (2026-11-17 00:28:16Z): Novig 43/50 and
// ProphetX 42.6/51.9 were the only two-way references, every US book listed
// only the Over ("To Score 11+").
func wiggins(now time.Time) domain.Market {
	l := 10.5
	q := func(over, under float64) domain.Quote {
		return domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Label: "andrew wiggins Over 10.5", Odds: over}, {Label: "andrew wiggins Under 10.5", Odds: under}}}
	}
	ex := func(bid0, ask0, bid1, ask1 float64) domain.Quote {
		x := q(1/ask0, 1/ask1)
		x.Legs[0].Bid, x.Legs[0].Ask, x.Legs[1].Bid, x.Legs[1].Ask = bid0, ask0, bid1, ask1
		return x
	}
	return domain.Market{ID: "m", Fixture: domain.Fixture{ID: "f", Sport: "nba", Start: now.Add(12 * time.Minute)}, Key: "nba_player_points", Subject: "andrew wiggins", Line: &l,
		Quotes: map[string]domain.Quote{
			"novig":       ex(.43, .50, .50, .57),
			"prophetx":    q(1.925925925925926, 1.7407407407407407),
			"sportsbet":   q(2.25, 0),
			"pointsbet":   q(2.25, 0),
			"betano":      q(2.25, 0),
			"caesars":     q(2.16, 0),
			"fanatics":    q(2.35, 0),
			"fanduel":     q(2.26, 0),
			"hardrock":    q(2.2, 0),
			"hardrockoh":  q(2.2, 0),
			"pointsbetca": q(2.25, 0),
			"stake":       q(2.11, 1.53475935828877),
		}}
}

func TestExchangeSpreadCutoff(t *testing.T) {
	now := time.Now()
	m := wiggins(now)
	if rows := fair.Evaluate(m, now, fair.Default(), 0); len(rows) != 0 {
		t.Fatalf("7-9c-wide exchanges must not price a bet: %+v", rows)
	}
	f := fair.Blend(m, "", now, fair.Default())
	if f.Confident || !strings.Contains(f.Reason, "insufficient") {
		t.Fatalf("blend should have no usable exchange: %+v", f)
	}
	for _, s := range f.Sources {
		if s.Venue == "novig" && !strings.Contains(s.Reason, "wider than 3c") {
			t.Fatalf("novig reason: %q", s.Reason)
		}
	}
	// The old 10c cutoff reproduces the archived 46.82% fair and +5.3% EV.
	old := fair.Default()
	old.MaxExchangeSpread = .10
	rows := fair.Evaluate(m, now, old, 0)
	if len(rows) == 0 || math.Abs(rows[0].Fair-.46815636872625477) > 1e-12 {
		t.Fatalf("10c cutoff should reproduce the archived fair: %+v", rows)
	}
	// Tight exchanges still price.
	n := m.Quotes["novig"]
	n.Legs[0].Bid, n.Legs[0].Ask, n.Legs[1].Bid, n.Legs[1].Ask = .41, .43, .57, .59
	m.Quotes["novig"] = n
	p := m.Quotes["prophetx"]
	p.Legs[0].Odds, p.Legs[1].Odds = 1/.435, 1/.585
	m.Quotes["prophetx"] = p
	if f := fair.Blend(m, "", now, fair.Default()); !f.Confident || math.Abs(f.Prob[0]-.42) > .01 {
		t.Fatalf("2c exchanges should price: %+v", f)
	}
}

func TestOldRunConfigUsesExchangeCutoff(t *testing.T) {
	var c fair.Config
	if err := json.Unmarshal([]byte(`{"max_spread":0.1,"cross":0.05,"max_disagreement":0.12,"max_age_ns":300000000000}`), &c); err != nil {
		t.Fatal(err)
	}
	if c.ExchangeSpread() != fair.DefaultExchangeSpread {
		t.Fatalf("a run record without the field must replay under the default: %v", c.ExchangeSpread())
	}
}

func TestConsensusWiggins(t *testing.T) {
	now := time.Now()
	m := wiggins(now)
	c := Consensus(m, "sportsbet", now, fair.Default())
	if !c.Confident || c.Method != "consensus" {
		t.Fatalf("consensus: %+v", c)
	}
	// Every US book's Over was 2.16-2.35 (42.6-46.3% with margin): the
	// consensus must sit well under the exchanges' 46.8 mid, near the 41.6%
	// the exchanges themselves closed at.
	if c.Prob[0] < .38 || c.Prob[0] > .43 {
		t.Fatalf("consensus Over %.4f outside 38-43%%", c.Prob[0])
	}
	used := map[string]string{}
	for _, s := range c.Sources {
		if s.Reason == "" && (s.Weight[0] > 0 || s.Weight[1] > 0) {
			used[s.Venue] = s.Note
		}
	}
	for _, v := range []string{"sportsbet", "pointsbet"} {
		if _, ok := used[v]; ok {
			t.Errorf("bettable book %s voted", v)
		}
	}
	if !strings.Contains(used["fanduel"], "one-sided") || !strings.Contains(used["stake"], "two-way") {
		t.Errorf("notes: %+v", used)
	}
	// Hard Rock's two state skins are one price.
	if !strings.Contains(used["hardrock"]+used["hardrockoh"], "counted once") {
		t.Errorf("skins not deduplicated: %+v", used)
	}
	// Closing falls back to it; a bet is still never priced by it.
	cl := Closing(m, "sportsbet", now, fair.Default())
	if cl.Method != "consensus" || cl.Prob != c.Prob {
		t.Fatalf("closing: %+v", cl)
	}
}

func TestConsensusDevig(t *testing.T) {
	now := time.Now()
	two := func(a, b float64) domain.Quote {
		return domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: a}, {Odds: b}}}
	}
	m := domain.Market{ID: "m", Key: "nba_line", Fixture: domain.Fixture{Start: now.Add(time.Hour)}, Quotes: map[string]domain.Quote{
		"fanduel": two(1.5, 2.5), "draftkings": two(1.52, 2.45), "caesars": two(1.48, 2.6)}}
	c := Consensus(m, "", now, fair.Default())
	if !c.Confident || c.Votes != 3 {
		t.Fatalf("%+v", c)
	}
	// Equal-margin devig of 1.5/2.5: 0.6667 - 0.0667/2 = 0.6333.
	for _, s := range c.Sources {
		if s.Venue == "fanduel" && math.Abs(s.Mid[0]-(1/1.5-(1/1.5+1/2.5-1)/2)) > 1e-12 {
			t.Fatalf("fanduel devig %v", s.Mid)
		}
	}
	if c.Prob[0] < .62 || c.Prob[0] > .64 {
		t.Fatalf("consensus %v", c.Prob)
	}
	// Two books are not enough without an anchor; an outlier is trimmed.
	delete(m.Quotes, "caesars")
	if c := Consensus(m, "", now, fair.Default()); c.Confident {
		t.Fatalf("two soft books should not be confident: %+v", c)
	}
	m.Quotes["caesars"] = two(1.48, 2.6)
	m.Quotes["betano"] = two(3.0, 1.38) // a mis-mapped market
	c = Consensus(m, "", now, fair.Default())
	if !c.Confident || c.Prob[0] < .62 || c.Prob[0] > .64 {
		t.Fatalf("outlier not trimmed: %+v", c)
	}
	// A confident Blend wins the closing line.
	m.Quotes["pinnacle"] = two(1.55, 2.5)
	if f := Closing(m, "", now, fair.Default()); f.Method != "" || !f.Confident {
		t.Fatalf("closing should be the blend: %+v", f)
	}
}

// Two-way first: Luka Doncic Over 7.5 assists (CHA v LAL, close 2026-11-18
// 04:09:59Z). Two-way books put the Over at ~54.3; Over-only "8+" quotes
// (devigged ~56.6-60.1) dragged the old consensus to 55.6.
func TestConsensusTwoWayFirst(t *testing.T) {
	now := time.Now()
	l := 7.5
	two := func(a, b float64) domain.Quote {
		return domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: a}, {Odds: b}}}
	}
	one := func(a float64) domain.Quote { return two(a, 0) }
	m := domain.Market{ID: "m", Key: "nba_player_assists", Subject: "luka doncic", Line: &l,
		Fixture: domain.Fixture{Sport: "nba", Start: now.Add(15 * time.Minute)}, Quotes: map[string]domain.Quote{
			"betmgm": two(1.6667, 2.20), "thescore": two(1.6897, 2.15), "draftkings": two(1.7407, 2.05),
			"bet99": two(1.7692, 1.95), "heritage": two(1.7576, 2.05), "pointsbetca": two(1.7143, 2.10),
			"fanduel": one(1.6173), "caesars": one(1.6098), "fanatics": one(1.6061), "ballybet": one(1.5714),
			"rivers": one(1.5714), "virginbet": one(1.5814), "hardrock": one(1.6667)}}
	c := Consensus(m, "pointsbet", now, fair.Default())
	if !c.Confident || c.Votes != 6 {
		t.Fatalf("%+v", c)
	}
	if c.Prob[0] < .53 || c.Prob[0] > .555 {
		t.Fatalf("two-way-first Over %.4f, want ~54", c.Prob[0])
	}
	for _, s := range c.Sources {
		if s.Venue == "fanduel" && (s.Reason == "" || s.Weight != [3]float64{}) {
			t.Fatalf("one-sided fanduel still voted: %+v", s)
		}
	}
	// With too few two-way books the one-sided quotes price it (Wiggins).
	for _, b := range []string{"betmgm", "thescore", "draftkings", "bet99"} {
		delete(m.Quotes, b)
	}
	c = Consensus(m, "pointsbet", now, fair.Default())
	if !c.Confident || c.Votes < 8 {
		t.Fatalf("fallback to one-sided: %+v", c)
	}
}
