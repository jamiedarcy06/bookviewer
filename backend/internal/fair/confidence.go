package fair

import (
	"bookviewer/internal/domain"
	"math"
)

// Confidence (2026-11-29, user's ask: "a confidence rating backed by
// liquidity, or sharp books crossing") grades how much a +EV row's edge can
// be trusted. Display/sort only: it never changes the fair, the EV or which
// rows exist, so the archive and the backtest are untouched by it.
//
// Score is 0-100, the sum of five parts, each kept on the row so the board
// can show the breakdown:
//
//	Agree  (35) weight-share of the fair's voting sources that, each on its
//	            own, also call this bet +EV after fee (net x source mid > 1).
//	            One source carrying the fair while the rest disagree scores low.
//	Cross  (15) the bet price crosses a reference: an exchange's bid on this
//	            side, or a sharp book's price on the other side, already pays
//	            more than the bet costs -- backing here and laying there locks
//	            a profit, the hardest evidence the price is stale.
//	Anchor (15) a sharp book (Pinnacle, ...) votes in the fair: 15; else two
//	            or more exchanges agree: 8.
//	Breadth(10) number of voting sources, full marks at 4.
//	Liquid (25) $ stakeable at the bet's price, log-scaled $20 -> 0, $1000+
//	            -> 25; a book that publishes no depth (most sportsbooks)
//	            scores a neutral 10 rather than nothing.

const (
	confAgree   = 35.0
	confCross   = 15.0
	confAnchor  = 15.0
	confExchOK  = 8.0
	confBreadth = 10.0
	confLiquid  = 25.0
	confNoDepth = 10.0
	confLowUSD  = 20.0
	confHighUSD = 1000.0
)

// Rate scores one bet (side of m at net odds, depth $) against the fair f
// that priced it.
func Rate(m domain.Market, f domain.Fair, side int, net float64, depth *float64) *domain.Confidence {
	n := domain.OutcomeCount(m.Key)
	c := &domain.Confidence{}
	price := 1 / net
	var total, agree float64
	exchangesUsed := 0
	for _, s := range f.Sources {
		w := s.Weight[side]
		if w <= 0 || s.Mid[side] <= 0 {
			continue
		}
		c.Sources++
		total += w
		if net*s.Mid[side] > 1 {
			c.Beats++
			agree += w
		}
		sharp := sharpBooks[domain.BookID(s.Venue)]
		if sharp {
			c.Sharp = true
		} else {
			exchangesUsed++
		}
		// What the reference already pays for this side.
		floor := 0.0
		if !sharp {
			floor = s.Bid[side]
		} else if n == 2 && s.Via == "" {
			if q, ok := m.Quotes[s.Venue]; ok && q.Legs[1-side].Odds > 1 {
				floor = 1 - 1/q.Legs[1-side].Odds
			}
		}
		if floor > price+1e-9 {
			c.Cross = append(c.Cross, s.Venue)
		}
	}
	if total > 0 {
		c.Agree = agree / total
	}
	score := confAgree * c.Agree
	if len(c.Cross) > 0 {
		score += confCross
	}
	if c.Sharp {
		score += confAnchor
	} else if exchangesUsed >= 2 {
		score += confExchOK
	}
	score += confBreadth * math.Min(float64(c.Sources), 4) / 4
	if depth == nil {
		c.Liquid = confNoDepth
	} else if *depth > confLowUSD {
		c.Liquid = confLiquid * math.Min(1, math.Log(*depth/confLowUSD)/math.Log(confHighUSD/confLowUSD))
	}
	score += c.Liquid
	c.Score = math.Round(score*10) / 10
	c.Agree = math.Round(c.Agree*1000) / 1000
	c.Liquid = math.Round(c.Liquid*10) / 10
	return c
}
