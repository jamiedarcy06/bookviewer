package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"fmt"
	"net/url"
	"strings"
	"time"
)

func (p *Polymarket) fetchEPL(ctx context.Context, sport string) (domain.Batch, error) {
	var sports []any
	if _, err := p.get(ctx, "https://gamma-api.polymarket.com/sports", &sports); err != nil {
		return domain.Batch{}, err
	}
	series := ""
	for _, x := range sports {
		m := obj(x)
		if m["sport"] == polyLeagues[sport] {
			series = str(m["series"])
		}
	}
	if series == "" {
		return domain.Batch{}, fmt.Errorf("EPL season series not found")
	}
	es := []any{}
	var at time.Time
	for page := 0; page < 20; page++ {
		var xs []any
		var err error
		params := url.Values{"series_id": {series}, "closed": {"false"}, "active": {"true"}, "limit": {"100"}, "offset": {fmt.Sprint(page * 100)}, "end_date_min": {time.Now().UTC().Format(time.RFC3339)}, "end_date_max": {time.Now().UTC().Add(domain.Horizon("epl")).Format(time.RFC3339)}}
		at, err = p.get(ctx, "https://gamma-api.polymarket.com/events?"+params.Encode(), &xs)
		if err != nil {
			return domain.Batch{}, err
		}
		es = append(es, xs...)
		if len(xs) < 100 {
			return parseEPLPolyEvents(es, at, false, sport), nil
		}
	}
	return domain.Batch{}, fmt.Errorf("EPL event listing truncated")
}
func parseEPLPolyEvents(events []any, at time.Time, us bool, sports ...string) domain.Batch {
	sport := soccerSport(sports)
	venue := "polymarket"
	if us {
		venue = "polymarket_us"
	}
	b := domain.Batch{Venue: venue, Sport: sport, At: at}
	roots := map[string]domain.Fixture{}
	for _, x := range events {
		e := obj(x)
		if e["closed"] == true || e["archived"] == true || e["active"] == false || boolean(e["live"]) {
			continue
		}
		if !us && (e["parentEventId"] != nil || strings.Contains(str(e["title"]), " - ")) {
			continue
		}
		a, bb, ok := eplTeams(str(e["title"]))
		if !ok {
			continue
		}
		start := stamp(e["startTime"])
		if !us {
			for _, mx := range arr(e["markets"]) {
				if t := stamp(obj(mx)["gameStartTime"]); !t.IsZero() {
					start = t
					break
				}
			}
		}
		f, ok := fixture(sport, str(e["slug"]), a, bb, start)
		if !ok || !eligible(f, at) {
			continue
		}
		roots[str(e["id"])] = f
		b.Fixtures = append(b.Fixtures, f)
		b.Quotes = append(b.Quotes, parseEPLPoly(f, arr(e["markets"]), at, us)...)
	}
	if !us {
		for _, x := range events {
			e := obj(x)
			f, ok := roots[str(e["parentEventId"])]
			if !ok || e["closed"] == true || e["archived"] == true || e["active"] == false {
				continue
			}
			ms := []any{}
			for _, mx := range arr(e["markets"]) {
				m := obj(mx)
				start := stamp(m["gameStartTime"])
				if start.IsZero() || start.Sub(f.Start).Abs() > time.Minute {
					continue
				}
				ms = append(ms, m)
			}
			b.Quotes = append(b.Quotes, parseEPLPoly(f, ms, at, false)...)
		}
	}
	b.Quotes = uniqueQuotes(b.Quotes)
	return b
}
func parseEPLPoly(f domain.Fixture, markets []any, at time.Time, us bool) []domain.Quote {
	out := []domain.Quote{}
	results := map[string][]auSelection{}
	for _, x := range markets {
		m := obj(x)
		if m["active"] == false || m["closed"] == true || m["archived"] == true || m["acceptingOrders"] == false {
			continue
		}
		names := jsonArray(m["outcomes"])
		if len(names) != 2 {
			continue
		}
		bid, ask := num(m["bestBid"]), num(m["bestAsk"])
		ref0, ref1 := "", ""
		label := ""
		if us {
			bid = num(obj(m["bestBidQuote"])["value"])
			ask = num(obj(m["bestAskQuote"])["value"])
			a, _, ok := polySides(m)
			if !ok {
				continue
			}
			if a["tradable"] == false {
				continue
			}
			label = str(obj(a["team"])["name"])
			ref0 = str(m["slug"]) + "|long"
			ref1 = str(m["slug"]) + "|short"
		} else {
			tokens := jsonArray(m["clobTokenIds"])
			if len(tokens) != 2 {
				continue
			}
			ref0, ref1 = str(tokens[0]), str(tokens[1])
			label = str(m["groupItemTitle"])
		}
		l0 := exchangeLeg("", bid, ask, ref0)
		l1 := exchangeLeg("", 0, 0, ref1)
		if ask > 0 {
			l1.Bid = 1 - ask
		}
		if bid > 0 {
			l1.Ask = 1 - bid
			l1.Odds = 1 / (1 - bid)
		}
		kind := str(m["sportsMarketType"])
		key := ""
		prefix := "epl_"
		if us {
			if strings.Contains(kind, "first_half") {
				prefix += "h1_"
			} else if strings.Contains(kind, "second_half") {
				prefix += "h2_"
			}
			switch kind {
			case "soccer_team_full_time_winner", "soccer_team_first_half_winner", "soccer_team_second_half_winner":
				key = "result"
			case "soccer_team_full_game_total", "soccer_team_first_half_total", "soccer_team_second_half_total":
				key = "total_goals"
			case "soccer_team_full_game_spread", "soccer_team_first_half_spread", "soccer_team_second_half_spread":
				key = "line"
			case "soccer_game_btts", "soccer_game_first_half_btts", "soccer_game_second_half_btts":
				key = "btts"
			case "soccer_team_total_goals", "soccer_team_total_goals_first_half":
				key = "team_total_goals"
			case "soccer_game_total_corners":
				key = "total_corners"
			}
		} else {
			switch kind {
			case "moneyline":
				key = "result"
			case "soccer_halftime_result":
				key = "result"
				prefix = "epl_h1_"
			case "first_half_spreads":
				key = "line"
				prefix = "epl_h1_"
			case "first_half_totals":
				key = "total_goals"
				prefix = "epl_h1_"
			case "second_half_totals":
				key = "total_goals"
				prefix = "epl_h2_"
			case "both_teams_to_score_first_half":
				key = "btts"
				prefix = "epl_h1_"
			case "soccer_team_totals":
				key = "team_total_goals"
			case "soccer_first_half_team_totals":
				key = "team_total_goals"
				prefix = "epl_h1_"
			case "total_corners":
				key = "total_corners"
			case "totals":
				key = "total_goals"
			case "spreads":
				key = "line"
			case "both_teams_to_score":
				key = "btts"
			}
		}
		if us && kind == "soccer_player_goals" {
			meta := obj(m["metadata"])
			who := eplPlayerName(str(meta["playerName"]))
			n := num(m["line"])
			// This native product settles a non-starter at fair market value,
			// unlike conventional scorer voids. Pull it, but keep its settlement
			// family separate so it cannot distort a regulation/void fair.
			if who != "" && n >= 1 && n == float64(int(n)) && meta["lineLabel"] == str(m["line"])+"+" {
				q := total(f, "epl_player_goals_nonstarter_fmv", who, n-.5, l0, l1, at)
				q.EVEligible = false
				if pairOK(q) {
					out = append(out, q)
				}
			}
			continue
		}
		if !us {
			if q, ok := eplPolyPlayer(f, m, l0, l1, at); ok {
				out = append(out, q)
				continue
			}
		}
		if key == "result" {
			if strings.Contains(strings.ToLower(str(m["question"])), "draw") {
				label = "Draw"
			}
			if str(names[0]) != "Yes" || str(names[1]) != "No" {
				continue
			}
			results[prefix+key] = append(results[prefix+key], auSelection{Label: label, Leg: l0})
			continue
		}
		switch key {
		case "team_total_goals":
			team := label
			if !us {
				team, _, _ = strings.Cut(str(m["groupItemTitle"]), " O/U")
				team = strings.TrimSuffix(team, " 1st Half")
			}
			code := identity.Resolve(f.Sport, team)
			if m["line"] != nil && (code == f.TeamA || code == f.TeamB) {
				b0, b1 := str(names[0]), str(names[1])
				if (b0 == "Over" && b1 == "Under") || (us && b0 == "Yes" && b1 == "No") {
					out = append(out, total(f, prefix+key, code, num(m["line"]), l0, l1, at))
				}
			}
		case "total_goals", "total_corners":
			if m["line"] != nil && str(names[0]) == "Over" && str(names[1]) == "Under" {
				out = append(out, total(f, prefix+key, "", num(m["line"]), l0, l1, at))
			}
		case "line":
			if m["line"] != nil {
				team := str(names[0])
				line := num(m["line"])
				if us {
					team = label
					if v, ok := point(str(names[0])); ok {
						line = v
					} else {
						continue
					}
				}
				q, ok := spread(f, prefix+key, team, line, l0, l1, at)
				if ok {
					out = append(out, q)
				}
			}
		case "btts":
			if str(names[0]) == "Yes" && str(names[1]) == "No" {
				l0.Label = "Yes"
				l1.Label = "No"
				out = append(out, domain.Quote{Fixture: f.ID, Market: soccerKey(f.Sport, prefix+key), Observed: at, EVEligible: true, Legs: [3]domain.Leg{l0, l1}})
			}
		}
	}
	for key, sels := range results {
		out = append(out, eplResult(f, key, sels, at)...)
	}
	return uniqueQuotes(out)
}
