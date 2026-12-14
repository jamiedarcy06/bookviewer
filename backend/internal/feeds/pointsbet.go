package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"net/url"
	"strings"
	"time"
)

// PointsBet is the Australian decimal-priced API. PTO's Canadian brand has
// its own venue identity and never supplies this collector's prices.
type PointsBet struct {
	HTTP
	cards cardCache
}

func (*PointsBet) Name() string { return "pointsbet" }

const pointsbetAPI = "https://api.au.pointsbet.com"

func pointsbetCompetition(sport, name string) bool {
	switch sport {
	case "tennis":
		// One competition per tournament; tour only (each costs a request),
		// the fixture gate does the rest. Futures/doubles never.
		return tennisTourCompetition(name)
	case "ucl":
		return name == "UEFA Champions League"
	case "laliga":
		return name == "Spanish La Liga"
	case "epl":
		return name == "English Premier League"
	case "nba":
		return name == "NBA"
	case "nfl":
		return name == "NFL"
	case "ncaab":
		return name == "NCAA"
	case "ncaaf":
		low := strings.ToLower(name)
		return !strings.Contains(low, "futures") && !strings.Contains(low, "women") && (name == "NCAAF" || name == "NCAAF MAC" || strings.HasPrefix(name, "NCAA Division I"))
	}
	return false
}

func pointsbetFixture(sport string, card Object) (domain.Fixture, bool) {
	if boolean(card["isLive"]) || boolean(card["isInPlay"]) {
		return domain.Fixture{}, false
	}
	return fixture(sport, str(card["key"]), str(card["homeTeam"]), str(card["awayTeam"]), stamp(card["startsAt"]))
}

func (p *PointsBet) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	slug := "basketball"
	if auFamily(sport) == "football" {
		slug = "american-football"
	}
	if sport == "tennis" {
		slug = "tennis"
	}
	if domain.IsSoccer(sport) {
		slug = "soccer"
	}
	var listing Object
	at, err := p.get(ctx, pointsbetAPI+"/api/v2/sports/"+slug+"/competitions", &listing)
	if err != nil {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: p.Name(), Sport: sport, At: at, Partial: true}
	seen := map[string]bool{}
	for _, lx := range arr(listing["locales"]) {
		for _, cx := range arr(obj(lx)["competitions"]) {
			c := obj(cx)
			id := str(c["key"])
			if seen[id] || !pointsbetCompetition(sport, str(c["name"])) {
				continue
			}
			seen[id] = true
			for page := 1; page <= 20; page++ {
				var events Object
				_, err = p.get(ctx, pointsbetAPI+"/api/mes/v3/events/featured/competition/"+url.PathEscape(id)+"?page="+str(page), &events)
				if err != nil {
					// An incomplete listing must not evict unvisited cached cards.
					return domain.Batch{}, err
				}
				for _, ex := range arr(events["events"]) {
					if f, ok := pointsbetFixture(sport, obj(ex)); ok && eligibleScheduled(f, at) {
						b.Fixtures = append(b.Fixtures, f)
					}
				}
				if events["nextPage"] == nil {
					break
				}
			}
		}
	}
	limit, budget := 8, 30*time.Second
	if domain.IsSoccer(sport) || sport == "tennis" {
		limit, budget = 18, 60*time.Second
	}
	detailCtx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	chosen := p.cards.chooseLimit(p.Name(), sport, b.Fixtures, limit, 2)
	attempted := 0
	defer func() { p.cards.finish(sport, len(chosen), 2, attempted) }()
	for _, f := range chosen {
		if detailCtx.Err() != nil {
			acquisitionWarning(&b, detailCtx.Err())
			break
		}
		attempted++
		var card Object
		read, err := p.get(detailCtx, pointsbetAPI+"/api/mes/v3/events/"+url.PathEscape(f.ID), &card)
		if err != nil {
			acquisitionWarning(&b, err)
			continue
		}
		actual, ok := pointsbetFixture(sport, card)
		if !ok || !eligibleScheduled(actual, read) {
			continue
		}
		p.cards.put(sport, actual, parsePointsBet(actual, card, read), read, true)
	}
	return p.cards.batchScheduled(b), nil
}

func parsePointsBet(f domain.Fixture, card Object, at time.Time) []domain.Quote {
	out := []domain.Quote{}
	for _, mx := range arr(card["fixedOddsMarkets"]) {
		m := obj(mx)
		if m["isOpenForBetting"] == false {
			continue
		}
		name := str(m["eventClass"])
		if f.Sport == "tennis" && strings.Contains(name, "Set X") {
			name = str(m["eventName"]) // OddsFactory template class
		}
		key, hint, n := auMarket(f, "pointsbet", name)
		if key == "" {
			continue
		}
		team := ""
		// "Home Total"/"Away Total" (NBA, 2026-11-11): its eventName reads
		// "Sacramento Kings Total", the card's own homeTeam.
		if name == "Player A Total Games" {
			team = str(card["homeTeam"])
		} else if name == "Player B Total Games" {
			team = str(card["awayTeam"])
		} else if strings.HasPrefix(name, "Home Team") || strings.HasPrefix(name, "HOMETEAM") || strings.Contains(name, "Total Home") || name == "Home Total" {
			team = str(card["homeTeam"])
		} else if strings.HasPrefix(name, "Away Team") || strings.HasPrefix(name, "AWAYTEAM") || strings.Contains(name, "Total Away") || name == "Away Total" {
			team = str(card["awayTeam"])
		}
		sels := []auSelection{}
		for _, ox := range arr(m["outcomes"]) {
			o := obj(ox)
			if o["isOpenForBetting"] == false || boolean(o["isHidden"]) {
				continue
			}
			label := str(o["name"])
			if key == "match_winner" {
				switch str(o["key"]) {
				case "1":
					label = str(card["homeTeam"])
				case "2":
					label = str(card["awayTeam"])
				}
			}
			if (strings.Contains(key, "_team_") || key == tennisPlayerGames) && team != "" {
				hint = team
			}
			// The label carries signs and milestone thresholds; points can be
			// zero or the converted N-0.5, so never use it over a labelled line.
			sels = append(sels, auSelection{Label: label, Leg: sgmRef(located(priceLeg(label, num(o["price"])), name, str(o["name"])), str(m["key"]), str(o["key"]))})
		}
		out = append(out, auQuotes(f, key, hint, n, sels, at)...)
	}
	return uniqueQuotes(out)
}
