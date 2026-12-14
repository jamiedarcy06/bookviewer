package backtest

import (
	"bookviewer/internal/archive"
	"math"
	"testing"
)

// The Wiggins Over 10.5 close shape: the Blend last confident earlier, the
// final read's book holding only one-sided US Overs and wide exchanges.
func wigginsClose(final float64) *Closing {
	at := final - 2
	one := func(o float64) archive.BookQuote { return archive.BookQuote{Odds: [3]float64{o, 0}, Obs: at} }
	return &Closing{At: final - 600, Fair: .468, FinalAt: final, FinalRecorded: "m2", Book: map[string]archive.BookQuote{
		"novig":       {Odds: [3]float64{1 / .46, 1 / .63}, Bid: &[3]float64{.37, .54}, Ask: &[3]float64{.46, .63}, Obs: at},
		"betano":      one(2.25),
		"caesars":     one(2.16),
		"fanatics":    one(2.35),
		"fanduel":     one(2.28),
		"pointsbetca": one(2.2),
		"sportsbet":   one(2.25),
	}}
}

func TestResolveClosingConsensus(t *testing.T) {
	line := 10.5
	b := &Bet{Sport: "nba", Market: "nba_player_points", Subject: "andrew wiggins", Line: &line, Venue: "sportsbet", Side: 0,
		Closing: wigginsClose(1794875719.5)}
	resolveClosing(b)
	c := b.Closing
	if c.Method != "consensus" || c.At != c.FinalAt || c.Recorded != "m2" || c.Fair < .38 || c.Fair > .43 || c.BlendFair != .468 || c.Book != nil {
		t.Fatalf("%+v", c)
	}
	if len(c.Sources) == 0 {
		t.Fatal("no sources")
	}
}

func TestResolveClosingKeepsConfidentBlend(t *testing.T) {
	c := wigginsClose(1000)
	c.At = c.FinalAt
	b := &Bet{Market: "nba_player_points", Closing: c}
	resolveClosing(b)
	if c.Method != "blend" || c.Fair != .468 || c.Book != nil {
		t.Fatalf("%+v", c)
	}
	// No book and never confident: no closing fair.
	b = &Bet{Market: "nba_player_points", Closing: &Closing{FinalAt: 1000}}
	resolveClosing(b)
	if b.Closing.Fair != 0 || b.Closing.Method != "" {
		t.Fatalf("%+v", b.Closing)
	}
	// Too few books for a consensus: the stale blend stays.
	c = wigginsClose(1000)
	for _, v := range []string{"betano", "caesars", "fanatics", "pointsbetca"} {
		delete(c.Book, v)
	}
	b = &Bet{Market: "nba_player_points", Venue: "sportsbet", Closing: c}
	resolveClosing(b)
	if c.Method != "stale blend" || math.Abs(c.Fair-.468) > 0 {
		t.Fatalf("%+v", c)
	}
}
