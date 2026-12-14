package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	_ "embed"
	"encoding/json"
	"regexp"
	"strings"
	"time"
)

// These rules are exported from the hand-verified legacy vocabulary. Unknown
// market names remain absent; periods and player subjects are never guessed.
//
//go:embed data/au_rules.json
var auRuleData []byte

type auRule struct {
	Pattern string
	Key     string
	Mode    string
	N       float64
	re      *regexp.Regexp
}

var auRules struct {
	Players map[string][]auRule
	Games   map[string][]auRule
	Lookups map[string]map[string]string
}

func init() {
	if err := json.Unmarshal(auRuleData, &auRules); err != nil {
		panic(err)
	}
	for _, rules := range []map[string][]auRule{auRules.Players, auRules.Games} {
		for key, list := range rules {
			for i := range list {
				list[i].re = regexp.MustCompile(list[i].Pattern)
			}
			rules[key] = list
		}
	}
}
func auFamily(sport string) string {
	if sport == "nba" || sport == "ncaab" {
		return "basketball"
	}
	return "football"
}
func captures(re *regexp.Regexp, text string) map[string]string {
	hit := re.FindStringSubmatch(text)
	if hit == nil {
		return nil
	}
	out := map[string]string{}
	for i, name := range re.SubexpNames() {
		if i > 0 && name != "" {
			out[name] = hit[i]
		}
	}
	return out
}

// College basketball plays halves: a quarter key (q1..q4, game or player)
// never exists there.
var ncaabQuarter = regexp.MustCompile(`_q[1-4]_`)
var auPeriodWord = regexp.MustCompile(`(?i)\b(half|quarter|qtr|period)\b`)

func auMarket(f domain.Fixture, venue, name string) (key, hint string, n float64) {
	if f.Sport == "tennis" {
		key, hint = tennisAUMarket(venue, name)
		if key == "" {
			noteUnmapped(venue, f.Sport, name, "")
		}
		return key, hint, 0
	}
	if domain.IsSoccer(f.Sport) {
		key, hint, n := eplMarket(venue, name)
		return soccerKey(f.Sport, key), hint, n
	}
	core := map[string]map[string]string{
		"pointsbet": {"Moneyline": "match_winner", "Point Spread": "line", "Total": "total_points", "Pick Your Own Line": "line", "Alternate Totals": "total_points", "Point Spread 1st Half": "h1_line", "Total 1st Half": "h1_total_points", "Point Spread 1st Quarter": "q1_line", "HOMETEAM Total": "team_total_points", "AWAYTEAM Total": "team_total_points", "Odd or Even Total": "total_odd_even", "Game - Odd/Evens": "total_odd_even", "Will There Be Overtime?": "overtime"},
		"tab":       {"Head To Head": "match_winner", "Line": "line", "Pick Your Own Line": "line", "Total Points Over/Under": "total_points", "Pick Your Own Total": "total_points", "1st Half Line": "h1_line", "1st Half Total Points O/U": "h1_total_points", "Home Total Points O/U": "team_total_points", "Away Total Points O/U": "team_total_points", "Overtime": "overtime", "Total Points Odd/Even": "total_odd_even", "1st Half Home Points O/U": "h1_team_total_points", "1st Half Away Points O/U": "h1_team_total_points"},
		"ladbrokes": {"Head To Head": "match_winner", "Line": "line", "Total": "total_points", "1st Half Line": "h1_line", "1st Half Total": "h1_total_points", "1st Quarter Line": "q1_line", "1st Quarter Total": "q1_total_points", "Will Game Go Into Overtime": "overtime", "Game to go into overtime": "overtime", "Odd / Even": "total_odd_even"},
		"betr":      {"Total Points Over/Under": "total_points", "1st Half Handicap": "h1_line", "1st Half Point Spread": "h1_line", "First Half Point Spread": "h1_line", "1st Half Totals Over/Under": "h1_total_points", "1st Half Total Points Over/Under": "h1_total_points", "1st Quarter Handicap": "q1_line", "Home Team Total Points": "team_total_points", "Away Team Total Points": "team_total_points", "Home Team Total Points Over/Under": "team_total_points", "Away Team Total Points Over/Under": "team_total_points", "Odd or Even Total Points": "total_odd_even", "Odd Or Even Total Points": "total_odd_even", "Will There Be Overtime?": "overtime", "Overtime": "overtime"},
	}
	key = core[venue][name]
	// Basketball-only names, each read off a live NBA card 2026-11-11 (Magic @
	// Kings): clean two-ways only -- every one Over/Under, a team handicap or
	// Odd/Even. Quarters are regulation; TAB's "2nd Half Line/Total" is left
	// out until its overtime rule is confirmed. Band markets ("1st Quarter
	// Total Points", "Home Total Points", "Total Match Points Alternate") and
	// period head-to-heads (tie rules differ) stay unmapped on purpose.
	if key == "" && auFamily(f.Sport) == "basketball" {
		key = map[string]map[string]string{
			"tab": {
				"1st Quarter Line": "q1_line", "2nd Quarter Line": "q2_line", "3rd Quarter Line": "q3_line", "4th Quarter Line": "q4_line",
				"1st Quarter Total Points O/U": "q1_total_points", "2nd Quarter Total Points O/U": "q2_total_points", "3rd Quarter Total Points O/U": "q3_total_points", "4th Quarter Total Points O/U": "q4_total_points",
				"1st Quarter Home Points O/U": "q1_team_total_points", "1st Quarter Away Points O/U": "q1_team_total_points",
				"2nd Quarter Home Points O/U": "q2_team_total_points", "2nd Quarter Away Points O/U": "q2_team_total_points",
				"3rd Quarter Home Points O/U": "q3_team_total_points", "3rd Quarter Away Points O/U": "q3_team_total_points",
				"4th Quarter Home Points O/U": "q4_team_total_points", "4th Quarter Away Points O/U": "q4_team_total_points",
				"1st Half Pick Your Own Line": "h1_line", "1st Half Pick Your Own Total": "h1_total_points",
				"1st Quarter Pick Your Own Line": "q1_line", "1st Quarter Pick Your Own Total": "q1_total_points",
				"1st Half Points Odd/Even": "h1_total_odd_even", "1st Quarter Points Odd/Even": "q1_total_odd_even",
			},
			"pointsbet": {
				"Spread 1st Quarter": "q1_line", "Total 1st Quarter": "q1_total_points", "Alternate Point Spread 1st Half": "h1_line",
				"Home Total": "team_total_points", "Away Total": "team_total_points",
				"HOMETEAM Alternate Totals": "team_total_points", "AWAYTEAM Alternate Totals": "team_total_points",
				// sic: PointsBet's away class really is "1st Haf"
				"HOMETEAM Total 1st Half": "h1_team_total_points", "AWAYTEAM Total 1st Haf": "h1_team_total_points", "AWAYTEAM Total 1st Half": "h1_team_total_points",
				// 2026-12-01: each side's 1st-quarter total. Every leg must
				// still name its team (auQuotes resolves it), else it drops.
				"Home Total 1st Quarter": "q1_team_total_points", "Away Total 1st Quarter": "q1_team_total_points",
			},
			"ladbrokes": {"1st Half Odd / Even": "h1_total_odd_even", "1st Quarter Odd / Even": "q1_total_odd_even", "2nd Quarter Line": "q2_line"},
		}[venue][name]
	}
	if venue == "betr" {
		if auFamily(f.Sport) == "basketball" {
			if name == "Money Line" {
				key = "match_winner"
			}
			if name == "Point Spread" {
				key = "line"
			}
		} else {
			if name == "Win Match Including Overtime" {
				key = "match_winner"
			}
			if name == "Handicap Betting" {
				key = "line"
			}
		}
	}
	// NFL's 1st-half team totals (2026-12-01), the basketball names above;
	// the team still comes from each leg, never from "HOME"/"AWAY".
	if key == "" && venue == "pointsbet" && auFamily(f.Sport) == "football" {
		key = map[string]string{"HOMETEAM Total 1st Half": "h1_team_total_points", "AWAYTEAM Total 1st Half": "h1_team_total_points"}[name]
	}
	if venue == "pointsbet" && f.Sport == "ncaaf" {
		if k := (map[string]string{"Win Match Including Overtime": "match_winner", "Handicap Betting": "line", "Total Points Over/Under": "total_points", "1st Half Handicap": "h1_line", "1st Half Totals Over/Under": "h1_total_points", "1st Quarter Handicap": "q1_line"})[name]; k != "" {
			key = k
		}
	}
	if key != "" {
		if key != "match_winner" {
			key = f.Sport + "_" + key
		}
		if f.Sport == "ncaab" && ncaabQuarter.MatchString(key) {
			return "", "", 0
		}
		return
	}
	if venue == "ladbrokes" && strings.HasSuffix(name, " Total") {
		// "Orlando Magic Total" is the game's; "1st Half Orlando Magic Total" /
		// "1st Quarter Orlando Magic Total" are the period's. Resolve tolerates
		// the leading words, so the period must be cut off first -- until
		// 2026-11-11 they all landed on the full-game team total's rows
		// (ORL 29.5 next to ORL 113.5). A period we haven't checked is dropped.
		team, period := strings.TrimSuffix(name, " Total"), ""
		for prefix, p := range map[string]string{"1st Half ": "h1_", "1st Quarter ": "q1_", "2nd Quarter ": "q2_", "3rd Quarter ": "q3_", "4th Quarter ": "q4_", "2nd Half ": "?"} {
			if rest, ok := strings.CutPrefix(team, prefix); ok {
				team, period = rest, p
			}
		}
		if period == "" && auPeriodWord.MatchString(team) {
			period = "?"
		}
		// Football's 1st Half / 1st Quarter team totals are the legacy
		// hand-verified rules (au_rules.json ladbrokes:football); this guard
		// was written for basketball and swallowed them until 2026-11-22.
		football := auFamily(f.Sport) == "football" && (period == "h1_" || period == "q1_")
		if period != "" && (period == "?" || auFamily(f.Sport) != "basketball" && !football || f.Sport == "ncaab" && period != "h1_") {
			noteUnmapped(venue, f.Sport, name, "")
			return "", "", 0
		}
		who := identity.Resolve(f.Sport, team)
		if who == f.TeamA || who == f.TeamB {
			return f.Sport + "_" + period + "team_total_points", who, 0
		}
	}
	for _, r := range auRules.Games[venue+":"+auFamily(f.Sport)] {
		if g := captures(r.re, name); g != nil {
			key = r.Key
			if q := g["q"]; q != "" {
				key = strings.ReplaceAll(key, "{q}", map[string]string{"2nd": "q2", "3rd": "q3", "4th": "q4"}[strings.ToLower(q)])
			}
			hint = g["team"]
			return f.Sport + "_" + key, hint, 0
		}
	}
	for _, r := range auRules.Players[venue+":"+auFamily(f.Sport)] {
		if g := captures(r.re, name); g != nil {
			key = r.Key
			for group, lookup := range auRules.Lookups {
				if v := g[group]; v != "" {
					key = lookup[strings.ToLower(strings.TrimSpace(v))]
				}
			}
			if key == "" {
				continue
			}
			if f.Sport == "ncaab" && ncaabQuarter.MatchString("_"+key) {
				return "", "", 0
			}
			n = r.N
			if g["n"] != "" {
				n = num(g["n"])
			}
			return f.Sport + "_" + key, g["player"], n
		}
	}
	noteUnmapped(venue, f.Sport, name, "")
	return "", "", 0
}

type auSelection struct {
	Label string
	Leg   domain.Leg
	Line  *float64
}

var auOU = regexp.MustCompile(`(?i)^(.*?)\b(over|ovr|under|und)\s*([+-]?\d+(?:\.\d+)?)`)
var auPlus = regexp.MustCompile(`^(.*?)\s*(\d+)\s*\+`)
var auSuffix = regexp.MustCompile(`\s*\([^()]*\)\s*$`)
var auUnits = regexp.MustCompile(`(?i)\s+(?:points|pts|runs)\s*$`)
var auPlayerAction = regexp.MustCompile(`(?i)\s+to\s+(?:get|score|have|make|record)\s*$`)

func auWho(s string) string {
	s = strings.TrimSpace(auSuffix.ReplaceAllString(strings.Trim(s, " -"), ""))
	return identity.Player(auPlayerAction.ReplaceAllString(s, ""))
}
func auQuotes(f domain.Fixture, key, hint string, n float64, sels []auSelection, at time.Time) []domain.Quote {
	if domain.IsSoccer(f.Sport) && strings.HasSuffix(key, "_line") {
		for _, s := range sels {
			if eplSide(f, s.Label) == 2 {
				return nil
			}
		}
	}
	if domain.IsSoccer(f.Sport) && strings.Contains(key, "_player_") {
		return eplPlayerQuotes(f, key, hint, n, sels, at)
	}
	if domain.OutcomeCount(key) == 3 || strings.HasSuffix(key, "_btts") {
		return eplQuotes(f, key, hint, n, sels, at)
	}
	if key == "" {
		return nil
	}
	if key == tennisTotalSets {
		sels = tennisSetCounts(sels)
	}
	groups := map[string]domain.Quote{}
	// An unfamiliar third moneyline outcome must never create a two-way contract.
	if key == "match_winner" || key == tennisSet1Winner {
		for _, s := range sels {
			code := resolveIn(f, s.Label)
			if code != f.TeamA && code != f.TeamB {
				return nil
			}
		}
	}
	for _, s := range sels {
		if !validLeg(s.Leg) {
			continue
		}
		label := strings.TrimSpace(auUnits.ReplaceAllString(s.Label, ""))
		side := -1
		var q domain.Quote
		switch {
		case key == "match_winner" || key == tennisSet1Winner:
			code := resolveIn(f, label)
			if code == f.TeamA {
				side = 0
			} else if code == f.TeamB {
				side = 1
			}
			q = domain.Quote{Fixture: f.ID, Market: key, EVEligible: true, Observed: at, Legs: [3]domain.Leg{{Label: f.NameA}, {Label: f.NameB}}}
		case strings.HasSuffix(key, "_line"):
			line, ok := point(label)
			team := strings.TrimSpace(trailing.ReplaceAllString(label, ""))
			if s.Line != nil {
				line = *s.Line
				ok = true
				team = label
			}
			if !ok {
				continue
			}
			code := resolveIn(f, team)
			if code == f.TeamA {
				side = 0
			} else if code == f.TeamB {
				side = 1
				line = -line
			} else {
				continue
			}
			q, _ = spread(f, key, f.TeamA, line, domain.Leg{}, domain.Leg{}, at)
		case strings.HasSuffix(key, "_overtime") || strings.HasSuffix(key, "_total_odd_even") || key == tennisTiebreak:
			yes, no := "yes", "no"
			if strings.HasSuffix(key, "_total_odd_even") {
				yes, no = "odd", "even"
			}
			if strings.EqualFold(label, yes) {
				side = 0
			} else if strings.EqualFold(label, no) {
				side = 1
			}
			q = domain.Quote{Fixture: f.ID, Market: key, EVEligible: true, Observed: at, Legs: [3]domain.Leg{{Label: strings.ToUpper(yes[:1]) + yes[1:]}, {Label: strings.ToUpper(no[:1]) + no[1:]}}}
		default:
			line := 0.0
			who := hint
			if hit := auOU.FindStringSubmatch(label); hit != nil {
				side = 0
				if strings.HasPrefix(strings.ToLower(hit[2]), "u") {
					side = 1
				}
				line = num(hit[3])
				if strings.TrimSpace(hit[1]) != "" {
					who = strings.Trim(hit[1], " -")
				}
			} else if hit := auPlus.FindStringSubmatch(label); hit != nil {
				side = 0
				line = num(hit[2]) - .5
				if strings.TrimSpace(hit[1]) != "" {
					who = strings.TrimSpace(hit[1])
				}
			}
			if side < 0 && n > 0 {
				side = 0
				line = n - .5
				who = label
			}
			if side < 0 && s.Line != nil {
				if strings.EqualFold(label, "Over") {
					side = 0
				} else if strings.EqualFold(label, "Under") {
					side = 1
				}
				line = *s.Line
			}
			if side < 0 {
				continue
			}
			if strings.Contains(key, "_player_") {
				if !identity.IndividualPlayer(who) {
					continue
				}
				who = auWho(who)
				if who == "" || strings.EqualFold(who, "no touchdown") || strings.EqualFold(who, "other") {
					continue
				}
			} else if strings.Contains(key, "_team_") || key == tennisPlayerGames {
				who = resolveIn(f, who)
				if who != f.TeamA && who != f.TeamB {
					continue
				}
			} else {
				who = ""
			}
			q = total(f, key, who, line, domain.Leg{}, domain.Leg{}, at)
			if key == tennisPlayerGames {
				q, _ = tennisPlayerTotal(f, who, line, domain.Leg{}, domain.Leg{}, at)
			}
		}
		if side < 0 {
			continue
		}
		id := q.Identity()
		if old, ok := groups[id]; ok {
			q = old
		}
		l := s.Leg
		l.Label = q.Legs[side].Label
		q.Legs[side] = l
		groups[id] = q
	}
	out := []domain.Quote{}
	for _, q := range groups {
		if pairOK(q) {
			out = append(out, q)
		}
	}
	return out
}
