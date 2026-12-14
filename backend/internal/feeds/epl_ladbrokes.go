package feeds

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"time"
)

// Dedicated UK/Ireland region route: SportingCategoryScreen is capped across ALL
// soccer leagues and can omit EPL entirely even when its games are priced.
func (l *Ladbrokes) listingEPL(ctx context.Context, sport string) (Object, time.Time, error) {
	hash := "8919200a27627a7cde31161b41183e36f7d49e5ea23a652a8e54dfa47a638678"
	region, leagueName := "uk-ireland", "English Premier League"
	if sport == "ucl" {
		region, leagueName = "uefa", "UEFA Champions League"
	} else if sport == "laliga" {
		region, leagueName = "spain", "Spanish La Liga"
	}
	vars, _ := json.Marshal(Object{"category": "SOCCER", "regionSlug": region, "statuses": []string{"OPEN"}, "includeLeagues": true, "includeUpcomingEvents": true, "upcomingEventsCount": 1000, "upcomingEventsGroupBy": "LEAGUE", "includeRegions": false})
	for attempt := 0; attempt < 2; attempt++ {
		ext, _ := json.Marshal(Object{"persistedQuery": Object{"version": 1, "sha256Hash": hash}})
		params := url.Values{"operationName": {"SportingRegionScreen"}, "variables": {string(vars)}, "extensions": {string(ext)}}
		var body Object
		at, err := l.gql(ctx, params, &body)
		if err != nil {
			return nil, at, err
		}
		if len(arr(body["errors"])) == 0 && body["data"] != nil {
			events := []any{}
			seen := map[string]bool{}
			var walk func(any)
			walk = func(v any) {
				switch x := v.(type) {
				case map[string]any:
					if x["teams"] != nil && x["advertisedStart"] != nil && str(x["id"]) != "" {
						if !seen[str(x["id"])] {
							seen[str(x["id"])] = true
							events = append(events, x)
						}
						return
					}
					for _, z := range x {
						walk(z)
					}
				case []any:
					for _, z := range x {
						walk(z)
					}
				}
			}
			for _, lx := range arr(obj(obj(obj(body["data"])["upcomingEvents"])["leagues"])["nodes"]) {
				league := obj(lx)
				if league["name"] == leagueName || (sport == "epl" && league["name"] == "Premier League") {
					walk(league["events"])
				}
			}
			return Object{"upcomingEvents": Object{"leagues": Object{"nodes": []any{Object{"name": leagueName, "events": Object{"nodes": events}}}}}}, at, nil
		}
		if attempt == 1 {
			return nil, at, fmt.Errorf("Ladbrokes EPL operation rejected")
		}
		// Use the same operation manifest as the existing category collector.
		var page string
		var rawBody []byte
		read := func(path string) (string, error) {
			req, err := http.NewRequestWithContext(ctx, "GET", path, nil)
			if err != nil {
				return "", err
			}
			rawBody, _, err = l.S.Do(ctx, req, "board", 0)
			return string(rawBody), err
		}
		page, err = read("https://www.ladbrokes.com.au/sports/soccer")
		if err != nil {
			return nil, at, err
		}
		hit := ladsBundle.FindStringSubmatch(page)
		if len(hit) < 2 {
			return nil, at, fmt.Errorf("Ladbrokes operation manifest missing")
		}
		page, err = read("https://www.ladbrokes.com.au" + hit[1])
		if err != nil {
			return nil, at, err
		}
		hit = ladsOp("SportingRegionScreen").FindStringSubmatch(page)
		if len(hit) < 2 {
			return nil, at, fmt.Errorf("EPL operation missing")
		}
		hash = hit[1]
	}
	return nil, time.Time{}, fmt.Errorf("EPL operation unavailable")
}
