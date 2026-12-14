package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"context"
	"sort"
	"testing"
	"time"
)

func playerBatch(now time.Time, venue string, names ...string) domain.Batch {
	b := batch(now)
	b.Venue = venue
	for _, n := range names {
		b.Quotes = append(b.Quotes, domain.Quote{Fixture: "raw", Market: "nba_player_points", Subject: n, Line: domain.Ptr(10.5), Observed: now, EVEligible: true,
			Legs: [3]domain.Leg{{Label: n + " Over 10.5", Odds: 1.9}, {Label: n + " Under 10.5", Odds: 1.9}}})
	}
	return b
}

func TestEPLSurnameMatchingIsUniqueAndFixtureScoped(t *testing.T) {
	e := New(nil, fair.Default())
	fm := map[string]string{"raw": "game", "other": "other-game"}
	quotes := func(names ...string) []domain.Quote {
		out := []domain.Quote{}
		for _, n := range names {
			out = append(out, domain.Quote{Fixture: "raw", Market: "epl_player_shots", Subject: n, Legs: [3]domain.Leg{{Label: n + " Over 1.5"}}})
		}
		return out
	}
	e.reconcilePlayers(quotes("phil foden", "james smith", "john smith"), fm)
	out := e.reconcilePlayers(quotes("foden", "smith", "p foden"), fm)
	// EPL products on one card use both surname-only and initial labels.
	if len(out) != 2 || out[0].Subject != "phil foden" || out[1].Subject != "smith" {
		t.Fatal(out)
	}
	out = e.reconcilePlayers(quotes("foden", "smith"), fm)
	if out[0].Subject != "phil foden" || out[0].Legs[0].Label != "phil foden Over 1.5" || out[1].Subject != "smith" {
		t.Fatal(out)
	}
	q := quotes("foden")
	q[0].Fixture = "other"
	if got := e.reconcilePlayers(q, fm); got[0].Subject != "foden" {
		t.Fatal("cross-fixture surname", got)
	}
	// A later second full name makes a provisional surname ambiguous again.
	e.reconcilePlayers(quotes("alex foden"), fm)
	if got := e.reconcilePlayers(quotes("foden"), fm); got[0].Subject != "foden" {
		t.Fatal("ambiguous surname", got)
	}
}

func subjects(e *Engine, now time.Time) map[string][]string {
	out := map[string][]string{}
	for _, m := range e.Markets(now) {
		if m.Subject == "" {
			continue
		}
		for v, q := range m.Quotes {
			out[m.Subject] = append(out[m.Subject], v)
			if q.Legs[0].Label != m.Subject+" Over 10.5" {
				t := q.Legs[0].Label
				panic("label not rewritten: " + t)
			}
		}
		sort.Strings(out[m.Subject])
	}
	return out
}

// Caught live 2026-11-12: one player's props split across spellings.
func TestPlayerSpellingsFoldPerGame(t *testing.T) {
	now := time.Now()
	e := New(nil, fair.Default())
	for _, b := range []domain.Batch{
		playerBatch(now, "draftkings", "terrence shannon jr", "cam skattebo", "greg desrosiers jr", "thomas fidone ii", "jalen williams", "jaylin williams"),
		playerBatch(now, "pointsbet", "t shannon jr", "cameron skattebo", "j williams"),
		playerBatch(now, "unabated", "terrence shannon", "gregory desrosiers", "thomas fidone"),
	} {
		if err := e.Apply(context.Background(), b); err != nil {
			t.Fatal(err)
		}
	}
	got := subjects(e, now)
	want := map[string][]string{
		"terrence shannon jr": {"draftkings", "pointsbet", "unabated"},
		"cam skattebo":        {"draftkings", "pointsbet"},
		"greg desrosiers jr":  {"draftkings", "unabated"},
		"thomas fidone ii":    {"draftkings", "unabated"},
		"jalen williams":      {"draftkings"},
		"jaylin williams":     {"draftkings"},
		"j williams":          {"pointsbet"}, // two candidates: left alone
	}
	if len(got) != len(want) {
		t.Fatalf("got %v", got)
	}
	for k, v := range want {
		if len(got[k]) != len(v) || func() bool {
			for i := range v {
				if got[k][i] != v[i] {
					return true
				}
			}
			return false
		}() {
			t.Fatalf("%s: got %v want %v (all %v)", k, got[k], v, got)
		}
	}
}

func TestPlayerFoldNeverMergesNamesOneBookListsTogether(t *testing.T) {
	now := time.Now()
	e := New(nil, fair.Default())
	for _, b := range []domain.Batch{
		playerBatch(now, "draftkings", "jay huff"),
		playerBatch(now, "fanduel", "jay huff", "jaylen huff"),
		playerBatch(now, "pointsbet", "gary payton jr"),
		playerBatch(now, "sportsbet", "gary payton sr"),
	} {
		if err := e.Apply(context.Background(), b); err != nil {
			t.Fatal(err)
		}
	}
	got := subjects(e, now)
	if len(got["jaylen huff"]) != 1 || len(got["jay huff"]) != 2 || len(got["gary payton jr"]) != 1 || len(got["gary payton sr"]) != 1 {
		t.Fatal(got)
	}
}

func TestEPLAliasProductsPreserveComplement(t *testing.T) {
	e := New(nil, fair.Default())
	now := time.Now()
	a := domain.Quote{Fixture: "raw", Market: "epl_player_shots", Subject: "rayan cherki", Line: domain.Ptr(1.5), Observed: now, Legs: [3]domain.Leg{{Label: "rayan cherki Over 1.5", Odds: 2}, {Label: "rayan cherki Under 1.5", Odds: 1.8}}}
	b := a
	b.Subject = "mathis rayan cherki"
	b.Legs = [3]domain.Leg{{Label: "mathis rayan cherki Over 1.5", Odds: 2.1}}
	for _, qs := range [][]domain.Quote{{a, b}, {b, a}} {
		out := e.reconcilePlayers(qs, map[string]string{"raw": "fixture"})
		if len(out) != 1 || out[0].Subject != "rayan cherki" || out[0].Legs[0].Odds != 2.1 || out[0].Legs[1].Odds != 1.8 {
			t.Fatal(out)
		}
	}
	if b.Subject != "mathis rayan cherki" {
		t.Fatal("mutated cached input")
	}
}
