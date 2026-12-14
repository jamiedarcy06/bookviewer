// Package pricing loads the live pricing settings (the repo's pricing.json):
// a JSON patch onto fair.Default(), so a pricing choice -- a source on/off or
// reweighted, a cutoff, the bettable set -- is a settings edit and a backend
// restart, never a code change (user's call, 2026-11-22).
//
// Why that matters: the archive is fingerprinted by the model's source code
// (research/cache.py MODEL_SOURCES), and every run record in the journal
// carries the config the engine priced with, which the archive replay
// applies from that run on (research.Replay.View). So a settings change takes
// effect live at the restart and in the archive from the same moment, with no
// rebuild. This package is deliberately outside MODEL_SOURCES.
//
// Patch semantics are encoding/json's, as a tape experiment's --patch
// (internal/tape Patcher): a scalar replaces the default, a map gains or
// replaces keys ({"bettable": {"novig": true}} adds Novig). Top-level keys
// starting with "_" are comments. Any other unknown key is an error, so a
// typo never silently prices with the defaults.
package pricing

import (
	"bookviewer/internal/fair"
	"bookviewer/internal/research"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
)

// Load reads the settings file at path onto fair.Default(). A missing file is
// the defaults (found=false); a malformed or invalid one is an error.
func Load(path string) (c fair.Config, found bool, err error) {
	c = fair.Default()
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return c, false, nil
	}
	if err != nil {
		return c, false, err
	}
	c, err = Apply(c, raw)
	if err != nil {
		return c, true, fmt.Errorf("pricing settings %s: %w", path, err)
	}
	return c, true, nil
}

// Apply merges a settings document onto base and validates the result.
func Apply(base fair.Config, raw []byte) (fair.Config, error) {
	var doc map[string]json.RawMessage
	if err := json.Unmarshal(raw, &doc); err != nil {
		return base, err
	}
	for k := range doc {
		if strings.HasPrefix(k, "_") {
			delete(doc, k)
		}
	}
	stripped, err := json.Marshal(doc)
	if err != nil {
		return base, err
	}
	dec := json.NewDecoder(bytes.NewReader(stripped))
	dec.DisallowUnknownFields()
	c := base
	// Maps decode into copies so the defaults' maps are never mutated.
	c.Bettable = copyMap(base.Bettable)
	c.SourceWeights = copyMap(base.SourceWeights)
	if err := dec.Decode(&c); err != nil {
		return base, err
	}
	if err := research.ValidateConfig(c); err != nil {
		return base, err
	}
	return c, nil
}

func copyMap[V any](m map[string]V) map[string]V {
	if m == nil {
		return nil
	}
	out := make(map[string]V, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}
