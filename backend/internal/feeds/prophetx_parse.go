package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"fmt"
	"math"
	"sort"
	"strconv"
	"time"
)

func prophetFixture(sport string, e Object, now time.Time) (domain.Fixture, string) {
	if str(e["sub_type"]) != "" {
		return domain.Fixture{}, "not a standard fixture"
	}
	switch lower(e["status"]) {
	case "scheduled", "not_started":
	default:
		return domain.Fixture{}, "not pre-match"
	}
	cs := arr(e["competitors"])
	if len(cs) != 2 || str(e["event_id"]) == "" {
		return domain.Fixture{}, "expected two competitors and event_id"
	}
	a, b := str(obj(cs[0])["name"]), str(obj(cs[1])["name"])
	f, ok := fixture(sport, str(e["event_id"]), a, b, stamp(e["scheduled"]))
	if !ok {
		return domain.Fixture{}, fmt.Sprintf("unresolved/ambiguous teams %q vs %q or invalid start", a, b)
	}
	if !eligible(f, now) {
		return domain.Fixture{}, "outside the pre-match horizon"
	}
	return f, ""
}

// Only documented full-game main contracts are aligned until live payloads
// establish player and period settlement semantics. Never infer a period from
// type=total/spread: those types are also used by team totals and player props.
func prophetMain(m Object) bool {
	kind := lower(m["type"])
	if kind != "moneyline" && kind != "spread" && kind != "total" {
		return false
	}
	if num(m["player_id"]) != 0 {
		return false
	}
	if sub := lower(m["sub_type"]); sub != "" && sub != kind {
		return false
	}
	for _, k := range []string{"category_name", "group_name"} {
		switch lower(m[k]) {
		case "", "game lines", "full game", "main markets":
		default:
			return false
		}
	}
	switch lower(m["name"]) {
	case "moneyline", "spread", "point spread", "total", "total points":
		return true
	}
	return false
}

func prophetNumber(v any) (float64, bool) {
	if v == nil || str(v) == "" {
		return 0, false
	}
	// num intentionally tolerates bad strings elsewhere; matching a malformed
	// spread to a genuine zero rung here would create a false complement.
	n, err := strconv.ParseFloat(str(v), 64)
	return n, err == nil && domain.Finite(n)
}

func parseProphetMarket(f domain.Fixture, event, m Object, at time.Time) ([]domain.Quote, string) {
	if !prophetMain(m) {
		return nil, "unverified contract excluded: " + str(m["name"]) + "/" + str(m["sub_type"])
	}
	if s := lower(m["status"]); s != "" && s != "open" && s != "active" {
		return nil, ""
	}
	if children := arr(m["market_strikes"]); len(children) > 0 {
		var out []domain.Quote
		if len(arr(m["selections"])) > 0 {
			main := Object{}
			for k, v := range m {
				if k != "market_strikes" {
					main[k] = v
				}
			}
			qs, reason := parseProphetMarket(f, event, main, at)
			if reason != "" {
				return nil, reason
			}
			out = append(out, qs...)
		}
		for _, x := range children {
			child := Object{}
			for k, v := range m {
				if k != "market_strikes" && k != "selections" {
					child[k] = v
				}
			}
			for k, v := range obj(x) {
				child[k] = v
			}
			qs, reason := parseProphetMarket(f, event, child, at)
			if reason != "" {
				return nil, reason
			}
			out = append(out, qs...)
		}
		return out, ""
	}
	competitors := map[string]string{}
	for _, x := range arr(event["competitors"]) {
		c := obj(x)
		id := str(c["id"])
		if id == "" || competitors[id] != "" {
			return nil, "invalid competitor IDs"
		}
		competitors[id] = identity.Resolve(f.Sport, str(c["name"]))
	}
	type side struct {
		ref    string
		levels []domain.Level
		seen   bool
	}
	type rung struct {
		sides [2]side
		line  float64
	}
	rungs := map[string]*rung{}
	kind := lower(m["type"])
	for _, group := range arr(m["selections"]) {
		selections, ok := group.([]any)
		if !ok {
			return nil, "expected v4 nested selections"
		}
		for _, x := range selections {
			s := obj(x)
			idx := -1
			line := 0.0
			if kind == "total" {
				switch lower(s["name"]) {
				case "over":
					idx = 0
				case "under":
					idx = 1
				}
			} else {
				team := ""
				if id := str(s["competitor_id"]); id != "" && id != "0" {
					team = competitors[id]
					if named := identity.Resolve(f.Sport, str(s["name"])); named != "" && named != team {
						return nil, "selection name disagrees with competitor_id"
					}
				} else {
					team = identity.Resolve(f.Sport, str(s["name"]))
				}
				if team == f.TeamA {
					idx = 0
				} else if team == f.TeamB {
					idx = 1
				}
			}
			if idx < 0 {
				return nil, "unresolved or non-complementary selection " + str(s["name"])
			}
			if kind != "moneyline" {
				var ok bool
				line, ok = prophetNumber(s["strike"])
				if !ok {
					return nil, "selection missing numeric strike"
				}
				if kind == "spread" && idx == 1 {
					line = -line
				}
				if kind == "total" && line < 0 {
					return nil, "negative total"
				}
			}
			key := fmt.Sprintf("%.6f", line)
			if line == 0 {
				key = "0"
			}
			r := rungs[key]
			if r == nil {
				r = &rung{line: line}
				rungs[key] = r
			}
			ref := str(s["strike_id"])
			if ref == "" {
				return nil, "selection missing strike_id"
			}
			leg := &r.sides[idx]
			if leg.seen && leg.ref != ref {
				return nil, "multiple instruments on the same side/strike"
			}
			leg.seen, leg.ref = true, ref
			p, pok := prophetNumber(s["price"])
			qty, qok := prophetNumber(s["quantity"])
			if !pok || !qok || math.Abs(p) < 100 || qty <= 0 {
				continue
			}
			leg.levels = append(leg.levels, domain.Level{Odds: american(p), Stake: qty})
		}
	}
	var out []domain.Quote
	keys := []string{}
	for key := range rungs {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		r := rungs[key]
		// Both structural outcomes must be present even when one is unpriced.
		if !r.sides[0].seen || !r.sides[1].seen {
			continue
		}
		if r.sides[0].ref == r.sides[1].ref {
			return nil, "same instrument on both sides"
		}
		var legs [3]domain.Leg
		for i, s := range r.sides {
			sort.Slice(s.levels, func(a, b int) bool { return s.levels[a].Odds > s.levels[b].Odds })
			levels := []domain.Level{}
			for _, l := range s.levels {
				if len(levels) > 0 && sameLine(levels[len(levels)-1].Odds, l.Odds) {
					levels[len(levels)-1].Stake += l.Stake
				} else {
					levels = append(levels, l)
				}
			}
			if len(levels) > 3 {
				levels = levels[:3]
			}
			legs[i] = domain.Leg{Ref: s.ref, Levels: levels}
			if len(levels) > 0 {
				legs[i].Odds = levels[0].Odds
				legs[i].Ask = 1 / levels[0].Odds
			}
		}
		for i := range legs[:2] {
			if legs[1-i].Ask > 0 {
				legs[i].Bid = 1 - legs[1-i].Ask
			}
		}
		var q domain.Quote
		switch kind {
		case "moneyline":
			legs[0].Label, legs[1].Label = f.NameA, f.NameB
			q = domain.Quote{Fixture: f.ID, Market: "match_winner", Legs: legs, EVEligible: true, Observed: at}
		case "spread":
			q, _ = spread(f, f.Sport+"_line", f.TeamA, r.line, legs[0], legs[1], at)
		case "total":
			q = total(f, f.Sport+"_total_points", "", r.line, legs[0], legs[1], at)
		}
		if pairOK(q) {
			out = append(out, q)
		}
	}
	return out, ""
}
