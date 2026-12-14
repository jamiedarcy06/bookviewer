package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"strings"
	"time"
)

func (c *Betfair) fetchEPL(ctx context.Context, sport string) (domain.Batch, error) {
	b := domain.Batch{Venue: c.Name(), Sport: sport, At: time.Now().UTC()}
	cats, err := c.soccerMarkets(ctx, b.At, sport)
	if err != nil {
		return b, err
	}
	at := b.At
	fs := map[string]domain.Fixture{}
	byID := map[string]Object{}
	ids := []string{}
	for _, x := range cats {
		m := obj(x)
		if obj(m["description"])["marketType"] != "MATCH_ODDS" {
			continue
		}
		e := obj(m["event"])
		a, bb, ok := eplTeams(str(e["name"]))
		if !ok {
			continue
		}
		f, ok := fixture(sport, str(e["id"]), a, bb, stamp(m["marketStartTime"]))
		if ok && eligible(f, at) {
			fs[f.ID] = f
			b.Fixtures = append(b.Fixtures, f)
		}
	}
	for _, x := range cats {
		m := obj(x)
		if _, ok := fs[str(obj(m["event"])["id"])]; ok {
			byID[str(m["marketId"])] = m
			ids = append(ids, str(m["marketId"]))
		}
	}
	for i := 0; i < len(ids); i += 20 {
		nodes, read, err := c.books(ctx, ids[i:min(i+20, len(ids))])
		if err != nil {
			return b, err
		}
		for _, x := range nodes {
			node := obj(x)
			m := byID[str(node["marketId"])]
			f, ok := fs[str(obj(m["event"])["id"])]
			if ok {
				b.Quotes = append(b.Quotes, parseEPLBetfair(f, m, node, read)...)
			}
		}
	}
	b.At = time.Now().UTC()
	return b, nil
}
func parseEPLBetfair(f domain.Fixture, m, node Object, at time.Time) []domain.Quote {
	st := obj(node["state"])
	if node["isMarketDataDelayed"] != false || st["status"] != "OPEN" || boolean(st["inplay"]) {
		return nil
	}
	typ := str(obj(m["description"])["marketType"])
	key := ""
	prefix := "epl_"
	switch typ {
	case "TO_SCORE", "TO_SCORE_2_OR_MORE", "TO_SCORE_HATTRICK", "SHOWN_A_CARD", "SHOTS_ON_TARGET_P1", "SHOTS_ON_TARGET_P2":
		return parseEPLBetfairPlayer(f, m, node, at)
	case "MATCH_ODDS":
		key = "result"
	case "HALF_TIME":
		key = "result"
		prefix += "h1_"
	case "BOTH_TEAMS_TO_SCORE":
		key = "btts"
	}
	if strings.HasPrefix(typ, "OVER_UNDER_") {
		key = "total_goals"
	}
	if strings.HasPrefix(typ, "FIRST_HALF_GOALS_") {
		key = "total_goals"
		prefix += "h1_"
	}
	if key == "" {
		return nil
	}
	names := map[string]string{}
	for _, x := range arr(m["runners"]) {
		r := obj(x)
		names[str(r["selectionId"])] = str(r["runnerName"])
	}
	sels := []auSelection{}
	for _, x := range arr(node["runners"]) {
		r := obj(x)
		if obj(r["state"])["status"] != "ACTIVE" {
			continue
		}
		name := names[str(r["selectionId"])]
		ref := str(m["marketId"]) + "|" + str(r["selectionId"]) + "|" + str(r["handicap"])
		l := located(betfairLeg(r, ref, false, at), str(m["marketName"]), name)
		sels = append(sels, auSelection{Label: name, Leg: l})
	}
	return eplQuotes(f, prefix+key, "", 0, sels, at)
}

// Bound catalogue projection size; an all-market request is TOO_MUCH_DATA.
// Cache discovery, not executable prices. No truncated catalogue is accepted.
func (c *Betfair) eplMarkets(ctx context.Context, at time.Time) ([]any, error) {
	return c.soccerMarkets(ctx, at, "epl")
}
func (c *Betfair) soccerMarkets(ctx context.Context, at time.Time, sport string) ([]any, error) {
	c.eplMu.Lock()
	defer c.eplMu.Unlock()
	if cached := c.soccerCatalogues[sport]; !cached.at.IsZero() && at.Sub(cached.at) < 5*time.Minute {
		return cached.markets, nil
	}
	groups := [][]string{{"MATCH_ODDS", "HALF_TIME", "BOTH_TEAMS_TO_SCORE"}, {"OVER_UNDER_05", "OVER_UNDER_15", "OVER_UNDER_25", "OVER_UNDER_35", "OVER_UNDER_45", "OVER_UNDER_55", "OVER_UNDER_65"}, {"FIRST_HALF_GOALS_05", "FIRST_HALF_GOALS_15", "FIRST_HALF_GOALS_25"}}
	for _, typ := range []string{"TO_SCORE", "TO_SCORE_2_OR_MORE", "TO_SCORE_HATTRICK", "SHOWN_A_CARD", "SHOTS_ON_TARGET_P1", "SHOTS_ON_TARGET_P2"} {
		groups = append(groups, []string{typ})
	}
	cats := []any{}
	for _, types := range groups {
		rows, _, err := c.catalogueWithLimit(ctx, Object{"eventTypeIds": []string{"1"}, "competitionIds": []string{map[string]string{"epl": "10932509", "ucl": "228", "laliga": "117"}[sport]}, "marketTypeCodes": types, "marketStartTime": Object{"from": at.Format(time.RFC3339), "to": at.Add(domain.Horizon("epl")).Format(time.RFC3339)}}, 100)
		if err != nil {
			return nil, err
		}
		cats = append(cats, rows...)
	}
	if c.soccerCatalogues == nil {
		c.soccerCatalogues = map[string]detail{}
	}
	c.soccerCatalogues[sport] = detail{at, cats}
	return cats, nil
}
func parseEPLBetfairPlayer(f domain.Fixture, m, node Object, at time.Time) []domain.Quote {
	typ := str(obj(m["description"])["marketType"])
	stat, line := "goals", .5
	switch typ {
	case "TO_SCORE":
	case "TO_SCORE_2_OR_MORE":
		line = 1.5
	case "TO_SCORE_HATTRICK":
		line = 2.5
	case "SHOWN_A_CARD":
		stat = "card"
	case "SHOTS_ON_TARGET_P1":
		stat = "shots_on_target"
	case "SHOTS_ON_TARGET_P2":
		stat = "shots_on_target"
		line = 1.5
	default:
		return nil
	}
	names := map[string]string{}
	for _, x := range arr(m["runners"]) {
		r := obj(x)
		names[str(r["selectionId"])] = str(r["runnerName"])
	}
	out := []domain.Quote{}
	for _, x := range arr(node["runners"]) {
		r := obj(x)
		if obj(r["state"])["status"] != "ACTIVE" {
			continue
		}
		raw := names[str(r["selectionId"])]
		who := eplPlayerName(raw)
		if who == "" {
			continue
		}
		ref := str(m["marketId"]) + "|" + str(r["selectionId"]) + "|" + str(r["handicap"])
		q := total(f, "epl_player_"+stat, who, line, located(betfairLeg(r, ref, false, at), str(m["marketName"]), raw), located(betfairLeg(r, ref+"|lay", true, at), str(m["marketName"]), raw+" (lay)"), at)
		if pairOK(q) {
			out = append(out, q)
		}
	}
	return uniqueQuotes(out)
}
