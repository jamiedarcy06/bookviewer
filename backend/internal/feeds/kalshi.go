package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"fmt"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"
)

type Kalshi struct {
	HTTP
	mu    sync.Mutex
	cache map[string]detail
}

func (*Kalshi) Name() string { return "kalshi" }

// MoneylineVolume reuses the live GAME catalog; it makes no additional Kalshi
// requests. Matching uses both canonical teams and the same start tolerance.
func (k *Kalshi) MoneylineVolume(sport, a, b string, start time.Time) float64 {
	k.mu.Lock()
	d := k.cache[kalshiPrefixes[sport]+"GAME"]
	k.mu.Unlock()
	best := 0.0
	for _, x := range d.markets {
		e := obj(x)
		ms := arr(e["markets"])
		if len(ms) != 2 || !boolean(e["mutually_exclusive"]) {
			continue
		}
		m0, m1 := obj(ms[0]), obj(ms[1])
		ca := identity.Resolve(sport, str(m0["yes_sub_title"]))
		cb := identity.Resolve(sport, str(m1["yes_sub_title"]))
		if !((ca == a && cb == b) || (ca == b && cb == a)) {
			continue
		}
		t := stamp(m0["occurrence_datetime"])
		if t.IsZero() || t.Add(-3*time.Hour).Sub(start).Abs() > 3*time.Hour {
			continue
		}
		v := 0.0
		for _, m := range []Object{m0, m1} {
			if m["volume_fp"] != nil {
				v += num(m["volume_fp"])
			} else {
				v += num(m["volume"])
			}
		}
		if v > best {
			best = v
		}
	}
	return best
}

// See the player-series refresh in Fetch.
const kalshiPlayerTTL = 90 * time.Second

var kalshiPrefixes = map[string]string{"epl": "KXEPL", "ucl": "KXUCL", "laliga": "KXLALIGA", "nba": "KXNBA", "nfl": "KXNFL", "ncaab": "KXNCAAMB", "ncaaf": "KXNCAAF"}
// Player series: every contract "{Player}: N+" / "{Player}: over N yards",
// strike_type greater, floor_strike the Over line. STOCK (steals + blocks),
// LONGREC/LONGRSH, PASSINT (interceptions THROWN, the QB's) and RRYDS
// (rushing + receiving) read live 2026-12-01 off each contract's rules
// (DEN v DET, CAR v TB); KXNBASTOCKS (with the S) lists nothing.
// 2D/3D name the player alone ("Cameron Johnson", greater 0.5): see
// kalshiYesOnly.
var kalshiPlayer = map[string]map[string]string{"nba": {"PTS": "player_points", "REB": "player_rebounds", "AST": "player_assists", "3PT": "player_threes", "PRA": "player_pra", "PR": "player_pts_reb", "PA": "player_pts_ast", "RA": "player_reb_ast", "STL": "player_steals", "BLK": "player_blocks", "STOCK": "player_stl_blk", "2D": "player_double_double", "3D": "player_triple_double"}, "nfl": {"TD": "player_touchdowns", "RECYDS": "player_rec_yards", "RSHYDS": "player_rush_yards", "PASSYDS": "player_pass_yards", "REC": "player_receptions", "PASSTDS": "player_pass_tds", "PASSCOMP": "player_pass_completions", "PASSATT": "player_pass_attempts", "RSHATT": "player_rush_attempts", "LONGREC": "player_longest_reception", "LONGRSH": "player_longest_rush", "PASSINT": "player_interceptions", "RRYDS": "player_rush_rec_yards"}}

// kalshiYesOnly: player series whose contract names only the player (the
// double/triple-double yes/no), so the yes_sub_title has no ": N+" part.
var kalshiYesOnly = map[string]bool{"2D": true, "3D": true}

func (k *Kalshi) series(ctx context.Context, name string, ttl time.Duration) (detail, error) {
	k.mu.Lock()
	if k.cache == nil {
		k.cache = map[string]detail{}
	}
	d := k.cache[name]
	k.mu.Unlock()
	if !d.at.IsZero() && time.Since(d.at) < ttl {
		return d, nil
	}
	cursor := ""
	var events []any
	var at time.Time
	for page := 0; page < 20; page++ {
		var body Object
		u := "https://api.elections.kalshi.com/trade-api/v2/events?status=open&with_nested_markets=true&limit=200&series_ticker=" + name
		if cursor != "" {
			u += "&cursor=" + url.QueryEscape(cursor)
		}
		var err error
		at, err = k.get(ctx, u, &body)
		if err != nil {
			return d, err
		}
		items := arr(body["events"])
		events = append(events, items...)
		cursor = str(body["cursor"])
		if cursor == "" || len(items) == 0 {
			break
		}
	}
	d = detail{at, events}
	k.mu.Lock()
	k.cache[name] = d
	k.mu.Unlock()
	return d, nil
}
func kalshiLeg(m Object, side string) domain.Leg {
	bid, ask := num(m[side+"_bid_dollars"]), num(m[side+"_ask_dollars"])
	if bid == 0 && m[side+"_bid"] != nil {
		bid = num(m[side+"_bid"]) / 100
	}
	if ask == 0 && m[side+"_ask"] != nil {
		ask = num(m[side+"_ask"]) / 100
	}
	l := exchangeLeg(str(m[side+"_sub_title"]), bid, ask, str(m["ticker"])+"|"+side)
	// The listing sizes only the Yes book (yes_bid_size_fp, yes_ask_size_fp;
	// there is no no_*_size_fp, checked live 2026-11-11). Buying No at
	// 1 - yes_bid fills against the Yes bids, so No's ask size is Yes's bid
	// size. Reading no_ask_size_fp left every No side unsized.
	size := num(m[side+"_ask_size_fp"])
	if size == 0 && side == "no" {
		size = num(m["yes_bid_size_fp"])
	}
	if size > 0 && l.Odds > 1 {
		l.Levels = []domain.Level{{Odds: l.Odds, Stake: size / l.Odds}}
	}
	return l
}
func titleTeams(title string) (string, string, bool) {
	title = strings.SplitN(title, ":", 2)[0]
	for _, sep := range []string{" at ", " vs ", " vs. ", " @ "} {
		if parts := strings.SplitN(strings.TrimSuffix(title, "?"), sep, 2); len(parts) == 2 {
			return strings.TrimSpace(parts[0]), strings.TrimSpace(parts[1]), true
		}
	}
	return "", "", false
}

var winsOver = regexp.MustCompile(`^(.+?) wins by over ([\d.]+) points?$`)

// Read off the NBA catalog and each contract's rules, 2026-11-23.
// Quarters exclude overtime; 1H is the first two regulation quarters.
// Race markets are full-game races, never a quarter race with a Neither leg.
var kalshiNBAGame = map[string]string{
	"1HSPREAD": "nba_h1_line", "1HTOTAL": "nba_h1_total_points",
	"1QSPREAD": "nba_q1_line", "1QTOTAL": "nba_q1_total_points",
	"2QSPREAD": "nba_q2_line", "2QTOTAL": "nba_q2_total_points",
	"3QSPREAD": "nba_q3_line", "3QTOTAL": "nba_q3_total_points",
	"4QSPREAD": "nba_q4_line", "4QTOTAL": "nba_q4_total_points",
	"RACE": "nba_race_to_points",
}

// kalshiGameExtra: game-level series beyond GAME/SPREAD/TOTAL (and the NBA
// periods above), each read live 2026-12-01 off a contract's rules_primary:
//   - TEAMTOTAL / 1HTEAMTOTAL: "Denver over 90.5 points", greater, floor =
//     the line; "scores more than 90.5 points in the ... game" (full game
//     incl. OT; 1H = "in the 1st half").
//   - 1H/1Q SPREAD and TOTAL: as the NBA periods ("wins by over 13.5
//     points in the 1st half"); 2HSPREAD/2HTOTAL say "2nd half (including
//     overtime)", which is every h2 key's rule (Kambi's "- 2nd Half -
//     Including Overtime" is the bettable side).
//   - OT: one contract, "Game goes to overtime" ("at least 1 overtime
//     period is played"); Yes/No are its own yes/no.
// College: NCAAMB 1HSPREAD/1HTOTAL/TEAMTOTAL/OT and NCAAF 1HTOTAL/TEAMTOTAL
// read the same way; NCAAF 1HSPREAD/1HTEAMTOTAL/OT are the NFL series'
// twins (the probe was rate-limited before reaching them -- a contract in
// another shape fails the strict parse and is dropped, never guessed).
// NBA 2H spread/total exist too, but no bettable book's NBA 2nd half is
// verified (TAB's OT rule isn't), so they'd only cost reads. Quarter team
// totals list no events yet.
var kalshiGameExtra = map[string]map[string]string{
	"nba":   {"TEAMTOTAL": "nba_team_total_points", "1HTEAMTOTAL": "nba_h1_team_total_points", "OT": "nba_overtime"},
	"nfl":   {"TEAMTOTAL": "nfl_team_total_points", "1HTEAMTOTAL": "nfl_h1_team_total_points", "1HSPREAD": "nfl_h1_line", "1HTOTAL": "nfl_h1_total_points", "1QSPREAD": "nfl_q1_line", "1QTOTAL": "nfl_q1_total_points", "2HSPREAD": "nfl_h2_line", "2HTOTAL": "nfl_h2_total_points", "OT": "nfl_overtime"},
	"ncaab": {"TEAMTOTAL": "ncaab_team_total_points", "1HSPREAD": "ncaab_h1_line", "1HTOTAL": "ncaab_h1_total_points", "OT": "ncaab_overtime"},
	"ncaaf": {"TEAMTOTAL": "ncaaf_team_total_points", "1HTEAMTOTAL": "ncaaf_h1_team_total_points", "1HSPREAD": "ncaaf_h1_line", "1HTOTAL": "ncaaf_h1_total_points", "OT": "ncaaf_overtime"},
}

// kalshiGameKey: the align key of one of this sport's game-level series.
func kalshiGameKey(sport, suffix string) string {
	if sport == "nba" {
		if k := kalshiNBAGame[suffix]; k != "" {
			return k
		}
	}
	return kalshiGameExtra[sport][suffix]
}

var teamOver = regexp.MustCompile(`^(.+?) over ([\d.]+) points?$`)

var kalshiRace = regexp.MustCompile(`: Race to (\d+) Points$`)

func parseKalshiGame(f domain.Fixture, key string, e Object, at time.Time) []domain.Quote {
	ms := arr(e["markets"])
	if key == "nba_race_to_points" {
		hit := kalshiRace.FindStringSubmatch(str(e["title"]))
		if hit == nil || len(ms) != 2 || !boolean(e["mutually_exclusive"]) {
			return nil
		}
		n := num(hit[1])
		q := domain.Quote{Fixture: f.ID, Market: key, Line: domain.Ptr(n), EVEligible: true, Observed: at}
		seen := [2]bool{}
		for _, mx := range ms {
			m := obj(mx)
			if m["status"] != "active" || num(obj(m["custom_strike"])["Points"]) != n {
				return nil
			}
			team := identity.Resolve(f.Sport, str(m["yes_sub_title"]))
			side, name := 0, f.NameA
			if team == f.TeamB {
				side, name = 1, f.NameB
			} else if team != f.TeamA {
				return nil
			}
			if seen[side] {
				return nil
			}
			seen[side] = true
			q.Legs[side] = kalshiLeg(m, "yes")
			q.Legs[side].Label = fmt.Sprintf("%s first to %g points", name, n)
		}
		if pairOK(q) {
			return []domain.Quote{q}
		}
		return nil
	}
	if strings.HasSuffix(key, "_overtime") {
		// One contract; NBA's is greater 0.5, NFL's has no strike at all.
		if len(ms) != 1 {
			return nil
		}
		m := obj(ms[0])
		if m["status"] != "active" || !strings.EqualFold(strings.TrimSpace(str(m["yes_sub_title"])), "Game goes to overtime") {
			return nil
		}
		yes, no := kalshiLeg(m, "yes"), kalshiLeg(m, "no")
		yes.Label, no.Label = "Yes", "No"
		q := domain.Quote{Fixture: f.ID, Market: key, Legs: [3]domain.Leg{yes, no}, EVEligible: true, Observed: at}
		if pairOK(q) {
			return []domain.Quote{q}
		}
		return nil
	}
	out := []domain.Quote{}
	for _, mx := range ms {
		m := obj(mx)
		if m["status"] != "active" || m["strike_type"] != "greater" || m["floor_strike"] == nil {
			continue
		}
		yes, no := kalshiLeg(m, "yes"), kalshiLeg(m, "no")
		var q domain.Quote
		if strings.HasSuffix(key, "_team_total_points") {
			hit := teamOver.FindStringSubmatch(str(m["yes_sub_title"]))
			if hit == nil || num(hit[2]) != num(m["floor_strike"]) {
				continue
			}
			code := identity.Resolve(f.Sport, hit[1])
			if code == "" || code != f.TeamA && code != f.TeamB {
				continue
			}
			q = total(f, key, code, num(m["floor_strike"]), yes, no, at)
		} else if strings.HasSuffix(key, "_total_points") {
			q = total(f, key, "", num(m["floor_strike"]), yes, no, at)
		} else {
			hit := winsOver.FindStringSubmatch(str(m["yes_sub_title"]))
			if hit == nil || num(hit[2]) != num(m["floor_strike"]) {
				continue
			}
			var ok bool
			q, ok = spread(f, key, hit[1], -num(hit[2]), yes, no, at)
			if !ok {
				continue
			}
		}
		if pairOK(q) {
			out = append(out, q)
		}
	}
	return out
}

func (k *Kalshi) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	if domain.IsSoccer(sport) {
		return k.fetchEPL(ctx, sport)
	}
	if sport == "tennis" {
		return k.fetchTennis(ctx)
	}
	prefix := kalshiPrefixes[sport]
	game, err := k.series(ctx, prefix+"GAME", 30*time.Second)
	if err != nil && game.at.IsZero() {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: k.Name(), Sport: sport, At: time.Now().UTC()}
	byPair := map[string]domain.Fixture{}
	byCode := map[string]domain.Fixture{}
	spreadEvents, _ := k.series(ctx, prefix+"SPREAD", 90*time.Second)
	totalEvents, _ := k.series(ctx, prefix+"TOTAL", 90*time.Second)
	corrected := map[string]time.Time{}
	for _, d := range []detail{spreadEvents, totalEvents} {
		for _, x := range d.markets {
			e := obj(x)
			a, bb, ok := titleTeams(str(e["title"]))
			if !ok {
				continue
			}
			ms := arr(e["markets"])
			if len(ms) == 0 {
				continue
			}
			t := stamp(obj(ms[0])["occurrence_datetime"]).Add(-3 * time.Hour)
			f, ok := fixture(sport, "", a, bb, t)
			if ok {
				corrected[f.TeamA+":"+f.TeamB] = t
			}
		}
	}
	for _, x := range game.markets {
		e := obj(x)
		ms := arr(e["markets"])
		if len(ms) != 2 || !boolean(e["mutually_exclusive"]) {
			continue
		}
		a, bb := obj(ms[0]), obj(ms[1])
		start := stamp(a["occurrence_datetime"])
		if start.IsZero() {
			continue
		}
		start = start.Add(-3 * time.Hour)
		f, ok := fixture(sport, str(e["event_ticker"]), str(a["yes_sub_title"]), str(bb["yes_sub_title"]), start)
		if !ok {
			continue
		}
		if sport == "ncaaf" || sport == "ncaab" {
			if t := corrected[f.TeamA+":"+f.TeamB]; !t.IsZero() {
				f.Start = t
			}
		}
		if !eligibleScheduled(f, b.At) {
			continue
		}
		b.Fixtures = append(b.Fixtures, f)
		byPair[f.TeamA+":"+f.TeamB] = f
		code := strings.SplitN(str(e["event_ticker"]), "-", 2)
		if len(code) == 2 {
			byCode[code[1]] = f
		}
		l0, l1 := kalshiLeg(a, "yes"), kalshiLeg(bb, "yes")
		if identity.Resolve(sport, str(a["yes_sub_title"])) != f.TeamA {
			l0, l1 = l1, l0
		}
		l0.Label = f.NameA
		l1.Label = f.NameB
		q := domain.Quote{Fixture: f.ID, Market: "match_winner", Legs: [3]domain.Leg{l0, l1}, EVEligible: true, Observed: game.at}
		if pairOK(q) {
			b.Quotes = append(b.Quotes, q)
		}
	}
	for idx, d := range []detail{spreadEvents, totalEvents} {
		for _, x := range d.markets {
			e := obj(x)
			a, bb, ok := titleTeams(str(e["title"]))
			if !ok {
				continue
			}
			fa, ok := fixture(sport, "", a, bb, time.Now())
			if !ok {
				continue
			}
			f, ok := byPair[fa.TeamA+":"+fa.TeamB]
			if !ok {
				continue
			}
			for _, mx := range arr(e["markets"]) {
				m := obj(mx)
				if m["status"] != nil && m["status"] != "active" {
					continue
				}
				l0, l1 := kalshiLeg(m, "yes"), kalshiLeg(m, "no")
				var q domain.Quote
				if idx == 1 {
					if m["strike_type"] != "greater" || m["floor_strike"] == nil {
						continue
					}
					q = total(f, sport+"_total_points", "", num(m["floor_strike"]), l0, l1, d.at)
				} else {
					hit := winsOver.FindStringSubmatch(str(m["yes_sub_title"]))
					if hit == nil {
						continue
					}
					q, ok = spread(f, sport+"_line", hit[1], -num(hit[2]), l0, l1, d.at)
					if !ok {
						continue
					}
				}
				if pairOK(q) {
					b.Quotes = append(b.Quotes, q)
				}
			}
		}
	}
	// Player series: the oldest overdue few per fetch. Quotes are stamped with
	// the series read and expire at fair.Config.MaxAge (5 min); a 10-min TTL,
	// one series a fetch, left Kalshi's props expired about half the time
	// (they vanished from the inspector, 2026-11-11). kalshiPlayerTTL plus a
	// full rotation (10 NBA series / per-fetch, ~35s a fetch) stays inside it.
	suffixes := []string{}
	for suffix := range kalshiPlayer[sport] {
		suffixes = append(suffixes, suffix)
	}
	if sport == "nba" {
		for suffix := range kalshiNBAGame {
			suffixes = append(suffixes, suffix)
		}
	}
	for suffix := range kalshiGameExtra[sport] {
		suffixes = append(suffixes, suffix)
	}
	sortStrings(suffixes)
	type due struct {
		suffix string
		at     time.Time
	}
	overdue := []due{}
	for _, suffix := range suffixes {
		k.mu.Lock()
		old := k.cache[prefix+suffix]
		k.mu.Unlock()
		if time.Since(old.at) >= kalshiPlayerTTL {
			overdue = append(overdue, due{suffix, old.at})
		}
	}
	for i := 1; i < len(overdue); i++ {
		for j := i; j > 0 && overdue[j].at.Before(overdue[j-1].at); j-- {
			overdue[j], overdue[j-1] = overdue[j-1], overdue[j]
		}
	}
	perFetch := 2
	if k.S != nil && k.S.Stats().Authenticated {
		// 6 since 2026-12-01: the game-level/extra player series took NBA
		// to ~30 series and the oldest read to ~300s at 4 a fetch. The shared
		// 1 req/s pacer still bounds the total.
		perFetch = 6
	}
	for i, d := range overdue {
		if i >= perFetch {
			break
		}
		_, _ = k.series(ctx, prefix+d.suffix, kalshiPlayerTTL)
	}
	for _, suffix := range suffixes {
		k.mu.Lock()
		d := k.cache[prefix+suffix]
		k.mu.Unlock()
		for _, x := range d.markets {
			e := obj(x)
			if key := kalshiGameKey(sport, suffix); key != "" {
				a, bb, ok := titleTeams(str(e["title"]))
				if !ok {
					continue
				}
				ff, ok := fixture(sport, "", a, bb, b.At)
				if !ok {
					continue
				}
				if f, found := byPair[ff.TeamA+":"+ff.TeamB]; found {
					b.Quotes = append(b.Quotes, parseKalshiGame(f, key, e, d.at)...)
				}
				continue
			}
			parts := strings.SplitN(str(e["event_ticker"]), "-", 2)
			if len(parts) != 2 {
				continue
			}
			f, ok := byCode[parts[1]]
			if !ok {
				continue
			}
			for _, mx := range arr(e["markets"]) {
				m := obj(mx)
				player, _, ok := strings.Cut(str(m["yes_sub_title"]), ":")
				if kalshiYesOnly[suffix] {
					// "Cameron Johnson" alone, greater 0.5: the yes/no.
					player, ok = str(m["yes_sub_title"]), !strings.Contains(str(m["yes_sub_title"]), ":") && num(m["floor_strike"]) == .5
				}
				if !ok || m["strike_type"] != "greater" || m["floor_strike"] == nil || m["status"] != nil && m["status"] != "active" {
					continue
				}
				q := total(f, sport+"_"+kalshiPlayer[sport][suffix], identity.Player(player), num(m["floor_strike"]), kalshiLeg(m, "yes"), kalshiLeg(m, "no"), d.at)
				if pairOK(q) {
					b.Quotes = append(b.Quotes, q)
				}
			}
		}
	}
	b.At = time.Now().UTC()
	return b, nil
}
func sortStrings(a []string) {
	for i := 1; i < len(a); i++ {
		for j := i; j > 0 && a[j] < a[j-1]; j-- {
			a[j], a[j-1] = a[j-1], a[j]
		}
	}
}

var _ = fmt.Sprint
