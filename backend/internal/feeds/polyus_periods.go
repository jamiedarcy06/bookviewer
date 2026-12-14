package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"strings"
)

// PolyUSPeriods supplements the authoritative full-game/player relay with
// native NBA periods the relay does not cover (especially Q2-Q4). It delivers
// real Poly US quotes, so the engine gives them normal direct-feed precedence.
// A separate collector name keeps acquisition health distinct from the relay.
type PolyUSPeriods struct{ Source *PolyUS }

func (*PolyUSPeriods) Name() string { return "polymarket_us_periods" }

func polyUSPeriodBatch(b domain.Batch) domain.Batch {
	quotes := make([]domain.Quote, 0)
	for _, q := range b.Quotes {
		if !strings.Contains(q.Market, "_player_") && (strings.HasPrefix(q.Market, "nba_q") || q.Market == "nba_h1_team_total_points") {
			quotes = append(quotes, q)
		}
	}
	b.Quotes = quotes
	return b
}

func (p *PolyUSPeriods) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	b, err := p.Source.Fetch(ctx, sport)
	return polyUSPeriodBatch(b), err
}
