// Package research provides offline, resumable raw-observation replay. It uses
// the production engine/fair code; no collector or network client is started.
package research

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"bookviewer/internal/journal"
	"encoding/json"
	"fmt"
	"reflect"
	"runtime"
	"sort"
	"sync"
	"sync/atomic"
	"time"
)

type Frame struct {
	Seq     uint64           `json:"seq"`
	At      time.Time        `json:"at"`
	Records []journal.Record `json:"records"`
}

// State is a bounded live working set, not a copy of the historical journal.
type State struct {
	Version       int                           `json:"version"`
	Seq           uint64                        `json:"seq"`
	At            time.Time                     `json:"at"`
	Config        fair.Config                   `json:"config"`
	Records       []journal.Record              `json:"records"`
	Active        map[string]domain.Opportunity `json:"active"`
	ClosingHashes map[string]string             `json:"closing_hashes,omitempty"`
	// Version 2 (2026-11-19) also keeps the replay's own tracking, so a
	// resumed replay views exactly the frames an uninterrupted one would.
	// A version 1 restore marks every market dirty: the first frame after
	// it re-reads them all at that frame's time, and views a continuous
	// replay would not re-read until something touched them came out
	// different (a streamed book's overlay lapsing at 90 s with only its
	// 60 s mark scheduled: the archive and the replay tape both drifted from
	// a continuous replay after each restart).
	Expires       map[string]time.Time `json:"expires,omitempty"`        // market -> next time-driven re-read
	MarketFixture map[string]string    `json:"market_fixture,omitempty"` // market -> fixture, withdrawn markets included
	LastPrune     time.Time            `json:"last_prune,omitzero"`
}

// StateVersion is the replay checkpoint version Checkpoint writes.
const StateVersion = 2

type Update struct {
	Seq      uint64               `json:"seq"`
	At       time.Time            `json:"at"`
	Boundary bool                 `json:"boundary"`
	EndAt    time.Time            `json:"end_at"`
	Rows     []domain.Opportunity `json:"rows"`
	Ended    []string             `json:"ended"`
	// Closing candidates are the latest valid pre-start observations, not
	// lookups at kickoff (by which time the market may have disappeared).
	Closing []Detail `json:"closing,omitempty"`
}

type Detail struct {
	At      time.Time              `json:"at"`
	Market  domain.Market          `json:"market"`
	Fair    domain.Fair            `json:"fair"`
	ByVenue map[string]domain.Fair `json:"by_venue"`
	Rows    []domain.Opportunity   `json:"rows,omitempty"`
	Config  *fair.Config           `json:"config,omitempty"`
}

// Replay is the journal replay: a View of each frame (what the books showed)
// priced by a Pricer (what the fair model made of it). Until 2026-11-18 the
// two were one loop; split so internal/tape can record the views once and
// price them again under any fair model without the engine.
type Replay struct {
	state         State
	override      *fair.Config
	e             *engine.Engine
	lastClosing   map[string]string
	pricer        *Pricer
	dirty         map[string]bool
	expires       map[string]time.Time
	byFixture     map[string]map[string]bool
	marketFixture map[string]string
	fixtureStarts map[string]time.Time
	quoteRefs     map[string]map[string][]string
	byRef         map[string]map[string]bool
	lastPrune     time.Time
}

func New(s State, override *fair.Config) (*Replay, error) {
	if s.Version < 0 || s.Version > StateVersion {
		return nil, fmt.Errorf("unsupported replay checkpoint")
	}
	exact := s.Version >= 2
	if s.Version == 0 {
		s.Config = fair.Default()
	}
	if override != nil {
		s.Config = *override
	}
	if err := ValidateConfig(s.Config); err != nil {
		return nil, err
	}
	s.Version = StateVersion
	if s.Active == nil {
		s.Active = map[string]domain.Opportunity{}
	}
	if s.ClosingHashes == nil {
		s.ClosingHashes = map[string]string{}
	}
	r := &Replay{state: s, override: override, e: engine.New(nil, s.Config), lastClosing: s.ClosingHashes, pricer: NewPricer(s.Active)}
	r.resetTracking()
	for _, record := range s.Records {
		if err := r.e.Restore(record); err != nil {
			return nil, err
		}
		if err := r.track(record); err != nil {
			return nil, err
		}
	}
	if exact {
		// Restore the tracking as it was instead of re-reading every market
		// (what track just marked dirty).
		r.dirty = map[string]bool{}
		for id, at := range s.Expires {
			r.expires[id] = at
		}
		r.marketFixture = map[string]string{}
		r.byFixture = map[string]map[string]bool{}
		for id, fid := range s.MarketFixture {
			r.marketFixture[id] = fid
			if r.byFixture[fid] == nil {
				r.byFixture[fid] = map[string]bool{}
			}
			r.byFixture[fid][id] = true
		}
		r.lastPrune = s.LastPrune
	}
	r.state.Expires, r.state.MarketFixture = nil, nil
	return r, nil
}

func ValidateConfig(c fair.Config) error {
	for _, v := range c.SourceWeights {
		if !domain.Finite(v) || v < 0 {
			return fmt.Errorf("source weights must be finite and nonnegative")
		}
	}
	for _, v := range []float64{c.MaxSpread, c.Cross, c.MaxDisagreement} {
		if !domain.Finite(v) || v <= 0 || v > 1 {
			return fmt.Errorf("fair cutoffs must be finite and in (0,1]")
		}
	}
	if !domain.Finite(c.MaxExchangeSpread) || c.MaxExchangeSpread < 0 || c.MaxExchangeSpread > 1 {
		return fmt.Errorf("exchange spread cutoff must be in [0,1] (0 = default)")
	}
	if c.MaxAge <= 0 || c.MaxAge > 24*time.Hour {
		return fmt.Errorf("max age must be in (0,24h]")
	}
	return nil
}

// Apply replays one frame: View, then Price.
func (r *Replay) Apply(f Frame) (Update, error) {
	v, err := r.View(f)
	if err != nil {
		return Update{}, err
	}
	return r.pricer.Price(v), nil
}

// View is one frame's model-independent input to pricing: which markets'
// economic inputs changed in the books' view, and which left it. It depends
// on the fair config only through MaxAge (quote freshness, applied by the
// engine's view); everything the fair model decides is the Pricer's.
type View struct {
	Seq      uint64    `json:"seq"`
	At       time.Time `json:"at"`
	Boundary bool      `json:"boundary,omitempty"` // a gap or restart: every row ends
	EndAt    time.Time `json:"end_at"`             // when they end (the gap's start)
	// Config is the fair config in force: the run's, or the replay's override.
	Config fair.Config `json:"config"`
	// Changed are the visible markets whose economic inputs changed (id
	// order): each is priced. Hidden left the view (their rows end). Pruned
	// were forgotten six hours after kickoff (their rows are dropped, not
	// ended). Touched are visible and unchanged: only observation times
	// moved, which no Update carries (only the Pricer's live rows do).
	Changed []domain.Market `json:"changed,omitempty"`
	Hidden  []string        `json:"hidden,omitempty"`
	Pruned  []string        `json:"pruned,omitempty"`
	Touched []domain.Market `json:"-"`
}

// View advances the books' state by one frame and reports what changed.
func (r *Replay) View(f Frame) (View, error) {
	if f.Seq <= r.state.Seq || f.At.IsZero() {
		return View{}, fmt.Errorf("nonmonotonic replay sequence or missing time")
	}
	if !r.state.At.IsZero() && f.At.Before(r.state.At) {
		return View{}, fmt.Errorf("replay availability time moved backwards")
	}
	v := View{Seq: f.Seq, At: f.At, EndAt: f.At}
	if !r.state.At.IsZero() && f.At.Sub(r.state.At) > 30*time.Second {
		v.Boundary = true
		v.EndAt = r.state.At
	}
	for _, x := range f.Records {
		if x.Kind == "run" || x.Kind == "run_stop" {
			v.Boundary = true
			// Keep a gap's earlier end, even if the next frame is a restart.
			if x.Kind == "run" {
				if r.override == nil {
					var run struct {
						Config *fair.Config `json:"config"`
					}
					if err := json.Unmarshal(x.Data, &run); err != nil {
						return View{}, err
					}
					if run.Config != nil {
						if err := ValidateConfig(*run.Config); err != nil {
							return View{}, err
						}
						r.state.Config = *run.Config
					}
				}
			}
			r.e = engine.New(nil, r.state.Config)
			r.resetTracking()
		}
		if err := r.e.Restore(x); err != nil {
			return View{}, err
		}
		if err := r.track(x); err != nil {
			return View{}, err
		}
	}
	if v.Boundary {
		r.lastClosing = map[string]string{}
		for id := range r.marketFixture {
			r.dirty[id] = true
		}
	}
	for id, at := range r.expires {
		if !at.After(f.At) {
			r.dirty[id] = true
		}
	}
	// Each changed market is read independently (the engine is only read
	// here), so that part runs in parallel; the replay's own state is then
	// updated serially in id order. ~320 markets change per frame live
	// (quotes moving and books entering/leaving the fresh view), 2026-11-11.
	ids := make([]string, 0, len(r.dirty))
	for id := range r.dirty {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	results := r.look(ids, f.At)
	for i, id := range ids {
		res := results[i]
		if res.err != nil {
			return View{}, res.err
		}
		m, expiry := res.m, res.expiry
		if expiry.IsZero() {
			delete(r.expires, id)
		} else {
			r.expires[id] = expiry
		}
		if !res.visible {
			v.Hidden = append(v.Hidden, id)
			delete(r.lastClosing, id)
			continue
		}
		if !res.changed {
			v.Touched = append(v.Touched, m)
			continue
		}
		v.Changed = append(v.Changed, m)
		r.lastClosing[m.ID] = res.hash
	}
	r.dirty = map[string]bool{}
	r.state.Seq = f.Seq
	r.state.At = f.At
	if f.At.Sub(r.lastPrune) >= time.Minute {
		r.e.Prune(f.At)
		for fid, start := range r.fixtureStarts {
			if f.At.Sub(start) > 6*time.Hour {
				for id := range r.byFixture[fid] {
					for venue := range r.quoteRefs[id] {
						r.forgetRefs(id, venue)
					}
					delete(r.quoteRefs, id)
					delete(r.marketFixture, id)
					delete(r.expires, id)
					delete(r.lastClosing, id)
					v.Pruned = append(v.Pruned, id)
				}
				delete(r.byFixture, fid)
				delete(r.fixtureStarts, fid)
			}
		}
		r.lastPrune = f.At
	}
	sort.Strings(v.Pruned)
	v.Config = r.state.Config
	return v, nil
}

// Workers bounds the parallel market reads and pricing (0 = GOMAXPROCS).
var Workers = 0

// parallel runs one(i) for i in [0,n), across Workers goroutines when n is
// worth it.
func parallel(n int, one func(int)) {
	workers := Workers
	if workers <= 0 {
		workers = runtime.GOMAXPROCS(0)
	}
	if workers == 1 || n < 16 {
		for i := 0; i < n; i++ {
			one(i)
		}
		return
	}
	var next atomic.Int64
	var wg sync.WaitGroup
	for w := 0; w < workers && w < n; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				i := int(next.Add(1) - 1)
				if i >= n {
					return
				}
				one(i)
			}
		}()
	}
	wg.Wait()
}

type look struct {
	m       domain.Market
	visible bool
	expiry  time.Time
	hash    string
	changed bool
	err     error
}

// look reads each market's view and whether its economic inputs changed.
// It only reads the engine and the replay's state, never writes either.
func (r *Replay) look(ids []string, at time.Time) []look {
	out := make([]look, len(ids))
	parallel(len(ids), func(i int) {
		res := &out[i]
		res.m, res.visible, res.expiry = r.e.ResearchMarket(ids[i], at)
		if !res.visible {
			return
		}
		// Markets already applies quote/depth expiry and kickoff at this frame's
		// time. Hash economic inputs, not observation/transport timestamps.
		res.hash, res.err = marketHash(res.m)
		if res.err != nil || r.lastClosing[res.m.ID] == res.hash {
			return
		}
		res.changed = true
	})
	return out
}

// Pricer turns Views into Updates under the fair config each View carries:
// every changed market's rows (fair.Evaluate) and closing detail, and which
// rows started, changed or ended. It holds only the live rows.
type Pricer struct {
	active map[string]domain.Opportunity   // row id -> live row
	cached map[string][]domain.Opportunity // market id -> its rows at its last pricing
}

// NewPricer continues from a checkpoint's live rows (nil = none).
func NewPricer(active map[string]domain.Opportunity) *Pricer {
	if active == nil {
		active = map[string]domain.Opportunity{}
	}
	p := &Pricer{active: active, cached: map[string][]domain.Opportunity{}}
	for _, row := range active {
		p.cached[row.MarketID] = append(p.cached[row.MarketID], row)
	}
	return p
}

// Priced is one changed market's pricing: its rows and closing detail.
type Priced struct {
	Rows   []domain.Opportunity
	Detail Detail
}

// PriceMarket prices one market under c at `at`: what Price does for each
// changed market. It reads nothing but its arguments, so a caller may price
// many frames' markets at once (internal/tape) and Apply them in order.
func PriceMarket(m domain.Market, at time.Time, c fair.Config) Priced {
	// Only executable venues need an excluded-self closing fair. Inspect
	// still computes the full source breakdown on demand. (The books'
	// consensus line is not computed here: the archive keeps every book's
	// closing price and the backtest applies internal/consensus to it.)
	d := Detail{At: at, Market: m, Fair: fair.Blend(m, "", at, c), ByVenue: map[string]domain.Fair{}}
	for venue := range m.Quotes {
		if c.Bettable[venue] {
			d.ByVenue[venue] = fair.Blend(m, venue, at, c)
		}
	}
	return Priced{Rows: fair.Evaluate(m, at, c, -1), Detail: d}
}

// Price applies one View, pricing its changed markets in parallel.
func (p *Pricer) Price(v View) Update {
	out := make([]Priced, len(v.Changed))
	parallel(len(v.Changed), func(i int) {
		out[i] = PriceMarket(v.Changed[i], v.At, v.Config)
	})
	return p.Apply(v, out)
}

// Apply applies one View whose changed markets were priced by the caller
// (priced[i] for v.Changed[i]).
func (p *Pricer) Apply(v View, priced []Priced) Update {
	if len(priced) != len(v.Changed) {
		panic(fmt.Sprintf("research: %d pricings for %d changed markets", len(priced), len(v.Changed)))
	}
	u := Update{Seq: v.Seq, At: v.At, Boundary: v.Boundary, EndAt: v.EndAt, Rows: []domain.Opportunity{}, Ended: []string{}}
	if v.Boundary {
		for id := range p.active {
			u.Ended = append(u.Ended, id)
		}
		p.active = map[string]domain.Opportunity{}
		p.cached = map[string][]domain.Opportunity{}
	}
	// A row id names its market, so each market's rows are its own and the
	// order markets are applied in cannot matter.
	for _, id := range v.Hidden {
		for _, row := range p.cached[id] {
			u.Ended = append(u.Ended, row.ID)
			delete(p.active, row.ID)
		}
		delete(p.cached, id)
	}
	for _, m := range v.Touched {
		for _, row := range p.cached[m.ID] {
			row.Computed = v.At
			row.Observed = m.Quotes[row.Venue].Observed
			p.active[row.ID] = row
		}
	}
	out := priced
	for i, m := range v.Changed {
		rows := out[i].Rows
		prior := p.cached[m.ID]
		p.cached[m.ID] = rows
		present := map[string]bool{}
		for _, row := range rows {
			present[row.ID] = true
			old, ok := p.active[row.ID]
			// Heartbeats matter to freshness, but do not multiply intervals
			// when only the compute/source timestamp changed.
			a, b := old, row
			a.Computed = b.Computed
			a.Observed = b.Observed
			if !ok || !reflect.DeepEqual(a, b) {
				u.Rows = append(u.Rows, row)
			}
			p.active[row.ID] = row
		}
		for _, row := range prior {
			if !present[row.ID] {
				u.Ended = append(u.Ended, row.ID)
				delete(p.active, row.ID)
			}
		}
		u.Closing = append(u.Closing, out[i].Detail)
	}
	for _, id := range v.Pruned {
		delete(p.cached, id)
	}
	sort.Slice(u.Rows, func(i, j int) bool { return u.Rows[i].ID < u.Rows[j].ID })
	sort.Strings(u.Ended)
	sort.Slice(u.Closing, func(i, j int) bool { return u.Closing[i].Market.ID < u.Closing[j].Market.ID })
	return u
}

// Active is the live rows (row id -> row). The caller must not modify it.
func (p *Pricer) Active() map[string]domain.Opportunity { return p.active }

func (r *Replay) resetTracking() {
	r.dirty = map[string]bool{}
	r.expires = map[string]time.Time{}
	r.byFixture = map[string]map[string]bool{}
	r.marketFixture = map[string]string{}
	r.fixtureStarts = map[string]time.Time{}
	r.quoteRefs = map[string]map[string][]string{}
	r.byRef = map[string]map[string]bool{}
}

func (r *Replay) forgetRefs(id, venue string) {
	for _, ref := range r.quoteRefs[id][venue] {
		delete(r.byRef[ref], id)
		if len(r.byRef[ref]) == 0 {
			delete(r.byRef, ref)
		}
	}
	delete(r.quoteRefs[id], venue)
}

func (r *Replay) track(record journal.Record) error {
	switch record.Kind {
	case "fixture":
		var f domain.Fixture
		if err := json.Unmarshal(record.Data, &f); err != nil {
			return err
		}
		r.fixtureStarts[record.ID] = f.Start
		for id := range r.byFixture[record.ID] {
			r.dirty[id] = true
		}
	case "quote":
		var q domain.Quote
		if err := json.Unmarshal(record.Data, &q); err != nil {
			return err
		}
		if old := r.marketFixture[record.ID]; old != q.Fixture {
			delete(r.byFixture[old], record.ID)
		}
		r.marketFixture[record.ID] = q.Fixture
		if r.byFixture[q.Fixture] == nil {
			r.byFixture[q.Fixture] = map[string]bool{}
		}
		r.byFixture[q.Fixture][record.ID] = true
		r.forgetRefs(record.ID, record.Venue)
		if r.quoteRefs[record.ID] == nil {
			r.quoteRefs[record.ID] = map[string][]string{}
		}
		for _, leg := range q.Legs {
			if leg.Ref == "" {
				continue
			}
			ref := record.Venue + ":" + leg.Ref
			r.quoteRefs[record.ID][record.Venue] = append(r.quoteRefs[record.ID][record.Venue], ref)
			if r.byRef[ref] == nil {
				r.byRef[ref] = map[string]bool{}
			}
			r.byRef[ref][record.ID] = true
		}
		r.dirty[record.ID] = true
	case "withdraw":
		r.forgetRefs(record.ID, record.Venue)
		r.dirty[record.ID] = true
	case "seen":
		r.dirty[record.ID] = true
	case "depth":
		var d domain.Depth
		if err := json.Unmarshal(record.Data, &d); err != nil {
			return err
		}
		for id := range r.byRef[d.Venue+":"+d.Ref] {
			r.dirty[id] = true
		}
	}
	return nil
}

func marketHash(m domain.Market) (string, error) {
	if fastShapeOK {
		return fastMarketHash(&m), nil
	}
	return reflectMarketHash(m)
}

// reflectMarketHash is the reference marketHash (and the fallback when the
// domain types no longer match fastMarketHash).
func reflectMarketHash(m domain.Market) (string, error) {
	quotes := make(map[string]domain.Quote, len(m.Quotes))
	for venue, q := range m.Quotes {
		q.Observed = time.Time{}
		for i := range q.Legs {
			q.Legs[i].SourceAt = time.Time{}
			q.Legs[i].DepthAt = time.Time{}
			q.Legs[i].ViaBooks = append([]domain.BookPrice(nil), q.Legs[i].ViaBooks...)
			for j := range q.Legs[i].ViaBooks {
				q.Legs[i].ViaBooks[j].Since = time.Time{}
			}
		}
		quotes[venue] = q
	}
	m.Quotes = quotes
	return digest(m), nil
}

func describe(m domain.Market, at time.Time, c fair.Config) Detail {
	d := Detail{At: at, Market: m, Fair: fair.Blend(m, "", at, c), ByVenue: map[string]domain.Fair{}}
	for v := range m.Quotes {
		d.ByVenue[v] = fair.Blend(m, v, at, c)
	}
	return d
}

func (r *Replay) Inspect(id string, at time.Time) (Detail, bool) {
	// A working-set checkpoint is not a historical time machine. The index
	// must reconstruct a state available no later than the requested instant.
	if !r.state.At.IsZero() && at.Before(r.state.At) {
		return Detail{}, false
	}
	m, ok := r.e.Detail(id, at)
	if !ok {
		return Detail{}, false
	}
	d := describe(m, at, r.state.Config)
	d.Rows = fair.Evaluate(m, at, r.state.Config, -1)
	d.Config = &r.state.Config
	return d, true
}

func (r *Replay) Checkpoint() State {
	r.state.Records = r.e.ResearchRecords()
	r.state.ClosingHashes = r.lastClosing
	r.state.Active = r.pricer.active
	st := r.state
	st.Version = StateVersion
	st.Expires = make(map[string]time.Time, len(r.expires))
	for id, at := range r.expires {
		st.Expires[id] = at
	}
	st.MarketFixture = make(map[string]string, len(r.marketFixture))
	for id, fid := range r.marketFixture {
		st.MarketFixture[id] = fid
	}
	st.LastPrune = r.lastPrune
	return st
}

func (r *Replay) Rows(minEV float64) []domain.Opportunity {
	out := []domain.Opportunity{}
	for _, row := range r.pricer.active {
		if row.EV >= minEV {
			row.Computed = r.state.At
			out = append(out, row)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].EV == out[j].EV {
			return out[i].ID < out[j].ID
		}
		return out[i].EV > out[j].EV
	})
	return out
}
