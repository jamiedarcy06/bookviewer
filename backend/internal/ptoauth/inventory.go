package ptoauth

import (
	"bookviewer/internal/domain"

	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

type FixtureInventory struct {
	League         string   `json:"league"`
	ID             string   `json:"id"`
	Match          string   `json:"match"`
	Start          int64    `json:"start"`
	Categories     []string `json:"categories"`
	PropCategories int      `json:"prop_categories"`
}
type LeagueInventory struct {
	League            string `json:"league"`
	Games             int    `json:"games"`
	PropSubscriptions int    `json:"prop_subscriptions"`
	AllSubscriptions  int    `json:"all_subscriptions"`
}
type InventoryResult struct {
	From              time.Time          `json:"from"`
	Until             time.Time          `json:"until"`
	Leagues           []LeagueInventory  `json:"leagues"`
	Fixtures          []FixtureInventory `json:"fixtures"`
	PropSubscriptions int                `json:"prop_subscriptions"`
	AllSubscriptions  int                `json:"all_subscriptions"`
	PropSockets40     int                `json:"prop_sockets_at_40"`
	AllSockets40      int                `json:"all_sockets_at_40"`
	PropSockets32     int                `json:"prop_sockets_at_32"`
	AllSockets32      int                `json:"all_sockets_at_32"`
	Requests          int                `json:"requests"`
}

// CoverageSchema discovers supported broad scopes without guessing wildcard
// values or sending invalid subscription requests. This is metadata only.
func (s *Signer) CoverageSchema(ctx context.Context, state *NativeState, ticket string) (map[string]json.RawMessage, error) {
	query := `query CoverageSchema {
 schema: __schema {queryType {name fields {name args {name defaultValue type {...TypeRef}} type {...TypeRef}}}}
 legacy: __type(name:"InputBetCacheSubscriptionRequestType") {name inputFields {name defaultValue type {...TypeRef}}}
 filters: __type(name:"InputFilterBaseRequestType") {name inputFields {name defaultValue type {...TypeRef}}}
 types: __type(name:"BetMarketTypeEnumTypeTwo") {enumValues {name}}
 }
 fragment TypeRef on __Type {kind name ofType {kind name ofType {kind name ofType {kind name}}}}`
	return s.readGraphQL(ctx, state, ticket, map[string]any{"operationName": "CoverageSchema", "query": query})
}

func (s *Signer) CoverageTypes(ctx context.Context, state *NativeState, ticket string, names []string) (map[string]json.RawMessage, error) {
	if len(names) == 0 || len(names) > 12 {
		return nil, errors.New("inspect 1-12 schema types at a time")
	}
	defs, fields := []string{}, []string{}
	vars := map[string]any{}
	for i, name := range names {
		key := fmt.Sprintf("t%d", i)
		defs = append(defs, "$"+key+":String!")
		vars[key] = name
		fields = append(fields, key+`:__type(name:$`+key+`) {name description fields {name description args {name defaultValue type {...TR}} type {...TR}} inputFields {name description defaultValue type {...TR}} enumValues {name description}}`)
	}
	q := "query CoverageTypes(" + strings.Join(defs, ",") + "){" + strings.Join(fields, " ") + `} fragment TR on __Type {kind name ofType {kind name ofType {kind name ofType {kind name}}}}`
	return s.readGraphQL(ctx, state, ticket, map[string]any{"operationName": "CoverageTypes", "query": q, "variables": vars})
}

// SubscriptionSchema inspects request scopes before attempting any wildcard
// or bulk subscription. Disabled introspection is an error, never bypassed.
func (s *Signer) SubscriptionSchema(ctx context.Context, state *NativeState, ticket string) (map[string]json.RawMessage, error) {
	query := `query SubscriptionInputSchema {
 deltas: __type(name:"InputBetCacheDeltasRequestType") {name inputFields {name type {kind name ofType {kind name ofType {kind name ofType {kind name}}}}}}
 legacy: __type(name:"InputBetCacheSubscriptionRequestType") {name inputFields {name type {kind name ofType {kind name ofType {kind name ofType {kind name}}}}}}
 subscriptions: __schema {subscriptionType {name fields {name args {name type {kind name ofType {kind name ofType {kind name}}}}}}}
}`
	return s.readGraphQL(ctx, state, ticket, map[string]any{"operationName": "SubscriptionInputSchema", "query": query})
}

var graphQLClient = &http.Client{Timeout: 20 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}

// graphQLSend is replaced only by tests.
var graphQLSend = func(r *http.Request) (*http.Response, error) { return graphQLClient.Do(r) }

func (s *Signer) readGraphQL(ctx context.Context, state *NativeState, ticket string, request any) (map[string]json.RawMessage, error) {
	checked, e := ParseTicket(ticket, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond))
	if e != nil {
		return nil, e
	}
	if checked.Metadata.Expires.Before(time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond + 90*time.Second)) {
		return nil, errors.New("ticket nearly expired; no request sent")
	}
	_, ip, e := priorTicket(ticket, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond))
	if e != nil {
		return nil, e
	}
	proof, e := s.NativeProof(ctx, "POST", "https://api.picktheodds.app/graphql", ip, state)
	if e != nil {
		return nil, e
	}
	b, e := json.Marshal(request)
	if e != nil {
		return nil, e
	}
	req, e := http.NewRequestWithContext(ctx, "POST", "https://api.picktheodds.app/graphql", bytes.NewReader(b))
	if e != nil {
		return nil, e
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", state.UserAgent())
	req.Header.Set("Origin", "https://picktheodds.app")
	req.Header.Set("X-PTO-Auth", proof)
	req.Header.Set("X-Session-Ticket", ticket)
	req.AddCookie(&http.Cookie{Name: "pto_dk", Value: s.Thumbprint()})
	response, e := graphQLSend(req)
	if e != nil {
		return nil, &Transient{Message: "signed catalogue request got no response", Err: e}
	}
	defer response.Body.Close()
	if OriginUnanswered(response.StatusCode) {
		return nil, &Transient{Message: fmt.Sprintf("catalogue HTTP %d: origin unreachable", response.StatusCode)}
	}
	b, e = io.ReadAll(io.LimitReader(response.Body, 8*1024*1024+1))
	if e != nil || len(b) > 8*1024*1024 {
		return nil, errors.New("invalid catalogue response")
	}
	var payload struct {
		Data   map[string]json.RawMessage `json:"data"`
		Errors json.RawMessage            `json:"errors"`
		Error  string                     `json:"error"`
		Code   string                     `json:"code"`
	}
	if json.Unmarshal(b, &payload) != nil {
		return nil, fmt.Errorf("catalogue HTTP %d returned non-JSON; stopped", response.StatusCode)
	}
	if response.StatusCode != 200 || payload.Error != "" || payload.Code != "" {
		return nil, fmt.Errorf("catalogue HTTP %d: %s %s; stopped", response.StatusCode, safeServerText(payload.Code), safeServerText(payload.Error))
	}
	if len(payload.Errors) > 0 && string(payload.Errors) != "null" && string(payload.Errors) != "[]" {
		return nil, fmt.Errorf("catalogue GraphQL error: %s; stopped", safeGraphQLErrors(payload.Errors))
	}
	if payload.Data == nil {
		return nil, errors.New("catalogue response contained no data")
	}
	return payload.Data, nil
}

// SocketInventory reads upcoming fixtures and their actually priced categories
// in the same horizon as the collector (domain.Horizon). It never opens subscriptions.
func (s *Signer) SocketInventory(ctx context.Context, state *NativeState, ticket string) (InventoryResult, error) {
	return socketInventory(ctx, func(request any) (map[string]json.RawMessage, error) {
		return s.readGraphQL(ctx, state, ticket, request)
	}, time.Now().UTC())
}

func socketInventory(ctx context.Context, read func(any) (map[string]json.RawMessage, error), now time.Time) (InventoryResult, error) {
	r := InventoryResult{From: now, Until: now.Add(domain.Horizon("nba"))}
	query := `query GetGamesWithRequest($request: InputGameRequestType) {
 nba: games(league:NBA,request:$request) {... on BasketballGameType {id startDateTime isCompleted isCancelled awayTeam {name city} homeTeam {name city}}}
 nfl: games(league:NFL,request:$request) {... on FootballGameType {id startDateTime isCompleted isCancelled awayTeam {name city} homeTeam {name city}}}
}`
	r.Requests++
	data, e := read(map[string]any{"operationName": "GetGamesWithRequest", "query": query, "variables": map[string]any{"request": map[string]any{"afterDateTime": now.Unix(), "beforeDateTime": r.Until.Unix(), "orderBy": "ASC", "take": 100}}})
	if e != nil {
		return r, e
	}
	for _, league := range []string{"NBA", "NFL"} {
		var games []struct {
			ID        string                      `json:"id"`
			Start     int64                       `json:"startDateTime"`
			Completed bool                        `json:"isCompleted"`
			Cancelled bool                        `json:"isCancelled"`
			Away      struct{ Name, City string } `json:"awayTeam"`
			Home      struct{ Name, City string } `json:"homeTeam"`
		}
		if json.Unmarshal(data[strings.ToLower(league)], &games) != nil {
			return r, errors.New("invalid fixture list")
		}
		if len(games) >= 100 {
			return r, errors.New("fixture list may be truncated; refusing an incomplete count")
		}
		for _, g := range games {
			if g.Completed || g.Cancelled || g.Start < now.Unix() || g.Start > r.Until.Unix() {
				continue
			}
			r.Fixtures = append(r.Fixtures, FixtureInventory{League: league, ID: g.ID, Match: strings.TrimSpace(g.Away.City+" "+g.Away.Name) + " @ " + strings.TrimSpace(g.Home.City+" "+g.Home.Name), Start: g.Start})
		}
	}
	for start := 0; start < len(r.Fixtures); start += 10 {
		end := start + 10
		if end > len(r.Fixtures) {
			end = len(r.Fixtures)
		}
		definitions, fields := []string{}, []string{}
		variables := map[string]any{}
		for i := start; i < end; i++ {
			name := fmt.Sprintf("g%d", i-start)
			definitions = append(definitions, "$"+name+": Guid!")
			fields = append(fields, fmt.Sprintf("%s: betCacheCategories(league:%s,gameId:$%s)", name, r.Fixtures[i].League, name))
			variables[name] = r.Fixtures[i].ID
		}
		q := "query GetBetCacheCategories(" + strings.Join(definitions, ",") + "){" + strings.Join(fields, "\n") + "}"
		// Pace metadata requests; cancellation can interrupt the wait.
		timer := time.NewTimer(time.Second)
		select {
		case <-ctx.Done():
			timer.Stop()
			return r, ctx.Err()
		case <-timer.C:
		}
		r.Requests++
		d, e := read(map[string]any{"operationName": "GetBetCacheCategories", "query": q, "variables": variables})
		if e != nil {
			return r, e
		}
		for i := start; i < end; i++ {
			var cats []string
			if json.Unmarshal(d[fmt.Sprintf("g%d", i-start)], &cats) != nil {
				return r, errors.New("invalid category list")
			}
			seen := map[string]bool{}
			for _, cat := range cats {
				if seen[cat] {
					continue
				}
				seen[cat] = true
				r.Fixtures[i].Categories = append(r.Fixtures[i].Categories, cat)
				if strings.HasPrefix(cat, "PLAYER_PROP_") {
					r.Fixtures[i].PropCategories++
				}
			}
		}
	}
	for _, league := range []string{"NBA", "NFL"} {
		row := LeagueInventory{League: league}
		for _, f := range r.Fixtures {
			if f.League == league {
				row.Games++
				row.PropSubscriptions += f.PropCategories
				row.AllSubscriptions += len(f.Categories)
			}
		}
		r.Leagues = append(r.Leagues, row)
		r.PropSubscriptions += row.PropSubscriptions
		r.AllSubscriptions += row.AllSubscriptions
	}
	r.PropSockets40 = (r.PropSubscriptions + 39) / 40
	r.AllSockets40 = (r.AllSubscriptions + 39) / 40
	r.PropSockets32 = (r.PropSubscriptions + 31) / 32
	r.AllSockets32 = (r.AllSubscriptions + 31) / 32
	return r, nil
}
