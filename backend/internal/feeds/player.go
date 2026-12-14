package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	_ "embed"
	"encoding/json"
	"regexp"
	"strconv"
	"strings"
	"time"
)

//go:embed data/stats.json
var statData []byte
var statRules struct {
	Novig            map[string]map[string]string `json:"novig"`
	Fourcasters      map[string]map[string]string `json:"fourcasters"`
	KambiBB          map[string]string            `json:"kambi_basketball"`
	KambiFB          map[string]string            `json:"kambi_football"`
	SportsbetBB      map[string]string            `json:"sportsbet_basketball"`
	SportsbetFB      map[string]string            `json:"sportsbet_football"`
}

func init() {
	if err := json.Unmarshal(statData, &statRules); err != nil {
		panic(err)
	}
}

var kambiStat = regexp.MustCompile(`(?i)^(?:total |\d+\+ )?(.+?) by the player - including overtime$`)
var kambiStatQ1 = regexp.MustCompile(`(?i)^(.+?) by the player - quarter 1$`)
var kambiStatH1 = regexp.MustCompile(`(?i)^(?:\d+\+ )?(.+?) by the player - first half$`)

func kambiPlayerKey(sport, name string) string {
	low := strings.ToLower(name)
	if low == "touchdown scorer" {
		return "player_touchdowns"
	}
	if low == "to record a double-double - including overtime" {
		return "player_double_double"
	}
	if low == "to record a triple-double - including overtime" {
		return "player_triple_double"
	}
	hit := kambiStat.FindStringSubmatch(low)
	period := ""
	// NBA 1st quarter: "Points Scored by the Player - Quarter 1", an
	// OT_OVER/OT_UNDER line per player (live 2026-11-11). Only the stats the
	// other books' quarter props carry; college plays halves.
	if hit == nil && sport == "nba" {
		if hit = kambiStatQ1.FindStringSubmatch(low); hit != nil {
			period = "q1_"
		}
	}
	// NFL first half: "10+ Receptions By The Player - First Half", one
	// OT_YES ladder rung per player (live 2026-11-22, Jets @ Chargers): the
	// first-half player props BestBook's books carry.
	if hit == nil && (sport == "nfl" || sport == "ncaaf") {
		if hit = kambiStatH1.FindStringSubmatch(low); hit != nil {
			period = "h1_"
		}
	}
	if hit == nil {
		return ""
	}
	if period == "h1_" {
		s := statRules.KambiFB[hit[1]]
		if s != "receptions" && s != "rec_yards" && s != "rush_yards" && s != "pass_yards" && s != "pass_tds" {
			return ""
		}
		return "player_h1_" + s
	}
	stats := statRules.KambiFB
	if sport == "nba" || sport == "ncaab" {
		stats = statRules.KambiBB
	}
	s := stats[hit[1]]
	if s == "" || period != "" && s != "points" && s != "rebounds" && s != "assists" && s != "threes" {
		return ""
	}
	return "player_" + period + s
}
func parseKambiPlayer(f domain.Fixture, m Object, at time.Time) []domain.Quote {
	name := str(obj(m["criterion"])["englishLabel"])
	stat := kambiPlayerKey(f.Sport, name)
	if stat == "" {
		return nil
	}
	groups := map[string]domain.Quote{}
	for _, xx := range arr(m["outcomes"]) {
		o := obj(xx)
		if o["status"] != "OPEN" {
			continue
		}
		who := identity.Player(str(o["participant"]))
		if who == "" {
			continue
		}
		typ := str(o["type"])
		side := -1
		line := num(o["line"]) / 1000
		switch typ {
		case "OT_OVER":
			side = 0
		case "OT_UNDER":
			side = 1
		case "OT_YES":
			side = 0
			line -= .5
		case "OT_NO":
			side = 1
			line -= .5
		}
		if side < 0 {
			continue
		}
		if stat == "player_double_double" || stat == "player_triple_double" {
			// Kambi's line here counts the categories (2 = double-double,
			// 3 = triple-double), not a threshold: it read as Over 1.5 / 2.5
			// and never met any other book's yes/no (live 2026-11-12).
			line = .5
		} else if stat == "player_touchdowns" {
			if o["line"] == nil {
				line = .5
			}
		} else if o["line"] == nil {
			continue
		}
		q := total(f, f.Sport+"_"+stat, who, line, domain.Leg{}, domain.Leg{}, at)
		key := q.Identity()
		if old, ok := groups[key]; ok {
			q = old
		}
		odds := num(o["odds"]) / 1000
		if odds <= 1 {
			continue
		}
		label := q.Legs[side].Label
		q.Legs[side] = sgmRef(located(priceLeg(label, odds), name, strings.TrimSpace(str(o["participant"])+" "+str(o["label"])+" "+lineText(o))), str(o["id"]))
		groups[key] = q
	}
	out := []domain.Quote{}
	for _, q := range groups {
		out = append(out, q)
	}
	return out
}

// lineText is a Kambi outcome's line as its site prints it ("4.5"), or "".
func lineText(o Object) string {
	if o["line"] == nil {
		return ""
	}
	return strconv.FormatFloat(num(o["line"])/1000, 'f', -1, 64)
}
