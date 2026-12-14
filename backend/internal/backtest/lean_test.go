package backtest

import "testing"

func TestSameGameLean(t *testing.T) {
	teams := &Teams{games: map[string]*gameTeams{"g1": {home: "LAL", away: "MIL", homeName: "los angeles lakers", awayName: "milwaukee bucks",
		players: map[string]string{"lebron james": "LAL", "giannis antetokounmpo": "MIL"},
		byLast:  map[string][]playerKey{"james": {{"lebron", "LAL"}}, "antetokounmpo": {{"giannis", "MIL"}}}}}}
	mk := func(id, venue, market, outcome, subject string, side int, at float64) *Bet {
		b := bet(id, venue, subject, side, 1.5, at, "won")
		b.Market, b.Outcome = market, outcome
		b.Pro, b.Lean = teams.proTeam(b)
		return b
	}
	bets := []*Bet{
		mk("ml", "tab", "match_winner", "Los Angeles Lakers", "", 0, 8400),                                           // first: pro LAL
		mk("giaU", "tab", "nba_player_points", "giannis antetokounmpo Under 30.5", "giannis antetokounmpo", 1, 8450), // pro LAL
		mk("spMil", "tab", "nba_line", "Milwaukee Bucks +5.5", "", 1, 8500),                                          // against tab's lean
		mk("lbjU", "sportsbet", "nba_player_points", "Lebron James Under 25.5", "lebron james", 1, 8550),             // pro MIL on a fresh book
		mk("tot", "tab", "nba_total_points", "Over 220.5", "", 0, 8600),                                              // neutral
		mk("ttMil", "sportsbet", "nba_team_total_points", "MIL Over 110.5", "MIL", 0, 8650),                          // pro MIL, sportsbet's lean
		mk("lbjO", "sportsbet", "nba_player_rebounds", "Lebron James Over 7.5", "lebron james", 0, 8700),             // pro LAL: against sportsbet
		mk("who", "tab", "nba_player_assists", "nobody Over 3.5", "nobody", 0, 8750),                                 // unresolved
	}
	r := DefaultRules()
	r.Exposure = "none"
	r.SameGame = "book"
	res, err := Run(bets, r)
	if err != nil {
		t.Fatal(err)
	}
	got := map[string]string{}
	for _, b := range res.Bets {
		got[b.ID] = b.Lean
	}
	want := map[string]string{"ml": "with", "giaU": "with", "lbjU": "against", "tot": "neutral", "ttMil": "against", "who": "unresolved"}
	if len(got) != len(want) {
		t.Errorf("book: %v", got)
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("book %s: %q want %q", k, got[k], v)
		}
	}
	r.SameGame = "game"
	res, _ = Run(bets, r)
	if g := ids(res); len(g) != 5 || !g["lbjO"] || !g["ml"] || !g["giaU"] || !g["tot"] || !g["who"] {
		t.Errorf("game: %v", g)
	}
	r.SameGame = ""
	res, _ = Run(bets, r)
	if len(res.Bets) != len(bets) {
		t.Errorf("off: %d", len(res.Bets))
	}
}

func TestNormName(t *testing.T) {
	g := &gameTeams{players: map[string]string{"aj brown": "PHI", "kelly oubre": "PHI", "nikola jokic": "DEN"},
		byLast: map[string][]playerKey{"whitmore": {{"cameron", "WAS"}}}}
	for _, c := range [][2]string{{"A.J. Brown", "PHI"}, {"Kelly Oubre Jr.", "PHI"}, {"Nikola Jokić", "DEN"}, {"cam whitmore", "WAS"}, {"x y", ""}} {
		if got := g.playerTeam(c[0]); got != c[1] {
			t.Errorf("%s -> %q", c[0], got)
		}
	}
}
