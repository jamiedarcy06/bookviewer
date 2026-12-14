package httpapi

import (
	"bookviewer/internal/sgm"
	"context"
	"encoding/json"
	"net/http"
	"sync/atomic"
	"time"
)

// SGM pricing (internal/sgm): POST /api/sgm {"legs":[{"market":ID,"side":0|1},...]}
// prices the combination on every Australian book at once ("venues":[...]
// optionally limits it to some of them). API only -- no UI.
var sgmPricer atomic.Pointer[sgm.Pricer]

// EnableSGM is called once by main after the engine and schedulers exist.
func EnableSGM(p *sgm.Pricer) { sgmPricer.Store(p) }

func sgmRoutes(mux *http.ServeMux, respond func(http.ResponseWriter, any)) {
	mux.HandleFunc("POST /api/sgm", func(w http.ResponseWriter, r *http.Request) {
		p := sgmPricer.Load()
		if p == nil {
			http.Error(w, "SGM pricing is not configured", http.StatusServiceUnavailable)
			return
		}
		var body struct {
			Legs []sgm.Pick `json:"legs"`
			// Optional: price only these books (default every SGM book).
			Venues []string `json:"venues"`
		}
		d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 16<<10))
		d.DisallowUnknownFields()
		if d.Decode(&body) != nil || len(body.Legs) < 2 || len(body.Legs) > 20 {
			http.Error(w, `body must be {"legs":[{"market":id,"side":0|1}, ...]} with 2-20 legs`, http.StatusBadRequest)
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 25*time.Second)
		defer cancel()
		res, err := p.Price(ctx, body.Legs, body.Venues...)
		if err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		respond(w, res)
	})
	mux.HandleFunc("GET /api/sgm/health", func(w http.ResponseWriter, r *http.Request) {
		legs, events := sgm.Default.Size()
		respond(w, map[string]any{"configured": sgmPricer.Load() != nil, "leg_ids": legs, "event_ids": events, "venues": sgm.Venues})
	})
}
