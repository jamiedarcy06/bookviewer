package mockbets

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"path/filepath"
	"testing"
	"time"
)

func TestEPLDrawPaperBetRetainsThreeWaySnapshot(t *testing.T) {
	now := time.Now()
	q := domain.Quote{Fixture: "f", Market: "epl_result", Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Label: "Fulham", Odds: 8}, {Label: "Manchester City", Odds: 1.4}, {Label: "Draw", Odds: 5}}}
	m := domain.Market{ID: "m", Key: "epl_result", Fixture: domain.Fixture{ID: "f", Sport: "epl", NameA: "Fulham", NameB: "Manchester City", Start: now.Add(time.Hour)}, Quotes: map[string]domain.Quote{"pinnacle": q, "sportsbet": q}}
	s, err := Open(filepath.Join(t.TempDir(), "bets.json"))
	if err != nil {
		t.Fatal(err)
	}
	b, err := s.Place(m, "sportsbet", 2, "", now, fair.Default())
	if err != nil {
		t.Fatal(err)
	}
	if b.Outcome != "Draw" || b.Opposite != "" || b.Entry.Books["sportsbet"][2] != 5 || b.Fair == nil {
		t.Fatal(b)
	}
	restored, _ := b.Board(b.Entry)
	if restored.Quotes["sportsbet"].Legs[2].Odds != 5 {
		t.Fatal("lost draw snapshot")
	}
	if _, err = s.Place(m, "sportsbet", 3, "", now, fair.Default()); err == nil {
		t.Fatal("accepted fourth result")
	}
}
