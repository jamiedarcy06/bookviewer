package archive

// Sharded build (2026-11-21): the journal replay split across partitions of
// canonical fixtures, each a complete, independent builder (research.Replay
// View + Pricer, archive Builder) fed its own fixtures' records of EVERY
// frame, in order. A single builder replays ~60 frames/s on ~3 cores (each
// frame changes a few hundred markets: too little to spread, so ~half the
// CPU was its serial path); partitions run side by side.
//
// Why a partition's output equals the single builder's, record kind by kind
// (everything a replay keeps is per market, per fixture, or per book):
//
//   quote / seen / withdraw  go to the partition owning the market (a market
//            id hashes its fixture, and a raw fixture's canonical fixture is
//            fixed at first sight: Builder.fixture). A seen/withdraw for a
//            market no partition holds is a no-op in any replay (no engine
//            market, no cached rows): it goes to partition 0.
//   fixture  goes to every partition: the engine's fixture map, the replay's
//            fixture starts and the builder's canonical matching are then the
//            single builder's (a fixture dirties only its own markets).
//   run / run_stop  go to every partition (each resets its engine/tracking).
//   depth    (half the journal's bytes) goes only to partitions whose markets
//            quote that book (venue:ref), and when a partition's market first
//            quotes a book the router replays its latest record to it first,
//            just before that quote. Only legs naming a ref ever read a book
//            (ResearchMarket, marketView), so a partition's engine holds the
//            single engine's copy of every book its markets read. The router
//            mirrors the engine's depth map (overwrite on restore, dropped
//            past an hour at the replay's minute prune, cleared on a run
//            record) so it never replays a book the single engine had pruned.
//   anything else (cycle, opportunity, ...)  is read by no replay: dropped.
//
// Frames carry the same Seq/At to every partition, so gaps, expiry re-reads,
// prunes, flush times (every 2000 frames of a pass) and cutoffs are the
// single builder's. The open games are merged into one open.json as one
// builder holding them all would write it. Checked against the single
// builder byte for byte (shard_test.go and the live journal).

import (
	"bookviewer/internal/journal"
	"bookviewer/internal/research"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"sync"
	"time"
)

// ShardVersion is the sharded checkpoint's version.
const ShardVersion = 1

// MaxShards bounds the partitions (subscriptions are a 64-bit mask).
const MaxShards = 64

// shardMeta is the sharded checkpoint's index (shards.json.zst); the
// partitions' States live in shards/<seq>/part-NN.json.zst.
type shardMeta struct {
	Version  int    `json:"version"`
	Profile  string `json:"profile"`
	Shards   int    `json:"shards"`
	Seq      uint64 `json:"seq"`
	At       float64 `json:"at"`
	Dir      string `json:"dir"`
	Router   routerState `json:"router"`
}

// routerState is what the router needs beyond the partitions' own States.
type routerState struct {
	Assign    map[string]int            `json:"assign"`     // canonical fixture -> partition
	Owner     map[string]int            `json:"owner"`      // market -> partition
	RawMarkets map[string][]string      `json:"raw_markets"` // raw fixture -> markets (owner pruning)
	RawStart  map[string]time.Time      `json:"raw_start"`  // raw fixture -> start (the replay's fixtureStarts)
	Depth     map[string]journal.Record `json:"depth"`      // venue:ref -> latest record (the engine's depth map)
	DepthAt   map[string]time.Time      `json:"depth_at"`
	Subs      map[string]uint64         `json:"subs"`       // venue:ref -> partitions holding it
	LastPrune time.Time                 `json:"last_prune,omitzero"`
}

func newRouterState() routerState {
	return routerState{Assign: map[string]int{}, Owner: map[string]int{}, RawMarkets: map[string][]string{}, RawStart: map[string]time.Time{},
		Depth: map[string]journal.Record{}, DepthAt: map[string]time.Time{}, Subs: map[string]uint64{}}
}

// router splits frames into partition frames.
type router struct {
	k  int
	st routerState
	// fixtures resolves raw fixtures to canonical ones exactly as every
	// partition's Builder does (it ingests the same fixture records).
	fixtures *Builder
}

type shardFrame struct {
	jf      journal.Frame
	records []journal.Record
}

func (r *router) partitionOf(fid string) int {
	if p, ok := r.st.Assign[fid]; ok {
		return p
	}
	// Least busy partition: fewest assigned games not yet six hours past
	// kickoff (deterministic: the router's state is the journal's).
	load := make([]int, r.k)
	now := 0.0
	if c := r.fixtures.S.Canonical[fid]; c != nil {
		now = c.Start
	}
	for f, p := range r.st.Assign {
		if c := r.fixtures.S.Canonical[f]; c == nil || c.Start > now-6*3600 {
			load[p]++
		}
	}
	best := 0
	for p := 1; p < r.k; p++ {
		if load[p] < load[best] {
			best = p
		}
	}
	r.st.Assign[fid] = best
	return best
}

func (r *router) canonicalOf(raw string) string {
	if c, ok := r.fixtures.S.Fixtures[raw]; ok {
		return c
	}
	return raw
}

func (r *router) reset() {
	assign := r.st.Assign
	last := r.st.LastPrune
	r.st = newRouterState()
	r.st.Assign, r.st.LastPrune = assign, last
}

// route returns frame f's records for each partition.
func (r *router) route(f journal.Frame, records []journal.Record) ([][]journal.Record, error) {
	out := make([][]journal.Record, r.k)
	all := func(x journal.Record) {
		for p := range out {
			out[p] = append(out[p], x)
		}
	}
	for _, x := range records {
		switch x.Kind {
		case "run", "run_stop":
			// Each partition's replay resets its engine and tracking here.
			r.reset()
			all(x)
		case "fixture":
			if err := r.fixtures.fixture(x.ID, x.Data); err != nil {
				return nil, err
			}
			var fx struct {
				Start time.Time `json:"start"`
			}
			if err := json.Unmarshal(x.Data, &fx); err != nil {
				return nil, err
			}
			r.st.RawStart[x.ID] = fx.Start
			all(x)
		case "quote":
			var q struct {
				Fixture string `json:"fixture"`
				Legs    []struct {
					Ref string `json:"ref"`
				} `json:"legs"`
			}
			if err := json.Unmarshal(x.Data, &q); err != nil {
				return nil, err
			}
			p := r.partitionOf(r.canonicalOf(q.Fixture))
			if prev, ok := r.st.Owner[x.ID]; ok && prev != p {
				return nil, fmt.Errorf("sharded build: market %s moved from partition %d to %d (fixture %s): a market's fixture is fixed by its id", x.ID, prev, p, q.Fixture)
			}
			if _, ok := r.st.Owner[x.ID]; !ok {
				r.st.Owner[x.ID] = p
				r.st.RawMarkets[q.Fixture] = append(r.st.RawMarkets[q.Fixture], x.ID)
			}
			bit := uint64(1) << p
			for _, l := range q.Legs {
				if l.Ref == "" {
					continue
				}
				key := x.Venue + ":" + l.Ref
				if r.st.Subs[key]&bit != 0 {
					continue
				}
				r.st.Subs[key] |= bit
				if d, ok := r.st.Depth[key]; ok {
					out[p] = append(out[p], d)
				}
			}
			out[p] = append(out[p], x)
		case "seen", "withdraw":
			out[r.st.Owner[x.ID]] = append(out[r.st.Owner[x.ID]], x) // unknown -> 0: a no-op anywhere
		case "depth":
			var d struct {
				Venue string    `json:"venue"`
				Ref   string    `json:"ref"`
				At    time.Time `json:"at"`
			}
			if err := json.Unmarshal(x.Data, &d); err != nil {
				return nil, err
			}
			key := d.Venue + ":" + d.Ref
			r.st.Depth[key] = x
			r.st.DepthAt[key] = d.At
			subs := r.st.Subs[key]
			for p := 0; subs != 0; p++ {
				if subs&1 != 0 {
					out[p] = append(out[p], x)
				}
				subs >>= 1
			}
		}
	}
	// The replay's minute prune (research.Replay.View, engine.Prune), after
	// the frame's records: books past an hour, fixtures six hours past start.
	if f.At.Sub(r.st.LastPrune) >= time.Minute {
		for key, at := range r.st.DepthAt {
			if f.At.Sub(at) > time.Hour {
				delete(r.st.Depth, key)
				delete(r.st.DepthAt, key)
			}
		}
		for raw, start := range r.st.RawStart {
			if f.At.Sub(start) > 6*time.Hour {
				for _, id := range r.st.RawMarkets[raw] {
					delete(r.st.Owner, id)
				}
				delete(r.st.RawMarkets, raw)
				delete(r.st.RawStart, raw)
			}
		}
		r.st.LastPrune = f.At
	}
	return out, nil
}

// shard is one partition: a builder with its own replay, on its own goroutine.
type shard struct {
	b      *Builder
	in     chan shardMsg
	err    error
	frames int // this pass
}

type shardMsg struct {
	frames []shardFrame
	sync   chan error // non-nil: reply once everything before it is applied
}

func (s *shard) loop(cache string, wg *sync.WaitGroup) {
	defer wg.Done()
	for m := range s.in {
		if s.err == nil {
			for i := range m.frames {
				f := &m.frames[i]
				if err := s.b.Apply(f.jf, f.records); err != nil {
					s.err = fmt.Errorf("frame %d: %w", f.jf.Seq, err)
					break
				}
				s.frames++
				if s.frames%2000 == 0 {
					if err := s.b.flush(cache, s.b.S.At); err != nil {
						s.err = err
						break
					}
				}
			}
		}
		if m.sync != nil {
			m.sync <- s.err
		}
	}
}

// ShardSession is Session over partitions (see the package note above).
type ShardSession struct {
	o        Options
	k        int
	r        *router
	shards   []*shard
	wg       sync.WaitGroup
	lock     interface{ Close() error }
	meta     shardMeta
	lastSave time.Time
	dirty    bool
	seq      uint64
	at       float64
}

func shardMetaPath(cache string) string { return filepath.Join(cache, "shards.json.zst") }

// IsSharded reports whether a cache holds a sharded checkpoint.
func IsSharded(cache string) bool { return fileExists(shardMetaPath(cache)) }

// OpenShards locks the cache and loads its sharded checkpoint (k partitions
// for a new cache; an existing one keeps its own count).
func OpenShards(o Options, k int) (*ShardSession, error) {
	if fileExists(filepath.Join(o.Cache, "state.json.zst")) {
		return nil, fmt.Errorf("%s holds a single-builder checkpoint: build it unsharded", o.Cache)
	}
	if err := os.MkdirAll(o.Cache, 0700); err != nil {
		return nil, err
	}
	lock, err := journal.ExclusiveLock(filepath.Join(o.Cache, "build.lock"))
	if err != nil {
		return nil, err
	}
	x := &ShardSession{o: o, lock: lock, lastSave: time.Now()}
	fail := func(err error) (*ShardSession, error) {
		lock.Close()
		return nil, err
	}
	var meta shardMeta
	states := []*State{}
	if err := readZstd(shardMetaPath(o.Cache), &meta); err == nil {
		if meta.Version != ShardVersion || meta.Profile != o.Profile {
			return fail(fmt.Errorf("sharded checkpoint %s belongs to profile %q v%d, not %q v%d", o.Cache, meta.Profile, meta.Version, o.Profile, ShardVersion))
		}
		k = meta.Shards
		states = make([]*State, k)
		errs := make([]error, k)
		var wg sync.WaitGroup
		for p := 0; p < k; p++ {
			wg.Add(1)
			go func(p int) {
				defer wg.Done()
				s := newState(o.Profile)
				errs[p] = readState(filepath.Join(o.Cache, meta.Dir, partName(p)), s)
				states[p] = s
			}(p)
		}
		wg.Wait()
		for p, s := range states {
			if errs[p] != nil {
				return fail(fmt.Errorf("read partition %d: %w", p, errs[p]))
			}
			if s.Version != Version || s.Profile != o.Profile || s.Seq != meta.Seq {
				return fail(fmt.Errorf("partition %d is profile %q v%d at frame %d, not %q v%d at %d", p, s.Profile, s.Version, s.Seq, o.Profile, Version, meta.Seq))
			}
		}
	} else if !os.IsNotExist(err) {
		return fail(fmt.Errorf("read sharded checkpoint: %w", err))
	} else {
		if k < 1 || k > MaxShards {
			return fail(fmt.Errorf("shards must be 1..%d", MaxShards))
		}
		meta = shardMeta{Version: ShardVersion, Profile: o.Profile, Shards: k, Router: newRouterState()}
		for p := 0; p < k; p++ {
			states = append(states, newState(o.Profile))
		}
		x.dirty = true
	}
	x.k, x.meta = k, meta
	if x.meta.Router.Assign == nil {
		x.meta.Router = newRouterState()
	}
	// The router's fixture resolution is any partition's (all ingest every
	// fixture record): copy partition 0's maps.
	rb := NewBuilder(o.Profile, o.Floor)
	for raw, c := range states[0].Fixtures {
		rb.S.Fixtures[raw] = c
	}
	for fid, c := range states[0].Canonical {
		rb.S.Canonical[fid] = c
	}
	x.r = &router{k: k, st: x.meta.Router, fixtures: rb}
	for _, s := range states {
		replay, err := research.New(s.Replay, nil)
		if err != nil {
			return fail(err)
		}
		b := &Builder{S: s, Floor: o.Floor, replay: replay}
		b.index()
		x.shards = append(x.shards, &shard{b: b, in: make(chan shardMsg, 4)})
	}
	x.seq, x.at = states[0].Seq, states[0].At
	for _, s := range x.shards {
		x.wg.Add(1)
		go s.loop(o.Cache, &x.wg)
	}
	return x, nil
}

func partName(p int) string { return fmt.Sprintf("part-%02d.json.zst", p) }

// sync waits until every partition has applied everything sent.
func (x *ShardSession) sync() error {
	replies := make([]chan error, len(x.shards))
	for p, s := range x.shards {
		replies[p] = make(chan error, 1)
		s.in <- shardMsg{sync: replies[p]}
	}
	var first error
	for _, c := range replies {
		if err := <-c; err != nil && first == nil {
			first = err
		}
	}
	return first
}

const shardBatch = 32

// Step is Session.Step over the partitions.
func (x *ShardSession) Step(budget time.Duration) (Summary, error) {
	started := time.Now()
	every := x.o.Checkpoint
	if every <= 0 {
		every = 10 * time.Minute
	}
	for _, s := range x.shards {
		s.b.written = nil
		s.frames = 0
	}
	pending := make([][]shardFrame, x.k)
	send := func() {
		for p, fs := range pending {
			if len(fs) > 0 {
				x.shards[p].in <- shardMsg{frames: fs}
				pending[p] = nil
			}
		}
	}
	frames := 0
	err := journal.ReadFrom(x.o.Data, x.seq, func(f journal.Frame, rs []journal.Record) error {
		if x.o.Until > 0 && f.Seq > x.o.Until {
			return errStopped
		}
		parts, err := x.r.route(f, rs)
		if err != nil {
			return fmt.Errorf("frame %d: %w", f.Seq, err)
		}
		jf := journal.Frame{Seq: f.Seq, At: f.At}
		for p := range pending {
			pending[p] = append(pending[p], shardFrame{jf: jf, records: parts[p]})
		}
		frames++
		x.seq, x.at = f.Seq, epoch(f.At)
		x.dirty = true
		if frames%shardBatch == 0 {
			send()
		}
		if time.Since(x.lastSave) >= every {
			send()
			if err := x.Checkpoint(); err != nil {
				return err
			}
		}
		if budget > 0 && time.Since(started) >= budget {
			return errBudget
		}
		if x.o.Stop != "" && frames%200 == 0 && fileExists(x.o.Stop) {
			return errStopped
		}
		return nil
	})
	send()
	if serr := x.sync(); serr != nil {
		return Summary{}, serr
	}
	caughtUp := err == nil
	if err != nil && !errors.Is(err, errBudget) && !errors.Is(err, errStopped) {
		return Summary{}, err
	}
	if frames > 0 || !fileExists(filepath.Join(x.o.Cache, "open.json.zst")) {
		if err := x.flushAll(); err != nil {
			return Summary{}, err
		}
		if err := x.writeOpen(); err != nil {
			return Summary{}, err
		}
	}
	if x.dirty && time.Since(x.lastSave) >= every {
		if err := x.Checkpoint(); err != nil {
			return Summary{}, err
		}
	}
	written := []string{}
	open := 0
	for _, s := range x.shards {
		written = append(written, s.b.written...)
		open += len(s.b.S.Open)
	}
	sort.Strings(written)
	return Summary{Seq: x.seq, At: x.at, Frames: frames, Seconds: math.Round(time.Since(started).Seconds()*10) / 10,
		Written: written, Open: open, CaughtUp: caughtUp}, nil
}

// flushAll flushes every partition (they are synced) in parallel.
func (x *ShardSession) flushAll() error {
	errs := make([]error, len(x.shards))
	var wg sync.WaitGroup
	for p, s := range x.shards {
		wg.Add(1)
		go func(p int, s *shard) {
			defer wg.Done()
			errs[p] = s.b.flush(x.o.Cache, s.b.S.At)
		}(p, s)
	}
	wg.Wait()
	return errors.Join(errs...)
}

// merged is one Builder holding every partition's open games, as the single
// builder would (writeOpen reads Open, Active, Canonical, At and Profile).
func (x *ShardSession) merged() *Builder {
	s0 := x.shards[0].b.S
	s := &State{Version: s0.Version, Profile: s0.Profile, Seq: s0.Seq, At: s0.At, Canonical: s0.Canonical,
		Open: map[string]*fixtureState{}, Active: map[string]*active{}}
	for _, sh := range x.shards {
		for fid, fx := range sh.b.S.Open {
			s.Open[fid] = fx
		}
		for oid, a := range sh.b.S.Active {
			s.Active[oid] = a
		}
	}
	return &Builder{S: s, Floor: x.o.Floor}
}

func (x *ShardSession) writeOpen() error {
	m := x.merged()
	return writeAtomic(filepath.Join(x.o.Cache, "open.json.zst"), fastOptions, m.writeOpen)
}

// Checkpoint syncs the partitions, writes finished games, the open ones and
// the state: every partition's into a new directory, then the index naming
// it (the commit), then the old directory is removed.
func (x *ShardSession) Checkpoint() error {
	if err := x.sync(); err != nil {
		return err
	}
	if err := x.flushAll(); err != nil {
		return err
	}
	if err := x.writeOpen(); err != nil {
		return err
	}
	dir := filepath.Join("shards", strconv.FormatUint(x.seq, 10)+"-"+strconv.FormatInt(time.Now().UnixNano(), 36))
	errs := make([]error, len(x.shards))
	var wg sync.WaitGroup
	for p, s := range x.shards {
		wg.Add(1)
		go func(p int, s *shard) {
			defer wg.Done()
			s.b.S.Replay = s.b.replay.Checkpoint()
			errs[p] = writeState(filepath.Join(x.o.Cache, dir, partName(p)), s.b.S)
		}(p, s)
	}
	wg.Wait()
	if err := errors.Join(errs...); err != nil {
		return err
	}
	x.meta.Seq, x.meta.At, x.meta.Dir, x.meta.Router = x.seq, x.at, filepath.ToSlash(dir), x.r.st
	if err := writeAtomic(shardMetaPath(x.o.Cache), fastOptions, func(w io.Writer) error { return json.NewEncoder(w).Encode(&x.meta) }); err != nil {
		return err
	}
	// Leftovers of an interrupted checkpoint, and the previous one.
	if entries, err := os.ReadDir(filepath.Join(x.o.Cache, "shards")); err == nil {
		for _, e := range entries {
			if "shards/"+e.Name() != x.meta.Dir {
				os.RemoveAll(filepath.Join(x.o.Cache, "shards", e.Name()))
			}
		}
	}
	x.lastSave, x.dirty = time.Now(), false
	return nil
}

// Close checkpoints if anything moved since the last one, stops the
// partitions and unlocks.
func (x *ShardSession) Close() error {
	defer x.lock.Close()
	var err error
	if x.dirty {
		err = x.Checkpoint()
	}
	for _, s := range x.shards {
		close(s.in)
	}
	x.wg.Wait()
	return err
}

// RunShards is one Step over a fresh ShardSession, then a checkpoint.
func RunShards(o Options, k int) (Summary, error) {
	x, err := OpenShards(o, k)
	if err != nil {
		return Summary{}, err
	}
	sum, err := x.Step(o.Budget)
	if err != nil {
		for _, s := range x.shards {
			close(s.in)
		}
		x.wg.Wait()
		x.lock.Close()
		return Summary{}, err
	}
	return sum, x.Close()
}

// adoptShards is Adopt for a sharded checkpoint: each partition, then the
// index (a rerun after a crash finishes the partitions already renamed).
func adoptShards(cache, from, to string) error {
	var meta shardMeta
	if err := readZstd(shardMetaPath(cache), &meta); err != nil {
		return err
	}
	if meta.Profile == to {
		return nil
	}
	if meta.Profile != from || meta.Version != ShardVersion {
		return fmt.Errorf("sharded checkpoint %s is profile %q v%d, not %q v%d", cache, meta.Profile, meta.Version, from, ShardVersion)
	}
	for p := 0; p < meta.Shards; p++ {
		path := filepath.Join(cache, meta.Dir, partName(p))
		s := newState(from)
		if err := readState(path, s); err != nil {
			return err
		}
		if s.Profile == to {
			continue
		}
		if s.Profile != from || s.Version != Version {
			return fmt.Errorf("partition %s is profile %q v%d, not %q v%d", path, s.Profile, s.Version, from, Version)
		}
		s.Profile = to
		if err := writeState(path, s); err != nil {
			return err
		}
	}
	meta.Profile = to
	return writeAtomic(shardMetaPath(cache), fastOptions, func(w io.Writer) error { return json.NewEncoder(w).Encode(&meta) })
}
