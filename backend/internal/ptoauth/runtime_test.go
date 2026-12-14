package ptoauth

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/sha256"
	"encoding/json"
	"io"
	"math/big"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func decodeNativeProof(t *testing.T, proof string) (PublicKey, Claims, []byte, string) {
	t.Helper()
	parts := strings.Split(proof, ".")
	if len(parts) != 3 {
		t.Fatal("not JWT")
	}
	var header struct {
		Type      string    `json:"typ"`
		Algorithm string    `json:"alg"`
		JWK       PublicKey `json:"jwk"`
	}
	hb, err := enc.DecodeString(parts[0])
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(hb, &header); err != nil {
		t.Fatal(err)
	}
	if header.Type != "dpop+jwt" || header.Algorithm != "ES256" {
		t.Fatal("wrong header")
	}
	cb, err := enc.DecodeString(parts[1])
	if err != nil {
		t.Fatal(err)
	}
	var claims Claims
	if err = json.Unmarshal(cb, &claims); err != nil {
		t.Fatal(err)
	}
	sig, err := enc.DecodeString(parts[2])
	if err != nil || len(sig) != 64 {
		t.Fatal("wrong signature encoding")
	}
	return header.JWK, claims, sig, parts[0] + "." + parts[1]
}

func TestNativePoWMatchesIndependentWASMFixtures(t *testing.T) {
	for _, tc := range []struct {
		challenge  string
		difficulty int
		nonce      uint64
	}{
		{"bookviewer-offline-test", 4, 4920},
		{"bookviewer-offline-test-2", 4, 143097},
		{"bookviewer-offline-unicode-π", 2, 226},
		{"bookviewer-offline-zero", 0, 0},
	} {
		n, err := SolvePoW(context.Background(), tc.challenge, tc.difficulty)
		if err != nil || n != tc.nonce {
			t.Fatalf("%s: nonce=%d err=%v", tc.challenge, n, err)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := SolvePoW(ctx, "cancel", 4); err == nil {
		t.Fatal("ignored cancellation")
	}
}

func TestNativeProofBindsRuntimeKeyTargetAndPoW(t *testing.T) {
	s := signer(t)
	state, err := NewNativeState(s)
	if err != nil {
		t.Fatal(err)
	}
	state.TicketGenerations = []int64{time.Now().Add(-time.Hour).UnixMilli(), time.Now().UnixMilli()}
	p, err := s.NativeProof(context.Background(), "POST", "/api/session-ticket/refresh", "127.0.0.1", &state)
	if err != nil {
		t.Fatal(err)
	}
	jwk, claims, sig, input := decodeNativeProof(t, p)
	xb, _ := enc.DecodeString(jwk.X)
	yb, _ := enc.DecodeString(jwk.Y)
	pub := ecdsa.PublicKey{Curve: elliptic.P256(), X: new(big.Int).SetBytes(xb), Y: new(big.Int).SetBytes(yb)}
	digest := sha256.Sum256([]byte(input))
	if !ecdsa.Verify(&pub, digest[:], new(big.Int).SetBytes(sig[:32]), new(big.Int).SetBytes(sig[32:])) {
		t.Fatal("invalid signature")
	}
	if claims.IssuedMS > time.Now().UnixMilli() || claims.IssuedMS%64 != state.Slot || claims.Target != "/api/session-ticket/refresh" {
		t.Fatal("invalid time/target")
	}
	parts := strings.Split(p, ".")
	b, _ := enc.DecodeString(parts[1])
	var c nativeClaims
	if err = json.Unmarshal(b, &c); err != nil {
		t.Fatal(err)
	}
	if c.Flags != "WORKER_ENV,GPU_UNMEASURED" || c.Score != 0 || c.Fingerprint.Hardware != "" || c.Fingerprint.Audio != "" || c.LoggedIn != 0 || c.UserAgent != NativeUserAgent() || c.IP != "127.0.0.1" || c.Velocity.Tickets != 1 {
		t.Fatal("invented or missing native fields")
	}
	var wire map[string]json.RawMessage
	json.Unmarshal(b, &wire)
	for _, key := range []string{"_v", "_c", "_pow", "_vel", "df", "tb", "li", "ua", "ip", "_fp"} {
		if _, ok := wire[key]; !ok {
			t.Fatal("missing", key)
		}
	}
	var fp map[string]any
	json.Unmarshal(wire["_fp"], &fp)
	if len(fp) != 2 {
		t.Fatal("invented GPU fields")
	}
	if _, err = s.NativeProof(context.Background(), "POST", "https://evil.example", "", &state); err == nil {
		t.Fatal("signed unsupported host")
	}
	p2, err := s.NativeProof(context.Background(), "POST", "/api/session-ticket/refresh", "", &state)
	if err != nil {
		t.Fatal(err)
	}
	_, next, _, _ := decodeNativeProof(t, p2)
	if next.IssuedMS <= claims.IssuedMS || next.ID == claims.ID {
		t.Fatal("reused request identity/time")
	}
	file := filepath.Join(t.TempDir(), "runtime.json")
	if err = state.Save(file); err != nil {
		t.Fatal(err)
	}
	if err = state.Save(file); err != nil {
		t.Fatal("replace state", err)
	}
	loaded, err := LoadNativeState(file, s)
	if err != nil || loaded.WorkerID != state.WorkerID || loaded.LastIssuedMS != state.LastIssuedMS {
		t.Fatal("state did not persist", err)
	}
	if _, err = LoadNativeState(file, signer(t)); err == nil {
		t.Fatal("accepted state from another key")
	}
}

func TestIssueOneSignedRequestAndChecksReturnedTicket(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	calls := 0
	result, raw, err := s.issue(context.Background(), &state, "", func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.String() != issuanceURL || r.Method != "POST" || r.Body != nil || r.Header.Get("User-Agent") != NativeUserAgent() {
			t.Fatal("wrong request")
		}
		if r.Header.Get("X-PTO-Auth") == "" || r.Header.Get("X-Session-Ticket") != "" {
			t.Fatal("incorrect auth headers")
		}
		cookie, e := r.Cookie("pto_dk")
		if e != nil || cookie.Value != s.Thumbprint() {
			t.Fatal("missing own-key cookie")
		}
		body, _ := json.Marshal(map[string]string{"ticket": mockTicket(s, time.Now(), nil)})
		return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": []string{"application/json"}}, Body: io.NopCloser(strings.NewReader(string(body)))}, nil
	})
	if err != nil || !result.Accepted || raw == "" || calls != 1 || result.NetworkRequests != 1 || len(state.TicketGenerations) != 1 || result.Ticket.SignatureVerified {
		t.Fatal(result, err, calls)
	}
	serialized, _ := json.Marshal(result)
	if strings.Contains(string(serialized), raw) {
		t.Fatal("leaked returned ticket")
	}
	for _, tc := range []struct {
		status              int
		content, body, want string
	}{
		{403, "text/html", "<html>challenge</html>", "edge_challenge_or_html"},
		{403, "application/json", `{"code":"TICKET_DENIED"}`, "ticket_denied"},
		{429, "application/json", "{}", "rate_limited"},
		{302, "text/html", "", "redirect_not_followed"},
		{200, "application/json", `{"ticket":"bad"}`, "invalid_or_mismatched_ticket"},
	} {
		calls = 0
		result, raw, err = s.issue(context.Background(), &state, "", func(*http.Request) (*http.Response, error) {
			calls++
			return &http.Response{StatusCode: tc.status, Header: http.Header{"Content-Type": []string{tc.content}}, Body: io.NopCloser(strings.NewReader(tc.body))}, nil
		})
		if err == nil || result.Accepted || raw != "" || calls != 1 || result.Classification != tc.want {
			t.Fatal(tc, result, err, calls)
		}
	}
}

func TestPriorTicketScopeExpiryAndKeyBinding(t *testing.T) {
	s := signer(t)
	now := time.Now()
	ssr := mockTicket(s, now, func(c map[string]any) { c["scope"] = "ssr"; delete(c, "jkt"); c["ip"] = "127.0.0.1" })
	if scope, ip, err := priorTicket(ssr, s, now); err != nil || scope != "ssr" || ip != "127.0.0.1" {
		t.Fatal(scope, ip, err)
	}
	for _, bad := range []string{
		mockTicket(signer(t), now, nil),
		mockTicket(s, now, func(c map[string]any) { c["exp"] = now.Add(-time.Second).Unix() }),
		mockTicket(s, now, func(c map[string]any) { c["scope"] = "ssr" }),
	} {
		if _, _, err := priorTicket(bad, s, now); err == nil {
			t.Fatal("accepted invalid prior")
		}
	}
}

func TestIssuanceDiagnosticRedactsCredentialLikeValues(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	secret := mockTicket(s, time.Now(), nil)
	body, _ := json.Marshal(map[string]string{"error": "Rejected proof " + secret, "code": "INVALID_PROOF"})
	result, _, err := s.issue(context.Background(), &state, "", func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 401, Header: http.Header{"Content-Type": []string{"application/json"}}, Body: io.NopCloser(strings.NewReader(string(body)))}, nil
	})
	if err == nil || result.ServerCode != "INVALID_PROOF" || strings.Contains(result.ServerError, secret) || !strings.Contains(result.ServerError, "[redacted]") {
		t.Fatal("unsafe diagnostics")
	}
}
