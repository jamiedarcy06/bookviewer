package feeds

import (
	"bookviewer/internal/domain"
	"testing"
	"time"
)

func TestGateAdmitsOnlyOpenBetGames(t *testing.T) {
	defer SetGate(nil)
	start := time.Date(2026, 12, 7, 0, 0, 0, 0, time.UTC)
	if !admitted("nba", "BOS", "LAL", start) {
		t.Fatal("no gate must admit everything")
	}
	SetGate([]domain.Fixture{})
	if admitted("nba", "BOS", "LAL", start) {
		t.Fatal("empty gate must admit nothing")
	}
	SetGate([]domain.Fixture{{Sport: "nba", TeamA: "BOS", TeamB: "LAL", Start: start}})
	for _, c := range []struct {
		sport, a, b string
		at          time.Time
		want        bool
	}{
		{"nba", "BOS", "LAL", start, true},
		{"nba", "LAL", "BOS", start.Add(2 * time.Hour), true},
		{"nba", "BOS", "LAL", start.Add(4 * time.Hour), false},
		{"nba", "BOS", "NYK", start, false},
		{"nfl", "BOS", "LAL", start, false},
	} {
		if got := admitted(c.sport, c.a, c.b, c.at); got != c.want {
			t.Errorf("%v: got %v", c, got)
		}
	}
	if on, n := Gated(); !on || n != 1 {
		t.Fatalf("Gated() = %v %d", on, n)
	}
}
