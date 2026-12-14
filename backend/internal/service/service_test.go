package service

import (
	"testing"
	"time"
)

func TestSourceHealthCombinesLeaguesAndRetainsLatestError(t *testing.T) {
	now := time.Now().UTC()
	feeds := []FeedHealth{
		{Venue: "picktheodds", Sport: "nba", Fixtures: 2, Quotes: 10, LastSuccess: now, InFlight: true, DurationMS: 50, LastError: "older", LastErrorAt: now.Add(-time.Hour)},
		{Venue: "picktheodds", Sport: "nfl", Fixtures: 3, Quotes: 20, StaleQuotes: 4, LastSuccess: now.Add(-time.Minute), DurationMS: 100, LastError: "latest", LastErrorAt: now.Add(-time.Minute)},
		{Venue: "bestbook", Sport: "nba"},
	}
	sources := sourceHealth(feeds)
	if len(sources) != 2 || sources[0].Venue != "bestbook" {
		t.Fatalf("sources = %+v", sources)
	}
	h := sources[1]
	if h.Sport != "" || h.Fixtures != 5 || h.Quotes != 30 || h.StaleQuotes != 4 || !h.InFlight || h.DurationMS != 100 || !h.LastSuccess.Equal(now) {
		t.Fatalf("incorrect aggregation: %+v", h)
	}
	if h.LastError != "latest" || !h.LastErrorAt.Equal(now.Add(-time.Minute)) || h.Error != "" {
		t.Fatalf("incorrect last error: %+v", h)
	}
	// Results are independent of map iteration / input order.
	feeds[0], feeds[1] = feeds[1], feeds[0]
	if sourceHealth(feeds)[1].LastError != "latest" {
		t.Fatal("last error depends on league order")
	}
}

func TestSourceInitializationFailureRemainsVisible(t *testing.T) {
	s := New(nil, nil)
	s.ReportSourceError("picktheodds", "catalog unavailable")
	h := sourceHealth([]FeedHealth{s.health["picktheodds"]})[0]
	if h.Venue != "picktheodds" || h.LastError != "catalog unavailable" || h.LastErrorAt.IsZero() || !h.LastSuccess.IsZero() {
		t.Fatalf("missing initialization failure: %+v", h)
	}
}
