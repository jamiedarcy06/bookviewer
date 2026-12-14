package archive

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func sameFinished(t *testing.T, want, got string) {
	t.Helper()
	a, b := finished(t, want), finished(t, got)
	if len(a) != 1 || len(b) != 1 || filepath.Base(a[0]) != filepath.Base(b[0]) {
		t.Fatalf("files %v vs %v", a, b)
	}
	x, _ := json.Marshal(readFile(t, a[0]))
	y, _ := json.Marshal(readFile(t, b[0]))
	if !bytes.Equal(x, y) {
		t.Fatalf("archives differ:\n%s\n%s", x, y)
	}
}

// One resident Session stepping a frame at a time (checkpointing between
// some steps, not others) writes exactly what one Run does.
func TestSessionSteppingMatchesOneRun(t *testing.T) {
	data := game(t)
	one := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: one, Profile: "p", Floor: 0}); err != nil {
		t.Fatal(err)
	}
	many := filepath.Join(t.TempDir(), "p")
	x, err := Open(Options{Data: data, Cache: many, Profile: "p", Floor: 0, Checkpoint: time.Hour})
	if err != nil {
		t.Fatal(err)
	}
	for seq := uint64(1); ; seq++ {
		x.o.Until = seq
		s, err := x.Step(0)
		if err != nil {
			t.Fatal(err)
		}
		if seq == 3 {
			if err := x.Checkpoint(); err != nil {
				t.Fatal(err)
			}
		}
		if s.Frames == 0 {
			break
		}
		// The open games are current after every step even without a checkpoint.
		if _, err := os.Stat(filepath.Join(many, "open.json.zst")); err != nil {
			t.Fatal(err)
		}
	}
	if err := x.Close(); err != nil {
		t.Fatal(err)
	}
	sameFinished(t, one, many)
	// Closed: the checkpoint is current, so a fresh Run has nothing to do.
	if s, err := Run(Options{Data: data, Cache: many, Profile: "p", Floor: 0}); err != nil || s.Frames != 0 {
		t.Fatalf("after close %+v %v", s, err)
	}
}

// A checkpoint written before 2026-11-14 (each interval carrying its whole
// row under "val") continues exactly as a current one does.
func TestLegacyCheckpointContinuesIdentically(t *testing.T) {
	data := game(t)
	one := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: one, Profile: "p", Floor: 0}); err != nil {
		t.Fatal(err)
	}
	legacy := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: legacy, Profile: "p", Floor: 0, Until: 5}); err != nil {
		t.Fatal(err)
	}
	// Rewrite the checkpoint in the old shape.
	path := filepath.Join(legacy, "state.json.zst")
	s := newState("p")
	if err := readState(path, s); err != nil {
		t.Fatal(err)
	}
	converted := 0
	for _, fx := range s.Open {
		for _, p := range fx.Positions {
			for i := range p.Intervals {
				iv := &p.Intervals[i]
				row := p.First
				row.Start, row.Odds, row.Net, row.Fair, row.EV, row.Depth, row.Kelly = iv.P.Start, iv.P.Odds, iv.P.Net, iv.P.Fair, iv.P.EV, iv.P.Depth, iv.P.Kelly
				row.Observed, row.Computed, row.MarketID = iv.P.Observed, iv.P.Computed, iv.P.Recorded
				iv.Legacy, iv.P = &value{Row: row, Extra: iv.P.Extra}, stretch{}
				converted++
			}
		}
	}
	if converted == 0 {
		t.Fatal("no intervals to convert: the test journal changed")
	}
	if err := writeZstd(path, s); err != nil {
		t.Fatal(err)
	}
	if _, err := Run(Options{Data: data, Cache: legacy, Profile: "p", Floor: 0}); err != nil {
		t.Fatal(err)
	}
	sameFinished(t, one, legacy)
}

func TestAdoptRenamesTheProfileOnce(t *testing.T) {
	data := game(t)
	cache := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: cache, Profile: "old", Floor: 0, Until: 3}); err != nil {
		t.Fatal(err)
	}
	if err := Adopt(cache, "other", "new"); err == nil {
		t.Fatal("adopted a checkpoint of an undeclared profile")
	}
	if err := Adopt(cache, "old", "new"); err != nil {
		t.Fatal(err)
	}
	if err := Adopt(cache, "old", "new"); err != nil { // idempotent
		t.Fatal(err)
	}
	if _, err := Run(Options{Data: data, Cache: cache, Profile: "new", Floor: 0}); err != nil {
		t.Fatal(err)
	}
	one := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: one, Profile: "new", Floor: 0}); err != nil {
		t.Fatal(err)
	}
	sameFinished(t, one, cache)
}

// The streamed open games decode exactly as the []File built from bets().
func TestStreamedOpenGamesMatchTheirList(t *testing.T) {
	data := game(t)
	cache := filepath.Join(t.TempDir(), "p")
	x, err := Open(Options{Data: data, Cache: cache, Profile: "p", Floor: -1, Until: 5})
	if err != nil {
		t.Fatal(err)
	}
	defer x.Close()
	if _, err := x.Step(0); err != nil {
		t.Fatal(err)
	}
	b := x.b
	want := []File{}
	for _, fid := range []string{"f"} {
		days := b.bets(b.S.Open[fid], b.S.At)
		for day, bets := range days {
			want = append(want, File{Version: Version, Profile: "p", Day: day, Fixture: b.S.Canonical[fid].Data, Cutoff: b.S.At, Bets: bets})
		}
	}
	if len(want) != 1 || len(want[0].Bets) < 2 {
		t.Fatalf("test game has %d files", len(want))
	}
	var got []File
	if err := readZstd(filepath.Join(cache, "open.json.zst"), &got); err != nil {
		t.Fatal(err)
	}
	x1, _ := json.Marshal(want)
	y1, _ := json.Marshal(got)
	if !bytes.Equal(x1, y1) {
		t.Fatalf("streamed open games differ:\n%s\n%s", x1, y1)
	}
}

// The streamed checkpoint reads back as the State it was written from.
func TestStreamedCheckpointRoundTrips(t *testing.T) {
	data := game(t)
	cache := filepath.Join(t.TempDir(), "p")
	x, err := Open(Options{Data: data, Cache: cache, Profile: "p", Floor: -1, Until: 5})
	if err != nil {
		t.Fatal(err)
	}
	defer x.Close()
	if _, err := x.Step(0); err != nil {
		t.Fatal(err)
	}
	x.s.Replay = x.b.replay.Checkpoint()
	path := filepath.Join(t.TempDir(), "state.json.zst")
	if err := writeState(path, x.s); err != nil {
		t.Fatal(err)
	}
	back := newState("p")
	if err := readState(path, back); err != nil {
		t.Fatal(err)
	}
	if len(back.Open) == 0 {
		t.Fatal("test game has no open state")
	}
	a, _ := json.Marshal(x.s)
	b, _ := json.Marshal(back)
	if !bytes.Equal(a, b) {
		t.Fatalf("checkpoint round trip differs:\n%s\n%s", a, b)
	}
	// And a plain decode of the streamed bytes agrees too.
	var plain State
	if err := readZstd(path, &plain); err != nil {
		t.Fatal(err)
	}
	c, _ := json.Marshal(&plain)
	if !bytes.Equal(a, c) {
		t.Fatalf("plain decode differs:\n%s\n%s", a, c)
	}
}
