package tape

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
	"sort"
	"strings"
	"time"

	"github.com/klauspost/compress/zstd"
)

// State is the tape builder's checkpoint: the replay's working set as of
// Seq, the last frame of the last sealed segment.
type State struct {
	Version  int            `json:"version"`
	Seq      uint64         `json:"seq"`
	At       time.Time      `json:"at"`
	Segments []string       `json:"segments"` // sealed segment files, in order
	Replay   research.State `json:"replay"`
}

// BuildOptions configure a tape build.
type BuildOptions struct {
	Data   string        // journal directory
	Dir    string        // tape directory
	Budget time.Duration // stop (sealing what it has) after this long; 0 = until caught up
	Until  uint64        // stop after this frame (0 = none)
	Stop   string        // stop once this file exists
	// SegmentFrames seals a segment after this many frames (0 = 18000,
	// ~30 minutes of journal).
	SegmentFrames int
}

// BuildSummary is what a build reports.
type BuildSummary struct {
	Seq      uint64    `json:"seq"`
	At       time.Time `json:"at"`
	Frames   int       `json:"frames"`
	Seconds  float64   `json:"seconds"`
	Sealed   []string  `json:"sealed"`
	CaughtUp bool      `json:"caught_up"`
}

var errBudget = errors.New("budget spent")
var errStopped = errors.New("stop requested")

const statePath = "state.json.zst"

// Build continues the tape from its checkpoint through the journal as it
// stands. Frames are sealed into segments and the checkpoint written only
// after its segment is, so a crash repeats work instead of losing it:
// segment files the checkpoint doesn't list are leftovers and removed.
func Build(o BuildOptions) (BuildSummary, error) {
	started := time.Now()
	if o.SegmentFrames <= 0 {
		o.SegmentFrames = 18000
	}
	if err := os.MkdirAll(o.Dir, 0700); err != nil {
		return BuildSummary{}, err
	}
	lock, err := journal.ExclusiveLock(filepath.Join(o.Dir, "build.lock"))
	if err != nil {
		return BuildSummary{}, err
	}
	defer lock.Close()
	st, err := ReadState(o.Dir)
	if err != nil {
		return BuildSummary{}, err
	}
	if err := removeOrphans(o.Dir, st); err != nil {
		return BuildSummary{}, err
	}
	replay, err := research.New(st.Replay, nil)
	if err != nil {
		return BuildSummary{}, err
	}
	sum := BuildSummary{Sealed: []string{}}
	var seg *segmentWriter
	seal := func() error {
		if seg == nil {
			return nil
		}
		name, err := seg.seal()
		seg = nil
		if err != nil {
			return err
		}
		st.Segments = append(st.Segments, name)
		st.Replay = replay.Checkpoint()
		st.Seq, st.At = st.Replay.Seq, st.Replay.At
		if err := writeZstdJSON(filepath.Join(o.Dir, statePath), st); err != nil {
			return err
		}
		sum.Sealed = append(sum.Sealed, name)
		return nil
	}
	frames := 0
	err = journal.ReadFrom(o.Data, st.Seq, func(f journal.Frame, rs []journal.Record) error {
		if o.Until > 0 && f.Seq > o.Until {
			return errStopped
		}
		v, err := replay.View(research.Frame{Seq: f.Seq, At: f.At, Records: rs})
		if err != nil {
			return fmt.Errorf("frame %d: %w", f.Seq, err)
		}
		if seg == nil {
			if seg, err = newSegment(o.Dir, f.Seq); err != nil {
				return err
			}
		}
		if err := seg.write(v, rs); err != nil {
			return err
		}
		frames++
		if seg.frames >= o.SegmentFrames {
			if err := seal(); err != nil {
				return err
			}
		}
		if o.Budget > 0 && time.Since(started) >= o.Budget {
			return errBudget
		}
		if o.Stop != "" && frames%200 == 0 && fileExists(o.Stop) {
			return errStopped
		}
		return nil
	})
	sum.CaughtUp = err == nil
	if err != nil && !errors.Is(err, errBudget) && !errors.Is(err, errStopped) {
		if seg != nil {
			seg.abort()
		}
		return sum, err
	}
	if err := seal(); err != nil {
		return sum, err
	}
	sum.Seq, sum.At, sum.Frames = st.Seq, st.At, frames
	sum.Seconds = math.Round(time.Since(started).Seconds()*10) / 10
	return sum, nil
}

// ReadState reads a tape's checkpoint (a fresh State when there is none).
func ReadState(dir string) (*State, error) {
	st := &State{Version: Version}
	err := readZstdJSON(filepath.Join(dir, statePath), st)
	if os.IsNotExist(err) {
		return &State{Version: Version}, nil
	}
	if err != nil {
		return nil, fmt.Errorf("read tape checkpoint: %w", err)
	}
	if st.Version != Version {
		return nil, fmt.Errorf("tape %s is format v%d, not v%d", dir, st.Version, Version)
	}
	return st, nil
}

func removeOrphans(dir string, st *State) error {
	listed := map[string]bool{}
	for _, s := range st.Segments {
		listed[s] = true
	}
	names, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, e := range names {
		n := e.Name()
		if (strings.HasSuffix(n, ".tape.zst") && !listed[n]) || strings.HasSuffix(n, ".tmp") {
			if err := os.Remove(filepath.Join(dir, n)); err != nil {
				return err
			}
		}
	}
	return nil
}

// segmentWriter writes one segment, a temp file renamed into place when
// sealed. Frames are encoded and compressed on a goroutine of its own, off
// the replay: a View is the replay's copy (fresh maps; the slices in it the
// engine only ever replaces, never mutates), so it is safe to hand over.
type segmentWriter struct {
	dir, name string
	f         *os.File
	z         *zstd.Encoder
	w         *bufio.Writer
	frames    int
	in        chan segmentItem
	done      chan error
}

type segmentItem struct {
	v  research.View
	rs []journal.Record
}

// Segments are written once and read by every run: compress them hard.
var segmentOptions = []zstd.EOption{zstd.WithEncoderLevel(zstd.SpeedBetterCompression), zstd.WithWindowSize(1 << 26)}

func newSegment(dir string, first uint64) (*segmentWriter, error) {
	name := fmt.Sprintf("%020d.tape.zst", first)
	f, err := os.Create(filepath.Join(dir, name+".tmp"))
	if err != nil {
		return nil, err
	}
	z, err := zstd.NewWriter(f, segmentOptions...)
	if err != nil {
		f.Close()
		return nil, err
	}
	s := &segmentWriter{dir: dir, name: name, f: f, z: z, w: bufio.NewWriterSize(z, 1<<20),
		in: make(chan segmentItem, 64), done: make(chan error, 1)}
	go s.loop()
	return s, nil
}

func (s *segmentWriter) loop() {
	enc := newEncoder()
	var err error
	for it := range s.in {
		if err != nil {
			continue // drain
		}
		var fr frame
		if fr, err = enc.encode(it.v, it.rs); err != nil {
			continue
		}
		var b []byte
		if b, err = json.Marshal(fr); err != nil {
			continue
		}
		_, err = s.w.Write(append(b, '\n'))
	}
	s.done <- err
}

func (s *segmentWriter) write(v research.View, rs []journal.Record) error {
	select {
	case err := <-s.done: // the encoder stopped early: report it
		s.done <- err
		if err == nil {
			err = fmt.Errorf("tape: segment writer stopped")
		}
		return err
	case s.in <- segmentItem{v, rs}:
	}
	s.frames++
	return nil
}

func (s *segmentWriter) seal() (string, error) {
	close(s.in)
	err := <-s.done
	tmp := filepath.Join(s.dir, s.name+".tmp")
	if err == nil {
		err = s.w.Flush()
	}
	if cerr := s.z.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = s.f.Sync()
	}
	if cerr := s.f.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Rename(tmp, filepath.Join(s.dir, s.name))
	}
	if err != nil {
		os.Remove(tmp)
		return "", err
	}
	return s.name, nil
}

func (s *segmentWriter) abort() {
	close(s.in)
	<-s.done
	s.z.Close()
	s.f.Close()
	os.Remove(filepath.Join(s.dir, s.name+".tmp"))
}

// readSegment calls visit with each decoded frame of one segment.
func readSegment(path string, visit func(Frame) error) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	z, err := zstd.NewReader(f, zstd.WithDecoderConcurrency(1), zstd.WithDecoderMaxWindow(1<<26))
	if err != nil {
		return err
	}
	defer z.Close()
	r := bufio.NewReaderSize(z, 1<<20)
	dec := newDecoder()
	for {
		line, err := r.ReadBytes('\n')
		if err == io.EOF {
			if len(line) > 0 {
				return fmt.Errorf("tape: %s ends mid-frame", path)
			}
			return nil
		}
		if err != nil {
			return err
		}
		var fr frame
		if err := json.Unmarshal(line, &fr); err != nil {
			return fmt.Errorf("tape: %s: %w", path, err)
		}
		out, err := dec.decode(fr)
		if err != nil {
			return err
		}
		if err := visit(out); err != nil {
			return err
		}
	}
}

// Read calls visit with every frame of a tape's sealed segments, in order.
func Read(dir string, visit func(Frame) error) error {
	st, err := ReadState(dir)
	if err != nil {
		return err
	}
	segs := append([]string(nil), st.Segments...)
	if !sort.StringsAreSorted(segs) {
		return fmt.Errorf("tape %s: segments out of order", dir)
	}
	var last uint64
	for _, s := range segs {
		err := readSegment(filepath.Join(dir, s), func(f Frame) error {
			if f.View.Seq <= last {
				return fmt.Errorf("tape %s: frame %d after %d", s, f.View.Seq, last)
			}
			last = f.View.Seq
			return visit(f)
		})
		if err != nil {
			return err
		}
	}
	return nil
}

func fileExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

// writeZstdJSON writes v as zstd JSON atomically (temp, fsync, rename).
func writeZstdJSON(path string, v any) error {
	tmp := path + ".tmp"
	f, err := os.Create(tmp)
	if err != nil {
		return err
	}
	z, err := zstd.NewWriter(f, zstd.WithEncoderLevel(zstd.SpeedDefault))
	if err == nil {
		w := bufio.NewWriterSize(z, 1<<20)
		if err = json.NewEncoder(w).Encode(v); err == nil {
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

func readZstdJSON(path string, v any) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<26))
	if err != nil {
		return err
	}
	defer z.Close()
	return json.NewDecoder(bufio.NewReaderSize(z, 1<<20)).Decode(v)
}
