package ptoauth

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"testing"
	"time"
)

// PTO's per-device socket cap is "not now", never a reason to stop the feed.
// Caught live 2026-11-15 15:38Z: three simultaneous reconnects after a mass
// drop met the cap and the feed stayed down for 9+ hours.
func TestConnectionCapIsRecognised(t *testing.T) {
	for _, raw := range []string{
		`{"code":"ws_connection_cap","message":"Too many open connections from this device. Close some tabs and reconnect."}`,
		`[{"message":"Too many open connections from this device. Close some tabs and reconnect."}]`,
		`[{"message":"x","extensions":{"code":"ws_connection_cap"}}]`,
	} {
		if !connectionCap(graphQLDiagnostic(json.RawMessage(raw))) {
			t.Fatalf("cap not recognised: %s", raw)
		}
	}
	for _, raw := range []string{`[{"message":"Error 4832"}]`, `{"code":"request_denied","message":"denied"}`} {
		if connectionCap(graphQLDiagnostic(json.RawMessage(raw))) {
			t.Fatalf("non-cap error taken for the cap: %s", raw)
		}
	}
}

// Our own 12-opens-per-15-min budget waits for the oldest open to age out
// instead of stopping the feed, and opens no socket meanwhile.
func TestOpenBudgetWaitsInsteadOfStopping(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	now := time.Now()
	for i := 0; i < 12; i++ {
		state.SocketOpens = append(state.SocketOpens, now.Add(-14*time.Minute+time.Duration(i)*time.Second).UnixMilli())
	}
	session := &Session{signer: s, state: state, path: filepath.Join(t.TempDir(), "runtime.json"), ticket: mockTicket(s, now, nil)}
	err := session.Stream(context.Background(), make(chan []Subscription), func(Subscription, json.RawMessage) bool { return false }, func() {})
	var wait *Wait
	var rejected *Rejected
	if !errors.As(err, &wait) || errors.As(err, &rejected) {
		t.Fatalf("exhausted budget should be a Wait, got %T %v", err, err)
	}
	if wait.RetryAfter < 50*time.Second || wait.RetryAfter > 62*time.Second {
		t.Fatalf("should wait for the oldest open to age out (~1m), got %v", wait.RetryAfter)
	}
	if len(session.state.SocketOpens) != 12 {
		t.Fatal("budget wait recorded a socket open")
	}
}
