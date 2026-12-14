package tape

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/journal"
	"bookviewer/internal/research"
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"reflect"
	"sort"
	"time"
)

// stamps are a quote's time fields in a fixed order (see venueDelta): each
// as absolute UnixNano and its class -- 'z' the zero time, 'u' UTC, 'l'
// time.Local (the journal's "+11:00" stamps parse to Local).
type stamps struct {
	at  []int64
	cls []byte
}

// timeClass is t's class, or 0 when t can't be stored as UnixNano + class
// exactly (another location, a monotonic reading, out of int64 range).
func timeClass(t time.Time) byte {
	if t.IsZero() {
		return 'z'
	}
	if t != t.Round(0) {
		return 0
	}
	if y := t.Year(); y <= 1678 || y >= 2262 {
		return 0
	}
	switch t.Location() {
	case time.UTC:
		return 'u'
	case time.Local:
		return 'l'
	}
	return 0
}

// plainTime reports whether t round-trips through stamps exactly.
func plainTime(t time.Time) bool { return timeClass(t) != 0 }

func fromStamp(n int64, cls byte) time.Time {
	switch cls {
	case 'z':
		return time.Time{}
	case 'u':
		return time.Unix(0, n).UTC()
	}
	return time.Unix(0, n) // Local
}

func stampsOf(q *domain.Quote) (stamps, bool) {
	var s stamps
	ok := true
	add := func(t time.Time) {
		c := timeClass(t)
		if c == 0 {
			ok = false
		}
		s.cls = append(s.cls, c)
		if c == 'z' {
			s.at = append(s.at, 0)
			return
		}
		s.at = append(s.at, t.UnixNano())
	}
	add(q.Observed)
	for i := range q.Legs {
		add(q.Legs[i].SourceAt)
		add(q.Legs[i].DepthAt)
	}
	for i := range q.Legs {
		for _, b := range q.Legs[i].ViaBooks {
			add(b.Since)
		}
	}
	return s, ok
}

func (s stamps) equal(o stamps) bool {
	if len(s.at) != len(o.at) || string(s.cls) != string(o.cls) {
		return false
	}
	for i := range s.at {
		if s.at[i] != o.at[i] {
			return false
		}
	}
	return true
}

// body is the quote with every time field zeroed (ViaBooks copied, never
// the view's own slice modified).
func body(q domain.Quote) domain.Quote {
	q.Observed = time.Time{}
	for i := range q.Legs {
		q.Legs[i].SourceAt, q.Legs[i].DepthAt = time.Time{}, time.Time{}
		if len(q.Legs[i].ViaBooks) > 0 {
			via := append([]domain.BookPrice(nil), q.Legs[i].ViaBooks...)
			for j := range via {
				via[j].Since = time.Time{}
			}
			q.Legs[i].ViaBooks = via
		}
	}
	return q
}

// withStamps puts absolute times back on a body (copying ViaBooks).
func withStamps(q domain.Quote, s stamps) (domain.Quote, error) {
	n := 1 + 2*len(q.Legs)
	for i := range q.Legs {
		n += len(q.Legs[i].ViaBooks)
	}
	if len(s.at) != n || len(s.cls) != n {
		return q, fmt.Errorf("tape: %d times (%d classes) for a quote holding %d", len(s.at), len(s.cls), n)
	}
	for _, c := range s.cls {
		if c != 'z' && c != 'u' && c != 'l' {
			return q, fmt.Errorf("tape: time class %q", c)
		}
	}
	k := 0
	next := func() time.Time {
		t := fromStamp(s.at[k], s.cls[k])
		k++
		return t
	}
	q.Observed = next()
	for i := range q.Legs {
		q.Legs[i].SourceAt = next()
		q.Legs[i].DepthAt = next()
	}
	for i := range q.Legs {
		if len(q.Legs[i].ViaBooks) > 0 {
			via := append([]domain.BookPrice(nil), q.Legs[i].ViaBooks...)
			for j := range via {
				via[j].Since = next()
			}
			q.Legs[i].ViaBooks = via
		}
	}
	return q, nil
}

type lastQuote struct {
	body   domain.Quote
	stamps stamps
}

type marketHead struct {
	ID      string   `json:"id"`
	Key     string   `json:"key"`
	Subject string   `json:"subject,omitempty"`
	Line    *float64 `json:"line,omitempty"`
}

func headOf(m *domain.Market) marketHead {
	return marketHead{ID: m.ID, Key: m.Key, Subject: m.Subject, Line: m.Line}
}

type lastMarket struct {
	head    marketHead
	fixture domain.Fixture
	present map[int]bool       // venues in the market at its last appearance
	quotes  map[int]*lastQuote // venue -> last stored as body + times
}

// digest identifies a stored fixture encoding (128 bits of SHA-256).
type digest [16]byte

func digestOf(b []byte) digest {
	h := sha256.Sum256(b)
	var d digest
	copy(d[:], h[:16])
	return d
}

// encoder turns Views into stored frames for one segment. Equality is
// reflect.DeepEqual against the last stored value: it can only err towards
// storing a value again (nil vs empty slice, NaN), never towards dropping a
// change.
type encoder struct {
	names    map[string]int
	pending  []string
	fixtures map[digest]int
	markets  map[int]*lastMarket
	config   []byte
}

func newEncoder() *encoder {
	return &encoder{names: map[string]int{}, fixtures: map[digest]int{}, markets: map[int]*lastMarket{}}
}

func (e *encoder) intern(s string) int {
	if i, ok := e.names[s]; ok {
		return i
	}
	i := len(e.names)
	e.names[s] = i
	e.pending = append(e.pending, s)
	return i
}

// encode stores one frame: its View and the ingest-side records the archive
// builder reads (fixture records whole, quote records' fixture ids).
func (e *encoder) encode(v research.View, records []journal.Record) (frame, error) {
	fr := frame{Seq: v.Seq, At: v.At, Boundary: v.Boundary}
	if c := timeClass(v.At); c != 'u' && c != 'l' {
		return fr, fmt.Errorf("tape: frame %d time %v is not a plain UTC/Local time", v.Seq, v.At)
	}
	if v.EndAt != v.At {
		end := v.EndAt
		fr.EndAt = &end
	}
	c, err := json.Marshal(v.Config)
	if err != nil {
		return fr, err
	}
	if !bytes.Equal(c, e.config) {
		fr.Config, e.config = c, c
	}
	for _, r := range records {
		switch r.Kind {
		case "fixture":
			fr.Fixtures = append(fr.Fixtures, fixtureRecord{ID: e.intern(r.ID), Data: append(json.RawMessage(nil), r.Data...)})
		case "quote":
			var q struct {
				Fixture string `json:"fixture"`
			}
			if err := json.Unmarshal(r.Data, &q); err != nil {
				return fr, err
			}
			fr.Quotes = append(fr.Quotes, [2]int{e.intern(r.ID), e.intern(q.Fixture)})
		}
	}
	base := v.At.UnixNano()
	for i := range v.Changed {
		m := &v.Changed[i]
		id := e.intern(m.ID)
		d := marketDelta{ID: id}
		last := e.markets[id]
		if last == nil {
			last = &lastMarket{present: map[int]bool{}, quotes: map[int]*lastQuote{}}
			e.markets[id] = last
		}
		if h := headOf(m); last.head.ID == "" || !reflect.DeepEqual(h, last.head) {
			hb, err := json.Marshal(h)
			if err != nil {
				return fr, err
			}
			d.Head, last.head = hb, h
		}
		if d.Head != nil || !reflect.DeepEqual(m.Fixture, last.fixture) {
			fb, err := json.Marshal(m.Fixture)
			if err != nil {
				return fr, err
			}
			k := digestOf(fb)
			idx, ok := e.fixtures[k]
			if !ok {
				idx = len(e.fixtures)
				e.fixtures[k] = idx
				fr.FixtureDefs = append(fr.FixtureDefs, fixtureDef{Index: idx, Data: fb})
			}
			d.Fixture, last.fixture = &idx, m.Fixture
		}
		venues := make([]string, 0, len(m.Quotes))
		for venue := range m.Quotes {
			venues = append(venues, venue)
		}
		sort.Strings(venues)
		present := map[int]bool{}
		for _, venue := range venues {
			q := m.Quotes[venue]
			vi := e.intern(venue)
			present[vi] = true
			prev := last.quotes[vi]
			s, plain := stampsOf(&q)
			if !plain {
				full, err := json.Marshal(q)
				if err != nil {
					return fr, err
				}
				d.Venues = append(d.Venues, venueDelta{Venue: vi, Full: full})
				delete(last.quotes, vi) // no baseline: the next change is stored whole
				continue
			}
			b := body(q)
			vd := venueDelta{Venue: vi}
			if prev == nil || !reflect.DeepEqual(b, prev.body) {
				if vd.Body, err = json.Marshal(b); err != nil {
					return fr, err
				}
			}
			if prev == nil || !s.equal(prev.stamps) {
				vd.Times = make([]int64, len(s.at))
				for j, t := range s.at {
					if s.cls[j] != 'z' {
						vd.Times[j] = t - base
					}
				}
				vd.Class = string(s.cls)
			}
			if vd.Body == nil && vd.Times == nil {
				continue
			}
			d.Venues = append(d.Venues, vd)
			last.quotes[vi] = &lastQuote{body: b, stamps: s}
		}
		gone := []int{}
		for vi := range last.present {
			if !present[vi] {
				gone = append(gone, vi)
			}
		}
		sort.Ints(gone)
		for _, vi := range gone {
			d.Venues = append(d.Venues, venueDelta{Venue: vi, Gone: true})
			delete(last.quotes, vi)
		}
		last.present = present
		fr.Markets = append(fr.Markets, d)
	}
	for _, id := range v.Hidden {
		fr.Hidden = append(fr.Hidden, e.intern(id))
	}
	for _, id := range v.Pruned {
		fr.Pruned = append(fr.Pruned, e.intern(id))
	}
	fr.Names, e.pending = e.pending, nil
	return fr, nil
}

// Frame is one decoded tape frame: the View to price and the ingest-side
// records for the archive builder (fixture records, then quote records
// carrying only their fixture id -- all Builder.Ingest reads).
type Frame struct {
	View    research.View
	Records []journal.Record
}

// Journal is the journal frame the archive builder's Consume reads.
func (f Frame) Journal() journal.Frame { return journal.Frame{Seq: f.View.Seq, At: f.View.At} }

type decodedMarket struct {
	head    marketHead
	fixture domain.Fixture
	hasFix  bool
	quotes  map[string]domain.Quote
	bodies  map[string]*lastQuote // venues stored as body + times
}

// decoder rebuilds Views from one segment's stored frames.
type decoder struct {
	names     []string
	fixtures  map[int]domain.Fixture
	markets   map[int]*decodedMarket
	config    fair.Config
	hasConfig bool
}

func newDecoder() *decoder {
	return &decoder{fixtures: map[int]domain.Fixture{}, markets: map[int]*decodedMarket{}}
}

func (d *decoder) name(i int) (string, error) {
	if i < 0 || i >= len(d.names) {
		return "", fmt.Errorf("tape: name %d out of range", i)
	}
	return d.names[i], nil
}

func (d *decoder) decode(fr frame) (Frame, error) {
	d.names = append(d.names, fr.Names...)
	if len(fr.Config) > 0 {
		var c fair.Config
		if err := json.Unmarshal(fr.Config, &c); err != nil {
			return Frame{}, err
		}
		d.config, d.hasConfig = c, true
	}
	if !d.hasConfig {
		return Frame{}, fmt.Errorf("tape: frame %d has no config", fr.Seq)
	}
	for _, def := range fr.FixtureDefs {
		var f domain.Fixture
		if err := json.Unmarshal(def.Data, &f); err != nil {
			return Frame{}, err
		}
		d.fixtures[def.Index] = f
	}
	v := research.View{Seq: fr.Seq, At: fr.At, Boundary: fr.Boundary, EndAt: fr.At, Config: d.config}
	if fr.EndAt != nil {
		v.EndAt = *fr.EndAt
	}
	out := Frame{}
	for _, f := range fr.Fixtures {
		id, err := d.name(f.ID)
		if err != nil {
			return Frame{}, err
		}
		out.Records = append(out.Records, journal.Record{Kind: "fixture", ID: id, At: fr.At, Data: f.Data})
	}
	for _, q := range fr.Quotes {
		id, err := d.name(q[0])
		if err != nil {
			return Frame{}, err
		}
		fixture, err := d.name(q[1])
		if err != nil {
			return Frame{}, err
		}
		data, _ := json.Marshal(struct {
			Fixture string `json:"fixture"`
		}{fixture})
		out.Records = append(out.Records, journal.Record{Kind: "quote", ID: id, At: fr.At, Data: data})
	}
	base := fr.At.UnixNano()
	for _, md := range fr.Markets {
		dm := d.markets[md.ID]
		if dm == nil {
			dm = &decodedMarket{quotes: map[string]domain.Quote{}, bodies: map[string]*lastQuote{}}
			d.markets[md.ID] = dm
		}
		if len(md.Head) > 0 {
			var h marketHead
			if err := json.Unmarshal(md.Head, &h); err != nil {
				return Frame{}, err
			}
			dm.head = h
		}
		if dm.head.ID == "" {
			return Frame{}, fmt.Errorf("tape: frame %d: market %d has no header", fr.Seq, md.ID)
		}
		if md.Fixture != nil {
			f, ok := d.fixtures[*md.Fixture]
			if !ok {
				return Frame{}, fmt.Errorf("tape: frame %d: fixture %d undefined", fr.Seq, *md.Fixture)
			}
			dm.fixture, dm.hasFix = f, true
		}
		if !dm.hasFix {
			return Frame{}, fmt.Errorf("tape: frame %d: market %d has no fixture", fr.Seq, md.ID)
		}
		quotes := make(map[string]domain.Quote, len(dm.quotes)+len(md.Venues))
		for venue, q := range dm.quotes {
			quotes[venue] = q
		}
		for _, vd := range md.Venues {
			venue, err := d.name(vd.Venue)
			if err != nil {
				return Frame{}, err
			}
			switch {
			case vd.Gone:
				delete(quotes, venue)
				delete(dm.bodies, venue)
			case len(vd.Full) > 0:
				var q domain.Quote
				if err := json.Unmarshal(vd.Full, &q); err != nil {
					return Frame{}, err
				}
				quotes[venue] = q
				delete(dm.bodies, venue)
			default:
				prev := dm.bodies[venue]
				lq := &lastQuote{}
				if len(vd.Body) > 0 {
					if err := json.Unmarshal(vd.Body, &lq.body); err != nil {
						return Frame{}, err
					}
				} else if prev != nil {
					lq.body = prev.body
				} else {
					return Frame{}, fmt.Errorf("tape: frame %d: %s on market %d has no body", fr.Seq, venue, md.ID)
				}
				if vd.Times != nil {
					if len(vd.Class) != len(vd.Times) {
						return Frame{}, fmt.Errorf("tape: frame %d: %d times, %d classes", fr.Seq, len(vd.Times), len(vd.Class))
					}
					lq.stamps.cls = []byte(vd.Class)
					lq.stamps.at = make([]int64, len(vd.Times))
					for j, t := range vd.Times {
						if lq.stamps.cls[j] != 'z' {
							lq.stamps.at[j] = t + base
						}
					}
				} else if prev != nil {
					lq.stamps = prev.stamps
				} else {
					return Frame{}, fmt.Errorf("tape: frame %d: %s on market %d has no times", fr.Seq, venue, md.ID)
				}
				q, err := withStamps(lq.body, lq.stamps)
				if err != nil {
					return Frame{}, err
				}
				quotes[venue] = q
				dm.bodies[venue] = lq
			}
		}
		dm.quotes = quotes
		h := dm.head
		v.Changed = append(v.Changed, domain.Market{ID: h.ID, Fixture: dm.fixture, Key: h.Key, Subject: h.Subject, Line: h.Line, Quotes: quotes})
	}
	for _, i := range fr.Hidden {
		id, err := d.name(i)
		if err != nil {
			return Frame{}, err
		}
		v.Hidden = append(v.Hidden, id)
	}
	for _, i := range fr.Pruned {
		id, err := d.name(i)
		if err != nil {
			return Frame{}, err
		}
		v.Pruned = append(v.Pruned, id)
	}
	out.View = v
	return out, nil
}
