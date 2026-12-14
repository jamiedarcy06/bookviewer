package depth

import (
	"bookviewer/internal/board"
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/feeds"
	"bookviewer/internal/focus"
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type Stats struct {
	Candidates        int       `json:"candidates"`
	Hot               int       `json:"hot"`
	HotNeverRead      int       `json:"hot_never_read"`
	Closing           int       `json:"closing"`
	ClosingNeverRead  int       `json:"closing_never_read"`
	NeverRead         int       `json:"never_read"`
	Requests          int       `json:"requests"`
	Errors            int       `json:"errors"`
	LastError         string    `json:"last_error,omitempty"`
	LastSuccess       time.Time `json:"last_success"`
	OldestHotSeconds  float64   `json:"oldest_hot_seconds"`
	CapacityPerMinute int       `json:"capacity_per_minute"`
	SlugLookups       int       `json:"slug_lookups,omitempty"`
	SlugsLearnt       int       `json:"slugs_learnt,omitempty"`
}
type Manager struct {
	Engine     *engine.Engine
	Schedulers map[string]*transport.Scheduler
	mu         sync.RWMutex
	stats      map[string]Stats
	wg         sync.WaitGroup
}
type candidate struct {
	market  string
	refs    map[string]bool
	hot     bool
	closing bool
	inspect bool
	read    time.Time
}

func New(e *engine.Engine, sch map[string]*transport.Scheduler) *Manager {
	return &Manager{Engine: e, Schedulers: sch, stats: map[string]Stats{}}
}
func (m *Manager) Status() map[string]Stats {
	m.mu.RLock()
	defer m.mu.RUnlock()
	out := map[string]Stats{}
	for k, v := range m.stats {
		out[k] = v
	}
	return out
}
func (m *Manager) Start(ctx context.Context) {
	for _, v := range []string{"kalshi", "polymarket_us"} {
		if m.Schedulers[v] == nil {
			continue
		}
		m.wg.Add(1)
		go func(v string) { defer m.wg.Done(); m.loop(ctx, v) }(v)
	}
}
func (m *Manager) Wait() { m.wg.Wait() }

// Poly US: one book read per polyUSEvery, each +EV market's book re-read after
// polyUSBookRefresh (engine.polyUSBookFresh keeps it usable a bit longer).
//
// A market open in the inspector (focus.Inspect) jumps the queue on every
// turn and is re-read every inspectRefresh, +EV or not: with ~140 +EV markets
// against 30 reads a minute, the one being looked at could otherwise wait
// many minutes for its book (HUL 1H Over 0.5, 2026-11-29: inspector open, no
// Poly US depth).
const (
	polyUSEvery       = 2 * time.Second
	polyUSBookRefresh = time.Minute
	polyUSSlugRetry   = 5 * time.Minute
	inspectRefresh    = 10 * time.Second
	// readMemory: how long a market's last read is remembered after it leaves
	// the candidate set. Forgotten at once, a market flickering in and out of
	// +EV came back "never read" and outranked every market read once, which
	// then starved (oldest hot read 47 min and climbing, 2026-11-29).
	readMemory = 30 * time.Minute
)

// resolveSlugs looks up Poly US market slugs for +EV fixtures whose relayed
// legs carry none (PickTheOdds), at most once per polyUSSlugRetry a fixture.
func (m *Manager) resolveSlugs(ctx context.Context, now time.Time, fixtures map[string]domain.Fixture, tried map[string]time.Time) {
	bySport := map[string][]domain.Fixture{}
	for id, f := range fixtures {
		if now.Sub(tried[id]) < polyUSSlugRetry {
			continue
		}
		tried[id] = now
		bySport[f.Sport] = append(bySport[f.Sport], f)
	}
	for sport, fs := range bySport {
		fetchCtx, cancel := context.WithTimeout(ctx, 45*time.Second)
		qs, err := feeds.PolyUSRefs(fetchCtx, m.Schedulers["polymarket_us"], sport, fs)
		cancel()
		learnt := m.Engine.LearnRefs("polymarket_us", qs)
		m.mu.Lock()
		st := m.stats["polymarket_us"]
		st.SlugLookups++
		st.SlugsLearnt += learnt
		if err != nil {
			st.Errors++
			st.LastError = "slugs: " + err.Error()
		}
		m.stats["polymarket_us"] = st
		m.mu.Unlock()
	}
}
func (m *Manager) loop(ctx context.Context, v string) {
	reads := map[string]time.Time{}
	turn := 0
	every := 5 * time.Second
	limit := 1
	resolved := map[string]time.Time{}
	if v == "polymarket_us" {
		every = polyUSEvery
	}
	if v == "kalshi" {
		every = 30 * time.Second
		limit = 100
		if m.Schedulers[v].Stats().Authenticated {
			every = 5 * time.Second
		}
	}
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-ticker.C:
			cs := map[string]*candidate{}
			hotMarkets := map[string]bool{}
			markets, rows := board.Shared(m.Engine, now, board.MaxAge)
			for _, o := range rows {
				hotMarkets[o.MarketID] = true
			}
			unresolved := map[string]domain.Fixture{}
			for _, market := range markets {
				q, ok := market.Quotes[v]
				if !ok {
					continue
				}
				// Poly US books are read only for +EV markets (user's call,
				// 2026-11-10): its prices mostly arrive through relays, and the
				// /book endpoint has its own tight limit.
				inspect := focus.Default.Quotes(v, market.Fixture, []domain.Quote{q}, now) >= focus.Inspect
				if v == "polymarket_us" && !hotMarkets[market.ID] && !inspect {
					continue
				}
				if v == "polymarket_us" && m.Engine.MissingRef(v, market.ID, q) {
					unresolved[market.Fixture.ID] = market.Fixture
				}
				closing := market.Fixture.Start.Sub(now) <= 20*time.Minute && (market.Key == "match_winner" || market.Key == market.Fixture.Sport+"_line" || market.Key == market.Fixture.Sport+"_total_points")
				for _, l := range q.Legs {
					instrument, _, ok := strings.Cut(l.Ref, "|")
					if !ok || instrument == "" {
						continue
					}
					c := cs[instrument]
					if c == nil {
						c = &candidate{market: instrument, refs: map[string]bool{}, read: reads[instrument]}
						cs[instrument] = c
					}
					c.refs[l.Ref] = true
					c.hot = c.hot || hotMarkets[market.ID]
					c.closing = c.closing || closing
					c.inspect = c.inspect || inspect
				}
			}
			list := []*candidate{}
			st := m.Status()[v]
			st.Candidates = len(cs)
			st.Hot = 0
			st.HotNeverRead = 0
			st.Closing = 0
			st.ClosingNeverRead = 0
			st.NeverRead = 0
			st.OldestHotSeconds = 0
			st.CapacityPerMinute = int(time.Minute/every) * limit
			for _, c := range cs {
				if c.read.IsZero() {
					st.NeverRead++
				}
				if c.hot {
					st.Hot++
					if c.read.IsZero() {
						st.HotNeverRead++
					}
					if !c.read.IsZero() {
						st.OldestHotSeconds = max(st.OldestHotSeconds, now.Sub(c.read).Seconds())
					}
				}
				if c.closing {
					st.Closing++
					if c.read.IsZero() {
						st.ClosingNeverRead++
					}
				}
				refresh := 30 * time.Minute
				if c.inspect {
					refresh = inspectRefresh
				} else if c.hot {
					refresh = 30 * time.Second
					if v == "polymarket_us" {
						refresh = polyUSBookRefresh
					}
				} else if c.closing {
					refresh = time.Minute
				}
				if now.Sub(c.read) >= refresh {
					list = append(list, c)
				}
			}
			// One in five dispatches explicitly serves first/old cold observations.
			// Remaining dispatches prioritize hot and closing, oldest first in each.
			coldTurn := turn%5 == 4
			sort.Slice(list, func(i, j int) bool {
				a, b := list[i], list[j]
				rank := func(c *candidate) int {
					if c.inspect {
						return -1
					}
					if coldTurn {
						if !c.hot && !c.closing {
							return 0
						}
						return 1
					}
					if c.hot {
						return 0
					}
					if c.closing {
						return 1
					}
					return 2
				}
				if rank(a) != rank(b) {
					return rank(a) < rank(b)
				}
				if a.read.Equal(b.read) {
					return a.market < b.market
				}
				return a.read.Before(b.read)
			})
			if v == "polymarket_us" && len(unresolved) > 0 {
				m.resolveSlugs(ctx, now, unresolved, resolved)
				cur := m.Status()[v]
				st.SlugLookups, st.SlugsLearnt, st.Errors, st.LastError = cur.SlugLookups, cur.SlugsLearnt, cur.Errors, cur.LastError
			}
			turn++
			if len(list) > limit {
				list = list[:limit]
			}
			if len(list) == 0 {
				m.mu.Lock()
				m.stats[v] = st
				m.mu.Unlock()
				continue
			}
			fetchCtx, cancel := context.WithTimeout(ctx, 45*time.Second)
			var ds []domain.Depth
			var err error
			var at time.Time
			if v == "kalshi" {
				params := url.Values{}
				for _, c := range list {
					params.Add("tickers", c.market)
				}
				var body struct {
					Books []struct {
						Ticker string `json:"ticker"`
						Book   struct {
							Yes [][]json.Number `json:"yes_dollars"`
							No  [][]json.Number `json:"no_dollars"`
						} `json:"orderbook_fp"`
					} `json:"orderbooks"`
				}
				at, err = m.Schedulers[v].JSON(fetchCtx, "https://api.elections.kalshi.com/trade-api/v2/markets/orderbooks?"+params.Encode(), nil, "depth", 1, &body)
				if err == nil {
					for _, book := range body.Books {
						yes, no := levels(book.Book.Yes), levels(book.Book.No)
						ds = append(ds, domain.Depth{Venue: v, Ref: book.Ticker + "|yes", At: at, Bids: top(yes, true), Asks: top(flip(no), false)}, domain.Depth{Venue: v, Ref: book.Ticker + "|no", At: at, Bids: top(no, true), Asks: top(flip(yes), false)})
					}
				}
			} else {
				slug := list[0].market
				var body struct {
					MarketData struct {
						Bids []struct {
							PX struct {
								Value string `json:"value"`
							} `json:"px"`
							Qty string `json:"qty"`
						} `json:"bids"`
						Offers []struct {
							PX struct {
								Value string `json:"value"`
							} `json:"px"`
							Qty string `json:"qty"`
						} `json:"offers"`
					} `json:"marketData"`
				}
				at, err = m.Schedulers[v].JSON(fetchCtx, "https://gateway.polymarket.us/v1/markets/"+url.PathEscape(slug)+"/book", nil, "depth", 1, &body)
				if err == nil {
					var bids, asks [][2]float64
					for _, l := range body.MarketData.Bids {
						bids = append(bids, [2]float64{number(l.PX.Value), number(l.Qty)})
					}
					for _, l := range body.MarketData.Offers {
						asks = append(asks, [2]float64{number(l.PX.Value), number(l.Qty)})
					}
					ds = []domain.Depth{{Venue: v, Ref: slug + "|long", At: at, Bids: top(bids, true), Asks: top(asks, false)}, {Venue: v, Ref: slug + "|short", At: at, Bids: top(flip(asks), true), Asks: top(flip(bids), false)}}
				}
			}
			cancel()
			st.Requests++
			if err == nil {
				err = m.Engine.AttachDepth(ctx, ds)
			}
			if err != nil {
				st.Errors++
				st.LastError = err.Error()
			} else {
				st.LastSuccess = at
				st.LastError = ""
				for _, c := range list {
					reads[c.market] = at
				}
			}
			m.mu.Lock()
			m.stats[v] = st
			m.mu.Unlock()
			// Bound old scheduling state to the active demand set.
			for id, at := range reads {
				if cs[id] == nil && now.Sub(at) > readMemory {
					delete(reads, id)
				}
			}
		}
	}
}
func number(s string) float64 { f, _ := strconv.ParseFloat(s, 64); return f }
func levels(raw [][]json.Number) [][2]float64 {
	var out [][2]float64
	for _, x := range raw {
		if len(x) == 2 {
			out = append(out, [2]float64{number(x[0].String()), number(x[1].String())})
		}
	}
	return out
}
func flip(lv [][2]float64) [][2]float64 {
	out := make([][2]float64, 0, len(lv))
	for _, l := range lv {
		out = append(out, [2]float64{1 - l[0], l[1]})
	}
	return out
}

// BookLevels is how many price levels per side of an order book are kept,
// priced and recorded: 5 since 2026-11-11 (was 3). A top level of $1 at 40c
// over $2000 at 39c is a misleading "depth"; the user asked for the 5 best.
const BookLevels = 5

func top(lv [][2]float64, desc bool) [][2]float64 {
	by := map[float64]float64{}
	for _, l := range lv {
		if l[0] > 0 && l[0] < 1 && l[1] > 0 {
			by[l[0]] += l[1]
		}
	}
	out := make([][2]float64, 0, len(by))
	for p, q := range by {
		out = append(out, [2]float64{p, q})
	}
	sort.Slice(out, func(i, j int) bool {
		if desc {
			return out[i][0] > out[j][0]
		}
		return out[i][0] < out[j][0]
	})
	if len(out) > BookLevels {
		out = out[:BookLevels]
	}
	return out
}

var _ = fmt.Sprint
