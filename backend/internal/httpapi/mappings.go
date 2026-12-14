package httpapi

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/feeds"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"
)

// OrphanPlayer is a player name only one venue quotes on a game while other
// venues price that game's player props: usually the same person spelt
// differently ("jas richdsn" next to everyone else's "jase richardson"),
// which splits him into rows that never meet. Suggestion is the closest name
// the other venues use on that game; a genuine one-book player has none.
type OrphanPlayer struct {
	Sport       string    `json:"sport"`
	Match       string    `json:"match"`
	Start       time.Time `json:"start"`
	Venue       string    `json:"venue"` // comma-joined when several books share the split spelling
	Subject     string    `json:"subject"`
	Markets     []string  `json:"markets"`
	Suggestion  string    `json:"suggestion,omitempty"`
	SuggestedBy int       `json:"suggested_by,omitempty"`
	Score       float64   `json:"score,omitempty"`
}

type mappingsReport struct {
	At       time.Time           `json:"at"`
	Unmapped []feeds.MappingMiss `json:"unmapped"`
	Orphans  []OrphanPlayer      `json:"orphans"`
}

func orphanPlayers(ms []domain.Market) []OrphanPlayer {
	type game struct {
		f       domain.Fixture
		venues  map[string]bool
		byName  map[string]map[string]bool            // subject -> venues
		markets map[string]map[string]map[string]bool // subject -> venue -> keys
	}
	games := map[string]*game{}
	for _, m := range ms {
		if m.Subject == "" || !strings.Contains(m.Key, "_player_") {
			continue
		}
		g := games[m.Fixture.ID]
		if g == nil {
			g = &game{f: m.Fixture, venues: map[string]bool{}, byName: map[string]map[string]bool{}, markets: map[string]map[string]map[string]bool{}}
			games[m.Fixture.ID] = g
		}
		for v := range m.Quotes {
			g.venues[v] = true
			if g.byName[m.Subject] == nil {
				g.byName[m.Subject] = map[string]bool{}
				g.markets[m.Subject] = map[string]map[string]bool{}
			}
			g.byName[m.Subject][v] = true
			if g.markets[m.Subject][v] == nil {
				g.markets[m.Subject][v] = map[string]bool{}
			}
			g.markets[m.Subject][v][strings.TrimPrefix(m.Key, m.Fixture.Sport+"_player_")] = true
		}
	}
	out := []OrphanPlayer{}
	for _, g := range games {
		if len(g.venues) < 2 {
			continue
		}
		for name, vs := range g.byName {
			// A name several books use is still split when a near-identical
			// name on the game is used by a disjoint, larger set of books
			// ("p j washington" x5 next to "pj washington" x37, 2026-11-12):
			// report the smaller side, under one of its books.
			if len(vs) > 1 {
				best, bestN, score := "", 0, 0.0
				for other, ovs := range g.byName {
					if other == name || len(ovs) < len(vs) || (len(ovs) == len(vs) && other < name) || overlaps(vs, ovs) {
						continue
					}
					if s := nameSimilarity(name, other); s >= .85 && (s > score || (s == score && len(ovs) > bestN)) {
						best, bestN, score = other, len(ovs), s
					}
				}
				if best == "" {
					continue
				}
				venues := make([]string, 0, len(vs))
				for v := range vs {
					venues = append(venues, v)
				}
				sort.Strings(venues)
				o := OrphanPlayer{Sport: g.f.Sport, Match: g.f.NameA + " v " + g.f.NameB, Start: g.f.Start, Venue: strings.Join(venues, ","), Subject: name, Suggestion: best, SuggestedBy: bestN, Score: score}
				for _, v := range venues {
					for k := range g.markets[name][v] {
						o.Markets = append(o.Markets, k)
					}
				}
				o.Markets = uniqueSorted(o.Markets)
				out = append(out, o)
				continue
			}
			var venue string
			for v := range vs {
				venue = v
			}
			o := OrphanPlayer{Sport: g.f.Sport, Match: g.f.NameA + " v " + g.f.NameB, Start: g.f.Start, Venue: venue, Subject: name}
			for k := range g.markets[name][venue] {
				o.Markets = append(o.Markets, k)
			}
			sort.Strings(o.Markets)
			for other, ovs := range g.byName {
				if other == name || ovs[venue] || len(ovs) < 2 {
					continue
				}
				if s := nameSimilarity(name, other); s > o.Score || (s == o.Score && len(ovs) > o.SuggestedBy) {
					o.Score, o.Suggestion, o.SuggestedBy = s, other, len(ovs)
				}
			}
			if o.Score < .55 {
				o.Score, o.Suggestion, o.SuggestedBy = 0, "", 0
			}
			out = append(out, o)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if (out[i].Suggestion != "") != (out[j].Suggestion != "") {
			return out[i].Suggestion != ""
		}
		if out[i].Score != out[j].Score {
			return out[i].Score > out[j].Score
		}
		return out[i].Venue+out[i].Subject < out[j].Venue+out[j].Subject
	})
	return out
}

func overlaps(a, b map[string]bool) bool {
	for v := range a {
		if b[v] {
			return true
		}
	}
	return false
}

func uniqueSorted(xs []string) []string {
	sort.Strings(xs)
	out := xs[:0]
	for i, x := range xs {
		if i == 0 || x != xs[i-1] {
			out = append(out, x)
		}
	}
	return out
}

// nameSimilarity: 1 for a shared surname whose given names abbreviate one
// another ("a caruso" / "alex caruso"), else a Levenshtein ratio of the
// whole names -- a ranking hint for a human, never used to merge anything.
func nameSimilarity(a, b string) float64 {
	pa, pb := strings.Fields(a), strings.Fields(b)
	if len(pa) >= 2 && len(pb) >= 2 && pa[len(pa)-1] == pb[len(pb)-1] && (strings.HasPrefix(pa[0], pb[0]) || strings.HasPrefix(pb[0], pa[0])) {
		return 1
	}
	ra, rb := []rune(a), []rune(b)
	prev := make([]int, len(rb)+1)
	for j := range prev {
		prev[j] = j
	}
	for i := 1; i <= len(ra); i++ {
		cur := make([]int, len(rb)+1)
		cur[0] = i
		for j := 1; j <= len(rb); j++ {
			c := 1
			if ra[i-1] == rb[j-1] {
				c = 0
			}
			cur[j] = min(prev[j]+1, cur[j-1]+1, prev[j-1]+c)
		}
		prev = cur
	}
	n := max(len(ra), len(rb))
	if n == 0 {
		return 0
	}
	return 1 - float64(prev[len(rb)])/float64(n)
}

// mappingsHandler builds the report at most every 30s: orphan detection
// walks every displayed market, which /api/markets also does per request.
func mappingsHandler(markets func(time.Time) []domain.Market, respond func(http.ResponseWriter, any)) http.HandlerFunc {
	var mu sync.Mutex
	var cached mappingsReport
	return func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		if time.Since(cached.At) > 30*time.Second {
			now := time.Now()
			cached = mappingsReport{At: now, Unmapped: feeds.UnmappedMarkets(), Orphans: orphanPlayers(markets(now))}
		}
		rep := cached
		mu.Unlock()
		respond(w, rep)
	}
}
