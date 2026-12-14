package feeds

import (
	"bookviewer/internal/fair"
	"bookviewer/internal/identity"
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// Schema-shaped fixtures from the official v4 examples, not live captures.
func prophetTestEvent(sport string, now time.Time) Object {
	names := map[string][2]string{"nba": {"Los Angeles Lakers", "Boston Celtics"}, "nfl": {"New York Jets", "New England Patriots"}, "ncaab": {"Miami (OH)", "Miami (FL)"}, "ncaaf": {"Michigan", "Michigan State"}}[sport]
	return Object{"event_id": "101", "tournament_name": strings.ToUpper(sport), "scheduled": now.Add(time.Hour).Format(time.RFC3339), "status": "not_started", "competitors": []any{Object{"id": "1", "name": names[0], "side": "home"}, Object{"id": "2", "name": names[1], "side": "away"}}}
}
func prophetTestSelection(team, name, ref string, strike any, price, qty float64) Object {
	return Object{"competitor_id": team, "name": name, "strike_id": ref, "strike": strike, "price": price, "quantity": qty}
}
func prophetTestMarket(kind string, selections ...Object) Object {
	groups := []any{}
	for _, s := range selections {
		groups = append(groups, []any{s})
	}
	return Object{"id": "555", "type": kind, "sub_type": kind, "name": map[string]string{"moneyline": "Moneyline", "spread": "Spread", "total": "Total Points"}[kind], "category_name": "Game Lines", "selections": groups}
}

func TestProphetCanonicalSidesAndLadders(t *testing.T) {
	now := time.Now().UTC()
	for _, sport := range []string{"nba", "nfl", "ncaab", "ncaaf"} {
		t.Run(sport, func(t *testing.T) {
			e := prophetTestEvent(sport, now)
			f, reason := prophetFixture(sport, e, now)
			if reason != "" {
				t.Fatal(reason)
			}
			cs := arr(e["competitors"])
			a, b := str(obj(cs[0])["name"]), str(obj(cs[1])["name"])
			m := prophetTestMarket("spread", prophetTestSelection("1", a, "a", -3.5, -110, 100), prophetTestSelection("2", b, "b", 3.5, 105, 50))
			qs, reason := parseProphetMarket(f, e, m, now)
			if reason != "" || len(qs) != 1 {
				t.Fatalf("%s %+v", reason, qs)
			}
			q := qs[0]
			want := -3.5
			ref := "a"
			if f.TeamA != identity.Resolve(sport, a) {
				want = 3.5
				ref = "b"
			}
			if *q.Line != want || q.Legs[0].Ref != ref || q.Market != sport+"_line" || !q.EVEligible {
				t.Fatalf("orientation %+v fixture %+v", q, f)
			}
			if err := q.Validate(); err != nil {
				t.Fatal(err)
			}
			// Swap listing order and selection groups: canonical economics must stay.
			e["competitors"] = []any{cs[1], cs[0]}
			groups := arr(m["selections"])
			m["selections"] = []any{groups[1], groups[0]}
			other, why := parseProphetMarket(f, e, m, now)
			x, _ := json.Marshal(qs)
			y, _ := json.Marshal(other)
			if why != "" || string(x) != string(y) {
				t.Fatal("listing order changed alignment", why)
			}
		})
	}
	e := prophetTestEvent("nfl", now)
	f, _ := prophetFixture("nfl", e, now)
	o := prophetTestSelection("", "Over", "over", 44.5, -110, 200)
	u := prophetTestSelection("", "Under", "under", 44.5, -105, 90)
	m := prophetTestMarket("total", o, u)
	groups := arr(m["selections"])
	m["selections"] = []any{[]any{prophetTestSelection("", "Over", "over", 44.5, -120, 30), o}, groups[1]}
	qs, why := parseProphetMarket(f, e, m, now)
	if why != "" || len(qs) != 1 || len(qs[0].Legs[0].Levels) != 2 || qs[0].Legs[0].Levels[0].Stake != 200 || !sameLine(qs[0].Legs[0].Odds, american(-110)) {
		t.Fatalf("ladder: %s %+v", why, qs)
	}
	if !sameLine(qs[0].Legs[0].Bid, 1-1/american(-105)) {
		t.Fatal("synthetic complement bid", qs)
	}
}

func TestProphetRejectsUnsafeMatching(t *testing.T) {
	now := time.Now().UTC()
	e := prophetTestEvent("nfl", now)
	f, _ := prophetFixture("nfl", e, now)
	base := func() Object {
		return prophetTestMarket("spread", prophetTestSelection("1", "New York Jets", "a", -3.5, -110, 20), prophetTestSelection("2", "New England Patriots", "b", 3.5, -110, 30))
	}
	cases := map[string]func(Object){
		"period":             func(m Object) { m["category_name"] = "1st Half" },
		"player":             func(m Object) { m["player_id"] = 17.0 },
		"team total":         func(m Object) { m["sub_type"] = "team_total" },
		"three-way":          func(m Object) { m["type"] = "moneyline_3_way" },
		"suspended":          func(m Object) { m["status"] = "suspended" },
		"bad number":         func(m Object) { obj(arr(arr(m["selections"])[0])[0])["strike"] = "0bad" },
		"wrong competitor":   func(m Object) { obj(arr(arr(m["selections"])[0])[0])["competitor_id"] = "2" },
		"unknown competitor": func(m Object) { obj(arr(arr(m["selections"])[0])[0])["competitor_id"] = "999" },
		"unknown team": func(m Object) {
			s := obj(arr(arr(m["selections"])[0])[0])
			delete(s, "competitor_id")
			s["name"] = "New York"
		},
		"wrong sign":    func(m Object) { obj(arr(arr(m["selections"])[1])[0])["strike"] = -3.5 },
		"flat v2":       func(m Object) { m["selections"] = arr(arr(m["selections"])[0]) },
		"no instrument": func(m Object) { delete(obj(arr(arr(m["selections"])[0])[0]), "strike_id") },
	}
	for name, mutate := range cases {
		t.Run(name, func(t *testing.T) {
			m := base()
			mutate(m)
			qs, _ := parseProphetMarket(f, e, m, now)
			if len(qs) != 0 {
				t.Fatalf("unsafe quote %+v", qs)
			}
		})
	}
	for _, status := range []string{"live", "ended", "postponed", "suspended", ""} {
		e["status"] = status
		if _, why := prophetFixture("nfl", e, now); why == "" {
			t.Fatal("accepted status", status)
		}
	}
	e = prophetTestEvent("ncaab", now)
	obj(arr(e["competitors"])[0])["name"] = "Kansas Wesleyan Coyotes"
	if _, why := prophetFixture("ncaab", e, now); why == "" {
		t.Fatal("accepted non-D1 opponent")
	}
	for _, name := range []string{"WNBA", "NCAA Women", "NCAA Women's Basketball", "NFL Preseason", "NBA G League"} {
		if prophetLeague(name) != "" {
			t.Fatal("unsafe league", name)
		}
	}
}

func TestProphetZeroDepthAndAlternateLines(t *testing.T) {
	now := time.Now().UTC()
	e := prophetTestEvent("nfl", now)
	f, _ := prophetFixture("nfl", e, now)
	m := prophetTestMarket("total", prophetTestSelection("", "Over", "a", 44.5, 120, 0), prophetTestSelection("", "Under", "b", 44.5, -130, 30))
	qs, why := parseProphetMarket(f, e, m, now)
	if why != "" || len(qs) != 1 || qs[0].Legs[0].Odds != 0 || qs[0].Legs[0].Ask != 0 {
		t.Fatal("zero quantity is not executable", qs, why)
	}
	child := prophetTestMarket("total", prophetTestSelection("", "Over", "c", 45.0, 100, 20), prophetTestSelection("", "Under", "d", 45.0, -110, 30))
	m["market_strikes"] = []any{child}
	qs, why = parseProphetMarket(f, e, m, now)
	if why != "" || len(qs) != 2 || *qs[1].Line != 45 || qs[1].EVEligible {
		t.Fatal("integer alternate must be display-only", qs, why)
	}
	if fair.Default().Bettable["prophetx"] {
		t.Fatal("unknown account fees must not produce executable EV")
	}
}

func TestProphetTransportAuthAndIncompleteSnapshots(t *testing.T) {
	for _, affiliate := range []bool{false, true} {
		t.Run(fmt.Sprint(affiliate), func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			now := time.Now().UTC()
			e := prophetTestEvent("nfl", now)
			var logins atomic.Int32
			missing := false
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				if r.URL.Path == "/auth/login" {
					if r.Method != "POST" {
						t.Error("login method")
					}
					logins.Add(1)
					fmt.Fprintf(w, `{"data":{"access_token":"session","access_expire_time":%d}}`, now.Add(time.Hour).Unix())
					return
				}
				want := "Bearer session"
				api := "mm"
				if affiliate {
					want = "affiliate-key"
					api = "affiliate"
				}
				if r.Header.Get("Authorization") != want || r.Method != "GET" {
					t.Error("incorrect data auth or method")
				}
				switch r.URL.Path {
				case "/" + api + "/get_sport_events":
					json.NewEncoder(w).Encode(Object{"data": Object{"sport_events": []any{e}}})
				case "/v4/" + api + "/get_multiple_markets":
					if r.URL.Query().Get("event_ids") != "101" {
						t.Error("wrong event filter")
					}
					if missing {
						fmt.Fprint(w, `{"data":{}}`)
						return
					}
					m := prophetTestMarket("moneyline", prophetTestSelection("1", "New York Jets", "a", nil, 120, 100), prophetTestSelection("2", "New England Patriots", "b", nil, -130, 90))
					json.NewEncoder(w).Encode(Object{"data": Object{"101": []any{m}}})
				default:
					t.Errorf("unexpected endpoint %s", r.URL.Path)
					w.WriteHeader(404)
				}
			}))
			defer server.Close()
			c := &ProphetX{HTTP: HTTP{S: transport.New(ctx, time.Millisecond, nil)}, BaseURL: server.URL, AccessKey: "access", SecretKey: "secret"}
			if affiliate {
				c.APIKey = "affiliate-key"
			}
			for i := 0; i < 2; i++ {
				b, err := c.Fetch(ctx, "nfl")
				if err != nil || len(b.Quotes) != 1 || len(b.Fixtures) != 1 {
					t.Fatalf("fetch %+v %v", b, err)
				}
			}
			want := int32(1)
			if affiliate {
				want = 0
			}
			if logins.Load() != want {
				t.Fatal("login not shared", logins.Load())
			}
			missing = true
			if _, err := c.Fetch(ctx, "nfl"); err == nil {
				t.Fatal("silently accepted truncated snapshot")
			}
		})
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	c := &ProphetX{}
	if _, err := c.Fetch(ctx, "nfl"); err == nil {
		t.Fatal("missing credentials not reported")
	}
	if _, err := prophetMarkets([]any{Object{"name": "bad"}}); err == nil {
		t.Fatal("flat markets must identify their fixture")
	}
}
