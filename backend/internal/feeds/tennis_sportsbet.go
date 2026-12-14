package feeds

import (
	"bookviewer/internal/domain"
	"regexp"
	"strings"
	"time"
)

// Sportsbet tennis (sportsId 13; market names hand-verified live for the
// legacy client, docs/sportsbet.txt): "Match Betting", "To Win 1st Set",
// "Set 1 Total Games ...", "Set 1 Game Handicap ...", "(Alternative) Set
// Handicap ...", "Total Sets ...", "(Alternative) Game Handicap ...", the
// whole-match games total under three names ("Total Match Games 21.5",
// "Alternative Total Games 5 18.5", bare "Match Total Games"), and
// "{Player} Total Games 12.5". Set betting / correct scores / "score after N
// games" are multi-way and stay unmapped.
var sbTennisPlayerGames = regexp.MustCompile(`^(.+?) Total Games \d`)

func sbTennisMarket(name string) (key, hint string) {
	switch {
	case name == "Match Betting":
		return "match_winner", ""
	case name == "To Win 1st Set" || name == "Set 1 Winner":
		return tennisSet1Winner, ""
	case strings.HasPrefix(name, "Set 1 Total Games"):
		return tennisSet1TotalGames, ""
	case strings.HasPrefix(name, "Set 1 Game Handicap"):
		return tennisSet1GameLine, ""
	case strings.HasPrefix(name, "Set ") && len(name) > 4 && name[4] >= '0' && name[4] <= '9':
		return "", "" // later sets
	case strings.HasPrefix(name, "Alternative Set Handicap"), strings.HasPrefix(name, "Set Handicap"):
		return tennisSetLine, ""
	case strings.HasPrefix(name, "Total Sets"):
		return tennisTotalSets, ""
	case strings.HasPrefix(name, "Alternative Game Handicap"), strings.HasPrefix(name, "Game Handicap"):
		return tennisGameLine, ""
	case strings.HasPrefix(name, "Total Match Games"), strings.HasPrefix(name, "Alternative Total Games"), strings.HasPrefix(name, "Match Total Games"):
		return tennisTotalGames, ""
	}
	if hit := sbTennisPlayerGames.FindStringSubmatch(name); hit != nil {
		return tennisPlayerGames, hit[1]
	}
	return "", ""
}

func parseSportsbetTennis(f domain.Fixture, markets []any, at time.Time) []domain.Quote {
	var out []domain.Quote
	for _, mx := range markets {
		m := obj(mx)
		name := str(m["name"])
		key, hint := sbTennisMarket(name)
		if key == "" {
			noteUnmapped("sportsbet", f.Sport, name, str(obj(first(arr(m["selections"])))["name"]))
			continue
		}
		var sels []auSelection
		for _, sx := range arr(m["selections"]) {
			sel := obj(sx)
			if sel["statusCode"] != "A" {
				continue
			}
			odds := num(obj(sel["price"])["winPrice"])
			if odds <= 1 {
				continue
			}
			label := str(sel["name"])
			l := sgmRef(located(priceLeg(label, odds), name, label), str(m["externalId"]), str(sel["externalId"]))
			var line *float64
			if key != "match_winner" && key != tennisSet1Winner && sel["unformattedHandicap"] != nil {
				line = domain.Ptr(num(sel["unformattedHandicap"]))
			}
			sels = append(sels, auSelection{label, l, line})
		}
		out = append(out, auQuotes(f, key, hint, 0, sels, at)...)
	}
	return out
}
