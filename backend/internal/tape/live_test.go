package tape

import (
	"bookviewer/internal/archive"
	"bookviewer/internal/domain"
	"bookviewer/internal/journal"
	"bookviewer/internal/research"
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"strconv"
	"testing"
	"time"

	"github.com/klauspost/compress/zstd"
)

// TestLiveEquivalence checks a tape against the journal replay on the live
// recordings, from the start of the journal (as the archive builds):
//
//  1. every frame's research.Update from Replay.Apply over the journal equals
//     (as JSON) Pricer.Price over the tape's decoded View;
//  2. archive.Run over the journal and Build + Run over the tape write the
//     same archive files, byte for byte.
//
// TAPE_LIVE_DATA = journal dir, TAPE_LIVE_OUT = an empty scratch dir,
// TAPE_LIVE_FRAMES = frames from the start (default 20000).
func TestLiveEquivalence(t *testing.T) {
	data, out := os.Getenv("TAPE_LIVE_DATA"), os.Getenv("TAPE_LIVE_OUT")
	if data == "" || out == "" {
		t.Skip("TAPE_LIVE_DATA/TAPE_LIVE_OUT not set")
	}
	n, _ := strconv.ParseUint(os.Getenv("TAPE_LIVE_FRAMES"), 10, 64)
	if n == 0 {
		n = 20000
	}
	if entries, _ := os.ReadDir(out); len(entries) > 0 {
		t.Fatalf("%s is not empty", out)
	}
	dirT, dirA, dirB := filepath.Join(out, "tape"), filepath.Join(out, "archive"), filepath.Join(out, "run")

	start := time.Now()
	sum, err := Build(BuildOptions{Data: data, Dir: dirT, Until: n, SegmentFrames: 5000})
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("tape: %d frames, %d segments, through seq %d, %s", sum.Frames, len(sum.Sealed), sum.Seq, time.Since(start))
	var size int64
	for _, s := range sum.Sealed {
		if fi, err := os.Stat(filepath.Join(dirT, s)); err == nil {
			size += fi.Size()
		}
	}
	t.Logf("tape size %.1f MB", float64(size)/1e6)

	// 1. Update by Update.
	start = time.Now()
	replay, err := research.New(research.State{}, nil)
	if err != nil {
		t.Fatal(err)
	}
	digests := map[uint64][32]byte{}
	err = journal.ReadFrom(data, 0, func(f journal.Frame, rs []journal.Record) error {
		if f.Seq > n {
			return errStopped
		}
		u, err := replay.Apply(research.Frame{Seq: f.Seq, At: f.At, Records: rs})
		if err != nil {
			return err
		}
		b, err := json.Marshal(u)
		if err != nil {
			return err
		}
		digests[f.Seq] = sha256.Sum256(b)
		return nil
	})
	if err != nil && !errors.Is(err, errStopped) {
		t.Fatal(err)
	}
	t.Logf("journal replay: %d frames, %s", len(digests), time.Since(start))
	start = time.Now()
	pricer := research.NewPricer(nil)
	frames, changed := 0, 0
	err = Read(dirT, func(f Frame) error {
		u := pricer.Price(f.View)
		b, err := json.Marshal(u)
		if err != nil {
			return err
		}
		want, ok := digests[f.View.Seq]
		if !ok {
			t.Fatalf("tape frame %d not in the journal replay", f.View.Seq)
		}
		if sha256.Sum256(b) != want {
			t.Fatalf("frame %d: tape Update differs from the journal replay's (%d rows, %d ended, %d closing)", f.View.Seq, len(u.Rows), len(u.Ended), len(u.Closing))
		}
		delete(digests, f.View.Seq)
		frames++
		changed += len(f.View.Changed)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(digests) != 0 {
		t.Fatalf("%d journal frames missing from the tape", len(digests))
	}
	t.Logf("tape pricing: %d frames, %d market pricings, Updates identical, %s", frames, changed, time.Since(start))

	// 2. Archive files.
	start = time.Now()
	if _, err := archive.Run(archive.Options{Data: data, Cache: dirA, Profile: "p-equivalence", Until: n, Checkpoint: 1000 * time.Hour}); err != nil {
		t.Fatal(err)
	}
	t.Logf("archive.Run: %s", time.Since(start))
	a := archiveFiles(t, dirA)
	for _, all := range []bool{false, true} {
		dir := dirB
		if all {
			dir = dirB + "-all"
		}
		start = time.Now()
		rs, err := Run(RunOptions{Tape: dirT, Out: dir, Profile: "p-equivalence", PriceAll: all})
		if err != nil {
			t.Fatal(err)
		}
		t.Logf("tape Run (price all %v): %+v, %s", all, rs, time.Since(start))
		b := archiveFiles(t, dir)
		if len(a) != len(b) {
			t.Fatalf("archive wrote %d files, the tape run %d", len(a), len(b))
		}
		for name, content := range a {
			if !bytes.Equal(content, b[name]) {
				t.Fatalf("%s differs", name)
			}
		}
		t.Logf("%d archive files identical (%d game files)", len(a), len(a)-1)
	}
}

// archiveFiles reads an archive cache's output files, decompressed.
func archiveFiles(t *testing.T, dir string) map[string][]byte {
	out := map[string][]byte{}
	names := []string{}
	filepath.WalkDir(dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		rel, _ := filepath.Rel(dir, path)
		if rel == "open.json.zst" || filepath.Dir(rel) != "." {
			names = append(names, rel)
		}
		return nil
	})
	sort.Strings(names)
	for _, rel := range names {
		f, err := os.Open(filepath.Join(dir, rel))
		if err != nil {
			t.Fatal(err)
		}
		z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<26))
		if err != nil {
			t.Fatal(err)
		}
		b, err := io.ReadAll(z)
		z.Close()
		f.Close()
		if err != nil {
			t.Fatal(err)
		}
		out[filepath.ToSlash(rel)] = b
	}
	if _, ok := out["open.json.zst"]; !ok {
		t.Fatalf("%s has no open.json.zst", dir)
	}
	return out
}

// TestLiveRun prices an existing tape (TAPE_LIVE_TAPE) into a fresh scratch
// dir (TAPE_LIVE_RUN), for timing and profiling (-cpuprofile).
func TestLiveRun(t *testing.T) {
	dir, out := os.Getenv("TAPE_LIVE_TAPE"), os.Getenv("TAPE_LIVE_RUN")
	if dir == "" || out == "" {
		t.Skip("TAPE_LIVE_TAPE/TAPE_LIVE_RUN not set")
	}
	os.RemoveAll(out)
	start := time.Now()
	sum, err := Run(RunOptions{Tape: dir, Out: out, Profile: "p-probe", Patch: json.RawMessage(os.Getenv("TAPE_LIVE_PATCH"))})
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("%+v in %s", sum, time.Since(start))
}

// TestLiveCensus counts what a tape's pricings are: markets with no
// bettable venue, and time to kickoff.
func TestLiveCensus(t *testing.T) {
	dir := os.Getenv("TAPE_LIVE_TAPE")
	if dir == "" {
		t.Skip("TAPE_LIVE_TAPE not set")
	}
	total, noBet, noEligible := 0, 0, 0
	buckets := map[string]int{}
	err := Read(dir, func(f Frame) error {
		for _, m := range f.View.Changed {
			total++
			bet, elig := false, false
			for v, q := range m.Quotes {
				if f.View.Config.Bettable[v] {
					bet = true
					if q.EVEligible {
						elig = true
					}
				}
			}
			if !bet {
				noBet++
			}
			if !elig {
				noEligible++
			}
			h := m.Fixture.Start.Sub(f.View.At).Hours()
			switch {
			case h <= 0.5:
				buckets["<=30m"]++
			case h <= 4:
				buckets["<=4h"]++
			case h <= 6:
				buckets["<=6h"]++
			case h <= 24:
				buckets["<=24h"]++
			default:
				buckets[">24h"]++
			}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("%d pricings: %d with no bettable venue, %d with no EV-eligible bettable quote; to kickoff %v", total, noBet, noEligible, buckets)
}

// TestLiveVsArchive compares a tape run's finished games (TAPE_LIVE_RUN, a
// `tape run` output) with an archive cache built by `research build`
// (TAPE_LIVE_ARCHIVE, e.g. the live profile's cache): every game file both
// hold must match except "cutoff", the flush time, which depends on where
// the builder's passes ended. Files only one side holds are counted (the two
// stand at different journal positions).
func TestLiveVsArchive(t *testing.T) {
	run, arc := os.Getenv("TAPE_LIVE_RUN"), os.Getenv("TAPE_LIVE_ARCHIVE")
	if run == "" || arc == "" {
		t.Skip("TAPE_LIVE_RUN/TAPE_LIVE_ARCHIVE not set")
	}
	list := func(dir string) map[string]bool {
		out := map[string]bool{}
		filepath.WalkDir(filepath.Join(dir, "days"), func(path string, d fs.DirEntry, err error) error {
			if err == nil && !d.IsDir() && filepath.Ext(path) == ".zst" {
				rel, _ := filepath.Rel(dir, path)
				out[filepath.ToSlash(rel)] = true
			}
			return nil
		})
		return out
	}
	read := func(path string) map[string]json.RawMessage {
		f, err := os.Open(path)
		if err != nil {
			t.Fatal(err)
		}
		defer f.Close()
		z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<26))
		if err != nil {
			t.Fatal(err)
		}
		defer z.Close()
		var v map[string]json.RawMessage
		if err := json.NewDecoder(z).Decode(&v); err != nil {
			t.Fatal(err)
		}
		delete(v, "cutoff")
		delete(v, "profile")
		return v
	}
	a, b := list(run), list(arc)
	same, onlyRun, onlyArc, bets := 0, 0, 0, 0
	for name := range a {
		if !b[name] {
			onlyRun++
			continue
		}
		x, y := read(filepath.Join(run, name)), read(filepath.Join(arc, name))
		for k := range y {
			if !bytes.Equal(x[k], y[k]) {
				t.Fatalf("%s: %q differs", name, k)
			}
		}
		if len(x) != len(y) {
			t.Fatalf("%s: fields differ", name)
		}
		var bs []json.RawMessage
		json.Unmarshal(x["bets"], &bs)
		bets += len(bs)
		same++
	}
	for name := range b {
		if !a[name] {
			onlyArc++
		}
	}
	t.Logf("%d game files identical (%d bets); %d only in the run, %d only in the archive", same, bets, onlyRun, onlyArc)
	if same == 0 {
		t.Fatal("no game file in common")
	}
}

// TestLiveCompareTapes decodes two tapes of the same journal (TAPE_LIVE_A,
// TAPE_LIVE_B) and reports the first frame whose View differs (up to
// TAPE_LIVE_UNTIL): a tape is a pure function of the journal, so two builds
// must agree frame for frame.
func TestLiveCompareTapes(t *testing.T) {
	a, b := os.Getenv("TAPE_LIVE_A"), os.Getenv("TAPE_LIVE_B")
	if a == "" || b == "" {
		t.Skip("TAPE_LIVE_A/TAPE_LIVE_B not set")
	}
	until, _ := strconv.ParseUint(os.Getenv("TAPE_LIVE_UNTIL"), 10, 64)
	frames := make(chan Frame, 64)
	go func() {
		defer close(frames)
		Read(b, func(f Frame) error {
			if until > 0 && f.View.Seq > until {
				return errStopped
			}
			frames <- f
			return nil
		})
	}()
	n, diffs := 0, 0
	err := Read(a, func(f Frame) error {
		if until > 0 && f.View.Seq > until {
			return errStopped
		}
		g, ok := <-frames
		if !ok {
			t.Fatalf("B ends before frame %d", f.View.Seq)
		}
		if g.View.Seq != f.View.Seq {
			t.Fatalf("frame %d vs %d", f.View.Seq, g.View.Seq)
		}
		n++
		if reflect.DeepEqual(f.View, g.View) && reflect.DeepEqual(f.Records, g.Records) {
			return nil
		}
		diffs++
		if diffs <= 3 {
			ma, mb := map[string]domain.Market{}, map[string]domain.Market{}
			for _, m := range f.View.Changed {
				ma[m.ID] = m
			}
			for _, m := range g.View.Changed {
				mb[m.ID] = m
			}
			for id, m := range ma {
				if o, ok := mb[id]; !ok {
					t.Logf("frame %d (%s): %s changed only in A (%s %v)", f.View.Seq, f.View.At, id, m.Key, m.Fixture.Start)
				} else if !reflect.DeepEqual(m, o) {
					for v, q := range m.Quotes {
						if !reflect.DeepEqual(q, o.Quotes[v]) {
							t.Logf("frame %d: %s venue %s differs:\n A %+v\n B %+v", f.View.Seq, id, v, q, o.Quotes[v])
						}
					}
					for v := range o.Quotes {
						if _, ok := m.Quotes[v]; !ok {
							t.Logf("frame %d: %s venue %s only in B", f.View.Seq, id, v)
						}
					}
				}
			}
			for id, m := range mb {
				if _, ok := ma[id]; !ok {
					t.Logf("frame %d (%s): %s changed only in B (%s)", f.View.Seq, f.View.At, id, m.Key)
				}
			}
			if !reflect.DeepEqual(f.View.Hidden, g.View.Hidden) {
				t.Logf("frame %d hidden: A %v B %v", f.View.Seq, f.View.Hidden, g.View.Hidden)
			}
		}
		return nil
	})
	if err != nil && !errors.Is(err, errStopped) {
		t.Fatal(err)
	}
	t.Logf("%d frames compared, %d differ", n, diffs)
}

// TestLiveRestoreDiff: for the markets tape B re-priced at frame
// TAPE_LIVE_AT (its first frame after a checkpoint restore) and tape A did
// not, print how B's view differs from A's last view (time fields zeroed).
func TestLiveRestoreDiff(t *testing.T) {
	a, b := os.Getenv("TAPE_LIVE_A"), os.Getenv("TAPE_LIVE_B")
	at, _ := strconv.ParseUint(os.Getenv("TAPE_LIVE_AT"), 10, 64)
	if a == "" || b == "" || at == 0 {
		t.Skip("TAPE_LIVE_A/TAPE_LIVE_B/TAPE_LIVE_AT not set")
	}
	last := map[string]domain.Market{}
	var aAt []string
	Read(a, func(f Frame) error {
		if f.View.Seq > at {
			return errStopped
		}
		for _, m := range f.View.Changed {
			if f.View.Seq == at {
				aAt = append(aAt, m.ID)
			}
			last[m.ID] = m
		}
		return nil
	})
	inA := map[string]bool{}
	for _, id := range aAt {
		inA[id] = true
	}
	shown := 0
	Read(b, func(f Frame) error {
		if f.View.Seq < at {
			return nil
		}
		for _, m := range f.View.Changed {
			if inA[m.ID] || shown >= 4 {
				continue
			}
			o, ok := last[m.ID]
			if !ok {
				t.Logf("%s: never viewed in A", m.ID)
				shown++
				continue
			}
			shown++
			if !reflect.DeepEqual(m.Fixture, o.Fixture) {
				t.Logf("%s fixture: A %+v B %+v", m.ID, o.Fixture, m.Fixture)
			}
			for v, q := range m.Quotes {
				p, ok := o.Quotes[v]
				if !ok {
					t.Logf("%s %s only in B", m.ID, v)
					continue
				}
				bq, bp := body(q), body(p)
				if !reflect.DeepEqual(bq, bp) {
					t.Logf("%s %s body differs:\n A %#v\n B %#v", m.ID, v, bp, bq)
				}
			}
			for v := range o.Quotes {
				if _, ok := m.Quotes[v]; !ok {
					t.Logf("%s %s only in A", m.ID, v)
				}
			}
		}
		return errStopped
	})
}

// TestLiveRestoreProbe replays the journal to TAPE_LIVE_AT, checkpoints
// through JSON, restores, and inspects TAPE_LIVE_MARKET in both replays.
func TestLiveRestoreProbe(t *testing.T) {
	data, id := os.Getenv("TAPE_LIVE_DATA"), os.Getenv("TAPE_LIVE_MARKET")
	at, _ := strconv.ParseUint(os.Getenv("TAPE_LIVE_AT"), 10, 64)
	if data == "" || id == "" || at == 0 {
		t.Skip("TAPE_LIVE_DATA/TAPE_LIVE_MARKET/TAPE_LIVE_AT not set")
	}
	r, err := research.New(research.State{}, nil)
	if err != nil {
		t.Fatal(err)
	}
	var when time.Time
	err = journal.ReadFrom(data, 0, func(f journal.Frame, rs []journal.Record) error {
		if f.Seq > at {
			return errStopped
		}
		when = f.At
		_, err := r.View(research.Frame{Seq: f.Seq, At: f.At, Records: rs})
		return err
	})
	if err != nil && !errors.Is(err, errStopped) {
		t.Fatal(err)
	}
	st := r.Checkpoint()
	raw, err := json.Marshal(st)
	if err != nil {
		t.Fatal(err)
	}
	var back research.State
	if err := json.Unmarshal(raw, &back); err != nil {
		t.Fatal(err)
	}
	kinds := map[string]int{}
	for _, rec := range back.Records {
		kinds[rec.Kind]++
	}
	t.Logf("checkpoint records: %v", kinds)
	r2, err := research.New(back, nil)
	if err != nil {
		t.Fatal(err)
	}
	d1, ok1 := r.Inspect(id, when)
	d2, ok2 := r2.Inspect(id, when)
	t.Logf("found %v %v", ok1, ok2)
	for v, q := range d1.Market.Quotes {
		p := d2.Market.Quotes[v]
		if !reflect.DeepEqual(q, p) {
			t.Logf("%s differs:\n continuous %+v\n restored   %+v", v, q.Legs[0], p.Legs[0])
			for _, rec := range back.Records {
				if rec.Kind == "depth" && strings.Contains(string(rec.Data), q.Legs[0].Ref) {
					t.Logf("checkpoint depth record for leg 0: id=%s venue=%s data=%.300s", rec.ID, rec.Venue, rec.Data)
				}
			}
		}
	}
}
