package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"regexp"
	"strings"
	"time"
)

// Exact regulation-only products verified on EPL cards. First/last scorer,
// score-and-assist, team goalkeepers and period props are distinct contracts.
func eplPlayerMarket(venue, name string) (string, float64) {
	stats := map[string]map[string]string{
		"tab":       {"Anytime Goalscorer": "goals", "To Score 2+ Goals": "goals", "To Score 3+ Goals": "goals", "Assist Anytime": "assists", "Assist 2+": "assists", "Player Shots": "shots", "Player Shots On Target": "shots_on_target", "Player Tackles": "tackles", "Player Fouls Conceded": "fouls_committed", "Goalkeeper Saves": "saves"},
		"pointsbet": {"Anytime Goalscorer": "goals", "To Score 2+ Goals": "goals", "To Score A Hat-Trick": "goals", "PLAYER TOTAL ASSISTS": "assists", "PLAYER TOTAL TACKLES": "tackles", "PLAYER TOTAL SHOTS": "shots", "PLAYER TOTAL SHOTS ON TARGET": "shots_on_target", "PLAYER OVER/UNDER SHOTS": "shots", "PLAYER OVER/UNDER SHOTS ON TARGET": "shots_on_target", "To Be Shown A Card": "card", "RED CARD - PLAYER": "red_card"},
		"sportsbet": {"Anytime Goalscorer": "goals", "Anytime Assist": "assists", "To Be Booked": "card", "To Score 2 or More Goals": "goals", "To Score a Hat-Trick": "goals", "To Score Or Assist": "goals_assists"},
		"betr":      {"Anytime Goalscorer": "goals"},
		"ladbrokes": {"Anytime Goalscorer": "goals", "Anytime Assist": "assists", "To Score a Hat-trick?": "goals", "Player to Score 2 or More Goals": "goals", "Player to be shown a card": "card"},
	}
	if stat := stats[venue][name]; stat != "" {
		n := 0.0
		switch name {
		case "Anytime Goalscorer", "Assist Anytime", "Anytime Assist", "To Be Shown A Card", "RED CARD - PLAYER", "Player to be shown a card", "To Be Booked", "To Score Or Assist":
			n = 1
		case "To Score 2+ Goals", "Assist 2+", "Player to Score 2 or More Goals", "To Score 2 or More Goals":
			n = 2
		case "To Score 3+ Goals", "To Score A Hat-Trick", "To Score a Hat-trick?", "To Score a Hat-Trick":
			n = 3
		}
		return "epl_player_" + stat, n
	}
	if venue == "sportsbet" {
		if m := eplSportsbetPlayer.FindStringSubmatch(name); m != nil {
			stat := map[string]string{"Have Shots": "shots", "Have Shots On Target": "shots_on_target", "Commit Fouls": "fouls_committed", "Win Fouls": "fouls_won", "Have Tackles": "tackles", "Create Shots": "shots_created"}[m[1]+" "+m[3]]
			if stat != "" {
				return "epl_player_" + stat, num(m[2])
			}
		}
	}
	if venue == "ladbrokes" {
		if m := eplLadbrokesPlayer.FindStringSubmatch(name); m != nil {
			stat := "shots"
			if m[2] != "" {
				stat = "shots_on_target"
			}
			return "epl_player_" + stat, num(m[1])
		}
	}
	return "", 0
}

var eplLadbrokesPlayer = regexp.MustCompile(`^To Have ([1-9][0-9]*)\+ Shots( on Target)?$`)
var eplPolyMilestone = regexp.MustCompile(`^(.+?): ([1-9][0-9]*)\+ (goals|assists|goals \+ assists|shots|shots on target|saves)$`)

func eplPolyPlayer(f domain.Fixture, m Object, yes, no domain.Leg, at time.Time) (domain.Quote, bool) {
	stat := map[string]string{"soccer_anytime_goalscorer": "goals", "soccer_player_goals": "goals", "soccer_player_assists": "assists", "soccer_player_goals_plus_assists": "goals_assists", "soccer_player_shots": "shots", "soccer_player_shots_on_target": "shots_on_target", "soccer_player_goalkeeper_saves": "saves"}[str(m["sportsMarketType"])]
	names := jsonArray(m["outcomes"])
	if stat == "" || len(names) != 2 || names[0] != "Yes" || names[1] != "No" {
		return domain.Quote{}, false
	}
	who, line := "", .5
	question := str(m["question"])
	if m["sportsMarketType"] == "soccer_anytime_goalscorer" {
		var ok bool
		who, ok = strings.CutSuffix(question, ": Anytime Goalscorer")
		if !ok || m["line"] != nil && num(m["line"]) != .5 {
			return domain.Quote{}, false
		}
	} else {
		hit := eplPolyMilestone.FindStringSubmatch(question)
		if hit == nil {
			return domain.Quote{}, false
		}
		expected := map[string]string{"goals": "goals", "assists": "assists", "goals + assists": "goals_assists", "shots": "shots", "shots on target": "shots_on_target", "saves": "saves"}[hit[3]]
		who, line = hit[1], num(hit[2])-.5
		if expected != stat || m["line"] == nil || num(m["line"]) != line {
			return domain.Quote{}, false
		}
	}
	who = eplPlayerName(who)
	if who == "" {
		return domain.Quote{}, false
	}
	q := total(f, "epl_player_"+stat, who, line, yes, no, at)
	return q, pairOK(q)
}

var eplSportsbetPlayer = regexp.MustCompile(`^Player To (Have|Commit|Win|Create) ([1-9][0-9]*) Or More (Shots|Shots On Target|Fouls|Tackles)$`)
var eplPlayerOU = regexp.MustCompile(`(?i)^(.*?)\s*\b(over|under)\s+([0-9]+(?:\.[0-9]+)?)(?:\s+(?:shots|shots on target|tackles|assists|saves|fouls))?$`)
var eplPlayerPlus = regexp.MustCompile(`(?i)^(.+?)\s+([1-9][0-9]*)\+(?:\s+(?:shots|SoT|shots on target|tackles|assists|saves|fouls))?$`)
var eplCleanPlayer = regexp.MustCompile(`^[a-z]+(?: [a-z]+)*$`)

func eplPlayerName(raw string) string {
	if !identity.IndividualPlayer(raw) {
		return ""
	}
	if i := strings.LastIndex(raw, " ("); i >= 0 && strings.HasSuffix(raw, ")") {
		if soccerClub(raw[i+2:len(raw)-1]) == "" {
			return ""
		}
		raw = raw[:i]
	}
	s := identity.EPLPlayer(raw)
	if !eplCleanPlayer.MatchString(s) {
		return ""
	}
	// BetR's captured scorer list uses his full legal given names.
	if s == "erling braut haaland" {
		s = "erling haaland"
	}
	if strings.ContainsRune(raw, '\uFFFD') {
		return ""
	}
	for _, word := range strings.Fields(s) {
		switch word {
		case "goalkeeper", "goalscorer", "scorer", "goals", "score", "yes", "no", "over", "under", "draw", "nobody":
			return ""
		}
	}
	if soccerClub(raw) != "" {
		return ""
	}
	return s
}

// Each selection supplies only its own side. A scorer list is not a mutually
// exclusive market, so other players' odds can never manufacture an Under.
func eplPlayerQuotes(f domain.Fixture, key, hint string, n float64, sels []auSelection, at time.Time) []domain.Quote {
	groups := map[string]domain.Quote{}
	bad := map[string]bool{}
	for _, s := range sels {
		if !validLeg(s.Leg) {
			continue
		}
		who, line, side := hint, 0.0, -1
		label := strings.TrimSpace(s.Label)
		if m := eplPlayerOU.FindStringSubmatch(label); m != nil {
			if strings.TrimSpace(m[1]) != "" {
				who = strings.TrimSpace(m[1])
			}
			line, side = num(m[3]), 0
			if strings.EqualFold(m[2], "Under") {
				side = 1
			}
		} else if m := eplPlayerPlus.FindStringSubmatch(label); m != nil {
			who, line, side = m[1], num(m[2])-.5, 0
		} else if n > 0 {
			who, line, side = label, n-.5, 0
		}
		who = eplPlayerName(who)
		if side < 0 || who == "" {
			continue
		}
		q := total(f, key, who, line, domain.Leg{}, domain.Leg{}, at)
		id := q.Identity()
		if old, ok := groups[id]; ok {
			q = old
		}
		if validLeg(q.Legs[side]) {
			bad[id] = true
			continue
		}
		l := s.Leg
		l.Label = q.Legs[side].Label
		q.Legs[side] = l
		groups[id] = q
	}
	out := []domain.Quote{}
	for id, q := range groups {
		if !bad[id] {
			out = append(out, q)
		}
	}
	return uniqueQuotes(out)
}

func parseEPLKambiPlayer(f domain.Fixture, m Object, at time.Time) []domain.Quote {
	criterion := obj(m["criterion"])
	if criterion["lifetime"] != "FULL_TIME" {
		return nil
	}
	name := str(criterion["englishLabel"])
	stat := map[string]string{"To Score": "goals", "To Get a Card": "card", "To Get a Red Card": "red_card"}[name]
	if stat == "" {
		return nil
	}
	groups := map[string]domain.Quote{}
	for _, x := range arr(m["outcomes"]) {
		o := obj(x)
		who := eplPlayerName(str(o["participant"]))
		if o["status"] != "OPEN" || who == "" || o["line"] == nil || num(o["line"]) < 1000 || num(o["line"]) != float64(int(num(o["line"])/1000))*1000 {
			continue
		}
		side := -1
		switch o["type"] {
		case "OT_YES":
			side = 0
		case "OT_NO":
			side = 1
		}
		if side < 0 {
			continue
		}
		q := total(f, "epl_player_"+stat, who, num(o["line"])/1000-.5, domain.Leg{}, domain.Leg{}, at)
		id := q.Identity()
		if old, ok := groups[id]; ok {
			q = old
		}
		l := located(priceLeg(q.Legs[side].Label, num(o["odds"])/1000), name, str(o["participant"])+" "+str(o["label"]))
		if !validLeg(l) {
			continue
		}
		q.Legs[side] = sgmRef(l, str(o["id"]))
		groups[id] = q
	}
	out := []domain.Quote{}
	for _, q := range groups {
		out = append(out, q)
	}
	return out
}

// soccerClub resolves a name against every soccer competition's club table.
func soccerClub(name string) string {
	for _, sport := range domain.SoccerSports {
		if c := identity.Resolve(sport, name); c != "" {
			return c
		}
	}
	return ""
}
