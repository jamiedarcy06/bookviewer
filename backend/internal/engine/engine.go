package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/identity"
	"bookviewer/internal/journal"
	"context"
	"encoding/json"
	"fmt"
	"math"
	"reflect"
	"sort"
	"strings"
	"sync"
	"time"
)

type Sink interface {
	Append(context.Context, []journal.Record) (<-chan error, error)
}
type Engine struct {
	mu         sync.RWMutex
	fixtures   map[string]domain.Fixture
	starts     map[string]map[string]time.Time
	markets    map[string]domain.Market
	scope      map[string]map[string]bool
	sink       Sink
	config     fair.Config
	generation uint64
	depth      map[string]domain.Depth
	seenAt     map[string]time.Time
	// Poly US instrument refs ("slug|long"/"slug|short") by venue, market and
	// leg label, learnt from any feed that carries them (Unabated, the slug
	// resolver) so a relay quoting the same leg without one (PickTheOdds)
	// still reads that instrument's order book.
	refs map[string]string
	// Canonical player spellings per fixture (players.go).
	players map[string]map[string]bool
	// Books that withdrew a market, with their last quote, until they quote
	// it again or the fixture is pruned: the live inspector greys them out
	// with their last fetch instead of silently dropping the row (Inspect).
	gone map[string]*goneMarket
	// Board pricing memo (board_memo.go): write versions of every market and
	// depth book (from one counter, so a deleted-then-recreated key never
	// repeats a version), and the last BoardView's per-market results.
	seq       uint64
	ver       map[string]uint64
	depthVer  map[string]uint64
	memoMu    sync.Mutex
	memo      map[string]*memoEntry
	memoHits  int
	memoBuilt int
	memoWhy   map[string]int
	// mutableQuotes: Restore (research replay) writes stored quote maps in
	// place, so views must copy them. On the live path a view may share a
	// market's stored map (marketView), recorded in shared; Apply then
	// replaces that map instead of writing it (copy-on-write only for maps a
	// view holds: cloning on every write was ~310 MB/s of garbage, since
	// streamed books touch the same markets many times a second).
	mutableQuotes bool
	sharedMu      sync.Mutex
	shared        map[string]bool
}

// shareQuotes records that a view handed out market id's stored quote map.
// Called with e.mu held for reading (several readers at once).
func (e *Engine) shareQuotes(id string) {
	e.sharedMu.Lock()
	if e.shared == nil {
		e.shared = map[string]bool{}
	}
	e.shared[id] = true
	e.sharedMu.Unlock()
}

// ownQuotes returns market id's quote map ready to write: the stored map
// itself unless a view holds it, else a copy (and the copy is unshared).
// Caller holds e.mu for writing.
// unshare forgets a deleted market. Caller holds e.mu for writing.
func (e *Engine) unshare(id string) {
	e.sharedMu.Lock()
	delete(e.shared, id)
	e.sharedMu.Unlock()
}

func (e *Engine) ownQuotes(id string, quotes map[string]domain.Quote) map[string]domain.Quote {
	e.sharedMu.Lock()
	held := e.shared[id]
	delete(e.shared, id)
	e.sharedMu.Unlock()
	if quotes == nil {
		return map[string]domain.Quote{}
	}
	if !held {
		return quotes
	}
	out := make(map[string]domain.Quote, len(quotes)+1)
	for v, q := range quotes {
		out[v] = q
	}
	return out
}

// Departure is a book that quoted a market and no longer does, as the live
// inspector shows it. Quote is its last quote (Observed = the last fetch that
// still carried it). How is "withdrawn" (a fetch came back without it; GoneAt
// = that fetch) or "stale" (the feed stopped refreshing it; GoneAt = when it
// aged past the freshness limit).
type Departure struct {
	Venue  string       `json:"venue"`
	Quote  domain.Quote `json:"quote"`
	GoneAt time.Time    `json:"gone_at"`
	How    string       `json:"how"`
}
type goneMarket struct {
	shell  domain.Market // ID, fixture, key, subject, line; no quotes
	venues map[string]Departure
}

func New(sink Sink, c fair.Config) *Engine {
	return &Engine{fixtures: map[string]domain.Fixture{}, starts: map[string]map[string]time.Time{}, markets: map[string]domain.Market{}, scope: map[string]map[string]bool{}, sink: sink, config: c, depth: map[string]domain.Depth{}, seenAt: map[string]time.Time{}, refs: map[string]string{}, players: map[string]map[string]bool{}, gone: map[string]*goneMarket{}, ver: map[string]uint64{}, depthVer: map[string]uint64{}}
}
func (e *Engine) Apply(ctx context.Context, b domain.Batch) error {
	if !domain.ValidSport(b.Sport) || b.Venue == "" || b.At.IsZero() {
		return fmt.Errorf("invalid batch identity")
	}
	if b.At.After(time.Now().Add(5 * time.Second)) {
		return fmt.Errorf("batch timestamp is in the future")
	}
	for _, q := range b.Quotes {
		if err := q.Validate(); err != nil {
			return err
		}
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	now := b.At
	mappings := map[string]string{}
	fixtures := map[string]domain.Fixture{}
	startMaps := map[string]map[string]time.Time{}
	for _, f := range b.Fixtures {
		if f.ID == "" || f.TeamA == "" || f.TeamB == "" || f.TeamA == f.TeamB || f.Sport != b.Sport {
			return fmt.Errorf("invalid fixture")
		}
		// Only the next 24h enter acquisition/model state. No racing/MLB path exists.
		// A venue's own stamp may be the scheduled slot rather than the tip
		// (domain.StartGrace); the canonical start below is the real gate.
		if !f.Start.After(now.Add(-domain.StartGrace)) || f.Start.After(now.Add(domain.Horizon(f.Sport))) || f.Live {
			continue
		}
		key := ""
		tol := 3 * time.Hour
		if b.Sport == "ncaaf" {
			tol = 30 * time.Hour
		}
		// Tennis starts are order-of-play estimates ("not before", second on
		// court), hours apart across venues; two players meet once a
		// tournament, so a day's window can't merge two different matches.
		if b.Sport == "tennis" {
			tol = 24 * time.Hour
		}
		for id, known := range e.fixtures {
			if known.Sport == f.Sport && known.TeamA == f.TeamA && known.TeamB == f.TeamB && known.Start.Sub(f.Start).Abs() <= tol {
				if key != "" {
					return fmt.Errorf("ambiguous repeated fixture")
				}
				key = id
			}
		}
		if key == "" {
			for id, known := range fixtures {
				if known.Sport == f.Sport && known.TeamA == f.TeamA && known.TeamB == f.TeamB && known.Start.Sub(f.Start).Abs() <= tol {
					key = id
					break
				}
			}
		}
		if key == "" {
			key = domain.ID(f.Sport, f.TeamA, f.TeamB, f.Start.UTC().Format("2006-01-02T15"))
		}
		raw := f.ID
		f.ID = key
		ss := map[string]time.Time{}
		for v, t := range e.starts[key] {
			ss[v] = t
		}
		ss[b.Venue] = f.Start
		stamps := make([]time.Time, 0, len(ss))
		for _, t := range ss {
			stamps = append(stamps, t)
		}
		sort.Slice(stamps, func(i, j int) bool { return stamps[i].Before(stamps[j]) })
		f.Start = stamps[(len(stamps)-1)/2]
		if !f.Start.After(now) {
			continue
		}
		mappings[raw] = key
		startMaps[key] = ss
		fixtures[key] = f
	}
	records := []journal.Record{}
	for id, f := range fixtures {
		if old, ok := e.fixtures[id]; !ok || old != f {
			records = append(records, journal.NewRecord("fixture", id, b.Venue, now, f))
		}
	}
	// Apply only ever touches b.Venue's slot of a market, so it stages that one
	// slot per market (staged) instead of cloning every touched market's whole
	// quote map: the clone per delivered quote was ~40% of the server's
	// allocation (1.65 TB in 2h, 2026-11-27) and most of its GC. Nothing is
	// written to e.markets until the journal accepts the batch, as before.
	updates := map[string]*stagedSlot{}
	seen := map[string]bool{}
	complete := map[string]bool{}
	withdrawn := map[string]Departure{}
	for _, raw := range b.CompleteFixtures {
		if id := mappings[raw]; id != "" {
			complete[id] = true
		}
	}
	feed := b.Feed
	if feed == "" {
		feed = b.Venue
	}
	// A venue's slot can be fed by its own collector and by relays (PickTheOdds,
	// Unabated). Each feed tracks and withdraws only the quotes it delivered.
	scope := b.Venue + ":" + b.Sport
	if feed != b.Venue {
		scope = feed + ">" + scope
	}
	for _, q := range e.reconcilePlayers(b.Quotes, mappings) {
		// Reject malformed player subjects across every feed before they can
		// enter comparisons, fair prices or the market tape.
		if strings.Contains(q.Market, "_player_") && !identity.IndividualPlayer(q.Subject) {
			continue
		}
		key := mappings[q.Fixture]
		if key == "" {
			continue
		}
		q.Fixture = key
		if q.Observed.After(now.Add(5 * time.Second)) {
			return fmt.Errorf("quote observed after delivery")
		}
		id := q.Identity()
		seen[id] = true
		st, ok := updates[id]
		var prev domain.Quote
		var exists bool
		if ok {
			prev, exists = st.q, st.set
		} else {
			prev, exists = e.markets[id].Quotes[b.Venue]
		}
		q.Feed = ""
		if feed != b.Venue {
			q.Feed = feed
		}
		if b.Venue == "polymarket_us" {
			e.fillRefs(b.Venue, id, &q)
		}
		if exists && !e.replaces(prev, q, b.Venue, now) {
			continue
		}
		same := exists && sameQuote(prev, q)
		if !same {
			records = append(records, journal.NewRecord("quote", id, b.Venue, q.Observed, q))
		} else if q.Observed.Sub(e.seenAt[id+":"+b.Venue]) >= time.Minute {
			records = append(records, journal.NewRecord("seen", id, b.Venue, q.Observed, nil))
		}
		// Source freshness lives independently of whether its prices moved.
		if !ok {
			st = &stagedSlot{meta: domain.Market{ID: id, Fixture: fixtures[key], Key: q.Market, Subject: q.Subject, Line: q.Line}}
			updates[id] = st
		}
		st.q, st.set = q, true
	}
	if !b.Partial || len(complete) > 0 {
		for id := range e.scope[scope] {
			if b.Partial && !complete[e.markets[id].Fixture.ID] {
				continue
			}
			if seen[id] {
				continue
			}
			// Every id here is unseen, so none was staged by the quote loop.
			old := e.markets[id]
			if owner(old.Quotes[b.Venue], b.Venue) != feed {
				continue // another feed's quote holds the slot now
			}
			if q, had := old.Quotes[b.Venue]; had {
				withdrawn[id] = Departure{Venue: b.Venue, Quote: q, GoneAt: now, How: "withdrawn"}
			}
			meta := old
			meta.Quotes = nil
			updates[id] = &stagedSlot{meta: meta}
			records = append(records, journal.NewRecord("withdraw", id, b.Venue, now, nil))
		}
	}
	if len(records) > 0 && e.sink != nil {
		enqueue, cancel := context.WithTimeout(ctx, 100*time.Millisecond)
		defer cancel()
		receipt, err := e.sink.Append(enqueue, records)
		if err != nil {
			return fmt.Errorf("recording backpressure; update not accepted: %w", err)
		}
		// The writer owns immutable accepted batches and retries until committed.
		// Waiting on disk is deliberately outside acquisition/model execution.
		go func() { <-receipt }()
	}
	for id, f := range fixtures {
		e.fixtures[id] = f
		e.starts[id] = startMaps[id]
	}
	for id, st := range updates {
		m := e.markets[id]
		// A stored map a view holds (BoardView's memo, the shared board,
		// depth loops: marketView shares it when nothing in it changes) is
		// copied before the write, never written under its reader.
		if st.set {
			quotes := e.ownQuotes(id, m.Quotes)
			quotes[b.Venue] = st.q
			m = st.meta
			m.Quotes = quotes
		} else if _, had := m.Quotes[b.Venue]; had {
			m.Quotes = e.ownQuotes(id, m.Quotes)
			delete(m.Quotes, b.Venue)
		}
		if q, ok := m.Quotes[b.Venue]; ok && q.Observed.Sub(e.seenAt[id+":"+b.Venue]) >= time.Minute {
			e.seenAt[id+":"+b.Venue] = q.Observed
		}
		if d, ok := withdrawn[id]; ok {
			g := e.gone[id]
			if g == nil {
				g = &goneMarket{shell: domain.Market{ID: m.ID, Fixture: m.Fixture, Key: m.Key, Subject: m.Subject, Line: m.Line}, venues: map[string]Departure{}}
				e.gone[id] = g
			}
			g.venues[b.Venue] = d
		} else if g := e.gone[id]; g != nil {
			if _, back := m.Quotes[b.Venue]; back {
				delete(g.venues, b.Venue)
				if len(g.venues) == 0 {
					delete(e.gone, id)
				}
			}
		}
		if len(m.Quotes) == 0 {
			delete(e.markets, id)
			delete(e.ver, id)
			e.unshare(id)
		} else {
			e.markets[id] = m
			e.touchMarket(id)
		}
	}
	if b.Partial {
		if e.scope[scope] == nil {
			e.scope[scope] = map[string]bool{}
		}
		for id, st := range updates {
			if !st.set || owner(st.q, b.Venue) != feed {
				delete(e.scope[scope], id)
			}
		}
		for id := range e.scope[scope] {
			if complete[e.markets[id].Fixture.ID] && !seen[id] {
				delete(e.scope[scope], id)
			}
		}
		for id := range seen {
			if owner(e.markets[id].Quotes[b.Venue], b.Venue) == feed {
				e.scope[scope][id] = true
			}
		}
	} else {
		owned := map[string]bool{}
		for id := range seen {
			if owner(e.markets[id].Quotes[b.Venue], b.Venue) == feed {
				owned[id] = true
			}
		}
		e.scope[scope] = owned
	}
	e.generation++
	return nil
}

// stagedSlot is one market's pending change to the delivering venue's slot:
// set to q, or (set false) withdrawn. meta is the market's identity as it
// will be stored when set (Quotes nil).
type stagedSlot struct {
	meta domain.Market
	q    domain.Quote
	set  bool
}

func owner(q domain.Quote, venue string) string {
	if q.Feed != "" {
		return q.Feed
	}
	return venue
}

// replaces decides whether q may take over prev's slot. Same feed: only
// out-of-order delivery is refused. Different feeds: a stale holder always
// yields; a fresh direct quote never yields to a relay; between relays the
// newer PRICE wins (a relay's observation time is when it last checked, not
// when the price was set -- PickTheOdds stamps its socket's heartbeat).
func (e *Engine) replaces(prev, q domain.Quote, venue string, now time.Time) bool {
	if owner(prev, venue) == owner(q, venue) {
		return !q.Observed.Before(prev.Observed)
	}
	if !fair.Fresh(prev, now, e.config) {
		return true
	}
	if prev.Feed == "" {
		return false
	}
	if q.Feed == "" {
		return true
	}
	return q.PriceAt().After(prev.PriceAt())
}

// sameQuote is reflect.DeepEqual(a, b) with Observed ignored, written out by
// field: DeepEqual boxed both ~700-byte quotes onto the heap on every
// delivered quote (164 GB allocated in 2h, 2026-11-27). Times compare with
// == (DeepEqual also deep-compares distinct *Location pointers, so this is at
// most stricter: an extra journal record, never a missed one).
// TestSameQuoteCoversEveryField fails when a field is added to Quote, Leg,
// BookPrice or Level: compare it here too.
func sameQuote(a, b domain.Quote) bool {
	if a.Stale != b.Stale || a.Fixture != b.Fixture || a.Market != b.Market || a.Subject != b.Subject ||
		a.EVEligible != b.EVEligible || a.Feed != b.Feed || !samePtr(a.Line, b.Line) {
		return false
	}
	for i := range a.Legs {
		if !sameLeg(&a.Legs[i], &b.Legs[i]) {
			return false
		}
	}
	return true
}

func sameLeg(a, b *domain.Leg) bool {
	return a.SourceAt == b.SourceAt && a.Delayed == b.Delayed && a.Label == b.Label && a.Odds == b.Odds &&
		a.Bid == b.Bid && a.Ask == b.Ask && a.Ref == b.Ref && a.Via == b.Via && a.DepthAt == b.DepthAt &&
		a.DepthVia == b.DepthVia && a.VenueMarket == b.VenueMarket && a.VenueSelection == b.VenueSelection &&
		samePtr(a.Limit, b.Limit) && sameSlice(a.ViaBooks, b.ViaBooks) && sameSlice(a.Levels, b.Levels)
}

func samePtr(a, b *float64) bool {
	if a == nil || b == nil {
		return a == b
	}
	return a == b || *a == *b
}

// sameSlice matches DeepEqual on a slice of comparable structs: nil and empty
// differ, elements compare with ==.
func sameSlice[T comparable](a, b []T) bool {
	if (a == nil) != (b == nil) || len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}
func (e *Engine) AttachDepth(ctx context.Context, ds []domain.Depth) error {
	e.mu.Lock()
	defer e.mu.Unlock()
	records := []journal.Record{}
	for _, d := range ds {
		key := d.Venue + ":" + d.Ref
		old := e.depth[key]
		if d.At.Before(old.At) {
			continue
		}
		if reflect.DeepEqual(old.Bids, d.Bids) && reflect.DeepEqual(old.Asks, d.Asks) && d.At.Sub(old.At) < time.Minute {
			continue
		}
		records = append(records, journal.NewRecord("depth", domain.ID(key), d.Venue, d.At, d))
	}
	if len(records) > 0 && e.sink != nil {
		enqueue, cancel := context.WithTimeout(ctx, 100*time.Millisecond)
		defer cancel()
		receipt, err := e.sink.Append(enqueue, records)
		if err != nil {
			return err
		}
		go func() { <-receipt }()
	}
	for _, d := range ds {
		if old := e.depth[d.Venue+":"+d.Ref]; !d.At.Before(old.At) {
			e.depth[d.Venue+":"+d.Ref] = d
			e.touchDepth(d.Venue + ":" + d.Ref)
		}
	}
	return nil
}
func refKey(venue, market, label string) string { return venue + "|" + market + "|" + label }

// Caller holds e.mu for writing. Remembers each leg's ref and fills a missing one.
func (e *Engine) fillRefs(venue, market string, q *domain.Quote) {
	for i, l := range q.Legs {
		if l.Label == "" {
			continue
		}
		if l.Ref != "" {
			e.refs[refKey(venue, market, l.Label)] = l.Ref
		} else if r := e.refs[refKey(venue, market, l.Label)]; r != "" {
			q.Legs[i].Ref = r
		}
	}
}

// LearnRefs stores instrument refs from quotes already keyed to canonical
// fixtures (the Poly US slug resolver). Prices in them are ignored.
func (e *Engine) LearnRefs(venue string, qs []domain.Quote) int {
	e.mu.Lock()
	defer e.mu.Unlock()
	n := 0
	for _, q := range qs {
		id := q.Identity()
		for _, l := range q.Legs {
			if l.Label != "" && l.Ref != "" && e.refs[refKey(venue, id, l.Label)] != l.Ref {
				e.refs[refKey(venue, id, l.Label)] = l.Ref
				n++
			}
		}
	}
	return n
}

// MissingRef: true when whose venue quote has a leg with no instrument ref.
func (e *Engine) MissingRef(venue, market string, q domain.Quote) bool {
	e.mu.RLock()
	defer e.mu.RUnlock()
	for _, l := range q.Legs {
		if l.Ref == "" && l.Label != "" && e.refs[refKey(venue, market, l.Label)] == "" {
			return true
		}
	}
	return false
}

// polyUSBookFresh: how long a REST-read Poly US book stays usable. Books are
// read only for +EV markets (depth.Manager), re-read after polyUSBookRefresh.
const polyUSBookFresh = 3 * time.Minute

func unabatedQuote(q domain.Quote) bool {
	for _, l := range q.Legs {
		if l.Via == "Unabated" || l.DepthVia == "unabated" {
			return true
		}
	}
	return false
}
func (e *Engine) Markets(now time.Time) []domain.Market { return e.marketsView(now, false) }

// Delayed Unabated snapshots stay inspectable after expiring from pricing.
// This path is only for the board/detail UI; Opportunities uses Markets above.
func (e *Engine) DisplayMarkets(now time.Time) []domain.Market { return e.marketsView(now, true) }
func (e *Engine) marketsView(now time.Time, display bool) []domain.Market {
	e.mu.RLock()
	defer e.mu.RUnlock()
	out := []domain.Market{}
	for _, m := range e.markets {
		if view, ok := e.marketView(m, now, display); ok {
			out = append(out, view)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Fixture.Start.Equal(out[j].Fixture.Start) {
			return out[i].ID < out[j].ID
		}
		return out[i].Fixture.Start.Before(out[j].Fixture.Start)
	})
	return out
}

// DisplayFixtureMarkets is DisplayMarkets restricted to one fixture (same
// views, same order) without building a view for every other market on the
// board: the inspector (polled every 3s) and the public odds screen (one match
// a page) each built all ~40k views per request just to read one fixture's.
func (e *Engine) DisplayFixtureMarkets(fixture string, now time.Time) []domain.Market {
	e.mu.RLock()
	defer e.mu.RUnlock()
	return e.displayIn(map[string]bool{fixture: true}, now)
}

// DisplayMarketsAround is DisplayMarkets restricted to the fixtures of the
// given market ids (mock bets' tracker: it reads only its open bets' games).
func (e *Engine) DisplayMarketsAround(ids []string, now time.Time) []domain.Market {
	e.mu.RLock()
	defer e.mu.RUnlock()
	fixtures := map[string]bool{}
	for _, id := range ids {
		if m, ok := e.markets[id]; ok {
			fixtures[m.Fixture.ID] = true
		}
	}
	return e.displayIn(fixtures, now)
}

// Caller holds e.mu (read).
func (e *Engine) displayIn(fixtures map[string]bool, now time.Time) []domain.Market {
	out := []domain.Market{}
	if len(fixtures) == 0 {
		return out
	}
	for _, m := range e.markets {
		if !fixtures[m.Fixture.ID] {
			continue
		}
		if view, ok := e.marketView(m, now, true); ok {
			out = append(out, view)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Fixture.Start.Equal(out[j].Fixture.Start) {
			return out[i].ID < out[j].ID
		}
		return out[i].Fixture.Start.Before(out[j].Fixture.Start)
	})
	return out
}

// DisplayFixtures is every fixture DisplayMarkets would show at least one
// market of, soonest first then by fixture id (the order of the first market
// of each fixture in DisplayMarkets): one view per fixture found, not one per
// market.
func (e *Engine) DisplayFixtures(now time.Time) []domain.Fixture {
	e.mu.RLock()
	defer e.mu.RUnlock()
	type first struct {
		f  domain.Fixture
		id string
	}
	byFixture := map[string]first{}
	for _, m := range e.markets {
		if have, ok := byFixture[m.Fixture.ID]; ok && have.id < m.ID {
			continue
		}
		if view, ok := e.marketView(m, now, true); ok {
			byFixture[m.Fixture.ID] = first{f: view.Fixture, id: m.ID}
		}
	}
	firsts := make([]first, 0, len(byFixture))
	for _, x := range byFixture {
		firsts = append(firsts, x)
	}
	sort.Slice(firsts, func(i, j int) bool {
		if firsts[i].f.Start.Equal(firsts[j].f.Start) {
			return firsts[i].id < firsts[j].id
		}
		return firsts[i].f.Start.Before(firsts[j].f.Start)
	})
	out := make([]domain.Fixture, len(firsts))
	for i, x := range firsts {
		out[i] = x.f
	}
	return out
}

// A streamed Polymarket book is re-stamped on the first PONG a minute after its
// last stamp (~60-70s), so a quiet but live book is never older than this.
const streamedBookFresh = 90 * time.Second

// Caller holds e.mu. Shared by live views and targeted historical replay.
func (e *Engine) marketView(m domain.Market, now time.Time, display bool) (domain.Market, bool) {
	f := e.fixtures[m.Fixture.ID]
	if !f.Start.After(now) {
		return domain.Market{}, false
	}
	m.Fixture = f
	// A view whose every quote passes through unchanged keeps the stored map
	// (read-only to every caller; Apply replaces, never writes, a stored
	// map). Copying it for every market held a second ~800-byte copy of
	// every live quote in the board memo: ~0.85 GB of the 2.65 GB live heap
	// on 2026-12-02, with GC at ~70% of the server's CPU.
	if !e.mutableQuotes {
		same := true
		for v, q := range m.Quotes {
			if vq, ok := e.viewQuote(m.ID, v, q, now, display); !ok || !sameQuote(vq, q) {
				same = false
				break
			}
		}
		if same {
			e.shareQuotes(m.ID)
			return m, len(m.Quotes) > 0
		}
	}
	qs := make(map[string]domain.Quote, len(m.Quotes))
	for v, q := range m.Quotes {
		if vq, ok := e.viewQuote(m.ID, v, q, now, display); ok {
			qs[v] = vq
		}
	}
	m.Quotes = qs
	return m, len(qs) > 0
}

// viewQuote is venue v's quote q as a view at now shows it, and whether it
// is shown at all.
func (e *Engine) viewQuote(id, v string, q domain.Quote, now time.Time, display bool) (domain.Quote, bool) {
	fresh := fair.Fresh(q, now, e.config)
	if !(fresh || display && (v == "unabated" || v == "polymarket_us" && unabatedQuote(q))) {
		return q, false
	}
	q.Stale = !fresh
	for i, l := range q.Legs {
		if v == "polymarket_us" && l.Ref == "" && l.Label != "" {
			l.Ref = e.refs[refKey(v, id, l.Label)]
			q.Legs[i] = l
		}
		// A Poly US book read after the leg's own price is the price: relays
		// (PickTheOdds) can hold a side for hours (an Over at 5.15 stamped
		// two hours old, 2026-11-10). An empty side then quotes nothing.
		if d, ok := e.depth[v+":"+l.Ref]; ok && v == "polymarket_us" && l.Ref != "" && !d.At.After(now) && now.Sub(d.At) < polyUSBookFresh && d.At.After(legPriceAt(q, l)) {
			l.Odds, l.Ask, l.Bid, l.Levels = 0, 0, 0, nil
			if len(d.Bids) > 0 && d.Bids[0][0] > 0 && d.Bids[0][0] < 1 {
				l.Bid = d.Bids[0][0]
			}
			for _, lv := range d.Asks {
				if lv[0] > 0 && lv[0] < 1 {
					if l.Ask == 0 {
						l.Ask, l.Odds = lv[0], 1/lv[0]
					}
					l.Levels = append(l.Levels, domain.Level{Odds: 1 / lv[0], Stake: lv[0] * lv[1]})
				}
			}
			l.SourceAt, l.DepthAt, l.DepthVia = d.At, d.At, "book"
			q.Legs[i] = l
			continue
		}
		// Polymarket's listing (Gamma bestBid/bestAsk) lags its CLOB: live
		// 2026-11-10, 205 of 1300 legs quoted an ask that wasn't on the book
		// (Under 193.5 at 14.29 vs a real 2.38). The streamed book is the
		// price whenever it's fresh; an empty side quotes nothing. Gamma is
		// only the fallback while the stream has no book for the token.
		// Kalshi likewise (depth.KalshiStream, 2026-11-11): its listing
		// is polled every 30-90s, the streamed book is live and sized.
		if d, ok := e.depth[v+":"+l.Ref]; ok && (v == "polymarket" || v == "kalshi") && l.Ref != "" && !d.At.After(now) && now.Sub(d.At) < streamedBookFresh {
			l.Odds, l.Ask, l.Bid, l.Levels = 0, 0, 0, nil
			if len(d.Bids) > 0 && d.Bids[0][0] > 0 && d.Bids[0][0] < 1 {
				l.Bid = d.Bids[0][0]
			}
			for _, lv := range d.Asks {
				if lv[0] > 0 && lv[0] < 1 {
					if l.Ask == 0 {
						l.Ask, l.Odds = lv[0], 1/lv[0]
					}
					l.Levels = append(l.Levels, domain.Level{Odds: 1 / lv[0], Stake: lv[0] * lv[1]})
				}
			}
			l.DepthAt = d.At
			q.Legs[i] = l
			continue
		}
		if d, ok := e.depth[v+":"+l.Ref]; ok && l.Via != "Unabated" && l.DepthVia != "unabated" && !d.At.After(now) && now.Sub(d.At) < time.Minute && len(d.Asks) > 0 && d.Asks[0][0] > 0 && math.Abs(1/d.Asks[0][0]-l.Odds) < 1e-4 {
			l.Levels = nil
			for _, lv := range d.Asks {
				if lv[0] > 0 && lv[0] < 1 {
					l.Levels = append(l.Levels, domain.Level{Odds: 1 / lv[0], Stake: lv[0] * lv[1]})
				}
			}
			l.DepthAt = d.At
			q.Legs[i] = l
		}
	}
	return q, true
}
func legPriceAt(q domain.Quote, l domain.Leg) time.Time {
	if !l.SourceAt.IsZero() && l.SourceAt.Before(q.Observed) {
		return l.SourceAt
	}
	return q.Observed
}
func (e *Engine) Opportunities(now time.Time, minEV float64) []domain.Opportunity {
	out := []domain.Opportunity{}
	for _, m := range e.Markets(now) {
		out = append(out, fair.Evaluate(m, now, e.config, minEV)...)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].EV == out[j].EV {
			return out[i].ID < out[j].ID
		}
		return out[i].EV > out[j].EV
	})
	return out
}

// Detail is the market DisplayMarkets would show for id. Market ids are the
// map's keys, so this is one view, not the whole board's: the bet log's close
// tracker calls it per open bet every 10s, and each call used to build all
// ~40k display views to find one (2026-11-27).
func (e *Engine) Detail(id string, now time.Time) (domain.Market, bool) {
	e.mu.RLock()
	defer e.mu.RUnlock()
	m, ok := e.markets[id]
	if !ok {
		return domain.Market{}, false
	}
	return e.marketView(m, now, true)
}
func (e *Engine) Config() fair.Config { return e.config }

// FixtureOf is the fixture id of each known market id ("" when unknown), for
// the +EV board's bet-log flags (httpapi/evflags.go).
func (e *Engine) FixtureOf(ids []string) map[string]string {
	e.mu.RLock()
	defer e.mu.RUnlock()
	out := make(map[string]string, len(ids))
	for _, id := range ids {
		out[id] = e.markets[id].Fixture.ID
	}
	return out
}

// PlayerSubjects supplies only identities independently seen outside PTO on
// this fixture. It never guesses across games or matches an initial to a name.
func (e *Engine) PlayerSubjects(f domain.Fixture) []string {
	e.mu.RLock()
	defer e.mu.RUnlock()
	seen := map[string]bool{}
	for _, m := range e.markets {
		if m.Fixture.Sport != f.Sport || m.Fixture.TeamA != f.TeamA || m.Fixture.TeamB != f.TeamB || m.Fixture.Start.Sub(f.Start).Abs() > 3*time.Hour || !strings.Contains(m.Key, "_player_") {
			continue
		}
		for _, q := range m.Quotes {
			external := false
			for _, l := range q.Legs {
				if l.Odds > 1 && l.Via != "PickTheOdds" {
					external = true
				}
			}
			if external && q.Subject != "" {
				seen[q.Subject] = true
			}
		}
	}
	out := []string{}
	for s := range seen {
		out = append(out, s)
	}
	sort.Strings(out)
	return out
}

// Prune only data that has already left the pre-match view. The fixture start
// in the journal defines that boundary; this is memory housekeeping, not a pull.
func (e *Engine) Prune(now time.Time) {
	e.mu.Lock()
	defer e.mu.Unlock()
	for id, f := range e.fixtures {
		if now.Sub(f.Start) > 6*time.Hour {
			delete(e.fixtures, id)
			delete(e.starts, id)
			delete(e.players, id)
		}
	}
	for id, m := range e.markets {
		f, exists := e.fixtures[m.Fixture.ID]
		if !exists || now.Sub(f.Start) > 6*time.Hour {
			delete(e.markets, id)
			delete(e.ver, id)
			e.unshare(id)
			for _, scope := range e.scope {
				delete(scope, id)
			}
		}
	}
	for id, d := range e.depth {
		if now.Sub(d.At) > time.Hour {
			delete(e.depth, id)
			delete(e.depthVer, id)
		}
	}
	for id, g := range e.gone {
		if f, exists := e.fixtures[g.shell.Fixture.ID]; !exists || !f.Start.After(now) {
			delete(e.gone, id)
		}
	}
}

// Inspect is one market for the live inspector: its display view (as
// DisplayMarkets) plus every book that quoted it and doesn't now, with its
// last quote -- withdrawn by its feed, or aged out because the feed stopped
// refreshing it. A market every book has withdrawn still inspects (no live
// quotes, all departed) until its fixture starts. Departed quotes are
// reference only: never in the view, so never in a fair or an EV.
func (e *Engine) Inspect(id string, now time.Time) (domain.Market, []Departure, bool) {
	e.mu.RLock()
	defer e.mu.RUnlock()
	m, live := e.markets[id]
	g := e.gone[id]
	if !live {
		if g == nil {
			return domain.Market{}, nil, false
		}
		m = g.shell
	}
	f, ok := e.fixtures[m.Fixture.ID]
	if !ok || !f.Start.After(now) {
		return domain.Market{}, nil, false
	}
	view, any := e.marketView(m, now, true)
	if !any {
		view = m
		view.Fixture = f
		view.Quotes = map[string]domain.Quote{}
	}
	out := []Departure{}
	for v, q := range m.Quotes {
		if _, shown := view.Quotes[v]; !shown {
			out = append(out, Departure{Venue: v, Quote: q, GoneAt: q.Observed.Add(e.config.MaxAge), How: "stale"})
		}
	}
	if g != nil {
		for v, d := range g.venues {
			if _, still := m.Quotes[v]; !still {
				out = append(out, d)
			}
		}
	}
	if len(out) == 0 && len(view.Quotes) == 0 {
		return domain.Market{}, nil, false
	}
	sort.Slice(out, func(i, j int) bool {
		if !out[i].GoneAt.Equal(out[j].GoneAt) {
			return out[i].GoneAt.After(out[j].GoneAt)
		}
		return out[i].Venue < out[j].Venue
	})
	return view, out, true
}

// Restore is research/replay only. Live startup deliberately requires fresh
// venue observations; disk state is never relabelled as a fresh live quote.
func (e *Engine) Restore(r journal.Record) error {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.mutableQuotes = true
	switch r.Kind {
	case "depth":
		var d domain.Depth
		if err := json.Unmarshal(r.Data, &d); err != nil {
			return err
		}
		e.depth[d.Venue+":"+d.Ref] = d
		e.touchDepth(d.Venue + ":" + d.Ref)
	case "fixture":
		var f domain.Fixture
		if err := json.Unmarshal(r.Data, &f); err != nil {
			return err
		}
		e.fixtures[r.ID] = f
	case "quote":
		var q domain.Quote
		if err := json.Unmarshal(r.Data, &q); err != nil {
			return err
		}
		m := e.markets[r.ID]
		m.ID = r.ID
		m.Fixture = e.fixtures[q.Fixture]
		m.Key = q.Market
		m.Subject = q.Subject
		m.Line = q.Line
		if m.Quotes == nil {
			m.Quotes = map[string]domain.Quote{}
		}
		m.Quotes[r.Venue] = q
		e.markets[r.ID] = m
		e.touchMarket(r.ID)
	case "seen":
		m := e.markets[r.ID]
		if q, ok := m.Quotes[r.Venue]; ok {
			q.Observed = r.At
			m.Quotes[r.Venue] = q
			e.markets[r.ID] = m
			e.touchMarket(r.ID)
		}
	case "withdraw":
		m := e.markets[r.ID]
		delete(m.Quotes, r.Venue)
		if len(m.Quotes) == 0 {
			delete(e.markets, r.ID)
			delete(e.ver, r.ID)
		} else {
			e.markets[r.ID] = m
			e.touchMarket(r.ID)
		}
	}
	return nil
}
