package feeds

import (
	"bookviewer/internal/domain"
	"testing"
	"time"
)

// PointsBet/Betr/Kambi stamp the scheduled slot (00:00 for a 00:10 tip): a
// game past its own stamp but not yet live must stay on their board.
func TestBatchScheduledKeepsGamePastItsStamp(t *testing.T) {
	now := time.Now().UTC()
	f := domain.Fixture{ID: "g1", Sport: "nba", TeamA: "CHA", TeamB: "PHX", Start: now.Add(-5 * time.Minute)}
	var c cardCache
	c.put("nba", f, []domain.Quote{{Fixture: "g1"}}, now, true)
	if got := c.batch(domain.Batch{Sport: "nba"}); len(got.Fixtures) != 0 {
		t.Fatalf("plain batch kept a game past its stamp: %v", got.Fixtures)
	}
	got := c.batchScheduled(domain.Batch{Sport: "nba"})
	if len(got.Fixtures) != 1 || len(got.Quotes) != 1 {
		t.Fatalf("scheduled batch dropped the game: %+v", got)
	}
	f.Live = true
	c.put("nba", f, nil, now, true)
	if got := c.batchScheduled(domain.Batch{Sport: "nba"}); len(got.Fixtures) != 0 {
		t.Fatalf("scheduled batch kept a live game")
	}
	f.Live, f.Start = false, now.Add(-domain.StartGrace-time.Minute)
	c.put("nba", f, nil, now, true)
	if got := c.batchScheduled(domain.Batch{Sport: "nba"}); len(got.Fixtures) != 0 {
		t.Fatalf("scheduled batch kept a game past the grace")
	}
}
