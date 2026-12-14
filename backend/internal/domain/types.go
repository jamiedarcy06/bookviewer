package domain

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"os"
	"strings"
	"sync"
	"time"
)

const SchemaVersion = 1

var Sports = []string{"nba", "nfl", "ncaab", "ncaaf", "epl", "ucl", "laliga", "tennis"}

// Horizon limits collection to fixtures starting within the next
// DefaultHorizon (12h since 2026-12-02, user's call: nothing further out is
// bet, and the 12-24h slates were roughly half the markets the server held --
// the live heap sat at the 3 GiB soft limit and GC took ~70% of the CPU).
// BOOKVIEWER_HORIZON (a Go duration, e.g. "24h") overrides it for a run.
func Horizon(sport string) time.Duration {
	if d, err := time.ParseDuration(auditHorizon); err == nil && d > 0 {
		return d
	}
	if d := envHorizon(); d > 0 {
		return d
	}
	return DefaultHorizon
}

// DefaultHorizon is the server's collection window. Tests whose fixtures sit
// further out pin it themselves (and restore it).
var DefaultHorizon = 12 * time.Hour

var envHorizon = sync.OnceValue(func() time.Duration {
	d, err := time.ParseDuration(strings.TrimSpace(os.Getenv("BOOKVIEWER_HORIZON")))
	if err != nil || d <= 0 {
		return 0
	}
	return d
})

// auditHorizon is set only at link time for offline audit binaries
// (-ldflags "-X bookviewer/internal/domain.auditHorizon=168h") so a league
// with no fixture inside the horizon can still be checked. The server never sets it.
var auditHorizon string

// OutcomeCount is part of the market vocabulary, never inferred from whether
// a bookmaker happens to have a price. Missing draw prices cannot turn a 1X2
// market into a two-way moneyline. Canonical ordering is team A, team B, draw.
func IsSoccer(sport string) bool { return sport == "epl" || sport == "ucl" || sport == "laliga" }

// SoccerSports lists every soccer competition; each keeps its own clubs and
// market keys ({sport}_result, ...) and fixtures never merge across them.
var SoccerSports = []string{"epl", "ucl", "laliga"}

// IsSoccerKey reports whether a market key belongs to any soccer competition.
func IsSoccerKey(key string) bool {
	for _, s := range SoccerSports {
		if strings.HasPrefix(key, s+"_") {
			return true
		}
	}
	return false
}

func OutcomeCount(key string) int {
	for _, s := range SoccerSports[1:] {
		if strings.HasPrefix(key, s+"_") {
			key = "epl_" + strings.TrimPrefix(key, s+"_")
		}
	}
	if key == "epl_result" || key == "epl_h1_result" || key == "epl_h2_result" {
		return 3
	}
	return 2
}

func ValidSport(s string) bool {
	for _, x := range Sports {
		if s == x {
			return true
		}
	}
	return false
}
func ID(parts ...string) string {
	h := sha256.Sum256([]byte(strings.Join(parts, "\x00")))
	return hex.EncodeToString(h[:12])
}
func Finite(x float64) bool { return !math.IsNaN(x) && !math.IsInf(x, 0) }

// StartGrace is how long past a venue's OWN listed start a fixture is still
// accepted from it. Exchanges stamp the scheduled slot, not the tip: Kalshi
// (occurrence - 3h) and Poly US list 7:00pm ET for a 7:10 tip, Novig 7:05
// (still OPEN_PREGAME). Gating on each venue's own stamp dropped all four
// 5-10 minutes before tip, i.e. the whole closing window (CHA v CLE,
// 2026-11-10). The engine gates on the canonical (median) start instead, so
// nothing past the real tip is shown or priced.
const StartGrace = 30 * time.Minute

type Fixture struct {
	ID    string    `json:"id"`
	Sport string    `json:"sport"`
	TeamA string    `json:"team_a"`
	TeamB string    `json:"team_b"`
	NameA string    `json:"name_a"`
	NameB string    `json:"name_b"`
	Start time.Time `json:"start"`
	Live  bool      `json:"live,omitempty"`
}
type Level struct {
	Odds  float64 `json:"odds"`
	Stake float64 `json:"stake"`
}
type Depth struct {
	Venue string       `json:"venue"`
	Ref   string       `json:"ref"`
	At    time.Time    `json:"at"`
	Bids  [][2]float64 `json:"bids"`
	Asks  [][2]float64 `json:"asks"`
}
type BookPrice struct {
	Book  string    `json:"book"`
	Odds  float64   `json:"odds"`
	Since time.Time `json:"since,omitzero"`
}
type Leg struct {
	ViaBooks []BookPrice `json:"via_books,omitempty"`
	SourceAt time.Time   `json:"source_at,omitzero"`
	Delayed  bool        `json:"delayed,omitempty"`
	Label    string      `json:"label"`
	Odds     float64     `json:"odds"`
	Bid      float64     `json:"bid,omitempty"`
	Ask      float64     `json:"ask,omitempty"`
	Levels   []Level     `json:"levels,omitempty"`
	Limit    *float64    `json:"limit,omitempty"`
	Ref      string      `json:"ref,omitempty"`
	Via      string      `json:"via,omitempty"`
	DepthAt  time.Time   `json:"depth_at,omitzero"`
	DepthVia string      `json:"depth_via,omitempty"`
	// Where the book itself lists this price, verbatim: its market heading
	// and selection text. One canonical line can come from different book
	// markets (TAB's "4+ Rebounds" list is Over 3.5; its late-posted O/U
	// "Player Rebounds" is a separate 4.5), so the inspector names the one
	// to back (caught live 2026-11-11, Anthony Black 4.5 vs 4+ at 1.40).
	VenueMarket    string `json:"venue_market,omitempty"`
	VenueSelection string `json:"venue_selection,omitempty"`
}
type Quote struct {
	// Display-only freshness marker; recording retains the actual observation.
	Stale   bool     `json:"stale,omitempty"`
	Fixture string   `json:"fixture"`
	Market  string   `json:"market"`
	Subject string   `json:"subject,omitempty"`
	Line    *float64 `json:"line,omitempty"`
	Legs    [3]Leg   `json:"legs"`
	// True only for verified exhaustive, complementary two-way contracts.
	EVEligible bool      `json:"ev_eligible"`
	Observed   time.Time `json:"observed"`
	// Feed names the collector that relayed this quote when it is not the
	// venue's own feed (PickTheOdds' books, Unabated's Poly US). Empty = direct.
	Feed string `json:"feed,omitempty"`
}

// PriceAt is when the quote's price was last set: the newest leg SourceAt a
// relay reports, else the observation itself.
func (q Quote) PriceAt() time.Time {
	at := time.Time{}
	for _, l := range q.Legs {
		if l.Odds > 1 && l.SourceAt.After(at) {
			at = l.SourceAt
		}
	}
	if at.IsZero() || at.After(q.Observed) {
		return q.Observed
	}
	return at
}

func (q Quote) Identity() string {
	line := ""
	if q.Line != nil {
		line = fmt.Sprintf("%.4f", *q.Line)
	}
	return ID(q.Fixture, q.Market, q.Subject, line)
}
func (q Quote) Validate() error {
	if q.Fixture == "" || q.Market == "" || q.Observed.IsZero() {
		return errors.New("quote missing identity or source timestamp")
	}
	if q.Line != nil && !Finite(*q.Line) {
		return errors.New("invalid line")
	}
	for _, l := range q.Legs {
		if !Finite(l.Odds) || l.Odds < 0 || !Finite(l.Bid) || !Finite(l.Ask) {
			return errors.New("invalid quote")
		}
		if l.Odds != 0 && l.Odds <= 1 {
			return errors.New("decimal odds must exceed one")
		}
		if l.Bid < 0 || l.Bid >= 1 || l.Ask < 0 || l.Ask >= 1 {
			return errors.New("invalid probability")
		}
		if l.Limit != nil && (!Finite(*l.Limit) || *l.Limit < 0) {
			return errors.New("invalid limit")
		}
		for _, v := range l.Levels {
			if !Finite(v.Odds) || v.Odds <= 1 || !Finite(v.Stake) || v.Stake < 0 {
				return errors.New("invalid depth")
			}
		}
	}
	return nil
}

type Batch struct {
	// Multi-book transports deliver each underlying venue independently. The
	// service applies these as ordinary venue batches, never as synthetic odds.
	BookQuotes map[string][]Quote `json:"book_quotes,omitempty"`
	Warnings   []string           `json:"warnings,omitempty"`
	Venue      string             `json:"venue"`
	// Feed is the collector that produced the batch when it differs from
	// Venue (a relay). Empty = Venue's own feed.
	Feed     string    `json:"feed,omitempty"`
	Sport    string    `json:"sport"`
	At       time.Time `json:"at"`
	Fixtures []Fixture `json:"fixtures"`
	Quotes   []Quote   `json:"quotes"`
	// Partial updates never withdraw unrelated quotes.
	Partial          bool     `json:"partial,omitempty"`
	CompleteFixtures []string `json:"complete_fixtures,omitempty"`
}
type Market struct {
	ID      string           `json:"id"`
	Fixture Fixture          `json:"fixture"`
	Key     string           `json:"key"`
	Subject string           `json:"subject,omitempty"`
	Line    *float64         `json:"line,omitempty"`
	Quotes  map[string]Quote `json:"quotes"`
}
type Source struct {
	Venue string `json:"venue"`
	// Via names the odds screen a sharp book's two-way price was read from.
	Via    string     `json:"via,omitempty"`
	Mid    [3]float64 `json:"mid"`
	Weight [3]float64 `json:"weight"`
	Bid    [3]float64 `json:"bid"`
	Ask    [3]float64 `json:"ask"`
	Reason string     `json:"reason,omitempty"`
	// Base is the weight before the pricing settings' source_weights
	// multiplier, set only where one applied (Weight = Base x multiplier).
	// The backtest re-weights sources from it (fair.Combine).
	Base *[3]float64 `json:"base,omitempty"`
	// Note describes how a used source was read (fair.Consensus: "one-sided,
	// assumed hold 6.9%"); Reason is only ever why it was not used.
	Note string `json:"note,omitempty"`
}
type Fair struct {
	Prob      [3]float64 `json:"prob"`
	Sources   []Source   `json:"sources"`
	Confident bool       `json:"confident"`
	Reason    string     `json:"reason,omitempty"`
	// Method is "" for the exchange/sharp-book blend (fair.Blend) and
	// "consensus" for the sportsbook consensus line (fair.Consensus), with
	// Votes its independent book prices.
	Method string `json:"method,omitempty"`
	Votes  int    `json:"votes,omitempty"`
}
type Opportunity struct {
	ID       string    `json:"id"`
	MarketID string    `json:"market_id"`
	Sport    string    `json:"sport"`
	Match    string    `json:"match"`
	Start    time.Time `json:"start"`
	Market   string    `json:"market"`
	Subject  string    `json:"subject,omitempty"`
	Line     *float64  `json:"line,omitempty"`
	Outcome  string    `json:"outcome"`
	Side     int       `json:"side"`
	Venue    string    `json:"venue"`
	Odds     float64   `json:"odds"`
	Net      float64   `json:"net"`
	Fair     float64   `json:"fair"`
	EV       float64   `json:"ev"`
	Depth    *float64  `json:"depth,omitempty"`
	Kelly    float64   `json:"kelly"`
	Observed time.Time `json:"observed"`
	Computed time.Time `json:"computed"`
	// Confidence is display/sort only (fair.Rate); nil on rows recorded
	// before it existed.
	Confidence *Confidence `json:"confidence,omitempty"`
}

// Confidence grades a +EV row (see fair.Rate for each part's meaning).
type Confidence struct {
	Score   float64  `json:"score"`
	Agree   float64  `json:"agree"`
	Sources int      `json:"sources"`
	Beats   int      `json:"beats"`
	Cross   []string `json:"cross,omitempty"`
	Sharp   bool     `json:"sharp,omitempty"`
	Liquid  float64  `json:"liquid"`
}

func Ptr(v float64) *float64  { return &v }
func HalfLine(v float64) bool { return math.Abs(math.Abs(v-math.Round(v))-.5) < 1e-8 }
