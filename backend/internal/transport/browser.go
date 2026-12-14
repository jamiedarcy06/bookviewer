package transport

import (
	"errors"
	"fmt"
	fhttp "github.com/bogdanfinn/fhttp"
	tlsclient "github.com/bogdanfinn/tls-client"
	"github.com/bogdanfinn/tls-client/profiles"
	"io"
	"net/url"
	"net/http"
	"strings"
	"time"
)

// ErrNoBrowserPass: a UseChromeTLS request was made with no session earned.
var ErrNoBrowserPass = errors.New("no browser session")

// UseBrowserTLS keeps TAB's existing Firefox-compatible HTTP/TLS acquisition
// native to Go. Pacing, cancellation, cookies and 429s still use this scheduler.
// There is no Python process, proxy, session relay or certificate bypass.
// Configure before starting collectors.
func (s *Scheduler) UseBrowserTLS() error { return s.useBrowserTLS() }

// UseBrowserTLSHTTP1 is UseBrowserTLS over HTTP/1.1: TAB's API. Since
// 2026-12-08 its Akamai refuses this Firefox profile's HTTP/2 fingerprint for
// good (403 on every request, even after the bm_s/bm_so handshake cookies),
// while the same TLS profile over HTTP/1.1 passes the handshake (403, then
// 200) -- every tls-client Firefox/Chrome profile failed over h2.
func (s *Scheduler) UseBrowserTLSHTTP1() error { return s.useBrowserTLS(tlsclient.WithForceHttp1()) }

func (s *Scheduler) useBrowserTLS(extra ...tlsclient.HttpClientOption) error {
	opts := append([]tlsclient.HttpClientOption{tlsclient.WithClientProfile(profiles.Firefox_148), tlsclient.WithTimeoutSeconds(20), tlsclient.WithNotFollowRedirects(), tlsclient.WithCookieJar(tlsclient.NewCookieJar())}, extra...)
	c, err := tlsclient.NewHttpClient(tlsclient.NewNoopLogger(), opts...)
	if err != nil {
		return err
	}
	s.client = browserHTTP{c: c}
	return nil
}

// UseChromeTLS speaks as Chrome (TLS + HTTP/2) with a session a real Chrome
// earned: TAB's API since 2026-12-08 evening. Akamai had flagged this IP for
// scripts -- every request 403'd, plain curl and the Firefox profile over
// either protocol alike -- while a real Chrome on the same IP loaded TAB
// normally. Its Akamai cookies (_abck, bm_sz, ak_bmsc, bm_s, bm_sv...) and UA,
// sent over the Chrome_146 profile, got 200; over HTTP/1.1 the same cookies
// 403'd (Chrome speaks h2). The pass supplies the UA and cookies; the jar is
// not used.
func (s *Scheduler) UseChromeTLS(pass *BrowserPass) error {
	c, err := tlsclient.NewHttpClient(tlsclient.NewNoopLogger(), tlsclient.WithClientProfile(profiles.Chrome_146), tlsclient.WithTimeoutSeconds(20), tlsclient.WithNotFollowRedirects())
	if err != nil {
		return err
	}
	s.client = browserHTTP{c: c, pass: pass}
	return nil
}

type browserHTTP struct {
	c    tlsclient.HttpClient
	pass *BrowserPass // UseChromeTLS: the UA + cookies to send
}

// chromeOrder is the order Chrome sends a cross-site fetch's headers in.
var chromeOrder = []string{"content-length", "sec-ch-ua-platform", "user-agent", "accept", "sec-ch-ua", "content-type", "sec-ch-ua-mobile", "origin", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "referer", "accept-encoding", "accept-language", "cookie", "priority"}

// QuoteEndpoints are the only POST targets the browser transport accepts:
// price ENQUIRIES (a same-game multi's combined price), which place nothing.
// TAB's pricer takes its legs as a JSON body (internal/sgm, 2026-11-12).
var QuoteEndpoints = map[string]bool{
	"https://api.beta.tab.com.au/v1/pricing-service/enquiry": true,
}

func (b browserHTTP) Do(r *http.Request) (*http.Response, error) {
	var body io.Reader
	if r.Method != http.MethodGet {
		if r.Method != http.MethodPost || !QuoteEndpoints[r.URL.String()] {
			return nil, fmt.Errorf("browser transport accepts read-only GET requests and quote enquiries")
		}
		body = r.Body
	}
	req, err := fhttp.NewRequestWithContext(r.Context(), r.Method, r.URL.String(), body)
	if err != nil {
		return nil, err
	}
	for k, vs := range r.Header {
		for _, v := range vs {
			req.Header[strings.ToLower(k)] = append(req.Header[strings.ToLower(k)], v)
		}
	}
	req.Header[fhttp.HeaderOrderKey] = []string{"user-agent", "accept", "accept-language", "accept-encoding", "referer", "origin", "content-type", "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "priority", "te"}
	var gen uint64
	if b.pass != nil {
		ua, cookie, g := b.pass.header(r.URL.Hostname(), time.Now())
		if ua == "" {
			return nil, fmt.Errorf("%w: %s", ErrNoBrowserPass, r.URL.Host)
		}
		gen = g
		req.Header["user-agent"] = []string{ua}
		delete(req.Header, "te") // Firefox's; Chrome never sends it
		if cookie != "" {
			req.Header["cookie"] = []string{cookie}
		}
		req.Header[fhttp.HeaderOrderKey] = chromeOrder
	}
	resp, err := b.c.Do(req)
	if err != nil {
		return nil, err
	}
	if b.pass != nil {
		b.pass.update(gen, r.URL.Hostname(), http.Header(resp.Header), time.Now())
	}
	return &http.Response{StatusCode: resp.StatusCode, Status: resp.Status, Header: http.Header(resp.Header), Body: resp.Body, ContentLength: resp.ContentLength, Request: r}, nil
}

// ResetCookies drops every cookie the browser-TLS client holds for rawURL, so the next
// request starts a fresh session. tls-client's jar never expires a cookie by
// its Expires (only MaxAge < 0 is filtered), so a site's hour-long session
// cookies are resent forever once stale; deleting them by MaxAge -1 is safe
// while requests are in flight (the jar locks).
func (s *Scheduler) ResetCookies(rawURL string) int {
	u, err := url.Parse(rawURL)
	if err != nil {
		return 0
	}
	switch c := s.client.(type) {
	case browserHTTP:
		jar := c.c.GetCookieJar()
		if jar == nil {
			return 0
		}
		old := jar.Cookies(u)
		gone := make([]*fhttp.Cookie, 0, len(old))
		for _, k := range old {
			d := *k
			d.MaxAge = -1
			gone = append(gone, &d)
		}
		jar.SetCookies(u, gone)
		return len(gone)
	}
	return 0
}
