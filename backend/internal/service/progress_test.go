package service

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"bookviewer/internal/feeds"
	"bookviewer/internal/journal"
	"context"
	"testing"
	"time"
)

type progressingFeed struct {
	batch     domain.Batch
	published chan error
}

func (*progressingFeed) Name() string { return "sportsbet" }
func (*progressingFeed) Fetch(context.Context, string) (domain.Batch, error) {
	panic("progress collector called through blocking Fetch")
}
func (c *progressingFeed) FetchWithProgress(ctx context.Context, sport string, publish func(domain.Batch) error) (domain.Batch, error) {
	err := publish(c.batch)
	c.published <- err
	<-ctx.Done()
	return c.batch, ctx.Err()
}

func TestProgressReadReachesEngineBeforeSweepEndsWithoutWithdrawals(t *testing.T) {
	w, err := journal.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close(context.Background())
	e := engine.New(w, fair.Default())
	now := time.Now().UTC()
	f := domain.Fixture{ID: "game", Sport: "nba", TeamA: "CHA", TeamB: "MEM", NameA: "Charlotte Hornets", NameB: "Memphis Grizzlies", Start: now.Add(time.Hour)}
	quote := func(key string, odds float64) domain.Quote {
		return domain.Quote{Fixture: f.ID, Market: key, Line: domain.Ptr(55.5), Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Label: "Over 55.5", Odds: odds}, {Label: "Under 55.5", Odds: 1.9}}}
	}
	initial := domain.Batch{Venue: "sportsbet", Sport: "nba", At: now, Fixtures: []domain.Fixture{f}, Quotes: []domain.Quote{quote("nba_q1_total_points", 1.9), quote("nba_q4_total_points", 1.9)}}
	if err = e.Apply(context.Background(), initial); err != nil {
		t.Fatal(err)
	}
	// Even a collector wrongly declaring progress complete cannot withdraw Q4.
	update := initial
	update.Quotes = []domain.Quote{quote("nba_q1_total_points", 2.1)}
	update.CompleteFixtures = []string{f.ID}
	c := &progressingFeed{batch: update, published: make(chan error, 1)}
	s := New(e, w)
	ctx, cancel := context.WithCancel(context.Background())
	defer func() { cancel(); s.Wait() }()
	s.Start(ctx, []feeds.Collector{c}, []string{"nba"}, time.Hour)
	select {
	case err := <-c.published:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("partial read waited for Fetch to finish")
	}
	keys := map[string]domain.Market{}
	for _, m := range e.DisplayMarkets(time.Now()) {
		keys[m.Key] = m
	}
	if len(keys) != 2 || keys["nba_q1_total_points"].Quotes["sportsbet"].Legs[0].Odds != 2.1 {
		t.Fatalf("progress missing or withdrew untouched Q4: %+v", keys)
	}
}
