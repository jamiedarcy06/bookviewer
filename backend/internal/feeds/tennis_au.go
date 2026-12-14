package feeds

import (
	"bookviewer/internal/domain"
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

// tennisAUMarket maps an AU card book's tennis market name (Ladbrokes, TAB,
// PointsBet, Betr: every name from the legacy client's live-verified
// vocabulary, bookviewer/props.py + docs/{book}.txt). Unmapped on purpose:
// set betting, set correct scores, "score after N games", "to win a set",
// any per-set market beyond set 1, a player's games IN a set.
var ladsTennisSet = regexp.MustCompile(`^Set (\d+) (.+)$`)
var ladsTennisPlayerSetGames = regexp.MustCompile(` Set \d+ Total Games \d`)
var ladsTennisPlayerGames = regexp.MustCompile(`^(.+) Total Games \d`)

func tennisAUMarket(venue, name string) (key, hint string) {
	switch venue {
	case "pointsbet":
		// docs/pointsbet.txt section 5: two suppliers -- Betgenius ("BG",
		// eventClass == eventName) and OddsFactory ("OF", a "Set X ..."
		// template class whose eventName carries the set). parsePointsBet
		// passes the eventName for template classes.
		switch name {
		case "Match Result":
			return "match_winner", ""
		case "Set Handicap", "Sets Handicap":
			return tennisSetLine, ""
		case "Total Sets Over/Under":
			return tennisTotalSets, ""
		case "Games Handicap", "Handicap Games":
			return tennisGameLine, ""
		case "Total Games", "Total Games Over/Under":
			return tennisTotalGames, ""
		case "Player A Total Games", "Player B Total Games":
			return tennisPlayerGames, ""
		case "Set 1 Winner", "1st Set Winner", "First Set Winner", "Set Winner (Set 1)":
			return tennisSet1Winner, ""
		case "Set 1 Total Games", "1st Set Total Games", "First Set Total Games", "Set Total Games Over / Under (Set 1)":
			return tennisSet1TotalGames, ""
		case "Set 1 Game Handicap", "1st Set Game Handicap", "First Set Game Handicap", "Set Game Handicap (Set 1)":
			return tennisSet1GameLine, ""
		}
	case "ladbrokes":
		switch {
		case name == "Match Betting" || name == "Head To Head":
			return "match_winner", ""
		case name == "Set Handicap":
			return tennisSetLine, ""
		case name == "Games Handicap":
			return tennisGameLine, ""
		case name == "Total Sets":
			return tennisTotalSets, ""
		case strings.HasPrefix(name, "Total Games"):
			return tennisTotalGames, ""
		}
		if m := ladsTennisSet.FindStringSubmatch(name); m != nil {
			if m[1] != "1" {
				return "", ""
			}
			switch {
			case m[2] == "Result":
				return tennisSet1Winner, ""
			case m[2] == "Handicap":
				return tennisSet1GameLine, ""
			case strings.HasPrefix(m[2], "Total Games"):
				return tennisSet1TotalGames, ""
			}
			return "", ""
		}
		if ladsTennisPlayerSetGames.MatchString(name) {
			return "", ""
		}
		if m := ladsTennisPlayerGames.FindStringSubmatch(name); m != nil {
			return tennisPlayerGames, m[1]
		}
	}
	return "", ""
}

// tennisSetCounts turns an exhaustive set-count market ("2 Sets"/"3 sets",
// Betfair's "Two Sets"/"Three Sets") into Under/Over lo+0.5 -- only when it
// has exactly two outcomes one set apart (a best-of-3 book; best-of-5 lists
// three counts and is left out).
var tennisCount = regexp.MustCompile(`(?i)^\s*(\d|two|three|four|five)\s+sets?\s*$`)

func tennisSetCounts(sels []auSelection) []auSelection {
	words := map[string]int{"two": 2, "three": 3, "four": 4, "five": 5}
	counts := make([]int, len(sels))
	for i, s := range sels {
		m := tennisCount.FindStringSubmatch(s.Label)
		if m == nil {
			return sels // already Over/Under
		}
		n, err := strconv.Atoi(m[1])
		if err != nil {
			n = words[strings.ToLower(m[1])]
		}
		counts[i] = n
	}
	if len(sels) != 2 || counts[0] == counts[1] || abs(counts[0]-counts[1]) != 1 {
		return nil
	}
	lo := min(counts[0], counts[1])
	out := make([]auSelection, 2)
	for i, s := range sels {
		word := "Over"
		if counts[i] == lo {
			word = "Under"
		}
		s.Label = fmt.Sprintf("%s %g", word, float64(lo)+.5)
		s.Line = nil
		out[i] = s
	}
	return out
}

func abs(x int) int {
	if x < 0 {
		return -x
	}
	return x
}

var _ = domain.HalfLine
