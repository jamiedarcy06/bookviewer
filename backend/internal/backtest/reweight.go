package backtest

import (
	"bookviewer/internal/archive"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"sort"
)

// Source re-weighting (2026-11-22, user: "i would like to be flexible with my
// pricing methods"). Rules.SourceWeights re-prices every stretch's fair from
// the votes the archive recorded with it (archive.Vote): each source's mid,
// bid/ask and its weight before the pricing settings, re-combined with
// fair.Combine -- the live blend's own last step -- under the rule's
// multipliers. A venue the rule doesn't name keeps the multiplier the live
// settings applied at that moment (Vote.X, absent = 1), so {"pinnacle": 0.5}
// means "as recorded, Pinnacle at half weight".
//
// What it can and cannot see:
//   - Exact for every stretch the archive kept: the recorded model priced it
//     at EV >= the archive floor (0%). A stretch the recorded model priced
//     below 0% is not in the archive, so a source change that would lift one
//     to >= MinEV can't find it (the result counts how many points it
//     re-priced, never how many it missed).
//   - Only sources that could vote then: one stale, too wide, or the bet's
//     own book was never recorded as a vote and stays out.
//   - Fair-liquidity rules read the recorded Liq of the sources still
//     weighted; a source that only votes under the rule has none (unknown).
//   - The closing fair re-combines the closing Blend's sources the same way
//     (method "blend"/"stale blend"); a consensus close is kept as it was.
//   - Archives built before 2026-11-22 carry no votes: the rule is refused
//     until the archive is rebuilt (python scripts/go_operations.py
//     rebuild-archive).

// ReweightInfo reports what a re-weighted run could price.
type ReweightInfo struct {
	Weights   map[string]float64 `json:"weights"`
	Repriced  int                `json:"repriced"`   // points re-combined
	Dropped   int                `json:"dropped"`    // ... whose fair was no longer usable
	NoVotes   int                `json:"no_votes"`   // points recorded without votes (skipped)
	CloseNew  int                `json:"close_new"`  // closing fairs re-combined
	CloseKept int                `json:"close_kept"` // kept as recorded (consensus / not confident)
	Note      string             `json:"note"`
}

func validWeights(w map[string]float64) error {
	for v, x := range w {
		if !(x >= 0) || math.IsInf(x, 0) {
			return fmt.Errorf("source weight for %s must be a non-negative number", v)
		}
	}
	return nil
}

type reweighter struct {
	weights map[string]float64
	cfg     fair.Config
	// memo per interned Quality: the re-combined fair (all outcomes).
	memo map[*Quality]reblend
	info *ReweightInfo
}

type reblend struct {
	f  domain.Fair
	ok bool
}

func newReweighter(w map[string]float64) *reweighter {
	return &reweighter{weights: w, cfg: ClosingConfig, memo: map[*Quality]reblend{},
		info: &ReweightInfo{Weights: w, Note: "Re-weighted from recorded source votes: exact for stretches the recorded model priced at EV >= 0; stretches it priced below 0 are not in the archive."}}
}

func (rw *reweighter) mult(venue string, recorded *float64) float64 {
	if x, ok := rw.weights[venue]; ok {
		return x
	}
	if recorded != nil {
		return *recorded
	}
	return 1
}

// combine re-weights votes into a fair over n outcomes.
func (rw *reweighter) combine(votes []archive.Vote, n int) domain.Fair {
	sources := make([]domain.Source, 0, len(votes))
	for _, v := range votes {
		s := domain.Source{Venue: v.V}
		m := rw.mult(v.V, v.X)
		for i := 0; i < n && i < len(v.W) && i < len(v.M); i++ {
			s.Mid[i], s.Weight[i] = v.M[i], v.W[i]*m
			if i < len(v.B) && i < len(v.A) {
				s.Bid[i], s.Ask[i] = v.B[i], v.A[i]
			}
		}
		sources = append(sources, s)
	}
	return fair.Combine(sources, n, rw.cfg)
}

// point re-prices one stretch; ok=false when it has no votes or its fair is
// no longer usable (not confident, or further than MaxDisagreement from the
// price, as fair.Evaluate drops it).
func (rw *reweighter) point(b *Bet, p *Point) (Point, bool) {
	if p.Q == nil || len(p.Q.Votes) == 0 {
		rw.info.NoVotes++
		return Point{}, false
	}
	n := domain.OutcomeCount(b.Market)
	rb, seen := rw.memo[p.Q]
	if !seen {
		f := rw.combine(p.Q.Votes, n)
		rb = reblend{f: f, ok: f.Confident && f.Reason == ""}
		rw.memo[p.Q] = rb
	}
	rw.info.Repriced++
	prob := rb.f.Prob[b.Side]
	if !rb.ok || !(prob > 0) || math.Abs(1/p.Odds-prob) > rw.cfg.MaxDisagreement {
		rw.info.Dropped++
		return Point{}, false
	}
	out := *p
	out.Fair, out.EV = prob, p.Net*prob-1
	out.Q = requality(p.Q, rb.f, b.Side)
	return out, true
}

// requality is the Quality the confidence rules read, for the re-weighted
// fair: its weighted sources, their widest spread and largest disagreement,
// and the recorded fair liquidity of the sources still weighted.
func requality(q *Quality, f domain.Fair, side int) *Quality {
	out := &Quality{Pin: q.Pin, hasPin: q.hasPin, Src: []string{}}
	for _, s := range f.Sources {
		if s.Weight[side] <= 0 {
			continue
		}
		out.Src = append(out.Src, s.Venue)
		if s.Ask[side] > 0 && s.Bid[side] > 0 {
			w := s.Ask[side] - s.Bid[side]
			if out.Spread == nil || w > *out.Spread {
				out.Spread = &w
			}
		}
		if d := math.Abs(s.Mid[side] - f.Prob[side]); d > out.Dis {
			out.Dis = d
		}
		if l, ok := q.Liq[s.Venue]; ok {
			if out.Liq == nil {
				out.Liq = map[string]float64{}
			}
			out.Liq[s.Venue] = l
			out.liqSum += l
		}
	}
	sort.Strings(out.Src)
	return out
}

// closing re-combines a bet's closing Blend under the weights. ok=false keeps
// the recorded closing (a consensus close, no sources, or not confident).
func (rw *reweighter) closing(b *Bet) (float64, bool) {
	c := b.Closing
	if c == nil || c.Provisional || (c.Method != "blend" && c.Method != "stale blend") || len(c.Sources) == 0 {
		rw.info.CloseKept++
		return 0, false
	}
	var sources []domain.Source
	if json.Unmarshal(c.Sources, &sources) != nil || len(sources) == 0 {
		rw.info.CloseKept++
		return 0, false
	}
	n := domain.OutcomeCount(b.Market)
	for i := range sources {
		s := &sources[i]
		base := s.Weight
		var recorded *float64
		if s.Base != nil {
			base = *s.Base
			for k := 0; k < n; k++ {
				if base[k] > 0 {
					x := s.Weight[k] / base[k]
					recorded = &x
					break
				}
			}
		}
		m := rw.mult(s.Venue, recorded)
		for k := 0; k < n; k++ {
			s.Weight[k] = base[k] * m
		}
	}
	f := fair.Combine(sources, n, rw.cfg)
	if !f.Confident || f.Reason != "" || !(f.Prob[b.Side] > 0) {
		rw.info.CloseKept++
		return 0, false
	}
	rw.info.CloseNew++
	return f.Prob[b.Side], true
}

var errNoVotes = errors.New("this archive was built before source votes were recorded (2026-11-22), so it can't re-weight sources; rebuild it with: python scripts/go_operations.py rebuild-archive")
