package feeds

import (
	"context"
	"math"
	"testing"
	"time"
)

func TestPolyUSPricesAndSpreadOrientation(t *testing.T) {
	now := time.Now()
	f, _ := fixture("nba", "f", "Philadelphia 76ers", "Detroit Pistons", now.Add(time.Hour))
	a := Object{"long": true, "description": "+2.5", "team": Object{"name": "Philadelphia 76ers"}}
	b := Object{"long": false, "description": "-2.5", "team": Object{"name": "Detroit Pistons"}}
	m := Object{"sportsMarketType": "basketball_team_full_game_spread", "marketSides": []any{a, b}, "bestBidQuote": Object{"value": "0.50"}, "bestAskQuote": Object{"value": "0.51"}, "line": 2.5, "status": "MARKET_STATUS_OPEN", "active": true, "slug": "slug"}
	qs := parsePolyUS(f, []any{m}, now, false)
	if len(qs) != 1 {
		t.Fatalf("no market %+v", qs)
	}
	q := qs[0]
	if f.TeamA != "DET" || *q.Line != -2.5 || q.Legs[0].Odds != 2 || q.Legs[1].Odds != 1/.51 || q.Legs[0].Ref != "slug|short" {
		t.Fatalf("wrong orientation %+v", q)
	}
	m["marketSides"].([]any)[0].(Object)["price"] = "0.99"
	if parsePolyUS(f, []any{m}, now, false)[0].Legs[1].Odds != 1/.51 {
		t.Fatal("used marketSides price")
	}
}
func TestPolyUSPlayerMilestone(t *testing.T) {
	now := time.Now()
	f, _ := fixture("nba", "f", "Boston Celtics", "New York Knicks", now.Add(time.Hour))
	m := Object{"sportsMarketType": "basketball_player_points", "marketSides": []any{Object{"long": true}, Object{"long": false}}, "bestBidQuote": Object{"value": "0.45"}, "bestAskQuote": Object{"value": "0.47"}, "title": "Jayson Tatum 25+ Points", "line": 25.0, "status": "MARKET_STATUS_OPEN", "active": true}
	qs := parsePolyUS(f, []any{m}, now, false)
	if len(qs) != 1 || *qs[0].Line != 24.5 || qs[0].Subject != "jayson tatum" {
		t.Fatalf("milestone %+v", qs)
	}
}
func TestKambiPlayersDoNotMerge(t *testing.T) {
	now := time.Now()
	f, _ := fixture("nba", "f", "Boston Celtics", "New York Knicks", now.Add(time.Hour))
	m := Object{"criterion": Object{"englishLabel": "Total Points scored by the player - Including Overtime"}, "outcomes": []any{Object{"type": "OT_OVER", "participant": "Jayson Tatum", "line": 24500.0, "odds": 1910.0, "status": "OPEN"}, Object{"type": "OT_UNDER", "participant": "Jayson Tatum", "line": 24500.0, "odds": 1910.0, "status": "OPEN"}, Object{"type": "OT_OVER", "participant": "Jaylen Brown", "line": 24500.0, "odds": 1910.0, "status": "OPEN"}}}
	qs := parseKambi(f, []any{m}, now)
	if len(qs) != 2 || qs[0].Identity() == qs[1].Identity() {
		t.Fatalf("merged players %+v", qs)
	}
}
func TestSportsbetMainLadders(t *testing.T) {
	now := time.Now()
	f, _ := fixture("nfl", "f", "Baltimore Ravens", "Kansas City Chiefs", now.Add(time.Hour))
	m := Object{"name": "Alternate Total Match Points", "selections": []any{Object{"name": "Over 45.5", "statusCode": "A", "price": Object{"winPrice": 2.1}}, Object{"name": "Under 45.5", "statusCode": "A", "price": Object{"winPrice": 1.8}}, Object{"name": "Over 46.5", "statusCode": "A", "price": Object{"winPrice": 2.2}}}}
	qs := parseSportsbet(f, []any{m}, now)
	if len(qs) != 2 {
		t.Fatalf("ladder %+v", qs)
	}
	for _, q := range qs {
		if q.Market != "nfl_total_points" || q.Line == nil {
			t.Fatalf("bad %+v", q)
		}
	}
}
func TestPinnaclePlayerSpecialWithoutStatus(t *testing.T) {
	now := time.Now()
	base := Object{"id": 1.0, "units": "Regular", "type": "matchup", "startTime": now.Add(time.Hour).Format(time.RFC3339), "participants": []any{Object{"id": 1.0, "alignment": "home", "name": "Boston Celtics"}, Object{"id": 2.0, "alignment": "away", "name": "New York Knicks"}}}
	special := Object{"id": 2.0, "parentId": 1.0, "type": "special", "units": "Points", "special": Object{"category": "Player Props", "description": "Jayson Tatum Total Points"}, "participants": []any{Object{"id": 10.0, "name": "Over"}, Object{"id": 11.0, "name": "Under"}}}
	market := Object{"matchupId": 2.0, "type": "total", "period": 0.0, "prices": []any{Object{"participantId": 10.0, "points": 24.5, "price": -110.0}, Object{"participantId": 11.0, "points": 24.5, "price": -110.0}}}
	b := parsePinnacle("nba", []any{base, special}, []any{market}, now)
	if len(b.Fixtures) != 1 || len(b.Quotes) != 1 || b.Quotes[0].Subject != "jayson tatum" {
		t.Fatalf("special %+v", b)
	}
}
func TestKalshiTitleAndContractDepth(t *testing.T) {
	a, b, ok := titleTeams("Kansas City vs Detroit: Spread")
	if !ok || a != "Kansas City" || b != "Detroit" {
		t.Fatal(a, b)
	}
	l := kalshiLeg(Object{"ticker": "t", "yes_bid_dollars": "0.45", "yes_ask_dollars": "0.47", "yes_ask_size_fp": "100"}, "yes")
	if len(l.Levels) != 1 || l.Levels[0].Stake != 47 {
		t.Fatal(l)
	}
}
func TestKalshiNoSideSizedFromYesBids(t *testing.T) {
	// The live listing has no no_*_size_fp: No's ask (1 - yes bid) fills
	// against the Yes bids, so it is sized by yes_bid_size_fp.
	m := Object{"ticker": "t", "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.47", "no_bid_dollars": "0.53", "no_ask_dollars": "0.60", "yes_ask_size_fp": "100", "yes_bid_size_fp": "250"}
	l := kalshiLeg(m, "no")
	if l.Ask != 0.60 || len(l.Levels) != 1 || math.Abs(l.Levels[0].Stake-150) > 1e-9 {
		t.Fatal(l)
	}
}
func TestNativeIDsAndGammaTime(t *testing.T) {
	if str(1029776083.0) != "1029776083" {
		t.Fatal("scientific event id")
	}
	if stamp("2026-11-07 00:30:00+00").IsZero() {
		t.Fatal("Gamma timestamp rejected")
	}
}
func TestDemoAllFourSports(t *testing.T) {
	d := Demo{Venue: "sportsbet", Base: time.Now()}
	for _, sport := range []string{"nba", "nfl", "ncaab", "ncaaf"} {
		b, err := d.Fetch(context.Background(), sport)
		if err != nil || len(b.Fixtures) != 1 || b.Fixtures[0].ID == "" {
			t.Fatalf("%s %+v %v", sport, b, err)
		}
	}
}
