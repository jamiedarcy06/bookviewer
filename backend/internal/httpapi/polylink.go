package httpapi

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"sync"
	"time"
)

// GET /api/venue/polymarket/open?token=<CLOB token id> redirects to that
// outcome's own market page on polymarket.com
// (/event/{event slug}/{market slug}), so the inspector can link the exact
// bet. A leg carries only its token (Leg.Ref), so the slugs are looked up on
// demand from Gamma (`/markets?clob_token_ids=`) and cached: nothing extra is
// carried on every quote or written to the journal.
var polyLinks = struct {
	sync.Mutex
	urls map[string]string
}{urls: map[string]string{}}

var polyGamma = &http.Client{Timeout: 8 * time.Second}

func polymarketMarketURL(ctx context.Context, token string) (string, error) {
	polyLinks.Lock()
	u, ok := polyLinks.urls[token]
	polyLinks.Unlock()
	if ok {
		return u, nil
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://gamma-api.polymarket.com/markets?clob_token_ids="+url.QueryEscape(token), nil)
	if err != nil {
		return "", err
	}
	resp, err := polyGamma.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("Polymarket lookup returned HTTP %d", resp.StatusCode)
	}
	var markets []struct {
		Slug   string `json:"slug"`
		Events []struct {
			Slug string `json:"slug"`
		} `json:"events"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(nil, resp.Body, 4<<20)).Decode(&markets); err != nil {
		return "", err
	}
	if len(markets) != 1 || markets[0].Slug == "" || len(markets[0].Events) == 0 || markets[0].Events[0].Slug == "" {
		return "", fmt.Errorf("Polymarket has no single market for that token")
	}
	u = "https://polymarket.com/event/" + url.PathEscape(markets[0].Events[0].Slug) + "/" + url.PathEscape(markets[0].Slug)
	polyLinks.Lock()
	if len(polyLinks.urls) > 20000 {
		polyLinks.urls = map[string]string{}
	}
	polyLinks.urls[token] = u
	polyLinks.Unlock()
	return u, nil
}

func validPolyToken(t string) bool {
	if len(t) == 0 || len(t) > 100 {
		return false
	}
	for _, c := range t {
		if c < '0' || c > '9' {
			return false
		}
	}
	return true
}

func polyLinkRoutes(mux *http.ServeMux) {
	mux.HandleFunc("GET /api/venue/polymarket/open", func(w http.ResponseWriter, r *http.Request) {
		token := r.URL.Query().Get("token")
		if !validPolyToken(token) {
			http.Error(w, "token must be a Polymarket CLOB token id", http.StatusBadRequest)
			return
		}
		u, err := polymarketMarketURL(r.Context(), token)
		if err != nil {
			http.Error(w, err.Error(), http.StatusBadGateway)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		http.Redirect(w, r, u, http.StatusFound)
	})
}
