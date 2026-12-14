package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/identity"
	"bookviewer/internal/ptoauth"
	"encoding/json"
	"fmt"
	"math"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"time"
)

var ptoNBA = map[string]string{
	"PLAYER_PROP_POINTS": "points", "PLAYER_PROP_REBOUNDS": "rebounds", "PLAYER_PROP_ASSISTS": "assists", "PLAYER_PROP_THREE_POINTER": "threes",
	"PLAYER_PROP_POINTS_ASSISTS_REBOUNDS": "pra", "PLAYER_PROP_POINTS_REBOUNDS": "pts_reb", "PLAYER_PROP_POINTS_ASSISTS": "pts_ast", "PLAYER_PROP_REBOUNDS_ASSISTS": "reb_ast",
	"PLAYER_PROP_STEALS": "steals", "PLAYER_PROP_BLOCKS": "blocks", "PLAYER_PROP_DOUBLE_DOUBLE": "double_double", "PLAYER_PROP_TRIPLE_DOUBLE": "triple_double",
}
var ptoNFL = map[string]string{
	"PLAYER_PROP_PASSING_YARDS": "pass_yards", "PLAYER_PROP_RUSHING_YARDS": "rush_yards", "PLAYER_PROP_RECEIVING_YARDS": "rec_yards", "PLAYER_PROP_TOTAL_RECEPTIONS": "receptions",
	"PLAYER_PROP_PASSING_ATTEMPTS": "pass_attempts", "PLAYER_PROP_RUSHING_ATTEMPTS": "rush_attempts", "PLAYER_PROP_PASSING_COMPLETIONS": "pass_completions", "PLAYER_PROP_PASSING_TOUCHDOWNS": "pass_tds",
	"PLAYER_PROP_THROWN_INTERCEPTIONS": "interceptions", "PLAYER_PROP_PASSING_RUSHING_YARDS": "pass_rush_yards", "PLAYER_PROP_TOTAL_SCRIMMAGE_YARDS": "rush_rec_yards",
	"PLAYER_PROP_LONGEST_COMPLETION": "longest_pass", "PLAYER_PROP_LONGEST_RECEPTION": "longest_reception", "PLAYER_PROP_LONGEST_RUSH": "longest_rush", "PLAYER_PROP_ANY_TIME_TOUCHDOWN": "touchdowns",
}

// ptoNBAExtra / ptoNFLExtra: categories beyond the original 15/18-topic
// scope (2026-12-01, user: rotate them through the 120-topic budget, soonest
// games first). Each maps only onto a key a bettable book already sells, with
// that key's settlement rule: quarters are regulation, so Q4 is PTO's
// *_FOURTH_QUARTER_NO_OT (PTO lists both); the 2nd half includes overtime
// (SPREAD_SECOND_HALF, never *_NO_OT), as every h2 key; team totals carry the
// team in the condition (parsePTOTopic resolves it, never guesses). A row in
// another shape is counted suspect and dropped (health suspect_rows).
var ptoNBAExtra = map[string]string{
	"SPREAD_FIRST_HALF": "h1_line", "TOTAL_GAME_POINTS_FIRST_HALF": "h1_total_points",
	"SPREAD_FIRST_QUARTER": "q1_line", "TOTAL_GAME_POINTS_FIRST_QUARTER": "q1_total_points",
	"SPREAD_SECOND_QUARTER": "q2_line", "TOTAL_GAME_POINTS_SECOND_QUARTER": "q2_total_points",
	"SPREAD_THIRD_QUARTER": "q3_line", "TOTAL_GAME_POINTS_THIRD_QUARTER": "q3_total_points",
	"SPREAD_FOURTH_QUARTER_NO_OT": "q4_line", "TOTAL_GAME_POINTS_FOURTH_QUARTER_NO_OT": "q4_total_points",
	"TOTAL_GAME_POINTS_TEAM": "team_total_points", "TOTAL_GAME_POINTS_TEAM_FIRST_HALF": "h1_team_total_points",
	"TOTAL_GAME_POINTS_TEAM_FIRST_QUARTER": "q1_team_total_points", "TOTAL_GAME_POINTS_TEAM_SECOND_QUARTER": "q2_team_total_points",
	"TOTAL_GAME_POINTS_TEAM_THIRD_QUARTER": "q3_team_total_points", "TOTAL_GAME_POINTS_TEAM_FOURTH_QUARTER_NO_OT": "q4_team_total_points",
	"PLAYER_PROP_POINTS_FIRST_QUARTER": "player_q1_points", "PLAYER_PROP_REBOUNDS_FIRST_QUARTER": "player_q1_rebounds",
	"PLAYER_PROP_ASSISTS_FIRST_QUARTER": "player_q1_assists", "PLAYER_PROP_STEALS_BLOCKS": "player_stl_blk",
}
var ptoNFLExtra = map[string]string{
	"SPREAD_FIRST_HALF": "h1_line", "TOTAL_GAME_POINTS_FIRST_HALF": "h1_total_points",
	"SPREAD_FIRST_QUARTER": "q1_line", "TOTAL_GAME_POINTS_FIRST_QUARTER": "q1_total_points",
	"SPREAD_SECOND_QUARTER": "q2_line", "TOTAL_GAME_POINTS_SECOND_QUARTER": "q2_total_points",
	"SPREAD_THIRD_QUARTER": "q3_line", "TOTAL_GAME_POINTS_THIRD_QUARTER": "q3_total_points",
	"SPREAD_FOURTH_QUARTER_NO_OT": "q4_line", "TOTAL_GAME_POINTS_FOURTH_QUARTER_NO_OT": "q4_total_points",
	"SPREAD_SECOND_HALF": "h2_line", "TOTAL_GAME_POINTS_SECOND_HALF": "h2_total_points",
	"TOTAL_GAME_POINTS_TEAM": "team_total_points", "TOTAL_GAME_POINTS_TEAM_FIRST_HALF": "h1_team_total_points",
	"TOTAL_GAME_POINTS_TEAM_FIRST_QUARTER": "q1_team_total_points",
	"TOTAL_GAME_TOUCHDOWNS": "total_touchdowns", "TOTAL_GAME_TOUCHDOWNS_FIRST_HALF": "h1_total_touchdowns",
	"TOTAL_GAME_TOUCHDOWNS_TEAM": "team_total_touchdowns", "TOTAL_GAME_TOUCHDOWNS_TEAM_FIRST_HALF": "h1_team_total_touchdowns",
	"PLAYER_PROP_RECEIVING_YARDS_FIRST_HALF": "player_h1_rec_yards", "PLAYER_PROP_TOTAL_RECEPTIONS_FIRST_HALF": "player_h1_receptions",
	"PLAYER_PROP_RUSHING_YARDS_FIRST_HALF": "player_h1_rush_yards", "PLAYER_PROP_PASSING_YARDS_FIRST_HALF": "player_h1_pass_yards",
	"PLAYER_PROP_PASSING_TOUCHDOWNS_FIRST_HALF": "player_h1_pass_tds", "PLAYER_PROP_ANY_TIME_TOUCHDOWN_FIRST_HALF": "player_h1_touchdowns",
}

// ptoCore: the original per-game scope (main lines + full-game player props),
// ranked ahead of the extras when topics rotate.
func ptoCore(sport, cat string) bool {
	if domain.IsSoccer(sport) {
		return true
	}
	switch cat {
	case "MONEY_LINE", "SPREAD", "TOTAL_GAME_POINTS":
		return true
	}
	if sport == "nfl" {
		return ptoNFL[cat] != ""
	}
	return ptoNBA[cat] != ""
}

// ptoSpread: a team-handicap category (full game or a period).
func ptoSpread(cat string) bool { return cat == "SPREAD" || strings.HasPrefix(cat, "SPREAD_") }

func ptoCategory(sport, cat string) string {
	if domain.IsSoccer(sport) {
		if stat := ptoEPLPlayers[cat]; stat != "" {
			return sport + "_player_" + stat
		}
		return map[string]string{"MONEY_LINE_NO_OT_3_WAY": sport + "_result", "TOTAL_GAME_POINTS_NO_OT": sport + "_total_goals", "SPREAD_NO_OT": sport + "_line"}[cat]
	}
	switch cat {
	case "MONEY_LINE":
		return "match_winner"
	case "SPREAD":
		return sport + "_line"
	case "TOTAL_GAME_POINTS":
		return sport + "_total_points"
	}
	rules := ptoNBA
	if sport == "nfl" {
		rules = ptoNFL
	}
	if key := rules[cat]; key != "" {
		return sport + "_player_" + key
	}
	extra := ptoNBAExtra
	if sport == "nfl" {
		extra = ptoNFLExtra
	}
	if key := extra[cat]; key != "" {
		return sport + "_" + key
	}
	return ""
}

type ptoGame struct {
	ID        string `json:"id"`
	Start     int64  `json:"startDateTime"`
	Completed bool   `json:"isCompleted"`
	Cancelled bool   `json:"isCancelled"`
	Away      struct {
		ID         json.RawMessage `json:"id"`
		Name, City string
	} `json:"awayTeam"`
	Home struct {
		ID         json.RawMessage `json:"id"`
		Name, City string
	} `json:"homeTeam"`
	Sport      string
	Categories []string
	Volume     float64
	Fixture    domain.Fixture
	Teams      map[string]string
}

func (g *ptoGame) normalize(now time.Time) bool {
	if g.Completed || g.Cancelled {
		return false
	}
	away, home := g.Away.City+" "+g.Away.Name, g.Home.City+" "+g.Home.Name
	if domain.IsSoccer(g.Sport) {
		away, home = g.Away.Name, g.Home.Name
	}
	f, ok := fixture(g.Sport, g.ID, away, home, time.Unix(g.Start, 0).UTC())
	if !ok || !eligible(f, now) {
		return false
	}
	g.Fixture = f
	g.Teams = map[string]string{ptoScalar(g.Away.ID): identity.Resolve(g.Sport, away), ptoScalar(g.Home.ID): identity.Resolve(g.Sport, home)}
	return len(g.Teams) == 2 && g.Teams[""] == ""
}
func ptoScalar(raw json.RawMessage) string {
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	if len(raw) == 0 || string(raw) == "null" {
		return ""
	}
	return string(raw)
}

// Whole games only: do not partially admit the next game to fill leftover slots.
func selectPTOGames(games []ptoGame, now time.Time, budget int) []ptoGame {
	ordered := append([]ptoGame{}, games...)
	sort.Slice(ordered, func(i, j int) bool {
		a, b := ordered[i], ordered[j]
		if a.Start != b.Start {
			return a.Start < b.Start
		}
		if a.Volume != b.Volume {
			return a.Volume > b.Volume
		}
		return a.ID < b.ID
	})
	var out []ptoGame
	for _, g := range ordered {
		if !eligible(g.Fixture, now) || len(g.Categories) == 0 {
			continue
		}
		if len(g.Categories) > budget {
			break
		}
		budget -= len(g.Categories)
		out = append(out, g)
	}
	return out
}

// Stable packing prevents a newly admitted game from needlessly resubscribing
// every topic. The game budget is global across NBA and NFL.
func packPTO(games []ptoGame, previous [3][]ptoauth.Subscription) [3][]ptoauth.Subscription {
	wanted := map[string]ptoauth.Subscription{}
	order := []string{}
	for _, g := range games {
		for _, cat := range g.Categories {
			s := ptoauth.Subscription{League: ptoLeague(g.Sport), Game: g.ID, Category: cat}
			wanted[s.Key()] = s
			order = append(order, s.Key())
		}
	}
	var out [3][]ptoauth.Subscription
	for i, slot := range previous {
		for _, s := range slot {
			if _, ok := wanted[s.Key()]; ok {
				out[i] = append(out[i], s)
				delete(wanted, s.Key())
			}
		}
	}
	for _, key := range order {
		if s, ok := wanted[key]; ok {
			for i := range out {
				if len(out[i]) < 40 {
					out[i] = append(out[i], s)
					break
				}
			}
		}
	}
	return out
}

type ptoCondition struct {
	Type   string          `json:"t"`
	Team   json.RawMessage `json:"tm"`
	Player json.RawMessage `json:"pl"`
	OU     string          `json:"ou"`
	Value  *float64        `json:"bv"`
	Max    *float64        `json:"bx"`
	Tie    bool            `json:"it"`
	One    json.RawMessage `json:"v1"`
	Two    json.RawMessage `json:"v2"`
}
type ptoListing struct {
	Site string    `json:"s"`
	Odds float64   `json:"o"`
	At   time.Time `json:"-"`
}
type ptoMarket struct {
	Hash       int64          `json:"h"`
	Conditions []ptoCondition `json:"c"`
	Listings   []ptoListing   `json:"l"`
}
type ptoFrame struct {
	Epoch   json.RawMessage `json:"e"`
	Version json.Number     `json:"v"`
	Base    *json.Number    `json:"b"`
	Full    bool            `json:"f"`
	Removed []int64         `json:"r"`
	Markets []*ptoMarket    `json:"m"`
	Updates []struct {
		Hash     int64        `json:"h"`
		Listings []ptoListing `json:"l"`
		Removed  []string     `json:"x"`
	} `json:"u"`
}
type ptoTopic struct {
	Epoch   string
	Version string
	Ready   bool
	Rows    map[int64]ptoMarket
	At      time.Time
}

// apply is transactional on continuity failures. An invalid delta never leaves
// a partly updated price cache eligible for pricing.
func (t *ptoTopic) apply(raw json.RawMessage, now time.Time) error {
	var f ptoFrame
	if err := json.Unmarshal(raw, &f); err != nil {
		return err
	}
	if f.Version == "" || len(f.Epoch) == 0 || string(f.Epoch) == "null" {
		return fmt.Errorf("missing epoch/version")
	}
	if !f.Full && (!t.Ready || t.Epoch != string(f.Epoch) || f.Base == nil || string(*f.Base) != t.Version) {
		return fmt.Errorf("delta continuity mismatch")
	}
	rows := map[int64]ptoMarket{}
	if !f.Full {
		for k, v := range t.Rows {
			rows[k] = v
		}
	}
	for _, k := range f.Removed {
		delete(rows, k)
	}
	for _, m := range f.Markets {
		if m != nil {
			rows[m.Hash] = *m
		}
	}
	for _, u := range f.Updates {
		m, ok := rows[u.Hash]
		if !ok {
			return fmt.Errorf("delta updates unknown market")
		}
		ls := map[string]ptoListing{}
		for _, l := range m.Listings {
			ls[l.Site] = l
		}
		for _, s := range u.Removed {
			delete(ls, s)
		}
		for _, l := range u.Listings {
			ls[l.Site] = l
		}
		m.Listings = nil
		sites := []string{}
		for s := range ls {
			sites = append(sites, s)
		}
		sort.Strings(sites)
		for _, s := range sites {
			m.Listings = append(m.Listings, ls[s])
		}
		rows[u.Hash] = m
	}
	// A topic delivery confirms availability of all its rows, but does not
	// change the source price timestamp of every book on every other row.
	for hash, row := range rows {
		old, exists := t.Rows[hash]
		prior := map[string]ptoListing{}
		if exists && t.Epoch == string(f.Epoch) && reflect.DeepEqual(old.Conditions, row.Conditions) {
			for _, listing := range old.Listings {
				prior[listing.Site] = listing
			}
		}
		row.Listings = append([]ptoListing(nil), row.Listings...)
		for i := range row.Listings {
			listing := &row.Listings[i]
			listing.At = now
			if previous, ok := prior[listing.Site]; ok && previous.Odds == listing.Odds && !previous.At.IsZero() {
				listing.At = previous.At
			}
		}
		rows[hash] = row
	}
	t.Epoch = string(f.Epoch)
	t.Version = string(f.Version)
	t.Rows = rows
	t.Ready = true
	t.At = now
	return nil
}

type PTOBook struct {
	ID       string `json:"id"`
	Name     string `json:"name"`
	Site     string `json:"site"`
	Bettable bool   `json:"bettable"`
}

func ptoBookID(site string) string {
	// Regional brands are separate venues, never replacements for our AU feeds.
	switch site {
	case "LADBROKES":
		return "ladbrokesuk"
	case "POINTS_BET", "POINTSBET":
		return "pointsbetca"
	}
	// PTO's BETR is the US pick'em product, not Australia's BetR sportsbook.
	if site == "BETR" {
		return "betrpicks"
	}
	return domain.BookID(site)
}

func ptoBookName(id, name string) string {
	switch id {
	case "ladbrokesuk":
		return "Ladbrokes UK"
	case "pointsbetca":
		return "PointsBet CA"
	}
	return name
}
func ptoBettable(id string) bool {
	// A screen's catalogue must not expand the user's Australian/Polymarket
	// execution allowlist. Keep other books' quotes for display and recording.
	return fair.Default().Bettable[id]
}
func ptoVariant(raw json.RawMessage) bool { s := ptoScalar(raw); return s != "" && s != "0" }

func parsePTOTopic(g ptoGame, category string, t ptoTopic, players map[string]string, books map[string]PTOBook) (map[string][]domain.Quote, int) {
	if domain.IsSoccer(g.Sport) && !strings.Contains(ptoCategory(g.Sport, category), "_player_") {
		return parsePTOEPL(g, category, t, books)
	}
	out := map[string][]domain.Quote{}
	groups := map[string]map[string]domain.Quote{}
	suspect := 0
	market := ptoCategory(g.Sport, category)
	if market == "" {
		return out, 0
	}
	for _, m := range t.Rows {
		if len(m.Conditions) != 1 {
			suspect++
			continue
		}
		c := m.Conditions[0]
		if c.Type != category || c.Tie || c.Max != nil || ptoVariant(c.One) || ptoVariant(c.Two) {
			suspect++
			continue
		}
		team := g.Teams[ptoScalar(c.Team)]
		player := ""
		side := -1
		line := 0.0
		teamTotal := strings.Contains(market, "_team_total_")
		if category == "MONEY_LINE" || ptoSpread(category) {
			if team == g.Fixture.TeamA {
				side = 0
			} else if team == g.Fixture.TeamB {
				side = 1
			} else {
				suspect++
				continue
			}
			if ptoSpread(category) {
				if c.Value == nil {
					suspect++
					continue
				}
				line = *c.Value
				if side == 1 {
					line = -line
				}
			}
		} else {
			if c.OU == "OVER" {
				side = 0
			} else if c.OU == "UNDER" {
				side = 1
			} else {
				suspect++
				continue
			}
			if c.Value == nil {
				suspect++
				continue
			}
			line = *c.Value
			if teamTotal {
				// The team's own total: its team must be one of this game's.
				if team != g.Fixture.TeamA && team != g.Fixture.TeamB || team == "" {
					suspect++
					continue
				}
				player = team
			}
			if strings.HasPrefix(category, "PLAYER_PROP_") {
				player = players[ptoScalar(c.Player)]
				if domain.IsSoccer(g.Sport) {
					player = eplPlayerName(player)
				}
				if player == "" {
					continue
				}
			}
		}
		if side < 0 || !domain.Finite(line) {
			suspect++
			continue
		}
		// Milestone/binary props must use the same half-line as existing feeds.
		if (strings.HasSuffix(market, "_double_double") || strings.HasSuffix(market, "_triple_double")) && line != .5 {
			suspect++
			continue
		}
		for _, l := range m.Listings {
			book, ok := books[l.Site]
			if !ok {
				continue
			}
			odds := american(l.Odds)
			if !domain.Finite(odds) || odds <= 1 {
				continue
			}
			var q domain.Quote
			if category == "MONEY_LINE" {
				q = domain.Quote{Fixture: g.ID, Market: market, Legs: [3]domain.Leg{{Label: g.Fixture.NameA}, {Label: g.Fixture.NameB}}, EVEligible: true, Observed: t.At}
			}
			if ptoSpread(category) {
				q, _ = spread(g.Fixture, market, g.Fixture.TeamA, line, domain.Leg{}, domain.Leg{}, t.At)
			}
			if category != "MONEY_LINE" && !ptoSpread(category) {
				q = total(g.Fixture, market, player, line, domain.Leg{}, domain.Leg{}, t.At)
			}
			if groups[book.ID] == nil {
				groups[book.ID] = map[string]domain.Quote{}
			}
			key := q.Identity()
			if old, ok := groups[book.ID][key]; ok {
				q = old
			}
			label := q.Legs[side].Label
			sourceAt := l.At
			if sourceAt.IsZero() {
				sourceAt = t.At
			}
			// A conflicting duplicate listing is suspect; the newer price stands,
			// never whichever row happened to come first.
			if prev := q.Legs[side]; prev.Odds > 1 && math.Abs(prev.Odds-odds) > 1e-8 {
				suspect++
				if !sourceAt.After(prev.SourceAt) {
					continue
				}
			}
			q.Legs[side] = domain.Leg{Label: label, Odds: odds, Via: "PickTheOdds", SourceAt: sourceAt}
			// mw/al currency and units have not been established; no invented depth.
			groups[book.ID][key] = q
		}
	}
	for book, qs := range groups {
		keys := []string{}
		for k := range qs {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			out[book] = append(out[book], qs[k])
		}
	}
	return out, suspect
}

func ptoPlayerID(sport string, id json.RawMessage) string { return sport + ":" + ptoScalar(id) }
func ptoPlayerKey(name string) string {
	// Validate the source's full spelling before applying cross-feed aliases:
	// D'Andre is a full given name even when its canonical spelling has a space.
	key := identity.Normalize(strings.NewReplacer(".", "", "'", "", "’", "", "`", "").Replace(name), false)
	// Initial-only names never join an unrelated full name.
	if len(strings.Fields(key)) < 2 {
		return ""
	}
	for _, part := range strings.Fields(key) {
		if len(part) == 1 {
			return ""
		}
	}
	return key
}
func ptoID(n int64) string { return strconv.FormatInt(n, 10) }

func ptoPlayerBase(s string) (string, string) {
	ts := strings.Fields(s)
	if len(ts) < 2 {
		return "", ""
	}
	suffix := ""
	switch ts[len(ts)-1] {
	case "jr", "sr", "ii", "iii", "iv", "v":
		suffix = ts[len(ts)-1]
		ts = ts[:len(ts)-1]
	}
	if len(ts) < 2 {
		return "", ""
	}
	for _, t := range ts {
		if len(t) < 2 {
			return "", ""
		}
	}
	return strings.Join(ts, " "), suffix
}
func ptoMatchPlayers(players map[string]string, known []string) map[string]string {
	out := map[string]string{}
	exact := map[string]bool{}
	for _, name := range known {
		exact[name] = true
	}
	for id, name := range players {
		out[id] = identity.Player(name)
		if exact[name] {
			continue
		}
		base, suffix := ptoPlayerBase(name)
		if base == "" {
			continue
		}
		matches := map[string]bool{}
		for _, candidate := range known {
			if strings.ReplaceAll(name, " ", "") == strings.ReplaceAll(candidate, " ", "") {
				matches[candidate] = true
				continue
			}
			other, os := ptoPlayerBase(candidate)
			if strings.ReplaceAll(base, " ", "") == strings.ReplaceAll(other, " ", "") && (suffix == "" || os == "") {
				matches[candidate] = true
			}
		}
		if len(matches) == 1 {
			for candidate := range matches {
				out[id] = candidate
			}
		} else if len(matches) > 1 {
			out[id] = ""
		}
	}
	return out
}
