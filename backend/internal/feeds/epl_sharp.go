package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"regexp"
	"strings"
	"time"
)

func parseEPLPinnacle(matchups, markets []any, at time.Time, sports ...string) domain.Batch {
	sport := soccerSport(sports)
	b := domain.Batch{Venue: "pinnacle", Sport: sport, At: at}
	fs := map[string]domain.Fixture{}
	raw := map[string]Object{}
	for _, x := range matchups {
		m := obj(x)
		id := str(m["id"])
		raw[id] = m
		if m["parentId"] != nil || m["type"] == "special" || m["units"] != "Regular" || boolean(m["isLive"]) {
			continue
		}
		teams := map[string]string{}
		for _, p := range arr(m["participants"]) {
			v := obj(p)
			teams[str(v["alignment"])] = str(v["name"])
		}
		f, ok := fixture(sport, id, teams["home"], teams["away"], stamp(m["startTime"]))
		if ok && eligible(f, at) {
			fs[id] = f
			b.Fixtures = append(b.Fixtures, f)
		}
	}
	for _, x := range markets {
		m := obj(x)
		own := raw[str(m["matchupId"])]
		if obj(own["special"])["category"] == "Player Props" {
			if f, ok := fs[str(own["parentId"])]; ok {
				b.Quotes = append(b.Quotes, parseEPLPinnaclePlayer(f, own, m, at)...)
			}
			continue
		}
		f, ok := fs[str(own["id"])]
		if !ok || m["status"] != "open" || own["units"] != "Regular" {
			continue
		}
		prefix := "epl_"
		switch int(num(m["period"])) {
		case 0:
		case 1:
			prefix += "h1_"
		default:
			continue
		}
		teams := map[string]string{}
		for _, p := range arr(own["participants"]) {
			v := obj(p)
			teams[str(v["alignment"])] = str(v["name"])
		}
		var limit *float64
		for _, lx := range arr(m["limits"]) {
			l := obj(lx)
			if l["type"] == "maxRiskStake" && num(l["amount"]) > 0 {
				limit = domain.Ptr(num(l["amount"]))
			}
		}
		sels := []auSelection{}
		var legs [3]domain.Leg
		var line float64
		team := ""
		lineSet := false
		for _, px := range arr(m["prices"]) {
			p := obj(px)
			d := lower(p["designation"])
			l := domain.Leg{Odds: american(num(p["price"])), Limit: limit}
			switch d {
			case "home", "away", "draw":
				label := teams[d]
				if d == "draw" {
					label = "Draw"
				}
				sels = append(sels, auSelection{Label: label, Leg: l})
				if d == "home" {
					legs[0] = l
					team = teams[d]
					if p["points"] != nil {
						line = num(p["points"])
						lineSet = true
					}
				} else if d == "away" {
					legs[1] = l
				}
			case "over":
				legs[0] = l
				line = num(p["points"])
				lineSet = p["points"] != nil
			case "under":
				legs[1] = l
			}
		}
		switch m["type"] {
		case "moneyline":
			b.Quotes = append(b.Quotes, eplResult(f, prefix+"result", sels, at)...)
		case "total":
			if lineSet {
				b.Quotes = append(b.Quotes, total(f, prefix+"total_goals", "", line, legs[0], legs[1], at))
			}
		case "spread":
			if lineSet {
				q, ok := spread(f, prefix+"line", team, line, legs[0], legs[1], at)
				if ok {
					b.Quotes = append(b.Quotes, q)
				}
			}
		case "team_total":
			team = teams[str(m["side"])]
			code := identity.Resolve(f.Sport, team)
			if lineSet && (code == f.TeamA || code == f.TeamB) {
				b.Quotes = append(b.Quotes, total(f, prefix+"team_total_goals", code, line, legs[0], legs[1], at))
			}
		}
	}
	return b
}

// Pinnacle soccer specials are moneyline Yes/No participants, not totals.
// Their markets omit status; the special's period carries the open flag.
func parseEPLPinnaclePlayer(f domain.Fixture, own, m Object, at time.Time) []domain.Quote {
	if boolean(own["isLive"]) || own["units"] != "Regular" || m["type"] != "moneyline" || num(m["period"]) != 0 {
		return nil
	}
	open := false
	for _, x := range arr(own["periods"]) {
		p := obj(x)
		if num(p["period"]) == 0 && p["status"] == "open" {
			open = true
		}
	}
	if !open || m["status"] != nil && m["status"] != "open" {
		return nil
	}
	who, ok := strings.CutSuffix(str(obj(own["special"])["description"]), " To Score")
	if !ok {
		return nil
	}
	who = eplPlayerName(who)
	if who == "" {
		return nil
	}
	ids := map[string]int{}
	for _, x := range arr(own["participants"]) {
		p := obj(x)
		switch p["name"] {
		case "Yes":
			ids[str(p["id"])] = 0
		case "No":
			ids[str(p["id"])] = 1
		}
	}
	q := total(f, "epl_player_goals", who, .5, domain.Leg{}, domain.Leg{}, at)
	var limit *float64
	for _, x := range arr(m["limits"]) {
		l := obj(x)
		if l["type"] == "maxRiskStake" && num(l["amount"]) > 0 {
			limit = domain.Ptr(num(l["amount"]))
		}
	}
	for _, x := range arr(m["prices"]) {
		p := obj(x)
		i, ok := ids[str(p["participantId"])]
		if !ok {
			continue
		}
		q.Legs[i] = domain.Leg{Label: q.Legs[i].Label, Odds: american(num(p["price"])), Limit: limit}
	}
	if pairOK(q) {
		return []domain.Quote{q}
	}
	return nil
}

func (k *Kalshi) fetchEPL(ctx context.Context, sport string) (domain.Batch, error) {
	game, err := k.series(ctx, kalshiPrefixes[sport]+"GAME", 30*time.Second)
	if err != nil {
		return domain.Batch{}, err
	}
	b := parseEPLKalshi(game.markets, nil, nil, nil, game.at, sport)
	fs := map[string]domain.Fixture{}
	for _, f := range b.Fixtures {
		fs[f.TeamA+":"+f.TeamB] = f
	}
	if len(fs) == 0 {
		return b, nil
	}
	for _, suffix := range []string{"TOTAL", "SPREAD", "BTTS"} {
		d, e := k.series(ctx, kalshiPrefixes[sport]+suffix, 90*time.Second)
		if e != nil {
			acquisitionWarning(&b, e)
			continue
		}
		b.Quotes = append(b.Quotes, parseEPLKalshiExtra(fs, suffix, d.markets, d.at)...)
	}
	playerSeries := []string{}
	if sport == "epl" {
		playerSeries = []string{"GOAL", "ANYGOAL", "AST", "SOA"}
	}
	for _, series := range playerSeries {
		d, e := k.series(ctx, kalshiPrefixes[sport]+series, 5*time.Minute)
		if e != nil {
			acquisitionWarning(&b, e)
			continue
		}
		b.Quotes = append(b.Quotes, parseEPLKalshiPlayers(fs, series, d.markets, d.at)...)
	}
	b.At = time.Now().UTC()
	return b, nil
}
func parseEPLKalshi(events, totals, spreads, btts []any, at time.Time, sports ...string) domain.Batch {
	sport := soccerSport(sports)
	b := domain.Batch{Venue: "kalshi", Sport: sport, At: at}
	fs := map[string]domain.Fixture{}
	for _, x := range events {
		e := obj(x)
		ms := arr(e["markets"])
		if len(ms) != 3 || !boolean(e["mutually_exclusive"]) {
			continue
		}
		a, bb, ok := titleTeams(str(e["title"]))
		if !ok {
			continue
		}
		start := stamp(obj(ms[0])["occurrence_datetime"]).Add(-3 * time.Hour)
		f, ok := fixture(sport, str(e["event_ticker"]), a, bb, start)
		if !ok || !eligible(f, at) {
			continue
		}
		sels := []auSelection{}
		for _, mx := range ms {
			m := obj(mx)
			if m["status"] != "active" {
				continue
			}
			sels = append(sels, auSelection{Label: str(m["yes_sub_title"]), Leg: kalshiLeg(m, "yes")})
		}
		qs := eplResult(f, "epl_result", sels, at)
		if len(qs) == 0 {
			continue
		}
		b.Fixtures = append(b.Fixtures, f)
		b.Quotes = append(b.Quotes, qs...)
		fs[f.TeamA+":"+f.TeamB] = f
	}
	for kind, es := range map[string][]any{"TOTAL": totals, "SPREAD": spreads, "BTTS": btts} {
		b.Quotes = append(b.Quotes, parseEPLKalshiExtra(fs, kind, es, at)...)
	}
	return b
}

var eplKalshiSpread = regexp.MustCompile(`^(.+?) wins by more than ([0-9.]+) goals`)

func parseEPLKalshiExtra(fs map[string]domain.Fixture, kind string, events []any, at time.Time) []domain.Quote {
	sport := fixtureSport(fs)
	out := []domain.Quote{}
	for _, x := range events {
		e := obj(x)
		a, b, ok := titleTeams(str(e["title"]))
		if !ok {
			continue
		}
		f, ok := fixture(sport, "", a, b, at)
		if !ok {
			continue
		}
		f, ok = fs[f.TeamA+":"+f.TeamB]
		if !ok {
			continue
		}
		for _, mx := range arr(e["markets"]) {
			m := obj(mx)
			if m["status"] != "active" {
				continue
			}
			// All extras must belong to this day's match, not another round's pair.
			occurrence := stamp(m["occurrence_datetime"])
			if occurrence.IsZero() || occurrence.Sub(f.Start).Abs() > 6*time.Hour {
				continue
			}
			l0, l1 := kalshiLeg(m, "yes"), kalshiLeg(m, "no")
			switch kind {
			case "TOTAL":
				if m["floor_strike"] != nil {
					out = append(out, total(f, "epl_total_goals", "", num(m["floor_strike"]), l0, l1, at))
				}
			case "SPREAD":
				hit := eplKalshiSpread.FindStringSubmatch(str(m["yes_sub_title"]))
				if len(hit) == 3 {
					q, ok := spread(f, "epl_line", hit[1], -num(hit[2]), l0, l1, at)
					if ok {
						out = append(out, q)
					}
				}
			case "BTTS":
				l0.Label = "Yes"
				l1.Label = "No"
				out = append(out, domain.Quote{Fixture: f.ID, Market: soccerKey(f.Sport, "epl_btts"), Legs: [3]domain.Leg{l0, l1}, Observed: at, EVEligible: true})
			}
		}
	}
	return out
}

func eplTeams(title string) (string, string, bool) {
	for _, sep := range []string{" vs. ", " vs ", " v ", " @ "} {
		if p := strings.SplitN(title, sep, 2); len(p) == 2 {
			return strings.TrimSpace(p[0]), strings.TrimSpace(p[1]), true
		}
	}
	return "", "", false
}

// Soccer player contracts use non-participation FMV settlement. Keep this
// family separate from starter-only void and non-starter FMV products.
func parseEPLKalshiPlayers(fs map[string]domain.Fixture, kind string, events []any, at time.Time) []domain.Quote {
	sport := fixtureSport(fs)
	stat := map[string]string{"GOAL": "goals", "ANYGOAL": "goals", "AST": "assists", "SOA": "goals_assists"}[kind]
	if stat == "" {
		return nil
	}
	out := []domain.Quote{}
	for _, x := range events {
		e := obj(x)
		title, _, _ := strings.Cut(str(e["title"]), ":")
		a, b, ok := titleTeams(title)
		if !ok {
			continue
		}
		probe, ok := fixture(sport, "", a, b, at)
		if !ok {
			continue
		}
		f, ok := fs[probe.TeamA+":"+probe.TeamB]
		if !ok {
			continue
		}
		for _, x := range arr(e["markets"]) {
			m := obj(x)
			if m["status"] != "active" {
				continue
			}
			occurrence := stamp(m["occurrence_datetime"])
			if occurrence.IsZero() || occurrence.Sub(f.Start).Abs() > 6*time.Hour {
				continue
			}
			who := str(m["yes_sub_title"])
			line := .5
			if kind == "GOAL" || kind == "AST" {
				name, n, ok := strings.Cut(who, ": ")
				if !ok || !strings.HasSuffix(n, "+") || m["strike_type"] != "greater" || m["floor_strike"] == nil {
					continue
				}
				count := num(strings.TrimSuffix(n, "+"))
				line = num(m["floor_strike"])
				if count < 1 || count-.5 != line {
					continue
				}
				who = name
			}
			who = eplPlayerName(who)
			if who == "" {
				continue
			}
			q := total(f, "epl_player_"+stat+"_nonparticipant_fmv", who, line, kalshiLeg(m, "yes"), kalshiLeg(m, "no"), at)
			q.EVEligible = false
			if pairOK(q) {
				out = append(out, q)
			}
		}
	}
	return uniqueQuotes(out)
}
