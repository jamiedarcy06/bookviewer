package ptoauth

import (
	"context"
	"errors"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// A request that never got an answer is retryable; anything the server
// answered stays a terminal rejection. Caught live 2026-11-09: one unanswered
// player lookup was reported as a rejection and stopped the whole feed.
func TestUnansweredRequestsAreTransientAnsweredOnesAreNot(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	cause := errors.New("dial tcp: i/o timeout")
	_, _, err := s.issue(context.Background(), &state, "", func(*http.Request) (*http.Response, error) { return nil, cause })
	var transient *Transient
	if !errors.As(err, &transient) || !errors.Is(err, cause) || !strings.Contains(err.Error(), "i/o timeout") {
		t.Fatalf("transport failure not transient or cause lost: %v", err)
	}
	_, _, err = s.issue(context.Background(), &state, "", func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 429, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader("{}"))}, nil
	})
	if err == nil || errors.As(err, &transient) {
		t.Fatalf("answered rejection treated as transient: %v", err)
	}
}

func TestSessionQueryPassesTransientThroughNotRejected(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	session := &Session{signer: s, state: state, path: filepath.Join(t.TempDir(), "runtime.json"), ticket: mockTicket(s, time.Now(), nil)}
	original := graphQLSend
	defer func() { graphQLSend = original }()
	graphQLSend = func(*http.Request) (*http.Response, error) { return nil, context.DeadlineExceeded }
	_, err := session.Query(context.Background(), "PTOPlayers", "query PTOPlayers {x}", map[string]any{})
	var transient *Transient
	var rejected *Rejected
	if !errors.As(err, &transient) || errors.As(err, &rejected) || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("unanswered query should be Transient, got %T %v", err, err)
	}
	graphQLSend = func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 429, Body: io.NopCloser(strings.NewReader(`{"code":"RATE_LIMITED"}`))}, nil
	}
	_, err = session.Query(context.Background(), "PTOPlayers", "query PTOPlayers {x}", map[string]any{})
	if !errors.As(err, &rejected) || errors.As(err, &transient) {
		t.Fatalf("answered 429 must stay a terminal rejection, got %T %v", err, err)
	}
}

// A Cloudflare 52x means PTO's origin never answered: retry later, don't stop.
// Caught live 2026-11-12: a catalogue 522 stopped the feed for the night.
func TestCloudflareOriginErrorsAreTransient(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	session := &Session{signer: s, state: state, path: filepath.Join(t.TempDir(), "runtime.json"), ticket: mockTicket(s, time.Now(), nil)}
	original := graphQLSend
	defer func() { graphQLSend = original }()
	for _, code := range []int{502, 503, 504, 520, 521, 522, 523, 524, 530} {
		graphQLSend = func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: code, Header: http.Header{"Content-Type": {"text/html"}}, Body: io.NopCloser(strings.NewReader("<html>error code: 522</html>"))}, nil
		}
		_, err := session.Query(context.Background(), "PTOCatalogue", "query PTOCatalogue {x}", map[string]any{})
		var transient *Transient
		if !errors.As(err, &transient) {
			t.Fatalf("catalogue HTTP %d should be Transient, got %T %v", code, err, err)
		}
		_, _, err = s.issue(context.Background(), &state, "", func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: code, Header: http.Header{"Content-Type": {"text/html"}}, Body: io.NopCloser(strings.NewReader("error code: 522"))}, nil
		})
		if !errors.As(err, &transient) {
			t.Fatalf("issuance HTTP %d should be Transient, got %T %v", code, err, err)
		}
	}
	// 502-504 joined the retried set after a WebSocket 503 stopped the feed
	// for 6h (2026-11-13); an app-level 500 and any 4xx stay terminal.
	for _, code := range []int{500, 400, 401, 403, 429} {
		graphQLSend = func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: code, Body: io.NopCloser(strings.NewReader(`{"code":"X"}`))}, nil
		}
		_, err := session.Query(context.Background(), "PTOCatalogue", "query PTOCatalogue {x}", map[string]any{})
		var transient *Transient
		if errors.As(err, &transient) {
			t.Fatalf("origin-answered HTTP %d must stay terminal, got %v", code, err)
		}
	}
}
