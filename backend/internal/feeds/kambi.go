package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"fmt"
	"strings"
	"time"
)

// Both brands use the same verified Kambi vocabulary. They remain separate
// venues and share no prices. Detail requests are paced, not fanned out.
type Kambi struct {
	HTTP
	Venue string
	Brand string
	cards cardCache
}

func (k *Kambi) Name() string { return k.Venue }
func (k *Kambi) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	h := k.HTTP
	h.Headers = map[string]string{"Accept": "application/json, text/plain, */*", "Origin": "https://www.unibet.com.au", "Referer": "https://www.unibet.com.au/"}
	slug := "basketball"
	comp := strings.ToUpper(sport)
	if sport == "nfl" || sport == "ncaaf" {
		slug = "american_football"
	}
	if sport == "tennis" {
		slug = "tennis"
	}
	if domain.IsSoccer(sport) {
		slug = map[string]string{"epl": "football/england/premier_league", "ucl": "football/champions_league", "laliga": "football/spain/la_liga"}[sport]
	}
	root := "https://ap.offering-api.kambicdn.com/offering/v2018/" + k.Brand
	params := "?lang=en_AU&market=AU&channel_id=1"
	if k.Brand == "rwwawa" {
		params = "?lang=en_AU&market=AU&client_id=200&channel_id=3"
	}
	var body Object
	at, err := h.get(ctx, root+"/listView/"+slug+".json"+params+"&useCombined=true", &body)
	if err != nil {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: k.Venue, Sport: sport, At: at, Partial: true}
	fs := []domain.Fixture{}
	for _, x := range arr(body["events"]) {
		entry := obj(x)
		e := obj(entry["event"])
		path := arr(e["path"])
		if sport == "tennis" {
			if !kambiTennisPath(e) {
				continue
			}
		} else if !domain.IsSoccer(sport) && (len(path) < 2 || str(obj(path[1])["name"]) != comp) {
			continue
		}
		f, ok := fixture(sport, str(e["id"]), str(e["homeName"]), str(e["awayName"]), stamp(e["start"]))
		f.Live = e["state"] == "STARTED"
		if !ok || !eligibleScheduled(f, at) {
			continue
		}
		b.Fixtures = append(b.Fixtures, f)
		fs = append(fs, f)
		// Listing offers are independently timestamped. Missing detail must never
		// withdraw another game's still-fresh markets.
		b.Quotes = append(b.Quotes, sgmHarvest(k.Venue, f, parseKambi(f, arr(entry["betOffers"]), at))...)
	}
	// Bound detail latency under shared pacing/cooldowns; listing quotes survive.
	limit, budget := 8, 30*time.Second
	if domain.IsSoccer(sport) || sport == "tennis" {
		limit, budget = 18, 60*time.Second
	}
	detailCtx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	refreshed := map[string]bool{}
	chosen := k.cards.chooseLimit(k.Name(), sport, fs, limit, 2)
	attempted := 0
	defer func() { k.cards.finish(sport, len(chosen), 2, attempted) }()
	for _, f := range chosen {
		if detailCtx.Err() != nil {
			acquisitionWarning(&b, detailCtx.Err())
			break
		}
		attempted++
		var detailBody Object
		read, err := h.get(detailCtx, root+"/betoffer/event/"+f.ID+".json"+params, &detailBody)
		if err != nil {
			acquisitionWarning(&b, fmt.Errorf("card %s: %w", f.ID, err))
			continue
		}
		if _, ok := detailBody["betOffers"].([]any); !ok {
			acquisitionWarning(&b, fmt.Errorf("card %s: missing betOffers", f.ID))
			continue
		}
		k.cards.put(sport, f, parseKambi(f, arr(detailBody["betOffers"]), read), read, true)
		refreshed[f.ID] = true
	}
	cached := k.cards.batchScheduled(domain.Batch{Sport: sport})
	// A successful full card supersedes its listing, even if empty. Unvisited
	// cards retain their original read times; a fresh listing can still win.
	qs := b.Quotes[:0]
	for _, q := range b.Quotes {
		if !refreshed[q.Fixture] {
			qs = append(qs, q)
		}
	}
	b.Quotes = uniqueQuotes(append(qs, cached.Quotes...))
	b.CompleteFixtures = cached.CompleteFixtures
	b.At = time.Now().UTC()
	return b, nil
}

// kambiFootballGame: NFL/NCAAF two-ways read off a live card 2026-11-22
// (Jets @ Chargers): every one OT_OVER/OT_UNDER with its own line, or a team
// handicap. The 2nd half includes overtime, as every h2 key does; Kambi says
// so in the name.
var kambiFootballGame = map[string]string{"Handicap - 2nd Half - Including Overtime": "h2_line", "Total Points - 2nd Half - Including Overtime": "h2_total_points", "Total Touchdowns - Including Overtime": "total_touchdowns", "Total Touchdowns - 1st Half": "h1_total_touchdowns"}

var kambiGame = map[string]string{"Moneyline - Including Overtime": "match_winner", "Point Spread - Including Overtime": "line", "Handicap - Including Overtime": "line", "Total Points - Including Overtime": "total_points", "Handicap - 1st Half": "h1_line", "Total Points - 1st Half": "h1_total_points", "Handicap - Quarter 1": "q1_line", "Total Points - Quarter 1": "q1_total_points"}

func kambiOddEven(f domain.Fixture, m Object, at time.Time) (domain.Quote, bool) {
	return kambiTwoWay(f, m, at, "_total_odd_even", [2]string{"Odd", "Even"}, [2]string{"OT_ODD", "OT_EVEN"})
}

// kambiTwoWay: a fixed two-outcome market (Odd/Even, Yes/No), legs labelled
// as every other book's.
func kambiTwoWay(f domain.Fixture, m Object, at time.Time, suffix string, labels, types [2]string) (domain.Quote, bool) {
	q := domain.Quote{Fixture: f.ID, Market: f.Sport + suffix, EVEligible: true, Observed: at, Legs: [3]domain.Leg{{Label: labels[0]}, {Label: labels[1]}}}
	for _, xx := range arr(m["outcomes"]) {
		o := obj(xx)
		odds := num(o["odds"]) / 1000
		if o["status"] != "OPEN" || odds <= 1 {
			continue
		}
		side := map[string]int{types[0]: 1, types[1]: 2}[str(o["type"])] - 1
		if side < 0 {
			return q, false // an outcome we don't know: not a clean two-way
		}
		q.Legs[side] = sgmRef(located(priceLeg(q.Legs[side].Label, odds), str(obj(m["criterion"])["englishLabel"]), str(o["label"])), str(o["id"]))
	}
	return q, pairOK(q)
}

func parseKambi(f domain.Fixture, offers []any, at time.Time) []domain.Quote {
	if domain.IsSoccer(f.Sport) {
		return parseEPLKambi(f, offers, at)
	}
	if f.Sport == "tennis" {
		return parseKambiTennis(f, offers, at)
	}
	out := []domain.Quote{}
	for _, x := range offers {
		m := obj(x)
		if boolean(m["closed"]) || boolean(m["suspended"]) {
			continue
		}
		name := str(obj(m["criterion"])["englishLabel"])
		key := kambiGame[name]
		subject := ""
		football := f.Sport == "nfl" || f.Sport == "ncaaf"
		if key == "" && football {
			key = kambiFootballGame[name]
		}
		if key == "" && strings.HasPrefix(name, "Total Points by ") && strings.HasSuffix(name, " - Including Overtime") {
			subject = identity.Resolve(f.Sport, strings.TrimSuffix(strings.TrimPrefix(name, "Total Points by "), " - Including Overtime"))
			if subject != "" {
				key = "team_total_points"
			}
		}
		// Basketball period team totals ("Total Points by Orlando Magic - 1st
		// Half" / "- Quarter 1"), plain OT_OVER/OT_UNDER with their own line,
		// read live 2026-11-11.
		// Football's are the same shape (live 2026-11-22, Jets @ Chargers),
		// plus team touchdowns ("Total Touchdowns by New York Jets -
		// Including Overtime" / "- 1st Half").
		if key == "" && strings.HasPrefix(name, "Total Points by ") {
			for suffix, k := range map[string]string{" - 1st Half": "h1_team_total_points", " - Quarter 1": "q1_team_total_points"} {
				if team, ok := strings.CutSuffix(strings.TrimPrefix(name, "Total Points by "), suffix); ok {
					if code := identity.Resolve(f.Sport, team); code != "" && (code == f.TeamA || code == f.TeamB) {
						key, subject = k, code
					}
				}
			}
		}
		if key == "" && football && strings.HasPrefix(name, "Total Touchdowns by ") {
			for suffix, k := range map[string]string{" - Including Overtime": "team_total_touchdowns", " - 1st Half": "h1_team_total_touchdowns"} {
				if team, ok := strings.CutSuffix(strings.TrimPrefix(name, "Total Touchdowns by "), suffix); ok {
					if code := identity.Resolve(f.Sport, team); code != "" && (code == f.TeamA || code == f.TeamB) {
						key, subject = k, code
					}
				}
			}
		}
		if key == "" && football && name == "To go into Overtime" {
			if q, ok := kambiTwoWay(f, m, at, "_overtime", [2]string{"Yes", "No"}, [2]string{"OT_YES", "OT_NO"}); ok {
				out = append(out, q)
			}
			continue
		}
		// Full-game odd/even (incl. OT), OT_ODD/OT_EVEN (verified NFL
		// 2026-11-03 in the Python app, NBA 2026-11-11).
		if key == "" && name == "Total Points Odd/Even - Including Overtime" {
			if q, ok := kambiOddEven(f, m, at); ok {
				out = append(out, q)
			}
			continue
		}
		if key == "" {
			if kambiPlayerKey(f.Sport, name) == "" {
				noteUnmapped("kambi", f.Sport, name, str(obj(first(arr(m["outcomes"])))["participant"]))
			}
			out = append(out, parseKambiPlayer(f, m, at)...)
			continue
		}
		if key != "match_winner" {
			key = f.Sport + "_" + key
		}
		if f.Sport == "ncaab" && ncaabQuarter.MatchString(key) {
			continue
		}
		var legs [3]domain.Leg
		var lines [2]*float64
		lineSet := false
		line := 0.0
		valid := true
		count := 0
		for _, xx := range arr(m["outcomes"]) {
			o := obj(xx)
			if o["status"] != "OPEN" {
				continue
			}
			odds := num(o["odds"]) / 1000
			if odds <= 1 {
				continue
			}
			typ := str(o["type"])
			index := -1
			l := sgmRef(located(priceLeg(str(o["label"]), odds), name, str(o["label"])), str(o["id"]))
			if strings.HasSuffix(key, "total_points") || strings.HasSuffix(key, "total_touchdowns") {
				switch typ {
				case "OT_OVER":
					index = 0
				case "OT_UNDER":
					index = 1
				}
				if index == 0 && o["line"] != nil {
					line = num(o["line"]) / 1000
					lineSet = true
				}
			} else {
				team := str(o["label"])
				// NFL moneylines label BOTH sides positionally ("1"/"2").
				// Resolve their explicit participant, never infer a team from order.
				if team == "1" || team == "2" || typ == "OT_ONE" || typ == "OT_TWO" {
					team = identity.Resolve(f.Sport, str(o["participant"]))
					if team == "" {
						team = str(o["label"])
					}
				}
				code := identity.Resolve(f.Sport, team)
				if code == f.TeamA {
					index = 0
					l.Label = f.NameA
				} else if code == f.TeamB {
					index = 1
					l.Label = f.NameB
				}
				if index == 0 && o["line"] != nil {
					line = num(o["line"]) / 1000
					lineSet = true
				}
			}
			if index < 0 {
				valid = false
				break
			}
			if legs[index].Odds > 0 {
				valid = false
				break
			}
			legs[index] = l
			if o["line"] != nil {
				lines[index] = domain.Ptr(num(o["line"]) / 1000)
			}
			count++
		}
		if !valid || count != 2 {
			continue
		}
		if key != "match_winner" {
			if lines[0] == nil || lines[1] == nil {
				continue
			}
			other := *lines[1]
			if strings.HasSuffix(key, "_line") {
				other = -other
			}
			if !sameLine(*lines[0], other) {
				continue
			}
		}
		var q domain.Quote
		if key == "match_winner" {
			q = domain.Quote{Fixture: f.ID, Market: key, Legs: legs, EVEligible: true, Observed: at}
		} else if !lineSet {
			continue
		} else if strings.HasSuffix(key, "_line") {
			q, _ = spread(f, key, f.TeamA, line, legs[0], legs[1], at)
		} else {
			q = total(f, key, subject, line, legs[0], legs[1], at)
		}
		out = append(out, q)
	}
	return out
}
