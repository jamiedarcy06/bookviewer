package focus

import (
	"bookviewer/internal/domain"
	"testing"
	"time"
)

func TestRegistryMatchesVenueFixtureAndMarket(t *testing.T) {
	now := time.Now()
	r := &Registry{}
	f := domain.Fixture{ID: "raw-123", Sport: "nba", TeamA: "MIA", TeamB: "UTA", Start: now.Add(2 * time.Hour)}
	m := domain.Market{Fixture: domain.Fixture{ID: "canonical", Sport: "nba", TeamA: "MIA", TeamB: "UTA", Start: f.Start.Add(5 * time.Minute)}, Key: "nba_player_rebounds", Subject: "klay thompson"}
	r.Replace("ev", []Target{FromMarket("sportsbet", m, EV, time.Time{})})
	if r.Fixture("sportsbet", f, now) != EV {
		t.Fatal("raw fixture not matched by teams + start")
	}
	if r.Fixture("tab", f, now) != None {
		t.Fatal("EV focus leaked to another venue")
	}
	other := f
	other.Start = f.Start.Add(26 * time.Hour)
	if r.Fixture("sportsbet", other, now) != None {
		t.Fatal("matched the same pair a day later")
	}
	q := domain.Quote{Market: "nba_player_rebounds", Subject: "klay thompson"}
	if r.Quotes("sportsbet", f, []domain.Quote{{Market: "nba_player_points", Subject: "klay thompson"}}, now) != None || r.Quotes("sportsbet", f, []domain.Quote{q}, now) != EV {
		t.Fatal("market-level match wrong")
	}
	r.Touch("inspect", FromMarket("", m, Inspect, now.Add(InspectTTL)))
	if r.Fixture("tab", f, now) != Inspect || r.Market("kalshi", "nba", "nba_player_rebounds", now) != Inspect {
		t.Fatal("inspected market not focused for every venue")
	}
	if r.Fixture("tab", f, now.Add(InspectTTL+time.Second)) != None {
		t.Fatal("closed inspector kept its focus")
	}
	r.Replace("ev", nil)
	if r.Fixture("sportsbet", f, now.Add(InspectTTL+time.Second)) != None {
		t.Fatal("replaced EV set kept old targets")
	}
}

func TestWholeGameFocus(t *testing.T) {
	now := time.Now()
	r := &Registry{}
	f := domain.Fixture{ID: "raw", Sport: "nba", TeamA: "CHI", TeamB: "IND", Start: now.Add(time.Hour)}
	r.Touch("game", FromFixture("", f, Game, now.Add(GameTTL)))
	if r.Fixture("sportsbet", f, now) != Game || r.Fixture("tab", f, now) != Game {
		t.Fatal("picked game not focused on every venue")
	}
	if r.Quotes("sportsbet", f, nil, now) != Game || r.Quotes("sportsbet", f, []domain.Quote{{Market: "nba_player_points", Subject: "x"}}, now) != Game {
		t.Fatal("whole-game focus missed a group (expired, unread or any market)")
	}
	if r.Market("kalshi", "nba", "nba_player_points", now) != None {
		t.Fatal("whole-game focus leaked into a league-wide series")
	}
	other := f
	other.TeamA = "MIL"
	if r.Fixture("sportsbet", other, now) != None || r.Fixture("sportsbet", f, now.Add(GameTTL+time.Second)) != None {
		t.Fatal("whole-game focus matched another game or outlived its TTL")
	}
	if !(Inspect > Game && Game > EV) || MinAge(Game) != MinAge(EV) {
		t.Fatal("level order")
	}
}
