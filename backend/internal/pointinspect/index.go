package pointinspect

// The segment index: one small Bloom filter per sealed journal segment, on the
// SSD, saying which keys the segment holds --
//
//   - a market's quote/withdraw from one venue ("q" + id + venue),
//   - a fixture record ("f" + id),
//   - a depth record for one ref ("d" + ref),
//
// plus whether it holds a run/run_stop (a process boundary). Inspect walks
// back through the filters instead of decompressing every segment: a quiet
// book's last price 19 hours back used to cost ~1400 segment decompressions
// (35-70s); now it costs ~1400 tiny SSD reads and a handful of real scans.
//
// A filter can only answer "maybe" or "no", so a false positive costs one
// extra scan and never changes the result; a segment with no filter yet
// (the indexer still catching up, or the growing newest segment) is scanned
// as before. Keys are the raw JSON string tokens exactly as the writer's
// json.Marshal wrote them -- the same bytes scan's needles match -- so the
// index needs no JSON decoding.

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"errors"
	"io"
	"log"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

const (
	indexMagic   = "PIX1"
	indexExt     = ".pix"
	bloomK       = 10
	bloomBitsPer = 15 // ~0.1% false positives at k=10
	flagRun      = 1
)

// bloom is one segment's filter.
type bloom struct {
	flags uint32
	bits  []uint64
}

func fnv64(parts ...[]byte) uint64 {
	h := uint64(14695981039346656037)
	for _, p := range parts {
		for _, c := range p {
			h ^= uint64(c)
			h *= 1099511628211
		}
		// Separator so ("ab","c") != ("a","bc").
		h ^= 0xff
		h *= 1099511628211
	}
	return h
}

func mix(x uint64) uint64 {
	x ^= x >> 30
	x *= 0xbf58476d1ce4e5b9
	x ^= x >> 27
	x *= 0x94d049bb133111eb
	x ^= x >> 31
	return x
}

func probes(h uint64, m uint64, f func(uint64) bool) bool {
	h1, h2 := mix(h), mix(h^0x9e3779b97f4a7c15)|1
	for i := uint64(0); i < bloomK; i++ {
		if !f((h1 + i*h2) % m) {
			return false
		}
	}
	return true
}

func (b *bloom) add(h uint64) {
	m := uint64(len(b.bits)) * 64
	probes(h, m, func(p uint64) bool { b.bits[p/64] |= 1 << (p % 64); return true })
}

func (b *bloom) has(h uint64) bool {
	if b == nil {
		return true // no index: maybe
	}
	m := uint64(len(b.bits)) * 64
	if m == 0 {
		return false
	}
	return probes(h, m, func(p uint64) bool { return b.bits[p/64]&(1<<(p%64)) != 0 })
}

// Key hashes. tok is a JSON string token including its quotes.
func quoteKey(marketTok, venueTok []byte) uint64 { return fnv64([]byte("q"), marketTok, venueTok) }
func fixtureKey(idTok []byte) uint64             { return fnv64([]byte("f"), idTok) }
func depthKey(refTok []byte) uint64              { return fnv64([]byte("d"), refTok) }

func tok(s string) []byte { return needle("", s) }

// stringToken returns the JSON string token at line[i:] (line[i] == '"').
func stringToken(line []byte, i int) ([]byte, bool) {
	if i >= len(line) || line[i] != '"' {
		return nil, false
	}
	for k := i + 1; k < len(line); k++ {
		switch line[k] {
		case '\\':
			k++
		case '"':
			return line[i : k+1], true
		}
	}
	return nil, false
}

var (
	ixQuote    = []byte(`{"kind":"quote","id":`)
	ixWithdraw = []byte(`{"kind":"withdraw","id":`)
	ixFixture  = []byte(`{"kind":"fixture","id":`)
	ixVenue    = []byte(`,"venue":`)
	ixRef      = []byte(`"ref":`)
	ixKind     = []byte(`{"kind":"`)
	ixDepth    = []byte(`{"kind":"depth",`)
	ixRun      = []byte(`{"kind":"run",`)
	ixRunStop  = []byte(`{"kind":"run_stop",`)
)

// buildIndex reads one sealed segment and returns its key hashes + flags.
func buildIndex(path string) ([]uint64, uint32, error) {
	r, err := openWhole(path)
	if err != nil {
		return nil, 0, err
	}
	defer r.Close()
	br := bufio.NewReaderSize(r, 1<<20)
	seen := map[uint64]struct{}{}
	var flags uint32
	var buf []byte
	each := func(line, n []byte, f func(at int)) {
		for off := 0; ; {
			k := bytes.Index(line[off:], n)
			if k < 0 {
				return
			}
			f(off + k)
			off += k + len(n)
		}
	}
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
			if bytes.Contains(line, ixRun) || bytes.Contains(line, ixRunStop) {
				flags |= flagRun
			}
			for _, n := range [][]byte{ixQuote, ixWithdraw} {
				each(line, n, func(at int) {
					id, ok := stringToken(line, at+len(n))
					if !ok {
						return
					}
					venue := []byte(`""`) // omitempty: no venue field
					rest := line[at+len(n)+len(id):]
					if bytes.HasPrefix(rest, ixVenue) {
						if v, ok := stringToken(rest, len(ixVenue)); ok {
							venue = v
						}
					}
					seen[quoteKey(id, venue)] = struct{}{}
				})
			}
			each(line, ixFixture, func(at int) {
				if id, ok := stringToken(line, at+len(ixFixture)); ok {
					seen[fixtureKey(id)] = struct{}{}
				}
			})
			each(line, ixRef, func(at int) {
				s := bytes.LastIndex(line[:at], ixKind)
				if s < 0 || !bytes.HasPrefix(line[s:], ixDepth) {
					return
				}
				if ref, ok := stringToken(line, at+len(ixRef)); ok {
					seen[depthKey(ref)] = struct{}{}
				}
			})
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, 0, err
		}
	}
	out := make([]uint64, 0, len(seen))
	for h := range seen {
		out = append(out, h)
	}
	return out, flags, nil
}

func encodeIndex(keys []uint64, flags uint32) []byte {
	words := (len(keys)*bloomBitsPer + 63) / 64
	if words < 1 {
		words = 1
	}
	b := bloom{flags: flags, bits: make([]uint64, words)}
	for _, h := range keys {
		b.add(h)
	}
	out := make([]byte, 0, 16+8*words)
	out = append(out, indexMagic...)
	out = binary.LittleEndian.AppendUint32(out, flags)
	out = binary.LittleEndian.AppendUint64(out, uint64(words))
	for _, w := range b.bits {
		out = binary.LittleEndian.AppendUint64(out, w)
	}
	return out
}

func decodeIndex(raw []byte) (*bloom, error) {
	if len(raw) < 16 || string(raw[:4]) != indexMagic {
		return nil, errors.New("bad index header")
	}
	flags := binary.LittleEndian.Uint32(raw[4:])
	words := binary.LittleEndian.Uint64(raw[8:])
	if words > math.MaxInt32 || uint64(len(raw)-16) != words*8 {
		return nil, errors.New("bad index length")
	}
	b := &bloom{flags: flags, bits: make([]uint64, words)}
	for i := range b.bits {
		b.bits[i] = binary.LittleEndian.Uint64(raw[16+8*i:])
	}
	return b, nil
}

// segmentBase is a segment's name without its compression suffix: an index
// built off the raw file stays valid once it is compressed.
func segmentBase(path string) string {
	return strings.TrimSuffix(strings.TrimSuffix(filepath.Base(path), ".zst"), ".gz")
}

func (j *Journal) indexPath(seg string) string {
	return filepath.Join(j.indexDir, filepath.Base(filepath.Dir(seg)), segmentBase(seg)+indexExt)
}

// index loads a segment's filter, or nil (= scan it) when there is none.
func (j *Journal) index(seg string) *bloom {
	if j.indexDir == "" {
		return nil
	}
	raw, err := os.ReadFile(j.indexPath(seg))
	if err != nil {
		return nil
	}
	b, err := decodeIndex(raw)
	if err != nil {
		return nil
	}
	return b
}

// IndexSegment builds and writes one segment's filter.
func (j *Journal) IndexSegment(seg string) error {
	j.sem <- struct{}{}
	keys, flags, err := buildIndex(seg)
	<-j.sem
	if err != nil {
		return err
	}
	dst := j.indexPath(seg)
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	tmp := dst + ".tmp"
	if err := os.WriteFile(tmp, encodeIndex(keys, flags), 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, dst)
}

// Index keeps every sealed segment indexed: newest first (recent bets are
// opened most), then back through the history. Runs forever; gentle on the
// HDD the recorder writes to (one segment at a time through ioGate).
func (j *Journal) Index(every time.Duration) {
	if j.indexDir == "" {
		return
	}
	done := map[string]bool{}
	var mu sync.Mutex
	for {
		fs, err := j.files()
		built, failed := 0, 0
		began := time.Now()
		if err == nil {
			// The newest segment is still growing: never indexed.
			for i := len(fs) - 2; i >= 0; i-- {
				base := segmentBase(fs[i])
				mu.Lock()
				ok := done[base]
				mu.Unlock()
				if ok {
					continue
				}
				if _, err := os.Stat(j.indexPath(fs[i])); err == nil {
					done[base] = true
					continue
				}
				if err := j.IndexSegment(fs[i]); err != nil {
					failed++
					if failed <= 3 {
						log.Printf("pointinspect: index %s: %v", fs[i], err)
					}
					continue
				}
				done[base] = true
				built++
				time.Sleep(5 * time.Millisecond)
			}
		}
		if built > 0 || failed > 0 {
			log.Printf("pointinspect: indexed %d segments in %s (%d failed)", built, time.Since(began).Round(time.Second), failed)
		}
		time.Sleep(every)
	}
}

// IndexDir picks where the filters live: BOOKVIEWER_POINT_INDEX, else next to
// the research index on the SSD (BOOKVIEWER_RESEARCH_DB's parent's parent),
// else under the recording directory.
func IndexDir(recordings string) string {
	if p := os.Getenv("BOOKVIEWER_POINT_INDEX"); p != "" {
		return p
	}
	if p := os.Getenv("BOOKVIEWER_RESEARCH_DB"); p != "" {
		return filepath.Join(filepath.Dir(filepath.Dir(p)), "pointindex")
	}
	return filepath.Join(recordings, "pointindex")
}
