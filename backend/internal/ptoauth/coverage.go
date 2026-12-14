package ptoauth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"
)

// Coverage probes use one schema-supported root on one socket. They never
// increase connection capacity or retry a rejected operation.
type CoverageResult struct {
	Mode            string            `json:"mode"`
	Frames          int               `json:"frames"`
	Rows            int               `json:"rows_received"`
	MaxSnapshotRows int               `json:"max_snapshot_rows"`
	Games           map[string]int    `json:"games"`
	Categories      map[string]int    `json:"categories"`
	Leagues         map[string]int    `json:"leagues"`
	Books           map[string]int    `json:"books"`
	DistinctRows    int               `json:"distinct_rows"`
	Samples         []json.RawMessage `json:"samples,omitempty"`
}

type coverageOperation struct {
	query     string
	variables map[string]any
	root      string
	result    CoverageResult
	seen      map[string]bool
}

func newCoverage(mode string) (*coverageOperation, error) {
	c := &coverageOperation{variables: map[string]any{}, seen: map[string]bool{}, result: CoverageResult{Mode: mode, Games: map[string]int{}, Categories: map[string]int{}, Leagues: map[string]int{}, Books: map[string]int{}}}
	switch mode {
	case "legacy-global", "legacy-game", "legacy-control":
		// request is nullable in the live schema; omit the entire argument,
		// rather than inventing an ALL enum or invalid empty game ID.
		c.root = "betCache"
		c.query = `subscription CoverageProbe {betCache {gameId hashCode marketType conditions {teamId playerId overUnder betValue marketType valueOne valueTwo} listings {siteId americanOdds maxWager}}}`
		if mode == "legacy-game" || mode == "legacy-control" {
			c.query = `subscription CoverageProbe($request:InputBetCacheSubscriptionRequestType) {betCache(request:$request) {gameId hashCode marketType conditions {teamId playerId overUnder betValue marketType valueOne valueTwo} listings {siteId americanOdds maxWager}}}`
			c.variables["request"] = map[string]any{"league": "NBA", "gameId": "01a0bc95-8651-71dc-92df-a14feb18e841", "betMarketType": "NOT_SPECIFIED"}
			if mode == "legacy-control" {
				c.variables["request"].(map[string]any)["betMarketType"] = "PLAYER_PROP_THREE_POINTER"
			}
		}
	case "delta-game":
		c.root = "bcd"
		c.query = `subscription CoverageProbe($r:InputBetCacheDeltasRequestType!) {bcd(r:$r) {e v b f r m {h c {t tm pl ou bv bx it ig v1 v2} l {s o mw al {o lq}}} u {h l {s o mw al {o lq}} x}}}`
		c.variables["r"] = map[string]any{"l": "NBA", "g": "01a0bc95-8651-71dc-92df-a14feb18e841", "t": "NOT_SPECIFIED"}
	case "legacy-pair":
		// A bounded two-field test checks whether this server supports a
		// nonstandard multi-root subscription. Standard GraphQL rejects it.
		c.root = "betCache"
		c.query = `subscription CoverageProbe($a:InputBetCacheSubscriptionRequestType,$b:InputBetCacheSubscriptionRequestType) {
 betCache(request:$a) {gameId hashCode marketType listings {siteId americanOdds}}
 points:betCache(request:$b) {gameId hashCode marketType listings {siteId americanOdds}}
}`
		c.variables["a"] = map[string]any{"league": "NBA", "gameId": "01a0bc95-8651-71dc-92df-a14feb18e841", "betMarketType": "PLAYER_PROP_THREE_POINTER"}
		c.variables["b"] = map[string]any{"league": "NBA", "gameId": "01a0bc95-8651-71dc-92df-a14feb18e841", "betMarketType": "PLAYER_PROP_POINTS"}
	case "lowholds", "expectedvalues", "arbitrages":
		c.root = mode
		c.query = `subscription CoverageProbe($filters:[InputFilterBaseRequestType]) {` + mode + `(filters:$filters) {id gameId league betMarketId playerId teamIds americanOdds betMarketSiteIds betValues overOrUnder betMarketHashCodes maxWagers rOI valueOne valueTwo}}`
		c.variables["filters"] = []any{map[string]any{"requestData": map[string]any{"leagues": []string{"NBA", "NFL"}, "futureHours": 24, "take": 100}}}
	default:
		return nil, errors.New("unknown coverage mode")
	}
	return c, nil
}

func (s *Signer) StreamCoverage(ctx context.Context, state *NativeState, ticket, mode string, duration time.Duration) (StreamResult, error) {
	if duration < 10*time.Second || duration > 120*time.Second {
		return StreamResult{}, errors.New("coverage duration must be 10-120 seconds")
	}
	c, err := newCoverage(mode)
	if err != nil {
		return StreamResult{}, err
	}
	return s.streamProbe(ctx, state, ticket, duration, nil, c)
}

func (c *coverageOperation) record(data map[string]json.RawMessage) error {
	raw, ok := data[c.root]
	if !ok || string(raw) == "null" {
		return errors.New("coverage root missing or null")
	}
	var rows []json.RawMessage
	if c.root == "bcd" {
		var frame struct {
			Markets []struct {
				Hash       int `json:"h"`
				Conditions []struct {
					Type json.RawMessage `json:"t"`
				} `json:"c"`
			} `json:"m"`
		}
		if json.Unmarshal(raw, &frame) != nil {
			return errors.New("invalid coverage delta frame")
		}
		for _, m := range frame.Markets {
			category := ""
			if len(m.Conditions) > 0 {
				category = string(m.Conditions[0].Type)
			}
			b, _ := json.Marshal(map[string]any{"hashCode": m.Hash, "gameId": "01a0bc95-8651-71dc-92df-a14feb18e841", "marketType": category})
			rows = append(rows, b)
		}
	} else {
		if json.Unmarshal(raw, &rows) != nil {
			return errors.New("invalid coverage rows")
		}
		if c.result.Mode == "legacy-pair" {
			var extra []json.RawMessage
			if json.Unmarshal(data["points"], &extra) != nil {
				return errors.New("second subscription root missing")
			}
			rows = append(rows, extra...)
		}
	}
	c.result.Frames++
	c.result.Rows += len(rows)
	if len(rows) > c.result.MaxSnapshotRows {
		c.result.MaxSnapshotRows = len(rows)
	}
	for _, raw := range rows {
		var r struct {
			ID       json.RawMessage `json:"id"`
			Hash     int             `json:"hashCode"`
			Game     string          `json:"gameId"`
			League   string          `json:"league"`
			Market   string          `json:"marketType"`
			Category string          `json:"betMarketId"`
			Books    []string        `json:"betMarketSiteIds"`
			Listings []struct {
				Site json.RawMessage `json:"siteId"`
			} `json:"listings"`
		}
		if json.Unmarshal(raw, &r) != nil {
			return errors.New("invalid coverage row")
		}
		key := r.Game + ":" + string(r.ID)
		if len(r.ID) == 0 {
			key = fmt.Sprintf("%s:%d", r.Game, r.Hash)
		}
		if c.seen[key] {
			continue
		}
		c.seen[key] = true
		c.result.DistinctRows++
		c.result.Games[r.Game]++
		if r.Category == "" {
			r.Category = r.Market
		}
		c.result.Categories[r.Category]++
		if r.League != "" {
			c.result.Leagues[r.League]++
		}
		for _, b := range r.Books {
			c.result.Books[b]++
		}
		for _, b := range r.Listings {
			c.result.Books[string(b.Site)]++
		}
		if len(c.result.Samples) < 3 {
			c.result.Samples = append(c.result.Samples, raw)
		}
	}
	return nil
}
