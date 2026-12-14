package ptoauth

import (
	"context"
	"encoding/json"
	"testing"
	"time"
)

func TestRampCanExcludeStatusSubscriptionFromBoundaryCheck(t *testing.T) {
	s := signer(t)
	state, _ := NewNativeState(s)
	ticket := mockTicket(s, time.Now(), nil)
	p := fixturePlan()
	p.SkipStatus = true
	c := &mockSocket{frames: make(chan []byte, 4)}
	subscriptions := 0
	c.onWrite = func(b []byte) {
		var m struct {
			Type string `json:"type"`
			ID   string `json:"id"`
		}
		json.Unmarshal(b, &m)
		switch m.Type {
		case "connection_init":
			c.frames <- []byte(`{"type":"connection_ack"}`)
		case "subscribe":
			if m.ID == "status" {
				t.Fatal("status was subscribed despite exclusion")
			}
			subscriptions++
			c.frames <- []byte(`{"id":"ramp-1","type":"next","payload":{"errors":[{"message":"fixture rejection","path":["bcd"]}]}}`)
		}
	}
	r, err := s.streamConfigured(context.Background(), &state, ticket, "", time.Second, c, StreamResult{}, &p)
	if err == nil || subscriptions != 1 || r.Ramp == nil || r.Ramp.StatusSubscribed || r.Ramp.FailedCategory != "PLAYER_PROP_POINTS" || r.ServerErrorField != "bcd" {
		t.Fatal("wrong boundary-test behavior", r, err)
	}
}

func fixturePlan() RampPlan {
	return RampPlan{League: "NBA", GameID: "01a0bc95-8651-71dc-92df-a14feb18e841", Categories: []string{"PLAYER_PROP_POINTS", "PLAYER_PROP_REBOUNDS", "PLAYER_PROP_ASSISTS"}, Stages: []int{1, 3}, StageSeconds: 15, SendIntervalMS: 300}
}
func TestRampPacesSubscriptionsRequiresSnapshotsAndCountsPlayers(t *testing.T) {
	p := fixturePlan()
	if e := p.validate(); e != nil {
		t.Fatal(e)
	}
	r := newRamp(p)
	now := time.Now()
	writes := 0
	write := func(v any) error {
		m := v.(map[string]any)
		if m["type"] != "subscribe" {
			t.Fatal("wrong request")
		}
		writes++
		return nil
	}
	if done, e := r.tick(now, write); done || e != nil || writes != 1 {
		t.Fatal(done, e, writes)
	}
	if _, e := r.tick(now.Add(time.Second), write); e != nil || writes != 1 {
		t.Fatal("added subscriptions during observation")
	}
	full := json.RawMessage(`{"f":true,"m":[{"c":[{"pl":123},{"pl":123}],"l":[{"s":1},{"s":2}]}],"u":[]}`)
	if e := r.record("ramp-1", full); e != nil {
		t.Fatal(e)
	}
	if _, e := r.tick(now.Add(16*time.Second), write); e != nil {
		t.Fatal(e)
	}
	if len(r.result.Stages) != 1 || r.result.Stages[0].Ready != 1 || r.result.Stages[0].InitialListings != 2 {
		t.Fatal("incorrect completed stage")
	}
	if _, e := r.tick(now.Add(17*time.Second), write); e != nil {
		t.Fatal(e)
	}
	if _, e := r.tick(now.Add(17*time.Second+100*time.Millisecond), write); e != nil || writes != 2 {
		t.Fatal("did not pace sends")
	}
	last := now.Add(18 * time.Second)
	r.tick(last, write)
	r.record("ramp-2", full)
	r.record("ramp-3", full)
	r.record("ramp-1", json.RawMessage(`{"f":false,"m":[],"u":[{"h":1}]}`))
	done, e := r.tick(last.Add(16*time.Second), write)
	if e != nil || !done {
		t.Fatal(done, e)
	}
	r.progress("done")
	if !r.result.Completed || r.result.Ready != 3 || r.result.Sent != 3 || r.result.InitialMarkets != 3 || r.result.InitialListings != 6 || r.result.UniquePlayers != 1 || r.result.Subscriptions[0].Deltas != 1 {
		t.Fatal("incorrect ramp aggregate")
	}
}

func TestRampStopsBeforeNextStageIfAnySnapshotMissing(t *testing.T) {
	r := newRamp(fixturePlan())
	now := time.Now()
	writes := 0
	write := func(any) error { writes++; return nil }
	r.tick(now, write)
	if done, e := r.tick(now.Add(16*time.Second), write); e == nil || done || writes != 1 || len(r.result.Stages) != 0 {
		t.Fatal("advanced without a verified snapshot")
	}
	p := fixturePlan()
	p.Stages = []int{1, 4}
	if p.validate() == nil {
		t.Fatal("accepted out-of-range target")
	}
}
