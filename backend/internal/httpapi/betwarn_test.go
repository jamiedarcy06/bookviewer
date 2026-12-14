package httpapi

import (
	"bookviewer/internal/domain"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestBetCheckConflictsAndBalance(t *testing.T) {
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "research"), 0700); err != nil {
		t.Fatal(err)
	}
	// Cade traded from ORL to DET: his latest game decides.
	results := `{
	 "g1": {"sport":"nba","start_ts":100,"players":{"1":{"name":"Cade Cunningham","team":"ORL"}}},
	 "g2": {"sport":"nba","start_ts":200,"players":{"1":{"name":"Cade Cunningham","team":"DET"},"2":{"name":"Paolo Banchero","team":"ORL"},"3":{"name":"Kelly Oubre Jr.","team":"PHI"}}}
	}`
	if err := os.WriteFile(filepath.Join(dir, "research", "results.json"), []byte(results), 0600); err != nil {
		t.Fatal(err)
	}
	s, err := OpenBetLog(filepath.Join(dir, "bet-log.json"), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	fx := domain.Fixture{ID: "fx", Sport: "nba", TeamA: "DET", TeamB: "ORL", NameA: "Detroit Pistons", NameB: "Orlando Magic", Start: time.Now().Add(time.Hour)}
	line := 24.5
	mk := func(key, subject string) domain.Market {
		return domain.Market{ID: key + subject, Fixture: fx, Key: key, Subject: subject, Line: &line}
	}
	at := 0
	open := func(book, key, subject string, side int) {
		at++
		r := logRow{"bookie": book, "sport": "nba", "match": "x", "market": key, "selection": key + " " + subject, "price": "1.9", "stake": "10",
			"status": "open", "created_at": time.Unix(int64(at), 0).UTC().Format(time.RFC3339Nano),
			"fixture_id": "fx", "team_a": "DET", "team_b": "ORL", "subject": subject, "side": itoa(side)}
		if err := s.mutate("bets", "", "POST", r); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.mutate("ledger", "", "POST", logRow{"bookie": "sportsbet", "kind": "deposit", "amount": "100", "created_at": time.Now().UTC().Format(time.RFC3339Nano)}); err != nil {
		t.Fatal(err)
	}
	open("sportsbet", "match_winner", "", 1) // Orlando ML

	cases := []struct {
		name string
		m    domain.Market
		side int
		book string
		want int
	}{
		{"DET player Over vs ORL ML", mk("nba_player_points", "cade cunningham"), 0, "sportsbet", 1},
		{"DET player Under vs ORL ML agrees", mk("nba_player_points", "cade cunningham"), 1, "sportsbet", 0},
		{"ORL player Under vs ORL ML", mk("nba_player_points", "Paolo Banchero"), 1, "sportsbet", 1},
		{"ORL player Over agrees", mk("nba_player_points", "paolo banchero"), 0, "sportsbet", 0},
		{"other book never conflicts", mk("nba_player_points", "cade cunningham"), 0, "ladbrokes", 0},
		{"DET spread vs ORL ML", mk("nba_line", ""), 0, "sportsbet", 1},
		{"other side of the same market", mk("match_winner", ""), 0, "sportsbet", 1},
		{"game total is neutral to a ML", mk("nba_total_points", ""), 1, "sportsbet", 0},
		{"unknown player has no team lean", mk("nba_player_points", "nobody here"), 0, "sportsbet", 0},
		{"player on neither team has no team lean", mk("nba_player_points", "kelly oubre"), 0, "sportsbet", 0},
	}
	for _, c := range cases {
		got := s.check(c.m, c.book, c.side)
		if len(got.Conflicts) != c.want {
			t.Errorf("%s: %d conflicts %+v", c.name, len(got.Conflicts), got.Conflicts)
		}
	}
	if c := s.check(mk("nba_player_points", "nobody here"), "sportsbet", 0); len(c.Notes) != 1 {
		t.Errorf("unresolved player should be noted: %+v", c.Notes)
	}

	// Mixed leans aren't a hedge: player Over (DET, more scoring) vs ORL
	// team-total Over (ORL, more scoring).
	open("tab", "nba_team_total_points", "ORL", 0)
	if c := s.check(mk("nba_player_points", "cade cunningham"), "tab", 0); len(c.Conflicts) != 0 {
		t.Errorf("mixed lean flagged: %+v", c.Conflicts)
	}
	// Under on the total vs an ORL team-total Over: opposed on scoring only.
	if c := s.check(mk("nba_total_points", ""), "tab", 1); len(c.Conflicts) != 1 {
		t.Errorf("total Under vs team-total Over: %+v", c.Conflicts)
	}
	// Same player, opposite directions on different stats.
	open("betr", "nba_player_rebounds", "cade cunningham", 1)
	if c := s.check(mk("nba_player_points", "cade cunningham"), "betr", 0); len(c.Conflicts) != 1 {
		t.Errorf("same player Over/Under: %+v", c.Conflicts)
	}

	// Balance: $100 deposited - $10 open on sportsbet = $90; nothing at pointsbet.
	if c := s.check(mk("match_winner", ""), "sportsbet", 0); c.Cash != 90 || !c.Recorded {
		t.Errorf("sportsbet cash %v recorded %v", c.Cash, c.Recorded)
	}
	if c := s.check(mk("match_winner", ""), "pointsbet", 0); c.Cash != 0 || c.Recorded {
		t.Errorf("pointsbet cash %v recorded %v", c.Cash, c.Recorded)
	}
	// Settled bets don't conflict.
	if err := s.mutate("bets", "1", "PATCH", logRow{"status": "lost"}); err != nil {
		t.Fatal(err)
	}
	if c := s.check(mk("nba_player_points", "cade cunningham"), "sportsbet", 0); len(c.Conflicts) != 0 {
		t.Errorf("settled bet conflicted: %+v", c.Conflicts)
	}
}

func itoa(i int) string { return string(rune('0' + i)) }

func TestEVFlagsTakenAndRelated(t *testing.T) {
	s, err := OpenBetLog(filepath.Join(t.TempDir(), "bet-log.json"), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	logBet := func(book, marketID, key, subject string, side int, status string) {
		r := logRow{"bookie": book, "sport": "nba", "match": "x", "market": key, "selection": "s", "price": "1.9", "stake": "10",
			"status": status, "created_at": time.Now().UTC().Format(time.RFC3339Nano), "market_id": marketID,
			"fixture_id": "fx", "team_a": "DET", "team_b": "ORL", "subject": subject, "side": itoa(side)}
		if err := s.mutate("bets", "", "POST", r); err != nil {
			t.Fatal(err)
		}
	}
	logBet("sportsbet", "pts24", "nba_player_points", "Cade Cunningham", 0, "open")
	logBet("tab", "ml", "match_winner", "", 1, "void") // cancelled: never flags
	row := func(id, market, key, subject string, side int, venue string) domain.Opportunity {
		return domain.Opportunity{ID: id, MarketID: market, Market: key, Subject: subject, Side: side, Venue: venue}
	}
	rows := []domain.Opportunity{
		row("exact", "pts24", "nba_player_points", "Cade Cunningham", 0, "sportsbet"),
		row("other-book", "pts24", "nba_player_points", "Cade Cunningham", 0, "ladbrokes"),
		row("other-line", "pts25", "nba_player_points", "cade cunningham", 0, "sportsbet"),
		row("other-side", "pts24", "nba_player_points", "Cade Cunningham", 1, "ladbrokes"),
		row("other-player", "pts-x", "nba_player_points", "Jalen Duren", 0, "ladbrokes"),
		row("voided", "ml", "match_winner", "", 1, "tab"),
		row("other-game", "pts24b", "nba_player_points", "Cade Cunningham", 0, "ladbrokes"),
	}
	fixtures := map[string]string{"pts24": "fx", "pts25": "fx", "pts-x": "fx", "ml": "fx", "pts24b": "fx2"}
	f := s.evFlags(rows, fixtures)
	if len(f.Taken) != 1 || len(f.Taken["exact"]) != 1 {
		t.Fatalf("taken = %+v", f.Taken)
	}
	if len(f.Related) != 2 || len(f.Related["other-book"]) != 1 || len(f.Related["other-line"]) != 1 || f.Related["other-book"][0].Book != "sportsbet" {
		t.Fatalf("related = %+v", f.Related)
	}
	fx := domain.Fixture{ID: "fx", Sport: "nba", TeamA: "DET", TeamB: "ORL", Start: time.Now().Add(time.Hour)}
	if c := s.check(domain.Market{ID: "pts25", Fixture: fx, Key: "nba_player_points", Subject: "Cade Cunningham"}, "ladbrokes", 0); len(c.Duplicates) != 1 {
		t.Fatalf("slip duplicates = %+v", c.Duplicates)
	}
	if c := s.check(domain.Market{ID: "pts25", Fixture: fx, Key: "nba_player_points", Subject: "Cade Cunningham"}, "ladbrokes", 1); len(c.Duplicates) != 0 {
		t.Fatalf("other side flagged as duplicate: %+v", c.Duplicates)
	}
}
