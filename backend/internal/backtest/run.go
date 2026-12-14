package backtest

import (
	"bookviewer/internal/domain"
	"errors"
	"fmt"
	"math"
	"sort"
	"strings"
)

// Rules are everything a backtest may vary. Only what was known at the
// moment of entry selects a bet; settlement, closing values and how long a
// price lasted are reporting only.
type Rules struct {
	MinEV                       float64  `json:"min_ev"`        // fraction, >= Floor
	MaxEV                       float64  `json:"max_ev"`        // fraction
	FromMinutes                 float64  `json:"from_minutes"`  // earliest entry, minutes before start
	UntilMinutes                float64  `json:"until_minutes"` // latest entry, minutes before start
	MinOdds                     float64  `json:"min_odds"`
	MaxOdds                     float64  `json:"max_odds"`
	MinProbability              float64  `json:"min_probability"`
	MaxProbability              float64  `json:"max_probability"` // both zero = disabled
	ProbabilityMoneylinesExempt bool     `json:"probability_moneylines_exempt"`
	Delay                       float64  `json:"delay"` // seconds the signal must hold first
	Sport                       string   `json:"sport"`
	Books                       []string `json:"books"`         // allowed; empty = all but ExcludeBooks
	ExcludeBooks                []string `json:"exclude_books"` // never bet
	Markets                     []string `json:"markets"`       // market groups (Group); empty = all
	FirstDay                    string   `json:"first_day"`     // kickoff day (UTC) range, optional
	LastDay                     string   `json:"last_day"`
	Search                      string   `json:"search"`
	// Exposure: "net" = per game, per category (a market, or a player's
	// stat, across every line), net position stays within +-1; an opposite
	// side may offset it but not on a book already holding the side it
	// offsets. "line" = one position per line, either side. "none".
	Exposure string `json:"exposure"`
	// Same-game lean (teams.go): every directional bet backs a team -- its
	// moneyline/spread, its team total Over, its players' Overs, the other
	// side's players' Unders. "book": per game, a book's first directional
	// bet fixes the team that book may back; other books may back the other
	// team (the hedge). "game": the game's first directional bet fixes the
	// team for every book (no hedges). "": off. Neutral markets (game
	// totals, odd/even, OT) are never limited.
	SameGame string `json:"same_game"`
	// Fair-value confidence.
	MinSources      int      `json:"min_sources"`
	RequirePinnacle bool     `json:"require_pinnacle"`
	MinPinLimit     float64  `json:"min_pin_limit"`
	MaxSpread       *float64 `json:"max_spread"`       // probability units
	MaxDisagreement *float64 `json:"max_disagreement"` // probability units
	MinFairLiq      float64  `json:"min_fair_liq"`     // $ two-sided top of book, summed over fair sources
	MinFairLiqEach  float64  `json:"min_fair_liq_each"`
	MinLiqSources   int      `json:"min_liq_sources"` // sources with >= MinFairLiqEach
	// Bet book liquidity.
	MinDepth     float64 `json:"min_depth"`
	UnknownDepth bool    `json:"unknown_depth"` // unknown passes MinDepth
	CapDepth     bool    `json:"cap_depth"`
	// Staking.
	StakeMode string  `json:"stake_mode"` // "flat" | "kelly"
	Flat      float64 `json:"flat"`
	Bankroll  float64 `json:"bankroll"`
	Kelly     float64 `json:"kelly"`
	Shrink    float64 `json:"shrink"`
	// Source re-weighting (reweight.go): re-price every stretch's fair from
	// its recorded votes with these multipliers (venue -> x; unnamed venues
	// keep what the live settings applied). Reweight with no weights
	// re-combines under the recorded multipliers (a check: it should
	// reproduce the recorded fairs).
	Reweight      bool               `json:"reweight,omitempty"`
	SourceWeights map[string]float64 `json:"source_weights,omitempty"`
}

func (r *Rules) reweighting() bool { return r.Reweight || len(r.SourceWeights) > 0 }

func (r Rules) probabilityAllowed(market string, odds float64) bool {
	if r.MinProbability == 0 && r.MaxProbability == 0 {
		return true
	}
	if r.ProbabilityMoneylinesExempt && (market == "match_winner" || market == "epl_result" || market == "ucl_result" || market == "laliga_result") {
		return true
	}
	return odds > 1 && 1/odds >= r.MinProbability-1e-12 && 1/odds <= r.MaxProbability+1e-12
}

// DefaultRules: the user's 2026-11-13 backtest -- inside 30 min, EV >= 5%,
// never Polymarket, one net exposure per category, $100 flat.
func DefaultRules() Rules {
	return Rules{MinEV: .05, MaxEV: 10, FromMinutes: 30, UntilMinutes: 0, MinOdds: 1, MaxOdds: 1000,
		ExcludeBooks: []string{"polymarket", "polymarket_us"}, Exposure: "net", UnknownDepth: true, CapDepth: false,
		StakeMode: "flat", Flat: 100, Bankroll: 1000, Kelly: .25, Shrink: 1}
}

func (r *Rules) validate() error {
	if !(r.MinEV >= Floor-1e-9) {
		return fmt.Errorf("minimum EV must be at least %.0f%% (the backtest index's floor)", Floor*100)
	}
	if r.MaxEV < r.MinEV || r.MaxOdds < r.MinOdds {
		return errors.New("rule range is empty")
	}
	if !(r.MinProbability >= 0 && r.MaxProbability <= 1 && r.MinProbability <= r.MaxProbability) {
		return errors.New("quoted probability range must be between 0% and 100%, minimum first")
	}
	if r.FromMinutes > MaxHours*60 {
		return fmt.Errorf("entries can start at most %.0f hours before kickoff", MaxHours)
	}
	if r.FromMinutes <= r.UntilMinutes {
		return errors.New("entry window is empty")
	}
	for _, x := range []float64{r.Delay, r.MinOdds, r.MinPinLimit, r.MinFairLiq, r.MinFairLiqEach, r.MinDepth, r.Flat, r.Bankroll, r.Kelly, r.Shrink, r.UntilMinutes} {
		if !(x >= 0) || math.IsInf(x, 0) {
			return errors.New("rules must be non-negative numbers")
		}
	}
	if r.Kelly > 1 || r.Shrink > 1 {
		return errors.New("Kelly fraction and EV multiplier must be between 0 and 1")
	}
	switch r.Exposure {
	case "net", "line", "none":
	default:
		return errors.New("exposure must be net, line or none")
	}
	switch r.SameGame {
	case "", "book", "game":
	default:
		return errors.New("same-game lean must be off, book or game")
	}
	switch r.StakeMode {
	case "flat", "kelly":
	default:
		return errors.New("stake mode must be flat or kelly")
	}
	return validWeights(r.SourceWeights)
}

// Group buckets a market key for filters and breakdowns.
func Group(market string) string {
	switch {
	case strings.Contains(market, "_player_"):
		return "player props"
	case domain.OutcomeCount(market) == 3 || market == "match_winner" || strings.HasSuffix(market, "_moneyline"):
		return "moneyline"
	}
	if i := strings.IndexByte(market, '_'); i >= 0 {
		rest := market[i+1:]
		switch rest {
		case "line":
			return "line"
		case "total_points", "total_goals":
			return "total"
		}
		return rest
	}
	return market
}

func (r *Rules) confident(q *Quality) bool {
	wants := r.RequirePinnacle || r.MinSources > 0 || r.MinPinLimit > 0 || r.MaxSpread != nil || r.MaxDisagreement != nil ||
		r.MinFairLiq > 0 || r.MinLiqSources > 0
	if !wants {
		return true
	}
	if q == nil {
		return false
	}
	if r.RequirePinnacle {
		ok := false
		for _, s := range q.Src {
			ok = ok || s == "pinnacle"
		}
		if !ok {
			return false
		}
	}
	if len(q.Src) < r.MinSources {
		return false
	}
	if r.MinPinLimit > 0 && !(q.hasPin && *q.Pin >= r.MinPinLimit) {
		return false
	}
	if r.MaxSpread != nil && q.Spread != nil && *q.Spread > *r.MaxSpread+1e-12 {
		return false
	}
	if r.MaxDisagreement != nil && q.Dis > *r.MaxDisagreement+1e-12 {
		return false
	}
	if r.MinFairLiq > 0 && q.liqSum < r.MinFairLiq {
		return false
	}
	if r.MinLiqSources > 0 {
		n := 0
		for _, v := range q.Liq {
			if v >= r.MinFairLiqEach {
				n++
			}
		}
		if n < r.MinLiqSources {
			return false
		}
	}
	return true
}

// liquidity at an EV requirement: ladder levels whose own price meets it,
// capped at the book's limit; else the recorded top depth; NaN = unknown.
func liquidity(p *Point, minEV float64) float64 {
	if len(p.Lv) > 0 {
		total := 0.0
		for _, l := range p.Lv {
			if l[1]*p.Fair-1 >= minEV-1e-12 && l[2] > 0 {
				total += l[2]
			}
		}
		if p.Limit >= 0 {
			total = math.Min(total, p.Limit)
		}
		return total
	}
	if p.Depth >= 0 {
		return p.Depth
	}
	return math.NaN()
}

func fillNet(p *Point, stake, minEV float64) float64 {
	if len(p.Lv) == 0 || stake <= 0 {
		return p.Net
	}
	left, paid, got := stake, 0.0, 0.0
	for _, l := range p.Lv {
		if left <= 0 {
			break
		}
		if !(l[1]*p.Fair-1 >= minEV-1e-12) || !(l[2] > 0) {
			continue
		}
		take := math.Min(left, l[2])
		paid += take
		got += take * l[1]
		left -= take
	}
	if left > 0 {
		paid += left
		got += left * p.Net
	}
	return got / paid
}

type candidate struct {
	at    float64
	bet   *Bet
	point *Point
	avail float64
}

// Selected is one simulated bet.
type Selected struct {
	ID        string   `json:"id"`
	Fixture   string   `json:"fixture_id"`
	Sport     string   `json:"sport"`
	Match     string   `json:"match"`
	Market    string   `json:"market"`
	Group     string   `json:"group"`
	Outcome   string   `json:"outcome"`
	Venue     string   `json:"venue"`
	Side      int      `json:"side"`
	Entry     float64  `json:"entry_ts"`
	Start     float64  `json:"start"`
	Odds      float64  `json:"odds"`
	Net       float64  `json:"net"`
	Fair      float64  `json:"fair"`
	EV        float64  `json:"ev"`
	Depth     *float64 `json:"depth"`
	FairLiq   *float64 `json:"fair_liq"`
	Sources   []string `json:"sources"`
	Stake     float64  `json:"stake"`
	Capped    bool     `json:"capped"`
	Status    string   `json:"status"`
	Actual    string   `json:"actual"`
	Profit    *float64 `json:"profit"`
	CLV       *float64 `json:"clv"`
	CloseFair *float64 `json:"close_fair"`
	// CloseMethod says where the closing fair came from (Closing.Method).
	CloseMethod string `json:"close_method,omitempty"`
	// CloseOneSided: the closing fair needed one-sided book quotes (no
	// confident two-way price at the close; Closing.OneSided).
	CloseOneSided bool   `json:"close_one_sided,omitempty"`
	Hedge         bool   `json:"hedge"`         // offset an open position in its category
	Pro           string `json:"pro,omitempty"` // team the bet backs (same-game lean)
	// Lean: "neutral" | "unresolved" | "with" (backs the team of the game's
	// first directional bet) | "against" (the other team).
	Lean string `json:"lean"`
}

type Summary struct {
	Entries    int      `json:"entries"`
	Settled    int      `json:"settled"`
	Pending    int      `json:"pending"`
	Won        int      `json:"won"`
	Lost       int      `json:"lost"`
	Voids      int      `json:"voids"`
	Stake      float64  `json:"stake"`
	Profit     float64  `json:"profit"`
	ROI        *float64 `json:"roi"`
	Expected   float64  `json:"expected"`
	Sigma      float64  `json:"sigma"`
	ModelZ     *float64 `json:"model_z"`
	ClusteredZ *float64 `json:"clustered_z"`
	Games      int      `json:"games"`
	Drawdown   float64  `json:"drawdown"`
	AvgCLV     *float64 `json:"avg_clv"`
	BeatClose  *float64 `json:"beat_close"` // share of bets with CLV > 0
	AvgEV      *float64 `json:"avg_ev"`
	UnknownDep int      `json:"unknown_depth"`
	Capped     int      `json:"capped"`
	Hedges     int      `json:"hedges"`
}

// gameLean tracks the same-game lean of one fixture.
type gameLean struct {
	first string            // team of the game's first directional bet
	books map[string]string // venue -> team it backs
}

// GamePoint is the equity curve after one game resolves.
type GamePoint struct {
	Fixture  string  `json:"fixture_id"`
	Match    string  `json:"match"`
	Sport    string  `json:"sport"`
	Start    float64 `json:"start"`
	Bets     int     `json:"bets"`
	Stake    float64 `json:"stake"`
	Profit   float64 `json:"profit"`
	Expected float64 `json:"expected"`
	Equity   float64 `json:"equity"`
	ExpEq    float64 `json:"expected_equity"`
	Sigma    float64 `json:"sigma"` // cumulative model sigma
	Pending  int     `json:"pending"`
}

type Breakdown struct {
	Key string  `json:"key"`
	Sum Summary `json:"summary"`
}

type Result struct {
	Rules      Rules                  `json:"rules"`
	Summary    Summary                `json:"summary"`
	Curve      []GamePoint            `json:"curve"`
	Breakdowns map[string][]Breakdown `json:"breakdowns"`
	Bets       []Selected             `json:"bets"`
	Blocked    map[string]int         `json:"blocked"`
	Meta       Meta                   `json:"meta"`
	Reweight   *ReweightInfo          `json:"reweight,omitempty"`
	Version    int64                  `json:"index_version"`
	Millis     float64                `json:"compute_ms"`
}

func set(xs []string) map[string]bool {
	m := map[string]bool{}
	for _, x := range xs {
		m[x] = true
	}
	return m
}

// Run replays every bet under the rules.
func Run(bets []*Bet, r Rules) (*Result, error) {
	if err := r.validate(); err != nil {
		return nil, err
	}
	books, excluded, groups := set(r.Books), set(r.ExcludeBooks), set(r.Markets)
	search := strings.ToLower(strings.TrimSpace(r.Search))
	all := r.Exposure == "net"
	var rw *reweighter
	if r.reweighting() {
		rw = newReweighter(r.SourceWeights)
	}
	var cands []candidate
	for _, b := range bets {
		if r.Sport != "" && b.Sport != r.Sport || excluded[b.Venue] || len(books) > 0 && !books[b.Venue] ||
			len(groups) > 0 && !groups[Group(b.Market)] || r.FirstDay != "" && b.Day < r.FirstDay || r.LastDay != "" && b.Day > r.LastDay {
			continue
		}
		if search != "" && !strings.Contains(strings.ToLower(b.Match+" "+b.Outcome+" "+b.Subject), search) {
			continue
		}
		since, prevEnd, prevSeg := math.NaN(), math.NaN(), int32(-1)
		for i := range b.Points {
			p := &b.Points[i]
			if rw != nil {
				rp, ok := rw.point(b, p)
				if !ok {
					since, prevEnd = math.NaN(), math.NaN()
					continue
				}
				p = &rp
			}
			begin, end := math.Max(p.From, p.Start-r.FromMinutes*60), math.Min(p.To, p.Start-r.UntilMinutes*60)
			ok := p.EV >= r.MinEV && p.EV <= r.MaxEV && p.Odds >= r.MinOdds && p.Odds <= r.MaxOdds && r.probabilityAllowed(b.Market, p.Odds) && begin < end && r.confident(p.Q)
			avail := math.NaN()
			if ok {
				avail = liquidity(p, r.MinEV)
				if math.IsNaN(avail) {
					ok = r.UnknownDepth || r.MinDepth == 0
				} else {
					ok = avail >= r.MinDepth
				}
			}
			if !ok {
				since, prevEnd = math.NaN(), math.NaN()
				continue
			}
			if math.IsNaN(since) || math.IsNaN(prevEnd) || begin > prevEnd+1e-6 || prevSeg != p.Seg {
				since = begin
			}
			prevEnd, prevSeg = end, p.Seg
			at := math.Max(begin, since+r.Delay)
			if at >= end {
				continue
			}
			cands = append(cands, candidate{at: at, bet: b, point: p, avail: avail})
			if !all {
				break // only the first moment can matter without net exposure
			}
		}
	}
	sort.Slice(cands, func(i, j int) bool {
		a, b := cands[i], cands[j]
		if a.at != b.at {
			return a.at < b.at
		}
		if a.point.EV != b.point.EV {
			return a.point.EV > b.point.EV
		}
		return a.bet.ID < b.bet.ID
	})
	type hold struct {
		dir   int
		venue string
	}
	taken := map[string]bool{}
	lines := map[string]bool{}
	cats := map[string][]hold{}
	blocked := map[string]int{}
	blockedBets := map[string]map[string]bool{"same direction": {}, "hedge on same book": {}, "line taken": {},
		"against book's lean": {}, "against game's lean": {}}
	leans := map[string]*gameLean{}
	out := []Selected{}
	for _, c := range cands {
		b := c.bet
		if taken[b.ID] {
			continue
		}
		gl := leans[b.Fixture]
		if b.Lean == leanTeam && r.SameGame != "" && gl != nil {
			if r.SameGame == "game" && gl.first != b.Pro {
				blockedBets["against game's lean"][b.ID] = true
				continue
			}
			if want, ok := gl.books[b.Venue]; r.SameGame == "book" && ok && want != b.Pro {
				blockedBets["against book's lean"][b.ID] = true
				continue
			}
		}
		hedge := false
		line := ""
		if b.Line != nil {
			line = fmt.Sprint(*b.Line)
		}
		switch r.Exposure {
		case "line":
			key := b.Fixture + "|" + b.Market + "|" + b.Subject + "|" + line
			if lines[key] {
				blockedBets["line taken"][b.ID] = true
				continue
			}
			lines[key] = true
		case "net":
			key := b.Fixture + "|" + b.Market + "|" + b.Subject
			if domain.OutcomeCount(b.Market) == 3 {
				key += "|outcome:" + fmt.Sprint(b.Side)
			}
			dir := 1
			if b.Side == 1 && domain.OutcomeCount(b.Market) == 2 {
				dir = -1
			}
			net := 0
			for _, h := range cats[key] {
				net += h.dir
			}
			if net+dir > 1 || net+dir < -1 {
				blockedBets["same direction"][b.ID] = true
				continue
			}
			if net == -dir {
				clash := false
				for _, h := range cats[key] {
					clash = clash || h.dir == -dir && h.venue == b.Venue
				}
				if clash {
					blockedBets["hedge on same book"][b.ID] = true
					continue
				}
				hedge = true
			}
			cats[key] = append(cats[key], hold{dir, b.Venue})
		}
		taken[b.ID] = true
		lean := "neutral"
		switch b.Lean {
		case leanUnresolved:
			lean = "unresolved"
		case leanTeam:
			if gl == nil {
				gl = &gameLean{first: b.Pro, books: map[string]string{}}
				leans[b.Fixture] = gl
			}
			if _, ok := gl.books[b.Venue]; !ok {
				gl.books[b.Venue] = b.Pro
			}
			lean = "with"
			if b.Pro != gl.first {
				lean = "against"
			}
		}
		p := c.point
		fair := 1/p.Net + (p.Fair-1/p.Net)*r.Shrink
		requested := r.Flat
		if r.StakeMode == "kelly" {
			k := math.Max(0, math.Min(1, (p.Net*fair-1)/(p.Net-1)))
			requested = math.Min(r.Bankroll, k*r.Kelly*r.Bankroll)
		}
		stake := requested
		if r.CapDepth && !math.IsNaN(c.avail) {
			stake = math.Min(stake, c.avail)
		}
		if stake <= 0 {
			continue
		}
		net := fillNet(p, stake, r.MinEV)
		s := Selected{ID: b.ID, Fixture: b.Fixture, Sport: b.Sport, Match: b.Match, Market: b.Market, Group: Group(b.Market),
			Outcome: b.Outcome, Venue: b.Venue, Side: b.Side, Entry: c.at, Start: p.Start, Odds: p.Odds, Net: net, Fair: p.Fair,
			EV: net*p.Fair - 1, Stake: stake, Capped: stake < requested, Status: b.Settlement.Status, Actual: b.Settlement.Actual, Hedge: hedge,
			Pro: b.Pro, Lean: lean}
		if !math.IsNaN(c.avail) {
			v := c.avail
			s.Depth = &v
		}
		if p.Q != nil {
			s.Sources = p.Q.Src
			if p.Q.Liq != nil {
				v := p.Q.liqSum
				s.FairLiq = &v
			}
		}
		switch b.Settlement.Status {
		case "won":
			v := stake * (net - 1)
			s.Profit = &v
		case "lost":
			v := -stake
			s.Profit = &v
		case "void", "push":
			v := 0.0
			s.Profit = &v
		}
		if b.Closing != nil && !b.Closing.Provisional && b.Closing.Fair > 0 {
			v, f := net*b.Closing.Fair-1, b.Closing.Fair
			s.CLV, s.CloseFair, s.CloseMethod, s.CloseOneSided = &v, &f, b.Closing.Method, b.Closing.OneSided
			if rw != nil {
				if cf, ok := rw.closing(b); ok {
					v, f = net*cf-1, cf
					s.CLV, s.CloseFair, s.CloseMethod = &v, &f, b.Closing.Method+" (re-weighted)"
				}
			}
		}
		out = append(out, s)
	}
	for k, m := range blockedBets {
		for id := range m {
			if !taken[id] {
				blocked[k]++
			}
		}
	}
	if rw != nil && rw.info.Repriced == 0 && rw.info.NoVotes > 0 {
		return nil, errNoVotes
	}
	res := &Result{Rules: r, Bets: out, Summary: summarize(out), Curve: curve(out), Blocked: blocked, Breakdowns: map[string][]Breakdown{}}
	if rw != nil {
		res.Reweight = rw.info
	}
	res.Breakdowns["book"] = breakdown(out, func(s *Selected) string { return s.Venue })
	res.Breakdowns["market"] = breakdown(out, func(s *Selected) string { return s.Group })
	res.Breakdowns["lean"] = breakdown(out, func(s *Selected) string { return s.Lean })
	res.Breakdowns["close"] = breakdown(out, func(s *Selected) string {
		if s.CloseMethod == "" {
			return "no closing fair"
		}
		return s.CloseMethod
	})
	res.Breakdowns["league"] = breakdown(out, func(s *Selected) string { return strings.ToUpper(s.Sport) })
	res.Breakdowns["ev"] = breakdown(out, func(s *Selected) string {
		for _, edge := range []float64{.03, .05, .07, .10, .15} {
			if s.EV < edge {
				return fmt.Sprintf("< %.0f%%", edge*100)
			}
		}
		return ">= 15%"
	})
	res.Breakdowns["entry"] = breakdown(out, func(s *Selected) string {
		m := (s.Start - s.Entry) / 60
		for _, edge := range []float64{5, 15, 30, 60, 120, 240} {
			if m <= edge {
				return fmt.Sprintf("<= %.0f min before", edge)
			}
		}
		return "> 4 h before"
	})
	return res, nil
}

func breakdown(bets []Selected, key func(*Selected) string) []Breakdown {
	groups := map[string][]Selected{}
	for i := range bets {
		k := key(&bets[i])
		groups[k] = append(groups[k], bets[i])
	}
	out := make([]Breakdown, 0, len(groups))
	for k, g := range groups {
		out = append(out, Breakdown{Key: k, Sum: summarize(g)})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Key < out[j].Key })
	return out
}

func corrGroup(s *Selected) string {
	return s.Fixture + "|" + s.Market + "|" + s.Outcome[:len(s.Outcome)-len(lineSuffix(s.Outcome))] + "|" + fmt.Sprint(s.Side)
}

// lineSuffix strips a trailing number so alternate rungs share a group.
func lineSuffix(o string) string {
	i := strings.LastIndexByte(o, ' ')
	if i < 0 {
		return ""
	}
	tail := o[i:]
	for _, c := range tail[1:] {
		if !(c >= '0' && c <= '9' || c == '.' || c == '+' || c == '-') {
			return ""
		}
	}
	return tail
}

func summarize(bets []Selected) Summary {
	var s Summary
	equity, peak := 0.0, 0.0
	corr := map[string]float64{}
	games := map[string]float64{}
	clvN, clvSum, beat, evSum := 0, 0.0, 0, 0.0
	sorted := append([]Selected(nil), bets...)
	sort.SliceStable(sorted, func(i, j int) bool { return sorted[i].Entry < sorted[j].Entry })
	for i := range sorted {
		b := &sorted[i]
		s.Entries++
		evSum += b.EV
		if b.Depth == nil {
			s.UnknownDep++
		}
		if b.Capped {
			s.Capped++
		}
		if b.Hedge {
			s.Hedges++
		}
		if b.CLV != nil {
			clvN++
			clvSum += *b.CLV
			if *b.CLV > 0 {
				beat++
			}
		}
		if b.Profit == nil {
			continue
		}
		s.Settled++
		s.Profit += *b.Profit
		s.Stake += b.Stake
		equity += *b.Profit
		peak = math.Max(peak, equity)
		s.Drawdown = math.Max(s.Drawdown, peak-equity)
		switch b.Status {
		case "won":
			s.Won++
		case "lost":
			s.Lost++
		default:
			s.Voids++
			continue
		}
		e := b.Stake * (b.Net*b.Fair - 1)
		sd := b.Stake * b.Net * math.Sqrt(b.Fair*(1-b.Fair))
		s.Expected += e
		corr[corrGroup(b)] += sd
		games[b.Fixture] += *b.Profit - e
	}
	s.Pending = s.Entries - s.Settled
	v := 0.0
	for _, x := range corr {
		v += x * x
	}
	s.Sigma = math.Sqrt(v)
	if s.Stake > 0 {
		x := s.Profit / s.Stake
		s.ROI = &x
	}
	if s.Sigma > 0 {
		x := (s.Profit - s.Expected) / s.Sigma
		s.ModelZ = &x
	}
	s.Games = len(games)
	if n := float64(len(games)); n > 1 {
		mean := 0.0
		for _, x := range games {
			mean += x
		}
		mean /= n
		ss := 0.0
		for _, x := range games {
			ss += (x - mean) * (x - mean)
		}
		if se := math.Sqrt(n / (n - 1) * ss); se > 0 {
			x := (s.Profit - s.Expected) / se
			s.ClusteredZ = &x
		}
	}
	if clvN > 0 {
		a, bc := clvSum/float64(clvN), float64(beat)/float64(clvN)
		s.AvgCLV, s.BeatClose = &a, &bc
	}
	if s.Entries > 0 {
		a := evSum / float64(s.Entries)
		s.AvgEV = &a
	}
	return s
}

// curve resolves each game at once, in kickoff order (ties by match name,
// then id), cumulating its settled P/L against the model's expectation.
func curve(bets []Selected) []GamePoint {
	byGame := map[string]*GamePoint{}
	corr := map[string]map[string]float64{}
	for i := range bets {
		b := &bets[i]
		g := byGame[b.Fixture]
		if g == nil {
			g = &GamePoint{Fixture: b.Fixture, Match: b.Match, Sport: b.Sport, Start: b.Start}
			byGame[b.Fixture] = g
			corr[b.Fixture] = map[string]float64{}
		}
		g.Start = math.Max(g.Start, b.Start)
		if b.Profit == nil {
			g.Pending++
			continue
		}
		g.Bets++
		g.Stake += b.Stake
		g.Profit += *b.Profit
		if b.Status == "won" || b.Status == "lost" {
			g.Expected += b.Stake * (b.Net*b.Fair - 1)
			corr[b.Fixture][corrGroup(b)] += b.Stake * b.Net * math.Sqrt(b.Fair*(1-b.Fair))
		}
	}
	out := []GamePoint{}
	for _, g := range byGame {
		if g.Bets > 0 {
			out = append(out, *g)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Start != out[j].Start {
			return out[i].Start < out[j].Start
		}
		if out[i].Match != out[j].Match {
			return out[i].Match < out[j].Match
		}
		return out[i].Fixture < out[j].Fixture
	})
	eq, ex, v := 0.0, 0.0, 0.0
	for i := range out {
		eq += out[i].Profit
		ex += out[i].Expected
		for _, x := range corr[out[i].Fixture] {
			v += x * x
		}
		out[i].Equity, out[i].ExpEq, out[i].Sigma = eq, ex, math.Sqrt(v)
	}
	return out
}
