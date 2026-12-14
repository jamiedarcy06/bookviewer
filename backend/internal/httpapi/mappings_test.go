package httpapi

import (
	"bookviewer/internal/domain"
	"testing"
)

func TestOrphanPlayersSuggestTheOtherBooksSpelling(t *testing.T) {
	f := domain.Fixture{ID: "g", Sport: "nba", NameA: "Sacramento Kings", NameB: "Orlando Magic"}
	m := func(key, subject string, venues ...string) domain.Market {
		q := map[string]domain.Quote{}
		for _, v := range venues {
			q[v] = domain.Quote{}
		}
		return domain.Market{Fixture: f, Key: key, Subject: subject, Quotes: q}
	}
	got := orphanPlayers([]domain.Market{
		m("nba_player_points", "jase richardson", "sportsbet", "pointsbet", "kalshi"),
		m("nba_player_points", "jas richdsn", "tab"),
		m("nba_player_rebounds", "anthony black", "tab", "sportsbet"),
		m("nba_player_points", "bench guy", "pointsbet"),
		m("nba_line", "", "tab", "sportsbet"),
	})
	by := map[string]OrphanPlayer{}
	for _, o := range got {
		by[o.Subject] = o
	}
	if len(got) != 2 {
		t.Fatalf("orphans %+v", got)
	}
	if o := by["jas richdsn"]; o.Venue != "tab" || o.Suggestion != "jase richardson" || o.SuggestedBy != 3 {
		t.Errorf("misspelling: %+v", o)
	}
	if o := by["bench guy"]; o.Suggestion != "" {
		t.Errorf("a genuine one-book player got a suggestion: %+v", o)
	}
	if got[0].Subject != "jas richdsn" {
		t.Errorf("suggested orphans should sort first: %+v", got)
	}
	if nameSimilarity("a caruso", "alex caruso") != 1 {
		t.Error("initial + surname should score 1")
	}
}
