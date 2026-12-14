package feeds

import (
	"bookviewer/internal/domain"
	"strings"
	"time"
)

// Kambi tennis (Unibet, TABtouch; docs/unibet.txt): listView/tennis.json is
// the whole schedule, path = Tennis > tour > tournament. Criteria: "Match
// Odds", "Set Handicap", "Total Sets", "Game Handicap", "Total Games",
// "Total games won by {Player}", "Set 1" (first-set winner), "Total Games -
// Set 1", "Game Handicap - Set 1". Each outcome's line is x1000 and signed
// from its own side.
func kambiTennisMarket(name string) (key, hint string) {
	switch name {
	case "Match Odds":
		return "match_winner", ""
	case "Set Handicap":
		return tennisSetLine, ""
	case "Total Sets":
		return tennisTotalSets, ""
	case "Game Handicap":
		return tennisGameLine, ""
	case "Total Games":
		return tennisTotalGames, ""
	case "Set 1":
		return tennisSet1Winner, ""
	case "Total Games - Set 1":
		return tennisSet1TotalGames, ""
	case "Game Handicap - Set 1":
		return tennisSet1GameLine, ""
	}
	if p, ok := strings.CutPrefix(name, "Total games won by "); ok {
		return tennisPlayerGames, p
	}
	return "", ""
}

func kambiTennisPath(e Object) bool {
	var names []string
	for _, p := range arr(e["path"]) {
		names = append(names, str(obj(p)["englishName"]), str(obj(p)["name"]))
	}
	if len(names) < 4 {
		return false
	}
	for _, n := range names[2:] {
		if tennisTourCompetition(n) {
			return true
		}
	}
	return false
}

func parseKambiTennis(f domain.Fixture, offers []any, at time.Time) []domain.Quote {
	var out []domain.Quote
	for _, x := range offers {
		m := obj(x)
		if boolean(m["closed"]) || boolean(m["suspended"]) {
			continue
		}
		name := str(obj(m["criterion"])["englishLabel"])
		key, hint := kambiTennisMarket(name)
		if key == "" {
			// Per-player props ("{Player} to win their first Service Game")
			// would list every player by name; note the shape once.
			if strings.HasSuffix(name, " to win their first Service Game") {
				name = "{Player} to win their first Service Game"
			}
			noteUnmapped("kambi", "tennis", name, str(obj(first(arr(m["outcomes"])))["label"]))
			continue
		}
		var sels []auSelection
		for _, xx := range arr(m["outcomes"]) {
			o := obj(xx)
			odds := num(o["odds"]) / 1000
			if o["status"] != "OPEN" || odds <= 1 {
				continue
			}
			label := str(o["label"])
			if p := str(o["participant"]); p != "" && (key == "match_winner" || key == tennisSet1Winner || strings.HasSuffix(key, "_line")) {
				label = p
			}
			switch str(o["type"]) {
			case "OT_OVER":
				label = "Over"
			case "OT_UNDER":
				label = "Under"
			}
			var line *float64
			if o["line"] != nil {
				line = domain.Ptr(num(o["line"]) / 1000)
			}
			sels = append(sels, auSelection{label, sgmRef(located(priceLeg(label, odds), name, str(o["label"])), str(o["id"])), line})
		}
		out = append(out, auQuotes(f, key, hint, 0, sels, at)...)
	}
	return out
}
