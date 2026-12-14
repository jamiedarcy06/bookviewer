package engine

import (
	"bookviewer/internal/fair"
	"context"
	"testing"
	"time"
)

func TestUnabatedOldSnapshotsVisibleButNeverPriced(t *testing.T) {
	now := time.Now()
	e := New(nil, fair.Default())
	b := batch(now)
	b.Venue, b.Feed = "polymarket_us", "unabated"
	b.Quotes[0].Observed = now.Add(-10 * time.Minute)
	for i := range b.Quotes[0].Legs {
		b.Quotes[0].Legs[i].Via = "Unabated"
	}
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	if len(e.Markets(now)) != 0 || len(e.Opportunities(now, -1)) != 0 {
		t.Fatal("stale quote entered pricing")
	}
	ms := e.DisplayMarkets(now)
	if len(ms) != 1 || !ms[0].Quotes["polymarket_us"].Stale {
		t.Fatal("snapshot not visibly stale", ms)
	}
	if !ms[0].Quotes["polymarket_us"].Observed.Equal(now.Add(-10 * time.Minute)) {
		t.Fatal("old quote retimestamped")
	}
	if _, ok := e.Detail(ms[0].ID, now); !ok {
		t.Fatal("stale quote cannot be inspected")
	}
	b.Quotes = nil
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	if len(e.DisplayMarkets(now)) != 0 {
		t.Fatal("withdrawn snapshot remained visible")
	}
}

func odds(e *Engine, venue string, now time.Time) float64 {
	for _, m := range e.DisplayMarkets(now) {
		if q, ok := m.Quotes[venue]; ok {
			return q.Legs[0].Odds
		}
	}
	return 0
}

// No feed may overwrite a slot with an older price, whichever feeds share it.
func TestRelaysNeverOverwriteNewerQuotes(t *testing.T) {
	now := time.Now()
	ctx := context.Background()
	e := New(nil, fair.Default())
	direct := batch(now)
	direct.Venue = "draftkings"
	direct.Quotes[0].Legs[0].Odds = 2.2
	if err := e.Apply(ctx, direct); err != nil {
		t.Fatal(err)
	}
	relay := batch(now.Add(time.Second))
	relay.Venue, relay.Feed, relay.Partial = "draftkings", "picktheodds", true
	relay.CompleteFixtures = []string{"raw"}
	relay.Quotes[0].Observed = now.Add(time.Second)
	for i := range relay.Quotes[0].Legs {
		relay.Quotes[0].Legs[i].SourceAt = now.Add(-3 * time.Minute)
	}
	if err := e.Apply(ctx, relay); err != nil {
		t.Fatal(err)
	}
	if odds(e, "draftkings", now) != 2.2 {
		t.Fatal("relay replaced a fresh direct quote")
	}
	// A relay's complete-fixture withdrawal can't remove the direct quote.
	relay.Quotes = nil
	relay.At = now.Add(2 * time.Second)
	if err := e.Apply(ctx, relay); err != nil {
		t.Fatal(err)
	}
	if odds(e, "draftkings", now) != 2.2 {
		t.Fatal("relay withdrew the direct feed's quote")
	}
	// Same feed, out-of-order delivery is refused.
	late := batch(now.Add(-time.Minute))
	late.Venue = "draftkings"
	late.Quotes[0].Legs[0].Odds = 2.4
	if err := e.Apply(ctx, late); err != nil {
		t.Fatal(err)
	}
	if odds(e, "draftkings", now) != 2.2 {
		t.Fatal("older delivery overwrote newer")
	}

	// Two relays on one slot: the newer PRICE wins, not the newer heartbeat.
	e = New(nil, fair.Default())
	a := batch(now)
	a.Venue, a.Feed = "fanduel", "unabated"
	a.Quotes[0].Legs[0].Odds = 2.3
	for i := range a.Quotes[0].Legs {
		a.Quotes[0].Legs[i].SourceAt = now.Add(-30 * time.Second)
	}
	if err := e.Apply(ctx, a); err != nil {
		t.Fatal(err)
	}
	b := batch(now.Add(time.Second))
	b.Venue, b.Feed = "fanduel", "picktheodds"
	b.Quotes[0].Observed = now.Add(time.Second)
	b.Quotes[0].Legs[0].Odds = 2.0
	for i := range b.Quotes[0].Legs {
		b.Quotes[0].Legs[i].SourceAt = now.Add(-4 * time.Minute)
	}
	if err := e.Apply(ctx, b); err != nil {
		t.Fatal(err)
	}
	if odds(e, "fanduel", now) != 2.3 {
		t.Fatal("older relayed price overwrote a newer one")
	}
	for i := range b.Quotes[0].Legs {
		b.Quotes[0].Legs[i].SourceAt = now
	}
	b.At = now.Add(2 * time.Second)
	b.Quotes[0].Observed = b.At
	if err := e.Apply(ctx, b); err != nil {
		t.Fatal(err)
	}
	if odds(e, "fanduel", now) != 2.0 {
		t.Fatal("newer relayed price refused")
	}
	if q := e.DisplayMarkets(now)[0].Quotes["fanduel"]; q.Feed != "picktheodds" {
		t.Fatal("quote does not name its feed", q.Feed)
	}
}
