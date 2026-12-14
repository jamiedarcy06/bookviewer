package ptoauth

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/coder/websocket"
)

type mockSocket struct {
	frames  chan []byte
	onWrite func([]byte)
	closed  bool
}

func (m *mockSocket) Read(ctx context.Context) (websocket.MessageType, []byte, error) {
	select {
	case b := <-m.frames:
		return websocket.MessageText, b, nil
	case <-ctx.Done():
		return 0, nil, ctx.Err()
	}
}
func (m *mockSocket) Write(_ context.Context, _ websocket.MessageType, b []byte) error {
	m.onWrite(b)
	return nil
}
func (m *mockSocket) Close(websocket.StatusCode, string) error { m.closed = true; return nil }
func (m *mockSocket) SetReadLimit(int64)                       {}

func TestStreamWaitsForAckAndCountsActualOddsFrames(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	ticket := mockTicket(s, time.Now(), nil)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	conn := &mockSocket{frames: make(chan []byte, 8)}
	initialized := false
	subscriptions := 0
	conn.onWrite = func(b []byte) {
		var m struct {
			Type    string          `json:"type"`
			ID      string          `json:"id"`
			Payload json.RawMessage `json:"payload"`
		}
		if err := json.Unmarshal(b, &m); err != nil {
			t.Fatal(err)
		}
		switch m.Type {
		case "connection_init":
			var p map[string]string
			json.Unmarshal(m.Payload, &p)
			if p["session_ticket"] != ticket || p["Authorization"] != "" {
				t.Fatal("wrong credentials")
			}
			_, claims, _, _ := decodeNativeProof(t, p["pto_auth"])
			if claims.Target != socketURL || claims.Method != "GET" {
				t.Fatal("wrong socket proof")
			}
			initialized = true
			conn.frames <- []byte(`{"type":"connection_ack"}`)
			conn.frames <- []byte(`{"type":"ping","payload":{"nonce":"test-correlation","serverTime":123}}`)
		case "pong":
			var echo map[string]any
			json.Unmarshal(m.Payload, &echo)
			if echo["nonce"] != "test-correlation" || echo["serverTime"] != float64(123) || echo["pto_auth"] == "" || echo["session_ticket"] != ticket {
				t.Fatal("dropped server ping payload or auth")
			}
		case "subscribe":
			if !initialized {
				t.Fatal("subscribed before init")
			}
			subscriptions++
			if m.ID == "odds" {
				conn.frames <- []byte(`{"type":"next","id":"odds","payload":{"data":{"bcd":{"f":true,"m":[{"h":1}],"u":[]}}}}`)
				conn.frames <- []byte(`{"type":"next","id":"odds","payload":{"data":{"bcd":{"f":false,"m":[],"u":[{"h":1}]}}}}`)
				conn.frames <- []byte(`{"type":"error","id":"odds","payload":[{"message":"test finished"}]}`)
			}
		}
	}
	result, err := s.stream(ctx, &state, ticket, "", time.Second, conn, StreamResult{UpgradeStatus: 101})
	if err == nil || !result.Acknowledged || result.OddsFrames != 2 || result.FullFrames != 1 || result.DeltaFrames != 1 || result.Markets != 1 || result.ListingUpdates != 1 || subscriptions != 2 || !conn.closed || result.ServerError != "test finished" || result.Pongs != 1 {
		t.Fatal(result, err)
	}
}

func TestStreamHandlesEarlyGraphQLAuthRejection(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	ticket := mockTicket(s, time.Now(), nil)
	conn := &mockSocket{frames: make(chan []byte, 1)}
	conn.onWrite = func(b []byte) {
		var m map[string]any
		json.Unmarshal(b, &m)
		if m["type"] != "connection_init" {
			t.Fatal("subscribed after auth rejection")
		}
		conn.frames <- []byte(`{"type":"error","payload":[{"message":"Missing authentication token"}]}`)
	}
	result, err := s.stream(context.Background(), &state, ticket, "", time.Second, conn, StreamResult{})
	if err == nil || result.Acknowledged || result.ServerError != "Missing authentication token" {
		t.Fatal(result, err)
	}
}

func TestStreamErrorDiagnosticsPreserveCodesWithoutCredentials(t *testing.T) {
	for _, raw := range []string{
		`[{"message":"Request denied","code":"request_denied","extensions":{"code":"SOFT_BLOCK"}}]`,
		`{"message":"Request denied","code":"request_denied","extensions":{"code":"SOFT_BLOCK"}}`,
	} {
		d := graphQLDiagnostic(json.RawMessage(raw))
		if d.Message != "Request denied" || d.Code != "request_denied" || d.Extensions.Code != "SOFT_BLOCK" {
			t.Fatal("discarded server codes")
		}
	}
}
