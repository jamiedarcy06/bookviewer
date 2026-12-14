// Package journal is the sole recording writer. A complete checksummed JSONL
// frame is a transaction; incomplete tails are recovered on restart. Every
// accepted frame remains queued until Write+Sync succeeds or shutdown reports
// an error. There are no database writers or checkpoints in collectors.
package journal

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/klauspost/compress/zstd"
)

type Record struct {
	Kind  string          `json:"kind"`
	ID    string          `json:"id,omitempty"`
	Venue string          `json:"venue,omitempty"`
	At    time.Time       `json:"at"`
	Data  json.RawMessage `json:"data,omitempty"`
}

func NewRecord(kind, id, venue string, at time.Time, data any) Record {
	b, err := json.Marshal(data)
	if err != nil {
		panic(err)
	}
	return Record{kind, id, venue, at, b}
}

type Frame struct {
	Version int             `json:"version"`
	Seq     uint64          `json:"seq"`
	At      time.Time       `json:"at"`
	Records json.RawMessage `json:"records"`
	SHA256  string          `json:"sha256"`
}
type Stats struct {
	Accepted   uint64    `json:"accepted"`
	Committed  uint64    `json:"committed"`
	Queued     int       `json:"queued"`
	LastCommit time.Time `json:"last_commit"`
	LastError  string    `json:"last_error,omitempty"`
	Retries    uint64    `json:"retries"`
	Bytes      uint64    `json:"bytes"`
}
type request struct {
	records []Record
	done    chan error
}
type Writer struct {
	dir       string
	queue     chan request
	done      chan struct{}
	mu        sync.RWMutex
	stats     Stats
	err       error
	cancel    context.CancelFunc
	lock      *os.File
	admit     sync.RWMutex
	closed    bool
	closeOnce sync.Once
}

const MaxFrame = 64 << 20

func Open(dir string) (*Writer, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	// Exclusive lock prevents two servers appending the same recording directory.
	lock, err := os.OpenFile(filepath.Join(dir, "writer.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err = lockFile(lock); err != nil {
		lock.Close()
		return nil, fmt.Errorf("recording directory already owned: %w", err)
	}
	_ = lock.Truncate(0)
	fmt.Fprintln(lock, os.Getpid())
	seq, err := recoverLast(dir)
	if err != nil {
		lock.Close()
		return nil, err
	}
	ctx, cancel := context.WithCancel(context.Background())
	w := &Writer{dir: dir, queue: make(chan request, queueDepth), done: make(chan struct{}), cancel: cancel, lock: lock}
	w.stats.Accepted = seq
	w.stats.Committed = seq
	go w.run(ctx, seq)
	return w, nil
}
func (w *Writer) Append(ctx context.Context, records []Record) (<-chan error, error) {
	w.admit.RLock()
	defer w.admit.RUnlock()
	if w.closed {
		return nil, fmt.Errorf("writer closed")
	}
	r := request{records, make(chan error, 1)}
	select {
	case w.queue <- r:
		return r.done, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-w.done:
		return nil, fmt.Errorf("writer closed")
	}
}
func (w *Writer) Stats() Stats {
	w.mu.RLock()
	defer w.mu.RUnlock()
	s := w.stats
	s.Queued = len(w.queue)
	return s
}
func (w *Writer) Close(ctx context.Context) error {
	w.closeOnce.Do(func() { w.admit.Lock(); w.closed = true; close(w.queue); w.admit.Unlock() })
	select {
	case <-w.done:
		w.mu.RLock()
		defer w.mu.RUnlock()
		return w.err
	case <-ctx.Done():
		w.cancel()
		<-w.done
		return ctx.Err()
	}
}
func encode(seq uint64, records []Record) ([]byte, error) {
	b, err := json.Marshal(records)
	if err != nil {
		return nil, err
	}
	sum := sha256.Sum256(b)
	out, err := json.Marshal(Frame{1, seq, time.Now().UTC(), b, hex.EncodeToString(sum[:])})
	return append(out, '\n'), err
}
func (w *Writer) run(ctx context.Context, seq uint64) {
	defer close(w.done)
	defer func() {
		w.admit.Lock()
		defer w.admit.Unlock()
		w.closed = true
		w.mu.RLock()
		err := w.err
		w.mu.RUnlock()
		if err == nil {
			err = fmt.Errorf("writer stopped")
		}
		for {
			select {
			case r, ok := <-w.queue:
				if !ok {
					return
				}
				r.done <- err
			default:
				return
			}
		}
	}()
	defer w.lock.Close()
	var f *os.File
	var path string
	defer func() {
		if f != nil {
			f.Close()
		}
	}()
	// Group commit (2026-11-15): every frame used to get its own fsync, ~15 a
	// second on the HDD; with the archive builder writing to the same disk a
	// sync took long enough for the 128-deep queue to fill and feeds' updates
	// were refused ("recording backpressure"). Now whatever is queued when the
	// writer comes round is written as consecutive frames (same per-request
	// frames and sequence numbers, encoded in order) and synced once; each
	// request is still acknowledged only after its frame is durable.
	type pending struct {
		r   request
		seq uint64
		raw []byte
	}
	fail := func(err error, rs ...request) {
		for _, r := range rs {
			r.done <- err
		}
		w.mu.Lock()
		w.err = err
		w.stats.LastError = err.Error()
		w.mu.Unlock()
	}
	for first := range w.queue {
		batch := []request{first}
	drain:
		for len(batch) < groupFrames {
			select {
			case r, ok := <-w.queue:
				if !ok {
					break drain
				}
				batch = append(batch, r)
			default:
				break drain
			}
		}
		frames := make([]pending, 0, len(batch))
		var encodeErr error
		bad := -1
		for i, r := range batch {
			raw, err := encode(seq+1, r.records)
			if err == nil && len(raw) > MaxFrame {
				err = fmt.Errorf("frame exceeds %d bytes", MaxFrame)
			}
			if err != nil {
				encodeErr, bad = err, i
				break
			}
			seq++
			frames = append(frames, pending{r, seq, raw})
		}
		if len(frames) > 0 {
			w.mu.Lock()
			w.stats.Accepted = seq
			w.mu.Unlock()
		}
		for len(frames) > 0 {
			var err error
			if f == nil {
				day := time.Now().UTC().Format("2006-01-02")
				dir := filepath.Join(w.dir, day)
				err = os.MkdirAll(dir, 0700)
				if err == nil {
					path = filepath.Join(dir, fmt.Sprintf("%020d.jsonl", frames[0].seq))
					f, err = os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_RDWR, 0600)
				}
			}
			var offset int64
			if err == nil {
				offset, err = f.Seek(0, io.SeekEnd)
			}
			if err == nil {
				buf := make([]byte, 0, func() int {
					n := 0
					for _, p := range frames {
						n += len(p.raw)
					}
					return n
				}())
				for _, p := range frames {
					buf = append(buf, p.raw...)
				}
				var n int
				n, err = f.Write(buf)
				if err == nil && n != len(buf) {
					err = io.ErrShortWrite
				}
				if err == nil {
					err = f.Sync()
				}
				if err != nil {
					if e := f.Truncate(offset); e != nil {
						err = fmt.Errorf("write failed and cannot restore frame boundary: %w", e)
						rs := make([]request, 0, len(batch))
						for _, p := range frames {
							rs = append(rs, p.r)
						}
						fail(err, append(rs, batch[len(frames):]...)...)
						return
					}
				} else {
					w.mu.Lock()
					w.stats.Committed = frames[len(frames)-1].seq
					w.stats.LastCommit = time.Now().UTC()
					w.stats.LastError = ""
					w.stats.Bytes += uint64(len(buf))
					w.mu.Unlock()
					for _, p := range frames {
						p.r.done <- nil
					}
					info, _ := f.Stat()
					if info != nil && (info.Size() > 32<<20 || filepath.Base(filepath.Dir(path)) != time.Now().UTC().Format("2006-01-02")) {
						f.Close()
						f = nil
					}
					break
				}
			}
			w.mu.Lock()
			w.stats.Retries++
			w.stats.LastError = err.Error()
			w.mu.Unlock()
			select {
			case <-ctx.Done():
				for _, p := range frames {
					p.r.done <- ctx.Err()
				}
				for _, r := range batch[len(frames):] {
					r.done <- ctx.Err()
				}
				w.mu.Lock()
				w.err = ctx.Err()
				w.mu.Unlock()
				return
			case <-time.After(time.Second):
			}
		}
		if encodeErr != nil {
			fail(encodeErr, batch[bad:]...)
			return
		}
	}
}

// groupFrames bounds one group commit (requests per sync).
//
// 2026-12-02: 64 per sync and a 128-deep queue refused feed updates every
// second while another app's archive kept the HDD at 100% (fsyncs of
// 0.3-3s; Engine.Apply waits only 100ms to enqueue). A whole backlog now goes
// out in one sync, and the queue holds minutes of it: its memory is bounded
// by the real record rate (~0.5 MB/s), and an update refused is lost.
const groupFrames = 512
const queueDepth = 2048

// Sealed segments are compressed by research/segments.py: zstd (.zst) now,
// gzip (.gz) before 2026-11-11. A segment can transiently exist raw plus one
// compressed copy; raw wins, then .zst, then .gz.
var compressedSuffixes = []string{".zst", ".gz"}

func files(dir string) ([]string, error) {
	fs, err := filepath.Glob(filepath.Join(dir, "*", "*.jsonl"))
	if err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	for _, p := range fs {
		seen[p] = true
	}
	for _, suffix := range compressedSuffixes {
		zipped, err := filepath.Glob(filepath.Join(dir, "*", "*.jsonl"+suffix))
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
	sort.Strings(fs)
	return fs, err
}

func isCompressed(path string) bool {
	for _, suffix := range compressedSuffixes {
		if strings.HasSuffix(path, ".jsonl"+suffix) {
			return true
		}
	}
	return false
}

type segmentReader struct {
	io.Reader
	file  *os.File
	close func()
}

func (r *segmentReader) Close() error {
	r.close()
	return r.file.Close()
}
func openSegment(path string) (io.ReadCloser, error) {
	f, err := os.Open(path)
	// Compressed after the directory was listed: open the compressed copy.
	for _, suffix := range compressedSuffixes {
		if !os.IsNotExist(err) || isCompressed(path) {
			break
		}
		f, err = os.Open(path + suffix)
		if err == nil {
			path += suffix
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
		return &segmentReader{Reader: z, file: f, close: z.Close}, nil
	case strings.HasSuffix(path, ".gz"):
		z, err := gzip.NewReader(f)
		if err != nil {
			f.Close()
			return nil, err
		}
		return &segmentReader{Reader: z, file: f, close: func() { _ = z.Close() }}, nil
	}
	return f, nil
}
func decode(line []byte) (Frame, error) {
	var f Frame
	if err := json.Unmarshal(line, &f); err != nil {
		return f, err
	}
	if f.Version != 1 {
		return f, fmt.Errorf("unknown journal version %d", f.Version)
	}
	sum := sha256.Sum256(f.Records)
	if hex.EncodeToString(sum[:]) != f.SHA256 {
		return f, fmt.Errorf("frame %d checksum mismatch", f.Seq)
	}
	return f, nil
}
func recoverLast(dir string) (uint64, error) {
	fs, err := files(dir)
	if err != nil || len(fs) == 0 {
		return 0, err
	}
	var seq uint64
	// Read the last segment only at startup; sealed files are immutable.
	path := fs[len(fs)-1]
	if isCompressed(path) {
		return 0, fmt.Errorf("newest journal segment must remain uncompressed: %s", path)
	}
	// An interrupted first write can leave an empty new segment. Its filename
	// reserves the first sequence, so preceding committed frames remain ordered.
	if first, err := strconv.ParseUint(strings.TrimSuffix(filepath.Base(path), ".jsonl"), 10, 64); err == nil && first > 0 {
		seq = first - 1
	}
	f, err := os.OpenFile(path, os.O_RDWR, 0600)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	r := bufio.NewReaderSize(f, 64<<10)
	var good int64
	for {
		line, e := r.ReadBytes('\n')
		if e == io.EOF {
			if len(line) > 0 {
				if err = f.Truncate(good); err != nil {
					return 0, err
				}
			}
			break
		}
		if e != nil {
			return 0, e
		}
		fr, e := decode(bytes.TrimSpace(line))
		if e != nil {
			return 0, fmt.Errorf("%s: %w", path, e)
		}
		if fr.Seq <= seq {
			return 0, fmt.Errorf("nonmonotonic frame")
		}
		seq = fr.Seq
		good += int64(len(line))
	}
	return seq, nil
}
func Read(dir string, visit func(Frame, []Record) error) error {
	return ReadFrom(dir, 0, visit)
}

// ReadFrom visits frames with Seq > after in order. Segments are named by
// their first sequence, so whole segments before `after` are not opened.
func ReadFrom(dir string, after uint64, visit func(Frame, []Record) error) error {
	fs, err := files(dir)
	if err != nil {
		return err
	}
	if after > 0 {
		skip := 0
		for i := 1; i < len(fs); i++ {
			if first, ok := firstSeq(fs[i]); ok && first <= after+1 {
				skip = i
			}
		}
		fs = fs[skip:]
	}
	var seq uint64
	for i, p := range fs {
		f, err := openSegment(p)
		if err != nil {
			return err
		}
		r := bufio.NewReader(f)
		for {
			line, e := r.ReadBytes('\n')
			if e == io.EOF {
				if len(line) > 0 && i != len(fs)-1 {
					f.Close()
					return fmt.Errorf("partial sealed segment %s", p)
				}
				break
			}
			if e != nil {
				f.Close()
				return e
			}
			if len(line) > MaxFrame {
				f.Close()
				return fmt.Errorf("oversized frame")
			}
			fr, e := decode(bytes.TrimSpace(line))
			if e != nil {
				f.Close()
				return e
			}
			if fr.Seq <= seq {
				f.Close()
				return fmt.Errorf("nonmonotonic sequence")
			}
			seq = fr.Seq
			if fr.Seq <= after {
				continue
			}
			var rs []Record
			if e = json.Unmarshal(fr.Records, &rs); e != nil {
				f.Close()
				return e
			}
			if e = visit(fr, rs); e != nil {
				f.Close()
				return e
			}
		}
		f.Close()
	}
	return nil
}

// firstSeq is the first sequence a segment holds, from its file name.
func firstSeq(path string) (uint64, bool) {
	base := filepath.Base(path)
	if i := strings.Index(base, ".jsonl"); i >= 0 {
		base = base[:i]
	}
	v, err := strconv.ParseUint(base, 10, 64)
	return v, err == nil
}
