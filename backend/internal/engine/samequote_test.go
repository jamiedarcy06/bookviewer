package engine

import (
	"bookviewer/internal/domain"
	"math/rand"
	"reflect"
	"testing"
	"time"
)

// sameQuote is a hand-written DeepEqual: a field added to any of these types
// must be compared there, then counted here.
func TestSameQuoteCoversEveryField(t *testing.T) {
	for typ, n := range map[reflect.Type]int{
		reflect.TypeOf(domain.Quote{}):     9,
		reflect.TypeOf(domain.Leg{}):       15,
		reflect.TypeOf(domain.BookPrice{}): 3,
		reflect.TypeOf(domain.Level{}):     2,
	} {
		if typ.NumField() != n {
			t.Errorf("%s has %d fields, sameQuote was written for %d: compare the new field in sameQuote/sameLeg", typ, typ.NumField(), n)
		}
	}
}

func TestSameQuoteMatchesDeepEqual(t *testing.T) {
	r := rand.New(rand.NewSource(1))
	t0 := time.Date(2026, 11, 27, 10, 0, 0, 0, time.UTC)
	pick := func() domain.Quote {
		q := domain.Quote{Fixture: "f", Market: "m", Observed: t0.Add(time.Duration(r.Intn(3)) * time.Second)}
		if r.Intn(4) == 0 {
			q.Subject = "s"
		}
		if r.Intn(3) == 0 {
			q.Line = domain.Ptr(float64(r.Intn(2)) + .5)
		}
		q.Stale, q.EVEligible = r.Intn(5) == 0, r.Intn(2) == 0
		if r.Intn(5) == 0 {
			q.Feed = "pto"
		}
		for i := 0; i < 2; i++ {
			l := &q.Legs[i]
			l.Label, l.Odds = "A", 1.9+.1*float64(r.Intn(2))
			if r.Intn(4) == 0 {
				l.Bid, l.Ask = .4, .5+.01*float64(r.Intn(2))
			}
			switch r.Intn(4) {
			case 1:
				l.Levels = []domain.Level{}
			case 2:
				l.Levels = []domain.Level{{Odds: 2, Stake: float64(r.Intn(2))}}
			}
			switch r.Intn(4) {
			case 1:
				l.ViaBooks = []domain.BookPrice{}
			case 2:
				l.ViaBooks = []domain.BookPrice{{Book: "dk", Odds: 2, Since: t0.Add(time.Duration(r.Intn(2)) * time.Second)}}
			}
			if r.Intn(4) == 0 {
				l.Limit = domain.Ptr(float64(r.Intn(2)))
			}
			if r.Intn(4) == 0 {
				l.SourceAt = t0.Add(time.Duration(r.Intn(2)) * time.Second)
			}
			if r.Intn(4) == 0 {
				l.DepthAt = t0.Add(time.Duration(r.Intn(2)) * time.Second)
			}
			l.Delayed = r.Intn(6) == 0
			l.Ref = []string{"", "x"}[r.Intn(2)]
			l.Via = []string{"", "v"}[r.Intn(2)]
			l.DepthVia = []string{"", "book"}[r.Intn(2)]
			l.VenueMarket = []string{"", "vm"}[r.Intn(2)]
			l.VenueSelection = []string{"", "vs"}[r.Intn(2)]
		}
		return q
	}
	same, diff := 0, 0
	for i := 0; i < 200000; i++ {
		a := pick()
		b := a
		if r.Intn(2) == 0 {
			b = pick()
		} else {
			// deep copy with fresh slices/pointers, then maybe one tweak
			for j := range b.Legs {
				if a.Legs[j].Levels != nil {
					b.Legs[j].Levels = append([]domain.Level{}, a.Legs[j].Levels...)
				}
				if a.Legs[j].ViaBooks != nil {
					b.Legs[j].ViaBooks = append([]domain.BookPrice{}, a.Legs[j].ViaBooks...)
				}
				if a.Legs[j].Limit != nil {
					b.Legs[j].Limit = domain.Ptr(*a.Legs[j].Limit)
				}
			}
			if a.Line != nil {
				b.Line = domain.Ptr(*a.Line)
			}
			b.Observed = t0.Add(time.Hour)
		}
		x, y := a, b
		x.Observed, y.Observed = time.Time{}, time.Time{}
		want := reflect.DeepEqual(x, y)
		if got := sameQuote(a, b); got != want {
			t.Fatalf("sameQuote=%v DeepEqual=%v\n%+v\n%+v", got, want, a, b)
		}
		if want {
			same++
		} else {
			diff++
		}
	}
	if same < 1000 || diff < 1000 {
		t.Fatal("weak coverage", same, diff)
	}
}
