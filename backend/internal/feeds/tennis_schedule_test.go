package feeds

import (
	"bookviewer/internal/identity"
	"encoding/json"
	"os"
	"sort"
	"testing"
)

func loadTennisJSON(t *testing.T, name string) Object {
	t.Helper()
	raw, err := os.ReadFile("testdata/tennis/" + name)
	if err != nil {
		t.Fatal(err)
	}
	var out Object
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

// tennisTestPool loads the captured week of 2026-11-03 (WTA: Hong Kong and
// Chennai 250s beside three WTA 125s) and 2026-10-20 (ATP: three 250s).
func tennisTestPool(t *testing.T) (map[string]identity.TennisPlayer, map[string]*identity.TennisEvent) {
	t.Helper()
	levels := parseWTALevels(loadTennisJSON(t, "wta_levels_20261103.json"))
	players := map[string]identity.TennisPlayer{}
	events := map[string]*identity.TennisEvent{}
	parseTennisScoreboard("wta", loadTennisJSON(t, "espn_wta_20261103.json"), levels, players, events)
	parseTennisScoreboard("atp", loadTennisJSON(t, "espn_atp_20261020.json"), levels, players, events)
	ps := []identity.TennisPlayer{}
	for _, p := range players {
		ps = append(ps, p)
	}
	es := []identity.TennisEvent{}
	for _, e := range events {
		es = append(es, *e)
	}
	identity.SetTennisPool(ps, es)
	t.Cleanup(func() { identity.SetTennisPool(nil, nil) })
	return players, events
}

func TestTennisScheduleKeepsTourMainDrawsOnly(t *testing.T) {
	players, events := tennisTestPool(t)
	var names []string
	for _, e := range events {
		names = append(names, e.Name+" "+e.Level)
		if e.Tour == "wta" && len(e.Players) != 32 {
			t.Errorf("%s: %d main-draw players, want 32", e.Name, len(e.Players))
		}
		if e.Tour == "atp" && len(e.Players) != 28 && len(e.Players) != 32 {
			t.Errorf("%s: %d main-draw players", e.Name, len(e.Players))
		}
	}
	sort.Strings(names)
	t.Log(names)
	for _, e := range events {
		switch e.Name {
		case "Reto Win Tennis Cali Open", "Angola Ladies Open", "American Tennis Open Miami":
			t.Errorf("WTA 125 %q admitted", e.Name)
		}
	}
	want := map[string]bool{"Prudential Hong Kong Tennis Open": false, "Chennai Open": false, "Almaty Open": false, "BNP Paribas Fortis European Open": false}
	for _, e := range events {
		if _, ok := want[e.Name]; ok {
			want[e.Name] = true
		}
	}
	for n, ok := range want {
		if !ok {
			t.Errorf("tour event %q missing", n)
		}
	}
	if len(players) < 100 {
		t.Errorf("pool %d players", len(players))
	}
}

func TestTennisNamesResolveAcrossSpellings(t *testing.T) {
	tennisTestPool(t)
	code := identity.Resolve("tennis", "Daniil Medvedev")
	if code == "" {
		t.Fatal("Medvedev not in pool")
	}
	for _, n := range []string{"Medvedev D.", "D. Medvedev", "Medvedev, Daniil", "MEDVEDEV", "Daniil Medvedev (RUS)", "Medvedev D [1]", "Danil Medvedev"} {
		if got := identity.Resolve("tennis", n); got != code {
			t.Errorf("%q -> %q, want %q", n, got, code)
		}
	}
	// A different given name is a different player, never Medvedev.
	if got := identity.Resolve("tennis", "Ivan Medvedev"); got != "" {
		t.Errorf("Ivan Medvedev -> %q", got)
	}
	if identity.Resolve("tennis", "Somebody Unknown") != "" {
		t.Error("unknown name resolved")
	}
	j := identity.Resolve("tennis", "Jan-Lennard Struff")
	if j == "" || identity.Resolve("tennis", "Jan Lennard Struff") != j || identity.Resolve("tennis", "Struff J.") != j || identity.Resolve("tennis", "JL Struff") != j {
		t.Errorf("Struff spellings: %q", j)
	}
	// Same event -> fixture; across events -> none.
	g := identity.Resolve("tennis", "Tallon Griekspoor")
	if !identity.TennisGame(g, j) {
		t.Error("Griekspoor v Struff (same event) gated out")
	}
	if identity.TennisGame(code, j) && identity.TennisEventOf(code, j) == "" {
		t.Error("cross-event pair admitted")
	}
}
