package httpapi

// Bet-log flags for the +EV board (private: scripts/public_share.py never
// forwards /api/bet-log/*, so the public board shows no bets):
//
//   - taken: a bet is already logged on exactly this row -- same market (so
//     same line), side and book. The board hides the row.
//   - related: a bet is logged on the same selection of the same game -- same
//     market type, subject and side -- at another book or another line. The
//     board keeps the row and warns: it's the same bet twice.
//
// Void bets count for neither (a cancelled bet can be taken again). Bets
// entered by hand in Bet log carry no market identity and are never matched.

import (
	"bookviewer/internal/domain"
	"net/http"
	"strings"
)

type flaggedBet struct {
	ID        string `json:"id"`
	Book      string `json:"book"`
	Market    string `json:"market"`
	Line      string `json:"line,omitempty"`
	Selection string `json:"selection"`
	Price     string `json:"price"`
	Stake     string `json:"stake"`
	Placed    string `json:"created_at"`
}

type evFlags struct {
	Taken   map[string][]flaggedBet `json:"taken"`   // EV row id -> bets on exactly it
	Related map[string][]flaggedBet `json:"related"` // EV row id -> same selection elsewhere
}

func flagged(r logRow) flaggedBet {
	return flaggedBet{r["id"], r["bookie"], r["market"], r["line"], r["selection"], r["price"], r["stake"], r["created_at"]}
}

func (s *BetLogStore) evFlags(rows []domain.Opportunity, fixtureOf map[string]string) evFlags {
	out := evFlags{Taken: map[string][]flaggedBet{}, Related: map[string][]flaggedBet{}}
	type logged struct {
		m      loggedMarket
		market string // market id
		book   string
		bet    flaggedBet
	}
	byFixture := map[string][]logged{}
	s.mu.Lock()
	for _, r := range s.data.Bets {
		if r["status"] == "flagged" {
			continue
		}
		if r["status"] == "void" {
			continue
		}
		m, ok := betMarket(r)
		if !ok || m.fixture == "" {
			continue
		}
		byFixture[m.fixture] = append(byFixture[m.fixture], logged{m, r["market_id"], domain.BookID(r["bookie"]),
			flagged(r)})
	}
	s.mu.Unlock()
	if len(byFixture) == 0 {
		return out
	}
	for _, row := range rows {
		bets := byFixture[fixtureOf[row.MarketID]]
		if len(bets) == 0 {
			continue
		}
		book := domain.BookID(row.Venue)
		for _, b := range bets {
			switch {
			case b.market == row.MarketID && b.m.side == row.Side && b.book == book:
				out.Taken[row.ID] = append(out.Taken[row.ID], b.bet)
			case b.m.key == row.Market && b.m.side == row.Side && strings.EqualFold(b.m.subject, row.Subject):
				out.Related[row.ID] = append(out.Related[row.ID], b.bet)
			}
		}
	}
	return out
}

func evFlagsRoute(mux *http.ServeMux, snapshot func() []domain.Opportunity, fixtureOf func([]string) map[string]string,
	store *BetLogStore, respond func(http.ResponseWriter, any)) {
	mux.HandleFunc("GET /api/bet-log/ev-flags", func(w http.ResponseWriter, r *http.Request) {
		rows := snapshot()
		ids := make([]string, 0, len(rows))
		seen := map[string]bool{}
		for _, x := range rows {
			if !seen[x.MarketID] {
				seen[x.MarketID] = true
				ids = append(ids, x.MarketID)
			}
		}
		respond(w, store.evFlags(rows, fixtureOf(ids)))
	})
}
