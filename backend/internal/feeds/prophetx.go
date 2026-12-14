package feeds

// ProphetX v4 read-only market ingestion. Affiliate keys use the market-data
// API; access/secret pairs use login and the trading API's read endpoints only.
import (
	"bookviewer/internal/domain"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

type ProphetX struct {
	HTTP
	APIKey, AccessKey, SecretKey string
	BaseURL                      string // injectable for offline tests; defaults to production
	mu                           sync.Mutex
	token                        string
	expires                      time.Time
}

func (*ProphetX) Name() string                { return "prophetx" }
func (*ProphetX) PollInterval() time.Duration { return 15 * time.Second }
func (c *ProphetX) base() string {
	if c.BaseURL != "" {
		return strings.TrimRight(c.BaseURL, "/")
	}
	return "https://cash.api.prophetx.co/partner"
}
func (c *ProphetX) authorization(ctx context.Context) (string, error) {
	if c.APIKey != "" {
		return c.APIKey, nil
	}
	if c.AccessKey == "" || c.SecretKey == "" {
		return "", fmt.Errorf("ProphetX requires PROPHETX_API_KEY or PROPHETX_ACCESS_KEY and PROPHETX_SECRET_KEY")
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.token != "" && time.Now().Add(time.Minute).Before(c.expires) {
		return "Bearer " + c.token, nil
	}
	body, _ := json.Marshal(Object{"access_key": c.AccessKey, "secret_key": c.SecretKey})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.base()+"/auth/login", strings.NewReader(string(body)))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	raw, _, err := c.S.Do(ctx, req, "auth", 0)
	// Do not forward an authentication response body into health/logs.
	if err != nil {
		return "", fmt.Errorf("ProphetX authentication failed (check credentials or rate limit)")
	}
	var response struct {
		Data struct {
			Token   string `json:"access_token"`
			Expires int64  `json:"access_expire_time"`
		} `json:"data"`
	}
	if json.Unmarshal(raw, &response) != nil || response.Data.Token == "" {
		return "", fmt.Errorf("ProphetX login missing access token")
	}
	exp := response.Data.Expires
	if exp > 1e12 {
		exp /= 1000
	}
	c.token, c.expires = response.Data.Token, time.Unix(exp, 0)
	if !c.expires.After(time.Now()) {
		c.expires = time.Now().Add(5 * time.Minute)
	}
	return "Bearer " + c.token, nil
}

func prophetLeague(name string) string {
	// Exact tournament names only: never classify women's/other college leagues
	// by a substring or route an unknown tournament through pro team nicknames.
	switch strings.ToLower(strings.TrimSpace(name)) {
	case "nba":
		return "nba"
	case "nfl":
		return "nfl"
	case "ncaab", "ncaa basketball", "ncaa men", "ncaa men's basketball":
		return "ncaab"
	case "ncaaf", "ncaa football", "ncaa, regular season":
		return "ncaaf"
	}
	return ""
}

func (c *ProphetX) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	if !domain.ValidSport(sport) {
		return domain.Batch{}, fmt.Errorf("unsupported ProphetX sport %q", sport)
	}
	auth, err := c.authorization(ctx)
	if err != nil {
		return domain.Batch{}, err
	}
	api := "mm"
	if c.APIKey != "" {
		api = "affiliate"
	}
	headers := map[string]string{"Authorization": auth, "Accept": "application/json"}
	get := func(path string, out any) (time.Time, error) {
		at, err := c.S.JSON(ctx, c.base()+path, headers, "board", 0, out)
		if err != nil && strings.Contains(err.Error(), "HTTP 401") {
			c.mu.Lock()
			c.token = ""
			c.mu.Unlock()
		}
		return at, err
	}
	var events Object
	if _, err := get("/"+api+"/get_sport_events", &events); err != nil {
		return domain.Batch{}, err
	}
	es, ok := obj(events["data"])["sport_events"].([]any)
	if !ok {
		return domain.Batch{}, fmt.Errorf("ProphetX response missing sport_events")
	}
	now := time.Now().UTC()
	b := domain.Batch{Venue: c.Name(), Sport: sport, At: now}
	byID := map[string]Object{}
	for _, x := range es {
		e := obj(x)
		if prophetLeague(str(e["tournament_name"])) != sport {
			continue
		}
		f, reason := prophetFixture(sport, e, now)
		if reason != "" {
			acquisitionWarning(&b, fmt.Errorf("ProphetX event %s: %s", str(e["event_id"]), reason))
			continue
		}
		b.Fixtures = append(b.Fixtures, f)
		byID[f.ID] = e
	}
	// Small batches bound URL length and share one scheduler across all sports.
	for first := 0; first < len(b.Fixtures); first += 20 {
		last := first + 20
		if last > len(b.Fixtures) {
			last = len(b.Fixtures)
		}
		params := url.Values{}
		ids := []string{}
		for _, f := range b.Fixtures[first:last] {
			ids = append(ids, f.ID)
			params.Add("event_ids", f.ID)
		}
		if api == "mm" {
			params.Set("event_ids", strings.Join(ids, ","))
		}
		var response Object
		at, err := get("/v4/"+api+"/get_multiple_markets?"+params.Encode(), &response)
		if err != nil {
			return domain.Batch{}, err
		}
		markets, err := prophetMarkets(response["data"])
		if err != nil {
			return domain.Batch{}, err
		}
		for _, f := range b.Fixtures[first:last] {
			ms, exists := markets[f.ID]
			if !exists {
				return domain.Batch{}, fmt.Errorf("ProphetX market response omitted requested event %s", f.ID)
			}
			for _, m := range ms {
				qs, reason := parseProphetMarket(f, byID[f.ID], obj(m), at)
				b.Quotes = append(b.Quotes, qs...)
				if reason != "" {
					acquisitionWarning(&b, fmt.Errorf("ProphetX market %s: %s", str(obj(m)["id"]), reason))
				}
			}
		}
	}
	b.Quotes = uniqueQuotes(b.Quotes)
	return b, nil
}

func prophetMarkets(data any) (map[string][]any, error) {
	out := map[string][]any{}
	switch d := data.(type) {
	case map[string]any:
		for id, v := range d {
			// The trading API can wrap each event's markets in an object.
			if wrapper, ok := v.(map[string]any); ok {
				v = wrapper["markets"]
			}
			ms, ok := v.([]any)
			if !ok {
				return nil, fmt.Errorf("ProphetX invalid markets for event %s", id)
			}
			out[id] = ms
		}
	case []any:
		for _, v := range d {
			m := obj(v)
			id := str(m["event_id"])
			if id == "" {
				return nil, fmt.Errorf("ProphetX flat market missing event_id")
			}
			out[id] = append(out[id], v)
		}
	default:
		return nil, fmt.Errorf("ProphetX response missing market data")
	}
	return out, nil
}
