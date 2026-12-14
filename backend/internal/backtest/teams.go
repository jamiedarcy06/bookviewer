package backtest

import (
	"bookviewer/internal/domain"
	"encoding/json"
	"os"
	"strings"
	"unicode"

	"golang.org/x/text/unicode/norm"
)

// Same-game lean: which team a bet is "for". A Lakers moneyline / spread,
// LAL team total Over, any Lakers player's Over and any Bucks player's Under
// are all pro-LAL; game totals, odd/even, OT etc. are neutral (""). The
// player->team map comes from the box score in results.json -- rosters are
// known before tip-off, so reading a player's team there is no lookahead
// (nothing else from the result is read).

type gameTeams struct {
	home, away         string            // codes ("LAL")
	homeName, awayName string            // lowercased full names
	players            map[string]string // normalized name -> code
	byLast             map[string][]playerKey
}

type playerKey struct{ first, team string }

type Teams struct {
	games map[string]*gameTeams // fixture id -> teams
}

var nameSuffixes = map[string]bool{"jr": true, "sr": true, "ii": true, "iii": true, "iv": true, "v": true}

// normName: lowercase, accents and punctuation stripped, Jr/Sr/II dropped
// ("A.J. Brown" -> "aj brown", "Kelly Oubre Jr." -> "kelly oubre").
func normName(s string) []string {
	s = norm.NFD.String(strings.ToLower(s))
	var b strings.Builder
	for _, r := range s {
		switch {
		case unicode.Is(unicode.Mn, r), r == '.', r == '\'', r == '’':
		case unicode.IsLetter(r) || unicode.IsDigit(r):
			b.WriteRune(r)
		default:
			b.WriteByte(' ')
		}
	}
	var out []string
	for _, t := range strings.Fields(b.String()) {
		if !nameSuffixes[t] {
			out = append(out, t)
		}
	}
	return out
}

func loadTeams(path string) (*Teams, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var doc map[string]struct {
		Home     string `json:"home"`
		Away     string `json:"away"`
		HomeName string `json:"home_name"`
		AwayName string `json:"away_name"`
		Players  map[string]struct {
			Name string `json:"name"`
			Team string `json:"team"`
		} `json:"players"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, err
	}
	t := &Teams{games: map[string]*gameTeams{}}
	for fid, g := range doc {
		gt := &gameTeams{home: g.Home, away: g.Away, homeName: strings.ToLower(g.HomeName), awayName: strings.ToLower(g.AwayName),
			players: map[string]string{}, byLast: map[string][]playerKey{}}
		for _, p := range g.Players {
			toks := normName(p.Name)
			if len(toks) == 0 || p.Team == "" {
				continue
			}
			key := strings.Join(toks, " ")
			if prev, ok := gt.players[key]; ok && prev != p.Team {
				gt.players[key] = "?" // same name on both teams: never guess
			} else {
				gt.players[key] = p.Team
			}
			last := toks[len(toks)-1]
			gt.byLast[last] = append(gt.byLast[last], playerKey{toks[0], p.Team})
		}
		t.games[fid] = gt
	}
	return t, nil
}

// playerTeam resolves a bet's subject to a team code ("" = unknown): exact
// normalized name, else a unique same-surname player whose first name shares
// its first letter ("cam whitmore" / "Cameron Whitmore").
func (g *gameTeams) playerTeam(subject string) string {
	toks := normName(subject)
	if len(toks) == 0 {
		return ""
	}
	if team, ok := g.players[strings.Join(toks, " ")]; ok {
		if team == "?" {
			return ""
		}
		return team
	}
	team := ""
	for _, c := range g.byLast[toks[len(toks)-1]] {
		if c.first != "" && toks[0] != "" && c.first[0] == toks[0][0] {
			if team != "" && team != c.team {
				return ""
			}
			team = c.team
		}
	}
	return team
}

func (g *gameTeams) other(code string) string {
	switch code {
	case g.home:
		return g.away
	case g.away:
		return g.home
	}
	return ""
}

// teamOfName: outcome text "Los Angeles Lakers -10.5" / "Los Angeles Lakers".
func (g *gameTeams) teamOfName(outcome string) string {
	o := strings.ToLower(strings.TrimSpace(outcome[:len(outcome)-len(lineSuffix(outcome))]))
	switch o {
	case g.homeName:
		return g.home
	case g.awayName:
		return g.away
	}
	return ""
}

// Lean kinds.
const (
	leanNeutral    = 0
	leanTeam       = 1
	leanUnresolved = 2 // directional but its team couldn't be read
)

// reversedStats: an Over on these is AGAINST the player's team.
var reversedStats = map[string]bool{"interceptions": true}

// proTeam is the team a bet backs, or "" with kind neutral/unresolved.
func (t *Teams) proTeam(b *Bet) (string, int) {
	m := b.Market
	over := b.Side == 0
	if strings.Contains(b.Outcome, " Under ") || strings.HasPrefix(b.Outcome, "Under ") {
		over = false
	} else if strings.Contains(b.Outcome, " Over ") || strings.HasPrefix(b.Outcome, "Over ") {
		over = true
	}
	kind := ""
	switch {
	case strings.Contains(m, "_player_"):
		kind = "player"
	case domain.IsSoccer(b.Sport) && strings.HasSuffix(m, "_result"):
		if b.Side == 2 {
			return "", leanNeutral
		}
		kind = "side"
	case m == "match_winner" || strings.HasSuffix(m, "_moneyline") || strings.HasSuffix(m, "_line"):
		kind = "side"
	case strings.Contains(m, "team_total"):
		kind = "team_total"
	default:
		return "", leanNeutral
	}
	var g *gameTeams
	if t != nil {
		g = t.games[b.Fixture]
	}
	if g == nil {
		return "", leanUnresolved
	}
	var team string
	switch kind {
	case "side":
		team = g.teamOfName(b.Outcome)
	case "team_total":
		team = strings.ToUpper(b.Subject)
		if team != g.home && team != g.away {
			team = ""
		}
		if team != "" && !over {
			team = g.other(team)
		}
	case "player":
		team = g.playerTeam(b.Subject)
		stat := m[strings.Index(m, "_player_")+len("_player_"):]
		if team != "" && over == reversedStats[stat] {
			team = g.other(team)
		}
	}
	if team == "" {
		return "", leanUnresolved
	}
	return team, leanTeam
}
