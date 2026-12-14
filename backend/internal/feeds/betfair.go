package feeds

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

// Catalogue from the official read-only RPC; prices from the authenticated
// website read-only feed, as in the verified Python client. No delayed fallback.
type Betfair struct {
	HTTP
	AppKey, Username, Password string
	auth                       sync.Mutex
	token                      string
	loginAt                    time.Time
	eplMu                      sync.Mutex
	soccerCatalogues           map[string]detail
}

func (*Betfair) Name() string { return "betfair" }
func (c *Betfair) session(ctx context.Context, stale string) (string, error) {
	c.auth.Lock()
	defer c.auth.Unlock()
	if c.token != "" && c.token != stale {
		return c.token, nil
	}
	if c.AppKey == "" || c.Username == "" || c.Password == "" {
		return "", fmt.Errorf("Betfair requires BETFAIR_APP_KEY, BETFAIR_USERNAME and BETFAIR_PASSWORD")
	}
	if time.Since(c.loginAt) < time.Minute {
		return "", fmt.Errorf("Betfair authentication refresh cooling down")
	}
	c.loginAt = time.Now()
	c.token = ""
	form := url.Values{"username": {c.Username}, "password": {c.Password}}
	req, err := http.NewRequestWithContext(ctx, "POST", "https://identitysso.betfair.com/api/login", strings.NewReader(form.Encode()))
	if err != nil {
		return "", err
	}
	req.Header.Set("X-Application", c.AppKey)
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Accept", "application/json")
	raw, _, err := c.S.Do(ctx, req, "board", 0)
	if err != nil {
		return "", fmt.Errorf("Betfair login request failed")
	}
	var body Object
	if json.Unmarshal(raw, &body) != nil || body["status"] != "SUCCESS" || str(body["token"]) == "" {
		return "", fmt.Errorf("Betfair login rejected")
	}
	c.token = str(body["token"])
	return c.token, nil
}
func (c *Betfair) catalogue(ctx context.Context, filter Object) ([]any, time.Time, error) {
	return c.catalogueWithLimit(ctx, filter, 1000)
}
func (c *Betfair) catalogueWithLimit(ctx context.Context, filter Object, limit int) ([]any, time.Time, error) {
	token, err := c.session(ctx, "")
	if err != nil {
		return nil, time.Time{}, err
	}
	// Whitelisted literal method; never pass caller-controlled RPC methods.
	payload, _ := json.Marshal([]any{Object{"jsonrpc": "2.0", "method": "SportsAPING/v1.0/listMarketCatalogue", "params": Object{"filter": filter, "sort": "FIRST_TO_START", "maxResults": fmt.Sprint(limit), "marketProjection": []string{"EVENT", "COMPETITION", "MARKET_START_TIME", "RUNNER_DESCRIPTION", "MARKET_DESCRIPTION"}}, "id": 1}})
	for attempt := 0; attempt < 2; attempt++ {
		req, err := http.NewRequestWithContext(ctx, "POST", "https://api.betfair.com/exchange/betting/json-rpc/v1", strings.NewReader(string(payload)))
		if err != nil {
			return nil, time.Time{}, err
		}
		req.Header.Set("X-Application", c.AppKey)
		req.Header.Set("X-Authentication", token)
		req.Header.Set("Content-Type", "application/json")
		raw, at, err := c.S.Do(ctx, req, "board", 0)
		if err != nil {
			return nil, at, err
		}
		var body []Object
		if err = json.Unmarshal(raw, &body); err != nil || len(body) != 1 {
			return nil, at, fmt.Errorf("Betfair invalid RPC response")
		}
		if body[0]["error"] == nil {
			result, ok := body[0]["result"].([]any)
			if !ok {
				return nil, at, fmt.Errorf("Betfair missing catalogue")
			}
			if len(result) >= limit {
				return nil, at, fmt.Errorf("Betfair catalogue reached limit; refusing truncated slate")
			}
			return result, at, nil
		}
		code := str(obj(obj(obj(body[0]["error"])["data"])["APINGException"])["errorCode"])
		if attempt == 0 && (code == "INVALID_SESSION_INFORMATION" || code == "NO_SESSION") {
			token, err = c.session(ctx, token)
			if err != nil {
				return nil, at, err
			}
			continue
		}
		return nil, at, fmt.Errorf("Betfair catalogue rejected (%s)", code)
	}
	return nil, time.Time{}, fmt.Errorf("Betfair authentication retry exhausted")
}
func (c *Betfair) books(ctx context.Context, ids []string) ([]any, time.Time, error) {
	token, err := c.session(ctx, "")
	if err != nil {
		return nil, time.Time{}, err
	}
	for attempt := 0; attempt < 2; attempt++ {
		params := url.Values{"_ak": {"nzIFcwyWhrlwYMrh"}, "alt": {"json"}, "currencyCode": {"AUD"}, "locale": {"en"}, "marketIds": {strings.Join(ids, ",")}, "rollupLimit": {"25"}, "rollupModel": {"STAKE"}, "types": {"MARKET_STATE,RUNNER_DESCRIPTION,RUNNER_STATE,RUNNER_EXCHANGE_PRICES_BEST"}}
		h := c.HTTP
		h.Headers = map[string]string{"Accept": "application/json", "Origin": "https://www.betfair.com.au", "Referer": "https://www.betfair.com.au/", "Cookie": "ssoid=" + token}
		var body Object
		at, err := h.get(ctx, "https://ero.betfair.com.au/www/sports/exchange/readonly/v1/bymarket?"+params.Encode(), &body)
		if err != nil {
			return nil, at, err
		}
		nodes := []any{}
		delayed := false
		for _, tx := range arr(body["eventTypes"]) {
			for _, ex := range arr(obj(tx)["eventNodes"]) {
				for _, mx := range arr(obj(ex)["marketNodes"]) {
					m := obj(mx)
					if m["isMarketDataDelayed"] != false {
						delayed = true
					}
					nodes = append(nodes, m)
				}
			}
		}
		if delayed {
			if attempt == 0 {
				token, err = c.session(ctx, token)
				if err != nil {
					return nil, at, err
				}
				continue
			}
			return nil, at, fmt.Errorf("Betfair returned delayed prices; rejected")
		}
		if len(nodes) == 0 && len(ids) > 0 {
			return nil, at, fmt.Errorf("Betfair missing market nodes")
		}
		return nodes, at, nil
	}
	return nil, time.Time{}, fmt.Errorf("Betfair live session retry exhausted")
}
func (c *Betfair) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	if domain.IsSoccer(sport) {
		return c.fetchEPL(ctx, sport)
	}
	if sport == "tennis" {
		return c.fetchTennis(ctx)
	}
	b := domain.Batch{Venue: c.Name(), Sport: sport, At: time.Now().UTC(), Partial: true}
	if sport == "ncaab" || sport == "ncaaf" {
		return b, nil
	} // No verified AU college offering.
	typ := "7522"
	if sport == "nfl" {
		typ = "6423"
	}
	filter := Object{"eventTypeIds": []string{typ}, "marketTypeCodes": []string{"MATCH_ODDS"}, "marketStartTime": Object{"from": b.At.Format(time.RFC3339), "to": b.At.Add(domain.Horizon(sport)).Format(time.RFC3339)}}
	cats, at, err := c.catalogue(ctx, filter)
	if err != nil {
		return b, err
	}
	fs := map[string]domain.Fixture{}
	selected := []any{}
	for _, x := range cats {
		m := obj(x)
		if obj(m["competition"])["name"] != strings.ToUpper(sport) {
			continue
		}
		e := obj(m["event"])
		eid := str(e["id"])
		if obj(m["description"])["marketType"] == "MATCH_ODDS" {
			rs := arr(m["runners"])
			if len(rs) != 2 {
				continue
			}
			f, ok := fixture(sport, eid, str(obj(rs[0])["runnerName"]), str(obj(rs[1])["runnerName"]), stamp(m["marketStartTime"]))
			if ok && eligible(f, at) {
				fs[eid] = f
				b.Fixtures = append(b.Fixtures, f)
			}
		}
		selected = append(selected, m)
	}
	selected = nil
	for id := range fs {
		markets, _, readErr := c.catalogue(ctx, Object{"eventIds": []string{id}, "marketTypeCodes": []string{"MATCH_ODDS", "HANDICAP", "COMBINED_TOTAL", "TO_SCORE_A_TOUCHDOWN"}})
		if readErr != nil {
			return b, readErr
		}
		selected = append(selected, markets...)
	}
	byID := map[string]Object{}
	ids := []string{}
	for _, x := range selected {
		m := obj(x)
		if _, ok := fs[str(obj(m["event"])["id"])]; ok {
			id := str(m["marketId"])
			ids = append(ids, id)
			byID[id] = m
		}
	}
	for i := 0; i < len(ids); i += 20 {
		end := min(i+20, len(ids))
		nodes, read, err := c.books(ctx, ids[i:end])
		if err != nil {
			return b, err
		}
		for _, x := range nodes {
			node := obj(x)
			m := byID[str(node["marketId"])]
			f, ok := fs[str(obj(m["event"])["id"])]
			if ok {
				b.Quotes = append(b.Quotes, parseBetfair(f, m, node, read)...)
			}
		}
	}
	// Completed book reads replace each fixture atomically, including suspended
	// or empty markets. A failed read above leaves existing observations to age.
	for id := range fs {
		b.CompleteFixtures = append(b.CompleteFixtures, id)
	}
	b.At = time.Now().UTC()
	return b, nil
}
func betfairLeg(r Object, ref string, under bool, at time.Time) domain.Leg {
	ex := obj(r["exchange"])
	backs, lays := arr(ex["availableToBack"]), arr(ex["availableToLay"])
	back, lay := 0.0, 0.0
	if len(backs) > 0 {
		back = num(obj(backs[0])["price"])
	}
	if len(lays) > 0 {
		lay = num(obj(lays[0])["price"])
	}
	l := domain.Leg{Ref: ref, DepthAt: at}
	if back > 1.01 {
		l.Odds = back
		l.Ask = 1 / back
	}
	if lay > 1 && lay < 1000 {
		l.Bid = 1 / lay
	}
	ladder := backs
	if under {
		l.Odds = 0
		l.Ask = 0
		l.Bid = 0
		ladder = lays
		if lay > 1 && lay < 1000 {
			l.Odds = lay / (lay - 1)
			l.Ask = 1 - 1/lay
		}
		if back > 1.01 {
			l.Bid = 1 - 1/back
		}
	}
	for _, x := range ladder[:min(3, len(ladder))] {
		p := obj(x)
		odds, size := num(p["price"]), num(p["size"])
		if under {
			if odds <= 1 || odds >= 1000 {
				continue
			}
			size *= odds - 1
			odds = odds / (odds - 1)
		} else if odds <= 1.01 {
			continue
		}
		if size > 0 {
			l.Levels = append(l.Levels, domain.Level{Odds: odds, Stake: size})
		}
	}
	return l
}
func parseBetfair(f domain.Fixture, m, node Object, at time.Time) []domain.Quote {
	state := obj(node["state"])
	if node["isMarketDataDelayed"] != false || state["status"] != "OPEN" || boolean(state["inplay"]) {
		return nil
	}
	typ := str(obj(m["description"])["marketType"])
	key := map[string]string{"MATCH_ODDS": "match_winner", "HANDICAP": f.Sport + "_line", "COMBINED_TOTAL": f.Sport + "_total_points"}[typ]
	if typ == "TO_SCORE_A_TOUCHDOWN" && f.Sport == "nfl" {
		key = "nfl_player_touchdowns"
	}
	if key == "" {
		return nil
	}
	names := map[string]string{}
	for _, x := range arr(m["runners"]) {
		r := obj(x)
		names[str(r["selectionId"])] = str(r["runnerName"])
	}
	if typ == "MATCH_ODDS" && len(names) != 2 {
		return nil
	}
	sels := []auSelection{}
	out := []domain.Quote{}
	for _, x := range arr(node["runners"]) {
		r := obj(x)
		if obj(r["state"])["status"] != "ACTIVE" {
			continue
		}
		name := names[str(r["selectionId"])]
		ref := str(m["marketId"]) + "|" + str(r["selectionId"]) + "|" + str(r["handicap"])
		l := betfairLeg(r, ref, false, at)
		if typ == "TO_SCORE_A_TOUCHDOWN" {
			who := auWho(name)
			if who == "" {
				continue
			}
			q := total(f, key, who, .5, located(l, str(m["marketName"]), name), located(betfairLeg(r, ref+"|lay", true, at), str(m["marketName"]), name+" (lay)"), at)
			if pairOK(q) {
				out = append(out, q)
			}
			continue
		}
		var line *float64
		if typ == "HANDICAP" || typ == "COMBINED_TOTAL" {
			if r["handicap"] == nil {
				continue
			}
			line = domain.Ptr(num(r["handicap"]))
		}
		sels = append(sels, auSelection{name, located(l, str(m["marketName"]), name), line})
	}
	return append(out, auQuotes(f, key, "", 0, sels, at)...)
}
