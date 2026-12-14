package tape

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/journal"
	"bookviewer/internal/research"
	"encoding/json"
	"reflect"
	"testing"
	"time"
)

func ptr(x float64) *float64 { return &x }

func market(id string, at time.Time, odds float64, venues ...string) domain.Market {
	m := domain.Market{ID: id, Key: "nba_total_points", Line: ptr(220.5),
		Fixture: domain.Fixture{ID: "fx1", Sport: "nba", TeamA: "BOS", TeamB: "NYK", NameA: "Celtics", NameB: "Knicks", Start: at.Add(3 * time.Hour)},
		Quotes:  map[string]domain.Quote{}}
	for i, v := range venues {
		q := domain.Quote{Fixture: "fx1", Market: "nba_total_points", Line: ptr(220.5), EVEligible: true, Observed: at.Add(-time.Duration(i) * time.Second)}
		q.Legs[0] = domain.Leg{Label: "Over 220.5", Odds: odds + float64(i)/100, Levels: []domain.Level{{Odds: odds, Stake: 92.07}}, SourceAt: at.Add(-time.Minute)}
		q.Legs[1] = domain.Leg{Label: "Under 220.5", Odds: 1.97, Bid: .49, Ask: .51, Limit: ptr(250),
			ViaBooks: []domain.BookPrice{{Book: "dk", Odds: 1.95, Since: at.Add(-time.Hour)}}}
		m.Quotes[v] = q
	}
	return m
}

// The codec must hand back exactly the Views it was given, across frames
// that change one venue, drop one, change a header and hide/prune markets.
func TestCodecRoundTrip(t *testing.T) {
	t0 := time.Date(2026, 11, 17, 13, 20, 4, 982087900, time.UTC)
	cfg := fair.Default()
	views := []research.View{
		{Seq: 1, At: t0, EndAt: t0, Config: cfg, Changed: []domain.Market{market("a", t0, 2, "pinnacle", "sportsbet"), market("b", t0, 1.9, "tab")}},
		{Seq: 2, At: t0.Add(time.Second), EndAt: t0.Add(time.Second), Config: cfg, Changed: []domain.Market{market("a", t0.Add(time.Second), 2.05, "pinnacle", "sportsbet")}},
		{Seq: 3, At: t0.Add(2 * time.Second), EndAt: t0.Add(2 * time.Second), Config: cfg, Changed: []domain.Market{market("a", t0.Add(time.Second), 2.05, "pinnacle")}, Hidden: []string{"b"}},
		{Seq: 4, At: t0.Add(40 * time.Second), EndAt: t0.Add(2 * time.Second), Boundary: true, Config: cfg},
	}
	moved := market("a", t0.Add(time.Second), 2.05, "pinnacle")
	moved.Fixture.Start = moved.Fixture.Start.Add(time.Hour)
	other := fair.Default()
	other.MaxSpread = .08
	views = append(views, research.View{Seq: 5, At: t0.Add(41 * time.Second), EndAt: t0.Add(41 * time.Second), Config: other, Changed: []domain.Market{moved}, Pruned: []string{"b"}})
	records := [][]journal.Record{
		{{Kind: "fixture", ID: "fx1", Data: json.RawMessage(`{"id":"fx1","sport":"nba"}`)}, {Kind: "quote", ID: "a", Venue: "tab", Data: json.RawMessage(`{"fixture":"fx1","market":"x"}`)}, {Kind: "seen", ID: "a"}},
		nil, {{Kind: "quote", ID: "b", Venue: "tab", Data: json.RawMessage(`{"fixture":"fx2"}`)}}, nil, nil,
	}
	enc, dec := newEncoder(), newDecoder()
	for i, v := range views {
		fr, err := enc.encode(v, records[i])
		if err != nil {
			t.Fatal(err)
		}
		// Through the stored bytes, as a segment holds it.
		b, err := json.Marshal(fr)
		if err != nil {
			t.Fatal(err)
		}
		var back frame
		if err := json.Unmarshal(b, &back); err != nil {
			t.Fatal(err)
		}
		got, err := dec.decode(back)
		if err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(got.View, v) {
			t.Fatalf("frame %d:\n got %+v\nwant %+v", v.Seq, got.View, v)
		}
		want := []journal.Record{}
		for _, r := range records[i] {
			switch r.Kind {
			case "fixture":
				want = append(want, journal.Record{Kind: "fixture", ID: r.ID, At: v.At, Data: r.Data})
			}
		}
		for _, r := range records[i] {
			if r.Kind == "quote" {
				var q struct {
					Fixture string `json:"fixture"`
				}
				json.Unmarshal(r.Data, &q)
				data, _ := json.Marshal(q)
				want = append(want, journal.Record{Kind: "quote", ID: r.ID, At: v.At, Data: data})
			}
		}
		if len(want) == 0 {
			want = nil
		}
		if !reflect.DeepEqual(got.Records, want) {
			t.Fatalf("frame %d records:\n got %+v\nwant %+v", v.Seq, got.Records, want)
		}
	}
	// Frame 2 changed only pinnacle's odds... both venues' odds moved in
	// market(): check the delta really is per venue on a one-venue change.
	enc2 := newEncoder()
	a := market("a", t0, 2, "pinnacle", "sportsbet")
	if _, err := enc2.encode(research.View{Seq: 1, At: t0, EndAt: t0, Config: cfg, Changed: []domain.Market{a}}, nil); err != nil {
		t.Fatal(err)
	}
	b := market("a", t0, 2, "pinnacle", "sportsbet")
	q := b.Quotes["sportsbet"]
	q.Legs[0].Odds = 2.5
	b.Quotes["sportsbet"] = q
	fr, err := enc2.encode(research.View{Seq: 2, At: t0, EndAt: t0, Config: cfg, Changed: []domain.Market{b}}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(fr.Markets) != 1 || len(fr.Markets[0].Venues) != 1 || fr.Markets[0].Head != nil || fr.Config != nil {
		t.Fatalf("expected one venue delta, no header/config: %+v", fr)
	}
}

func TestPatcher(t *testing.T) {
	if _, err := Patcher(json.RawMessage(`{"max_age_ns": 1}`)); err == nil {
		t.Fatal("a MaxAge patch must be refused")
	}
	p, err := Patcher(json.RawMessage(`{"max_exchange_spread": 0.05, "bettable": {"novig": true}}`))
	if err != nil {
		t.Fatal(err)
	}
	c := fair.Default()
	out, err := p(c)
	if err != nil {
		t.Fatal(err)
	}
	if out.MaxExchangeSpread != .05 || !out.Bettable["novig"] || !out.Bettable["sportsbet"] || out.MaxAge != c.MaxAge {
		t.Fatalf("patch not merged: %+v", out)
	}
	if c.Bettable["novig"] || c.MaxExchangeSpread == .05 {
		t.Fatal("patch mutated the recorded config")
	}
	same, _ := Patcher(nil)
	if got, _ := same(c); !reflect.DeepEqual(got, c) {
		t.Fatal("empty patch must keep the recorded config")
	}
}

func roundTrip(t *testing.T, enc *encoder, dec *decoder, v research.View) frame {
	t.Helper()
	fr, err := enc.encode(v, nil)
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(fr)
	if err != nil {
		t.Fatal(err)
	}
	var back frame
	if err := json.Unmarshal(b, &back); err != nil {
		t.Fatal(err)
	}
	got, err := dec.decode(back)
	if err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got.View, v) {
		t.Fatalf("frame %d:\n got %+v\nwant %+v", v.Seq, got.View, v)
	}
	return fr
}

func parsed(t *testing.T, s string) time.Time {
	t.Helper()
	var x time.Time
	if err := json.Unmarshal([]byte(`"`+s+`"`), &x); err != nil {
		t.Fatal(err)
	}
	return x
}

func TestCodecEdges(t *testing.T) {
	t0 := parsed(t, "2026-11-17T13:20:05.0849622Z")
	cfg := fair.Default()
	enc, dec := newEncoder(), newDecoder()
	view := func(seq uint64, at time.Time, ms ...domain.Market) research.View {
		return research.View{Seq: seq, At: at, EndAt: at, Config: cfg, Changed: ms}
	}
	m := market("a", t0, 2, "pinnacle", "sportsbet")
	roundTrip(t, enc, dec, view(1, t0, m))

	// Re-seen at the same price: times only, no body.
	m2 := market("a", t0, 2, "pinnacle", "sportsbet")
	q := m2.Quotes["sportsbet"]
	q.Observed = parsed(t, "2026-11-17T13:20:09.5Z")
	m2.Quotes["sportsbet"] = q
	fr := roundTrip(t, enc, dec, view(2, t0.Add(time.Second), m2))
	if len(fr.Markets[0].Venues) != 1 || fr.Markets[0].Venues[0].Body != nil || fr.Markets[0].Venues[0].Times == nil {
		t.Fatalf("a re-seen quote must store times only: %+v", fr.Markets[0].Venues)
	}

	// A zero time, one more via book (count change), and a non-UTC time on
	// another venue (stored whole).
	m3 := market("a", t0, 2, "pinnacle", "sportsbet")
	q = m3.Quotes["sportsbet"]
	q.Observed = parsed(t, "2026-11-17T13:20:09.5Z")
	q.Legs[0].SourceAt = time.Time{}
	q.Legs[1].ViaBooks = append(q.Legs[1].ViaBooks, domain.BookPrice{Book: "fd", Odds: 1.96})
	m3.Quotes["sportsbet"] = q
	p := m3.Quotes["pinnacle"]
	p.Observed = parsed(t, "2026-11-17T18:50:09.5+05:30")
	m3.Quotes["pinnacle"] = p
	// time.Local (the journal's "+11:00" stamps parse to Local here).
	q.Legs[1].DepthAt = time.Unix(1794405200, 123456789)
	m3.Quotes["sportsbet"] = q
	fr = roundTrip(t, enc, dec, view(3, t0.Add(2*time.Second), m3))
	full := 0
	for _, vd := range fr.Markets[0].Venues {
		if vd.Full != nil {
			full++
		}
	}
	if full != 1 {
		t.Fatalf("the non-UTC quote must be stored whole: %+v", fr.Markets[0].Venues)
	}

	// The wholly-stored venue leaves: it must be reported gone.
	m4 := market("a", t0, 2, "sportsbet")
	m4.Quotes["sportsbet"] = m3.Quotes["sportsbet"]
	fr = roundTrip(t, enc, dec, view(4, t0.Add(3*time.Second), m4))
	gone := false
	for _, vd := range fr.Markets[0].Venues {
		gone = gone || vd.Gone
	}
	if !gone {
		t.Fatalf("a removed venue must be stored gone: %+v", fr.Markets[0].Venues)
	}

	// The fixture moves (kickoff), nothing else: the fixture is redefined.
	m5 := m4
	m5.Quotes = map[string]domain.Quote{"sportsbet": m4.Quotes["sportsbet"]}
	m5.Fixture.Start = m5.Fixture.Start.Add(30 * time.Minute)
	fr = roundTrip(t, enc, dec, view(5, t0.Add(4*time.Second), m5))
	if fr.Markets[0].Fixture == nil || len(fr.FixtureDefs) != 1 || fr.Markets[0].Head != nil || len(fr.Markets[0].Venues) != 0 {
		t.Fatalf("a moved fixture must be redefined alone: %+v", fr)
	}
	// Back to the first fixture: reused from the table, not redefined.
	m6 := m5
	m6.Fixture = m4.Fixture
	fr = roundTrip(t, enc, dec, view(6, t0.Add(5*time.Second), m6))
	if fr.Markets[0].Fixture == nil || len(fr.FixtureDefs) != 0 {
		t.Fatalf("a known fixture must be reused: %+v", fr)
	}
}
