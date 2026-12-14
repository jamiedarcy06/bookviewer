package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestSportsbetPublishesAllNBAQuarterGroupsBeforePlayerRotation(t *testing.T) {
	now := time.Now().UTC()
	order := []string{}
	cardsSeen, firstQ1AtCard := 0, 0
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.HasSuffix(r.URL.Path, "/Events") {
			if r.URL.Query().Get("includeLiveEvents") != "" {
				return []any{}, nil
			}
			es := []any{}
			for i := 0; i < 10; i++ {
				es = append(es, Object{"id": fmt.Sprint(i), "competitionName": "NBA", "participant1": "Memphis", "participant2": "Charlotte", "startTime": now.Add(time.Hour).Unix()})
			}
			return es, nil
		}
		if strings.Contains(r.URL.Path, "SportsCard") {
			cardsSeen++
			return Object{"marketGrouping": []any{
				Object{"id": "props", "marketList": []any{Object{"name": "4+ Made Threes"}}},
				Object{"id": "q1", "marketList": []any{Object{"name": "1st Quarter Total Points"}}},
				Object{"id": "q2", "marketList": []any{Object{"name": "2nd Quarter Total Points"}}},
			}}, nil
		}
		parts := strings.Split(r.URL.Path, "/")
		gid := parts[len(parts)-2]
		order = append(order, gid)
		if gid == "props" {
			return []any{Object{"name": "4+ Made Threes", "selections": []any{Object{"name": "Brandon Miller", "statusCode": "A", "price": Object{"winPrice": 2.2}}}}}, nil
		}
		name := "1st Quarter Total Points"
		if gid == "q2" {
			name = "2nd Quarter Total Points"
		}
		return []any{Object{"name": name, "selections": []any{Object{"name": "Over 55.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}, Object{"name": "Under 55.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}}}}, nil
	})
	s := &Sportsbet{HTTP: h}
	finished := false
	published := map[string]bool{}
	b, err := s.FetchWithProgress(context.Background(), "nba", func(b domain.Batch) error {
		if finished {
			t.Fatal("published after sweep finished")
		}
		if !b.Partial || len(b.CompleteFixtures) != 0 {
			t.Fatal("progress read can withdraw other groups")
		}
		for _, q := range b.Quotes {
			if strings.Contains(q.Market, "_q") {
				published[q.Fixture+":"+q.Market] = true
				if q.Market == "nba_q1_total_points" && firstQ1AtCard == 0 {
					firstQ1AtCard = cardsSeen
				}
			}
		}
		return nil
	})
	finished = true
	if err != nil {
		t.Fatal(err)
	}
	if len(b.Fixtures) != 10 || len(published) != 20 {
		t.Fatalf("cold slate missing quarters: fixtures=%d published=%d", len(b.Fixtures), len(published))
	}
	if firstQ1AtCard != 1 {
		t.Fatalf("first Q1 waited for %d cards", firstQ1AtCard)
	}
	for _, g := range order {
		if g == "props" {
			t.Fatal("player group took a cold quarter's budget")
		}
	}
	// A second quick visit skips fresh game groups and gives props their turn.
	order = nil
	if _, err := s.Fetch(context.Background(), "nba"); err != nil {
		t.Fatal(err)
	}
	if len(order) == 0 {
		t.Fatal("props starved after quarters loaded")
	}
	for _, g := range order {
		if g != "props" {
			t.Fatal("fresh quarter group re-read ahead of props")
		}
	}
}

func TestPolyUSPeriodCollectorDoesNotReplaceFullGameOrPlayerRelay(t *testing.T) {
	now := time.Now().UTC()
	b := domain.Batch{Venue: "polymarket_us", Sport: "nba", At: now}
	for _, key := range []string{"match_winner", "nba_line", "nba_total_points", "nba_player_points", "nba_player_q1_points", "nba_q1_line", "nba_q2_total_points", "nba_h1_team_total_points"} {
		b.Quotes = append(b.Quotes, domain.Quote{Market: key, Observed: now})
	}
	filtered := polyUSPeriodBatch(b)
	if len(filtered.Quotes) != 3 || len(b.Quotes) != 8 || filtered.Venue != "polymarket_us" || filtered.Feed != "" {
		t.Fatalf("wrong native scope: %+v", filtered)
	}
	p := &PolyUSPeriods{}
	for _, sport := range domain.Sports {
		if SupportsSport(p, sport) != (sport == "nba") {
			t.Errorf("native NBA periods enabled for %s", sport)
		}
	}
}

func TestPinnacleNBAPeriodsFollowOfficialLabels(t *testing.T) {
	data := nbaCapture(t, "nba_direct_periods")
	now := time.Now()
	id := 123.0
	parent := Object{"id": id, "type": "matchup", "units": "Regular", "startTime": now.Add(time.Hour).Format(time.RFC3339), "participants": []any{Object{"alignment": "home", "id": 1.0, "name": "Charlotte Hornets"}, Object{"alignment": "away", "id": 2.0, "name": "Memphis Grizzlies"}}}
	expected := map[int]string{1: "h1", 3: "q1", 4: "q2", 5: "q3", 6: "q4"}
	for _, x := range arr(obj(data["labels"])["labels"]) {
		label := obj(x)
		p := int(num(label["period"]))
		prefix := expected[p]
		if prefix == "" {
			continue
		}
		markets := []any{
			Object{"matchupId": id, "type": "spread", "period": float64(p), "status": "open", "prices": []any{Object{"designation": "home", "points": -2.5, "price": -110.0}, Object{"designation": "away", "points": 2.5, "price": -110.0}}},
			Object{"matchupId": id, "type": "total", "period": float64(p), "status": "open", "prices": []any{Object{"designation": "over", "points": 55.5, "price": -110.0}, Object{"designation": "under", "points": 55.5, "price": -110.0}}},
		}
		b := parsePinnacle("nba", []any{parent}, markets, now)
		if len(b.Quotes) != 2 || b.Quotes[0].Market != "nba_"+prefix+"_line" || b.Quotes[1].Market != "nba_"+prefix+"_total_points" {
			t.Fatalf("period %d (%s) dropped/misfiled: %+v", p, str(obj(label["periodLabel"])["full"]), b.Quotes)
		}
	}
}

func TestNovigRequestsAndParsesCapturedNBAHalfMarkets(t *testing.T) {
	data := nbaCapture(t, "nba_direct_periods")
	ms := arr(data["markets"])
	eid := str(obj(ms[0])["eventId"])
	now := time.Now().UTC()
	h := mockSweep(t, func(r *http.Request) (any, error) {
		types := r.URL.Query().Get("marketType")
		if !strings.Contains(types, "SPREAD_1H") || !strings.Contains(types, "TOTAL_1H") || strings.Contains(types, "MONEY_1H") {
			t.Errorf("wrong catalog filter %q", types)
		}
		return Object{"items": ms}, nil
	})
	n := &Novig{HTTP: h, events: []any{Object{"eventId": eid, "league": "NBA", "status": "OPEN_PREGAME", "description": "Portland Trail Blazers @ Philadelphia 76ers", "startsTs": float64(now.Add(time.Hour).UnixMilli())}}, eventAt: now}
	b, err := n.Fetch(context.Background(), "nba")
	if err != nil {
		t.Fatal(err)
	}
	keys := map[string]int{}
	for _, q := range b.Quotes {
		keys[q.Market]++
		if err := q.Validate(); err != nil {
			t.Fatal(err)
		}
	}
	for _, key := range []string{"nba_line", "nba_total_points", "nba_h1_line", "nba_h1_total_points"} {
		if keys[key] == 0 {
			t.Errorf("missing %s: %v", key, keys)
		}
	}
}

func TestPolyUSNativeNBAQuarterMappings(t *testing.T) {
	now := time.Now()
	f, _ := fixture("nba", "game", "Charlotte Hornets", "Memphis Grizzlies", now.Add(time.Hour))
	data := nbaCapture(t, "nba_polyus_periods")
	keys := map[string]int{}
	for _, x := range arr(data["markets"]) {
		m := obj(x)
		qs := parsePolyUS(f, []any{m}, now, false)
		if strings.HasSuffix(str(m["sportsMarketType"]), "_winner") {
			if len(qs) > 0 {
				t.Fatal("quarter 3-way winner misfiled as a spread")
			}
			continue
		}
		if len(qs) != 1 {
			t.Fatalf("native period market dropped: %s", m["sportsMarketType"])
		}
		q := qs[0]
		keys[q.Market]++
		if err := q.Validate(); err != nil {
			t.Fatal(err)
		}
		if strings.HasSuffix(q.Market, "_line") {
			long, _, _ := polySides(m)
			line, ok := point(str(long["description"]))
			if !ok {
				t.Fatal("capture has no spread")
			}
			side, ref := 0, "|long"
			if polyTeam("nba", obj(long["team"])) == f.TeamB {
				line, side, ref = -line, 1, "|long"
			}
			if *q.Line != line || q.Legs[side].Ref != str(m["slug"])+ref {
				t.Fatalf("spread signs/quotes flipped: %+v", q)
			}
		} else if *q.Line != num(m["line"]) {
			t.Fatalf("wrong total line: %+v", q)
		}
	}
	for _, key := range []string{"nba_q1_line", "nba_q2_line", "nba_q3_line", "nba_q4_line", "nba_q1_total_points", "nba_q2_total_points", "nba_q3_total_points", "nba_h1_team_total_points"} {
		if keys[key] == 0 {
			t.Errorf("missing %s", key)
		}
	}
	// This mapping table is shared with college basketball; its quarter
	// markets must still stay out even if a malformed feed advertises one.
	f.Sport = "ncaab"
	for _, q := range parsePolyUS(f, arr(data["markets"]), now, false) {
		if ncaabQuarter.MatchString(q.Market) {
			t.Fatal("college quarter mapped")
		}
	}
}
