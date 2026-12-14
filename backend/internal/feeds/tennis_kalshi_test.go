package feeds

import (
	"bookviewer/internal/identity"
	"context"
	"encoding/json"
	"os"
	"testing"
	"time"
)

// Settled ATP Finals events (Zverev v Alcaraz, 2026-11-22) replayed as
// active with a 12:00Z start: every mapped series parses, and orientation
// follows each contract's own player.
func TestKalshiTennisSeries(t *testing.T) {
	raw, err := os.ReadFile("testdata/tennis/kalshi_events.json")
	if err != nil {
		t.Fatal(err)
	}
	var series map[string][]any
	if err := json.Unmarshal(raw, &series); err != nil {
		t.Fatal(err)
	}
	identity.SetTennisPool([]identity.TennisPlayer{{Code: "ATP-1", First: "Alexander", Last: "Zverev"}, {Code: "ATP-2", First: "Carlos", Last: "Alcaraz"}}, []identity.TennisEvent{{ID: "ATP:1", Players: []string{"ATP-1", "ATP-2"}}})
	t.Cleanup(func() { identity.SetTennisPool(nil, nil) })
	k := &Kalshi{cache: map[string]detail{}}
	now := time.Now()
	for _, s := range []string{"KXATPMATCH", "KXWTAMATCH", "KXATPSETWINNER", "KXWTASETWINNER", "KXATPGTOTAL", "KXWTAGTOTAL", "KXATPGSPREAD", "KXWTAGSPREAD"} {
		k.cache[s] = detail{now, series[s]}
	}
	// fetchTennis gates on the 24h horizon from now: move the start.
	start := now.Add(2 * time.Hour).UTC().Format(time.RFC3339)
	for _, e := range series["KXATPMATCH"] {
		for _, m := range arr(obj(e)["markets"]) {
			obj(m)["occurrence_datetime"] = start
		}
	}
	b, err := k.fetchTennis(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if len(b.Fixtures) != 1 {
		t.Fatalf("fixtures %d", len(b.Fixtures))
	}
	keys := map[string]int{}
	for _, q := range b.Quotes {
		keys[q.Market]++
		if q.Market == tennisGameLine {
			// "Carlos Alcaraz -5.5 games": Alcaraz (B) at -5.5 -> A's line +5.5, B's leg is Yes.
			if *q.Line == 5.5 && q.Legs[1].Ref != "" && q.Legs[1].Ref[len(q.Legs[1].Ref)-3:] != "yes" {
				t.Errorf("Alcaraz -5.5: B leg %q", q.Legs[1].Ref)
			}
		}
	}
	for _, k := range []string{"match_winner", tennisSet1Winner, tennisTotalGames, tennisGameLine} {
		if keys[k] == 0 {
			t.Errorf("no %s: %v", k, keys)
		}
	}
	if keys[tennisSet1Winner] != 1 {
		t.Errorf("set winners %d (set 2 must not map)", keys[tennisSet1Winner])
	}
	t.Log(keys)
}
