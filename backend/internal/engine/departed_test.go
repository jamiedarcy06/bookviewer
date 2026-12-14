package engine

import (
	"bookviewer/internal/fair"
	"context"
	"testing"
	"time"
)

// The live inspector greys out a book that has left a market, with its last
// fetch (user, 2026-11-25: TAB dropped a Jokic steals line and the row just
// vanished). Inspect must keep withdrawn and aged-out books, out of the view.
func TestInspectKeepsDepartedBooks(t *testing.T) {
	ctx := context.Background()
	now := time.Now().Add(-time.Minute)
	e := New(nil, fair.Default())
	sb := batch(now)
	tab := batch(now)
	tab.Venue = "tab"
	tab.Quotes[0].Legs[0].Odds = 2.35
	if err := e.Apply(ctx, sb); err != nil {
		t.Fatal(err)
	}
	if err := e.Apply(ctx, tab); err != nil {
		t.Fatal(err)
	}
	id := e.Markets(now)[0].ID
	if _, dep, ok := e.Inspect(id, now); !ok || len(dep) != 0 {
		t.Fatalf("nothing departed yet: %v %+v", ok, dep)
	}

	// TAB's next full fetch no longer carries the market: withdrawn.
	later := now.Add(10 * time.Second)
	empty := batch(later)
	empty.Venue = "tab"
	empty.Quotes = nil
	if err := e.Apply(ctx, empty); err != nil {
		t.Fatal(err)
	}
	m, dep, ok := e.Inspect(id, later)
	if !ok {
		t.Fatal("market lost")
	}
	if _, live := m.Quotes["tab"]; live {
		t.Fatal("a withdrawn book is still in the view (would price a fair / EV)")
	}
	if len(dep) != 1 || dep[0].Venue != "tab" || dep[0].How != "withdrawn" || !dep[0].Quote.Observed.Equal(now) || !dep[0].GoneAt.Equal(later) || dep[0].Quote.Legs[0].Odds != 2.35 {
		t.Fatalf("departed: %+v", dep)
	}

	// Every book gone: the market still inspects, all departed.
	empty.Venue = "sportsbet"
	if err := e.Apply(ctx, empty); err != nil {
		t.Fatal(err)
	}
	if len(e.Markets(later)) != 0 {
		t.Fatal("withdrawn market still on the board")
	}
	m, dep, ok = e.Inspect(id, later)
	if !ok || len(m.Quotes) != 0 || len(dep) != 2 || m.Fixture.NameA != "Boston" {
		t.Fatalf("all-withdrawn market: %v %+v %+v", ok, m, dep)
	}

	// TAB comes back: live again, no longer departed.
	back := batch(later.Add(time.Second))
	back.Venue = "tab"
	if err := e.Apply(ctx, back); err != nil {
		t.Fatal(err)
	}
	m, dep, ok = e.Inspect(id, later.Add(time.Second))
	if _, live := m.Quotes["tab"]; !ok || !live || len(dep) != 1 || dep[0].Venue != "sportsbet" {
		t.Fatalf("returning book: %+v %+v", m.Quotes, dep)
	}

	// A feed that stops refreshing: aged out of the view, departed as stale.
	stale := later.Add(time.Second).Add(e.config.MaxAge + time.Minute)
	m, dep, ok = e.Inspect(id, stale)
	if !ok || len(m.Quotes) != 0 {
		t.Fatalf("stale view: %v %+v", ok, m.Quotes)
	}
	found := false
	for _, d := range dep {
		if d.Venue == "tab" && d.How == "stale" {
			found = true
		}
	}
	if !found {
		t.Fatalf("aged-out book not departed: %+v", dep)
	}

	// Pruned with the fixture once it starts.
	e.Prune(now.Add(2 * time.Hour))
	if _, _, ok := e.Inspect(id, now.Add(2*time.Hour)); ok {
		t.Fatal("started fixture still inspects")
	}
}
