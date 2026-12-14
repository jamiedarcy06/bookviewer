package ptoauth

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestCoverageUsesOneBroadSubscriptionAndStopsOnRejection(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	ticket := mockTicket(s, time.Now(), nil)
	c, _ := newCoverage("lowholds")
	conn := &mockSocket{frames: make(chan []byte, 8)}
	subs := 0
	conn.onWrite = func(b []byte) {
		var m struct {
			Type    string `json:"type"`
			Payload struct {
				Query string `json:"query"`
			} `json:"payload"`
		}
		if err := json.Unmarshal(b, &m); err != nil {
			t.Fatal(err)
		}
		switch m.Type {
		case "connection_init":
			conn.frames <- []byte(`{"type":"connection_ack"}`)
		case "subscribe":
			subs++
			if !strings.Contains(m.Payload.Query, "lowholds(filters:$filters)") {
				t.Fatal(m.Payload.Query)
			}
			conn.frames <- []byte(`{"type":"next","id":"coverage","payload":{"data":{"lowholds":[{"id":1,"gameId":"a","league":"NBA","betMarketId":"PLAYER_PROP_POINTS","betMarketSiteIds":["A"]},{"id":2,"gameId":"b","league":"NFL","betMarketId":"PLAYER_PROP_PASSING_YARDS","betMarketSiteIds":["B"]}]}}}`)
			conn.frames <- []byte(`{"type":"next","id":"coverage","payload":{"data":{"lowholds":[{"id":1,"gameId":"a","league":"NBA","betMarketId":"PLAYER_PROP_POINTS","betMarketSiteIds":["A"]}]}}}`)
			conn.frames <- []byte(`{"type":"error","id":"coverage","payload":[{"message":"stop","code":"quota"}]}`)
		}
	}
	r, err := s.streamConfigured(context.Background(), &state, ticket, "", time.Second, conn, StreamResult{}, nil, c)
	if err == nil || subs != 1 || !conn.closed || r.ServerCode != "quota" || r.Coverage.DistinctRows != 2 || len(r.Coverage.Games) != 2 || len(r.Coverage.Categories) != 2 || r.Coverage.Rows != 3 {
		t.Fatal(r, err, subs)
	}
}

func TestCoverageInvalidModeAndNullRoot(t *testing.T) {
	if _, err := newCoverage("anything"); err == nil {
		t.Fatal("accepted unknown mode")
	}
	c, _ := newCoverage("legacy-global")
	if strings.Contains(c.query, "request:") {
		t.Fatal("global probe should omit nullable request")
	}
	if err := c.record(map[string]json.RawMessage{"betCache": json.RawMessage(`null`)}); err == nil {
		t.Fatal("null counted as data")
	}
}
