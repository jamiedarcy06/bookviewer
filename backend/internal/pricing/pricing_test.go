package pricing

import (
	"bookviewer/internal/fair"
	"os"
	"path/filepath"
	"testing"
)

func TestApplyPatchesDefaults(t *testing.T) {
	base := fair.Default()
	c, err := Apply(base, []byte(`{"_note": "a comment", "source_weights": {"sportradar": 0}, "bettable": {"novig": true}, "cross": 0.04}`))
	if err != nil {
		t.Fatal(err)
	}
	if w, ok := c.SourceWeights["sportradar"]; !ok || w != 0 {
		t.Fatalf("source weights %v", c.SourceWeights)
	}
	if !c.Bettable["novig"] || !c.Bettable["sportsbet"] || c.Cross != .04 || c.MaxSpread != base.MaxSpread {
		t.Fatalf("merge: %+v", c)
	}
	if base.Bettable["novig"] || fair.Default().Bettable["novig"] {
		t.Fatal("defaults mutated")
	}
}

func TestApplyRejectsTyposAndBadValues(t *testing.T) {
	for _, raw := range []string{`{"source_weight": {"sportradar": 0}}`, `{"source_weights": {"pinnacle": -1}}`, `{"cross": 0}`, `not json`} {
		if _, err := Apply(fair.Default(), []byte(raw)); err == nil {
			t.Fatalf("accepted %s", raw)
		}
	}
}

func TestLoadMissingIsDefaults(t *testing.T) {
	c, found, err := Load(filepath.Join(t.TempDir(), "none.json"))
	if err != nil || found || c.Cross != fair.Default().Cross {
		t.Fatal(found, err)
	}
}

// The repo's own pricing.json must load and keep Sportradar out (user's
// call, 2026-11-22).
func TestRepoPricingFile(t *testing.T) {
	path := filepath.Join("..", "..", "..", "pricing.json")
	if _, err := os.Stat(path); err != nil {
		t.Skip("no repo pricing.json")
	}
	c, found, err := Load(path)
	if err != nil || !found {
		t.Fatal(found, err)
	}
	if w, ok := c.SourceWeights["sportradar"]; !ok || w != 0 {
		t.Fatalf("sportradar weight %v", c.SourceWeights)
	}
}
