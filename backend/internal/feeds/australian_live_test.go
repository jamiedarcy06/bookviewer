package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// A bounded NBA read, one card per new sportsbook. Set the capture flag only
// deliberately: parser expectations below remain hand-written assertions.
func TestLiveAustralian(t *testing.T) {
	if os.Getenv("BOOKVIEWER_LIVE_TEST") != "1" {
		t.Skip("opt-in live read audit")
	}
	sport := os.Getenv("BOOKVIEWER_LIVE_SPORT")
	if sport == "" {
		sport = "nba"
	}
	for _, venue := range []string{"ladbrokes", "tab", "pointsbet", "betr", "betfair"} {
		t.Run(venue, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 80*time.Second)
			defer cancel()
			h := HTTP{S: transport.New(ctx, time.Second, nil)}
			var card Object
			var f domain.Fixture
			var at time.Time
			var err error
			var qs []domain.Quote
			switch venue {
			case "pointsbet":
				if err = h.S.UseBrowserTLS(); err != nil {
					t.Fatal(err)
				}
				h.Headers = map[string]string{"Accept": "application/json, text/plain, */*", "Origin": "https://pointsbet.com.au", "Referer": "https://pointsbet.com.au/"}
				c := &PointsBet{HTTP: h}
				var batch domain.Batch
				batch, err = c.Fetch(ctx, sport)
				at, qs = batch.At, batch.Quotes
				if len(batch.Fixtures) > 0 {
					f = batch.Fixtures[0]
				}
			case "ladbrokes":
				h.Headers = map[string]string{"Content-Type": "application/json"}
				c := &Ladbrokes{HTTP: h}
				var listing Object
				listing, at, err = c.listing(ctx, sport)

				if err != nil {
					break
				}
				for _, lx := range arr(obj(obj(listing["upcomingEvents"])["leagues"])["nodes"]) {
					lg := obj(lx)

					if !ladbrokesLeague(sport, str(lg["name"])) {
						continue
					}
					for _, ex := range arr(obj(lg["events"])["nodes"]) {
						e := obj(ex)

						names := []string{}
						for _, tx := range arr(e["teams"]) {
							names = append(names, str(obj(tx)["name"]))
						}
						if len(names) != 2 {
							continue
						}
						candidate, ok := fixture(sport, strings.TrimPrefix(str(e["id"]), "SportingEvent:"), names[0], names[1], stamp(e["advertisedStart"]))
						if ok && eligible(candidate, at) {
							f = candidate
							break
						}
					}
				}
				if f.ID != "" {
					at, err = h.get(ctx, "https://api.ladbrokes.com.au/v2/sport/EventCard?id="+url.QueryEscape(f.ID), &card)
					qs = parseLadbrokes(f, card, at)
				}
			case "tab":
				if err = h.S.UseBrowserTLS(); err != nil {
					t.Fatal(err)
				}
				h.Headers = TABHeaders()
				tabClient := &TAB{HTTP: h}
				slug := "Basketball"
				if auFamily(sport) == "football" {
					slug = "American Football"
				}
				root := "https://api.beta.tab.com.au/v1/tab-info-service/sports/" + url.PathEscape(slug) + "/competitions/" + url.PathEscape(map[string]string{"nba": "NBA", "nfl": "NFL", "ncaab": "NCAA Basketball", "ncaaf": "College Football"}[sport]) + "/matches"
				var listing Object
				at, err = tabClient.get(ctx, root+"?jurisdiction=NSW", &listing)
				if err != nil {
					break
				}
				for _, x := range arr(listing["matches"]) {
					e := obj(x)
					start := stamp(e["startTime"])
					if !start.After(at) || start.After(at.Add(24*time.Hour)) {
						continue
					}
					at, err = tabClient.get(ctx, root+"/"+url.PathEscape(str(e["name"]))+"?jurisdiction=NSW", &card)
					if err == nil {
						f, _ = tabFixture(sport, card)
						qs = parseTAB(f, card, at)
					}
					break
				}
			case "betr":
				h.S.UseHTTP1()
				h.Headers = map[string]string{"Content-Type": "application/json", "Origin": "https://www.betr.com.au", "Referer": "https://www.betr.com.au/"}
				var listing Object
				typ := "107"
				if auFamily(sport) == "football" {
					typ = "108"
				}
				at, err = h.get(ctx, betrRoot+"MasterCategory?EventTypeId="+typ+"&WithLevelledMarkets=true", &listing)
				if err != nil {
					break
				}
			outer:
				for _, rx := range arr(listing["MasterCategories"]) {
					for _, cx := range arr(obj(rx)["Categories"]) {
						cat := obj(cx)
						if !betrCategory(sport, str(cat["CategoryName"])) {
							continue
						}
						for _, ex := range arr(cat["MasterEvents"]) {
							e := obj(ex)
							parts := strings.SplitN(str(e["MasterEventName"]), " @ ", 2)
							if len(parts) != 2 {
								continue
							}
							candidate, ok := fixture(sport, str(e["MasterEventId"]), parts[0], parts[1], stamp(e["MinAdvertisedStartTime"]))
							if !ok || !eligible(candidate, at) {
								continue
							}
							f = candidate
							at, err = h.get(ctx, betrRoot+"MasterEvent?MasterEventId="+url.QueryEscape(f.ID), &card)
							qs = parseBetr(f, card, at)
							break outer
						}
					}
				}
			case "betfair":
				// Load only the three named credential fields; never print configuration.
				for _, path := range []string{"../../../.env"} {
					raw, _ := os.ReadFile(path)
					for _, line := range strings.Split(string(raw), "\n") {
						key, value, ok := strings.Cut(strings.TrimSpace(line), "=")
						if ok && strings.HasPrefix(key, "BETFAIR_") && os.Getenv(key) == "" {
							t.Setenv(key, strings.Trim(strings.TrimSpace(value), "\"'"))
						}
					}
				}
				c := &Betfair{HTTP: h, AppKey: os.Getenv("BETFAIR_APP_KEY"), Username: os.Getenv("BETFAIR_USERNAME"), Password: os.Getenv("BETFAIR_PASSWORD")}
				if c.AppKey == "" || c.Username == "" || c.Password == "" {
					t.Skip("Betfair credentials unavailable")
				}
				var batch domain.Batch
				batch, err = c.Fetch(ctx, sport)
				at = batch.At
				qs = batch.Quotes
				if len(batch.Fixtures) > 0 {
					f = batch.Fixtures[0]
				}
			}
			if err != nil {
				t.Fatal(err)
			}
			if f.ID == "" {
				t.Logf("no eligible %s fixture", sport)
				return
			}
			if len(qs) == 0 {
				t.Fatal("eligible fixture without mapped markets")
			}
			keys := map[string]int{}
			for _, q := range qs {
				if err := q.Validate(); err != nil {
					t.Fatal(err)
				}
				keys[q.Market]++
			}
			t.Logf("%s v %s: %d markets %v", f.NameA, f.NameB, len(qs), keys)
			if card != nil && os.Getenv("BOOKVIEWER_CAPTURE_AU") == "1" {
				data, _ := json.MarshalIndent(Object{"fixture": f, "at": at, "card": card}, "", "  ")
				if err := os.MkdirAll("testdata/australian", 0755); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join("testdata/australian", fmt.Sprintf("%s_%s.json", venue, sport)), data, 0644); err != nil {
					t.Fatal(err)
				}
			}
		})
	}
}
