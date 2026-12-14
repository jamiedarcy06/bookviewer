package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"time"
)

type Demo struct {
	Venue string
	Base  time.Time
}

func (d *Demo) Name() string { return d.Venue }
func (d *Demo) Fetch(_ context.Context, sport string) (domain.Batch, error) {
	pairs := map[string][2]string{"epl": {"MCI", "FUL"}, "ucl": {"MCI", "NAP"}, "laliga": {"RMA", "BAR"}, "nba": {"BOS", "NYK"}, "nfl": {"BAL", "KC"}, "ncaab": {"DUKE", "UNC"}, "ncaaf": {"MICH", "OSU"}}
	teams := pairs[sport]
	now := time.Now().UTC()
	f, _ := fixture(sport, "demo-"+sport, teams[0], teams[1], d.Base.Add(3*time.Hour))
	b := domain.Batch{Venue: d.Venue, Sport: sport, At: now, Fixtures: []domain.Fixture{f}}
	odds := [2]float64{1.91, 1.91}
	if d.Venue == "sportsbet" {
		odds = [2]float64{2.12, 1.80}
	}
	b.Quotes = append(b.Quotes, domain.Quote{Fixture: f.ID, Market: "match_winner", Legs: [3]domain.Leg{priceLeg(identity.Name(sport, f.TeamA), odds[0]), priceLeg(identity.Name(sport, f.TeamB), odds[1])}, EVEligible: true, Observed: now})
	if domain.IsSoccer(sport) {
		b.Quotes = eplResult(f, "epl_result", []auSelection{{Label: f.NameA, Leg: priceLeg(f.NameA, 1.4)}, {Label: f.NameB, Leg: priceLeg(f.NameB, 7)}, {Label: "Draw", Leg: priceLeg("Draw", 5)}}, now)
		b.Quotes = append(b.Quotes, total(f, "epl_total_goals", "", 2.5, priceLeg("", 1.9), priceLeg("", 1.9), now))
		return b, nil
	}
	line := 210.5
	if sport == "nfl" || sport == "ncaaf" {
		line = 45.5
	}
	b.Quotes = append(b.Quotes, total(f, sport+"_total_points", "", line, priceLeg("", odds[0]), priceLeg("", odds[1]), now))
	return b, nil
}
