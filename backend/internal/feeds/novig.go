package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"fmt"
	"net/url"
	"strings"
	"sync"
	"time"
)

type Novig struct {
	HTTP
	mu      sync.Mutex
	events  []any
	eventAt time.Time
	loading chan struct{}
}

// The event catalogue is identical for every league. Share a single read,
// including concurrent cold starts, without holding a lock across requests.
func (n *Novig) eventCatalog(ctx context.Context) ([]any, time.Time, error) {
	for {
		n.mu.Lock()
		if !n.eventAt.IsZero() && time.Since(n.eventAt) < time.Minute {
			es, at := n.events, n.eventAt
			n.mu.Unlock()
			return es, at, nil
		}
		if wait := n.loading; wait != nil {
			n.mu.Unlock()
			select {
			case <-ctx.Done():
				return nil, time.Time{}, ctx.Err()
			case <-wait:
				continue
			}
		}
		wait := make(chan struct{})
		n.loading = wait
		n.mu.Unlock()
		es, at, err := n.paged(ctx, "catalog/events?limit=200")
		n.mu.Lock()
		if err == nil {
			n.events, n.eventAt = es, at
		}
		n.loading = nil
		close(wait)
		n.mu.Unlock()
		return es, at, err
	}
}

func (*Novig) Name() string { return "novig" }
func (n *Novig) paged(ctx context.Context, path string) ([]any, time.Time, error) {
	var out []any
	var at time.Time
	for page := 0; page < 15; page++ {
		var body Object
		var err error
		at, err = n.get(ctx, "https://api.novig.com/v3/public/"+path, &body)
		if err != nil {
			return nil, at, err
		}
		items := arr(body["items"])
		for _, x := range items {
			obj(x)["_observed"] = at
		}
		out = append(out, items...)
		next := str(body["next"])
		if next == "" || len(items) == 0 {
			break
		}
		if page == 14 {
			return nil, at, fmt.Errorf("Novig pagination exhausted; refusing incomplete snapshot")
		}
		path = strings.Split(path, "&after=")[0] + "&after=" + url.QueryEscape(next)
	}
	return out, at, nil
}
func (n *Novig) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	if domain.IsSoccer(sport) {
		return n.fetchEPL(ctx, sport)
	}
	events, _, err := n.eventCatalog(ctx)
	if err != nil {
		return domain.Batch{}, err
	}
	// Do not enumerate thousands of markets for an empty in-window league.
	now := time.Now().UTC()
	present := false
	for _, x := range events {
		e := obj(x)
		start := time.UnixMilli(int64(num(e["startsTs"])))
		if e["league"] == strings.ToUpper(sport) && e["status"] == "OPEN_PREGAME" && start.After(now.Add(-domain.StartGrace)) && !start.After(now.Add(domain.Horizon(sport))) {
			present = true
			break
		}
	}
	if !present {
		return domain.Batch{Venue: n.Name(), Sport: sport, At: now}, nil
	}
	types := []string{"MONEY", "SPREAD", "TOTAL"}
	if sport == "nba" {
		// Present in the public NBA catalog, 2026-11-24. The old query
		// excluded these entirely, so their otherwise ordinary lines could
		// never reach the parser. Half moneylines have different tie rules.
		types = append(types, "SPREAD_1H", "TOTAL_1H")
	}
	family := sport
	if family == "ncaab" {
		family = "nba"
	}
	if family == "ncaaf" {
		family = "nfl"
	}
	for stat := range statRules.Novig[family] {
		types = append(types, stat)
	}
	markets, at, err := n.paged(ctx, "catalog/markets?league="+strings.ToUpper(sport)+"&marketType="+url.QueryEscape(strings.Join(types, ","))+"&eventStatus=OPEN_PREGAME&limit=5000")
	if err != nil {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: n.Name(), Sport: sport, At: at}
	fs := map[string]domain.Fixture{}
	nativeNames := map[string][2]string{}
	for _, x := range events {
		e := obj(x)
		if e["league"] != strings.ToUpper(sport) || e["status"] != "OPEN_PREGAME" {
			continue
		}
		parts := strings.SplitN(str(e["description"]), " @ ", 2)
		if len(parts) != 2 {
			continue
		}
		f, ok := fixture(sport, str(e["eventId"]), parts[0], parts[1], time.UnixMilli(int64(num(e["startsTs"]))))
		if ok && eligibleScheduled(f, at) {
			fs[f.ID] = f
			nativeNames[f.ID] = [2]string{parts[0], parts[1]}
			b.Fixtures = append(b.Fixtures, f)
		}
	}
	// College abbreviations are mapped only from this game's total description.
	short := map[string]map[string]string{}
	for _, x := range markets {
		m := obj(x)
		if m["marketType"] != "TOTAL" {
			continue
		}
		f, ok := fs[str(m["eventId"])]
		if !ok {
			continue
		}
		desc := str(m["description"])
		idx := strings.LastIndex(desc, " t")
		if idx < 0 {
			continue
		}
		parts := strings.SplitN(desc[:idx], " @ ", 2)
		if len(parts) != 2 {
			continue
		}
		ns := nativeNames[f.ID]
		short[f.ID] = map[string]string{parts[0]: identity.Resolve(sport, ns[0]), parts[1]: identity.Resolve(sport, ns[1])}
	}
	for _, x := range markets {
		m := obj(x)
		read, _ := m["_observed"].(time.Time)
		if read.IsZero() {
			read = at
		}
		if strings.ToUpper(str(m["status"])) != "OPEN" {
			continue
		}
		f, ok := fs[str(m["eventId"])]
		if !ok {
			continue
		}
		os := arr(m["outcomes"])
		if len(os) != 2 {
			continue
		}
		a, bb := obj(os[0]), obj(os[1])
		ba, bbid := obj(a["bid"]), obj(bb["bid"])
		pa, pb := num(ba["price"]), num(bbid["price"])
		l0, l1 := exchangeLeg("", pa, 1-pb, str(m["marketId"])+"|0"), exchangeLeg("", pb, 1-pa, str(m["marketId"])+"|1")
		if pb <= 0 {
			l0.Odds = 0
			l0.Ask = 0
		}
		if pa <= 0 {
			l1.Odds = 0
			l1.Ask = 0
		}
		if l0.Odds > 1 && num(bbid["qty"]) > 0 {
			l0.Levels = []domain.Level{{Odds: l0.Odds, Stake: num(bbid["qty"]) / 100 / l0.Odds}}
		}
		if l1.Odds > 1 && num(ba["qty"]) > 0 {
			l1.Levels = []domain.Level{{Odds: l1.Odds, Stake: num(ba["qty"]) / 100 / l1.Odds}}
		}
		resolve := func(name string) string {
			if c := short[f.ID][name]; c != "" {
				return c
			}
			if sport == "ncaab" || sport == "ncaaf" {
				return ""
			}
			return identity.Resolve(sport, name)
		}
		var q domain.Quote
		kind := str(m["marketType"])
		gameKind, period := kind, ""
		if sport == "nba" && (kind == "SPREAD_1H" || kind == "TOTAL_1H") {
			gameKind, period = strings.TrimSuffix(kind, "_1H"), "h1_"
		}
		switch gameKind {
		case "MONEY":
			ca, cb := resolve(str(a["name"])), resolve(str(bb["name"]))
			if ca == "" || cb == "" || ca == cb {
				continue
			}
			if ca != f.TeamA {
				l0, l1 = l1, l0
			}
			l0.Label = f.NameA
			l1.Label = f.NameB
			q = domain.Quote{Fixture: f.ID, Market: "match_winner", Legs: [3]domain.Leg{l0, l1}, EVEligible: true, Observed: read}
		case "SPREAD":
			name := str(a["name"])
			line, valid := point(name)
			if !valid {
				continue
			}
			team := resolve(strings.TrimSpace(trailing.ReplaceAllString(name, "")))
			q, ok = spread(f, sport+"_"+period+"line", team, line, l0, l1, read)
			if !ok {
				continue
			}
		case "TOTAL":
			if !strings.HasPrefix(lower(a["name"]), "over") || !strings.HasPrefix(lower(bb["name"]), "under") {
				continue
			}
			q = total(f, sport+"_"+period+"total_points", "", num(m["strike"]), l0, l1, read)
		default:
			stat := statRules.Novig[family][kind]
			tail := fmt.Sprintf(" %v %s", m["strike"], kind)
			desc := str(m["description"])
			if stat == "" || !strings.HasSuffix(desc, tail) || !strings.HasPrefix(lower(a["name"]), "over") || !strings.HasPrefix(lower(bb["name"]), "under") {
				continue
			}
			q = total(f, sport+"_"+stat, identity.Player(strings.TrimSuffix(desc, tail)), num(m["strike"]), l0, l1, read)
		}
		if pairOK(q) {
			b.Quotes = append(b.Quotes, q)
		}
	}
	return b, nil
}
