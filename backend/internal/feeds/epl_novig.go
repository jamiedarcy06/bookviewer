package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"net/url"
	"strings"
	"time"
)

func soccerNovigLeague(sport string) string {
	if sport == "ucl" {
		return "Champions League"
	}
	if sport == "laliga" {
		return "La Liga"
	}
	return "EPL"
}
func (n *Novig) fetchEPL(ctx context.Context, sport string) (domain.Batch, error) {
	es, _, err := n.eventCatalog(ctx)
	if err != nil {
		return domain.Batch{}, err
	}
	ms, at, err := n.paged(ctx, "catalog/markets?league="+url.QueryEscape(soccerNovigLeague(sport))+"&eventStatus=OPEN_PREGAME&limit=5000")
	if err != nil {
		return domain.Batch{}, err
	}
	return parseEPLNovig(es, ms, at, sport), nil
}
func parseEPLNovig(events, markets []any, at time.Time, sports ...string) domain.Batch {
	sport := soccerSport(sports)
	b := domain.Batch{Venue: "novig", Sport: sport, At: at}
	fs := map[string]domain.Fixture{}
	results := map[string][]auSelection{}
	for _, x := range events {
		e := obj(x)
		if e["league"] != soccerNovigLeague(sport) || e["status"] != "OPEN_PREGAME" {
			continue
		}
		a, bb, ok := eplTeams(str(e["description"]))
		if !ok {
			continue
		}
		f, ok := fixture(sport, str(e["eventId"]), a, bb, time.UnixMilli(int64(num(e["startsTs"]))))
		if ok && eligible(f, at) {
			fs[f.ID] = f
			b.Fixtures = append(b.Fixtures, f)
		}
	}
	for _, x := range markets {
		m := obj(x)
		if m["status"] != "OPEN" {
			continue
		}
		f, ok := fs[str(m["eventId"])]
		if !ok {
			continue
		}
		os := arr(m["outcomes"])
		if len(os) != 2 {
			continue
		}
		a, bb := obj(os[0]), obj(os[1])
		pa, pb := num(obj(a["bid"])["price"]), num(obj(bb["bid"])["price"])
		l0, l1 := exchangeLeg("", pa, 0, str(m["marketId"])+"|0"), exchangeLeg("", pb, 0, str(m["marketId"])+"|1")
		if pb > 0 && pb < 1 {
			l0.Ask = 1 - pb
			l0.Odds = 1 / l0.Ask
			if size := num(obj(bb["bid"])["qty"]); size > 0 {
				l0.Levels = []domain.Level{{Odds: l0.Odds, Stake: size / 100 / l0.Odds}}
			}
		}
		if pa > 0 && pa < 1 {
			l1.Ask = 1 - pa
			l1.Odds = 1 / l1.Ask
			if size := num(obj(a["bid"])["qty"]); size > 0 {
				l1.Levels = []domain.Level{{Odds: l1.Odds, Stake: size / 100 / l1.Odds}}
			}
		}
		kind := str(m["marketType"])
		read := at
		if t, ok := m["_observed"].(time.Time); ok {
			read = t
		}
		switch kind {
		case "PLAYER_GOALS", "ASSISTS", "GOALS_ASSISTS", "SHOTS_ON_TARGET", "SAVES":
			stat := map[string]string{"PLAYER_GOALS": "goals", "ASSISTS": "assists", "GOALS_ASSISTS": "goals_assists", "SHOTS_ON_TARGET": "shots_on_target", "SAVES": "saves"}[kind]
			suffix := " " + str(m["strike"]) + " " + kind
			who, ok := strings.CutSuffix(str(m["description"]), suffix)
			if !ok {
				continue
			}
			who = eplPlayerName(who)
			if who == "" {
				continue
			}
			if str(a["name"]) != "Over "+str(m["strike"]) || str(bb["name"]) != "Under "+str(m["strike"]) {
				continue
			}
			q := total(f, "epl_player_"+stat, who, num(m["strike"]), l0, l1, read)
			if pairOK(q) {
				b.Quotes = append(b.Quotes, q)
			}
		case "MONEYLINE_3_WAY_WIN", "MONEYLINE_3_WAY_DRAW":
			if a["name"] != "Yes" || bb["name"] != "No" {
				continue
			}
			label := strings.TrimSuffix(str(m["description"]), " "+kind)
			if kind == "MONEYLINE_3_WAY_DRAW" {
				label = "Draw"
			}
			results[f.ID] = append(results[f.ID], auSelection{Label: label, Leg: l0})
		case "TEAM_TOTAL", "TEAM_TOTAL_CORNERS":
			suffix := " " + str(m["strike"]) + " " + kind
			team, ok := strings.CutSuffix(str(m["description"]), suffix)
			code := identity.Resolve(f.Sport, team)
			if !ok || (code != f.TeamA && code != f.TeamB) || str(a["name"]) != "Over "+str(m["strike"]) || str(bb["name"]) != "Under "+str(m["strike"]) {
				continue
			}
			key := "epl_team_total_goals"
			if kind == "TEAM_TOTAL_CORNERS" {
				key = "epl_team_total_corners"
			}
			b.Quotes = append(b.Quotes, total(f, key, code, num(m["strike"]), l0, l1, read))
		case "TOTAL", "TOTAL_1H", "TOTAL_CORNERS":
			if !strings.HasPrefix(lower(a["name"]), "over") || !strings.HasPrefix(lower(bb["name"]), "under") {
				continue
			}
			key := map[string]string{"TOTAL": "epl_total_goals", "TOTAL_1H": "epl_h1_total_goals", "TOTAL_CORNERS": "epl_total_corners"}[kind]
			b.Quotes = append(b.Quotes, total(f, key, "", num(m["strike"]), l0, l1, read))
		case "SPREAD":
			label := str(a["name"])
			line, ok := point(label)
			if !ok {
				continue
			}
			team := identity.Resolve(f.Sport, strings.TrimSpace(trailing.ReplaceAllString(label, "")))
			q, ok := spread(f, "epl_line", team, line, l0, l1, read)
			if ok {
				b.Quotes = append(b.Quotes, q)
			}
		case "BOTH_TEAMS_TO_SCORE":
			if a["name"] == "Yes" && bb["name"] == "No" {
				l0.Label = "Yes"
				l1.Label = "No"
				b.Quotes = append(b.Quotes, domain.Quote{Fixture: f.ID, Market: soccerKey(f.Sport, "epl_btts"), Observed: read, EVEligible: true, Legs: [3]domain.Leg{l0, l1}})
			}
		}
	}
	for id, sels := range results {
		b.Quotes = append(b.Quotes, eplResult(fs[id], "epl_result", sels, at)...)
	}
	return b
}
