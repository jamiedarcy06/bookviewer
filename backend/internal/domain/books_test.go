package domain

import "testing"

func TestRemovedBooks(t *testing.T) {
	for _, n := range []string{"BETR Picks", "PrizePicks", "PRIZE_PICKS", "UnderdogFantasy", "ParlayPlay", "PropBuilder", "Fliff", "Sportzino", "Thrillzz", "DoggHouse", "ToonieBet", "CryptoCom", "Gemini", "OverTimeMarkets", "STX", "BetOpenly", "Coinbase", "Robinhood", "Fanatics Markets", "UnderdogPredict", "EPickFantasy", "OG.COM"} {
		if !Removed(n) {
			t.Error("not removed:", n)
		}
	}
	for _, n := range []string{"Fanatics", "fan", "DraftKings", "betr", "polymarket_us", "kalshi", "novig", "fourcasters"} {
		if Removed(n) {
			t.Error("wrongly removed:", n)
		}
	}
}

func TestBookIDFastPathMatchesSlow(t *testing.T) {
	for _, n := range []string{"", "pinnacle", "Pinnacle", "DraftKings", "BetMGM ", "Caesars-Sportsbook", "bet365", "FanDuel (NJ)",
		"Kalshi", "polymarket_us", "Poly US", "ESPN BET", "Hard Rock", "theScore", "PP", "UD", "Ünïbet", "Kambi", "İbet", "aİb"} {
		if got, want := BookID(n), bookIDSlow(n); got != want {
			t.Fatalf("BookID(%q) = %q, slow path %q", n, got, want)
		}
	}
}
