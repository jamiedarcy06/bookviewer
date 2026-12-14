package journal

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/klauspost/compress/zstd"
)

// Sealed segments are zstd since 2026-11-11 (research/segments.py); legacy
// gzip segments must stay readable beside them, in sequence order.
func TestZstdAndLegacySealedHistory(t *testing.T) {
	dir := t.TempDir()
	day := filepath.Join(dir, "2026-11-01")
	if err := os.MkdirAll(day, 0700); err != nil {
		t.Fatal(err)
	}
	r := []Record{NewRecord("cycle", "", "", time.Now(), nil)}
	frames := make([][]byte, 4)
	for i := range frames {
		frames[i], _ = encode(uint64(i+1), r)
	}
	name := func(seq int) string { return filepath.Join(day, filepathName(seq)) }
	writeZstd := func(path string, raw []byte) {
		f, err := os.Create(path)
		if err != nil {
			t.Fatal(err)
		}
		z, err := zstd.NewWriter(f, zstd.WithWindowSize(1<<26))
		if err != nil {
			t.Fatal(err)
		}
		_, _ = z.Write(raw)
		if err = z.Close(); err != nil {
			t.Fatal(err)
		}
		_ = f.Close()
	}
	writeZstd(name(1)+".zst", frames[0])
	writeZstd(name(2)+".zst", frames[1])
	_ = os.WriteFile(name(3), frames[2], 0600)
	check := func(want int) {
		var seqs []uint64
		if err := Read(dir, func(f Frame, rs []Record) error { seqs = append(seqs, f.Seq); return nil }); err != nil || len(seqs) != want {
			t.Fatalf("read: %v, seqs %v", err, seqs)
		}
		for i, s := range seqs {
			if s != uint64(i+1) {
				t.Fatalf("out of order: %v", seqs)
			}
		}
	}
	check(3)
	// Crash between zstd publication and raw removal: raw wins, no double replay.
	_ = os.WriteFile(name(2), frames[1], 0600)
	check(3)
	_ = os.Remove(name(2))
	// A stale legacy gzip copy beside a zstd one is never read twice.
	_ = os.WriteFile(name(1)+".gz", []byte("never read"), 0600)
	check(3)
	_ = os.Remove(name(1) + ".gz")
	w, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	if w.Stats().Committed != 3 {
		t.Fatal("lost restart sequence")
	}
	_ = w.Close(context.Background())
	// The newest segment must never be compressed.
	writeZstd(name(4)+".zst", frames[3])
	if _, err = Open(dir); err == nil {
		t.Fatal("accepted a compressed newest segment")
	}
	_ = os.Remove(name(4) + ".zst")
	// Damaged compressed bytes fail validation instead of omitting history.
	_ = os.WriteFile(name(1)+".zst", []byte("corrupt"), 0600)
	if err = Read(dir, func(Frame, []Record) error { return nil }); err == nil {
		t.Fatal("accepted corrupt zstd segment")
	}
}

func filepathName(seq int) string {
	return fmt.Sprintf("%020d.jsonl", seq)
}

func TestReadFromSkipsEarlierSegmentsAndFrames(t *testing.T) {
	dir := t.TempDir()
	day := filepath.Join(dir, "2026-11-01")
	_ = os.MkdirAll(day, 0700)
	r := []Record{NewRecord("cycle", "", "", time.Now(), nil)}
	var one, two []byte
	for seq := 1; seq <= 3; seq++ {
		b, _ := encode(uint64(seq), r)
		one = append(one, b...)
	}
	for seq := 4; seq <= 6; seq++ {
		b, _ := encode(uint64(seq), r)
		two = append(two, b...)
	}
	_ = os.WriteFile(filepath.Join(day, filepathName(1)), one, 0600)
	_ = os.WriteFile(filepath.Join(day, filepathName(4)), two, 0600)
	for after, want := range map[uint64][]uint64{0: {1, 2, 3, 4, 5, 6}, 2: {3, 4, 5, 6}, 3: {4, 5, 6}, 5: {6}, 6: nil} {
		var got []uint64
		if err := ReadFrom(dir, after, func(f Frame, _ []Record) error { got = append(got, f.Seq); return nil }); err != nil {
			t.Fatal(err)
		}
		if fmt.Sprint(got) != fmt.Sprint(want) {
			t.Fatalf("after %d: %v, want %v", after, got, want)
		}
	}
	// A corrupt earlier segment is never opened when resuming past it.
	_ = os.WriteFile(filepath.Join(day, filepathName(1)), []byte("garbage\n"), 0600)
	if err := ReadFrom(dir, 3, func(Frame, []Record) error { return nil }); err != nil {
		t.Fatal("opened a segment before the resume point:", err)
	}
}
