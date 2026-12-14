package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/journal"
	"sort"
	"time"
)

// ResearchMarket reads one market and its next time-driven state boundary.
// Replay uses exactly the live quote/depth filtering without a full-board scan.
func (e *Engine) ResearchMarket(id string, now time.Time) (domain.Market, bool, time.Time) {
	e.mu.RLock()
	defer e.mu.RUnlock()
	m, exists := e.markets[id]
	if !exists {
		return domain.Market{}, false, time.Time{}
	}
	next := time.Time{}
	schedule := func(at time.Time) {
		if at.After(now) && (next.IsZero() || at.Before(next)) {
			next = at
		}
	}
	f := e.fixtures[m.Fixture.ID]
	if !f.Start.After(now) {
		return domain.Market{}, false, time.Time{}
	}
	schedule(f.Start)
	for venue, q := range m.Quotes {
		schedule(q.Observed.Add(-5 * time.Second))
		schedule(q.Observed.Add(e.config.MaxAge).Add(time.Nanosecond))
		for _, l := range q.Legs {
			if d, ok := e.depth[venue+":"+l.Ref]; ok {
				schedule(d.At)
				schedule(d.At.Add(time.Minute))
			}
		}
	}
	view, ok := e.marketView(m, now, false)
	return view, ok, next
}

// ResearchRecords snapshots only the current working set for the independent
// replay worker. Live startup never calls this to restore stale observations.
func (e *Engine) ResearchRecords() []journal.Record {
	e.mu.RLock()
	defer e.mu.RUnlock()
	out := []journal.Record{}
	for id, f := range e.fixtures {
		out = append(out, journal.NewRecord("fixture", id, "", f.Start, f))
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	quotes := []journal.Record{}
	for id, m := range e.markets {
		for v, q := range m.Quotes {
			quotes = append(quotes, journal.NewRecord("quote", id, v, q.Observed, q))
		}
	}
	sort.Slice(quotes, func(i, j int) bool {
		if quotes[i].ID == quotes[j].ID {
			return quotes[i].Venue < quotes[j].Venue
		}
		return quotes[i].ID < quotes[j].ID
	})
	out = append(out, quotes...)
	for id, d := range e.depth {
		out = append(out, journal.NewRecord("depth", id, d.Venue, d.At, d))
	}
	return out
}
