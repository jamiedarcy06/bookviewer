package identity

import "testing"

func TestPlayerAliasesStayExplicit(t *testing.T) {
	for alias, canonical := range playerAliases {
		if Player(alias) != canonical || Player(canonical) != canonical {
			t.Fatalf("unstable alias %s", alias)
		}
	}
	for _, name := range []string{"John Smith Jr", "John Smith Sr", "J Smith"} {
		if Player(name) != Normalize(name, false) {
			t.Fatal("unverified person merged", name)
		}
	}
}

func TestIdentity(t *testing.T) {
	for _, c := range []struct{ sport, name, want string }{{"nba", "Los Angeles C", "LAC"}, {"nfl", "New York", ""}, {"nba", "Pistons", "DET"}, {"nba", "Lakers Clippers", ""}, {"ncaab", "Miami (OH)", "M-OH"}, {"ncaaf", "Kansas Wesleyan Coyotes", ""}, {"ncaab", "Penn State-Schuylkill Nittany Lions", ""}, {"ncaab", "Briar Cliff", ""}} {
		got := Resolve(c.sport, c.name)
		if got != c.want {
			t.Errorf("%s %q: %q want %q", c.sport, c.name, got, c.want)
		}
	}
}
func TestEveryVerifiedSpelling(t *testing.T) {
	for sport, table := range tables {
		for name, want := range table.Lookup {
			if got := Resolve(sport, name); got != want {
				t.Errorf("%s %q: %q want %q", sport, name, got, want)
			}
		}
	}
}

func TestPlayerSpellingFolds(t *testing.T) {
	for raw, want := range map[string]string{
		"P.J. Washington": "pj washington", "PJ Washington": "pj washington", "P J Washington Jr": "pj washington jr",
		"Royce O'Neale": "royce oneale", "Royce ONeale": "royce oneale", "Terrence Shannon Jr Jr": "terrence shannon jr",
		"J Smith": "j smith", "De'Andre Hunter": "deandre hunter", "S Gilgeous-Alexander": "shai gilgeous alexander",
	} {
		if got := Player(raw); got != want {
			t.Errorf("%q: %q want %q", raw, got, want)
		}
	}
}

// 2026-11-22 orphan sweep: letters NFKD leaves whole, PointsBet's "ll" for II.
func TestPlayerFoldsLatinLettersAndElls(t *testing.T) {
	for raw, want := range map[string]string{
		"Pascal Groß":      "pascal gross",
		"Ferdi Kadıoğlu":   "ferdi kadioglu",
		"Martin Ødegaard":  "martin odegaard",
		"Ollie Gordon ll":  "ollie gordon ii",
		"Nickeil A-Walker": "nickeil alexander walker",
		"Will Ll":          "will ll", // two tokens: a name, not a suffix
	} {
		if got := Player(raw); got != want {
			t.Errorf("%q -> %q, want %q", raw, got, want)
		}
	}
	if got := EPLPlayer("Bruno Miguel Borges Fernandes"); got != "bruno fernandes" {
		t.Error(got)
	}
}
