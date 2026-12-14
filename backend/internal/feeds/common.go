package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"bookviewer/internal/transport"
	"context"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"time"
)

type Object = map[string]any

func obj(v any) Object {
	m, _ := v.(map[string]any)
	if m == nil {
		return Object{}
	}
	return m
}
func arr(v any) []any { a, _ := v.([]any); return a }
func str(v any) string {
	if v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	if f, ok := v.(float64); ok {
		return strconv.FormatFloat(f, 'f', -1, 64)
	}
	return fmt.Sprint(v)
}
func num(v any) float64 {
	switch x := v.(type) {
	case float64:
		return x
	case json.Number:
		f, _ := x.Float64()
		return f
	case string:
		f, _ := strconv.ParseFloat(x, 64)
		return f
	}
	return 0
}
func boolean(v any) bool { b, _ := v.(bool); return b }
func stamp(v any) time.Time {
	s := str(v)
	for _, layout := range []string{time.RFC3339Nano, "2006-01-02 15:04:05Z07", "2006-01-02 15:04:05Z07:00", "2006-01-02T15:04:05", "2006-01-02 15:04:05"} {
		if t, e := time.Parse(layout, s); e == nil {
			return t.UTC()
		}
	}
	return time.Time{}
}
func american(x float64) float64 {
	if x > 0 {
		return 1 + x/100
	}
	if x < 0 {
		return 1 + 100/-x
	}
	return 0
}
func fixture(sport, id, a, b string, start time.Time) (domain.Fixture, bool) {
	ca, cb := identity.Resolve(sport, a), identity.Resolve(sport, b)
	if sport == "ncaab" || sport == "ncaaf" {
		if ca == "" {
			noteCollegeUnknown(sport, a, id)
		}
		if cb == "" {
			noteCollegeUnknown(sport, b, id)
		}
	}
	if domain.IsSoccer(sport) {
		if ca == "" {
			noteSoccerUnknown(sport, a, id)
		}
		if cb == "" {
			noteSoccerUnknown(sport, b, id)
		}
	}
	if sport == "tennis" && (ca == "") != (cb == "") {
		// One side is a main-draw player and the other didn't resolve: the
		// spelling to look at. Both unresolved is just a small match.
		if ca == "" {
			noteTennisUnknown(a, id)
		} else {
			noteTennisUnknown(b, id)
		}
	}
	if ca == "" || cb == "" || ca == cb || start.IsZero() {
		return domain.Fixture{}, false
	}
	// Tennis exists only for ATP/WTA tour main draws (identity.TennisGame).
	if sport == "tennis" && !identity.TennisGame(ca, cb) {
		return domain.Fixture{}, false
	}
	// Small-conference college games are never listed, so no feed fetches,
	// streams or prices them (identity.PowerGame).
	if !identity.PowerGame(sport, ca, cb) {
		return domain.Fixture{}, false
	}
	if cb < ca {
		ca, cb = cb, ca
	}
	// CLV-only sleep: only the games of open bets exist (gate.go).
	if !admitted(sport, ca, cb, start) {
		return domain.Fixture{}, false
	}
	return domain.Fixture{ID: id, Sport: sport, TeamA: ca, TeamB: cb, NameA: identity.Name(sport, ca), NameB: identity.Name(sport, cb), Start: start}, true
}
func eligible(f domain.Fixture, now time.Time) bool {
	return !f.Live && f.Start.After(now) && !f.Start.After(now.Add(domain.Horizon(f.Sport)))
}

// eligibleScheduled is eligible for venues whose start stamp is the scheduled
// slot, not the tip (Kalshi, Poly US, Polymarket, Novig, Unabated: 5-10 min early on
// NBA). They stay in for domain.StartGrace past their own stamp; the engine's
// canonical-start gate ends pre-match. Not for budgeted selections (card
// pins, stream subscriptions): just-started games would take their slots --
// except card books whose listing drops a game the moment it goes live
// (PointsBet isLive, Betr IsLive, Kambi STARTED; they stamp the scheduled
// slot too), so a pin is held only until the real tip: cardCache.batchScheduled.
func eligibleScheduled(f domain.Fixture, now time.Time) bool {
	return !f.Live && f.Start.After(now.Add(-domain.StartGrace)) && !f.Start.After(now.Add(domain.Horizon(f.Sport)))
}
func priceLeg(label string, odds float64) domain.Leg { return domain.Leg{Label: label, Odds: odds} }

// located names where the book itself lists a leg: its market heading and
// selection text, verbatim, so the inspector can say which of the book's
// markets to back (one canonical line can come from several of them).
func located(l domain.Leg, market, selection string) domain.Leg {
	l.VenueMarket, l.VenueSelection = strings.TrimSpace(market), strings.TrimSpace(selection)
	return l
}
func exchangeLeg(label string, bid, ask float64, ref string) domain.Leg {
	l := domain.Leg{Label: label, Ref: ref}
	if bid > 0 && bid < 1 {
		l.Bid = bid
	}
	if ask > 0 && ask < 1 {
		l.Ask = ask
		l.Odds = 1 / ask
	}
	return l
}
func total(f domain.Fixture, key, subject string, line float64, over, under domain.Leg, at time.Time) domain.Quote {
	prefix := ""
	if subject != "" {
		prefix = subject + " "
	}
	over.Label = fmt.Sprintf("%sOver %g", prefix, line)
	under.Label = fmt.Sprintf("%sUnder %g", prefix, line)
	return domain.Quote{Fixture: f.ID, Market: soccerKey(f.Sport, key), Subject: subject, Line: domain.Ptr(line), Legs: [3]domain.Leg{over, under}, EVEligible: domain.HalfLine(line), Observed: at}
}
func spread(f domain.Fixture, key, team string, line float64, own, other domain.Leg, at time.Time) (domain.Quote, bool) {
	code := resolveIn(f, team)
	if code != f.TeamA && code != f.TeamB {
		return domain.Quote{}, false
	}
	legs := [3]domain.Leg{own, other}
	if code == f.TeamB {
		line = -line
		legs = [3]domain.Leg{other, own}
	}
	legs[0].Label = fmt.Sprintf("%s %+g", f.NameA, line)
	legs[1].Label = fmt.Sprintf("%s %+g", f.NameB, -line)
	return domain.Quote{Fixture: f.ID, Market: soccerKey(f.Sport, key), Line: domain.Ptr(line), Legs: legs, EVEligible: domain.HalfLine(line), Observed: at}, true
}

var trailing = regexp.MustCompile(`\(?([+-]?\d+(?:\.\d+)?)\)?\s*$`)

func point(s string) (float64, bool) {
	m := trailing.FindStringSubmatch(s)
	if m == nil {
		return 0, false
	}
	v, e := strconv.ParseFloat(m[1], 64)
	return v, e == nil
}

type Collector interface {
	Name() string
	Fetch(context.Context, string) (domain.Batch, error)
}

// ProgressCollector publishes accepted partial reads while a bounded sweep is
// still running. Each update keeps its source timestamps and must be partial;
// only the final batch can declare a fixture complete and withdraw quotes.
type ProgressCollector interface {
	FetchWithProgress(context.Context, string, func(domain.Batch) error) (domain.Batch, error)
}
type HTTP struct {
	S       *transport.Scheduler
	Headers map[string]string
}

func (h HTTP) get(ctx context.Context, url string, out any) (time.Time, error) {
	return h.S.JSON(ctx, url, h.Headers, "board", 0, out)
}
func validLeg(l domain.Leg) bool { return domain.Finite(l.Odds) && l.Odds > 1 }
func pairOK(q domain.Quote) bool {
	return validLeg(q.Legs[0]) || validLeg(q.Legs[1]) || (domain.OutcomeCount(q.Market) == 3 && validLeg(q.Legs[2]))
}
func sameLine(a, b float64) bool { return math.Abs(a-b) < 1e-8 }
func lower(v any) string         { return strings.ToLower(str(v)) }

func acquisitionWarning(b *domain.Batch, err error) {
	if len(b.Warnings) < 3 {
		b.Warnings = append(b.Warnings, err.Error())
	}
}

// Multiple tabs may repeat a main rung. Keep one quote per economic pair;
// never blend its two sides from different market reads (a newer read
// replaces an older one whole).
//
// Within ONE read the same pair can come from two products, and each side is
// then the better of them. Caught live 2026-11-11: Ladbrokes' "To Have 3+
// Assists" (Over 2.5 only, 2.00) and "Player Assists O/U - Dillon Brooks"
// (Over 2.10 / Under 1.67) are the same pair; last-one-wins over Go's random
// map order flipped the Under in and out on every poll.
func uniqueQuotes(in []domain.Quote) []domain.Quote {
	out := make([]domain.Quote, 0, len(in))
	index := map[string]int{}
	for _, q := range in {
		id := q.Identity()
		if i, ok := index[id]; ok {
			switch {
			case q.Observed.Equal(out[i].Observed):
				for side, l := range q.Legs {
					old := out[i].Legs[side]
					if validLeg(l) && (!validLeg(old) || l.Odds > old.Odds || (l.Odds == old.Odds && l.Label < old.Label)) {
						out[i].Legs[side] = l
					}
				}
			case q.Observed.After(out[i].Observed):
				out[i] = q
			}
		} else {
			index[id] = len(out)
			out = append(out, q)
		}
	}
	return out
}
