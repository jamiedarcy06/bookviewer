package backtest

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// A bet split across parts is held once (its pieces point into the merged
// array) and re-merges correctly when only one of its parts changes.
func TestIndexMultiPieceRefresh(t *testing.T) {
	dir := t.TempDir()
	parts := filepath.Join(dir, "archive.parts")
	if err := os.Mkdir(parts, 0o755); err != nil {
		t.Fatal(err)
	}
	start := "2026-11-26T10:00:00Z"
	st := parseStart(start)
	writePart := func(n int, froms ...float64) string {
		var path []map[string]any
		for _, f := range froms {
			path = append(path, map[string]any{"from": st - f, "to": st - f + 10, "start": start, "odds": 2.0, "net": 2.0,
				"fair": 0.5, "ev": 0.05, "lv": [][3]float64{{2, 100, 0}}, "q": map[string]any{"src": []string{"pinnacle"}, "dis": 0}})
		}
		doc := map[string]any{"version": 1, "bets": []map[string]any{{"id": "b1", "venue": "sportsbet", "market": "m", "path": path}}}
		raw, _ := json.Marshal(doc)
		name := fmt.Sprintf("%064x.json", n)
		if err := os.WriteFile(filepath.Join(parts, name), raw, 0o644); err != nil {
			t.Fatal(err)
		}
		return name
	}
	manifest := filepath.Join(dir, "archive.json")
	writeManifest := func(files ...string) {
		var ps []map[string]string
		for _, f := range files {
			ps = append(ps, map[string]string{"file": f})
		}
		raw, _ := json.Marshal(map[string]any{"version": 2, "partitions": []map[string]any{{"day": "2026-11-26", "parts": ps}}})
		if err := os.WriteFile(manifest, raw, 0o644); err != nil {
			t.Fatal(err)
		}
		later := time.Now().Add(time.Duration(len(files)) * time.Second)
		_ = os.Chtimes(manifest, later, later)
	}
	froms := func(b *Bet) []float64 {
		var out []float64
		for _, p := range b.Points {
			out = append(out, st-p.From)
		}
		return out
	}
	a, b := writePart(1, 300, 200), writePart(2, 100)
	writeManifest(a, b)
	ix := NewIndex(manifest)
	if _, err := ix.Refresh(); err != nil {
		t.Fatal(err)
	}
	old := ix.Bet("b1")
	if got := fmt.Sprint(froms(old)); got != "[300 200 100]" {
		t.Fatalf("first merge %s", got)
	}
	if &ix.parts[a].bets[0].Points[0] != &old.Points[0] || &ix.parts[b].bets[0].Points[0] != &old.Points[2] {
		t.Fatal("pieces not re-pointed into the merged array")
	}
	if len(old.Points[0].Lv) == 0 || &old.Points[0].Lv[0] != &old.Points[1].Lv[0] {
		t.Fatal("ladder not interned")
	}
	c := writePart(3, 100, 50)
	writeManifest(a, c, "")
	if _, err := ix.Refresh(); err != nil {
		t.Fatal(err)
	}
	if got := fmt.Sprint(froms(ix.Bet("b1"))); got != "[300 200 100 50]" {
		t.Fatalf("second merge %s", got)
	}
	if got := fmt.Sprint(froms(old)); got != "[300 200 100]" {
		t.Fatalf("old snapshot changed: %s", got)
	}
}
