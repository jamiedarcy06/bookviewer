package httpapi

import (
	"bookviewer/internal/domain"
	"math"
	"sort"
)

// mainLine finds the main line of m's ladder for the inspector (user's call,
// 2026-11-19): an alt rung like Giannis Over 29.5 is mostly one-sided ("30+"
// lists no Under) while the books' two-way line sits at 28.5, so the main
// line's order book is shown under the alt's for comparison.
//
// The main line is the sibling (same fixture, market key and subject, another
// line) quoted two-way by the most live books; a tie goes to the line whose
// two-way books' devigged median is nearest 50/50. m itself wins any tie, so
// a main line is only offered when another line is strictly more two-way.
// Returns ok=false for unlined markets and when m is already the main line.
func mainLine(ms []domain.Market, m domain.Market) (domain.Market, int, int, bool) {
	if m.Line == nil {
		return domain.Market{}, 0, 0, false
	}
	own, _ := twoWay(m)
	best, bestN, bestBal := domain.Market{}, own, 0.0
	found := false
	for _, x := range ms {
		if x.ID == m.ID || x.Line == nil || *x.Line == *m.Line || x.Fixture.ID != m.Fixture.ID || x.Key != m.Key || x.Subject != m.Subject {
			continue
		}
		n, bal := twoWay(x)
		if n > bestN || (found && n == bestN && bal < bestBal) {
			best, bestN, bestBal, found = x, n, bal, true
		}
	}
	return best, bestN, own, found
}

// twoWay counts the live quotes with both legs priced and returns how far the
// median devigged side-A probability sits from 0.5 (1 when none).
func twoWay(m domain.Market) (int, float64) {
	ps := []float64{}
	for _, q := range m.Quotes {
		a, b := q.Legs[0].Odds, q.Legs[1].Odds
		if q.Stale || !(a > 1) || !(b > 1) {
			continue
		}
		ia, ib := 1/a, 1/b
		ps = append(ps, ia/(ia+ib))
	}
	if len(ps) == 0 {
		return 0, 1
	}
	sort.Float64s(ps)
	med := ps[len(ps)/2]
	if len(ps)%2 == 0 {
		med = (ps[len(ps)/2-1] + med) / 2
	}
	return len(ps), math.Abs(med - .5)
}
