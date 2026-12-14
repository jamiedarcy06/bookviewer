package engine

import (
	"context"
	"reflect"
	"testing"
	"time"

	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
)

// Views share a stored quote map when nothing in it changes (marketView), so
// a stored map must never be written afterwards: a view handed out before a
// later Apply (the board, the memo, a depth loop) must not change under its
// reader.
func TestSharedViewIsNotMutatedByLaterApply(t *testing.T) {
	now := time.Now()
	e := New(nil, fair.Default())
	b := batch(now)
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	before := e.Markets(now)
	if len(before) != 1 {
		t.Fatal(before)
	}
	id := before[0].ID
	if reflect.ValueOf(before[0].Quotes).UnsafePointer() != reflect.ValueOf(e.markets[id].Quotes).UnsafePointer() {
		t.Fatal("an unchanged view should share the stored quote map")
	}
	snapshot := map[string]domain.Quote{}
	for v, q := range before[0].Quotes {
		snapshot[v] = q
	}
	// Another book joins, then the first is repriced, then withdrawn.
	b2 := batch(now)
	b2.Venue = "tab"
	if err := e.Apply(context.Background(), b2); err != nil {
		t.Fatal(err)
	}
	b.Quotes[0].Legs[0].Odds = 2.3
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	b.Quotes = nil
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(before[0].Quotes, snapshot) {
		t.Fatalf("view changed under its reader: %v", before[0].Quotes)
	}
	after := e.Markets(now)
	if len(after) != 1 || len(after[0].Quotes) != 1 || after[0].Quotes["tab"].Legs[0].Odds != 2.1 {
		t.Fatalf("after: %+v", after)
	}
}

// A view that changes a quote (stale display, depth) copies, and its copy
// matches the unshared path exactly.
func TestChangedViewCopies(t *testing.T) {
	now := time.Now()
	e := New(nil, fair.Default())
	b := batch(now.Add(-time.Hour)) // observed an hour ago: stale
	b.Fixtures[0].Start = now.Add(time.Hour)
	if err := e.Apply(context.Background(), b); err != nil {
		t.Fatal(err)
	}
	for _, m := range e.markets {
		v, ok := e.marketView(m, now, false)
		if ok || len(v.Quotes) != 0 {
			t.Fatalf("stale quote shown: %+v", v)
		}
		if reflect.ValueOf(v.Quotes).UnsafePointer() == reflect.ValueOf(m.Quotes).UnsafePointer() {
			t.Fatal("a filtered view must not share the stored map")
		}
	}
}
