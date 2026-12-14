package backtest

import (
	"os"
	"runtime"
	"testing"
	"time"
)

func TestLiveProbe(t *testing.T) {
	m := os.Getenv("BT_MANIFEST")
	if m == "" {
		t.Skip()
	}
	ix := NewIndex(m)
	began := time.Now()
	if _, err := ix.Refresh(); err != nil {
		t.Fatal(err)
	}
	runtime.GC()
	var ms runtime.MemStats
	runtime.ReadMemStats(&ms)
	bets, _, meta := ix.snapshot()
	t.Logf("load %.1fs positions %d points %d heap %dMB liq=%v", time.Since(began).Seconds(), meta.Positions, meta.Points, ms.HeapAlloc>>20, meta.LiqRecorded)
	r := DefaultRules()
	r.Flat = 1
	b := time.Now()
	res, err := Run(bets, r)
	if err != nil {
		t.Fatal(err)
	}
	s := res.Summary
	t.Logf("run %v: entries %d settled %d W/L %d/%d P/L %.2f exp %.2f clv %.4f blocked %v games %d curve %d", time.Since(b), s.Entries, s.Settled, s.Won, s.Lost, s.Profit, s.Expected, *s.AvgCLV, res.Blocked, s.Games, len(res.Curve))
	for _, x := range res.Breakdowns["book"] {
		t.Logf("  %s %d %.2f", x.Key, x.Sum.Entries, x.Sum.Profit)
	}
	for _, g := range res.Curve[:3] {
		t.Logf("  %+v", g)
	}
}
