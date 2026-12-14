package service

import (
	"bookviewer/internal/board"
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/feeds"
	"bookviewer/internal/focus"
	"bookviewer/internal/journal"
	"bookviewer/internal/transport"
	"context"
	"fmt"
	"log/slog"
	"sort"
	"strings"
	"sync"
	"time"
)

// BoardEvery is how often the live +EV board is recomputed.
var BoardEvery = 3 * time.Second

type FeedHealth struct {
	Disabled    bool      `json:"disabled,omitempty"`
	Venue       string    `json:"venue"`
	Sport       string    `json:"sport"`
	LastAttempt time.Time `json:"last_attempt"`
	LastSuccess time.Time `json:"last_success"`
	Error       string    `json:"error,omitempty"`
	LastError   string    `json:"last_error,omitempty"`
	LastErrorAt time.Time `json:"last_error_at"`
	Fixtures    int       `json:"fixtures"`
	Quotes      int       `json:"quotes"`
	DurationMS  int64     `json:"duration_ms"`
	InFlight    bool      `json:"in_flight"`
	OldestQuote time.Time `json:"oldest_quote"`
	NewestQuote time.Time `json:"newest_quote"`
	StaleQuotes int       `json:"stale_quotes"`
}
type Snapshot struct {
	At        time.Time            `json:"at"`
	Rows      []domain.Opportunity `json:"rows"`
	Markets   int                  `json:"markets"`
	ComputeMS int64                `json:"compute_ms"`
}
type Service struct {
	Engine             *engine.Engine
	Writer             *journal.Writer
	Schedulers         map[string]*transport.Scheduler
	Mode               string
	Sports             []string // Configured leagues; set before recording/starting the service.
	ExtraHealth        func() map[string]any
	// AuditPTO reads fixed public league metadata through the owning session.
	AuditPTO    func(context.Context, string, string, string) (any, error)
	mu          sync.RWMutex
	health      map[string]FeedHealth
	snapshot    Snapshot
	wg          sync.WaitGroup
	recordError string
	history     []domain.Opportunity
	stopped     bool
	wake        map[string][]chan struct{} // "collector:sport" -> its fetch loops' wake channels
	bookFeed    map[string]string          // book -> the collector that delivers it (BookQuotes)
	// spellings folds each book's player-name variants before the engine
	// sees them (feeds.Spellings); the journal records the folded names.
	spellings feeds.Spellings
}

// Wake makes the collector(s) delivering venue's prices for sport fetch now
// instead of waiting out their poll interval (a fetch already in flight is
// followed by another straight away). The market inspector calls it on open,
// so the price about to be bet is re-read at once; focus.Inspect makes that
// fetch pick the inspected game ahead of the rotation. False = no such feed.
func (s *Service) Wake(venue, sport string) bool {
	s.mu.RLock()
	feed := venue
	if f, ok := s.bookFeed[venue]; ok {
		feed = f
	}
	chans := s.wake[feed+":"+sport]
	s.mu.RUnlock()
	for _, ch := range chans {
		select {
		case ch <- struct{}{}:
		default:
		}
	}
	return len(chans) > 0
}

func New(e *engine.Engine, w *journal.Writer) *Service {
	return &Service{Engine: e, Writer: w, Sports: append([]string{}, domain.Sports...), Schedulers: map[string]*transport.Scheduler{}, health: map[string]FeedHealth{}}
}
func (s *Service) Start(ctx context.Context, collectors []feeds.Collector, sports []string, interval time.Duration) {
	for _, c := range collectors {
		pause := interval
		if streaming, ok := c.(interface{ PollInterval() time.Duration }); ok {
			pause = streaming.PollInterval()
		}
		for _, sport := range sports {
			if !feeds.SupportsSport(c, sport) {
				s.mu.Lock()
				s.health[c.Name()+":"+sport] = FeedHealth{Venue: c.Name(), Sport: sport, Disabled: true}
				s.mu.Unlock()
				continue
			}
			wake := make(chan struct{}, 1)
			s.mu.Lock()
			if s.wake == nil {
				s.wake = map[string][]chan struct{}{}
			}
			s.wake[c.Name()+":"+sport] = append(s.wake[c.Name()+":"+sport], wake)
			s.mu.Unlock()
			s.wg.Add(1)
			go func(c feeds.Collector, sport string) {
				defer s.wg.Done()
				for {
					if ctx.Err() != nil {
						return
					}
					t := time.Now()
					s.mu.Lock()
					key := c.Name() + ":" + sport
					pending := s.health[key]
					pending.Venue, pending.Sport, pending.LastAttempt, pending.InFlight = c.Name(), sport, t.UTC(), true
					s.health[key] = pending
					s.mu.Unlock()
					var b domain.Batch
					var err error
					if incremental, ok := c.(feeds.ProgressCollector); ok {
						b, err = incremental.FetchWithProgress(ctx, sport, func(update domain.Batch) error {
							// A group read cannot withdraw another group's prices.
							update.Partial = true
							update.CompleteFixtures = nil
							return s.Engine.Apply(ctx, s.spellings.Fold(update))
						})
					} else {
						b, err = c.Fetch(ctx, sport)
					}
					if err == nil {
						if b.BookQuotes != nil {
							books := make([]string, 0, len(b.BookQuotes))
							for book := range b.BookQuotes {
								if domain.Removed(book) {
									continue
								}
								books = append(books, book)
							}
							sort.Strings(books)
							s.mu.Lock()
							if s.bookFeed == nil {
								s.bookFeed = map[string]string{}
							}
							for _, book := range books {
								s.bookFeed[book] = c.Name()
							}
							s.mu.Unlock()
							for _, book := range books {
								child := b
								child.Venue = book
								child.Feed = c.Name()
								child.Quotes = b.BookQuotes[book]
								child.BookQuotes = nil
								child = s.spellings.Fold(child)
								if err = s.Engine.Apply(ctx, child); err != nil {
									break
								}
							}
						} else {
							b = s.spellings.Fold(b)
							err = s.Engine.Apply(ctx, b)
						}
					}
					if err != nil {
						if retry, ok := c.(interface{ RetryBatch(domain.Batch) }); ok {
							retry.RetryBatch(b)
						}
					}
					h := FeedHealth{Venue: c.Name(), Sport: sport, LastAttempt: t, Fixtures: len(b.Fixtures), Quotes: len(b.Quotes), DurationMS: time.Since(t).Milliseconds()}
					if controlled, ok := c.(interface{ Enabled() bool }); ok {
						h.Disabled = !controlled.Enabled()
					}
					for _, q := range b.Quotes {
						if h.OldestQuote.IsZero() || q.Observed.Before(h.OldestQuote) {
							h.OldestQuote = q.Observed
						}
						if q.Observed.After(h.NewestQuote) {
							h.NewestQuote = q.Observed
						}
						if time.Since(q.Observed) > s.Engine.Config().MaxAge {
							h.StaleQuotes++
						}
					}
					s.mu.Lock()
					old := s.health[c.Name()+":"+sport]
					h.LastSuccess = old.LastSuccess
					h.LastError, h.LastErrorAt = old.LastError, old.LastErrorAt
					if h.Disabled {
						h.LastError, h.LastErrorAt = "", time.Time{}
					}
					if err != nil {
						h.Error = err.Error()
					} else {
						h.LastSuccess = time.Now().UTC()
						h.Error = strings.Join(b.Warnings, "; ")
					}
					if h.Error != "" {
						h.LastError, h.LastErrorAt = h.Error, time.Now().UTC()
					}
					s.health[c.Name()+":"+sport] = h
					s.mu.Unlock()
					if err != nil && ctx.Err() == nil {
						slog.Warn("feed fetch failed", "venue", c.Name(), "sport", sport, "error", err)
					}
					timer := time.NewTimer(pause)
					select {
					case <-ctx.Done():
						timer.Stop()
						return
					case <-timer.C:
					case <-wake:
						timer.Stop()
					}
				}
			}(c, sport)
		}
	}
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		// The board is recomputed every BoardEvery (3s since 2026-11-27, was
		// 1s): each pass rebuilds every market view and runs the fair model
		// over all of them, and at 1s that churn alone was ~20% of the
		// server's CPU plus most of its GC. Quotes are journaled as they
		// arrive regardless, so closing lines don't depend on this cadence.
		ticker := time.NewTicker(BoardEvery)
		defer ticker.Stop()
		prev := map[string]domain.Opportunity{}
		var lastCycle time.Time
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				now := time.Now()
				s.Engine.Prune(now)
				t := time.Now()
				markets, rows := board.Compute(s.Engine, now)
				snap := Snapshot{At: now.UTC(), Rows: rows, Markets: len(markets), ComputeMS: time.Since(t).Milliseconds()}
				// Each +EV price is refreshed ahead of its book's rotation.
				byID := make(map[string]domain.Market, len(markets))
				for _, m := range markets {
					byID[m.ID] = m
				}
				targets := make([]focus.Target, 0, len(rows))
				for _, r := range rows {
					if m, ok := byID[r.MarketID]; ok && r.EV > 0 {
						targets = append(targets, focus.FromMarket(r.Venue, m, focus.EV, time.Time{}))
					}
				}
				focus.Default.Replace("ev", targets)
				current := map[string]domain.Opportunity{}
				records := []journal.Record{}
				if now.Sub(lastCycle) >= 10*time.Second {
					lastCycle = now
					records = append(records, journal.NewRecord("cycle", "", "", now, map[string]any{"markets": snap.Markets, "opportunities": len(rows), "compute_ms": snap.ComputeMS}))
				}
				for _, r := range rows {
					current[r.ID] = r
					old, ok := prev[r.ID]
					if !ok || old.Odds != r.Odds || old.Fair != r.Fair || !sameDepth(old.Depth, r.Depth) {
						records = append(records, journal.NewRecord("opportunity", r.ID, r.Venue, now, r))
					}
				}
				for id, r := range prev {
					if _, ok := current[id]; !ok {
						records = append(records, journal.NewRecord("opportunity_end", id, r.Venue, now, nil))
					}
				}
				accepted := true
				if len(records) > 0 {
					enqueue, cancel := context.WithTimeout(ctx, 100*time.Millisecond)
					receipt, err := s.Writer.Append(enqueue, records)
					cancel()
					if err != nil {
						accepted = false
						s.mu.Lock()
						s.recordError = err.Error()
						s.mu.Unlock()
					} else {
						go func() { <-receipt }()
						s.mu.Lock()
						s.recordError = ""
						for _, r := range rows {
							if _, exists := prev[r.ID]; !exists {
								s.history = append(s.history, r)
							}
						}
						if len(s.history) > 10000 {
							s.history = s.history[len(s.history)-10000:]
						}
						s.mu.Unlock()
					}
				}
				if accepted {
					prev = current
				}
				s.mu.Lock()
				s.snapshot = snap
				s.mu.Unlock()
			}
		}
	}()
}
func sameDepth(a, b *float64) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	return *a == *b
}
func (s *Service) Wait()              { s.wg.Wait(); s.mu.Lock(); s.stopped = true; s.mu.Unlock() }
func (s *Service) Snapshot() Snapshot { s.mu.RLock(); defer s.mu.RUnlock(); return s.snapshot }
func (s *Service) History() []domain.Opportunity {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := append([]domain.Opportunity{}, s.history...)
	sort.Slice(out, func(i, j int) bool { return out[i].Computed.After(out[j].Computed) })
	return out
}
func (s *Service) Health() map[string]any {
	s.mu.RLock()
	hs := []FeedHealth{}
	for _, h := range s.health {
		if h.InFlight {
			h.DurationMS = time.Since(h.LastAttempt).Milliseconds()
		}
		hs = append(hs, h)
	}
	snap := s.snapshot
	recordError := s.recordError
	s.mu.RUnlock()
	sort.Slice(hs, func(i, j int) bool { return hs[i].Venue+hs[i].Sport < hs[j].Venue+hs[j].Sport })
	requests := map[string]transport.Stats{}
	for v, sch := range s.Schedulers {
		requests[v] = sch.Stats()
	}
	sources := sourceHealth(hs)
	for i := range sources {
		if req := requests[sources[i].Venue]; req.LastErrorAt.After(sources[i].LastErrorAt) {
			sources[i].LastError, sources[i].LastErrorAt = req.LastError, req.LastErrorAt
		}
	}
	ws := s.Writer.Stats()
	ready := !snap.At.IsZero() && time.Since(snap.At) < 15*time.Second && ws.LastError == "" && recordError == ""
	out := map[string]any{"ready": ready, "mode": s.Mode, "engine": "go", "schema": domain.SchemaVersion, "sports": s.Sports, "now": time.Now().UTC(), "snapshot_at": snap.At, "markets": snap.Markets, "opportunities": len(snap.Rows), "compute_ms": snap.ComputeMS, "board_memo": boardMemo(s.Engine), "recording": ws, "recording_error": recordError, "feeds": hs, "sources": sources, "requests": requests}
	if s.ExtraHealth != nil {
		for k, v := range s.ExtraHealth() {
			out[k] = v
		}
	}
	return out
}

// Source reports combine every configured league; feeds remains available to
// operational monitors that check individual league coverage.
func sourceHealth(feeds []FeedHealth) []FeedHealth {
	byVenue := map[string]FeedHealth{}
	for _, h := range feeds {
		r := byVenue[h.Venue]
		r.Venue = h.Venue
		r.Disabled = h.Disabled
		r.Fixtures += h.Fixtures
		r.Quotes += h.Quotes
		r.StaleQuotes += h.StaleQuotes
		r.InFlight = r.InFlight || h.InFlight
		if h.LastAttempt.After(r.LastAttempt) {
			r.LastAttempt = h.LastAttempt
		}
		if h.LastSuccess.After(r.LastSuccess) {
			r.LastSuccess = h.LastSuccess
		}
		if h.LastErrorAt.After(r.LastErrorAt) {
			r.LastError, r.LastErrorAt = h.LastError, h.LastErrorAt
		}
		if h.DurationMS > r.DurationMS {
			r.DurationMS = h.DurationMS
		}
		if !h.OldestQuote.IsZero() && (r.OldestQuote.IsZero() || h.OldestQuote.Before(r.OldestQuote)) {
			r.OldestQuote = h.OldestQuote
		}
		if h.NewestQuote.After(r.NewestQuote) {
			r.NewestQuote = h.NewestQuote
		}
		byVenue[h.Venue] = r
	}
	out := make([]FeedHealth, 0, len(byVenue))
	for _, h := range byVenue {
		out = append(out, h)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Venue < out[j].Venue })
	return out
}

// ReportSourceError keeps failed initialization visible even without a poller.
func (s *Service) ReportSourceError(venue string, err string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.health[venue] = FeedHealth{Venue: venue, Error: err, LastError: err, LastErrorAt: time.Now().UTC()}
}
func (s *Service) RecordRun(ctx context.Context, mode string) error {
	receipt, err := s.Writer.Append(ctx, []journal.Record{journal.NewRecord("run", "", "", time.Now().UTC(), map[string]any{"engine": "go", "mode": mode, "config": s.Engine.Config(), "sports": s.Sports, "schema": 1})})
	if err != nil {
		return err
	}
	select {
	case err = <-receipt:
		return err
	case <-ctx.Done():
		return fmt.Errorf("record run: %w", ctx.Err())
	}
}

// boardMemo: markets the last board pass reused vs rebuilt (engine/board_memo.go).
func boardMemo(e interface{ MemoStats() (int, int) }) map[string]int {
	reused, rebuilt := e.MemoStats()
	out := map[string]int{"reused": reused, "rebuilt": rebuilt}
	if w, ok := e.(interface{ MemoReasons() map[string]int }); ok {
		for k, n := range w.MemoReasons() {
			out["why_"+k] = n
		}
	}
	return out
}
