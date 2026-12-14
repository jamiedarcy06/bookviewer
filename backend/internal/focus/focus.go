// Package focus tells the rotating collectors which markets matter right now,
// so they refresh those before sweeping the rest.
//
// Collectors that can't fetch everything every cycle (Sportsbet's market
// groups, the Australian books' cards, Poly US event details, Kalshi player
// series) used to rotate blindly: a +EV price could sit for ~5 minutes until
// its group came round, then fall off the 5-minute freshness cutoff, even
// while the user was looking at it in the market inspector (caught live
// 2026-11-11: a Sportsbet rebounds line shown "seen 4m 57s ago", then gone).
//
// Two sources feed it:
//   - EV: every +EV row, for that row's own book only (refresh the price we
//     would bet). Replaced wholesale by the service's snapshot loop each second.
//   - Game: the game picked in the +EV page's game filter, EVERY market of it
//     on EVERY venue (Market ""). Touched on each +EV poll that has a game
//     picked, expiring GameTTL after the last one (user's call, 2026-11-29:
//     a game being watched outranks +EV rows elsewhere).
//   - Inspect: the market open in the inspector, for EVERY venue (its fair
//     sources too). Touched on each inspector poll, expiring InspectTTL after
//     the last one, so a closed or hidden inspector stops costing requests.
//
// Collectors match targets on their own fixtures by sport + canonical team
// codes + start (the engine's own identity rule), never by fixture id: a
// collector only knows its venue's raw ids.
package focus

import (
	"bookviewer/internal/domain"
	"sync"
	"time"
)

type Level int

const (
	None Level = iota
	EV
	Game
	Inspect
)

// InspectTTL outlives a few inspector polls (every 3s) so a slow request
// doesn't drop focus, and expires soon after the inspector closes.
const InspectTTL = 15 * time.Second

// GameTTL outlives a few +EV page polls (every 5s while visible).
const GameTTL = 30 * time.Second

// MinAge is how old a focused fixture/group must be before it is re-fetched
// ahead of the rotation. Inspect: every cycle. EV: twice a minute, so a board
// full of +EV rows can't monopolise a book's request budget; Game (a whole
// game's groups/cards) at the same pace.
func MinAge(l Level) time.Duration {
	switch l {
	case Inspect:
		return 0
	case EV, Game:
		return 30 * time.Second
	}
	return time.Duration(1<<63 - 1)
}

type Target struct {
	Venue   string // "" = every venue
	Sport   string
	TeamA   string
	TeamB   string
	Start   time.Time
	Market  string // "" = every market of the game
	Subject string
	Level   Level
	Until   time.Time // zero = until replaced
}

// FromFixture targets every market of f (Market "").
func FromFixture(venue string, f domain.Fixture, l Level, until time.Time) Target {
	return Target{Venue: venue, Sport: f.Sport, TeamA: f.TeamA, TeamB: f.TeamB, Start: f.Start, Level: l, Until: until}
}

func FromMarket(venue string, m domain.Market, l Level, until time.Time) Target {
	return Target{Venue: venue, Sport: m.Fixture.Sport, TeamA: m.Fixture.TeamA, TeamB: m.Fixture.TeamB, Start: m.Fixture.Start, Market: m.Key, Subject: m.Subject, Level: l, Until: until}
}

type Registry struct {
	mu      sync.RWMutex
	sources map[string]map[string]Target
}

// Default is the process-wide registry: written by the service and HTTP
// handlers, read by the collectors.
var Default = &Registry{}

// Replace swaps a source's whole target set.
func (r *Registry) Replace(source string, ts []Target) {
	set := make(map[string]Target, len(ts))
	for _, t := range ts {
		k := key(t)
		if old, ok := set[k]; !ok || t.Level > old.Level {
			set[k] = t
		}
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.sources == nil {
		r.sources = map[string]map[string]Target{}
	}
	r.sources[source] = set
}

// Touch adds or renews one target of a source, dropping the source's expired ones.
func (r *Registry) Touch(source string, t Target) {
	now := time.Now()
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.sources == nil {
		r.sources = map[string]map[string]Target{}
	}
	set := r.sources[source]
	if set == nil {
		set = map[string]Target{}
		r.sources[source] = set
	}
	for k, x := range set {
		if !x.Until.IsZero() && now.After(x.Until) {
			delete(set, k)
		}
	}
	set[key(t)] = t
}

func key(t Target) string {
	return t.Venue + "|" + t.Sport + "|" + t.TeamA + "|" + t.TeamB + "|" + t.Start.UTC().Format(time.RFC3339) + "|" + t.Market + "|" + t.Subject
}

// sameFixture is the engine's fixture identity: sport, canonical teams and a
// start within its tolerance (NCAAF placeholders: 30h).
func sameFixture(t Target, f domain.Fixture) bool {
	if t.Sport != f.Sport || t.TeamA != f.TeamA || t.TeamB != f.TeamB {
		return false
	}
	tol := 3 * time.Hour
	if f.Sport == "ncaaf" {
		tol = 30 * time.Hour
	}
	return t.Start.Sub(f.Start).Abs() <= tol
}

func (r *Registry) level(now time.Time, match func(Target) bool) Level {
	if r == nil {
		return None
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	best := None
	for _, set := range r.sources {
		for _, t := range set {
			if t.Level > best && (t.Until.IsZero() || !now.After(t.Until)) && match(t) {
				best = t.Level
			}
		}
	}
	return best
}

// Fixture is the highest focus on any market of f for venue.
func (r *Registry) Fixture(venue string, f domain.Fixture, now time.Time) Level {
	return r.level(now, func(t Target) bool { return (t.Venue == "" || t.Venue == venue) && sameFixture(t, f) })
}

// Quotes is the highest focus on any of qs (one fixture's parsed quotes) for
// venue. A whole-game target matches whatever qs holds, even nothing (a group
// not read yet, or whose last read expired, is still that game's).
func (r *Registry) Quotes(venue string, f domain.Fixture, qs []domain.Quote, now time.Time) Level {
	type mk struct{ market, subject string }
	have := map[mk]bool{}
	for _, q := range qs {
		have[mk{q.Market, q.Subject}] = true
	}
	return r.level(now, func(t Target) bool {
		return (t.Venue == "" || t.Venue == venue) && (t.Market == "" || have[mk{t.Market, t.Subject}]) && sameFixture(t, f)
	})
}

// Market is the highest focus on market key `market` of any fixture of sport
// (for venues whose fetch unit spans a whole league, e.g. a Kalshi series).
func (r *Registry) Market(venue, sport, market string, now time.Time) Level {
	return r.level(now, func(t Target) bool {
		return (t.Venue == "" || t.Venue == venue) && t.Sport == sport && t.Market == market
	})
}
