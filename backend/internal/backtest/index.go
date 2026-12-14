// Package backtest runs the archive page's backtest on the server.
//
// The research publisher (research/cache.py) writes the archive as a manifest
// plus content-addressed gzip parts grouped by game. One kickoff day is
// ~800 MB of JSON, far past what a browser can load, so the page now sends its
// rules here instead. The index keeps a compact copy of every stretch that a
// rule could ever select (within MaxHours of its start, EV >= Floor), re-reads
// only parts it hasn't seen (an unchanged game keeps its part file), and the
// recently used rule sets are recomputed as soon as the index moves, so a page
// load is served from a precomputed result.
package backtest

import (
	"bookviewer/internal/archive"
	"compress/gzip"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	// MaxHours is the earliest a rule may enter, before the stretch's start.
	MaxHours = 6.0
	// Floor is the lowest EV threshold a rule may use; stretches below it
	// are dropped from the index.
	Floor = 0.02
	// VotesFloor: a stretch recorded with source votes (archive.Vote) is
	// kept down to the archive's own floor, 0%, because re-weighting the
	// sources (reweight.go) can lift it over Floor. Without re-weighting
	// every rule's MinEV >= Floor drops it as before.
	VotesFloor = 0.0
)

type Settlement struct {
	Status string `json:"status"`
	Actual string `json:"actual"`
	Why    string `json:"why"`
}

// Closing is a bet's closing line. The archive records the last confident
// Blend (At/Fair) and the market's last read with every book's price
// (FinalAt/Book); resolveClosing (closing.go) picks the line when the index
// loads and drops the book.
type Closing struct {
	At            float64                      `json:"at"`
	Fair          float64                      `json:"fair"`
	Odds          float64                      `json:"odds"`
	Provisional   bool                         `json:"provisional"`
	Recorded      string                       `json:"recorded_market_id"`
	Sources       json.RawMessage              `json:"sources,omitempty"`
	FinalAt       float64                      `json:"final_at,omitempty"`
	FinalRecorded string                       `json:"final_recorded_market_id,omitempty"`
	Book          map[string]archive.BookQuote `json:"book,omitempty"`
	// Method: "blend" (exchanges/sharp books confident at the last read),
	// "consensus" (the books' line, internal/consensus), "stale blend" (the
	// last confident Blend, older than the last read, no consensus either).
	Method string `json:"method,omitempty"`
	// OneSided: the consensus had too few two-way prices and used the books'
	// one-sided (Over-only "8+") quotes, devigged with an assumed hold
	// (consensus "two-way first", 2026-11-20). The UI stars such a CLV.
	OneSided bool `json:"one_sided,omitempty"`
	// The last confident Blend, kept when the consensus replaced it.
	BlendAt   float64 `json:"blend_at,omitempty"`
	BlendFair float64 `json:"blend_fair,omitempty"`
}

// Latest is the newest read this closing describes (merges keep the latest).
func (c *Closing) Latest() float64 {
	if c.FinalAt > c.At {
		return c.FinalAt
	}
	return c.At
}

// Quality is the archive's fair-value description (builder.Quality), interned.
type Quality struct {
	Src    []string           `json:"src"`
	Pin    *float64           `json:"pin,omitempty"`
	Spread *float64           `json:"spread,omitempty"`
	Dis    float64            `json:"dis"`
	Liq    map[string]float64 `json:"liq,omitempty"`
	Votes  []archive.Vote     `json:"votes,omitempty"`
	hasPin bool
	liqSum float64
}

// Point is one stretch of a bet's price/fair, compact.
type Point struct {
	From, To, Start float64
	Odds, Net       float64
	Fair, EV        float64
	Limit, Depth    float64 // NaN = unknown
	Seg             int32
	Lv              [][3]float64
	Q               *Quality
}

type Bet struct {
	ID         string     `json:"id"`
	Fixture    string     `json:"fixture_id"`
	Day        string     `json:"day"`
	Sport      string     `json:"sport"`
	Match      string     `json:"match"`
	Market     string     `json:"market"`
	MarketID   string     `json:"market_id"`
	Recorded   string     `json:"recorded_market_id"` // the journal's market id (the market inspector reads it)
	Side       int        `json:"side"`
	Outcome    string     `json:"outcome"`
	Venue      string     `json:"venue"`
	Subject    string     `json:"subject"`
	Line       *float64   `json:"line"`
	Closing    *Closing   `json:"closing"`
	Settlement Settlement `json:"settlement"`
	Points     []Point    `json:"-"`
	// Same-game lean (teams.go): the team this bet backs, set at Refresh.
	Pro  string `json:"-"`
	Lean int    `json:"-"`
}

type rawPoint struct {
	From    float64         `json:"from"`
	To      float64         `json:"to"`
	Segment int32           `json:"segment"`
	Start   string          `json:"start"`
	Odds    float64         `json:"odds"`
	Net     float64         `json:"net"`
	Fair    float64         `json:"fair"`
	EV      float64         `json:"ev"`
	Depth   *float64        `json:"depth"`
	Limit   *float64        `json:"limit"`
	Lv      [][3]float64    `json:"lv"`
	Q       json.RawMessage `json:"q"`
}

type rawBet struct {
	Bet
	Path []rawPoint `json:"path"`
}

type part struct {
	bets []*Bet // pieces; one bet's path may span pieces/parts
}

// Index is the in-memory compact archive.
type Index struct {
	manifest string
	partsDir string

	mu       sync.RWMutex
	bets     []*Bet
	byID     map[string]*Bet
	version  int64 // bumped on every rebuild
	meta     Meta
	loadErr  string
	loading  bool
	progress string

	parts map[string]*part
	// Interned by a 128-bit hash of the content, not the raw JSON itself:
	// keyed by the raw string the keys alone were ~110 MB (2026-11-26).
	qualities map[internKey]*Quality
	ladders   map[internKey][][3]float64 // shared Lv arrays (read-only everywhere)
	scratch   []Point                    // readPart's per-bet buffer
	lastStat  time.Time
	lastSize  int64
	resStat   time.Time // results.json (player teams for the same-game lean)
}

// Meta describes what the index was built from.
type Meta struct {
	GeneratedAt     string   `json:"generated_at"`
	RecordedThrough float64  `json:"recorded_through"`
	Profile         string   `json:"profile"`
	Days            []string `json:"days"`
	Positions       int      `json:"positions"`
	Points          int      `json:"points"`
	BuiltAt         string   `json:"built_at"`
	BuildSeconds    float64  `json:"build_seconds"`
	Venues          []string `json:"venues"`
	Markets         []string `json:"markets"`
	Groups          []string `json:"groups"`
	LiqSources      []string `json:"liq_sources"`
	LiqRecorded     bool     `json:"liq_recorded"`
}

func NewIndex(manifest string) *Index {
	return &Index{manifest: manifest, partsDir: strings.TrimSuffix(manifest, filepath.Ext(manifest)) + ".parts",
		parts: map[string]*part{}, qualities: map[internKey]*Quality{}, ladders: map[internKey][][3]float64{}, byID: map[string]*Bet{}}
}

type internKey [16]byte

func hashKey(b []byte) internKey {
	s := sha256.Sum256(b)
	var k internKey
	copy(k[:], s[:16])
	return k
}

// ladder interns a point's 5-level ladder: consecutive stretches of a bet
// mostly carry the same one. nil and empty stay distinct (the bet API
// serialises them as null / []).
func (ix *Index) ladder(lv [][3]float64) [][3]float64 {
	if len(lv) == 0 {
		return lv
	}
	buf := make([]byte, 0, len(lv)*24)
	for _, l := range lv {
		for _, x := range l {
			buf = binary.LittleEndian.AppendUint64(buf, math.Float64bits(x))
		}
	}
	k := hashKey(buf)
	if s, ok := ix.ladders[k]; ok {
		return s
	}
	s := append([][3]float64(nil), lv...) // exact size, off the decoder's array
	ix.ladders[k] = s
	return s
}

var validPart = regexp.MustCompile(`^[a-f0-9]{64}\.json(\.gz)?$`)

func parseStart(s string) float64 {
	t, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		return math.NaN()
	}
	return float64(t.UnixNano()) / 1e9
}

func (ix *Index) quality(raw json.RawMessage) *Quality {
	if len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	k := hashKey(raw)
	if q, ok := ix.qualities[k]; ok {
		return q
	}
	q := &Quality{}
	if json.Unmarshal(raw, q) != nil {
		ix.qualities[k] = nil
		return nil
	}
	q.hasPin = q.Pin != nil
	for _, v := range q.Liq {
		q.liqSum += v
	}
	ix.qualities[k] = q
	return q
}

func (ix *Index) readPart(name, day string) (*part, error) {
	f, err := os.Open(filepath.Join(ix.partsDir, name))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var r interface{ Read([]byte) (int, error) } = f
	if strings.HasSuffix(name, ".gz") {
		z, err := gzip.NewReader(f)
		if err != nil {
			return nil, err
		}
		defer z.Close()
		r = z
	}
	var doc struct {
		Version int      `json:"version"`
		Bets    []rawBet `json:"bets"`
	}
	if err := json.NewDecoder(r).Decode(&doc); err != nil {
		return nil, fmt.Errorf("part %s: %w", name, err)
	}
	p := &part{}
	for i := range doc.Bets {
		rb := &doc.Bets[i]
		b := rb.Bet
		b.Day = day
		resolveClosing(&b)
		// Built in a reused buffer, then copied out at its exact size: the
		// append growth left up to half of every array unused (6.8M points
		// at 112 B each, 2026-11-26).
		pts := ix.scratch[:0]
		for _, q := range rb.Path {
			start := parseStart(q.Start)
			if q.EV < VotesFloor || !(q.To > start-MaxHours*3600) || !(q.From < start) {
				continue
			}
			qual := ix.quality(q.Q)
			if q.EV < Floor && (qual == nil || len(qual.Votes) == 0) {
				continue
			}
			pt := Point{From: q.From, To: q.To, Start: start, Odds: q.Odds, Net: q.Net, Fair: q.Fair, EV: q.EV,
				Limit: math.NaN(), Depth: math.NaN(), Seg: q.Segment, Lv: ix.ladder(q.Lv), Q: qual}
			if q.Limit != nil {
				pt.Limit = *q.Limit
			}
			if q.Depth != nil {
				pt.Depth = *q.Depth
			}
			pts = append(pts, pt)
		}
		if len(pts) > 0 {
			b.Points = append(make([]Point, 0, len(pts)), pts...)
		}
		clear(pts) // drop the buffer's references to ladders/qualities
		ix.scratch = pts[:0]
		bb := b
		p.bets = append(p.bets, &bb)
	}
	return p, nil
}

type manifestDoc struct {
	Version         int     `json:"version"`
	Profile         string  `json:"profile"`
	GeneratedAt     string  `json:"generated_at"`
	RecordedThrough float64 `json:"recorded_through"`
	Partitions      []struct {
		Day   string `json:"day"`
		Parts []struct {
			File string `json:"file"`
		} `json:"parts"`
	} `json:"partitions"`
}

// Refresh re-reads the manifest when it changed. Returns whether the index moved.
func (ix *Index) Refresh() (bool, error) {
	info, err := os.Stat(ix.manifest)
	if err != nil {
		return false, err
	}
	ix.mu.RLock()
	same := info.ModTime().Equal(ix.lastStat) && info.Size() == ix.lastSize && ix.bets != nil
	resPath := filepath.Join(filepath.Dir(ix.manifest), "results.json")
	var resMod time.Time
	if ri, err := os.Stat(resPath); err == nil {
		resMod = ri.ModTime()
	}
	same = same && resMod.Equal(ix.resStat)
	ix.mu.RUnlock()
	if same {
		return false, nil
	}
	began := time.Now()
	raw, err := os.ReadFile(ix.manifest)
	if err != nil {
		return false, err
	}
	var m manifestDoc
	if err := json.Unmarshal(raw, &m); err != nil || m.Version != 2 {
		return false, fmt.Errorf("unsupported archive manifest")
	}
	ix.mu.Lock()
	ix.loading = true
	ix.mu.Unlock()
	defer func() { ix.mu.Lock(); ix.loading = false; ix.progress = ""; ix.mu.Unlock() }()

	want := map[string]string{}
	total := 0
	for _, d := range m.Partitions {
		for _, p := range d.Parts {
			if validPart.MatchString(p.File) {
				want[p.File] = d.Day
				total++
			}
		}
	}
	// Parts are read off the request path; reading them one at a time keeps
	// the transient JSON to one part (<=8 MiB raw before decode).
	done := 0
	parts := map[string]*part{}
	for name, day := range want {
		if p := ix.parts[name]; p != nil {
			parts[name] = p
			continue
		}
		p, err := ix.readPart(name, day)
		if err != nil {
			return false, err
		}
		parts[name] = p
		done++
		if done%10 == 0 {
			ix.mu.Lock()
			ix.progress = fmt.Sprintf("read %d of %d new parts", done, total-len(parts)+done)
			ix.mu.Unlock()
		}
	}
	// Merge pieces by id (a long position is split across pieces).
	byID := map[string]*Bet{}
	var bets []*Bet
	names := make([]string, 0, len(parts))
	for name := range parts {
		names = append(names, name)
	}
	sort.Strings(names)
	venues, markets, liq := map[string]bool{}, map[string]bool{}, map[string]bool{}
	points := 0
	first := map[*Bet]*Bet{}    // merged bet -> its first piece
	pieces := map[*Bet][]*Bet{} // bets spanning several pieces
	for _, name := range names {
		for _, piece := range parts[name].bets {
			b := byID[piece.ID]
			if b == nil {
				c := *piece
				// Shared with the part (never copied: memory), capped so
				// nothing can append into an array an older snapshot may
				// still be reading.
				c.Points = piece.Points[:len(piece.Points):len(piece.Points)]
				b = &c
				byID[b.ID] = b
				first[b] = piece
				bets = append(bets, b)
			} else {
				if pieces[b] == nil {
					pieces[b] = []*Bet{first[b]}
				}
				pieces[b] = append(pieces[b], piece)
				if piece.Closing != nil && (b.Closing == nil || piece.Closing.Latest() >= b.Closing.Latest()) {
					b.Closing = piece.Closing
				}
			}
		}
	}
	// A multi-piece bet's points are concatenated (in piece order) into one
	// exact-size array, and its pieces are re-pointed into that array, so the
	// points are held once rather than once in the parts and again merged
	// (~540 MB of duplicates, 2026-11-26). Pieces are only ever read here.
	for b, ps := range pieces {
		n := 0
		for _, p := range ps {
			n += len(p.Points)
		}
		merged := make([]Point, 0, n)
		for _, p := range ps {
			off := len(merged)
			merged = append(merged, p.Points...)
			p.Points = merged[off:len(merged):len(merged)]
		}
		b.Points = merged
	}
	teams, terr := loadTeams(resPath)
	if terr != nil {
		teams = nil // every directional bet stays unresolved
	}
	liqRecorded := false
	for _, b := range bets {
		b.Pro, b.Lean = teams.proTeam(b)
		less := func(i, j int) bool {
			if b.Points[i].From != b.Points[j].From {
				return b.Points[i].From < b.Points[j].From
			}
			return b.Points[i].Seg < b.Points[j].Seg
		}
		if !sort.SliceIsSorted(b.Points, less) {
			b.Points = append([]Point(nil), b.Points...) // never reorder a shared array
			sort.SliceStable(b.Points, less)
		}
		points += len(b.Points)
		venues[b.Venue] = true
		markets[b.Market] = true
		for _, p := range b.Points {
			if p.Q != nil && p.Q.Liq != nil {
				liqRecorded = true
				for v := range p.Q.Liq {
					liq[v] = true
				}
			}
		}
	}
	sort.Slice(bets, func(i, j int) bool { return bets[i].ID < bets[j].ID })
	days := []string{}
	for _, d := range m.Partitions {
		days = append(days, d.Day)
	}
	keys := func(m map[string]bool) []string {
		out := make([]string, 0, len(m))
		for k := range m {
			out = append(out, k)
		}
		sort.Strings(out)
		return out
	}
	ix.mu.Lock()
	ix.parts = parts
	ix.bets, ix.byID = bets, byID
	ix.version++
	ix.lastStat, ix.lastSize, ix.resStat = info.ModTime(), info.Size(), resMod
	ix.meta = Meta{GeneratedAt: m.GeneratedAt, RecordedThrough: m.RecordedThrough, Profile: m.Profile, Days: days,
		Positions: len(bets), Points: points, BuiltAt: time.Now().UTC().Format(time.RFC3339),
		BuildSeconds: time.Since(began).Seconds(), Venues: keys(venues), Markets: keys(markets), Groups: groupsOf(markets), LiqSources: keys(liq), LiqRecorded: liqRecorded}
	ix.loadErr = ""
	// Interned qualities only grow; drop them when they far outnumber use.
	if len(ix.qualities) > 4*points+1000 {
		ix.qualities = map[internKey]*Quality{}
	}
	if len(ix.ladders) > 4*points+1000 {
		ix.ladders = map[internKey][][3]float64{}
	}
	ix.mu.Unlock()
	return true, nil
}

func (ix *Index) snapshot() ([]*Bet, int64, Meta) {
	ix.mu.RLock()
	defer ix.mu.RUnlock()
	return ix.bets, ix.version, ix.meta
}

func (ix *Index) Bet(id string) *Bet {
	ix.mu.RLock()
	defer ix.mu.RUnlock()
	return ix.byID[id]
}

// Status for the page while the index is (re)building.
func (ix *Index) Status() map[string]any {
	ix.mu.RLock()
	defer ix.mu.RUnlock()
	return map[string]any{"loading": ix.loading, "progress": ix.progress, "error": ix.loadErr, "ready": ix.bets != nil, "meta": ix.meta}
}

func (ix *Index) setErr(err error) {
	ix.mu.Lock()
	ix.loadErr = err.Error()
	ix.mu.Unlock()
}

func groupsOf(markets map[string]bool) []string {
	seen := map[string]bool{}
	for m := range markets {
		seen[Group(m)] = true
	}
	out := make([]string, 0, len(seen))
	for g := range seen {
		out = append(out, g)
	}
	sort.Strings(out)
	return out
}

// RecordedBet finds the exact recorded contract, independently of archive rule filters.
func (ix *Index) RecordedBet(market, venue string, side int) *Bet {
	ix.mu.RLock()
	defer ix.mu.RUnlock()
	for _, b := range ix.bets {
		if b.Recorded == market && b.Venue == venue && b.Side == side {
			return b
		}
	}
	return nil
}
