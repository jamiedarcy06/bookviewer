package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"strings"
	"time"
)

// Betfair tennis (event type 2; market codes per docs/betfair.txt, verified
// live on tour matches 2026-07-20): MATCH_ODDS, SET_WINNER (one code for
// every set -- only "Set 1 Winner" is mapped), HANDICAP (match games, the
// line on each runner's handicap), COMBINED_TOTAL (match games), and
// NUMBER_OF_SETS ("Two Sets"/"Three Sets" = total sets Under/Over 2.5; a
// best-of-5 book has three runners and is left out). In-match runner names
// are abbreviated inconsistently ("Vero Podrez"), resolved against the
// match's two players (resolveIn).
func (c *Betfair) fetchTennis(ctx context.Context) (domain.Batch, error) {
	b := domain.Batch{Venue: c.Name(), Sport: "tennis", At: time.Now().UTC(), Partial: true}
	filter := Object{"eventTypeIds": []string{"2"}, "marketTypeCodes": []string{"MATCH_ODDS"}, "marketStartTime": Object{"from": b.At.Add(-domain.StartGrace).Format(time.RFC3339), "to": b.At.Add(domain.Horizon("tennis")).Format(time.RFC3339)}}
	cats, at, err := c.catalogue(ctx, filter)
	if err != nil {
		return b, err
	}
	fs := map[string]domain.Fixture{}
	for _, x := range cats {
		m := obj(x)
		rs := arr(m["runners"])
		if len(rs) != 2 {
			continue
		}
		a, bb := str(obj(rs[0])["runnerName"]), str(obj(rs[1])["runnerName"])
		if tennisDoubles(a) || tennisDoubles(bb) {
			continue
		}
		eid := str(obj(m["event"])["id"])
		f, ok := fixture("tennis", eid, a, bb, stamp(m["marketStartTime"]))
		if ok && eligible(f, at) {
			fs[eid] = f
			b.Fixtures = append(b.Fixtures, f)
		}
	}
	var selected []any
	for id := range fs {
		markets, _, readErr := c.catalogue(ctx, Object{"eventIds": []string{id}, "marketTypeCodes": []string{"MATCH_ODDS", "SET_WINNER", "HANDICAP", "COMBINED_TOTAL", "NUMBER_OF_SETS"}})
		if readErr != nil {
			return b, readErr
		}
		selected = append(selected, markets...)
	}
	byID := map[string]Object{}
	var ids []string
	for _, x := range selected {
		m := obj(x)
		if _, ok := fs[str(obj(m["event"])["id"])]; ok {
			id := str(m["marketId"])
			ids = append(ids, id)
			byID[id] = m
		}
	}
	for i := 0; i < len(ids); i += 20 {
		nodes, read, err := c.books(ctx, ids[i:min(i+20, len(ids))])
		if err != nil {
			return b, err
		}
		for _, x := range nodes {
			node := obj(x)
			m := byID[str(node["marketId"])]
			if f, ok := fs[str(obj(m["event"])["id"])]; ok {
				b.Quotes = append(b.Quotes, parseBetfairTennis(f, m, node, read)...)
			}
		}
	}
	for id := range fs {
		b.CompleteFixtures = append(b.CompleteFixtures, id)
	}
	b.At = time.Now().UTC()
	return b, nil
}

func parseBetfairTennis(f domain.Fixture, m, node Object, at time.Time) []domain.Quote {
	state := obj(node["state"])
	if node["isMarketDataDelayed"] != false || state["status"] != "OPEN" || boolean(state["inplay"]) {
		return nil
	}
	typ := str(obj(m["description"])["marketType"])
	name := str(m["marketName"])
	key := map[string]string{"MATCH_ODDS": "match_winner", "HANDICAP": tennisGameLine, "COMBINED_TOTAL": tennisTotalGames, "NUMBER_OF_SETS": tennisTotalSets}[typ]
	if typ == "SET_WINNER" && strings.EqualFold(strings.TrimSpace(name), "Set 1 Winner") {
		key = tennisSet1Winner
	}
	if key == "" {
		return nil
	}
	names := map[string]string{}
	for _, x := range arr(m["runners"]) {
		r := obj(x)
		names[str(r["selectionId"])] = str(r["runnerName"])
	}
	if (key == "match_winner" || key == tennisSet1Winner || key == tennisTotalSets) && len(names) != 2 {
		return nil
	}
	var sels []auSelection
	legs := map[int]domain.Leg{}
	for _, x := range arr(node["runners"]) {
		r := obj(x)
		if obj(r["state"])["status"] != "ACTIVE" {
			continue
		}
		runner := names[str(r["selectionId"])]
		ref := str(m["marketId"]) + "|" + str(r["selectionId"]) + "|" + str(r["handicap"])
		l := located(betfairLeg(r, ref, false, at), name, runner)
		switch key {
		case "match_winner", tennisSet1Winner:
			if i := tennisSide(f, runner); i >= 0 {
				legs[i] = l
			}
		case tennisTotalSets:
			switch strings.ToLower(runner) {
			case "two sets", "2 sets":
				legs[1] = l
			case "three sets", "3 sets":
				legs[0] = l
			}
		default:
			if r["handicap"] == nil {
				continue
			}
			sels = append(sels, auSelection{runner, l, domain.Ptr(num(r["handicap"]))})
		}
	}
	switch key {
	case "match_winner", tennisSet1Winner:
		if len(legs) == 0 {
			return nil
		}
		q := tennisTwoWay(f, key, legs[0], legs[1], at)
		if pairOK(q) {
			return []domain.Quote{q}
		}
		return nil
	case tennisTotalSets:
		q := total(f, key, "", 2.5, legs[0], legs[1], at)
		if pairOK(q) {
			return []domain.Quote{q}
		}
		return nil
	}
	// Ladder rungs: keep a line only when BOTH sides have a real back. Thin
	// tennis HANDICAP books carry a stray 2.24 back on one player at every
	// -0.5..-11.5 rung with nothing but 1.01 opposite (Hodzic v De Stefano,
	// 2026-12-01) -- a one-sided rung like that is noise, never a price.
	var out []domain.Quote
	for _, q := range auQuotes(f, key, "", 0, sels, at) {
		if validLeg(q.Legs[0]) && validLeg(q.Legs[1]) {
			out = append(out, q)
		}
	}
	return out
}
