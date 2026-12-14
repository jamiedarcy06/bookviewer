package httpapi

import (
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"bookviewer/internal/feeds"
	"bookviewer/internal/journal"
	"bookviewer/internal/service"
	"context"
	"encoding/json"
	"net/http/httptest"
	"testing"
	"time"
)

func TestBoardAndDetail(t *testing.T) {
	w, err := journal.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close(context.Background())
	e := engine.New(w, fair.Default())
	for _, v := range []string{"pinnacle", "sportsbet"} {
		d := feeds.Demo{Venue: v, Base: time.Now()}
		b, _ := d.Fetch(context.Background(), "nba")
		if err = e.Apply(context.Background(), b); err != nil {
			t.Fatal(err)
		}
	}
	svc := service.New(e, w)
	ctx, cancel := context.WithCancel(context.Background())
	defer func(d time.Duration) { service.BoardEvery = d }(service.BoardEvery)
	service.BoardEvery = time.Second
	svc.Start(ctx, nil, nil, time.Hour)
	time.Sleep(1100 * time.Millisecond)
	cancel()
	svc.Wait()
	h := Handler(svc)
	r := httptest.NewRecorder()
	h.ServeHTTP(r, httptest.NewRequest("GET", "/api/ev", nil))
	if r.Code != 200 {
		t.Fatal(r.Code)
	}
	var body struct {
		Rows []struct {
			MarketID string `json:"market_id"`
		}
	}
	if err = json.Unmarshal(r.Body.Bytes(), &body); err != nil || len(body.Rows) != 2 {
		t.Fatal(r.Body.String())
	}
	r = httptest.NewRecorder()
	h.ServeHTTP(r, httptest.NewRequest("GET", "/api/market/"+body.Rows[0].MarketID+"?exclude=sportsbet", nil))
	if r.Code != 200 {
		t.Fatal(r.Code)
	}
	r = httptest.NewRecorder()
	h.ServeHTTP(r, httptest.NewRequest("GET", "/", nil))
	if r.Code != 200 {
		t.Fatal("UI", r.Code)
	}
	// The public odds screen pages the board one fixture at a time.
	r = httptest.NewRecorder()
	h.ServeHTTP(r, httptest.NewRequest("GET", "/api/fixtures", nil))
	var fixtures []struct {
		ID string `json:"id"`
	}
	if err = json.Unmarshal(r.Body.Bytes(), &fixtures); err != nil || len(fixtures) == 0 {
		t.Fatal("fixtures", r.Body.String())
	}
	count := func(q string) int {
		r := httptest.NewRecorder()
		h.ServeHTTP(r, httptest.NewRequest("GET", "/api/markets"+q, nil))
		var ms []struct {
			Fixture struct {
				ID string `json:"id"`
			} `json:"fixture"`
		}
		if err := json.Unmarshal(r.Body.Bytes(), &ms); err != nil {
			t.Fatal(err)
		}
		for _, m := range ms {
			if q != "" && m.Fixture.ID != fixtures[0].ID {
				t.Fatal("fixture filter leaked", m.Fixture.ID)
			}
		}
		return len(ms)
	}
	if one, all := count("?fixture="+fixtures[0].ID), count(""); one == 0 || one > all {
		t.Fatal("fixture filter", one, all)
	}
	if count("?fixture=nope") != 0 {
		t.Fatal("unknown fixture returned markets")
	}
}
