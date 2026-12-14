package httpapi

import (
	"bookviewer/internal/domain"
	"testing"
)

func ladderRung(id string, line float64, quotes map[string][2]float64) domain.Market {
	l := line
	m := domain.Market{ID: id, Fixture: domain.Fixture{ID: "f"}, Key: "nba_player_points", Subject: "giannis antetokounmpo", Line: &l, Quotes: map[string]domain.Quote{}}
	for book, o := range quotes {
		q := domain.Quote{}
		q.Legs[0].Odds, q.Legs[1].Odds = o[0], o[1]
		m.Quotes[book] = q
	}
	return m
}

func TestMainLine(t *testing.T) {
	alt := ladderRung("alt", 29.5, map[string][2]float64{"draftkings": {1.97, 0}, "fanduel": {2.1, 0}, "tab": {2, 1.85}})
	main := ladderRung("main", 28.5, map[string][2]float64{"draftkings": {1.82, 1.96}, "fanduel": {1.885, 1.885}, "pinnacle": {1.917, 1.826}})
	far := ladderRung("far", 34.5, map[string][2]float64{"draftkings": {3.2, 1.33}})
	other := ladderRung("other", 28.5, map[string][2]float64{"a": {1.9, 1.9}, "b": {1.9, 1.9}, "c": {1.9, 1.9}, "d": {1.9, 1.9}})
	other.Subject = "bam adebayo"
	ms := []domain.Market{alt, main, far, other}

	got, n, own, ok := mainLine(ms, alt)
	if !ok || got.ID != "main" || n != 3 || own != 1 {
		t.Fatalf("alt rung: got %q n=%d own=%d ok=%v, want main 3/1", got.ID, n, own, ok)
	}
	if _, _, _, ok := mainLine(ms, main); ok {
		t.Fatal("the main line itself offered a main line")
	}
	// A tie on two-way count goes to the most balanced line; m wins its own tie.
	even := ladderRung("even", 30.5, map[string][2]float64{"x": {1.9, 1.9}})
	lop := ladderRung("lop", 31.5, map[string][2]float64{"x": {2.6, 1.5}})
	if got, _, _, ok := mainLine([]domain.Market{alt, lop, even}, alt); ok {
		t.Fatalf("tie with m offered %q", got.ID)
	}
	single := ladderRung("single", 29.5, map[string][2]float64{"x": {1.97, 0}})
	if got, _, _, _ := mainLine([]domain.Market{single, lop, even}, single); got.ID != "even" {
		t.Fatalf("tie broke to %q, want even", got.ID)
	}
	moneyline := domain.Market{ID: "ml", Fixture: domain.Fixture{ID: "f"}, Key: "match_winner"}
	if _, _, _, ok := mainLine(ms, moneyline); ok {
		t.Fatal("unlined market offered a main line")
	}
}
