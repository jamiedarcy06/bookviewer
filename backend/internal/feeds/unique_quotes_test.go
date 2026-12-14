package feeds

import (
	"bookviewer/internal/domain"
	"testing"
	"time"
)

// Caught live 2026-11-11: Ladbrokes lists "To Have 3+ Assists" (Over only) and
// "Player Assists O/U - Dillon Brooks" (Over/Under) for the same 2.5 pair. The
// card's markets are a map, so last-one-wins dropped the Under on about half
// of all polls. Both must merge, every time, whatever the iteration order.
func TestLadbrokesDuplicateProductsMerge(t *testing.T) {
	f := domain.Fixture{ID: "fx", Sport: "nba", TeamA: "LAC", TeamB: "PHX", NameA: "Los Angeles Clippers", NameB: "Phoenix Suns", Start: time.Now().Add(time.Hour)}
	price := func(n, d float64) Object { return Object{"odds": Object{"numerator": n, "denominator": d}} }
	card := Object{
		"markets": Object{
			"m1": Object{"name": "To Have 3+ Assists", "entrant_ids": []any{"e1"}},
			"m2": Object{"name": "Player Assists O/U - Dillon Brooks", "entrant_ids": []any{"e2", "e3"}},
		},
		"entrants": Object{
			"e1": Object{"name": "Dillon Brooks"},
			"e2": Object{"name": "Over 2.5"},
			"e3": Object{"name": "Under 2.5"},
		},
		"prices": Object{"e1:x": price(1, 1), "e2:x": price(11, 10), "e3:x": price(67, 100)},
	}
	at := time.Now()
	for i := 0; i < 50; i++ {
		var got *domain.Quote
		for _, q := range parseLadbrokes(f, card, at) {
			if q.Market == "nba_player_assists" && q.Line != nil && *q.Line == 2.5 {
				q := q
				got = &q
			}
		}
		if got == nil {
			t.Fatal("no 2.5 assists quote")
		}
		if got.Legs[0].Odds != 2.1 || got.Legs[1].Odds != 1.67 {
			t.Fatalf("run %d: legs %.2f / %.2f, want 2.10 / 1.67", i, got.Legs[0].Odds, got.Legs[1].Odds)
		}
	}
}

func TestUniqueQuotesNewerReadReplacesWhole(t *testing.T) {
	old, now := time.Now().Add(-time.Minute), time.Now()
	a := domain.Quote{Fixture: "f", Market: "k", Observed: old, Legs: [3]domain.Leg{{Odds: 3}, {Odds: 1.5}}}
	b := domain.Quote{Fixture: "f", Market: "k", Observed: now, Legs: [3]domain.Leg{{Odds: 2}, {}}}
	for _, in := range [][]domain.Quote{{a, b}, {b, a}} {
		out := uniqueQuotes(in)
		if len(out) != 1 || out[0].Legs[0].Odds != 2 || validLeg(out[0].Legs[1]) {
			t.Fatalf("got %+v, want the newer read alone", out)
		}
	}
}
