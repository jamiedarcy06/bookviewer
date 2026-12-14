package feeds

import (
	"testing"
	"time"
)

// Market names read off live NBA cards 2026-11-11 (Mappings page audit).
func TestNBAMarketNames(t *testing.T) {
	f, ok := fixture("nba", "x", "Sacramento Kings", "Orlando Magic", time.Date(2026, 11, 11, 3, 10, 0, 0, time.UTC))
	if !ok {
		t.Fatal("fixture")
	}
	cases := []struct{ venue, name, key, hint string }{
		// Ladbrokes period team totals were filed as the game's (Resolve
		// tolerates "1st Half " in front of the team).
		{"ladbrokes", "Orlando Magic Total", "nba_team_total_points", "ORL"},
		{"ladbrokes", "1st Half Orlando Magic Total", "nba_h1_team_total_points", "ORL"},
		{"ladbrokes", "1st Quarter Sacramento Kings Total", "nba_q1_team_total_points", "SAC"},
		{"ladbrokes", "2nd Half Orlando Magic Total", "", ""},
		{"ladbrokes", "1st Half Odd / Even", "nba_h1_total_odd_even", ""},
		{"ladbrokes", "Player Points & Assists O/U - Jase Richardson", "nba_player_pts_ast", "Jase Richardson"},
		{"ladbrokes", "Player Points, Rebounds & Assists O/U - Desmond Bane", "nba_player_pra", "Desmond Bane"},
		{"ladbrokes", "To Have 2+ Blocks", "nba_player_blocks", ""},
		{"ladbrokes", "Player to Have a Double Double", "nba_player_double_double", ""},
		{"tab", "3rd Quarter Line", "nba_q3_line", ""},
		{"tab", "4th Quarter Away Points O/U", "nba_q4_team_total_points", ""},
		{"tab", "1st Half Pick Your Own Total", "nba_h1_total_points", ""},
		{"tab", "Player Steals Over/Under", "nba_player_steals", ""},
		{"tab", "Player Rebounds (1st Quarter)", "nba_player_q1_rebounds", ""},
		{"tab", "2nd Half Line", "", ""},            // overtime rule unconfirmed
		{"tab", "1st Quarter Total Points", "", ""}, // bands
		{"pointsbet", "Spread 1st Quarter", "nba_q1_line", ""},
		{"pointsbet", "AWAYTEAM Total 1st Haf", "nba_h1_team_total_points", ""},
		{"pointsbet", "Moneyline 1st Half", "", ""},
	}
	for _, c := range cases {
		key, hint, _ := auMarket(f, c.venue, c.name)
		if key != c.key || (c.hint != "" && hint != c.hint) {
			t.Errorf("%s %q -> %q %q, want %q %q", c.venue, c.name, key, hint, c.key, c.hint)
		}
	}
	// College plays halves: no quarter key ever.
	cf, _ := fixture("ncaab", "y", "Louisville Cardinals", "Morehead State Eagles", f.Start)
	if key, _, _ := auMarket(cf, "tab", "Player Points (1st Quarter)"); key != "" {
		t.Errorf("ncaab quarter player prop mapped to %q", key)
	}
}

func TestSportsbetBasketballGame(t *testing.T) {
	f, _ := fixture("nba", "x", "Oklahoma City Thunder", "Portland Trail Blazers", time.Date(2026, 11, 11, 4, 10, 0, 0, time.UTC))
	cases := []struct{ name, key, subject string }{
		{"OKC Thunder Total Pts", "nba_team_total_points", "OKC"},
		{"1st Half POR Blazers Total Pts", "nba_h1_team_total_points", "POR"},
		{"3rd Quarter OKC Thunder Total Pts", "nba_q3_team_total_points", "OKC"},
		{"2nd Half OKC Thunder Total Pts", "", ""},
		{"4th Quarter Handicap", "nba_q4_line", ""},
		{"Will there be OverTime?", "nba_overtime", ""},
		{"1st Quarter Winner", "", ""},
	}
	for _, c := range cases {
		key, subject := sbBasketballGame(f, c.name)
		if key != c.key || subject != c.subject {
			t.Errorf("%q -> %q %q, want %q %q", c.name, key, subject, c.key, c.subject)
		}
	}
}
