package pointinspect

import (
	"bookviewer/internal/domain"
	"fmt"
	"math"
	"sort"
	"time"
)

// Rung is one other line of a market's ladder (same fixture, key and subject)
// that the segment index says was quoted near an instant.
type Rung struct {
	Line   float64
	Market string // recorded market id (domain.Quote.Identity)
	Venues int    // distinct venues with a quote/withdraw record in the span
}

// LadderSpan is how far back Ladder looks for other lines' quote records. A
// line's records are written only when its price changes, so a quiet rung can
// be missed; the main line (many books, moving with the market) is not.
const LadderSpan = time.Hour

// RungID is a ladder rung's recorded market id: Quote.Identity's formula.
func RungID(fixture, key, subject string, line float64) string {
	return domain.ID(fixture, key, subject, fmt.Sprintf("%.4f", line))
}

// ladderRadius is how far either side of the line the rungs are probed, in
// the line's own units: 8, or half the line for big ones (NFL yards 250.5 ->
// 125), at most 150. Lines step by 0.5.
func ladderRadius(line float64) float64 {
	r := math.Max(8, math.Abs(line)/2)
	return math.Min(r, 150)
}

// Ladder lists the other lines of (fixture, key, subject) around `line` that
// the segment filters (index.go) show quoted by any of `venues` in the span
// before `at`, most venues first. Only indexed segments are read (filters
// only: nothing is decompressed), so it costs milliseconds; segments not yet
// indexed (the growing one, a backlog) are skipped and counted in unindexed.
func (j *Journal) Ladder(fixture, key, subject string, line float64, venues []string, at time.Time, span time.Duration) ([]Rung, int, error) {
	at = at.Add(Rounding)
	segs, err := j.segments(at)
	if err != nil {
		return nil, 0, err
	}
	r := ladderRadius(line)
	type cand struct {
		rung Rung
		tok  []byte
		seen map[string]bool
	}
	var cands []*cand
	for x := line - r; x <= line+r+1e-9; x += .5 {
		x = math.Round(x*2) / 2
		if math.Abs(x-line) < 1e-9 {
			continue
		}
		id := RungID(fixture, key, subject, x)
		cands = append(cands, &cand{rung: Rung{Line: x, Market: id}, tok: tok(id), seen: map[string]bool{}})
	}
	vtoks := make([][]byte, len(venues))
	for i, v := range venues {
		vtoks[i] = tok(v)
	}
	from := at.Add(-span)
	unindexed := 0
	for i := len(segs) - 1; i >= 0; i-- {
		first, err := j.firstTime(segs[i].path)
		if err != nil {
			return nil, unindexed, err
		}
		if b := j.index(segs[i].path); b == nil {
			unindexed++
		} else {
			for _, c := range cands {
				for k, v := range venues {
					if !c.seen[v] && b.has(quoteKey(c.tok, vtoks[k])) {
						c.seen[v] = true
					}
				}
			}
		}
		if !first.After(from) {
			break
		}
	}
	out := []Rung{}
	for _, c := range cands {
		if len(c.seen) > 0 {
			c.rung.Venues = len(c.seen)
			out = append(out, c.rung)
		}
	}
	sort.Slice(out, func(a, b int) bool {
		if out[a].Venues != out[b].Venues {
			return out[a].Venues > out[b].Venues
		}
		return math.Abs(out[a].Line-line) < math.Abs(out[b].Line-line)
	})
	return out, unindexed, nil
}
