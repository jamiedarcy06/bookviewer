package feeds

import (
	"bookviewer/internal/domain"
	"testing"
	"time"
)

// Kambi's double/triple-double outcomes carry line 2000/3000 (the category
// count): they must land on the same Over 0.5 as every other book.
func TestKambiDoubleDoubleIsOverHalf(t *testing.T) {
	f := domain.Fixture{ID: "f", Sport: "nba", TeamA: "BOS", TeamB: "NYK", Start: time.Now().Add(time.Hour)}
	for name, line := range map[string]float64{"To record a double-double - Including Overtime": 2000, "To record a triple-double - Including Overtime": 3000} {
		m := Object{"criterion": map[string]any{"englishLabel": name}, "outcomes": []any{
			map[string]any{"status": "OPEN", "participant": "Paul Reed", "type": "OT_YES", "line": line, "odds": 4350.0, "label": "Yes"},
		}}
		qs := parseKambiPlayer(f, m, time.Now())
		if len(qs) != 1 || qs[0].Line == nil || *qs[0].Line != .5 || qs[0].Subject != "paul reed" {
			t.Fatalf("%s: %+v", name, qs)
		}
	}
}
