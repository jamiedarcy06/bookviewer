package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"
)

//go:embed data/poly_players.json
var polyPlayerData []byte
var polyPlayers map[string]map[string][]any

func init() {
	if err := json.Unmarshal(polyPlayerData, &polyPlayers); err != nil {
		panic(err)
	}
}

type Polymarket struct {
	HTTP
	mu     sync.Mutex
	series map[string]string
}

func (*Polymarket) Name() string { return "polymarket" }
func (p *Polymarket) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	if domain.IsSoccer(sport) {
		return p.fetchEPL(ctx, sport)
	}
	if sport == "tennis" {
		return p.fetchTennis(ctx)
	}
	p.mu.Lock()
	if p.series == nil {
		p.series = map[string]string{}
	}
	id := p.series[sport]
	p.mu.Unlock()
	if id == "" {
		year := time.Now().UTC().Year()
		roll := 8
		if sport == "ncaaf" {
			roll = 3
		}
		if int(time.Now().UTC().Month()) < roll {
			year--
		}
		slug := fmt.Sprintf("%s-%d", sport, year)
		if sport == "ncaaf" {
			slug = fmt.Sprintf("cfb-%d", year)
		}
		if sport == "ncaab" {
			slug = "ncaa-cbb"
		}
		var ss []any
		_, err := p.get(ctx, "https://gamma-api.polymarket.com/series?slug="+slug+"&limit=5", &ss)
		if err != nil {
			return domain.Batch{}, err
		}
		for _, x := range ss {
			m := obj(x)
			if m["slug"] == slug {
				id = str(m["id"])
			}
		}
		if id == "" {
			return domain.Batch{}, fmt.Errorf("season series not found for %s", sport)
		}
		p.mu.Lock()
		p.series[sport] = id
		p.mu.Unlock()
	}
	var events []any
	var at time.Time
	for page := 0; page < 200; page++ {
		var items []any
		var err error
		params := url.Values{"series_id": {id}, "closed": {"false"}, "active": {"true"}, "limit": {"20"}, "offset": {fmt.Sprint(page * 20)}, "end_date_min": {time.Now().UTC().Add(-12 * time.Hour).Format(time.RFC3339)}, "end_date_max": {time.Now().UTC().Add(72 * time.Hour).Format(time.RFC3339)}}
		at, err = p.get(ctx, "https://gamma-api.polymarket.com/events?"+params.Encode(), &items)
		if err != nil {
			return domain.Batch{}, err
		}
		for _, x := range items {
			obj(x)["_observed"] = at
		}
		events = append(events, items...)
		if len(items) < 20 {
			break
		}
		if page == 199 {
			return domain.Batch{}, fmt.Errorf("Polymarket event pagination exhausted; refusing incomplete snapshot")
		}
	}
	b := domain.Batch{Venue: p.Name(), Sport: sport, At: at}
	for _, x := range events {
		e := obj(x)
		var ml Object
		for _, mx := range arr(e["markets"]) {
			m := obj(mx)
			if m["sportsMarketType"] == "moneyline" {
				ml = m
				break
			}
		}
		if ml == nil {
			continue
		}
		names := jsonArray(ml["outcomes"])
		if len(names) != 2 {
			continue
		}
		start := stamp(ml["gameStartTime"])
		if start.IsZero() {
			start = stamp(e["startDate"])
		}
		f, ok := fixture(sport, str(e["id"]), str(names[0]), str(names[1]), start)
		if !ok || !eligibleScheduled(f, at) {
			continue
		}
		b.Fixtures = append(b.Fixtures, f)
		read, _ := e["_observed"].(time.Time)
		b.Quotes = append(b.Quotes, parsePolymarket(f, arr(e["markets"]), read)...)
		if sport == "nfl" {
			for _, suffix := range []string{"-player-props"} {
				var siblings []any
				read, err := p.get(ctx, "https://gamma-api.polymarket.com/events?slug="+url.QueryEscape(str(e["slug"])+suffix), &siblings)
				if err == nil {
					for _, sx := range siblings {
						b.Quotes = append(b.Quotes, parsePolymarket(f, arr(obj(sx)["markets"]), read)...)
					}
				}
			}
		}
	}
	b.At = time.Now().UTC()
	return b, nil
}
func jsonArray(v any) []any {
	if s, ok := v.(string); ok {
		var a []any
		_ = json.Unmarshal([]byte(s), &a)
		return a
	}
	return arr(v)
}

var teamTotalQuestion = regexp.MustCompile(`^(.+?) (?:1H |2H )?Team Total: O/U`)

func parsePolymarket(f domain.Fixture, markets []any, at time.Time) []domain.Quote {
	out := []domain.Quote{}
	for _, x := range markets {
		m := obj(x)
		if !boolean(m["active"]) || boolean(m["closed"]) || boolean(m["archived"]) {
			continue
		}
		names, tokens := jsonArray(m["outcomes"]), jsonArray(m["clobTokenIds"])
		if len(names) != 2 || len(tokens) != 2 {
			continue
		}
		bid, ask := num(m["bestBid"]), num(m["bestAsk"])
		if bid <= 0 || ask <= 0 || ask-bid >= .9 {
			continue
		}
		a, bb := exchangeLeg(str(names[0]), bid, ask, str(tokens[0])), exchangeLeg(str(names[1]), 1-ask, 1-bid, str(tokens[1]))
		typ := str(m["sportsMarketType"])
		line := num(m["line"])
		key := ""
		subject := ""
		prefix := f.Sport + "_"
		var q domain.Quote
		var ok bool
		switch typ {
		case "moneyline":
			ca, cb := identity.Resolve(f.Sport, str(names[0])), identity.Resolve(f.Sport, str(names[1]))
			if ca == "" || cb == "" || ca == cb {
				continue
			}
			if ca != f.TeamA {
				a, bb = bb, a
			}
			a.Label = f.NameA
			bb.Label = f.NameB
			q = domain.Quote{Fixture: f.ID, Market: "match_winner", Legs: [3]domain.Leg{a, bb}, EVEligible: true, Observed: at}
		case "spreads":
			q, ok = spread(f, prefix+"line", str(names[0]), line, a, bb, at)
			if !ok {
				continue
			}
		case "totals":
			if !strings.EqualFold(str(names[0]), "Over") {
				continue
			}
			q = total(f, prefix+"total_points", "", line, a, bb, at)
		default:
			spec := polyPlayers[f.Sport][typ]
			if len(spec) == 2 {
				if strings.Contains(str(spec[0]), "first_") {
					continue
				}
				key = prefix + str(spec[0])
				question := str(m["question"])
				subject, _, ok = strings.Cut(question, ":")
				if !ok {
					hit := regexp.MustCompile(`^Will (.+?) score`).FindStringSubmatch(question)
					if hit == nil {
						continue
					}
					subject = hit[1]
				}
				subject = identity.Player(subject)
				if spec[1] != nil {
					line = num(spec[1])
				}
				first := strings.ToLower(str(names[0]))
				if first != "yes" && first != "over" {
					continue
				}
				q = total(f, key, subject, line, a, bb, at)
			} else {
				period := ""
				switch {
				case strings.HasPrefix(typ, "first_half_"):
					period = "h1_"
				case strings.HasPrefix(typ, "first_quarter_"):
					period = "q1_"
				case strings.HasPrefix(typ, "second_half_"):
					period = "h2_"
				}
				if period == "" || f.Sport == "ncaab" && period == "q1_" {
					if period == "" {
						noteUnmapped("polymarket", f.Sport, typ, str(m["question"]))
					}
					continue
				}
				if strings.HasSuffix(typ, "spreads") {
					q, ok = spread(f, prefix+period+"line", str(names[0]), line, a, bb, at)
					if !ok {
						continue
					}
				} else if strings.HasSuffix(typ, "totals") && strings.EqualFold(str(names[0]), "Over") {
					q = total(f, prefix+period+"total_points", "", line, a, bb, at)
				} else {
					continue
				}
			}
		}
		if pairOK(q) {
			out = append(out, q)
		}
	}
	return out
}
