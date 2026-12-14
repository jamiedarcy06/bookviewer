package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"bookviewer/internal/identity"
	"compress/gzip"
	"context"
	"encoding/json"
	"math"
	"os"
	"testing"
	"time"
)

func eplCapture(t *testing.T) Object {
	t.Helper()
	f, err := os.Open("testdata/epl.json.gz")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	r, err := gzip.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	var d Object
	if err = json.NewDecoder(r).Decode(&d); err != nil {
		t.Fatal(err)
	}
	return d
}
func TestEPLCapturedMatchingAndThreeWayPrices(t *testing.T) {
	d := eplCapture(t)
	at := time.Date(2026, 11, 21, 7, 10, 0, 0, time.UTC)
	batches := []domain.Batch{parseEPLPinnacle(arr(d["pin_matches"]), arr(d["pin_markets"]), at), parseEPLKalshi(arr(d["kalshi"]), arr(d["kalshi_total"]), arr(d["kalshi_spread"]), arr(d["kalshi_btts"]), at), parseEPLPolyEvents(arr(d["poly"]), at, false), parseEPLPolyEvents(arr(d["polyus"]), at, true), parseEPLNovig(arr(d["novig_events"]), arr(d["novig_markets"]), at)}

	now := time.Now().UTC()
	shift := now.Sub(at)
	eng := engine.New(nil, fair.Default())
	for _, old := range batches {
		b := old
		b.At = now
		b.Fixtures = append([]domain.Fixture(nil), old.Fixtures...)
		b.Quotes = append([]domain.Quote(nil), old.Quotes...)
		for i := range b.Fixtures {
			b.Fixtures[i].Start = b.Fixtures[i].Start.Add(shift)
		}
		for i := range b.Quotes {
			b.Quotes[i].Observed = now
		}
		if err := eng.Apply(context.Background(), b); err != nil {
			t.Fatal("merge", b.Venue, err)
		}
	}
	merged := 0
	for _, m := range eng.DisplayMarkets(now) {
		if m.Key == "epl_result" && m.Fixture.TeamA == "FUL" && m.Fixture.TeamB == "MCI" {
			merged++
			if len(m.Quotes) != len(batches) {
				t.Fatalf("split fixture: %d books, want %d", len(m.Quotes), len(batches))
			}
			if m.Line != nil {
				t.Fatal("moneyline acquired line")
			}
		}
	}
	if merged != 1 {
		t.Fatalf("City/Fulham matched into %d result markets", merged)
	}

	for _, b := range batches {
		t.Run(b.Venue, func(t *testing.T) {
			if len(b.Fixtures) == 0 {
				t.Fatalf("lost EPL fixtures: %d", len(b.Fixtures))
			}
			fs := map[string]domain.Fixture{}
			for _, f := range b.Fixtures {
				if !eligible(f, at) {
					t.Fatalf("fixture outside 24-hour window: %+v", f)
				}
				fs[f.ID] = f
				if f.TeamA == f.TeamB || identity.Resolve("epl", f.NameA) != f.TeamA || identity.Resolve("epl", f.NameB) != f.TeamB {
					t.Fatalf("identity: %+v", f)
				}
			}
			found := false
			for _, q := range b.Quotes {
				if err := q.Validate(); err != nil {
					t.Fatalf("bad quote %+v: %v", q, err)
				}
				f := fs[q.Fixture]
				if q.Market == "epl_result" && f.TeamA == "FUL" && f.TeamB == "MCI" {
					found = true
					if q.Legs[0].Label != "Fulham" || q.Legs[1].Label != "Manchester City" || q.Legs[2].Label != "Draw" {
						t.Fatalf("swapped draw/team: %+v", q)
					}
					if q.Legs[0].Odds < 6 || q.Legs[1].Odds < 1.3 || q.Legs[1].Odds > 1.6 || q.Legs[2].Odds < 4.5 {
						t.Fatalf("wrong City/Fulham prices: %+v", q.Legs)
					}
				}
			}
			if !found {
				t.Fatal("missing City/Fulham three-way")
			}
		})
	}
	f, _ := fixture("epl", "city", "Manchester City", "Fulham", at.Add(8*time.Hour))
	cards := map[string][]domain.Quote{"unibet": parseKambi(f, arr(obj(d["kambi"])["betOffers"]), at), "tab": parseTAB(f, obj(d["tab"]), at)}
	for _, x := range arr(obj(d["pointsbet"])["events"]) {
		e := obj(x)
		if eplSide(f, str(e["homeTeam"])) == 1 && eplSide(f, str(e["awayTeam"])) == 0 {
			cards["pointsbet"] = parsePointsBet(f, e, at)
			break
		}
	}
	for _, x := range arr(d["sportsbet"]) {
		e := obj(x)
		if e["competitionName"] == "English Premier League" && eplSide(f, str(e["participant1"])) >= 0 && eplSide(f, str(e["participant2"])) >= 0 {
			cards["sportsbet"] = parseSportsbet(f, []any{e["primaryMarket"]}, at)
			break
		}
	}
	for venue, qs := range cards {
		t.Run(venue, func(t *testing.T) {
			found := false
			for _, q := range qs {
				if q.Market == "epl_result" {
					found = true
					if q.Legs[0].Odds < 6 || q.Legs[1].Odds > 1.6 || q.Legs[2].Odds < 4 {
						t.Fatalf("misaligned prices: %+v", q)
					}
				}
				if q.Line != nil && !domain.HalfLine(*q.Line) && q.EVEligible {
					t.Fatalf("push/split line wrongly EV eligible: %+v", q)
				}
			}
			if !found {
				t.Fatal("no 3-way result", qs)
			}
		})
	}
	c := &Fourcasters{}
	c.applySnapshot("PREMIER-LEAGUE", arr(d["four"]), at.Add(-time.Second), at)
	count := 0
	for id, g := range c.games {
		if g.League != "PREMIER-LEAGUE" {
			continue
		}
		f, qs, ok := buildFourGame("epl", id, c.games, c.slices, at)
		if !ok {
			continue
		}
		count++
		if f.TeamA == "FUL" && f.TeamB == "MCI" {
			found := false
			for _, q := range qs {
				if q.Market == "epl_result" {
					found = true
					if q.Legs[2].Odds < 4 || q.Legs[0].Odds < 6 || q.Legs[1].Odds > 1.6 {
						t.Fatal(q)
					}
				}
			}
			if !found {
				t.Fatal("4casters lost dedicated 1x2 arrays")
			}
		}
	}
	if count != 7 {
		t.Fatal("4casters fixtures", count)
	}
}

func TestEPLExactIdentityAndHorizon(t *testing.T) {
	for name, want := range map[string]string{"Brighton HoveAlb": "BHA", "Nottinghm Forest": "NFO"} {
		if got := identity.Resolve("epl", name); got != want {
			t.Fatalf("live TAB alias %s => %s, want %s", name, got, want)
		}
	}
	for _, bad := range []string{"Manchester", "United", "City", "Newcastle Jets", "Manchester City Women", "Arsenal U21", "Brighton Women", "Nottingham Forest Reserves", "Fulham v Chelsea", "Manchester United FC (Women)"} {
		if c := identity.Resolve("epl", bad); c != "" {
			t.Errorf("unsafe alias %q -> %s", bad, c)
		}
	}
	at := time.Now()
	for _, sport := range []string{"nba", "nfl", "ncaab", "ncaaf", "epl"} {
		f := domain.Fixture{Sport: sport, Start: at.Add(25 * time.Hour)}
		if eligible(f, at) {
			t.Errorf("wrong horizon %s", sport)
		}
	}
	if !eligible(domain.Fixture{Sport: "epl", Start: at.Add(24 * time.Hour)}, at) {
		t.Fatal("EPL fixture exactly 24 hours away must be eligible")
	}
	if !eligible(domain.Fixture{Sport: "epl", Start: at.Add(24 * time.Hour)}, at) {
		t.Fatal("EPL fixture exactly 24 hours away must be eligible")
	}
	if eligible(domain.Fixture{Sport: "epl", Start: at.Add(24*time.Hour + time.Second)}, at) {
		t.Fatal("EPL fixture beyond 24 hours must be excluded")
	}
}

func TestEPLDoesNotInventComplementsOrMergeHandicaps(t *testing.T) {
	f, _ := fixture("epl", "x", "Arsenal", "Chelsea", time.Now().Add(time.Hour))
	at := time.Now()
	qs := eplResult(f, "epl_result", []auSelection{{Label: "Draw", Leg: priceLeg("Draw", 3.2)}}, at)
	if len(qs) != 1 || qs[0].Legs[0].Odds != 0 || qs[0].Legs[1].Odds != 0 || qs[0].Legs[2].Odds != 3.2 {
		t.Fatal(qs)
	}
	for _, name := range []string{"Double Chance", "Draw No Bet", "3-Way Handicap", "Asian Handicap - Corners", "Match Result and Both Teams To Score"} {
		if key, _, _ := eplMarket("tab", name); key != "" {
			t.Fatalf("unsafe market %s -> %s", name, key)
		}
	}
	q, _ := spread(f, "epl_line", f.TeamA, -1.25, priceLeg("", 2), priceLeg("", 2), at)
	if q.EVEligible || q.Legs[0].Label != f.NameA+" -1.25" || math.Abs(*q.Line+1.25) > 1e-9 {
		t.Fatal(q)
	}
}
