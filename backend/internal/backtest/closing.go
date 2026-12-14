package backtest

import (
	"bookviewer/internal/consensus"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"encoding/json"
	"math"
	"strings"
	"time"
)

// ClosingConfig is the fair config the consensus close is priced with: the
// live pricing settings (pricing.json), set by the server at startup, so a
// source switched off there (Sportradar, 2026-11-22) is off in the closing
// line too.
var ClosingConfig = fair.Default()

// resolveClosing picks a bet's closing line when its part is read (user's
// call, 2026-11-18): the Blend when it was confident at the market's last
// pre-start read, else the sportsbooks' consensus (internal/consensus) of the
// book the archive kept at that read. The formula is applied here, not in the
// archive, so changing it is a server rebuild + backtest reload, never a
// journal replay. The book is dropped afterwards (memory).
func resolveClosing(b *Bet) {
	c := b.Closing
	if c == nil {
		return
	}
	defer func() { c.Book = nil }()
	if c.At > 0 && c.At >= c.FinalAt {
		c.Method = "blend"
		return
	}
	if len(c.Book) > 0 {
		m := domain.Market{ID: c.FinalRecorded, Key: b.Market, Subject: b.Subject, Line: b.Line,
			Fixture: domain.Fixture{Sport: b.Sport}, Quotes: make(map[string]domain.Quote, len(c.Book))}
		for v, q := range c.Book {
			m.Quotes[v] = q.Quote()
		}
		f := consensus.Consensus(m, b.Venue, epochTime(c.FinalAt), ClosingConfig)
		if f.Confident && f.Prob[b.Side] > 0 {
			c.BlendAt, c.BlendFair = c.At, c.Fair
			c.At, c.Fair, c.Recorded, c.Method = c.FinalAt, f.Prob[b.Side], c.FinalRecorded, "consensus"
			used := []domain.Source{}
			for _, s := range f.Sources {
				if s.Reason == "" && (s.Weight[0] > 0 || s.Weight[1] > 0) {
					used = append(used, s)
					c.OneSided = c.OneSided || strings.HasPrefix(s.Note, "one-sided")
				}
			}
			c.Sources, _ = json.Marshal(used)
			return
		}
	}
	if c.At > 0 {
		c.Method = "stale blend"
		return
	}
	// Never a confident Blend and no consensus: no closing fair.
	c.Fair, c.Method = 0, ""
}

func epochTime(x float64) time.Time {
	sec, frac := math.Modf(x)
	return time.Unix(int64(sec), int64(frac*1e9)).UTC()
}
