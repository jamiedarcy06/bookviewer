package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"fmt"
	"regexp"
	"strings"
	"time"
)

// Tennis market vocabulary (user's call 2026-12-01: every market the books
// list). Each is a complementary two-way, in canonical player order (TeamA,
// TeamB) or Over/Under; a line is player A's handicap. Multi-way markets (set
// betting / correct score, "to win a set" ladders) do not fit a two-way and
// are left unmapped, as are period moneylines beyond set 1.
//
//	match_winner             match winner (shared key with every sport)
//	tennis_set1_winner       first-set winner
//	tennis_set_line          set handicap (+-1.5 in best of 3, +-1.5/2.5 in best of 5)
//	tennis_game_line         match game handicap
//	tennis_total_sets        total sets Over/Under
//	tennis_total_games       match total games Over/Under
//	tennis_set1_game_line    first-set game handicap
//	tennis_set1_total_games  first-set total games Over/Under
//	tennis_games_won         one player's total games Over/Under (subject = player code;
//	                         deliberately not "_player_": that names player props)
//	tennis_tiebreak          a tiebreak in the match, Yes/No
//	tennis_total_odd_even    match total games Odd/Even
//
// Books settle a retirement differently (most void the match bets unless a
// set or the match is complete; some settle on who advances); that's the
// tennis equivalent of the overtime rule and is accepted as noise, as every
// odds screen does.
const (
	tennisSet1Winner     = "tennis_set1_winner"
	tennisSetLine        = "tennis_set_line"
	tennisGameLine       = "tennis_game_line"
	tennisTotalSets      = "tennis_total_sets"
	tennisTotalGames     = "tennis_total_games"
	tennisSet1GameLine   = "tennis_set1_game_line"
	tennisSet1TotalGames = "tennis_set1_total_games"
	tennisPlayerGames    = "tennis_games_won"
	tennisTiebreak       = "tennis_tiebreak"
	tennisOddEven        = "tennis_total_odd_even"
)

// tennisVenues: collectors with a tennis path (SupportsSport).
var tennisVenues = map[string]bool{"pinnacle": true, "betfair": true, "sportsbet": true, "ladbrokes": true, "tab": true, "pointsbet": true, "unibet": true, "tabtouch": true, "kalshi": true, "polymarket": true}

// tennisSide is 0/1 for the fixture's player A/B, -1 for anyone else.
func tennisSide(f domain.Fixture, name string) int {
	switch resolveIn(f, name) {
	case "":
		return -1
	case f.TeamA:
		return 0
	case f.TeamB:
		return 1
	}
	return -1
}

func tennisSurname(f domain.Fixture, code string) string {
	n := identity.Name("tennis", code)
	if code == f.TeamA {
		n = f.NameA
	} else if code == f.TeamB {
		n = f.NameB
	}
	return n
}

// tennisTwoWay builds a winner-style two-way from legs keyed by side.
func tennisTwoWay(f domain.Fixture, key string, a, b domain.Leg, at time.Time) domain.Quote {
	a.Label, b.Label = f.NameA, f.NameB
	return domain.Quote{Fixture: f.ID, Market: key, Legs: [3]domain.Leg{a, b}, EVEligible: true, Observed: at}
}

// tennisLine: own is the named player's leg at their handicap line.
func tennisLine(f domain.Fixture, key, player string, line float64, own, other domain.Leg, at time.Time) (domain.Quote, bool) {
	q, ok := spread(f, key, player, line, own, other, at)
	return q, ok
}

// tennisPlayerTotal is tennisPlayerGames for one player (code).
func tennisPlayerTotal(f domain.Fixture, code string, line float64, over, under domain.Leg, at time.Time) (domain.Quote, bool) {
	if code != f.TeamA && code != f.TeamB {
		return domain.Quote{}, false
	}
	q := total(f, tennisPlayerGames, code, line, over, under, at)
	name := tennisSurname(f, code)
	q.Legs[0].Label = fmt.Sprintf("%s Over %g", name, line)
	q.Legs[1].Label = fmt.Sprintf("%s Under %g", name, line)
	return q, true
}

func tennisYesNo(f domain.Fixture, key string, yes, no domain.Leg, at time.Time) domain.Quote {
	yes.Label, no.Label = "Yes", "No"
	return domain.Quote{Fixture: f.ID, Market: key, Legs: [3]domain.Leg{yes, no}, EVEligible: true, Observed: at}
}

// tennisMatchName splits a venue's "A v B" / "A vs B" / "A - B" / "A @ B"
// event name. Doubles ("A/B v C/D") never split into two players.
var tennisVs = regexp.MustCompile(`\s+(?:v|vs|vs\.|-|@)\s+`)

func tennisMatchName(s string) (string, string, bool) {
	if strings.Contains(s, "/") {
		return "", "", false
	}
	parts := tennisVs.Split(strings.TrimSpace(s), -1)
	if len(parts) != 2 || parts[0] == "" || parts[1] == "" {
		return "", "", false
	}
	return strings.TrimSpace(parts[0]), strings.TrimSpace(parts[1]), true
}

// tennisDoubles: a doubles side ("A/B", "A & B") is never a player.
func tennisDoubles(name string) bool { return strings.ContainsAny(name, "/&+") }

// resolveIn resolves a team/player name within one fixture: identity.Resolve,
// and for tennis also the match's own two players under the looser in-match
// rule (identity.TennisLoose).
func resolveIn(f domain.Fixture, name string) string {
	if f.Sport == "tennis" {
		return identity.TennisLoose(name, f.TeamA, f.TeamB)
	}
	return identity.Resolve(f.Sport, name)
}

// tennisTourCompetition pre-filters a book's tennis competition/tournament
// name before spending a request on it: tour (ATP/WTA), Grand Slams and the
// United Cup only. Doubles, futures and mixed never; Challengers, ITF, WTA
// 125s, UTR, exhibitions and qualifying not outside an offline audit
// (identity.AllTennisMatches). The fixture gate (identity.TennisGame) is
// still the authority: this only saves requests.
func tennisTourCompetition(name string) bool {
	n := strings.ToLower(name)
	for _, bad := range []string{"doubles", "futures", "mixed", "outright"} {
		if strings.Contains(n, bad) {
			return false
		}
	}
	if identity.AllTennisMatches {
		return true
	}
	for _, bad := range []string{"challenger", "itf", "125", "utr", "exhibition", "qualif", "junior", "boys", "girls", "wheelchair", "legends"} {
		if strings.Contains(n, bad) {
			return false
		}
	}
	if strings.HasPrefix(n, "atp") || strings.HasPrefix(n, "wta") || strings.Contains(n, " atp") || strings.Contains(n, " wta") {
		return true
	}
	for _, big := range []string{"grand slam", "australian open", "roland garros", "french open", "wimbledon", "us open", "u.s. open", "united cup"} {
		if strings.Contains(n, big) {
			return true
		}
	}
	return false
}
