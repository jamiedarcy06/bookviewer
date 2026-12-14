package fair

import (
	"bookviewer/internal/domain"
	"math"
	"testing"
	"time"
)

func TestManyBookEvaluationMatchesIndependentExclusion(t *testing.T) {
	now := time.Now()
	m := sample(now)
	c := Default()
	m.Quotes["bestbook"] = domain.Quote{Observed: now, Legs: [3]domain.Leg{
		{Odds: 2.05, Via: "FD", ViaBooks: []domain.BookPrice{{Book: "FD", Odds: 2.05}, {Book: "DK", Odds: 1.95}}},
		{Odds: 1.9, Via: "DK", ViaBooks: []domain.BookPrice{{Book: "FD", Odds: 1.8}, {Book: "DK", Odds: 1.9}}},
	}}
	for _, v := range []string{"fanduel", "draftkings", "caesars", "bovada", "bet365"} {
		c.Bettable[v] = true
		m.Quotes[v] = domain.Quote{Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Label: "Boston", Odds: 2.1}, {Label: "New York", Odds: 1.9}}}
	}
	rows := Evaluate(m, now, c, -1)
	if len(rows) == 0 {
		t.Fatal("no evaluation")
	}
	for _, r := range rows {
		want := Blend(m, r.Venue, now, c)
		if math.Abs(r.Fair-want.Prob[r.Side]) > 1e-12 {
			t.Fatal("shared fair changed target exclusion", r, want)
		}
	}
}
