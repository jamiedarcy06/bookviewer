package research

import (
	"bookviewer/internal/domain"
	"math/rand"
	"reflect"
	"testing"
	"time"
)

func TestFastShapeMatchesDomain(t *testing.T) {
	if got := shapeOf(reflect.TypeOf(domain.Market{})); got != fastShape {
		t.Fatalf("domain.Market's hashed shape changed; update fastMarketHash and fastShape.\n got: %s\nwant: %s", got, fastShape)
	}
}

func randomMarket(r *rand.Rand) domain.Market {
	str := func() string {
		n := r.Intn(12)
		b := make([]byte, n)
		for i := range b {
			b[i] = byte('a' + r.Intn(26))
		}
		return string(b)
	}
	fp := func() *float64 {
		if r.Intn(2) == 0 {
			return nil
		}
		v := r.NormFloat64()
		return &v
	}
	tm := func() time.Time {
		if r.Intn(3) == 0 {
			return time.Time{}
		}
		loc := time.UTC
		if r.Intn(2) == 0 {
			loc = time.FixedZone("x", 11*3600)
		}
		return time.Unix(1794700000+int64(r.Intn(100000)), int64(r.Intn(1e9))).In(loc)
	}
	m := domain.Market{ID: str(), Key: str(), Subject: str(), Line: fp(),
		Fixture: domain.Fixture{ID: str(), Sport: str(), TeamA: str(), TeamB: str(), NameA: str(), NameB: str(), Start: tm(), Live: r.Intn(2) == 0}}
	switch r.Intn(4) {
	case 0:
		m.Quotes = nil
	case 1:
		m.Quotes = map[string]domain.Quote{}
	default:
		m.Quotes = map[string]domain.Quote{}
		for n := r.Intn(8); n >= 0; n-- {
			q := domain.Quote{Stale: r.Intn(2) == 0, Fixture: str(), Market: str(), Subject: str(), Line: fp(),
				EVEligible: r.Intn(2) == 0, Observed: tm(), Feed: str()}
			for i := range q.Legs[:2] {
				l := domain.Leg{SourceAt: tm(), Delayed: r.Intn(2) == 0, Label: str(), Odds: r.Float64() * 5, Bid: r.Float64(), Ask: r.Float64(),
					Limit: fp(), Ref: str(), Via: str(), DepthAt: tm(), DepthVia: str(), VenueMarket: str(), VenueSelection: str()}
				switch r.Intn(3) {
				case 1:
					l.ViaBooks = []domain.BookPrice{}
				case 2:
					for k := r.Intn(5); k >= 0; k-- {
						l.ViaBooks = append(l.ViaBooks, domain.BookPrice{Book: str(), Odds: r.Float64() * 4, Since: tm()})
					}
				}
				switch r.Intn(3) {
				case 1:
					l.Levels = []domain.Level{}
				case 2:
					for k := r.Intn(5); k >= 0; k-- {
						l.Levels = append(l.Levels, domain.Level{Odds: r.Float64() * 4, Stake: r.Float64() * 1000})
					}
				}
				q.Legs[i] = l
			}
			m.Quotes[str()] = q
		}
	}
	return m
}

func TestFastMarketHash(t *testing.T) {
	r := rand.New(rand.NewSource(1))
	for i := 0; i < 20000; i++ {
		m := randomMarket(r)
		want, _ := reflectMarketHash(m)
		if got := fastMarketHash(&m); got != want {
			t.Fatalf("market %d: fast %s != reflect %s", i, got, want)
		}
	}
}

func BenchmarkMarketHash(b *testing.B) {
	r := rand.New(rand.NewSource(2))
	ms := make([]domain.Market, 256)
	for i := range ms {
		ms[i] = randomMarket(r)
	}
	b.Run("reflect", func(b *testing.B) {
		for i := 0; i < b.N; i++ {
			reflectMarketHash(ms[i%len(ms)])
		}
	})
	b.Run("fast", func(b *testing.B) {
		for i := 0; i < b.N; i++ {
			fastMarketHash(&ms[i%len(ms)])
		}
	})
}
