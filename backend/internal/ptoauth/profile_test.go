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

func TestExplicitCapturedProfileKeepsFreshRequestAndActualSessionState(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	state.Profile = &RuntimeProfile{Name: "firefox-captured", UserAgent: "Mozilla/5.0 (test fixture) Firefox/100.0", Score: 2, Flags: "TEST_FIXTURE", Fingerprint: nativeFingerprint{Hardware: "fixture-hardware", Audio: "fixture-audio", Renderer: "fixture-renderer", Vendor: "fixture-vendor", Extensions: 12, MaxTexture: 4096}, CapturedAt: time.Now().Add(-time.Hour), SourceSHA256: strings.Repeat("a", 64)}
	state.SocketOpens = []int64{time.Now().UnixMilli()}
	p, err := s.NativeProof(context.Background(), "POST", "/api/session-ticket/refresh", "127.0.0.1", &state)
	if err != nil {
		t.Fatal(err)
	}
	parts := strings.Split(p, ".")
	b, _ := enc.DecodeString(parts[1])
	var claims nativeClaims
	if err = json.Unmarshal(b, &claims); err != nil {
		t.Fatal(err)
	}
	if claims.UserAgent != state.Profile.UserAgent || claims.Fingerprint != state.Profile.Fingerprint || claims.Flags != "TEST_FIXTURE" || claims.Score != 2 {
		t.Fatal("profile not applied")
	}
	if claims.WorkerID != state.WorkerID || claims.LoggedIn != 0 || claims.IP != "127.0.0.1" || claims.Velocity.Sockets != 1 || claims.Velocity.Tickets != 0 || claims.ID == "" {
		t.Fatal("profile replaced genuine session/request fields")
	}
	result, _, err := s.issue(context.Background(), &state, "", func(req *http.Request) (*http.Response, error) {
		if req.Header.Get("User-Agent") != state.Profile.UserAgent {
			t.Fatal("HTTP/proof profile mismatch")
		}
		return &http.Response{StatusCode: 401, Header: http.Header{"Content-Type": []string{"application/json"}}, Body: io.NopCloser(strings.NewReader(`{"error":"fixture"}`))}, nil
	})
	if err == nil || !strings.Contains(result.Runtime, "imported measurements") {
		t.Fatal("profile provenance omitted")
	}
	state.Profile.UserAgent = "Firefox/100\r\nInjected: yes"
	if _, err = s.NativeProof(context.Background(), "POST", "/api/session-ticket/refresh", "", &state); err == nil {
		t.Fatal("accepted invalid profile header")
	}
}
