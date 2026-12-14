package pointinspect

import (
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

func TestBloomRoundTrip(t *testing.T) {
	var keys []uint64
	for i := 0; i < 5000; i++ {
		keys = append(keys, quoteKey(tok(fmt.Sprintf("m%06d", i)), tok("pinnacle")))
	}
	b, err := decodeIndex(encodeIndex(keys, flagRun))
	if err != nil {
		t.Fatal(err)
	}
	if b.flags != flagRun {
		t.Fatalf("flags %d", b.flags)
	}
	for _, k := range keys {
		if !b.has(k) {
			t.Fatal("false negative")
		}
	}
	fp := 0
	for i := 0; i < 100000; i++ {
		if b.has(quoteKey(tok(fmt.Sprintf("x%06d", i)), tok("pinnacle"))) {
			fp++
		}
	}
	if fp > 500 { // ~0.1% expected
		t.Fatalf("false positive rate %d/100000", fp)
	}
	var nilBloom *bloom
	if !nilBloom.has(1) {
		t.Fatal("no index must mean maybe")
	}
	if _, err := decodeIndex([]byte("PIX1short")); err == nil {
		t.Fatal("short index accepted")
	}
}

func TestBuildIndexKeys(t *testing.T) {
	dir := t.TempDir()
	seg := filepath.Join(dir, "2026-11-17", "00000000000000000001.jsonl")
	_ = os.MkdirAll(filepath.Dir(seg), 0o755)
	lines := `{"version":1,"seq":1,"at":"2026-11-17T00:00:00Z","records":[{"kind":"run","at":"2026-11-17T00:00:00Z","data":{}}]}
{"version":1,"seq":2,"at":"2026-11-17T00:00:01Z","records":[{"kind":"quote","id":"mkt1","venue":"pinnacle","at":"2026-11-17T00:00:01Z","data":{"fixture":"fx1","legs":[{"ref":"legref"}]}},{"kind":"withdraw","id":"mkt2","venue":"tab","at":"2026-11-17T00:00:01Z"},{"kind":"seen","id":"mkt3","venue":"tab","at":"2026-11-17T00:00:01Z"},{"kind":"fixture","id":"fx1","venue":"tab","at":"2026-11-17T00:00:01Z","data":{}},{"kind":"depth","id":"x","venue":"kalshi","at":"2026-11-17T00:00:01Z","data":{"venue":"kalshi","ref":"KX-1|yes","bids":[]}},{"kind":"quote","id":"mkt4","at":"2026-11-17T00:00:01Z","data":{}}]}
`
	if err := os.WriteFile(seg, []byte(lines), 0o644); err != nil {
		t.Fatal(err)
	}
	keys, flags, err := buildIndex(seg)
	if err != nil {
		t.Fatal(err)
	}
	if flags&flagRun == 0 {
		t.Fatal("run boundary not flagged")
	}
	got := map[uint64]bool{}
	for _, k := range keys {
		got[k] = true
	}
	for name, k := range map[string]uint64{
		"quote":          quoteKey(tok("mkt1"), tok("pinnacle")),
		"withdraw":       quoteKey(tok("mkt2"), tok("tab")),
		"no-venue quote": quoteKey(tok("mkt4"), tok("")),
		"fixture":        fixtureKey(tok("fx1")),
		"depth ref":      depthKey(tok("KX-1|yes")),
	} {
		if !got[k] {
			t.Errorf("%s key missing", name)
		}
	}
	for name, k := range map[string]uint64{
		"seen":          quoteKey(tok("mkt3"), tok("tab")),
		"quote leg ref": depthKey(tok("legref")),
		"wrong venue":   quoteKey(tok("mkt1"), tok("tab")),
	} {
		if got[k] {
			t.Errorf("%s must not be indexed", name)
		}
	}
	if len(keys) != 5 {
		t.Errorf("%d keys, want 5", len(keys))
	}
	// Written next to an index dir keyed by the segment's day + base name,
	// valid after compression renames it.
	j := New(dir)
	j.indexDir = filepath.Join(dir, "ix")
	if err := j.IndexSegment(seg); err != nil {
		t.Fatal(err)
	}
	if b := j.index(seg + ".zst"); b == nil || !b.has(fixtureKey(tok("fx1"))) {
		t.Fatal("index not found for the compressed name")
	}
}
