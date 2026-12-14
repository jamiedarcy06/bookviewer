package httpapi

import (
	"bookviewer/internal/backtest"
	"encoding/json"
	"strconv"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestTrackedCloseMergeAndPriority(t *testing.T) {
	s := &BetLogStore{path: filepath.Join(t.TempDir(), "bet-log.json"),
		data: betLogData{Bets: []logRow{{"id": "1", "bookie": "sportsbet", "price": "2.1", "market_id": "m", "side": "0"}}}}
	var dirty time.Time
	s.applyCloses([]closeRead{{id: "1", fair: "0.5", at: "x", snapshot: `{"market":{"id":"m"}}`}}, true, &dirty)
	if p := logClosingFair(s.data.Bets[0], nil); p == nil || *p != 0.5 {
		t.Fatalf("tracked close not used: %v", p)
	}
	s.applyCloses([]closeRead{{id: "1", final: true}}, true, &dirty)
	s.applyCloses([]closeRead{{id: "1", fair: "0.6"}}, true, &dirty) // after the freeze: ignored
	b := s.data.Bets[0]
	if p, final, sn := autoClose(b); p != 0.5 || !final || sn == nil {
		t.Fatalf("freeze: p=%v final=%v sn=%v", p, final, sn)
	}
	b["close_fair"] = "0.4" // the user's own fair wins
	if p := logClosingFair(b, nil); *p != 0.4 {
		t.Fatalf("manual fair should win, got %v", *p)
	}
}

func TestArchiveOffRoutes(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "archive.off"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	mux := http.NewServeMux()
	if registerBacktest(mux, filepath.Join(dir, "archive.json")) != nil {
		t.Fatal("service built while off")
	}
	mux.HandleFunc("GET /", func(http.ResponseWriter, *http.Request) {}) // must not conflict
	for _, u := range []string{"/api/backtest", "/api/backtest/bet?id=x", "/api/backtest/manual"} {
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, httptest.NewRequest("GET", u, nil))
		if w.Code != http.StatusServiceUnavailable {
			t.Fatalf("%s: %d", u, w.Code)
		}
	}
}

// Exports the archive's close of every market-linked bet-log bet to
// DATA/bet-log.archive-closes.json (merged by the server at its next start).
// BETLOG_ARCHIVE_EXPORT=G:/bookviewer-go/recordings go test -run LiveExportArchiveCloses -v ./internal/httpapi
func TestLiveExportArchiveCloses(t *testing.T) {
	data := os.Getenv("BETLOG_ARCHIVE_EXPORT")
	if data == "" {
		t.Skip("set BETLOG_ARCHIVE_EXPORT to the recordings directory")
	}
	raw, err := os.ReadFile(filepath.Join(data, "bet-log.json"))
	if err != nil {
		t.Fatal(err)
	}
	var d betLogData
	if err = json.Unmarshal(raw, &d); err != nil {
		t.Fatal(err)
	}
	ix := backtest.NewIndex(filepath.Join(data, "research", "archive.json"))
	if _, err = ix.Refresh(); err != nil {
		t.Fatal(err)
	}
	out := map[string]archiveClose{}
	for _, b := range d.Bets {
		side, err := strconv.Atoi(b["side"])
		if b["market_id"] == "" || err != nil {
			continue
		}
		ab := ix.RecordedBet(b["market_id"], b["bookie"], side)
		if ab == nil || ab.Closing == nil || ab.Closing.Provisional || ab.Closing.At <= 0 || ab.Closing.Fair <= 0 || ab.Closing.Fair >= 1 {
			continue
		}
		c := archiveClose{Fair: ab.Closing.Fair, At: ab.Closing.At, Recorded: ab.Closing.Recorded, Method: ab.Closing.Method}
		if c.Recorded == "" {
			c.Recorded = ab.Recorded
		}
		if len(ab.Points) > 0 {
			c.Start = ab.Points[0].Start
		}
		out[b["id"]] = c
	}
	raw, _ = json.MarshalIndent(out, "", "  ")
	if err = os.WriteFile(filepath.Join(data, "bet-log.archive-closes.json"), raw, 0600); err != nil {
		t.Fatal(err)
	}
	t.Logf("%d of %d bets have an archive close", len(out), len(d.Bets))
}
