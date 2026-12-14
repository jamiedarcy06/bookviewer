package httpapi

import (
	"bookviewer/internal/backtest"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func registerManual(mux *http.ServeMux, svc *backtest.Service, archivePath string, write func(http.ResponseWriter, *http.Request, int, any)) {
	store := backtest.NewManualStore(filepath.Join(filepath.Dir(archivePath), "manual-backtests"))
	preload := newManualClosePreloader(store, func(id string, c backtest.ManualCandidate) (json.RawMessage, error) {
		return manualMarketSnapshot(store, svc, id, c, true)
	})
	fail := func(w http.ResponseWriter, r *http.Request, err error) {
		status := http.StatusBadRequest
		if errors.Is(err, os.ErrNotExist) {
			status = http.StatusNotFound
		} else if errors.Is(err, backtest.ErrManualConflict) {
			status = http.StatusConflict
		}
		write(w, r, status, map[string]any{"error": err.Error()})
	}
	decode := func(w http.ResponseWriter, r *http.Request, v any) bool {
		if origin := r.Header.Get("Origin"); origin != "" {
			u, err := url.Parse(origin)
			if err != nil || u.Host != r.Host {
				write(w, r, http.StatusForbidden, map[string]any{"error": "cross-origin request rejected"})
				return false
			}
		}
		d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10))
		d.DisallowUnknownFields()
		if err := d.Decode(v); err != nil {
			fail(w, r, err)
			return false
		}
		return true
	}
	mux.HandleFunc("GET /api/backtest/manual", func(w http.ResponseWriter, r *http.Request) {
		sessions, err := store.List()
		if err != nil {
			fail(w, r, err)
			return
		}
		// The listing contains reviewed results only; no unreviewed entries.
		write(w, r, http.StatusOK, map[string]any{"sessions": sessions, "defaults": backtest.DefaultManualRules(), "status": svc.Index().Status()})
	})
	mux.HandleFunc("POST /api/backtest/manual", func(w http.ResponseWriter, r *http.Request) {
		body := struct {
			Name  string         `json:"name"`
			Rules backtest.Rules `json:"rules"`
		}{Rules: backtest.DefaultManualRules()}
		if !decode(w, r, &body) {
			return
		}
		if ready, _ := svc.Index().Status()["ready"].(bool); !ready {
			write(w, r, http.StatusServiceUnavailable, map[string]any{"error": "archive index is still loading; try again shortly"})
			return
		}
		// Exposure is decided by the human. An automatic bet or a passed entry
		// must never consume another candidate's exposure before it is offered.
		body.Rules.Exposure = "none"
		body.Rules.SameGame = ""
		// Manual sessions expose probability bounds only. Do not let an old
		// browser/preset's decimal-odds fields impose a second hidden filter.
		body.Rules.MinOdds, body.Rules.MaxOdds = 1, math.MaxFloat64
		res, err := svc.Get(body.Rules)
		if err != nil {
			fail(w, r, err)
			return
		}
		queue := make([]backtest.ManualCandidate, 0, len(res.Bets))
		for _, b := range res.Bets {
			source := svc.Index().Bet(b.ID)
			if source == nil {
				write(w, r, http.StatusConflict, map[string]any{"error": "archive changed; please start again"})
				return
			}
			queue = append(queue, backtest.ManualCandidate{Bet: b, Recorded: source.Recorded, Closing: backtest.ManualClosing(source.Closing)})
		}
		name := strings.TrimSpace(body.Name)
		if len(name) > 120 {
			fail(w, r, errors.New("session name is too long"))
			return
		}
		if name == "" {
			name = "Manual backtest · " + time.Now().Format("2006-01-02 15:04")
		}
		v, err := store.Create(name, body.Rules, queue)
		if err != nil {
			fail(w, r, err)
			return
		}
		write(w, r, http.StatusCreated, preload.view(v))
	})
	mux.HandleFunc("GET /api/backtest/manual/{id}", func(w http.ResponseWriter, r *http.Request) {
		v, err := store.Get(r.PathValue("id"))
		if err != nil {
			fail(w, r, err)
			return
		}
		write(w, r, http.StatusOK, preload.view(v))
	})
	mux.HandleFunc("POST /api/backtest/manual/{id}/decision", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Entry  string `json:"entry"`
			Action string `json:"action"`
			Note   string `json:"note"`
		}
		if !decode(w, r, &body) {
			return
		}
		if len(body.Note) > 4000 {
			fail(w, r, errors.New("note is too long"))
			return
		}
		v, err := store.Decide(r.PathValue("id"), body.Entry, body.Action, body.Note)
		if err != nil {
			fail(w, r, err)
			return
		}
		write(w, r, http.StatusOK, preload.view(v))
	})
	mux.HandleFunc("POST /api/backtest/manual/{id}/fair", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Entry string          `json:"entry"`
			Fair  json.RawMessage `json:"fair"`
		}
		if !decode(w, r, &body) {
			return
		}
		var fair *float64
		if len(body.Fair) == 0 {
			fail(w, r, errors.New("fair is required; use null to restore the recorded close"))
			return
		}
		if err := json.Unmarshal(body.Fair, &fair); err != nil {
			fail(w, r, err)
			return
		}
		v, err := store.OverrideFair(r.PathValue("id"), body.Entry, fair)
		if err != nil {
			fail(w, r, err)
			return
		}
		write(w, r, http.StatusOK, preload.view(v))
	})
	mux.HandleFunc("POST /api/backtest/manual/{id}/finish", func(w http.ResponseWriter, r *http.Request) {
		var body struct{}
		if !decode(w, r, &body) {
			return
		}
		v, err := store.Finish(r.PathValue("id"))
		if err != nil {
			fail(w, r, err)
			return
		}
		write(w, r, http.StatusOK, preload.view(v))
	})
	mux.HandleFunc("GET /api/backtest/manual/{id}/market", func(w http.ResponseWriter, r *http.Request) {
		which := r.URL.Query().Get("at")
		if which != "" && which != "entry" && which != "close" {
			fail(w, r, errors.New("at must be entry or close"))
			return
		}
		closing := which == "close"
		c, err := store.Inspect(r.PathValue("id"), r.URL.Query().Get("entry"), closing)
		if err != nil {
			fail(w, r, err)
			return
		}
		if !closing {
			preload.warm(r.PathValue("id"), c)
		}
		_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(5 * time.Minute))
		body, err := manualMarketSnapshot(store, svc, r.PathValue("id"), c, closing)
		if err != nil {
			status, data := manualMarketFailure(err)
			write(w, r, status, data)
			return
		}
		write(w, r, http.StatusOK, body)
	})
}
