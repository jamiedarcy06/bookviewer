package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"strconv"
)

func eplUnabatedContract(f domain.Fixture, r unabatedGroup, side int, line *float64, body unabatedSnapshot) (domain.Quote, int, bool) {
	q := domain.Quote{Fixture: f.ID, Observed: stamp(body.Snapshot), EVEligible: true}
	prefix := f.Sport + "_"
	if r.Person != 0 {
		// IDs verified in tools.unabated.com's soccer bundle, 2026-11-21.
		stat := map[int]string{86: "shots_on_target", 212: "tackles", 276: "assists", 277: "saves", 278: "goals", 1196: "fouls_committed", 1452: "shots", 1477: "offsides", 1677: "fouls_won", 1676: "shots_created", 1482: "goals_assists", 1678: "card", 1679: "red_card"}[r.Bet]
		if stat == "" || r.Period != 1 || side > 1 {
			return q, 0, false
		}
		p := body.People[strconv.FormatInt(r.Person, 10)]
		who := eplPlayerName(p.First + " " + p.Last)
		if who == "" {
			return q, 0, false
		}
		n := .5
		if r.Bet != 1678 && r.Bet != 1679 {
			if line == nil {
				return q, 0, false
			}
			n = *line
		}
		return total(f, "epl_player_"+stat, who, n, domain.Leg{}, domain.Leg{}, q.Observed), side, true
	}
	switch r.Period {
	case 1:
	case 2:
		prefix += "h1_"
	default:
		return q, 0, false
	}
	if r.Bet == 98 {
		q.Market = prefix + "result"
		q.Legs = [3]domain.Leg{{Label: f.NameA}, {Label: f.NameB}, {Label: "Draw"}}
		if side == 2 {
			return q, 2, true
		}
		team := body.Teams[strconv.FormatInt(r.Teams[strconv.Itoa(side)].ID, 10)].Name
		out := eplSide(f, team)
		return q, out, out >= 0
	}
	if side > 1 || line == nil {
		return q, 0, false
	}
	switch r.Bet {
	case 2:
		team := body.Teams[strconv.FormatInt(r.Teams[strconv.Itoa(side)].ID, 10)].Name
		q, ok := spread(f, prefix+"line", team, *line, domain.Leg{}, domain.Leg{}, q.Observed)
		out := eplSide(f, team)
		return q, out, ok && out >= 0
	case 3, 4:
		who := ""
		key := "total_goals"
		if r.Bet == 4 {
			key = "team_total_goals"
			who = identity.Resolve(f.Sport, body.Teams[strconv.FormatInt(r.Team, 10)].Name)
			if who != f.TeamA && who != f.TeamB {
				return q, 0, false
			}
		}
		return total(f, prefix+key, who, *line, domain.Leg{}, domain.Leg{}, q.Observed), side, true
	}
	return q, 0, false
}
