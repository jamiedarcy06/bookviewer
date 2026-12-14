package pointinspect

import (
	"compress/gzip"
	"io"
	"os"
	"path/filepath"
	"sync"
	"testing"
)

func gzipSegment(t *testing.T, dir, name, body string) string {
	t.Helper()
	path := filepath.Join(dir, name+".jsonl.gz")
	f, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	z := gzip.NewWriter(f)
	if _, err = z.Write([]byte(body)); err != nil {
		t.Fatal(err)
	}
	if err = z.Close(); err != nil {
		t.Fatal(err)
	}
	if err = f.Close(); err != nil {
		t.Fatal(err)
	}
	return path
}
func TestSegmentBuffersReuseAndBounds(t *testing.T) {
	dir := t.TempDir()
	c := newSegmentBuffers(80)
	path := gzipSegment(t, dir, "one", "one segment")
	read := func(path string) string {
		t.Helper()
		r, err := c.open(path)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Close()
		raw, err := io.ReadAll(r)
		if err != nil {
			t.Fatal(err)
		}
		return string(raw)
	}
	if read(path) != "one segment" {
		t.Fatal("bad segment")
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if read(path) != "one segment" {
		t.Fatal("cache was not reused")
	}
	for _, name := range []string{"two", "three", "four", "five", "six", "seven"} {
		read(gzipSegment(t, dir, name, "another segment"))
	}
	if c.used > c.limit {
		t.Fatal("cache escaped bound", c.used)
	}
	if c.items[path] != nil {
		t.Fatal("old segment was not evicted")
	}
	large := gzipSegment(t, dir, "large", "this segment is larger than the per-item limit")
	if read(large) != "this segment is larger than the per-item limit" || c.items[large] != nil {
		t.Fatal("oversize streaming failed")
	}
	mutable := filepath.Join(dir, "live.jsonl")
	os.WriteFile(mutable, []byte("before"), 0o644)
	read(mutable)
	os.WriteFile(mutable, []byte("after"), 0o644)
	if read(mutable) != "after" {
		t.Fatal("cached a mutable segment")
	}
}
func TestSegmentBuffersConcurrentReaders(t *testing.T) {
	dir := t.TempDir()
	path := gzipSegment(t, dir, "one", "shared segment")
	c := newSegmentBuffers(1024)
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			r, err := c.open(path)
			if err != nil {
				t.Error(err)
				return
			}
			defer r.Close()
			raw, err := io.ReadAll(r)
			if err != nil || string(raw) != "shared segment" {
				t.Error(string(raw), err)
			}
		}()
	}
	wg.Wait()
	if c.used != len("shared segment") || len(c.items) != 1 {
		t.Fatal(c.used, len(c.items))
	}
}
