package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/focus"
	"bookviewer/internal/identity"
	"bookviewer/internal/sgm"
	"context"
	"fmt"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

type Sportsbet struct {
	HTTP
	mu        sync.Mutex
	groups    map[string]sbGroup
	lastFetch map[string]time.Time // per sport: sizes the rotation to the cycle
	cards     cardCache
}

// sbGroup is one market grouping's last good read (at, markets) and the last
// attempt, failed or not (tried), so a failing group goes to the back.
type sbGroup struct {
	at      time.Time
	tried   time.Time
	markets []any
	empty   bool      // last good read parsed to no quote we use
	seen    time.Time // first listed on a card: an unread group ages from here
}

// NBA cards advertise market headings, but most groups require a separate
// read for prices. Skip unsupported groups before requesting them. Cover up
// to 16 NBA cards, and put half/quarter groups before player ladders; their
// ordinary two-minute cadence leaves the following sweep free for props.
// Inspector/+EV focus has its own bounded allowance.
//
// Publish listing, inline card and group reads as they finish. Returning only
// after a whole 60s sweep made even a fetched quarter price wait a minute on
// the board (2026-11-24). Every progress update is partial and retains its real
// read time; the final batch alone can withdraw a completed card's prices.
// The 96-group / 60s budget retains the venue's shared 500ms pacing. Known
// empty groups are rechecked slowly, and all cached prices expire at 5 min.
//
// The route's pacing is shared by every sport, so on a full slate (NBA +
// NFL Sunday + EPL, 2026-11-29) the reads can't keep every group under 5 min.
// Far games (starting beyond sbNearWindow, which covers the 4h bet window)
// wait sbFarMinAge between group reads, and the rotation ranks groups by how
// overdue they are against their own cadence. Before this, far games' quarter
// groups always went ahead of props, so the props of games tipping in 10 min
// (Bulls @ Pacers "Player Points") went past 5 min and dropped off the board.
const (
	sbFocusGroups  = 8
	sbMinGroups    = 4
	sbMaxGroups    = 96
	sbRotateTarget = 150 * time.Second
	sbGroupMinAge  = time.Minute
	sbEmptyMinAge  = 15 * time.Minute
	sbGroupMaxAge  = 5 * time.Minute
	sbNearWindow   = 6 * time.Hour
	sbFarMinAge    = 4 * time.Minute
)

// sbNear: the game starts within sbNearWindow (or has no start time).
func sbNear(f domain.Fixture, now time.Time) bool {
	return f.Start.IsZero() || f.Start.Sub(now) <= sbNearWindow
}

func (*Sportsbet) Name() string { return "sportsbet" }

var sbComp = map[string]string{"epl": "English Premier League", "ucl": "UEFA Champions League", "laliga": "Spanish La Liga", "nba": "NBA", "nfl": "NFL", "ncaab": "Featured NCAAB Men Matches", "ncaaf": "College Football"}

const sbRoot = "https://www.sportsbet.com.au/apigw/sportsbook-sports/Sportsbook/Sports/Events"

// sbEmptyWindow: Sportsbet's Events listing answers a date window holding no
// events with HTTP 404 {"message":"404 - \"\"","code":"ERR_BAD_REQUEST"}, not
// []. Checked live 2026-11-11: the "now-24h..now, includeLiveEvents" imminent
// read 404'd on every poll with no NBA game near tip-off (an hourly false
// alert), and widening the same request to now+24h returned 200. Only that
// gateway body counts as empty; any other 404 is still a failure.
func sbEmptyWindow(err error) bool {
	if err == nil {
		return false
	}
	e := err.Error()
	return strings.Contains(e, "HTTP 404:") && strings.Contains(e, "ERR_BAD_REQUEST")
}

func (s *Sportsbet) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	return s.FetchWithProgress(ctx, sport, nil)
}

func (s *Sportsbet) FetchWithProgress(ctx context.Context, sport string, publish func(domain.Batch) error) (domain.Batch, error) {
	id := 16
	if sport == "nfl" || sport == "ncaaf" {
		id = 17
	}
	if domain.IsSoccer(sport) {
		id = 29
	}
	if sport == "tennis" {
		id = 13
	}
	zone, _ := time.LoadLocation("Australia/Sydney")
	now := time.Now().In(zone)
	params := url.Values{"sportsId": {fmt.Sprint(id)}, "fromDate": {now.Format("2006-01-02T15:04:05")}, "toDate": {now.Add(domain.Horizon(sport)).Format("2006-01-02T15:04:05")}, "primaryMarketOnly": {"true"}, "numEventsPerClass": {"500"}, "detailsLevel": {"O"}}
	if domain.IsSoccer(sport) {
		params.Set("competitionId", map[string]string{"epl": "718", "ucl": "727", "laliga": "1029"}[sport])
	}
	var events []any
	at, err := s.get(ctx, sbRoot+"?"+params.Encode(), &events)
	if sbEmptyWindow(err) {
		events, at, err = nil, time.Now(), nil
	}
	if err != nil {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: s.Name(), Sport: sport, At: at, Partial: true}
	// Sportsbet moves imminent games out of upcoming before BIR starts.
	// Its live listing includes that pre-match gap; never require strictly
	// live events here, and still reject hasBIRStarted below.
	params.Set("fromDate", now.Add(-24*time.Hour).Format("2006-01-02T15:04:05"))
	params.Set("toDate", now.Format("2006-01-02T15:04:05"))
	params.Set("includeLiveEvents", "true")
	var imminent []any
	if _, err := s.get(ctx, sbRoot+"?"+params.Encode(), &imminent); err != nil && !sbEmptyWindow(err) {
		acquisitionWarning(&b, fmt.Errorf("imminent listing: %w", err))
	} else {
		events = append(events, imminent...)
	}
	fs := []domain.Fixture{}
	seen := map[string]bool{}
	for _, x := range events {
		e := obj(x)
		// Tennis: one competition per tournament; the fixture gate keeps the
		// tour main draws (identity.TennisGame).
		if (sport != "tennis" && e["competitionName"] != sbComp[sport]) || boolean(e["hasBIRStarted"]) {
			continue
		}
		f, ok := fixture(sport, str(e["id"]), str(e["participant1"]), str(e["participant2"]), time.Unix(int64(num(e["startTime"])), 0))
		if !ok || !eligible(f, at) {
			continue
		}
		if seen[f.ID] {
			continue
		}
		seen[f.ID] = true
		fs = append(fs, f)
		b.Fixtures = append(b.Fixtures, f)
		b.Quotes = append(b.Quotes, sgmHarvest("sportsbet", f, parseSportsbet(f, []any{e["primaryMarket"]}, at))...)
	}
	if publish != nil {
		if err := publish(b); err != nil {
			return b, err
		}
	}
	// Bound detail latency under shared pacing/cooldowns; listing quotes survive.
	detailCtx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	// Useful groups share one paced rotation budget across the chosen slate.
	limit := 8
	if domain.IsSoccer(sport) {
		limit = 18
	}
	if sport == "nba" || sport == "tennis" {
		limit = 16
	} // Cover an entire NBA slate on the first visit.
	chosen := s.cards.chooseLimit(s.Name(), sport, fs, limit, 2)
	s.mu.Lock()
	if s.lastFetch == nil {
		s.lastFetch = map[string]time.Time{}
	}
	period := 50 * time.Second // the usual cycle; first fetch of a sport
	if prev := s.lastFetch[sport]; !prev.IsZero() {
		period = min(max(time.Since(prev), 20*time.Second), 2*time.Minute)
	}
	s.lastFetch[sport] = time.Now()
	s.mu.Unlock()
	attempted := 0
	defer func() { s.cards.finish(sport, len(chosen), 2, attempted) }()
	// Phase 1: every chosen card (inline groups + the list of remote ones).
	type sbCand struct {
		card  int
		id    string
		g     Object
		d     sbGroup
		qs    []domain.Quote // parsed from d, nil if expired or not parsed yet
		level focus.Level
		game  bool // a half/quarter group; load before player ladders
		near  bool // the game starts within sbNearWindow; ranks first
		q1    bool
		early bool // already read while discovering this card
	}
	type sbCard struct {
		f    domain.Fixture
		read time.Time
		qs   []domain.Quote
	}
	cards := []sbCard{}
	cands := []sbCand{}
	for _, f := range chosen {
		if detailCtx.Err() != nil {
			acquisitionWarning(&b, detailCtx.Err())
			break
		}
		attempted++
		var card Object
		read, err := s.get(detailCtx, sbRoot+"/"+f.ID+"/SportsCardOrResultedEvent?displayWinnersPriceMkt=true&includeLiveMarketGroupings=true&includeFirstMarketGroupingDetails=true&includeCollection=true&fallbackToResults=false", &card)
		if err != nil {
			acquisitionWarning(&b, fmt.Errorf("card %s: %w", f.ID, err))
			continue
		}
		if _, ok := card["marketGrouping"].([]any); !ok {
			acquisitionWarning(&b, fmt.Errorf("card %s: missing marketGrouping", f.ID))
			continue
		}
		c := sbCard{f: f, read: read, qs: []domain.Quote{}}
		sgm.Default.PutEvent("sportsbet", f, str(card["classExternalId"])+"|"+str(card["competitionExternalId"])+"|"+str(card["externalId"]), read)
		s.mu.Lock()
		if s.groups == nil {
			s.groups = map[string]sbGroup{}
		}
		for _, gx := range arr(card["marketGrouping"]) {
			g := obj(gx)
			ms := arr(g["marketList"])
			// Cards advertise every group's headings without selections. Skip
			// known unsupported groups before spending a request, and count a
			// group as inline only when ALL its markets have selections. A
			// preview or an empty selections array is not the full ladder.
			inline, useful, game, q1 := len(ms) > 0, len(ms) == 0 || domain.IsSoccer(sport), false, false
			for _, mx := range ms {
				m := obj(mx)
				if len(arr(m["selections"])) == 0 {
					inline = false
				}
				if key, _, _, _ := sbMarket(f, str(m["name"])); key != "" {
					useful = true
					if sport == "nba" && !strings.Contains(key, "_player_") && (strings.Contains(key, "_q") || strings.Contains(key, "_h1_")) {
						game = true
						q1 = q1 || key == "nba_q1_line" || key == "nba_q1_total_points"
					}
				}
			}
			if !useful {
				continue
			}
			if inline {
				c.qs = append(c.qs, parseSportsbet(f, ms, read)...)
			} else {
				id := sport + ":" + f.ID + ":" + str(g["id"])
				if d := s.groups[id]; d.seen.IsZero() {
					d.seen = time.Now()
					s.groups[id] = d
				}
				cands = append(cands, sbCand{card: len(cards), id: id, g: g, d: s.groups[id], game: game, near: sbNear(f, time.Now()), q1: q1})
			}
		}
		s.mu.Unlock()
		if publish != nil && len(c.qs) > 0 {
			update := domain.Batch{Venue: s.Name(), Sport: sport, At: time.Now().UTC(), Partial: true, Fixtures: []domain.Fixture{f}, Quotes: sgmHarvest(s.Name(), f, uniqueQuotes(c.qs))}
			if err := publish(update); err != nil {
				return b, err
			}
		}
		// Do not make the first game's Q1 wait for all other cards. One
		// due Q1 group per card is read/published during discovery, keeping
		// cold-start latency to a card + its group rather than the slate.
		for i := range cands {
			candidate := &cands[i]
			lastRead := candidate.d.at
			if candidate.d.tried.After(lastRead) {
				lastRead = candidate.d.tried
			}
			qAge := 2 * time.Minute
			if !candidate.near {
				qAge = sbFarMinAge
			}
			if candidate.card != len(cards) || !candidate.q1 || (!lastRead.IsZero() && time.Since(lastRead) < qAge) {
				continue
			}
			if deadline, ok := detailCtx.Deadline(); ok && time.Until(deadline) < 3*time.Second {
				break
			}
			var markets []any
			groupAt, err := s.get(detailCtx, sbRoot+"/"+f.ID+"/MarketGroupings/"+str(candidate.g["id"])+"/Markets", &markets)
			candidate.d.tried, candidate.early = time.Now(), true
			if err == nil {
				candidate.d.at, candidate.d.markets = groupAt, markets
				candidate.qs = parseSportsbet(f, markets, groupAt)
				candidate.d.empty = len(candidate.qs) == 0
			} else {
				acquisitionWarning(&b, err)
			}
			s.mu.Lock()
			s.groups[candidate.id] = candidate.d
			s.mu.Unlock()
			if err == nil && publish != nil && len(candidate.qs) > 0 {
				update := domain.Batch{Venue: s.Name(), Sport: sport, At: time.Now().UTC(), Partial: true, Fixtures: []domain.Fixture{f}, Quotes: sgmHarvest(s.Name(), f, uniqueQuotes(candidate.qs))}
				if err := publish(update); err != nil {
					return b, err
				}
			}
		}
		cards = append(cards, c)
	}
	// Phase 2: one ranking over every game's groups, so a deadline can't
	// always starve the last card: focused first, then the oldest read. A
	// group's focus comes from the markets it held last read; a group never
	// read yet sorts first in the rotation anyway.
	now = time.Now()
	useful := 0
	for i := range cands {
		c := &cands[i]
		if !c.d.empty {
			useful++
		}
		if !c.d.at.IsZero() && now.Sub(c.d.at) <= sbGroupMaxAge {
			c.qs = parseSportsbet(cards[c.card].f, c.d.markets, c.d.at)
		}
		// Even with no live quotes: a whole-game focus (the +EV page's game
		// filter) covers this game's expired and never-read groups too.
		c.level = focus.Default.Quotes(s.Name(), cards[c.card].f, c.qs, now)
	}
	last := func(d sbGroup) time.Time {
		if d.tried.After(d.at) {
			return d.tried
		}
		return d.at
	}
	order := make([]int, len(cands))
	for i := range order {
		order[i] = i
	}
	// Each group's own cadence: near props 1 min, near half/quarter groups
	// 2 min, far games 4 min, known-empty groups 15 min.
	cadence := func(c sbCand) time.Duration {
		switch {
		case c.d.empty:
			return sbEmptyMinAge
		case !c.near:
			return sbFarMinAge
		case c.game:
			return 2 * time.Minute
		}
		return sbGroupMinAge
	}
	// How overdue a group is against its cadence. A group never read counts
	// as already expired when first listed and keeps ageing from there, like
	// an expired one: a fixed score left it behind a near game whose own
	// groups never got back under it. Ranking by this (not near-before-far
	// outright) makes a short budget slow every group in proportion: strict
	// near-first had one tipping game re-read every group each minute and
	// never reach the later games' props at all (2026-11-29, live).
	urgency := func(c sbCand) float64 {
		age := sbGroupMaxAge
		if l := last(c.d); !l.IsZero() {
			age = now.Sub(l)
		} else if !c.d.seen.IsZero() {
			age += now.Sub(c.d.seen)
		}
		return float64(age) / float64(cadence(c))
	}
	sort.SliceStable(order, func(i, j int) bool {
		a, b := cands[order[i]], cands[order[j]]
		if a.level != b.level {
			return a.level > b.level
		}
		// Cold start: a near game's unread groups first, quarters before props.
		an, bn := a.near && last(a.d).IsZero(), b.near && last(b.d).IsZero()
		if an != bn {
			return an
		}
		if an && a.game != b.game {
			return a.game
		}
		if ua, ub := urgency(a), urgency(b); ua != ub {
			return ua > ub
		}
		if a.near != b.near {
			return a.near
		}
		if a.game != b.game {
			return a.game
		}
		return last(a.d).Before(last(b.d))
	})
	focusLeft := sbFocusGroups
	rotateLeft := min(max(int((time.Duration(useful)*period+sbRotateTarget-1)/sbRotateTarget), sbMinGroups), sbMaxGroups)
	gameDue := 0
	for _, c := range cands {
		if c.game && c.near && !c.d.empty && (last(c.d).IsZero() || now.Sub(last(c.d)) >= 2*time.Minute) {
			gameDue++
		}
	}
	rotateLeft = min(max(rotateLeft, gameDue), sbMaxGroups)
	for _, i := range order {
		c := &cands[i]
		if c.early {
			continue
		}
		age := now.Sub(last(c.d))
		// Main period groups need a separate cadence: loading them first
		// should not re-read all of them every sweep and starve the props.
		minAge := cadence(*c)
		due, focused := false, false
		if c.level > focus.None && focusLeft > 0 && (last(c.d).IsZero() || age >= focus.MinAge(c.level)) {
			focusLeft--
			due, focused = true, true
		} else if rotateLeft > 0 && (last(c.d).IsZero() || age > minAge) {
			rotateLeft--
			due = true
		}
		if !due {
			continue
		}
		// The rotation is throughput-bound (the route's 500ms gap): when the
		// detail window is nearly spent, leave the rest for next cycle quietly
		// rather than letting a request die on the deadline.
		if dl, ok := detailCtx.Deadline(); ok && !focused && time.Until(dl) < 3*time.Second {
			continue
		}
		if detailCtx.Err() != nil {
			acquisitionWarning(&b, fmt.Errorf("groups: %w", detailCtx.Err()))
			break
		}
		f := cards[c.card].f
		var markets []any
		groupAt, err := s.get(detailCtx, sbRoot+"/"+f.ID+"/MarketGroupings/"+str(c.g["id"])+"/Markets", &markets)
		c.d.tried = time.Now()
		if err == nil {
			c.d.at, c.d.markets = groupAt, markets
			c.qs = parseSportsbet(f, markets, groupAt)
			c.d.empty = len(c.qs) == 0
		} else {
			acquisitionWarning(&b, fmt.Errorf("group %s: %w", c.id, err))
		}
		s.mu.Lock()
		s.groups[c.id] = c.d
		s.mu.Unlock()
		if err == nil && publish != nil && len(c.qs) > 0 {
			update := domain.Batch{Venue: s.Name(), Sport: sport, At: time.Now().UTC(), Partial: true, Fixtures: []domain.Fixture{f}, Quotes: sgmHarvest(s.Name(), f, uniqueQuotes(c.qs))}
			if err := publish(update); err != nil {
				return b, err
			}
		}
	}
	// Phase 3: each card's quotes; complete only if every useful group is live.
	complete := make([]bool, len(cards))
	for i := range complete {
		complete[i] = true
	}
	for _, c := range cands {
		if !c.d.at.IsZero() && time.Since(c.d.at) <= sbGroupMaxAge {
			if c.qs == nil {
				c.qs = parseSportsbet(cards[c.card].f, c.d.markets, c.d.at)
			}
			cards[c.card].qs = append(cards[c.card].qs, c.qs...)
		} else if !(c.d.empty && time.Since(c.d.at) <= sbEmptyMinAge+sbGroupMaxAge) {
			// A known-empty group being re-checked slowly withholds nothing.
			complete[c.card] = false
		}
	}
	for i, c := range cards {
		s.cards.put(sport, c.f, uniqueQuotes(c.qs), c.read, complete[i])
	}
	cached := s.cards.batch(domain.Batch{Sport: sport})
	b.Quotes = uniqueQuotes(append(b.Quotes, cached.Quotes...))
	b.CompleteFixtures = cached.CompleteFixtures
	b.At = time.Now().UTC()
	// Listing no longer contains these games: release their grouping caches.
	live := map[string]bool{}
	for _, f := range fs {
		live[sport+":"+f.ID] = true
	}
	s.mu.Lock()
	for key := range s.groups {
		parts := strings.Split(key, ":")
		if len(parts) == 3 && parts[0] == sport && !live[parts[0]+":"+parts[1]] {
			delete(s.groups, key)
		}
	}
	s.mu.Unlock()
	return b, nil
}

var sbOU = regexp.MustCompile(`(?i)^(.*?)\b(over|under)(?:\s*\(?([\d.]+)\)?)?\s*$`)
var sbNamed = regexp.MustCompile(`(?i)^(?:to score|to record) (\d+)\+ (.+)$`)
var sbNumbered = regexp.MustCompile(`^(Alternate Handicap|Alternate Total Points|1st Half Alternate Total Points) \d+$`)
var sbBareNamed = regexp.MustCompile(`^(\d+)\+ (Made Threes)$`)

// sbLongRec: "Player To Record a 20+ yard reception" (NFL, live 2026-12-01,
// Panthers @ Buccaneers: one selection per player, no Under). A 20+ yard
// catch is a longest reception of 20 or more = Over 19.5, Kalshi's
// LONGREC and the other books' Longest Reception O/U.
var sbLongRec = regexp.MustCompile(`(?i)^Player To Record a (\d+)\+ yard reception$`)
var sbTeamAltTotal = regexp.MustCompile(`^(.+?) Alternate Total Points \d+$`)
var sbTeamTotal = regexp.MustCompile(`^(?:(1st Half|1st Quarter|2nd Quarter|3rd Quarter|4th Quarter) )?(.+?) Total Pts$`)
var sbPeriod = map[string]string{"": "", "1st Half": "h1_", "1st Quarter": "q1_", "2nd Quarter": "q2_", "3rd Quarter": "q3_", "4th Quarter": "q4_"}

// sbBasketballGame maps the basketball game markets read off live NBA cards
// on 2026-11-11 (Thunder @ Blazers, Wizards @ Pacers): every one a clean
// two-way -- a team handicap, Over/Under, Odd/Even or Yes/No. Quarters are
// regulation. Period winners (tie rules differ by book), 3-ways, margins and
// "Line / Total" doubles stay unmapped. subject is the team code of a team
// total ("1st Half OKC Thunder Total Pts"), resolved or nothing.
func sbBasketballGame(f domain.Fixture, name string) (key, subject string) {
	if hit := sbTeamTotal.FindStringSubmatch(name); hit != nil {
		// identity.Resolve tolerates leading words: a period not listed in
		// sbPeriod ("2nd Half ...") must never fall through as the game's.
		team := identity.Resolve(f.Sport, hit[2])
		period := sbPeriod[hit[1]]
		if auPeriodWord.MatchString(hit[2]) || team == "" || team != f.TeamA && team != f.TeamB || f.Sport == "ncaab" && strings.HasPrefix(period, "q") {
			return "", ""
		}
		return f.Sport + "_" + period + "team_total_points", team
	}
	// NCAAB's team totals come only as a numbered ladder ("Montana Alternate
	// Total Points 4" = Montana Over/Under 63.5; live 2026-12-01, Montana @
	// Arizona State: rungs 51.5-69.5 vs 72.5-90.5 for a 142.5 game total, so
	// each is that team's own points). Game-total and 1st-half ladders were
	// already stripped by sbNumbered, so a hit here always names a team.
	if hit := sbTeamAltTotal.FindStringSubmatch(name); hit != nil {
		team := identity.Resolve(f.Sport, hit[1])
		if auPeriodWord.MatchString(hit[1]) || team == "" || team != f.TeamA && team != f.TeamB {
			return "", ""
		}
		return f.Sport + "_team_total_points", team
	}
	k := map[string]string{
		"Pick Your Own Line":                   "line",
		"Total Points Odd/Even":                "total_odd_even",    // NCAAB's spelling (live 2026-12-01)
		"1st Half Total Points Odd Even":       "h1_total_odd_even", // NCAAB (live 2026-12-01)
		"1st Half Total Points (half-pt line)": "h1_total_points",
		"1st Quarter Total Points":             "q1_total_points",
		"2nd Quarter Handicap":                 "q2_line",
		"3rd Quarter Handicap":                 "q3_line",
		"4th Quarter Handicap":                 "q4_line",
		"2nd Quarter Total Points":             "q2_total_points",
		"3rd Quarter Total Points":             "q3_total_points",
		"4th Quarter Total Points":             "q4_total_points",
		"Total Points Odd / Even":              "total_odd_even",
		"1st Quarter Total Points Odd / Even":  "q1_total_odd_even",
		"2nd Quarter Total Points Odd / Even":  "q2_total_odd_even",
		"3rd Quarter Total Points Odd / Even":  "q3_total_odd_even",
		"4th Quarter Total Points Odd / Even":  "q4_total_odd_even",
		"Will there be OverTime?":              "overtime",
	}[name]
	if k == "" || f.Sport == "ncaab" && strings.HasPrefix(k, "q") {
		return "", ""
	}
	return f.Sport + "_" + k, ""
}

var sbFootballTeamTotal = regexp.MustCompile(`^(?:(1st Half|1st Quarter) )?(.+?) Total Points$`)

// sbFootballGame maps the NFL/NCAAF game markets read off a live card on
// 2026-11-22 (Jets @ Chargers), each a clean Over/Under or team handicap:
// team totals ("NY Jets Total Points", "1st Half NY Jets Total Points"),
// total touchdowns, and the 2nd-4th quarters (regulation, as every quarter
// key). "Second Half Handicap/Total" and 2nd-half team totals stay unmapped
// until Sportsbet's overtime rule for them is confirmed (an h2 key includes
// OT); period winners, 3-ways, margins and doubles too.
func sbFootballGame(f domain.Fixture, name string) (key, subject string) {
	if hit := sbFootballTeamTotal.FindStringSubmatch(name); hit != nil {
		team := identity.Resolve(f.Sport, hit[2])
		period := sbPeriod[hit[1]]
		if auPeriodWord.MatchString(hit[2]) || team == "" || team != f.TeamA && team != f.TeamB {
			return "", ""
		}
		return f.Sport + "_" + period + "team_total_points", team
	}
	k := map[string]string{
		"Total Touchdowns Scored":   "total_touchdowns",
		"Total Touchdowns 1st Half": "h1_total_touchdowns",
		"2nd Quarter Handicap":      "q2_line",
		"3rd Quarter Handicap":      "q3_line",
		"4th Quarter Handicap":      "q4_line",
		"2nd Quarter Total":         "q2_total_points",
		"3rd Quarter Total":         "q3_total_points",
		"4th Quarter Total":         "q4_total_points",
		"Will there be Overtime?":   "overtime",
	}[name]
	if k == "" {
		return "", ""
	}
	return f.Sport + "_" + k, ""
}

func sbMarket(f domain.Fixture, name string) (key, subject, hint string, namedN float64) {
	if f.Sport == "tennis" {
		key, hint = sbTennisMarket(name)
		return key, "", hint, 0
	}
	if hit := sbNumbered.FindStringSubmatch(name); hit != nil {
		name = hit[1]
	}
	switch name {
	case "Match Betting", "Head to Head":
		key = "match_winner"
	case "Moneyline":
		// NCAAB's game winner (live 2026-12-01, Villanova @ Temple: two
		// selections, the schools' short names, no tie). Basketball only:
		// overtime settles it, so it is the same two-way as Head to Head.
		if f.Sport == "nba" || f.Sport == "ncaab" {
			key = "match_winner"
		}
	case "Handicap", "Handicap Betting", "Alternate Handicap":
		key = f.Sport + "_line"
	case "Total Points", "Total Match Points", "Alternate Total Points", "Alternate Total Match Points":
		key = f.Sport + "_total_points"
	case "1st Half Handicap", "First Half Handicap":
		key = f.Sport + "_h1_line"
	case "1st Half Total Points", "First Half Total", "1st Half Total", "1st Half Alternate Total Points":
		key = f.Sport + "_h1_total_points"
	case "1st Quarter Handicap":
		if f.Sport != "ncaab" {
			key = f.Sport + "_q1_line"
		}
	case "1st Quarter Total":
		if f.Sport != "ncaab" {
			key = f.Sport + "_q1_total_points"
		}
	}
	basketball := f.Sport == "nba" || f.Sport == "ncaab"
	if key == "" && basketball {
		key, subject = sbBasketballGame(f, name)
		hint = subject
	}
	if key == "" && (f.Sport == "nfl" || f.Sport == "ncaaf") {
		key, subject = sbFootballGame(f, name)
		hint = subject
	}
	if key == "" {
		if parts := strings.SplitN(name, " - ", 2); len(parts) == 2 {
			stats := statRules.SportsbetFB
			if f.Sport == "nba" || f.Sport == "ncaab" {
				stats = statRules.SportsbetBB
			}
			if stat := stats[parts[1]]; stat != "" {
				if !strings.HasPrefix(stat, "player_") {
					stat = "player_" + stat
				}
				key = f.Sport + "_" + stat
				hint = identity.Player(parts[0])
			}
		}
	}
	if key == "" && (f.Sport == "nfl" || f.Sport == "ncaaf") {
		if hit := sbLongRec.FindStringSubmatch(name); hit != nil {
			key, namedN = f.Sport+"_player_longest_reception", num(hit[1])
		}
	}
	if key == "" && name == "Any Time Touchdown Scorer" {
		key = f.Sport + "_player_touchdowns"
		namedN = 1
	}
	if key == "" && basketball {
		switch name {
		case "To Record A Double Double":
			key, namedN = f.Sport+"_player_double_double", 1
		case "To Record A Triple Double":
			key, namedN = f.Sport+"_player_triple_double", 1
		}
	}
	if key == "" {
		// "To Score 20+ Points", and (basketball) the bare "3+ Made Threes"
		// list; "1st Quarter - To Score 10+ Points" is the 1st quarter's.
		rest, period := name, ""
		if basketball && strings.HasPrefix(name, "1st Quarter - ") && f.Sport != "ncaab" {
			rest, period = strings.TrimPrefix(name, "1st Quarter - "), "q1_"
		}
		hit := sbNamed.FindStringSubmatch(rest)
		if hit == nil && basketball {
			hit = sbBareNamed.FindStringSubmatch(rest)
		}
		if hit != nil {
			stat := map[string]string{"Points": "points", "Rebounds": "rebounds", "Assists": "assists", "Pts + Reb + Ast": "pra", "Pts + Reb": "pts_reb", "Pts + Ast": "pts_ast", "Reb + Ast": "reb_ast", "Steals": "steals", "Blocks": "blocks", "Made Threes": "threes", "Touchdowns": "touchdowns"}[hit[2]]
			if stat == "touchdowns" && basketball { // "To Score 2+ Touchdowns" (NFL, live 2026-11-12)
				stat = ""
			}
			if period != "" && stat != "points" && stat != "rebounds" && stat != "assists" && stat != "threes" {
				stat = ""
			}
			if stat != "" {
				key = f.Sport + "_player_" + period + stat
				namedN = num(hit[1])
			}
		}
	}
	return
}

func parseSportsbet(f domain.Fixture, markets []any, at time.Time) []domain.Quote {
	if domain.IsSoccer(f.Sport) {
		return parseEPLSportsbet(f, markets, at)
	}
	if f.Sport == "tennis" {
		return parseSportsbetTennis(f, markets, at)
	}
	out := []domain.Quote{}
	for _, mx := range markets {
		m := obj(mx)
		name := str(m["name"])
		key, subject, hint, namedN := sbMarket(f, name)
		if key == "" {
			noteUnmapped("sportsbet", f.Sport, name, str(obj(first(arr(m["selections"])))["name"]))
			continue
		}
		groups := map[string]domain.Quote{}
		for _, sx := range arr(m["selections"]) {
			sel := obj(sx)
			if sel["statusCode"] != "A" {
				continue
			}
			odds := num(obj(sel["price"])["winPrice"])
			if odds <= 1 {
				continue
			}
			label := str(sel["name"])
			var q domain.Quote
			side := -1
			l := sgmRef(located(priceLeg(label, odds), name, label), str(m["externalId"]), str(sel["externalId"]))
			if key == "match_winner" {
				team := identity.Resolve(f.Sport, label)
				q = domain.Quote{Fixture: f.ID, Market: key, EVEligible: true, Observed: at}
				if team == f.TeamA {
					side = 0
					l.Label = f.NameA
				} else if team == f.TeamB {
					side = 1
					l.Label = f.NameB
				}
			}
			if strings.HasSuffix(key, "_line") {
				team := identity.Resolve(f.Sport, label)
				if team == "" {
					team = identity.Resolve(f.Sport, strings.TrimSpace(trailing.ReplaceAllString(label, "")))
				}
				line, valid := point(str(sel["displayHandicap"]))
				if !valid && sel["unformattedHandicap"] != nil {
					line = num(sel["unformattedHandicap"])
					valid = true
				}
				if !valid {
					line, valid = point(label)
				}
				if !valid {
					continue
				}
				if team == f.TeamB {
					line = -line
					side = 1
				} else if team == f.TeamA {
					side = 0
				} else {
					continue
				}
				q, _ = spread(f, key, f.TeamA, line, domain.Leg{}, domain.Leg{}, at)
				l.Label = q.Legs[side].Label
			}
			if strings.Contains(key, "_total_points") || strings.HasSuffix(key, "_total_touchdowns") || strings.Contains(key, "_player_") {
				line := num(sel["unformattedHandicap"])
				who := subject
				if namedN > 0 {
					who = identity.Player(label)
					line = namedN - .5
					side = 0
				} else {
					hit := sbOU.FindStringSubmatch(label)
					if hit != nil {
						side = 0
						if strings.EqualFold(hit[2], "Under") {
							side = 1
						}
						if hit[3] != "" {
							line = num(hit[3])
						} else if sel["unformattedHandicap"] == nil {
							continue
						}
						who = hint
						// The selection spells the player out in full where the
						// market title abbreviates him ("S Gilgeous-Alexander -
						// Alt Pts + Reb" -> "Shai Gilgeous-Alexander Over 25.5").
						if strings.Contains(key, "_player_") {
							if p := identity.Player(strings.TrimSpace(hit[1])); p != "" {
								who = p
							}
						}
					} else {
						continue
					}
				}
				if strings.Contains(key, "_player_") && who == "" {
					continue
				}
				q = total(f, key, who, line, domain.Leg{}, domain.Leg{}, at)
				l.Label = q.Legs[side].Label
			}
			if strings.HasSuffix(key, "_total_odd_even") || strings.HasSuffix(key, "_overtime") {
				// Same legs as every other book's (auQuotes): Odd/Even, Yes/No.
				yes, no := "Odd", "Even"
				if strings.HasSuffix(key, "_overtime") {
					yes, no = "Yes", "No"
				}
				if strings.EqualFold(label, yes) {
					side = 0
				} else if strings.EqualFold(label, no) {
					side = 1
				}
				q = domain.Quote{Fixture: f.ID, Market: key, EVEligible: true, Observed: at, Legs: [3]domain.Leg{{Label: yes}, {Label: no}}}
				if side >= 0 {
					l.Label = q.Legs[side].Label
				}
			}
			if side < 0 {
				continue
			}
			id := q.Identity()
			if old, ok := groups[id]; ok {
				q = old
			}
			q.Legs[side] = l
			groups[id] = q
		}
		for _, q := range groups {
			if pairOK(q) {
				out = append(out, q)
			}
		}
	}
	return out
}
