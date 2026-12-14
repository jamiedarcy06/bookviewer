package pointinspect

import (
	"os"
	"strconv"
	"strings"
	"testing"
	"time"
)

// POINTINSPECT_LIVE=<recordings dir> POINTINSPECT_MARKET=<recorded id>
// POINTINSPECT_AT=<epoch seconds> POINTINSPECT_VENUE=<venue> go test -run Live -v
func TestLiveProbe(t *testing.T) {
	dir := os.Getenv("POINTINSPECT_LIVE")
	if dir == "" {
		t.Skip("live probe")
	}
	at, _ := strconv.ParseFloat(os.Getenv("POINTINSPECT_AT"), 64)
	when := time.Unix(0, int64(at*1e9)).UTC()
	j := New(dir)
	began := time.Now()
	segs, err := j.segments(when)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("locate: %s (%d segments; index %s)", time.Since(began), len(segs), j.indexDir)
	began = time.Now()
	_ = j.config(segs)
	t.Logf("config: %s", time.Since(began))
	r, err := j.Inspect(Request{Market: os.Getenv("POINTINSPECT_MARKET"), At: when}, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("found=%v segments=%d back_to=%s boundary=%v fixture=%v elapsed=%s", r.Found, r.Segments, r.BackTo, r.Boundary, r.Fixture, r.Elapsed)
	m := r.Detail.Market
	t.Logf("fixture %+v key=%s subject=%s", m.Fixture, m.Key, m.Subject)
	for v, q := range m.Quotes {
		t.Logf("  %-14s %.3f / %.3f observed %s stale=%v", v, q.Legs[0].Odds, q.Legs[1].Odds, when.Sub(q.Observed).Round(time.Second), q.Stale)
	}
	for _, d := range r.Departed {
		t.Logf("  departed %-14s odds %v observed %v gone %v how %s", d.Venue, d.Odds, d.Observed, d.GoneAt, d.How)
	}
	venue := os.Getenv("POINTINSPECT_VENUE")
	f := r.Detail.ByVenue[venue]
	t.Logf("fair excl %s: %v confident=%v reason=%q sources=%+v", venue, f.Prob, f.Confident, f.Reason, f.Sources)
	for _, o := range r.Detail.Rows {
		if o.Venue == venue {
			t.Logf("  row %s side %d odds %.3f fair %.4f ev %.4f", o.Outcome, o.Side, o.Odds, o.Fair, o.EV)
		}
	}
}

// The same recorded instants with/without shared decoding: an interactive
// manual session often offers several markets from the same kickoff window.
func TestLiveSequence(t *testing.T) {
	dir := os.Getenv("POINTINSPECT_LIVE")
	markets := strings.Split(os.Getenv("POINTINSPECT_MARKETS"), ",")
	if dir == "" || markets[0] == "" {
		t.Skip("live sequence")
	}
	at, _ := strconv.ParseFloat(os.Getenv("POINTINSPECT_AT"), 64)
	when := time.Unix(0, int64(at*1e9)).UTC()
	j := New(dir)
	if os.Getenv("POINTINSPECT_DISABLE_BUFFERS") != "" {
		j.buffers = nil
	}
	total := time.Now()
	for _, market := range markets {
		began := time.Now()
		r, err := j.Inspect(Request{Market: market, At: when}, nil)
		if err != nil || !r.Found {
			t.Fatal(market, err)
		}
		t.Logf("market=%s elapsed=%s quotes=%d fair=%v", market, time.Since(began), len(r.Detail.Market.Quotes), r.Detail.Fair.Prob)
	}
	t.Logf("sequence total=%s", time.Since(total))
}
