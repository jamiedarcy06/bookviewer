package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"strings"
	"time"
)

// Pinnacle tennis (sport 33, read live 2026-12-01): each match is a "Sets"
// matchup (moneyline period 0 = match, period 1 = first set; spread = set
// handicap; total = total sets) with a "Games" child (spread/total period 0 =
// match games, period 1 = first-set games; team_total = a player's games,
// keyed "s;0;tt;{line};{home|away}"). Participants are full names.
func parseTennisPinnacle(matchups, markets []any, at time.Time) domain.Batch {
	b := domain.Batch{Venue: "pinnacle", Sport: "tennis", At: at}
	fs := map[string]domain.Fixture{}
	raw := map[string]Object{}
	for _, x := range matchups {
		m := obj(x)
		id := str(m["id"])
		raw[id] = m
		if m["parentId"] != nil || str(m["type"]) != "matchup" || str(m["units"]) != "Sets" || boolean(m["isLive"]) {
			continue
		}
		league := strings.ToLower(str(obj(m["league"])["name"]))
		if strings.Contains(league, "doubles") || strings.Contains(league, "qualifiers") {
			continue
		}
		var a, bb string
		for _, x := range arr(m["participants"]) {
			s := obj(x)
			if s["alignment"] == "home" {
				a = str(s["name"])
			} else if s["alignment"] == "away" {
				bb = str(s["name"])
			}
		}
		if tennisDoubles(a) || tennisDoubles(bb) {
			continue
		}
		f, ok := fixture("tennis", id, a, bb, stamp(m["startTime"]))
		if ok && eligible(f, at) {
			fs[id] = f
			b.Fixtures = append(b.Fixtures, f)
		}
	}
	for _, x := range markets {
		m := obj(x)
		if m["status"] != "open" {
			continue
		}
		own := raw[str(m["matchupId"])]
		root := str(own["id"])
		if own["parentId"] != nil {
			root = str(own["parentId"])
		}
		f, ok := fs[root]
		if !ok {
			continue
		}
		units, typ, period := str(own["units"]), str(m["type"]), int(num(m["period"]))
		key := map[string]string{
			"Sets/moneyline/0": "match_winner", "Sets/moneyline/1": tennisSet1Winner,
			"Sets/spread/0": tennisSetLine, "Sets/total/0": tennisTotalSets,
			"Games/spread/0": tennisGameLine, "Games/spread/1": tennisSet1GameLine,
			"Games/total/0": tennisTotalGames, "Games/total/1": tennisSet1TotalGames,
			"Games/team_total/0": tennisPlayerGames,
		}[units+"/"+typ+"/"+str(period)]
		if key == "" {
			continue
		}
		names := map[string]string{}
		for _, px := range arr(own["participants"]) {
			pm := obj(px)
			names[str(pm["alignment"])] = str(pm["name"])
		}
		var limit *float64
		for _, lx := range arr(m["limits"]) {
			lm := obj(lx)
			if lm["type"] == "maxRiskStake" && num(lm["amount"]) > 0 {
				limit = domain.Ptr(num(lm["amount"]))
			}
		}
		legs := map[string]domain.Leg{}
		points := map[string]float64{}
		for _, px := range arr(m["prices"]) {
			pm := obj(px)
			des := lower(pm["designation"])
			legs[des] = domain.Leg{Odds: american(num(pm["price"])), Limit: limit}
			if pm["points"] != nil {
				points[des] = num(pm["points"])
			}
		}
		var q domain.Quote
		switch key {
		case "match_winner", tennisSet1Winner:
			var sides [2]domain.Leg
			for _, des := range []string{"home", "away"} {
				i := tennisSide(f, names[des])
				if i < 0 {
					continue
				}
				sides[i] = legs[des]
			}
			q = tennisTwoWay(f, key, sides[0], sides[1], at)
		case tennisSetLine, tennisGameLine, tennisSet1GameLine:
			line, ok := points["home"]
			if !ok {
				continue
			}
			q, ok = tennisLine(f, key, names["home"], line, legs["home"], legs["away"], at)
			if !ok {
				continue
			}
		case tennisPlayerGames:
			line, ok := points["over"]
			parts := strings.Split(str(m["key"]), ";")
			if !ok || len(parts) < 5 {
				continue
			}
			code := ""
			if i := tennisSide(f, names[parts[len(parts)-1]]); i == 0 {
				code = f.TeamA
			} else if i == 1 {
				code = f.TeamB
			}
			q, ok = tennisPlayerTotal(f, code, line, legs["over"], legs["under"], at)
			if !ok {
				continue
			}
		default:
			line, ok := points["over"]
			if !ok {
				continue
			}
			q = total(f, key, "", line, legs["over"], legs["under"], at)
		}
		if pairOK(q) {
			b.Quotes = append(b.Quotes, q)
		}
	}
	return b
}

// PinnacleTennisNames lists every singles participant on Pinnacle's tennis
// board (offline audits build their pool from it: identity.SetTennisAuditPool).
func PinnacleTennisNames(ctx context.Context, p *Pinnacle) ([]string, error) {
	h := p.HTTP
	h.Headers = map[string]string{"X-API-Key": p.APIKey, "Accept": "application/json"}
	var matchups []any
	if _, err := h.get(ctx, "https://guest.api.arcadia.pinnacle.com/0.1/sports/33/matchups", &matchups); err != nil {
		return nil, err
	}
	var names []string
	for _, x := range matchups {
		for _, s := range arr(obj(x)["participants"]) {
			names = append(names, str(obj(s)["name"]))
		}
	}
	return names, nil
}
