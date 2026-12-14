package archive

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/journal"
	"bookviewer/internal/research"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"sort"
	"time"
)

// Version is part of every cache's identity: bump it whenever this package's
// output for the same journal and model would change.
const Version = 3 // 2: Quality.Liq (2026-11-13); 3: Quality.Votes (2026-11-22)

// Extra is what a backtest rule may read beyond the replay's own row: the bet
// book's ladder at that moment and how trustworthy the fair value was. An
// interval is split whenever either changes, so they are exact per stretch.
type Extra struct {
	// Ladder of the bet side, best first: [decimal odds, after-fee odds, $].
	Levels [][3]float64 `json:"lv,omitempty"`
	// A book's own maximum stake (e.g. Pinnacle), $; distinct from depth.
	Limit *float64 `json:"limit,omitempty"`
	Q     *Quality `json:"q,omitempty"`
}

// Quality describes the fair value the row's EV was measured against: the
// bet book's own fair (Blend excluding itself; ordinary books share one).
type Quality struct {
	Sources []string `json:"src"`              // venues with weight on this side
	Pin     *float64 `json:"pin,omitempty"`    // Pinnacle's limit on this market, $
	Spread  *float64 `json:"spread,omitempty"` // widest ask-bid among weighted sources
	Dis     float64  `json:"dis"`              // largest |source mid - fair| among them
	// Liq is each weighted source's two-sided top-of-book $ (the smaller of
	// its best level on this side and on the other: a mid is only as solid
	// as its thinner side), floored to LiqBuckets so a size tick doesn't
	// split the stretch. A source with no recorded ladder is absent
	// (unknown, e.g. Pinnacle, whose limit is Pin). Added 2026-11-13 for
	// the backtest's fair-liquidity barrier.
	Liq map[string]float64 `json:"liq,omitempty"`
	// Votes are the fair's inputs: every source that weighed, or would have
	// weighed but for the pricing settings' source_weights, on this market.
	// The backtest re-weights them (fair.Combine) to price a source choice
	// without a rebuild. Added 2026-11-22; absent in older archives.
	Votes []Vote `json:"votes,omitempty"`
}

// Vote is one source's input to the bet book's fair, per outcome of the
// market (len = its outcome count). W is the weight before the pricing
// settings' multiplier (domain.Source.Base, else Weight) and X that
// multiplier when the settings set one (absent = 1); B/A are an exchange's
// bid/ask (absent for a sharp book), which Combine's cross check reads.
type Vote struct {
	V string    `json:"v"`
	W []float64 `json:"w"`
	X *float64  `json:"x,omitempty"`
	M []float64 `json:"m"`
	B []float64 `json:"b,omitempty"`
	A []float64 `json:"a,omitempty"`
}

// Votes are f's sources that could weigh under some source weights.
func Votes(f domain.Fair, n int) []Vote {
	var out []Vote
	for _, s := range f.Sources {
		w := s.Weight
		if s.Base != nil {
			w = *s.Base
		}
		any, quoted := false, false
		for i := 0; i < n; i++ {
			any = any || w[i] > 0
			quoted = quoted || s.Bid[i] > 0 || s.Ask[i] > 0
		}
		if !any {
			continue
		}
		v := Vote{V: s.Venue, W: append([]float64(nil), w[:n]...), M: append([]float64(nil), s.Mid[:n]...)}
		if s.Base != nil {
			for i := 0; i < n; i++ {
				if w[i] > 0 {
					x := s.Weight[i] / w[i]
					v.X = &x
					break
				}
			}
		}
		if quoted {
			v.B, v.A = append([]float64(nil), s.Bid[:n]...), append([]float64(nil), s.Ask[:n]...)
		}
		out = append(out, v)
	}
	return out
}

// LiqBuckets are the values Quality.Liq is floored to.
var LiqBuckets = []float64{0, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000}

func liqBucket(x float64) float64 {
	out := 0.0
	for _, b := range LiqBuckets {
		if x >= b {
			out = b
		}
	}
	return out
}

type value struct {
	Row   domain.Opportunity `json:"row"`
	Extra Extra              `json:"extra"`
}

// stretch is what a closed interval keeps of its row: exactly the fields
// point() reads. Until 2026-11-14 an interval kept the whole row (match,
// market, outcome, ids... ~840 bytes each, ~2.4M of them in one evening's
// checkpoint: 1.7 GB of JSON reloaded and rewritten every pass).
type stretch struct {
	Start    time.Time `json:"start"`
	Odds     float64   `json:"odds"`
	Net      float64   `json:"net"`
	Fair     float64   `json:"fair"`
	EV       float64   `json:"ev"`
	Depth    *float64  `json:"depth,omitempty"`
	Kelly    float64   `json:"kelly"`
	Observed time.Time `json:"observed"`
	Computed time.Time `json:"computed"`
	Recorded string    `json:"recorded"`
	Extra    Extra     `json:"x"`
}

func stretchOf(v value) stretch {
	r := v.Row
	return stretch{Start: r.Start, Odds: r.Odds, Net: r.Net, Fair: r.Fair, EV: r.EV, Depth: r.Depth, Kelly: r.Kelly,
		Observed: r.Observed, Computed: r.Computed, Recorded: r.MarketID, Extra: v.Extra}
}

type interval struct {
	From    float64 `json:"from"`
	To      float64 `json:"to"`
	Segment int     `json:"segment"`
	P       stretch `json:"p"`
	// Legacy is an interval of a checkpoint written before 2026-11-14 (the
	// whole row); upgrade() converts it on load.
	Legacy *value `json:"val,omitempty"`
}

type active struct {
	Opened  float64 `json:"opened"`
	Val     value   `json:"val"`
	Segment int     `json:"segment"`
	Fixture string  `json:"fixture"`
}

type position struct {
	ID        string             `json:"id"`
	Fixture   string             `json:"fixture"`
	MarketID  string             `json:"market_id"`
	Recorded  string             `json:"recorded"`
	Day       string             `json:"day"`
	First     domain.Opportunity `json:"first"`
	Intervals []interval         `json:"intervals,omitempty"`
}

type closing struct {
	At       float64     `json:"at"`
	Fair     domain.Fair `json:"fair"`
	Recorded string      `json:"recorded"`
	Start    time.Time   `json:"start"`
}

type price struct {
	At   float64       `json:"at"`
	Legs [3]domain.Leg `json:"legs"`
}

type fixtureState struct {
	// Born is the frame that opened this state: it names the game's file, so
	// a rerun after a crash rewrites the same file, while a game reopened
	// after being written (postponed) gets a second one.
	Born      uint64               `json:"born"`
	Positions map[string]*position `json:"positions"`
	// Venues holding a position, per economic market (closing targets).
	Venues  map[string][]string `json:"venues"`
	Closing map[string]closing  `json:"closing"` // mid|venue ("" = general)
	Prices  map[string]price    `json:"prices"`  // mid|venue
	// Final is each positioned market's latest read (book.go): every book's
	// price at the close, for the backtest's consensus closing line.
	Final map[string]final `json:"final,omitempty"` // mid
}

type canonFixture struct {
	Sport string          `json:"sport"`
	TeamA string          `json:"team_a"`
	TeamB string          `json:"team_b"`
	Start float64         `json:"start"`
	Data  json.RawMessage `json:"data"`
}

// State is everything a later run needs to continue exactly where this one
// stopped. It holds only games still open, never finished history.
type State struct {
	Version   int                      `json:"version"`
	Profile   string                   `json:"profile"`
	Seq       uint64                   `json:"seq"`
	At        float64                  `json:"at"`
	Replay    research.State           `json:"replay"`
	Active    map[string]*active       `json:"active"`
	Segments  map[string]int           `json:"segments"`
	Aliases   map[string]string        `json:"aliases"`   // replay row id -> position id
	Fixtures  map[string]string        `json:"fixtures"`  // raw fixture id -> canonical
	Canonical map[string]*canonFixture `json:"canonical"` // canonical fixture id -> latest
	Markets   map[string]string        `json:"markets"`   // recorded market id -> raw fixture
	Open      map[string]*fixtureState `json:"open"`      // canonical fixture -> state
	Flushed   map[string]float64       `json:"flushed"`   // canonical fixture -> flush time
}

func newState(profile string) *State {
	return &State{Version: Version, Profile: profile, Active: map[string]*active{}, Segments: map[string]int{},
		Aliases: map[string]string{}, Fixtures: map[string]string{}, Canonical: map[string]*canonFixture{},
		Markets: map[string]string{}, Open: map[string]*fixtureState{}, Flushed: map[string]float64{}}
}

// Builder reduces replay updates exactly as research/storage.py's native
// materialize did, keeping only stretches at or above Floor.
type Builder struct {
	S       *State
	Floor   float64
	replay  *research.Replay
	written []string // fixture files finished this run
	current uint64   // frame being applied
	// Active position ids per recorded market (derived from S.Active).
	byMarket map[string]map[string]bool
	econIDs  map[econKey]string
	posIDs   map[posKey]string
}

func contains(xs []string, x string) bool {
	for _, y := range xs {
		if y == x {
			return true
		}
	}
	return false
}

func (b *Builder) index() {
	b.byMarket = map[string]map[string]bool{}
	for oid, a := range b.S.Active {
		b.track(oid, a)
	}
}

func (b *Builder) track(oid string, a *active) {
	m := b.byMarket[a.Val.Row.MarketID]
	if m == nil {
		m = map[string]bool{}
		b.byMarket[a.Val.Row.MarketID] = m
	}
	m[oid] = true
}

func (b *Builder) start(oid string, a *active) {
	b.S.Active[oid] = a
	b.track(oid, a)
}

func (b *Builder) fixture(raw string, data json.RawMessage) error {
	var f domain.Fixture
	if err := json.Unmarshal(data, &f); err != nil {
		return err
	}
	start := epoch(f.Start)
	fid, ok := b.S.Fixtures[raw]
	if !ok {
		tolerance := 3 * 3600.0
		if f.Sport == "ncaaf" {
			tolerance = 30 * 3600
		}
		matches := []string{}
		for id, c := range b.S.Canonical {
			if c.Sport == f.Sport && c.TeamA == f.TeamA && c.TeamB == f.TeamB && c.Start >= start-tolerance && c.Start <= start+tolerance {
				matches = append(matches, id)
			}
		}
		fid = raw
		if len(matches) == 1 {
			fid = matches[0]
		}
		b.S.Fixtures[raw] = fid
	}
	var value map[string]json.RawMessage
	if err := json.Unmarshal(data, &value); err != nil {
		return err
	}
	value["id"], _ = json.Marshal(fid)
	stored, _ := json.Marshal(value)
	b.S.Canonical[fid] = &canonFixture{Sport: f.Sport, TeamA: f.TeamA, TeamB: f.TeamB, Start: start, Data: stored}
	return nil
}

// canonical is storage.canonical_row: the economic market and position ids.
func (b *Builder) canonical(recorded, market, subject string, line *float64, side int, venue string) (fid, mid, oid string, ok bool) {
	raw, ok := b.S.Markets[recorded]
	if !ok {
		return "", "", "", false
	}
	fid = raw
	if c, found := b.S.Fixtures[raw]; found {
		fid = c
	}
	ek := econKey{fid: fid, market: market, subject: subject, hasLine: line != nil}
	if line != nil {
		ek.line = math.Float64bits(*line)
	}
	mid, ok = b.econIDs[ek]
	if !ok {
		if b.econIDs == nil || len(b.econIDs) > memoLimit {
			b.econIDs = map[econKey]string{}
		}
		mid = economicID(fid, market, subject, line)
		b.econIDs[ek] = mid
	}
	pk := posKey{mid: mid, side: side, venue: venue}
	oid, ok = b.posIDs[pk]
	if !ok {
		if b.posIDs == nil || len(b.posIDs) > memoLimit {
			b.posIDs = map[posKey]string{}
		}
		oid = positionID(mid, side, venue)
		b.posIDs[pk] = oid
	}
	return fid, mid, oid, true
}

// economicID/positionID are SHA-256s of their (pure) inputs; memoised, as
// canonical runs for every row and closing market of every frame (12% of
// the serial Apply path, 2026-11-15). Derived, never checkpointed.
type econKey struct {
	fid, market, subject string
	hasLine              bool
	line                 uint64
}

type posKey struct {
	mid   string
	side  int
	venue string
}

const memoLimit = 1_000_000

func (b *Builder) open(fid string) *fixtureState {
	fx := b.S.Open[fid]
	if fx == nil {
		fx = &fixtureState{Born: b.current, Positions: map[string]*position{}, Venues: map[string][]string{}, Closing: map[string]closing{}, Prices: map[string]price{}}
		b.S.Open[fid] = fx
	}
	if fx.Venues == nil { // a checkpoint written before a map held anything
		fx.Venues = map[string][]string{}
	}
	if fx.Positions == nil {
		fx.Positions = map[string]*position{}
	}
	if fx.Closing == nil {
		fx.Closing = map[string]closing{}
	}
	if fx.Prices == nil {
		fx.Prices = map[string]price{}
	}
	if fx.Final == nil {
		fx.Final = map[string]final{}
	}
	return fx
}

func (b *Builder) end(oid string, at float64, breakSegment bool) {
	a := b.S.Active[oid]
	if a == nil {
		return
	}
	delete(b.S.Active, oid)
	if m := b.byMarket[a.Val.Row.MarketID]; m != nil {
		delete(m, oid)
		if len(m) == 0 {
			delete(b.byMarket, a.Val.Row.MarketID)
		}
	}
	if at > a.Opened && a.Val.Row.EV >= b.Floor {
		if p := b.S.Open[a.Fixture].Positions[oid]; p != nil {
			iv := interval{From: a.Opened, To: at, Segment: a.Segment, P: stretchOf(a.Val)}
			shared.stretch(&iv.P)
			p.Intervals = append(p.Intervals, iv)
		}
	}
	if breakSegment {
		b.S.Segments[oid] = a.Segment + 1
	} else {
		b.S.Segments[oid] = a.Segment
	}
}

func extra(d *research.Detail, venue string, side int) Extra {
	var x Extra
	if d == nil {
		return x
	}
	if q, ok := d.Market.Quotes[venue]; ok {
		l := q.Legs[side]
		for _, lv := range l.Levels {
			x.Levels = append(x.Levels, [3]float64{lv.Odds, fair.Net(venue, lv.Odds), lv.Stake})
		}
		x.Limit = l.Limit
	}
	f, ok := d.ByVenue[venue]
	if !ok {
		f = d.Fair
	}
	q := &Quality{Sources: []string{}}
	for _, s := range f.Sources {
		if s.Weight[side] <= 0 {
			continue
		}
		q.Sources = append(q.Sources, s.Venue)
		if s.Ask[side] > 0 && s.Bid[side] > 0 {
			w := s.Ask[side] - s.Bid[side]
			if q.Spread == nil || w > *q.Spread {
				q.Spread = &w
			}
		}
		if dis := math.Abs(s.Mid[side] - f.Prob[side]); dis > q.Dis {
			q.Dis = dis
		}
		if sq, ok := d.Market.Quotes[s.Venue]; domain.OutcomeCount(d.Market.Key) == 2 && ok && len(sq.Legs[side].Levels) > 0 && len(sq.Legs[1-side].Levels) > 0 {
			if q.Liq == nil {
				q.Liq = map[string]float64{}
			}
			q.Liq[s.Venue] = liqBucket(math.Min(sq.Legs[side].Levels[0].Stake, sq.Legs[1-side].Levels[0].Stake))
		}
	}
	sort.Strings(q.Sources)
	q.Votes = Votes(f, domain.OutcomeCount(d.Market.Key))
	if p, ok := d.Market.Quotes["pinnacle"]; ok && p.Legs[side].Limit != nil {
		q.Pin = p.Legs[side].Limit
	}
	x.Q = q
	return x
}

// Apply consumes one journal frame: Ingest, the replay's Update, Consume.
func (b *Builder) Apply(f journal.Frame, records []journal.Record) error {
	if err := b.Ingest(f, records); err != nil {
		return err
	}
	u, err := b.replay.Apply(research.Frame{Seq: f.Seq, At: f.At, Records: records})
	if err != nil {
		return err
	}
	return b.Consume(f, u)
}

// NewBuilder is a Builder fed Updates by its caller (Ingest + Consume per
// frame) instead of replaying the journal itself: internal/tape prices
// recorded views under other fair models through it.
func NewBuilder(profile string, floor float64) *Builder {
	b := &Builder{S: newState(profile), Floor: floor}
	b.index()
	return b
}

// Ingest is a frame's ingest-side bookkeeping, in record order
// (storage.ingest ran ahead of materialize, so a frame's fixtures/markets
// were known to it). Only fixture records and quote records' fixture ids
// are read.
func (b *Builder) Ingest(f journal.Frame, records []journal.Record) error {
	for _, r := range records {
		switch r.Kind {
		case "fixture":
			if err := b.fixture(r.ID, r.Data); err != nil {
				return err
			}
		case "quote":
			var q struct {
				Fixture string `json:"fixture"`
			}
			if err := json.Unmarshal(r.Data, &q); err != nil {
				return err
			}
			b.S.Markets[r.ID] = q.Fixture
		}
	}
	b.current = f.Seq
	return nil
}

// Positioned reports whether the economic market a recorded market's
// closing detail updates holds a position: only then does Consume read the
// detail's fair for a market no bettable venue quotes (its position venues'
// closing fair). internal/tape asks before Consume, so it sees the state
// Consume's closing loop does.
func (b *Builder) Positioned(recorded, market, subject string, line *float64) bool {
	fid, mid, _, ok := b.canonical(recorded, market, subject, line, 0, "")
	if !ok {
		return false
	}
	fx := b.S.Open[fid]
	return fx != nil && len(fx.Venues[mid]) > 0
}

// Consume reduces the frame's Update (after its Ingest).
func (b *Builder) Consume(f journal.Frame, u research.Update) error {
	at := epoch(f.At)
	details := map[string]*research.Detail{}
	for i := range u.Closing {
		d := &u.Closing[i]
		details[d.Market.ID] = d
		fid, mid, _, ok := b.canonical(d.Market.ID, d.Market.Key, d.Market.Subject, d.Market.Line, 0, "")
		if !ok {
			continue
		}
		fx := b.open(fid)
		for venue, q := range d.Market.Quotes {
			fx.Prices[mid+"|"+venue] = price{At: at, Legs: q.Legs}
		}
		if len(fx.Venues[mid]) > 0 {
			fx.Final[mid] = finalOf(d, at)
		}
		// A bet's book can pull before the reference books: its exclusion
		// fair then equals the general fair (storage.materialize "targets").
		fairs := map[string]domain.Fair{"": d.Fair}
		for v, x := range d.ByVenue {
			fairs[v] = x
		}
		for _, v := range fx.Venues[mid] {
			if _, ok := fairs[v]; !ok {
				fairs[v] = d.Fair
			}
		}
		for v, x := range fairs {
			if x.Confident && x.Reason == "" {
				fx.Closing[mid+"|"+v] = closing{At: at, Fair: x, Recorded: d.Market.ID, Start: d.Market.Fixture.Start}
			}
		}
	}
	if u.Boundary {
		endAt := epoch(u.EndAt)
		for oid := range b.S.Active {
			b.end(oid, endAt, true)
		}
		b.S.Aliases = map[string]string{}
	}
	for _, raw := range u.Ended {
		if oid, ok := b.S.Aliases[raw]; ok {
			b.end(oid, at, true)
		}
	}
	started := map[string]bool{}
	for _, row := range u.Rows {
		fid, mid, oid, ok := b.canonical(row.MarketID, row.Market, row.Subject, row.Line, row.Side, row.Venue)
		if !ok {
			continue
		}
		b.S.Aliases[row.ID] = oid
		b.end(oid, at, false)
		segment := b.S.Segments[oid]
		b.start(oid, &active{Opened: at, Val: value{Row: row, Extra: extra(details[row.MarketID], row.Venue, row.Side)}, Segment: segment, Fixture: fid})
		started[oid] = true
		fx := b.open(fid)
		if fx.Positions[oid] == nil {
			fx.Positions[oid] = &position{ID: oid, Fixture: fid, MarketID: mid, Recorded: row.MarketID,
				Day: row.Start.UTC().Format("2006-01-02"), First: row}
			if !contains(fx.Venues[mid], row.Venue) {
				fx.Venues[mid] = append(fx.Venues[mid], row.Venue)
			}
			// The closing loop above only follows positioned markets: a
			// row is emitted only with its market's detail, so take it here.
			if _, ok := fx.Final[mid]; !ok {
				if d := details[row.MarketID]; d != nil {
					fx.Final[mid] = finalOf(d, at)
				}
			}
		}
	}
	// The ladder or the fair's sources can change while the row itself does
	// not: split the stretch (same segment) so both stay exact per stretch.
	for recorded, d := range details {
		oids := make([]string, 0, len(b.byMarket[recorded]))
		for oid := range b.byMarket[recorded] {
			oids = append(oids, oid)
		}
		for _, oid := range oids {
			a := b.S.Active[oid]
			if a == nil || started[oid] {
				continue
			}
			if x := extra(d, a.Val.Row.Venue, a.Val.Row.Side); !sameExtra(x, a.Val.Extra) {
				v := a.Val
				v.Extra = x
				fixture, segment := a.Fixture, a.Segment
				b.end(oid, at, false)
				b.start(oid, &active{Opened: at, Val: v, Segment: segment, Fixture: fixture})
			}
		}
	}
	b.S.Seq, b.S.At = f.Seq, at
	return nil
}

// Bet is one archive position as the archive page reads it (settlement is
// added by the Python publisher).
type Bet struct {
	ID        string      `json:"id"`
	FixtureID string      `json:"fixture_id"`
	Sport     string      `json:"sport"`
	Match     string      `json:"match"`
	Market    string      `json:"market"`
	MarketID  string      `json:"market_id"`
	Side      int         `json:"side"`
	Outcome   string      `json:"outcome"`
	Venue     string      `json:"venue"`
	Recorded  string      `json:"recorded_market_id"`
	Subject   string      `json:"subject"`
	Line      *float64    `json:"line"`
	Path      []PathPoint `json:"path"`
	Closing   *Close      `json:"closing"`
}

type PathPoint struct {
	From     float64   `json:"from"`
	To       float64   `json:"to"`
	Segment  int       `json:"segment"`
	Start    time.Time `json:"start"`
	Odds     float64   `json:"odds"`
	Net      float64   `json:"net"`
	Fair     float64   `json:"fair"`
	EV       float64   `json:"ev"`
	Depth    *float64  `json:"depth,omitempty"`
	Kelly    float64   `json:"kelly"`
	Observed time.Time `json:"observed"`
	Computed time.Time `json:"computed"`
	Recorded string    `json:"recorded_market_id"`
	Extra
}

// Close is a bet's closing read. At/Fair are the last confident Blend (0 =
// never confident); FinalAt/Book are the market's last read, every book's
// price, from which the backtest prices the closing line when the Blend was
// not confident there (internal/consensus).
type Close struct {
	At            float64              `json:"at"`
	Fair          float64              `json:"fair"`
	Provisional   bool                 `json:"provisional"`
	Recorded      string               `json:"recorded_market_id"`
	Sources       []domain.Source      `json:"sources"`
	Odds          *float64             `json:"odds"`
	PriceAt       *float64             `json:"price_at"`
	FinalAt       float64              `json:"final_at,omitempty"`
	FinalRecorded string               `json:"final_recorded_market_id,omitempty"`
	Book          map[string]BookQuote `json:"book,omitempty"`
}

// Latest is the newest read a Close describes (merges keep the latest).
func (c *Close) Latest() float64 {
	if c.FinalAt > c.At {
		return c.FinalAt
	}
	return c.At
}

func point(from, to float64, segment int, s stretch) PathPoint {
	return PathPoint{From: from, To: to, Segment: segment, Start: s.Start, Odds: s.Odds, Net: s.Net, Fair: s.Fair, EV: s.EV,
		Depth: s.Depth, Kelly: s.Kelly, Observed: s.Observed, Computed: s.Computed, Recorded: s.Recorded, Extra: s.Extra}
}

// upgrade converts a pre-2026-11-14 checkpoint's intervals in place, and
// interns every interval's shared parts (see intern.go).
func (fx *fixtureState) upgrade() {
	for _, p := range fx.Positions {
		for i := range p.Intervals {
			iv := &p.Intervals[i]
			if iv.Legacy != nil {
				iv.P, iv.Legacy = stretchOf(*iv.Legacy), nil
			}
			shared.stretch(&iv.P)
		}
	}
}

// bets are a fixture's positions as storage.archive returned them, cut at
// `cutoff`, keeping only stretches at or above the floor.
func (b *Builder) bets(fx *fixtureState, cutoff float64) map[string][]Bet {
	byDay := map[string][]Bet{}
	for _, id := range positionIDs(fx) {
		if bet, ok := b.bet(fx, id, cutoff); ok {
			day := fx.Positions[id].Day
			byDay[day] = append(byDay[day], bet)
		}
	}
	return byDay
}

func positionIDs(fx *fixtureState) []string {
	ids := make([]string, 0, len(fx.Positions))
	for id := range fx.Positions {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return ids
}

// bet is one position as the archive page reads it, cut at `cutoff`; false
// when it has no stretch at or above the floor.
func (b *Builder) bet(fx *fixtureState, id string, cutoff float64) (Bet, bool) {
	{
		p := fx.Positions[id]
		ivs := append([]interval(nil), p.Intervals...)
		sort.SliceStable(ivs, func(i, j int) bool {
			if ivs[i].From != ivs[j].From {
				return ivs[i].From < ivs[j].From
			}
			return ivs[i].Segment < ivs[j].Segment
		})
		path := []PathPoint{}
		for _, iv := range ivs {
			path = append(path, point(iv.From, iv.To, iv.Segment, iv.P))
		}
		if a := b.S.Active[id]; a != nil && cutoff > a.Opened && a.Val.Row.EV >= b.Floor {
			path = append(path, point(a.Opened, cutoff, a.Segment, stretchOf(a.Val)))
		}
		if len(path) == 0 {
			return Bet{}, false
		}
		r := p.First
		bet := Bet{ID: id, FixtureID: p.Fixture, Sport: r.Sport, Match: r.Match, Market: r.Market, MarketID: p.MarketID,
			Side: r.Side, Outcome: r.Outcome, Venue: r.Venue, Recorded: p.Recorded, Subject: r.Subject, Line: r.Line, Path: path}
		c, blend := fx.Closing[p.MarketID+"|"+r.Venue]
		fin, read := fx.Final[p.MarketID]
		if blend || read {
			close := &Close{Sources: []domain.Source{}}
			if blend {
				close.At, close.Fair, close.Recorded = c.At, c.Fair.Prob[r.Side], c.Recorded
				close.Provisional = cutoff < plainEpoch(c.Start)
				if c.Fair.Sources != nil {
					close.Sources = c.Fair.Sources
				}
			}
			if read {
				close.FinalAt, close.FinalRecorded, close.Book = fin.At, fin.Recorded, fin.Book
				close.Provisional = cutoff < plainEpoch(fin.Start)
			}
			if pr, ok := fx.Prices[p.MarketID+"|"+r.Venue]; ok {
				odds, at := pr.Legs[r.Side].Odds, pr.At
				close.Odds, close.PriceAt = &odds, &at
			}
			bet.Closing = close
		}
		return bet, true
	}
}

// File is one finished (or, for open.json, still open) game's archive.
type File struct {
	Version int             `json:"version"`
	Profile string          `json:"profile"`
	Day     string          `json:"day"`
	Fixture json.RawMessage `json:"fixture"`
	Final   bool            `json:"final"`
	Cutoff  float64         `json:"cutoff"`
	Bets    []Bet           `json:"bets"`
}

// flush writes and forgets games whose kickoff is six hours past (the
// replay's own prune horizon) and that hold no open stretch.
func (b *Builder) flush(dir string, now float64) error {
	busy := map[string]bool{}
	for _, a := range b.S.Active {
		busy[a.Fixture] = true
	}
	fids := make([]string, 0, len(b.S.Open))
	for fid := range b.S.Open {
		fids = append(fids, fid)
	}
	sort.Strings(fids)
	for _, fid := range fids {
		c := b.S.Canonical[fid]
		if busy[fid] || c == nil || now-c.Start <= 6*3600 {
			continue
		}
		for day, bets := range b.bets(b.S.Open[fid], b.S.At) {
			// The publisher merges a day's files by position id.
			path := filepath.Join(dir, "days", day, fmt.Sprintf("%s.%d.json.zst", fid, b.S.Open[fid].Born))
			if err := writeZstd(path, File{Version: Version, Profile: b.S.Profile, Day: day, Fixture: c.Data, Final: true, Cutoff: b.S.At, Bets: bets}); err != nil {
				return err
			}
			b.written = append(b.written, path)
		}
		delete(b.S.Open, fid)
		b.S.Flushed[fid] = now
		for raw, f := range b.S.Markets {
			if b.S.Fixtures[f] == fid || f == fid {
				delete(b.S.Markets, raw)
			}
		}
	}
	return nil
}

// Flush writes and forgets finished games (see flush); Written lists the
// files written since the last call.
func (b *Builder) Flush(dir string, now float64) error { return b.flush(dir, now) }

// Written returns and clears the files flushed since the last call.
func (b *Builder) Written() []string {
	w := b.written
	b.written = nil
	return w
}

// WriteOpen writes the still-open games (see writeOpen).
func (b *Builder) WriteOpen(w io.Writer) error { return b.writeOpen(w) }

// writeOpen writes the still-open games, cut at the current frame, as one
// JSON array of Files, encoding one bet at a time (building the list first
// held ~1 GB of path points plus its encoding at once). The bytes decode as
// an ordinary encoding of the []File would.
func (b *Builder) writeOpen(w io.Writer) error {
	fids := make([]string, 0, len(b.S.Open))
	for fid := range b.S.Open {
		fids = append(fids, fid)
	}
	sort.Strings(fids)
	if _, err := io.WriteString(w, "["); err != nil {
		return err
	}
	files := 0
	for _, fid := range fids {
		fx := b.S.Open[fid]
		var data json.RawMessage
		if c := b.S.Canonical[fid]; c != nil {
			data = c.Data
		}
		byDay := map[string][]string{}
		for _, id := range positionIDs(fx) {
			day := fx.Positions[id].Day
			byDay[day] = append(byDay[day], id)
		}
		days := make([]string, 0, len(byDay))
		for d := range byDay {
			days = append(days, d)
		}
		sort.Strings(days)
		for _, day := range days {
			n := 0
			for _, id := range byDay[day] {
				bet, ok := b.bet(fx, id, b.S.At)
				if !ok {
					continue
				}
				if n == 0 { // a day with no bets has no File
					head, err := json.Marshal(File{Version: Version, Profile: b.S.Profile, Day: day, Fixture: data, Final: false, Cutoff: b.S.At, Bets: []Bet{}})
					if err != nil {
						return err
					}
					if files > 0 {
						head = append([]byte{','}, head...)
					}
					// ...,"bets":[]} -> ...,"bets":[
					if _, err := w.Write(head[:len(head)-2]); err != nil {
						return err
					}
					files++
				} else if _, err := io.WriteString(w, ","); err != nil {
					return err
				}
				raw, err := json.Marshal(bet)
				if err != nil {
					return err
				}
				if _, err := w.Write(raw); err != nil {
					return err
				}
				n++
			}
			if n > 0 {
				if _, err := io.WriteString(w, "]}"); err != nil {
					return err
				}
			}
		}
	}
	_, err := io.WriteString(w, "]\n")
	return err
}

func fileExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

// plainEpoch is Python's datetime.timestamp() of a parsed ISO time
// (microseconds, sub-microsecond digits dropped).
func plainEpoch(t time.Time) float64 {
	return float64(t.UnixMicro()) / 1e6
}
