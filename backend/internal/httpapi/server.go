package httpapi

import (
	"bookviewer/internal/consensus"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/focus"
	"bookviewer/internal/identity"
	"bookviewer/internal/mockbets"
	"bookviewer/internal/service"
	"embed"
	"encoding/json"
	"io/fs"
	"net/http"
	"strconv"
	"strings"
	"time"
)

//go:embed ui/*
var assets embed.FS

func Handler(s *service.Service) http.Handler {
	return HandlerWithArchive(s, "")
}

func HandlerWithArchive(s *service.Service, archivePath string) http.Handler {
	return HandlerWithOptions(s, archivePath, nil)
}

// HandlerWithOptions also serves the mock-bet routes when bets is non-nil.
func HandlerWithOptions(s *service.Service, archivePath string, bets *mockbets.Store, realBets ...*BetLogStore) http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /api/archive", archiveHandler(archivePath))
	archiveService := registerBacktest(mux, archivePath)
	respond := func(w http.ResponseWriter, data any) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		_ = json.NewEncoder(w).Encode(data)
	}
	mux.HandleFunc("GET /api/health", func(w http.ResponseWriter, r *http.Request) { respond(w, s.Health()) })
	if len(realBets) > 0 {
		if realBets[0] != nil {
			realBets[0].archive = archiveService
		}
		betLogRoutes(mux, realBets[0], respond)
		placedBetRoutes(mux, s, realBets[0], respond)
		betLogInspectorRoutes(mux, s, realBets[0], archiveService, respond)
	}
	registerPTOAudit(mux, s.AuditPTO, respond)
	sleepRoutes(mux, respond)
	mux.HandleFunc("GET /api/ev", func(w http.ResponseWriter, r *http.Request) {
		snap := s.Snapshot()
		sport := r.URL.Query().Get("sport")
		minEV, _ := strconv.ParseFloat(r.URL.Query().Get("min_ev"), 64)
		// focus_game: the game picked in the +EV page's game filter, as the
		// page keys it (match + "|" + start). While the page polls with it,
		// every venue refreshes that whole game ahead of its rotation.
		game := r.URL.Query().Get("focus_game")
		if i := strings.LastIndex(game, "|"); i > 0 {
			match, now := game[:i], time.Now()
			start, err := time.Parse(time.RFC3339Nano, game[i+1:])
			for _, x := range snap.Rows {
				if err != nil || x.Match != match || !x.Start.Equal(start) {
					continue
				}
				if m, _, ok := s.Engine.Inspect(x.MarketID, now); ok {
					focus.Default.Touch("game", focus.FromFixture("", m.Fixture, focus.Game, now.Add(focus.GameTTL)))
				}
				break
			}
		}
		rows := snap.Rows[:0:0]
		for _, x := range snap.Rows {
			if (sport == "" || sport == x.Sport) && x.EV >= minEV {
				rows = append(rows, x)
			}
		}
		snap.Rows = rows
		respond(w, snap)
	})
	// The +EV board's "Power conf" game filter: power-conference college
	// teams by the display names fixtures (and so +EV rows' Match) carry.
	mux.HandleFunc("GET /api/college/power", func(w http.ResponseWriter, r *http.Request) {
		respond(w, identity.PowerTeams())
	})
	mux.HandleFunc("GET /api/markets", func(w http.ResponseWriter, r *http.Request) {
		sport := r.URL.Query().Get("sport")
		// fixture: one match's markets. The whole board is ~40k markets
		// (~150MB JSON); the public odds screen (scripts/public_share.py)
		// pages it one match at a time off /api/fixtures.
		fixture := r.URL.Query().Get("fixture")
		var ms []domain.Market
		if fixture != "" {
			ms = s.Engine.DisplayFixtureMarkets(fixture, time.Now())
		} else {
			ms = s.Engine.DisplayMarkets(time.Now())
		}
		out := ms[:0:0]
		for _, m := range ms {
			if (sport == "" || m.Fixture.Sport == sport) && (fixture == "" || m.Fixture.ID == fixture) {
				out = append(out, m)
			}
		}
		respond(w, out)
	})
	// Every fixture on the odds screen, soonest first (DisplayMarkets' order),
	// without its markets.
	mux.HandleFunc("GET /api/fixtures", func(w http.ResponseWriter, r *http.Request) {
		respond(w, s.Engine.DisplayFixtures(time.Now()))
	})
	mux.HandleFunc("GET /api/market/", func(w http.ResponseWriter, r *http.Request) {
		id := strings.TrimPrefix(r.URL.Path, "/api/market/")
		now := time.Now()
		// The market as DisplayMarkets shows it, plus the books that have
		// left it (withdrawn / aged out) with their last quote: the inspector
		// greys those out with their last fetch rather than dropping the row.
		m, departed, ok := s.Engine.Inspect(id, now)
		if !ok {
			http.NotFound(w, r)
			return
		}
		// The inspector polls this every 3s: while it's open, every venue
		// refreshes this market ahead of its rotation (focus.InspectTTL).
		focus.Default.Touch("inspect", focus.FromMarket("", m, focus.Inspect, now.Add(focus.InspectTTL)))
		// On open, the book about to be bet is re-fetched at once (after the
		// Touch above, so that fetch picks this game ahead of its rotation).
		woken := false
		if book := r.URL.Query().Get("wake"); book != "" {
			woken = s.Wake(book, m.Fixture.Sport)
		}
		exclude := r.URL.Query().Get("exclude")
		cfg := s.Engine.Config()
		out := map[string]any{"market": m, "fair": fair.Blend(m, exclude, now, cfg), "consensus": consensus.Consensus(m, exclude, now, cfg), "opportunities": fair.Evaluate(m, now, cfg, -1), "woken": woken, "departed": departed}
		// An alt rung also carries its ladder's main line (mainLine), priced
		// the same way, for the inspector's comparison order book.
		// Ladder siblings share the market's fixture: only its views are built.
		if mm, n, own, found := mainLine(s.Engine.DisplayFixtureMarkets(m.Fixture.ID, now), m); found {
			out["main"] = map[string]any{"market": mm, "fair": fair.Blend(mm, exclude, now, cfg), "opportunities": fair.Evaluate(mm, now, cfg, -1), "two_way": n, "own_two_way": own}
		}
		respond(w, out)
	})
	mux.HandleFunc("GET /api/history", func(w http.ResponseWriter, r *http.Request) { respond(w, s.History()) })
	sgmRoutes(mux, respond)
	polyLinkRoutes(mux)
	mockBetRoutes(mux, s, bets, respond)
	mux.HandleFunc("GET /api/mappings", mappingsHandler(s.Engine.DisplayMarkets, respond))
	sub, _ := fs.Sub(assets, "ui")
	mux.Handle("GET /", http.FileServer(http.FS(sub)))
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
		mux.ServeHTTP(w, r)
	})
}
