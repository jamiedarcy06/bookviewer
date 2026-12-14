package research

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/journal"
	"encoding/json"
	"reflect"
	"testing"
	"time"
)

var now = time.Date(2026, 11, 7, 0, 0, 0, 0, time.UTC)

func initial() Frame {
	f := domain.Fixture{ID: "f", Sport: "nba", TeamA: "BOS", TeamB: "NYK", NameA: "Boston Celtics", NameB: "New York Knicks", Start: now.Add(2 * time.Hour)}
	q := domain.Quote{Fixture: "f", Market: "match_winner", EVEligible: true, Observed: now, Legs: [3]domain.Leg{{Label: "Boston Celtics", Odds: 2}, {Label: "New York Knicks", Odds: 2}}}
	s := q
	s.Legs[0].Odds = 2.2
	s.Legs[1].Odds = 1.9
	return Frame{Seq: 1, At: now, Records: []journal.Record{journal.NewRecord("fixture", "f", "", now, f), journal.NewRecord("quote", "m", "pinnacle", now, q), journal.NewRecord("quote", "m", "sportsbet", now, s)}}
}
func apply(t *testing.T, r *Replay, f Frame) Update {
	t.Helper()
	u, e := r.Apply(f)
	if e != nil {
		t.Fatal(e)
	}
	return u
}
func create(t *testing.T, s State, c *fair.Config) *Replay {
	t.Helper()
	r, e := New(s, c)
	if e != nil {
		t.Fatal(e)
	}
	return r
}

func TestRawReplayIncludesNegativeEVAndSources(t *testing.T) {
	r := create(t, State{}, nil)
	u := apply(t, r, initial())
	if len(u.Rows) != 2 {
		t.Fatal(u)
	}
	var negative bool
	for _, row := range u.Rows {
		if row.EV < 0 {
			negative = true
		}
	}
	if !negative {
		t.Fatal("negative EV omitted")
	}
	d, ok := r.Inspect("m", now)
	if !ok || !d.Fair.Confident || len(d.Market.Quotes) != 2 || len(d.ByVenue["sportsbet"].Sources) != 1 {
		t.Fatal(d)
	}
	if _, ok := r.Inspect("m", now.Add(-time.Second)); ok {
		t.Fatal("future checkpoint used for an earlier inspection")
	}
}
func TestCheckpointResumeDoesNotReopenOrInventChanges(t *testing.T) {
	r := create(t, State{}, nil)
	apply(t, r, initial())
	b, _ := json.Marshal(r.Checkpoint())
	var s State
	if e := json.Unmarshal(b, &s); e != nil {
		t.Fatal(e)
	}
	r = create(t, s, nil)
	u := apply(t, r, Frame{Seq: 2, At: now.Add(10 * time.Second)})
	if len(u.Rows) != 0 || len(u.Ended) != 0 || len(u.Closing) != 0 || u.Boundary {
		t.Fatal(u)
	}
	if len(r.Checkpoint().Active) != 2 {
		t.Fatal("lost candidates")
	}
}
func TestRestartAndGapBoundaries(t *testing.T) {
	r := create(t, State{}, nil)
	apply(t, r, initial())
	u := apply(t, r, Frame{Seq: 2, At: now.Add(time.Minute)})
	if !u.Boundary || !u.EndAt.Equal(now) || len(u.Ended) != 2 || len(u.Rows) != 2 {
		t.Fatal(u)
	}
	u = apply(t, r, Frame{Seq: 3, At: now.Add(70 * time.Second), Records: []journal.Record{journal.NewRecord("run", "", "", now, map[string]any{})}})
	if !u.Boundary || len(r.Checkpoint().Active) != 0 {
		t.Fatal("restart carried old quotes")
	}
}
func TestRecordedSettingsAndExplicitOverride(t *testing.T) {
	f := initial()
	c := fair.Default()
	c.MaxDisagreement = .01
	f.Records = append([]journal.Record{journal.NewRecord("run", "", "", now, map[string]any{"config": c})}, f.Records...)
	if u := apply(t, create(t, State{}, nil), f); len(u.Rows) != 0 {
		t.Fatal(u)
	}
	defaults := fair.Default()
	if u := apply(t, create(t, State{}, &defaults), f); len(u.Rows) != 2 {
		t.Fatal(u)
	}
	defaults.SourceWeights = map[string]float64{"pinnacle": 0}
	if u := apply(t, create(t, State{}, &defaults), initial()); len(u.Rows) != 0 {
		t.Fatal("disabled source still priced")
	}
}
func TestWithdrawAndAgeRemoveCandidates(t *testing.T) {
	r := create(t, State{}, nil)
	apply(t, r, initial())
	u := apply(t, r, Frame{Seq: 2, At: now.Add(10 * time.Second), Records: []journal.Record{journal.NewRecord("withdraw", "m", "pinnacle", now, nil)}})
	if len(u.Ended) != 2 {
		t.Fatal(u)
	}
	r = create(t, State{}, nil)
	apply(t, r, initial())
	for i := uint64(2); i < 33; i++ {
		apply(t, r, Frame{Seq: i, At: now.Add(time.Duration(i-1) * 10 * time.Second)})
	}
	if len(r.Checkpoint().Active) != 0 {
		t.Fatal("stale quotes priced")
	}
}
func TestInvalidConfigAndSequenceRejected(t *testing.T) {
	c := fair.Default()
	c.SourceWeights = map[string]float64{"pinnacle": -1}
	if _, e := New(State{}, &c); e == nil {
		t.Fatal("negative weight")
	}
	r := create(t, State{}, nil)
	apply(t, r, initial())
	if _, e := r.Apply(initial()); e == nil {
		t.Fatal("duplicate sequence")
	}
}

func TestReplayHeartbeatDoesNotRewriteClosingOrLosePriceChanges(t *testing.T) {
	r := create(t, State{}, nil)
	apply(t, r, initial())
	stamp := now.Add(10 * time.Second)
	u := apply(t, r, Frame{Seq: 2, At: stamp, Records: []journal.Record{journal.NewRecord("seen", "m", "pinnacle", stamp, nil)}})
	if len(u.Rows) != 0 || len(u.Closing) != 0 {
		t.Fatal("heartbeat multiplied history", u)
	}
	f := initial()
	var q domain.Quote
	if err := json.Unmarshal(f.Records[2].Data, &q); err != nil {
		t.Fatal(err)
	}
	q.Observed = stamp.Add(time.Second)
	q.Legs[0].Odds = 2.4
	u = apply(t, r, Frame{Seq: 3, At: q.Observed, Records: []journal.Record{journal.NewRecord("quote", "m", "sportsbet", q.Observed, q)}})
	if len(u.Rows) == 0 || len(u.Closing) != 1 {
		t.Fatal("price change hidden by replay cache", u)
	}
	// Recovered caches must still expire quotes and stop at kickoff.
	r = create(t, r.Checkpoint(), nil)
	for i := uint64(4); i < 40; i++ {
		apply(t, r, Frame{Seq: i, At: stamp.Add(time.Duration(i-2) * 10 * time.Second)})
	}
	if len(r.Rows(-1)) != 0 {
		t.Fatal("cache kept stale opportunities")
	}
}

func TestTargetedReplayMatchesFullScanAcrossDepthExpiryAndKickoff(t *testing.T) {
	fast, full := create(t, State{}, nil), create(t, State{}, nil)
	first := initial()
	var q domain.Quote
	_ = json.Unmarshal(first.Records[2].Data, &q)
	q.Legs[0].Ref = "token"
	first.Records[2] = journal.NewRecord("quote", "m", "sportsbet", now, q)
	// A second independent market catches invalidation that accidentally
	// affects every market or forgets time boundaries on unchanged markets.
	second := q
	line := 10.5
	second.Market = "nba_total_points"
	second.Line = &line
	first.Records = append(first.Records, journal.NewRecord("quote", "other", "sportsbet", now, second))
	d := domain.Depth{Venue: "sportsbet", Ref: "token", At: now.Add(5 * time.Second), Asks: [][2]float64{{1 / q.Legs[0].Odds, 50}}}
	frames := []Frame{first, {Seq: 2, At: now.Add(5 * time.Second), Records: []journal.Record{journal.NewRecord("depth", "", "sportsbet", d.At, d)}}}
	for i := uint64(3); i < 750; i++ {
		at := now.Add(time.Duration(i) * 10 * time.Second)
		f := Frame{Seq: i, At: at}
		if i%10 == 0 {
			f.Records = append(f.Records, journal.NewRecord("seen", "m", "pinnacle", at, nil), journal.NewRecord("seen", "m", "sportsbet", at, nil))
		}
		if i == 20 {
			f.Records = append(f.Records, journal.NewRecord("withdraw", "other", "sportsbet", at, nil))
		}
		if i == 25 {
			d.At = at
			d.Asks[0][1] = 100
			f.Records = append(f.Records, journal.NewRecord("depth", "", "sportsbet", at, d))
		}
		frames = append(frames, f)
	}
	for _, f := range frames {
		for id := range full.marketFixture {
			full.dirty[id] = true
		}
		a, b := apply(t, fast, f), apply(t, full, f)
		if !reflect.DeepEqual(a, b) {
			t.Fatalf("frame %d targeted output differs from full scan", f.Seq)
		}
	}
	if len(fast.Rows(-1)) != 0 {
		t.Fatal("kickoff left active rows")
	}
}
