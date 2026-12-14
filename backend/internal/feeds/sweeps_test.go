package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/focus"
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

type sweepTransport func(*http.Request) (any, error)

func (f sweepTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	body, err := f(r)
	if err != nil {
		return nil, err
	}
	raw, _ := json.Marshal(body)
	return &http.Response{StatusCode: 200, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(string(raw))), Request: r}, nil
}
func mockSweep(t *testing.T, f sweepTransport) HTTP {
	t.Helper()
	old := http.DefaultTransport
	http.DefaultTransport = f
	t.Cleanup(func() { http.DefaultTransport = old })
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	return HTTP{S: transport.New(ctx, time.Millisecond, nil)}
}
func TestKambiBoundedSweepRetainsUnvisitedAges(t *testing.T) {
	now := time.Now().UTC()
	cards := 0
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.Contains(r.URL.Path, "listView") {
			es := []any{}
			for i := 0; i < 20; i++ {
				es = append(es, Object{"event": Object{"id": fmt.Sprint(i), "homeName": "Boston Celtics", "awayName": "New York Knicks", "start": now.Add(time.Hour + time.Duration(i)*time.Minute).Format(time.RFC3339), "path": []any{Object{}, Object{"name": "NBA"}}}})
			}
			return Object{"events": es}, nil
		}
		cards++
		return Object{"betOffers": []any{Object{"criterion": Object{"englishLabel": "Total Points - Including Overtime"}, "outcomes": []any{Object{"type": "OT_OVER", "line": 220500.0, "odds": 1900.0, "status": "OPEN"}, Object{"type": "OT_UNDER", "line": 220500.0, "odds": 1900.0, "status": "OPEN"}}}}}, nil
	})
	k := &Kambi{HTTP: h, Venue: "unibet", Brand: "ubau"}
	first, err := k.Fetch(context.Background(), "nba")
	if err != nil {
		t.Fatal(err)
	}
	if cards != 8 || len(first.Fixtures) != 20 || len(first.Quotes) != 8 {
		t.Fatalf("unbounded/partial listing: cards=%d batch=%+v", cards, first)
	}
	ages := map[string]time.Time{}
	for _, q := range first.Quotes {
		ages[q.Fixture] = q.Observed
	}
	second, err := k.Fetch(context.Background(), "nba")
	if err != nil {
		t.Fatal(err)
	}
	if cards != 16 || len(second.Quotes) != 14 {
		t.Fatalf("rotation failed: %d cards %d quotes", cards, len(second.Quotes))
	}
	for _, q := range second.Quotes {
		if q.Fixture == "2" && q.Observed != ages["2"] {
			t.Fatal("unvisited card freshened")
		}
	}
}
func TestSportsbetBoundedCardsAndGroupRotation(t *testing.T) {
	now := time.Now().UTC()
	cards, groups := 0, 0
	seen := map[string]bool{}
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.HasSuffix(r.URL.Path, "/Events") {
			es := []any{}
			for i := 0; i < 20; i++ {
				es = append(es, Object{"id": fmt.Sprint(i), "competitionName": "NBA", "participant1": "Boston Celtics", "participant2": "New York Knicks", "startTime": now.Add(time.Hour + time.Duration(i)*time.Minute).Unix()})
			}
			return es, nil
		}
		if strings.Contains(r.URL.Path, "SportsCard") {
			cards++
			gs := []any{}
			for i := 0; i < 5; i++ {
				gs = append(gs, Object{"id": fmt.Sprint(i)})
			}
			return Object{"marketGrouping": gs}, nil
		}
		groups++
		seen[r.URL.Path] = true
		return []any{Object{"name": "Total Points", "selections": []any{Object{"name": "Over 220.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}, Object{"name": "Under 220.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}}}}, nil
	})
	s := &Sportsbet{HTTP: h}
	for sweep := 0; sweep < 3; sweep++ {
		beforeC, beforeG := cards, groups
		b, err := s.Fetch(context.Background(), "nba")
		if err != nil {
			t.Fatal(err)
		}
		// NBA visits up to 16 cards (a full real slate); the group rotation
		// remains bounded and need not read all 80 groups on a cold visit.
		if cards-beforeC != 16 || groups-beforeG > 32 || len(b.Fixtures) != 20 {
			t.Fatalf("unbounded sweep: %d cards %d groups", cards-beforeC, groups-beforeG)
		}
	}
	for i := 0; i < 5; i++ {
		if !seen[fmt.Sprintf("/apigw/sportsbook-sports/Sportsbook/Sports/Events/0/MarketGroupings/%d/Markets", i)] {
			t.Fatalf("group %d starved", i)
		}
	}
}
func TestKambiComplementaryRungsAllSports(t *testing.T) {
	for _, sport := range []string{"nba", "nfl", "ncaab", "ncaaf"} {
		t.Run(sport, func(t *testing.T) {
			now := time.Now()
			f := domain.Fixture{ID: "f", Sport: sport, TeamA: "A", TeamB: "B"}
			m := Object{"criterion": Object{"englishLabel": "Total Points - Including Overtime"}, "outcomes": []any{Object{"type": "OT_OVER", "line": 220500.0, "odds": 1900.0, "status": "OPEN"}, Object{"type": "OT_UNDER", "line": 221500.0, "odds": 1900.0, "status": "OPEN"}}}
			if len(parseKambi(f, []any{m}, now)) != 0 {
				t.Fatal("paired different rungs")
			}
			obj(arr(m["outcomes"])[1])["line"] = 220500.0
			if len(parseKambi(f, []any{m}, now)) != 1 {
				t.Fatal("lost matching rung")
			}
			m["criterion"] = Object{"englishLabel": "Moneyline - 1st Half"}
			if len(parseKambi(f, []any{m}, now)) != 0 {
				t.Fatal("aligned tied-period moneyline")
			}
		})
	}
}
func TestSportsbetVerifiedSelectionShapesAllSports(t *testing.T) {
	for _, sport := range []string{"nba", "nfl", "ncaab", "ncaaf"} {
		t.Run(sport, func(t *testing.T) {
			f := domain.Fixture{ID: "f", Sport: sport}
			makeMarket := func(name string, line bool) Object {
				a, b := Object{"name": "Over", "statusCode": "A", "price": Object{"winPrice": 1.9}}, Object{"name": "Under", "statusCode": "A", "price": Object{"winPrice": 1.9}}
				if line {
					a["unformattedHandicap"] = 220.5
					b["unformattedHandicap"] = 220.5
				} else {
					a["name"] = "Over (220.5)"
					b["name"] = "Under (220.5)"
				}
				return Object{"name": name, "selections": []any{a, b}}
			}
			for _, m := range []Object{makeMarket("Total Points", true), makeMarket("Alternate Total Points 2", false)} {
				qs := parseSportsbet(f, []any{m}, time.Now())
				if len(qs) != 1 || *qs[0].Line != 220.5 || qs[0].Market != sport+"_total_points" || qs[0].Legs[1].Odds != 1.9 {
					t.Fatalf("lost bare/parenthesized rung: %+v", qs)
				}
			}
			bad := makeMarket("Total Points", false)
			obj(arr(bad["selections"])[0])["name"] = "Over"
			obj(arr(bad["selections"])[1])["name"] = "Under"
			if len(parseSportsbet(f, []any{bad}, time.Now())) != 0 {
				t.Fatal("invented line for bare selections")
			}
		})
	}
}

func TestSportsbetImminentPrematchDiscovery(t *testing.T) {
	for _, sport := range []string{"nba", "nfl", "ncaab", "ncaaf"} {
		t.Run(sport, func(t *testing.T) {
			a, b := "Miami Heat", "Sacramento Kings"
			if sport == "nfl" {
				a, b = "Buffalo Bills", "Miami Dolphins"
			}
			if sport == "ncaab" || sport == "ncaaf" {
				a, b = "Duke", "North Carolina"
			}
			event := func(id string, live bool) Object {
				return Object{"id": id, "competitionName": sbComp[sport], "participant1": a, "participant2": b, "startTime": time.Now().Add(20 * time.Minute).Unix(), "hasBIRStarted": live}
			}
			h := mockSweep(t, func(r *http.Request) (any, error) {
				if strings.HasSuffix(r.URL.Path, "/Events") {
					if r.URL.Query().Get("includeLiveEvents") == "true" {
						if r.URL.Query().Get("excludeNonLiveEvents") != "" {
							t.Fatal("imminent games excluded")
						}
						return []any{event("duplicate", false), event("imminent", false), event("inplay", true)}, nil
					}
					return []any{event("duplicate", false)}, nil
				}
				return Object{"marketGrouping": []any{Object{"marketList": []any{Object{"name": "Total Points", "selections": []any{Object{"name": "Over 220.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}, Object{"name": "Under 220.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}}}}}}}, nil
			})
			batch, err := (&Sportsbet{HTTP: h}).Fetch(context.Background(), sport)
			if err != nil || len(batch.Fixtures) != 2 || len(batch.Quotes) != 2 {
				t.Fatalf("missing imminent/deduplication/live guard: %+v %v", batch, err)
			}
		})
	}
}
func TestNovigSharesCatalogAndSkipsEmptyLeague(t *testing.T) {
	now := time.Now()
	events, markets := 0, 0
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.Contains(r.URL.Path, "/events") {
			events++
			return Object{"items": []any{Object{"eventId": "e", "league": "NBA", "status": "OPEN_PREGAME", "description": "Boston Celtics @ New York Knicks", "startsTs": now.Add(time.Hour).UnixMilli()}}}, nil
		}
		markets++
		return Object{"items": []any{Object{"eventId": "e", "marketId": "m", "status": "OPEN", "marketType": "TOTAL", "strike": 220.5, "outcomes": []any{Object{"name": "Over 220.5", "bid": Object{"price": .48}}, Object{"name": "Under 220.5", "bid": Object{"price": .49}}}}}}, nil
	})
	n := &Novig{HTTP: h}
	a, err := n.Fetch(context.Background(), "nba")
	if err != nil || len(a.Quotes) != 1 {
		t.Fatal(a, err)
	}
	b, err := n.Fetch(context.Background(), "nfl")
	if err != nil || len(b.Quotes) != 0 {
		t.Fatal(b, err)
	}
	if events != 1 || markets != 1 {
		t.Fatalf("duplicate catalogue or empty market scan: %d %d", events, markets)
	}
}
func TestPolymarketPageObservationTimes(t *testing.T) {
	now := time.Now()
	var lastPage time.Time
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if r.URL.Query().Get("limit") != "20" {
			t.Error("small page regression")
		}
		if r.URL.Query().Get("offset") != "0" {
			lastPage = time.Now()
			return []any{}, nil
		}
		es := []any{}
		for i := 0; i < 20; i++ {
			es = append(es, Object{"id": fmt.Sprint(i), "markets": []any{Object{"sportsMarketType": "moneyline", "gameStartTime": now.Add(time.Hour).Format(time.RFC3339), "outcomes": []any{"Boston Celtics", "New York Knicks"}, "clobTokenIds": []any{"a", "b"}, "active": true, "bestBid": .48, "bestAsk": .5}}})
		}
		return es, nil
	})
	p := &Polymarket{HTTP: h, series: map[string]string{"nba": "s"}}
	b, err := p.Fetch(context.Background(), "nba")
	if err != nil || len(b.Quotes) != 20 {
		t.Fatal(b, err)
	}
	if lastPage.IsZero() || !b.Quotes[0].Observed.Before(lastPage) {
		t.Fatal("last page freshened earlier page")
	}
}
func TestInterruptedSweepDoesNotSkipUnvisitedCards(t *testing.T) {
	c := &cardCache{}
	fs := []domain.Fixture{}
	now := time.Now()
	for i := 0; i < 25; i++ {
		fs = append(fs, domain.Fixture{ID: fmt.Sprint(i), Start: now.Add(time.Duration(i) * time.Minute)})
	}
	a := c.chooseLimit("", "nba", fs, 8, 2)
	c.finish("nba", len(a), 2, 3) // Two pinned and just one rotating card fit.
	b := c.chooseLimit("", "nba", fs, 8, 2)
	if b[2].ID != a[3].ID {
		t.Fatalf("unvisited cards skipped: %s want %s", b[2].ID, a[3].ID)
	}
}
func TestBetfairCatalogueUsesVerifiedCap(t *testing.T) {
	count := 101
	h := mockSweep(t, func(r *http.Request) (any, error) {
		var payload []Object
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Fatal(err)
		}
		if obj(payload[0]["params"])["maxResults"] != "1000" {
			t.Error("catalogue prematurely capped")
		}
		result := make([]any, count)
		for i := range result {
			result[i] = Object{"marketId": fmt.Sprint(i)}
		}
		return []any{Object{"result": result}}, nil
	})
	c := &Betfair{HTTP: h, token: "test"}
	cats, _, err := c.catalogue(context.Background(), Object{})
	if err != nil || len(cats) != 101 {
		t.Fatal("valid catalogue rejected", len(cats), err)
	}
	count = 1000
	if _, _, err = c.catalogue(context.Background(), Object{}); err == nil {
		t.Fatal("possibly truncated catalogue accepted")
	}
}
func TestCardRotationPutsFocusedGamesFirst(t *testing.T) {
	t.Cleanup(func() { focus.Default.Replace("ev", nil) })
	now := time.Now()
	c := &cardCache{}
	fs := []domain.Fixture{}
	for i := 0; i < 20; i++ {
		f, _ := fixture("nba", fmt.Sprint(i), "Boston Celtics", "New York Knicks", now.Add(time.Duration(i+1)*4*time.Hour)) // > the 3h identity window apart
		fs = append(fs, f)
	}
	m := domain.Market{Fixture: fs[15], Key: "nba_total_points"}
	focus.Default.Replace("ev", []focus.Target{focus.FromMarket("tab", m, focus.EV, time.Time{})})
	a := c.chooseLimit("tab", "nba", fs, 8, 2)
	if len(a) != 8 || a[0].ID != "15" || a[1].ID != "0" || a[2].ID != "1" {
		t.Fatalf("focused game not first: %v", a)
	}
	if b := c.chooseLimit("sportsbet", "nba", fs, 8, 2); b[0].ID != "0" {
		t.Fatal("another venue's +EV focused this one")
	}
	// Fetched just now: an EV-focused card waits focus.MinAge before jumping the queue again.
	c.put("nba", fs[15], nil, now, true)
	if b := c.chooseLimit("tab", "nba", fs, 8, 2); b[0].ID != "0" {
		t.Fatal("fresh focused card re-fetched every cycle")
	}
}
func TestSportsbetRefreshesFocusedGroupFirst(t *testing.T) {
	t.Cleanup(func() { focus.Default.Replace("inspect", nil) })
	now := time.Now().UTC()
	fetched := []string{}
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.HasSuffix(r.URL.Path, "/Events") {
			if r.URL.Query().Get("includeLiveEvents") != "" {
				return []any{}, nil
			}
			return []any{Object{"id": "9", "competitionName": "NBA", "participant1": "Boston Celtics", "participant2": "New York Knicks", "startTime": now.Add(time.Hour).Unix()}}, nil
		}
		if strings.Contains(r.URL.Path, "SportsCard") {
			gs := []any{}
			for i := 0; i < 10; i++ {
				gs = append(gs, Object{"id": fmt.Sprint(i)})
			}
			return Object{"marketGrouping": gs}, nil
		}
		parts := strings.Split(r.URL.Path, "/")
		g := parts[len(parts)-2]
		fetched = append(fetched, g)
		name := "Total Points"
		if g == "7" {
			name = "1st Half Total Points"
		}
		return []any{Object{"name": name, "selections": []any{Object{"name": "Over 110.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}, Object{"name": "Under 110.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}}}}, nil
	})
	s := &Sportsbet{HTTP: h}
	for i := 0; i < 5 && len(fetched) < 10; i++ { // Unread groups first, in order.
		if _, err := s.Fetch(context.Background(), "nba"); err != nil {
			t.Fatal(err)
		}
	}
	if strings.Join(fetched, ",") != "0,1,2,3,4,5,6,7,8,9" {
		t.Fatalf("rotation order: %v", fetched)
	}
	f, _ := fixture("nba", "9", "Boston Celtics", "New York Knicks", time.Unix(now.Add(time.Hour).Unix(), 0))
	focus.Default.Touch("inspect", focus.FromMarket("", domain.Market{Fixture: f, Key: "nba_h1_total_points"}, focus.Inspect, time.Now().Add(focus.InspectTTL)))
	for i := 0; i < 2; i++ {
		fetched = nil
		if _, err := s.Fetch(context.Background(), "nba"); err != nil {
			t.Fatal(err)
		}
		if len(fetched) == 0 || fetched[0] != "7" {
			t.Fatalf("inspected group not refreshed first: %v", fetched)
		}
	}
	if len(fetched) != 1 {
		t.Fatalf("groups read under a minute ago refetched: %v", fetched)
	}
}
func TestSportsbetEmptyGroupsCheckedRarely(t *testing.T) {
	now := time.Now().UTC()
	reads := map[string]int{}
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.HasSuffix(r.URL.Path, "/Events") {
			if r.URL.Query().Get("includeLiveEvents") != "" {
				return []any{}, nil
			}
			return []any{Object{"id": "9", "competitionName": "NBA", "participant1": "Boston Celtics", "participant2": "New York Knicks", "startTime": now.Add(time.Hour).Unix()}}, nil
		}
		if strings.Contains(r.URL.Path, "SportsCard") {
			return Object{"marketGrouping": []any{Object{"id": "useful"}, Object{"id": "props"}}}, nil
		}
		parts := strings.Split(r.URL.Path, "/")
		g := parts[len(parts)-2]
		reads[g]++
		if g == "props" {
			return []any{Object{"name": "Race to 20 Points", "selections": []any{}}}, nil
		}
		return []any{Object{"name": "Total Points", "selections": []any{Object{"name": "Over 220.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}, Object{"name": "Under 220.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}}}}, nil
	})
	s := &Sportsbet{HTTP: h}
	if _, err := s.Fetch(context.Background(), "nba"); err != nil {
		t.Fatal(err)
	}
	// Age both reads past the minute guard: only the useful group is due again.
	s.mu.Lock()
	for k, g := range s.groups {
		g.at, g.tried = g.at.Add(-2*time.Minute), g.tried.Add(-2*time.Minute)
		s.groups[k] = g
	}
	s.mu.Unlock()
	b, err := s.Fetch(context.Background(), "nba")
	if err != nil {
		t.Fatal(err)
	}
	if reads["useful"] != 2 || reads["props"] != 1 {
		t.Fatalf("empty group re-read like a useful one: %v", reads)
	}
	if len(b.CompleteFixtures) != 1 {
		t.Fatal("a known-empty group withheld card completeness")
	}
}
