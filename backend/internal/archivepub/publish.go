// Package archivepub publishes the archive cache (internal/archive's per-game
// files + open.json.zst) as the archive page's version-2 manifest over
// content-addressed gzip parts. It replaced research/cache.py's Python
// publisher on 2026-11-14: that one json.loads()ed the whole 1 GB open.json
// every 5 minutes and re-read every finished game of any day that still had an
// open game (a 4 GB resident / 10 GB peak Python process that got the machine
// OOM-killing other work). Here every game is its own group, streamed one at a
// time, and a group whose inputs are unchanged keeps its parts unopened.
//
// Settlement stays in Python (bookviewer.ev_results.settle): this package
// reads the settlements Python computed (settlements.json) and reports the
// (sport, market, outcome) keys still missing for games that have a result;
// cache.py settles those and publishes again. A game with no result is
// settle(..., None) = pending, a constant.
//
// Not in research/cache.py's MODEL_SOURCES on purpose: nothing here changes
// what the archive contains, so editing it must not force a full rebuild.
package archivepub

import (
	"bookviewer/internal/archive"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/klauspost/compress/gzip"
	"github.com/klauspost/compress/zstd"
)

// PartBytes caps one part's raw JSON (the page's / backtest's read unit).
const PartBytes = 8 * 1024 * 1024

// PieceLen splits a very long position's path; readers rejoin pieces by id.
const PieceLen = 1000

// stateVersion invalidates every cached group when the part layout changes.
const stateVersion = "go-1"

var pending = json.RawMessage(`{"status":"pending","actual":"","why":"no result yet"}`)
var partName = regexp.MustCompile(`^[a-f0-9]{64}\.(json(\.gz)?|tmp)$`)
var retireName = regexp.MustCompile(`^[a-f0-9]{64}\.json(\.gz)?$`)

// Config is what cache.py passes on stdin.
type Config struct {
	Cache        string          `json:"cache"`       // the profile's cache dir
	Out          string          `json:"out"`         // archive.json
	State        string          `json:"state"`       // publish_state.json
	Results      string          `json:"results"`     // results.json (fid -> result)
	Settlements  string          `json:"settlements"` // settlements.json (Python's)
	Profile      string          `json:"profile"`
	Floor        float64         `json:"floor"`
	Seq          uint64          `json:"seq"`
	At           float64         `json:"at"`
	ResultsError string          `json:"results_error"`
	Limitations  json.RawMessage `json:"limitations"`
}

// Missing is a game with a result whose bets still need settling.
type Missing struct {
	RD   string      `json:"rd"` // digest of the result the keys must be settled against
	Keys [][3]string `json:"keys"`
}

// Summary is printed on stdout for cache.py.
type Summary struct {
	Positions int                        `json:"positions"`
	Groups    int                        `json:"groups"`
	Rebuilt   int                        `json:"rebuilt"`
	Fixtures  map[string]json.RawMessage `json:"fixtures"` // games rebuilt this pass
	Missing   map[string]Missing         `json:"missing"`
	Seconds   float64                    `json:"seconds"`
}

type partRef struct {
	File  string `json:"file"`
	Bytes int    `json:"bytes"`
}

type groupState struct {
	Sig       string      `json:"sig"`
	Parts     []partRef   `json:"parts"`
	Positions int         `json:"positions"`
	Missing   [][3]string `json:"missing,omitempty"`
	RD        string      `json:"rd,omitempty"`
}

type pubState struct {
	Version string                 `json:"version"`
	Profile string                 `json:"profile"`
	Groups  map[string]*groupState `json:"groups"` // "day|fid"
}

type settlementEntry struct {
	RD string                     `json:"rd"`
	S  map[string]json.RawMessage `json:"s"` // sport\x1fmarket\x1foutcome
}

type finished struct {
	name string
	path string
	size int64
	mod  int64
}

type group struct {
	day, fid string
	files    []finished
}

func key(day, fid string) string { return day + "|" + fid }

func settleKey(sport, market, outcome string) string {
	return sport + "\x1f" + market + "\x1f" + outcome
}

// Publish runs one publication. Memory is bounded by the largest single game.
func Publish(c Config) (Summary, error) {
	began := time.Now()
	sum := Summary{Fixtures: map[string]json.RawMessage{}, Missing: map[string]Missing{}}
	parts := strings.TrimSuffix(c.Out, filepath.Ext(c.Out)) + ".parts"
	if err := os.MkdirAll(parts, 0o755); err != nil {
		return sum, err
	}
	results := map[string]json.RawMessage{}
	if err := readJSON(c.Results, &results); err != nil {
		return sum, fmt.Errorf("results: %w", err)
	}
	rds := make(map[string]string, len(results))
	for fid, raw := range results {
		if string(raw) == "null" {
			continue // Python's results.get(fid) is None: pending
		}
		h := sha256.Sum256(raw)
		rds[fid] = hex.EncodeToString(h[:8])
	}
	settlements := map[string]*settlementEntry{}
	if err := readJSON(c.Settlements, &settlements); err != nil {
		return sum, fmt.Errorf("settlements: %w", err)
	}
	old := pubState{}
	if err := readJSON(c.State, &old); err != nil {
		old = pubState{} // a corrupt or pre-Go state only costs a full rebuild
	}
	if old.Version != stateVersion || old.Profile != c.Profile || old.Groups == nil {
		old = pubState{Groups: map[string]*groupState{}}
	}
	next := pubState{Version: stateVersion, Profile: c.Profile, Groups: map[string]*groupState{}}

	groups, err := finishedGroups(c.Cache)
	if err != nil {
		return sum, err
	}
	p := &publisher{c: c, parts: parts, results: rds, settlements: settlements, old: old, next: next, sum: &sum}

	// Open games first, streamed one element at a time.
	seen := map[string]bool{}
	openPath := filepath.Join(c.Cache, "open.json.zst")
	err = streamOpen(openPath, func(f *rawFile) error {
		fid := fileFixture(f)
		k := key(f.Day, fid)
		if seen[k] {
			return fmt.Errorf("open.json lists %s twice", k)
		}
		seen[k] = true
		g := groups[k]
		if g == nil {
			g = &group{day: f.Day, fid: fid}
		}
		return p.group(g, f)
	})
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return sum, err
	}
	keys := make([]string, 0, len(groups))
	for k := range groups {
		if !seen[k] {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	for _, k := range keys {
		if err := p.group(groups[k], nil); err != nil {
			return sum, err
		}
	}

	// Manifest: days newest first, games in fixture order within a day.
	byDay := map[string][]string{}
	for k := range next.Groups {
		day, _, _ := strings.Cut(k, "|")
		byDay[day] = append(byDay[day], k)
	}
	days := make([]string, 0, len(byDay))
	for d := range byDay {
		days = append(days, d)
	}
	sort.Sort(sort.Reverse(sort.StringSlice(days)))
	type partition struct {
		Day       string    `json:"day"`
		Positions int       `json:"positions"`
		Parts     []partRef `json:"parts"`
	}
	partitions := []partition{}
	newParts := map[string]bool{}
	for _, d := range days {
		ks := byDay[d]
		sort.Strings(ks)
		pt := partition{Day: d, Parts: []partRef{}}
		for _, k := range ks {
			g := next.Groups[k]
			pt.Positions += g.Positions
			pt.Parts = append(pt.Parts, g.Parts...)
			for _, r := range g.Parts {
				newParts[r.File] = true
			}
		}
		sum.Positions += pt.Positions
		partitions = append(partitions, pt)
	}
	limitations := c.Limitations
	if len(limitations) == 0 {
		limitations = json.RawMessage("[]")
	}
	manifest := struct {
		Version         int             `json:"version"`
		Profile         string          `json:"profile"`
		GeneratedAt     string          `json:"generated_at"`
		ResultsError    string          `json:"results_error"`
		EVFloor         float64         `json:"ev_floor"`
		Partitions      []partition     `json:"partitions"`
		Sequence        uint64          `json:"sequence"`
		RecordedThrough float64         `json:"recorded_through"`
		Limitations     json.RawMessage `json:"limitations"`
		Positions       int             `json:"positions"`
	}{2, c.Profile, time.Now().UTC().Format("2006-01-02T15:04:05.000000+00:00"), c.ResultsError, c.Floor,
		partitions, c.Seq, c.At, limitations, sum.Positions}

	// Grace starts when a part leaves the manifest, not when it was written.
	var previous struct {
		Partitions []struct {
			Parts []partRef `json:"parts"`
		} `json:"partitions"`
	}
	_ = readJSON(c.Out, &previous)
	retired := time.Now()
	for _, d := range previous.Partitions {
		for _, r := range d.Parts {
			if !newParts[r.File] && retireName.MatchString(r.File) {
				_ = os.Chtimes(filepath.Join(parts, r.File), retired, retired)
			}
		}
	}
	if err := writeJSONAtomic(c.Out, manifest); err != nil {
		return sum, err
	}
	if err := writeJSONAtomic(c.State, next); err != nil {
		return sum, err
	}
	entries, err := os.ReadDir(parts)
	if err == nil {
		cutoff := time.Now().Add(-time.Hour)
		for _, e := range entries {
			if newParts[e.Name()] || !partName.MatchString(e.Name()) {
				continue
			}
			if info, err := e.Info(); err == nil && info.ModTime().Before(cutoff) {
				_ = os.Remove(filepath.Join(parts, e.Name())) // a reader may hold it; retried next pass
			}
		}
	}
	sum.Groups = len(next.Groups)
	sum.Seconds = float64(time.Since(began).Milliseconds()) / 1000
	return sum, nil
}

type publisher struct {
	c           Config
	parts       string
	results     map[string]string // fid -> result digest (games with a result)
	settlements map[string]*settlementEntry
	old, next   pubState
	sum         *Summary
}

// settlementSig is what a group's settlements depend on.
func (p *publisher) settlementSig(fid string) (rd, sig string) {
	rd = p.results[fid]
	if rd == "" {
		return "", "pending"
	}
	e := p.settlements[fid]
	if e == nil || e.RD != rd {
		return rd, rd + ":none"
	}
	h := sha256.New()
	ks := make([]string, 0, len(e.S))
	for k := range e.S {
		ks = append(ks, k)
	}
	sort.Strings(ks)
	for _, k := range ks {
		h.Write([]byte(k))
		h.Write(e.S[k])
		h.Write([]byte{0})
	}
	return rd, rd + ":" + hex.EncodeToString(h.Sum(nil)[:8])
}

// rawFile is an archive.File with its bets left as encoded by the builder:
// hashing and publishing them needs no decode/re-encode (a full decode of
// the open games was 29 s and ~2 GB a pass even with nothing changed).
type rawFile struct {
	Day     string            `json:"day"`
	Fixture json.RawMessage   `json:"fixture"`
	Bets    []json.RawMessage `json:"bets"`
}

// betHead is what publishing reads of a bet: its path is only counted.
type betHead struct {
	ID      string  `json:"id"`
	Sport   string  `json:"sport"`
	Market  string  `json:"market"`
	Outcome string  `json:"outcome"`
	Path    pathLen `json:"path"`
}

// pathLen counts a JSON array's elements without copying them.
type pathLen int

func (n *pathLen) UnmarshalJSON(b []byte) error {
	depth, count, inString, escaped, empty := 0, 0, false, false, true
	for _, c := range b {
		switch {
		case inString:
			if escaped {
				escaped = false
			} else if c == '\\' {
				escaped = true
			} else if c == '"' {
				inString = false
			}
			continue
		case c == '"':
			inString = true
		case c == '[' || c == '{':
			depth++
			continue
		case c == ']' || c == '}':
			depth--
			continue
		case c == ',' && depth == 1:
			count++
			continue
		case c == ' ' || c == '\t' || c == '\r' || c == '\n':
			continue
		}
		if depth >= 1 {
			empty = false
		}
	}
	if !empty {
		count++
	}
	*n = pathLen(count)
	return nil
}

var errUnordered = errors.New("bets not in id order")

// group publishes one (day, game): its finished files plus, if still open,
// its open.json element. Unchanged inputs keep the previous parts.
func (p *publisher) group(g *group, open *rawFile) error {
	k := key(g.day, g.fid)
	h := sha256.New()
	fmt.Fprintf(h, "%s|%d|%d|%s\n", stateVersion, PartBytes, PieceLen, k)
	for _, f := range g.files {
		fmt.Fprintf(h, "f|%s|%d|%d\n", f.name, f.size, f.mod)
	}
	if open != nil {
		// The bets as the builder encoded them (deterministic: sorted ids,
		// sorted map keys), so the cutoff alone moving changes nothing.
		h.Write([]byte("o|"))
		h.Write(open.Fixture)
		for _, b := range open.Bets {
			h.Write([]byte{0})
			h.Write(b)
		}
	}
	rd, ssig := p.settlementSig(g.fid)
	fmt.Fprintf(h, "s|%s\n", ssig)
	sig := hex.EncodeToString(h.Sum(nil))
	if prev := p.old.Groups[k]; prev != nil && prev.Sig == sig && p.partsExist(prev.Parts) {
		p.next.Groups[k] = prev
		if len(prev.Missing) > 0 {
			p.addMissing(g.fid, prev.RD, prev.Missing)
		}
		return nil
	}

	var entry *settlementEntry
	if rd != "" {
		if e := p.settlements[g.fid]; e != nil && e.RD == rd {
			entry = e
		}
	}
	var (
		missing map[string][3]string
		st      *groupState
		chunk   bytes.Buffer
		n       int
	)
	reset := func() {
		missing = map[string][3]string{}
		st = &groupState{Sig: sig, Parts: []partRef{}, RD: rd}
		chunk.Reset()
		n = 0
	}
	reset()
	flush := func() error {
		if n == 0 {
			return nil
		}
		raw := append(append([]byte(`{"version":1,"bets":[`), chunk.Bytes()...), ']', '}')
		ref, err := p.writePart(raw)
		if err != nil {
			return err
		}
		st.Parts = append(st.Parts, ref)
		chunk.Reset()
		n = 0
		return nil
	}
	add := func(enc []byte) error {
		if n > 0 && chunk.Len()+1+len(enc) > PartBytes {
			if err := flush(); err != nil {
				return err
			}
		}
		if n > 0 {
			chunk.WriteByte(',')
		}
		chunk.Write(enc)
		n++
		return nil
	}
	// emit publishes one bet (in id order) and returns its id.
	emit := func(raw json.RawMessage) (string, error) {
		var hd betHead
		if err := json.Unmarshal(raw, &hd); err != nil {
			return "", err
		}
		st.Positions++
		settlement := pending
		if rd != "" {
			sk := settleKey(hd.Sport, hd.Market, hd.Outcome)
			if entry != nil && entry.S[sk] != nil {
				settlement = entry.S[sk]
			} else {
				missing[sk] = [3]string{hd.Sport, hd.Market, hd.Outcome}
			}
		}
		if hd.Path <= PieceLen {
			// The bet as encoded, with its settlement appended.
			body := bytes.TrimRight(raw, " \t\r\n")
			if len(body) < 2 || body[len(body)-1] != '}' {
				return "", fmt.Errorf("bet %s is not an object", hd.ID)
			}
			enc := make([]byte, 0, len(body)+len(settlement)+16)
			enc = append(enc, body[:len(body)-1]...)
			enc = append(enc, `,"settlement":`...)
			enc = append(enc, settlement...)
			enc = append(enc, '}')
			return hd.ID, add(enc)
		}
		// A very long position is split on interval boundaries; readers
		// rejoin the pieces by id.
		fields := map[string]json.RawMessage{}
		if err := json.Unmarshal(raw, &fields); err != nil {
			return "", err
		}
		var path []json.RawMessage
		if err := json.Unmarshal(fields["path"], &path); err != nil {
			return "", err
		}
		fields["settlement"] = settlement
		for s := 0; s < len(path); s += PieceLen {
			fields["path"] = joinRaw(path[s:min(s+PieceLen, len(path))])
			enc, err := json.Marshal(fields)
			if err != nil {
				return "", err
			}
			if err := add(enc); err != nil {
				return "", err
			}
		}
		return hd.ID, nil
	}

	var fixture json.RawMessage
	streamed := false
	if open == nil && len(g.files) == 1 {
		// One finished file (the usual case): stream it a bet at a time --
		// a busy game's file is ~0.5 GB of JSON. The builder writes ids in
		// ascending order; if one ever isn't, redo it the loaded way.
		last := ""
		fx, err := streamBets(g.files[0].path, func(raw json.RawMessage) error {
			id, err := emit(raw)
			if err != nil {
				return err
			}
			if id <= last && last != "" {
				return errUnordered
			}
			last = id
			return nil
		})
		switch {
		case err == nil:
			streamed, fixture = true, fx
		case errors.Is(err, errUnordered):
			reset() // parts already written are unreferenced, swept after an hour
		default:
			return fmt.Errorf("%s: %w", g.files[0].path, err)
		}
	}
	if !streamed {
		// Rebuild: merge the game's files (a game written twice -- postponed
		// -- joins its paths), finished files first, then the open element.
		sources := make([]*rawFile, 0, len(g.files)+1)
		for _, f := range g.files {
			var file rawFile
			if err := readZstdJSON(f.path, &file); err != nil {
				return fmt.Errorf("%s: %w", f.path, err)
			}
			sources = append(sources, &file)
		}
		if open != nil {
			sources = append(sources, open)
		}
		for _, f := range sources {
			if len(f.Fixture) > 0 && string(f.Fixture) != "null" {
				fixture = f.Fixture
			}
		}
		bets, err := mergeSources(sources)
		if err != nil {
			return fmt.Errorf("%s: %w", k, err)
		}
		ids := make([]string, len(bets))
		order := make([]int, len(bets))
		for i, raw := range bets {
			var id struct {
				ID string `json:"id"`
			}
			if err := json.Unmarshal(raw, &id); err != nil {
				return fmt.Errorf("%s: %w", k, err)
			}
			ids[i], order[i] = id.ID, i
		}
		sort.SliceStable(order, func(i, j int) bool { return ids[order[i]] < ids[order[j]] })
		for _, i := range order {
			if _, err := emit(bets[i]); err != nil {
				return fmt.Errorf("%s: %w", k, err)
			}
		}
	}
	if err := flush(); err != nil {
		return err
	}
	if len(missing) > 0 {
		ks := make([]string, 0, len(missing))
		for k := range missing {
			ks = append(ks, k)
		}
		sort.Strings(ks)
		for _, k := range ks {
			st.Missing = append(st.Missing, missing[k])
		}
		p.addMissing(g.fid, rd, st.Missing)
	}
	p.next.Groups[k] = st
	p.sum.Rebuilt++
	if fixture != nil {
		p.sum.Fixtures[g.fid] = fixture
	}
	return nil
}

// mergeSources is a game's bets. One source (the usual case) is returned as
// encoded. A game written more than once (postponed, or finished files plus
// an open element) merges by position id: paths joined in (from, segment)
// order, the latest closing kept -- finished files first, then the open one.
func mergeSources(sources []*rawFile) ([]json.RawMessage, error) {
	if len(sources) == 1 {
		return sources[0].Bets, nil
	}
	byID := map[string]*archive.Bet{}
	ids := []string{}
	for _, f := range sources {
		for _, raw := range f.Bets {
			var b archive.Bet
			if err := json.Unmarshal(raw, &b); err != nil {
				return nil, err
			}
			old := byID[b.ID]
			if old == nil {
				byID[b.ID] = &b
				ids = append(ids, b.ID)
				continue
			}
			old.Path = append(old.Path, b.Path...)
			sort.SliceStable(old.Path, func(i, j int) bool {
				if old.Path[i].From != old.Path[j].From {
					return old.Path[i].From < old.Path[j].From
				}
				return old.Path[i].Segment < old.Path[j].Segment
			})
			if b.Closing != nil && (old.Closing == nil || b.Closing.Latest() >= old.Closing.Latest()) {
				old.Closing = b.Closing
			}
		}
	}
	out := make([]json.RawMessage, 0, len(ids))
	for _, id := range ids {
		enc, err := json.Marshal(byID[id])
		if err != nil {
			return nil, err
		}
		out = append(out, enc)
	}
	return out, nil
}

func joinRaw(xs []json.RawMessage) json.RawMessage {
	size := 2
	for _, x := range xs {
		size += len(x) + 1
	}
	out := make([]byte, 0, size)
	out = append(out, '[')
	for i, x := range xs {
		if i > 0 {
			out = append(out, ',')
		}
		out = append(out, x...)
	}
	return append(out, ']')
}

func (p *publisher) addMissing(fid, rd string, keys [][3]string) {
	m := p.sum.Missing[fid]
	m.RD = rd
	m.Keys = append(m.Keys, keys...)
	p.sum.Missing[fid] = m
}

func (p *publisher) partsExist(refs []partRef) bool {
	for _, r := range refs {
		if _, err := os.Stat(filepath.Join(p.parts, r.File)); err != nil {
			return false
		}
	}
	return true
}

// writePart stores raw as <sha256>.json.gz (content-addressed: an existing
// file is the same bytes, but its mtime is refreshed so a part re-entering
// the manifest isn't swept by the retirement grace).
func (p *publisher) writePart(raw []byte) (partRef, error) {
	sum := sha256.Sum256(raw)
	name := hex.EncodeToString(sum[:]) + ".json.gz"
	path := filepath.Join(p.parts, name)
	ref := partRef{File: name, Bytes: len(raw)}
	if _, err := os.Stat(path); err == nil {
		now := time.Now()
		_ = os.Chtimes(path, now, now)
		return ref, nil
	}
	tmp := filepath.Join(p.parts, hex.EncodeToString(sum[:])+".tmp")
	f, err := os.Create(tmp)
	if err != nil {
		return ref, err
	}
	z, _ := gzip.NewWriterLevel(f, 6)
	_, err = z.Write(raw)
	if err == nil {
		err = z.Close()
	}
	if err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err != nil {
		os.Remove(tmp)
		return ref, err
	}
	return ref, os.Rename(tmp, path)
}

// finishedGroups lists days/<day>/<fid>.<born>.json.zst by (day, fid).
func finishedGroups(cache string) (map[string]*group, error) {
	out := map[string]*group{}
	paths, err := filepath.Glob(filepath.Join(cache, "days", "*", "*.json.zst"))
	if err != nil {
		return nil, err
	}
	sort.Strings(paths)
	for _, path := range paths {
		info, err := os.Stat(path)
		if err != nil {
			return nil, err
		}
		day := filepath.Base(filepath.Dir(path))
		name := filepath.Base(path)
		stem := strings.TrimSuffix(name, ".json.zst")
		dot := strings.LastIndexByte(stem, '.')
		if dot <= 0 {
			return nil, fmt.Errorf("unexpected archive file name %s", path)
		}
		fid := stem[:dot]
		k := key(day, fid)
		g := out[k]
		if g == nil {
			g = &group{day: day, fid: fid}
			out[k] = g
		}
		g.files = append(g.files, finished{name: name, path: path, size: info.Size(), mod: info.ModTime().UnixNano()})
	}
	return out, nil
}

func fileFixture(f *rawFile) string {
	var fx struct {
		ID string `json:"id"`
	}
	if len(f.Fixture) > 0 {
		_ = json.Unmarshal(f.Fixture, &fx)
	}
	if fx.ID == "" && len(f.Bets) > 0 {
		var b struct {
			FixtureID string `json:"fixture_id"`
		}
		_ = json.Unmarshal(f.Bets[0], &b)
		fx.ID = b.FixtureID
	}
	return fx.ID
}

// streamOpen decodes open.json.zst's top-level array one game at a time.
func streamOpen(path string, each func(*rawFile) error) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<31), zstd.WithDecoderConcurrency(1))
	if err != nil {
		return err
	}
	defer z.Close()
	dec := json.NewDecoder(z)
	tok, err := dec.Token()
	if err != nil {
		return err
	}
	if d, ok := tok.(json.Delim); !ok || d != '[' {
		if tok == nil {
			return nil // JSON null: no open games
		}
		return fmt.Errorf("open.json: expected an array")
	}
	for dec.More() {
		var file rawFile
		if err := dec.Decode(&file); err != nil {
			return err
		}
		if err := each(&file); err != nil {
			return err
		}
	}
	return nil
}

// streamBets decodes an archive File's bets one at a time (fixture returned).
func streamBets(path string, each func(json.RawMessage) error) (json.RawMessage, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<31), zstd.WithDecoderConcurrency(1))
	if err != nil {
		return nil, err
	}
	defer z.Close()
	dec := json.NewDecoder(z)
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return nil, fmt.Errorf("expected an object: %v", err)
	}
	var fixture json.RawMessage
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return nil, err
		}
		switch tok {
		case "bets":
			if tok, err := dec.Token(); err != nil || tok != json.Delim('[') {
				if tok == nil && err == nil {
					continue // null: no bets
				}
				return nil, fmt.Errorf("bets: expected an array: %v", err)
			}
			for dec.More() {
				var raw json.RawMessage
				if err := dec.Decode(&raw); err != nil {
					return nil, err
				}
				if err := each(raw); err != nil {
					return nil, err
				}
			}
			if _, err := dec.Token(); err != nil {
				return nil, err
			}
		case "fixture":
			if err := dec.Decode(&fixture); err != nil {
				return nil, err
			}
		default:
			var skip json.RawMessage
			if err := dec.Decode(&skip); err != nil {
				return nil, err
			}
		}
	}
	if string(fixture) == "null" {
		fixture = nil
	}
	return fixture, nil
}

func readZstdJSON(path string, v any) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<31), zstd.WithDecoderConcurrency(1))
	if err != nil {
		return err
	}
	defer z.Close()
	return json.NewDecoder(z).Decode(v)
}

// readJSON leaves v untouched when path is empty or missing.
func readJSON(path string, v any) error {
	if path == "" {
		return nil
	}
	f, err := os.Open(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	defer f.Close()
	return json.NewDecoder(f).Decode(v)
}

func writeJSONAtomic(path string, v any) error {
	tmp := path + ".tmp"
	f, err := os.Create(tmp)
	if err != nil {
		return err
	}
	enc := json.NewEncoder(f)
	enc.SetEscapeHTML(false)
	err = enc.Encode(v)
	if err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err != nil {
		os.Remove(tmp)
		return err
	}
	return os.Rename(tmp, path)
}
