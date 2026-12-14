package feeds

import (
	"bookviewer/internal/domain"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"testing"
	"time"
)

func TestAustralianCapturedCards(t *testing.T) {
	cases := []struct {
		file  string
		parse func(domain.Fixture, Object, time.Time) []domain.Quote
		count int
	}{
		{"betr_nba.json", parseBetr, 22}, {"tab_nba.json", parseTAB, 357}, {"ladbrokes_ncaab.json", parseLadbrokes, 7}, // 7th: "1st Half Odd / Even" (2026-11-11)
	}
	for _, tc := range cases {
		t.Run(tc.file, func(t *testing.T) {
			raw, err := os.ReadFile("testdata/australian/" + tc.file)
			if err != nil {
				t.Fatal(err)
			}
			var saved struct {
				Fixture domain.Fixture
				At      time.Time
				Card    Object
			}
			if err = json.Unmarshal(raw, &saved); err != nil {
				t.Fatal(err)
			}
			qs := tc.parse(saved.Fixture, saved.Card, saved.At)
			if len(qs) != tc.count {
				t.Fatalf("mapped %d markets, want %d", len(qs), tc.count)
			}
			ids := map[string]bool{}
			for _, q := range qs {
				if err = q.Validate(); err != nil {
					t.Fatal(err)
				}
				if q.Observed != saved.At {
					t.Fatal("refreshed captured timestamp")
				}
				if q.Fixture != saved.Fixture.ID {
					t.Fatal("wrong fixture")
				}
				if ids[q.Identity()] {
					t.Fatalf("duplicate %s %v %s", q.Market, q.Line, q.Subject)
				}
				ids[q.Identity()] = true
				if q.Line != nil && q.EVEligible != domain.HalfLine(*q.Line) {
					t.Fatal("push line enabled")
				}
			}
			if tc.file == "ladbrokes_ncaab.json" {
				for _, q := range qs {
					if q.Market == "ncaab_line" && (*q.Line != -37.5 || q.Legs[0].Label != "Louisville Cardinals -37.5") {
						t.Fatalf("away-perspective sign lost: %+v", q)
					}
				}
			}
			if tc.file == "tab_nba.json" {
				f, ok := tabFixture("nba", saved.Card)
				if !ok || f.TeamA != "DEN" || f.TeamB != "IND" {
					t.Fatal("TAB fixture identity")
				}
				found := false
				for _, q := range qs {
					if q.Market == "nba_player_points" {
						found = true
						if q.Subject == "" {
							t.Fatal("player missing")
						}
					}
				}
				if !found {
					t.Fatal("TAB player ladders missing")
				}
			}
		})
	}
}
func TestAustralianRungsSubjectsAndContracts(t *testing.T) {
	at := time.Date(2026, 11, 7, 1, 0, 0, 0, time.UTC)
	f, _ := fixture("nba", "f", "Boston Celtics", "New York Knicks", at.Add(time.Hour))
	sels := []auSelection{{Label: "Boston Celtics -3.5", Leg: priceLeg("", 1.9)}, {Label: "New York Knicks +3.5", Leg: priceLeg("", 1.95)}, {Label: "Boston Celtics -4.5", Leg: priceLeg("", 2.1)}, {Label: "New York Knicks +4.5", Leg: priceLeg("", 1.8)}}
	qs := auQuotes(f, "nba_line", "", 0, sels, at)
	if len(qs) != 2 {
		t.Fatal("ladder merged", qs)
	}
	for _, q := range qs {
		if q.Legs[0].Odds <= 1 || q.Legs[1].Odds <= 1 {
			t.Fatal("opposite rungs did not pair")
		}
	}
	// Quarter/half moneylines, bands, and unknown team totals never become bets.
	for _, name := range []string{"1st Half Head To Head", "Total Bands (OT not incl)", "1st Half Unknown College Total"} {
		if key, _, _ := auMarket(f, "ladbrokes", name); key != "" {
			t.Fatal("unverified contract", name, key)
		}
	}
	qs = auQuotes(f, "match_winner", "", 0, []auSelection{{Label: "Boston Celtics", Leg: priceLeg("", 2)}, {Label: "New York Knicks", Leg: priceLeg("", 2)}, {Label: "Draw", Leg: priceLeg("", 10)}}, at)
	if len(qs) != 0 {
		t.Fatal("3-way moneyline aligned")
	}
	for _, tc := range []struct {
		sport, venue, name, key, hint string
		n                             float64
	}{
		{"nba", "ladbrokes", "Player Rebounds O/U - Joel Embiid", "nba_player_rebounds", "Joel Embiid", 0},
		{"nfl", "ladbrokes", "QB Passing Yards O/U - Joe Burrow", "nfl_player_pass_yards", "Joe Burrow", 0},
		{"nba", "tab", "15+ Points and Assists", "nba_player_pts_ast", "", 15},
		{"nba", "betr", "Player three pointers", "nba_player_threes", "", 0},
		{"ncaaf", "betr", "Player pass yards", "ncaaf_player_pass_yards", "", 0},
		{"ncaab", "tab", "Line", "ncaab_line", "", 0},
	} {
		f.Sport = tc.sport
		key, hint, n := auMarket(f, tc.venue, tc.name)
		if key != tc.key || hint != tc.hint || n != tc.n {
			t.Fatalf("%+v got %s %s %g", tc, key, hint, n)
		}
	}
	f.Sport = "nba"
	qs = auQuotes(f, "nba_player_points", "", 25, []auSelection{{Label: "Jayson Tatum (BOS)", Leg: priceLeg("", 1.9)}, {Label: "Jaylen Brown (BOS)", Leg: priceLeg("", 2.1)}}, at)
	if len(qs) != 2 || qs[0].Subject == qs[1].Subject || *qs[0].Line != 24.5 {
		t.Fatal("milestones merged", qs)
	}
}
func TestBetrPlayerHeaderAndTeamTotal(t *testing.T) {
	at := time.Now()
	f, _ := fixture("nfl", "f", "Baltimore Ravens", "Jacksonville Jaguars", at.Add(time.Hour))
	card := Object{"Events": []any{Object{"EventClass": "Player receive yards", "Outcomes": []any{Object{"OutcomeName": "25+ Receiving Yards", "GroupByHeader": "Receiving Yards - Brenton Strange", "Price": 2.1}}}, Object{"EventClass": "Home Team Total Points Over/Under", "EventName": "Home total (Jacksonville Jaguars @ Baltimore Ravens)", "Outcomes": []any{Object{"OutcomeName": "Over 23.5", "Price": 1.9}, Object{"OutcomeName": "Under 23.5", "Price": 1.9}}}}}
	qs := parseBetr(f, card, at)
	if len(qs) != 2 {
		t.Fatal(qs)
	}
	for _, q := range qs {
		if q.Market == "nfl_player_rec_yards" && (q.Subject != "brenton strange" || *q.Line != 24.5) {
			t.Fatal("player not reattached")
		}
		if q.Market == "nfl_team_total_points" && (q.Subject != "BAL" || *q.Line != 23.5) {
			t.Fatal("wrong home team")
		}
	}
}
func TestBetfairLiveLaddersAndLayUnder(t *testing.T) {
	at := time.Now()
	f, _ := fixture("nfl", "f", "Baltimore Ravens", "Jacksonville Jaguars", at.Add(time.Hour))
	catalogue := Object{"marketId": "1.123", "description": Object{"marketType": "HANDICAP"}, "runners": []any{Object{"selectionId": 1.0, "runnerName": "Baltimore Ravens"}, Object{"selectionId": 2.0, "runnerName": "Jacksonville Jaguars"}}}
	runner := func(id, line, back, lay, size float64) Object {
		return Object{"selectionId": id, "handicap": line, "state": Object{"status": "ACTIVE"}, "exchange": Object{"availableToBack": []any{Object{"price": back, "size": size}}, "availableToLay": []any{Object{"price": lay, "size": size}}}}
	}
	node := Object{"isMarketDataDelayed": false, "state": Object{"status": "OPEN", "inplay": false}, "runners": []any{runner(1, -3.5, 1.9, 2, 100), runner(2, 3.5, 2.1, 2.2, 40), runner(1, -4.5, 2, 2.1, 10), runner(2, 4.5, 2, 2.1, 10), runner(1, -5.5, 1.01, 1000, 1)}}
	qs := parseBetfair(f, catalogue, node, at)
	if len(qs) != 2 {
		t.Fatal("bad ladder", qs)
	}
	for _, q := range qs {
		if q.Legs[0].Ref == "" || q.Legs[0].DepthAt != at || len(q.Legs[0].Levels) != 1 {
			t.Fatal("lost depth/ref")
		}
	}
	for _, field := range []string{"delayed", "suspended", "live"} {
		switch field {
		case "delayed":
			node["isMarketDataDelayed"] = true
		case "suspended":
			node["isMarketDataDelayed"] = false
			obj(node["state"])["status"] = "SUSPENDED"
		case "live":
			obj(node["state"])["status"] = "OPEN"
			obj(node["state"])["inplay"] = true
		}
		if len(parseBetfair(f, catalogue, node, at)) != 0 {
			t.Fatal("unsafe prices", field)
		}
	}
	catalogue["description"] = Object{"marketType": "TO_SCORE_A_TOUCHDOWN"}
	catalogue["runners"] = []any{Object{"selectionId": 1.0, "runnerName": "Mark Andrews"}}
	node["state"] = Object{"status": "OPEN"}
	node["runners"] = []any{runner(1, 0, 3.8, 4, 50)}
	qs = parseBetfair(f, catalogue, node, at)
	if len(qs) != 1 {
		t.Fatal(qs)
	}
	q := qs[0]
	if q.Subject != "mark andrews" || q.Legs[1].Odds != 4.0/3 || math.Abs(q.Legs[1].Ask-.75) > 1e-10 || q.Legs[1].Levels[0].Stake != 150 {
		t.Fatal("wrong lay liability", q)
	}
	obj(obj(node["runners"].([]any)[0])["exchange"])["availableToLay"] = []any{}
	q = parseBetfair(f, catalogue, node, at)[0]
	if q.Legs[1].Odds != 0 || len(q.Legs[1].Levels) != 0 {
		t.Fatal("invented Under")
	}
}

func TestAustralianCacheRotationAndHonestAge(t *testing.T) {
	now := time.Now().UTC()
	c := &cardCache{}
	fs := []domain.Fixture{}
	for i := 0; i < 24; i++ {
		f, _ := fixture("nba", fmt.Sprint(i), "Boston Celtics", "New York Knicks", now.Add(time.Duration(i+1)*time.Hour/24))
		fs = append(fs, f)
	}
	first := c.choose("nba", append([]domain.Fixture{}, fs...))
	second := c.choose("nba", append([]domain.Fixture{}, fs...))
	if len(first) != 12 || len(second) != 12 {
		t.Fatal("unbounded sweep")
	}
	for i := 0; i < 4; i++ {
		if first[i].ID != second[i].ID {
			t.Fatal("near starts unpinned")
		}
	}
	if first[4].ID == second[4].ID {
		t.Fatal("far games never rotate")
	}
	q := total(fs[0], "nba_total_points", "", 220.5, priceLeg("", 1.9), priceLeg("", 1.9), now.Add(-time.Minute))
	c.put("nba", fs[0], []domain.Quote{q}, q.Observed, true)
	b := c.batch(domain.Batch{Venue: "tab", Sport: "nba", Partial: true})
	if len(b.Quotes) != 1 || b.Quotes[0].Observed != q.Observed {
		t.Fatal("cache fabricated freshness")
	}
	c.put("nba", fs[0], []domain.Quote{q}, now.Add(-6*time.Minute), true)
	if len(c.batch(b).Quotes) != 0 {
		t.Fatal("expired card returned")
	}
	c.choose("nba", nil)
	if len(c.sports["nba"].cards) != 0 {
		t.Fatal("removed game cache leaked")
	}
}
