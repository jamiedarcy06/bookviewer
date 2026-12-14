package feeds

import (
	"strconv"
	"testing"
	"time"
)

// Market names read off live NFL cards 2026-11-22 (Mappings page audit).
func TestNFLMarketNames(t *testing.T) {
	f, ok := fixture("nfl", "x", "Miami Dolphins", "Buffalo Bills", time.Date(2026, 11, 22, 18, 0, 0, 0, time.UTC))
	if !ok {
		t.Fatal("fixture")
	}
	cases := []struct{ venue, name, key, hint string }{
		// The basketball-only period guard swallowed these until 2026-11-22.
		{"ladbrokes", "1st Half Miami Dolphins Total", "nfl_h1_team_total_points", "MIA"},
		{"ladbrokes", "1st Quarter Buffalo Bills Total", "nfl_q1_team_total_points", "BUF"},
		{"ladbrokes", "Buffalo Bills Total", "nfl_team_total_points", "BUF"},
		{"ladbrokes", "2nd Half Miami Dolphins Total", "", ""},
		{"ladbrokes", "3rd Quarter Miami Dolphins Total", "", ""},
	}
	for _, c := range cases {
		key, hint, _ := auMarket(f, c.venue, c.name)
		if key != c.key || (c.hint != "" && hint != c.hint) {
			t.Errorf("%s %q -> %q %q, want %q %q", c.venue, c.name, key, hint, c.key, c.hint)
		}
	}
}

func TestSportsbetFootballGame(t *testing.T) {
	f, _ := fixture("nfl", "x", "New York Jets", "Los Angeles Chargers", time.Date(2026, 11, 22, 21, 5, 0, 0, time.UTC))
	cases := []struct{ name, key, subject string }{
		{"NY Jets Total Points", "nfl_team_total_points", "NYJ"},
		{"1st Half LA Chargers Total Points", "nfl_h1_team_total_points", "LAC"},
		{"2nd Half NY Jets Total Points", "", ""}, // overtime rule unconfirmed
		{"Total Touchdowns Scored", "nfl_total_touchdowns", ""},
		{"Total Touchdowns 1st Half", "nfl_h1_total_touchdowns", ""},
		{"3rd Quarter Handicap", "nfl_q3_line", ""},
		{"4th Quarter Total", "nfl_q4_total_points", ""},
		{"Will there be Overtime?", "nfl_overtime", ""},
		{"Second Half Handicap", "", ""},
		{"Second Half Total", "", ""},
		{"2nd Quarter Winner", "", ""},
	}
	for _, c := range cases {
		key, subject := sbFootballGame(f, c.name)
		if key != c.key || subject != c.subject {
			t.Errorf("%q -> %q %q, want %q %q", c.name, key, subject, c.key, c.subject)
		}
	}
	// End to end: a team total and total touchdowns price as two-ways.
	sel := func(name string, h float64, odds float64) any {
		return map[string]any{"name": name, "statusCode": "A", "unformattedHandicap": h, "displayHandicap": "+" + fmtLine(h), "price": map[string]any{"winPrice": odds}}
	}
	markets := []any{
		map[string]any{"name": "NY Jets Total Points", "selections": []any{sel("Over", 19.5, 1.82), sel("Under", 19.5, 1.91)}},
		map[string]any{"name": "Total Touchdowns Scored", "selections": []any{sel("Over", 4.5, 1.88), sel("Under", 4.5, 1.85)}},
	}
	got := map[string]string{}
	for _, q := range parseSportsbet(f, markets, f.Start.Add(-time.Hour)) {
		got[q.Market] = q.Legs[0].Label + " / " + q.Legs[1].Label
	}
	if got["nfl_team_total_points"] != "NYJ Over 19.5 / NYJ Under 19.5" || got["nfl_total_touchdowns"] != "Over 4.5 / Under 4.5" {
		t.Fatalf("%v", got)
	}
}

// Kambi football, shapes from the live Jets @ Chargers card 2026-11-22.
func TestKambiFootballMarkets(t *testing.T) {
	f, _ := fixture("nfl", "1028824833", "Los Angeles Chargers", "New York Jets", time.Date(2026, 11, 22, 21, 5, 0, 0, time.UTC))
	ou := func(name string, line float64, over, under float64) any {
		return map[string]any{"criterion": map[string]any{"englishLabel": name}, "outcomes": []any{
			map[string]any{"type": "OT_OVER", "label": "Over", "line": line * 1000, "odds": over * 1000, "status": "OPEN", "id": 1},
			map[string]any{"type": "OT_UNDER", "label": "Under", "line": line * 1000, "odds": under * 1000, "status": "OPEN", "id": 2},
		}}
	}
	offers := []any{
		ou("Total Points by New York Jets - 1st Half", 8.5, 1.73, 2.02),
		ou("Total Points by Los Angeles Chargers - Quarter 1", 3.5, 2.0, 1.71),
		ou("Total Touchdowns - Including Overtime", 4.5, 1.9, 1.78),
		ou("Total Touchdowns - 1st Half", 2.5, 2.4, 1.48),
		ou("Total Touchdowns by New York Jets - Including Overtime", 1.5, 1.44, 2.5),
		ou("Total Touchdowns by Los Angeles Chargers - 1st Half", 1.5, 2.45, 1.47),
		ou("Total Points - 2nd Half - Including Overtime", 20.5, 1.85, 1.85),
		map[string]any{"criterion": map[string]any{"englishLabel": "To go into Overtime"}, "outcomes": []any{
			map[string]any{"type": "OT_YES", "label": "Yes", "odds": 11000.0, "status": "OPEN", "id": 3},
			map[string]any{"type": "OT_NO", "label": "No", "odds": 1030.0, "status": "OPEN", "id": 4},
		}},
		map[string]any{"criterion": map[string]any{"englishLabel": "10+ Receptions By The Player - First Half"}, "outcomes": []any{
			map[string]any{"type": "OT_YES", "label": "Yes", "participant": "Garrett Wilson", "line": 2000.0, "odds": 1270.0, "status": "OPEN", "id": 5},
		}},
		map[string]any{"criterion": map[string]any{"englishLabel": "20+ Receiving Yards By The Player - First Half"}, "outcomes": []any{
			map[string]any{"type": "OT_YES", "label": "Yes", "participant": "Adonai Mitchell", "line": 20000.0, "odds": 1950.0, "status": "OPEN", "id": 6},
		}},
		// Not a stat any other book's first-half props carry.
		map[string]any{"criterion": map[string]any{"englishLabel": "10+ Rush Attempts By The Player - First Half"}, "outcomes": []any{
			map[string]any{"type": "OT_YES", "label": "Yes", "participant": "Breece Hall", "line": 10000.0, "odds": 1500.0, "status": "OPEN", "id": 7},
		}},
	}
	got := map[string]string{}
	for _, q := range parseKambi(f, offers, f.Start.Add(-time.Hour)) {
		line := ""
		if q.Line != nil {
			line = fmtLine(*q.Line)
		}
		got[q.Market+"|"+q.Subject+"|"+line] = q.Legs[0].Label + "/" + q.Legs[1].Label
	}
	want := map[string]string{
		"nfl_h1_team_total_points|NYJ|8.5":             "NYJ Over 8.5/NYJ Under 8.5",
		"nfl_q1_team_total_points|LAC|3.5":             "LAC Over 3.5/LAC Under 3.5",
		"nfl_total_touchdowns||4.5":                    "Over 4.5/Under 4.5",
		"nfl_h1_total_touchdowns||2.5":                 "Over 2.5/Under 2.5",
		"nfl_team_total_touchdowns|NYJ|1.5":            "NYJ Over 1.5/NYJ Under 1.5",
		"nfl_h1_team_total_touchdowns|LAC|1.5":         "LAC Over 1.5/LAC Under 1.5",
		"nfl_h2_total_points||20.5":                    "Over 20.5/Under 20.5",
		"nfl_overtime||":                               "Yes/No",
		"nfl_player_h1_receptions|garrett wilson|1.5":  "garrett wilson Over 1.5/garrett wilson Under 1.5",
		"nfl_player_h1_rec_yards|adonai mitchell|19.5": "adonai mitchell Over 19.5/adonai mitchell Under 19.5",
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %q, want %q", k, got[k], v)
		}
	}
	for k := range got {
		if want[k] == "" {
			t.Errorf("unexpected %s", k)
		}
	}
}

func fmtLine(v float64) string { return strconv.FormatFloat(v, 'f', -1, 64) }
