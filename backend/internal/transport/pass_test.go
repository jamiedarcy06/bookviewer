package transport

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestBrowserPassCookieScope(t *testing.T) {
	now := time.Date(2026, 12, 8, 12, 0, 0, 0, time.UTC)
	var p BrowserPass
	gen := p.Set("UA", []PassCookie{
		{Name: "bm_sv", Value: "outer", Domain: ".tab.com.au"},
		{Name: "bm_sv", Value: "inner", Domain: ".beta.tab.com.au"}, // same name, other domain: both kept
		{Name: "bm_lso", Value: "www", Domain: ".www.tab.com.au"},   // not the API's
		{Name: "visitor", Value: "host", Domain: "www.tab.com.au"},  // host-only
		{Name: "old", Value: "x", Domain: ".tab.com.au", Expires: now.Add(-time.Minute)},
	}, now)
	ua, cookie, g := p.header("api.beta.tab.com.au", now)
	if ua != "UA" || g != gen {
		t.Fatalf("ua=%q gen=%d", ua, g)
	}
	if cookie != "bm_sv=inner; bm_sv=outer" {
		t.Fatalf("api cookies = %q", cookie)
	}
	if _, c, _ := p.header("www.tab.com.au", now); c != "bm_lso=www; visitor=host; bm_sv=outer" {
		t.Fatalf("www cookies = %q", c)
	}

	// The API refreshes a cookie; a reply to an older session is ignored.
	h := http.Header{}
	h.Add("Set-Cookie", "bm_sv=fresh; Domain=.tab.com.au; Path=/; Max-Age=7200")
	h.Add("Set-Cookie", "ak_bmsc=new; Path=/")
	p.update(gen, "api.beta.tab.com.au", h, now)
	p.update(gen-1, "api.beta.tab.com.au", http.Header{"Set-Cookie": {"bm_sv=stale; Domain=.tab.com.au"}}, now)
	if _, c, _ := p.header("api.beta.tab.com.au", now); c != "ak_bmsc=new; bm_sv=inner; bm_sv=fresh" {
		t.Fatalf("after update = %q", c)
	}
	// Max-Age expiry is honoured.
	if _, c, _ := p.header("api.beta.tab.com.au", now.Add(3*time.Hour)); c != "ak_bmsc=new; bm_sv=inner" {
		t.Fatalf("after expiry = %q", c)
	}
	// A deletion removes it.
	p.update(gen, "api.beta.tab.com.au", http.Header{"Set-Cookie": {"ak_bmsc=; Path=/; Max-Age=0"}}, now)
	if _, c, _ := p.header("api.beta.tab.com.au", now); c != "bm_sv=inner; bm_sv=fresh" {
		t.Fatalf("after delete = %q", c)
	}
}

func TestChromeTLSSendsPass(t *testing.T) {
	var got http.Header
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got = r.Header.Clone()
		http.SetCookie(w, &http.Cookie{Name: "bm_sv", Value: "rolled", Path: "/"})
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	var pass BrowserPass
	s := New(ctx, time.Millisecond, nil)
	if err := s.UseChromeTLS(&pass); err != nil {
		t.Fatal(err)
	}
	var out map[string]any
	// No session yet: refused before anything is sent.
	if _, err := s.JSON(ctx, server.URL, map[string]string{"User-Agent": "Firefox"}, "board", 0, &out); !errors.Is(err, ErrNoBrowserPass) || got != nil {
		t.Fatalf("without a pass: err=%v sent=%v", err, got != nil)
	}
	pass.Set("Chrome/158", []PassCookie{{Name: "_abck", Value: "a", Domain: "127.0.0.1"}, {Name: "bm_sv", Value: "b", Domain: "127.0.0.1"}}, time.Now())
	if _, err := s.JSON(ctx, server.URL, map[string]string{"User-Agent": "Firefox", "Te": "trailers"}, "board", 0, &out); err != nil {
		t.Fatal(err)
	}
	if got.Get("User-Agent") != "Chrome/158" || got.Get("Cookie") != "_abck=a; bm_sv=b" || got.Get("Te") != "" {
		t.Fatalf("sent UA=%q Cookie=%q Te=%q", got.Get("User-Agent"), got.Get("Cookie"), got.Get("Te"))
	}
	if _, err := s.JSON(ctx, server.URL, nil, "board", 0, &out); err != nil {
		t.Fatal(err)
	}
	if got.Get("Cookie") != "_abck=a; bm_sv=rolled" {
		t.Fatalf("Set-Cookie not folded back: %q", got.Get("Cookie"))
	}
}
