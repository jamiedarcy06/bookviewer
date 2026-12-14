// sgm-probe loads one sport's Australian books (+ Pinnacle for fair prices)
// into a private engine, then prices same-game multis on every book at once
// (internal/sgm). It never touches the live server or its recordings.
//
//	go run ./cmd/sgm-probe -sport nba               # auto pairs, every game
//	go run ./cmd/sgm-probe -sport nba -game TOR      # games involving TOR
//	go run ./cmd/sgm-probe -legs mkt:side,mkt:side   # explicit legs (market ids from -list)
//	go run ./cmd/sgm-probe -list                     # list markets with ids
package main

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"bookviewer/internal/feeds"
	"bookviewer/internal/sgm"
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

func main() {
	sport := flag.String("sport", "nba", "sport")
	game := flag.String("game", "", "only games whose team codes contain this")
	legsFlag := flag.String("legs", "", "explicit legs: marketID:side,marketID:side,...")
	list := flag.Bool("list", false, "list markets and exit")
	passes := flag.Int("passes", 2, "board fetch passes (card rotation)")
	out := flag.String("out", "", "write every result as JSON here")
	flag.Parse()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Minute)
	defer cancel()

	e := engine.New(nil, fair.Default())
	cs := collectors(ctx)
	for pass := 0; pass < *passes; pass++ {
		var wg sync.WaitGroup
		var mu sync.Mutex
		for _, c := range cs {
			wg.Add(1)
			go func(c feeds.Collector) {
				defer wg.Done()
				b, err := c.Fetch(ctx, *sport)
				mu.Lock()
				defer mu.Unlock()
				if err != nil {
					fmt.Fprintf(os.Stderr, "%s: %v\n", c.Name(), err)
					return
				}
				if b.Venue == "" {
					b.Venue = c.Name()
				}
				if b.Sport == "" {
					b.Sport = *sport
				}
				if err := e.Apply(ctx, b); err != nil {
					fmt.Fprintf(os.Stderr, "%s apply: %v\n", c.Name(), err)
				}
				fmt.Fprintf(os.Stderr, "pass %d %-10s %4d quotes %v\n", pass+1, c.Name(), len(b.Quotes), b.Warnings)
			}(c)
		}
		wg.Wait()
	}
	nl, ne := sgm.Default.Size()
	fmt.Fprintf(os.Stderr, "registry: %d leg ids, %d event ids\n", nl, ne)

	now := time.Now()
	ms := e.Markets(now)
	if *list {
		sort.Slice(ms, func(i, j int) bool { return ms[i].ID < ms[j].ID })
		for _, m := range ms {
			fmt.Printf("%s %s-%s %-28s %-22s %s %d books\n", m.ID, m.Fixture.TeamA, m.Fixture.TeamB, m.Key, m.Subject, line(m.Line), len(m.Quotes))
		}
		return
	}
	p, err := sgm.New(ctx, e.Detail, sgm.Options{TABHeaders: feeds.TABHeaders(), TAB: tabSession})
	if err != nil {
		panic(err)
	}
	var combos []combo
	if *legsFlag != "" {
		c := combo{name: "explicit"}
		for _, s := range strings.Split(*legsFlag, ",") {
			id, side, _ := strings.Cut(s, ":")
			n, _ := strconv.Atoi(side)
			c.picks = append(c.picks, pk(id, n))
		}
		combos = append(combos, c)
	} else {
		combos = autoPairs(ms, *game)
	}
	all := []sgm.Result{}
	for _, c := range combos {
		r, err := p.Price(ctx, c.picks)
		if err != nil {
			fmt.Printf("\n## %s: %v\n", c.name, err)
			continue
		}
		all = append(all, r)
		report(c.name, r, c.exact)
	}
	if *out != "" {
		b, _ := json.MarshalIndent(all, "", " ")
		_ = os.WriteFile(*out, b, 0o644)
	}
}

func line(l *float64) string {
	if l == nil {
		return ""
	}
	return strconv.FormatFloat(*l, 'f', -1, 64)
}

func report(name string, r sgm.Result, exact func(sgm.Result) float64) {
	px := 0.0
	if exact != nil {
		px = exact(r)
	}
	fmt.Printf("\n## %s  (%s v %s)\n", name, r.Fixture.NameA, r.Fixture.NameB)
	for i, l := range r.Legs {
		fp := ""
		if l.FairProb > 0 {
			fp = fmt.Sprintf("fair %.3f (%.2f)", l.FairProb, 1/l.FairProb)
		}
		fmt.Printf("   leg %d: %-34s [%s] %s\n", i+1, l.Label, l.Key, fp)
	}
	if r.FairIndepOdds > 0 {
		fmt.Printf("   fair if independent: %.2f\n", r.FairIndepOdds)
	}
	if px > 0 {
		fmt.Printf("   EXACT fair (legs logically linked): p=%.3f -> %.2f\n", px, 1/px)
	}
	fmt.Printf("   %-10s %8s %-17s %8s %7s %8s  %s\n", "book", "sgm", "singles", "product", "ratio", "EVindep", "note")
	for _, b := range r.Books {
		singles := []string{}
		for _, s := range b.Singles {
			singles = append(singles, strconv.FormatFloat(s, 'f', 2, 64))
		}
		if b.Status != "ok" {
			fmt.Printf("   %-10s %8s %-17s %8s %7s %8s  %s %s\n", b.Venue, "-", strings.Join(singles, " x "), "", "", "", b.Status+":", trim(b.Error+" "+b.Note))
			continue
		}
		ev := ""
		if b.EVIndep != nil {
			ev = fmt.Sprintf("%+.1f%%", *b.EVIndep*100)
		}
		if px > 0 {
			ev += fmt.Sprintf(" | EXACT EV %+.1f%%", (b.Odds*px-1)*100)
		}
		fmt.Printf("   %-10s %8.2f %-17s %8.2f %7.3f %8s  %s\n", b.Venue, b.Odds, strings.Join(singles, " x "), b.Product, b.Ratio, ev, b.Note)
	}
}

func trim(s string) string {
	s = strings.TrimSpace(s)
	if len(s) > 110 {
		return s[:110] + "..."
	}
	return s
}

type combo struct {
	name  string
	picks []sgm.Pick
	// exact, when set, is the combination's true probability from its legs'
	// fairs (logically linked legs), so a book's SGM price has a real fair.
	exact func(r sgm.Result) float64
}

var auBooks = []string{"sportsbet", "ladbrokes", "pointsbet", "tab", "betr", "unibet", "tabtouch"}

func auCount(m domain.Market) int {
	n := 0
	for _, v := range auBooks {
		if _, ok := m.Quotes[v]; ok {
			n++
		}
	}
	return n
}

// mainOf picks, per game, the market of `key` (and subject) listed by the
// most Australian books (ties: the line closest to even money at Pinnacle,
// else any).
func mainOf(ms []domain.Market, fixture, key, subject string) (domain.Market, bool) {
	best, ok := domain.Market{}, false
	for _, m := range ms {
		if m.Fixture.ID != fixture || m.Key != key || (subject != "" && m.Subject != subject) {
			continue
		}
		if !ok || auCount(m) > auCount(best) {
			best, ok = m, true
		}
	}
	return best, ok && auCount(best) >= 2
}

// autoPairs builds a fixed set of correlated and unrelated two-leg pairs per
// game, each from the markets most Australian books list.
func autoPairs(ms []domain.Market, game string) []combo {
	byFix := map[string]domain.Fixture{}
	for _, m := range ms {
		byFix[m.Fixture.ID] = m.Fixture
	}
	ids := []string{}
	for id, f := range byFix {
		if game == "" || strings.Contains(f.TeamA+" "+f.TeamB, strings.ToUpper(game)) {
			ids = append(ids, id)
		}
	}
	sort.Slice(ids, func(i, j int) bool { return byFix[ids[i]].Start.Before(byFix[ids[j]].Start) })
	out := []combo{}
	for _, id := range ids {
		f := byFix[id]
		sp := f.Sport
		ml, okML := mainOf(ms, id, "match_winner", "")
		ln, okLn := mainOf(ms, id, sp+"_line", "")
		tot, okTot := mainOf(ms, id, sp+"_total_points", "")
		// Players: points markets ranked by how many AU books list them.
		pts := []domain.Market{}
		for _, m := range ms {
			if m.Fixture.ID == id && m.Key == sp+"_player_points" && auCount(m) >= 3 {
				pts = append(pts, m)
			}
		}
		sort.Slice(pts, func(i, j int) bool {
			if auCount(pts[i]) != auCount(pts[j]) {
				return auCount(pts[i]) > auCount(pts[j])
			}
			return pts[i].ID < pts[j].ID
		})
		// One points line per player: the one most books list.
		seen := map[string]bool{}
		players := []domain.Market{}
		for _, m := range pts {
			if !seen[m.Subject] {
				seen[m.Subject] = true
				players = append(players, m)
			}
		}
		tag := f.TeamA + "-" + f.TeamB + " "
		add := func(name string, legs ...sgm.Pick) { out = append(out, combo{name: tag + name, picks: legs}) }
		if okML && okLn {
			// A wins + A covers: heavily positively correlated.
			favSide := 0
			if ln.Line != nil && *ln.Line > 0 { // team A is the dog on this line
				favSide = 1
			}
			add("ML + same team covers line", pk(ml.ID, favSide), pk(ln.ID, favSide))
			// The favourite covering implies it wins: P = P(cover).
			out[len(out)-1].exact = func(r sgm.Result) float64 { return r.Legs[1].FairProb }
			add("ML + OTHER team covers line", pk(ml.ID, favSide), pk(ln.ID, 1-favSide))
			// Favourite wins by less than the line: P(win) - P(cover).
			out[len(out)-1].exact = func(r sgm.Result) float64 {
				if r.Legs[0].FairProb == 0 || r.Legs[1].FairProb == 0 {
					return 0
				}
				return r.Legs[0].FairProb - (1 - r.Legs[1].FairProb)
			}
		}
		if okML && okTot {
			add("ML(A) + Over", pk(ml.ID, 0), pk(tot.ID, 0))
			add("ML(B) + Under", pk(ml.ID, 1), pk(tot.ID, 1))
		}
		if okLn && okTot {
			add("line(A) + Over", pk(ln.ID, 0), pk(tot.ID, 0))
		}
		for i, pl := range players {
			if i >= 2 {
				break
			}
			if okTot {
				add(pl.Subject+" pts Over + game Over", pk(pl.ID, 0), pk(tot.ID, 0))
				add(pl.Subject+" pts Over + game Under", pk(pl.ID, 0), pk(tot.ID, 1))
			}
			if okML {
				add(pl.Subject+" pts Over + ML(A)", pk(pl.ID, 0), pk(ml.ID, 0))
				add(pl.Subject+" pts Over + ML(B)", pk(pl.ID, 0), pk(ml.ID, 1))
			}
			for _, stat := range []string{"rebounds", "assists"} {
				if o, ok := mainOf(ms, id, sp+"_player_"+stat, pl.Subject); ok {
					add(pl.Subject+" pts Over + "+stat+" Over", pk(pl.ID, 0), pk(o.ID, 0))
				}
			}
		}
		if len(players) >= 2 {
			add(players[0].Subject+" + "+players[1].Subject+" pts Over", pk(players[0].ID, 0), pk(players[1].ID, 0))
			add(players[0].Subject+" Over + "+players[1].Subject+" Under", pk(players[0].ID, 0), pk(players[1].ID, 1))
		}
	}
	return out
}

// tabSession is shared by the TAB board feed and the pricer's TAB lanes.
var tabSession = &feeds.TABSession{}

func collectors(ctx context.Context) []feeds.Collector {
	mk := func(gap time.Duration) *transport.Scheduler {
		return transport.New(ctx, gap, map[string]time.Duration{"depth": 5 * time.Second, "slugs": 2 * time.Second})
	}
	cs := []feeds.Collector{}
	{
		s := mk(500 * time.Millisecond)
		cs = append(cs, &feeds.Sportsbet{HTTP: feeds.HTTP{S: s, Headers: map[string]string{"Accept": "application/json", "apptoken": "cxp-desktop-web", "channel": "cxp", "Referer": "https://www.sportsbet.com.au/"}}})
	}
	cs = append(cs, &feeds.Ladbrokes{HTTP: feeds.HTTP{S: mk(time.Second)}})
	{
		s := mk(time.Second)
		if err := s.UseBrowserTLS(); err != nil {
			panic(err)
		}
		cs = append(cs, &feeds.PointsBet{HTTP: feeds.HTTP{S: s, Headers: map[string]string{"Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9", "Origin": "https://pointsbet.com.au", "Referer": "https://pointsbet.com.au/"}}})
	}
	{
		s := mk(time.Second)
		sess := tabSession // Chrome-earned Akamai session (feeds/tab_gate.go)
		if err := sess.Configure(s); err != nil {
			panic(err)
		}
		cs = append(cs, &feeds.TAB{HTTP: feeds.HTTP{S: s, Headers: feeds.TABHeaders()}, Session: sess})
	}
	{
		s := mk(time.Second)
		s.UseHTTP1()
		cs = append(cs, &feeds.Betr{HTTP: feeds.HTTP{S: s, Headers: map[string]string{"Accept": "application/json", "Content-Type": "application/json", "Origin": "https://www.betr.com.au", "Referer": "https://www.betr.com.au/"}}})
	}
	cs = append(cs, &feeds.Kambi{HTTP: feeds.HTTP{S: mk(time.Second)}, Venue: "unibet", Brand: "ubau"})
	cs = append(cs, &feeds.Kambi{HTTP: feeds.HTTP{S: mk(time.Second)}, Venue: "tabtouch", Brand: "rwwawa"})
	key := os.Getenv("PINNACLE_API_KEY")
	if key == "" {
		key = "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"
	}
	cs = append(cs, &feeds.Pinnacle{HTTP: feeds.HTTP{S: mk(time.Second)}, APIKey: key})
	return cs
}

func pk(id string, side int) sgm.Pick { return sgm.Pick{Market: id, Side: side} }
