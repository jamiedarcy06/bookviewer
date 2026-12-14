package depth

import (
	"encoding/json"
	"testing"
)

func TestComplementAndTopDepth(t *testing.T) {
	raw := [][]json.Number{{"0.2", "10"}, {"0.5", "20"}, {"0.5", "5"}, {"0.4", "30"}, {"0.3", "1"}}
	lv := top(flip(levels(raw)), false)
	if len(lv) != 4 || lv[0][0] != .5 || lv[0][1] != 25 || lv[1][0] != .6 {
		t.Fatalf("levels %+v", lv)
	}
}

func TestTopKeepsFiveBestLevelsPerSide(t *testing.T) {
	var asks, bids [][2]float64
	for i, p := range []float64{.48, .41, .45, .43, .47, .42, .46, .44} {
		asks = append(asks, [2]float64{p, float64(i + 1)})
	}
	for i, p := range []float64{.32, .39, .35, .37, .33, .38, .34, .36} {
		bids = append(bids, [2]float64{p, float64(i + 1)})
	}
	a, b := top(asks, false), top(bids, true)
	if len(a) != BookLevels || len(b) != BookLevels || a[0][0] != .41 || a[4][0] != .45 || b[0][0] != .39 || b[4][0] != .35 {
		t.Fatalf("asks %v bids %v", a, b)
	}
}
