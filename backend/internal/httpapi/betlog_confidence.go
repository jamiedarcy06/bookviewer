package httpapi

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"encoding/json"
	"strconv"
)

// Confidence at placement on the real bet log (2026-11-29, user's ask). The
// board's fair.Rate, run on the bet's entry snapshot (the market + model fair
// captured when it was logged from a market) at the user's accepted odds.
// Bets logged from a market since then store it ("confidence", JSON, rated
// with the live pricing config); older ones are rated from their snapshot
// with the default config (only the exchange depth floor can differ).
// Manually entered bets have no snapshot and so no confidence.
func entryConfidence(r logRow, cfg fair.Config) *domain.Confidence {
	if r["entry_snapshot"] == "" {
		return nil
	}
	side, err := strconv.Atoi(r["side"])
	if err != nil {
		return nil
	}
	var snap logMarketSnapshot
	if json.Unmarshal([]byte(r["entry_snapshot"]), &snap) != nil || snap.Market.ID == "" {
		return nil
	}
	if side < 0 || side >= domain.OutcomeCount(snap.Market.Key) || !snap.Fair.Confident || snap.Fair.Reason != "" {
		return nil
	}
	price := logNumber(r, "price")
	if price <= 1 {
		return nil
	}
	var depth *float64
	if q, _, ok := placedBetQuote(snap.Market, r["bookie"], side); ok {
		_, depth = fair.BetPrice(r["bookie"], q.Legs[side], cfg)
	}
	return fair.Rate(snap.Market, snap.Fair, side, fair.Net(r["bookie"], price), depth)
}

// logConfidence is the row's stored rating, else one rated from its
// snapshot (memoised per bet id + price: the snapshot never changes).
func (s *BetLogStore) logConfidence(r logRow) *domain.Confidence {
	if v := r["confidence"]; v != "" {
		var c domain.Confidence
		if json.Unmarshal([]byte(v), &c) == nil {
			return &c
		}
	}
	key := r["id"] + "|" + r["price"]
	if c, ok := s.confMemo[key]; ok {
		return c
	}
	c := entryConfidence(r, fair.Config{})
	if s.confMemo == nil {
		s.confMemo = map[string]*domain.Confidence{}
	}
	s.confMemo[key] = c
	return c
}
