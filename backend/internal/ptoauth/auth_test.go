package ptoauth

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"math/big"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func signer(t *testing.T) *Signer {
	t.Helper()
	s, err := New()
	if err != nil {
		t.Fatal(err)
	}
	return s
}
func decodeProof(t *testing.T, token string) (PublicKey, Claims, []byte, string) {
	t.Helper()
	parts := strings.Split(token, ".")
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
		t.Fatal(header)
	}
	cb, err := enc.DecodeString(parts[1])
	if err != nil {
		t.Fatal(err)
	}
	var c Claims
	if err = json.Unmarshal(cb, &c); err != nil {
		t.Fatal(err)
	}
	var all map[string]any
	_ = json.Unmarshal(cb, &all)
	if len(all) != 5 {
		t.Fatalf("unexpected claims: %v", all)
	}
	sig, err := enc.DecodeString(parts[2])
	if err != nil {
		t.Fatal(err)
	}
	return header.JWK, c, sig, parts[0] + "." + parts[1]
}
func TestProofVerifiesWithPublicKeyAndBindsRequest(t *testing.T) {
	s := signer(t)
	now := time.UnixMilli(1794111362560)
	token, err := s.Proof("POST", "https://api.picktheodds.app/graphql?ignored=1#fragment", now)
	if err != nil {
		t.Fatal(err)
	}
	jwk, c, sig, input := decodeProof(t, token)
	if c.Method != "POST" || c.Target != "https://api.picktheodds.app/graphql" || c.Issued != now.Unix() || c.IssuedMS != now.UnixMilli() {
		t.Fatal(c)
	}
	id, err := enc.DecodeString(c.ID)
	if err != nil || len(id) != 16 {
		t.Fatal("weak request ID")
	}
	x, _ := enc.DecodeString(jwk.X)
	y, _ := enc.DecodeString(jwk.Y)
	pub := ecdsa.PublicKey{Curve: elliptic.P256(), X: new(big.Int).SetBytes(x), Y: new(big.Int).SetBytes(y)}
	if len(x) != 32 || len(y) != 32 || len(sig) != 64 {
		t.Fatal("incorrect fixed-width encoding")
	}
	digest := sha256.Sum256([]byte(input))
	r, v := new(big.Int).SetBytes(sig[:32]), new(big.Int).SetBytes(sig[32:])
	if !ecdsa.Verify(&pub, digest[:], r, v) {
		t.Fatal("ES256 signature does not verify")
	}
	tampered := sha256.Sum256([]byte(input + "tamper"))
	if ecdsa.Verify(&pub, tampered[:], r, v) {
		t.Fatal("signature accepts mutation")
	}
	// Independently construct RFC 7638's canonical thumbprint document.
	canonical := `{"crv":"P-256","kty":"EC","x":"` + jwk.X + `","y":"` + jwk.Y + `"}`
	digest = sha256.Sum256([]byte(canonical))
	if s.Thumbprint() != enc.EncodeToString(digest[:]) {
		t.Fatal("incorrect JWK thumbprint")
	}
}
func TestProofFreshIDsAndNoBrowserClaims(t *testing.T) {
	s := signer(t)
	seen := map[string]bool{}
	now := time.Now()
	for range 100 {
		p, err := s.Proof("POST", "/api/session-ticket/refresh", now)
		if err != nil {
			t.Fatal(err)
		}
		_, c, _, _ := decodeProof(t, p)
		if seen[c.ID] {
			t.Fatal("reused request ID")
		}
		seen[c.ID] = true
		if c.Target != "/api/session-ticket/refresh" {
			t.Fatal(c)
		}
	}
	if _, err := s.Proof("GET", "wss://api.picktheodds.app/graphql", now); err != nil {
		t.Fatal(err)
	}
	for _, x := range [][2]string{{"DELETE", "https://api.picktheodds.app/graphql"}, {"POST", "http://api.picktheodds.app/graphql"}, {"POST", "https://api.picktheodds.app.evil/graphql"}, {"POST", "https://secret@api.picktheodds.app/graphql"}, {"POST", "https://api.picktheodds.app/other"}, {"GET", "/api/session-ticket/refresh"}} {
		if _, err := s.Proof(x[0], x[1], now); err == nil {
			t.Fatal("accepted unexpected target", x)
		}
	}
	if _, err := s.Proof("POST", "https://api.picktheodds.app/graphql", time.Time{}); err == nil {
		t.Fatal("accepted unset time")
	}
}
func TestKeysPersistAndNeverOverwrite(t *testing.T) {
	path := filepath.Join(t.TempDir(), "private.pem")
	s := signer(t)
	if err := s.Save(path); err != nil {
		t.Fatal(err)
	}
	loaded, err := Load(path)
	if err != nil || loaded.Thumbprint() != s.Thumbprint() {
		t.Fatal(err)
	}
	before, _ := os.ReadFile(path)
	if err = signer(t).Save(path); err == nil {
		t.Fatal("overwrote existing key")
	}
	after, _ := os.ReadFile(path)
	if !bytes.Equal(before, after) {
		t.Fatal("changed existing key")
	}
	if _, err = Parse(append(before, before...)); err == nil {
		t.Fatal("accepted multiple keys")
	}
	other, _ := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	der, _ := x509.MarshalPKCS8PrivateKey(other)
	if _, err = Parse(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der})); err == nil {
		t.Fatal("accepted P384")
	}
	if _, err = Parse([]byte("invalid")); err == nil {
		t.Fatal("accepted malformed key")
	}
}

// Fake tickets deliberately have no authentic signature. The code may check
// their local consistency but MUST NOT report them cryptographically verified.
func mockTicket(s *Signer, now time.Time, change func(map[string]any)) string {
	c := map[string]any{"jkt": s.Thumbprint(), "iat": now.Add(-time.Minute).Unix(), "exp": now.Add(14 * time.Minute).Unix(), "scope": "client"}
	if change != nil {
		change(c)
	}
	b, _ := json.Marshal(c)
	return enc.EncodeToString([]byte(`{"alg":"HS256"}`)) + "." + enc.EncodeToString(b) + "." + enc.EncodeToString(make([]byte, 32))
}
func TestTicketExpiryBindingAndUnverifiedStatus(t *testing.T) {
	s := signer(t)
	now := time.Now().UTC().Truncate(time.Second)
	raw := mockTicket(s, now, nil)
	ticket, err := ParseTicket(raw, s, now)
	if err != nil {
		t.Fatal(err)
	}
	if ticket.Metadata.SignatureVerified {
		t.Fatal("claimed to verify server ticket")
	}
	if _, err = ParseTicket(raw, signer(t), now); err == nil {
		t.Fatal("accepted different signing key")
	}
	for _, mutate := range []func(map[string]any){func(c map[string]any) { c["exp"] = now.Unix() }, func(c map[string]any) { c["iat"] = now.Add(time.Hour).Unix() }, func(c map[string]any) { c["scope"] = "internal" }, func(c map[string]any) { delete(c, "jkt") }} {
		if _, err = ParseTicket(mockTicket(s, now, mutate), s, now); err == nil {
			t.Fatal("accepted invalid ticket")
		}
	}
	for _, bad := range []string{"not-a-jwt", strings.Replace(raw, "HS256", "none", 1), strings.Repeat("a", 65537)} {
		// HS256 is base64 encoded, so test the none algorithm separately below.
		if bad == raw {
			continue
		}
		if _, err = ParseTicket(bad, s, now); err == nil {
			t.Fatal("accepted malformed ticket")
		}
	}
	parts := strings.Split(raw, ".")
	parts[0] = enc.EncodeToString([]byte(`{"alg":"none"}`))
	if _, err = ParseTicket(strings.Join(parts, "."), s, now); err == nil {
		t.Fatal("accepted unsigned ticket")
	}
	if _, err = s.Headers("POST", "https://api.picktheodds.app/graphql", ticket, now.Add(15*time.Minute)); err == nil {
		t.Fatal("used expired ticket after initial load")
	}
}
func TestEnvelopesBindSameKeyAndNeverEchoTokensInCLI(t *testing.T) {
	s := signer(t)
	now := time.Now().UTC()
	raw := mockTicket(s, now, nil)
	ticket, err := ParseTicket(raw, s, now)
	if err != nil {
		t.Fatal(err)
	}
	h, err := s.Headers("POST", "https://api.picktheodds.app/graphql", ticket, now)
	if err != nil {
		t.Fatal(err)
	}
	if len(h) != 2 || h["X-Session-Ticket"] != raw {
		t.Fatal("missing headers")
	}
	init, err := s.ConnectionInit(ticket, now)
	if err != nil {
		t.Fatal(err)
	}
	payload := init["payload"].(map[string]string)
	_, c, _, _ := decodeProof(t, payload["pto_auth"])
	if c.Method != "GET" || c.Target != "wss://api.picktheodds.app/graphql" || payload["session_ticket"] != raw {
		t.Fatal("wrong WS proof")
	}
	dir := t.TempDir()
	key, out, ticketFile := filepath.Join(dir, "key.pem"), filepath.Join(dir, "proof.jwt"), filepath.Join(dir, "ticket.jwt")
	if err = s.Save(key); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(ticketFile, []byte(raw), 0600); err != nil {
		t.Fatal(err)
	}
	var stdout bytes.Buffer
	if err = Run([]string{"proof", "--key", key, "--out", out}, &stdout); err != nil {
		t.Fatal(err)
	}
	p, _ := os.ReadFile(out)
	if strings.Contains(stdout.String(), strings.TrimSpace(string(p))) {
		t.Fatal("proof leaked into stdout")
	}
	stdout.Reset()
	if err = Run([]string{"ticket-check", "--key", key, "--ticket-file", ticketFile}, &stdout); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(stdout.String(), raw) || !strings.Contains(stdout.String(), `"signature_verified":false`) {
		t.Fatal(stdout.String())
	}
	stdout.Reset()
	if err = Run([]string{"headers", "--key", key, "--ticket-file", ticketFile, "--out", filepath.Join(dir, "headers.json")}, &stdout); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(stdout.String(), raw) {
		t.Fatal("ticket leaked into stdout")
	}
	if err = Run([]string{"proof", "--key", key, "--out", out}, &stdout); err == nil {
		t.Fatal("overwrote proof")
	}
	if err = Run([]string{"headers", "--key", key}, &stdout); err == nil {
		t.Fatal("silently minted ticket")
	}
}
