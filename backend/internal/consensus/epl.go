package consensus

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"fmt"
	"math"
	"sort"
	"time"
)

// Three-way consensus requires all three prices from the same read/book.
// Never apply the measured US two-way hold to a missing soccer outcome.
func threeWay(m domain.Market, exclude string, now time.Time, c fair.Config) domain.Fair {
	out := domain.Fair{Method: "consensus"}
	var sum [3]float64
	weight := 0.0
	anchor := false
	seen := map[string]bool{}
	names := []string{}
	for v := range m.Quotes {
		names = append(names, v)
	}
	sort.Strings(names)
	for _, v := range names {
		q := m.Quotes[v]
		if v == exclude || c.Bettable[v] || fair.IsExchange(v) || fair.IsScreen(v) || !q.EVEligible || !fair.Fresh(q, now, c) {
			continue
		}
		var p [3]float64
		hold := -1.0
		ok := true
		for i := 0; i < 3; i++ {
			if q.Legs[i].Odds <= 1 {
				ok = false
				break
			}
			p[i] = 1 / q.Legs[i].Odds
			hold += p[i]
		}
		if !ok || hold < 0 || hold > consensusMaxHold {
			continue
		}
		key := fmt.Sprintf("%.5f/%.5f/%.5f", p[0], p[1], p[2])
		if seen[key] {
			continue
		}
		seen[key] = true
		p = fair.Power(p[:]...)
		tier := consensusTier[v]
		if tier == 0 {
			tier = 1
		}
		w := tier / math.Max(hold, .02)
		if mult, ok := c.SourceWeights[v]; ok {
			w *= mult
		}
		if w <= 0 {
			continue
		}
		s := domain.Source{Venue: v, Mid: p, Weight: [3]float64{w, w, w}, Note: "complete three-way book, jointly devigged"}
		out.Sources = append(out.Sources, s)
		out.Votes++
		weight += w
		anchor = anchor || fair.IsSharp(v)
		for i := range sum {
			sum[i] += p[i] * w
		}
	}
	if weight > 0 {
		for i := range sum {
			out.Prob[i] = sum[i] / weight
		}
	}
	out.Confident = out.Votes >= 3 || (out.Votes >= 2 && anchor)
	if !out.Confident {
		out.Reason = "insufficient independent complete three-way books"
	}
	return out
}
