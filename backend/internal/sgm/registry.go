// Package sgm prices same-game multis: the same set of legs (canonical
// markets + sides from the engine) quoted by every Australian book at once,
// through each book's own logged-out pricing endpoint (docs/sgm_pricing.txt).
//
// The books' native selection ids never enter domain/engine/journal: the
// feeds hand them to this package's Registry as they parse (feeds/sgm_refs.go)
// and strip them from the legs. A leg is found again by what survives into
// the engine unchanged -- venue, the fixture's canonical team codes, market
// key, line, side and the book's own market/selection text (Leg.VenueMarket /
// VenueSelection). Player subjects are NOT part of the key: the engine may
// rename them (reconcilePlayers), the book's own selection text it never does.
package sgm

import (
	"bookviewer/internal/domain"
	"fmt"
	"sync"
	"time"
)

// Keep a ref this long after it was last seen; the feeds re-deliver every
// card they revisit, and nothing is priced past a game's start anyway.
const refTTL = 36 * time.Hour

type entry struct {
	val string
	at  time.Time
}

type Registry struct {
	mu     sync.RWMutex
	legs   map[string]entry
	events map[string]entry
	puts   int
}

// Default is the process-wide registry the feeds fill and the pricer reads.
var Default = &Registry{}

func gameKey(venue string, f domain.Fixture) string {
	return venue + "\x00" + f.Sport + "\x00" + f.TeamA + "\x00" + f.TeamB
}

// LegKey identifies one book selection of one game. q is the book's own quote
// (its Market/Line), l the leg on `side`.
func LegKey(venue string, f domain.Fixture, q domain.Quote, side int, l domain.Leg) string {
	line := ""
	if q.Line != nil {
		line = fmt.Sprintf("%.4f", *q.Line)
	}
	return gameKey(venue, f) + "\x00" + q.Market + "\x00" + line + "\x00" + fmt.Sprint(side) + "\x00" + l.VenueMarket + "\x00" + l.VenueSelection
}

func (r *Registry) PutLeg(key, ref string, now time.Time) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.legs == nil {
		r.legs = map[string]entry{}
	}
	r.legs[key] = entry{ref, now}
	r.puts++
	if r.puts%5000 == 0 {
		r.prune(now)
	}
}

// PutEvent stores the book's game-level ids (its event id, or Sportsbet's
// class|competition|event external ids).
func (r *Registry) PutEvent(venue string, f domain.Fixture, ref string, now time.Time) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.events == nil {
		r.events = map[string]entry{}
	}
	r.events[gameKey(venue, f)] = entry{ref, now}
}

func (r *Registry) Leg(key string) (string, bool) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	e, ok := r.legs[key]
	return e.val, ok
}

func (r *Registry) Event(venue string, f domain.Fixture) (string, bool) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	e, ok := r.events[gameKey(venue, f)]
	return e.val, ok
}

func (r *Registry) prune(now time.Time) {
	for k, e := range r.legs {
		if now.Sub(e.at) > refTTL {
			delete(r.legs, k)
		}
	}
	for k, e := range r.events {
		if now.Sub(e.at) > refTTL {
			delete(r.events, k)
		}
	}
}

// Size reports how many leg and event refs are held (health/diagnostics).
func (r *Registry) Size() (legs, events int) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return len(r.legs), len(r.events)
}
