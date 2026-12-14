package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/journal"
	"context"
	"fmt"
	"testing"
	"time"
)

type failingSink struct{}

func TestInvalidPlayerDoesNotEnterModelOrHideValidMarkets(t *testing.T) {
	now := time.Now()
	b := batch(now)
	for _, name := range []string{"any player", "either player", "Bears defence", ""} {
		q := b.Quotes[0]
		q.Market = "nba_player_points"
		q.Subject = name
		q.Line = domain.Ptr(24.5)
		b.Quotes = append(b.Quotes, q)
	}
	e := New(nil, fair.Default())
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	if ms := e.Markets(now); len(ms) != 1 || ms[0].Key != "match_winner" {
		t.Fatal(ms)
	}
}

func (failingSink) Append(context.Context, []journal.Record) (<-chan error, error) {
	return nil, fmt.Errorf("disk queue full")
}
func batch(now time.Time) domain.Batch {
	f := domain.Fixture{ID: "raw", Sport: "nba", TeamA: "BOS", TeamB: "NYK", NameA: "Boston", NameB: "New York", Start: now.Add(time.Hour)}
	return domain.Batch{Venue: "sportsbet", Sport: "nba", At: now, Fixtures: []domain.Fixture{f}, Quotes: []domain.Quote{{Fixture: f.ID, Market: "match_winner", Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Label: "Boston", Odds: 2.1}, {Label: "New York", Odds: 1.9}}}}}
}
func TestBackpressureDoesNotAdvanceState(t *testing.T) {
	now := time.Now()
	e := New(failingSink{}, fair.Default())
	if err := e.Apply(context.Background(), batch(now)); err == nil {
		t.Fatal("expected failure")
	}
	if len(e.Markets(now)) != 0 {
		t.Fatal("unaccepted update published")
	}
	e.sink = nil
	if err := e.Apply(context.Background(), batch(now)); err != nil {
		t.Fatal(err)
	}
	if len(e.Markets(now)) != 1 {
		t.Fatal("retry skipped")
	}
}
func TestWithdrawPartialAndHorizon(t *testing.T) {
	now := time.Now()
	e := New(nil, fair.Default())
	b := batch(now)
	e.Apply(context.Background(), b)
	b.Quotes = nil
	b.Partial = true
	e.Apply(context.Background(), b)
	if len(e.Markets(now)) != 1 {
		t.Fatal("partial update withdrew book")
	}
	b.Partial = false
	e.Apply(context.Background(), b)
	if len(e.Markets(now)) != 0 {
		t.Fatal("complete snapshot did not withdraw")
	}
	b = batch(now)
	b.Fixtures[0].Start = now.Add(25 * time.Hour)
	e.Apply(context.Background(), b)
	if len(e.Markets(now)) != 0 {
		t.Fatal("outside 24h")
	}
}
func TestSuccessfulDetailWithdrawsOnlyItsFixture(t *testing.T) {
	now := time.Now()
	e := New(nil, fair.Default())
	b := batch(now)
	e.Apply(context.Background(), b)
	b.Quotes = nil
	b.Partial = true
	b.CompleteFixtures = []string{"raw"}
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	if len(e.Markets(now)) != 0 {
		t.Fatal("fresh detail left a pulled market behind")
	}
}

// Exchanges stamp the scheduled slot (7:00pm ET) for a 7:10 tip. Their quotes
// must stay in until the canonical (median) start passes, not their own stamp
// (CHA v CLE, 2026-11-10: Kalshi/Novig/Poly vanished 10 min before tip).
func TestScheduledStampAcceptedUntilCanonicalStart(t *testing.T) {
	now := time.Now()
	apply := func(e *Engine, venue string, at, start time.Time) {
		b := batch(at)
		b.Venue = venue
		b.Fixtures[0].ID = venue + "-raw"
		b.Fixtures[0].Start = start
		b.Quotes[0].Fixture = venue + "-raw"
		if err := e.Apply(context.Background(), b); err != nil {
			t.Fatal(err)
		}
	}
	e := New(nil, fair.Default())
	tip := now.Add(10 * time.Minute)
	apply(e, "sportsbet", now, tip)
	apply(e, "pinnacle", now, tip)
	apply(e, "kalshi", now, now.Add(-time.Minute))
	ms := e.Markets(now)
	if len(ms) != 1 || len(ms[0].Quotes) != 3 || !ms[0].Fixture.Start.Equal(tip) {
		t.Fatal("early-stamped venue dropped before tip", ms)
	}

	e = New(nil, fair.Default())
	tip = now.Add(-time.Minute)
	apply(e, "sportsbet", now.Add(-20*time.Minute), tip)
	apply(e, "pinnacle", now.Add(-20*time.Minute), tip)
	apply(e, "kalshi", now, now.Add(-5*time.Minute))
	for _, m := range e.Markets(now) {
		if _, ok := m.Quotes["kalshi"]; ok {
			t.Fatal("quote accepted after the canonical start", m)
		}
	}
}

// Polymarket's Gamma listing lags the CLOB, so a fresh streamed book prices the
// leg (ask, bid, levels), an empty ask side quotes nothing, and Gamma is only
// the fallback when no fresh book exists.
func TestPolymarketPricedFromStreamedBook(t *testing.T) {
	now := time.Now()
	b := batch(now)
	b.Venue = "polymarket"
	b.Quotes[0].Legs = [3]domain.Leg{
		{Label: "Boston", Odds: 2, Bid: .41, Ask: .5, Ref: "over"},
		{Label: "New York", Odds: 1 / .59, Bid: .5, Ask: .59, Ref: "under"},
	}
	e := New(nil, fair.Default())
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	legs := func(at time.Time) [3]domain.Leg { return e.Markets(at)[0].Quotes["polymarket"].Legs }
	if l := legs(now); l[0].Odds != 2 || l[0].Levels != nil {
		t.Fatal("no book: Gamma price should stand", l)
	}
	e.AttachDepth(context.Background(), []domain.Depth{
		{Venue: "polymarket", Ref: "over", At: now, Bids: [][2]float64{{.01, 100}}, Asks: [][2]float64{{.99, 100}}},
		{Venue: "polymarket", Ref: "under", At: now, Bids: [][2]float64{{.4, 10}}, Asks: [][2]float64{{.6, 20}, {.62, 5}}},
	})
	l := legs(now)
	if l[0].Ask != .99 || l[0].Bid != .01 || l[0].Odds != 1/.99 {
		t.Fatal("stale Gamma ask survived a live book", l[0])
	}
	if l[1].Ask != .6 || l[1].Bid != .4 || len(l[1].Levels) != 2 || l[1].Levels[0].Stake != .6*20 {
		t.Fatal("book not applied", l[1])
	}
	e.AttachDepth(context.Background(), []domain.Depth{{Venue: "polymarket", Ref: "over", At: now.Add(time.Second), Bids: [][2]float64{{.3, 1}}}})
	if l := legs(now.Add(time.Second)); l[0].Odds != 0 || l[0].Ask != 0 || l[0].Bid != .3 {
		t.Fatal("empty ask side must quote nothing", l[0])
	}
	if l := legs(now.Add(2 * time.Minute)); l[1].Odds != 1/.59 || l[1].Levels != nil {
		t.Fatal("stale book should fall back to Gamma", l[1])
	}
}

// Kalshi's listing is polled; depth.KalshiStream's live book prices the leg
// (2026-11-11), sized, and the listing is the fallback once the book ages out.
func TestKalshiPricedFromStreamedBook(t *testing.T) {
	now := time.Now()
	b := batch(now)
	b.Venue = "kalshi"
	b.Quotes[0].Legs = [3]domain.Leg{
		{Label: "Boston", Odds: 2, Bid: .45, Ask: .5, Ref: "KX-T|yes"},
		{Label: "New York", Odds: 1 / .55, Bid: .5, Ask: .55, Ref: "KX-T|no"},
	}
	e := New(nil, fair.Default())
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	e.AttachDepth(context.Background(), []domain.Depth{
		{Venue: "kalshi", Ref: "KX-T|yes", At: now, Bids: [][2]float64{{.46, 300}}, Asks: [][2]float64{{.48, 100}, {.49, 50}}},
		{Venue: "kalshi", Ref: "KX-T|no", At: now, Bids: [][2]float64{{.52, 100}}, Asks: [][2]float64{{.54, 300}}},
	})
	l := e.Markets(now)[0].Quotes["kalshi"].Legs
	if l[0].Ask != .48 || l[0].Bid != .46 || len(l[0].Levels) != 2 || l[0].Levels[0].Stake != .48*100 {
		t.Fatal("yes book not applied", l[0])
	}
	if l[1].Ask != .54 || l[1].Levels[0].Stake != .54*300 {
		t.Fatal("no book not applied", l[1])
	}
	if l := e.Markets(now.Add(2 * time.Minute))[0].Quotes["kalshi"].Legs; l[0].Odds != 2 || l[0].Levels != nil {
		t.Fatal("aged book should fall back to the listing", l[0])
	}
}
