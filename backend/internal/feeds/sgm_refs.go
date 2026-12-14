package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/sgm"
	"strings"
	"time"
)

// The Australian books' parsers put each selection's native pricing ids on
// Leg.Ref (format per book, read by internal/sgm's pricers):
//
//	sportsbet  marketExternalId|outcomeExternalId   (event: class|competition|event external ids)
//	ladbrokes  market_id|entrant_id                  (event: event id)
//	pointsbet  market key|outcome key                (event: EventKey)
//	betr       EventId|OutcomeId|FixedMarketId|Points|MarketTypeCode|BetDetailTypeCode (event: MasterEventId)
//	unibet/tabtouch (Kambi)  outcome id              (event: event id)
//	tab        propositionId
//
// sgmHarvest hands them to sgm.Default and returns the quotes with the refs
// stripped, so nothing about the domain quotes (journal, engine, depth refs)
// changes. Called where each card's parse lands in the card cache.
func sgmHarvest(venue string, f domain.Fixture, qs []domain.Quote) []domain.Quote {
	if !sgmVenues[venue] {
		return qs
	}
	now := time.Now()
	if venue != "sportsbet" && venue != "tab" {
		sgm.Default.PutEvent(venue, f, f.ID, now)
	}
	out := make([]domain.Quote, len(qs))
	for i, q := range qs {
		for side := range q.Legs {
			l := q.Legs[side]
			if l.Ref == "" || !strings.HasPrefix(l.Ref, sgmRefPrefix) {
				continue
			}
			sgm.Default.PutLeg(sgm.LegKey(venue, f, q, side, l), strings.TrimPrefix(l.Ref, sgmRefPrefix), now)
			q.Legs[side].Ref = ""
		}
		out[i] = q
	}
	return out
}

// sgmRefPrefix marks a Leg.Ref as a pricing id (never an order-book ref), so
// harvesting can't swallow a ref some other path set on purpose.
const sgmRefPrefix = "sgm:"

var sgmVenues = map[string]bool{"sportsbet": true, "ladbrokes": true, "pointsbet": true, "betr": true, "unibet": true, "tabtouch": true, "tab": true}

func sgmRef(l domain.Leg, parts ...string) domain.Leg {
	for _, p := range parts {
		if p == "" {
			return l
		}
	}
	l.Ref = sgmRefPrefix + strings.Join(parts, "|")
	return l
}
