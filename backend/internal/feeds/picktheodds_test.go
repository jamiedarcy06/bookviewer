package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/ptoauth"
	"context"
	"encoding/json"
	"os"
	"strings"
	"testing"
	"time"
)

func TestPTORecoveredSocketClearsOnlyItsOwnWarning(t *testing.T) {
	c := &PickTheOdds{Session: &ptoauth.Session{}}
	c.socketErrors[0] = "socket zero disconnected"
	c.socketErrors[1] = "socket one timed out"
	c.socketAlive(0, time.Now().UTC())
	if got := c.Status().Error; got != "socket one timed out" {
		t.Fatalf("recovery hid another socket failure: %q", got)
	}
	b, _ := c.Fetch(context.Background(), "nba")
	if len(b.Warnings) != 1 || b.Warnings[0] != "socket one timed out" {
		t.Fatalf("feed warning disagrees with stream status: %v", b.Warnings)
	}
	c.socketAlive(1, time.Now().UTC())
	if got := c.Status().Error; got != "" {
		t.Fatalf("recovered stream retained warning: %q", got)
	}
	b, _ = c.Fetch(context.Background(), "nba")
	if len(b.Warnings) != 0 {
		t.Fatalf("recovered feed retained warning: %v", b.Warnings)
	}
	c.status = PTOStatus{Error: "authentication rejected", Stopped: true}
	c.socketAlive(0, time.Now().UTC())
	if s := c.Status(); s.Error != "authentication rejected" || !s.Stopped {
		t.Fatalf("socket heartbeat hid terminal failure: %+v", s)
	}
}

func TestPTOLiveCapturedCategories(t *testing.T) {
	b, err := os.ReadFile("testdata/picktheodds.json")
	if err != nil {
		t.Fatal(err)
	}
	var samples map[string]struct {
		Game    ptoGame           `json:"game"`
		Players map[string]string `json:"players"`
		Rows    []ptoMarket       `json:"rows"`
	}
	if err = json.Unmarshal(b, &samples); err != nil {
		t.Fatal(err)
	}
	if len(samples) != 33 {
		t.Fatalf("got %d category samples", len(samples))
	}
	books := map[string]PTOBook{"FAN_DUEL": {ID: "fanduel"}, "DRAFT_KINGS": {ID: "draftkings"}}
	for key, s := range samples {
		t.Run(key, func(t *testing.T) {
			parts := strings.Split(key, ":")
			cat := parts[1]
			g := s.Game
			g.Sport = strings.ToLower(parts[0])
			if !g.normalize(time.Unix(g.Start-3600, 0)) {
				t.Fatal("fixture did not resolve")
			}
			topic := ptoTopic{Ready: true, At: time.Now(), Rows: map[int64]ptoMarket{}}
			for _, r := range s.Rows {
				topic.Rows[r.Hash] = r
				for _, l := range r.Listings {
					books[l.Site] = PTOBook{ID: ptoBookID(l.Site)}
				}
			}
			out, bad := parsePTOTopic(g, cat, topic, s.Players, books)
			if bad != 0 {
				t.Fatalf("%d suspect captured rows", bad)
			}
			count := 0
			for book, qs := range out {
				for _, q := range qs {
					count++
					if err := q.Validate(); err != nil {
						t.Fatal(book, err)
					}
					if q.Market != ptoCategory(g.Sport, cat) {
						t.Fatal(q)
					}
					for _, l := range q.Legs[:2] {
						if l.Odds > 1 && l.Via != "PickTheOdds" {
							t.Fatal("lost provenance")
						}
					}
				}
			}
			if count == 0 {
				t.Fatal("no parsed quotes")
			}
		})
	}
}

func TestPTODeltaContinuityAndRemoval(t *testing.T) {
	topic := ptoTopic{}
	full := json.RawMessage(`{"e":"epoch","v":7,"b":null,"f":true,"m":[{"h":1,"c":[{"t":"MONEY_LINE","tm":1}],"l":[{"s":"FAN_DUEL","o":100},{"s":"DRAFT_KINGS","o":110}]}]}`)
	if err := topic.apply(full, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := topic.apply(json.RawMessage(`{"e":"epoch","v":8,"b":6,"f":false,"r":[1]}`), time.Now()); err == nil || len(topic.Rows) != 1 || topic.Version != "7" {
		t.Fatal("invalid delta changed state")
	}
	if err := topic.apply(json.RawMessage(`{"e":"epoch","v":8,"b":7,"f":false,"u":[{"h":1,"x":["DRAFT_KINGS"],"l":[{"s":"FAN_DUEL","o":120}]}]}`), time.Now()); err != nil {
		t.Fatal(err)
	}
	if len(topic.Rows[1].Listings) != 1 || topic.Rows[1].Listings[0].Odds != 120 {
		t.Fatal(topic.Rows)
	}
	if err := topic.apply(json.RawMessage(`{"e":"epoch","v":9,"b":8,"f":false,"r":[1]}`), time.Now()); err != nil || len(topic.Rows) != 0 {
		t.Fatal(err, topic.Rows)
	}
}

func TestPTOUnchangedPricesKeepTheirOwnTimestamp(t *testing.T) {
	start := time.Now().UTC()
	topic := ptoTopic{}
	full := json.RawMessage(`{"e":"epoch","v":1,"f":true,"m":[{"h":1,"c":[{"t":"MONEY_LINE","tm":1}],"l":[{"s":"FAN_DUEL","o":100},{"s":"DRAFT_KINGS","o":110}]}]}`)
	if err := topic.apply(full, start); err != nil {
		t.Fatal(err)
	}
	// Updating one book must not rewrite another book's identical quote.
	later := start.Add(time.Second)
	if err := topic.apply(json.RawMessage(`{"e":"epoch","v":2,"b":1,"u":[{"h":1,"l":[{"s":"FAN_DUEL","o":120}]}]}`), later); err != nil {
		t.Fatal(err)
	}
	for _, l := range topic.Rows[1].Listings {
		want := start
		if l.Site == "FAN_DUEL" {
			want = later
		}
		if !l.At.Equal(want) {
			t.Fatalf("%s timestamp = %v, want %v", l.Site, l.At, want)
		}
	}
	// An identical full refresh also confirms availability without moving prices.
	if err := topic.apply(json.RawMessage(`{"e":"epoch","v":3,"f":true,"m":[{"h":1,"c":[{"t":"MONEY_LINE","tm":1}],"l":[{"s":"FAN_DUEL","o":120},{"s":"DRAFT_KINGS","o":110}]}]}`), later.Add(time.Second)); err != nil {
		t.Fatal(err)
	}
	g := ptoGame{ID: "f", Sport: "nba", Fixture: domain.Fixture{TeamA: "BOS", TeamB: "NYK", NameA: "Boston", NameB: "New York"}, Teams: map[string]string{"1": "BOS"}}
	quotes, bad := parsePTOTopic(g, "MONEY_LINE", topic, nil, map[string]PTOBook{"FAN_DUEL": {ID: "fanduel"}, "DRAFT_KINGS": {ID: "draftkings"}})
	if bad != 0 || len(quotes) != 2 {
		t.Fatal(bad, quotes)
	}
	if !quotes["draftkings"][0].Legs[0].SourceAt.Equal(start) || !quotes["fanduel"][0].Legs[0].SourceAt.Equal(later) {
		t.Fatal(quotes)
	}
	if !quotes["draftkings"][0].Observed.Equal(topic.At) {
		t.Fatal("lost delivery freshness")
	}
}

func TestPTOScheduleNearestThenVolumeWholeGames(t *testing.T) {
	now := time.Now().UTC()
	game := func(id string, offset time.Duration, volume float64, n int) ptoGame {
		g := ptoGame{ID: id, Start: now.Add(offset).Unix(), Volume: volume, Fixture: domain.Fixture{Start: now.Add(offset)}}
		for i := 0; i < n; i++ {
			g.Categories = append(g.Categories, string(rune('A'+i)))
		}
		return g
	}
	games := []ptoGame{game("far", 2*time.Hour, 1e9, 15), game("low", time.Hour, 10, 18), game("high", time.Hour, 100, 18), game("past", -time.Second, 1000, 3), game("outside", 25*time.Hour, 1000, 3)}
	out := selectPTOGames(games, now, 40)
	if len(out) != 2 || out[0].ID != "high" || out[1].ID != "low" {
		t.Fatal(out)
	}
	if out := selectPTOGames(games, now, 30); len(out) != 1 || out[0].ID != "high" {
		t.Fatal("partly admitted a game", out)
	}
	var previous [3][]ptoauth.Subscription
	previous[2] = []ptoauth.Subscription{{League: "NFL", Game: "high", Category: "A"}}
	for i := range out {
		out[i].Sport = "nfl"
	}
	p := packPTO(out, previous)
	if len(p[2]) != 1 || p[2][0].Game != "high" {
		t.Fatal("moved existing topic", p)
	}
	total := 0
	seen := map[string]bool{}
	for _, slot := range p {
		if len(slot) > 40 {
			t.Fatal("socket overfilled")
		}
		for _, s := range slot {
			if seen[s.Key()] {
				t.Fatal("duplicate subscription")
			}
			seen[s.Key()] = true
			total++
		}
	}
	if total != 36 {
		t.Fatal(total)
	}
}

func TestPTOPlayerSuffixMatchingIsUniqueAndConservative(t *testing.T) {
	players := map[string]string{"1": "kyle pitts sr", "2": "michael penix jr", "3": "gary payton", "4": "j smith", "5": "gary payton sr"}
	got := ptoMatchPlayers(players, []string{"kyle pitts", "michael penix jr", "gary payton jr", "gary payton ii", "john smith"})
	if got["1"] != "kyle pitts" || got["2"] != "michael penix jr" || got["3"] != "" || got["4"] != "j smith" || got["5"] != "gary payton sr" {
		t.Fatal(got)
	}
	if ptoPlayerKey("J. Smith") != "" {
		t.Fatal("accepted initial-only name")
	}
}

func TestPTOBookAliasesAndUnsupportedContracts(t *testing.T) {
	if ptoBookID("BETR") != "betrpicks" || ptoBettable(ptoBookID("BETR")) {
		t.Fatal("US Betr Picks collided with Australian BetR execution")
	}
	for raw, want := range map[string]string{"LADBROKES": "ladbrokesuk", "POINTS_BET": "pointsbetca", "POINTSBET": "pointsbetca", "NO_VIG": "novig", "POLYMARKET_US": "polymarket_us", "_4_CASTERS": "fourcasters", "FAN_DUEL": "fanduel", "BET_RIVERS": "rivers"} {
		if got := ptoBookID(raw); got != want {
			t.Fatal(raw, got, want)
		}
	}
	for _, id := range []string{"ladbrokesuk", "pointsbetca", "prizepicks", "underdogfantasy", "kalshi", "prophetx", "fanduel", "draftkings", "bovada", "fourcasters", "polymarket_us"} {
		if ptoBettable(id) {
			t.Fatal("unverified execution enabled", id)
		}
	}
	if !ptoBettable("sportsbet") || !ptoBettable("polymarket") || !ptoBettable("betfair") {
		t.Fatal("Australian/Polymarket execution excluded")
	}
}

func TestPTOPlayerPunctuationMatchesWithoutInitialGuessing(t *testing.T) {
	got := ptoMatchPlayers(map[string]string{"1": "jamarr chase", "2": "aj brown", "3": "john smith"}, []string{"ja marr chase", "a j brown", "j smith"})
	if got["1"] != "ja marr chase" || got["2"] != "a j brown" || got["3"] != "john smith" {
		t.Fatal(got)
	}
	if ptoPlayerKey("A.J. Brown") != "aj brown" {
		t.Fatal("lost full given-name letters")
	}
	if ptoPlayerKey("D'Andre Swift") != "dandre swift" || ptoPlayerKey("Royce O’Neale") != "royce oneale" {
		t.Fatal("apostrophe was mistaken for an initial-only name")
	}
}

func TestPTORetryDelayBacksOffAndCaps(t *testing.T) {
	want := []time.Duration{30 * time.Second, time.Minute, 2 * time.Minute, 4 * time.Minute, 8 * time.Minute, 10 * time.Minute, 10 * time.Minute}
	for i, w := range want {
		if got := ptoRetryDelay(i + 1); got != w {
			t.Fatalf("failure %d: got %v want %v", i+1, got, w)
		}
	}
}

// An unanswered catalog/player query is shown as a warning while the feed keeps
// running, survives a socket recovering, and clears once a query succeeds.
func TestPTOUnansweredQueryWarnsWithoutStopping(t *testing.T) {
	c := &PickTheOdds{Session: &ptoauth.Session{}}
	retry := time.Now().Add(time.Minute)
	c.queryOutcome(&ptoauth.Transient{Message: "signed catalogue request got no response", Err: context.DeadlineExceeded}, 2, retry)
	c.socketAlive(0, time.Now().UTC())
	s := c.Status()
	if s.Stopped || !strings.Contains(s.Error, "no response") || s.QueryFailures != 2 || !s.RetryAt.Equal(retry) {
		t.Fatalf("bad retrying status: %+v", s)
	}
	c.queryOutcome(nil, 0, time.Time{})
	if s = c.Status(); s.Error != "" || s.QueryFailures != 0 || !s.RetryAt.IsZero() {
		t.Fatalf("recovered query retained warning: %+v", s)
	}
}

func TestPTOMergeKeepsNewerLegs(t *testing.T) {
	now := time.Now()
	a := domain.Quote{Observed: now, Legs: [3]domain.Leg{{Odds: 2.1, SourceAt: now.Add(-time.Minute)}, {Odds: 1.8, SourceAt: now.Add(-time.Second)}}}
	b := domain.Quote{Observed: now.Add(time.Second), Legs: [3]domain.Leg{{Odds: 2.0, SourceAt: now}, {Odds: 1.7, SourceAt: now.Add(-time.Hour)}}}
	m := mergePTOQuote(a, b)
	if m.Legs[0].Odds != 2.0 || m.Legs[1].Odds != 1.8 || !m.Observed.Equal(b.Observed) {
		t.Fatal("merge kept an older leg", m)
	}
	if m = mergePTOQuote(b, a); m.Legs[0].Odds != 2.0 || m.Legs[1].Odds != 1.8 {
		t.Fatal("merge depends on topic order", m)
	}
}
