// Package pointinspect rebuilds one market as the live inspector would have
// shown it at a past instant, straight from the recording journal: the archive
// page's "what did this look like when I'd have placed it" view.
//
// It is the Go twin of research/storage.py's inspect_many selection (per venue
// the last quote/withdraw, a later `seen` heartbeat advancing only its observed
// time; per (venue, ref) the last depth; the fixture's last record; nothing
// before the last process boundary), fed to the same research.Replay.Inspect
// the archive uses. The difference is how far it reads: the journal is ~45 GB
// raw a day, so instead of a forward scan from the process start it walks
// segments BACKWARDS from the instant and stops once every venue that could
// be on the board then is resolved:
//
//   - A quote is displayed only while fresh (fair.Fresh, MaxAge 5 min), and
//     the engine writes a `seen` heartbeat at least once a minute while a
//     quote stays unchanged, so any venue that could show has a record within
//     ActiveWindow of the instant. Venues with none are not on that board.
//   - Each such venue's prices are its last `quote` record, however old; the
//     walk continues back until every active venue has one (or a boundary).
//   - Depth re-records at least once a minute while it updates; it is read
//     from DepthWindow before the instant.
//   - The fixture is written only when it changes (often hours back), so if
//     the walk ends without one, the caller's fixture stands in.
//
// Deliberately outside the archive's MODEL_SOURCES packages (research/cache.py):
// editing this never forces an archive rebuild.
package pointinspect

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/journal"
	"bookviewer/internal/research"
	"bufio"
	"bytes"
	"compress/gzip"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/klauspost/compress/zstd"
)

const (
	ActiveWindow = 10 * time.Minute
	DepthWindow  = 30 * time.Minute
	// MaxLookback bounds the walk: fixtures enter the store 24h before start.
	MaxLookback = 30 * time.Hour
	// Rounding absorbs float epoch seconds (the archive's times are frame
	// times, ~0.2us precision as float64) so the frame the archive names is
	// read. Frames are ms apart; one later than this is never included.
	Rounding = time.Millisecond
)

// Request names one market at one instant. Fixture stands in when the walk
// finds no fixture record (Start/Sport/NameA/NameB are what the view needs).
type Request struct {
	Market  string
	At      time.Time
	Fixture domain.Fixture
}

// Result is the inspector's view plus what the walk read.
type Result struct {
	Detail   research.Detail
	Found    bool
	Seq      uint64
	FrameAt  time.Time
	Segments int       // segments decompressed and scanned
	Skipped  int       // segments the index ruled out unread
	BackTo   time.Time // earliest frame read
	Boundary bool      // the walk reached a process start
	Fixture  bool      // a fixture record was found (false = stand-in)
	Elapsed  time.Duration
	Config   fair.Config
	// Departed: books the walk found on this market that are not on the
	// rebuilt board at the instant, each with its last price. Reference only,
	// never in the fair (see departures).
	Departed []Departed
}

// Departed is one book missing from the board at the instant. How is
// "withdrawn" (the feed withdrew the market; GoneAt = that record) or "stale"
// (its last read aged past the fair's MaxAge: the book stopped offering it or
// we stopped re-reading it -- the journal can't tell which; GoneAt = when it
// went stale). Same JSON as mockbets.Gone so the inspector's "Pulled before
// this read" table renders either.
type Departed struct {
	Venue    string     `json:"venue"`
	Odds     []float64  `json:"odds"`
	Observed *time.Time `json:"observed,omitempty"`
	GoneAt   *time.Time `json:"gone_at,omitempty"`
	Known    bool       `json:"known"`
	How      string     `json:"how,omitempty"`
}

type segment struct {
	path  string
	first time.Time // first frame's time
}

// head is what a segment's first frames say: its start time and, when it is
// a process's first segment (the writer opens a new one per process, the
// `run` record in frame 0), that run's fair config.
type head struct {
	first time.Time
	run   bool
	cfg   *fair.Config // nil on a run = the run named none (fair.Default)
}

// Journal reads one recording directory. Segment heads are cached (a sealed
// or growing segment's first frames never change).
type Journal struct {
	dir      string
	indexDir string // segment filters (index.go); "" = none, scan everything
	mu       sync.Mutex
	heads    map[string]head
	sem      chan struct{} // bounds concurrent decompression across requests
	// Cached whole-segment market scans (marketScan), FIFO-evicted.
	scans    map[string]scanned
	order    []string
	inflight map[string]chan struct{}
	buffers  *segmentBuffers
}

func New(dir string) *Journal {
	// Each decoder holds a segment's window; a few at once is enough to
	// overlap the HDD with decompression without a memory spike.
	n := runtime.NumCPU() / 2
	if n > 8 {
		n = 8
	}
	if n < 2 {
		n = 2
	}
	return &Journal{dir: dir, indexDir: IndexDir(dir), heads: map[string]head{}, sem: make(chan struct{}, n), scans: map[string]scanned{}, inflight: map[string]chan struct{}{}, buffers: newSegmentBuffers(256 << 20)}
}

// Warm loads saved headers and process boundaries. Older non-run segments
// without a saved header are read on demand: eagerly decompressing all of
// them at startup competes with the entry the user is actually opening.
func (j *Journal) Warm() {
	fs, err := j.files()
	if err != nil {
		return
	}
	for i := len(fs) - 1; i >= 0; i-- {
		if h, ok := j.loadHead(fs[i]); ok {
			key := strings.TrimSuffix(strings.TrimSuffix(fs[i], ".zst"), ".gz")
			j.mu.Lock()
			j.heads[key] = h
			j.mu.Unlock()
		} else if b := j.index(fs[i]); b == nil || b.flags&flagRun != 0 {
			_, _ = j.head(fs[i])
		}
		// Gently: the recorder writes to the same HDD.
		time.Sleep(10 * time.Millisecond)
	}
}

var compressed = []string{".zst", ".gz"}

// files mirrors journal.files: raw wins, then .zst, then .gz; sorted by name
// (= first sequence).
func (j *Journal) files() ([]string, error) {
	fs, err := filepath.Glob(filepath.Join(j.dir, "*", "*.jsonl"))
	if err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	for _, p := range fs {
		seen[p] = true
	}
	for _, suffix := range compressed {
		zipped, err := filepath.Glob(filepath.Join(j.dir, "*", "*.jsonl"+suffix))
		if err != nil {
			return nil, err
		}
		for _, p := range zipped {
			if base := strings.TrimSuffix(p, suffix); !seen[base] {
				seen[base] = true
				fs = append(fs, p)
			}
		}
	}
	sort.Slice(fs, func(a, b int) bool { return filepath.Base(fs[a]) < filepath.Base(fs[b]) })
	return fs, nil
}

func open(path string) (io.ReadCloser, error) {
	f, err := os.Open(path)
	if os.IsNotExist(err) && strings.HasSuffix(path, ".jsonl") {
		// Compressed after the listing.
		for _, suffix := range compressed {
			if f, err = os.Open(path + suffix); err == nil {
				path += suffix
				break
			}
		}
	}
	if err != nil {
		return nil, err
	}
	switch {
	case strings.HasSuffix(path, ".zst"):
		z, err := zstd.NewReader(f, zstd.WithDecoderConcurrency(1), zstd.WithDecoderMaxWindow(1<<31))
		if err != nil {
			f.Close()
			return nil, err
		}
		return struct {
			io.Reader
			io.Closer
		}{z, closer(func() error { z.Close(); return f.Close() })}, nil
	case strings.HasSuffix(path, ".gz"):
		z, err := gzip.NewReader(f)
		if err != nil {
			f.Close()
			return nil, err
		}
		return struct {
			io.Reader
			io.Closer
		}{z, closer(func() error { z.Close(); return f.Close() })}, nil
	}
	return f, nil
}

type closer func() error

func (c closer) Close() error { return c() }

// ioGate: the journal is on an HDD the recorder is writing to. Eight scans
// each streaming their own segment made the disk seek between them (a 1450-
// segment walk took ~170s, against ~70ms CPU a segment), so a sealed segment
// is read whole, at most two at once, then decompressed from memory in
// parallel.
var ioGate = make(chan struct{}, 2)

func openWhole(path string) (io.ReadCloser, error) {
	if !strings.HasSuffix(path, ".zst") && !strings.HasSuffix(path, ".gz") {
		return open(path)
	}
	ioGate <- struct{}{}
	raw, err := os.ReadFile(path)
	<-ioGate
	if err != nil {
		return nil, err
	}
	if strings.HasSuffix(path, ".gz") {
		z, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			return nil, err
		}
		return z, nil
	}
	z, err := zstd.NewReader(bytes.NewReader(raw), zstd.WithDecoderConcurrency(1), zstd.WithDecoderMaxWindow(1<<31))
	if err != nil {
		return nil, err
	}
	return struct {
		io.Reader
		io.Closer
	}{z, closer(func() error { z.Close(); return nil })}, nil
}

// header reads a frame line's seq and time without parsing its records:
// {"version":1,"seq":N,"at":"T",...
func header(line []byte) (uint64, time.Time, bool) {
	i := bytes.Index(line, []byte(`"seq":`))
	if i < 0 || i > 64 {
		return 0, time.Time{}, false
	}
	i += 6
	k := i
	for k < len(line) && line[k] >= '0' && line[k] <= '9' {
		k++
	}
	seq, err := strconv.ParseUint(string(line[i:k]), 10, 64)
	if err != nil {
		return 0, time.Time{}, false
	}
	a := bytes.Index(line[k:], []byte(`"at":"`))
	if a < 0 || a > 8 {
		return 0, time.Time{}, false
	}
	a += k + 6
	e := bytes.IndexByte(line[a:], '"')
	if e < 0 {
		return 0, time.Time{}, false
	}
	at, err := time.Parse(time.RFC3339Nano, string(line[a:a+e]))
	return seq, at, err == nil
}

func (j *Journal) firstTime(path string) (time.Time, error) {
	h, err := j.head(path)
	return h.first, err
}

func (j *Journal) head(path string) (head, error) {
	key := strings.TrimSuffix(strings.TrimSuffix(path, ".zst"), ".gz")
	j.mu.Lock()
	h, ok := j.heads[key]
	j.mu.Unlock()
	if ok {
		return h, nil
	}
	if h, ok = j.loadHead(path); ok {
		j.mu.Lock()
		j.heads[key] = h
		j.mu.Unlock()
		return h, nil
	}
	r, err := open(path)
	if err != nil {
		return head{}, err
	}
	defer r.Close()
	line, err := bufio.NewReaderSize(r, 1<<20).ReadSlice('\n')
	if err != nil && !errors.Is(err, bufio.ErrBufferFull) && !(errors.Is(err, io.EOF) && len(line) > 0) {
		return head{}, err
	}
	_, t, ok := header(line)
	if !ok {
		return head{}, fmt.Errorf("unreadable frame header in %s", path)
	}
	h.first = t
	if i := bytes.Index(line, []byte(`{"kind":"run",`)); i >= 0 {
		h.run = true
		if rr, ok := decodeAt(line, i); ok {
			var run struct {
				Config *fair.Config `json:"config"`
			}
			if json.Unmarshal(rr.Data, &run) == nil && run.Config != nil {
				h.cfg = run.Config
			}
		}
	}
	j.mu.Lock()
	j.heads[key] = h
	j.mu.Unlock()
	j.saveHead(path, h)
	return h, nil
}

// config is the fair config the archive replays the moment under: the last
// `run` record's (research.Replay.Apply adopts it), else the default.
func (j *Journal) config(segs []segment) fair.Config {
	for i := len(segs) - 1; i >= 0; i-- {
		// The filter already says whether a segment contains any process
		// boundary. Do not open/decompress hundreds of non-run segments merely
		// to find the settings at the start of this process.
		if b := j.index(segs[i].path); b != nil && b.flags&flagRun == 0 {
			continue
		}
		h, err := j.head(segs[i].path)
		if err == nil && h.run {
			if h.cfg != nil {
				return *h.cfg
			}
			break
		}
	}
	return fair.Default()
}

// segments returns the segments that can hold frames at or before `at`,
// oldest first, with their start times. Binary search on start times.
func (j *Journal) segments(at time.Time) ([]segment, error) {
	fs, err := j.files()
	if err != nil {
		return nil, err
	}
	if len(fs) == 0 {
		return nil, errors.New("no journal segments")
	}
	// Last segment whose first frame is <= at.
	lo, hi := 0, len(fs)-1
	last := -1
	for lo <= hi {
		mid := (lo + hi) / 2
		t, err := j.firstTime(fs[mid])
		if err != nil {
			return nil, err
		}
		if !t.After(at) {
			last, lo = mid, mid+1
		} else {
			hi = mid - 1
		}
	}
	if last < 0 {
		return nil, errors.New("the recording starts after this moment")
	}
	out := make([]segment, 0, last+1)
	for i := 0; i <= last; i++ {
		out = append(out, segment{path: fs[i]})
	}
	return out, nil
}

// rec is one matched record with its frame position.
type rec struct {
	seq uint64
	at  time.Time // frame time
	r   record
}

type record struct {
	Kind  string          `json:"kind"`
	ID    string          `json:"id,omitempty"`
	Venue string          `json:"venue,omitempty"`
	At    time.Time       `json:"at"`
	Data  json.RawMessage `json:"data,omitempty"`
}

type mark struct {
	seq uint64
	t   time.Time
}

type scanned struct {
	frames   []mark // every frame read (market scans only)
	runs     []mark // run/run_stop frames
	recs     []rec
	boundary uint64 // last run/run_stop frame seq in this segment (<= at), 0 = none
	lastSeq  uint64
	lastAt   time.Time
	firstAt  time.Time
	nframes  int
}

func needle(prefix, value string) []byte {
	b, _ := json.Marshal(value)
	return append([]byte(prefix), b...)
}

// decodeAt decodes the JSON record starting at line[i:].
func decodeAt(line []byte, i int) (record, bool) {
	var r record
	d := json.NewDecoder(bytes.NewReader(line[i:]))
	if err := d.Decode(&r); err != nil {
		return r, false
	}
	return r, true
}

// view is a whole-segment market scan as of `at`: frames after it dropped,
// and nothing before the last process boundary at or before it (a boundary
// frame's own records belong to the new process).
func (s scanned) view(at time.Time) scanned {
	out := scanned{}
	for _, f := range s.frames {
		if f.t.After(at) {
			break
		}
		out.nframes++
		if out.firstAt.IsZero() {
			out.firstAt = f.t
		}
		out.lastSeq, out.lastAt = f.seq, f.t
	}
	for _, r := range s.runs {
		if !r.t.After(at) {
			out.boundary = r.seq
		}
	}
	for _, x := range s.recs {
		if !x.at.After(at) && x.seq >= out.boundary {
			out.recs = append(out.recs, x)
		}
	}
	return out
}

// marketScan is one segment's whole market scan, cached: the entry and close
// walks (and reopening a bet) cross the same segments, and decompressing one
// is the whole cost. The growing raw segment is never cached.
func (j *Journal) marketScan(path, market string) (scanned, error) {
	key := path + "|" + market
	sealed := !strings.HasSuffix(path, ".jsonl")
	if sealed {
		for {
			j.mu.Lock()
			if s, ok := j.scans[key]; ok {
				j.mu.Unlock()
				return s, nil
			}
			wait, busy := j.inflight[key]
			if !busy {
				j.inflight[key] = make(chan struct{})
			}
			j.mu.Unlock()
			if !busy {
				break
			}
			<-wait
		}
	}
	s, err := j.scan(path, market, farFuture, time.Time{}, nil)
	if sealed {
		j.mu.Lock()
		if err == nil {
			if len(j.order) >= scanCacheSize {
				delete(j.scans, j.order[0])
				j.order = j.order[1:]
			}
			j.scans[key] = s
			j.order = append(j.order, key)
		}
		close(j.inflight[key])
		delete(j.inflight, key)
		j.mu.Unlock()
	}
	return s, err
}

var farFuture = time.Date(9999, 1, 1, 0, 0, 0, 0, time.UTC)

// scanCacheSize bounds cached segment scans (~a day of segments for a few
// markets; each holds its frame times + only the matched records).
const scanCacheSize = 6000

// scan reads one segment and returns every record matching: the market's
// quote/seen/withdraw, any fixture record, and depth records for refs (when
// refs is non-nil, only depth is collected, and only from frames at or after
// since). Frames after `at` are ignored.
func (j *Journal) scan(path, market string, at, since time.Time, refs map[string]bool) (scanned, error) {
	j.sem <- struct{}{}
	defer func() { <-j.sem }()
	var out scanned
	var r io.ReadCloser
	var err error
	if j.buffers == nil {
		r, err = openWhole(path)
	} else {
		r, err = j.buffers.open(path)
	}
	if err != nil {
		return out, err
	}
	defer r.Close()
	br := bufio.NewReaderSize(r, 1<<20)
	var marketNeedles [][]byte
	for _, k := range []string{"quote", "seen", "withdraw"} {
		marketNeedles = append(marketNeedles, append(needle(`{"kind":"`+k+`","id":`, market), ','))
	}
	fixtureNeedle := []byte(`{"kind":"fixture","id":`)
	runNeedles := [][]byte{[]byte(`{"kind":"run",`), []byte(`{"kind":"run_stop",`)}
	var refNeedles [][]byte
	for ref := range refs {
		refNeedles = append(refNeedles, needle(`"ref":`, ref))
	}
	depthStart := []byte(`{"kind":"depth",`)
	var buf []byte
	for {
		line, err := br.ReadSlice('\n')
		if errors.Is(err, bufio.ErrBufferFull) {
			buf = append(buf[:0], line...)
			for errors.Is(err, bufio.ErrBufferFull) {
				line, err = br.ReadSlice('\n')
				buf = append(buf, line...)
			}
			line = buf
		}
		if len(line) > 0 {
			seq, t, ok := header(line)
			// Availability is the frame's time, as the archive's replay: a
			// record observed earlier but committed after the instant was not
			// on the board yet.
			if ok && !t.After(at) {
				out.nframes++
				if out.firstAt.IsZero() {
					out.firstAt = t
				}
				if !t.After(at) {
					out.lastSeq, out.lastAt = seq, t
				}
				if refs == nil {
					out.frames = append(out.frames, mark{seq, t})
					for _, n := range runNeedles {
						if bytes.Contains(line, n) {
							out.runs = append(out.runs, mark{seq, t})
							break
						}
					}
					var hits []int
					for _, n := range marketNeedles {
						for off := 0; ; {
							k := bytes.Index(line[off:], n)
							if k < 0 {
								break
							}
							hits = append(hits, off+k)
							off += k + len(n)
						}
					}
					for off := 0; ; {
						k := bytes.Index(line[off:], fixtureNeedle)
						if k < 0 {
							break
						}
						hits = append(hits, off+k)
						off += k + len(fixtureNeedle)
					}
					sort.Ints(hits)
					for _, i := range hits {
						if rr, ok := decodeAt(line, i); ok {
							out.recs = append(out.recs, rec{seq, t, rr})
						}
					}
				} else if !t.Before(since) {
					var hits []int
					for _, n := range refNeedles {
						for off := 0; ; {
							k := bytes.Index(line[off:], n)
							if k < 0 {
								break
							}
							// The enclosing record: a depth record's data holds the ref.
							s := bytes.LastIndex(line[:off+k], []byte(`{"kind":"`))
							if s >= 0 && bytes.HasPrefix(line[s:], depthStart) {
								hits = append(hits, s)
							}
							off += k + len(n)
						}
					}
					sort.Ints(hits)
					prev := -1
					for _, i := range hits {
						if i == prev {
							continue
						}
						prev = i
						if rr, ok := decodeAt(line, i); ok && rr.Kind == "depth" {
							out.recs = append(out.recs, rec{seq, t, rr})
						}
					}
				}
			}
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return out, err
		}
	}
	return out, nil
}

// batch scans segments in parallel and returns their results in the same order.
func (j *Journal) batch(segs []segment, market string, at, since time.Time, refs map[string]bool) ([]scanned, error) {
	out := make([]scanned, len(segs))
	errs := make([]error, len(segs))
	var wg sync.WaitGroup
	for i := range segs {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			if refs == nil {
				var s scanned
				s, errs[i] = j.marketScan(segs[i].path, market)
				out[i] = s.view(at)
				return
			}
			out[i], errs[i] = j.scan(segs[i].path, market, at, since, refs)
		}(i)
	}
	wg.Wait()
	return out, errors.Join(errs...)
}

type held struct {
	kind     string
	at       time.Time
	data     json.RawMessage
	seenAt   time.Time
	recordAt time.Time // latest record of any kind (activity)
	// The venue's last quote and its latest `seen`, kept through a later
	// withdraw (whose data is empty) so a pulled book's last price is known.
	quote     json.RawMessage
	quoteSeen time.Time
}

// Inspect rebuilds req.Market at req.At under the fair config recorded for
// that moment (the archive's), or *override when non-nil.
func (j *Journal) Inspect(req Request, override *fair.Config) (Result, error) {
	began := time.Now()
	res := Result{}
	req.At = req.At.Add(Rounding)
	segs, err := j.segments(req.At)
	if err != nil {
		return res, err
	}
	c := j.config(segs)
	if override != nil {
		c = *override
	}
	res.Config = c
	floor := req.At.Add(-MaxLookback)
	window := req.At.Add(-ActiveWindow)
	// got: segment position -> its market scan as of the instant. Phase 1
	// reads the active window whole; phase 2 walks the segment index back
	// for whatever is still missing, scanning only segments that may hold it.
	got := map[int]scanned{}
	var lastSeq uint64
	var lastAt time.Time
	stopped := false // reached a process boundary or the lookback floor
	// Phase 1 is exactly the segments covering the window (heads are cached):
	// the last one starting at or before it and everything after.
	step := 1
	for i := len(segs) - 1; i > 0; i-- {
		t, err := j.firstTime(segs[i].path)
		if err != nil || !t.After(window) {
			break
		}
		step++
	}
	end := len(segs)
	for end > 0 {
		start := end - step
		if start < 0 {
			start = 0
		}
		results, err := j.batch(segs[start:end], req.Market, req.At, time.Time{}, nil)
		if err != nil {
			return res, err
		}
		next := start
		for i := len(results) - 1; i >= 0; i-- {
			s := results[i]
			res.Segments++
			if lastSeq == 0 && s.lastSeq != 0 {
				lastSeq, lastAt = s.lastSeq, s.lastAt
			}
			if !s.firstAt.IsZero() {
				res.BackTo = s.firstAt
			}
			got[start+i] = s
			if s.boundary != 0 {
				res.Boundary, stopped, next = true, true, start+i
				break
			}
		}
		end = next
		if stopped || res.BackTo.Before(window) {
			break
		}
		if step < 32 {
			step *= 2
		}
	}
	if lastSeq == 0 {
		return res, errors.New("no recorded frame at or before this moment")
	}
	res.Seq, res.FrameAt = lastSeq, lastAt
	if !stopped && res.BackTo.Before(floor) {
		stopped = true
	}
	// Phase 2. A pass's keys: each venue active in the window with no
	// quote/withdraw read yet, and each quoted fixture with no fixture record
	// read yet. Finding a venue's quote can name a new fixture, so a second
	// pass may be needed (it re-reads only filters).
	for pass := 0; !stopped && pass < 4; pass++ {
		keys := missing(got, req.Market, window)
		if len(keys) == 0 {
			break
		}
		for i := end - 1; i >= 0; i-- {
			if _, ok := got[i]; ok {
				continue
			}
			h, err := j.head(segs[i].path)
			if err != nil {
				return res, err
			}
			b := j.index(segs[i].path)
			hit := b == nil || b.flags&flagRun != 0
			for _, k := range keys {
				if hit {
					break
				}
				hit = b.has(k)
			}
			res.BackTo = h.first
			if !hit {
				res.Skipped++
			} else {
				s, err := j.marketScan(segs[i].path, req.Market)
				if err != nil {
					return res, err
				}
				s = s.view(req.At)
				res.Segments++
				got[i] = s
				if s.boundary != 0 {
					res.Boundary, stopped, end = true, true, i
					break
				}
				if keys = missing(got, req.Market, window); len(keys) == 0 {
					break
				}
			}
			if h.first.Before(floor) {
				stopped, end = true, i
				break
			}
		}
		if len(missing(got, req.Market, window)) == 0 {
			break
		}
	}
	// Forward selection over what was read (oldest first), as inspect_many.
	latest, fixtures := selectLatest(got, req.Market)
	venues := make([]string, 0, len(latest))
	for v, h := range latest {
		if h.kind == "quote" {
			venues = append(venues, v)
		}
	}
	sort.Strings(venues)
	// Depth for each quote leg's ref, from the last DepthWindow.
	refs := map[string]bool{}
	type legRef struct{ venue, ref string }
	var wanted []legRef
	quotes := map[string]json.RawMessage{}
	fids := []string{}
	for _, v := range venues {
		h := latest[v]
		var q map[string]json.RawMessage
		if err := json.Unmarshal(h.data, &q); err != nil {
			return res, err
		}
		if !h.seenAt.IsZero() {
			var observed time.Time
			_ = json.Unmarshal(q["observed"], &observed)
			if h.seenAt.After(observed) {
				q["observed"], _ = json.Marshal(h.seenAt)
			}
		}
		raw, _ := json.Marshal(q)
		quotes[v] = raw
		var parsed domain.Quote
		if err := json.Unmarshal(raw, &parsed); err != nil {
			return res, err
		}
		if !contains(fids, parsed.Fixture) {
			fids = append(fids, parsed.Fixture)
		}
		for _, l := range parsed.Legs {
			if l.Ref != "" {
				refs[l.Ref] = true
				wanted = append(wanted, legRef{v, l.Ref})
			}
		}
	}
	// Each wanted (venue, ref)'s last depth record in the window: newest
	// segment first, scanning only segments whose filter may hold a ref still
	// missing, until all are found.
	depths := map[string]record{}
	if len(refs) > 0 {
		since := req.At.Add(-DepthWindow)
		want := map[string]bool{}
		for _, w := range wanted {
			want[w.venue+"\x00"+w.ref] = true
		}
		for i := len(segs) - 1; i >= 0 && len(want) > 0; i-- {
			t, err := j.firstTime(segs[i].path)
			if err != nil {
				break
			}
			left := map[string]bool{}
			for k := range want {
				_, ref, _ := strings.Cut(k, "\x00")
				left[ref] = true
			}
			b := j.index(segs[i].path)
			hit := b == nil
			for ref := range left {
				if hit {
					break
				}
				hit = b.has(depthKey(tok(ref)))
			}
			if hit {
				s, err := j.scan(segs[i].path, req.Market, req.At, since, left)
				if err != nil {
					return res, err
				}
				found := map[string]record{}
				for _, x := range s.recs {
					var d domain.Depth
					if json.Unmarshal(x.r.Data, &d) == nil {
						found[d.Venue+"\x00"+d.Ref] = x.r
					}
				}
				for k, r := range found {
					if want[k] {
						depths[k] = r
						delete(want, k)
					}
				}
			}
			if !t.After(since) {
				break
			}
		}
	}
	// State: fixtures, then each venue's quote followed by its legs' depth.
	var state research.State
	state.Version, state.Seq, state.At, state.Config = 1, res.Seq, res.FrameAt, c
	for _, fid := range fids {
		if f, ok := fixtures[fid]; ok {
			res.Fixture = true
			state.Records = append(state.Records, toJournal(f))
			continue
		}
		f := req.Fixture
		f.ID = fid
		data, _ := json.Marshal(f)
		state.Records = append(state.Records, toJournal(record{Kind: "fixture", ID: fid, At: res.FrameAt, Data: data}))
	}
	for _, v := range venues {
		h := latest[v]
		state.Records = append(state.Records, toJournal(record{Kind: "quote", ID: req.Market, Venue: v, At: h.at, Data: quotes[v]}))
		for _, w := range wanted {
			if w.venue != v {
				continue
			}
			if d, ok := depths[v+"\x00"+w.ref]; ok {
				state.Records = append(state.Records, toJournal(d))
			}
		}
	}
	replay, err := research.New(state, nil)
	if err != nil {
		return res, err
	}
	res.Detail, res.Found = replay.Inspect(req.Market, req.At)
	if res.Found {
		res.Departed = departures(latest, res.Detail.Market, req.At, window, c)
	}
	res.Elapsed = time.Since(began)
	return res, nil
}

// departures lists the venues the walk resolved (a quote, or a withdraw after
// one) that the rebuilt board at `at` does not show: books pull player props
// in the last minutes before the tip, and without this a close read simply
// lost them (Sportsbet on Okongwu Over 2.5 ast, 2026-11-21: last read 8.4 min
// before the close read, aged out). Only venues with a record inside the
// ActiveWindow, which phase 1 reads whole: older segments are read only where
// their filter may hold a still-missing key, so an older venue's last record
// seen may not be its real last one (Bovada came out "stale since 23:28" when
// it was withdrawn at 23:55). Books gone before the window are the archive
// handler's (the bet's own books, at their price at the bet).
func departures(latest map[string]*held, m domain.Market, at, window time.Time, c fair.Config) []Departed {
	out := []Departed{}
	for v, h := range latest {
		if _, on := m.Quotes[v]; on || h.quote == nil || !h.recordAt.After(window) {
			continue
		}
		var q domain.Quote
		if json.Unmarshal(h.quote, &q) != nil {
			continue
		}
		obs := q.Observed
		if h.quoteSeen.After(obs) {
			obs = h.quoteSeen
		}
		d := Departed{Venue: v, Observed: &obs, Known: true}
		for _, l := range q.Legs[:domain.OutcomeCount(m.Key)] {
			d.Odds = append(d.Odds, l.Odds)
		}
		switch {
		case h.kind == "withdraw":
			gone := h.at
			d.GoneAt, d.How = &gone, "withdrawn"
		case c.MaxAge > 0 && obs.Add(c.MaxAge).Before(at):
			gone := obs.Add(c.MaxAge)
			d.GoneAt, d.How = &gone, "stale"
		default:
			d.How = "not shown"
		}
		out = append(out, d)
	}
	SortDeparted(out)
	return out
}

// SortDeparted orders as mockbets.GoneBy: timed departures first, earliest
// first, then by venue.
func SortDeparted(out []Departed) {
	sort.Slice(out, func(i, j int) bool {
		a, b := out[i].GoneAt, out[j].GoneAt
		if (a == nil) != (b == nil) {
			return a != nil
		}
		if a != nil && !a.Equal(*b) {
			return a.Before(*b)
		}
		return out[i].Venue < out[j].Venue
	})
}

func contains(xs []string, x string) bool {
	for _, y := range xs {
		if y == x {
			return true
		}
	}
	return false
}

func toJournal(r record) journal.Record {
	return journal.Record{Kind: r.Kind, ID: r.ID, Venue: r.Venue, At: r.At, Data: r.Data}
}

// ordered returns the read segments' scans oldest first.
func ordered(got map[int]scanned) []scanned {
	idx := make([]int, 0, len(got))
	for i := range got {
		idx = append(idx, i)
	}
	sort.Ints(idx)
	out := make([]scanned, len(idx))
	for n, i := range idx {
		out[n] = got[i]
	}
	return out
}

// selectLatest is inspect_many's forward selection over what was read: per
// venue the last quote/withdraw, a later `seen` advancing its observed time;
// every fixture's last record.
func selectLatest(got map[int]scanned, market string) (map[string]*held, map[string]record) {
	latest := map[string]*held{}
	fixtures := map[string]record{}
	for _, s := range ordered(got) {
		for _, x := range s.recs {
			r := x.r
			if r.Kind == "fixture" {
				fixtures[r.ID] = r
				continue
			}
			if r.ID != market {
				continue
			}
			switch r.Kind {
			case "quote":
				latest[r.Venue] = &held{kind: r.Kind, at: r.At, data: r.Data, recordAt: r.At, quote: r.Data}
			case "withdraw":
				h := &held{kind: r.Kind, at: r.At, data: r.Data, recordAt: r.At}
				if prev := latest[r.Venue]; prev != nil {
					h.quote, h.quoteSeen = prev.quote, prev.quoteSeen
				}
				latest[r.Venue] = h
			case "seen":
				if h := latest[r.Venue]; h != nil {
					h.seenAt, h.recordAt = r.At, r.At
					if h.kind == "quote" {
						h.quoteSeen = r.At
					}
				}
			}
		}
	}
	return latest, fixtures
}

// missing is what the walk still needs, as index keys: each venue active in
// the window (any record of the market after it) with no quote read yet, and
// each quoted fixture with no fixture record read yet.
func missing(got map[int]scanned, market string, window time.Time) []uint64 {
	type act struct {
		recordAt time.Time
		priced   bool
	}
	venues := map[string]*act{}
	for _, s := range ordered(got) {
		for _, x := range s.recs {
			if x.r.ID != market || x.r.Kind == "fixture" {
				continue
			}
			a := venues[x.r.Venue]
			if a == nil {
				a = &act{}
				venues[x.r.Venue] = a
			}
			a.recordAt = x.r.At
			// Only a quote prices a venue: one withdrawn inside the window
			// still needs the quote before it, the price the inspector's
			// "Pulled before this read" shows (departures). Counting the
			// withdraw left that quote to whatever older segment the walk
			// happened to read (Betsafe's came out at a stale price).
			if x.r.Kind == "quote" {
				a.priced = true
			}
		}
	}
	var keys []uint64
	for v, a := range venues {
		if a.recordAt.After(window) && !a.priced {
			keys = append(keys, quoteKey(tok(market), tok(v)))
		}
	}
	latest, fixtures := selectLatest(got, market)
	asked := map[string]bool{}
	for _, h := range latest {
		if h.kind != "quote" {
			continue
		}
		var q struct {
			Fixture string `json:"fixture"`
		}
		if json.Unmarshal(h.data, &q) != nil || asked[q.Fixture] {
			continue
		}
		asked[q.Fixture] = true
		if _, ok := fixtures[q.Fixture]; !ok {
			keys = append(keys, fixtureKey(tok(q.Fixture)))
		}
	}
	return keys
}
