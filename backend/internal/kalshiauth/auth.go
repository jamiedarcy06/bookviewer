// Package kalshiauth signs read-only requests at dispatch. The private key
// remains local; only its signature and registered key ID go over the wire.
package kalshiauth

import (
	"crypto"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/pem"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

type Signer struct {
	ID  string
	key crypto.PrivateKey
}

func Load(id, path string) (*Signer, error) {
	if id == "" {
		return nil, fmt.Errorf("Kalshi key ID missing")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read Kalshi private-key file: %w", err)
	}
	return Parse(id, raw)
}
func Parse(id string, raw []byte) (*Signer, error) {
	block, _ := pem.Decode(raw)
	if block == nil {
		return nil, fmt.Errorf("Kalshi private key must be PEM")
	}
	var key any
	var err error
	switch block.Type {
	case "RSA PRIVATE KEY":
		key, err = x509.ParsePKCS1PrivateKey(block.Bytes)
	case "PRIVATE KEY":
		key, err = x509.ParsePKCS8PrivateKey(block.Bytes)
	default:
		return nil, fmt.Errorf("unsupported or encrypted private-key format")
	}
	if err != nil {
		return nil, fmt.Errorf("invalid private key")
	}
	switch k := key.(type) {
	case ed25519.PrivateKey:
		return &Signer{id, k}, nil
	case *rsa.PrivateKey:
		if k.N.BitLen() < 2048 {
			return nil, fmt.Errorf("RSA key must be at least 2048 bits")
		}
		return &Signer{id, k}, nil
	default:
		return nil, fmt.Errorf("Kalshi requires an Ed25519 or RSA private key")
	}
}
func (s *Signer) Sign(req *http.Request) error {
	if req.Method != http.MethodGet {
		return fmt.Errorf("Kalshi signer is restricted to GET requests")
	}
	host := req.URL.Hostname()
	if host != "api.elections.kalshi.com" && host != "api.kalshi.com" {
		return fmt.Errorf("refusing to sign for an unrecognized host")
	}
	if !strings.HasPrefix(req.URL.Path, "/trade-api/") {
		return fmt.Errorf("refusing to sign an unexpected API path")
	}
	timestamp := strconv.FormatInt(time.Now().UnixMilli(), 10)
	text := []byte(timestamp + req.Method + req.URL.EscapedPath())
	var signature []byte
	var err error
	switch key := s.key.(type) {
	case ed25519.PrivateKey:
		signature = ed25519.Sign(key, text)
	case *rsa.PrivateKey:
		digest := sha256.Sum256(text)
		signature, err = rsa.SignPSS(rand.Reader, key, crypto.SHA256, digest[:], &rsa.PSSOptions{SaltLength: rsa.PSSSaltLengthEqualsHash, Hash: crypto.SHA256})
	}
	if err != nil {
		return fmt.Errorf("signing failed: %w", err)
	}
	req.Header.Set("KALSHI-ACCESS-KEY", s.ID)
	req.Header.Set("KALSHI-ACCESS-TIMESTAMP", timestamp)
	req.Header.Set("KALSHI-ACCESS-SIGNATURE", base64.StdEncoding.EncodeToString(signature))
	return nil
}

// Generate never overwrites a private key. Register public.pem with Kalshi,
// then configure the NEW key ID Kalshi returns; it cannot use another key's ID.
func Generate(dir string) error {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return err
	}
	privateDER, err := x509.MarshalPKCS8PrivateKey(priv)
	if err != nil {
		return err
	}
	publicDER, err := x509.MarshalPKIXPublicKey(pub)
	if err != nil {
		return err
	}
	privatePath := filepath.Join(dir, "private.pem")
	f, err := os.OpenFile(privatePath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	if err = pem.Encode(f, &pem.Block{Type: "PRIVATE KEY", Bytes: privateDER}); err != nil {
		f.Close()
		return err
	}
	if err = f.Close(); err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(dir, "public.pem"), pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: publicDER}), 0644)
}
