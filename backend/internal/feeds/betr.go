package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"net/url"
	"strings"
	"sync"
	"time"
)

type Betr struct {
	HTTP
	cards   cardCache
	mu      sync.Mutex
	groups  map[string]detail
	cursors map[string]int
}

func (*Betr) Name() string { return "betr" }

const betrRoot = "https://web20-api.bluebet.com.au/"

func (c *Betr) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	typ := "107"
	if auFamily(sport) == "football" {
		typ = "108"
	}
	if domain.IsSoccer(sport) {
		typ = "100"
	}
	var body Object
	at, err := c.get(ctx, betrRoot+"MasterCategory?EventTypeId="+typ+"&WithLevelledMarkets=true", &body)
	if err != nil {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: c.Name(), Sport: sport, At: at, Partial: true}
	for _, rx := range arr(body["MasterCategories"]) {
		for _, cx := range arr(obj(rx)["Categories"]) {
			cat := obj(cx)
			name := str(cat["CategoryName"])
			if !betrCategory(sport, name) {
				continue
			}
			for _, ex := range arr(cat["MasterEvents"]) {
				e := obj(ex)
				parts := strings.SplitN(str(e["MasterEventName"]), " @ ", 2)
				if domain.IsSoccer(sport) {
					a, bb, ok := eplTeams(str(e["MasterEventName"]))
					if ok {
						parts = []string{a, bb}
					}
				}
				if len(parts) != 2 {
					continue
				}
				f, ok := fixture(sport, str(e["MasterEventId"]), parts[0], parts[1], stamp(e["MinAdvertisedStartTime"]))
				if !ok || !eligibleScheduled(f, at) || boolean(e["IsLive"]) {
					continue
				}
				b.Fixtures = append(b.Fixtures, f)
			}
		}
	}
	limit, budget := 8, 30*time.Second
	if domain.IsSoccer(sport) {
		limit, budget = 18, 60*time.Second
	}
	detailCtx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	chosen := c.cards.chooseLimit(c.Name(), sport, b.Fixtures, limit, 2)
	attempted := 0
	defer func() { c.cards.finish(sport, len(chosen), 2, attempted) }()
	for _, f := range chosen {
		if detailCtx.Err() != nil {
			acquisitionWarning(&b, detailCtx.Err())
			break
		}
		attempted++
		var card Object
		read, err := c.get(detailCtx, betrRoot+"MasterEvent?MasterEventId="+url.QueryEscape(f.ID), &card)
		if err != nil {
			acquisitionWarning(&b, err)
			continue
		}
		qs := parseBetr(f, card, read)
		seen := map[string]bool{}
		for _, x := range arr(card["Events"]) {
			seen[str(obj(x)["EventId"])] = true
		}
		codes := []string{}
		for _, gx := range arr(card["GroupLinks"]) {
			code := str(obj(gx)["GroupTypeCode"])
			if code == "G56" && auFamily(sport) == "football" {
				continue
			}
			codes = append(codes, code)
		}
		gameKey := sport + ":" + f.ID
		c.mu.Lock()
		if c.groups == nil {
			c.groups = map[string]detail{}
			c.cursors = map[string]int{}
		}
		next := c.cursors[gameKey]
		groupLimit := 3
		if domain.IsSoccer(sport) {
			groupLimit = 1
		}
		if len(codes) > 0 {
			c.cursors[gameKey] = (next + min(groupLimit, len(codes))) % len(codes)
		}
		c.mu.Unlock()
		// Refresh bounded tabs per visit; soccer leaves room for every base card.
		// Cached tabs never acquire a new stamp.
		for i := 0; i < min(groupLimit, len(codes)); i++ {
			code := codes[(next+i)%len(codes)]
			var group Object
			groupAt, err := c.get(detailCtx, betrRoot+"MasterEvent?MasterEventId="+url.QueryEscape(f.ID)+"&GroupTypeCode="+url.QueryEscape(code), &group)
			if err != nil {
				acquisitionWarning(&b, err)
				continue
			}
			c.mu.Lock()
			c.groups[gameKey+":"+code] = detail{groupAt, arr(group["Events"])}
			c.mu.Unlock()
		}
		complete := true
		for _, code := range codes {
			c.mu.Lock()
			d := c.groups[gameKey+":"+code]
			c.mu.Unlock()
			if d.at.IsZero() || time.Since(d.at) > 5*time.Minute {
				complete = false
				continue
			}
			events := []any{}
			for _, x := range d.markets {
				id := str(obj(x)["EventId"])
				if !seen[id] {
					events = append(events, x)
					seen[id] = true
				}
			}
			qs = append(qs, parseBetr(f, Object{"Events": events}, d.at)...)
		}
		c.cards.put(sport, f, uniqueQuotes(qs), read, complete)
	}
	// Discard ended game's tab caches to keep indefinite runs bounded.
	alive := map[string]bool{}
	for _, f := range b.Fixtures {
		alive[sport+":"+f.ID] = true
	}
	c.mu.Lock()
	for game := range c.cursors {
		if strings.HasPrefix(game, sport+":") && !alive[game] {
			delete(c.cursors, game)
			for key := range c.groups {
				if strings.HasPrefix(key, game+":") {
					delete(c.groups, key)
				}
			}
		}
	}
	c.mu.Unlock()
	return c.cards.batchScheduled(b), nil
}
func betrCategory(sport, name string) bool {
	if domain.IsSoccer(sport) {
		return name == map[string]string{"epl": "English Premier League", "ucl": "UEFA Champions League", "laliga": "Spanish La Liga"}[sport]
	}
	if name == strings.ToUpper(sport) {
		return true
	}
	low := strings.ToLower(name)
	return (sport == "ncaab" || sport == "ncaaf") && strings.HasPrefix(name, "NCAA Division I") && !strings.Contains(low, "women") && !strings.Contains(low, "futures") && !strings.Contains(low, "outright")
}
func parseBetr(f domain.Fixture, card Object, at time.Time) []domain.Quote {
	out := []domain.Quote{}
	for _, x := range arr(card["Events"]) {
		m := obj(x)
		if m["IsOpenForBetting"] == false {
			continue
		}
		name := str(m["EventClass"])
		key, hint, n := auMarket(f, "betr", name)
		if strings.Contains(key, "_team_") {
			eventName := str(m["EventName"])
			i := strings.LastIndex(eventName, "(")
			if i >= 0 {
				pair := strings.SplitN(strings.TrimSuffix(eventName[i+1:], ")"), " @ ", 2)
				if len(pair) == 2 {
					if strings.HasPrefix(name, "Home") {
						hint = pair[1]
					} else if strings.HasPrefix(name, "Away") {
						hint = pair[0]
					}
				}
			}
		}
		sels := []auSelection{}
		for _, ox := range arr(m["Outcomes"]) {
			o := obj(ox)
			if o["IsOpenForBetting"] == false {
				continue
			}
			raw := str(o["OutcomeName"])
			label := raw
			if hit := auPlus.FindStringSubmatch(label); hit != nil && strings.TrimSpace(hit[1]) == "" {
				parts := strings.Split(str(o["GroupByHeader"]), " - ")
				if len(parts) > 1 {
					label = parts[len(parts)-1] + " " + label
				}
			}
			sels = append(sels, auSelection{Label: label, Leg: sgmRef(located(priceLeg(label, num(o["Price"])), name, raw), str(o["EventId"]), str(o["OutcomeId"]), str(o["FixedMarketId"]), str(o["Points"]), str(o["MarketTypeCode"]), str(o["BetDetailTypeCode"]))})
		}
		out = append(out, auQuotes(f, key, hint, n, sels, at)...)
	}
	return uniqueQuotes(out)
}
