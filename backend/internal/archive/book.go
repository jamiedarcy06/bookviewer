package archive

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/research"
	"time"
)

// BookQuote is one venue's price at a market's final pre-start read. Each
// bet's Close carries the whole market's (Close.Book) so the backtest can
// price the closing line from the books itself (internal/consensus, user's
// call 2026-11-18) -- a change to that formula then never needs a journal
// replay. Only what a price needs: both sides' odds, an exchange's bid/ask,
// a screen's per-book prices, and when it was seen.
type BookQuote struct {
	Odds [3]float64  `json:"o"`
	Bid  *[3]float64 `json:"b,omitempty"`
	Ask  *[3]float64 `json:"a,omitempty"`
	// Screens and relays: the book each side's price came from, and every
	// book a screen lists per side.
	Via      *[3]string     `json:"v,omitempty"`
	ViaBooks *[3][]ViaPrice `json:"vb,omitempty"`
	Obs      float64        `json:"t"`
	NotEV    bool           `json:"x,omitempty"`
}

type ViaPrice struct {
	Book string  `json:"k"`
	Odds float64 `json:"o"`
}

func bookOf(q domain.Quote) BookQuote {
	b := BookQuote{Odds: [3]float64{q.Legs[0].Odds, q.Legs[1].Odds, q.Legs[2].Odds}, Obs: epoch(q.Observed), NotEV: !q.EVEligible}
	if q.Legs[2].Bid > 0 || q.Legs[2].Ask > 0 || q.Legs[0].Bid > 0 || q.Legs[0].Ask > 0 || q.Legs[1].Bid > 0 || q.Legs[1].Ask > 0 {
		b.Bid = &[3]float64{q.Legs[0].Bid, q.Legs[1].Bid, q.Legs[2].Bid}
		b.Ask = &[3]float64{q.Legs[0].Ask, q.Legs[1].Ask, q.Legs[2].Ask}
	}
	if q.Legs[2].Via != "" || q.Legs[0].Via != "" || q.Legs[1].Via != "" {
		b.Via = &[3]string{q.Legs[0].Via, q.Legs[1].Via, q.Legs[2].Via}
	}
	if len(q.Legs[2].ViaBooks)>0 || len(q.Legs[0].ViaBooks) > 0 || len(q.Legs[1].ViaBooks) > 0 {
		var vb [3][]ViaPrice
		for i, l := range q.Legs {
			for _, p := range l.ViaBooks {
				vb[i] = append(vb[i], ViaPrice{p.Book, p.Odds})
			}
		}
		b.ViaBooks = &vb
	}
	return b
}

// Quote rebuilds the domain quote a BookQuote was taken from (prices and
// observation time only).
func (b BookQuote) Quote() domain.Quote {
	q := domain.Quote{EVEligible: !b.NotEV, Observed: plainTime(b.Obs)}
	for i := range q.Legs {
		q.Legs[i].Odds = b.Odds[i]
		if b.Bid != nil {
			q.Legs[i].Bid, q.Legs[i].Ask = b.Bid[i], b.Ask[i]
		}
		if b.Via != nil {
			q.Legs[i].Via = b.Via[i]
		}
		if b.ViaBooks != nil {
			for _, p := range b.ViaBooks[i] {
				q.Legs[i].ViaBooks = append(q.Legs[i].ViaBooks, domain.BookPrice{Book: p.Book, Odds: p.Odds})
			}
		}
	}
	return q
}

func plainTime(x float64) time.Time {
	sec := int64(x)
	return time.Unix(sec, int64((x-float64(sec))*1e9)).UTC()
}

// final is a market's latest read while a position is open on it: its
// closing book once the game starts.
type final struct {
	At       float64              `json:"at"`
	Recorded string               `json:"recorded"`
	Start    time.Time            `json:"start"`
	Book     map[string]BookQuote `json:"book"`
}

func finalOf(d *research.Detail, at float64) final {
	book := make(map[string]BookQuote, len(d.Market.Quotes))
	for v, q := range d.Market.Quotes {
		book[v] = bookOf(q)
	}
	return final{At: at, Recorded: d.Market.ID, Start: d.Market.Fixture.Start, Book: book}
}
