package archivepub

import (
	"compress/gzip"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"testing"

	"github.com/klauspost/compress/zstd"
)

func TestPathLenCountsTopLevelElements(t *testing.T) {
	for raw, want := range map[string]int{
		`[]`: 0, ` [ ] `: 0, `null`: 0, `[{"a":1}]`: 1,
		`[{"a":[1,2,{"b":"x,]}"}]},{"c":"\"],"} , {}]`: 3,
		`[1,2,3]`: 3,
	} {
		var n pathLen
		if err := json.Unmarshal([]byte(raw), &n); err != nil || int(n) != want {
			t.Errorf("%s: got %d (%v), want %d", raw, n, err, want)
		}
	}
}

func writeZstd(t *testing.T, path string, v any) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(v)
	f, _ := os.Create(path)
	z, _ := zstd.NewWriter(f)
	z.Write(raw)
	z.Close()
	f.Close()
}

func readParts(t *testing.T, dir string, out string) []map[string]any {
	t.Helper()
	var m struct {
		Partitions []struct {
			Parts []partRef `json:"parts"`
		} `json:"partitions"`
	}
	raw, _ := os.ReadFile(out)
	json.Unmarshal(raw, &m)
	var bets []map[string]any
	for _, d := range m.Partitions {
		for _, p := range d.Parts {
			f, _ := os.Open(filepath.Join(dir, "archive.parts", p.File))
			z, _ := gzip.NewReader(f)
			body, _ := io.ReadAll(z)
			f.Close()
			var doc struct {
				Bets []map[string]any `json:"bets"`
			}
			if err := json.Unmarshal(body, &doc); err != nil {
				t.Fatal(err)
			}
			bets = append(bets, doc.Bets...)
		}
	}
	return bets
}

// A finished file whose bets aren't in id order (the builder always sorts
// them) is published sorted, through the loaded fallback.
func TestUnorderedFinishedFileFallsBackToSorting(t *testing.T) {
	dir := t.TempDir()
	cache := filepath.Join(dir, "c")
	bet := func(id string) map[string]any {
		return map[string]any{"id": id, "fixture_id": "f", "sport": "nba", "market": "match_winner", "outcome": "X",
			"path": []map[string]any{{"from": 1, "to": 2, "segment": 0, "start": "2026-11-14T00:00:00Z"}}}
	}
	writeZstd(t, filepath.Join(cache, "days", "2026-11-14", "f.1.json.zst"), map[string]any{
		"version": 2, "profile": "p", "day": "2026-11-14", "fixture": map[string]any{"id": "f", "start": "2026-11-14T00:00:00Z"},
		"final": true, "cutoff": 3, "bets": []any{bet("b"), bet("a"), bet("c")}})
	out := filepath.Join(dir, "archive.json")
	s, err := Publish(Config{Cache: cache, Out: out, State: filepath.Join(dir, "state.json"), Profile: "p"})
	if err != nil {
		t.Fatal(err)
	}
	if s.Positions != 3 || s.Rebuilt != 1 || string(s.Fixtures["f"]) == "" {
		t.Fatalf("summary %+v", s)
	}
	got := []string{}
	for _, b := range readParts(t, dir, out) {
		got = append(got, b["id"].(string))
		if b["settlement"].(map[string]any)["status"] != "pending" {
			t.Fatalf("settlement %v", b["settlement"])
		}
	}
	if len(got) != 3 || got[0] != "a" || got[1] != "b" || got[2] != "c" {
		t.Fatalf("order %v", got)
	}
}
