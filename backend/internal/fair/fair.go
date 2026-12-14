// Package fair implements the existing power-devig / inverse-spread model.
// It is pure: every live and replay calculation uses this same implementation.
package fair

import (
	"bookviewer/internal/domain"
	"fmt"
	"math"
	"sort"
	"strings"
	"time"
)

type Config struct {
	// MaxSpread caps a sharp book's two-way hold; exchanges have their own,
	// tighter MaxExchangeSpread.
	MaxSpread float64 `json:"max_spread"`
	// MaxExchangeSpread is the widest an exchange book (ask - bid, per side)
	// may be and still vote in the fair (user's call, 2026-11-17: <= 3c to
	// make a bet; it was MaxSpread's 10c, and a 7-9c-wide Novig/ProphetX mid
	// read Andrew Wiggins Over 10.5 at 46.8% with every US book's Over <= 44%
	// margin included). 0 = DefaultExchangeSpread: run records written before
	// the field existed replay under the current rule.
	MaxExchangeSpread float64 `json:"max_exchange_spread,omitempty"`
	// MinExchangeDepth is the $ an exchange's ladder must hold for a price to
	// count as its bid/ask: each side is read at the level where the
	// cumulative stake first reaches it (user's call, 2026-11-18: Myles Turner
	// Over 9.5 read fair 53.3% off Poly US alone, whose 53/54 top was $0.005
	// of dust a side; behind it the book was 50/55, out under the 3c rule).
	// 0 = DefaultExchangeDepth, as MaxExchangeSpread.
	MinExchangeDepth float64            `json:"min_exchange_depth,omitempty"`
	Cross            float64            `json:"cross"`
	MaxDisagreement  float64            `json:"max_disagreement"`
	MaxAge           time.Duration      `json:"max_age_ns"`
	Bettable         map[string]bool    `json:"bettable"`
	SourceWeights    map[string]float64 `json:"source_weights,omitempty"`
}

const DefaultExchangeSpread = .03

// ExchangeSpread is the exchange cutoff in force (see MaxExchangeSpread).
func (c Config) ExchangeSpread() float64 {
	if c.MaxExchangeSpread > 0 {
		return c.MaxExchangeSpread
	}
	return DefaultExchangeSpread
}

const DefaultExchangeDepth = 10.0

// ExchangeDepth is the exchange size floor in force (see MinExchangeDepth).
func (c Config) ExchangeDepth() float64 {
	if c.MinExchangeDepth > 0 {
		return c.MinExchangeDepth
	}
	return DefaultExchangeDepth
}

// sizedAsk is what buying `floor` dollars of a side costs off its ladder: the
// price of the level where the cumulative stake first reaches the floor, and
// that cumulative stake. The ladder must be this quote's own (its top is the
// quoted ask) and carry sizes; otherwise the quoted ask stands (ok false). A
// sized ladder that never reaches the floor has no real ask: 0.
func sizedAsk(l domain.Leg, floor float64) (ask, depth float64, ok bool) {
	if l.Ask <= 0 || len(l.Levels) == 0 || l.Levels[0].Odds <= 1 || math.Abs(1/l.Levels[0].Odds-l.Ask) > 1e-6 {
		return l.Ask, 0, false
	}
	sized, cum := false, 0.0
	for _, lv := range l.Levels {
		if lv.Stake > 0 {
			sized = true
		}
		if lv.Odds <= 1 || lv.Stake <= 0 {
			continue
		}
		cum += lv.Stake
		if cum >= floor-1e-9 {
			return 1 / lv.Odds, cum, true
		}
	}
	if !sized {
		return l.Ask, 0, false
	}
	return 0, 0, true
}

// BetPrice is the price a bet on this leg is taken at, with the $ available
// at it. An exchange whose top level is thinner than the depth floor is priced
// where its ladder reaches the floor (user's call, 2026-11-18: a dust ask is
// no bet), with the cumulative stake to there; one that never reaches it
// returns odds 0. Anything else is its quoted odds, depth = top level capped
// by the book's limit.
func BetPrice(venue string, l domain.Leg, c Config) (odds float64, depth *float64) {
	if exchanges[venue] {
		if a, d, ok := sizedAsk(l, c.ExchangeDepth()); ok && math.Abs(a-l.Ask) > 1e-9 {
			if a <= 0 {
				return 0, nil
			}
			return 1 / a, domain.Ptr(d)
		}
	}
	if len(l.Levels) > 0 {
		depth = domain.Ptr(l.Levels[0].Stake)
	}
	if l.Limit != nil && (depth == nil || *l.Limit < *depth) {
		depth = l.Limit
	}
	return l.Odds, depth
}

// sizeBook re-reads an exchange's two sides at the depth floor. A side's bid
// that is the complement of the other side's quoted ask (binary books:
// Polymarket, Poly US, Kalshi, Novig, 4casters, Betfair's lay-as-Under) moves
// with that ask; any other bid is left as quoted. note says what changed.
func sizeBook(legs [3]domain.Leg, floor float64, n int) ([3]domain.Leg, string) {
	var ask [3]float64
	var moved [3]bool
	for i := range legs {
		a, _, ok := sizedAsk(legs[i], floor)
		ask[i], moved[i] = a, ok && math.Abs(a-legs[i].Ask) > 1e-9
	}
	if !moved[0] && !moved[1] && !moved[2] {
		return legs, ""
	}
	out := legs
	for i := range out {
		o := 1 - i
		if i == 2 {
			o = -1
		}
		if o >= 0 && n==2 && moved[o] && out[i].Bid > 0 && math.Abs(out[i].Bid-(1-legs[o].Ask)) < 1e-6 {
			out[i].Bid = 0
			if ask[o] > 0 {
				out[i].Bid = 1 - ask[o]
			}
		}
		if moved[i] {
			out[i].Ask = ask[i]
		}
	}
	return out, fmt.Sprintf("priced at $%g deep (thinner top skipped)", floor)
}

func Default() Config {
	// Only Australian books (including Betfair AU) and international Polymarket
	// produce betting opportunities. Other venues remain pricing references.
	return Config{MaxSpread: .10, MaxExchangeSpread: DefaultExchangeSpread, Cross: .05, MaxDisagreement: .12, MaxAge: 5 * time.Minute, Bettable: map[string]bool{"betfair": true, "polymarket": true, "betr": true, "betright": true, "crownbet": true, "ladbrokes": true, "palmerbet": true, "playup": true, "pointsbet": true, "sportsbet": true, "tab": true, "tabtouch": true, "tradiebet": true, "unibet": true}}
}

var ticks = map[string]float64{"novig": .005, "pascal": .001}

// ProphetX is a reference source only: its account-specific fee model/rate
// cannot be queried from public market data. Do not assume zero-fee execution.
var exchanges = map[string]bool{"betfair": true, "polymarket": true, "polymarket_us": true, "kalshi": true, "novig": true, "pascal": true, "fourcasters": true, "predictfun": true, "prophetx": true}

// sharpBooks are market-making sportsbooks whose own two-way price is
// power-devigged into the fair, Pinnacle-style. Odds screens (4codds,
// BestBook, Unabated) never vote (user's call, 2026-11-10): a screen side is
// the best of many soft books, a maximum of noisy prices with an artificial
// hold, drawn from the very books being bet into. A sharp book a screen lists
// on BOTH sides is still read out of it as that book's own two-way quote.
var sharpBooks = map[string]bool{"pinnacle": true, "circa": true, "bookmaker": true, "sportradar": true}

// noVigBooks are sharp references that publish an already-devigged line, so
// 1/hold can't weight them. Sportradar (BestBook's "Reference" venue `sr`)
// quotes both sides summing to exactly 100% (checked live 2026-11-20 on every
// NFL rung it listed). It votes with Pinnacle's weight in the same market,
// or with a typical Pinnacle weight (noVigHold) when Pinnacle has no vote
// there (user's call, 2026-11-20: "Pinnacle-equal"). It also anchors a fair
// on its own, as Pinnacle does. Since 2026-11-22 it is switched off in the
// repo's pricing.json (source_weights sportradar 0, user's call: "don't let
// sportradar vote"): it is still read and shown, with weight 0.
var noVigBooks = map[string]bool{"sportradar": true}

// noVigHold is the hold a no-vig reference is weighted at when Pinnacle has
// no vote in the market: Pinnacle's typical main-line hold.
const noVigHold = .03

var screens = []string{"bestbook", "fourcodds", "unabated"}

func reference(v string) bool { return sharpBooks[domain.BookID(v)] || exchanges[v] }

// screenSharp reads one sharp book's two-way price out of the screens' per-book
// prices. Both sides must come from that book in the same screen; the
// freshest screen wins.
func screenSharp(m domain.Market, book string, now time.Time, c Config) (domain.Quote, string, bool) {
	var best domain.Quote
	via := ""
	for _, screen := range screens {
		q, ok := m.Quotes[screen]
		if !ok || !Fresh(q, now, c) {
			continue
		}
		out := domain.Quote{Fixture: q.Fixture, Market: q.Market, Subject: q.Subject, Line: q.Line, EVEligible: q.EVEligible, Observed: q.Observed}
		for i, l := range q.Legs {
			out.Legs[i].Label = l.Label
			if len(l.ViaBooks) > 0 {
				for _, p := range l.ViaBooks {
					if domain.BookID(p.Book) == book && p.Odds > out.Legs[i].Odds {
						out.Legs[i].Odds, out.Legs[i].SourceAt = p.Odds, p.Since
					}
				}
			} else if l.Via != "" && domain.BookID(l.Via) == book {
				out.Legs[i].Odds, out.Legs[i].SourceAt = l.Odds, l.SourceAt
			}
		}
		if out.Legs[0].Odds > 1 && out.Legs[1].Odds > 1 && (domain.OutcomeCount(m.Key) == 2 || out.Legs[2].Odds > 1) && (via == "" || out.Observed.After(best.Observed)) {
			best, via = out, screen
		}
	}
	return best, via, via != ""
}

// Power devigs a complete two- or three-outcome market jointly. A missing
// outcome is never normalized away. Binary callers retain identical arithmetic.
func Power(values ...float64) [3]float64 {
	var out [3]float64
	if len(values) < 2 || len(values) > 3 {
		return out
	}
	sum := 0.0
	for _, p := range values {
		if p <= 0 || p >= 1 || !domain.Finite(p) {
			return out
		}
		sum += p
	}
	if sum <= 1 {
		for i, p := range values {
			out[i] = p / sum
		}
		return out
	}
	lo, hi := 0.0, 2.0
	powerSum := func(k float64) float64 {
		t := 0.0
		for _, p := range values {
			t += math.Pow(p, k)
		}
		return t
	}
	for powerSum(hi) > 1 && hi < 1024 {
		hi *= 2
	}
	for i := 0; i < 80; i++ {
		k := (lo + hi) / 2
		if powerSum(k) > 1 {
			lo = k
		} else {
			hi = k
		}
	}
	norm := 0.0
	for i, p := range values {
		out[i] = math.Pow(p, (lo+hi)/2)
		norm += out[i]
	}
	for i := range values {
		out[i] /= norm
	}
	return out
}

func Net(venue string, odds float64) float64 {
	switch venue {
	case "betfair":
		return 1 + (odds-1)*.94
	case "fourcasters":
		return 1 + (odds-1)*.99
	case "polymarket", "polymarket_us":
		rate := .05
		if venue == "polymarket_us" {
			rate = .0695
		}
		p := 1 / odds
		return 1 / (p * (1 + rate*(1-p)))
	}
	return odds
}
func Fresh(q domain.Quote, now time.Time, c Config) bool {
	age := now.Sub(q.Observed)
	return age >= -5*time.Second && age <= c.MaxAge
}
func Blend(m domain.Market, exclude string, now time.Time, c Config) domain.Fair {
	n := domain.OutcomeCount(m.Key)
	result := domain.Fair{}
	type candidate struct {
		via string
		q   domain.Quote
	}
	cands := map[string]candidate{}
	for v, q := range m.Quotes {
		if reference(v) {
			cands[v] = candidate{q: q}
		}
	}
	// A direct sharp quote wins; a screen's copy only fills a gap or replaces a
	// direct quote that went stale. The bet's own book never re-enters this way.
	for book := range sharpBooks {
		if domain.BookID(exclude) == book {
			continue
		}
		if direct, ok := cands[book]; ok && Fresh(direct.q, now, c) {
			continue
		}
		if q, via, ok := screenSharp(m, book, now, c); ok {
			cands[book] = candidate{via: via, q: q}
		}
	}
	names := make([]string, 0, len(cands))
	for v := range cands {
		names = append(names, v)
	}
	sort.Strings(names)
	// Pinnacle's own vote, which a no-vig reference copies (noVigBooks).
	pinnacleWeight := 0.0
	for _, v := range names {
		if domain.BookID(v) != "pinnacle" || v == exclude || domain.BookID(v) == domain.BookID(exclude) || !Fresh(cands[v].q, now, c) {
			continue
		}
        hold:=-1.0;complete:=true
        for i:=0;i<n;i++{a:=cands[v].q.Legs[i].Odds;if a<=1{complete=false;break};hold+=1/a}
        if complete&&hold>=-1e-9&&hold<=c.MaxSpread+1e-9{pinnacleWeight=1/math.Max(hold,.01)}
	}
	for _, v := range names {
		q, sharp := cands[v].q, sharpBooks[domain.BookID(v)]
		s := domain.Source{Venue: v, Via: cands[v].via}
		why := [3]string{}
		if v == exclude || domain.BookID(v) == domain.BookID(exclude) {
			s.Reason = "own quote excluded"
		} else if !Fresh(q, now, c) {
			s.Reason = fmt.Sprintf("stale source (last seen %s ago)", now.Sub(q.Observed).Round(time.Second))
		} else if v == "predictfun" {
			s.Reason = "self-referential source disabled"
		}
		if sharp {
			implied := make([]float64, n)
			hold := -1.0
			complete := true
			for i := 0; i < n; i++ {
				if q.Legs[i].Odds <= 1 {
					complete = false
					break
				}
				implied[i] = 1 / q.Legs[i].Odds
				hold += implied[i]
			}
			if !complete {
				for i := 0; i < n; i++ {
					why[i] = "missing outcome"
				}
			} else {
				s.Mid = Power(implied...)
				if hold < -1e-9 || hold > c.MaxSpread+1e-9 {
					for i := 0; i < n; i++ {
						why[i] = fmt.Sprintf("hold %.1f%% outside 0-%.0f%%", hold*100, c.MaxSpread*100)
					}
				} else if s.Reason == "" {
					weight := 1 / math.Max(hold, .01)
					if noVigBooks[domain.BookID(v)] {
						weight = pinnacleWeight
						if weight == 0 {
							weight = 1 / noVigHold
						}
						s.Note = "no-vig reference: weighted as Pinnacle in this market"
					}
					for i := 0; i < n; i++ {
						s.Weight[i] = weight
					}
				}
			}
		} else {
			legs := q.Legs
			// An odds-only exchange quote (e.g. ProphetX relayed by PickTheOdds)
			// is a taker price per side: ask = own side, bid = 1 - other side.
			if n == 2 && legs[0].Bid <= 0 && legs[0].Ask <= 0 && legs[1].Bid <= 0 && legs[1].Ask <= 0 && legs[0].Odds > 1 && legs[1].Odds > 1 {
				legs[0].Ask, legs[1].Ask = 1/legs[0].Odds, 1/legs[1].Odds
				legs[0].Bid, legs[1].Bid = 1-legs[1].Ask, 1-legs[0].Ask
			}
			// Dust at the top of a ladder (Poly US lists 0.01-share orders)
			// is no price: read each side where it holds the depth floor.
			legs, s.Note = sizeBook(legs, c.ExchangeDepth(), n)
			for i, l := range legs[:n] {
				s.Bid[i], s.Ask[i] = l.Bid, l.Ask
				switch {
				case l.Bid <= 0 || l.Ask <= 0:
					why[i] = "no two-sided book"
					continue
				case l.Ask < l.Bid:
					why[i] = "crossed book"
					continue
				case l.Ask-l.Bid > c.ExchangeSpread()+1e-9:
					why[i] = fmt.Sprintf("spread %.1fc wider than %.3gc", (l.Ask-l.Bid)*100, c.ExchangeSpread()*100)
					continue
				}
				s.Mid[i] = (l.Bid + l.Ask) / 2
				tick := ticks[v]
				if tick == 0 {
					tick = .01
				}
				if s.Reason == "" {
					s.Weight[i] = 1 / math.Max(l.Ask-l.Bid, tick)
				}
			}
			if n == 2 && s.Mid[0] > 0 && s.Mid[1] > 0 && (s.Mid[0]+s.Mid[1] < .94 || s.Mid[0]+s.Mid[1] > 1.06) {
				s.Reason = "inconsistent complementary books"
				s.Weight = [3]float64{}
			}
		}
		if n == 3 {
			for i := 0; i < 3; i++ {
				if s.Weight[i] <= 0 {
					s.Weight = [3]float64{}
					if s.Reason == "" {
						s.Reason = "incomplete three-way reference"
					}
					break
				}
			}
		}

		// The pricing settings (pricing.json, recorded on every run) scale a
		// source; Base keeps what it would have weighed, for the backtest.
		if multiplier, configured := c.SourceWeights[v]; configured {
			base := s.Weight
			s.Base = &base
			for i := range s.Weight {
				s.Weight[i] *= multiplier
			}
			if multiplier == 0 {
				s.Reason = "disabled in pricing settings"
			}
		}
		// Every zero weight says why, including one unusable side.
		if s.Reason == "" {
			switch {
			case s.Weight[0] == 0 && s.Weight[1] == 0:
				switch {
				case why[0] == why[1] || why[1] == "":
					s.Reason = why[0]
				case why[0] == "":
					s.Reason = why[1]
				default:
					s.Reason = "side A: " + why[0] + "; side B: " + why[1]
				}
				if s.Reason == "" {
					s.Reason = "no usable price"
				}
			case s.Weight[0] == 0:
				s.Reason = "side A unused: " + why[0]
			case s.Weight[1] == 0:
				s.Reason = "side B unused: " + why[1]
			}
		}
		result.Sources = append(result.Sources, s)
	}
	return Combine(result.Sources, n, c)
}

// Combine is Blend's last step: the weighted sources' cross check, their
// weighted mids per side, the power devig and the confidence rule. The
// backtest calls it on recorded sources with re-weighted Weights, so a
// source-weight experiment uses Blend's own arithmetic.
func Combine(sources []domain.Source, n int, c Config) domain.Fair {
	result := domain.Fair{Sources: sources}
	for _, a := range result.Sources {
		for _, b := range result.Sources {
			if a.Venue == b.Venue {
				continue
			}
			for i := 0; i < n; i++ {
				if a.Weight[i] > 0 && b.Weight[i] > 0 && a.Bid[i] > 0 && b.Ask[i] > 0 && a.Bid[i]-b.Ask[i] >= c.Cross-1e-9 {
					result.Reason = "crossed reference venues"
					return result
				}
			}
		}
	}
	var sum, w [3]float64
	used := 0
	anchor := false
	for _, s := range result.Sources {
		if s.Weight[0] > 0 || s.Weight[1] > 0 || s.Weight[2] > 0 {
			used++
			anchor = anchor || sharpBooks[domain.BookID(s.Venue)]
		}
		for i := 0; i < n; i++ {
			sum[i] += s.Mid[i] * s.Weight[i]
			w[i] += s.Weight[i]
		}
	}
	for i := 0; i < n; i++ {
		if w[i] == 0 {
			result.Reason = "insufficient complete references"
			return result
		}
	}
	if w[0] == 0 || w[1] == 0 {
		result.Reason = "insufficient two-sided references"
		return result
	}
	values := make([]float64, n)
	for i := 0; i < n; i++ {
		values[i] = sum[i] / w[i]
	}
	result.Prob = Power(values...)
	result.Confident = anchor || used >= 2
	if !result.Confident {
		result.Reason = "only one exchange"
	}
	return result
}
func Evaluate(m domain.Market, now time.Time, c Config, minEV float64) []domain.Opportunity {
	if !now.Before(m.Fixture.Start) || m.Fixture.Live {
		return nil
	}
	if m.Line != nil && !domain.HalfLine(*m.Line) {
		return nil
	}
	out := []domain.Opportunity{}
	// Ordinary sportsbook quotes never enter Blend, so every non-reference
	// book shares one fair; a reference venue is priced without its own quote.
	var common *domain.Fair
	for v, q := range m.Quotes {
		if !c.Bettable[v] || !q.EVEligible || !Fresh(q, now, c) {
			continue
		}
		if q.Line != nil && !domain.HalfLine(*q.Line) {
			continue
		}
		var f domain.Fair
		if reference(v) {
			f = Blend(m, v, now, c)
		} else {
			if common == nil {
				value := Blend(m, "", now, c)
				common = &value
			}
			f = *common
		}
		if !f.Confident || f.Reason != "" {
			continue
		}
		for side, l := range q.Legs[:domain.OutcomeCount(m.Key)] {
			odds, depth := BetPrice(v, l, c)
			if odds <= 1.02 || f.Prob[side] <= 0 || math.Abs(1/odds-f.Prob[side]) > c.MaxDisagreement {
				continue
			}
			net := Net(v, odds)
			ev := net*f.Prob[side] - 1
			if ev < minEV {
				continue
			}
			k := math.Max(0, ev/(net-1))
			out = append(out, domain.Opportunity{ID: domain.ID(m.ID, v, l.Label), MarketID: m.ID, Sport: m.Fixture.Sport, Match: m.Fixture.NameA + " v " + m.Fixture.NameB, Start: m.Fixture.Start, Market: m.Key, Subject: m.Subject, Line: m.Line, Outcome: l.Label, Side: side, Venue: v, Odds: odds, Net: net, Fair: f.Prob[side], EV: ev, Depth: depth, Kelly: k, Observed: q.Observed, Computed: now, Confidence: Rate(m, f, side, net, depth)})
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].EV == out[j].EV {
			return strings.Compare(out[i].ID, out[j].ID) < 0
		}
		return out[i].EV > out[j].EV
	})
	return out
}

// Read-only views of the model's venue classes, for the sportsbook consensus
// (internal/consensus), which lives outside this package so its formula can
// change without a new archive profile.

// IsExchange reports an order-book venue (its bid/ask votes in Blend).
func IsExchange(v string) bool { return exchanges[v] }

// IsSharp reports a market-making book Blend reads as a two-way reference.
func IsSharp(book string) bool { return sharpBooks[domain.BookID(book)] }

// IsScreen reports an odds screen (best-of-books per side; never a vote).
func IsScreen(v string) bool {
	for _, s := range screens {
		if v == s {
			return true
		}
	}
	return false
}

// ScreenBook reads one book's own two-way price out of the screens, as Blend
// reads a sharp book (both sides from that book in the same screen).
func ScreenBook(m domain.Market, book string, now time.Time, c Config) (domain.Quote, string, bool) {
	return screenSharp(m, book, now, c)
}
