package feeds

import (
	"bookviewer/internal/ptoauth"
	"sort"
	"time"
)

// PickTheOdds topic rotation (2026-12-01, user: "can't we just rotate, you
// should prioritise games occurring soon").
//
// PTO prices ~135 categories per NBA game and ~330 per NFL game; the device
// holds 120 topics (3 sockets x 40, docs/picktheodds.txt). Before this, whole
// games were admitted soonest-first with only their 15/18 core categories, so
// the budget was full at ~9 games and nothing else was ever read.
//
//   - Pinned: the soonest games keep every mapped category subscribed, in
//     start order, until ptoPinShare of the budget is used. A game that
//     doesn't fit whole ends the pinning (never a later game ahead of it).
//   - Rotating: the rest of the budget goes to the (game, category) pairs
//     whose weighted wait is longest: wait since last subscribed x weight,
//     weight = start proximity (<=2h x4, <=6h x2, else x1) x 2 for the core
//     categories. A rotating topic holds its slot ptoDwell once subscribed, so
//     subscriptions turn over gently (~budget/dwell a minute), never per tick.
//   - Parked: a topic rotated out keeps its last book, stamped with the last
//     moment its socket was live (PickTheOdds.parked), so its prices age out
//     under fair.Config.MaxAge instead of vanishing -- Fetch declares each
//     game complete, which would otherwise withdraw them. ptoParkRetain bounds
//     how long a parked book is offered at all.
const (
	ptoBudget     = 120
	ptoPinShare   = .5
	ptoDwell      = 90 * time.Second
	ptoParkRetain = 4 * time.Minute
	ptoNeverSeen  = time.Hour // the wait credited to a topic never subscribed
)

type ptoRotation struct {
	lastOn map[string]time.Time // topic key -> last moment it was subscribed
	since  map[string]time.Time // topic key -> when its current subscription began
}

func newPTORotation() *ptoRotation {
	return &ptoRotation{lastOn: map[string]time.Time{}, since: map[string]time.Time{}}
}

func ptoProximity(start, now time.Time) float64 {
	switch d := start.Sub(now); {
	case d <= 2*time.Hour:
		return 4
	case d <= 6*time.Hour:
		return 2
	}
	return 1
}

// plan picks this moment's US topics. games carry every mapped category;
// the result carries only the chosen ones (games with none are left out).
// pinned/pool report the split for health.
func (r *ptoRotation) plan(games []ptoGame, now time.Time, budget int) (out []ptoGame, pinned, rotating, pool int) {
	ordered := []ptoGame{}
	for _, g := range games {
		if eligible(g.Fixture, now) && len(g.Categories) > 0 {
			ordered = append(ordered, g)
		}
	}
	sort.Slice(ordered, func(i, j int) bool {
		a, b := ordered[i], ordered[j]
		if a.Start != b.Start {
			return a.Start < b.Start
		}
		if a.Volume != b.Volume {
			return a.Volume > b.Volume
		}
		return a.ID < b.ID
	})
	chosen := map[string][]string{}
	pinCap := int(float64(budget) * ptoPinShare)
	used := 0
	i := 0
	for ; i < len(ordered); i++ {
		g := ordered[i]
		if used+len(g.Categories) > pinCap {
			break
		}
		chosen[g.ID] = append([]string(nil), g.Categories...)
		used += len(g.Categories)
	}
	pinned = used
	type cand struct {
		game, cat, key string
		score          float64
		holding        bool
	}
	cands := []cand{}
	for _, g := range ordered[i:] {
		w := ptoProximity(g.Fixture.Start, now)
		for _, cat := range g.Categories {
			key := ptoauth.Subscription{League: ptoLeague(g.Sport), Game: g.ID, Category: cat}.Key()
			c := cand{game: g.ID, cat: cat, key: key}
			if s, ok := r.since[key]; ok && now.Sub(s) < ptoDwell {
				c.holding = true
			}
			wait := ptoNeverSeen
			if t, ok := r.lastOn[key]; ok {
				wait = now.Sub(t)
			}
			c.score = wait.Seconds() * w
			if ptoCore(g.Sport, cat) {
				c.score *= 2
			}
			cands = append(cands, c)
		}
	}
	pool = len(cands)
	sort.SliceStable(cands, func(a, b int) bool {
		if cands[a].holding != cands[b].holding {
			return cands[a].holding
		}
		if cands[a].score != cands[b].score {
			return cands[a].score > cands[b].score
		}
		return cands[a].key < cands[b].key
	})
	on := map[string]bool{}
	for _, c := range cands {
		if used >= budget {
			break
		}
		chosen[c.game] = append(chosen[c.game], c.cat)
		on[c.key] = true
		used++
		rotating++
	}
	// Book-keeping: pinned topics count as continuously on; a rotating topic's
	// dwell starts when it is first chosen.
	for _, g := range ordered {
		for _, cat := range chosen[g.ID] {
			key := ptoauth.Subscription{League: ptoLeague(g.Sport), Game: g.ID, Category: cat}.Key()
			r.lastOn[key] = now
			if _, ok := r.since[key]; !ok {
				r.since[key] = now
			}
		}
	}
	for key := range r.since {
		if !on[key] {
			// Pinned topics are re-marked below; a dropped rotating one ends.
			delete(r.since, key)
		}
	}
	for _, g := range ordered[:i] {
		for _, cat := range g.Categories {
			r.since[ptoauth.Subscription{League: ptoLeague(g.Sport), Game: g.ID, Category: cat}.Key()] = now
		}
	}
	// Forget topics of games long gone so the maps stay bounded.
	for key, t := range r.lastOn {
		if now.Sub(t) > 48*time.Hour {
			delete(r.lastOn, key)
		}
	}
	for _, g := range ordered {
		if cats := chosen[g.ID]; len(cats) > 0 {
			g.Categories = cats
			out = append(out, g)
		}
	}
	return out, pinned, rotating, pool
}
