package feeds

import (
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"
)

// Opt-in catalog audit: compares the venue's actual published market types
// with the collector allowlist. Read-only; never writes session credentials.
func TestLiveNBAQuarterCatalogs(t *testing.T) {
	if os.Getenv("BOOKVIEWER_LIVE_TEST") != "1" {
		t.Skip("opt-in live read audit")
	}
	for _, name := range []string{"BETFAIR_APP_KEY", "BETFAIR_USERNAME", "BETFAIR_PASSWORD", "FOURCASTERS_API_KEY"} {
		if os.Getenv(name) != "" {
			continue
		}
		raw, _ := os.ReadFile("../../../.env")
		for _, line := range strings.Split(string(raw), "\n") {
			k, v, ok := strings.Cut(strings.TrimSpace(line), "=")
			if ok && k == name {
				t.Setenv(k, strings.Trim(strings.TrimSpace(v), "\"'"))
			}
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 80*time.Second)
	defer cancel()
	h := HTTP{S: transport.New(ctx, time.Second, nil)}
	t.Run("betfair", func(t *testing.T) {
		c := &Betfair{HTTP: h, AppKey: os.Getenv("BETFAIR_APP_KEY"), Username: os.Getenv("BETFAIR_USERNAME"), Password: os.Getenv("BETFAIR_PASSWORD")}
		if c.AppKey == "" {
			t.Skip("not configured")
		}
		cats, _, err := c.catalogue(ctx, Object{"eventTypeIds": []string{"7522"}, "marketTypeCodes": []string{"MATCH_ODDS"}, "marketStartTime": Object{"from": time.Now().UTC().Format(time.RFC3339), "to": time.Now().UTC().Add(24 * time.Hour).Format(time.RFC3339)}})
		if err != nil {
			t.Fatal(err)
		}
		for _, x := range cats {
			m := obj(x)
			if obj(m["competition"])["name"] != "NBA" {
				continue
			}
			ms, _, err := c.catalogue(ctx, Object{"eventIds": []string{str(obj(m["event"])["id"])}})
			if err != nil {
				t.Fatal(err)
			}
			types := map[string]int{}
			for _, x := range ms {
				types[str(obj(obj(x)["description"])["marketType"])]++
			}
			t.Log(str(obj(m["event"])["name"]), types)
		}
	})
	t.Run("fourcasters", func(t *testing.T) {
		key := os.Getenv("FOURCASTERS_API_KEY")
		if key == "" {
			t.Skip("not configured")
		}
		for _, league := range []string{"NBA", "NBA-PROPS"} {
			var body Object
			_, err := h.S.JSON(ctx, "https://api.4casters.io/exchange/v2/getOrderbook?league="+league, map[string]string{"Authorization": key}, "board", 0, &body)
			if err != nil {
				t.Fatal(err)
			}
			games := arr(obj(body["data"])["games"])
			counts := map[string]int{}
			metas := []any{}
			for _, x := range games {
				g := obj(x)
				counts[str(g["periodName"])]++
				metas = append(metas, fourMeta(g))
			}
			raw, _ := json.Marshal(metas)
			if err := os.WriteFile("../../../reports/nba_quarter_audit/fourcasters_"+league+"_meta.json", raw, 0644); err != nil {
				t.Fatal(err)
			}
			t.Log(league, "games", len(games), "periods", counts)
		}
	})
}

func TestLiveTABNBAQuarterCatalog(t *testing.T) {
	if os.Getenv("BOOKVIEWER_LIVE_TEST") != "1" {
		t.Skip("opt-in live read audit")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	h := HTTP{S: transport.New(ctx, time.Second, nil), Headers: TABHeaders()}
	if err := h.S.UseBrowserTLS(); err != nil {
		t.Fatal(err)
	}
	c := &TAB{HTTP: h}
	root := "https://api.beta.tab.com.au/v1/tab-info-service/sports/Basketball/competitions/NBA/matches"
	var listing Object
	at, err := c.get(ctx, root+"?jurisdiction=NSW", &listing)
	if err != nil {
		t.Fatal(err)
	}
	for _, x := range arr(listing["matches"]) {
		e := obj(x)
		start := stamp(e["startTime"])
		if !start.After(at) || start.After(at.Add(24*time.Hour)) {
			continue
		}
		var card Object
		if _, err := c.get(ctx, root+"/"+url.PathEscape(str(e["name"]))+"?jurisdiction=NSW", &card); err != nil {
			t.Fatal(err)
		}
		names := map[string]bool{}
		for _, x := range arr(card["markets"]) {
			name := str(obj(x)["betOption"])
			if strings.Contains(strings.ToLower(name), "quarter") || strings.Contains(strings.ToLower(name), "qtr") {
				names[name] = true
			}
		}
		t.Log(e["name"], "published quarter headings:", names)
	}
}

func TestLivePointsBetNBAQuarterCatalog(t *testing.T) {
	if os.Getenv("BOOKVIEWER_LIVE_TEST") != "1" {
		t.Skip("opt-in live read audit")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	h := HTTP{S: transport.New(ctx, time.Second, nil), Headers: map[string]string{"Accept": "application/json, text/plain, */*", "Origin": "https://pointsbet.com.au", "Referer": "https://pointsbet.com.au/"}}
	if err := h.S.UseBrowserTLS(); err != nil {
		t.Fatal(err)
	}
	c := &PointsBet{HTTP: h}
	b, err := c.Fetch(ctx, "nba")
	if err != nil {
		t.Fatal(err)
	}
	if len(b.Fixtures) == 0 {
		t.Skip("empty NBA slate")
	}
	var card Object
	if _, err := h.get(ctx, pointsbetAPI+"/api/mes/v3/events/"+url.PathEscape(b.Fixtures[0].ID), &card); err != nil {
		t.Fatal(err)
	}
	names := map[string]bool{}
	for _, x := range arr(card["fixedOddsMarkets"]) {
		name := str(obj(x)["eventClass"])
		if strings.Contains(strings.ToLower(name), "quarter") {
			names[name] = true
		}
	}
	t.Log(b.Fixtures[0].NameA, b.Fixtures[0].NameB, names)
}
