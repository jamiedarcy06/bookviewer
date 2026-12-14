package journal

import (
	"bytes"
	"compress/gzip"
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestCompressedSealedHistory(t *testing.T) {
	dir := t.TempDir()
	day := filepath.Join(dir, "2026-11-01")
	if err := os.MkdirAll(day, 0700); err != nil {
		t.Fatal(err)
	}
	r := []Record{NewRecord("cycle", "", "", time.Now(), nil)}
	one, _ := encode(1, r)
	two, _ := encode(2, r)
	first := filepath.Join(day, "00000000000000000001.jsonl")
	f, err := os.Create(first + ".gz")
	if err != nil {
		t.Fatal(err)
	}
	z := gzip.NewWriter(f)
	_, _ = z.Write(one)
	if err = z.Close(); err != nil {
		t.Fatal(err)
	}
	_ = f.Close()
	if err = os.WriteFile(filepath.Join(day, "00000000000000000002.jsonl"), two, 0600); err != nil {
		t.Fatal(err)
	}
	check := func() {
		count := 0
		if err := Read(dir, func(f Frame, rs []Record) error { count++; return nil }); err != nil || count != 2 {
			t.Fatalf("compressed read: %v, count %d", err, count)
		}
	}
	check()
	// Crash between gzip publication and raw removal: no double replay.
	_ = os.WriteFile(first, one, 0600)
	check()
	_ = os.Remove(first)
	w, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	if w.Stats().Committed != 2 {
		t.Fatal("lost restart sequence")
	}
	_ = w.Close(context.Background())
	// Damage compressed bytes: validation must not silently omit history.
	_ = os.WriteFile(first+".gz", []byte("corrupt"), 0600)
	if err = Read(dir, func(Frame, []Record) error { return nil }); err == nil {
		t.Fatal("accepted corrupt archive")
	}
}

func TestCommitRecoveryAndChecksum(t *testing.T) {
	dir := t.TempDir()
	w, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = Open(dir); err == nil {
		t.Fatal("second writer accepted")
	}
	r := NewRecord("test", "id", "", time.Now(), map[string]any{"value": "<&>"})
	done, err := w.Append(context.Background(), []Record{r})
	if err != nil {
		t.Fatal(err)
	}
	if err = <-done; err != nil {
		t.Fatal(err)
	}
	if w.Stats().Committed != 1 {
		t.Fatal("ack before commit")
	}
	if err = w.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	fs, _ := files(dir)
	f, _ := os.OpenFile(fs[0], os.O_APPEND|os.O_WRONLY, 0600)
	f.WriteString(`{"partial":`)
	f.Close()
	w, err = Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	done, err = w.Append(context.Background(), []Record{r})
	if err != nil {
		t.Fatal(err)
	}
	if err = <-done; err != nil {
		t.Fatal(err)
	}
	w.Close(context.Background())
	count := 0
	if err = Read(dir, func(f Frame, rs []Record) error { count++; return nil }); err != nil || count != 2 {
		t.Fatalf("recovery: %v count %d", err, count)
	}
	fs, _ = files(dir)
	raw, _ := os.ReadFile(fs[0])
	raw = bytes.Replace(raw, []byte(`"kind":"test"`), []byte(`"kind":"fake"`), 1)
	os.WriteFile(fs[0], raw, 0600)
	if err = Read(dir, func(Frame, []Record) error { return nil }); err == nil {
		t.Fatal("corruption accepted")
	}
}
