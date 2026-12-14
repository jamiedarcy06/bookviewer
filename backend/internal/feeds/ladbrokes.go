package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"
)

type Ladbrokes struct {
	HTTP
	mu        sync.Mutex
	hash      string
	refreshed time.Time
	cards     cardCache
}

func (*Ladbrokes) Name() string { return "ladbrokes" }

func ladbrokesLeague(sport, name string) bool {
	// Live 2026-12-01: the men's basketball league was renamed from
	// "NCAA Men's" to "NCAA". Keep exact names so women's/futures never enter.
	if sport == "ncaab" {
		return name == "NCAA Men's" || name == "NCAA"
	}
	// Tennis: one league per tournament; the fixture gate keeps the tour
	// main draws (identity.TennisGame). Doubles leagues never resolve.
	if sport == "tennis" {
		return name != "" && !strings.Contains(strings.ToLower(name), "doubles")
	}
	return name != "" && name == map[string]string{"epl": "English Premier League", "ucl": "UEFA Champions League", "laliga": "Spanish La Liga", "nba": "NBA", "nfl": "NFL", "ncaaf": "NCAAF"}[sport]
}

const ladsHash = "f0ac8bacb623e9cf16de27e88c7a9114b7f7f6756cb0177f202aa442ae9ecc9d"

// ladsGraphQL is how the site's own client identifies itself to the router.
// Caught live 2026-11-27: without graphql-client-name (or Origin) every
// SportingCategoryScreen / SportingCompetitionScreen read is an EMPTY 200 --
// no errors body, so the old hash-refresh path never fired and the decoder
// reported a bare "EOF". SportingRegionScreen still answered either way.
var ladsGraphQL = map[string]string{"graphql-client-name": "sportsbook", "Origin": "https://www.ladbrokes.com.au", "Referer": "https://www.ladbrokes.com.au/", "Accept": "application/graphql-response+json, application/json"}

func (l *Ladbrokes) gql(ctx context.Context, params url.Values, out any) (time.Time, error) {
	h := l.HTTP
	h.Headers = map[string]string{}
	for k, v := range l.HTTP.Headers {
		h.Headers[k] = v
	}
	for k, v := range ladsGraphQL {
		h.Headers[k] = v
	}
	return h.get(ctx, "https://api.ladbrokes.com.au/gql/router?"+params.Encode(), out)
}

var ladsBundle = regexp.MustCompile(`"(/assets/vendor-graphql-ops-web-[\w-]+\.js)"`)
// The manifest went from "Op":"hash" to Op:`hash` (rolldown build, seen
// 2026-11-27); accept either quoting.
var ladsOperation = ladsOp("SportingCategoryScreen")

func ladsOp(name string) *regexp.Regexp {
	return regexp.MustCompile(`["']?` + name + `["']?\s*:\s*["'` + "`" + `]([0-9a-f]{64})["'` + "`" + `]`)
}

func (l *Ladbrokes) listing(ctx context.Context, sport string) (Object, time.Time, error) {
	if domain.IsSoccer(sport) {
		return l.listingEPL(ctx, sport)
	}
	category := "BASKETBALL"
	if auFamily(sport) == "football" {
		category = "AMERICAN_FOOTBALL"
	}
	if sport == "tennis" {
		category = "TENNIS"
	}
	vars, _ := json.Marshal(Object{"category": category, "statuses": []string{"OPEN", "LIVE"}, "excludeCategoryIds": []string{}, "includeUpcomingEvents": true, "upcomingEventsCount": 250, "upcomingEventsGroupBy": "LEAGUE", "upcomingEventsStatuses": []string{"OPEN"}, "futuresGroupBy": "LEAGUE"})
	for attempt := 0; attempt < 2; attempt++ {
		l.mu.Lock()
		hash := l.hash
		l.mu.Unlock()
		if hash == "" {
			hash = ladsHash
		}
		ext, _ := json.Marshal(Object{"persistedQuery": Object{"version": 1, "sha256Hash": hash}})
		params := url.Values{"operationName": {"SportingCategoryScreen"}, "variables": {string(vars)}, "extensions": {string(ext)}}
		var body Object
		at, err := l.gql(ctx, params, &body)
		if err != nil {
			return nil, at, err
		}
		if len(arr(body["errors"])) == 0 {
			if body["data"] == nil {
				return nil, at, fmt.Errorf("Ladbrokes missing GraphQL data")
			}
			return obj(body["data"]), at, nil
		}
		missing := false
		for _, x := range arr(body["errors"]) {
			e := obj(x)
			if e["message"] == "PersistedQueryNotFound" || obj(e["extensions"])["code"] == "PERSISTED_QUERY_NOT_FOUND" {
				missing = true
			}
		}
		if attempt != 0 || !missing {
			return nil, at, fmt.Errorf("Ladbrokes GraphQL failed")
		}
		if err = l.refresh(ctx); err != nil {
			return nil, at, err
		}
	}
	return nil, time.Time{}, fmt.Errorf("Ladbrokes query hash rejected")
}
func (l *Ladbrokes) refresh(ctx context.Context) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if time.Since(l.refreshed) < 5*time.Minute {
		return fmt.Errorf("Ladbrokes query hash refresh cooling down")
	}
	l.refreshed = time.Now()
	read := func(path string) (string, error) {
		req, err := http.NewRequestWithContext(ctx, "GET", path, nil)
		if err != nil {
			return "", err
		}
		raw, _, err := l.S.Do(ctx, req, "board", 0)
		return string(raw), err
	}
	page, err := read("https://www.ladbrokes.com.au/sports/tennis")
	if err != nil {
		return err
	}
	var path string
	for _, hit := range ladsBundle.FindAllStringSubmatch(page, -1) {
		if !strings.Contains(hit[1], "web-gaming-") {
			path = hit[1]
			break
		}
	}
	if path == "" {
		return fmt.Errorf("Ladbrokes operation manifest missing")
	}
	bundle, err := read("https://www.ladbrokes.com.au" + path)
	if err != nil {
		return err
	}
	hit := ladsOperation.FindStringSubmatch(bundle)
	if hit == nil {
		return fmt.Errorf("Ladbrokes operation missing from manifest")
	}
	l.hash = hit[1]
	return nil
}
func (l *Ladbrokes) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	body, at, err := l.listing(ctx, sport)
	if err != nil {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: l.Name(), Sport: sport, At: at, Partial: true}
	for _, lx := range arr(obj(obj(body["upcomingEvents"])["leagues"])["nodes"]) {
		lg := obj(lx)
		if !ladbrokesLeague(sport, str(lg["name"])) {
			continue
		}
		for _, ex := range arr(obj(lg["events"])["nodes"]) {
			e := obj(ex)
			if boolean(e["inPlay"]) || e["status"] == "LIVE" {
				continue
			}
			home, away := "", ""
			for _, tx := range arr(e["teams"]) {
				t := obj(tx)
				if t["locale"] == "HOME" {
					home = str(t["name"])
				} else if t["locale"] == "AWAY" {
					away = str(t["name"])
				}
			}
			f, ok := fixture(sport, strings.TrimPrefix(str(e["id"]), "SportingEvent:"), home, away, stamp(e["advertisedStart"]))
			if !ok || !eligible(f, at) {
				continue
			}
			b.Fixtures = append(b.Fixtures, f)
		}
	}
	limit, budget := 8, 30*time.Second
	if domain.IsSoccer(sport) || sport == "tennis" {
		limit, budget = 18, 60*time.Second
	}
	detailCtx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	chosen := l.cards.chooseLimit(l.Name(), sport, b.Fixtures, limit, 2)
	attempted := 0
	defer func() { l.cards.finish(sport, len(chosen), 2, attempted) }()
	for _, f := range chosen {
		if detailCtx.Err() != nil {
			acquisitionWarning(&b, detailCtx.Err())
			break
		}
		attempted++
		var card Object
		h := l.HTTP
		h.Headers = map[string]string{"Content-Type": "application/json"}
		read, err := h.get(detailCtx, "https://api.ladbrokes.com.au/v2/sport/EventCard?id="+url.QueryEscape(f.ID), &card)
		if err != nil {
			acquisitionWarning(&b, err)
			continue
		}
		l.cards.put(sport, f, parseLadbrokes(f, card, read), read, true)
	}
	return l.cards.batch(b), nil
}
func parseLadbrokes(f domain.Fixture, card Object, at time.Time) []domain.Quote {
	prices := map[string]float64{}
	for id, x := range obj(card["prices"]) {
		o := obj(obj(x)["odds"])
		if d := num(o["denominator"]); d > 0 {
			prices[strings.SplitN(id, ":", 2)[0]] = 1 + num(o["numerator"])/d
		}
	}
	out := []domain.Quote{}
	for _, x := range obj(card["markets"]) {
		m := obj(x)
		if m["visible"] == false || boolean(m["isSuspended"]) || boolean(m["suspended"]) {
			continue
		}
		name := str(m["name"])
		key, hint, n := auMarket(f, "ladbrokes", name)
		if key == "" {
			continue
		}
		if domain.IsSoccer(f.Sport) && strings.HasSuffix(key, "_line") {
			third := false
			for _, id := range arr(m["entrant_ids"]) {
				e := obj(obj(card["entrants"])[str(id)])
				if eplSide(f, str(e["name"])) == 2 {
					third = true
				}
			}
			if third {
				continue
			}
		}
		sels := []auSelection{}
		for _, id := range arr(m["entrant_ids"]) {
			e := obj(obj(card["entrants"])[str(id)])
			if e["visible"] == false || boolean(e["isSuspended"]) || boolean(e["suspended"]) {
				continue
			}
			label := str(e["name"])
			var line *float64
			if m["handicap"] != nil {
				v := num(m["handicap"])
				if strings.HasSuffix(key, "_line") {
					switch e["home_away"] {
					case "HOME":
						v = -v
					case "AWAY":
					default:
						continue
					}
				}
				line = domain.Ptr(v)
			}
			sels = append(sels, auSelection{label, sgmRef(located(priceLeg(label, prices[str(id)]), name, label), str(m["id"]), str(id)), line})
		}
		out = append(out, auQuotes(f, key, hint, n, sels, at)...)
	}
	return uniqueQuotes(out)
}
