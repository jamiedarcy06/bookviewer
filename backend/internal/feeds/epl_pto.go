package feeds

import (
	"bookviewer/internal/domain"
	"sort"
	"strings"
	"time"
)

func ptoLeague(sport string) string {
	if sport == "ucl" {
		return "EUFA_CHAMPIONS"
	}
	if sport == "epl" {
		return "ENGLISH_PREMIER"
	}
	// PTO lists no Spanish football (its league enum, read off the web
	// bundle 2026-12-01, has ENGLISH_PREMIER/EUFA_CHAMPIONS but no La Liga).
	if sport == "laliga" {
		return ""
	}
	return strings.ToUpper(sport)
}
func containsEPL(sports []string) bool {
	for _, s := range sports {
		if domain.IsSoccer(s) {
			return true
		}
	}
	return false
}

// Share the existing 120-topic device. Reserve EPL main lines first, then
// rotate its player categories each minute. Never open extra sessions/sockets.
var ptoEPLPlayers = map[string]string{
	"PLAYER_PROP_GOALS_SCORED": "goals", "PLAYER_PROP_ASSISTS": "assists", "PLAYER_PROP_SHOTS": "shots", "PLAYER_PROP_SHOTS_ON_GOAL": "shots_on_target", "PLAYER_PROP_SOLO_TACKLES": "tackles", "PLAYER_PROP_FOULS": "fouls_committed", "PLAYER_PROP_FOULS_WON": "fouls_won", "PLAYER_PROP_SHOTS_SAVED": "saves", "PLAYER_PROP_CARD": "card", "PLAYER_PROP_RED_CARD": "red_card", "PLAYER_PROP_POINTS_ASSISTS": "goals_assists", "PLAYER_PROP_OFFSIDES": "offsides", "PLAYER_PROP_PASSES": "passes",
}

func selectPTOLeagues(gs []ptoGame, now time.Time) []ptoGame {
	out, _, _, _ := selectPTOLeaguesRotating(gs, now, nil)
	return out
}

// selectPTOLeaguesRotating: soccer's reserved topics as before, then the US
// games through the rotation (picktheodds_rotation.go) on what is left. A nil
// rotation plans with no history (tests).
func selectPTOLeaguesRotating(gs []ptoGame, now time.Time, rot *ptoRotation) ([]ptoGame, int, int, int) {
	if rot == nil {
		rot = newPTORotation()
	}
	epl, us := []ptoGame{}, []ptoGame{}
	for _, g := range gs {
		if domain.IsSoccer(g.Sport) {
			epl = append(epl, g)
		} else {
			us = append(us, g)
		}
	}
	sort.Slice(epl, func(i, j int) bool {
		if epl[i].Start == epl[j].Start {
			return epl[i].ID < epl[j].ID
		}
		return epl[i].Start < epl[j].Start
	})
	soccer := []ptoGame{}
	used := 0
	type prop struct {
		game int
		cat  string
	}
	props := []prop{}
	for _, g := range epl {
		cats := append([]string(nil), g.Categories...)
		g.Categories = nil
		for _, cat := range cats {
			if ptoEPLPlayers[cat] != "" {
				props = append(props, prop{len(soccer), cat})
			} else if used < 30 {
				g.Categories = append(g.Categories, cat)
				used++
			}
		}
		soccer = append(soccer, g)
	}
	// Keep every supported player topic on the soonest fixture pinned. A
	// rotating window over the whole slate previously left the imminent game
	// with only tackles while later games held the goals/shots references.
	rotating := []prop{}
	for _, p := range props {
		if p.game == 0 && used < 60 {
			soccer[p.game].Categories = append(soccer[p.game].Categories, p.cat)
			used++
		} else {
			rotating = append(rotating, p)
		}
	}
	if len(rotating) > 0 {
		offset := int(now.Unix()/60) % len(rotating)
		for i := 0; i < len(rotating) && used < 60; i++ {
			p := rotating[(offset+i)%len(rotating)]
			soccer[p.game].Categories = append(soccer[p.game].Categories, p.cat)
			used++
		}
	}
	out, nPinned, nRotating, nPool := rot.plan(us, now, ptoBudget-used)
	for _, g := range soccer {
		if len(g.Categories) > 0 {
			out = append(out, g)
		}
	}
	return out, nPinned, nRotating, nPool
}
func parsePTOEPL(g ptoGame, cat string, t ptoTopic, books map[string]PTOBook) (map[string][]domain.Quote, int) {
	key := ptoCategory(g.Sport, cat)
	out := map[string][]domain.Quote{}
	bad := 0
	groups := map[string]map[string]domain.Quote{}
	if key == "" {
		return out, 0
	}
	for _, m := range t.Rows {
		if len(m.Conditions) != 1 {
			bad++
			continue
		}
		c := m.Conditions[0]
		if c.Type != cat || c.Max != nil || ptoVariant(c.One) || ptoVariant(c.Two) {
			bad++
			continue
		}
		side := -1
		line := 0.0
		team := g.Teams[ptoScalar(c.Team)]
		if key == g.Sport+"_result" {
			if c.Tie {
				side = 2
			} else if team == g.Fixture.TeamA {
				side = 0
			} else if team == g.Fixture.TeamB {
				side = 1
			}
		} else if key == g.Sport+"_line" {
			if c.Tie || c.Value == nil {
				bad++
				continue
			}
			line = *c.Value
			if team == g.Fixture.TeamA {
				side = 0
			} else if team == g.Fixture.TeamB {
				side = 1
				line = -line
			}
		} else {
			if c.Tie || c.Value == nil {
				bad++
				continue
			}
			line = *c.Value
			if c.OU == "OVER" {
				side = 0
			} else if c.OU == "UNDER" {
				side = 1
			}
		}
		if side < 0 {
			bad++
			continue
		}
		for _, l := range m.Listings {
			book, ok := books[l.Site]
			if !ok {
				continue
			}
			odds := american(l.Odds)
			if odds <= 1 {
				continue
			}
			var q domain.Quote
			switch key {
			case g.Sport + "_result":
				q = domain.Quote{Fixture: g.ID, Market: key, Observed: t.At, EVEligible: true, Legs: [3]domain.Leg{{Label: g.Fixture.NameA}, {Label: g.Fixture.NameB}, {Label: "Draw"}}}
			case g.Sport + "_line":
				q, _ = spread(g.Fixture, key, g.Fixture.TeamA, line, domain.Leg{}, domain.Leg{}, t.At)
			default:
				q = total(g.Fixture, key, "", line, domain.Leg{}, domain.Leg{}, t.At)
			}
			if groups[book.ID] == nil {
				groups[book.ID] = map[string]domain.Quote{}
			}
			id := q.Identity()
			if old, ok := groups[book.ID][id]; ok {
				q = old
			}
			source := l.At
			if source.IsZero() {
				source = t.At
			}
			if old := q.Legs[side]; old.Odds > 1 && old.Odds != odds {
				bad++
				if !source.After(old.SourceAt) {
					continue
				}
			}
			q.Legs[side] = domain.Leg{Label: q.Legs[side].Label, Odds: odds, Via: "PickTheOdds", SourceAt: source}
			groups[book.ID][id] = q
		}
	}
	for book, qs := range groups {
		ids := []string{}
		for id := range qs {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		for _, id := range ids {
			out[book] = append(out[book], qs[id])
		}
	}
	return out, bad
}
