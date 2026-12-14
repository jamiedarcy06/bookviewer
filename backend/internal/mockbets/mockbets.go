// Package mockbets keeps the user's paper trades: a bet flagged from the market
// inspector as one they would take, with no stake (sizing is the backtest's
// job). The server builds every bet from the live market at the moment of the
// click -- the book's own quote, the fair it was priced against and every other
// book's price on both sides -- never from prices the browser sends, so a bet
// records what was really on the board then.
//
// Until kickoff a tracker re-reads each open bet's market and keeps the book's
// price and the fair current; at kickoff they freeze as the closing line, so
// CLV = entry net x closing fair - 1. A market that leaves the board before the
// start keeps the last values seen (Closed says whether that was the close).
//
// Stored as one JSON file (DATA/mockbets.json), rewritten atomically on change:
// a few hundred bets is tiny, and the file is easy to read from research code.
package mockbets

import (
	"bookviewer/internal/consensus"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

// Price is one book's odds on both sides of the market (0 = no price that side).
type Price [3]float64

type Snapshot struct {
	At     time.Time        `json:"at"`
	Odds   float64          `json:"odds,omitempty"` // the bet book's price on the bet side (0 = not quoted)
	Net    float64          `json:"net,omitempty"`
	Fair   *float64         `json:"fair,omitempty"` // fair of the bet side; nil = no confident fair
	Reason string           `json:"reason,omitempty"`
	Books  map[string]Price `json:"books,omitempty"`
	// Market is the whole market as it stood (every book's quote, ladder,
	// limit and observation time), so the inspector can be re-opened on it.
	// Bets placed before 2026-11-12 13:30 Sydney have none (Books only).
	Market *domain.Market `json:"market,omitempty"`
}

type Bet struct {
	ID             string    `json:"id"`
	PlacedAt       time.Time `json:"placed_at"`
	Note           string    `json:"note,omitempty"`
	MarketID       string    `json:"market_id"`
	Sport          string    `json:"sport"`
	Match          string    `json:"match"`
	Start          time.Time `json:"start"`
	Market         string    `json:"market"`
	Subject        string    `json:"subject,omitempty"`
	Line           *float64  `json:"line,omitempty"`
	Side           int       `json:"side"`
	Outcome        string    `json:"outcome"`
	Opposite       string    `json:"opposite,omitempty"`
	Venue          string    `json:"venue"`
	VenueMarket    string    `json:"venue_market,omitempty"`
	VenueSelection string    `json:"venue_selection,omitempty"`
	Odds           float64   `json:"odds"`
	Net            float64   `json:"net"` // after the book's fee
	Fair           *float64  `json:"fair,omitempty"`
	EV             *float64  `json:"ev,omitempty"`
	FairReason     string    `json:"fair_reason,omitempty"`
	Depth          *float64  `json:"depth,omitempty"`
	Observed       time.Time `json:"observed"` // when the book's quote was read
	// Entry is the full board at the click (every book, both sides) and the
	// fair sources; Last is the latest re-read, frozen at kickoff.
	Entry   Snapshot        `json:"entry"`
	Sources []domain.Source `json:"sources,omitempty"`
	Last    *Snapshot       `json:"last,omitempty"`
	Closed  bool            `json:"closed,omitempty"` // Last is the closing line (taken at/after the start)
	// Moves is every change of the bet book's price on the bet side after the
	// click, until kickoff. SteadyAt is the last read still at the current price.
	Moves    []Move    `json:"moves,omitempty"`
	SteadyAt time.Time `json:"steady_at"`
	// CloseFair is the last confident fair of the bet side seen before
	// kickoff, at CloseFairAt. The final read often has none: in the last
	// minutes market makers pull from the exchanges (28-44c spreads) and the
	// fair model rightly refuses, which left CLV blank (2026-11-12). CLV uses
	// this, and the UI says how long before kickoff it was.
	CloseFair   *float64  `json:"close_fair,omitempty"`
	CloseFairAt time.Time `json:"close_fair_at,omitzero"`
	// Departed is every book that was on the board for this market at one
	// re-read and gone at the next, with its last quote: books pull player
	// props in the run-up to the tip (Polymarket clears its order books at its
	// listed start, which is the SCHEDULED time, ~10 min before the real tip),
	// so the close alone would hide what they last offered. A book that comes
	// back is removed again.
	Departed map[string]Departure `json:"departed,omitempty"`
}

// Departure is a book's last quote before it left the board. GoneAt is the
// tracker's first read without it, so it left in (Quote.Observed, GoneAt].
type Departure struct {
	Quote  domain.Quote `json:"quote"`
	GoneAt time.Time    `json:"gone_at"`
}

// Gone is one departed book as the inspector shows it. Known is false when the
// departure was not watched (the bet predates whole-market reads, or the
// server was down): then Odds are the book's price at the bet and no times.
type Gone struct {
	Venue    string     `json:"venue"`
	Odds     Price      `json:"odds"`
	Observed *time.Time `json:"observed,omitempty"`
	GoneAt   *time.Time `json:"gone_at,omitempty"`
	Known    bool       `json:"known"`
}

// GoneBy lists the books missing from snapshot sn that were on the board
// earlier: the watched departures, then any book quoted at the bet and absent
// from sn with no departure on record.
func (b Bet) GoneBy(sn Snapshot) []Gone {
	out := []Gone{}
	for v, d := range b.Departed {
		if _, still := sn.Books[v]; still {
			continue
		}
		obs, gone := d.Quote.Observed, d.GoneAt
		out = append(out, Gone{Venue: v, Odds: Price{d.Quote.Legs[0].Odds, d.Quote.Legs[1].Odds}, Observed: &obs, GoneAt: &gone, Known: true})
	}
	for v, p := range b.Entry.Books {
		if _, still := sn.Books[v]; still {
			continue
		}
		if _, watched := b.Departed[v]; watched {
			continue
		}
		at := b.Entry.At
		out = append(out, Gone{Venue: v, Odds: p, Observed: &at})
	}
	sort.Slice(out, func(i, j int) bool {
		a, c := out[i].GoneAt, out[j].GoneAt
		if (a == nil) != (c == nil) {
			return a != nil
		}
		if a != nil && !a.Equal(*c) {
			return a.Before(*c)
		}
		return out[i].Venue < out[j].Venue
	})
	return out
}

// noteDepartures records the books in prev's market that next no longer has,
// and forgets any that came back.
func noteDepartures(b *Bet, prev *Snapshot, next Snapshot, now time.Time) {
	if next.Market == nil {
		return
	}
	for v := range next.Market.Quotes {
		delete(b.Departed, v)
	}
	if prev == nil || prev.Market == nil {
		return
	}
	for v, q := range prev.Market.Quotes {
		if _, ok := next.Market.Quotes[v]; !ok {
			if b.Departed == nil {
				b.Departed = map[string]Departure{}
			}
			b.Departed[v] = Departure{Quote: q, GoneAt: now.UTC()}
		}
	}
}

// Move is one change of the bet book's price. A book is only read when its
// feed polls, so the move happened somewhere in (StillAt, SeenAt]: StillAt is
// the last read at the old price, SeenAt the first at the new one (both the
// quote's own observation times; a pull is stamped with the tracker's clock).
type Move struct {
	From    float64   `json:"from"`
	To      float64   `json:"to"` // 0 = the book stopped quoting this side
	StillAt time.Time `json:"still_at"`
	SeenAt  time.Time `json:"seen_at"`
	Fair    *float64  `json:"fair,omitempty"` // fair of the bet side when the move was seen
	// Kickoff: the book's last word was dropping this side within
	// KickoffWindow of the start and never quoting it again -- it closed the
	// market for the game, not pulled the price (derived, see markKickoff).
	Kickoff bool `json:"kickoff,omitempty"`
}

// KickoffWindow: a book that stops quoting the bet side this close to the
// start and never quotes it again went off for the game, not pulled it (books
// close pre-match markets at or a little before the scheduled start).
const KickoffWindow = 5 * time.Minute

// markKickoff flags the final move as the game going off when it is a pull
// seen within KickoffWindow of the start; every earlier move is a real move.
func markKickoff(b *Bet) {
	for i := range b.Moves {
		b.Moves[i].Kickoff = false
	}
	if n := len(b.Moves); n > 0 {
		if last := &b.Moves[n-1]; last.To == 0 && b.Start.Sub(last.SeenAt) <= KickoffWindow {
			last.Kickoff = true
		}
	}
}

// repair fixes bets written before move tracking was right (2026-11-12): no
// SteadyAt (placed before moves existed), and the moves that build recorded
// from it -- false pulls while the feeds warmed up after a restart, each with
// a zero StillAt. Their moves are dropped and re-learned from the next read,
// bracketed from the bet's own observation.
func repair(b *Bet) {
	bad := b.SteadyAt.IsZero()
	for _, m := range b.Moves {
		bad = bad || m.StillAt.IsZero()
	}
	if bad {
		b.Moves, b.SteadyAt = nil, b.Observed.UTC()
	}
	markKickoff(b)
	// Bets tracked before CloseFair existed: the latest read's fair, if any.
	if b.CloseFair == nil && b.Last != nil {
		noteFair(b, *b.Last)
	}
}

// Current is the bet book's price now, as far as the tracker has seen.
func (b Bet) Current() float64 {
	if n := len(b.Moves); n > 0 {
		return b.Moves[n-1].To
	}
	return b.Odds
}

// CLV is the entry's after-fee price against the closing (or latest) fair:
// the last confident fair before kickoff (CloseFair).
func (b Bet) CLV() *float64 {
	f := b.CloseFair
	if f == nil && b.Last != nil {
		f = b.Last.Fair
	}
	if f == nil {
		return nil
	}
	v := b.Net**f - 1
	return &v
}

// noteFair keeps the last confident fair seen before kickoff.
func noteFair(b *Bet, sn Snapshot) {
	if sn.Fair != nil {
		f := *sn.Fair
		b.CloseFair, b.CloseFairAt = &f, sn.At
	}
}

type Store struct {
	path  string
	mu    sync.Mutex
	bets  []Bet
	dirty time.Time // unsaved tracker reads since (zero = none)
}

// SaveEvery bounds how often the tracker rewrites the file for reads that
// change nothing but other books' prices; a move or a close saves at once.
const SaveEvery = time.Minute

func Open(path string) (*Store, error) {
	s := &Store{path: path}
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return s, nil
	}
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(raw, &s.bets); err != nil {
		return nil, fmt.Errorf("mock bets %s: %w", path, err)
	}
	for i := range s.bets {
		repair(&s.bets[i])
	}
	if err := s.mergeDepartures(path + ".departed.json"); err != nil {
		return nil, err
	}
	if err := s.mergeCloseFairs(path + ".closefair.json"); err != nil {
		return nil, err
	}
	return s, nil
}

func (s *Store) List() []Bet {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := append([]Bet(nil), s.bets...)
	sort.Slice(out, func(i, j int) bool { return out[i].PlacedAt.After(out[j].PlacedAt) })
	return out
}

// mergeDepartures applies a one-off backfill of departures rebuilt from the
// journal (bet id -> book -> departure) for bets placed before departures were
// watched, then renames the file so it applies once. A departure already on
// the bet is kept.
func (s *Store) mergeDepartures(path string) error {
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	var fill map[string]map[string]Departure
	if err := json.Unmarshal(raw, &fill); err != nil {
		return fmt.Errorf("mock bet departures %s: %w", path, err)
	}
	for i := range s.bets {
		b := &s.bets[i]
		for v, d := range fill[b.ID] {
			if _, ok := b.Departed[v]; ok {
				continue
			}
			if b.Departed == nil {
				b.Departed = map[string]Departure{}
			}
			b.Departed[v] = d
		}
	}
	if err := s.save(); err != nil {
		return err
	}
	return os.Rename(path, path+".applied")
}

// mergeCloseFairs applies a one-off backfill of closing fairs replayed from
// the journal (bet id -> {fair, at}) where it is later than the bet's own.
func (s *Store) mergeCloseFairs(path string) error {
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	var fill map[string]struct {
		Fair float64   `json:"fair"`
		At   time.Time `json:"at"`
	}
	if err := json.Unmarshal(raw, &fill); err != nil {
		return fmt.Errorf("mock bet closing fairs %s: %w", path, err)
	}
	for i := range s.bets {
		b := &s.bets[i]
		if f, ok := fill[b.ID]; ok && f.Fair > 0 && f.At.After(b.CloseFairAt) {
			v := f.Fair
			b.CloseFair, b.CloseFairAt = &v, f.At
		}
	}
	if err := s.save(); err != nil {
		return err
	}
	return os.Rename(path, path+".applied")
}

// Get returns one bet (with its stored markets).
func (s *Store) Get(id string) (Bet, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, b := range s.bets {
		if b.ID == id {
			return b, true
		}
	}
	return Bet{}, false
}

// Light is the bet without its stored markets (the list view's payload).
func (b Bet) Light() Bet {
	b.Entry.Market, b.Departed = nil, nil
	if b.Last != nil {
		l := *b.Last
		l.Market = nil
		b.Last = &l
	}
	return b
}

// Board rebuilds a snapshot's market for the inspector. One recorded whole is
// returned as is; an older snapshot (Books only) is rebuilt from its two-way
// prices -- no ladders, limits or observation times -- and recorded is false.
func (b Bet) Board(sn Snapshot) (m domain.Market, recorded bool) {
	if sn.Market != nil {
		return *sn.Market, true
	}
	a, c, _ := strings.Cut(b.Match, " v ")
	m = domain.Market{ID: b.MarketID, Key: b.Market, Subject: b.Subject, Line: b.Line,
		Fixture: domain.Fixture{Sport: b.Sport, NameA: a, NameB: c, Start: b.Start}, Quotes: map[string]domain.Quote{}}
	labels := [3]string{}
	labels[b.Side] = b.Outcome
 if domain.OutcomeCount(b.Market)==2 {labels[1-b.Side]=b.Opposite}
	for v, p := range sn.Books {
		q := domain.Quote{Market: b.Market, Subject: b.Subject, Line: b.Line, Observed: sn.At, EVEligible: true}
		for i := range q.Legs {
			q.Legs[i] = domain.Leg{Label: labels[i], Odds: p[i]}
		}
		m.Quotes[v] = q
	}
	return m, false
}

func (s *Store) save() error {
	raw, err := json.MarshalIndent(s.bets, "", " ")
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(s.path), 0o755); err != nil {
		return err
	}
	tmp := s.path + ".tmp"
	if err := os.WriteFile(tmp, raw, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, s.path)
}

var ErrStarted = errors.New("market has started: mock bets are pre-match only")

// Place records a bet on side of market m at venue, as the board stands now.
func (s *Store) Place(m domain.Market, venue string, side int, note string, now time.Time, c fair.Config) (Bet, error) {
	if side <0 || side >=domain.OutcomeCount(m.Key) {
		return Bet{}, errors.New("side is outside the market outcome count")
	}
	if !now.Before(m.Fixture.Start) || m.Fixture.Live {
		return Bet{}, ErrStarted
	}
	q, ok := m.Quotes[venue]
	if !ok || q.Legs[side].Odds <= 1 {
		return Bet{}, fmt.Errorf("%s has no price on that side", venue)
	}
	leg := q.Legs[side]
	// Priced as the board prices a bet: an exchange's dust top is skipped.
	odds, depth := fair.BetPrice(venue, leg, c)
	if odds <= 1 {
		return Bet{}, fmt.Errorf("%s has less than $%g on that side", venue, c.ExchangeDepth())
	}
	id := make([]byte, 6)
	_, _ = rand.Read(id)
	b := Bet{
		ID: hex.EncodeToString(id), PlacedAt: now.UTC(), Note: note,
		MarketID: m.ID, Sport: m.Fixture.Sport, Match: m.Fixture.NameA + " v " + m.Fixture.NameB, Start: m.Fixture.Start,
		Market: m.Key, Subject: m.Subject, Line: m.Line, Side: side, Outcome: leg.Label, Opposite: oppositeLabel(m,q,side),
		Venue: venue, VenueMarket: leg.VenueMarket, VenueSelection: leg.VenueSelection,
		Odds: odds, Net: fair.Net(venue, odds), Observed: q.Observed, SteadyAt: q.Observed.UTC(), Depth: depth,
	}
	b.Entry = snapshot(m, venue, side, now, c)
	f := fair.Blend(m, venue, now, c)
	b.Sources = f.Sources
	b.Fair, b.FairReason = b.Entry.Fair, b.Entry.Reason
	if b.Fair != nil {
		ev := b.Net**b.Fair - 1
		b.EV = &ev
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.bets = append(s.bets, b)
	if err := s.save(); err != nil {
		s.bets = s.bets[:len(s.bets)-1]
		return Bet{}, err
	}
	return b, nil
}

func (s *Store) Delete(id string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	for i, b := range s.bets {
		if b.ID == id {
			s.bets = append(s.bets[:i], s.bets[i+1:]...)
			_ = s.save()
			return true
		}
	}
	return false
}

// snapshot reads the bet book's price and fair (the book's own quote excluded
// from the fair, as the inspector does: excluding a sportsbook changes nothing,
// an exchange is never priced against itself) and every book's two-way price.
func snapshot(m domain.Market, venue string, side int, now time.Time, c fair.Config) Snapshot {
	sn := Snapshot{At: now.UTC(), Books: map[string]Price{}}
	for v, q := range m.Quotes {
		sn.Books[v] = Price{q.Legs[0].Odds, q.Legs[1].Odds, q.Legs[2].Odds}
	}
	mc := m
	mc.Quotes = make(map[string]domain.Quote, len(m.Quotes))
	for v, q := range m.Quotes {
		mc.Quotes[v] = q
	}
	sn.Market = &mc
	if q, ok := m.Quotes[venue]; ok && q.Legs[side].Odds > 1 {
		if odds, _ := fair.BetPrice(venue, q.Legs[side], c); odds > 1 {
			sn.Odds = odds
			sn.Net = fair.Net(venue, sn.Odds)
		}
	}
	// Blend, else the books' consensus (the closing line when the exchanges
	// are too wide); at placement Blend is what priced the bet.
	f := consensus.Closing(m, venue, now, c)
	switch {
	case !f.Confident || f.Reason != "":
		sn.Reason = f.Reason
		if sn.Reason == "" {
			sn.Reason = "no confident fair"
		}
	case f.Prob[side] > 0:
		p := f.Prob[side]
		sn.Fair = &p
	}
	return sn
}

// OpenMarkets lists the market ids of every open bet.
func (s *Store) OpenMarkets() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	var ids []string
	for _, b := range s.bets {
		if !b.Closed {
			ids = append(ids, b.MarketID)
		}
	}
	return ids
}

// Track re-reads every open bet's market each interval until its start.
// markets returns the live board (engine.DisplayMarkets).
func (s *Store) Track(ctx context.Context, interval time.Duration, markets func(time.Time) []domain.Market, c func() fair.Config) {
	t := time.NewTicker(interval)
	defer t.Stop()
	for {
		s.update(time.Now(), markets, c())
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

func (s *Store) update(now time.Time, markets func(time.Time) []domain.Market, c fair.Config) {
	s.mu.Lock()
	open := 0
	for _, b := range s.bets {
		if !b.Closed {
			open++
		}
	}
	s.mu.Unlock()
	if open == 0 {
		return
	}
	// DisplayMarkets drops started games, so read the board first and decide
	// closes from the clock afterwards.
	byID := map[string]domain.Market{}
	// The newest read of each (fixture, book): a book that re-read the game
	// but no longer lists the bet's market really pulled it; one that hasn't
	// (still loading after a restart, feed down) tells us nothing.
	read := map[string]time.Time{}
	for _, m := range markets(now) {
		byID[m.ID] = m
		for v, q := range m.Quotes {
			if k := m.Fixture.ID + "|" + v; q.Observed.After(read[k]) {
				read[k] = q.Observed
			}
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	urgent := false
	for i := range s.bets {
		b := &s.bets[i]
		if b.Closed {
			continue
		}
		m, ok := byID[b.MarketID]
		if ok && now.Before(m.Fixture.Start) && !m.Fixture.Live {
			sn := snapshot(m, b.Venue, b.Side, now, c)
			if b.Last == nil || !same(*b.Last, sn) {
				if s.dirty.IsZero() {
					s.dirty = now
				}
			}
			noteDepartures(b, b.Last, sn, now)
			noteFair(b, sn)
			b.Last = &sn
			if m.Fixture.Start != b.Start {
				b.Start, urgent = m.Fixture.Start, true
			}
			if observeMove(b, m, sn, read[m.Fixture.ID+"|"+b.Venue]) {
				urgent = true
			}
			markKickoff(b)
		} else if !now.Before(b.Start) {
			// Kicked off (or pulled at the start): the last read is the close.
			b.Closed, urgent = true, true
			markKickoff(b)
		}
	}
	if urgent || (!s.dirty.IsZero() && now.Sub(s.dirty) >= SaveEvery) {
		if s.save() == nil {
			s.dirty = time.Time{}
		}
	}
}

// observeMove appends a Move when the bet book's price on the bet side differs
// from the last one seen, else advances SteadyAt. Every time is the book's own
// observation time: the quote's when it lists the market (side priced or not);
// when it doesn't, gameRead -- the book's newest read of any market of this
// game -- and only if that read is newer than SteadyAt, else nothing new is
// known (caught live 2026-11-12: right after a restart the board had the
// markets before TAB/PointsBet had loaded, and those read as pulls).
func observeMove(b *Bet, m domain.Market, sn Snapshot, gameRead time.Time) bool {
	price, seen := 0.0, gameRead.UTC()
	if q, ok := m.Quotes[b.Venue]; ok {
		price, seen = sn.Odds, q.Observed.UTC()
	}
	if !seen.After(b.SteadyAt) {
		return false
	}
	if math.Abs(price-b.Current()) < 1e-9 {
		b.SteadyAt = seen
		return false
	}
	b.Moves = append(b.Moves, Move{From: b.Current(), To: price, StillAt: b.SteadyAt, SeenAt: seen, Fair: sn.Fair})
	b.SteadyAt = seen
	return true
}

func same(a, b Snapshot) bool {
	eq := func(x, y *float64) bool {
		return (x == nil) == (y == nil) && (x == nil || math.Abs(*x-*y) < 1e-9)
	}
	if a.Odds != b.Odds || !eq(a.Fair, b.Fair) || a.Reason != b.Reason || len(a.Books) != len(b.Books) {
		return false
	}
	for k, v := range a.Books {
		if b.Books[k] != v {
			return false
		}
	}
	return true
}

func oppositeLabel(m domain.Market,q domain.Quote,side int)string{if domain.OutcomeCount(m.Key)==2{return q.Legs[1-side].Label};return ""}

// OpenFixtures is the game of every open bet (the CLV-only gate's list).
// Bets placed before 2026-11-12 13:30 carry no market snapshot and are skipped.
func (s *Store) OpenFixtures() []domain.Fixture {
	s.mu.Lock()
	defer s.mu.Unlock()
	var fs []domain.Fixture
	for _, b := range s.bets {
		if b.Closed {
			continue
		}
		m := b.Entry.Market
		if b.Last != nil && b.Last.Market != nil {
			m = b.Last.Market
		}
		if m != nil && m.Fixture.TeamA != "" {
			fs = append(fs, m.Fixture)
		}
	}
	return fs
}
