package journal

import (
	"context"
	"sync"
	"testing"
	"time"
)

// Group commit: many concurrent appends are all acknowledged, and the journal
// reads back one frame per request with contiguous sequence numbers.
func TestGroupCommitConcurrentAppends(t *testing.T) {
	dir := t.TempDir()
	w, err := Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	const writers, each = 16, 50
	var wg sync.WaitGroup
	errs := make(chan error, writers*each)
	for g := 0; g < writers; g++ {
		wg.Add(1)
		go func(g int) {
			defer wg.Done()
			for i := 0; i < each; i++ {
				done, err := w.Append(context.Background(), []Record{NewRecord("test", "", "", time.Now(), map[string]int{"g": g, "i": i})})
				if err != nil {
					errs <- err
					return
				}
				if err := <-done; err != nil {
					errs <- err
				}
			}
		}(g)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatal(err)
	}
	if err := w.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	var seqs []uint64
	if err := ReadFrom(dir, 0, func(f Frame, rs []Record) error {
		if len(rs) != 1 {
			t.Fatalf("frame %d has %d records", f.Seq, len(rs))
		}
		seqs = append(seqs, f.Seq)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if len(seqs) != writers*each {
		t.Fatalf("read %d frames, want %d", len(seqs), writers*each)
	}
	for i, s := range seqs {
		if s != uint64(i+1) {
			t.Fatalf("frame %d has seq %d", i, s)
		}
	}
	if st := w.Stats(); st.Committed != writers*each || st.Accepted != writers*each {
		t.Fatalf("stats %+v", st)
	}
}
