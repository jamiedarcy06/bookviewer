package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"testing"
	"time"
)

// TAB's O/U and ladder markets shorten the names its N+ markets spell out
// (live card, Sacramento v Orlando / Portland v Oklahoma City, 2026-11-11).
func TestTABShortNamesResolveAgainstCard(t *testing.T) {
	roster := map[string]bool{}
	for _, n := range []string{"Anthony Black", "Alex Caruso", "Jase Richardson", "Isaiah Hartenstein", "Shai G-Alexander", "Wendell Carter Jr.", "DeAndre Hunter", "Franz Wagner", "Desmond Bane"} {
		roster[identity.Player(n)] = true
	}
	for label, want := range map[string]string{
		"Ant Black Over 16.5 Pts": "anthony black Over 16.5 Pts",
		"A Caruso Over 2.5":       "alex caruso Over 2.5",
		"Jas Richdsn Under 9.5":   "jase richardson Under 9.5",
		"I Hartstein Over 8.5":    "isaiah hartenstein Over 8.5",
		"G-Alexander Over 30.5":   "shai gilgeous alexander Over 30.5",
		"W Carter Over 13.5":      "wendell carter Over 13.5",
		"D Hunter Over 12.5":      "deandre hunter Over 12.5",
		"Franz Wagnr Over 20.5":   "franz wagner Over 20.5",
		"Desmnd Bane Over 18.5":   "desmond bane Over 18.5",
		"Anthony Black (ORL)":     "anthony black",
	} {
		if got := tabPlayerLabel(label, roster); got != want {
			t.Errorf("%q -> %q, want %q", label, got, want)
		}
	}
	// Never guessed: no such player, a surname that only extends another
	// ("Black" is not "Blackwell"), or two players fitting the same short form.
	two := map[string]bool{"jalen williams": true, "jaylin williams": true, "chris blackwell": true}
	for _, label := range []string{"J Williams Over 10.5", "C Black Over 4.5", "T Nobody Over 1.5"} {
		if got := tabPlayerLabel(label, two); got != label {
			t.Errorf("%q resolved to %q", label, got)
		}
	}
}

func TestTABPlayerPointsLadderAndMainLine(t *testing.T) {
	f := domain.Fixture{ID: "f", Sport: "nba", TeamA: "SAC", TeamB: "ORL"}
	prop := func(name string, odds float64) any { return map[string]any{"name": name, "returnWin": odds} }
	card := Object{"markets": []any{
		map[string]any{"betOption": "10+ Points", "propositions": []any{prop("Anthony Black (ORL)", 1.11)}},
		map[string]any{"betOption": "Player Points", "propositions": []any{prop("Ant Black Over 16.5 Pts", 1.87), prop("Ant Black Under 16.5 Pts", 1.87)}},
		map[string]any{"betOption": "Player Points Pick Your Own Line", "propositions": []any{prop("Ant Black Over 7.5", 1.03), prop("Ant Black Over 16.5", 1.9)}},
		map[string]any{"betOption": "Player Points+Rebounds+Assists", "propositions": []any{prop("Ant Black Over 26.5 PRA", 1.87), prop("Ant Black Under 26.5 PRA", 1.87)}},
		map[string]any{"betOption": "Double-Double", "propositions": []any{prop("Ant Black Double-Double", 7.5)}},
	}}
	got := map[string][2]float64{}
	where := map[string][2]string{}
	for _, q := range parseTAB(f, card, time.Now()) {
		if q.Subject != "anthony black" {
			t.Fatalf("subject %q in %s", q.Subject, q.Market)
		}
		got[q.Market+" "+q.Legs[0].Label] = [2]float64{q.Legs[0].Odds, q.Legs[1].Odds}
		for _, l := range q.Legs[:2] {
			where[q.Market+" "+l.Label] = [2]string{l.VenueMarket, l.VenueSelection}
		}
	}
	// Each leg names the TAB market it was priced from, verbatim: the best
	// Over 16.5 is the ladder's, its Under the main O/U's; Over 9.5 is "10+".
	for k, want := range map[string][2]string{
		"nba_player_points anthony black Over 16.5":  {"Player Points Pick Your Own Line", "Ant Black Over 16.5"},
		"nba_player_points anthony black Under 16.5": {"Player Points", "Ant Black Under 16.5 Pts"},
		"nba_player_points anthony black Over 9.5":   {"10+ Points", "Anthony Black (ORL)"},
	} {
		if where[k] != want {
			t.Errorf("%s located at %v, want %v", k, where[k], want)
		}
	}
	for k, want := range map[string][2]float64{
		"nba_player_points anthony black Over 7.5":        {1.03, 0},
		"nba_player_points anthony black Over 9.5":        {1.11, 0},
		"nba_player_points anthony black Over 16.5":       {1.9, 1.87}, // best of main + ladder
		"nba_player_pra anthony black Over 26.5":          {1.87, 1.87},
		"nba_player_double_double anthony black Over 0.5": {7.5, 0},
	} {
		if g, ok := got[k]; !ok || g != want {
			t.Errorf("%s = %v (present %v), want %v; all: %v", k, g, ok, want, got)
		}
	}
}
