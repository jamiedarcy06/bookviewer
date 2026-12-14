package feeds

import (
	"bookviewer/internal/domain"
	"sort"
	"testing"
	"time"
)

func spellBatch(venue string, f domain.Fixture, subjects ...string) domain.Batch {
	b := domain.Batch{Venue: venue, Sport: f.Sport, At: time.Now(), Fixtures: []domain.Fixture{f}}
	for _, s := range subjects {
		q := total(f, f.Sport+"_player_receptions", s, 3.5, domain.Leg{}, domain.Leg{}, b.At)
		q.Legs[0].Odds, q.Legs[1].Odds = 1.9, 1.9
		b.Quotes = append(b.Quotes, q)
	}
	return b
}

func subjects(b domain.Batch) []string {
	out := []string{}
	seen := map[string]bool{}
	for _, q := range b.Quotes {
		if !seen[q.Subject] {
			seen[q.Subject] = true
			out = append(out, q.Subject)
		}
		if q.Legs[0].Label != q.Subject+" Over 3.5" {
			t := q.Legs[0].Label
			panic("leg label not relabelled: " + t)
		}
	}
	sort.Strings(out)
	return out
}

func eq(a []string, b ...string) bool {
	sort.Strings(b)
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// Live 2026-11-22: TAB's scorer list "Brian Thomas" beside its own "Brian
// Thomas Jr" props; BestBook's "N Alexander Walker" beside the full name.
func TestSpellingsFoldOneBooksOwnVariants(t *testing.T) {
	var s Spellings
	nfl, _ := fixture("nfl", "x", "Jacksonville Jaguars", "New York Giants", time.Now().Add(time.Hour))
	got := subjects(s.Fold(spellBatch("tab", nfl, "brian thomas", "brian thomas jr", "kevin coleman", "kevin coleman jr", "k coleman", "keon coleman")))
	if !eq(got, "brian thomas jr", "kevin coleman jr", "k coleman", "keon coleman") {
		t.Fatal(got)
	}
	// Two different suffixes: left alone.
	if got := subjects(s.Fold(spellBatch("tab", nfl, "x y", "x y jr", "x y iii"))); !eq(got, "x y", "x y jr", "x y iii") {
		t.Fatal(got)
	}
	// Initials fold only on a screen feed, and only to a unique full name.
	nba, _ := fixture("nba", "y", "Atlanta Hawks", "Detroit Pistons", time.Now().Add(time.Hour))
	if got := subjects(s.Fold(spellBatch("bestbook", nba, "n alexander walker", "nickeil alexander walker", "j smith", "jalen smith", "jabari smith"))); !eq(got, "nickeil alexander walker", "j smith", "jalen smith", "jabari smith") {
		t.Fatal(got)
	}
	if got := subjects(s.Fold(spellBatch("tab", nba, "n alexander walker", "nickeil alexander walker"))); !eq(got, "n alexander walker", "nickeil alexander walker") {
		t.Fatal(got)
	}
	// "Jay X" and "Jaylen X" in one book are two people: never folded here.
	if got := subjects(s.Fold(spellBatch("bestbook", nba, "jay huff", "jaylen huff"))); !eq(got, "jay huff", "jaylen huff") {
		t.Fatal(got)
	}
}

// Live 2026-11-22 (Liverpool v Man United, Brighton v Hull): Novig's legal
// names, TAB/PointsBet short forms.
func TestSpellingsEPLAgainstOtherVenues(t *testing.T) {
	var s Spellings
	f, ok := fixture("epl", "z", "Liverpool", "Manchester United", time.Now().Add(time.Hour))
	if !ok {
		t.Fatal("fixture")
	}
	canon := []string{"bruno fernandes", "diogo dalot", "victor munoz", "andrey santos", "virgil van dijk", "noussair mazraoui", "brooke norton cuffy", "lucas gourna douath", "alisson", "jalen smith"}
	for _, v := range []string{"bet365", "draftkings"} {
		s.Fold(spellBatch(v, f, canon...))
	}
	// A name only one other venue uses is not established.
	s.Fold(spellBatch("bovada", f, "matheus cunha"))
	got := subjects(s.Fold(spellBatch("novig", f,
		"bruno miguel borges fernandes", "jose diogo dalot teixeira", "victor munoz villanueva",
		"andrey nascimento dos santos", "alisson ramses becker", "matheus santos carneiro da cunha", "joao pedro loureiro da costa")))
	if !eq(got, "bruno fernandes", "diogo dalot", "victor munoz", "andrey santos", "alisson", "matheus santos carneiro da cunha", "joao pedro loureiro da costa") {
		t.Fatal(got)
	}
	got = subjects(s.Fold(spellBatch("pointsbet", f, "van dijk", "mazraoui", "brooke n cuffy", "lg douath", "j smith")))
	if !eq(got, "virgil van dijk", "noussair mazraoui", "brooke norton cuffy", "lucas gourna douath", "jalen smith") {
		t.Fatal(got)
	}
	// Two names fit: nothing.
	s.Fold(spellBatch("bet365", f, "jabari smith"))
	s.Fold(spellBatch("draftkings", f, "jabari smith"))
	if got := subjects(s.Fold(spellBatch("tab", f, "j smith"))); !eq(got, "j smith") {
		t.Fatal(got)
	}
	// A spelling another venue already uses is established: untouched.
	h, _ := fixture("epl", "v", "Arsenal", "Chelsea", time.Now().Add(time.Hour))
	s.Fold(spellBatch("fanduel", h, "van dijk")) // before anyone else priced the game
	for _, v := range []string{"bet365", "draftkings"} {
		s.Fold(spellBatch(v, h, "virgil van dijk"))
	}
	if got := subjects(s.Fold(spellBatch("betmgm", h, "van dijk"))); !eq(got, "van dijk") {
		t.Fatal(got)
	}
	// Never across sports or other games.
	g, _ := fixture("epl", "w", "Brighton & Hove Albion", "Hull City", time.Now().Add(time.Hour))
	if got := subjects(s.Fold(spellBatch("novig", g, "bruno miguel borges fernandes"))); !eq(got, "bruno miguel borges fernandes") {
		t.Fatal(got)
	}
}

func TestEPLCompatible(t *testing.T) {
	for _, c := range []struct {
		a, b string
		ok   bool
	}{
		{"ruben dos santos gato alves dias", "ruben dias", true},
		{"sindre egeli", "sindre walle egeli", true},
		{"calvert lewin", "dominic calvert lewin", true},
		{"forster", "fraser forster", true},
		{"ruben dias", "ruben neves", false},
		{"santos", "andrey santos", true},
		{"andrey", "andrey santos", false},
		{"james", "reece james", true},
		{"reece james", "daniel james", false},
		{"lg douath", "lucas gourna douath", true},
		{"l douath", "lucas gourna douath", false},
		{"ben white", "ben white", false},
	} {
		if got := eplCompatible(c.a, c.b); got != c.ok {
			t.Errorf("%q ~ %q = %v", c.a, c.b, got)
		}
	}
}

// TAB cuts names at 11 characters (live NBA cards, journal 2026-11-14..22).
func TestTABTruncatedNames(t *testing.T) {
	roster := map[string]bool{"victor wembanyama": true, "brandin podziemski": true, "donovan mitchell": true, "vj edgecombe": true, "julian champagnie": true, "chris blackwell": true, "brice sensabaugh": true}
	for label, want := range map[string]string{
		"V Wembanyam Over 22.5": "victor wembanyama Over 22.5",
		"B Podziemsk Over 3.5":  "brandin podziemski Over 3.5",
		"Don Mitchel Over 27.5": "donovan mitchell Over 27.5",
		"VJ Edgecomb Over 15.5": "vj edgecombe Over 15.5",
		"Jul Champ Over 9.5":    "julian champagnie Over 9.5",
		"B Sensabaug Over 1.5":  "brice sensabaugh Over 1.5",
		"C Black Over 4.5":      "C Black Over 4.5", // under the cap: never Blackwell
	} {
		if got := tabPlayerLabel(label, roster); got != want {
			t.Errorf("%q -> %q, want %q", label, got, want)
		}
	}
}
