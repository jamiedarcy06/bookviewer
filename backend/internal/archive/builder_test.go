package archive

import (
	"bookviewer/internal/journal"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"
)

var t0 = time.Date(2026, 11, 7, 0, 0, 0, 0, time.UTC)

type rec map[string]any

func iso(s float64) string {
	return t0.Add(time.Duration(s * float64(time.Second))).Format(time.RFC3339Nano)
}

// journalOf writes frames (seconds offset -> records) as one segment.
func journalOf(t *testing.T, dir string, frames [][2]any) {
	t.Helper()
	day := filepath.Join(dir, "2026-11-07")
	if err := os.MkdirAll(day, 0700); err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	for i, f := range frames {
		records, _ := json.Marshal(f[1])
		sum := sha256.Sum256(records)
		line, _ := json.Marshal(map[string]any{"version": 1, "seq": i + 1, "at": iso(f[0].(float64)),
			"records": json.RawMessage(records), "sha256": hex.EncodeToString(sum[:])})
		buf.Write(line)
		buf.WriteByte('\n')
	}
	if err := os.WriteFile(filepath.Join(day, fmt.Sprintf("%020d.jsonl", 1)), buf.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
}

func quote(venue string, at float64, odds [2]float64, extra map[string]any) rec {
	legs := []map[string]any{{"label": "Boston Celtics", "odds": odds[0]}, {"label": "New York Knicks", "odds": odds[1]}}
	for k, v := range extra {
		legs[0][k] = v
	}
	return rec{"kind": "quote", "id": "m", "venue": venue, "at": iso(at), "data": map[string]any{
		"fixture": "f", "market": "match_winner", "ev_eligible": true, "observed": iso(at), "legs": legs}}
}

func game(t *testing.T) string {
	dir := t.TempDir()
	fixture := rec{"kind": "fixture", "id": "f", "venue": "pinnacle", "at": iso(0), "data": map[string]any{
		"id": "f", "sport": "nba", "team_a": "BOS", "team_b": "NYK", "name_a": "Boston Celtics", "name_b": "New York Knicks", "start": iso(3600)}}
	limit := 1500.0
	journalOf(t, dir, [][2]any{
		{0.0, []rec{fixture, quote("pinnacle", 0, [2]float64{2, 2}, map[string]any{"limit": limit}), quote("sportsbet", 0, [2]float64{2.2, 1.9}, nil)}},
		{30.0, []rec{{"kind": "cycle", "at": iso(30)}}},
		// sportsbet moves; Pinnacle's limit alone changes later (same price).
		{60.0, []rec{quote("sportsbet", 60, [2]float64{2.3, 1.85}, nil)}},
		{90.0, []rec{quote("pinnacle", 90, [2]float64{2, 2}, map[string]any{"limit": 3000.0})}},
		{120.0, []rec{{"kind": "cycle", "at": iso(120)}}},
		// Kickoff + 6h: the game is finished and written.
		{3600 + 6*3600 + 60.0, []rec{{"kind": "cycle", "at": iso(3600 + 6*3600 + 60)}}},
	})
	return dir
}

func readFile(t *testing.T, path string) File {
	t.Helper()
	var f File
	if err := readZstd(path, &f); err != nil {
		t.Fatal(err)
	}
	return f
}

func finished(t *testing.T, cache string) []string {
	t.Helper()
	out, _ := filepath.Glob(filepath.Join(cache, "days", "*", "*.json.zst"))
	return out
}

func TestBuildKeepsStretchesAboveFloorWithLadderAndFairSources(t *testing.T) {
	data := game(t)
	cache := filepath.Join(t.TempDir(), "p")
	s, err := Run(Options{Data: data, Cache: cache, Profile: "p", Floor: 0})
	if err != nil || !s.CaughtUp || s.Frames != 6 {
		t.Fatalf("run %+v %v", s, err)
	}
	files := finished(t, cache)
	if len(files) != 1 || filepath.Base(filepath.Dir(files[0])) != "2026-11-07" {
		t.Fatalf("finished files %v", files)
	}
	f := readFile(t, files[0])
	if !f.Final || len(f.Bets) != 1 {
		t.Fatalf("file %+v", f)
	}
	b := f.Bets[0]
	// Boston at sportsbet: +10% then +15% vs a 50% fair; Knicks (-5%) dropped.
	if b.Venue != "sportsbet" || b.Side != 0 || b.FixtureID != "f" {
		t.Fatalf("bet %+v", b)
	}
	if len(b.Path) < 3 || b.Path[0].Odds != 2.2 || b.Path[0].To != epoch(t0.Add(60*time.Second)) || b.Path[1].Odds != 2.3 {
		t.Fatalf("path %+v", b.Path)
	}
	// Pinnacle's limit changed at 90s with no price change: a new stretch
	// (same segment) carrying the new limit in its fair quality.
	if b.Path[1].To != epoch(t0.Add(90*time.Second)) || b.Path[2].Segment != b.Path[1].Segment ||
		b.Path[1].Q == nil || *b.Path[1].Q.Pin != 1500 || *b.Path[2].Q.Pin != 3000 || b.Path[2].Odds != 2.3 {
		t.Fatalf("limit split %+v %+v", b.Path[1], b.Path[2])
	}
	if src := b.Path[0].Q.Sources; len(src) != 1 || src[0] != "pinnacle" {
		t.Fatalf("sources %v", src)
	}
	if b.Closing == nil || b.Closing.Provisional || b.Closing.Fair != .5 || *b.Closing.Odds != 2.3 {
		t.Fatalf("closing %+v", b.Closing)
	}
	// The market's last read (Pinnacle's limit change at 90s) with every
	// book's price: the backtest's consensus closing line reads it.
	if c := b.Closing; c.FinalAt != epoch(t0.Add(90*time.Second)) || c.FinalRecorded != "m" || len(c.Book) != 2 ||
		c.Book["sportsbet"].Odds != [3]float64{2.3, 1.85} || c.Book["pinnacle"].Odds != [3]float64{2, 2} ||
		c.Book["pinnacle"].Quote().Legs[1].Odds != 2 || c.Latest() != c.FinalAt {
		t.Fatalf("closing book %+v", c)
	}
	// Everything finished was written and forgotten.
	var open []File
	if err := readZstd(filepath.Join(cache, "open.json.zst"), &open); err != nil || len(open) != 0 {
		t.Fatalf("open %v %v", open, err)
	}
}

func TestFloorBelowZeroKeepsNegativeStretches(t *testing.T) {
	data := game(t)
	cache := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: cache, Profile: "p", Floor: -1}); err != nil {
		t.Fatal(err)
	}
	f := readFile(t, finished(t, cache)[0])
	sides := map[int]bool{}
	for _, b := range f.Bets {
		if b.Venue == "sportsbet" {
			sides[b.Side] = true
		}
	}
	if !sides[0] || !sides[1] {
		t.Fatalf("bets %+v", f.Bets)
	}
}

func TestResumingFrameByFrameMatchesOneRun(t *testing.T) {
	data := game(t)
	one := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: one, Profile: "p", Floor: 0}); err != nil {
		t.Fatal(err)
	}
	many := filepath.Join(t.TempDir(), "p")
	for runs := 0; ; runs++ {
		s, err := Run(Options{Data: data, Cache: many, Profile: "p", Floor: 0, Budget: time.Nanosecond})
		if err != nil {
			t.Fatal(err)
		}
		if s.CaughtUp {
			break
		}
		if runs > 20 {
			t.Fatal("never caught up")
		}
	}
	a, b := finished(t, one), finished(t, many)
	if len(a) != 1 || len(b) != 1 || filepath.Base(a[0]) != filepath.Base(b[0]) {
		t.Fatalf("files %v vs %v", a, b)
	}
	x, _ := json.Marshal(readFile(t, a[0]))
	y, _ := json.Marshal(readFile(t, b[0]))
	if !bytes.Equal(x, y) {
		t.Fatalf("resumed build differs:\n%s\n%s", x, y)
	}
	// A second builder on the same cache is refused while one holds it.
	lock, err := journal.ExclusiveLock(filepath.Join(many, "build.lock"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err = Run(Options{Data: data, Cache: many, Profile: "p", Floor: 0}); err == nil {
		t.Fatal("a second builder ran on a locked cache")
	}
	lock.Close()
	if _, err = Run(Options{Data: data, Cache: many, Profile: "p", Floor: 0}); err != nil {
		t.Fatal("lock not released:", err)
	}
}

func TestCheckpointOfAnotherProfileIsRefused(t *testing.T) {
	data := game(t)
	cache := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: cache, Profile: "p", Floor: 0}); err != nil {
		t.Fatal(err)
	}
	if _, err := Run(Options{Data: data, Cache: cache, Profile: "other", Floor: 0}); err == nil {
		t.Fatal("reused another profile's checkpoint")
	}
}
