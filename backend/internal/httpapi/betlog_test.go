package httpapi

import (
	"bookviewer/internal/fair"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestBetLogImportAndPersistence(t *testing.T) {
	dir := t.TempDir()
	legacy := filepath.Join(dir, "legacy")
	os.MkdirAll(legacy, 0700)
	os.WriteFile(filepath.Join(legacy, "bets.csv"), []byte("id,created_at,bookie,sport,match,market,selection,price,stake,status,snr_bonus,notes\n1,2026-01-01T00:00:00Z,betfair,tennis,A v B,match_winner,A,2,100,won,False,keep me\n2,2026-01-01T00:00:00Z,betfair,tennis,A v B,match_winner,B,2,50,lost,True,bonus\n"), 0600)
	os.WriteFile(filepath.Join(legacy, "ledger.csv"), []byte("id,created_at,bookie,kind,amount,notes\n1,2026-01-01T00:00:00Z,betfair,deposit,200,seed\n"), 0600)
	path := filepath.Join(dir, "active", "bet-log.json")
	s, e := OpenBetLog(path, legacy)
	if e != nil {
		t.Fatal(e)
	}
	if got := logSummary(s.data.Bets, s.data.Ledger); got["realized_profit"] != 94 || got["cash_available"] != 294 {
		t.Fatal(got)
	}
	if e = s.mutate("bets", "1", "PATCH", logRow{"status": "lost"}); e != nil {
		t.Fatal(e)
	}
	s, e = OpenBetLog(path, legacy)
	if e != nil || len(s.data.Bets) != 2 || s.data.Bets[0]["notes"] != "keep me" || logSummary(s.data.Bets, s.data.Ledger)["realized_profit"] != -100 {
		t.Fatal(s, e)
	}
	if e = s.mutate("bets", "1", "PATCH", logRow{"price": "NaN"}); e == nil {
		t.Fatal("accepted NaN")
	}
	if s.data.Bets[0]["price"] != "2" {
		t.Fatal("failed mutation changed data")
	}
	if e = s.mutate("bets", "1", "DELETE", nil); e != nil {
		t.Fatal(e)
	}
	if len(s.data.Bets) != 1 || s.data.Bets[0]["id"] != "2" {
		t.Fatal(s.data)
	}
}
func TestBetLogRoutes(t *testing.T) {
	s, e := OpenBetLog(filepath.Join(t.TempDir(), "bets.json"), t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	mux := http.NewServeMux()
	betLogRoutes(mux, s, func(w http.ResponseWriter, v any) { json.NewEncoder(w).Encode(v) })
	call := func(method, path, body, origin string) int {
		r := httptest.NewRequest(method, path, strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Origin", origin)
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, r)
		return w.Code
	}
	body := `{"bookie":"sportsbet","sport":"nba","match":"A v B","market":"line","selection":"A -1.5","price":"2","stake":"20"}`
	if c := call("POST", "/api/bet-log/bets", body, "https://evil.test"); c != 403 {
		t.Fatal(c)
	}
	if c := call("POST", "/api/bet-log/bets", body, ""); c != 200 {
		t.Fatal(c)
	}
	if c := call("PATCH", "/api/bet-log/bets/1", `{"status":"won"}`, ""); c != 200 {
		t.Fatal(c)
	}
	if c := call("PATCH", "/api/bet-log/bets/1", `{"id":"9"}`, ""); c != 400 {
		t.Fatal(c)
	}
	if c := call("PATCH", "/api/bet-log/bets/99", `{"status":"won"}`, ""); c != 404 {
		t.Fatal(c)
	}
	if c := call("GET", "/api/bet-log", "", ""); c != 200 {
		t.Fatal(c)
	}
	if c := call("GET", "/api/bet-log/bets.csv", "", ""); c != 200 {
		t.Fatal(c)
	}
}
func TestBetLogBonusAndVoidCash(t *testing.T) {
	s := logSummary([]logRow{{"status": "open", "stake": "50", "snr_bonus": "true"}, {"status": "void", "stake": "100"}}, nil)
	if s["cash_available"] != 0 || s["realized_profit"] != 0 || s["open_stake"] != 50 {
		t.Fatal(s)
	}
	for sport, want := range map[string]float64{"tennis": 94, "nrl": 90, "unknown": 100} {
		if p := logProfit(logRow{"bookie": "betfair", "sport": sport, "status": "won", "price": "2", "stake": "100"}); p != want {
			t.Fatal(sport, p)
		}
	}
}

func TestBetLogCLVUsesClosingFairAndAcceptedNetPrice(t *testing.T) {
	b := logRow{"id": "1", "bookie": "polymarket", "side": "1", "price": "2.5", "fair": "0.8", "close_fair": "0.45", "status": "open"}
	s := &BetLogStore{data: betLogData{Bets: []logRow{b}}}
	check := func(want *float64) {
		t.Helper()
		snap := s.snapshot().(map[string]any)
		row := snap["bets"].([]map[string]any)[0]
		if want == nil {
			if row["clv"] != nil {
				t.Fatal("missing close should have no CLV", row)
			}
			return
		}
		got, ok := row["clv"].(float64)
		if !ok || math.Abs(got-*want) > 1e-9 || row["clv_manual"] != true {
			t.Fatal("CLV must use the selected side and after-fee accepted odds", row)
		}
	}
	want := fair.Net("polymarket", 2.5)*.45 - 1
	check(&want)
	// Changing placement fair never changes CLV; changing accepted odds does.
	b["fair"] = "0.2"
	check(&want)
	b["price"] = "3"
	want = fair.Net("polymarket", 3)*.45 - 1
	check(&want)
	b["close_fair"] = ""
	check(nil)
	b["close_fair"] = "0.6"
	want = fair.Net("polymarket", 3)*.6 - 1
	check(&want)
}
