package pointinspect

import (
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// POINTINSPECT_LIVE=<recordings dir> [POINTINSPECT_WORKERS=4] go test -run LiveBuildIndex -v -timeout 0
// builds every sealed segment's filter not built yet (what the server's
// indexer does one at a time), in parallel.
func TestLiveBuildIndex(t *testing.T) {
	dir := os.Getenv("POINTINSPECT_LIVE")
	if dir == "" {
		t.Skip("live")
	}
	workers, _ := strconv.Atoi(os.Getenv("POINTINSPECT_WORKERS"))
	if workers < 1 {
		workers = 4
	}
	j := New(dir)
	fs, err := j.files()
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("index dir %s, %d segments", j.indexDir, len(fs))
	jobs := make(chan string)
	var n, bad atomic.Int64
	began := time.Now()
	var wg sync.WaitGroup
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for p := range jobs {
				if err := j.IndexSegment(p); err != nil {
					bad.Add(1)
					t.Logf("%s: %v", p, err)
					continue
				}
				if c := n.Add(1); c%250 == 0 {
					t.Logf("%d built, %.0f/min", c, float64(c)/time.Since(began).Minutes())
				}
			}
		}()
	}
	for i := len(fs) - 2; i >= 0; i-- {
		if _, err := os.Stat(j.indexPath(fs[i])); err == nil {
			continue
		}
		jobs <- fs[i]
	}
	close(jobs)
	wg.Wait()
	t.Logf("built %d (%d failed) in %s", n.Load(), bad.Load(), time.Since(began).Round(time.Second))
}
