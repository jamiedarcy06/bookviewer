// epl-check audits real normalized feeds without starting another collector,
// recording writer, browser, or authenticated streaming identity.
package main

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/feeds"
	"bookviewer/internal/identity"
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"math"
	"os"
	"strings"
	"time"
)

func main() {
	sport := flag.String("sport", "epl", "league: epl, ucl, laliga or tennis (tennis: pool = Pinnacle's board, prices checked against Pinnacle)")
	venue := flag.String("venue", "pinnacle", "one existing native feed")
	out := flag.String("out", "", "optional normalized snapshot file")
	card := flag.String("card", "", "inspect market headings of one known source fixture")
	passes := flag.Int("passes", 1, "fetch this many times (rotating venues load more groups each pass), auditing the union")
	flag.Parse()
	raw, _ := os.ReadFile("../.env")
	if len(raw) == 0 {
		raw, _ = os.ReadFile(".env")
	}
	for _, line := range strings.Split(string(raw), "\n") {
		k, v, ok := strings.Cut(strings.TrimSpace(line), "=")
		if ok && !strings.HasPrefix(k, "#") && os.Getenv(k) == "" {
			os.Setenv(k, strings.Trim(v, "\"'\r "))
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 900*time.Second)
	defer cancel()
	s := transport.New(ctx, 2*time.Second, nil)
	s.MaxResponseBytes = 256 << 20
	h := feeds.HTTP{S: s}
	var c feeds.Collector
	switch *venue {
	case "pinnacle":
		key := os.Getenv("PINNACLE_API_KEY")
		if key == "" {
			key = "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"
		}
		c = &feeds.Pinnacle{HTTP: h, APIKey: key}
	case "kalshi":
		c = &feeds.Kalshi{HTTP: h}
	case "polymarket":
		c = &feeds.Polymarket{HTTP: h}
	case "polymarket_us":
		c = &feeds.PolyUS{HTTP: h}
	case "novig":
		c = &feeds.Novig{HTTP: h}
	case "fourcasters":
		c = &feeds.Fourcasters{HTTP: h, APIKey: os.Getenv("FOURCASTERS_API_KEY")}
	case "unabated":
		c = &feeds.Unabated{HTTP: h}
	case "ladbrokes":
		h.Headers = map[string]string{"Content-Type": "application/json"}
		c = &feeds.Ladbrokes{HTTP: h}
	case "pointsbet":
		if err := s.UseBrowserTLS(); err != nil {
			panic(err)
		}
		h.Headers = map[string]string{"Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9", "Origin": "https://pointsbet.com.au", "Referer": "https://pointsbet.com.au/"}
		c = &feeds.PointsBet{HTTP: h}
	case "tab":
		sess := &feeds.TABSession{} // Chrome-earned Akamai session (feeds/tab_gate.go)
		if err := sess.Configure(s); err != nil {
			panic(err)
		}
		h.Headers = feeds.TABHeaders()
		c = &feeds.TAB{HTTP: h, Session: sess}
	case "sportsbet":
		h.Headers = map[string]string{"Accept": "application/json", "apptoken": "cxp-desktop-web", "channel": "cxp", "Referer": "https://www.sportsbet.com.au/"}
		c = &feeds.Sportsbet{HTTP: h}
	case "unibet":
		c = &feeds.Kambi{HTTP: h, Venue: "unibet", Brand: "ubau"}
	case "tabtouch":
		c = &feeds.Kambi{HTTP: h, Venue: "tabtouch", Brand: "rwwawa"}
	case "betr":
		s.UseHTTP1()
		h.Headers = map[string]string{"Accept": "application/json", "Content-Type": "application/json", "Origin": "https://www.betr.com.au", "Referer": "https://www.betr.com.au/"}
		c = &feeds.Betr{HTTP: h}
	case "betfair":
		c = &feeds.Betfair{HTTP: h, AppKey: os.Getenv("BETFAIR_APP_KEY"), Username: os.Getenv("BETFAIR_USERNAME"), Password: os.Getenv("BETFAIR_PASSWORD")}
	default:
		panic("unsupported audit venue")
	}
	if *card != "" {
		u := ""
		switch *venue {
		case "sportsbet":
			u = "https://www.sportsbet.com.au/apigw/sportsbook-sports/Sportsbook/Sports/Events/" + *card + "/SportsCardOrResultedEvent?displayWinnersPriceMkt=true&includeLiveMarketGroupings=true&includeFirstMarketGroupingDetails=true&includeCollection=true&fallbackToResults=false"
		case "pointsbet":
			u = "https://api.au.pointsbet.com/api/mes/v3/events/" + *card
		case "ladbrokes":
			u = "https://api.ladbrokes.com.au/v2/sport/EventCard?id=" + *card
		default:
			panic("unsupported card audit")
		}
		var body feeds.Object
		at, e := s.JSON(ctx, u, h.Headers, "board", 0, &body)
		if e != nil {
			panic(e)
		}
		data, _ := json.Marshal(body)
		if *out != "" {
			os.WriteFile(*out, data, 0600)
		}
		names := map[string]bool{}
		var walk func(any)
		walk = func(v any) {
			switch x := v.(type) {
			case map[string]any:
				for _, k := range []string{"name", "eventClass"} {
					if n, ok := x[k].(string); ok && (x["selections"] != nil || x["outcomes"] != nil || x["entrant_ids"] != nil || x["marketList"] != nil || k == "eventClass") {
						names[n] = true
					}
				}
				for _, v := range x {
					walk(v)
				}
			case []any:
				for _, v := range x {
					walk(v)
				}
			}
		}
		walk(body)
		b, _ := json.Marshal(map[string]any{"at": at, "headings": names})
		fmt.Println(string(b))
		return
	}
	var ref map[string]domain.Quote
	if *sport == "tennis" {
		// Off-season / no tour draw: the pool is Pinnacle's whole board, every
		// pair admitted, and each quote is checked against Pinnacle's price.
		key := os.Getenv("PINNACLE_API_KEY")
		if key == "" {
			key = "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"
		}
		pin := &feeds.Pinnacle{HTTP: h, APIKey: key}
		names, e := feeds.PinnacleTennisNames(ctx, pin)
		if e != nil {
			panic(e)
		}
		identity.SetTennisAuditPool(names)
		pb, e := pin.Fetch(ctx, "tennis")
		if e != nil {
			panic(e)
		}
		ref = tennisRef(pb)
	}
	b, err := c.Fetch(ctx, *sport)
	if err != nil {
		fmt.Println(*venue, "ERROR", err)
		os.Exit(1)
	}
	for i := 1; i < *passes; i++ {
		time.Sleep(5 * time.Second)
		more, e := c.Fetch(ctx, *sport)
		if e != nil {
			fmt.Fprintln(os.Stderr, "pass", i, e)
			continue
		}
		seenF := map[string]bool{}
		for _, f := range b.Fixtures {
			seenF[f.ID] = true
		}
		for _, f := range more.Fixtures {
			if !seenF[f.ID] {
				b.Fixtures = append(b.Fixtures, f)
			}
		}
		byID := map[string]int{}
		for i, q := range b.Quotes {
			byID[q.Identity()] = i
		}
		for _, q := range more.Quotes {
			if j, ok := byID[q.Identity()]; ok {
				b.Quotes[j] = q
			} else {
				b.Quotes = append(b.Quotes, q)
			}
		}
	}
	if *out != "" {
		raw, _ := json.Marshal(b)
		if e := os.WriteFile(*out, raw, 0600); e != nil {
			panic(e)
		}
	}
	fs := map[string]domain.Fixture{}
	pairs := map[string]string{}
	issues := []string{}
	kinds := map[string]int{}
	for _, f := range b.Fixtures {
		fs[f.ID] = f
		key := f.TeamA + ":" + f.TeamB + ":" + f.Start.Format("2006-01-02")
		if old := pairs[key]; old != "" && old != f.ID {
			issues = append(issues, "duplicate fixture "+key)
		}
		pairs[key] = f.ID
	}
	for _, q := range b.Quotes {
		if e := q.Validate(); e != nil {
			issues = append(issues, e.Error())
		}
		f, ok := fs[q.Fixture]
		if !ok {
			issues = append(issues, "orphan quote "+q.Fixture)
		}
		kinds[q.Market]++
		if domain.OutcomeCount(q.Market) == 3 && (q.Legs[0].Label != f.NameA || q.Legs[1].Label != f.NameB || q.Legs[2].Label != "Draw") {
			issues = append(issues, "result orientation "+q.Fixture)
		}
		if q.Line != nil && q.EVEligible && math.Abs(math.Abs(*q.Line-math.Round(*q.Line))-.5) > 1e-8 {
			issues = append(issues, "push/split line EV enabled")
		}
	}
	if ref != nil {
		issues = append(issues, tennisCompare(b, ref)...)
	}
	var unmapped []string
	for _, m := range feeds.UnmappedMarkets() {
		if m.Sport == *sport {
			unmapped = append(unmapped, m.Market)
		}
	}
	report := map[string]any{"unmapped": unmapped, "venue": *venue, "fixtures": len(fs), "quotes": len(b.Quotes), "markets": kinds, "issues": issues, "unresolved": map[string]any{"epl": feeds.EPLUnresolvedNames(), "laliga": feeds.LaLigaUnresolvedNames(), "ucl": feeds.UCLUnresolvedNames(), "tennis": feeds.TennisUnresolvedNames()}, "warnings": b.Warnings, "at": b.At}
	data, _ := json.Marshal(report)
	fmt.Println(string(data))
	if len(issues) > 0 {
		os.Exit(2)
	}
}

type tennisKey struct{ a, b, market, subject, line string }

func tennisQuoteKey(fs map[string]domain.Fixture, q domain.Quote) (tennisKey, bool) {
	f, ok := fs[q.Fixture]
	if !ok {
		return tennisKey{}, false
	}
	line := ""
	if q.Line != nil {
		line = fmt.Sprintf("%.2f", *q.Line)
	}
	return tennisKey{f.TeamA, f.TeamB, q.Market, q.Subject, line}, true
}

var tennisRefKeys = map[tennisKey]domain.Quote{}

func tennisRef(b domain.Batch) map[string]domain.Quote {
	fs := map[string]domain.Fixture{}
	for _, f := range b.Fixtures {
		fs[f.ID] = f
	}
	out := map[string]domain.Quote{}
	for _, q := range b.Quotes {
		if k, ok := tennisQuoteKey(fs, q); ok {
			tennisRefKeys[k] = q
			out[q.Identity()] = q
		}
	}
	return out
}

// tennisCompare flags a two-way whose no-vig price is >15pp off Pinnacle's
// for the same pair/market/subject/line: a flipped side or a mislabelled
// market. Also counts how many venue fixtures Pinnacle has.
func tennisCompare(b domain.Batch, _ map[string]domain.Quote) []string {
	fs := map[string]domain.Fixture{}
	for _, f := range b.Fixtures {
		fs[f.ID] = f
	}
	var issues []string
	checked, matched := 0, map[string]bool{}
	for _, q := range b.Quotes {
		k, ok := tennisQuoteKey(fs, q)
		if !ok {
			continue
		}
		r, ok := tennisRefKeys[k]
		if !ok {
			continue
		}
		matched[q.Fixture] = true
		p, ok1 := noVig(q)
		rp, ok2 := noVig(r)
		if !ok1 || !ok2 {
			continue
		}
		checked++
		if math.Abs(p-rp) > .15 {
			issues = append(issues, fmt.Sprintf("price off Pinnacle: %s %s %s %s %q %.2f vs %.2f", fs[q.Fixture].NameA, fs[q.Fixture].NameB, q.Market, k.line, q.Legs[0].Label, p, rp))
		}
	}
	fmt.Fprintf(os.Stderr, "tennis: %d/%d fixtures on Pinnacle, %d two-ways price-checked\n", len(matched), len(fs), checked)
	return issues
}

func noVig(q domain.Quote) (float64, bool) {
	a, b := q.Legs[0].Odds, q.Legs[1].Odds
	if a <= 1 || b <= 1 {
		return 0, false
	}
	return (1 / a) / (1/a + 1/b), true
}
