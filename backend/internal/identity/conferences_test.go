package identity

import "testing"

func TestPowerConferences(t *testing.T) {
	for _, c := range []struct{ sport, code, want string }{
		{"ncaab", "DUKE", "ACC"}, {"ncaab", "VILL", "Big East"}, {"ncaab", "KU", "Big 12"},
		{"ncaab", "GONZ", ""}, {"ncaab", "BEL", ""},
		{"ncaaf", "ND", "Independent"}, {"ncaaf", "CONN", ""}, {"ncaaf", "BSU", ""},
		{"nba", "BOS", ""},
	} {
		if got := Conference(c.sport, c.code); got != c.want {
			t.Errorf("Conference(%s, %s) = %q, want %q", c.sport, c.code, got, c.want)
		}
	}
	teams := PowerTeams()
	if len(teams["ncaab"]) < 70 || len(teams["ncaaf"]) < 60 {
		t.Fatalf("short power lists: %d ncaab, %d ncaaf", len(teams["ncaab"]), len(teams["ncaaf"]))
	}
	for sport, names := range teams {
		for _, n := range names {
			if Resolve(sport, n) == "" {
				t.Errorf("%s power team %q is not a display name identity resolves", sport, n)
			}
		}
	}
}
