package feeds

import (
	"fmt"
	"testing"
	"time"
)

// Sportsbet's NCAAB card names its game winner "Moneyline" (NBA: "Head to
// Head") and its team totals only as numbered "{School} Alternate Total
// Points N" ladders; both went unmapped, so every NCAAB game showed an empty
// Sportsbet moneyline. Captured live 2026-12-01, Montana @ Arizona State.
func TestSportsbetNCAABCard(t *testing.T) {
	data := nbaCapture(t, "ncaab_sportsbet_card")
	f, ok := fixture("ncaab", "11227897", "Arizona State", "Montana", time.Date(2026, 12, 1, 2, 0, 0, 0, time.UTC))
	if !ok || f.TeamA != "ASU" || f.TeamB != "MONT" {
		t.Fatalf("fixture %+v", f)
	}
	got := map[string][]string{}
	for _, q := range uniqueQuotes(parseSportsbet(f, arr(data["markets"]), f.Start.Add(-time.Hour))) {
		line := ""
		if q.Line != nil {
			line = fmt.Sprint(*q.Line)
		}
		got[q.Market] = append(got[q.Market], fmt.Sprintf("%s %s=%v / %s=%v", line, q.Legs[0].Label, q.Legs[0].Odds, q.Legs[1].Label, q.Legs[1].Odds))
	}
	if ml := got["match_winner"]; len(ml) != 1 || ml[0] != " Arizona State Sun Devils=1.01 / Montana Grizzlies=15" {
		t.Fatalf("moneyline %v", ml)
	}
	// Six rungs per school, each that school's own points.
	tt := got["ncaab_team_total_points"]
	if len(tt) != 12 {
		t.Fatalf("team totals %v", tt)
	}
	want := map[string]bool{"63.5 MONT Over 63.5=2.5 / MONT Under 63.5=1.46": true, "84.5 ASU Over 84.5=2.25 / ASU Under 84.5=1.55": true}
	for _, s := range tt {
		delete(want, s)
	}
	if len(want) != 0 {
		t.Fatalf("missing %v in %v", want, tt)
	}
	if len(got["ncaab_total_odd_even"]) != 1 || len(got["ncaab_h1_total_odd_even"]) != 1 {
		t.Fatalf("odd/even %v %v", got["ncaab_total_odd_even"], got["ncaab_h1_total_odd_even"])
	}
	// Still unmapped: 2nd-half markets (Sportsbet's overtime rule unconfirmed),
	// a team's odd/even, period winners, margins, first-4-minutes.
	for k := range got {
		switch k {
		case "match_winner", "ncaab_line", "ncaab_total_points", "ncaab_h1_total_points", "ncaab_team_total_points", "ncaab_total_odd_even", "ncaab_h1_total_odd_even":
		default:
			t.Errorf("unexpected market %s %v", k, got[k])
		}
	}
	// A school that isn't in the game never lands as a team total.
	if key, _ := sbBasketballGame(f, "Montana State Alternate Total Points 1"); key != "" {
		t.Fatalf("Montana State in Montana's game -> %q", key)
	}
}
