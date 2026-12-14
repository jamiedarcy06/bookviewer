package backtest

import (
	"fmt"
	"os"
	"sort"
	"testing"
)

func TestLeanProbe(t *testing.T) {
	m := os.Getenv("BT_MANIFEST")
	if m == "" {
		t.Skip()
	}
	ix := NewIndex(m)
	if _, err := ix.Refresh(); err != nil {
		t.Fatal(err)
	}
	bets, _, _ := ix.snapshot()
	unres := map[string]int{}
	kinds := map[int]int{}
	for _, b := range bets {
		kinds[b.Lean]++
		if b.Lean == leanUnresolved && b.Settlement.Status != "" && b.Settlement.Status != "unsettled" {
			unres[b.Market+" | "+b.Subject+" | "+b.Outcome]++
		}
	}
	t.Logf("positions by lean kind (0 neutral,1 team,2 unresolved): %v; unresolved with a result: %d", kinds, len(unres))
	ks := make([]string, 0, len(unres))
	for k := range unres {
		ks = append(ks, k)
	}
	sort.Strings(ks)
	for i, k := range ks {
		if i < 40 {
			t.Logf("  unresolved: %s", k)
		}
	}
	f := func(x *float64) string {
		if x == nil {
			return "-"
		}
		return fmt.Sprintf("%.3f", *x)
	}
	for _, exp := range []string{"net", "none"} {
		for _, sg := range []string{"", "book", "game"} {
			r := DefaultRules()
			r.Exposure, r.SameGame = exp, sg
			res, err := Run(bets, r)
			if err != nil {
				t.Fatal(err)
			}
			s := res.Summary
			t.Logf("exposure=%-4s lean=%-4s bets %4d settled %4d P/L %8.0f ROI %s exp %8.0f modelZ %s clusZ %s CLV %s DD %6.0f blocked %v",
				exp, sg, s.Entries, s.Settled, s.Profit, f(s.ROI), s.Expected, f(s.ModelZ), f(s.ClusteredZ), f(s.AvgCLV), s.Drawdown, res.Blocked)
			for _, x := range res.Breakdowns["lean"] {
				t.Logf("      %-10s n=%4d P/L %8.0f ROI %s exp %7.0f CLV %s", x.Key, x.Sum.Entries, x.Sum.Profit, f(x.Sum.ROI), x.Sum.Expected, f(x.Sum.AvgCLV))
			}
		}
	}
}
