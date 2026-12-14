package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"encoding/json"
	"os"
	"testing"
	"time"
)

// A settled Challenger event (Donald v Ilkel, Ankara 2026-11-23) with every
// market type, replayed as active.
func TestPolymarketTennisMarkets(t *testing.T) {
	raw, err := os.ReadFile("testdata/tennis/polymarket_event.json")
	if err != nil {
		t.Fatal(err)
	}
	var evs []any
	if err := json.Unmarshal(raw, &evs); err != nil || len(evs) != 1 {
		t.Fatal(err)
	}
	identity.SetTennisPool([]identity.TennisPlayer{{Code: "ATP-1", First: "Matthew William", Last: "Donald"}, {Code: "ATP-2", First: "Cem", Last: "Ilkel"}}, nil)
	t.Cleanup(func() { identity.SetTennisPool(nil, nil) })
	f := domain.Fixture{ID: "x", Sport: "tennis", TeamA: "ATP-1", TeamB: "ATP-2", NameA: "Matthew William Donald", NameB: "Cem Ilkel"}
	markets := arr(obj(evs[0])["markets"])
	for _, m := range markets {
		mm := obj(m)
		mm["active"], mm["closed"], mm["archived"] = true, false, false
		mm["bestBid"], mm["bestAsk"] = 0.40, 0.42
	}
	qs := parsePolymarketTennis(f, markets, time.Now())
	keys := map[string]int{}
	for _, q := range qs {
		keys[q.Market]++
		if q.Market == tennisSetLine && *q.Line == -1.5 {
			// "Donald (-1.5) vs Ilkel (+1.5)": Donald is A, his leg is outcome 0.
			if q.Legs[0].Label != "Matthew William Donald -1.5" {
				t.Errorf("set line labels %q / %q", q.Legs[0].Label, q.Legs[1].Label)
			}
		}
		if q.Market == tennisTotalSets && *q.Line != 2.5 {
			t.Errorf("total sets line %v", *q.Line)
		}
	}
	for _, k := range []string{"match_winner", tennisSet1Winner, tennisSetLine, tennisGameLine, tennisTotalGames, tennisTotalSets} {
		if keys[k] == 0 {
			t.Errorf("no %s: %v", k, keys)
		}
	}
	if keys[tennisSetLine] != 2 {
		t.Errorf("set lines %d, want both -1.5 directions", keys[tennisSetLine])
	}
	t.Log(keys)
}
