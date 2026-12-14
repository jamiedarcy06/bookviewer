package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"sort"
	"time"
)

// Board pricing memo (2026-11-27). The service prices the whole board every
// 3s: a fresh view of every market (a new quote map each, ~25% of the server's
// allocation) and fair.Evaluate over all of them, though most markets did not
// move between passes. A market's view + rows are a pure function of
//   - the stored market (its version: ver, bumped on every write),
//   - its fixture as stored now,
//   - the depth books and Poly US refs its legs look up (versions / values),
//   - and now, only through single thresholds (quote freshness, depth ages,
//     the start), each flipping once.
// So a pass reuses a market's last result while all of those are unchanged
// and now has not reached the earliest threshold after the pass that built
// it. Only Computed (= now) differs, and it is restamped. Exact by
// construction; TestBoardViewMatchesFullRecompute checks it against the
// plain Markets + Evaluate path.

type memoEntry struct {
	ver     uint64
	fixture domain.Fixture
	at      time.Time
	until   time.Time // zero = no threshold ahead
	deps    []memoDep
	refs    []memoRef
	view    domain.Market
	ok      bool
	rows    []domain.Opportunity
}

type memoDep struct {
	key string
	ver uint64
}

type memoRef struct{ key, val string }

// touchMarket records a write to e.markets[id]. Caller holds e.mu.
func (e *Engine) touchMarket(id string) {
	e.seq++
	e.ver[id] = e.seq
}

// touchDepth records a write to e.depth[key]. Caller holds e.mu.
func (e *Engine) touchDepth(key string) {
	e.seq++
	e.depthVer[key] = e.seq
}

// BoardView is Markets(now) plus every market's fair.Evaluate(view, now,
// config, 0) rows, unsorted, reusing unchanged markets' results.
func (e *Engine) BoardView(now time.Time) ([]domain.Market, []domain.Opportunity) {
	e.memoMu.Lock()
	defer e.memoMu.Unlock()
	e.mu.RLock()
	next := make(map[string]*memoEntry, len(e.markets))
	var built []*memoEntry
	why := map[string]int{}
	for id, m := range e.markets {
		ent := e.memo[id]
		if ent == nil {
			why["new"]++
		} else if r := e.memoInvalid(ent, id, m, now); r == "" {
			next[id] = ent
			continue
		} else {
			why[r]++
		}
		view, ok := e.marketView(m, now, false)
		ent = &memoEntry{ver: e.ver[id], fixture: e.fixtures[m.Fixture.ID], at: now, view: view, ok: ok}
		e.memoDeps(ent, m, now)
		next[id] = ent
		built = append(built, ent)
	}
	e.mu.RUnlock()
	// Pricing runs outside the engine lock, as Markets + Evaluate did.
	for _, ent := range built {
		if ent.ok {
			ent.rows = fair.Evaluate(ent.view, now, e.config, 0)
		}
	}
	e.memo = next
	e.memoHits, e.memoBuilt, e.memoWhy = len(next)-len(built), len(built), why
	markets := make([]domain.Market, 0, len(next))
	n := 0
	for _, ent := range next {
		if ent.ok {
			markets = append(markets, ent.view)
			n += len(ent.rows)
		}
	}
	rows := make([]domain.Opportunity, 0, n)
	for _, ent := range next {
		if ent.ok {
			for _, r := range ent.rows {
				r.Computed = now
				rows = append(rows, r)
			}
		}
	}
	sort.Slice(markets, func(i, j int) bool {
		if markets[i].Fixture.Start.Equal(markets[j].Fixture.Start) {
			return markets[i].ID < markets[j].ID
		}
		return markets[i].Fixture.Start.Before(markets[j].Fixture.Start)
	})
	return markets, rows
}

// MemoStats: markets reused and rebuilt by the last BoardView.
func (e *Engine) MemoStats() (reused, rebuilt int) {
	e.memoMu.Lock()
	defer e.memoMu.Unlock()
	return e.memoHits, e.memoBuilt
}

// MemoReasons: why the last BoardView rebuilt each market it rebuilt
// (new / market = the market was written / time = a freshness threshold
// passed / fixture / depth / ref).
func (e *Engine) MemoReasons() map[string]int {
	e.memoMu.Lock()
	defer e.memoMu.Unlock()
	return e.memoWhy
}

// memoInvalid is "" while ent is still exact, else why not. Caller holds
// e.mu (read).
func (e *Engine) memoInvalid(ent *memoEntry, id string, m domain.Market, now time.Time) string {
	if ent.ver != e.ver[id] {
		return "market"
	}
	if now.Before(ent.at) || !ent.until.IsZero() && !now.Before(ent.until) {
		return "time"
	}
	if ent.fixture != e.fixtures[m.Fixture.ID] {
		return "fixture"
	}
	for _, d := range ent.deps {
		if e.depthVer[d.key] != d.ver {
			return "depth"
		}
	}
	for _, r := range ent.refs {
		if e.refs[r.key] != r.val {
			return "ref"
		}
	}
	return ""
}

// memoValid reports whether ent is still exact. Caller holds e.mu (read).
func (e *Engine) memoValid(ent *memoEntry, id string, m domain.Market, now time.Time) bool {
	return e.memoInvalid(ent, id, m, now) == ""
}

// memoDeps records everything marketView(m, now, false) and Evaluate read
// besides the market itself, and the first threshold after now at which a
// time comparison of theirs flips. It reads more than the view needs (every
// quote, fresh or not): an extra dependency only costs a rebuild. Caller
// holds e.mu (read).
func (e *Engine) memoDeps(ent *memoEntry, m domain.Market, now time.Time) {
	bound := func(t time.Time) {
		if t.After(now) && (ent.until.IsZero() || t.Before(ent.until)) {
			ent.until = t
		}
	}
	// marketView: f.Start.After(now); Evaluate: !now.Before(Start).
	bound(ent.fixture.Start)
	for v, q := range m.Quotes {
		// fair.Fresh: age >= -5s and age <= MaxAge.
		bound(q.Observed.Add(-5 * time.Second))
		bound(q.Observed.Add(e.config.MaxAge).Add(time.Nanosecond))
		for _, l := range q.Legs {
			ref := l.Ref
			if v == "polymarket_us" && l.Ref == "" && l.Label != "" {
				rk := refKey(v, m.ID, l.Label)
				ref = e.refs[rk]
				ent.refs = append(ent.refs, memoRef{rk, ref})
			}
			key := v + ":" + ref
			if hasDep(ent.deps, key) {
				continue
			}
			ent.deps = append(ent.deps, memoDep{key, e.depthVer[key]})
			if d, ok := e.depth[key]; ok {
				// !d.At.After(now), and now.Sub(d.At) < each freshness limit.
				bound(d.At)
				bound(d.At.Add(polyUSBookFresh))
				bound(d.At.Add(streamedBookFresh))
				bound(d.At.Add(time.Minute))
			}
		}
	}
}

// hasDep: a market's deps are a few per venue, so a scan beats a map.
func hasDep(deps []memoDep, key string) bool {
	for _, d := range deps {
		if d.key == key {
			return true
		}
	}
	return false
}
