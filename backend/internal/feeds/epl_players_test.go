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

func TestEPLCapturedPlayerMatching(t *testing.T) {
	file, err := os.Open("testdata/epl_players.json.gz")
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	r, err := gzip.NewReader(file)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	var d Object
	if err = json.NewDecoder(r).Decode(&d); err != nil {
		t.Fatal(err)
	}
	old := eplCapture(t)
	at := time.Date(2026, 11, 20, 7, 10, 0, 0, time.UTC)
	f, _ := fixture("epl", "city", "Manchester City", "Fulham", time.Date(2026, 11, 21, 12, 30, 0, 0, time.UTC))
	sb := []any{}
	var walk func(any)
	walk = func(v any) {
		switch x := v.(type) {
		case map[string]any:
			if x["selections"] != nil {
				sb = append(sb, x)
				return
			}
			for _, z := range x {
				walk(z)
			}
		case []any:
			for _, z := range x {
				walk(z)
			}
		}
	}
	walk(d["sportsbet"])
	qs := map[string][]domain.Quote{
		"tab":       parseTAB(f, obj(old["tab"]), at),
		"unibet":    parseKambi(f, arr(obj(old["kambi"])["betOffers"]), at),
		"pointsbet": parsePointsBet(f, obj(d["pointsbet"]), at),
		"sportsbet": parseSportsbet(f, sb, at),
	}
	poly := parseEPLPolyEvents(arr(old["poly"]), at, false)
	for _, pf := range poly.Fixtures {
		if pf.TeamA == f.TeamA && pf.TeamB == f.TeamB {
			for _, q := range poly.Quotes {
				if q.Fixture == pf.ID {
					q.Fixture = f.ID
					qs["polymarket"] = append(qs["polymarket"], q)
				}
			}
		}
	}
	now := time.Now().UTC()
	f.Start = now.Add(time.Hour)
	e := engine.New(nil, fair.Default())
	for venue, quotes := range qs {
		players := 0
		for i, q := range quotes {
			quotes[i].Observed = now
			if !strings.HasPrefix(q.Market, "epl_player_") {
				continue
			}
			players++
			if err := q.Validate(); err != nil {
				t.Fatal(venue, err, q)
			}
			if q.Subject == "" || strings.Contains(q.Subject, "goalkeeper") || strings.Contains(q.Subject, "shots") {
				t.Fatal("invalid player", venue, q)
			}
			if venue != "polymarket" && venue != "unibet" && validLeg(q.Legs[1]) {
				t.Fatal("invented Under", venue, q)
			}
		}
		if players < 10 {
			t.Fatalf("%s lost players: %d", venue, players)
		}
		if err := e.Apply(context.Background(), domain.Batch{Venue: venue, Sport: "epl", At: now, Fixtures: []domain.Fixture{f}, Quotes: quotes}); err != nil {
			t.Fatal(err)
		}
	}
	// Redeliver once so provisional initial/surname names see every full name,
	// independently of Go map iteration and collector arrival order.
	for venue, quotes := range qs {
		if err := e.Apply(context.Background(), domain.Batch{Venue: venue, Sport: "epl", At: now, Fixtures: []domain.Fixture{f}, Quotes: quotes}); err != nil {
			t.Fatal(err)
		}
	}
	found := false
	matched := map[string]int{}
	for _, m := range e.DisplayMarkets(now) {
		if strings.HasPrefix(m.Key, "epl_player_") && len(m.Quotes) >= 2 {
			matched[m.Key]++
		}
		if m.Key == "epl_player_goals" && m.Subject == "erling haaland" && *m.Line == .5 {
			found = true
			if len(m.Quotes) < 4 {
				t.Fatalf("Haaland split across books: %v", m.Quotes)
			}
		}
	}
	if !found {
		t.Fatal("missing matched Haaland scorer market")
	}
	for _, key := range []string{"epl_player_shots", "epl_player_shots_on_target", "epl_player_assists", "epl_player_tackles", "epl_player_fouls_committed"} {
		if matched[key] == 0 {
			t.Fatal("no cross-book matching", key, matched)
		}
	}
	lf, _ := fixture("epl", "ipswich", "Ipswich Town", "Tottenham Hotspur", f.Start)
	lqs := parseLadbrokes(lf, obj(d["ladbrokes"]), now)
	shots, assist := false, false
	for _, q := range lqs {
		if strings.HasPrefix(q.Market, "epl_player_") && strings.Contains(q.Subject, "tottenham") {
			t.Fatal("club leaked into player", q)
		}
		if q.Subject == "omar marmoush" && q.Market == "epl_player_shots" && *q.Line == 1.5 {
			shots = true
		}
		if q.Market == "epl_player_assists" {
			assist = true
		}
	}
	if !shots || !assist {
		t.Fatal("Ladbrokes player products missing", shots, assist)
	}
}

func TestEPLPlayerContractGuards(t *testing.T) {
	f := domain.Fixture{ID: "f", Sport: "epl"}
	at := time.Now()
	for _, name := range []string{"First Goalscorer", "Last Goalscorer", "Player to Score First and Their Team to Win", "Player to score or assist", "Half Anytime Goalscorer", "Team Shots", "Goalkeeper To Make 2 Or More Saves"} {
		for _, venue := range []string{"tab", "pointsbet", "sportsbet", "ladbrokes"} {
			if k, _ := eplPlayerMarket(venue, name); k != "" {
				t.Fatal("wrong contract", venue, name, k)
			}
		}
	}
	for _, name := range []string{"No Goalscorer", "Man City Goalkeeper", "Fulham", "A Player / B Player", "A Player and B Player", "R\uFFFDben Dias"} {
		if s := eplPlayerName(name); s != "" {
			t.Fatal("unsafe subject", name, s)
		}
	}
	sels := []auSelection{{Label: "Erling Haaland 2+ shots", Leg: priceLeg("", 2)}}
	q := eplPlayerQuotes(f, "epl_player_shots", "", 0, sels, at)
	if len(q) != 1 || *q[0].Line != 1.5 || q[0].Legs[1].Odds != 0 {
		t.Fatal(q)
	}
	if got := eplPlayerQuotes(f, "epl_player_shots", "", 0, append(sels, sels...), at); len(got) != 0 {
		t.Fatal("duplicate selection accepted", got)
	}
	base := Object{"sportsMarketType": "soccer_player_shots", "question": "Erling Haaland: 2+ shots", "line": 1.5, "outcomes": `["Yes","No"]`}
	if _, ok := eplPolyPlayer(f, base, priceLeg("", 2), priceLeg("", 2), at); !ok {
		t.Fatal("valid poly milestone rejected")
	}
	for _, change := range []Object{{"line": 2.5}, {"question": "Erling Haaland: 2+ assists"}, {"outcomes": `["No","Yes"]`}, {"question": "Erling Haaland: 1st half 2+ shots"}} {
		m := Object{}
		for k, v := range base {
			m[k] = v
		}
		for k, v := range change {
			m[k] = v
		}
		if _, ok := eplPolyPlayer(f, m, priceLeg("", 2), priceLeg("", 2), at); ok {
			t.Fatal("unsafe poly contract accepted", m)
		}
	}
}

func readEPLPlayerCapture(t *testing.T, name string, out any) {
	t.Helper()
	f, e := os.Open("testdata/" + name + ".json.gz")
	if e != nil {
		t.Fatal(e)
	}
	defer f.Close()
	r, e := gzip.NewReader(f)
	if e != nil {
		t.Fatal(e)
	}
	defer r.Close()
	if e = json.NewDecoder(r).Decode(out); e != nil {
		t.Fatal(e)
	}
}
func TestEPLPinnacleCapturedScorerSpecial(t *testing.T) {
	var d Object
	readEPLPlayerCapture(t, "epl_pinnacle_players", &d)
	at := time.Date(2026, 11, 21, 3, 30, 0, 0, time.UTC)
	b := parseEPLPinnacle(arr(d["matches"]), arr(d["markets"]), at)
	found := false
	for _, q := range b.Quotes {
		if q.Market == "epl_player_goals" && q.Subject == "erling haaland" {
			found = true
			if *q.Line != .5 || q.Legs[0].Odds < 1.5 || q.Legs[1].Odds < 2 || q.Legs[0].Limit == nil || *q.Legs[0].Limit != 500 {
				t.Fatal(q)
			}
		}
	}
	if !found {
		t.Fatal("missing Pinnacle scorer special")
	}
}
func TestEPLUnabatedCapturedPlayerTypes(t *testing.T) {
	var body unabatedSnapshot
	readEPLPlayerCapture(t, "epl_unabated_players", &body)
	f := domain.Fixture{ID: "f", Sport: "epl"}
	found := map[string]bool{}
	for _, rows := range body.Odds {
		for _, r := range rows {
			for _, books := range r.Sides {
				for _, l := range books {
					q, _, ok := eplUnabatedContract(f, r, 0, l.Points, body)
					if ok {
						found[q.Market] = true
						if q.Subject == "" || q.Line == nil {
							t.Fatal(q)
						}
					}
				}
			}
		}
	}
	for _, k := range []string{"shots_on_target", "goals", "assists", "tackles", "fouls_committed"} {
		if !found["epl_player_"+k] {
			t.Fatal("missing Unabated type", k, found)
		}
	}
}
func TestEPLPTOPlayerParsingAndTopicBudget(t *testing.T) {
	now := time.Now()
	g := ptoGame{ID: "g", Sport: "epl", Fixture: domain.Fixture{ID: "g", Sport: "epl"}}
	topic := ptoTopic{At: now, Rows: map[int64]ptoMarket{1: {Conditions: []ptoCondition{{Type: "PLAYER_PROP_SHOTS", Player: json.RawMessage(`123`), OU: "OVER", Value: domain.Ptr(1.5)}}, Listings: []ptoListing{{Site: "b", Odds: 120}}}}}
	out, bad := parsePTOTopic(g, "PLAYER_PROP_SHOTS", topic, map[string]string{"123": "Mathis Rayan Cherki"}, map[string]PTOBook{"b": {ID: "draftkings"}})
	if bad != 0 || len(out["draftkings"]) != 1 || out["draftkings"][0].Subject != "rayan cherki" || *out["draftkings"][0].Line != 1.5 {
		t.Fatal(out, bad)
	}
	games := []ptoGame{}
	for i := 0; i < 10; i++ {
		gg := g
		gg.Start = now.Add(time.Hour).Unix()
		gg.Categories = []string{"MONEY_LINE_NO_OT_3_WAY", "SPREAD_NO_OT", "TOTAL_GAME_POINTS_NO_OT"}
		for c := range ptoEPLPlayers {
			gg.Categories = append(gg.Categories, c)
		}
		games = append(games, gg)
	}
	selected := selectPTOLeagues(games, now)
	main, props := 0, 0
	for _, gg := range selected {
		for _, c := range gg.Categories {
			if ptoEPLPlayers[c] != "" {
				props++
			} else {
				main++
			}
		}
	}
	if len(selected[0].Categories) != 3+len(ptoEPLPlayers) {
		t.Fatal("nearest EPL game's props must all be pinned", selected[0].Categories)
	}
	if main != 30 || props != 30 {
		t.Fatal("missing main/prop coverage", main, props)
	}
}
func TestEPLSportsbetFullPlayerGroups(t *testing.T) {
	var ms []any
	readEPLPlayerCapture(t, "epl_sportsbet_groups", &ms)
	qs := parseEPLSportsbet(domain.Fixture{ID: "f", Sport: "epl"}, ms, time.Now())
	seen := map[string]bool{}
	for _, q := range qs {
		if strings.HasPrefix(q.Market, "epl_player_") {
			seen[q.Market] = true
			if strings.Contains(q.Subject, "goalkeeper") {
				t.Fatal(q)
			}
		}
	}
	for _, s := range []string{"goals", "assists", "shots", "shots_on_target", "shots_created", "tackles", "fouls_committed", "fouls_won", "card", "goals_assists"} {
		if !seen["epl_player_"+s] {
			t.Fatal("missing Sportsbet player group", s, seen)
		}
	}
}

func TestEPLNovigCapturedPlayers(t *testing.T) {
	var d Object
	readEPLPlayerCapture(t, "epl_novig_players", &d)
	old := eplCapture(t)
	at := time.Date(2026, 11, 21, 3, 30, 0, 0, time.UTC)
	b := parseEPLNovig(arr(old["novig_events"]), arr(d["items"]), at)
	if len(b.Quotes) < 10 {
		t.Fatal("lost Novig players", len(b.Quotes))
	}
	for _, q := range b.Quotes {
		if !strings.HasPrefix(q.Market, "epl_player_") || q.Subject == "" || q.Line == nil {
			t.Fatal(q)
		}
		if err := q.Validate(); err != nil {
			t.Fatal(err)
		}
	}
}
func TestEPLPolyUSCapturedSettlementFamily(t *testing.T) {
	var d Object
	readEPLPlayerCapture(t, "epl_polyus_players", &d)
	at := time.Date(2026, 11, 21, 3, 30, 0, 0, time.UTC)
	f, _ := fixture("epl", "city", "Man City", "Fulham", at.Add(time.Hour))
	qs := parseEPLPoly(f, arr(obj(d["event"])["markets"]), at, true)
	found := false
	for _, q := range qs {
		if q.Subject == "erling haaland" && q.Market == "epl_player_goals_nonstarter_fmv" && *q.Line == 1.5 {
			found = true
			if q.EVEligible || q.Legs[0].Odds < 3.3 || q.Legs[0].Odds > 3.4 {
				t.Fatal(q)
			}
		}
	}
	if !found {
		t.Fatal("missing native Poly US player")
	}
}

func TestEPLPTOPlayerCacheUsesSportRatherThanLeagueKey(t *testing.T) {
	// loadPlayers must recognize an already-resolved EPL id under the same key
	// Fetch uses. A wrong league-derived key tries to query the nil Session.
	c := &PickTheOdds{requested: map[string]bool{"epl:123": true}, players: map[string]string{"epl:123": "rayan cherki"}, topics: map[string]*ptoTopic{
		"ENGLISH_PREMIER:g:PLAYER_PROP_SHOTS": {Rows: map[int64]ptoMarket{1: {Conditions: []ptoCondition{{Player: json.RawMessage(`123`)}}}}},
	}}
	if err := c.loadPlayers(context.Background()); err != nil {
		t.Fatal(err)
	}
}

func TestEPLBetfairCapturedPlayerContracts(t *testing.T) {
	var d Object
	readEPLPlayerCapture(t, "epl_betfair_players", &d)
	f := domain.Fixture{ID: "f", Sport: "epl"}
	at := time.Now()
	for typ, x := range d {
		ms := arr(x)
		if len(ms) != 1 {
			t.Fatal(typ, "missing capture")
		}
		m := obj(ms[0])
		runner := obj(arr(m["runners"])[0])
		node := Object{"isMarketDataDelayed": false, "state": Object{"status": "OPEN", "inplay": false}, "runners": []any{Object{"selectionId": runner["selectionId"], "handicap": 0, "state": Object{"status": "ACTIVE"}, "exchange": Object{"availableToBack": []any{Object{"price": 3.0, "size": 50.0}}, "availableToLay": []any{Object{"price": 4.0, "size": 40.0}}}}}}
		qs := parseEPLBetfair(f, m, node, at)
		if len(qs) != 1 {
			t.Fatal(typ, qs)
		}
		q := qs[0]
		want := .5
		if typ == "TO_SCORE_2_OR_MORE" || typ == "SHOTS_ON_TARGET_P2" {
			want = 1.5
		}
		if typ == "TO_SCORE_HATTRICK" {
			want = 2.5
		}
		if *q.Line != want || q.Legs[0].Odds != 3 || q.Legs[1].Odds != 4.0/3 || len(q.Legs[1].Levels) != 1 || q.Legs[1].Levels[0].Stake != 120 {
			t.Fatal(typ, q)
		}
		node["isMarketDataDelayed"] = true
		if len(parseEPLBetfair(f, m, node, at)) != 0 {
			t.Fatal("delayed Betfair accepted")
		}
	}
}
func TestEPLKalshiCapturedPlayerSeries(t *testing.T) {
	var d Object
	readEPLPlayerCapture(t, "epl_kalshi_players", &d)
	events := arr(d["events"])
	e := obj(events[0])
	m := obj(arr(e["markets"])[0])
	start := stamp(m["occurrence_datetime"]).Add(-3 * time.Hour)
	f, ok := fixture("epl", "f", "Manchester United", "Aston Villa", start)
	if !ok {
		t.Fatal("fixture")
	}
	fs := map[string]domain.Fixture{f.TeamA + ":" + f.TeamB: f}
	if len(parseEPLKalshiPlayers(fs, "GOAL", events, start.Add(-time.Hour))) != 0 {
		t.Fatal("settled historical price accepted")
	}
	m["status"] = "active"
	m["yes_bid_dollars"] = "0.3"
	m["yes_ask_dollars"] = "0.4"
	m["no_bid_dollars"] = "0.6"
	m["no_ask_dollars"] = "0.7"
	q := parseEPLKalshiPlayers(fs, "GOAL", events, start.Add(-time.Hour))
	if len(q) != 1 || q[0].Subject != "bruno fernandes" || *q[0].Line != .5 || q[0].EVEligible {
		t.Fatal(q)
	}
	m["floor_strike"] = 1.5
	if len(parseEPLKalshiPlayers(fs, "GOAL", events, start.Add(-time.Hour))) != 0 {
		t.Fatal("threshold disagreement accepted")
	}
}

func TestEPLUnabatedMilestoneSurvivesFullParser(t *testing.T) {
	var captured unabatedSnapshot
	readEPLPlayerCapture(t, "epl_unabated_players", &captured)
	var sample unabatedGroup
	for _, rows := range captured.Odds {
		for _, r := range rows {
			if r.Bet == 1452 && r.SubType == "Milestone-Alt" && len(r.Sides) > 0 {
				sample = r
				break
			}
		}
	}
	if sample.Person == 0 {
		t.Fatal("missing native milestone capture")
	}
	now := stamp(sample.Start).Add(-time.Hour)
	// The fetcher's exact-event hydration supplies the opponent. Keep the native
	// stat, subtype, named player, selected line and alternates under test.
	var body unabatedSnapshot
	if err := json.Unmarshal([]byte(`{"snapshotStartedAtUtc":"2026-11-21T10:00:00Z","teams":{"1":{"name":"Arsenal"},"2":{"name":"Chelsea"}}}`), &body); err != nil {
		t.Fatal(err)
	}
	var parent unabatedGroup
	json.Unmarshal([]byte(`{"eventTeams":{"0":{"id":1},"1":{"id":2}}}`), &parent)
	sample.Teams = parent.Teams
	body.People = captured.People
	body.Sources = captured.Sources
	body.Odds = map[string][]unabatedGroup{"lg28:pt1:pregame": {sample}}
	b, _ := parseUnabated("epl", body, now, now, true)
	if len(b.Quotes) == 0 {
		t.Fatal("native Milestone-Alt disappeared before contract parser")
	}
	for _, q := range b.Quotes {
		if q.Market != "epl_player_shots" || q.Subject == "" || !domain.HalfLine(*q.Line) {
			t.Fatal(q)
		}
	}
	sample.SubType = "Unknown-Variant"
	body.Odds["lg28:pt1:pregame"] = []unabatedGroup{sample}
	b, _ = parseUnabated("epl", body, now, now, true)
	if len(b.Quotes) != 0 {
		t.Fatal("unknown subtype accepted")
	}
}
