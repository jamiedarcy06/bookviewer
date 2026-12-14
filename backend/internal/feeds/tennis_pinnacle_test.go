package feeds

import (
	"bookviewer/internal/identity"
	"encoding/json"
	"os"
	"testing"
	"time"
)

func loadTennisArray(t *testing.T, name string) []any {
	t.Helper()
	raw, err := os.ReadFile("testdata/tennis/" + name)
	if err != nil {
		t.Fatal(err)
	}
	var out []any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func pinnacleTennisNames(matchups []any) []string {
	var names []string
	for _, x := range matchups {
		for _, p := range arr(obj(x)["participants"]) {
			names = append(names, str(obj(p)["name"]))
		}
	}
	return names
}

func withTennisAuditPool(t *testing.T, names []string) {
	old := identity.AllTennisMatches
	identity.SetTennisAuditPool(names)
	t.Cleanup(func() { identity.AllTennisMatches = old; identity.SetTennisPool(nil, nil) })
}

func TestPinnacleTennisMarkets(t *testing.T) {
	matchups, markets := loadTennisArray(t, "pinnacle_matchups.json"), loadTennisArray(t, "pinnacle_markets.json")
	at := time.Date(2026, 12, 1, 3, 0, 0, 0, time.UTC)
	// Gate closed (empty pool): an ITF/Challenger slate yields nothing.
	identity.SetTennisPool(nil, nil)
	if b := parseTennisPinnacle(matchups, markets, at); len(b.Fixtures) != 0 {
		t.Fatalf("gate open with an empty pool: %d fixtures", len(b.Fixtures))
	}
	withTennisAuditPool(t, pinnacleTennisNames(matchups))
	b := parseTennisPinnacle(matchups, markets, at)
	if len(b.Fixtures) == 0 {
		t.Fatal("no fixtures")
	}
	keys := map[string]int{}
	for _, q := range b.Quotes {
		keys[q.Market]++
		if err := q.Validate(); err != nil {
			t.Fatal(err)
		}
		switch q.Market {
		case "match_winner", tennisSet1Winner:
			if q.Legs[0].Odds <= 1 || q.Legs[1].Odds <= 1 {
				t.Errorf("%s one-sided: %+v", q.Market, q.Legs)
			}
		}
	}
	for _, k := range []string{"match_winner", tennisSet1Winner, tennisSetLine, tennisTotalSets, tennisGameLine, tennisTotalGames, tennisSet1GameLine, tennisSet1TotalGames, tennisPlayerGames} {
		if keys[k] == 0 {
			t.Errorf("no %s", k)
		}
	}
	t.Log(len(b.Fixtures), keys)
}
