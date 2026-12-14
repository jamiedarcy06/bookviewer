package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"context"
	"encoding/json"
	"math/rand"
	"sort"
	"testing"
	"time"
)

// The memoised board must equal pricing every market from scratch, pass after
// pass, across deliveries, withdrawals, depth books, refs, prunes and time
// crossing every freshness / depth / start threshold.
func TestBoardViewMatchesFullRecompute(t *testing.T) {
	js := func(v any) string { b, _ := json.Marshal(v); return string(b) }
	reused, nrows, depthViews := 0, 0, 0
	for seed := int64(0); seed < 120; seed++ {
		r := rand.New(rand.NewSource(seed))
		base := time.Now().Add(-3 * time.Hour).Truncate(time.Second)
		now := base
		e := New(nil, fair.Default())
		fx := []domain.Fixture{
			{ID: "f1", Sport: "nba", TeamA: "BOS", TeamB: "NYK", NameA: "Boston", NameB: "New York", Start: base.Add(25 * time.Minute)},
			{ID: "f2", Sport: "nba", TeamA: "LAL", TeamB: "GSW", NameA: "Lakers", NameB: "Warriors", Start: base.Add(90 * time.Minute)},
		}
		venues := []string{"pinnacle", "sportsbet", "polymarket", "kalshi", "polymarket_us", "betfair"}
		var ids []string
		for step := 0; step < 80; step++ {
			switch r.Intn(10) {
			case 0:
				now = now.Add(time.Duration(4+r.Intn(3)) * time.Minute)
			default:
				now = now.Add(time.Duration(r.Intn(70)) * time.Second)
			}
			if now.After(base.Add(2 * time.Hour)) {
				break
			}
			switch r.Intn(4) {
			case 0: // depth books, sometimes stamped a moment ahead
				var ds []domain.Depth
				for _, v := range []string{"polymarket", "kalshi", "polymarket_us"} {
					if r.Intn(2) == 0 {
						continue
					}
					at := now.Add(-time.Duration(r.Intn(200)) * time.Second)
					if r.Intn(5) == 0 {
						at = now.Add(2 * time.Second)
					}
					p := .45 + .01*float64(r.Intn(5))
					ds = append(ds, domain.Depth{Venue: v, Ref: []string{"tokA", "tokB", "pu|long"}[r.Intn(3)], At: at, Bids: [][2]float64{{p - .02, 100}}, Asks: [][2]float64{{p, float64(50 + r.Intn(3))}}})
				}
				_ = e.AttachDepth(context.Background(), ds)
			case 1: // learn a Poly US ref
				if len(ids) > 0 {
					m := e.markets[ids[r.Intn(len(ids))]]
					if m.ID != "" {
						q := domain.Quote{Fixture: m.Fixture.ID, Market: m.Key, Subject: m.Subject, Line: m.Line, Legs: [3]domain.Leg{{Label: "A", Ref: "pu|long"}, {Label: "B", Ref: "pu|short"}}}
						e.LearnRefs("polymarket_us", []domain.Quote{q})
					}
				}
			default:
				v := venues[r.Intn(len(venues))]
				b := domain.Batch{Venue: v, Sport: "nba", At: now, Partial: r.Intn(3) == 0}
				for _, f := range fx {
					if f.Start.After(now) {
						f.Start = f.Start.Add(time.Duration(r.Intn(3)-1) * time.Minute)
						b.Fixtures = append(b.Fixtures, f)
					}
				}
				if len(b.Fixtures) == 0 {
					continue
				}
				for i := r.Intn(7); i > 0; i-- {
					f := b.Fixtures[r.Intn(len(b.Fixtures))]
					q := domain.Quote{Fixture: f.ID, Market: "match_winner", EVEligible: true, Observed: now.Add(time.Duration(r.Intn(40)-35) * time.Second)}
					if r.Intn(2) == 0 {
						q.Market, q.Line = "nba_total_points", domain.Ptr(220.5)
					}
					pa := 1.85 + .05*float64(r.Intn(5))
					q.Legs = [3]domain.Leg{{Label: "A", Odds: pa}, {Label: "B", Odds: 1 / (1.06 - 1/pa)}}
					switch v {
					case "polymarket", "kalshi":
						q.Legs[0].Ref, q.Legs[1].Ref = "tokA", "tokB"
						q.Legs[0].Ask, q.Legs[0].Bid = 1/pa, 1/pa-.02
					case "polymarket_us":
						if r.Intn(2) == 0 {
							q.Legs[0].Ref = "pu|long"
						}
					}
					b.Quotes = append(b.Quotes, q)
				}
				_ = e.Apply(context.Background(), b)
				for id := range e.markets {
					ids = append(ids, id)
				}
			}
			if r.Intn(12) == 0 {
				e.Prune(now)
			}
			got, rows := e.BoardView(now)
			sort.Slice(rows, func(i, j int) bool {
				if rows[i].EV == rows[j].EV {
					return rows[i].ID < rows[j].ID
				}
				return rows[i].EV > rows[j].EV
			})
			if want := e.Markets(now); js(got) != js(want) {
				t.Fatalf("seed %d step %d: markets differ\n%s\n%s", seed, step, js(got), js(want))
			}
			if want := e.Opportunities(now, 0); js(rows) != js(want) {
				t.Fatalf("seed %d step %d: rows differ\n%s\n%s", seed, step, js(rows), js(want))
			}
			h, _ := e.MemoStats()
			reused += h
			nrows += len(rows)
			for _, m := range got {
				for _, q := range m.Quotes {
					if !q.Legs[0].DepthAt.IsZero() {
						depthViews++
					}
				}
			}
		}
	}
	if reused == 0 || nrows == 0 || depthViews == 0 {
		t.Fatal("weak coverage", reused, nrows, depthViews)
	}
	t.Log("reused", reused, "rows", nrows, "depth views", depthViews)
}
