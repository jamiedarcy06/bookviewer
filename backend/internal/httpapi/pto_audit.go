package httpapi

import (
	"context"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// registerPTOAudit exposes only fixed public schema metadata. Cache requests so
// refreshing the diagnostic cannot crowd the production session's signed queries.
func registerPTOAudit(mux *http.ServeMux, audit func(context.Context, string, string, string) (any, error), respond func(http.ResponseWriter, any)) {
	gate := make(chan struct{}, 1)
	type entry struct {
		data    any
		err     error
		expires time.Time
	}
	cache := map[string]entry{}
	mux.HandleFunc("GET /api/audit/pto", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			w.Header().Set("Allow", http.MethodGet)
			http.Error(w, "GET required", http.StatusMethodNotAllowed)
			return
		}
		host, _, err := net.SplitHostPort(r.RemoteAddr)
		ip := net.ParseIP(host)
		if err != nil || ip == nil || !ip.IsLoopback() {
			http.Error(w, "Loopback access required", http.StatusForbidden)
			return
		}
		if origin := r.Header.Get("Origin"); origin != "" {
			u, err := url.Parse(origin)
			if err != nil || u.Host != r.Host {
				http.Error(w, "Cross-origin request rejected", http.StatusForbidden)
				return
			}
		}
		if audit == nil {
			http.Error(w, "PickTheOdds is not configured", http.StatusConflict)
			return
		}
		league := r.URL.Query().Get("league")
		if len(league) > 64 || strings.Trim(league, "ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789") != "" {
			http.Error(w, "Invalid league enum", http.StatusBadRequest)
			return
		}
		game, hashes := r.URL.Query().Get("game"), r.URL.Query().Get("hashes")
		invalid := game != "" && (len(game) != 36 || strings.Trim(game, "0123456789abcdefABCDEF-") != "" || league == "")
		if hashes != "" {
			parts := strings.Split(hashes, ",")
			invalid = invalid || game == "" || len(parts) > 10
			for _, part := range parts {
				if _, err := strconv.ParseInt(part, 10, 32); err != nil {
					invalid = true
				}
			}
		}
		if invalid {
			http.Error(w, "Invalid game/hashes", http.StatusBadRequest)
			return
		}
		key := league + ":" + game + ":" + hashes
		ctx, cancel := context.WithTimeout(r.Context(), 20*time.Second)
		defer cancel()
		select {
		case gate <- struct{}{}:
			defer func() { <-gate }()
		case <-ctx.Done():
			http.Error(w, "Audit timed out", http.StatusGatewayTimeout)
			return
		}
		cached := cache[key]
		if time.Now().After(cached.expires) {
			cached.data, cached.err = audit(ctx, league, game, hashes)
			cached.expires = time.Now().Add(time.Minute)
			if len(cache) >= 32 {
				clear(cache)
			}
			cache[key] = cached
		}
		if cached.err != nil {
			// Session errors already remove private proof/ticket material.
			http.Error(w, cached.err.Error(), http.StatusBadGateway)
			return
		}
		respond(w, cached.data)
	})
}
