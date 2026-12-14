package feeds

// 4casters' exchange, not the delayed 4codds odds screen. REST seeds/heals
// the book; one authenticated websocket replaces complete side/line slices.
import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"net/url"
	"reflect"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
)

var fourLeagues = map[string][]string{"epl": {"PREMIER-LEAGUE"}, "ucl": {"CHAMPIONS-LEAGUE"}, "laliga": {"LA-LIGA"}, "nba": {"NBA", "NBA-PROPS"}, "nfl": {"NFL", "NFL-PROPS"}, "ncaab": {"NCAAB"}, "ncaaf": {"NCAAF", "NCAAF-PROPS"}}
var fourArrays = []string{"awayMoneylines", "homeMoneylines", "awaySpreads", "homeSpreads", "over", "under", "homeMoneylines1x2", "awayMoneylines1x2", "draw1x2"}

type fourKey struct {
	Game, Kind, Side string
	Line             float64
}
type fourSlice struct {
	Orders []any
	At     time.Time
}
type fourGame struct {
	Meta    Object
	League  string
	At      time.Time
	Version uint64
}
type fourCached struct {
	Signature string
	Fixture   domain.Fixture
	Quotes    []domain.Quote
	Expires   time.Time
}
type fourSport struct {
	mu           sync.Mutex
	LastSnapshot time.Time
	Generation   uint64
	Cache        map[string]fourCached
}
type FourcastersStatus struct {
	Connected   bool                 `json:"connected"`
	Messages    uint64               `json:"messages"`
	Reconnects  uint64               `json:"reconnects"`
	LastMessage time.Time            `json:"last_message"`
	Error       string               `json:"error,omitempty"`
	Snapshots   map[string]time.Time `json:"snapshots"`
	Games       int                  `json:"games"`
	Slices      int                  `json:"slices"`
}
type Fourcasters struct {
	HTTP
	APIKey string
	Sports []string
	// URLs are injectable for offline transport tests; defaults are fixed venues.
	APIURL, StreamURL string
	once              sync.Once
	mu                sync.RWMutex
	games             map[string]fourGame
	slices            map[fourKey]fourSlice
	states            map[string]*fourSport
	generation        uint64
	status            FourcastersStatus
	wg                sync.WaitGroup
}

func (*Fourcasters) Name() string { return "fourcasters" }
func (c *Fourcasters) PollInterval() time.Duration {
	if c.APIKey == "" {
		return 30 * time.Second
	}
	return 2 * time.Second
}
func (c *Fourcasters) Status() FourcastersStatus {
	c.mu.RLock()
	defer c.mu.RUnlock()
	out := c.status
	out.Games = len(c.games)
	out.Slices = len(c.slices)
	out.Snapshots = map[string]time.Time{}
	for k, v := range c.status.Snapshots {
		out.Snapshots[k] = v
	}
	return out
}
func (c *Fourcasters) Wait() { c.wg.Wait() }
func (c *Fourcasters) init() {
	c.once.Do(func() {
		c.games = map[string]fourGame{}
		c.slices = map[fourKey]fourSlice{}
		c.states = map[string]*fourSport{}
		c.status.Snapshots = map[string]time.Time{}
		for sport := range fourLeagues {
			c.states[sport] = &fourSport{Cache: map[string]fourCached{}}
		}
		if c.APIURL == "" {
			c.APIURL = "https://api.4casters.io"
		}
		if c.StreamURL == "" {
			c.StreamURL = "wss://streaming-api.4casters.io/price-stream"
		}
	})
}

// Explicit lifecycle keeps the shared stream under the server's cancellation
// and graceful-shutdown wait, rather than spawning a worker per sport.
func (c *Fourcasters) Start(ctx context.Context) {
	c.init()
	if c.APIKey == "" {
		return
	}
	c.wg.Add(1)
	go func() { defer c.wg.Done(); c.stream(ctx) }()
}
func (c *Fourcasters) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	c.init()
	state, ok := c.states[sport]
	if !ok {
		return domain.Batch{}, fmt.Errorf("unsupported 4casters sport")
	}
	if c.APIKey == "" {
		return domain.Batch{}, fmt.Errorf("4casters credential is not configured")
	}
	state.mu.Lock()
	defer state.mu.Unlock()
	c.mu.RLock()
	generation := c.generation
	c.mu.RUnlock()
	if state.LastSnapshot.IsZero() || time.Since(state.LastSnapshot) >= 120*time.Second || state.Generation != generation {
		for _, league := range fourLeagues[sport] {
			var body Object
			sent := time.Now().UTC()
			at, err := c.S.JSON(ctx, c.APIURL+"/exchange/v2/getOrderbook?league="+url.QueryEscape(league), map[string]string{"Authorization": c.APIKey}, "board", 0, &body)
			if err != nil {
				return domain.Batch{}, err
			}
			data := obj(body["data"])
			games, present := data["games"]
			if !present {
				return domain.Batch{}, fmt.Errorf("4casters snapshot missing games")
			}
			if games != nil {
				if _, ok := games.([]any); !ok {
					return domain.Batch{}, fmt.Errorf("4casters snapshot has invalid games")
				}
			}
			c.applySnapshot(league, arr(games), sent, at)
		}
		state.LastSnapshot = time.Now().UTC()
		state.Generation = generation
	}
	now := time.Now().UTC()
	b := domain.Batch{Venue: c.Name(), Sport: sport, At: now}
	// Copy only games whose own (or child props') versions moved. Reusing
	// unrelated game objects avoids the legacy league-wide invalidation problem.
	type work struct {
		id, sig string
		games   map[string]fourGame
		slices  map[fourKey]fourSlice
	}
	var jobs []work
	current := map[string]string{}
	c.mu.RLock()
	children := map[string][]string{}
	for id, g := range c.games {
		if str(g.Meta["parentGameID"]) != "" {
			children[str(g.Meta["parentGameID"])] = append(children[str(g.Meta["parentGameID"])], id)
		}
	}
	for id, g := range c.games {
		if g.League != fourLeagues[sport][0] || str(g.Meta["parentGameID"]) != "" {
			continue
		}
		ids := append([]string{id}, children[id]...)
		sort.Strings(ids)
		sig := fmt.Sprint(now.Unix() / 60)
		for _, i := range ids {
			sig += fmt.Sprintf("|%s:%d", i, c.games[i].Version)
		}
		current[id] = sig
		cached := state.Cache[id]
		if cached.Signature == sig && (cached.Expires.IsZero() || now.Before(cached.Expires)) {
			continue
		}
		job := work{id: id, sig: sig, games: map[string]fourGame{}, slices: map[fourKey]fourSlice{}}
		for _, i := range ids {
			job.games[i] = c.games[i]
		}
		jobs = append(jobs, job)
	}
	// Index each changed game's slices once, rather than scanning the full book
	// once per game. Child games belong to their root's cached build.
	owners := map[string]int{}
	for i, j := range jobs {
		for id := range j.games {
			owners[id] = i
		}
	}
	for k, s := range c.slices {
		if i, ok := owners[k.Game]; ok {
			jobs[i].slices[k] = s
		}
	}
	c.mu.RUnlock()
	for _, job := range jobs {
		f, quotes, ok := buildFourGame(sport, job.id, job.games, job.slices, now)
		if ok {
			var expires time.Time
			for _, slice := range job.slices {
				for _, raw := range slice.Orders {
					t := stamp(obj(raw)["expiry"])
					if t.After(now) && (expires.IsZero() || t.Before(expires)) {
						expires = t
					}
				}
			}
			state.Cache[job.id] = fourCached{job.sig, f, quotes, expires}
		} else {
			delete(state.Cache, job.id)
		}
	}
	for id, cached := range state.Cache {
		if _, ok := current[id]; !ok {
			delete(state.Cache, id)
			continue
		}
		if !eligible(cached.Fixture, now) {
			continue
		}
		b.Fixtures = append(b.Fixtures, cached.Fixture)
		b.Quotes = append(b.Quotes, cached.Quotes...)
	}
	return b, nil
}

func fourSliceKey(o Object, gid string) (fourKey, bool) {
	k := fourKey{Game: gid, Kind: str(o["type"])}
	switch k.Kind {
	case "moneyline1x2":
		side := str(o["side"])
		if side != "yes" && side != "no" {
			return k, false
		}
		k.Side = str(o["market"]) + "|" + side
	case "moneyline":
		k.Side = str(o["participantID"])
	case "spread":
		if o["spread"] == nil {
			return k, false
		}
		k.Side = str(o["participantID"])
		k.Line = num(o["spread"])
	case "total":
		if o["total"] == nil {
			return k, false
		}
		k.Side = lower(o["OU"])
		k.Line = num(o["total"])
		if k.Side != "over" && k.Side != "under" {
			return k, false
		}
	default:
		return k, false
	}
	return k, k.Game != "" && k.Side != "" && domain.Finite(k.Line)
}
func fourMeta(g Object) Object {
	m := Object{}
	for k, v := range g {
		m[k] = v
	}
	for _, k := range fourArrays {
		delete(m, k)
	}
	return m
}
func (c *Fourcasters) applySnapshot(league string, raw []any, sent, at time.Time) {
	c.init()
	fresh := map[fourKey][]any{}
	metas := map[string]Object{}
	for _, x := range raw {
		g := obj(x)
		id := str(g["id"])
		if id == "" {
			continue
		}
		metas[id] = fourMeta(g)
		for _, a := range fourArrays {
			for _, v := range arr(g[a]) {
				if k, ok := fourSliceKey(obj(v), id); ok {
					fresh[k] = append(fresh[k], v)
				}
			}
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.status.Snapshots[league] = at
	for id, g := range c.games {
		if g.League == league && metas[id] == nil && !g.At.After(sent) {
			delete(c.games, id)
			for k := range c.slices {
				if k.Game == id {
					delete(c.slices, k)
				}
			}
		}
	}
	for id, meta := range metas {
		g := c.games[id]
		if !g.At.After(sent) {
			g.Meta = meta
			g.At = at
		} else {
			// A startup stream delta may precede the first metadata snapshot.
			// Merge it over the snapshot instead of keeping incomplete metadata.
			for k, v := range g.Meta {
				meta[k] = v
			}
			g.Meta = meta
		}
		g.League = league
		g.Version++
		c.games[id] = g
	}
	for k, s := range c.slices {
		if metas[k.Game] != nil && !s.At.After(sent) && fresh[k] == nil {
			delete(c.slices, k)
		}
	}
	for k, orders := range fresh {
		if !c.slices[k].At.After(sent) {
			c.slices[k] = fourSlice{orders, at}
		}
	}
	// Bound pre-snapshot deltas for games never listed by a subscribed league.
	for k, s := range c.slices {
		if c.games[k.Game].Meta == nil && at.Sub(s.At) > 5*time.Minute {
			delete(c.slices, k)
		}
	}
}
func (c *Fourcasters) applyMessage(raw []byte, at time.Time) {
	var message []json.RawMessage
	if json.Unmarshal(raw, &message) != nil || len(message) != 2 {
		return
	}
	var kind string
	var payload Object
	if json.Unmarshal(message[0], &kind) != nil || json.Unmarshal(message[1], &payload) != nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.status.Messages++
	c.status.LastMessage = at
	switch kind {
	case "orderUpdate":
		k, ok := fourSliceKey(payload, str(payload["gameID"]))
		if !ok {
			return
		}
		g, known := c.games[k.Game]
		if !known && (len(c.slices) >= 100000 || len(c.games) >= 20000) {
			return
		}
		if _, exists := c.slices[k]; !exists && len(c.slices) >= 100000 {
			return
		}
		orders := arr(payload["sideOrders"])
		old := c.slices[k]
		if !reflect.DeepEqual(old.Orders, orders) {
			g.Version++
			c.games[k.Game] = g
		}
		// Empty sideOrders cancels the whole slice, not just one price level.
		c.slices[k] = fourSlice{orders, at}
	case "gameUpdate":
		id := str(payload["id"])
		g, known := c.games[id]
		if id == "" || !known && len(c.games) >= 20000 {
			return
		}
		meta := fourMeta(g.Meta)
		for k, v := range fourMeta(payload) {
			meta[k] = v
		}
		if payload["messageType"] == "marketClosed" {
			meta["isMarketOpen"] = false
		}
		g.Meta = meta
		g.At = at
		g.Version++
		c.games[id] = g
	}
}
func fourLadder(orders []any, now time.Time) []domain.Level {
	byPrice := map[float64]float64{}
	for _, x := range orders {
		o := obj(x)
		size := num(o["sumUntaken"])
		a := num(o["odds"])
		if boolean(o["mockOrder"]) || !domain.Finite(size) || size <= .005 || !domain.Finite(a) || math.Abs(a) < 100 {
			continue
		}
		if expiry := stamp(o["expiry"]); !expiry.IsZero() && !expiry.After(now) {
			continue
		}
		price := math.Round(american(a)*1e9) / 1e9
		byPrice[price] += size
	}
	prices := make([]float64, 0, len(byPrice))
	for p := range byPrice {
		prices = append(prices, p)
	}
	sort.Sort(sort.Reverse(sort.Float64Slice(prices)))
	var levels []domain.Level
	for _, p := range prices[:min(3, len(prices))] {
		levels = append(levels, domain.Level{Odds: p, Stake: math.Round(byPrice[p]*100) / 100})
	}
	return levels
}
func fourPair(a, b fourSlice, now time.Time) ([3]domain.Leg, time.Time) {
	var legs [3]domain.Leg
	var observed time.Time
	for i, s := range []fourSlice{a, b} {
		legs[i].Levels = fourLadder(s.Orders, now)
		if len(legs[i].Levels) > 0 {
			legs[i].Odds = legs[i].Levels[0].Odds
			legs[i].Ask = 1 / legs[i].Odds
			legs[i].DepthAt = s.At
			if observed.IsZero() || s.At.Before(observed) {
				observed = s.At
			}
		}
	}
	if legs[1].Ask > 0 {
		legs[0].Bid = 1 - legs[1].Ask
	}
	if legs[0].Ask > 0 {
		legs[1].Bid = 1 - legs[0].Ask
	}
	return legs, observed
}

var fourPropName = regexp.MustCompile(`^(.+?)\s*\(([^()]*)\)\s*$`)

func buildFourGame(sport, id string, games map[string]fourGame, slices map[fourKey]fourSlice, now time.Time) (domain.Fixture, []domain.Quote, bool) {
	g := games[id].Meta
	closed := func(m Object) bool { return boolean(m["live"]) || boolean(m["ended"]) || m["isMarketOpen"] == false }
	if closed(g) {
		return domain.Fixture{}, nil, false
	}
	var home, away Object
	for _, x := range arr(g["participants"]) {
		p := obj(x)
		if p["homeAway"] == "home" {
			home = p
		}
		if p["homeAway"] == "away" {
			away = p
		}
	}
	f, ok := fixture(sport, id, str(home["longName"]), str(away["longName"]), stamp(g["start"]))
	if !ok || !eligible(f, now) {
		return f, nil, false
	}
	hid, aid := str(home["id"]), str(away["id"])
	if hid == "" || aid == "" || hid == aid {
		return f, nil, false
	}
	read := func(gid, kind, side string, line float64) fourSlice { return slices[fourKey{gid, kind, side, line}] }
	var qs []domain.Quote
	legs, at := fourPair(read(id, "moneyline", hid, 0), read(id, "moneyline", aid, 0), now)
	if identity.Resolve(sport, str(home["longName"])) != f.TeamA {
		legs = [3]domain.Leg{legs[1], legs[0]}
	}
	legs[0].Label = f.NameA
	legs[1].Label = f.NameB
	q := domain.Quote{Fixture: f.ID, Market: "match_winner", Legs: legs, EVEligible: true, Observed: at}
	if domain.IsSoccer(sport) {
		sels := []auSelection{}
		for _, pair := range [][2]string{{hid, str(home["longName"])}, {aid, str(away["longName"])}, {"draw", "Draw"}} {
			ls, read := fourPair(read(id, "moneyline1x2", pair[0]+"|yes", 0), read(id, "moneyline1x2", pair[0]+"|no", 0), now)
			if !read.IsZero() {
				if at.IsZero() || read.Before(at) {
					at = read
				}
				sels = append(sels, auSelection{Label: pair[1], Leg: ls[0]})
			}
		}
		qs = append(qs, eplResult(f, sport+"_result", sels, at)...)
	} else if pairOK(q) {
		qs = append(qs, q)
	}
	lines := map[float64]bool{}
	for k := range slices {
		if k.Game == id && k.Kind == "spread" {
			if k.Side == hid {
				lines[k.Line] = true
			}
			if k.Side == aid {
				lines[-k.Line] = true
			}
		}
	}
	for line := range lines {
		ls, at := fourPair(read(id, "spread", hid, line), read(id, "spread", aid, -line), now)
		if q, ok := spread(f, sport+"_line", str(home["longName"]), line, ls[0], ls[1], at); ok && pairOK(q) {
			qs = append(qs, q)
		}
	}
	addTotals := func(gid, key, who string) {
		ls := map[float64]bool{}
		for k := range slices {
			if k.Game == gid && k.Kind == "total" {
				ls[k.Line] = true
			}
		}
		for line := range ls {
			legs, at := fourPair(read(gid, "total", "over", line), read(gid, "total", "under", line), now)
			q := total(f, key, who, line, legs[0], legs[1], at)
			if pairOK(q) {
				qs = append(qs, q)
			}
		}
	}
	totalKey := sport + "_total_points"
	if domain.IsSoccer(sport) {
		totalKey = sport + "_total_goals"
	}
	addTotals(id, totalKey, "")
	for cid, cg := range games {
		if str(cg.Meta["parentGameID"]) != id || closed(cg.Meta) {
			continue
		}
		hit := fourPropName.FindStringSubmatch(str(cg.Meta["eventName"]))
		if hit == nil {
			continue
		}
		stat := strings.ToLower(strings.TrimSpace(hit[2]))
		if strings.HasPrefix(stat, "total ") {
			stat = strings.TrimPrefix(stat, "total ")
		}
		key := ""
		for name, suffix := range statRules.Fourcasters[sport] {
			if strings.EqualFold(name, stat) {
				key = suffix
				break
			}
		}
		if key == "" {
			continue
		}
		who := identity.Player(hit[1])
		if key == "team_total_points" {
			who = identity.Resolve(sport, hit[1])
			if who != f.TeamA && who != f.TeamB {
				continue
			}
		}
		if who != "" {
			addTotals(cid, sport+"_"+key, who)
		}
	}
	sort.Slice(qs, func(i, j int) bool { return qs[i].Identity() < qs[j].Identity() })
	return f, qs, true
}

func (c *Fourcasters) stream(ctx context.Context) {
	backoff := time.Second
	for ctx.Err() == nil {
		started := time.Now()
		err := c.connect(ctx)
		c.mu.Lock()
		c.status.Connected = false
		c.generation++
		if err != nil && ctx.Err() == nil {
			c.status.Error = "4casters stream disconnected; REST snapshots continue"
		}
		c.mu.Unlock()
		if ctx.Err() != nil {
			return
		}
		if time.Since(started) > time.Minute {
			backoff = time.Second
		}
		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		backoff = min(time.Minute, backoff*2)
	}
}
func (c *Fourcasters) connect(ctx context.Context) error {
	conn, response, err := websocket.Dial(ctx, c.StreamURL, &websocket.DialOptions{HTTPHeader: http.Header{"Authorization": []string{c.APIKey}}})
	if response != nil && response.Body != nil {
		_ = response.Body.Close()
	}
	if err != nil {
		return fmt.Errorf("4casters websocket handshake failed")
	}
	defer conn.CloseNow()
	conn.SetReadLimit(16 << 20)
	var leagues []string
	sports := c.Sports
	if len(sports) == 0 {
		sports = domain.Sports
	}
	for _, sport := range sports {
		leagues = append(leagues, fourLeagues[sport]...)
	}
	raw, _ := json.Marshal(Object{"type": "subscribe", "gameIDs": []string{}, "leagueIDs": leagues, "sportIDs": []string{}, "replace": true})
	if err = conn.Write(ctx, websocket.MessageText, raw); err != nil {
		return err
	}
	c.mu.Lock()
	c.status.Connected = true
	c.status.Error = ""
	c.status.Reconnects++
	c.generation++
	c.mu.Unlock()
	child, cancel := context.WithCancel(ctx)
	defer cancel()
	var pingWG sync.WaitGroup
	pingWG.Add(1)
	go func() {
		defer pingWG.Done()
		timer := time.NewTicker(10 * time.Second)
		defer timer.Stop()
		for {
			select {
			case <-child.Done():
				return
			case <-timer.C:
				pingCtx, stop := context.WithTimeout(child, 25*time.Second)
				err := conn.Ping(pingCtx)
				stop()
				if err != nil {
					cancel()
					return
				}
			}
		}
	}()
	defer func() { cancel(); pingWG.Wait() }()
	for {
		_, raw, err := conn.Read(child)
		if err != nil {
			return err
		}
		c.applyMessage(raw, time.Now().UTC())
	}
}
