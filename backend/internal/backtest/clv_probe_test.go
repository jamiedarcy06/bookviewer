package backtest

// Research probe (2026-11-17): where do our +EV entries fail to beat the
// closing line, and is the closing fair itself honest about our bets? Nine
// dimensions fixed up front; every bucket reported with game-clustered 95% CIs
// and its value in each half of the sample (by kickoff). Needs BT_MANIFEST.

import (
	"fmt"
	"math"
	"sort"
	"strings"
	"testing"
)

type clvRow struct {
	game                   string
	start                  float64
	clv, priceMove         float64 // net*closeFair-1; entryOdds/bookCloseOdds-1 (NaN = none)
	ev                     float64
	settled                bool
	win, fair, closeFair   float64
	profit                 float64
	keys                   map[string]string
}

// clustered mean and 95% half-width of x over rows (NaN skipped).
func cmean(rows []*clvRow, x func(*clvRow) float64) (float64, float64, int) {
	sum, n := 0.0, 0
	per := map[string][2]float64{}
	for _, r := range rows {
		v := x(r)
		if math.IsNaN(v) {
			continue
		}
		sum += v
		n++
		p := per[r.game]
		per[r.game] = [2]float64{p[0] + v, p[1] + 1}
	}
	if n == 0 {
		return math.NaN(), math.NaN(), 0
	}
	m := sum / float64(n)
	ss := 0.0
	for _, p := range per {
		d := p[0] - m*p[1]
		ss += d * d
	}
	g := float64(len(per))
	if g > 1 {
		ss *= g / (g - 1)
	}
	return m, 1.96 * math.Sqrt(ss) / float64(n), n
}

func band(v float64, edges []float64, labels []string) string {
	for i, e := range edges {
		if v < e {
			return labels[i]
		}
	}
	return labels[len(labels)-1]
}

func TestCLVProbe(t *testing.T) {
	bets := probeBets(t)
	byID := map[string]*Bet{}
	for _, b := range bets {
		byID[b.ID] = b
	}
	r := DefaultRules()
	r.FromMinutes, r.Exposure = 240, "none"
	res, err := Run(bets, r)
	if err != nil {
		t.Fatal(err)
	}
	var rows []*clvRow
	for i := range res.Bets {
		s := &res.Bets[i]
		b := byID[s.ID]
		if s.CloseFair == nil || b.Closing == nil {
			continue
		}
		cr := &clvRow{game: s.Fixture, start: s.Start, clv: *s.CLV, ev: s.EV, fair: s.Fair, closeFair: *s.CloseFair, priceMove: math.NaN()}
		if b.Closing.Odds > 1 {
			cr.priceMove = s.Odds/b.Closing.Odds - 1
		}
		if s.Status == "won" || s.Status == "lost" {
			cr.settled = true
			if s.Status == "won" {
				cr.win = 1
			}
			cr.profit = *s.Profit / s.Stake
		}
		src := map[string]bool{}
		for _, x := range s.Sources {
			src[x] = true
		}
		pin := "no pinnacle"
		if src["pinnacle"] {
			pin = "pinnacle"
		}
		nsrc := fmt.Sprint(len(s.Sources))
		if len(s.Sources) >= 4 {
			nsrc = "4+"
		}
		closeAge := (s.Start - b.Closing.At) / 60
		cpin := "no pinnacle"
		if strings.Contains(string(b.Closing.Sources), "pinnacle") {
			cpin = "pinnacle"
		}
		move := "book: no close price"
		if !math.IsNaN(cr.priceMove) {
			move = band(cr.priceMove, []float64{-.005, .005, 1e9}, []string{"book lengthened (against us)", "book unchanged", "book shortened (our way)"})
		}
		cr.keys = map[string]string{
			"book":          s.Venue,
			"market":        s.Group,
			"sport":         s.Sport,
			"odds":          band(s.Odds, []float64{1.7, 2.2, 3, 5, 1e9}, []string{"<1.7", "1.7-2.2", "2.2-3", "3-5", "5+"}),
			"entry EV":      band(s.EV, []float64{.07, .10, .15, 1e9}, []string{"5-7%", "7-10%", "10-15%", "15%+"}),
			"min to start":  band((s.Start-s.Entry)/60, []float64{5, 15, 30, 60, 120, 1e9}, []string{"0-5", "5-15", "15-30", "30-60", "60-120", "120-240"}),
			"fair sources":  pin + " / " + nsrc,
			"close age min": band(closeAge, []float64{1, 5, 30, 1e9}, []string{"<1", "1-5", "5-30", "30+"}),
			"close has pin": cpin,
			"book move":     move,
		}
		rows = append(rows, cr)
	}
	// halves by kickoff
	starts := make([]float64, 0, len(rows))
	for _, x := range rows {
		starts = append(starts, x.start)
	}
	sort.Float64s(starts)
	mid := starts[len(starts)/2]
	show := func(label string, rs []*clvRow) {
		var h1, h2 []*clvRow
		games := map[string]bool{}
		for _, x := range rs {
			games[x.game] = true
			if x.start < mid {
				h1 = append(h1, x)
			} else {
				h2 = append(h2, x)
			}
		}
		clv := func(x *clvRow) float64 { return x.clv }
		m, ci, n := cmean(rs, clv)
		a, _, _ := cmean(h1, clv)
		b, _, _ := cmean(h2, clv)
		beat, _, _ := cmean(rs, func(x *clvRow) float64 {
			if x.clv > 0 {
				return 1
			}
			return 0
		})
		ev, _, _ := cmean(rs, func(x *clvRow) float64 { return x.ev })
		pm, pci, pn := cmean(rs, func(x *clvRow) float64 { return x.priceMove })
		gap, gci, gn := cmean(rs, func(x *clvRow) float64 {
			if !x.settled {
				return math.NaN()
			}
			return x.win - x.closeFair
		})
		roi, rci, _ := cmean(rs, func(x *clvRow) float64 {
			if !x.settled {
				return math.NaN()
			}
			return x.profit
		})
		t.Logf("  %-30s n=%5d g=%3d | EV %5.1f%% CLV %+5.1f%% ±%4.1f (halves %+5.1f/%+5.1f) beat %3.0f%% | book move %+5.1f%% ±%4.1f (n=%d) | win-closeFair %+5.1fpp ±%4.1f (n=%d) | ROI %+6.1f%% ±%5.1f",
			label, n, len(games), 100*ev, 100*m, 100*ci, 100*a, 100*b, 100*beat, 100*pm, 100*pci, pn, 100*gap, 100*gci, gn, 100*roi, 100*rci)
	}
	t.Logf("population: EV>=5%%, inside 4h, every book/outcome's first qualifying moment (exposure none), closing fair known")
	show("ALL", rows)
	dims := []string{"book", "market", "sport", "odds", "entry EV", "min to start", "fair sources", "close age min", "close has pin", "book move"}
	for _, d := range dims {
		t.Logf("%s:", d)
		groups := map[string][]*clvRow{}
		for _, x := range rows {
			groups[x.keys[d]] = append(groups[x.keys[d]], x)
		}
		ks := make([]string, 0, len(groups))
		for k := range groups {
			ks = append(ks, k)
		}
		sort.Strings(ks)
		for _, k := range ks {
			if len(groups[k]) >= 40 {
				show(k, groups[k])
			}
		}
	}
}
