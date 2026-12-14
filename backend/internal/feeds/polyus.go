package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/focus"
	"bookviewer/internal/identity"
	"bookviewer/internal/transport"
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

//go:embed data/polyus.json
var polyRules []byte
var polyMap struct {
	Basketball map[string][2]string `json:"basketball"`
	Football   map[string][2]string `json:"football"`
	Players    map[string]string    `json:"players"`
}

func init() {
	if err := json.Unmarshal(polyRules, &polyMap); err != nil {
		panic(err)
	}
}

type detail struct {
	at      time.Time
	markets []any
}
type PolyUS struct {
	HTTP
	mu    sync.Mutex
	cache map[string]detail
}

func (*PolyUS) Name() string { return "polymarket_us" }

var polyLeagues = map[string]string{"epl": "epl", "ucl": "ucl", "laliga": "lal", "nba": "nba", "nfl": "nfl", "ncaab": "cbb", "ncaaf": "cfb"}

func polyTeam(sport string, t Object) string {
	for _, key := range []string{"name", "alias"} {
		if code := identity.Resolve(sport, str(t[key])); code != "" {
			return code
		}
	}
	return ""
}
func polySides(m Object) (Object, Object, bool) {
	var a, b Object
	for _, x := range arr(m["marketSides"]) {
		s := obj(x)
		if s["long"] == true {
			if a != nil {
				return nil, nil, false
			}
			a = s
		} else if s["long"] == false {
			if b != nil {
				return nil, nil, false
			}
			b = s
		}
	}
	return a, b, a != nil && b != nil
}
func polyFixture(sport string, e Object) (domain.Fixture, bool) {
	if domain.IsSoccer(sport) {
		a, b, ok := eplTeams(str(e["title"]))
		if !ok {
			return domain.Fixture{}, false
		}
		f, ok := fixture(sport, str(e["slug"]), a, b, stamp(e["startTime"]))
		f.Live = boolean(e["live"])
		return f, ok
	}
	for _, x := range arr(e["markets"]) {
		m := obj(x)
		if !strings.HasSuffix(str(m["sportsMarketType"]), "_full_game_winner") {
			continue
		}
		a, b, ok := polySides(m)
		if !ok {
			continue
		}
		ca, cb := polyTeam(sport, obj(a["team"])), polyTeam(sport, obj(b["team"]))
		f, ok := fixture(sport, str(e["slug"]), ca, cb, stamp(e["startTime"]))
		f.Live = boolean(e["live"])
		return f, ok
	}
	return domain.Fixture{}, false
}
func (p *PolyUS) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	var listing []any
	var fetched time.Time
	for page := 0; page < 6; page++ {
		var body Object
		at, err := p.get(ctx, fmt.Sprintf("https://gateway.polymarket.us/v2/leagues/%s/events?limit=100&offset=%d", polyLeagues[sport], page*100), &body)
		if err != nil {
			return domain.Batch{}, err
		}
		fetched = at
		events := arr(body["events"])
		listing = append(listing, events...)
		if len(events) < 100 {
			break
		}
		last := stamp(obj(events[len(events)-1])["startTime"])
		if last.After(at.Add(domain.Horizon(sport))) {
			break
		}
	}
	b := domain.Batch{Venue: p.Name(), Sport: sport, At: fetched}
	entries := map[string]Object{}
	fs := map[string]domain.Fixture{}
	for _, x := range listing {
		e := obj(x)
		if !boolean(e["active"]) || boolean(e["closed"]) || boolean(e["archived"]) {
			continue
		}
		f, ok := polyFixture(sport, e)
		if !ok || !eligibleScheduled(f, fetched) {
			continue
		}
		entries[f.ID] = e
		fs[f.ID] = f
		b.Fixtures = append(b.Fixtures, f)
		b.Quotes = append(b.Quotes, parsePolyUS(f, arr(e["markets"]), fetched, true)...)
	}
	p.mu.Lock()
	if p.cache == nil {
		p.cache = map[string]detail{}
	}
	cached := map[string]detail{}
	for id := range fs {
		cached[id] = p.cache[id]
	}
	p.mu.Unlock()
	ids := make([]string, 0, len(fs))
	for id := range fs {
		ids = append(ids, id)
	}
	// Focused games (+EV here, or open in the inspector) first, on their own
	// budget, once their detail is focus.MinAge old (CF caches it 30s anyway).
	levels := map[string]focus.Level{}
	for id, f := range fs {
		levels[id] = focus.Default.Fixture(p.Name(), f, fetched)
	}
	sort.Slice(ids, func(i, j int) bool {
		if levels[ids[i]] != levels[ids[j]] {
			return levels[ids[i]] > levels[ids[j]]
		}
		a, bb := cached[ids[i]], cached[ids[j]]
		if a.at.IsZero() != bb.at.IsZero() {
			return a.at.IsZero()
		}
		if a.at.Equal(bb.at) {
			return fs[ids[i]].Start.Before(fs[ids[j]].Start)
		}
		return a.at.Before(bb.at)
	})
	budget, focusBudget := 6, 2
	for _, id := range ids {
		d := cached[id]
		focused := false
		if l := levels[id]; l > focus.None && focusBudget > 0 {
			if !d.at.IsZero() && fetched.Sub(d.at) < max(focus.MinAge(l), 15*time.Second) {
				continue
			}
			focused = true
		} else {
			if budget == 0 {
				break
			}
			if !d.at.IsZero() && fetched.Sub(d.at) < 30*time.Second {
				continue
			}
		}
		var body Object
		at, err := p.get(ctx, "https://gateway.polymarket.us/v1/events/slug/"+url.PathEscape(id), &body)
		if err != nil {
			break
		}
		d = detail{at, arr(obj(body["event"])["markets"])}
		cached[id] = d
		p.mu.Lock()
		p.cache[id] = d
		p.mu.Unlock()
		if focused {
			focusBudget--
		} else {
			budget--
		}
	}
	for id, d := range cached {
		if d.at.IsZero() || fetched.Sub(d.at) > 5*time.Minute {
			continue
		}
		b.Quotes = append(b.Quotes, parsePolyUS(fs[id], d.markets, d.at, false)...)
	}
	// Delivery completes after fetches; individual quote timestamps remain their own.
	b.At = time.Now().UTC()
	return b, nil
}

var milestone = regexp.MustCompile(`^(.+?) (\d+)\+ `)

func parsePolyUS(f domain.Fixture, markets []any, at time.Time, mlOnly bool) []domain.Quote {
	if domain.IsSoccer(f.Sport) {
		qs := parseEPLPoly(f, markets, at, true)
		out := qs[:0]
		for _, q := range qs {
			if (q.Market == f.Sport+"_result") == mlOnly {
				out = append(out, q)
			}
		}
		return out
	}
	out := []domain.Quote{}
	rules := polyMap.Basketball
	if f.Sport == "nfl" || f.Sport == "ncaaf" {
		rules = polyMap.Football
	}
	for _, x := range markets {
		m := obj(x)
		if str(m["status"]) != "MARKET_STATUS_OPEN" || !boolean(m["active"]) || boolean(m["closed"]) || boolean(m["archived"]) {
			continue
		}
		smt := str(m["sportsMarketType"])
		isML := strings.HasSuffix(smt, "_full_game_winner")
		if isML != mlOnly {
			continue
		}
		a, b, ok := polySides(m)
		if !ok {
			continue
		}
		bid, ask := num(obj(m["bestBidQuote"])["value"]), num(obj(m["bestAskQuote"])["value"])
		ref := str(m["slug"])
		l0 := exchangeLeg("", bid, ask, ref+"|long")
		l1 := exchangeLeg("", 1-ask, 1-bid, ref+"|short")
		if ask <= 0 {
			l1.Bid = 0
		}
		if bid <= 0 {
			l1.Ask = 0
			l1.Odds = 0
		}
		var q domain.Quote
		if isML {
			ca, cb := polyTeam(f.Sport, obj(a["team"])), polyTeam(f.Sport, obj(b["team"]))
			if ca == "" || cb == "" || ca == cb {
				continue
			}
			legs := [3]domain.Leg{l0, l1}
			if ca != f.TeamA {
				legs = [3]domain.Leg{l1, l0}
			}
			legs[0].Label = f.NameA
			legs[1].Label = f.NameB
			q = domain.Quote{Fixture: f.ID, Market: "match_winner", Legs: legs, EVEligible: true, Observed: at}
		} else if stat := polyMap.Players[smt]; stat != "" {
			hit := milestone.FindStringSubmatch(str(m["title"]))
			if hit == nil || num(hit[2]) != num(m["line"]) {
				continue
			}
			q = total(f, f.Sport+"_"+stat, identity.Player(hit[1]), num(m["line"])-.5, l0, l1, at)
		} else {
			spec, ok := rules[smt]
			if !ok {
				noteUnmapped("polymarket_us", f.Sport, smt, str(m["title"]))
				continue
			}
			key := f.Sport + "_" + spec[0]
			// Basketball quarter spreads/totals and 1H team totals were
			// checked against the native rules on 2026-11-24. Q4 excludes
			// overtime; college basketball has no quarters.
			if f.Sport == "ncaab" && ncaabQuarter.MatchString(key) {
				continue
			}
			line := num(m["line"])
			switch spec[1] {
			case "spread":
				own, valid := point(str(a["description"]))
				opp, valid2 := point(str(b["description"]))
				if !valid || !valid2 || !sameLine(own, -opp) {
					continue
				}
				q, ok = spread(f, key, polyTeam(f.Sport, obj(a["team"])), own, l0, l1, at)
				if !ok {
					continue
				}
			case "total", "team_ou", "yes_ou", "team_yes_ou":
				want := "Over"
				other := "Under"
				if strings.Contains(spec[1], "yes") {
					want, other = "Yes", "No"
				}
				if a["description"] != want || b["description"] != other || m["line"] == nil {
					continue
				}
				subject := ""
				if strings.HasPrefix(spec[1], "team") {
					subject = polyTeam(f.Sport, obj(a["team"]))
					if subject == "" {
						continue
					}
				}
				q = total(f, key, subject, line, l0, l1, at)
			case "yesno":
				if a["description"] != "Yes" || b["description"] != "No" || line != .5 {
					continue
				}
				l0.Label = "Yes"
				l1.Label = "No"
				q = domain.Quote{Fixture: f.ID, Market: key, Line: domain.Ptr(.5), Legs: [3]domain.Leg{l0, l1}, EVEligible: false, Observed: at}
			default:
				continue
			}
		}
		if pairOK(q) {
			out = append(out, q)
		}
	}
	return out
}

// PolyUSRefs prices nothing: it finds the Poly US markets of the given
// canonical fixtures (same teams, start within tol) and returns their quotes
// re-keyed to those fixtures, only so a caller can learn each market's slug
// for depth reads when the board price arrives through a relay without one
// (PickTheOdds). One listing read plus one detail read per matched event.
func PolyUSRefs(ctx context.Context, s *transport.Scheduler, sport string, want []domain.Fixture) ([]domain.Quote, error) {
	p := &PolyUS{HTTP: HTTP{S: s}}
	var body Object
	if _, err := p.S.JSON(ctx, fmt.Sprintf("https://gateway.polymarket.us/v2/leagues/%s/events?limit=100&offset=0", polyLeagues[sport]), nil, "slugs", 0, &body); err != nil {
		return nil, err
	}
	tol := 3 * time.Hour
	if sport == "ncaaf" {
		tol = 30 * time.Hour
	}
	out := []domain.Quote{}
	for _, x := range arr(body["events"]) {
		e := obj(x)
		f, ok := polyFixture(sport, e)
		if !ok {
			continue
		}
		for _, w := range want {
			if w.Sport != sport || w.TeamA != f.TeamA || w.TeamB != f.TeamB || w.Start.Sub(f.Start).Abs() > tol {
				continue
			}
			var d Object
			at, err := p.S.JSON(ctx, "https://gateway.polymarket.us/v1/events/slug/"+url.PathEscape(str(e["slug"])), nil, "slugs", 0, &d)
			if err != nil {
				return out, err
			}
			markets := arr(obj(d["event"])["markets"])
			out = append(out, parsePolyUS(w, markets, at, true)...)
			out = append(out, parsePolyUS(w, markets, at, false)...)
			break
		}
	}
	return out, nil
}
