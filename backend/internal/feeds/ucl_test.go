package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"compress/gzip"
	"context"
	"encoding/json"
	"os"
	"strings"
	"testing"
	"time"
)

// Captured from each venue's own UCL catalog on 2026-11-24. This exercises
// parsing and cross-venue merging on the full nine-game matchday, including
// Novig's legal club names and the two independent Polymarket venues.
func TestUCLCapturedMatchday(t *testing.T) {
	f, err := os.Open("testdata/ucl.json.gz")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	z, err := gzip.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	defer z.Close()
	var d Object
	if err = json.NewDecoder(z).Decode(&d); err != nil {
		t.Fatal(err)
	}
	at := stamp(d["at"])
	var ua unabatedSnapshot
	raw, _ := json.Marshal(d["unabated"])
	if err = json.Unmarshal(raw, &ua); err != nil {
		t.Fatal(err)
	}
	ub, _ := parseUnabated("ucl", ua, stamp(ua.Snapshot), stamp(ua.Snapshot), false)
	batches := []domain.Batch{
		parseEPLPinnacle(arr(d["pin_matchups"]), arr(d["pin_markets"]), at, "ucl"),
		parseEPLKalshi(arr(d["kalshi"]), nil, nil, nil, at, "ucl"),
		parseEPLPolyEvents(arr(d["poly"]), at, false, "ucl"),
		parseEPLPolyEvents(arr(d["polyus"]), at, true, "ucl"),
		parseEPLNovig(arr(d["novig_events"]), arr(d["novig_markets"]), at, "ucl"), ub,
	}
	now := time.Now().UTC()
	shift := now.Sub(at)
	e := engine.New(nil, fair.Default())
	for _, b := range batches {
		if len(b.Fixtures) != 9 {
			t.Fatalf("%s: got %d fixtures, unresolved %v", b.Venue, len(b.Fixtures), UCLUnresolvedNames())
		}
		results := map[string]bool{}
		for _, q := range b.Quotes {
			if err := q.Validate(); err != nil {
				t.Fatalf("%s: %v", b.Venue, err)
			}
			if !strings.HasPrefix(q.Market, "ucl_") {
				t.Fatalf("%s leaked market %s", b.Venue, q.Market)
			}
			if q.Market == "ucl_result" {
				results[q.Fixture] = true
				if domain.OutcomeCount(q.Market) != 3 || q.Legs[2].Label != "Draw" {
					t.Fatal("result lost draw", q)
				}
			}
			if q.Line != nil && q.EVEligible && !domain.HalfLine(*q.Line) {
				t.Fatal("push/split line enabled for EV", q)
			}
		}
		if len(results) != 9 {
			t.Fatalf("%s: %d results", b.Venue, len(results))
		}
		b.At = now
		for i := range b.Fixtures {
			b.Fixtures[i].Start = b.Fixtures[i].Start.Add(shift)
		}
		for i := range b.Quotes {
			b.Quotes[i].Observed = now
			for j := range b.Quotes[i].Legs {
				b.Quotes[i].Legs[j].SourceAt = time.Time{}
			}
		}
		if err := e.Apply(context.Background(), b); err != nil {
			t.Fatal(b.Venue, err)
		}
	}
	expected := map[string]bool{"AEK:COMO": true, "ARS:BVB": true, "AVL:GAL": true, "BET:SLO": true, "BOG:LAS": true, "FEY:POR": true, "LEN:RBL": true, "MCI:NAP": true, "PSV:RMA": true}
	count := 0
	for _, m := range e.DisplayMarkets(now) {
		if m.Key != "ucl_result" {
			continue
		}
		count++
		pair := m.Fixture.TeamA + ":" + m.Fixture.TeamB
		if !expected[pair] {
			t.Fatal("wrong or duplicate fixture", pair)
		}
		delete(expected, pair)
		if len(m.Quotes) != len(batches) {
			t.Fatalf("split fixture %s: %d books", pair, len(m.Quotes))
		}
	}
	if count != 9 || len(expected) != 0 {
		t.Fatal("incomplete matchday", count, expected)
	}
}

func TestUCLAustralianAliasesAndRegulationResult(t *testing.T) {
	now := time.Now().UTC()
	f, ok := fixture("ucl", "tab", "Arsenal", "Bor Dortmund", now.Add(time.Hour))
	if !ok {
		t.Fatal("TAB spelling rejected")
	}
	sels := []auSelection{{Label: "Arsenal", Leg: priceLeg("", 1.8)}, {Label: "Dortmund", Leg: priceLeg("", 4)}, {Label: "Draw", Leg: priceLeg("", 3.7)}}
	qs := eplQuotes(f, "epl_result", "", 0, sels, now)
	if len(qs) != 1 || qs[0].Market != "ucl_result" || qs[0].Legs[2].Odds != 3.7 {
		t.Fatal(qs)
	}
	// The same two clubs in another competition cannot enter this fixture.
	e := engine.New(nil, fair.Default())
	if err := e.Apply(context.Background(), domain.Batch{Venue: "tab", Sport: "ucl", At: now, Fixtures: []domain.Fixture{f}, Quotes: qs}); err != nil {
		t.Fatal(err)
	}
	other, ok := fixture("epl", "epl-arsenal", "Arsenal", "Manchester City", f.Start)
	if !ok {
		t.Fatal("EPL fixture")
	}
	if err := e.Apply(context.Background(), domain.Batch{Venue: "tab", Sport: "epl", At: now, Fixtures: []domain.Fixture{other}, Quotes: eplResult(other, "epl_result", sels, now)}); err != nil {
		t.Fatal(err)
	}
	if f.Sport == other.Sport {
		t.Fatal("league isolation")
	}
}

func TestUCLCapturedAustralianMarketNames(t *testing.T) {
	f, err := os.Open("testdata/ucl_au.json.gz")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	z, err := gzip.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	defer z.Close()
	var data map[string]struct {
		Fixture domain.Fixture `json:"fixture"`
		Card    Object         `json:"card"`
	}
	if err = json.NewDecoder(z).Decode(&data); err != nil {
		t.Fatal(err)
	}
	at := time.Date(2026, 11, 24, 7, 23, 0, 0, time.UTC)
	parsers := map[string]func(domain.Fixture, Object, time.Time) []domain.Quote{"ladbrokes": parseLadbrokes, "pointsbet": parsePointsBet}
	for venue, parse := range parsers {
		x := data[venue]
		qs := parse(x.Fixture, x.Card, at)
		counts := map[string]int{}
		for _, q := range qs {
			counts[q.Market]++
			if q.Line != nil && q.EVEligible && !domain.HalfLine(*q.Line) {
				t.Fatal("split/push", q)
			}
			if strings.Contains(q.Market, "_team_") && q.Subject != x.Fixture.TeamA && q.Subject != x.Fixture.TeamB {
				t.Fatal("wrong team total", q)
			}
			if venue == "ladbrokes" && strings.HasSuffix(q.Market, "_line") && q.Line != nil && !domain.HalfLine(*q.Line) {
				t.Fatal("European three-way handicap leaked into Asian line", q)
			}
		}
		for _, key := range []string{"ucl_result", "ucl_h1_result", "ucl_h2_result", "ucl_total_goals", "ucl_h1_total_goals", "ucl_h2_total_goals", "ucl_team_total_goals", "ucl_h1_team_total_goals", "ucl_h2_team_total_goals"} {
			if counts[key] == 0 {
				t.Errorf("%s missing %s; %v", venue, key, counts)
			}
		}
	}
	// Sportsbet's card embeds market groups; inspect the real markets recursively.
	sb := data["sportsbet"]
	markets := []any{}
	var walk func(any)
	walk = func(v any) {
		switch x := v.(type) {
		case map[string]any:
			if x["selections"] != nil {
				markets = append(markets, x)
			}
			for _, child := range x {
				walk(child)
			}
		case []any:
			for _, child := range x {
				walk(child)
			}
		}
	}
	walk(sb.Card)
	keys := map[string]bool{}
	for _, q := range parseEPLSportsbet(sb.Fixture, markets, at) {
		keys[q.Market] = true
	}
	for _, key := range []string{"ucl_result", "ucl_h1_result", "ucl_total_goals", "ucl_h1_total_goals"} {
		if !keys[key] {
			t.Error("Sportsbet missing", key, keys)
		}
	}
}
