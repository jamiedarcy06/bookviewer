// Package tape records the journal replay's model-independent half -- each
// frame's research.View: which markets' books changed, and how they looked --
// once, so a fair-model change is priced in minutes instead of a full journal
// replay (hours). Pricing a tape (Run) feeds research.Pricer and the archive
// builder exactly as the journal replay does; with the recorded configs it
// reproduces the archive byte for byte (live_test.go TestLiveEquivalence).
//
// What a tape fixes: everything upstream of fair.Evaluate -- the engine's
// views (quote freshness under each run's MaxAge, depth overlays, kickoff),
// which markets are priced at which frames, the archive's ingest records.
// What a run may change: any other fair.Config field (per-run patch) and the
// fair package's code (rebuild the binary). A MaxAge patch is refused: the
// views were taken under the recorded one.
//
// Layout: DIR/state.json.zst (the builder's checkpoint) and segments
// DIR/<first seq>.tape.zst, each a zstd stream of JSON lines, one per frame.
// A segment is self-contained: its string and fixture tables and every
// market's quote baseline start empty, so it decodes on its own.
//
// Most of a view's churn is books re-seen at the same price (79% of venue
// changes on 2026-11-11: only Observed moved), so a quote is stored as its
// body (every time field zeroed) only when that changed, and its times as
// integers relative to the frame plus each time's location class -- exact
// for UTC and time.Local times without a monotonic reading (all the journal
// holds: its "+11:00" stamps parse to Local); any other time stores the
// whole quote instead.
package tape

import (
	"encoding/json"
	"time"
)

// Version is the tape format; bump on any change to what a tape holds.
const Version = 1

// frame is one journal frame's View as stored.
type frame struct {
	Seq      uint64          `json:"s"`
	At       time.Time       `json:"t"`
	Boundary bool            `json:"b,omitempty"`
	EndAt    *time.Time      `json:"e,omitempty"` // only when it isn't At
	Config   json.RawMessage `json:"c,omitempty"` // the fair config, when it changed
	Names    []string        `json:"n,omitempty"` // strings interned from here on
	// Fixture table entries defined from here on: [index, fixture JSON].
	FixtureDefs []fixtureDef    `json:"d,omitempty"`
	Fixtures    []fixtureRecord `json:"f,omitempty"` // the frame's fixture records, in order
	Quotes      [][2]int        `json:"q,omitempty"` // its quote records: [market, fixture], in order
	Markets     []marketDelta   `json:"m,omitempty"` // View.Changed, in order
	Hidden      []int           `json:"x,omitempty"`
	Pruned      []int           `json:"p,omitempty"`
}

type fixtureDef struct {
	Index int             `json:"i"`
	Data  json.RawMessage `json:"d"`
}

type fixtureRecord struct {
	ID   int             `json:"i"`
	Data json.RawMessage `json:"d"`
}

// marketDelta is one changed market against its last appearance in the
// segment: its header (the market without fixture or quotes) and fixture
// (a fixture-table index) when they changed, and each venue whose quote did.
type marketDelta struct {
	ID      int             `json:"i"`
	Head    json.RawMessage `json:"h,omitempty"`
	Fixture *int            `json:"f,omitempty"`
	Venues  []venueDelta    `json:"v,omitempty"`
}

// venueDelta is one venue's quote change: Gone (left the market), Full (the
// whole quote, times included), or Body (the quote with every time field
// zero; absent = unchanged) and Times (absent = unchanged): Observed, then
// each leg's SourceAt and DepthAt, then leg 0's ViaBooks' Since, then leg
// 1's -- nanoseconds after the frame's time, with Class one character per
// time: 'z' the zero time (stored 0), 'u' UTC, 'l' time.Local.
type venueDelta struct {
	Venue int             `json:"v"`
	Gone  bool            `json:"g,omitempty"`
	Full  json.RawMessage `json:"q,omitempty"`
	Body  json.RawMessage `json:"b,omitempty"`
	Times []int64         `json:"t,omitempty"`
	Class string          `json:"c,omitempty"`
}
