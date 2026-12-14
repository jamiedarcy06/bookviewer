package httpapi

import (
	"bookviewer/internal/consensus"
	"bookviewer/internal/domain"
	"bookviewer/internal/pointinspect"
	"math"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// ladderVenues are always probed for a ladder's rungs, beside the venues the
// inspected market itself had: the direct feeds and the books PickTheOdds /
// Unabated relay (a main line is quoted by most of them).
var ladderVenues = []string{
	"pinnacle", "circa", "bookmaker", "kalshi", "novig", "polymarket", "polymarket_us", "fourcasters", "prophetx", "unabated",
	"sportsbet", "tab", "tabtouch", "ladbrokes", "pointsbet", "unibet", "betr",
	"draftkings", "fanduel", "betmgm", "caesars", "fanatics", "bet365", "thescore", "hardrock", "rivers", "betparx",
	"ballybet", "bet99", "betano", "betjack", "betwayca", "courtside", "desertdiamond", "jazzsports", "leovegas",
	"onyxodds", "playnow", "pointsbetca", "prolineplus", "rebet", "stake", "virginbet", "wynn", "bovada", "heritage",
}

// mainLineCandidates is how many of the index's busiest rungs are rebuilt in
// full to find the one most books quoted two-way.
const mainLineCandidates = 3

// GET /api/inspect/main-line?fixture=&key=&subject=&line=&at=<epoch>&exclude=&start=<epoch>&sport=&venues=a,b
//
// The main line of a ladder at a past instant, rebuilt from the recording
// (user's call, 2026-11-19: the alt rung's order book beside its main line's,
// for the archive and mock-bet inspectors, as the live inspector's mainLine).
// fixture is the quotes' own fixture id (the recorded market id's first part).
// The rungs come from the segment filters (pointinspect.Ladder); the busiest
// few are rebuilt and the one with the most two-way books wins if it beats
// the inspected line itself.
func mainLinePoint(write func(http.ResponseWriter, *http.Request, int, any)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		j := pointJournal.Load()
		if j == nil {
			write(w, r, http.StatusServiceUnavailable, map[string]any{"error": "no recording directory configured"})
			return
		}
		q := r.URL.Query()
		fixture, key, subject, exclude := q.Get("fixture"), q.Get("key"), q.Get("subject"), q.Get("exclude")
		line, err1 := strconv.ParseFloat(q.Get("line"), 64)
		at, err2 := strconv.ParseFloat(q.Get("at"), 64)
		start, _ := strconv.ParseFloat(q.Get("start"), 64)
		if fixture == "" || key == "" || err1 != nil || err2 != nil || !(at > 0) || !domain.Finite(line) {
			write(w, r, http.StatusBadRequest, map[string]any{"error": "fixture, key, line and at are required"})
			return
		}
		_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(5 * time.Minute))
		venues := map[string]bool{}
		for _, v := range ladderVenues {
			venues[v] = true
		}
		for _, v := range strings.Split(q.Get("venues"), ",") {
			if v = strings.TrimSpace(v); v != "" && len(venues) < 200 {
				venues[v] = true
			}
		}
		names := make([]string, 0, len(venues))
		for v := range venues {
			names = append(names, v)
		}
		sort.Strings(names)
		rungs, unindexed, err := j.Ladder(fixture, key, subject, line, names, epochTime(at), pointinspect.LadderSpan)
		if err != nil {
			write(w, r, http.StatusInternalServerError, map[string]any{"error": err.Error()})
			return
		}
		stand := domain.Fixture{Sport: q.Get("sport")}
		if start > 0 {
			stand.Start = epochTime(start)
		}
		// The line itself and the busiest rungs, rebuilt in parallel.
		ids := []string{pointinspect.RungID(fixture, key, subject, line)}
		for i := 0; i < len(rungs) && i < mainLineCandidates; i++ {
			ids = append(ids, rungs[i].Market)
		}
		results := make([]pointinspect.Result, len(ids))
		errs := make([]error, len(ids))
		var wg sync.WaitGroup
		for i, id := range ids {
			wg.Add(1)
			go func(i int, id string) {
				defer wg.Done()
				results[i], errs[i] = inspectPoint(j, id, at, stand)
			}(i, id)
		}
		wg.Wait()
		own := 0
		if errs[0] == nil && results[0].Found {
			own, _ = twoWay(results[0].Detail.Market)
		}
		best, bestN, bestBal := -1, own, 0.0
		checked := []map[string]any{}
		for i := 1; i < len(ids); i++ {
			row := map[string]any{"line": rungs[i-1].Line, "venues": rungs[i-1].Venues}
			if errs[i] != nil || !results[i].Found {
				row["two_way"] = nil
				checked = append(checked, row)
				continue
			}
			n, bal := twoWay(results[i].Detail.Market)
			row["two_way"] = n
			checked = append(checked, row)
			if n > bestN || (best >= 0 && n == bestN && bal < bestBal) {
				best, bestN, bestBal = i, n, bal
			}
		}
		out := map[string]any{"own_two_way": own, "checked": checked, "rungs": len(rungs), "unindexed": unindexed}
		if best < 0 {
			out["none"] = "no other line was quoted two-way by more books"
			if len(rungs) == 0 {
				out["none"] = "no other line of this market in the recording's index around then"
			}
			write(w, r, http.StatusOK, out)
			return
		}
		res := results[best]
		f, ok := res.Detail.ByVenue[exclude]
		if !ok {
			f = res.Detail.Fair
		}
		if f.Sources == nil {
			f.Sources = []domain.Source{}
		}
		opps := res.Detail.Rows
		if opps == nil {
			opps = []domain.Opportunity{}
		}
		cons := consensus.Consensus(res.Detail.Market, exclude, epochTime(at), res.Config)
		out["main"] = map[string]any{"market": res.Detail.Market, "fair": f, "consensus": cons, "opportunities": opps,
			"two_way": bestN, "own_two_way": own, "at": epochTime(at), "line": math.Round(rungs[best-1].Line*2) / 2}
		write(w, r, http.StatusOK, out)
	}
}
