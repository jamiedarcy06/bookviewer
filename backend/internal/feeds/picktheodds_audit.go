package feeds

import (
	"context"
	"strconv"
	"strings"
	"time"
)

// AuditLeagueMetadata uses the production session's serialized, signed query
// path. It neither opens a second identity/socket nor changes subscription plans.
// The query is fixed: no arbitrary GraphQL or credential data is exposed.
func (c *PickTheOdds) AuditLeagueMetadata(ctx context.Context, league, game, hashes string) (any, error) {
	if game != "" {
		query := `query PTOGameAudit($league:LeagueEnum!,$game:Guid!) {categories:betCacheCategories(league:$league,gameId:$game)}`
		operation := "PTOGameAudit"
		vars := map[string]any{"league": league, "game": game}
		if hashes != "" {
			operation = "PTOMarketAudit"
			query = `query PTOMarketAudit($league:LeagueEnum!,$game:Guid!,$hashes:[Int]!) {betMarket(league:$league,gameId:$game,betMarketHashCode:$hashes) {hashCode conditions {teamId playerId overUnder betValue isTie marketType betValueMax isGameBet valueOne valueTwo} listings {siteId americanOdds maxWager additionalLevels {americanOdds liquidity}}}}`
			values := []int64{}
			for _, h := range strings.Split(hashes, ",") {
				value, err := strconv.ParseInt(h, 10, 32)
				if err != nil {
					return nil, err
				}
				values = append(values, value)
			}
			vars["hashes"] = values
		}
		d, err := c.Session.Query(ctx, operation, query, vars)
		if err != nil {
			return nil, err
		}
		return map[string]any{"queried_at": time.Now().UTC(), "league": league, "game": game, "hashes": hashes, "operation": operation, "data": d}, nil
	}
	if league != "" {
		const fixtures = `query PTOLeagueFixtures($league:LeagueEnum!,$r:InputGameRequestType) {games(league:$league,request:$r) {__typename ... on SoccerGameType {id startDateTime isCompleted isCancelled awayTeam {id name city} homeTeam {id name city}}}}`
		now := time.Now().UTC()
		request := map[string]any{"afterDateTime": now.Unix(), "beforeDateTime": now.Add(7 * 24 * time.Hour).Unix(), "orderBy": "ASC", "take": 100}
		d, err := c.Session.Query(ctx, "PTOLeagueFixtures", fixtures, map[string]any{"league": league, "r": request})
		if err != nil {
			return nil, err
		}
		return map[string]any{"queried_at": time.Now().UTC(), "league": league, "window_hours": 168, "limit": 100, "fixtures": d}, nil
	}
	const query = `query PTOLeagueAudit {
 leagues: __type(name:"LeagueEnum") {enumValues {name description}}
 requests: __type(name:"InputGameRequestType") {inputFields {name type {kind name ofType {kind name ofType {kind name}}}}}
 soccer: __type(name:"SoccerGameType") {fields {name type {kind name ofType {kind name}}}}
 roots: __schema {queryType {fields {name args {name type {kind name ofType {kind name ofType {kind name}}}} type {kind name ofType {kind name possibleTypes {name}} possibleTypes {name}}}}}
}`
	d, err := c.Session.Query(ctx, "PTOLeagueAudit", query, map[string]any{})
	if err != nil {
		return nil, err
	}
	return map[string]any{"queried_at": time.Now().UTC(), "metadata": d}, nil
}
