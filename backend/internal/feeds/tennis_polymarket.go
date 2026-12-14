package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"fmt"
	"net/url"
	"strings"
	"time"
)

// Polymarket tennis: gamma series 10365 (ATP Tour) and 10366 (WTA Tour),
// /sports "atp"/"wta" (both also carry Challengers; the fixture gate drops
// them). Market types read off settled events 2026-12-01: moneyline
// (outcomes = the two players), tennis_first_set_winner, tennis_set_totals
// ("Total Sets O/U 2.5", outcomes "Over 2.5"/"Under 2.5"),
// tennis_match_totals ("Match O/U 21.5", Over/Under), tennis_set_handicap and
// tennis_game_handicap (outcome 0 at `line`: "Set Handicap: Gulin (-1.5) vs
// Ursu (+1.5)", line -1.5). tennis_set_winner (sets 2+) is left out.
var polyTennisSeries = []string{"10365", "10366"}

func (p *Polymarket) fetchTennis(ctx context.Context) (domain.Batch, error) {
	var events []any
	var at time.Time
	for _, id := range polyTennisSeries {
		// An event's endDate is its TOURNAMENT's end (days out), so only the
		// lower bound filters; the match time is the moneyline's gameStartTime.
		for page := 0; page < 30; page++ {
			var items []any
			params := url.Values{"series_id": {id}, "closed": {"false"}, "active": {"true"}, "limit": {"50"}, "offset": {fmt.Sprint(page * 50)}, "end_date_min": {time.Now().UTC().Add(-12 * time.Hour).Format(time.RFC3339)}}
			read, err := p.get(ctx, "https://gamma-api.polymarket.com/events?"+params.Encode(), &items)
			if err != nil {
				return domain.Batch{}, err
			}
			at = read
			for _, x := range items {
				obj(x)["_observed"] = read
			}
			events = append(events, items...)
			if len(items) < 50 {
				break
			}
		}
	}
	b := domain.Batch{Venue: p.Name(), Sport: "tennis", At: at}
	seen := map[string]bool{}
	for _, x := range events {
		e := obj(x)
		var ml Object
		for _, mx := range arr(e["markets"]) {
			if m := obj(mx); m["sportsMarketType"] == "moneyline" {
				ml = m
				break
			}
		}
		if ml == nil {
			continue
		}
		names := jsonArray(ml["outcomes"])
		if len(names) != 2 || tennisDoubles(str(names[0])) || tennisDoubles(str(names[1])) {
			continue
		}
		start := stamp(ml["gameStartTime"])
		if start.IsZero() {
			start = stamp(e["startTime"])
		}
		f, ok := fixture("tennis", str(e["id"]), str(names[0]), str(names[1]), start)
		if !ok || !eligibleScheduled(f, at) || seen[f.ID] {
			continue
		}
		seen[f.ID] = true
		b.Fixtures = append(b.Fixtures, f)
		read, _ := e["_observed"].(time.Time)
		b.Quotes = append(b.Quotes, parsePolymarketTennis(f, arr(e["markets"]), read)...)
	}
	b.At = time.Now().UTC()
	return b, nil
}

func parsePolymarketTennis(f domain.Fixture, markets []any, at time.Time) []domain.Quote {
	var out []domain.Quote
	for _, x := range markets {
		m := obj(x)
		if !boolean(m["active"]) || boolean(m["closed"]) || boolean(m["archived"]) {
			continue
		}
		names, tokens := jsonArray(m["outcomes"]), jsonArray(m["clobTokenIds"])
		if len(names) != 2 || len(tokens) != 2 {
			continue
		}
		bid, ask := num(m["bestBid"]), num(m["bestAsk"])
		if bid <= 0 || ask <= 0 || ask-bid >= .9 {
			continue
		}
		a, bb := exchangeLeg(str(names[0]), bid, ask, str(tokens[0])), exchangeLeg(str(names[1]), 1-ask, 1-bid, str(tokens[1]))
		line := num(m["line"])
		var q domain.Quote
		var ok bool
		switch typ := str(m["sportsMarketType"]); typ {
		case "moneyline", "tennis_first_set_winner":
			key := "match_winner"
			if typ != "moneyline" {
				key = tennisSet1Winner
			}
			ia, ib := tennisSide(f, str(names[0])), tennisSide(f, str(names[1]))
			if ia < 0 || ib < 0 || ia == ib {
				continue
			}
			var legs [2]domain.Leg
			legs[ia], legs[ib] = a, bb
			q = tennisTwoWay(f, key, legs[0], legs[1], at)
		case "tennis_set_handicap", "tennis_game_handicap":
			key := tennisSetLine
			if typ == "tennis_game_handicap" {
				key = tennisGameLine
			}
			if m["line"] == nil {
				continue
			}
			q, ok = spread(f, key, str(names[0]), line, a, bb, at)
			if !ok {
				continue
			}
		case "tennis_match_totals", "tennis_set_totals":
			key := tennisTotalGames
			if typ == "tennis_set_totals" {
				key = tennisTotalSets
			}
			if m["line"] == nil || !strings.HasPrefix(strings.ToLower(str(names[0])), "over") || !strings.HasPrefix(strings.ToLower(str(names[1])), "under") {
				continue
			}
			q = total(f, key, "", line, a, bb, at)
		default:
			continue
		}
		if pairOK(q) {
			out = append(out, q)
		}
	}
	return out
}
