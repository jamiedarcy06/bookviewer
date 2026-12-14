package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"context"
	"testing"
	"time"
)

// A PickTheOdds-relayed Poly US quote carries no slug: it borrows the one an
// earlier relay (Unabated) or the slug resolver supplied, and a book read
// after its price replaces that price and supplies depth. An older book never
// overrides a newer relayed price.
func TestPolyUSRelayBorrowsRefAndNewerBookPrices(t *testing.T) {
	now := time.Now().Add(-time.Minute)
	f := domain.Fixture{ID: "raw", Sport: "nba", TeamA: "NYK", TeamB: "ORL", NameA: "New York", NameB: "Orlando", Start: now.Add(2 * time.Hour)}
	quote := func(feed string, at time.Time, over float64, ref bool) domain.Batch {
		legs := [3]domain.Leg{{Label: "franz wagner Over 9.5", Odds: over, SourceAt: at}, {Label: "franz wagner Under 9.5", Odds: 1.15, SourceAt: at}}
		if ref {
			legs[0].Ref, legs[1].Ref = "fw-reb-9|long", "fw-reb-9|short"
		}
		q := domain.Quote{Fixture: f.ID, Market: "nba_player_rebounds", Subject: "franz wagner", Line: domain.Ptr(9.5), Legs: legs, EVEligible: true, Observed: at}
		return domain.Batch{Venue: "polymarket_us", Feed: feed, Sport: "nba", At: at, Fixtures: []domain.Fixture{f}, Quotes: []domain.Quote{q}}
	}
	e := New(nil, fair.Default())
	ctx := context.Background()
	if err := e.Apply(ctx, quote("unabated", now, 5.29, true)); err != nil {
		t.Fatal(err)
	}
	if err := e.Apply(ctx, quote("picktheodds", now.Add(10*time.Second), 5.45, false)); err != nil {
		t.Fatal(err)
	}
	leg := func(at time.Time) domain.Leg {
		ms := e.Markets(at)
		if len(ms) != 1 {
			t.Fatalf("markets %+v", ms)
		}
		return ms[0].Quotes["polymarket_us"].Legs[0]
	}
	if l := leg(now.Add(20 * time.Second)); l.Ref != "fw-reb-9|long" || l.Odds != 5.45 || l.Levels != nil {
		t.Fatalf("relay leg %+v", l)
	}
	// Book read before the relayed price: the relay's price stands.
	e.AttachDepth(ctx, []domain.Depth{{Venue: "polymarket_us", Ref: "fw-reb-9|long", At: now.Add(5 * time.Second), Asks: [][2]float64{{0.19, 500}}}})
	if l := leg(now.Add(20 * time.Second)); l.Odds != 5.45 {
		t.Fatalf("older book overrode %+v", l)
	}
	// Book read after it: the book is the price and the depth.
	e.AttachDepth(ctx, []domain.Depth{{Venue: "polymarket_us", Ref: "fw-reb-9|long", At: now.Add(15 * time.Second), Bids: [][2]float64{{0.15, 100}}, Asks: [][2]float64{{0.2, 300}, {0.21, 50}}}})
	l := leg(now.Add(20 * time.Second))
	if l.Odds != 5 || l.Bid != .15 || l.Ask != .2 || len(l.Levels) != 2 || l.Levels[0].Stake != 60 || l.DepthVia != "book" {
		t.Fatalf("book leg %+v", l)
	}
	// Learnt refs (the resolver) fill a market no relay ever gave a slug.
	q := quote("", now, 4, true).Quotes[0]
	q.Fixture, q.Line = "", domain.Ptr(10.5)
	q.Legs[0].Label, q.Legs[1].Label = "franz wagner Over 10.5", "franz wagner Under 10.5"
	q.Legs[0].Ref, q.Legs[1].Ref = "fw-reb-10|long", "fw-reb-10|short"
	for id := range e.fixtures {
		q.Fixture = id
	}
	if n := e.LearnRefs("polymarket_us", []domain.Quote{q}); n != 2 {
		t.Fatalf("learnt %d", n)
	}
	if e.MissingRef("polymarket_us", q.Identity(), domain.Quote{Legs: [3]domain.Leg{{Label: "franz wagner Over 10.5"}, {Label: "franz wagner Under 10.5"}}}) {
		t.Fatal("learnt ref still missing")
	}
}
