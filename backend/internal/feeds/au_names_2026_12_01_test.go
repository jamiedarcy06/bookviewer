package feeds

import (
	"bookviewer/internal/domain"
	"testing"
	"time"
)

// Market names read off the live unmapped list on 2026-12-01.
func TestAUNames20261201(t *testing.T) {
	now := time.Now()
	nfl, _ := fixture("nfl", "game", "Carolina Panthers", "Tampa Bay Buccaneers", now.Add(time.Hour))
	nba, _ := fixture("nba", "game", "Denver Nuggets", "Detroit Pistons", now.Add(time.Hour))

	key, _, _, n := sbMarket(nfl, "Player To Record a 20+ yard reception")
	if key != "nfl_player_longest_reception" || n != 20 {
		t.Fatalf("sportsbet longest reception: %q %v", key, n)
	}
	// A 20+ yard catch = longest reception Over 19.5, priced on the Over.
	qs := parseSportsbet(nfl, []any{Object{"name": "Player To Record a 20+ yard reception", "selections": []any{
		Object{"name": "Jalen Coker", "statusCode": "A", "price": Object{"winPrice": 2.5}},
	}}}, now)
	if len(qs) != 1 || *qs[0].Line != 19.5 || qs[0].Legs[0].Odds != 2.5 || qs[0].Subject == "" {
		t.Fatalf("sportsbet longest reception quote: %+v", qs)
	}
	if key, _, _, _ := sbMarket(nba, "Player To Record a 20+ yard reception"); key != "" {
		t.Fatalf("basketball took a football market: %q", key)
	}

	for _, c := range []struct {
		f           domain.Fixture
		venue, name string
		want        string
	}{
		{nba, "ladbrokes", "2nd Quarter Line", "nba_q2_line"},
		{nba, "pointsbet", "Home Total 1st Quarter", "nba_q1_team_total_points"},
		{nba, "pointsbet", "Away Total 1st Quarter", "nba_q1_team_total_points"},
		{nfl, "pointsbet", "HOMETEAM Total 1st Half", "nfl_h1_team_total_points"},
		{nfl, "pointsbet", "AWAYTEAM Total 1st Half", "nfl_h1_team_total_points"},
	} {
		if got, _, _ := auMarket(c.f, c.venue, c.name); got != c.want {
			t.Errorf("%s %q: got %q want %q", c.venue, c.name, got, c.want)
		}
	}
	// A team total whose legs don't name the team is dropped, never guessed.
	sels := []auSelection{{Label: "Over 28.5", Leg: domain.Leg{Odds: 1.9}}, {Label: "Under 28.5", Leg: domain.Leg{Odds: 1.9}}}
	if qs := auQuotes(nba, "nba_q1_team_total_points", "", 0, sels, now); len(qs) != 0 {
		t.Fatalf("teamless team total accepted: %+v", qs)
	}
}
