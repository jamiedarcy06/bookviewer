package httpapi

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestBetLogAutoSettle(t *testing.T) {
	dir := t.TempDir()
	s, err := OpenBetLog(filepath.Join(dir, "bet-log.json"), filepath.Join(dir, "none"))
	if err != nil {
		t.Fatal(err)
	}
	add := func(req, sel string) {
		f := logRow{"bookie": "tab", "sport": "nba", "match": "A v B", "market": "nba_player_points", "selection": sel,
			"price": "1.9", "stake": "10", "fixture_id": "fx", "request_id": req}
		if err := s.mutate("bets", "", "POST", f); err != nil {
			t.Fatal(err)
		}
	}
	add("r1", "x Over 1.5")
	add("r2", "y Over 1.5")
	add("r3", "z Over 1.5")
	add("r4", "w Over 1.5")
	_ = os.MkdirAll(filepath.Join(dir, "research"), 0700)
	verdicts := `{
	 "r1": {"status":"won","actual":"20 pts","id":"1","fixture_id":"fx","market":"nba_player_points","selection":"x Over 1.5"},
	 "r2": {"status":"push","id":"2","fixture_id":"fx","market":"nba_player_points","selection":"y Over 1.5"},
	 "r3": {"status":"unsettled","id":"3","fixture_id":"fx","market":"nba_player_points","selection":"z Over 1.5"},
	 "r4": {"status":"lost","id":"4","fixture_id":"fx","market":"nba_player_points","selection":"OTHER Over 1.5"}}`
	if err := os.WriteFile(s.settlementsPath(), []byte(verdicts), 0600); err != nil {
		t.Fatal(err)
	}
	n, err := s.applySettlements(time.Now())
	if err != nil || n != 2 {
		t.Fatalf("settled %d, %v", n, err)
	}
	want := map[string]string{"1": "won", "2": "void", "3": "open", "4": "open"}
	for _, b := range s.data.Bets {
		if b["status"] != want[b["id"]] {
			t.Errorf("bet %s: %s, want %s", b["id"], b["status"], want[b["id"]])
		}
	}
	// Re-opening an auto-settled bet opts it out of auto-settlement.
	if err := s.mutate("bets", "1", "PATCH", logRow{"status": "open"}); err != nil {
		t.Fatal(err)
	}
	if n, _ = s.applySettlements(time.Now()); n != 0 {
		t.Fatalf("re-opened bet was settled again")
	}
	// Survives a reload from disk.
	s2, err := OpenBetLog(s.path, "")
	if err != nil || s2.data.Bets[1]["status"] != "void" || s2.data.Bets[1]["auto_settled"] != "push" {
		t.Fatalf("not persisted: %v %v", err, s2.data.Bets[1])
	}
}
