package consensus

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"fmt"
	"math"
	"sort"
	"strings"
	"time"
)

// Package consensus is the sportsbooks' consensus line: the closing line when
// the exchanges are too wide to price a market. It lives outside the archive's
// MODEL_SOURCES on purpose (user's call, 2026-11-18: changing this formula must
// be trivial): the archive records every book's closing prices (archive.Close
// .Book) and the backtest applies this package to them when it loads, so a
// change here is a server rebuild + backtest reload, never a journal replay.
// The live inspector and mock bets call it directly.

// Consensus is the market's line when the exchanges are too wide to price it
// (user's call, 2026-11-17): a devig of the liquid sportsbooks, used for the
// closing line (Closing), never to select a bet.
//
// Why it exists: with exchanges held to MaxExchangeSpread (3c), most player
// props have no confident Blend near kickoff -- on the 2026-11-17 board only
// ~2% of player markets had an exchange that tight (Novig props' median spread
// was 9c, Kalshi's 6c) -- so the closing fair would otherwise be whatever
// Blend last managed, often hours old, or a 7-9c-wide exchange mid (Andrew
// Wiggins Over 10.5: Novig 43/50 + ProphetX 42.6/51.9 gave 46.8% while every
// US book's one-sided Over said <= 44% with its margin in).
//
// How (each choice checked against the markets with an exchange <= 3c wide on
// the 2026-11-17 board: 423 game, 264 player markets, the books never seeing
// the exchange):
//   - Each book's two-way price is devigged by equal margin (Shin's method,
//     which for a two-way is the same thing): fair = implied - hold/2. Power
//     devig, the Pinnacle model's, was worse here (player MAE 2.04pp vs 1.74,
//     game 0.84 vs 0.66; power read player longshots ~2.8pp low).
//   - A one-sided quote (alternate ladders: "To Score 11+" lists no Under) is
//     devigged with that book's own typical two-way hold (bookHold, measured
//     the same day): fair = implied - hold/2. Per book that was 1.9pp MAE, as
//     good as a two-way book (~2pp), ~0.7pp conservative on the quoted side.
//     It counts half: the hold is assumed, not read.
//     And only when the two-way prices alone can't make a confident
//     consensus (two-way first, 2026-11-20: see Consensus).
//   - Weight = tier / max(hold, 2%): a low-margin book is a sharper one, and
//     the market-making / highest-limit books count more (consensusTier).
//   - Identical prices count once (Kambi and Hard Rock skins repeat one feed).
//   - Bettable books are left out: they're the prices being beaten.
//   - Exchanges that pass Blend's own cutoffs (tight, uncrossed) vote too,
//     weighted as Blend weighs them.
//   - Combined in log-odds, after dropping votes more than consensusTrim from
//     the weighted median (a mis-mapped market, a stale rung).
//
// Confident with >= 3 independent votes, or 2 when one is a sharp book or a
// tight exchange.

// bookHold is each book's median two-way hold [game, player prop], measured
// on the live board 2026-11-17 (books with >= 30 two-way quotes). 0 = not
// measured: the kind's median is used.
var bookHold = map[string][2]float64{
	"1xbet": {.056, 0}, "3et": {.038, 0}, "888sport": {.073, .100}, "ballybet": {.053, 0}, "bet105": {.036, 0},
	"bet365": {.073, .058}, "bet99": {.041, .069}, "betano": {.084, .087}, "betjack": {.053, 0}, "betly": {.081, .084},
	"betmgm": {.048, 0}, "betobet": {.057, .087}, "betparx": {.053, .075}, "betsafe": {0, .088}, "betwayca": {.050, .079},
	"bookmaker": {0, .068}, "bovada": {.066, .067}, "caesars": {.067, .072}, "courtside": {.044, .067},
	"desertdiamond": {.053, .075}, "draftkings": {.053, .067}, "fanatics": {.051, .069}, "fanduel": {.049, .069},
	"hardrock": {.048, .068}, "hardrockoh": {.048, .068}, "heritage": {.089, .070}, "jazzsports": {.080, .070},
	"ladbrokesuk": {.060, 0}, "leovegas": {.075, .075}, "mybookie": {.080, 0}, "neobet": {.069, 0}, "onyxodds": {.053, .068},
	"pinnacle": {.038, 0}, "playalberta": {.040, .079}, "playnow": {.090, 0}, "pointsbetca": {.076, .070},
	"primesports": {0, .068}, "primesportsoh": {0, .068}, "prolineplus": {.053, .075}, "rebet": {.072, .111},
	"resortsworld": {.046, .069}, "rivers": {.053, .076}, "shuffle": {.060, 0}, "stake": {.060, .150},
	"talksportbet": {.080, .076}, "thescore": {.055, .068}, "tonybet": {.050, 0}, "unibet": {.052, .073},
	"virginbet": {.052, .073}, "wynn": {.041, .072},
}

var medianHold = [2]float64{.055, .070}

// noVig: references quoting an already-devigged line (Sportradar via BestBook,
// both sides summing to 100%; fair.noVigBooks). Pinnacle-equal (user's call,
// 2026-11-20): Pinnacle's tier and hold.
var noVig = map[string]bool{"sportradar": true}

// consensusTier: sharp books 3, the big US books (the liquid, high-limit
// ones) 1.5, everything else 1.
var consensusTier = map[string]float64{
	"pinnacle": 3, "circa": 3, "bookmaker": 3, "sportradar": 3,
	"fanduel": 1.5, "draftkings": 1.5, "fanatics": 1.5, "caesars": 1.5, "betmgm": 1.5, "bet365": 1.5,
	"thescore": 1.5, "hardrock": 1.5, "rivers": 1.5,
}

const (
	consensusMaxHold = .15 // a two-way book above this is too noisy to read
	consensusTrim    = .08 // votes this far from the weighted median are dropped
	oneSidedWeight   = .5
)

func holdFor(book string, player bool) float64 {
	k := 0
	if player {
		k = 1
	}
	if h := bookHold[book][k]; h > 0 {
		return h
	}
	return medianHold[k]
}

type vote struct {
	p        float64 // side A
	w        float64
	anchor   bool // a sharp book or a tight exchange
	oneSided bool
	venues   []string
}

// Consensus prices m from the sportsbooks (plus any exchange tight enough for
// Blend), excluding the exclude book's own quote. Method "consensus".
func Consensus(m domain.Market, exclude string, now time.Time, c fair.Config) domain.Fair {
 if domain.OutcomeCount(m.Key)==3 { return threeWay(m,exclude,now,c) }
	out := domain.Fair{Method: "consensus"}
	player := strings.Contains(m.Key, "_player_")
	ex := domain.BookID(exclude)
	votes := []vote{}
	seen := map[string]int{} // price key -> index in votes
	add := func(key string, v vote) bool {
		if i, ok := seen[key]; ok {
			v.venues = append(votes[i].venues, v.venues...)
			if v.w > votes[i].w {
				votes[i] = v
			} else {
				votes[i].venues = v.venues
			}
			return false
		}
		seen[key] = len(votes)
		votes = append(votes, v)
		return true
	}
	// Tight exchanges, as Blend weighs them (own quote excluded there too).
	b := fair.Blend(m, exclude, now, c)
	if b.Reason != "crossed reference venues" {
		for _, s := range b.Sources {
			if !fair.IsExchange(s.Venue) || s.Weight[0] <= 0 || s.Weight[1] <= 0 || s.Mid[0]+s.Mid[1] <= 0 {
				continue
			}
			p := s.Mid[0] / (s.Mid[0] + s.Mid[1])
			w := math.Min(s.Weight[0], s.Weight[1])
			add("x|"+s.Venue, vote{p: p, w: w, anchor: true, venues: []string{s.Venue}})
			out.Sources = append(out.Sources, domain.Source{Venue: s.Venue, Mid: [3]float64{p, 1 - p}, Weight: [3]float64{w, w}, Bid: s.Bid, Ask: s.Ask, Note: "exchange inside the spread cutoff"})
		}
	}
	// Sportsbooks: direct quotes, then a screen's per-book two-way for a book
	// not quoted directly (as Blend reads sharp books).
	type book struct {
		via string
		q   domain.Quote
	}
	books := map[string]book{}
	for v, q := range m.Quotes {
		if fair.IsExchange(v) || v == "predictfun" || fair.IsScreen(v) {
			continue
		}
		books[domain.BookID(v)] = book{q: q}
	}
	for _, name := range screenBooks(m) {
		if d, ok := books[name]; ok && fair.Fresh(d.q, now, c) {
			continue
		}
		if q, via, ok := fair.ScreenBook(m, name, now, c); ok {
			books[name] = book{via: via, q: q}
		}
	}
	names := make([]string, 0, len(books))
	for n := range books {
		names = append(names, n)
	}
	sort.Strings(names)
	for _, name := range names {
		q, via := books[name].q, books[name].via
		s := domain.Source{Venue: name, Via: via}
		tier := consensusTier[name]
		if tier == 0 {
			tier = 1
		}
		if mult, ok := c.SourceWeights[name]; ok {
			tier *= mult
		}
		a, bo := q.Legs[0].Odds, q.Legs[1].Odds
		switch {
		case name == ex:
			s.Reason = "own quote excluded"
		case c.Bettable[name]:
			s.Reason = "bettable book (the price being beaten)"
		case !q.EVEligible:
			s.Reason = "not a verified two-way market"
		case !fair.Fresh(q, now, c):
			s.Reason = fmt.Sprintf("stale source (last seen %s ago)", now.Sub(q.Observed).Round(time.Second))
		case tier <= 0:
			s.Reason = "disabled in pricing settings"
		case a > 1 && bo > 1:
			ia, ib := 1/a, 1/bo
			h := ia + ib - 1
			p := ia - h/2
			if h < 0 || h > consensusMaxHold {
				s.Reason = fmt.Sprintf("hold %.1f%% outside 0-%.0f%%", h*100, consensusMaxHold*100)
			} else if p <= .005 || p >= .995 {
				s.Reason = "devigged price out of range"
			} else {
				wh := h
				if noVig[name] {
					// Already devigged (0% hold): weighted as Pinnacle at its
					// measured hold, not as a 0%-hold super-sharp book.
					wh = holdFor("pinnacle", player)
				}
				w := tier / math.Max(wh, .02)
				s.Mid, s.Weight = [3]float64{p, 1 - p}, [3]float64{w, w}
				s.Note = fmt.Sprintf("two-way, hold %.1f%%", h*100)
				if !add(fmt.Sprintf("2|%.4f|%.4f", a, bo), vote{p: p, w: w, anchor: fair.IsSharp(name), venues: []string{name}}) {
					s.Note += " (same price as another book: counted once)"
				}
			}
		case a > 1 || bo > 1:
			side, odds := 0, a
			if bo > 1 {
				side, odds = 1, bo
			}
			h := holdFor(name, player)
			p := 1/odds - h/2 // the quoted side
			if p <= .005 || p >= .995 {
				s.Reason = "devigged price out of range"
				break
			}
			pa := p
			if side == 1 {
				pa = 1 - p
			}
			w := oneSidedWeight * tier / math.Max(h, .02)
			s.Mid = [3]float64{pa, 1 - pa}
			s.Weight[side] = w
			s.Note = fmt.Sprintf("one-sided, assumed hold %.1f%%", h*100)
			if !add(fmt.Sprintf("1|%d|%.4f", side, odds), vote{p: pa, w: w, anchor: fair.IsSharp(name), oneSided: true, venues: []string{name}}) {
				s.Note += " (same price as another book: counted once)"
			}
		default:
			s.Reason = "no price"
		}
		out.Sources = append(out.Sources, s)
	}
	if len(votes) == 0 {
		out.Reason = "no sportsbook prices for a consensus"
		return out
	}
	// Two-way first (user's call, 2026-11-20): when the two-way prices alone
	// (two-way books + tight exchanges) are confident, the one-sided quotes
	// are left out. Near even money an Over-only "8+" quote carries ~4.4-5.2pp
	// of juice on the Over, not the hold/2 (~3.5pp) assumed for it (measured
	// on 1,271 player markets with >= 3 two-way books, 2026-11-20), so a crowd
	// of them pulled a market the two-way books put at 54.3 to 55.6 (Luka
	// Doncic Over 7.5 assists, CHA v LAL 2026-11-18). They still price the
	// alternate rungs no book quotes both sides of (~85% of the player
	// markets a consensus can price).
	two := make([]vote, 0, len(votes))
	for _, v := range votes {
		if !v.oneSided {
			two = append(two, v)
		}
	}
	used, dropped := votes, map[string]bool{}
	if len(two) < len(votes) {
		if _, _, _, ok := combine(two); ok {
			used = two
			for _, v := range votes {
				if v.oneSided {
					for _, name := range v.venues {
						dropped[name] = true
					}
				}
			}
		}
	}
	p, n, med, ok := combine(used)
	for i := range out.Sources {
		s := &out.Sources[i]
		if s.Reason != "" || (s.Weight[0] <= 0 && s.Weight[1] <= 0) {
			continue
		}
		switch {
		case dropped[s.Venue]:
			s.Reason = "one-sided: the two-way prices are enough"
			s.Weight = [3]float64{}
		case math.Abs(s.Mid[0]-med) > consensusTrim:
			s.Reason = fmt.Sprintf("more than %.0fpp from the median", consensusTrim*100)
			s.Weight = [3]float64{}
		}
	}
	out.Prob = [3]float64{p, 1 - p}
	out.Votes = n
	if ok {
		out.Confident = true
	} else {
		out.Reason = fmt.Sprintf("only %d independent book price(s) for a consensus", n)
	}
	return out
}

// combine is the weighted median, outliers more than consensusTrim from it
// dropped, the rest averaged in log-odds. ok = confident: >= 3 votes, or 2
// with an anchor.
func combine(votes []vote) (p float64, n int, med float64, ok bool) {
	if len(votes) == 0 {
		return 0, 0, 0, false
	}
	sorted := append([]vote(nil), votes...)
	sort.Slice(sorted, func(i, j int) bool { return sorted[i].p < sorted[j].p })
	total := 0.0
	for _, v := range sorted {
		total += v.w
	}
	med, acc := sorted[len(sorted)-1].p, 0.0
	for _, v := range sorted {
		acc += v.w
		if acc >= total/2 {
			med = v.p
			break
		}
	}
	var sum, w float64
	anchor := false
	for _, v := range votes {
		if math.Abs(v.p-med) > consensusTrim {
			continue
		}
		sum += v.w * math.Log(v.p/(1-v.p))
		w += v.w
		n++
		anchor = anchor || v.anchor
	}
	p = 1 / (1 + math.Exp(-sum/w))
	return p, n, med, n >= 3 || (anchor && n >= 2)
}

// Closing is the fair a closing line is read from: Blend when it is
// confident, else the books' Consensus.
func Closing(m domain.Market, exclude string, now time.Time, c fair.Config) domain.Fair {
	f := fair.Blend(m, exclude, now, c)
	if f.Confident && f.Reason == "" {
		return f
	}
	cs := Consensus(m, exclude, now, c)
	if cs.Confident {
		return cs
	}
	if f.Reason != "" && cs.Reason != "" {
		f.Reason += "; " + cs.Reason
	}
	return f
}

// screenBooks lists every book a screen names on this market.
func screenBooks(m domain.Market) []string {
	set := map[string]bool{}
	for screen, q := range m.Quotes {
		if !fair.IsScreen(screen) {
			continue
		}
		for _, l := range q.Legs {
			for _, p := range l.ViaBooks {
				set[domain.BookID(p.Book)] = true
			}
			if l.Via != "" {
				set[domain.BookID(l.Via)] = true
			}
		}
	}
	out := make([]string, 0, len(set))
	for b := range set {
		if !fair.IsExchange(b) {
			out = append(out, b)
		}
	}
	sort.Strings(out)
	return out
}
