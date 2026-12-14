package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func unabatedFixture(t *testing.T) unabatedSnapshot {
	t.Helper()
	raw, err := os.ReadFile("testdata/unabated_nfl.json")
	if err != nil {
		t.Fatal(err)
	}
	s, err := decodeUnabated(raw)
	if err != nil {
		t.Fatal(err)
	}
	return s
}
func TestUnabatedCapturedPairs(t *testing.T) {
	s := unabatedFixture(t)
	at := stamp(s.Snapshot)
	b, p := parseUnabated("nfl", s, at, at, false)
	if len(b.Quotes) < 3 || len(p.Quotes) < 3 {
		t.Fatalf("screen=%d poly=%d", len(b.Quotes), len(p.Quotes))
	}
	for _, batch := range []domain.Batch{b, p} {
		for _, q := range batch.Quotes {
			if err := q.Validate(); err != nil {
				t.Fatal(q.Market, err)
			}
			if !q.Observed.Equal(at) {
				t.Fatal("snapshot timestamp lost")
			}
		}
	}
	found := false
	for _, q := range p.Quotes {
		if q.Market == "nfl_player_rush_attempts" && q.Subject == "chase brown" && q.Line != nil && *q.Line == 19.5 {
			found = true
			if q.Legs[0].Odds != american(334) || q.Legs[1].Odds != american(-10532) {
				t.Fatalf("over/under reversed: %+v", q)
			}
			if len(q.Legs[0].Levels) != 1 || q.Legs[0].Levels[0].Stake != 57.2 || q.Legs[1].Levels[0].Stake != .99 {
				t.Fatalf("USD liquidity changed: %+v", q.Legs)
			}
			if q.Legs[0].Ref != "astatc-nfl-cin-atl-2026-11-08-ratt-chabro-gte20|long" || q.Legs[1].DepthVia != "unabated" {
				t.Fatal(q.Legs)
			}
		}
		if q.Market == "match_winner" {
			// ATL sorts before CIN. Home si1 must be the first canonical leg.
			if q.Legs[0].Odds != american(148) || q.Legs[1].Odds != american(-170) {
				t.Fatal("home/away reversed", q)
			}
		}
	}
	if !found {
		t.Fatal("captured alternate prop missing")
	}
}
func TestUnabatedUnavailableAndRungs(t *testing.T) {
	s := unabatedFixture(t)
	at := stamp(s.Snapshot)
	// A disabled parent cannot leak its otherwise available alternate ladder.
	for group, rs := range s.Odds {
		for i := range rs {
			for side, books := range rs[i].Sides {
				for ms, l := range books {
					l.Disabled = true
					books[ms] = l
				}
				rs[i].Sides[side] = books
			}
		}
		s.Odds[group] = rs
	}
	b, p := parseUnabated("nfl", s, at, at, false)
	if len(b.Quotes) != 0 || len(p.Quotes) != 0 {
		t.Fatal("disabled prices escaped")
	}
	for _, l := range []unabatedLine{{Price: 110, Status: 2}, {Price: 99, Status: 1}, {Price: 110, Status: 1, Expires: at.Add(-time.Second).Format(time.RFC3339)}, {Price: 110, Status: 1, Blurred: true}} {
		if unabatedAvailable(l, at) {
			t.Fatal("invalid line available", l)
		}
	}
	if !unabatedAvailable(unabatedLine{Price: -100, Status: 1}, at) {
		t.Fatal("valid evens rejected")
	}
}
func TestUnabatedSharedFetchAndSnapshotAge(t *testing.T) {
	s := unabatedFixture(t)
	now := time.Now().UTC()
	s.Snapshot = now.Format(time.RFC3339Nano)
	for group, rs := range s.Odds {
		for i := range rs {
			rs[i].Start = now.Add(time.Hour).Format(time.RFC3339)
		}
		s.Odds[group] = rs
	}
	var calls atomic.Int32
	var stale atomic.Bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if !regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`).MatchString(r.URL.Query().Get("v")) {
			t.Error("missing UUID cache buster")
		}
		copy := s
		if stale.Load() {
			copy.Snapshot = now.Add(-10 * time.Minute).Format(time.RFC3339)
		}
		_ = json.NewEncoder(w).Encode(copy)
	}))
	defer srv.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	c := &Unabated{HTTP: HTTP{S: transport.New(ctx, time.Millisecond, nil)}, BaseURL: srv.URL}
	p := &UnabatedPolyUS{Source: c}
	var wg sync.WaitGroup
	for _, collector := range []Collector{c, p} {
		wg.Add(1)
		go func(cc Collector) {
			defer wg.Done()
			b, err := cc.Fetch(ctx, "nfl")
			if err != nil || len(b.Quotes) == 0 {
				t.Error(err, len(b.Quotes))
			}
		}(collector)
	}
	wg.Wait()
	if calls.Load() != 2 {
		t.Fatal("duplicated screen/Poly US downloads", calls.Load())
	}
	c.mu.Lock()
	c.cache = map[string]unabatedCache{}
	c.mu.Unlock()
	stale.Store(true)
	if b, err := p.Fetch(ctx, "nfl"); err != nil || len(b.Quotes) == 0 || !b.Quotes[0].Observed.Equal(now.Add(-10*time.Minute).Truncate(time.Second)) {
		t.Fatal("snapshot age lost", err, b)
	}
}

func TestLiveUnabated(t *testing.T) {
	if os.Getenv("BOOKVIEWER_LIVE_TEST") != "1" {
		t.Skip("opt-in network audit")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	sch := transport.New(ctx, 2*time.Second, nil)
	sch.MaxResponseBytes = 384 << 20
	c := &Unabated{HTTP: HTTP{S: sch}}
	for _, sport := range []string{"nba", "nfl", "ncaab", "ncaaf"} {
		b, err := c.Fetch(ctx, sport)
		if err != nil {
			t.Error(sport, err)
			continue
		}
		p, err := (&UnabatedPolyUS{Source: c}).Fetch(ctx, sport)
		if err != nil {
			t.Error(err)
		}
		depths := 0
		for _, q := range p.Quotes {
			if err := q.Validate(); err != nil {
				t.Fatal(err)
			}
			for _, l := range q.Legs[:2] {
				if len(l.Levels) > 0 {
					depths++
				}
			}
		}
		t.Logf("%s screen=%d polyus=%d sized legs=%d fixtures=%d", sport, len(b.Quotes), len(p.Quotes), depths, len(b.Fixtures))
		if (sport == "nba" || sport == "nfl") && (len(b.Quotes) == 0 || len(p.Quotes) == 0) {
			t.Error("missing live board", sport)
		}
	}
}

// A pooled connection that dies mid-request (CloudFront dropping it, seen
// live 2026-11-20) is retried once; an HTTP error answer is not.
func TestUnabatedRetriesDroppedConnectionNotHTTPError(t *testing.T) {
	s := unabatedFixture(t)
	now := time.Now().UTC()
	s.Snapshot = now.Format(time.RFC3339Nano)
	for group, rs := range s.Odds {
		for i := range rs {
			rs[i].Start = now.Add(time.Hour).Format(time.RFC3339)
		}
		s.Odds[group] = rs
	}
	var calls atomic.Int32
	var mode atomic.Int32 // 0 = drop every odd call, 1 = always HTTP 503
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		if mode.Load() == 1 {
			http.Error(w, "unavailable", http.StatusServiceUnavailable)
			return
		}
		if n%2 == 1 {
			conn, _, err := w.(http.Hijacker).Hijack()
			if err == nil {
				_ = conn.Close()
			}
			return
		}
		_ = json.NewEncoder(w).Encode(s)
	}))
	defer srv.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	c := &Unabated{HTTP: HTTP{S: transport.New(ctx, time.Millisecond, nil)}, BaseURL: srv.URL}
	if b, err := c.Fetch(ctx, "nfl"); err != nil || len(b.Quotes) == 0 {
		t.Fatal("dropped connection not retried", err)
	}
	if calls.Load() != 4 { // odds + propodds, each dropped once then served
		t.Fatal("calls", calls.Load())
	}
	c.mu.Lock()
	c.cache = map[string]unabatedCache{}
	c.mu.Unlock()
	mode.Store(1)
	calls.Store(0)
	if _, err := c.Fetch(ctx, "nfl"); err == nil || calls.Load() != 1 {
		t.Fatal("HTTP error retried or swallowed", err, calls.Load())
	}
}
