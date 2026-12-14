package pointinspect

import (
	"bookviewer/internal/fair"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestHeadCacheSurvivesRestartAndCompression(t *testing.T) {
	dir := t.TempDir()
	seg := filepath.Join(dir, "2026-11-11", "00000000000000000001.jsonl")
	if err := os.MkdirAll(filepath.Dir(seg), 0o755); err != nil {
		t.Fatal(err)
	}
	frame := `{"version":1,"seq":1,"at":"2026-11-11T00:00:00Z","records":[{"kind":"run","at":"2026-11-11T00:00:00Z","data":{"config":{"max_age_ns":123000000000}}}]}` + "\n"
	if err := os.WriteFile(seg, []byte(frame), 0o644); err != nil {
		t.Fatal(err)
	}
	j := New(dir)
	j.indexDir = filepath.Join(dir, "ix")
	h, err := j.head(seg)
	if err != nil || !h.run || h.cfg == nil || h.cfg.MaxAge != 123*time.Second {
		t.Fatal(h, err)
	}
	// No compressed file exists. The renamed path must resolve from the
	// durable metadata without opening the large source segment at all.
	if err := os.Remove(seg); err != nil {
		t.Fatal(err)
	}
	j = New(dir)
	j.indexDir = filepath.Join(dir, "ix")
	got, err := j.head(seg + ".zst")
	if err != nil || !got.first.Equal(h.first) || !got.run || got.cfg.MaxAge != h.cfg.MaxAge {
		t.Fatal(got, err)
	}
	if err := os.WriteFile(j.headPath(seg), []byte("incomplete"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, ok := j.loadHead(seg); ok {
		t.Fatal("accepted corrupt head metadata")
	}
}

func TestConfigSkipsIndexedNonRunSegments(t *testing.T) {
	dir := t.TempDir()
	j := New(dir)
	j.indexDir = filepath.Join(dir, "ix")
	day := filepath.Join(dir, "2026-11-11")
	run := filepath.Join(day, "00000000000000000001.jsonl")
	quiet := filepath.Join(day, "00000000000000000002.jsonl.zst")
	if err := os.MkdirAll(filepath.Dir(j.indexPath(quiet)), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(j.indexPath(quiet), encodeIndex(nil, 0), 0o644); err != nil {
		t.Fatal(err)
	}
	cfg := fair.Default()
	cfg.MaxAge = 123 * time.Second
	j.saveHead(run, head{first: time.Now().UTC(), run: true, cfg: &cfg})
	got := j.config([]segment{{path: run}, {path: quiet}})
	if got.MaxAge != cfg.MaxAge {
		t.Fatal(got)
	}
	if len(j.heads) != 1 {
		t.Fatalf("opened an unrelated segment: %d heads", len(j.heads))
	}
}

func TestWarmSkipsIndexedSegmentsWithoutSavedHeads(t *testing.T) {
	dir := t.TempDir()
	j := New(dir)
	j.indexDir = filepath.Join(dir, "ix")
	seg := filepath.Join(dir, "2026-11-11", "00000000000000000001.jsonl")
	if err := os.MkdirAll(filepath.Dir(seg), 0o755); err != nil {
		t.Fatal(err)
	}
	// Startup warming must not read a non-run segment merely to find its
	// header. A foreground request reads it only when needed.
	if err := os.WriteFile(seg, []byte(`{"version":1,"seq":1,"at":"2026-11-11T00:00:00Z","records":[]}`+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(j.indexPath(seg)), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(j.indexPath(seg), encodeIndex(nil, 0), 0o644); err != nil {
		t.Fatal(err)
	}
	j.Warm()
	if len(j.heads) != 0 {
		t.Fatal("opened unrelated segment")
	}
}
