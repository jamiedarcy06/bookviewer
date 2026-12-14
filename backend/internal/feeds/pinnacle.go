package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"fmt"
	"strings"
	"time"
)

type Pinnacle struct {
	HTTP
	APIKey string
}

func (*Pinnacle) Name() string { return "pinnacle" }

var pinLeagues = map[string]int{"epl": 1980, "ucl": 2627, "laliga": 2196, "nba": 487, "nfl": 889, "ncaab": 493, "ncaaf": 880}
var pinBasketball = map[string]string{"Points": "player_points", "Rebounds": "player_rebounds", "Assists": "player_assists", "Threes Made": "player_threes", "Pts & Rebs & Asts": "player_pra"}
var pinFootball = map[string]string{"Passing Yards": "player_pass_yards", "Touchdown Passes": "player_pass_tds", "Rushing Yards": "player_rush_yards", "Receiving Yards": "player_rec_yards", "Receptions": "player_receptions",
	// Read live 2026-11-12, same "{Player} Total {units}" Over/Under shape; "Total
	// Touchdowns" Over 0.5 is the anytime scorer (Daniels +275 v the books' anytime).
	"Pass Attempts": "player_pass_attempts", "Pass Completions": "player_pass_completions", "Rush Attempts": "player_rush_attempts",
	"Interceptions": "player_interceptions", "Touchdowns": "player_touchdowns"}

func (p *Pinnacle) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	base := fmt.Sprintf("https://guest.api.arcadia.pinnacle.com/0.1/leagues/%d", pinLeagues[sport])
	if sport == "tennis" {
		// Every tennis league (one per tournament round) under sport 33;
		// the fixture gate keeps tour main draws only.
		base = "https://guest.api.arcadia.pinnacle.com/0.1/sports/33"
	}
	special := ""
	if sport != "ncaab" && sport != "tennis" {
		special = "&withSpecials=true"
	}
	h := p.HTTP
	h.Headers = map[string]string{"X-API-Key": p.APIKey, "Accept": "application/json"}
	var matchups, markets []any
	_, err := h.get(ctx, base+"/matchups?x=1"+special, &matchups)
	if err != nil {
		return domain.Batch{}, err
	}
	at, err := h.get(ctx, base+"/markets/straight?primaryOnly=false"+special, &markets)
	if err != nil {
		return domain.Batch{}, err
	}
	return parsePinnacle(sport, matchups, markets, at), nil
}
func parsePinnacle(sport string, matchups, markets []any, at time.Time) domain.Batch {
	if domain.IsSoccer(sport) {
		return parseEPLPinnacle(matchups, markets, at, sport)
	}
	if sport == "tennis" {
		return parseTennisPinnacle(matchups, markets, at)
	}
	b := domain.Batch{Venue: "pinnacle", Sport: sport, At: at}
	fs := map[string]domain.Fixture{}
	raw := map[string]Object{}
	for _, x := range matchups {
		m := obj(x)
		id := str(m["id"])
		raw[id] = m
		if str(m["type"]) == "special" || m["parentId"] != nil || str(m["units"]) != "Regular" || boolean(m["isLive"]) {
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
		f, ok := fixture(sport, id, a, bb, stamp(m["startTime"]))
		if ok && eligible(f, at) {
			fs[id] = f
			b.Fixtures = append(b.Fixtures, f)
		}
	}
	for _, x := range markets {
		m := obj(x)
		own := raw[str(m["matchupId"])]
		root := str(own["id"])
		if own["parentId"] != nil {
			root = str(own["parentId"])
		}
		f, ok := fs[root]
		if !ok {
			continue
		}
		special := obj(own["special"])
		isPlayer := special["category"] == "Player Props"
		if !isPlayer && m["status"] != "open" {
			continue
		}
		period := int(num(m["period"]))
		typ := str(m["type"])
		units := str(own["units"])
		key := ""
		subject := ""
		if isPlayer {
			if typ != "total" || period != 0 {
				continue
			}
			stats := pinFootball
			if sport == "nba" {
				stats = pinBasketball
			}
			suffix := stats[units]
			if suffix == "" {
				continue
			}
			description := str(special["description"])
			tail := " Total " + units
			if !strings.HasSuffix(description, tail) {
				continue
			}
			subject = identity.Player(strings.TrimSuffix(description, tail))
			key = sport + "_" + suffix
		} else {
			if units != "Regular" {
				continue
			}
			prefix := sport + "_"
			if period != 0 {
				if sport == "ncaab" && period == 1 {
					prefix += "h1_"
				} else if sport == "nba" {
					// /0.1/labels, basketball sport 4 (checked 2026-11-24):
					// 1 = first half, 3..6 = Q1..Q4. These used to be
					// dropped even when a league feed supplied them.
					p := map[int]string{1: "h1_", 3: "q1_", 4: "q2_", 5: "q3_", 6: "q4_"}[period]
					if p == "" {
						continue
					}
					prefix += p
				} else {
					continue
				}
			}
			switch typ {
			case "moneyline":
				if period == 0 {
					key = "match_winner"
				}
			case "spread":
				key = prefix + "line"
			case "total":
				key = prefix + "total_points"
			case "team_total":
				key = prefix + "team_total_points"
			}
		}
		if key == "" {
			continue
		}
		participants := map[string]string{}
		byID := map[string]string{}
		for _, px := range arr(own["participants"]) {
			pm := obj(px)
			participants[str(pm["alignment"])] = str(pm["name"])
			byID[str(pm["id"])] = str(pm["name"])
		}
		var limit *float64
		for _, lx := range arr(m["limits"]) {
			lm := obj(lx)
			if lm["type"] == "maxRiskStake" && num(lm["amount"]) > 0 {
				limit = domain.Ptr(num(lm["amount"]))
			}
		}
		var legs [3]domain.Leg
		var line float64
		var lineSet bool
		var ownTeam string
		for _, px := range arr(m["prices"]) {
			pm := obj(px)
			des := lower(pm["designation"])
			if isPlayer {
				des = strings.ToLower(byID[str(pm["participantId"])])
			}
			l := domain.Leg{Odds: american(num(pm["price"])), Limit: limit}
			switch des {
			case "home", "away":
				team := identity.Resolve(sport, participants[des])
				i := 0
				if team == f.TeamB {
					i = 1
				} else if team != f.TeamA {
					continue
				}
				l.Label = identity.Name(sport, team)
				legs[i] = l
				if i == 0 && pm["points"] != nil {
					line = num(pm["points"])
					lineSet = true
					ownTeam = team
				}
			case "over":
				legs[0] = l
				line = num(pm["points"])
				lineSet = pm["points"] != nil
			case "under":
				legs[1] = l
			}
		}
		var q domain.Quote
		switch {
		case key == "match_winner":
			q = domain.Quote{Fixture: f.ID, Market: key, Legs: legs, EVEligible: true, Observed: at}
		case strings.HasSuffix(key, "_line"):
			if !lineSet {
				continue
			}
			q, ok = spread(f, key, ownTeam, line, legs[0], legs[1], at)
			if !ok {
				continue
			}
		default:
			if !lineSet {
				continue
			}
			if typ == "team_total" {
				parts := strings.Split(str(m["key"]), ";")
				subject = identity.Resolve(sport, participants[parts[len(parts)-1]])
				if subject == "" {
					continue
				}
			}
			q = total(f, key, subject, line, legs[0], legs[1], at)
		}
		if pairOK(q) {
			b.Quotes = append(b.Quotes, q)
		}
	}
	return b
}
