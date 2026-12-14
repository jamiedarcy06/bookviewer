package kalshiauth

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/x509"
	"encoding/base64"
	"encoding/pem"
	"net/http"
	"testing"
)

func TestSignatureAndRestrictions(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	der, _ := x509.MarshalPKCS8PrivateKey(priv)
	s, err := Parse("test-id", pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}))
	if err != nil {
		t.Fatal(err)
	}
	r, _ := http.NewRequest("GET", "https://api.elections.kalshi.com/trade-api/v2/markets/orderbooks?tickers=A&tickers=B", nil)
	if err = s.Sign(r); err != nil {
		t.Fatal(err)
	}
	sig, _ := base64.StdEncoding.DecodeString(r.Header.Get("KALSHI-ACCESS-SIGNATURE"))
	text := r.Header.Get("KALSHI-ACCESS-TIMESTAMP") + "GET/trade-api/v2/markets/orderbooks"
	if !ed25519.Verify(pub, []byte(text), sig) {
		t.Fatal("incorrect signature or query included")
	}
	r.Method = "POST"
	if s.Sign(r) == nil {
		t.Fatal("write request signed")
	}
	r.Method = "GET"
	r.URL.Host = "example.com"
	if s.Sign(r) == nil {
		t.Fatal("signed for wrong host")
	}
}
func TestGenerateDoesNotOverwrite(t *testing.T) {
	dir := t.TempDir()
	if err := Generate(dir); err != nil {
		t.Fatal(err)
	}
	if err := Generate(dir); err == nil {
		t.Fatal("overwrote private key")
	}
}
