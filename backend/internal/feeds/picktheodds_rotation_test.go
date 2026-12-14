package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/ptoauth"
	"context"
	"encoding/json"
	"fmt"
	"testing"
	"time"
)

func rotGame(id string, start time.Time, n int) ptoGame {
	g := ptoGame{ID: id, Sport: "nba", Start: start.Unix(), Fixture: domain.Fixture{ID: id, Sport: "nba", Start: start}}
	for i := 0; i < n; i++ {
		g.Categories = append(g.Categories, fmt.Sprintf("C%02d", i))
	}
	return g
}

func TestPTORotationPinsSoonestAndRotatesTheRest(t *testing.T) {
	now := time.Now().UTC()
	games := []ptoGame{
		rotGame("later", now.Add(5*time.Hour), 35),
		rotGame("soon", now.Add(30*time.Minute), 35),
		rotGame("far", now.Add(20*time.Hour), 35),
		rotGame("next", now.Add(time.Hour), 35),
		rotGame("started", now.Add(-time.Minute), 35),
	}
	// A real slate: the pool is several times the rotating budget.
	for i := 0; i < 5; i++ {
		games = append(games, rotGame(fmt.Sprintf("far%d", i), now.Add(time.Duration(10+i)*time.Hour), 35))
	}
	r := newPTORotation()
	seen := map[string]int{}
	held := map[string]time.Time{}
	for step := 0; step < 300; step++ { // 10 minutes at the 2s replan tick
		at := now.Add(time.Duration(step) * 2 * time.Second)
		out, pinned, rotating, _ := r.plan(games, at, ptoBudget)
		total := 0
		on := map[string]bool{}
		for _, g := range out {
			if g.ID == "started" {
				t.Fatal("a started game was subscribed")
			}
			if g.ID == "soon" && len(g.Categories) != 35 {
				t.Fatalf("soonest game not pinned whole: %d", len(g.Categories))
			}
			for _, c := range g.Categories {
				k := g.ID + ":" + c
				on[k] = true
				if _, ok := held[k]; !ok {
					held[k] = at
					seen[g.ID]++
				}
			}
			total += len(g.Categories)
		}
		if total > ptoBudget || pinned+rotating != total {
			t.Fatalf("budget: %d topics (%d pinned + %d rotating)", total, pinned, rotating)
		}
		for k, since := range held {
			if !on[k] {
				if g := k[:len(k)-4]; g != "soon" && at.Sub(since) < ptoDwell {
					t.Fatalf("%s rotated out after %s", k, at.Sub(since))
				}
				delete(held, k)
			}
		}
	}
	// Everything got a turn; nearer games came round more often than far.
	for _, id := range []string{"next", "later", "far"} {
		if seen[id] < 35 {
			t.Fatalf("%s: only %d subscriptions in 10 minutes (%v)", id, seen[id], seen)
		}
	}
	if !(seen["next"] > seen["later"] && seen["later"] > seen["far"]) {
		t.Fatalf("not prioritised by start: %v", seen)
	}
}

// A topic rotated out keeps delivering its last book, aged from the moment
// its socket was last live, until a live copy supersedes it or it expires.
func TestPTOParkedTopicsKeepTheirPrices(t *testing.T) {
	now := time.Now().UTC()
	g := ptoGame{ID: "g1", Sport: "nba", Start: now.Add(30 * time.Minute).Unix()}
	g.Fixture, _ = fixture("nba", "g1", "Denver Nuggets", "Detroit Pistons", now.Add(30*time.Minute))
	g.Fixture.ID = "g1"
	g.Teams = map[string]string{"1": g.Fixture.TeamA, "2": g.Fixture.TeamB}
	v := 112.5
	topic := ptoTopic{Ready: true, Epoch: "e", Version: "1", At: now, Rows: map[int64]ptoMarket{
		1: {Hash: 1, Conditions: []ptoCondition{{Type: "TOTAL_GAME_POINTS_TEAM", Team: json.RawMessage(`"2"`), OU: "OVER", Value: &v}}, Listings: []ptoListing{{Site: "PROPHETX", Odds: -110, At: now}}},
		2: {Hash: 2, Conditions: []ptoCondition{{Type: "TOTAL_GAME_POINTS_TEAM", Team: json.RawMessage(`"2"`), OU: "UNDER", Value: &v}}, Listings: []ptoListing{{Site: "PROPHETX", Odds: -110, At: now}}},
	}}
	sub := ptoauth.Subscription{League: "NBA", Game: "g1", Category: "TOTAL_GAME_POINTS_TEAM"}
	c := &PickTheOdds{Session: &ptoauth.Session{}}
	c.games = map[string]ptoGame{"g1": g}
	c.selected = map[string]ptoGame{"g1": g}
	c.books = map[string]PTOBook{"PROPHETX": {ID: "prophetx"}}
	c.players = map[string]string{}
	c.lastSent = map[string]string{}
	c.lastFixtures = map[string]domain.Fixture{}
	c.badByGame = map[string]int{}
	c.topics = map[string]*ptoTopic{}
	parkedAt := now.Add(-time.Minute)
	c.parked = map[string]ptoParked{sub.Key(): {sub: sub, topic: topic, at: parkedAt}}
	b, err := c.Fetch(context.Background(), "nba")
	if err != nil {
		t.Fatal(err)
	}
	qs := b.BookQuotes["prophetx"]
	if len(qs) != 1 || qs[0].Market != "nba_team_total_points" || qs[0].Subject != g.Fixture.TeamB || *qs[0].Line != 112.5 || !qs[0].Observed.Equal(parkedAt) {
		t.Fatalf("parked team total: %+v", qs)
	}
	// Expired parked books are no longer offered.
	c.parked[sub.Key()] = ptoParked{sub: sub, topic: topic, at: now.Add(-ptoParkRetain - time.Second)}
	c.lastSent = map[string]string{}
	b, _ = c.Fetch(context.Background(), "nba")
	if len(b.BookQuotes["prophetx"]) != 0 {
		t.Fatalf("expired parked book delivered: %+v", b.BookQuotes["prophetx"])
	}
}

func TestPTOPeriodAndTeamCategories(t *testing.T) {
	now := time.Now().UTC()
	g := ptoGame{ID: "g1", Sport: "nfl"}
	g.Fixture, _ = fixture("nfl", "g1", "Carolina Panthers", "Tampa Bay Buccaneers", now.Add(time.Hour))
	g.Teams = map[string]string{"1": g.Fixture.TeamA, "2": g.Fixture.TeamB}
	for cat, want := range map[string]string{"SPREAD_FIRST_HALF": "nfl_h1_line", "SPREAD_SECOND_HALF": "nfl_h2_line", "SPREAD_FOURTH_QUARTER_NO_OT": "nfl_q4_line", "TOTAL_GAME_POINTS_TEAM": "nfl_team_total_points", "PLAYER_PROP_ANY_TIME_TOUCHDOWN_FIRST_HALF": "nfl_player_h1_touchdowns"} {
		if got := ptoCategory("nfl", cat); got != want {
			t.Errorf("%s: %q want %q", cat, got, want)
		}
	}
	// Never the overtime-free 2nd half or the overtime-inclusive 4th quarter.
	for _, cat := range []string{"SPREAD_SECOND_HALF_NO_OT", "SPREAD_FOURTH_QUARTER", "TOTAL_GAME_POINTS_FOURTH_QUARTER", "MONEY_LINE_FIRST_HALF"} {
		if got := ptoCategory("nfl", cat); got != "" {
			t.Errorf("%s mapped to %q", cat, got)
		}
	}
	v := 3.5
	topic := ptoTopic{Ready: true, At: now, Rows: map[int64]ptoMarket{
		1: {Hash: 1, Conditions: []ptoCondition{{Type: "SPREAD_FIRST_HALF", Team: json.RawMessage(`"2"`), Value: &v}}, Listings: []ptoListing{{Site: "PROPHETX", Odds: -110}}},
		2: {Hash: 2, Conditions: []ptoCondition{{Type: "SPREAD_FIRST_HALF", Team: json.RawMessage(`"1"`), Value: func() *float64 { x := -3.5; return &x }()}}, Listings: []ptoListing{{Site: "PROPHETX", Odds: -110}}},
	}}
	out, bad := parsePTOTopic(g, "SPREAD_FIRST_HALF", topic, nil, map[string]PTOBook{"PROPHETX": {ID: "prophetx"}})
	if bad != 0 || len(out["prophetx"]) != 1 || *out["prophetx"][0].Line != -3.5 || out["prophetx"][0].Legs[0].Odds <= 1 || out["prophetx"][0].Legs[1].Odds <= 1 {
		t.Fatalf("1st half spread: %+v bad %d", out, bad)
	}
	// A team total whose team isn't one of this game's is suspect, not guessed.
	topic = ptoTopic{Ready: true, At: now, Rows: map[int64]ptoMarket{
		1: {Hash: 1, Conditions: []ptoCondition{{Type: "TOTAL_GAME_POINTS_TEAM", Team: json.RawMessage(`"9"`), OU: "OVER", Value: &v}}, Listings: []ptoListing{{Site: "PROPHETX", Odds: -110}}},
	}}
	if out, bad := parsePTOTopic(g, "TOTAL_GAME_POINTS_TEAM", topic, nil, map[string]PTOBook{"PROPHETX": {ID: "prophetx"}}); bad != 1 || len(out["prophetx"]) != 0 {
		t.Fatalf("unknown team accepted: %+v", out)
	}
}
