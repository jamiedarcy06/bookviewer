package feeds

import (
	"encoding/json"
	"os"
	"testing"
	"time"
)

func TestKambiCapturedMoneylineSlate(t *testing.T) {
	// All 20 within-horizon TABtouch NBA/NFL listing moneylines captured
	// 2026-11-08. Keep real labels, participant fields, statuses and prices.
	raw, err := os.ReadFile("testdata/kambi_moneylines.json")
	if err != nil {
		t.Fatal(err)
	}
	var entries []Object
	if err := json.Unmarshal(raw, &entries); err != nil {
		t.Fatal(err)
	}
	counts := map[string]int{}
	for _, entry := range entries {
		e := obj(entry["event"])
		sport := str(entry["sport"])
		start := stamp(e["start"])
		f, ok := fixture(sport, str(e["id"]), str(e["homeName"]), str(e["awayName"]), start)
		if !ok {
			t.Fatalf("unresolved captured event %v", e)
		}
		qs := parseKambi(f, arr(entry["betOffers"]), start.Add(-time.Hour))
		if len(qs) != 1 || qs[0].Market != "match_winner" {
			t.Fatalf("lost %s %s v %s", sport, f.NameA, f.NameB)
		}
		if err := qs[0].Validate(); err != nil {
			t.Fatal(err)
		}
		counts[sport]++
	}
	if counts["nfl"] != 13 || counts["nba"] != 7 {
		t.Fatal("incomplete captured slate", counts)
	}
}

// Captured NFL shape: the visible labels are 1/2, not team names. Both
// TABtouch and Unibet use this contract; NBA usually sends named labels.
func TestKambiPositionalMoneyline(t *testing.T) {
	for _, tc := range []struct{ sport, a, b string }{
		{"nfl", "Atlanta Falcons", "Cincinnati Bengals"},
		{"nba", "Boston Celtics", "New York Knicks"},
		{"ncaab", "Duke Blue Devils", "North Carolina Tar Heels"},
		{"ncaaf", "Alabama Crimson Tide", "Georgia Bulldogs"},
	} {
		t.Run(tc.sport, func(t *testing.T) {
			at := time.Now().UTC()
			f, ok := fixture(tc.sport, "f", tc.a, tc.b, at.Add(time.Hour))
			if !ok {
				t.Fatal("test teams unresolved")
			}
			a := Object{"label": "1", "participant": tc.a, "type": "OT_ONE", "status": "OPEN", "odds": 2480.0}
			b := Object{"label": "2", "participant": tc.b, "type": "OT_TWO", "status": "OPEN", "odds": 1540.0}
			m := Object{"criterion": Object{"englishLabel": "Moneyline - Including Overtime"}, "closed": at.Add(time.Hour).Format(time.RFC3339), "outcomes": []any{b, a}}
			check := func() {
				t.Helper()
				qs := parseKambi(f, []any{m}, at)
				if len(qs) != 1 || qs[0].Market != "match_winner" {
					t.Fatalf("moneyline lost: %+v", qs)
				}
				for i, name := range []string{f.NameA, f.NameB} {
					want := 1.54
					if name == tc.a {
						want = 2.48
					} else {
						want = 1.54
					}
					if qs[0].Legs[i].Odds != want || qs[0].Legs[i].Label != name {
						t.Fatalf("wrong side: %+v", qs[0])
					}
				}
			}
			check()
			// Numeric labels alone are enough to select the participant field.
			a["type"], b["type"] = "", ""
			check()
			// Named labels remain supported without a participant field.
			a["label"], b["label"] = tc.a, tc.b
			delete(a, "participant")
			delete(b, "participant")
			check()
			// Never manufacture identities from numeric positions.
			a["label"], b["label"] = "1", "2"
			if len(parseKambi(f, []any{m}, at)) != 0 {
				t.Fatal("inferred absent participants")
			}
		})
	}
}
