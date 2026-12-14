// Package ptoauth implements the native cryptographic part of PickTheOdds
// authentication. Native runtime proofs never invent browser measurements.
package ptoauth

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"strings"
	"time"
)

var enc = base64.RawURLEncoding

type Signer struct{ key *ecdsa.PrivateKey }
type PublicKey struct {
	Curve string `json:"crv"`
	Type  string `json:"kty"`
	X     string `json:"x"`
	Y     string `json:"y"`
}
type Claims struct {
	ID       string `json:"jti"`
	Method   string `json:"htm"`
	Target   string `json:"htu"`
	Issued   int64  `json:"iat"`
	IssuedMS int64  `json:"iat_ms"`
}

func New() (*Signer, error) {
	k, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	return &Signer{key: k}, nil
}
func Parse(raw []byte) (*Signer, error) {
	b, rest := pem.Decode(raw)
	if b == nil || b.Type != "PRIVATE KEY" || len(strings.TrimSpace(string(rest))) != 0 {
		return nil, errors.New("expected one unencrypted PKCS#8 private-key PEM block")
	}
	k, err := x509.ParsePKCS8PrivateKey(b.Bytes)
	if err != nil {
		return nil, errors.New("invalid PKCS#8 private key")
	}
	key, ok := k.(*ecdsa.PrivateKey)
	if !ok || key.Curve != elliptic.P256() {
		return nil, errors.New("P-256 ECDSA private key required")
	}
	return &Signer{key: key}, nil
}
func readBounded(path string) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	b, err := io.ReadAll(io.LimitReader(f, 65537))
	if err != nil {
		return nil, err
	}
	if len(b) > 65536 {
		return nil, errors.New("credential file exceeds 64 KiB")
	}
	return b, nil
}
func Load(path string) (*Signer, error) {
	b, err := readBounded(path)
	if err != nil {
		return nil, err
	}
	return Parse(b)
}

// WriteNew never overwrites a key, proof, or credential file. On Windows the
// parent directory's ACL must also restrict access; POSIX mode is insufficient.
func WriteNew(path string, b []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	_, err = f.Write(b)
	closeErr := f.Close()
	if err != nil {
		_ = os.Remove(path)
		return err
	}
	if closeErr != nil {
		_ = os.Remove(path)
		return closeErr
	}
	return nil
}
func (s *Signer) Save(path string) error {
	der, err := x509.MarshalPKCS8PrivateKey(s.key)
	if err != nil {
		return err
	}
	return WriteNew(path, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}))
}
func (s *Signer) Public() PublicKey {
	return PublicKey{Curve: "P-256", Type: "EC", X: enc.EncodeToString(s.key.X.FillBytes(make([]byte, 32))), Y: enc.EncodeToString(s.key.Y.FillBytes(make([]byte, 32)))}
}

// RFC 7638: required public members only, in lexicographic order.
func (s *Signer) Thumbprint() string {
	b, _ := json.Marshal(s.Public())
	h := sha256.Sum256(b)
	return enc.EncodeToString(h[:])
}

func target(method, raw string) (string, error) {
	// Explicit targets observed in the supplied HAR. Refresh's htu is relative;
	// HTTP GraphQL and WebSocket htu are absolute. No arbitrary host signing.
	if method == "POST" && raw == "/api/session-ticket/refresh" {
		return raw, nil
	}
	u, err := url.Parse(raw)
	if err != nil || u.User != nil || u.Opaque != "" {
		return "", errors.New("invalid proof target")
	}
	u.RawQuery = ""
	u.ForceQuery = false
	u.Fragment = ""
	u.RawFragment = ""
	switch {
	case method == "POST" && u.String() == "https://api.picktheodds.app/graphql":
	case method == "GET" && u.String() == "wss://api.picktheodds.app/graphql":
	case method == "GET" && u.String() == bootstrapURL:
	default:
		return "", errors.New("unsupported proof target/method; only captured GraphQL, ticket-refresh and exact bootstrap page targets are accepted")
	}
	return u.String(), nil
}

// Proof signs actual request identity and actual supplied time. There is no
// arbitrary-claims map: browser scores/fingerprints cannot be inserted here.
// iat_ms is the capture's millisecond timestamp extension. Signature encoding
// is JOSE's fixed-width R||S, not ASN.1 DER.
func (s *Signer) Proof(method, raw string, now time.Time) (string, error) {
	htu, err := target(method, raw)
	if err != nil {
		return "", err
	}
	if now.IsZero() || now.Unix() < 0 {
		return "", errors.New("invalid issue time")
	}
	id := make([]byte, 16)
	if _, err = rand.Read(id); err != nil {
		return "", err
	}
	return s.sign(Claims{ID: enc.EncodeToString(id), Method: method, Target: htu, Issued: now.Unix(), IssuedMS: now.UnixMilli()})
}

func (s *Signer) sign(claims any) (string, error) {
	header := struct {
		Type      string    `json:"typ"`
		Algorithm string    `json:"alg"`
		JWK       PublicKey `json:"jwk"`
	}{"dpop+jwt", "ES256", s.Public()}
	hb, _ := json.Marshal(header)
	cb, err := json.Marshal(claims)
	if err != nil {
		return "", err
	}
	input := enc.EncodeToString(hb) + "." + enc.EncodeToString(cb)
	digest := sha256.Sum256([]byte(input))
	r, t, err := ecdsa.Sign(rand.Reader, s.key, digest[:])
	if err != nil {
		return "", err
	}
	sig := make([]byte, 64)
	r.FillBytes(sig[:32])
	t.FillBytes(sig[32:])
	return input + "." + enc.EncodeToString(sig), nil
}

// TicketMetadata is a local consistency check, NOT server-signature
// verification. No PickTheOdds HS256 verification secret is available.
type TicketMetadata struct {
	Expires           time.Time `json:"expires"`
	Issued            time.Time `json:"issued"`
	KeyThumbprint     string    `json:"key_thumbprint"`
	SignatureVerified bool      `json:"signature_verified"`
}
type Ticket struct {
	raw      string
	Metadata TicketMetadata
}

func ParseTicket(raw string, s *Signer, now time.Time) (Ticket, error) {
	bad := func() (Ticket, error) { return Ticket{}, errors.New("invalid, expired, or mismatched session ticket") }
	raw = strings.TrimSpace(raw)
	if len(raw) > 65536 {
		return bad()
	}
	parts := strings.Split(raw, ".")
	if len(parts) != 3 {
		return bad()
	}
	hb, err := enc.DecodeString(parts[0])
	if err != nil {
		return bad()
	}
	var h struct {
		Algorithm string `json:"alg"`
	}
	if json.Unmarshal(hb, &h) != nil || h.Algorithm != "HS256" {
		return bad()
	}
	sig, err := enc.DecodeString(parts[2])
	if err != nil || len(sig) != 32 {
		return bad()
	}
	b, err := enc.DecodeString(parts[1])
	if err != nil {
		return bad()
	}
	var c struct {
		Expires int64  `json:"exp"`
		Issued  int64  `json:"iat"`
		Key     string `json:"jkt"`
		Scope   string `json:"scope"`
	}
	if json.Unmarshal(b, &c) != nil || c.Expires <= c.Issued || c.Issued <= 0 || c.Issued > now.Add(5*time.Second).Unix() || c.Expires <= now.Unix() || c.Key != s.Thumbprint() || c.Scope != "client" {
		return bad()
	}
	return Ticket{raw: raw, Metadata: TicketMetadata{Expires: time.Unix(c.Expires, 0).UTC(), Issued: time.Unix(c.Issued, 0).UTC(), KeyThumbprint: c.Key}}, nil
}
func LoadTicket(path string, s *Signer, now time.Time) (Ticket, error) {
	b, err := readBounded(path)
	if err != nil {
		return Ticket{}, err
	}
	return ParseTicket(string(b), s, now)
}

// Headers/ConnectionInit create fresh envelopes only. They never send them or
// automatically refresh tickets. Recheck expiry each time, not only on load.
func (s *Signer) Headers(method, raw string, ticket Ticket, now time.Time) (map[string]string, error) {
	if _, err := ParseTicket(ticket.raw, s, now); err != nil {
		return nil, err
	}
	p, err := s.Proof(method, raw, now)
	if err != nil {
		return nil, err
	}
	return map[string]string{"X-PTO-Auth": p, "X-Session-Ticket": ticket.raw}, nil
}
func (s *Signer) ConnectionInit(ticket Ticket, now time.Time) (map[string]any, error) {
	h, err := s.Headers("GET", "wss://api.picktheodds.app/graphql", ticket, now)
	if err != nil {
		return nil, err
	}
	return map[string]any{"type": "connection_init", "payload": map[string]string{"pto_auth": h["X-PTO-Auth"], "session_ticket": h["X-Session-Ticket"]}}, nil
}

func (s *Signer) String() string {
	return fmt.Sprintf("PickTheOdds P-256 signer (jkt=%s)", s.Thumbprint())
}
