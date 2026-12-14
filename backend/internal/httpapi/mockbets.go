package httpapi

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/consensus"
	"bookviewer/internal/fair"
	"bookviewer/internal/mockbets"
	"bookviewer/internal/service"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"time"
)

// mockBetRoutes: the inspector's "Mock bet" button and the Mock bets view.
// The browser names only (market, book, side); the server prices the bet off
// the live board itself.
func mockBetRoutes(mux *http.ServeMux, s *service.Service, store *mockbets.Store, respond func(http.ResponseWriter, any)) {
	if store == nil {
		return
	}
	sameOrigin := func(w http.ResponseWriter, r *http.Request) bool {
		if origin := r.Header.Get("Origin"); origin != "" {
			if u, err := url.Parse(origin); err != nil || u.Host != r.Host {
				http.Error(w, "Cross-origin request rejected", http.StatusForbidden)
				return false
			}
		}
		return true
	}
	type view struct {
		mockbets.Bet
		CLV *float64 `json:"clv,omitempty"`
	}
	mux.HandleFunc("GET /api/mockbets", func(w http.ResponseWriter, r *http.Request) {
		bets := store.List()
		// ?keys=1: just enough to flag the boards' rows (polled with them).
		if r.URL.Query().Get("keys") != "" {
			type key struct {
				ID       string         `json:"id"`
				MarketID string         `json:"market_id"`
				Venue    string         `json:"venue"`
				Side     int            `json:"side"`
				Odds     float64        `json:"odds"`
				Current  float64        `json:"current"`
				PlacedAt time.Time      `json:"placed_at"`
				Moves    int            `json:"moves"`
				First    *mockbets.Move `json:"first_move,omitempty"`
				Last     *mockbets.Move `json:"last_move,omitempty"`
			}
			out := make([]key, 0, len(bets))
			for _, b := range bets {
				if !b.Closed {
					k := key{ID: b.ID, MarketID: b.MarketID, Venue: b.Venue, Side: b.Side, Odds: b.Odds, Current: b.Current(), PlacedAt: b.PlacedAt, Moves: len(b.Moves)}
					if n := len(b.Moves); n > 0 {
						k.First, k.Last = &b.Moves[0], &b.Moves[n-1]
					}
					out = append(out, k)
				}
			}
			respond(w, out)
			return
		}
		out := make([]view, len(bets))
		for i, b := range bets {
			out[i] = view{b.Light(), b.CLV()}
		}
		respond(w, out)
	})
	mux.HandleFunc("POST /api/mockbets", func(w http.ResponseWriter, r *http.Request) {
		if !sameOrigin(w, r) {
			return
		}
		var body struct {
			Market string `json:"market"`
			Book   string `json:"book"`
			Side   *int   `json:"side"`
			Note   string `json:"note"`
		}
		decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096))
		decoder.DisallowUnknownFields()
		if decoder.Decode(&body) != nil || body.Market == "" || body.Book == "" || body.Side == nil {
			http.Error(w, "market, book and side are required", http.StatusBadRequest)
			return
		}
		now := time.Now()
		m, ok := s.Engine.Detail(body.Market, now)
		if !ok {
			http.Error(w, "market is no longer on the board", http.StatusNotFound)
			return
		}
		b, err := store.Place(m, body.Book, *body.Side, body.Note, now, s.Engine.Config())
		if err != nil {
			status := http.StatusConflict
			if errors.Is(err, mockbets.ErrStarted) {
				status = http.StatusGone
			}
			http.Error(w, err.Error(), status)
			return
		}
		respond(w, view{b.Light(), b.CLV()})
	})
	// The inspector on a bet's market as it stood at the click (?at=entry) or
	// at the latest read, frozen at kickoff (?at=last): the fair and every
	// book's EV are recomputed at that moment, under the current settings.
	mux.HandleFunc("GET /api/mockbets/{id}/market", func(w http.ResponseWriter, r *http.Request) {
		b, ok := store.Get(r.PathValue("id"))
		if !ok {
			http.NotFound(w, r)
			return
		}
		sn := b.Entry
		if r.URL.Query().Get("at") == "last" {
			if b.Last == nil {
				http.Error(w, "no read of this market since the bet", http.StatusNotFound)
				return
			}
			sn = *b.Last
		}
		m, recorded := b.Board(sn)
		c := s.Engine.Config()
		var f domain.Fair
		opps := []domain.Opportunity{}
		if recorded {
			f = consensus.Closing(m, b.Venue, sn.At, c)
			opps = fair.Evaluate(m, sn.At, c, -1)
		} else {
			// No ladders or bid/asks were kept: show the fair the bet stored.
			f.Reason = sn.Reason
			if sn.Fair != nil {
				f.Prob[b.Side], f.Confident = *sn.Fair, true
 if domain.OutcomeCount(b.Market)==2 {f.Prob[1-b.Side]=1-*sn.Fair}
			}
			if sn.At.Equal(b.Entry.At) {
				f.Sources = b.Sources
			}
		}
		out := map[string]any{"bet": view{b.Light(), b.CLV()}, "at": sn.At, "closed": b.Closed && r.URL.Query().Get("at") == "last", "recorded": recorded, "market": m, "fair": f, "opportunities": opps}
		if r.URL.Query().Get("at") == "last" {
			// Books that quoted this market earlier and were gone by this read.
			out["departed"] = b.GoneBy(sn)
		}
		respond(w, out)
	})
	mux.HandleFunc("DELETE /api/mockbets/{id}", func(w http.ResponseWriter, r *http.Request) {
		if !sameOrigin(w, r) {
			return
		}
		if !store.Delete(r.PathValue("id")) {
			http.NotFound(w, r)
			return
		}
		respond(w, map[string]bool{"deleted": true})
	})
}
