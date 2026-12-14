package httpapi

import (
	"bookviewer/internal/backtest"
	"bookviewer/internal/consensus"
	"bookviewer/internal/domain"
	"bookviewer/internal/pointinspect"
	"container/list"
	"fmt"
	"math"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// The archive page's market inspector: a backtest bet's market rebuilt from
// the recording journal as it stood at the bet's entry (or its close), with
// the fair and every book's EV under the config recorded for that moment --
// the inspector the user would have seen placing it (pointinspect).
var pointJournal atomic.Pointer[pointinspect.Journal]

// EnableJournal points the archive inspector at the recording directory and
// warms its segment heads in the background.
func EnableJournal(dir string) {
	j := pointinspect.New(dir)
	pointJournal.Store(j)
	go j.Warm()
	go j.Index(30 * time.Second)
}

type inspectKey struct {
	market string
	at     int64
}

// inspectCache keeps recent rebuilds: one costs seconds of decompression,
// and reopening a bet (or its close) should not.
type inspectCache struct {
	mu    sync.Mutex
	order *list.List
	items map[inspectKey]*list.Element
	cap   int
}

type inspectEntry struct {
	key inspectKey
	res pointinspect.Result
}

func (c *inspectCache) get(k inspectKey) (pointinspect.Result, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if e, ok := c.items[k]; ok {
		c.order.MoveToFront(e)
		return e.Value.(inspectEntry).res, true
	}
	return pointinspect.Result{}, false
}

func (c *inspectCache) put(k inspectKey, r pointinspect.Result) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if e, ok := c.items[k]; ok {
		e.Value = inspectEntry{k, r}
		c.order.MoveToFront(e)
		return
	}
	c.items[k] = c.order.PushFront(inspectEntry{k, r})
	for c.order.Len() > c.cap {
		last := c.order.Back()
		delete(c.items, last.Value.(inspectEntry).key)
		c.order.Remove(last)
	}
}

// standIn is the fixture when the walk found no fixture record (they are
// written only on change, often hours earlier): the archive's own names
// ("A v B" = NameA + " v " + NameB) and kickoff.
func standIn(b *backtest.Bet) domain.Fixture {
	f := domain.Fixture{Sport: b.Sport}
	if a, c, ok := strings.Cut(b.Match, " v "); ok {
		f.NameA, f.NameB = a, c
	} else {
		f.NameA = b.Match
	}
	if len(b.Points) > 0 {
		f.Start = epochTime(b.Points[0].Start)
	}
	return f
}

func epochTime(x float64) time.Time {
	sec, frac := math.Modf(x)
	return time.Unix(int64(sec), int64(frac*1e9)).UTC()
}

// pointRebuilds keeps recent journal rebuilds for every inspector route (the
// archive bet's entry/close, the main-line lookup): one costs seconds of
// decompression, and reopening a bet (or its close) should not.
var pointRebuilds = &inspectCache{order: list.New(), items: map[inspectKey]*list.Element{}, cap: 128}

// One rebuild per (market, instant) at a time: a double click must not
// decompress the same hour of journal twice.
var pointFlight sync.Map

// inspectPoint is j.Inspect through the shared cache and in-flight guard.
func inspectPoint(j *pointinspect.Journal, market string, at float64, fixture domain.Fixture) (pointinspect.Result, error) {
	key := inspectKey{market, int64(math.Round(at * 1e6))}
	for {
		if res, ok := pointRebuilds.get(key); ok {
			return res, nil
		}
		ch := make(chan struct{})
		prior, busy := pointFlight.LoadOrStore(key, ch)
		if busy {
			<-prior.(chan struct{})
			continue // the other request's result (or its failure: retry)
		}
		res, err := j.Inspect(pointinspect.Request{Market: market, At: epochTime(at), Fixture: fixture}, nil)
		if err == nil {
			pointRebuilds.put(key, res)
		}
		pointFlight.Delete(key)
		close(ch)
		return res, err
	}
}

func registerBacktestMarket(mux *http.ServeMux, svc *backtest.Service, write func(http.ResponseWriter, *http.Request, int, any)) {
	mux.HandleFunc("GET /api/inspect/main-line", mainLinePoint(write))
	// GET /api/backtest/bet/market?id=&at=<epoch seconds>|close[&before=<seconds>][&entry=<epoch seconds>]
	// entry= (close reads) also lists the books quoted at the bet that the
	// close no longer shows, under "departed".
	// before= reads that long ahead of the close (user's call, 2026-11-19:
	// liquidity drains into kickoff -- Novig's was gone by the close read).
	mux.HandleFunc("GET /api/backtest/bet/market", func(w http.ResponseWriter, r *http.Request) {
		j := pointJournal.Load()
		if j == nil {
			write(w, r, http.StatusServiceUnavailable, map[string]any{"error": "no recording directory configured"})
			return
		}
		b := svc.Index().Bet(r.URL.Query().Get("id"))
		if b == nil {
			write(w, r, http.StatusNotFound, map[string]any{"error": "unknown position"})
			return
		}
		market, at := b.Recorded, 0.0
		which := r.URL.Query().Get("at")
		before := 0.0
		if which == "close" {
			if b.Closing == nil || b.Closing.At <= 0 {
				write(w, r, http.StatusNotFound, map[string]any{"error": "no closing read recorded for this bet"})
				return
			}
			if v := r.URL.Query().Get("before"); v != "" {
				x, err := strconv.ParseFloat(v, 64)
				if err != nil || x < 0 || x > 6*3600 {
					write(w, r, http.StatusBadRequest, map[string]any{"error": "before must be 0-21600 seconds"})
					return
				}
				before = x
			}
			at = b.Closing.At - before
			if b.Closing.Recorded != "" {
				market = b.Closing.Recorded
			}
		} else {
			v, err := strconv.ParseFloat(which, 64)
			if err != nil || !(v > 0) {
				write(w, r, http.StatusBadRequest, map[string]any{"error": "at must be epoch seconds or close"})
				return
			}
			at = v
		}
		if market == "" {
			write(w, r, http.StatusNotFound, map[string]any{"error": "this bet has no recorded market id (archive predates it)"})
			return
		}
		// A deep walk (a quiet book's last price hours back) can outlast the
		// server's 30s write timeout.
		_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(5 * time.Minute))
		res, err := inspectPoint(j, market, at, standIn(b))
		if err != nil {
			write(w, r, http.StatusInternalServerError, map[string]any{"error": err.Error()})
			return
		}
		if !res.Found {
			write(w, r, http.StatusNotFound, map[string]any{"error": fmt.Sprintf("the market was not on the board at that moment (read %d segments back to %s)", res.Segments, res.BackTo.Format(time.RFC3339))})
			return
		}
		f, ok := res.Detail.ByVenue[b.Venue]
		if !ok {
			// The bet book wasn't quoting then: the all-books fair.
			f = res.Detail.Fair
		}
		// A close the backtest read off the books' consensus (backtest
		// resolveClosing): show that line, from the rebuilt market.
		if which == "close" && b.Closing.Method == "consensus" {
			f = consensus.Consensus(res.Detail.Market, b.Venue, epochTime(at), res.Config)
		}
		if f.Sources == nil {
			f.Sources = []domain.Source{}
		}
		opps := res.Detail.Rows
		if opps == nil {
			opps = []domain.Opportunity{}
		}
		// Books gone by the close read, greyed under the order book ("Pulled
		// before this read", as a mock bet's): the walk's own, plus any book
		// quoted at the bet (entry=<epoch>) that left before the walk's window.
		var departed []pointinspect.Departed
		if which == "close" {
			departed = append(departed, res.Departed...)
			if v, err := strconv.ParseFloat(r.URL.Query().Get("entry"), 64); err == nil && v > 0 && v < at {
				if er, err := inspectPoint(j, b.Recorded, v, standIn(b)); err == nil && er.Found {
					listed := map[string]bool{}
					for _, d := range departed {
						listed[d.Venue] = true
					}
					n := domain.OutcomeCount(er.Detail.Market.Key)
					for venue, q := range er.Detail.Market.Quotes {
						if _, on := res.Detail.Market.Quotes[venue]; on || listed[venue] {
							continue
						}
						obs := q.Observed
						d := pointinspect.Departed{Venue: venue, Observed: &obs, How: "at bet"}
						for _, l := range q.Legs[:n] {
							d.Odds = append(d.Odds, l.Odds)
						}
						departed = append(departed, d)
					}
					pointinspect.SortDeparted(departed)
				}
			}
		}
		if departed == nil {
			departed = []pointinspect.Departed{}
		}
		write(w, r, http.StatusOK, map[string]any{
			"departed": departed,
			"at":       epochTime(at), "requested": which, "before": before, "market": res.Detail.Market, "fair": f, "opportunities": opps, "recorded": true,
			"read": map[string]any{"segments": res.Segments, "skipped": res.Skipped, "back_to": res.BackTo, "boundary": res.Boundary, "fixture_record": res.Fixture,
				"seconds": res.Elapsed.Seconds(), "frame_at": res.FrameAt, "max_age_s": res.Config.MaxAge.Seconds()},
		})
	})
}
