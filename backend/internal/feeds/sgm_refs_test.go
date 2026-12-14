package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/sgm"
	"strings"
	"testing"
	"time"
)

// Pricing ids go to the sgm registry and never reach the engine/journal; the
// pricer finds them again from the engine's (canonical-fixture) copy.
func TestSGMHarvestStripsAndRegisters(t *testing.T) {
	f := domain.Fixture{ID: "venue-event-1", Sport: "nba", TeamA: "PHI", TeamB: "TOR", NameA: "Philadelphia 76ers", NameB: "Toronto Raptors", Start: time.Now().Add(time.Hour)}
	over := sgmRef(located(priceLeg("x", 1.9), "Total", "Over 221.5"), "mkt-1", "ent-over")
	under := sgmRef(located(priceLeg("x", 1.9), "Total", "Under 221.5"), "mkt-1", "ent-under")
	q := total(f, "nba_total_points", "", 221.5, over, under, time.Now())
	var c cardCache
	c.chooseLimit("ladbrokes", "nba", []domain.Fixture{f}, 8, 2)
	c.put("nba", f, []domain.Quote{q}, time.Now(), true)
	b := c.batch(domain.Batch{Sport: "nba"})
	if len(b.Quotes) != 1 {
		t.Fatalf("quotes = %d", len(b.Quotes))
	}
	for _, l := range b.Quotes[0].Legs {
		if strings.HasPrefix(l.Ref, sgmRefPrefix) {
			t.Fatalf("pricing ref leaked into the quote: %q", l.Ref)
		}
	}
	// The engine rewrites the fixture id to its canonical one; teams survive.
	canon := f
	canon.ID = "canonical"
	got := b.Quotes[0]
	got.Fixture = canon.ID
	ref, ok := sgm.Default.Leg(sgm.LegKey("ladbrokes", canon, got, 1, got.Legs[1]))
	if !ok || ref != "mkt-1|ent-under" {
		t.Fatalf("under ref = %q, %v", ref, ok)
	}
	if ev, ok := sgm.Default.Event("ladbrokes", canon); !ok || ev != "venue-event-1" {
		t.Fatalf("event = %q, %v", ev, ok)
	}
	// A missing id part leaves the leg without a ref rather than a broken one.
	if l := sgmRef(priceLeg("x", 2), "a", ""); l.Ref != "" {
		t.Fatalf("partial ref set: %q", l.Ref)
	}
}

// Venues without a pricer keep their legs untouched (e.g. an exchange's own
// order-book refs).
func TestSGMHarvestIgnoresOtherVenues(t *testing.T) {
	f := domain.Fixture{ID: "e", Sport: "nba", TeamA: "PHI", TeamB: "TOR"}
	q := domain.Quote{Fixture: "e", Market: "match_winner", Legs: [3]domain.Leg{{Ref: "tok|long"}, {Ref: "tok|short"}}}
	out := sgmHarvest("polymarket_us", f, []domain.Quote{q})
	if out[0].Legs[0].Ref != "tok|long" {
		t.Fatal("non-AU ref was touched")
	}
}
