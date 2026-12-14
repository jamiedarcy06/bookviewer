package feeds

import (
	"bookviewer/internal/domain"
	"encoding/json"
	"os"
	"testing"
	"time"
)

func TestPointsBetAustralianCard(t *testing.T) {
	raw, err := os.ReadFile("testdata/australian/pointsbet_nfl.json")
	if err != nil {
		t.Fatal(err)
	}
	var saved struct {
		Fixture domain.Fixture
		At      time.Time
		Card    Object
	}
	if err := json.Unmarshal(raw, &saved); err != nil {
		t.Fatal(err)
	}
	qs := parsePointsBet(saved.Fixture, saved.Card, saved.At)
	keys := map[string]int{}
	for _, q := range qs {
		if err := q.Validate(); err != nil {
			t.Fatal(err)
		}
		keys[q.Market]++
		if q.Observed != saved.At {
			t.Fatal("lost acquisition timestamp")
		}
		for _, l := range q.Legs[:2] {
			if l.Via != "" {
				t.Fatal("AU quote marked as screen")
			}
		}
		if q.Market == "match_winner" && (q.Legs[0].Odds != 2.45 || q.Legs[1].Odds != 1.57) {
			t.Fatal("changed native decimal prices", q)
		}
		if q.Market == "nfl_team_total_points" && q.Subject != "ATL" && q.Subject != "CIN" {
			t.Fatal("unresolved team", q)
		}
	}
	for _, key := range []string{"match_winner", "nfl_line", "nfl_total_points", "nfl_team_total_points", "nfl_player_pass_yards", "nfl_player_receptions", "nfl_player_touchdowns"} {
		if keys[key] == 0 {
			t.Fatal("missing verified market", key, keys)
		}
	}
	t.Logf("%d AU markets: %v", len(qs), keys)
	// Suspension/hidden flags remove the prices rather than serving the last price.
	for _, x := range arr(saved.Card["fixedOddsMarkets"]) {
		obj(x)["isOpenForBetting"] = false
	}
	if qs := parsePointsBet(saved.Fixture, saved.Card, saved.At); len(qs) != 0 {
		t.Fatal("suspended markets priced")
	}
}

func TestPTORegionalBooksDoNotReplaceAustralia(t *testing.T) {
	for site, want := range map[string]string{"LADBROKES": "ladbrokesuk", "POINTS_BET": "pointsbetca"} {
		id := ptoBookID(site)
		if id != want || ptoBettable(id) {
			t.Fatal("regional execution collision", site, id)
		}
		if (map[string]bool{"ladbrokes": true, "pointsbet": true, "tab": true})[id] {
			t.Fatal("direct feed hides regional book")
		}
		if ptoBookName(id, "original") == "original" {
			t.Fatal("regional label missing")
		}
	}
}
