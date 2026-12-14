// Package board shares the engine's latest whole-board view between the
// service's 1-second loop and the depth feeds.
//
// Engine.Markets copies every market's quote map and Engine.Opportunities
// prices all of them (~840 ms of CPU for 43k markets). Until 2026-11-15 the
// service computed Markets twice a second (Opportunities calls it again) and
// each depth loop (Polymarket 15s, Kalshi, REST depth 5s per venue) computed
// both again on its own ticker: ~25% of the server's CPU in marketView alone,
// plus the garbage. The loops only need hot market ids and quote refs, so a
// view at most a couple of seconds old is the same answer.
//
// Shared slices and their markets' maps are read-only for every caller.
package board

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"sort"
	"sync"
	"time"
)

type view struct {
	at      time.Time
	markets []domain.Market
	rows    []domain.Opportunity
}

var (
	mu     sync.Mutex
	latest *view
	// One computation at a time: concurrent callers that find the view stale
	// wait for it instead of each pricing the whole board.
	computing sync.Mutex
)

// Compute prices the board now, exactly as Engine.Markets and
// Engine.Opportunities(now, 0) would (one Markets view instead of two), and
// publishes it for Shared.
func Compute(e *engine.Engine, now time.Time) ([]domain.Market, []domain.Opportunity) {
	// BoardView reuses every market whose inputs didn't change since the last
	// pass (engine/board_memo.go): identical to Markets + Evaluate per market.
	markets, rows := e.BoardView(now)
	sort.Slice(rows, func(i, j int) bool {
		if rows[i].EV == rows[j].EV {
			return rows[i].ID < rows[j].ID
		}
		return rows[i].EV > rows[j].EV
	})
	mu.Lock()
	if latest == nil || !now.Before(latest.at) {
		latest = &view{at: now, markets: markets, rows: rows}
	}
	mu.Unlock()
	return markets, rows
}

// Shared returns the latest view if it was computed within maxAge of now,
// else computes one.
func Shared(e *engine.Engine, now time.Time, maxAge time.Duration) ([]domain.Market, []domain.Opportunity) {
	if v := fresh(now, maxAge); v != nil {
		return v.markets, v.rows
	}
	computing.Lock()
	defer computing.Unlock()
	if v := fresh(now, maxAge); v != nil {
		return v.markets, v.rows
	}
	return Compute(e, now)
}

func fresh(now time.Time, maxAge time.Duration) *view {
	mu.Lock()
	defer mu.Unlock()
	if latest != nil && now.Sub(latest.at) <= maxAge && now.Sub(latest.at) >= -maxAge {
		return latest
	}
	return nil
}

// MaxAge is how stale a depth loop's view may be.
const MaxAge = 7 * time.Second // > the service's 3s BoardEvery, so readers reuse its view
