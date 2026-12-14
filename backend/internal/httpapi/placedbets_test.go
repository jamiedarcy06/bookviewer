package httpapi

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"bookviewer/internal/feeds"
	"bookviewer/internal/journal"
	"bookviewer/internal/service"
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestPlacedBetAcceptedTermsAndPersistence(t *testing.T) {
	w, err := journal.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close(context.Background())
	e := engine.New(w, fair.Default())
	for _, book := range []string{"pinnacle", "sportsbet"} {
		demo := &feeds.Demo{Venue: book, Base: time.Now()}
		b, _ := demo.Fetch(context.Background(), "nba")
		if err := e.Apply(context.Background(), b); err != nil {
			t.Fatal(err)
		}
	}
	path := filepath.Join(t.TempDir(), "bets.json")
	store, err := OpenBetLog(path, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	h := HandlerWithOptions(service.New(e, w), "", nil, store)
	market := e.Markets(time.Now())[0].ID
	call := func(body, origin string) *httptest.ResponseRecorder {
		r := httptest.NewRequest("POST", "/api/bet-log/from-market", strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Origin", origin)
		out := httptest.NewRecorder()
		h.ServeHTTP(out, r)
		return out
	}
	body := fmt.Sprintf(`{"market":%q,"book":"sportsbet","side":0,"odds":2.4,"fair":0.57,"stake":35,"request_id":"one","note":"accepted"}`, market)
	if r := call(body, "https://other.test"); r.Code != 403 {
		t.Fatal(r.Code, r.Body.String())
	}
	for _, bad := range []string{strings.Replace(body, `"fair":0.57`, `"fair":1.2`, 1), strings.Replace(body, `"stake":35`, `"stake":0`, 1), strings.Replace(body, `"odds":2.4`, `"odds":1`, 1), strings.Replace(body, `"side":0`, `"side":2`, 1), body + ` {}`} {
		if r := call(bad, ""); r.Code != 400 {
			t.Fatal(r.Code, r.Body.String())
		}
	}
	for i := 0; i < 2; i++ {
		if r := call(body, ""); r.Code != 200 {
			t.Fatal(r.Code, r.Body.String())
		}
	}
	store, err = OpenBetLog(path, t.TempDir())
	if err != nil || len(store.data.Bets) != 1 {
		t.Fatal(err, store)
	}
	b := store.data.Bets[0]
	if b["price"] != "2.4" || b["stake"] != "35" || b["fair"] != "0.57" || b["model_fair"] != "0.5" || b["notes"] != "accepted" || b["status"] != "open" {
		t.Fatal(b)
	}
	if !json.Valid([]byte(b["entry_snapshot"])) || b["quoted_price"] != "2.12" {
		t.Fatal("lost model evidence")
	}
	if err := store.mutate("bets", b["id"], "PATCH", logRow{"fair": "0.6", "price": "2.5"}); err != nil {
		t.Fatal(err)
	}
	h = HandlerWithOptions(service.New(e, w), "", nil, store)
	for _, at := range []string{"entry", "last"} {
		out := httptest.NewRecorder()
		h.ServeHTTP(out, httptest.NewRequest("GET", "/api/bet-log/bets/"+b["id"]+"/market?at="+at, nil))
		var v struct {
			Snapshot logMarketSnapshot `json:"snapshot"`
			Closed   bool              `json:"closed"`
		}
		if out.Code != 200 || json.Unmarshal(out.Body.Bytes(), &v) != nil || v.Snapshot.Market.ID != market || v.Closed {
			t.Fatalf("%s: %d %s", at, out.Code, out.Body.String())
		}
		if at == "entry" && v.Snapshot.Fair.Prob[0] != .5 {
			t.Fatal("entry evidence changed", v)
		}
	}
	for _, value := range []string{"NaN", "1", "-0.1"} {
		if err := store.mutate("bets", b["id"], "PATCH", logRow{"close_fair": value}); err == nil {
			t.Fatal("accepted invalid close fair", value)
		}
	}
	req := httptest.NewRequest("PATCH", "/api/bet-log/bets/"+b["id"], strings.NewReader(`{"close_fair":"0.62"}`))
	req.Header.Set("Content-Type", "application/json")
	out := httptest.NewRecorder()
	h.ServeHTTP(out, req)
	if out.Code != 200 {
		t.Fatal(out.Code, out.Body.String())
	}
	reopened, err := OpenBetLog(path, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	saved, _ := reopened.bet(b["id"])
	if saved["close_fair"] != "0.62" || saved["entry_snapshot"] != b["entry_snapshot"] {
		t.Fatal("lost fair or recorded evidence")
	}
}

func TestMarketFlagTracksCLVWithoutAPlacedBet(t *testing.T) {
	w, err := journal.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close(context.Background())
	e := engine.New(w, fair.Default())
	for _, book := range []string{"pinnacle", "sportsbet"} {
		demo := &feeds.Demo{Venue: book, Base: time.Now()}
		b, _ := demo.Fetch(context.Background(), "nba")
		if err := e.Apply(context.Background(), b); err != nil {
			t.Fatal(err)
		}
	}
	path := filepath.Join(t.TempDir(), "bets.json")
	store, err := OpenBetLog(path, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	svc := service.New(e, w)
	h := HandlerWithOptions(svc, "", nil, store)
	m := e.Markets(time.Now())[0]
	body := fmt.Sprintf(`{"market":%q,"book":"sportsbet","side":0,"odds":1.85,"stake":0,"flag":true,"request_id":"flag-one"}`, m.ID)
	for i := 0; i < 2; i++ {
		r := httptest.NewRequest("POST", "/api/bet-log/from-market", strings.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		out := httptest.NewRecorder()
		h.ServeHTTP(out, r)
		if out.Code != 200 {
			t.Fatal(out.Code, out.Body.String())
		}
	}
	store, err = OpenBetLog(path, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if len(store.data.Bets) != 1 {
		t.Fatal("duplicate flag")
	}
	b := store.data.Bets[0]
	if b["status"] != "flagged" || b["stake"] != "0" || b["price"] != "1.85" || !json.Valid([]byte(b["entry_snapshot"])) {
		t.Fatal(b)
	}
	summary := logSummary(store.data.Bets, nil)
	if summary["flags"] != 1 || summary["bets"] != 0 || summary["open_stake"] != 0 || summary["realized_profit"] != 0 || summary["cash_available"] != 0 {
		t.Fatal(summary)
	}
	if c := store.check(m, "sportsbet", 0); c.Recorded || len(c.Duplicates) != 0 || len(c.Conflicts) != 0 {
		t.Fatal(c)
	}
	if reads := store.closeReads(time.Now(), svc); len(reads) != 1 {
		t.Fatalf("flag not tracked: %v", reads)
	}
	var dirty time.Time
	store.applyCloses([]closeRead{{id: b["id"], fair: "0.6", at: time.Now().UTC().Format(time.RFC3339Nano)}}, true, &dirty)
	rows := store.snapshot().(map[string]any)["bets"].([]map[string]any)
	if rows[0]["clv"] == nil || rows[0]["profit"] != float64(0) {
		t.Fatal(rows[0])
	}
}

func TestPlacedBetQuoteFromInspectorScreens(t *testing.T) {
	m := domain.Market{Quotes: map[string]domain.Quote{
		"sportsbet": {Legs: [3]domain.Leg{{Label: "A", Odds: 2}}},
		"bestbook": {Legs: [3]domain.Leg{
			{Label: "A", ViaBooks: []domain.BookPrice{{Book: "Sportsbet", Odds: 2.2}, {Book: "FD", Odds: 2.1}}},
			{Label: "B", ViaBooks: []domain.BookPrice{{Book: "FD", Odds: 2.8}}},
			{Label: "Draw", ViaBooks: []domain.BookPrice{{Book: "FD", Odds: 3.4}}},
		}},
		"unabated": {Legs: [3]domain.Leg{{Label: "A", Via: "FD", Odds: 2.3}}},
	}}
	for _, tc := range []struct {
		book   string
		side   int
		odds   float64
		source string
		ok     bool
	}{
		{"sportsbet", 0, 2, "sportsbet", true}, {"fanduel", 2, 3.4, "bestbook", true}, {"fanduel", 0, 2.1, "bestbook", true},
		{"sportsbet", 1, 0, "sportsbet", false}, {"missing", 0, 0, "", false},
	} {
		q, source, ok := placedBetQuote(m, tc.book, tc.side)
		if ok != tc.ok || source != tc.source || q.Legs[tc.side].Odds != tc.odds {
			t.Fatalf("%+v: %+v %s %v", tc, q, source, ok)
		}
	}
}
