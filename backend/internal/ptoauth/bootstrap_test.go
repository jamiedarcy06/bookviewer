package ptoauth

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestBootstrapThenIssueUsesFreshSSRAndOwnSignedRequests(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	calls := 0
	ssr := mockTicket(s, time.Now(), func(c map[string]any) { c["scope"] = "ssr"; delete(c, "jkt") })
	result, gotSSR, client, err := s.probe(context.Background(), &state, func(req *http.Request) (*http.Response, error) {
		calls++
		if req.Header.Get("X-PTO-Auth") == "" || req.Header.Get("User-Agent") != NativeUserAgent() {
			t.Fatal("unsigned or impersonated request")
		}
		if calls == 1 {
			if req.Method != "GET" || req.URL.String() != bootstrapURL {
				t.Fatal("wrong bootstrap")
			}
			_, claims, _, _ := decodeNativeProof(t, req.Header.Get("X-PTO-Auth"))
			if claims.Method != "GET" || claims.Target != bootstrapURL {
				t.Fatal("wrong bootstrap proof binding")
			}
			return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": []string{"text/html"}}, Body: io.NopCloser(strings.NewReader(`<html><script>(function(){var s="` + ssr + `";window.__SESSION_TICKET=s})();</script></html>`))}, nil
		}
		if calls != 2 || req.Header.Get("X-Session-Ticket") != ssr {
			t.Fatal("did not exchange the obtained SSR")
		}
		body, _ := json.Marshal(map[string]string{"ticket": mockTicket(s, time.Now(), nil)})
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": []string{"application/json"}}, Body: io.NopCloser(strings.NewReader(string(body)))}, nil
	})
	if err != nil || calls != 2 || gotSSR != ssr || client == "" || !result.Bootstrap.TicketFound || !result.Issuance.Accepted {
		t.Fatal(result, err, calls)
	}
}

func TestBootstrapStopsAtChallengeOrMissingSSR(t *testing.T) {
	for _, tc := range []struct {
		body   string
		status int
		want   string
	}{
		{`<title>Just a moment...</title>`, 403, "edge_challenge"},
		{`<html>No ticket</html>`, 200, "no_valid_ssr_ticket"},
		{`redirect`, 302, "http_error_or_redirect"},
	} {
		s := signer(t)
		state, _ := NewNativeState(s)
		calls := 0
		result, ssr, client, err := s.probe(context.Background(), &state, func(*http.Request) (*http.Response, error) {
			calls++
			return &http.Response{StatusCode: tc.status, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(tc.body))}, nil
		})
		if err == nil || calls != 1 || ssr != "" || client != "" || result.Issuance != nil || result.Bootstrap.Classification != tc.want {
			t.Fatal(result, err, calls)
		}
	}
}
