package archive

import (
	"bytes"
	"fmt"
	"io"
	"math/rand"
	"os"
	"path/filepath"
	"sort"
	"testing"
	"time"

	"github.com/klauspost/compress/zstd"
)

// slate is a randomised multi-game journal exercising everything the router
// splits: several games (one under two raw fixture ids), books that arrive
// before any market quotes them and books two games share, seen/withdraw,
// records no replay reads, a restart (run record) mid-journal, and games
// finishing (flushed) while others are open.
func slate(t *testing.T, seed int64, frames int) string {
	dir := t.TempDir()
	r := rand.New(rand.NewSource(seed))
	type gm struct{ raw, a, b, na, nb string }
	games := []gm{{"g1", "BOS", "NYK", "Boston Celtics", "New York Knicks"}, {"g2", "LAL", "DEN", "Los Angeles Lakers", "Denver Nuggets"},
		{"g3", "MIA", "CHI", "Miami Heat", "Chicago Bulls"}, {"g4", "PHX", "UTA", "Phoenix Suns", "Utah Jazz"},
		{"g5", "MIL", "PHI", "Milwaukee Bucks", "Philadelphia 76ers"}}
	start := func(i int) float64 { return 1800 + float64(i)*600 } // kickoffs 30..70 min in
	fixture := func(raw string, g gm, at, st float64) rec {
		return rec{"kind": "fixture", "id": raw, "venue": "pinnacle", "at": iso(at), "data": map[string]any{
			"id": raw, "sport": "nba", "team_a": g.a, "team_b": g.b, "name_a": g.na, "name_b": g.nb, "start": iso(st)}}
	}
	venues := []string{"pinnacle", "sportsbet", "polymarket", "ladbrokes"}
	tokens := []string{"t0", "t1", "t2", "t3", "t4", "t5"} // shared across games on purpose
	q := func(g gm, raw, market, venue string, at float64) rec {
		o := 1.6 + r.Float64()
		legs := []map[string]any{{"label": g.na, "odds": o}, {"label": g.nb, "odds": 1 / (1 - 1/o + 0.02*r.Float64())}}
		data := map[string]any{"fixture": raw, "market": market, "ev_eligible": true, "observed": iso(at), "legs": legs}
		if market == "nba_total_points" {
			line := 220.5
			data["line"] = line
			legs[0]["label"], legs[1]["label"] = "Over", "Under"
		}
		if venue == "polymarket" {
			legs[0]["ref"] = tokens[r.Intn(len(tokens))]
			legs[1]["ref"] = tokens[r.Intn(len(tokens))]
		}
		if venue == "pinnacle" {
			legs[0]["limit"] = float64(500 * (1 + r.Intn(3)))
		}
		return rec{"kind": "quote", "id": "m-" + raw + "-" + market, "venue": venue, "at": iso(at), "data": data}
	}
	depth := func(tok string, at float64) rec {
		p := 0.3 + 0.4*r.Float64()
		return rec{"kind": "depth", "id": "d-" + tok, "venue": "polymarket", "at": iso(at), "data": map[string]any{
			"venue": "polymarket", "ref": tok, "at": iso(at), "bids": [][2]float64{{p - 0.02, 100}}, "asks": [][2]float64{{p, 50 + 100*r.Float64()}, {p + 0.01, 300}}}}
	}
	out := [][2]any{}
	at := 0.0
	// Books first, before any market names them.
	out = append(out, [2]any{at, []rec{depth("t0", at), depth("t3", at)}})
	for i := 0; i < frames; i++ {
		at += 1 + float64(r.Intn(8))
		recs := []rec{}
		if i == 0 || i == frames/2 {
			if i > 0 {
				recs = append(recs, rec{"kind": "run", "at": iso(at), "data": map[string]any{}})
			}
			for gi, g := range games {
				recs = append(recs, fixture(g.raw, g, at, start(gi)))
			}
			// The same game under a second raw id (another book's slot).
			recs = append(recs, fixture("g1b", games[0], at, start(0)+1200))
		}
		// A book quoted just before the restart and first named by a market
		// just after it: the restart cleared the engine's books, so the
		// market must not see it (no new read of it follows).
		if i == frames/2-1 {
			recs = append(recs, depth("tr", at), depth("tr2", at))
		}
		if i == frames/2+1 {
			g := games[4]
			recs = append(recs, q(g, g.raw, "match_winner", "pinnacle", at))
			pm := q(g, g.raw, "match_winner", "polymarket", at)
			legs := pm["data"].(map[string]any)["legs"].([]map[string]any)
			legs[0]["ref"], legs[1]["ref"] = "tr", "tr2"
			recs = append(recs, pm)
		}
		for n := r.Intn(6); n > 0; n-- {
			gi := r.Intn(len(games))
			g, raw := games[gi], games[gi].raw
			if gi == 0 && r.Intn(3) == 0 {
				raw = "g1b"
			}
			if at >= start(gi) {
				continue
			}
			market := "match_winner"
			if r.Intn(3) == 0 {
				market = "nba_total_points"
			}
			switch k := r.Intn(10); {
			case k < 6:
				recs = append(recs, q(g, raw, market, venues[r.Intn(len(venues))], at))
			case k < 8:
				recs = append(recs, rec{"kind": "seen", "id": "m-" + raw + "-" + market, "venue": venues[r.Intn(len(venues))], "at": iso(at)})
			default:
				recs = append(recs, rec{"kind": "withdraw", "id": "m-" + raw + "-" + market, "venue": venues[r.Intn(len(venues))], "at": iso(at)})
			}
		}
		for n := r.Intn(3); n > 0; n-- {
			recs = append(recs, depth(tokens[r.Intn(len(tokens))], at))
		}
		if r.Intn(4) == 0 {
			recs = append(recs, rec{"kind": "cycle", "at": iso(at)})
		}
		// A seen for a market nobody holds.
		if r.Intn(20) == 0 {
			recs = append(recs, rec{"kind": "seen", "id": "m-nobody", "venue": "pinnacle", "at": iso(at)})
		}
		out = append(out, [2]any{at, recs})
	}
	// Long after: every game six hours past kickoff is written.
	end := start(len(games)) + 7*3600
	out = append(out, [2]any{end, []rec{{"kind": "cycle", "at": iso(end)}}})
	journalOf(t, dir, out)
	return dir
}

func unzstd(t *testing.T, path string) []byte {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	z, err := zstd.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	defer z.Close()
	b, err := io.ReadAll(z)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// sameArchive compares every finished file and open.json, byte for byte.
func sameArchive(t *testing.T, want, got string) {
	t.Helper()
	a, b := finished(t, want), finished(t, got)
	rel := func(root string, xs []string) []string {
		out := []string{}
		for _, x := range xs {
			r, _ := filepath.Rel(root, x)
			out = append(out, r)
		}
		sort.Strings(out)
		return out
	}
	ra, rb := rel(want, a), rel(got, b)
	if fmt.Sprint(ra) != fmt.Sprint(rb) {
		t.Fatalf("finished files differ:\n%v\n%v", ra, rb)
	}
	for _, r := range ra {
		if !bytes.Equal(unzstd(t, filepath.Join(want, r)), unzstd(t, filepath.Join(got, r))) {
			t.Fatalf("%s differs", r)
		}
	}
	if !bytes.Equal(unzstd(t, filepath.Join(want, "open.json.zst")), unzstd(t, filepath.Join(got, "open.json.zst"))) {
		t.Fatalf("open.json differs")
	}
}

func TestShardedBuildMatchesSingleBuilder(t *testing.T) {
	for _, seed := range []int64{1, 2, 3, 4} {
		data := slate(t, seed, 600)
		bets := 0
		for _, until := range []uint64{150, 450, 0} { // open games mid-slate, after the restart, finished
			one := filepath.Join(t.TempDir(), "p")
			if _, err := Run(Options{Data: data, Cache: one, Profile: "p", Floor: -1, Until: until, Checkpoint: time.Hour}); err != nil {
				t.Fatal(err)
			}
			for _, f := range finished(t, one) {
				bets += len(readFile(t, f).Bets)
			}
			for _, k := range []int{1, 2, 3, 7} {
				sh := filepath.Join(t.TempDir(), "p")
				if _, err := RunShards(Options{Data: data, Cache: sh, Profile: "p", Floor: -1, Until: until, Checkpoint: time.Hour}, k); err != nil {
					t.Fatal(err)
				}
				t.Run(fmt.Sprintf("seed%d-until%d-k%d", seed, until, k), func(t *testing.T) { sameArchive(t, one, sh) })
			}
		}
		if bets == 0 {
			t.Fatalf("seed %d: the slate produced no bets; the comparison proves nothing", seed)
		}
	}
}

// Stopping, checkpointing and reopening a sharded build anywhere continues
// exactly as an uninterrupted single builder.
func TestShardedResumeMatchesOneRun(t *testing.T) {
	data := slate(t, 7, 600)
	one := filepath.Join(t.TempDir(), "p")
	if _, err := Run(Options{Data: data, Cache: one, Profile: "p", Floor: -1, Checkpoint: time.Hour}); err != nil {
		t.Fatal(err)
	}
	sh := filepath.Join(t.TempDir(), "p")
	for _, until := range []uint64{1, 90, 301, 302, 480, 0} {
		x, err := OpenShards(Options{Data: data, Cache: sh, Profile: "p", Floor: -1, Until: until, Checkpoint: time.Hour}, 3)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := x.Step(0); err != nil {
			t.Fatal(err)
		}
		if err := x.Close(); err != nil {
			t.Fatal(err)
		}
	}
	sameArchive(t, one, sh)
	// A sharded checkpoint keeps one state directory.
	if dirs, _ := os.ReadDir(filepath.Join(sh, "shards")); len(dirs) != 1 {
		t.Fatalf("state dirs %d", len(dirs))
	}
	if err := Adopt(sh, "p", "q"); err != nil {
		t.Fatal(err)
	}
	if _, err := RunShards(Options{Data: data, Cache: sh, Profile: "q", Floor: -1}, 3); err != nil {
		t.Fatal(err)
	}
	if _, err := RunShards(Options{Data: data, Cache: sh, Profile: "p", Floor: -1}, 3); err == nil {
		t.Fatal("old profile accepted after adopt")
	}
}
