package feeds

import (
	"sort"
	"sync"
	"time"
)

// MappingMiss is one native market name a feed read and could not map to an
// align key -- so it never reaches the board. The /mappings page lists
// these so a book's new or renamed market (TAB's "Player Points Pick Your
// Own Line", 2026-11-11) shows up instead of silently going missing.
type MappingMiss struct {
	Venue     string    `json:"venue"`
	Sport     string    `json:"sport"`
	Market    string    `json:"market"`
	Sample    string    `json:"sample,omitempty"`
	Seen      int       `json:"seen"`
	FirstSeen time.Time `json:"first_seen"`
	LastSeen  time.Time `json:"last_seen"`
}

const maxMisses = 20000

var misses = struct {
	sync.Mutex
	m map[[3]string]*MappingMiss
}{m: map[[3]string]*MappingMiss{}}

func noteUnmapped(venue, sport, market, sample string) {
	if market == "" {
		return
	}
	now := time.Now()
	k := [3]string{venue, sport, market}
	misses.Lock()
	defer misses.Unlock()
	x := misses.m[k]
	if x == nil {
		if len(misses.m) >= maxMisses {
			return
		}
		x = &MappingMiss{Venue: venue, Sport: sport, Market: market, FirstSeen: now}
		misses.m[k] = x
	}
	x.Seen++
	x.LastSeen = now
	if sample != "" {
		x.Sample = sample
	}
}

// UnmappedMarkets returns every miss seen since start, newest first.
func UnmappedMarkets() []MappingMiss {
	misses.Lock()
	out := make([]MappingMiss, 0, len(misses.m))
	for _, x := range misses.m {
		out = append(out, *x)
	}
	misses.Unlock()
	sort.Slice(out, func(i, j int) bool {
		if !out[i].LastSeen.Equal(out[j].LastSeen) {
			return out[i].LastSeen.After(out[j].LastSeen)
		}
		return out[i].Market < out[j].Market
	})
	return out
}

func first(xs []any) any {
	if len(xs) == 0 {
		return nil
	}
	return xs[0]
}
