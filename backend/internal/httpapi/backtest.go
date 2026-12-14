package httpapi

import (
	"bookviewer/internal/backtest"
	"compress/gzip"
	"encoding/json"
	"math"
	"net/http"
	"os"
	"path/filepath"
	"strings"
)

// registerBacktest serves the archive page's server-side backtest:
//
//	GET  /api/backtest         index status + the default rules' result
//	POST /api/backtest         {rules} -> result (precomputed when recent)
//	GET  /api/backtest/bet?id= one position's recorded stretches
//	GET  /api/backtest/bet/market?id=&at=<epoch>|close  its market inspector then
func registerBacktest(mux *http.ServeMux, archivePath string) *backtest.Service {
	if archivePath == "" {
		return nil
	}
	write := func(w http.ResponseWriter, r *http.Request, status int, v any) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		if strings.Contains(r.Header.Get("Accept-Encoding"), "gzip") {
			w.Header().Set("Content-Encoding", "gzip")
			w.WriteHeader(status)
			z := gzip.NewWriter(w)
			_ = json.NewEncoder(z).Encode(v)
			_ = z.Close()
			return
		}
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(v)
	}
	// Backtesting switched off (DATA/research/archive.off, 2026-11-27: the
	// index + builder cost too much RAM/CPU): no index is ever loaded; the
	// page says so, the live inspector's main-line lookup still works.
	if ArchiveOff(archivePath) {
		off := func(w http.ResponseWriter, r *http.Request) {
			write(w, r, http.StatusServiceUnavailable, map[string]any{"error": "Backtesting is switched off (research/archive.off). Recording continues; delete the file and restart to turn it back on."})
		}
		mux.HandleFunc("GET /api/backtest", off)
		mux.HandleFunc("POST /api/backtest", off)
		mux.HandleFunc("GET /api/backtest/", off)
		mux.HandleFunc("POST /api/backtest/", off)
		mux.HandleFunc("GET /api/inspect/main-line", mainLinePoint(write))
		return nil
	}
	svc := backtest.NewService(archivePath)
	// research/build_status.json (research/cache.py): whether the archive is
	// replaying the journal (a new profile, or a first build) and how far it
	// is, and whether the page is still serving the previous profile meanwhile.
	buildStatus := filepath.Join(filepath.Dir(archivePath), "build_status.json")
	build := func() any {
		raw, err := os.ReadFile(buildStatus)
		if err != nil || !json.Valid(raw) {
			return nil
		}
		return json.RawMessage(raw)
	}
	respond := func(w http.ResponseWriter, r *http.Request, rules backtest.Rules) {
		status := svc.Index().Status()
		if ready, _ := status["ready"].(bool); !ready {
			write(w, r, http.StatusAccepted, map[string]any{"status": status, "defaults": backtest.DefaultRules(), "build": build()})
			return
		}
		res, err := svc.Get(rules)
		if err != nil {
			write(w, r, http.StatusBadRequest, map[string]any{"error": err.Error(), "status": status, "build": build()})
			return
		}
		write(w, r, http.StatusOK, map[string]any{"result": res, "status": status, "defaults": backtest.DefaultRules(),
			"floor": backtest.Floor, "max_hours": backtest.MaxHours, "build": build()})
	}
	mux.HandleFunc("GET /api/backtest", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("reload") == "1" {
			svc.Reload()
		}
		respond(w, r, backtest.DefaultRules())
	})
	mux.HandleFunc("POST /api/backtest", func(w http.ResponseWriter, r *http.Request) {
		rules := backtest.DefaultRules()
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10))
		dec.DisallowUnknownFields()
		if err := dec.Decode(&rules); err != nil {
			write(w, r, http.StatusBadRequest, map[string]any{"error": "invalid rules: " + err.Error()})
			return
		}
		respond(w, r, rules)
	})
	registerBacktestMarket(mux, svc, write)
	registerManual(mux, svc, archivePath, write)
	mux.HandleFunc("GET /api/backtest/bet", func(w http.ResponseWriter, r *http.Request) {
		b := svc.Index().Bet(r.URL.Query().Get("id"))
		if b == nil {
			write(w, r, http.StatusNotFound, map[string]any{"error": "unknown position"})
			return
		}
		num := func(x float64) any {
			if math.IsNaN(x) {
				return nil
			}
			return x
		}
		path := make([]map[string]any, 0, len(b.Points))
		for _, p := range b.Points {
			row := map[string]any{"from": p.From, "to": p.To, "start": p.Start, "odds": p.Odds, "net": p.Net, "fair": p.Fair,
				"ev": p.EV, "depth": num(p.Depth), "limit": num(p.Limit), "lv": p.Lv, "q": p.Q}
			path = append(path, row)
		}
		write(w, r, http.StatusOK, map[string]any{"bet": b, "path": path, "floor": backtest.Floor, "max_hours": backtest.MaxHours})
	})
	return svc
}

// ArchiveOff reports whether the research archive + backtest are switched off:
// a file archive.off beside the archive manifest (research/cache.py reads the
// same file and then only settles the bet log).
func ArchiveOff(archivePath string) bool {
	if archivePath == "" {
		return false
	}
	_, err := os.Stat(filepath.Join(filepath.Dir(archivePath), "archive.off"))
	return err == nil
}
