package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/focus"
	"sort"
	"sync"
	"time"
)

// Bound cold slate work so a large college board cannot hold back all of its
// observations for minutes. Callers set the pinned/rotating card budget.
// Unvisited snapshots keep their original timestamps and expire.
type cardCache struct {
	mu     sync.Mutex
	sports map[string]*cardSport
	venue  string // set by chooseLimit; names the book for sgmHarvest
	// maxAge drops a card not re-read within it (0 = 5 min). TAB's is
	// longer: its passes are throttled to stay under Akamai's volume block.
	maxAge time.Duration
}
type cardSport struct {
	next     int
	rotating int
	prefix   int // focused + pinned cards ahead of the rotating ones last choose
	cards    map[string]cardResult
}
type cardResult struct {
	f        domain.Fixture
	quotes   []domain.Quote
	at       time.Time
	complete bool
}

func (c *cardCache) state(sport string) *cardSport {
	if c.sports == nil {
		c.sports = map[string]*cardSport{}
	}
	s := c.sports[sport]
	if s == nil {
		s = &cardSport{cards: map[string]cardResult{}}
		c.sports[sport] = s
	}
	return s
}
func (c *cardCache) choose(sport string, fs []domain.Fixture) []domain.Fixture {
	return c.chooseLimit("", sport, fs, 12, 4)
}

// chooseLimit picks this fetch's cards: focused games first (+EV on this
// venue, or open in the inspector -- focus.Default), at most half the limit
// and only once their card is focus.MinAge old, then the soonest `pinned`,
// then the rotation over the rest (skipping any already taken).
func (c *cardCache) chooseLimit(venue, sport string, fs []domain.Fixture, limit, pinned int) []domain.Fixture {
	c.mu.Lock()
	defer c.mu.Unlock()
	if venue != "" {
		c.venue = venue
	}
	s := c.state(sport)
	unique := make([]domain.Fixture, 0, len(fs))
	ids := map[string]bool{}
	for _, f := range fs {
		if !ids[f.ID] {
			ids[f.ID] = true
			unique = append(unique, f)
		}
	}
	fs = unique
	sort.Slice(fs, func(i, j int) bool {
		if fs[i].Start.Equal(fs[j].Start) {
			return fs[i].ID < fs[j].ID
		}
		return fs[i].Start.Before(fs[j].Start)
	})
	seen := map[string]bool{}
	for _, f := range fs {
		seen[f.ID] = true
	}
	for id := range s.cards {
		if !seen[id] {
			delete(s.cards, id)
		}
	}
	if len(fs) <= limit {
		s.rotating = 0
		return fs
	}
	now := time.Now()
	type cand struct {
		f     domain.Fixture
		level focus.Level
		at    time.Time
	}
	cands := []cand{}
	for _, f := range fs {
		l := focus.Default.Fixture(venue, f, now)
		if l == focus.None {
			continue
		}
		at := s.cards[f.ID].at
		if at.IsZero() || now.Sub(at) >= focus.MinAge(l) {
			cands = append(cands, cand{f, l, at})
		}
	}
	sort.SliceStable(cands, func(i, j int) bool {
		if cands[i].level != cands[j].level {
			return cands[i].level > cands[j].level
		}
		return cands[i].at.Before(cands[j].at)
	})
	out := []domain.Fixture{}
	taken := map[string]bool{}
	for _, x := range cands {
		if len(out) >= limit/2 {
			break
		}
		out = append(out, x.f)
		taken[x.f.ID] = true
	}
	for _, f := range fs[:pinned] {
		if !taken[f.ID] {
			out = append(out, f)
			taken[f.ID] = true
		}
	}
	s.prefix = len(out)
	rest := fs[pinned:]
	s.rotating = len(rest)
	advanced := 0
	for len(out) < limit && advanced < len(rest) {
		f := rest[(s.next+advanced)%len(rest)]
		advanced++
		if !taken[f.ID] {
			out = append(out, f)
			taken[f.ID] = true
		}
	}
	s.next = (s.next + advanced) % len(rest)
	return out
}

// A deadline can interrupt the chosen batch. Advance only past attempted
// rotating cards, so the unvisited tail is first next time, even on failures.
func (c *cardCache) finish(sport string, selected, pinned, attempted int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.state(sport)
	if s.rotating == 0 {
		return
	}
	unvisited := max(0, selected-max(pinned, s.prefix, attempted))
	s.next = ((s.next-unvisited)%s.rotating + s.rotating) % s.rotating
}
func (c *cardCache) put(sport string, f domain.Fixture, qs []domain.Quote, at time.Time, complete bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	qs = sgmHarvest(c.venue, f, qs)
	c.state(sport).cards[f.ID] = cardResult{f, qs, at, complete}
}
func (c *cardCache) batch(b domain.Batch) domain.Batch {
	return c.batchWith(b, eligible)
}

// batchScheduled is batch for books whose start stamp is the scheduled slot
// (PointsBet, Betr, Kambi's Unibet/TABtouch: NBA 00:00 for a 00:10 tip). With
// plain eligible their games vanished at the scheduled time while the book
// was still taking bets (PointsBet Hornets v Suns, 2026-11-13: dark 12 min
// before the canonical start). Their listings drop a game once it's live.
func (c *cardCache) batchScheduled(b domain.Batch) domain.Batch {
	return c.batchWith(b, eligibleScheduled)
}

func (c *cardCache) batchWith(b domain.Batch, ok func(domain.Fixture, time.Time) bool) domain.Batch {
	c.mu.Lock()
	defer c.mu.Unlock()
	b.Fixtures = nil
	b.Quotes = nil
	b.CompleteFixtures = nil
	b.At = time.Now().UTC()
	for id, card := range c.state(b.Sport).cards {
		maxAge := c.maxAge
		if maxAge == 0 {
			maxAge = 5 * time.Minute
		}
		if !ok(card.f, b.At) || b.At.Sub(card.at) > maxAge {
			continue
		}
		b.Fixtures = append(b.Fixtures, card.f)
		b.Quotes = append(b.Quotes, card.quotes...)
		if card.complete {
			b.CompleteFixtures = append(b.CompleteFixtures, id)
		}
	}
	return b
}

func (c *cardCache) setMaxAge(d time.Duration) {
	c.mu.Lock()
	c.maxAge = d
	c.mu.Unlock()
}
