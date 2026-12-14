package tape

import (
	"bookviewer/internal/archive"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/journal"
	"bookviewer/internal/research"
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"hash/fnv"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/klauspost/compress/zstd"
)

// RunOptions configure pricing a tape into an archive cache directory (the
// same files `research build` writes: days/<day>/<fixture>.<born>.json.zst
// and open.json.zst), which `research publish` can publish as usual.
type RunOptions struct {
	Tape    string  // tape directory
	Out     string  // archive cache directory to write (must not hold another run)
	Profile string  // label written into every file
	Floor   float64 // keep stretches with EV >= Floor
	// Patch is a JSON object merged onto each run's recorded fair config
	// (encoding/json semantics: named fields replace, map fields gain or
	// replace keys); empty = the recorded configs.
	Patch json.RawMessage
	Until uint64 // stop after this frame (0 = the whole tape)
	// PriceAll prices and consumes every changed market. By default a
	// market no bettable venue quotes is not run through the fair model
	// (fair.Evaluate gives it no rows; the archive reads its fair only when
	// its economic market holds a position -- then it is computed on the
	// spot) and its closing detail goes to the archive builder only when the
	// output reads it (partition.apply): the archive files are the same
	// either way.
	PriceAll bool
	// Workers bounds the pricing goroutines (0 = GOMAXPROCS).
	Workers int
	// Partitions is how many archive builders consume in parallel, each
	// owning a share of the canonical fixtures (0 = 8).
	Partitions int
}

// RunSummary is what a run reports.
type RunSummary struct {
	Seq     uint64  `json:"seq"`
	At      float64 `json:"at"`
	Frames  int     `json:"frames"`
	Priced  int     `json:"priced"`  // markets run through the fair model
	Skipped int     `json:"skipped"` // markets no bettable venue quoted
	Late    int     `json:"late"`    // of those, priced at apply (positioned)
	Dropped int     `json:"dropped"` // of those, details the archive never reads
	Seconds float64 `json:"seconds"`
	Files   int     `json:"files"`
	Open    int     `json:"open_games"`
}

// Patcher returns the config a run prices under in place of a recorded one.
// It refuses a patch that changes MaxAge: the views were taken under the
// recorded freshness.
func Patcher(patch json.RawMessage) (func(fair.Config) (fair.Config, error), error) {
	patch = bytes.TrimSpace(patch)
	if len(patch) == 0 || string(patch) == "null" || string(patch) == "{}" {
		return func(c fair.Config) (fair.Config, error) { return c, nil }, nil
	}
	var probe map[string]json.RawMessage
	if err := json.Unmarshal(patch, &probe); err != nil {
		return nil, fmt.Errorf("config patch must be a JSON object: %w", err)
	}
	if _, ok := probe["max_age_ns"]; ok {
		return nil, fmt.Errorf("config patch may not change max_age_ns: the tape's views were taken under the recorded freshness")
	}
	memo := map[string]fair.Config{}
	return func(c fair.Config) (fair.Config, error) {
		raw, err := json.Marshal(c)
		if err != nil {
			return c, err
		}
		if out, ok := memo[string(raw)]; ok {
			return out, nil
		}
		var out fair.Config
		if err := json.Unmarshal(raw, &out); err != nil {
			return c, err
		}
		if err := json.Unmarshal(patch, &out); err != nil {
			return c, err
		}
		if out.MaxAge != c.MaxAge {
			return c, fmt.Errorf("config patch changed max_age_ns")
		}
		if err := research.ValidateConfig(out); err != nil {
			return c, err
		}
		memo[string(raw)] = out
		return out, nil
	}, nil
}

// anyBettable reports whether any venue quoting m is bettable under c: else
// fair.Evaluate gives m no rows (it only rows bettable venues' quotes).
func anyBettable(m *domain.Market, c *fair.Config) bool {
	for v := range m.Quotes {
		if c.Bettable[v] {
			return true
		}
	}
	return false
}

// batch is a run of consecutive frames priced together.
type batch struct {
	frames []Frame
	priced [][]research.Priced
	lazy   []map[string]bool // per frame: markets not priced (no bettable venue)
	err    error
}

const batchFrames = 16

// Run prices a tape through research.Pricer and the archive builder, as the
// journal replay would have (one pass: finished games are flushed every 2000
// frames and at the end, as a `research build` pass does). Segments decode
// concurrently, each batch's markets are priced across every core, the
// Pricer applies the batches strictly in order, and the archive builder runs
// as per-fixture partitions, each in order.
func Run(o RunOptions) (RunSummary, error) {
	started := time.Now()
	patch, err := Patcher(o.Patch)
	if err != nil {
		return RunSummary{}, err
	}
	if fileExists(filepath.Join(o.Out, "open.json.zst")) || fileExists(filepath.Join(o.Out, "days")) {
		return RunSummary{}, fmt.Errorf("%s already holds an archive: runs write into an empty directory", o.Out)
	}
	st, err := ReadState(o.Tape)
	if err != nil {
		return RunSummary{}, err
	}
	if len(st.Segments) == 0 {
		return RunSummary{}, fmt.Errorf("tape %s has no sealed segment", o.Tape)
	}
	if err := os.MkdirAll(o.Out, 0700); err != nil {
		return RunSummary{}, err
	}
	workers := o.Workers
	if workers <= 0 {
		workers = runtime.GOMAXPROCS(0)
	}
	done := make(chan struct{})
	defer close(done)
	decoded := decodeSegments(o.Tape, st.Segments, o.Until, patch, done)
	priced := make(chan *batch, 1)
	var priceStats [2]atomic.Int64 // priced, skipped
	go func() {
		defer close(priced)
		for b := range decoded {
			if b.err == nil {
				priceBatch(b, workers, o.PriceAll, &priceStats)
			}
			select {
			case priced <- b:
			case <-done:
				return
			}
			if b.err != nil {
				return
			}
		}
	}()

	// Everything the Pricer and the archive builder keep is per market and
	// per canonical fixture, so both run as independent partitions, each
	// owning a share of the canonical fixtures and fed, in order, every
	// frame restricted to its fixtures' changed markets (ingest records,
	// hidden/pruned market ids and boundaries go to all: Ingest is shared
	// bookkeeping, and an id a partition never priced is a no-op there).
	k := o.Partitions
	if k <= 0 {
		k = 8
	}
	parts := make([]*partition, k)
	for i := range parts {
		parts[i] = &partition{pricer: research.NewPricer(nil), b: archive.NewBuilder(o.Profile, o.Floor),
			in: make(chan []partFrame, 2), done: make(chan struct{})}
		go parts[i].loop(o.Out)
	}
	stopParts := func() {
		for _, p := range parts {
			close(p.in)
		}
		for _, p := range parts {
			<-p.done
		}
	}
	// The router ingests what every builder does (it never flushes): it
	// resolves a market's canonical fixture exactly as Builder.canonical
	// does, S.Fixtures[S.Markets[market]].
	router := archive.NewBuilder(o.Profile, o.Floor)
	owner := map[string]int{} // market id -> partition (a market's fixture never changes: its id hashes it)
	sum := RunSummary{}
	var last uint64
	fail := func(err error) (RunSummary, error) {
		stopParts()
		return sum, err
	}
	for b := range priced {
		if b.err != nil {
			return fail(b.err)
		}
		out := make([][]partFrame, k)
		for i, f := range b.frames {
			if f.View.Seq <= last {
				return fail(fmt.Errorf("tape: frame %d after %d", f.View.Seq, last))
			}
			last = f.View.Seq
			jf := f.Journal()
			if err := router.Ingest(jf, f.Records); err != nil {
				return fail(fmt.Errorf("frame %d: %w", f.View.Seq, err))
			}
			v := f.View
			pf := make([]partFrame, k)
			for p := range pf {
				pf[p] = partFrame{jf: jf, records: f.Records, lazy: b.lazy[i],
					view: research.View{Seq: v.Seq, At: v.At, Boundary: v.Boundary, EndAt: v.EndAt, Config: v.Config, Hidden: v.Hidden, Pruned: v.Pruned}}
			}
			for j := range v.Changed {
				m := &v.Changed[j]
				// The archive groups a market's rows and details by its
				// canonical fixture. A market exists only once a quote record
				// named its fixture; the view's own fixture id (the same key)
				// is the fallback, and the owner check below refuses any
				// market whose partition would move.
				fid, ok := router.S.Markets[m.ID]
				if !ok {
					fid = m.Fixture.ID
				}
				if c, ok := router.S.Fixtures[fid]; ok {
					fid = c
				}
				p := partOf(fid, k)
				if prev, seen := owner[m.ID]; !seen {
					owner[m.ID] = p
				} else if prev != p {
					return fail(fmt.Errorf("tape: market %s changed partition (fixture %s): a market's fixture is fixed by its id", m.ID, fid))
				}
				pf[p].view.Changed = append(pf[p].view.Changed, *m)
				pf[p].priced = append(pf[p].priced, b.priced[i][j])
			}
			for p := range pf {
				out[p] = append(out[p], pf[p])
			}
			sum.Frames++
		}
		for p, frames := range out {
			parts[p].in <- frames
		}
	}
	stopParts()
	for _, p := range parts {
		if p.err != nil {
			return sum, p.err
		}
	}
	// Each partition flushes what it finished; the open games are written
	// as one file, as a single builder holding all of them would.
	merged := parts[0].b
	for _, p := range parts {
		if err := p.b.Flush(o.Out, p.b.S.At); err != nil {
			return sum, err
		}
		sum.Files += len(p.b.Written())
		sum.Late += p.late
		sum.Dropped += p.dropped
		if p == parts[0] {
			continue
		}
		for fid, fx := range p.b.S.Open {
			merged.S.Open[fid] = fx
		}
		for oid, a := range p.b.S.Active {
			merged.S.Active[oid] = a
		}
	}
	if err := writeOpen(filepath.Join(o.Out, "open.json.zst"), merged); err != nil {
		return sum, err
	}
	sum.Seq, sum.At, sum.Open = merged.S.Seq, merged.S.At, len(merged.S.Open)
	sum.Priced, sum.Skipped = int(priceStats[0].Load()), int(priceStats[1].Load())
	sum.Seconds = math.Round(time.Since(started).Seconds()*10) / 10
	return sum, nil
}

// partOf assigns a canonical fixture to a partition.
func partOf(fid string, k int) int {
	h := fnv.New32a()
	h.Write([]byte(fid))
	return int(h.Sum32() % uint32(k))
}

// partFrame is one frame as a partition consumes it: the View restricted
// to its markets, with their pricings.
type partFrame struct {
	jf      journal.Frame
	records []journal.Record
	view    research.View
	priced  []research.Priced
	lazy    map[string]bool
}

// partition is a Pricer and an archive builder consuming their fixtures'
// share of every frame, in order, on a goroutine of their own.
type partition struct {
	pricer *research.Pricer
	b      *archive.Builder
	in     chan []partFrame
	done   chan struct{}
	err     error
	frames  int
	late    int
	dropped int
}

func (p *partition) loop(out string) {
	defer close(p.done)
	for frames := range p.in {
		if p.err != nil {
			continue // drain
		}
		for i := range frames {
			if p.err = p.apply(&frames[i], out); p.err != nil {
				break
			}
		}
	}
}

func (p *partition) apply(pf *partFrame, out string) error {
	u := p.pricer.Apply(pf.view, pf.priced)
	if err := p.b.Ingest(pf.jf, pf.records); err != nil {
		return fmt.Errorf("frame %d: %w", pf.jf.Seq, err)
	}
	// A market no bettable venue quotes (priced without its fair) has no
	// rows; Consume's closing loop is all its detail feeds, and of that the
	// archive's output reads only (1) the game it opens (its first detail
	// names the game's file) and (2) its economic market's closing fair and
	// book while a position is open there -- then price its fair now, at its
	// own frame. Every other write is a closing price of a venue no bet is
	// placed at (or the unread general closing fair), so the detail is
	// dropped. Asked after Ingest, before Consume: the state Consume's
	// closing loop reads.
	if len(pf.lazy) > 0 {
		kept := make([]research.Detail, 0, len(u.Closing))
		for j := range u.Closing {
			d := u.Closing[j]
			if !pf.lazy[d.Market.ID] {
				kept = append(kept, d)
				continue
			}
			raw, ok := p.b.S.Markets[d.Market.ID]
			if !ok {
				p.dropped++ // Consume's canonical fails on it: no effect
				continue
			}
			fid := raw
			if c, found := p.b.S.Fixtures[raw]; found {
				fid = c
			}
			switch {
			case p.b.S.Open[fid] == nil:
				kept = append(kept, d) // opens (or reopens) its game
			case p.b.Positioned(d.Market.ID, d.Market.Key, d.Market.Subject, d.Market.Line):
				d.Fair = fair.Blend(d.Market, "", d.At, pf.view.Config)
				p.late++
				kept = append(kept, d)
			default:
				p.dropped++
			}
		}
		u.Closing = kept
	}
	if err := p.b.Consume(pf.jf, u); err != nil {
		return fmt.Errorf("frame %d: %w", pf.jf.Seq, err)
	}
	p.frames++
	if p.frames%2000 == 0 {
		return p.b.Flush(out, p.b.S.At)
	}
	return nil
}

// decodeSegments decodes the segments into batches, in order, a few
// segments at a time (each decodes on its own). Each frame's config is
// already patched. The channel closes after the last batch, or after a
// batch carrying an error.
func decodeSegments(dir string, segments []string, until uint64, patch func(fair.Config) (fair.Config, error), done chan struct{}) <-chan *batch {
	// Decoding is a run's floor (one segment per goroutine): decode a few
	// segments at once, each holding at most a couple of 16-frame batches
	// (~1.5 MB a frame at game time, ~50 MB a segment in flight). The memory
	// that once got a run stopped was the heap (GOGC 400 under a 6 GiB limit,
	// 2026-11-19), not these queues. TAPE_DECODERS overrides (2..16).
	ahead := 4
	if n, err := strconv.Atoi(os.Getenv("TAPE_DECODERS")); err == nil && n >= 2 && n <= 16 {
		ahead = n
	}
	outs := make([]chan *batch, len(segments))
	for i := range outs {
		outs[i] = make(chan *batch, 2)
	}
	sem := make(chan struct{}, ahead)
	go func() {
		for i, s := range segments {
			select {
			case sem <- struct{}{}:
			case <-done:
				return
			}
			go func(out chan *batch, path string) {
				defer func() { <-sem }()
				defer close(out)
				cur := &batch{}
				send := func(b *batch) bool {
					select {
					case out <- b:
						return true
					case <-done:
						return false
					}
				}
				err := readSegment(path, func(f Frame) error {
					if until > 0 && f.View.Seq > until {
						return errStopped
					}
					c, err := patch(f.View.Config)
					if err != nil {
						return fmt.Errorf("frame %d: %w", f.View.Seq, err)
					}
					f.View.Config = c
					cur.frames = append(cur.frames, f)
					if len(cur.frames) == batchFrames {
						if !send(cur) {
							return errStopped
						}
						cur = &batch{}
					}
					return nil
				})
				if err != nil && !errors.Is(err, errStopped) {
					cur.err = err
				}
				if len(cur.frames) > 0 || cur.err != nil {
					send(cur)
				}
			}(outs[i], filepath.Join(dir, s))
		}
	}()
	merged := make(chan *batch, 1)
	go func() {
		defer close(merged)
		for _, out := range outs {
			for b := range out {
				select {
				case merged <- b:
				case <-done:
					return
				}
				if b.err != nil {
					return
				}
			}
		}
	}()
	return merged
}

// priceBatch prices every market of a batch's frames across workers.
func priceBatch(b *batch, workers int, all bool, stats *[2]atomic.Int64) {
	type job struct{ frame, market int }
	jobs := []job{}
	b.priced = make([][]research.Priced, len(b.frames))
	b.lazy = make([]map[string]bool, len(b.frames))
	for i := range b.frames {
		v := &b.frames[i].View
		b.priced[i] = make([]research.Priced, len(v.Changed))
		for j := range v.Changed {
			m := &v.Changed[j]
			if all || anyBettable(m, &v.Config) {
				jobs = append(jobs, job{i, j})
				continue
			}
			// fair.Evaluate would give no rows; the fair is filled in at
			// apply if the archive will read it.
			if b.lazy[i] == nil {
				b.lazy[i] = map[string]bool{}
			}
			b.lazy[i][m.ID] = true
			b.priced[i][j] = research.Priced{Rows: []domain.Opportunity{}, Detail: research.Detail{At: v.At, Market: *m, ByVenue: map[string]domain.Fair{}}}
		}
	}
	stats[0].Add(int64(len(jobs)))
	stats[1].Add(int64(countLazy(b.lazy)))
	var next atomic.Int64
	var wg sync.WaitGroup
	for w := 0; w < workers && w < len(jobs); w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				k := int(next.Add(1) - 1)
				if k >= len(jobs) {
					return
				}
				jb := jobs[k]
				v := &b.frames[jb.frame].View
				b.priced[jb.frame][jb.market] = research.PriceMarket(v.Changed[jb.market], v.At, v.Config)
			}
		}()
	}
	wg.Wait()
}

func countLazy(lazy []map[string]bool) int {
	n := 0
	for _, l := range lazy {
		n += len(l)
	}
	return n
}

// writeOpen writes the open games as the archive's open.json.zst.
func writeOpen(path string, b *archive.Builder) error {
	tmp := path + ".tmp"
	f, err := os.Create(tmp)
	if err != nil {
		return err
	}
	z, err := zstd.NewWriter(f, zstd.WithEncoderLevel(zstd.SpeedDefault), zstd.WithWindowSize(1<<26))
	if err == nil {
		w := bufio.NewWriterSize(z, 1<<20)
		if err = b.WriteOpen(w); err == nil {
			err = w.Flush()
		}
		if cerr := z.Close(); err == nil {
			err = cerr
		}
	}
	if err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Rename(tmp, path)
	}
	if err != nil {
		os.Remove(tmp)
	}
	return err
}
