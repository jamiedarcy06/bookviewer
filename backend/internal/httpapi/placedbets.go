package httpapi

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/service"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// Records a bet the user placed themselves. No bookmaker order is submitted.
func placedBetRoutes(mux *http.ServeMux, svc *service.Service, store *BetLogStore, respond func(http.ResponseWriter, any)) {
	if store == nil {
		return
	}
	betCheckRoute(mux, svc.Engine, store, respond)
	evFlagsRoute(mux, func() []domain.Opportunity { return svc.Snapshot().Rows }, svc.Engine.FixtureOf, store, respond)
	mux.HandleFunc("POST /api/bet-log/from-market", func(w http.ResponseWriter, r *http.Request) {
		if origin := r.Header.Get("Origin"); origin != "" {
			u, err := url.Parse(origin)
			if err != nil || u.Host != r.Host {
				http.Error(w, "Cross-origin request rejected", 403)
				return
			}
		}
		if !strings.HasPrefix(r.Header.Get("Content-Type"), "application/json") {
			http.Error(w, "JSON required", 415)
			return
		}
		var body struct {
			Market    string  `json:"market"`
			Book      string  `json:"book"`
			Side      *int    `json:"side"`
			Odds      float64 `json:"odds"`
			Stake     float64 `json:"stake"`
			Fair      float64 `json:"fair"`
			Note      string  `json:"note"`
			RequestID string  `json:"request_id"`
			Flag      bool    `json:"flag"`
		}
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192))
		dec.DisallowUnknownFields()
		if dec.Decode(&body) != nil || dec.Decode(new(any)) != io.EOF || body.Side == nil || body.RequestID == "" {
			http.Error(w, "Invalid bet details", 400)
			return
		}
		now := time.Now()
		m, ok := svc.Engine.Detail(body.Market, now)
		if !ok {
			http.Error(w, "Market is no longer on the board; use Bet log to enter a bet already placed", 404)
			return
		}
		if *body.Side < 0 || *body.Side >= domain.OutcomeCount(m.Key) {
			http.Error(w, "Invalid side", 400)
			return
		}
		if m.Fixture.Live || !now.Before(m.Fixture.Start) {
			http.Error(w, "Market has started; use Bet log to enter a bet already placed", 410)
			return
		}
		q, quoteSource, ok := placedBetQuote(m, body.Book, *body.Side)
		if !ok || q.Legs[*body.Side].Label == "" {
			http.Error(w, "Book has no selection on this side", 400)
			return
		}
		f := fair.Blend(m, body.Book, now, svc.Engine.Config())
		num := func(v float64) string { return strconv.FormatFloat(v, 'g', -1, 64) }
		fields := logRow{"bookie": body.Book, "sport": m.Fixture.Sport, "match": m.Fixture.NameA + " v " + m.Fixture.NameB,
			"market": m.Key, "selection": q.Legs[*body.Side].Label, "price": num(body.Odds), "stake": num(body.Stake),
			"fair": num(body.Fair), "notes": body.Note, "market_id": m.ID, "side": strconv.Itoa(*body.Side),
			"request_id": body.RequestID, "net_price": num(fair.Net(body.Book, body.Odds)), "quoted_price": num(q.Legs[*body.Side].Odds)}
		if body.Flag {
			fields["status"], fields["stake"] = "flagged", "0"
			if body.Fair == 0 {
				fields["fair"] = ""
			}
		}
		fields["quote_source"] = quoteSource
		// Game identity for the slip's same-game conflict check (betwarn.go).
		fields["fixture_id"], fields["team_a"], fields["team_b"], fields["subject"] = m.Fixture.ID, m.Fixture.TeamA, m.Fixture.TeamB, m.Subject
		if m.Line != nil {
			fields["line"] = num(*m.Line)
		}
		if f.Confident && f.Reason == "" {
			fields["model_fair"] = num(f.Prob[*body.Side])
		}
		// Preserve the evidence separately from the user's accepted odds and fair.
		snapshot, err := json.Marshal(map[string]any{"market": m, "fair": f, "at": now.UTC()})
		if err != nil {
			http.Error(w, "Could not capture market", 500)
			return
		}
		fields["entry_snapshot"] = string(snapshot)
		if c := entryConfidence(fields, svc.Engine.Config()); c != nil {
			if b, err := json.Marshal(c); err == nil {
				fields["confidence"] = string(b)
			}
		}
		if err := store.mutate("bets", "", "POST", fields); err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		respond(w, map[string]bool{"ok": true})
	})
}

// Resolve the inspector's displayed book, including per-book screen prices.
// Match the UI's priority: a direct quote wins, then BestBook, 4codds, Unabated.
// A screen is only the source; the bet is recorded against its named book.
func placedBetQuote(m domain.Market, book string, side int) (domain.Quote, string, bool) {
	if q, ok := m.Quotes[book]; ok && book != "bestbook" && book != "fourcodds" && book != "unabated" {
		return q, book, q.Legs[side].Odds > 1
	}
	for _, source := range []string{"bestbook", "fourcodds", "unabated"} {
		q, ok := m.Quotes[source]
		if !ok {
			continue
		}
		var out domain.Quote
		found := false
		for i, leg := range q.Legs {
			prices := leg.ViaBooks
			if len(prices) == 0 && leg.Via != "" {
				prices = []domain.BookPrice{{Book: leg.Via, Odds: leg.Odds}}
			}
			for _, p := range prices {
				if domain.BookID(p.Book) == domain.BookID(book) && p.Odds > 1 {
					found = true
					out.Legs[i] = domain.Leg{Label: leg.Label, Odds: p.Odds}
				}
			}
		}
		// Don't combine opposite sides from different screens.
		if found {
			return out, source, out.Legs[side].Odds > 1
		}
	}
	return domain.Quote{}, "", false
}
