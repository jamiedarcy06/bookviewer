package fair

import (
	"bookviewer/internal/domain"
	"math"
	"strings"
	"testing"
	"time"
)

// Odds screens are best-of-many-soft-books prices: they never vote.
func TestScreensNeverVote(t *testing.T) {
	now := time.Now()
	m := sample(now)
	delete(m.Quotes, "pinnacle")
	q := domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: 1.95, Via: "FD"}, {Odds: 1.95, Via: "DK"}}}
	for _, screen := range []string{"unabated", "bestbook", "fourcodds"} {
		m.Quotes[screen] = q
	}
	f := Blend(m, "", now, Default())
	if f.Prob != [3]float64{} || len(f.Sources) != 0 {
		t.Fatal("screen entered the fair", f)
	}
	if len(Evaluate(m, now, Default(), -1)) != 0 {
		t.Fatal("screen-only market priced")
	}
}

// A sharp book a screen lists on both sides is that book's own two-way price.
func TestSharpBookReadFromScreen(t *testing.T) {
	now := time.Now()
	m := sample(now)
	delete(m.Quotes, "pinnacle")
	m.Quotes["unabated"] = domain.Quote{Observed: now, Legs: [3]domain.Leg{
		{Odds: 2.2, Via: "FanDuel", ViaBooks: []domain.BookPrice{{Book: "FanDuel", Odds: 2.2}, {Book: "Circa", Odds: 1.95}}},
		{Odds: 1.95, Via: "Circa", ViaBooks: []domain.BookPrice{{Book: "Circa", Odds: 1.87}, {Book: "FanDuel", Odds: 1.8}}},
	}}
	f := Blend(m, "", now, Default())
	if len(f.Sources) != 1 || f.Sources[0].Venue != "circa" || f.Sources[0].Via != "unabated" || f.Sources[0].Weight[0] == 0 {
		t.Fatal("circa not read from screen", f)
	}
	want := Power(1/1.95, 1/1.87)
	if !f.Confident || math.Abs(f.Prob[0]-want[0]) > 1e-12 {
		t.Fatal("sharp screen copy not devigged on its own", f, want)
	}
	// A fresh direct quote of the same book wins over the screen copy.
	m.Quotes["circa"] = domain.Quote{Observed: now, Legs: [3]domain.Leg{{Odds: 1.91}, {Odds: 1.91}}}
	f = Blend(m, "", now, Default())
	if len(f.Sources) != 1 || f.Sources[0].Via != "" || math.Abs(f.Prob[0]-.5) > 1e-12 {
		t.Fatal("direct sharp quote did not win", f)
	}
	// ...unless it is stale.
	q := m.Quotes["circa"]
	q.Observed = now.Add(-6 * time.Minute)
	m.Quotes["circa"] = q
	if f = Blend(m, "", now, Default()); f.Sources[0].Via != "unabated" {
		t.Fatal("stale direct sharp quote blocked the screen copy", f)
	}
	// The bet's own book never re-enters through a screen.
	if f = Blend(m, "circa", now, Default()); f.Confident {
		t.Fatal("own book re-entered via screen", f)
	}
}

func TestZeroWeightSourcesSayWhy(t *testing.T) {
	now := time.Now()
	m := sample(now)
	m.Quotes["polymarket"] = domain.Quote{Observed: now, Legs: [3]domain.Leg{{Odds: 1.887, Bid: .01, Ask: .53}, {Odds: 1.01, Bid: .47, Ask: .99}}}
	m.Quotes["kalshi"] = domain.Quote{Observed: now, Legs: [3]domain.Leg{{Odds: 1.9}, {Odds: 0}}}
	m.Quotes["novig"] = domain.Quote{Observed: now.Add(-10 * time.Minute), Legs: [3]domain.Leg{{Odds: 1.9, Bid: .5, Ask: .51}, {Odds: 2, Bid: .49, Ask: .5}}}
	f := Blend(m, "", now, Default())
	for _, s := range f.Sources {
		if (s.Weight[0] == 0 || s.Weight[1] == 0) && s.Reason == "" {
			t.Errorf("%s has zero weight and no reason", s.Venue)
		}
		if s.Venue == "polymarket" && !strings.Contains(s.Reason, "spread") {
			t.Errorf("polymarket reason %q", s.Reason)
		}
		if s.Venue == "novig" && !strings.HasPrefix(s.Reason, "stale source") {
			t.Errorf("novig reason %q", s.Reason)
		}
	}
}

// An odds-only exchange quote (ProphetX relayed by PickTheOdds) is a taker
// price per side and votes with ask = own side, bid = 1 - other side.
func TestOddsOnlyExchangeQuote(t *testing.T) {
	now := time.Now()
	m := sample(now)
	m.Quotes["prophetx"] = domain.Quote{Observed: now, Legs: [3]domain.Leg{{Odds: 1.926, Via: "PickTheOdds"}, {Odds: 1.971, Via: "PickTheOdds"}}}
	f := Blend(m, "", now, Default())
	for _, s := range f.Sources {
		if s.Venue == "prophetx" {
			if s.Weight[0] == 0 || math.Abs(s.Ask[0]-1/1.926) > 1e-12 || math.Abs(s.Bid[0]-(1-1/1.971)) > 1e-12 {
				t.Fatal("odds-only exchange quote unused", s)
			}
			return
		}
	}
	t.Fatal("prophetx missing")
}
