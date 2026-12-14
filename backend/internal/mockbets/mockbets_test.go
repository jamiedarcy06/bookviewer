package mockbets

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"math"
	"path/filepath"
	"testing"
	"time"
)

func sample(now time.Time, pin float64) domain.Market {
	return domain.Market{ID: "m", Fixture: domain.Fixture{ID: "f", Sport: "nba", NameA: "Boston", NameB: "New York", Start: now.Add(time.Hour)}, Key: "match_winner", Quotes: map[string]domain.Quote{
		"pinnacle":  {Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: pin, Label: "Boston"}, {Odds: 1.91, Label: "New York"}}},
		"sportsbet": {Observed: now, EVEligible: true, Legs: [3]domain.Leg{{Odds: 2.12, Label: "Boston", VenueMarket: "Head to Head", VenueSelection: "Boston Celtics", Levels: []domain.Level{{Odds: 2.12, Stake: 250}}}, {Odds: 1.8, Label: "New York"}}}}}
}

func TestPlaceTrackCloseAndReload(t *testing.T) {
	now := time.Now()
	path := filepath.Join(t.TempDir(), "mockbets.json")
	s, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	m := sample(now, 1.91)
	b, err := s.Place(m, "sportsbet", 0, "test", now, fair.Default())
	if err != nil {
		t.Fatal(err)
	}
	if b.Odds != 2.12 || b.Outcome != "Boston" || b.Opposite != "New York" || b.VenueSelection != "Boston Celtics" || b.Depth == nil || *b.Depth != 250 {
		t.Fatalf("bet: %+v", b)
	}
	if b.Fair == nil || math.Abs(*b.Fair-.5) > 1e-9 || b.EV == nil || math.Abs(*b.EV-.06) > 1e-9 {
		t.Fatalf("fair/ev: %+v %+v", b.Fair, b.EV)
	}
	if b.Entry.Books["pinnacle"] != (Price{1.91, 1.91}) || len(b.Sources) == 0 {
		t.Fatalf("entry: %+v", b.Entry)
	}
	if _, err := s.Place(m, "sportsbet", 0, "", m.Fixture.Start, fair.Default()); err != ErrStarted {
		t.Fatalf("started: %v", err)
	}
	if _, err := s.Place(m, "tab", 0, "", now, fair.Default()); err == nil {
		t.Fatal("unquoted book accepted")
	}

	// Pinnacle shortens Boston: the latest fair rises, CLV turns positive.
	board := []domain.Market{sample(now, 1.80)}
	markets := func(time.Time) []domain.Market { return board }
	s.update(now.Add(time.Minute), markets, fair.Default())
	got := s.List()[0]
	if got.Last == nil || got.Last.Fair == nil || *got.Last.Fair <= .5 || got.Closed {
		t.Fatalf("tracked: %+v", got.Last)
	}
	clv := got.CLV()
	if clv == nil || *clv <= .06 {
		t.Fatalf("clv %v", clv)
	}
	// Kickoff: the game leaves the board, the last read becomes the close.
	board = nil
	s.update(m.Fixture.Start.Add(time.Second), markets, fair.Default())
	if !s.List()[0].Closed {
		t.Fatal("not closed at kickoff")
	}
	r, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if l := r.List(); len(l) != 1 || !l[0].Closed || l[0].CLV() == nil || math.Abs(*l[0].CLV()-*clv) > 1e-12 {
		t.Fatalf("reload: %+v", l)
	}
	if !r.Delete(b.ID) || len(r.List()) != 0 {
		t.Fatal("delete")
	}
}

func TestMovesBracketedByObservation(t *testing.T) {
	now := time.Now()
	s, _ := Open(filepath.Join(t.TempDir(), "m.json"))
	m := sample(now, 1.91)
	b, err := s.Place(m, "sportsbet", 0, "", now, fair.Default())
	if err != nil {
		t.Fatal(err)
	}
	at := func(d time.Duration, odds float64, quoted bool) {
		x := sample(now, 1.91)
		q := x.Quotes["sportsbet"]
		q.Observed = now.Add(d)
		q.Legs[0].Odds = odds
		x.Quotes["sportsbet"] = q
		board := []domain.Market{x}
		if !quoted {
			// The bet's market lost Sportsbet; another market of the same
			// game shows whether Sportsbet re-read the game since.
			delete(x.Quotes, "sportsbet")
			other := sample(now, 1.91)
			other.ID, other.Key = "other", "nba_line"
			o := other.Quotes["sportsbet"]
			o.Observed = now.Add(d + time.Duration(odds)*time.Second)
			other.Quotes["sportsbet"] = o
			board = append(board, other)
		}
		s.update(now.Add(d+time.Second), func(time.Time) []domain.Market { return board }, fair.Default())
	}
	at(20*time.Second, 2.12, true) // unchanged
	at(20*time.Second, 2.00, true) // same observation: nothing new was read
	at(50*time.Second, 2.00, true) // cut, read 50s after the click
	at(80*time.Second, 2.00, true)
	at(85*time.Second, -90, false) // missing, but Sportsbet hasn't re-read the game: no move
	if len(s.List()[0].Moves) != 1 {
		t.Fatalf("unread game counted as a pull: %+v", s.List()[0].Moves)
	}
	at(90*time.Second, 0, false) // Sportsbet re-read the game without it: pulled
	got := s.List()[0]
	if len(got.Moves) != 2 {
		t.Fatalf("moves: %+v", got.Moves)
	}
	mv := got.Moves[0]
	if mv.From != 2.12 || mv.To != 2.00 || !mv.StillAt.Equal(now.Add(20*time.Second).UTC()) || !mv.SeenAt.Equal(now.Add(50*time.Second).UTC()) {
		t.Fatalf("first move: %+v", mv)
	}
	if p := got.Moves[1]; p.From != 2.00 || p.To != 0 || !p.StillAt.Equal(now.Add(80*time.Second).UTC()) || got.Current() != 0 {
		t.Fatalf("pull: %+v", p)
	}
	r, _ := Open(s.path) // moves save at once
	if len(r.List()[0].Moves) != 2 || r.List()[0].ID != b.ID {
		t.Fatal("moves not persisted")
	}
}

func TestRepairDropsMovesFromBeforeTracking(t *testing.T) {
	obs := time.Now().UTC()
	b := Bet{Observed: obs, Odds: 2, Moves: []Move{{From: 2, To: 0}}}
	repair(&b)
	if b.Moves != nil || !b.SteadyAt.Equal(obs) {
		t.Fatalf("%+v", b)
	}
	good := Bet{Observed: obs, SteadyAt: obs.Add(time.Minute), Moves: []Move{{From: 2, To: 1.9, StillAt: obs}}}
	repair(&good)
	if len(good.Moves) != 1 {
		t.Fatal("good bet repaired")
	}
}

func TestKickoffPullIsNotAPull(t *testing.T) {
	start := time.Date(2026, 11, 12, 2, 10, 0, 0, time.UTC)
	b := Bet{Start: start, Moves: []Move{
		{From: 1.9, To: 0, SeenAt: start.Add(-20 * time.Minute)},
		{From: 0, To: 1.9, SeenAt: start.Add(-15 * time.Minute)},
		{From: 1.9, To: 0, SeenAt: start.Add(-2 * time.Minute)},
	}}
	markKickoff(&b)
	if b.Moves[0].Kickoff || b.Moves[1].Kickoff || !b.Moves[2].Kickoff {
		t.Fatalf("only the final pull near the start is the game going off: %+v", b.Moves)
	}
	// Re-quoted after a pull near the start: that pull was a real pull.
	b.Moves = append(b.Moves, Move{From: 0, To: 1.8, SeenAt: start.Add(-time.Minute)})
	markKickoff(&b)
	for _, m := range b.Moves {
		if m.Kickoff {
			t.Fatalf("a re-quoted pull is not the off: %+v", b.Moves)
		}
	}
	// A pull well before the start that never came back is still a pull.
	b.Moves = []Move{{From: 1.9, To: 0, SeenAt: start.Add(-30 * time.Minute)}}
	markKickoff(&b)
	if b.Moves[0].Kickoff {
		t.Fatal("a pull 30 min out is a pull")
	}
}

func TestDepartures(t *testing.T) {
	t0 := time.Date(2026, 11, 12, 2, 0, 0, 0, time.UTC)
	q := func(v string, o float64) domain.Quote {
		return domain.Quote{Observed: t0, Legs: [3]domain.Leg{{Odds: o}, {Odds: 2}}}
	}
	mk := func(qs map[string]domain.Quote) Snapshot {
		books := map[string]Price{}
		for v, x := range qs {
			books[v] = Price{x.Legs[0].Odds, x.Legs[1].Odds}
		}
		return Snapshot{At: t0, Books: books, Market: &domain.Market{Quotes: qs}}
	}
	b := Bet{Entry: Snapshot{At: t0.Add(-time.Hour), Books: map[string]Price{"polymarket": {1.7, 2.2}, "tonybet": {1.6, 2.3}, "pinnacle": {1.6, 2.2}}}}
	a := mk(map[string]domain.Quote{"polymarket": q("polymarket", 1.69), "pinnacle": q("pinnacle", 1.6)})
	noteDepartures(&b, nil, a, t0)
	c := mk(map[string]domain.Quote{"pinnacle": q("pinnacle", 1.6)})
	noteDepartures(&b, &a, c, t0.Add(5*time.Second))
	g := b.GoneBy(c)
	if len(g) != 2 || g[0].Venue != "polymarket" || !g[0].Known || g[0].Odds[0] != 1.69 || g[1].Venue != "tonybet" || g[1].Known {
		t.Fatalf("departures: %+v", g)
	}
	// Polymarket comes back: no longer departed.
	noteDepartures(&b, &c, a, t0.Add(10*time.Second))
	if len(b.Departed) != 0 {
		t.Fatalf("a returning book is not departed: %+v", b.Departed)
	}
}
