package httpapi

import (
	"bookviewer/internal/backtest"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestManualClosePreloadsBeforeDecisionWithoutRevealingIt(t *testing.T) {
	store := backtest.NewManualStore(t.TempDir())
	v, err := store.Create("blind preload", backtest.DefaultManualRules(), []backtest.ManualCandidate{
		{Bet: backtest.Selected{ID: "current", Stake: 100}},
		{Bet: backtest.Selected{ID: "next", Stake: 100}},
	})
	if err != nil {
		t.Fatal(err)
	}
	started, finished := make(chan string, 2), make(chan string, 2)
	release := make(chan struct{})
	defer func() {
		select {
		case <-release:
		default:
			close(release)
		}
	}()
	p := newManualClosePreloader(store, func(id string, c backtest.ManualCandidate) (json.RawMessage, error) {
		started <- c.Bet.ID
		<-release
		body := json.RawMessage(`{"entry_id":"` + c.Bet.ID + `","secret":"FUTURE CLOSE ` + c.Bet.ID + `"}`)
		store.SaveMarketSnapshot(id, c.Bet.ID, true, body)
		finished <- c.Bet.ID
		return body, nil
	})
	blind := p.view(v)
	for i := 0; i < 2; i++ {
		select {
		case <-started:
		case <-time.After(5 * time.Second):
			t.Fatal("close did not start before decision")
		}
	}
	if len(blind.Decisions) != 0 || len(blind.ClosingMarket) != 0 {
		t.Fatal("future close leaked")
	}
	close(release)
	for i := 0; i < 2; i++ {
		select {
		case <-finished:
		case <-time.After(5 * time.Second):
			t.Fatal("close did not preload")
		}
	}
	// A refreshed entry view still must not return a preloaded future close.
	before, _ := json.Marshal(p.view(v))
	if strings.Contains(string(before), "FUTURE CLOSE") {
		t.Fatal(string(before))
	}
	v, err = store.Decide(v.ID, "current", "pass", "")
	if err != nil {
		t.Fatal(err)
	}
	after := p.view(v)
	if !strings.Contains(string(after.ClosingMarket), "FUTURE CLOSE current") || strings.Contains(string(after.ClosingMarket), "FUTURE CLOSE next") {
		t.Fatal(string(after.ClosingMarket))
	}
}
