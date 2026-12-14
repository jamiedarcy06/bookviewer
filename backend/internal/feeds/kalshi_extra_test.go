package feeds

import (
	"context"
	"strings"
	"testing"
	"time"
)

// The contracts below are copied from Kalshi's live catalog on 2026-12-01
// (DEN v DET, CAR v TB): titles, yes_sub_titles, strikes and statuses as
// listed. Prices are illustrative.
func kMarket(ticker, sub string, floor any, bid, ask string) Object {
	m := Object{"ticker": ticker, "yes_sub_title": sub, "no_sub_title": sub, "status": "active", "yes_bid_dollars": bid, "yes_ask_dollars": ask, "no_bid_dollars": "0", "no_ask_dollars": "0"}
	if floor != nil {
		m["strike_type"] = "greater"
		m["floor_strike"] = floor
	}
	return m
}

func TestKalshiTeamTotalsOvertimeAndHalves(t *testing.T) {
	now := time.Now().UTC()
	f, _ := fixture("nba", "game", "Denver", "Detroit", now.Add(time.Hour))
	tt := Object{"title": "Denver vs Detroit: Team Total", "markets": []any{
		kMarket("KXNBATEAMTOTAL-26NOV30DENDET-DEN91", "Denver over 90.5 points", 90.5, "0.9600", "0.9700"),
		kMarket("KXNBATEAMTOTAL-26NOV30DENDET-DET113", "Detroit over 112.5 points", 112.5, "0.4900", "0.5100"),
		// A strike that disagrees with its own title is never read.
		kMarket("KXNBATEAMTOTAL-26NOV30DENDET-DET115", "Detroit over 114.5 points", 113.5, "0.4000", "0.4200"),
	}}
	qs := parseKalshiGame(f, "nba_team_total_points", tt, now)
	if len(qs) != 2 {
		t.Fatalf("team totals: %+v", qs)
	}
	for _, q := range qs {
		if err := q.Validate(); err != nil {
			t.Fatal(err)
		}
		want := map[string]float64{f.TeamA: 90.5, f.TeamB: 112.5}[q.Subject]
		if want == 0 || *q.Line != want || q.Market != "nba_team_total_points" || !strings.HasSuffix(q.Legs[0].Ref, "|yes") {
			t.Fatalf("team total identity: %+v", q)
		}
	}
	// A team total never lands on the game total's rows.
	if qs := parseKalshiGame(f, "nba_total_points", Object{"markets": []any{kMarket("X", "Over 220.5 points", 220.5, ".5", ".52")}}, now); len(qs) != 1 || qs[0].Subject != "" {
		t.Fatalf("game total: %+v", qs)
	}

	ot := Object{"title": "Denver vs Detroit: Overtime", "markets": []any{kMarket("KXNBAOT-26NOV30DENDET-1", "Game goes to overtime", .5, "0.0500", "0.0700")}}
	qs = parseKalshiGame(f, "nba_overtime", ot, now)
	if len(qs) != 1 || qs[0].Legs[0].Label != "Yes" || qs[0].Legs[1].Label != "No" || !strings.HasSuffix(qs[0].Legs[1].Ref, "|no") {
		t.Fatalf("overtime: %+v", qs)
	}
	// NFL's overtime contract has no strike at all.
	nfl, _ := fixture("nfl", "game", "Carolina", "Tampa Bay", now.Add(time.Hour))
	if qs := parseKalshiGame(nfl, "nfl_overtime", Object{"markets": []any{kMarket("KXNFLOT-26NOV30CARTB-Y", "Game goes to overtime", nil, "0.0600", "0.0700")}}, now); len(qs) != 1 {
		t.Fatalf("nfl overtime: %+v", qs)
	}
	// Anything but the one known contract is not an overtime yes/no.
	if qs := parseKalshiGame(f, "nba_overtime", Object{"markets": []any{kMarket("X", "Double overtime", .5, ".05", ".07")}}, now); len(qs) != 0 {
		t.Fatalf("accepted an unknown overtime contract: %+v", qs)
	}

	h2 := Object{"title": "Carolina vs Tampa Bay: 2nd Half Spread", "markets": []any{
		kMarket("KXNFL2HSPREAD-26NOV30CARTB-TB14", "Tampa Bay wins by over 13.5 points", 13.5, "0.0800", "0.1100"),
	}}
	qs = parseKalshiGame(nfl, "nfl_h2_line", h2, now)
	if len(qs) != 1 || qs[0].Market != "nfl_h2_line" {
		t.Fatalf("2nd half spread: %+v", qs)
	}
	if *qs[0].Line != 13.5 || !strings.HasSuffix(qs[0].Legs[1].Ref, "-TB14|yes") {
		t.Fatalf("2nd half spread orientation (CAR +13.5 / TB -13.5): %+v", qs[0])
	}
}

func TestKalshiNewPlayerSeries(t *testing.T) {
	now := time.Now().UTC()
	code := "26NOV30CARTB"
	f, _ := fixture("nfl", "game", "Carolina", "Tampa Bay", now.Add(time.Hour))
	cache := map[string]detail{}
	cache["KXNFLGAME"] = detail{now, []any{Object{"event_ticker": "KXNFLGAME-" + code, "mutually_exclusive": true, "markets": []any{
		Object{"yes_sub_title": "Carolina", "occurrence_datetime": f.Start.Add(3 * time.Hour).Format(time.RFC3339), "yes_ask_dollars": ".4"},
		Object{"yes_sub_title": "Tampa Bay", "yes_ask_dollars": ".6"},
	}}}}
	for _, s := range []string{"SPREAD", "TOTAL"} {
		cache["KXNFL"+s] = detail{now, nil}
	}
	for s := range kalshiPlayer["nfl"] {
		cache["KXNFL"+s] = detail{now, nil}
	}
	for s := range kalshiGameExtra["nfl"] {
		cache["KXNFL"+s] = detail{now, nil}
	}
	cache["KXNFLLONGREC"] = detail{now, []any{Object{"event_ticker": "KXNFLLONGREC-" + code, "markets": []any{
		kMarket("KXNFLLONGREC-26NOV30CARTB-TBEEGBUKA2-18", "Emeka Egbuka: over 17.5 yards", 17.5, "0.4800", "0.5100"),
	}}}}
	cache["KXNFLPASSINT"] = detail{now, []any{Object{"event_ticker": "KXNFLPASSINT-" + code, "markets": []any{
		kMarket("KXNFLPASSINT-26NOV30CARTB-TBBMAYFIELD6-1", "Baker Mayfield: 1+", .5, "0.4600", "0.4700"),
	}}}}
	cache["KXNFLTEAMTOTAL"] = detail{now, []any{Object{"event_ticker": "KXNFLTEAMTOTAL-" + code, "title": "Carolina vs Tampa Bay: Team Total", "markets": []any{
		kMarket("KXNFLTEAMTOTAL-26NOV30CARTB-TB24", "Tampa Bay over 23.5 points", 23.5, "0.5000", "0.5200"),
	}}}}
	k := &Kalshi{cache: cache}
	b, err := k.Fetch(context.Background(), "nfl")
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]string{}
	for _, q := range b.Quotes {
		got[q.Market] = q.Legs[0].Label
	}
	for key, label := range map[string]string{
		"nfl_player_longest_reception": "emeka egbuka Over 17.5",
		"nfl_player_interceptions":     "baker mayfield Over 0.5",
		"nfl_team_total_points":        "TB Over 23.5",
	} {
		if !strings.EqualFold(got[key], label) {
			t.Errorf("%s: got %q want %q (all %v)", key, got[key], label, got)
		}
	}

	nba, _ := fixture("nba", "game", "Denver", "Detroit", now.Add(time.Hour))
	cache = map[string]detail{}
	nbaCode := "26NOV30DENDET"
	cache["KXNBAGAME"] = detail{now, []any{Object{"event_ticker": "KXNBAGAME-" + nbaCode, "mutually_exclusive": true, "markets": []any{
		Object{"yes_sub_title": "Denver", "occurrence_datetime": nba.Start.Add(3 * time.Hour).Format(time.RFC3339), "yes_ask_dollars": ".4"},
		Object{"yes_sub_title": "Detroit", "yes_ask_dollars": ".6"},
	}}}}
	for _, s := range []string{"SPREAD", "TOTAL"} {
		cache["KXNBA"+s] = detail{now, nil}
	}
	for s := range kalshiPlayer["nba"] {
		cache["KXNBA"+s] = detail{now, nil}
	}
	for s := range kalshiNBAGame {
		cache["KXNBA"+s] = detail{now, nil}
	}
	for s := range kalshiGameExtra["nba"] {
		cache["KXNBA"+s] = detail{now, nil}
	}
	inactive := kMarket("KXNBA2D-26NOV30DENDET-DETKHUERTERSF", "Kevin Huerter", .5, "0", "0.45")
	inactive["status"] = "inactive"
	cache["KXNBA2D"] = detail{now, []any{Object{"event_ticker": "KXNBA2D-" + nbaCode, "markets": []any{
		kMarket("KXNBA2D-26NOV30DENDET-DENCJOHNSON23", "Cameron Johnson", .5, "0.0100", "0.0300"),
		inactive,
	}}}}
	cache["KXNBASTOCK"] = detail{now, []any{Object{"event_ticker": "KXNBASTOCK-" + nbaCode, "markets": []any{
		kMarket("KXNBASTOCK-26NOV30DENDET-DETPREED7-2", "Paul Reed: 2+", 1.5, "0.0900", "0.1000"),
	}}}}
	k = &Kalshi{cache: cache}
	b, err = k.Fetch(context.Background(), "nba")
	if err != nil {
		t.Fatal(err)
	}
	got = map[string]string{}
	n := 0
	for _, q := range b.Quotes {
		if q.Market == "nba_player_double_double" {
			n++
		}
		got[q.Market] = q.Legs[0].Label
	}
	if n != 1 || !strings.EqualFold(got["nba_player_double_double"], "cameron johnson Over 0.5") {
		t.Errorf("double double: %d %q", n, got["nba_player_double_double"])
	}
	if !strings.EqualFold(got["nba_player_stl_blk"], "paul reed Over 1.5") {
		t.Errorf("steals + blocks: %q", got["nba_player_stl_blk"])
	}
}
