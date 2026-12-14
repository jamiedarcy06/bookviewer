package feeds

import (
	"bookviewer/internal/transport"
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"
	"time"
)

func TestTABBrowserDefaultsSurviveCookieHandshake(t *testing.T) {
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		// The previous Go port retained the cookie but dropped the browser
		// defaults; a cookie-only handshake test did not catch that outage.
		if r.Header.Get("Sec-Fetch-Mode") != "navigate" || r.Header.Get("Upgrade-Insecure-Requests") != "1" || r.Header.Get("Te") != "trailers" {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		if cookie, err := r.Cookie("handshake"); err != nil || cookie.Value != "ready" {
			http.SetCookie(w, &http.Cookie{Name: "handshake", Value: "ready", Path: "/"})
			w.WriteHeader(http.StatusForbidden)
			return
		}
		_, _ = w.Write([]byte(`{"matches":[]}`))
	}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	s := transport.New(ctx, time.Millisecond, nil)
	if err := s.UseBrowserTLS(); err != nil {
		t.Fatal(err)
	}
	c := &TAB{HTTP: HTTP{S: s, Headers: tabFirefoxHeaders()}}
	var body Object
	if _, err := c.get(ctx, server.URL, &body); err != nil {
		t.Fatal(err)
	}
	if calls != 2 || body["matches"] == nil {
		t.Fatalf("handshake did not complete on retry: calls=%d body=%v", calls, body)
	}
}

func TestTABBlockParksFeed(t *testing.T) {
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		w.WriteHeader(http.StatusForbidden)
	}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	s := transport.New(ctx, time.Millisecond, nil)
	if err := s.UseBrowserTLS(); err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 12, 8, 2, 0, 0, 0, time.UTC)
	c := &TAB{HTTP: HTTP{S: s, Headers: TABHeaders()}, now: func() time.Time { return now }, PauseFile: filepath.Join(t.TempDir(), "tab-block.json")}
	var body Object
	if _, err := c.get(ctx, server.URL, &body); err == nil {
		t.Fatal("want 403")
	}
	if calls != 3 {
		t.Fatalf("handshake tries = %d, want 3", calls)
	}
	if _, err := c.get(ctx, server.URL, &body); err == nil || calls != 3 {
		t.Fatalf("parked feed made a request: calls=%d err=%v", calls, err)
	}
	// Still parked just short of the pause; one probe after it, re-parked.
	now = now.Add(tabBlockPause - time.Minute)
	_, _ = c.get(ctx, server.URL, &body)
	if calls != 3 {
		t.Fatalf("probed before the pause ended: calls=%d", calls)
	}
	now = now.Add(2 * time.Minute)
	_, _ = c.get(ctx, server.URL, &body)
	if calls != 6 {
		t.Fatalf("probe after the pause: calls=%d, want 6", calls)
	}
	// A restart reads the pause back from disk.
	c2 := &TAB{HTTP: HTTP{S: s, Headers: TABHeaders()}, now: func() time.Time { return now }, PauseFile: c.PauseFile}
	if until, ok := c2.Blocked(); !ok || !until.Equal(now.Add(tabBlockPause)) {
		t.Fatalf("restart lost the pause: until=%v ok=%v", until, ok)
	}
	_, _ = c2.get(ctx, server.URL, &body)
	if calls != 6 {
		t.Fatalf("restarted feed made a request: calls=%d", calls)
	}
}

// The Chrome-session path (tab_gate.go): earn on first use, renew on a 403
// (Chrome at most every tabRegateGap), and park only when Chrome itself is
// refused.
func TestTABChromeSession(t *testing.T) {
	calls, good := 0, "v2"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if c, err := r.Cookie("_abck"); err != nil || c.Value != good || r.Header.Get("User-Agent") != "Chrome" {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		_, _ = w.Write([]byte(`{"matches":[]}`))
	}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	now := time.Date(2026, 12, 8, 12, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }
	gates, values := 0, []string{"v1", "v2", "v3"}
	var gateErr error
	sess := &TABSession{now: clock, Gate: func(context.Context) (string, []transport.PassCookie, error) {
		gates++
		if gateErr != nil {
			return "", nil, gateErr
		}
		return "Chrome", []transport.PassCookie{{Name: "_abck", Value: values[gates-1], Domain: "127.0.0.1"}}, nil
	}}
	s := transport.New(ctx, time.Millisecond, nil)
	if err := sess.Configure(s); err != nil {
		t.Fatal(err)
	}
	c := &TAB{HTTP: HTTP{S: s, Headers: TABHeaders()}, Session: sess, now: clock, PauseFile: filepath.Join(t.TempDir(), "tab-block.json")}
	var body Object
	// v1 is refused; Chrome was opened just now, so no second pass yet.
	if _, err := c.get(ctx, server.URL, &body); err == nil || gates != 1 || calls != 1 {
		t.Fatalf("first: err=%v gates=%d calls=%d", err, gates, calls)
	}
	if _, ok := c.Blocked(); ok {
		t.Fatal("a 403 on a Chrome session parked the feed")
	}
	// Past the gap: the 403 renews (v2) and the retry passes.
	now = now.Add(tabRegateGap + time.Second)
	if _, err := c.get(ctx, server.URL, &body); err != nil || gates != 2 || calls != 3 {
		t.Fatalf("renew: err=%v gates=%d calls=%d", err, gates, calls)
	}
	// Held and young: no Chrome.
	if _, err := c.get(ctx, server.URL, &body); err != nil || gates != 2 {
		t.Fatalf("reuse: err=%v gates=%d", err, gates)
	}
	// A stale generation's 403 does not reopen Chrome.
	if err := sess.Rejected(ctx, sess.Gen()-1); err != nil || gates != 2 {
		t.Fatalf("stale reject: err=%v gates=%d", err, gates)
	}
	// Aged out: renewed before use (v3 is refused, and that is reported,
	// not parked).
	now = now.Add(tabPassMaxAge)
	if _, err := c.get(ctx, server.URL, &body); err == nil || gates != 3 {
		t.Fatalf("age: err=%v gates=%d", err, gates)
	}
	// Chrome itself refused: park the feed.
	now = now.Add(tabRegateGap + time.Second)
	good, gateErr = "never", fmt.Errorf("probe 403: %w", ErrTABBlocked)
	if _, err := c.get(ctx, server.URL, &body); err == nil || gates != 4 {
		t.Fatalf("blocked: err=%v gates=%d", err, gates)
	}
	if _, ok := c.Blocked(); !ok {
		t.Fatal("Chrome refused but the feed is not parked")
	}
}

// After tabSessionBudget answers the feed rests on its own (Akamai blocks
// ~1000), then resumes with a fresh count.
func TestTABRestsAfterBudget(t *testing.T) {
	calls := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		_, _ = w.Write([]byte(`{"matches":[]}`))
	}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	s := transport.New(ctx, time.Millisecond, nil)
	defer func(b int) { tabSessionBudget = b }(tabSessionBudget)
	tabSessionBudget = 3
	now := time.Date(2026, 12, 9, 0, 0, 0, 0, time.UTC)
	c := &TAB{HTTP: HTTP{S: s}, now: func() time.Time { return now }, PauseFile: filepath.Join(t.TempDir(), "tab-block.json")}
	var body Object
	for i := 0; i < 3; i++ {
		if _, err := c.get(ctx, server.URL, &body); err != nil {
			t.Fatalf("request %d: %v", i, err)
		}
	}
	if _, err := c.get(ctx, server.URL, &body); err == nil || calls != 3 {
		t.Fatalf("not resting after the budget: calls=%d err=%v", calls, err)
	}
	if until, ok := c.Blocked(); !ok || !until.Equal(now.Add(tabRestPause)) {
		t.Fatalf("rest = %v %v", until, ok)
	}
	now = now.Add(tabRestPause + time.Second)
	for i := 0; i < 2; i++ {
		if _, err := c.get(ctx, server.URL, &body); err != nil {
			t.Fatalf("after rest %d: %v", i, err)
		}
	}
	if _, ok := c.Blocked(); ok || calls != 5 {
		t.Fatalf("count not reset after rest: calls=%d", calls)
	}
}
