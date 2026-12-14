package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"sort"
	"strings"
)

// Player-name reconciliation, one fixture at a time.
//
// identity.Player folds what never changes who is meant (apostrophes, "p j" =
// "pj", a doubled suffix). What's left needs the game's other names to decide:
// PointsBet's "t shannon jr" and "c murray boyles", "cam skattebo" next to
// "cameron skattebo", "greg desrosiers jr" next to "gregory desrosiers",
// "thomas fidone ii" next to "thomas fidone" (all caught live 2026-11-12, each
// splitting one player's props into rows that never met).
//
// Two names are the same player when their surnames squeeze to the same
// letters, their first names are equal or one is an initial / 3+ letter
// prefix of the other, and their suffixes agree (or only one has one). A name
// is folded into another only when exactly one known name on that game is
// compatible, and never when the delivering book itself lists both names on
// the game (one book naming both proves two people: "jay x" and "jaylen x").
//
// Canonical names are full names (first name longer than an initial) and are
// sticky: the first spelling registered on a game keeps its market ids, later
// spellings fold into it. Initial-only names are never registered, so they're
// re-decided on every delivery and fold only while unique (a "j williams" on
// a game with both Jalen and Jaylin stays unmatched).

type playerName struct {
	first, surname, suffix string
}

func parsePlayer(s string) (playerName, bool) {
	ts := strings.Fields(s)
	suffix := ""
	if len(ts) > 2 && identity.PlayerSuffix[ts[len(ts)-1]] {
		suffix, ts = ts[len(ts)-1], ts[:len(ts)-1]
	}
	if len(ts) < 2 {
		return playerName{}, false
	}
	return playerName{first: ts[0], surname: strings.Join(ts[1:], ""), suffix: suffix}, true
}

func samePlayer(a, b playerName) bool {
	if a.surname != b.surname || (a.suffix != "" && b.suffix != "" && a.suffix != b.suffix) {
		return false
	}
	short, long := a.first, b.first
	if len(short) > len(long) {
		short, long = long, short
	}
	if short == long {
		return true
	}
	return strings.HasPrefix(long, short) && (len(short) == 1 || len(short) >= 3)
}

// reconcilePlayers returns quotes with player subjects (and their leg labels)
// folded onto the game's canonical spelling; the input slice is not touched.
// fixture maps a quote's raw fixture id to the canonical one. Caller holds e.mu.
func (e *Engine) reconcilePlayers(quotes []domain.Quote, fixture map[string]string) []domain.Quote {
	// All transports share soccer aliases, including screen/relay feeds which
	// do not pass through the Australian parsers. Never mutate cached batches.
	for i, q := range quotes {
		if !soccerPlayerKey(q.Market) {
			continue
		}
		c := identity.EPLPlayer(q.Subject)
		if c == q.Subject {
			continue
		}
		copyQuotes := append([]domain.Quote(nil), quotes...)
		for j := i; j < len(copyQuotes); j++ {
			qq := copyQuotes[j]
			if !soccerPlayerKey(qq.Market) {
				continue
			}
			cc := identity.EPLPlayer(qq.Subject)
			for k, l := range qq.Legs {
				if strings.HasPrefix(l.Label, qq.Subject+" ") {
					qq.Legs[k].Label = cc + l.Label[len(qq.Subject):]
				}
			}
			qq.Subject = cc
			copyQuotes[j] = qq
		}
		quotes = copyQuotes
		break
	}
	batch := map[string]map[string]bool{} // fixture -> raw subjects this book lists
	epl := map[string]bool{}
	for _, q := range quotes {
		if key := fixture[q.Fixture]; key != "" && strings.Contains(q.Market, "_player_") && identity.IndividualPlayer(q.Subject) {
			if batch[key] == nil {
				batch[key] = map[string]bool{}
			}
			batch[key][q.Subject] = true
			if soccerPlayerKey(q.Market) {
				epl[key] = true
			}
		}
	}
	mapped := map[string]map[string]string{}
	for key, names := range batch {
		known := e.players[key]
		if known == nil {
			known = map[string]bool{}
			e.players[key] = known
		}
		raw := make([]string, 0, len(names))
		for n := range names {
			raw = append(raw, n)
		}
		sort.Strings(raw) // registration order inside one batch must not depend on map order
		m := map[string]string{}
		taken := map[string]int{}
		for _, n := range raw {
			p, ok := parsePlayer(n)
			// EPL cards also use a bare surname (PointsBet's "Foden",
			// "Kovacic"). Keep it provisional and re-evaluate every delivery;
			// it can fold only to one full name on this fixture, never globally.
			if !ok && epl[key] && len(strings.Fields(n)) == 1 {
				p, ok = playerName{surname: n}, true
			}
			if !ok || known[n] {
				continue
			}
			hit := ""
			for c := range known {
				cp, _ := parsePlayer(c)
				if epl[key] {
					if !soccerSamePlayer(n, c) {
						continue
					}
				} else if !samePlayer(p, cp) {
					continue
				}
				if hit != "" || names[c] && !epl[key] {
					hit = "-"
					break
				}
				hit = c
			}
			if hit != "" && hit != "-" {
				m[n] = hit
				taken[hit]++
			} else if hit == "" && len(p.first) > 1 {
				known[n] = true
			}
		}
		for n, c := range m {
			if taken[c] > 1 && !epl[key] { // US books' separate names prove separate people; EPL cards mix abbreviated products.
				delete(m, n)
			}
		}
		mapped[key] = m
	}
	var out []domain.Quote
	for i, q := range quotes {
		c := mapped[fixture[q.Fixture]][q.Subject]
		if c == "" || !strings.Contains(q.Market, "_player_") {
			continue
		}
		if out == nil {
			out = append([]domain.Quote(nil), quotes...)
		}
		for j, l := range q.Legs { // an array: q is already a copy
			if strings.HasPrefix(l.Label, q.Subject+" ") {
				q.Legs[j].Label = c + l.Label[len(q.Subject):]
			}
		}
		q.Subject = c
		out[i] = q
	}
	if out == nil {
		out = quotes
	}
	return mergeEPLPlayerProducts(out)
}

// One EPL card can name the same player differently across a milestone and
// an O/U product. Merge their sides AFTER identity resolution, so a one-sided
// milestone cannot overwrite the two-way product's real Under. Different read
// times replace the whole quote; never freshen an old leg with another read.
func mergeEPLPlayerProducts(in []domain.Quote) []domain.Quote {
	out := make([]domain.Quote, 0, len(in))
	index := map[string]int{}
	for _, q := range in {
		if !soccerPlayerKey(q.Market) {
			out = append(out, q)
			continue
		}
		id := q.Identity()
		i, ok := index[id]
		if !ok {
			index[id] = len(out)
			out = append(out, q)
			continue
		}
		old := out[i]
		if q.Observed.After(old.Observed) {
			out[i] = q
			continue
		}
		if !q.Observed.Equal(old.Observed) {
			continue
		}
		for side, l := range q.Legs {
			if l.Odds > old.Legs[side].Odds {
				old.Legs[side] = l
			}
		}
		out[i] = old
	}
	return out
}

// soccerPlayerKey: a player market of any soccer competition.
func soccerPlayerKey(key string) bool {
	return domain.IsSoccerKey(key) && strings.Contains(key, "_player_")
}
