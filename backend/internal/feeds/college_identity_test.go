package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"bookviewer/internal/identity"
	"context"
	"testing"
	"time"
)

func TestCollegeFixtureIdentityGuards(t *testing.T) {
	start := time.Now().Add(time.Hour)
	f, ok := fixture("ncaab", "miami", "Miami (OH)", "Miami (FL)", start)
	if !ok || f.TeamA == f.TeamB {
		t.Fatal("distinct Miami schools did not resolve", f)
	}
	for _, name := range []string{"Tigers", "Kansas Wesleyan Coyotes", "Penn State-Schuylkill Nittany Lions", "Penn State-Scranton Nittany Lions", "Penn State-York Nittany Lions", "St. Francis IL Fighting Saints", "Haskell Jayhawks", "Briar Cliff", "Arkansas Little Rock Wildcats"} {
		if _, ok := fixture("ncaab", "excluded", name, "Duke Blue Devils", start); ok {
			t.Fatalf("unsafe school matched: %s", name)
		}
		if CollegeUnresolvedNames()["ncaab"][name] != "excluded" {
			t.Fatalf("rejected school missing from audit: %s", name)
		}
	}
	copy := CollegeUnresolvedNames()
	delete(copy["ncaab"], "Briar Cliff")
	if CollegeUnresolvedNames()["ncaab"]["Briar Cliff"] != "excluded" {
		t.Fatal("audit caller mutated shared state")
	}
}

func TestLadbrokesCollegeLeagueNames(t *testing.T) {
	for _, name := range []string{"NCAA", "NCAA Men's"} {
		if !ladbrokesLeague("ncaab", name) {
			t.Fatal("men's college league excluded", name)
		}
	}
	for _, name := range []string{"NCAA Women's", "NCAA Women", "NCAA Futures", "NBA", ""} {
		if ladbrokesLeague("ncaab", name) {
			t.Fatal("wrong competition accepted", name)
		}
	}
}

func TestCollegePowerGate(t *testing.T) {
	start := time.Now().Add(time.Hour)
	if _, ok := fixture("ncaab", "small", "Little Rock Trojans", "Southeast Missouri State Redhawks", start); ok {
		t.Fatal("small-conference game listed")
	}
	if _, ok := fixture("ncaab", "buy", "Michigan Wolverines", "Mississippi Valley State Delta Devils", start); !ok {
		t.Fatal("power v small game dropped")
	}
	if _, ok := fixture("ncaaf", "nd", "Notre Dame Fighting Irish", "Navy Midshipmen", start); !ok {
		t.Fatal("Notre Dame game dropped")
	}
	if _, ok := fixture("nba", "nba", "Boston Celtics", "New York Knicks", start); !ok {
		t.Fatal("NBA gated")
	}
}

func TestCollegeLiveSpellingsJoinAcrossVenues(t *testing.T) {
	// Spelling identity, not the power gate: these are two small schools.
	defer func(v bool) { identity.AllCollegeGames = v }(identity.AllCollegeGames)
	identity.AllCollegeGames = true
	now := time.Now()
	e := engine.New(nil, fair.Default())
	for i, names := range [][2]string{
		{"Little Rock Trojans", "Southeast Missouri State Redhawks"},
		{"SE Missouri St", "Arkansas Little Rock"},
		{"Arkansas Little Rock Trojans", "Southeast Missouri"},
	} {
		venue := []string{"pinnacle", "tab", "sportsbet"}[i]
		f, ok := fixture("ncaab", venue, names[0], names[1], now.Add(time.Hour+time.Duration(i)*time.Minute))
		if !ok {
			t.Fatal("unresolved live school spelling", names)
		}
		q := domain.Quote{Fixture: f.ID, Market: "match_winner", Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Label: f.NameA, Odds: 2}, {Label: f.NameB, Odds: 2}}}
		if err := e.Apply(context.Background(), domain.Batch{Venue: venue, Sport: "ncaab", At: now, Fixtures: []domain.Fixture{f}, Quotes: []domain.Quote{q}}); err != nil {
			t.Fatal(err)
		}
	}
	ms := e.Markets(now)
	if len(ms) != 1 || len(ms[0].Quotes) != 3 || ms[0].Fixture.TeamA != "LR" || ms[0].Fixture.TeamB != "SEMO" {
		t.Fatal("school aliases split or joined the wrong fixture", ms)
	}
}
