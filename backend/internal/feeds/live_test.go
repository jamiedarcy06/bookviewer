package feeds

import (
	"bookviewer/internal/transport"
	"context"
	"os"
	"testing"
	"time"
)

// Explicit opt-in only. These probes make bounded public read requests and
// inspect one game, rather than launching a second full polling application.
func TestLiveReadOnlyProbes(t *testing.T) {
	if os.Getenv("BOOKVIEWER_LIVE_TEST") != "1" {
		t.Skip("opt-in network audit")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	t.Run("pinnacle", func(t *testing.T) {
		h := HTTP{S: transport.New(ctx, time.Second, nil)}
		c := &Pinnacle{HTTP: h, APIKey: "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"}
		b, err := c.Fetch(ctx, "nba")
		if err != nil {
			t.Fatal(err)
		}
		t.Logf("NBA: %d canonical fixtures, %d markets", len(b.Fixtures), len(b.Quotes))
		for _, q := range b.Quotes {
			if err = q.Validate(); err != nil {
				t.Fatal(err)
			}
		}
		if len(b.Fixtures) > 0 && len(b.Quotes) == 0 {
			t.Fatal("fixtures without parsed markets")
		}
	})
	t.Run("polyus", func(t *testing.T) {
		h := HTTP{S: transport.New(ctx, time.Second, nil)}
		var body Object
		at, err := h.get(ctx, "https://gateway.polymarket.us/v2/leagues/nba/events?limit=100&offset=0", &body)
		if err != nil {
			t.Fatal(err)
		}
		for _, x := range arr(body["events"]) {
			e := obj(x)
			f, ok := polyFixture("nba", e)
			if !ok || !eligible(f, at) {
				continue
			}
			qs := parsePolyUS(f, arr(e["markets"]), at, true)
			t.Logf("%s v %s: %d moneylines", f.NameA, f.NameB, len(qs))
			if len(qs) == 0 {
				t.Fatal("unparsed listing moneyline")
			}
			var detail Object
			read, err := h.get(ctx, "https://gateway.polymarket.us/v1/events/slug/"+f.ID, &detail)
			if err != nil {
				t.Fatal(err)
			}
			qs = parsePolyUS(f, arr(obj(detail["event"])["markets"]), read, false)
			t.Logf("detail: %d mapped markets", len(qs))
			return
		}
		t.Log("no eligible NBA game in current 24h slate")
	})
	t.Run("kambi", func(t *testing.T) {
		h := HTTP{S: transport.New(ctx, time.Second, nil)}
		h.Headers = map[string]string{"Accept": "application/json, text/plain, */*", "Origin": "https://www.unibet.com.au", "Referer": "https://www.unibet.com.au/"}
		var body Object
		at, err := h.get(ctx, "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/listView/basketball.json?lang=en_AU&market=AU&channel_id=1&useCombined=true", &body)
		if err != nil {
			t.Fatal(err)
		}
		for _, x := range arr(body["events"]) {
			entry := obj(x)
			e := obj(entry["event"])
			path := arr(e["path"])
			if len(path) < 2 || str(obj(path[1])["name"]) != "NBA" {
				continue
			}
			f, ok := fixture("nba", str(e["id"]), str(e["homeName"]), str(e["awayName"]), stamp(e["start"]))
			if !ok || !eligible(f, at) {
				continue
			}
			var detail Object
			read, err := h.get(ctx, "https://ap.offering-api.kambicdn.com/offering/v2018/ubau/betoffer/event/"+f.ID+".json?lang=en_AU&market=AU&channel_id=1", &detail)
			if err != nil {
				t.Fatal(err)
			}
			qs := parseKambi(f, arr(detail["betOffers"]), read)
			t.Logf("%s v %s: %d markets from %d offers", f.NameA, f.NameB, len(qs), len(arr(detail["betOffers"])))
			if len(qs) == 0 {
				t.Fatal("no mapped markets")
			}
			return
		}
		t.Log("no eligible NBA fixture")
	})
}
