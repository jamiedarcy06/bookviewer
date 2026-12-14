package domain

import (
	"strings"
	"sync"
	"sync/atomic"
)

var bookAliases = map[string]string{"bally": "ballybet", "betonlineag": "betonline", "bookmakereu": "bookmaker", "fd": "fanduel", "dk": "draftkings", "mgm": "betmgm", "hr": "hardrock", "hardrockbet": "hardrock", "tsb": "thescore", "espnbet": "thescore", "polyus": "polymarket_us", "polymarketus": "polymarket_us", "4c": "fourcasters", "4cx": "fourcasters", "4casters": "fourcasters", "novig": "novig", "prophetbetting": "prophetx", "ps3838": "pinnacle", "betrivers": "rivers", "b365": "bet365", "bov": "bovada", "fan": "fanatics", "b105": "bet105", "pb": "pointsbet", "sb": "sportsbet", "lb": "ladbrokes", "sr": "sportradar"}

// BookID joins common screen labels to the same underlying bookmaker. It is
// also used when excluding a bet's own sportsbook from synthetic references.
func BookID(name string) string {
	// ASCII fast path (every live name so far): fair.Blend calls this per
	// source per market, and the ToLower + rune Builder was 6% of the archive
	// builder's CPU (2026-11-15). Same result as the general path below; an
	// already-normalised name allocates nothing.
	clean := true
	for i := 0; i < len(name); i++ {
		c := name[i]
		if c >= 0x80 {
			return bookIDSlow(name)
		}
		if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9') {
			clean = false
		}
	}
	id := name
	if !clean {
		// Screens' per-book names ("DraftKings") repeat endlessly: cache them.
		if got, ok := bookIDCache.Load(name); ok {
			return got.(string)
		}
		buf := make([]byte, 0, len(name))
		for i := 0; i < len(name); i++ {
			c := name[i]
			if c >= 'A' && c <= 'Z' {
				c += 'a' - 'A'
			}
			if c >= 'a' && c <= 'z' || c >= '0' && c <= '9' {
				buf = append(buf, c)
			}
		}
		id = string(buf)
		if s := bookAliases[id]; s != "" {
			id = s
		}
		if bookIDCached.Add(1) <= 4096 {
			bookIDCache.Store(name, id)
		}
		return id
	}
	if s := bookAliases[id]; s != "" {
		return s
	}
	return id
}

var bookIDCache sync.Map // display name -> BookID (bounded by bookIDCached)
var bookIDCached atomic.Int64

func bookIDSlow(name string) string {
	id := strings.ToLower(name)
	var b strings.Builder
	for _, r := range id {
		if r >= 'a' && r <= 'z' || r >= '0' && r <= '9' {
			b.WriteRune(r)
		}
	}
	id = b.String()
	if s := bookAliases[id]; s != "" {
		return s
	}
	return id
}

// removedBooks are venues the user dropped entirely (2026-11-10): DFS pick'em,
// sweepstakes, prediction-market apps and offshore crypto books that screens
// like PickTheOdds and BestBook list. Their quotes are discarded at ingest, so
// they never display, record, or feed a fair.
var removedBooks = map[string]bool{
	"betrpicks": true, "prizepicks": true, "pp": true, "underdogfantasy": true, "underdog": true, "ud": true,
	"parlayplay": true, "propbuilder": true, "fliff": true, "sportzino": true, "thrillzz": true,
	"dogghouse": true, "tooniebet": true, "cryptocom": true, "gemini": true, "overtimemarkets": true,
	"stx": true, "betopenly": true, "coinbase": true, "robinhood": true, "fanaticsmarkets": true,
	"underdogpredict": true, "udx": true, "epickfantasy": true, "ogcom": true,
}

// Removed reports whether a book (by ID, wire code or display name) was dropped.
func Removed(name string) bool { return removedBooks[BookID(name)] }
