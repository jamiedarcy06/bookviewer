package identity

import (
	"os"
	"sort"
	"strings"
	"sync"
)

// Tennis identity is the CURRENT tour draws, not a fixed table.
//
// User's call (2026-12-01): tennis only for big games -- ATP/WTA tour main
// draws (Grand Slams, Finals, 1000s, 500s, 250s, United Cup), never
// qualifying, Challengers, ITF, WTA 125s or exhibitions, so the books don't
// see an account picking them off on small matches. The pool is every player
// in the main SINGLES draw of a tour event running now (feeds.TennisSchedule
// reads it off ESPN's ATP/WTA scoreboards; WTA 125s are dropped by the WTA's
// own calendar level). A venue's name resolves only to a pool player, and a
// fixture exists only when both players are in the same event's main draw
// (TennisGame) -- so a Challenger, a qualifier or an exhibition never even
// resolves, and no feed fetches, streams or prices it.
//
// A pool player is "{TOUR}-{espn athlete id}". Names match on the player's
// whole surname plus, where the venue gives one, a compatible first name or
// initial ("Carlos Alcaraz", "Alcaraz C.", "C. Alcaraz", "Alcaraz, Carlos",
// Kalshi's bare "Alcaraz", "Zhang Zhizhen" for ESPN's "Zhizhen Zhang"), and
// must be UNIQUE in the pool: two Cerundolos and a bare "Cerundolo" resolve
// to nothing. The pool is a few hundred players at most, so a surname is
// nearly always decisive; when it isn't, the miss is logged, never guessed.
type TennisPlayer struct {
	Code  string `json:"code"`
	First string `json:"first"`
	Last  string `json:"last"`
	Name  string `json:"name"`
}

type TennisEvent struct {
	ID      string   `json:"id"`
	Tour    string   `json:"tour"`
	Name    string   `json:"name"`
	Level   string   `json:"level"`
	Players []string `json:"players"`
}

type tennisEntry struct {
	TennisPlayer
	last  []string
	first []string
}

type tennisPool struct {
	players map[string]*tennisEntry
	events  map[string][]string // player code -> event ids
	list    []TennisEvent
	byLast  map[string][]*tennisEntry
}

var tennisMu sync.RWMutex
var tennis = &tennisPool{players: map[string]*tennisEntry{}, events: map[string][]string{}, byLast: map[string][]*tennisEntry{}}

// AllTennisMatches (BOOKVIEWER_TENNIS_ALL_MATCHES=1) turns the same-draw gate
// off: any two pool players make a fixture. Offline audits only (with a pool
// built from a reference venue, scripts can check every venue's shapes on
// Challenger/ITF slates); the server's pool is still main draws only.
var AllTennisMatches = os.Getenv("BOOKVIEWER_TENNIS_ALL_MATCHES") == "1"

// SetTennisPool replaces the pool whole. An event's players must already be
// main-draw singles only.
func SetTennisPool(players []TennisPlayer, events []TennisEvent) {
	p := &tennisPool{players: map[string]*tennisEntry{}, events: map[string][]string{}, byLast: map[string][]*tennisEntry{}}
	for _, x := range players {
		if x.Code == "" || x.Last == "" {
			continue
		}
		e := &tennisEntry{TennisPlayer: x, last: tennisTokens(x.Last), first: tennisTokens(x.First)}
		if len(e.last) == 0 {
			continue
		}
		if e.Name == "" {
			e.Name = strings.TrimSpace(x.First + " " + x.Last)
		}
		p.players[x.Code] = e
		p.byLast[e.last[len(e.last)-1]] = append(p.byLast[e.last[len(e.last)-1]], e)
	}
	for _, ev := range events {
		p.list = append(p.list, ev)
		for _, c := range ev.Players {
			p.events[c] = append(p.events[c], ev.ID)
		}
	}
	tennisMu.Lock()
	tennis = p
	tennisMu.Unlock()
}

// TennisPool is the current pool: players by code and the events.
func TennisPool() (map[string]TennisPlayer, []TennisEvent) {
	tennisMu.RLock()
	defer tennisMu.RUnlock()
	out := make(map[string]TennisPlayer, len(tennis.players))
	for c, e := range tennis.players {
		out[c] = e.TennisPlayer
	}
	return out, append([]TennisEvent{}, tennis.list...)
}

func tennisTokens(s string) []string {
	return strings.Fields(Normalize(strings.ReplaceAll(s, "-", " "), false))
}

// tennisName strips what venues wrap a player's name in: seeds "[1]", "(1)",
// country codes "(USA)" (Normalize drops parentheses), "Q"/"WC"/"LL"/"PR"
// entry tags, and a trailing "Jr".
func tennisName(name string) []string {
	name = strings.NewReplacer("[", "(", "]", ")").Replace(name)
	ts := tennisTokens(name)
	out := ts[:0]
	for _, t := range ts {
		switch t {
		case "q", "wc", "ll", "pr", "se", "alt":
			if len(ts) > 2 {
				continue
			}
		}
		if len(t) > 0 && t[0] >= '0' && t[0] <= '9' {
			continue
		}
		out = append(out, t)
	}
	return out
}

// firstOK: every leftover token is one of the player's given names, an
// initial of one, a 3+-letter prefix either way ("Alex"/"Alexander"), or a
// 4+-letter name sharing its first three letters. The surname has already
// matched and the hit must be unique in the pool, so this only decides
// between a given-name variant and a different person ("Ivan Medvedev").
func firstOK(rest, first []string) bool {
	for _, r := range rest {
		ok := false
		for _, f := range first {
			switch {
			case r == f:
				ok = true
			case len(r) == 1 && f[0] == r[0]:
				ok = true
			case len(r) >= 3 && len(f) >= 3 && (strings.HasPrefix(f, r) || strings.HasPrefix(r, f)):
				ok = true
			case len(r) >= 4 && len(f) >= 4 && r[:3] == f[:3]:
				// A transliteration of the same given name ("Danil"/"Daniil",
				// "Aleksandr"/"Alexander" fails this and stays a miss).
				ok = true
			}
		}
		// "JM" for Juan Manuel, "AA" for... joined initials.
		if !ok && len(r) == len(first) && len(r) > 1 && len(r) <= 3 {
			ok = true
			for i, f := range first {
				if f[0] != r[i] {
					ok = false
				}
			}
		}
		if !ok {
			return false
		}
	}
	return true
}

// lastRun finds the player's surname tokens as a contiguous run in ts (or
// squeezed: "augeraliassime"), returning the tokens around it.
func lastRun(ts, last []string) ([]string, bool) {
	n := len(last)
	for i := 0; i+n <= len(ts); i++ {
		match := true
		for j := range last {
			if ts[i+j] != last[j] {
				match = false
				break
			}
		}
		if match {
			return append(append([]string{}, ts[:i]...), ts[i+n:]...), true
		}
	}
	joined := strings.Join(last, "")
	if n > 1 {
		for i, t := range ts {
			if t == joined {
				return append(append([]string{}, ts[:i]...), ts[i+1:]...), true
			}
		}
	}
	return nil, false
}

func resolveTennis(name string) string {
	ts := tennisName(name)
	if len(ts) == 0 {
		return ""
	}
	tennisMu.RLock()
	p := tennis
	tennisMu.RUnlock()
	if e := p.players[strings.TrimSpace(name)]; e != nil {
		return e.Code
	}
	if e := p.players[strings.ToUpper(strings.TrimSpace(name))]; e != nil {
		return e.Code
	}
	seen := map[*tennisEntry]bool{}
	hit := ""
	for _, t := range ts {
		for _, s := range []string{t} {
			for _, e := range p.byLast[s] {
				if seen[e] {
					continue
				}
				seen[e] = true
				rest, ok := lastRun(ts, e.last)
				if !ok || !firstOK(rest, e.first) {
					continue
				}
				if hit != "" && hit != e.Code {
					return ""
				}
				hit = e.Code
			}
		}
	}
	if hit != "" {
		return hit
	}
	// Squeezed compound surname written as one token ("Augeraliassime").
	for _, e := range p.players {
		if len(e.last) > 1 && !seen[e] {
			if rest, ok := lastRun(ts, e.last); ok && firstOK(rest, e.first) {
				if hit != "" && hit != e.Code {
					return ""
				}
				hit = e.Code
			}
		}
	}
	return hit
}

func tennisDisplay(code string) string {
	tennisMu.RLock()
	defer tennisMu.RUnlock()
	if e := tennis.players[code]; e != nil {
		return e.Name
	}
	return ""
}

// TennisGame is the big-games gate: both players in the main singles draw of
// one tour event running now.
func TennisGame(a, b string) bool {
	tennisMu.RLock()
	defer tennisMu.RUnlock()
	if tennis.players[a] == nil || tennis.players[b] == nil {
		return false
	}
	if AllTennisMatches {
		return true
	}
	for _, x := range tennis.events[a] {
		for _, y := range tennis.events[b] {
			if x == y {
				return true
			}
		}
	}
	return false
}

// TennisEventOf names the event a fixture's pair share ("" if none).
func TennisEventOf(a, b string) string {
	tennisMu.RLock()
	defer tennisMu.RUnlock()
	ids := map[string]bool{}
	for _, x := range tennis.events[a] {
		ids[x] = true
	}
	for _, y := range tennis.events[b] {
		if ids[y] {
			for _, ev := range tennis.list {
				if ev.ID == y {
					return ev.Name
				}
			}
		}
	}
	return ""
}

// TennisPlayerCodes lists the pool, sorted (tests, health).
func TennisPlayerCodes() []string {
	tennisMu.RLock()
	defer tennisMu.RUnlock()
	out := make([]string, 0, len(tennis.players))
	for c := range tennis.players {
		out = append(out, c)
	}
	sort.Strings(out)
	return out
}

// SetTennisAuditPool makes a pool from one reference venue's full names
// ("Given Names Surname"; a compound surname is read as its last word, close
// enough for an audit) with every pair admitted (AllTennisMatches). Offline
// audits and tests only: the off-season has no tour draw to check venues
// against, but Challenger/ITF slates carry the same market shapes.
func SetTennisAuditPool(names []string) {
	AllTennisMatches = true
	var ps []TennisPlayer
	seen := map[string]bool{}
	for _, n := range names {
		parts := strings.Fields(n)
		if len(parts) < 2 || strings.ContainsAny(n, "/&") {
			continue
		}
		code := "X-" + strings.ReplaceAll(Normalize(n, false), " ", "_")
		if seen[code] {
			continue
		}
		seen[code] = true
		ps = append(ps, TennisPlayer{Code: code, First: strings.Join(parts[:len(parts)-1], " "), Last: parts[len(parts)-1], Name: n})
	}
	SetTennisPool(ps, nil)
}

// TennisLoose resolves a name INSIDE one match to one of its two players
// (a, b): the surname must match, and each leftover token only has to be a
// prefix of one of the player's given names (Betfair's in-match "Vero
// Podrez", "Je Bouzas Maneiro"). Unique between the two, else "".
func TennisLoose(name, a, b string) string {
	if c := resolveTennis(name); c == a || c == b {
		return c
	}
	ts := tennisName(name)
	tennisMu.RLock()
	p := tennis
	tennisMu.RUnlock()
	hit := ""
	for _, code := range []string{a, b} {
		e := p.players[code]
		if e == nil {
			continue
		}
		rest, ok := lastRun(ts, e.last)
		if !ok {
			continue
		}
		good := true
		for _, r := range rest {
			match := false
			for _, f := range e.first {
				if strings.HasPrefix(f, r) {
					match = true
				}
			}
			if !match {
				good = false
			}
		}
		if !good {
			continue
		}
		if hit != "" {
			return ""
		}
		hit = code
	}
	return hit
}
