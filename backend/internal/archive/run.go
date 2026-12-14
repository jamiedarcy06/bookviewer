package archive

import (
	"bookviewer/internal/journal"
	"bookviewer/internal/research"
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"runtime/debug"
	"sort"
	"time"

	"github.com/klauspost/compress/zstd"
)

// Options configure a build. Cache is the profile's own directory (the
// caller names it after the model fingerprint); everything in it is derived
// from the journal and safe to delete.
type Options struct {
	Data       string        // journal directory
	Cache      string        // this profile's cache directory
	Profile    string        // fingerprint recorded in every file
	Floor      float64       // keep stretches with EV >= Floor
	Budget     time.Duration // stop after this long (0 = until caught up)
	Checkpoint time.Duration // also checkpoint this often (0 = 10 minutes)
	Stop       string        // stop (and checkpoint) once this file exists
	Until      uint64        // stop after applying this frame (0 = none; tests)
}

// Summary is what a run (or one Step) reports on stdout.
type Summary struct {
	Seq      uint64   `json:"seq"`
	At       float64  `json:"at"`
	Frames   int      `json:"frames"`
	Seconds  float64  `json:"seconds"`
	Written  []string `json:"written"`
	Open     int      `json:"open_games"`
	CaughtUp bool     `json:"caught_up"`
}

var errBudget = errors.New("budget spent")
var errStopped = errors.New("stop requested")

// Session is a builder holding its state in memory between steps. Until
// 2026-11-14 every 5-minute pass was a fresh process that decoded the whole
// checkpoint (~30 s, ~2 GB live), replayed a few minutes of frames and wrote
// it all back (~20 s); `research build -serve` now keeps one Session and
// checkpoints only every Options.Checkpoint and on Close.
//
// Frames are applied strictly in order and the checkpoint is written only
// after the files it implies, so a crash at any point repeats work instead
// of losing or duplicating it.
type Session struct {
	o         Options
	s         *State
	b         *Builder
	lock      io.Closer
	statePath string
	lastSave  time.Time
	dirty     bool // frames applied since the last checkpoint
}

// Open locks the cache and loads its checkpoint.
func Open(o Options) (*Session, error) {
	debug.SetGCPercent(400) // a batch job: trade memory for GC time (the caller sets a memory limit)
	if err := os.MkdirAll(o.Cache, 0700); err != nil {
		return nil, err
	}
	// One builder per cache, ever: a builder orphaned by a killed parent
	// must not race the next one on the same checkpoint.
	lock, err := journal.ExclusiveLock(filepath.Join(o.Cache, "build.lock"))
	if err != nil {
		return nil, err
	}
	x := &Session{o: o, lock: lock, statePath: filepath.Join(o.Cache, "state.json.zst"), lastSave: time.Now()}
	s := newState(o.Profile)
	if err := readState(x.statePath, s); err != nil && !os.IsNotExist(err) {
		lock.Close()
		return nil, fmt.Errorf("read checkpoint: %w", err)
	}
	if s.Version != Version || s.Profile != o.Profile {
		lock.Close()
		return nil, fmt.Errorf("checkpoint %s belongs to profile %q v%d, not %q v%d", x.statePath, s.Profile, s.Version, o.Profile, Version)
	}
	replay, err := research.New(s.Replay, nil)
	if err != nil {
		lock.Close()
		return nil, err
	}
	x.s = s
	x.b = &Builder{S: s, Floor: o.Floor, replay: replay}
	x.b.index()
	x.dirty = !fileExists(x.statePath)
	return x, nil
}

// Step continues through the journal as it stands (or until the budget is
// spent), writes finished games and the still-open ones, and checkpoints
// when one is due.
func (x *Session) Step(budget time.Duration) (Summary, error) {
	started := time.Now()
	every := x.o.Checkpoint
	if every <= 0 {
		every = 10 * time.Minute
	}
	b, s := x.b, x.s
	b.written = nil
	frames := 0
	err := journal.ReadFrom(x.o.Data, s.Seq, func(f journal.Frame, rs []journal.Record) error {
		if x.o.Until > 0 && f.Seq > x.o.Until {
			return errStopped
		}
		if err := b.Apply(f, rs); err != nil {
			return fmt.Errorf("frame %d: %w", f.Seq, err)
		}
		frames++
		x.dirty = true
		if frames%2000 == 0 {
			if err := b.flush(x.o.Cache, s.At); err != nil {
				return err
			}
		}
		if time.Since(x.lastSave) >= every {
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
	caughtUp := err == nil
	if err != nil && !errors.Is(err, errBudget) && !errors.Is(err, errStopped) {
		return Summary{}, err
	}
	if frames > 0 || !fileExists(filepath.Join(x.o.Cache, "open.json.zst")) {
		if err := b.flush(x.o.Cache, s.At); err != nil {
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
	return Summary{Seq: s.Seq, At: s.At, Frames: frames, Seconds: math.Round(time.Since(started).Seconds()*10) / 10,
		Written: append([]string{}, b.written...), Open: len(s.Open), CaughtUp: caughtUp}, nil
}

// Checkpoint writes finished games, the open ones and the state.
func (x *Session) Checkpoint() error {
	if err := x.b.flush(x.o.Cache, x.s.At); err != nil {
		return err
	}
	x.s.Replay = x.b.replay.Checkpoint()
	if err := x.writeOpen(); err != nil {
		return err
	}
	if err := writeState(x.statePath, x.s); err != nil {
		return err
	}
	x.lastSave, x.dirty = time.Now(), false
	return nil
}

// Close checkpoints if anything moved since the last one, and unlocks.
func (x *Session) Close() error {
	defer x.lock.Close()
	if x.dirty {
		return x.Checkpoint()
	}
	return nil
}

func (x *Session) writeOpen() error {
	return writeAtomic(filepath.Join(x.o.Cache, "open.json.zst"), fastOptions, x.b.writeOpen)
}

// Run is one Step over a fresh Session: continue the profile's build from
// its checkpoint, then checkpoint.
func Run(o Options) (Summary, error) {
	x, err := Open(o)
	if err != nil {
		return Summary{}, err
	}
	sum, err := x.Step(o.Budget)
	if err != nil {
		x.lock.Close()
		return Summary{}, err
	}
	return sum, x.Close()
}

// Adopt renames a checkpoint's profile, for a model change declared (and
// verified) to leave the archive's content unchanged -- the caller moves the
// directory. A checkpoint already carrying `to` is left as it is.
func Adopt(cache, from, to string) error {
	lock, err := journal.ExclusiveLock(filepath.Join(cache, "build.lock"))
	if err != nil {
		return err
	}
	defer lock.Close()
	if IsSharded(cache) {
		return adoptShards(cache, from, to)
	}
	path := filepath.Join(cache, "state.json.zst")
	s := newState(from)
	if err := readState(path, s); err != nil {
		return err
	}
	if s.Profile == to {
		return nil
	}
	if s.Profile != from || s.Version != Version {
		return fmt.Errorf("checkpoint %s is profile %q v%d, not %q v%d", path, s.Profile, s.Version, from, Version)
	}
	s.Profile = to
	return writeState(path, s)
}

// Finished games are written once: compress them hard. The state and the
// open games are rewritten every pass/checkpoint: SpeedDefault is ~3.5x
// faster than SpeedBetterCompression on them (2.7 s vs 9.4 s for 1.7 GB).
var encoderOptions = []zstd.EOption{zstd.WithEncoderLevel(zstd.SpeedBetterCompression), zstd.WithWindowSize(1 << 26)}
var fastOptions = []zstd.EOption{zstd.WithEncoderLevel(zstd.SpeedDefault), zstd.WithWindowSize(1 << 26)}

// writeAtomic writes a zstd file through fill (temp, fsync, rename).
func writeAtomic(path string, options []zstd.EOption, fill func(io.Writer) error) error {
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	tmp := path + ".tmp"
	f, err := os.Create(tmp)
	if err != nil {
		return err
	}
	fail := func(err error) error {
		f.Close()
		os.Remove(tmp)
		return err
	}
	z, err := zstd.NewWriter(f, options...)
	if err != nil {
		return fail(err)
	}
	w := bufio.NewWriterSize(z, 1<<20)
	if err = fill(w); err == nil {
		err = w.Flush()
	}
	if err != nil {
		z.Close()
		return fail(err)
	}
	if err = z.Close(); err != nil {
		return fail(err)
	}
	if err = f.Sync(); err != nil {
		return fail(err)
	}
	if err = f.Close(); err != nil {
		os.Remove(tmp)
		return err
	}
	return os.Rename(tmp, path)
}

// writeZstd writes v as zstd JSON atomically.
func writeZstd(path string, v any) error {
	return writeAtomic(path, encoderOptions, func(w io.Writer) error { return json.NewEncoder(w).Encode(v) })
}

func readZstd(path string, v any) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<31))
	if err != nil {
		return err
	}
	defer z.Close()
	return json.NewDecoder(z).Decode(v)
}

// writeState writes the State one open game at a time (json.Encoder builds
// the whole 1+ GB encoding in memory first). The bytes decode exactly as an
// ordinary encoding of the State would.
func writeState(path string, s *State) error {
	return writeAtomic(path, fastOptions, func(w io.Writer) error {
		head := *s
		head.Open = nil
		raw, err := json.Marshal(&head)
		if err != nil {
			return err
		}
		fields := map[string]json.RawMessage{}
		if err := json.Unmarshal(raw, &fields); err != nil {
			return err
		}
		delete(fields, "open")
		keys := make([]string, 0, len(fields))
		for k := range fields {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		if _, err := io.WriteString(w, "{"); err != nil {
			return err
		}
		for _, k := range keys {
			key, _ := json.Marshal(k)
			if _, err := fmt.Fprintf(w, "%s:%s,", key, fields[k]); err != nil {
				return err
			}
		}
		if _, err := io.WriteString(w, `"open":{`); err != nil {
			return err
		}
		fids := make([]string, 0, len(s.Open))
		for fid := range s.Open {
			fids = append(fids, fid)
		}
		sort.Strings(fids)
		for i, fid := range fids {
			key, _ := json.Marshal(fid)
			sep := ","
			if i == 0 {
				sep = ""
			}
			if _, err := fmt.Fprintf(w, "%s%s:", sep, key); err != nil {
				return err
			}
			if err := writeFixtureState(w, s.Open[fid]); err != nil {
				return err
			}
		}
		_, err = io.WriteString(w, "}}\n")
		return err
	})
}

// writeFixtureState encodes one open game a position at a time (a busy
// game's positions are ~400 MB of JSON).
func writeFixtureState(w io.Writer, fx *fixtureState) error {
	head := *fx
	head.Positions = nil
	raw, err := json.Marshal(&head)
	if err != nil {
		return err
	}
	fields := map[string]json.RawMessage{}
	if err := json.Unmarshal(raw, &fields); err != nil {
		return err
	}
	delete(fields, "positions")
	if _, err := io.WriteString(w, `{"positions":{`); err != nil {
		return err
	}
	ids := make([]string, 0, len(fx.Positions))
	for id := range fx.Positions {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	for i, id := range ids {
		key, _ := json.Marshal(id)
		body, err := json.Marshal(fx.Positions[id])
		if err != nil {
			return err
		}
		if i > 0 {
			if _, err := io.WriteString(w, ","); err != nil {
				return err
			}
		}
		if _, err := fmt.Fprintf(w, "%s:", key); err != nil {
			return err
		}
		if _, err := w.Write(body); err != nil {
			return err
		}
	}
	if _, err := io.WriteString(w, "}"); err != nil {
		return err
	}
	keys := make([]string, 0, len(fields))
	for k := range fields {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		key, _ := json.Marshal(k)
		if _, err := fmt.Fprintf(w, ",%s:%s", key, fields[k]); err != nil {
			return err
		}
	}
	_, err = io.WriteString(w, "}")
	return err
}

// readState decodes a checkpoint one open game at a time (a plain Decode
// buffers the whole value first) and upgrades pre-2026-11-14 intervals.
func readState(path string, s *State) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<31))
	if err != nil {
		return err
	}
	defer z.Close()
	dec := json.NewDecoder(bufio.NewReaderSize(z, 1<<20))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return fmt.Errorf("checkpoint is not an object: %v", err)
	}
	rest := map[string]json.RawMessage{}
	open := map[string]*fixtureState{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return err
		}
		key, _ := tok.(string)
		if key != "open" {
			var raw json.RawMessage
			if err := dec.Decode(&raw); err != nil {
				return err
			}
			rest[key] = raw
			continue
		}
		tok, err = dec.Token()
		if err != nil {
			return err
		}
		if tok == nil {
			continue // "open": null
		}
		if tok != json.Delim('{') {
			return fmt.Errorf("checkpoint open is not an object")
		}
		for dec.More() {
			tok, err := dec.Token()
			if err != nil {
				return err
			}
			fid, _ := tok.(string)
			var fx fixtureState
			if err := dec.Decode(&fx); err != nil {
				return err
			}
			fx.upgrade()
			open[fid] = &fx
		}
		if _, err := dec.Token(); err != nil {
			return err
		}
	}
	raw, err := json.Marshal(rest)
	if err != nil {
		return err
	}
	if err := json.Unmarshal(raw, s); err != nil {
		return err
	}
	s.Open = open
	return nil
}
