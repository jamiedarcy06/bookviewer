package feeds

import (
	"bookviewer/internal/fair"
	"context"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"bookviewer/internal/transport"
	"github.com/coder/websocket"
)

var fourNow = time.Date(2026, 11, 7, 0, 0, 0, 0, time.UTC)

func fourOrder(kind string, odds, size float64, extra Object) Object {
	o := Object{"type": kind, "odds": odds, "sumUntaken": size}
	for k, v := range extra {
		o[k] = v
	}
	return o
}
func fourFixture(id string) Object {
	return Object{
		"id": id, "league": "NBA", "start": fourNow.Add(time.Hour).Format(time.RFC3339), "isMarketOpen": true,
		"participants":   []any{Object{"id": "home", "longName": "Los Angeles Clippers", "homeAway": "home"}, Object{"id": "away", "longName": "Miami Heat", "homeAway": "away"}},
		"homeMoneylines": []any{fourOrder("moneyline", 180, 982.83, Object{"participantID": "home"})},
		"awayMoneylines": []any{fourOrder("moneyline", -185, 154.16, Object{"participantID": "away"})},
		"homeSpreads":    []any{fourOrder("spread", 103, 728.49, Object{"participantID": "home", "spread": 4.5})},
		"awaySpreads":    []any{fourOrder("spread", -114, 430.78, Object{"participantID": "away", "spread": -4.5})},
		"over":           []any{fourOrder("total", -145, 459.67, Object{"OU": "over", "total": 230.5})},
		"under":          []any{fourOrder("total", 131, 325.97, Object{"OU": "under", "total": 230.5})},
	}
}
func sendFour(c *Fourcasters, kind string, p Object, at time.Time) {
	raw, _ := json.Marshal([]any{kind, p})
	c.applyMessage(raw, at)
}
func TestFourLadderTakerPrices(t *testing.T) {
	orders := []any{fourOrder("moneyline", -185, 154.16, nil), fourOrder("moneyline", -185, 31.93, nil), fourOrder("moneyline", -188, 1880, nil), fourOrder("moneyline", 300, 100, Object{"mockOrder": true}), fourOrder("moneyline", 400, 100, Object{"expiry": fourNow.Add(-time.Second).Format(time.RFC3339)}), fourOrder("moneyline", 500, .001, nil), fourOrder("moneyline", 12, 100, nil)}
	levels := fourLadder(orders, fourNow)
	if len(levels) != 2 || math.Abs(levels[0].Odds-(1+100./185)) > 1e-8 || levels[0].Stake != 186.09 {
		t.Fatal(levels)
	}
	if math.Abs(fair.Net("fourcasters", 2)-1.99) > 1e-12 {
		t.Fatal("commission")
	}
}
func TestFourBoardVerifiedSemantics(t *testing.T) {
	c := &Fourcasters{}
	c.applySnapshot("NBA", []any{fourFixture("g")}, fourNow.Add(-time.Second), fourNow)
	prop := Object{"id": "p", "parentGameID": "g", "eventName": "PELLE LARSSON (POINTS)", "over": []any{fourOrder("total", 102, 609.64, Object{"OU": "over", "total": 11.5})}, "under": []any{fourOrder("total", -115, 180.95, Object{"OU": "under", "total": 11.5})}}
	team := Object{"id": "tt", "parentGameID": "g", "eventName": "MIAMI HEAT (TEAM TOTAL POINTS)", "over": []any{fourOrder("total", 103, 50, Object{"OU": "over", "total": 119.5})}}
	c.applySnapshot("NBA-PROPS", []any{prop, team}, fourNow.Add(-time.Second), fourNow)
	f, quotes, ok := buildFourGame("nba", "g", c.games, c.slices, fourNow)
	if !ok || len(quotes) != 5 || f.TeamA != "LAC" {
		t.Fatal(f, quotes, ok)
	}
	for _, q := range quotes {
		if err := q.Validate(); err != nil {
			t.Fatal(err, q)
		}
		switch q.Market {
		case "match_winner":
			if q.Legs[1].Label != "Miami Heat" || q.Legs[1].Levels[0].Stake != 154.16 || math.Abs(q.Legs[1].Bid-(1-1/2.8)) > 1e-8 {
				t.Fatal(q)
			}
		case "nba_line":
			if *q.Line != 4.5 || q.Legs[0].Label != "Los Angeles Clippers +4.5" || q.Legs[0].Levels[0].Stake != 728.49 {
				t.Fatal(q)
			}
		case "nba_player_points":
			if q.Subject != "pelle larsson" || q.Legs[0].Label != "pelle larsson Over 11.5" {
				t.Fatal(q)
			}
		case "nba_team_total_points":
			if q.Subject != "MIA" || q.Legs[1].Odds != 0 || q.Legs[0].Levels[0].Stake != 50 {
				t.Fatal(q)
			}
		}
	}
}
func TestFourSliceReplacementAndSnapshotRace(t *testing.T) {
	c := &Fourcasters{}
	g := fourFixture("g")
	c.applySnapshot("NBA", []any{g}, fourNow.Add(-time.Second), fourNow)
	k := fourKey{"g", "total", "over", 230.5}
	sendFour(c, "orderUpdate", Object{"gameID": "g", "type": "total", "OU": "over", "total": 230.5, "sideOrders": []any{}}, fourNow.Add(time.Second))
	c.applySnapshot("NBA", []any{g}, fourNow, fourNow.Add(2*time.Second))
	if len(c.slices[k].Orders) != 0 {
		t.Fatal("stale snapshot resurrected cancelled orders")
	}
	c.applySnapshot("NBA", []any{g}, fourNow.Add(3*time.Second), fourNow.Add(4*time.Second))
	if len(c.slices[k].Orders) != 1 {
		t.Fatal("new snapshot not authoritative")
	}
	sendFour(c, "gameUpdate", Object{"id": "g", "messageType": "marketClosed"}, fourNow.Add(5*time.Second))
	c.applySnapshot("NBA", []any{g}, fourNow.Add(4*time.Second), fourNow.Add(6*time.Second))
	if _, _, ok := buildFourGame("nba", "g", c.games, c.slices, fourNow); ok {
		t.Fatal("stale snapshot reopened a closed game")
	}
	c.applySnapshot("NBA", []any{}, fourNow.Add(7*time.Second), fourNow.Add(8*time.Second))
	if len(c.games) != 0 || len(c.slices) != 0 {
		t.Fatal("removed game retained")
	}
}

func TestFourStartupDeltasSurviveFirstSnapshot(t *testing.T) {
	c := &Fourcasters{}
	c.init()
	sendFour(c, "orderUpdate", Object{"gameID": "g", "type": "total", "OU": "over", "total": 230.5, "sideOrders": []any{}}, fourNow.Add(time.Second))
	sendFour(c, "gameUpdate", Object{"id": "g", "messageType": "marketClosed"}, fourNow.Add(time.Second))
	c.applySnapshot("NBA", []any{fourFixture("g")}, fourNow, fourNow.Add(2*time.Second))
	if len(c.slices[fourKey{"g", "total", "over", 230.5}].Orders) != 0 {
		t.Fatal("startup cancellation lost")
	}
	if c.games["g"].Meta["participants"] == nil {
		t.Fatal("snapshot metadata lost")
	}
	if c.games["g"].Meta["isMarketOpen"] != false {
		t.Fatal("startup closure lost")
	}
}
func TestFourCollegeIdentityAndHorizon(t *testing.T) {
	for _, sport := range []string{"nba", "nfl", "ncaab", "ncaaf"} {
		g := fourFixture("g")
		names := map[string][2]string{"nba": {"Los Angeles Clippers", "Miami Heat"}, "nfl": {"Baltimore Ravens", "Kansas City Chiefs"}, "ncaab": {"Duke Blue Devils", "North Carolina Tar Heels"}, "ncaaf": {"Michigan Wolverines", "Ohio State Buckeyes"}}[sport]
		g["participants"] = []any{Object{"id": "home", "homeAway": "home", "longName": names[0]}, Object{"id": "away", "homeAway": "away", "longName": names[1]}}
		c := &Fourcasters{}
		c.applySnapshot(fourLeagues[sport][0], []any{g}, fourNow.Add(-time.Second), fourNow)
		if _, qs, ok := buildFourGame(sport, "g", c.games, c.slices, fourNow); !ok || len(qs) != 3 {
			t.Fatal(sport, ok, qs)
		}
		g["start"] = fourNow.Add(25 * time.Hour).Format(time.RFC3339)
		c.applySnapshot(fourLeagues[sport][0], []any{g}, fourNow.Add(time.Second), fourNow.Add(2*time.Second))
		if _, _, ok := buildFourGame(sport, "g", c.games, c.slices, fourNow); ok {
			t.Fatal("out of horizon", sport)
		}
	}
}
func TestFourSharedStreamCancellation(t *testing.T) {
	var connections atomic.Int32
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "test-only" {
			http.Error(w, "unauthorized", 401)
			return
		}
		conn, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer conn.CloseNow()
		connections.Add(1)
		_, raw, err := conn.Read(r.Context())
		if err != nil {
			return
		}
		var sub Object
		if json.Unmarshal(raw, &sub) != nil || len(arr(sub["leagueIDs"])) != 10 {
			t.Error("subscription", string(raw))
			return
		}
		payload, _ := json.Marshal([]any{"orderUpdate", Object{"gameID": "g", "type": "total", "OU": "over", "total": 230.5, "sideOrders": []any{}}})
		_ = conn.Write(r.Context(), websocket.MessageText, payload)
		_, _, _ = conn.Read(r.Context())
	}))
	defer server.Close()
	c := &Fourcasters{APIKey: "test-only", StreamURL: "ws" + strings.TrimPrefix(server.URL, "http")}
	c.applySnapshot("NBA", []any{fourFixture("g")}, fourNow.Add(-time.Second), fourNow)
	c.Start(ctx)
	deadline := time.Now().Add(3 * time.Second)
	for c.Status().Messages == 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if c.Status().Messages == 0 || connections.Load() != 1 {
		t.Fatal(c.Status(), connections.Load())
	}
	cancel()
	done := make(chan struct{})
	go func() { c.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("stream failed to stop")
	}
}
func TestFourFetchCachesUnchangedGames(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	now := time.Now().UTC()
	var requests atomic.Int32
	g1, g2 := fourFixture("g"), fourFixture("g2")
	g1["start"] = now.Add(time.Hour).Format(time.RFC3339)
	g2["start"] = g1["start"]
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "test-only" {
			t.Error("missing authorization")
		}
		requests.Add(1)
		games := []any{}
		if r.URL.Query().Get("league") == "NBA" {
			games = []any{g1, g2}
		}
		_ = json.NewEncoder(w).Encode(Object{"data": Object{"games": games}})
	}))
	defer server.Close()
	c := &Fourcasters{HTTP: HTTP{S: transport.New(ctx, time.Millisecond, nil)}, APIKey: "test-only", APIURL: server.URL}
	first, err := c.Fetch(ctx, "nba")
	if err != nil || len(first.Quotes) != 6 {
		t.Fatal(err, first)
	}
	old := c.states["nba"].Cache["g2"].Quotes
	_, err = c.Fetch(ctx, "nba")
	if err != nil || requests.Load() != 2 {
		t.Fatal(err, requests.Load())
	}
	if &old[0] != &c.states["nba"].Cache["g2"].Quotes[0] {
		t.Fatal("unmoved game rebuilt")
	}
	sendFour(c, "orderUpdate", Object{"gameID": "g", "type": "total", "OU": "over", "total": 230.5, "sideOrders": []any{}}, now.Add(time.Second))
	_, err = c.Fetch(ctx, "nba")
	if err != nil {
		t.Fatal(err)
	}
	if &old[0] != &c.states["nba"].Cache["g2"].Quotes[0] {
		t.Fatal("other game's update rebuilt unmoved game")
	}
}
