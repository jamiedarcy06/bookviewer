package httpapi

import (
	"bookviewer/internal/backtest"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
)

func TestManualHTTPDecisionBarrier(t *testing.T) {
	path := filepath.Join(t.TempDir(), "archive.json")
	store := backtest.NewManualStore(filepath.Join(filepath.Dir(path), "manual-backtests"))
	profit, clv := 90.0, .08
	v, err := store.Create("blind", backtest.DefaultRules(), []backtest.ManualCandidate{
		{Bet: backtest.Selected{ID: "entry", Match: "A v B", Stake: 100, Net: 1.9, Fair: .6, Status: "won", Actual: "SECRET FINAL SCORE", Profit: &profit, CLV: &clv}},
		{Bet: backtest.Selected{ID: "future", Actual: "FUTURE RESULT", Stake: 100, Net: 2, Fair: .5}},
	})
	if err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	// These routes must also resume when the archive index isn't available.
	registerManual(mux, nil, path, func(w http.ResponseWriter, r *http.Request, status int, data any) {
		w.WriteHeader(status)
		json.NewEncoder(w).Encode(data)
	})
	call := func(method, suffix, body, origin string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, "/api/backtest/manual/"+v.ID+suffix, strings.NewReader(body))
		if origin != "" {
			r.Header.Set("Origin", origin)
		}
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, r)
		return w
	}
	// Even a cached closing snapshot must remain behind the decision gate.
	store.SaveMarketSnapshot(v.ID, "entry", true, map[string]any{"entry_id": "entry", "marker": "CACHED CLOSE"})
	w := call("GET", "", "", "")
	if w.Code != 200 || strings.Contains(w.Body.String(), "SECRET") || strings.Contains(w.Body.String(), "FUTURE") || strings.Contains(w.Body.String(), "CACHED CLOSE") {
		t.Fatal(w.Code, w.Body.String())
	}
	if w = call("GET", "/market?entry=entry&at=close", "", ""); w.Code != 409 {
		t.Fatal("close must be gated before the journal/index is accessed", w.Code, w.Body.String())
	}
	if w = call("GET", "/market?entry=future&at=close", "", ""); w.Code != 409 {
		t.Fatal(w.Code, w.Body.String())
	}
	if w = call("POST", "/fair", `{"entry":"entry","fair":0.6}`, ""); w.Code != 409 {
		t.Fatal("override must require a decision", w.Code, w.Body.String())
	}
	body := `{"entry":"entry","action":"trade","note":"my decision"}`
	if w = call("POST", "/decision", body, "http://evil.example"); w.Code != 403 {
		t.Fatal(w.Code, w.Body.String())
	}
	if w = call("POST", "/decision", `{"entry":"future","action":"trade"}`, ""); w.Code != 409 {
		t.Fatal(w.Code, w.Body.String())
	}
	w = call("POST", "/decision", body, "")
	if w.Code != 200 || !strings.Contains(w.Body.String(), "SECRET FINAL SCORE") || !strings.Contains(w.Body.String(), "CACHED CLOSE") || strings.Contains(w.Body.String(), "FUTURE RESULT") {
		t.Fatal(w.Code, w.Body.String())
	}
	if w = call("GET", "/market?entry=entry&at=close", "", ""); w.Code != 200 || !strings.Contains(w.Body.String(), "CACHED CLOSE") {
		t.Fatal(w.Code, w.Body.String())
	}
	if w = call("GET", "/market?entry=future&at=close", "", ""); w.Code != 409 {
		t.Fatal("a prior decision must not unlock future closes", w.Code, w.Body.String())
	}
	w = call("POST", "/decision", body, "")
	var d backtest.ManualView
	json.Unmarshal(w.Body.Bytes(), &d)
	if w.Code != 200 || d.Summary.Entries != 1 || d.Summary.Profit != 90 {
		t.Fatal(w.Code, w.Body.String())
	}
	for _, body := range []string{`{"entry":"entry"}`, `{"entry":"entry","fair":55}`, `{"entry":"entry","fair":"55"}`} {
		if w = call("POST", "/fair", body, ""); w.Code != 400 {
			t.Fatal(w.Code, w.Body.String())
		}
	}
	if w = call("POST", "/fair", `{"entry":"entry","fair":0.55}`, "http://evil.example"); w.Code != 403 {
		t.Fatal(w.Code, w.Body.String())
	}
	w = call("POST", "/fair", `{"entry":"entry","fair":0.55}`, "")
	json.Unmarshal(w.Body.Bytes(), &d)
	if w.Code != 200 || d.WeightedCLV == nil || *d.WeightedCLV < .0449 || *d.WeightedCLV > .0451 || strings.Contains(w.Body.String(), "FUTURE RESULT") {
		t.Fatal(w.Code, w.Body.String())
	}
	w = call("POST", "/fair", `{"entry":"entry","fair":null}`, "")
	json.Unmarshal(w.Body.Bytes(), &d)
	if w.Code != 200 || d.WeightedCLV == nil || *d.WeightedCLV != .08 {
		t.Fatal(w.Code, w.Body.String())
	}
	w = call("POST", "/finish", `{}`, "")
	json.Unmarshal(w.Body.Bytes(), &d)
	if w.Code != 200 || !d.Finished || d.Next != nil || strings.Contains(w.Body.String(), "FUTURE RESULT") {
		t.Fatal(w.Code, w.Body.String())
	}
}
