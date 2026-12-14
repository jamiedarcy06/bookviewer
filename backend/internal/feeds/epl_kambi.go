package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"strings"
	"time"
)

func parseEPLKambi(f domain.Fixture, offers []any, at time.Time) []domain.Quote {
	out := []domain.Quote{}
	for _, x := range offers {
		m := obj(x)
		if boolean(m["suspended"]) || boolean(m["closed"]) {
			continue
		}
		name := str(obj(m["criterion"])["englishLabel"])
		out = append(out, parseEPLKambiPlayer(f, m, at)...)
		base := name
		prefix := "epl_"
		if v, ok := strings.CutSuffix(base, " - 1st Half"); ok {
			base = v
			prefix += "h1_"
		} else if v, ok := strings.CutSuffix(base, " - 2nd Half"); ok {
			base = v
			prefix += "h2_"
		}
		key := ""
		hint := ""
		switch base {
		case "Full Time":
			key = "result"
		case "Half Time":
			key = "result"
			prefix = "epl_h1_"
		case "Total Goals", "Asian Total":
			key = "total_goals"
		case "Asian Handicap":
			key = "line"
		case "Both Teams To Score":
			key = "btts"
		case "Total Corners":
			key = "total_corners"
		}
		if strings.HasPrefix(base, "Total Goals by ") {
			hint = identity.Resolve(f.Sport, strings.TrimPrefix(base, "Total Goals by "))
			if hint == f.TeamA || hint == f.TeamB {
				key = "team_total_goals"
			}
		}
		// This branch deliberately excludes First/Last scorer, multi-player and
		// match-result-with-prop combinations, which are different contracts.
		if key == "" {
			continue
		}
		sels := []auSelection{}
		for _, ox := range arr(m["outcomes"]) {
			o := obj(ox)
			if o["status"] != "OPEN" {
				continue
			}
			label := str(o["label"])
			if key == "result" {
				switch o["type"] {
				case "OT_ONE", "OT_TWO":
					label = str(o["participant"])
				case "OT_CROSS":
					label = "Draw"
				default:
					continue
				}
			}
			leg := located(priceLeg(label, num(o["odds"])/1000), name, str(o["label"]))
			s := auSelection{Label: label, Leg: leg}
			if o["line"] != nil {
				s.Line = domain.Ptr(num(o["line"]) / 1000)
			}
			sels = append(sels, s)
		}
		out = append(out, eplQuotes(f, prefix+key, hint, 0, sels, at)...)
	}
	return uniqueQuotes(out)
}
