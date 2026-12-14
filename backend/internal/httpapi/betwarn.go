package httpapi

// Warnings shown on the bet slip before a placed bet is recorded:
//
//   - balance: the stake is more than the book's logged cash (deposits -
//     withdrawals + settled P/L - open cash stakes; Bet log's "Cash
//     available"). Not a live account balance.
//   - conflict: an OPEN bet already logged on the same game at the same book
//     that pulls the other way -- a player's Over vs the other team's
//     moneyline, their Under vs their own team's, Over vs Under on one total, the
//     other side of one market at any line. Books read a same-game hedge as
//     arbing, and the pair mostly cancels anyway.
//
// Each bet is reduced to a lean on up to three axes: team (+1 = team A),
// scoring (+1 = more points) and one player (+1 = Over). Two bets conflict when
// they oppose on some shared axis and agree on none, so a player Over against
// the other team's team-total Over (opposed on team, agreed on scoring) is
// left alone: that one is mixed, not a hedge. Warnings never block recording.

import (
	"bookviewer/internal/domain"
	"encoding/json"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"golang.org/x/text/unicode/norm"
)

type betLean struct {
	team, scoring int    // +1/-1, 0 = no lean
	player        string // normalized subject of a player prop
	playerDir     int
	unresolved    bool // a player prop whose team couldn't be read
}

// leanStats: player stats whose Over also means more game scoring.
var leanScoringStats = []string{"points", "pra", "pts_", "threes", "yards", "touchdowns", "receptions", "goals", "shots", "completions"}

// leanReversedStats: an Over on these is against the player's own team.
var leanReversedStats = map[string]bool{"interceptions": true}

func marketLean(sport, key, subject string, side int, teamA, teamB string, players *playerTeams) betLean {
	sign := func(b bool) int {
		if b {
			return 1
		}
		return -1
	}
	over := side == 0
	switch {
	case strings.Contains(key, "_player_"):
		stat := key[strings.Index(key, "_player_")+len("_player_"):]
		l := betLean{player: strings.Join(normPlayer(subject), " "), playerDir: sign(over)}
		for _, s := range leanScoringStats {
			if strings.Contains(stat, s) && !leanReversedStats[stat] {
				l.scoring = sign(over)
				break
			}
		}
		team := players.team(sport, subject, teamA, teamB)
		switch team {
		case "":
			l.unresolved = true
		case teamA:
			l.team = sign(over != leanReversedStats[stat])
		case teamB:
			l.team = -sign(over != leanReversedStats[stat])
		}
		return l
	case domain.IsSoccer(sport) && strings.HasSuffix(key, "_result"):
		if side == 2 {
			return betLean{}
		}
		return betLean{team: sign(side == 0)}
	case key == "match_winner" || strings.HasSuffix(key, "_moneyline") || strings.HasSuffix(key, "_line"):
		return betLean{team: sign(side == 0)}
	case strings.Contains(key, "team_total"):
		l := betLean{scoring: sign(over)}
		switch strings.ToUpper(subject) {
		case teamA:
			l.team = sign(over)
		case teamB:
			l.team = -sign(over)
		}
		return l
	case strings.Contains(key, "_total") && !strings.Contains(key, "odd_even"):
		return betLean{scoring: sign(over)}
	}
	return betLean{}
}

// leanConflict says why two leans pull against each other, or "".
func leanConflict(n, e betLean, teamName func(int) string) string {
	var opposed []string
	agreed := false
	check := func(a, b int, why string) {
		if a == 0 || b == 0 {
			return
		}
		if a == b {
			agreed = true
		} else {
			opposed = append(opposed, why)
		}
	}
	check(n.team, e.team, "this backs "+teamName(n.team)+", it backs "+teamName(e.team))
	check(n.scoring, e.scoring, "opposite way on scoring")
	if n.player != "" && n.player == e.player {
		check(n.playerDir, e.playerDir, "opposite way on "+n.player)
	}
	if agreed || len(opposed) == 0 {
		return ""
	}
	return strings.Join(opposed, "; ")
}

// normPlayer: lowercase, accents/punctuation stripped, Jr/Sr/II dropped.
func normPlayer(s string) []string {
	s = norm.NFD.String(strings.ToLower(s))
	var b strings.Builder
	for _, r := range s {
		switch {
		case unicode.Is(unicode.Mn, r), r == '.', r == '\'', r == '’':
		case unicode.IsLetter(r) || unicode.IsDigit(r):
			b.WriteRune(r)
		default:
			b.WriteByte(' ')
		}
	}
	var out []string
	for _, t := range strings.Fields(b.String()) {
		switch t {
		case "jr", "sr", "ii", "iii", "iv", "v":
		default:
			out = append(out, t)
		}
	}
	return out
}

// playerTeams reads each player's most recent team off research/results.json
// (the box scores of finished games), reloaded when the file changes.
type playerTeams struct {
	path  string
	mu    sync.Mutex
	mod   time.Time
	teams map[string]map[string]seenTeam // sport -> normalized name -> latest team
}
type seenTeam struct {
	team string
	at   float64
}

func (p *playerTeams) load() map[string]map[string]seenTeam {
	if p == nil || p.path == "" {
		return nil
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	st, err := os.Stat(p.path)
	if err != nil {
		return p.teams
	}
	if st.ModTime().Equal(p.mod) && p.teams != nil {
		return p.teams
	}
	raw, err := os.ReadFile(p.path)
	if err != nil {
		return p.teams
	}
	var doc map[string]struct {
		Sport   string  `json:"sport"`
		Start   float64 `json:"start_ts"`
		Players map[string]struct {
			Name string `json:"name"`
			Team string `json:"team"`
		} `json:"players"`
	}
	if json.Unmarshal(raw, &doc) != nil {
		return p.teams
	}
	out := map[string]map[string]seenTeam{}
	for _, g := range doc {
		if out[g.Sport] == nil {
			out[g.Sport] = map[string]seenTeam{}
		}
		for _, pl := range g.Players {
			key := strings.Join(normPlayer(pl.Name), " ")
			if key == "" || pl.Team == "" {
				continue
			}
			if prev, ok := out[g.Sport][key]; !ok || g.Start > prev.at {
				out[g.Sport][key] = seenTeam{pl.Team, g.Start}
			}
		}
	}
	p.teams, p.mod = out, st.ModTime()
	return out
}

// team is subject's team in this game: their latest recorded team when it is
// one of the two playing, else a unique same-surname, same-initial player of
// either side ("cam whitmore" / "Cameron Whitmore"). "" = unknown.
func (p *playerTeams) team(sport, subject, teamA, teamB string) string {
	byName := p.load()[sport]
	toks := normPlayer(subject)
	if len(toks) == 0 || byName == nil {
		return ""
	}
	if s, ok := byName[strings.Join(toks, " ")]; ok {
		if s.team == teamA || s.team == teamB {
			return s.team
		}
		return ""
	}
	found := ""
	for name, s := range byName {
		if s.team != teamA && s.team != teamB {
			continue
		}
		o := strings.Fields(name)
		if o[len(o)-1] != toks[len(toks)-1] || o[0][0] != toks[0][0] {
			continue
		}
		if found != "" && found != s.team {
			return ""
		}
		found = s.team
	}
	return found
}

// loggedMarket is the game identity of a bet recorded from the board: its
// own fields, else (bets recorded before those existed) its entry snapshot.
type loggedMarket struct {
	fixture, sport, key, subject, teamA, teamB string
	side                                       int
}

func betMarket(r logRow) (loggedMarket, bool) {
	side, err := strconv.Atoi(r["side"])
	if err != nil {
		return loggedMarket{}, false
	}
	if r["fixture_id"] != "" {
		return loggedMarket{r["fixture_id"], r["sport"], r["market"], r["subject"], r["team_a"], r["team_b"], side}, true
	}
	if r["entry_snapshot"] == "" {
		return loggedMarket{}, false
	}
	var snap struct {
		Market domain.Market `json:"market"`
	}
	if json.Unmarshal([]byte(r["entry_snapshot"]), &snap) != nil || snap.Market.Fixture.ID == "" {
		return loggedMarket{}, false
	}
	m := snap.Market
	return loggedMarket{m.Fixture.ID, m.Fixture.Sport, m.Key, m.Subject, m.Fixture.TeamA, m.Fixture.TeamB, side}, true
}

type betConflict struct {
	ID        string `json:"id"`
	Market    string `json:"market"`
	Selection string `json:"selection"`
	Price     string `json:"price"`
	Stake     string `json:"stake"`
	Placed    string `json:"created_at"`
	Reason    string `json:"reason"`
}
type betCheck struct {
	Book      string        `json:"book"`
	Cash      float64       `json:"cash_available"`
	Recorded  bool          `json:"balance_recorded"` // any deposit/withdrawal/bet logged at this book
	Conflicts []betConflict `json:"conflicts"`
	// Duplicates: bets already logged on this same selection (market type,
	// subject, side) of this game at any book or line (evflags.go).
	Duplicates []flaggedBet `json:"duplicates"`
	Notes      []string     `json:"notes"`
}

// check reports the book's logged cash and every open same-game bet at the
// same book that pulls against m/side.
func (s *BetLogStore) check(m domain.Market, book string, side int) betCheck {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := betCheck{Book: book, Conflicts: []betConflict{}, Duplicates: []flaggedBet{}, Notes: []string{}}
	var bets, ledger []logRow
	for _, r := range s.data.Bets {
		if r["status"] == "flagged" {
			continue
		}
		if r["bookie"] == book {
			bets = append(bets, r)
		}
		if r["status"] == "void" {
			continue
		}
		if e, ok := betMarket(r); ok && e.fixture == m.Fixture.ID && e.key == m.Key && e.side == side && strings.EqualFold(e.subject, m.Subject) {
			out.Duplicates = append(out.Duplicates, flagged(r))
		}
	}
	for _, r := range s.data.Ledger {
		if r["bookie"] == book {
			ledger = append(ledger, r)
		}
	}
	out.Recorded = len(bets)+len(ledger) > 0
	out.Cash = logSummary(bets, ledger)["cash_available"]

	f := m.Fixture
	teamName := func(t int) string {
		if t > 0 {
			return f.NameA
		}
		return f.NameB
	}
	n := marketLean(f.Sport, m.Key, m.Subject, side, f.TeamA, f.TeamB, s.players)
	unresolved := n.unresolved
	for _, r := range bets {
		if r["status"] != "open" {
			continue
		}
		e, ok := betMarket(r)
		if !ok || e.fixture != f.ID {
			continue
		}
		reason := ""
		if e.key == m.Key && strings.EqualFold(e.subject, m.Subject) && e.side != side {
			reason = "the other side of the same market"
		} else {
			el := marketLean(e.sport, e.key, e.subject, e.side, e.teamA, e.teamB, s.players)
			unresolved = unresolved || el.unresolved
			reason = leanConflict(n, el, teamName)
		}
		if reason != "" {
			out.Conflicts = append(out.Conflicts, betConflict{r["id"], r["market"], r["selection"], r["price"], r["stake"], r["created_at"], reason})
		}
	}
	sort.Slice(out.Conflicts, func(i, j int) bool { return out.Conflicts[i].Placed > out.Conflicts[j].Placed })
	if unresolved {
		out.Notes = append(out.Notes, "Couldn't tell which team a player here plays for (no box score on record), so that bet's team lean isn't checked.")
	}
	return out
}

func betCheckRoute(mux *http.ServeMux, svc interface {
	Detail(string, time.Time) (domain.Market, bool)
}, store *BetLogStore, respond func(http.ResponseWriter, any)) {
	mux.HandleFunc("GET /api/bet-log/check", func(w http.ResponseWriter, r *http.Request) {
		qs := r.URL.Query()
		side, err := strconv.Atoi(qs.Get("side"))
		book := qs.Get("book")
		m, ok := svc.Detail(qs.Get("market"), time.Now())
		if err != nil || book == "" || !ok || side < 0 || side >= domain.OutcomeCount(m.Key) {
			http.Error(w, "Unknown market, book or side", 400)
			return
		}
		respond(w, store.check(m, book, side))
	})
}
