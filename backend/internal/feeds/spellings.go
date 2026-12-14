package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"sort"
	"strings"
	"sync"
	"time"
)

// Spellings folds player-name variants a venue's own batch can prove, or that
// the names every other venue uses on the same game can, before the batch
// reaches the engine. engine.reconcilePlayers then sees one spelling per
// player per book. It lives here, ahead of the engine, so the engine (and
// with it the research archive's profile) is untouched; the journal records
// the folded names, so a replay sees exactly what the live engine saw.
//
// Found by the /mappings orphan list, 2026-11-22:
//
//   - A book can print one player two ways on one card: TAB's scorer list
//     says "Brian Thomas" next to its own "Brian Thomas Jr" receiving props
//     (also John Metchie / III, Marvin Mims / Jr, Joe Milton / III, Ollie
//     Gordon / II, Travis Etienne / Jr, Kevin Coleman / Jr), BestBook's
//     "Harrison Wallace III" next to "Harrison Wallace", "N Alexander Walker"
//     next to "Nickeil Alexander Walker". The engine never folds a name the
//     same book also lists (one book naming "Jay X" and "Jaylen X" proves two
//     people), so these stayed split. Within one book's batch for one game a
//     name and the same name plus a suffix are one player (suffixFold); on a
//     screen feed that merges many books' spellings, so is an initial and the
//     one full name it fits (initialFold).
//
//   - EPL: Novig names players by full legal name ("Bruno Miguel Borges
//     Fernandes", "Matheus Santos Carneiro da Cunha", "Jose Diogo Dalot
//     Teixeira"), TAB and PointsBet by short forms ("Brooke N Cuffy", "LG
//     Douath", "Van Dijk"). None of those meets anyone in the engine. eplFold
//     maps such a name onto the one name at least two OTHER venues use on the
//     same game that it contracts or expands to (eplCompatible) -- never
//     when two fit, never onto a one-venue name, never a name other venues
//     already use themselves.
type Spellings struct {
	mu    sync.Mutex
	games map[string][]*spellGame // sport|teamA|teamB -> games by start
}

type spellGame struct {
	start time.Time
	seen  time.Time
	names map[string]map[string]time.Time // subject -> venue -> last seen
}

// screenVenues merge several books' spellings into one batch.
var screenVenues = map[string]bool{"bestbook": true, "fourcodds": true}

const spellKeep = 6 * time.Hour

func (s *Spellings) Fold(b domain.Batch) domain.Batch {
	if len(b.Quotes) == 0 {
		return b
	}
	fixtures := map[string]domain.Fixture{}
	for _, f := range b.Fixtures {
		fixtures[f.ID] = f
	}
	// Per raw fixture: the batch's own player names.
	own := map[string]map[string]bool{}
	for _, q := range b.Quotes {
		if q.Subject == "" || !strings.Contains(q.Market, "_player_") || !identity.IndividualPlayer(q.Subject) {
			continue
		}
		if own[q.Fixture] == nil {
			own[q.Fixture] = map[string]bool{}
		}
		own[q.Fixture][q.Subject] = true
	}
	if len(own) == 0 {
		return b
	}
	now := time.Now()
	s.mu.Lock()
	defer s.mu.Unlock()
	maps := map[string]map[string]string{}
	for fid, names := range own {
		m := suffixFold(names)
		if screenVenues[b.Venue] {
			for k, v := range initialFold(names, m) {
				m[k] = v
			}
		}
		f, ok := fixtures[fid]
		var g *spellGame
		if ok && domain.IsSoccer(f.Sport) { // only the EPL rule reads other venues' names
			g = s.game(f, now)
		}
		if g != nil {
			for k, v := range eplFold(names, m, g, b.Venue) {
				m[k] = v
			}
		}
		if g != nil {
			for n := range names {
				c := n
				if m[n] != "" {
					c = m[n]
				}
				if g.names[c] == nil {
					g.names[c] = map[string]time.Time{}
				}
				g.names[c][b.Venue] = now
			}
		}
		if len(m) > 0 {
			maps[fid] = m
		}
	}
	if len(maps) == 0 {
		return b
	}
	// Never mutate a cached batch's slice (TAB/Kambi card caches reuse it).
	out := make([]domain.Quote, len(b.Quotes))
	copy(out, b.Quotes)
	changed := false
	for i, q := range out {
		c := maps[q.Fixture][q.Subject]
		if c == "" || !strings.Contains(q.Market, "_player_") {
			continue
		}
		for j, l := range q.Legs {
			if strings.HasPrefix(l.Label, q.Subject+" ") {
				q.Legs[j].Label = c + l.Label[len(q.Subject):]
			} else if l.Label == q.Subject {
				q.Legs[j].Label = c
			}
		}
		q.Subject = c
		out[i] = q
		changed = true
	}
	if !changed {
		return b
	}
	b.Quotes = uniqueQuotes(out)
	return b
}

// game finds (or opens) the registry entry for f, pruning stale games.
func (s *Spellings) game(f domain.Fixture, now time.Time) *spellGame {
	if s.games == nil {
		s.games = map[string][]*spellGame{}
	}
	key := f.Sport + "|" + f.TeamA + "|" + f.TeamB
	list := s.games[key][:0]
	var hit *spellGame
	for _, g := range s.games[key] {
		if now.Sub(g.seen) > spellKeep {
			continue
		}
		list = append(list, g)
		// Books stamp one game up to hours apart (TBA kickoffs, early slots).
		if d := g.start.Sub(f.Start); d < 12*time.Hour && d > -12*time.Hour && hit == nil {
			hit = g
		}
	}
	if hit == nil {
		hit = &spellGame{start: f.Start, names: map[string]map[string]time.Time{}}
		list = append(list, hit)
	}
	hit.seen = now
	for n, vs := range hit.names {
		for v, at := range vs {
			if now.Sub(at) > spellKeep {
				delete(vs, v)
			}
		}
		if len(vs) == 0 {
			delete(hit.names, n)
		}
	}
	s.games[key] = list
	return hit
}

type spellName struct {
	tokens []string // without suffix
	suffix string
}

func parseSpell(s string) spellName {
	ts := strings.Fields(s)
	suffix := ""
	if len(ts) > 2 && identity.PlayerSuffix[ts[len(ts)-1]] {
		suffix, ts = ts[len(ts)-1], ts[:len(ts)-1]
	}
	return spellName{tokens: ts, suffix: suffix}
}

// suffixFold: "x y" -> "x y jr" when this batch lists exactly one suffixed
// form of the same name. Two different suffixes ("x y jr", "x y iii") are
// left alone: that's father and son, or a typo we can't settle.
func suffixFold(names map[string]bool) map[string]string {
	m := map[string]string{}
	by := map[string][]string{}
	for n := range names {
		p := parseSpell(n)
		if p.suffix != "" {
			by[strings.Join(p.tokens, " ")] = append(by[strings.Join(p.tokens, " ")], n)
		}
	}
	for base, withSuffix := range by {
		if names[base] && len(withSuffix) == 1 {
			m[base] = withSuffix[0]
		}
	}
	return m
}

// initialFold (screen feeds only): "n alexander walker" -> "nickeil alexander
// walker" when exactly one full name in the batch has that surname, a first
// name starting with the initial and a compatible suffix.
func initialFold(names map[string]bool, already map[string]string) map[string]string {
	m := map[string]string{}
	for n := range names {
		if already[n] != "" {
			continue
		}
		p := parseSpell(n)
		if len(p.tokens) < 2 || len(p.tokens[0]) != 1 {
			continue
		}
		hit := ""
		for c := range names {
			cp := parseSpell(c)
			if c == n || len(cp.tokens) < 2 || len(cp.tokens[0]) < 2 || cp.tokens[0][0] != p.tokens[0][0] ||
				strings.Join(cp.tokens[1:], "") != strings.Join(p.tokens[1:], "") ||
				(p.suffix != "" && cp.suffix != "" && p.suffix != cp.suffix) {
				continue
			}
			if already[c] != "" {
				c = already[c]
			}
			if hit != "" && hit != c {
				hit = "-"
				break
			}
			hit = c
		}
		if hit != "" && hit != "-" {
			m[n] = hit
		}
	}
	return m
}

// eplFold: names only this venue uses on the game, mapped onto the one name
// two or more other venues use that eplCompatible accepts.
func eplFold(names map[string]bool, already map[string]string, g *spellGame, venue string) map[string]string {
	cands := []string{}
	for c, vs := range g.names {
		others := 0
		for v := range vs {
			if v != venue {
				others++
			}
		}
		if others >= 2 {
			cands = append(cands, c)
		}
	}
	sort.Strings(cands)
	m := map[string]string{}
	for n := range names {
		if already[n] != "" {
			continue
		}
		if vs := g.names[n]; vs != nil {
			others := 0
			for v := range vs {
				if v != venue {
					others++
				}
			}
			if others > 0 {
				continue // someone else spells it this way too: established
			}
		}
		hit := ""
		for _, c := range cands {
			if c == n || !eplCompatible(n, c) {
				continue
			}
			if hit != "" {
				hit = "-"
				break
			}
			hit = c
		}
		if hit != "" && hit != "-" && !names[hit] {
			m[n] = hit
		}
	}
	return m
}

// eplCompatible: a and b name one footballer when the shorter's tokens run
// in order through the longer's and either they share the last token (legal
// names: "andrey nascimento dos santos" / "andrey santos") or the shorter is
// one contiguous run of the longer ("jose diogo dalot teixeira" / "diogo
// dalot", "virgil van dijk" / "van dijk", "noussair mazraoui" / "mazraoui");
// or the shorter abbreviates given names to initials ahead of the same
// surname ("brooke n cuffy" / "brooke norton cuffy", "lg douath" / "lucas
// gourna douath"). A one-word name only matches the longer's last word, or
// its first word when the longer is a 3+ word legal name ("alisson" /
// "alisson ramses becker").
func eplCompatible(a, b string) bool {
	ta, tb := strings.Fields(a), strings.Fields(b)
	if len(ta) > len(tb) {
		ta, tb = tb, ta
	}
	if len(ta) == 0 || len(ta) == len(tb) && !abbreviates(ta, tb) {
		return false
	}
	if len(ta) == 1 {
		return ta[0] == tb[len(tb)-1] || len(tb) >= 3 && ta[0] == tb[0] && len(ta[0]) >= 4
	}
	if subsequence(ta, tb) && (ta[len(ta)-1] == tb[len(tb)-1] || contiguous(ta, tb)) {
		return true
	}
	return abbreviates(ta, tb)
}

func subsequence(short, long []string) bool {
	i := 0
	for _, t := range long {
		if i < len(short) && short[i] == t {
			i++
		}
	}
	return i == len(short)
}

func contiguous(short, long []string) bool {
	for k := 0; k+len(short) <= len(long); k++ {
		if strings.Join(long[k:k+len(short)], " ") == strings.Join(short, " ") {
			return true
		}
	}
	return false
}

// abbreviates: same last token; every earlier short token is the long
// token(s) it stands for -- equal, or the initials of a run of them -- and at
// least one is abbreviated (an identical name isn't a variant).
func abbreviates(short, long []string) bool {
	if short[len(short)-1] != long[len(long)-1] || len(short) < 2 {
		return false
	}
	j, abbreviated := 0, false
	head := long[:len(long)-1]
	for _, t := range short[:len(short)-1] {
		if j < len(head) && t == head[j] {
			j++
			continue
		}
		if j+len(t) > len(head) {
			return false
		}
		for k, r := range t {
			if head[j+k][0] != byte(r) {
				return false
			}
		}
		j += len(t)
		abbreviated = true
	}
	return abbreviated && j == len(head)
}
