package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"regexp"
	"strings"
	"sync"
	"time"
)

// EPL's full-time result is a genuine three-way market, in canonical team
// order followed by Draw. Never use a Yes contract's No as the other team.
// soccerKey preserves the established EPL vocabulary while assigning the same
// regulation contracts to their own competition. Fixture matching never crosses leagues.
func soccerKey(sport, key string) string {
	if domain.IsSoccer(sport) && strings.HasPrefix(key, "epl_") {
		return sport + strings.TrimPrefix(key, "epl")
	}
	return key
}
func soccerSport(sports []string) string {
	if len(sports) > 0 {
		return sports[0]
	}
	return "epl"
}
func fixtureSport(fs map[string]domain.Fixture) string {
	for _, f := range fs {
		return f.Sport
	}
	return "epl"
}
func eplResult(f domain.Fixture, key string, selections []auSelection, at time.Time) []domain.Quote {
	q := domain.Quote{Fixture: f.ID, Market: soccerKey(f.Sport, key), Observed: at, EVEligible: true, Legs: [3]domain.Leg{{Label: f.NameA}, {Label: f.NameB}, {Label: "Draw"}}}
	seen := map[int]bool{}
	for _, s := range selections {
		i := eplSide(f, s.Label)
		if i < 0 || !validLeg(s.Leg) {
			continue
		}
		// Conflicting duplicate outcomes in one market are malformed, not best-of.
		if seen[i] {
			return nil
		}
		seen[i] = true
		l := s.Leg
		l.Label = q.Legs[i].Label
		q.Legs[i] = l
	}
	if len(seen) == 0 {
		return nil
	}
	return []domain.Quote{q}
}
func eplSide(f domain.Fixture, name string) int {
	switch strings.ToLower(strings.TrimSpace(name)) {
	case "draw", "tie", "the draw", "x":
		return 2
	}
	c := identity.Resolve(f.Sport, name)
	if c == f.TeamA {
		return 0
	}
	if c == f.TeamB {
		return 1
	}
	return -1
}

// Only hand-verified regulation markets are aligned. European three-way
// handicaps, draw-no-bet, double chance and SGM selections are not Asian lines.
var soccerLadsTotal = regexp.MustCompile(`^Over/Under Total Goals(?: (First|Second) Half)? ([0-9]+(?:\.[0-9]+)?)$`)
var soccerLadsTeamTotal = regexp.MustCompile(`^Over/Under (?:(First|Second) Half )?(.+) Total Goals ([0-9]+(?:\.[0-9]+)?)$`)
var soccerLadsLine = regexp.MustCompile(`^(Match|First Half) Handicap .+ [+-][0-9]+(?:\.[0-9]+)? Goals?$`)
var soccerSBHalfTotal = regexp.MustCompile(`^1st Half Over/Under [0-9]+(?:\.[0-9]+)? Goals$`)

func soccerHalf(word string) string {
	if word == "First" {
		return "h1_"
	}
	if word == "Second" {
		return "h2_"
	}
	return ""
}
func eplMarket(venue, name string) (string, string, float64) {
	// Shapes captured on real UCL cards, 2026-11-24. Anchors exclude combined
	// result/BTTS bets, exact goals and time-band products.
	if venue == "ladbrokes" {
		if m := soccerLadsTotal.FindStringSubmatch(name); m != nil {
			return "epl_" + soccerHalf(m[1]) + "total_goals", "", 0
		}
		if m := soccerLadsTeamTotal.FindStringSubmatch(name); m != nil {
			return "epl_" + soccerHalf(m[1]) + "team_total_goals", m[2], 0
		}
		if m := soccerLadsLine.FindStringSubmatch(name); m != nil {
			period := ""
			if m[1] == "First Half" {
				period = "h1_"
			}
			return "epl_" + period + "line", "", 0
		}
	}
	if venue == "sportsbet" && soccerSBHalfTotal.MatchString(name) {
		return "epl_h1_total_goals", "", 0
	}
	if venue == "pointsbet" {
		teamTotals := map[string]string{"HOMETEAM Total": "team_total_goals", "AWAYTEAM Total": "team_total_goals", "HOMETEAM Total 1st Half": "h1_team_total_goals", "AWAYTEAM Total 1st Half": "h1_team_total_goals", "HOMETEAM Total 2nd Half": "h2_team_total_goals", "AWAYTEAM Total 2nd Half": "h2_team_total_goals"}
		if k := teamTotals[name]; k != "" {
			return "epl_" + k, "", 0
		}
	}

	if key, n := eplPlayerMarket(venue, name); key != "" {
		return key, "", n
	}
	if venue == "sportsbet" {
		if regexp.MustCompile(`^Over/Under [0-9]+(?:\.[0-9]+)? Goals$`).MatchString(name) {
			return "epl_total_goals", "", 0
		}
	}
	rules := map[string]map[string]string{
		"pointsbet": {"Alternative Total Goals": "total_goals", "Match Result": "result", "Half-Time Result": "h1_result", "2nd Half Result": "h2_result", "Spread": "line", "Alternate Spread": "line", "1st Half Spread": "h1_line", "2nd Half Spread": "h2_line", "Both Teams to Score": "btts", "Both Teams to Score in 1st Half": "h1_btts", "BOTH TEAMS TO SCORE IN 2ND HALF": "h2_btts", "1ST HALF GOALS": "h1_total_goals", "2ND HALF GOALS": "h2_total_goals", "Total Goals Over/Under": "total_goals", "Total Goals": "total_goals", "Handicap Betting": "line", "Both Teams To Score": "btts"},
		"tab":       {"Result": "result", "Handicap": "line", "1st Half Result": "h1_result", "1st Half Goals Over/Under": "h1_total_goals", "Both Teams to Score": "btts", "Total Goals Over/Under": "total_goals", "Total Goals O/U": "total_goals", "Both Teams To Score": "btts"},
		"ladbrokes": {"First Half Result": "h1_result", "Second Half Result": "h2_result", "Both Teams to Score": "btts", "Both Teams to Score in First Half": "h1_btts", "Both Teams to Score in Second Half": "h2_btts", "Match Result": "result", "Total Goals": "total_goals", "Both Teams To Score": "btts"},
		"sportsbet": {"Half-Time Result": "h1_result", "Win-Draw-Win": "result", "Handicap Betting": "line", "Total Goals Over/Under": "total_goals", "Both Teams To Score": "btts"},
		"betr":      {"Match Result": "result", "Win-Draw-Win": "result", "Both Teams To Score": "btts", "Total Goals Over/Under": "total_goals"},
	}
	if k := rules[venue][name]; k != "" {
		return "epl_" + k, "", 0
	}
	return "", "", 0
}
func eplQuotes(f domain.Fixture, key, hint string, n float64, sels []auSelection, at time.Time) []domain.Quote {
	key = soccerKey(f.Sport, key)
	if strings.Contains(key, "_player_") {
		return eplPlayerQuotes(f, key, hint, n, sels, at)
	}
	if domain.OutcomeCount(key) == 3 {
		return eplResult(f, key, sels, at)
	}
	if strings.HasSuffix(key, "_line") {
		for _, s := range sels {
			if eplSide(f, s.Label) == 2 {
				return nil
			}
		}
	}
	if strings.HasSuffix(key, "_btts") {
		q := domain.Quote{Fixture: f.ID, Market: soccerKey(f.Sport, key), Observed: at, EVEligible: true, Legs: [3]domain.Leg{{Label: "Yes"}, {Label: "No"}}}
		for _, s := range sels {
			side := -1
			switch strings.ToLower(s.Label) {
			case "yes":
				side = 0
			case "no":
				side = 1
			}
			if side >= 0 {
				l := s.Leg
				l.Label = q.Legs[side].Label
				q.Legs[side] = l
			}
		}
		if pairOK(q) {
			return []domain.Quote{q}
		}
		return nil
	}
	// Existing two-way ladder code already canonicalizes team orientation and
	// excludes whole/quarter lines from EV. Those prices remain visible/recorded.
	return auQuotes(f, key, hint, n, sels, at)
}

// SupportsSport prevents unsupported collectors from accidentally requesting
// NBA/NFL endpoints with an EPL label. Other sports retain existing routing.
func SupportsSport(c Collector, sport string) bool {
	if _, scoped := c.(*PolyUSPeriods); scoped {
		return sport == "nba"
	}
	if sport == "tennis" {
		// Only venues with a tennis path; every other one would read its
		// NBA routes under a tennis label.
		_, ok := tennisVenues[c.Name()]
		return ok
	}
	if !domain.IsSoccer(sport) {
		return true
	}

	switch c.Name() {
	case "picktheodds":
		return ptoLeague(sport) != ""
	case "pinnacle", "kalshi", "polymarket", "polymarket_us", "novig", "betfair", "sportsbet", "ladbrokes", "pointsbet", "tab", "tabtouch", "unibet", "betr", "fourcasters", "unabated":
		return true
	}
	return false
}

var eplUnknown = struct {
	sync.Mutex
	Names map[string]string
}{Names: map[string]string{}}

func noteEPLUnknown(name, id string) { noteSoccerUnknown("epl", name, id) }
func noteSoccerUnknown(sport, name, id string) {
	if strings.TrimSpace(name) == "" {
		return
	}
	if sport != "epl" {
		name = sport + ":" + name
	}
	eplUnknown.Lock()
	defer eplUnknown.Unlock()
	if len(eplUnknown.Names) < 256 {
		eplUnknown.Names[name] = id
	}
}

// EPLUnresolvedNames exposes rejected fixture names for auditing; they never
// participate in fuzzy matching or get silently assigned to a club.
func EPLUnresolvedNames() map[string]string { return soccerUnresolvedNames("epl") }
func UCLUnresolvedNames() map[string]string { return soccerUnresolvedNames("ucl") }
func LaLigaUnresolvedNames() map[string]string { return soccerUnresolvedNames("laliga") }
func soccerUnresolvedNames(sport string) map[string]string {
	eplUnknown.Lock()
	defer eplUnknown.Unlock()
	out := map[string]string{}
	for k, v := range eplUnknown.Names {
		league, name, scoped := strings.Cut(k, ":")
		if !scoped || !domain.IsSoccer(league) {
			league, name = "epl", k
		}
		if league == sport {
			out[name] = v
		}
	}
	return out
}
