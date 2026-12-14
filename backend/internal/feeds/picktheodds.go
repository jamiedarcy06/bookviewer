package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/ptoauth"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"strings"
	"sync"
	"time"
)

type PTOStatus struct {
	CatalogAt          time.Time     `json:"catalog_at"`
	LastMessage        time.Time     `json:"last_message"`
	Selected           []PTOSelected `json:"selected"`
	EligibleGames      int           `json:"eligible_games"`
	DeferredGames      int           `json:"deferred_games"`
	Subscriptions      int           `json:"subscriptions"`
	ReadySubscriptions int           `json:"ready_subscriptions"`
	Sockets            int           `json:"sockets"`
	Books              int           `json:"books"`
	Players            int           `json:"players"`
	Frames             uint64        `json:"frames"`
	Resyncs            uint64        `json:"resyncs"`
	Suspect            int           `json:"suspect_rows"`
	Unresolved         []string      `json:"unresolved,omitempty"`
	Error              string        `json:"error,omitempty"`
	Stopped            bool          `json:"stopped"`
	QueryFailures      int           `json:"query_failures,omitempty"` // consecutive unanswered queries
	RetryAt            time.Time     `json:"retry_at,omitzero"`
	TicketExpires      time.Time     `json:"ticket_expires"`
	TicketRenewals     int           `json:"ticket_renewals"`
	// Rotation (picktheodds_rotation.go): topics pinned to the soonest games,
	// rotating through the rest, the rotation pool, and parked books still
	// offered from topics rotated out.
	Pinned   int `json:"pinned_topics"`
	Rotating int `json:"rotating_topics"`
	Pool     int `json:"rotation_pool"`
	Parked   int `json:"parked_topics"`
}

// ptoParked is a topic rotated out: its last book and the last moment its
// socket was live, which every quote built from it carries as Observed.
type ptoParked struct {
	sub   ptoauth.Subscription
	topic ptoTopic
	at    time.Time
}
type PTOSelected struct {
	ID         string    `json:"id"`
	Sport      string    `json:"sport"`
	Match      string    `json:"match"`
	Start      time.Time `json:"start"`
	Volume     float64   `json:"kalshi_moneyline_volume"`
	Categories int       `json:"categories"`
}
type PickTheOdds struct {
	Session      *ptoauth.Session
	Sports       []string
	Direct       map[string]bool
	Volume       func(string, string, string, time.Time) float64
	PlayerNames  func(domain.Fixture) []string
	mu           sync.Mutex
	books        map[string]PTOBook
	games        map[string]ptoGame
	selected     map[string]ptoGame
	players      map[string]string
	requested    map[string]bool
	lastSent     map[string]string
	lastFixtures map[string]domain.Fixture
	badByGame    map[string]int
	topics       map[string]*ptoTopic
	parked       map[string]ptoParked
	rotation     *ptoRotation
	plans        [3][]ptoauth.Subscription
	connected    [3]bool
	alive        [3]time.Time
	socketErrors [3]string
	ended        [3]time.Time // when each slot's last socket ended
	queryError   string       // last unanswered catalog/player query, cleared on success
	status       PTOStatus
	wg           sync.WaitGroup
	cancel       context.CancelFunc
}

func (*PickTheOdds) Name() string                { return "picktheodds" }
func (*PickTheOdds) PollInterval() time.Duration { return 3 * time.Second }

// Prepare loads a fresh signed catalog before registering new book identities.
// No credentials, captured account tokens or runtime state enter the journal.
func (c *PickTheOdds) Prepare(ctx context.Context) error {
	c.books = map[string]PTOBook{}
	c.games = map[string]ptoGame{}
	c.selected = map[string]ptoGame{}
	c.players = map[string]string{}
	c.requested = map[string]bool{}
	c.topics = map[string]*ptoTopic{}
	c.parked = map[string]ptoParked{}
	c.rotation = newPTORotation()
	c.lastSent = map[string]string{}
	c.lastFixtures = map[string]domain.Fixture{}
	c.badByGame = map[string]int{}
	d, err := c.Session.Query(ctx, "PTOBooks", `query PTOBooks {constants {betSites {id name enumValue active}}}`, map[string]any{})
	if err != nil {
		return err
	}
	// enumValue needs its wire name explicitly; named alias avoids guessing IDs.
	var catalog struct {
		Sites []struct {
			Name   string `json:"name"`
			Enum   string `json:"enumValue"`
			Active bool   `json:"active"`
		} `json:"betSites"`
	}
	if err = json.Unmarshal(d["constants"], &catalog); err != nil {
		return err
	}
	for _, b := range catalog.Sites {
		if !b.Active || b.Enum == "" {
			continue
		}
		id := ptoBookID(b.Enum)
		if id == "sxbet" || domain.Removed(id) || domain.Removed(b.Name) {
			continue
		} // Removed entirely at the user's request.
		if c.Direct[id] {
			continue
		}
		c.books[b.Enum] = PTOBook{ID: id, Name: ptoBookName(id, b.Name), Site: b.Enum, Bettable: ptoBettable(id)}
	}
	if len(c.books) == 0 {
		return errors.New("PickTheOdds catalog contains no additional active books")
	}
	return c.discover(ctx)
}
func (c *PickTheOdds) Books() []PTOBook {
	c.mu.Lock()
	defer c.mu.Unlock()
	seen := map[string]bool{}
	var out []PTOBook
	for _, b := range c.books {
		if !seen[b.ID] {
			out = append(out, b)
			seen[b.ID] = true
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}
func (c *PickTheOdds) discover(ctx context.Context) error {
	now := time.Now().UTC()
	request := map[string]any{"afterDateTime": now.Unix(), "beforeDateTime": now.Add(domain.Horizon("nba")).Unix(), "orderBy": "ASC", "take": 100}
	query := `query PTOGames($r:InputGameRequestType) {nba:games(league:NBA,request:$r) {... on BasketballGameType {id startDateTime isCompleted isCancelled awayTeam {id name city} homeTeam {id name city}}} nfl:games(league:NFL,request:$r) {... on FootballGameType {id startDateTime isCompleted isCancelled awayTeam {id name city} homeTeam {id name city}}}}`
	d, err := c.Session.Query(ctx, "PTOGames", query, map[string]any{"r": request})
	if err != nil {
		return err
	}
	for _, soccer := range c.Sports {
		if !domain.IsSoccer(soccer) || ptoLeague(soccer) == "" {
			continue
		}
		er := map[string]any{"afterDateTime": now.Unix(), "beforeDateTime": now.Add(domain.Horizon("epl")).Unix(), "orderBy": "ASC", "take": 100}
		ed, e := c.Session.Query(ctx, "PTOSoccerGames", `query PTOSoccerGames($r:InputGameRequestType,$league:LeagueEnum!){games(league:$league,request:$r){... on SoccerGameType{id startDateTime isCompleted isCancelled awayTeam{id name city} homeTeam{id name city}}}}`, map[string]any{"r": er, "league": ptoLeague(soccer)})
		if e != nil {
			return e
		}
		d[soccer] = ed["games"]
	}
	var candidates []ptoGame
	unresolved := []string{}
	for _, sport := range c.Sports {
		if sport != "nba" && sport != "nfl" && !(domain.IsSoccer(sport) && ptoLeague(sport) != "") {
			continue
		}
		var games []ptoGame
		if err = json.Unmarshal(d[sport], &games); err != nil {
			return err
		}
		if len(games) >= 100 {
			return errors.New("PickTheOdds fixture list may be truncated")
		}
		for _, g := range games {
			g.Sport = sport
			if g.normalize(now) {
				candidates = append(candidates, g)
			} else if !g.Completed && !g.Cancelled && g.Start > now.Unix() && g.Start <= now.Add(domain.Horizon(sport)).Unix() {
				unresolved = append(unresolved, g.Away.City+" "+g.Away.Name+" @ "+g.Home.City+" "+g.Home.Name)
			}
		}
	}
	// Ask for actually priced categories, not every possible enum.
	for begin := 0; begin < len(candidates); begin += 10 {
		end := begin + 10
		if end > len(candidates) {
			end = len(candidates)
		}
		defs, fields := []string{}, []string{}
		vars := map[string]any{}
		for i := begin; i < end; i++ {
			k := fmt.Sprintf("g%d", i-begin)
			defs = append(defs, "$"+k+":Guid!")
			fields = append(fields, fmt.Sprintf("%s:betCacheCategories(league:%s,gameId:$%s)", k, ptoLeague(candidates[i].Sport), k))
			vars[k] = candidates[i].ID
		}
		d, err = c.Session.Query(ctx, "PTOCategories", "query PTOCategories("+strings.Join(defs, ",")+"){"+strings.Join(fields, " ")+"}", vars)
		if err != nil {
			return err
		}
		for i := begin; i < end; i++ {
			var cats []string
			if err = json.Unmarshal(d[fmt.Sprintf("g%d", i-begin)], &cats); err != nil {
				return err
			}
			seen := map[string]bool{}
			for _, cat := range cats {
				if ptoCategory(candidates[i].Sport, cat) == "" {
					// Priced by PTO's books but never subscribed: the 120-topic
					// budget (docs/picktheodds.txt) holds only the mapped set.
					// Listed on /mappings so the gap is visible.
					noteUnmapped("picktheodds", candidates[i].Sport, cat, "")
					continue
				}
				if !seen[cat] {
					candidates[i].Categories = append(candidates[i].Categories, cat)
					seen[cat] = true
				}
			}
			sort.Strings(candidates[i].Categories)
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.games = map[string]ptoGame{}
	for _, g := range candidates {
		c.games[g.ID] = g
	}
	c.status.CatalogAt = now
	c.status.Unresolved = unresolved
	return nil
}
func (c *PickTheOdds) replan() [3][]ptoauth.Subscription {
	c.mu.Lock()
	defer c.mu.Unlock()
	var candidates []ptoGame
	for _, g := range c.games {
		if c.Volume != nil {
			g.Volume = c.Volume(g.Sport, g.Fixture.TeamA, g.Fixture.TeamB, g.Fixture.Start)
		}
		candidates = append(candidates, g)
	}
	now := time.Now().UTC()
	if c.rotation == nil {
		c.rotation = newPTORotation()
	}
	if c.parked == nil {
		c.parked = map[string]ptoParked{}
	}
	chosen, pinned, rotating, pool := selectPTOLeaguesRotating(candidates, now, c.rotation)
	c.status.Pinned, c.status.Rotating, c.status.Pool = pinned, rotating, pool
	c.selected = map[string]ptoGame{}
	c.status.Selected = nil
	for _, g := range chosen {
		c.selected[g.ID] = g
		c.status.Selected = append(c.status.Selected, PTOSelected{g.ID, g.Sport, g.Fixture.NameA + " v " + g.Fixture.NameB, g.Fixture.Start, g.Volume, len(g.Categories)})
	}
	slotOf := map[string]int{}
	subOf := map[string]ptoauth.Subscription{}
	for i, slot := range c.plans {
		for _, s := range slot {
			slotOf[s.Key()] = i
			subOf[s.Key()] = s
		}
	}
	c.plans = packPTO(chosen, c.plans)
	wanted := map[string]bool{}
	for _, slot := range c.plans {
		for _, s := range slot {
			wanted[s.Key()] = true
		}
	}
	for key, t := range c.topics {
		if !wanted[key] {
			// Rotated out: park the book while its socket was still live, so
			// its prices age out rather than vanish.
			if i, ok := slotOf[key]; ok && t.Ready && c.connected[i] && now.Sub(c.alive[i]) <= 45*time.Second {
				c.parked[key] = ptoParked{sub: subOf[key], topic: *t, at: c.alive[i]}
			}
			delete(c.topics, key)
		}
	}
	for key, p := range c.parked {
		g, ok := c.games[p.sub.Game]
		if now.Sub(p.at) > ptoParkRetain || !ok || !eligible(g.Fixture, now) {
			delete(c.parked, key)
			continue
		}
		// A parked game still delivers (Fetch); its frames are dropped unless
		// selected, and it has no live topic to receive any.
		if _, sel := c.selected[g.ID]; !sel {
			c.selected[g.ID] = g
		}
	}
	c.status.Parked = len(c.parked)
	for id := range c.badByGame {
		if _, ok := c.selected[id]; !ok {
			delete(c.badByGame, id)
		}
	}
	c.status.EligibleGames = 0
	for _, g := range candidates {
		if eligible(g.Fixture, time.Now()) {
			c.status.EligibleGames++
		}
	}
	c.status.DeferredGames = c.status.EligibleGames - len(chosen)
	c.status.Subscriptions = len(wanted)
	return c.plans
}
func sendPTOPlan(ch chan []ptoauth.Subscription, plan []ptoauth.Subscription) {
	copyPlan := append([]ptoauth.Subscription{}, plan...)
	select {
	case ch <- copyPlan:
	default:
		select {
		case <-ch:
		default:
		}
		ch <- copyPlan
	}
}
func (c *PickTheOdds) Start(parent context.Context) {
	ctx, cancel := context.WithCancel(parent)
	c.cancel = cancel
	channels := [3]chan []ptoauth.Subscription{make(chan []ptoauth.Subscription, 1), make(chan []ptoauth.Subscription, 1), make(chan []ptoauth.Subscription, 1)}
	plans := c.replan()
	for i := range channels {
		sendPTOPlan(channels[i], plans[i])
	}
	for slot := 0; slot < 3; slot++ {
		c.wg.Add(1)
		go c.worker(ctx, slot, channels[slot])
	}
	c.wg.Add(1)
	go func() {
		defer c.wg.Done()
		tick := time.NewTicker(2 * time.Second)
		defer tick.Stop()
		nextCatalog := time.Now().Add(2 * time.Minute)
		var retryAt time.Time
		failures := 0
		for {
			select {
			case <-ctx.Done():
				return
			case <-tick.C:
				now := time.Now()
				if !now.Before(retryAt) {
					err := c.refresh(ctx, &nextCatalog)
					var transient *ptoauth.Transient
					switch {
					case err == nil:
						if failures > 0 {
							slog.Info("PickTheOdds queries recovered", "failures", failures)
							failures, retryAt = 0, time.Time{}
							c.queryOutcome(nil, 0, time.Time{})
						}
					case errors.As(err, &transient):
						// No answer at all: keep the sockets streaming on the last
						// catalog and try again later, backing off.
						failures++
						retryAt = now.Add(ptoRetryDelay(failures))
						slog.Warn("PickTheOdds query got no response; will retry", "error", err, "failures", failures, "retry_at", retryAt)
						c.queryOutcome(err, failures, retryAt)
					default:
						c.fail(err)
						return
					}
				}
				plans := c.replan()
				for i := range channels {
					sendPTOPlan(channels[i], plans[i])
				}
			}
		}
	}()
}

// refresh runs the catalog (when due) and player lookups. nextCatalog moves
// only once a catalog read succeeds, so a failed one is retried first.
func (c *PickTheOdds) refresh(ctx context.Context, nextCatalog *time.Time) error {
	if time.Now().After(*nextCatalog) {
		if err := c.discover(ctx); err != nil {
			return err
		}
		*nextCatalog = time.Now().Add(2 * time.Minute)
	}
	return c.loadPlayers(ctx)
}

// ptoRetryDelay is the wait after the n-th consecutive unanswered query:
// 30s, 1m, 2m, 4m, 8m, then every 10m.
func ptoRetryDelay(n int) time.Duration {
	d := 30 * time.Second
	for i := 1; i < n && d < 10*time.Minute; i++ {
		d *= 2
	}
	if d > 10*time.Minute {
		d = 10 * time.Minute
	}
	return d
}

// ptoCapDelay is a slot's wait after its n-th consecutive connection-cap
// refusal: 2m, 4m, 8m, then every 15m. Each attempt costs one socket open of
// the 12-per-15-min budget, so this never comes near it.
func ptoCapDelay(n int) time.Duration {
	d := 2 * time.Minute
	for i := 1; i < n && d < 15*time.Minute; i++ {
		d *= 2
	}
	if d > 15*time.Minute {
		d = 15 * time.Minute
	}
	return d
}

func (c *PickTheOdds) queryOutcome(err error, failures int, retryAt time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.queryError = ""
	if err != nil {
		c.queryError = err.Error()
	}
	c.status.QueryFailures = failures
	c.status.RetryAt = retryAt
}

func (c *PickTheOdds) fail(err error) {
	slog.Error("PickTheOdds stopped", "error", err)
	c.mu.Lock()
	c.status.Error = err.Error()
	c.status.Stopped = true
	c.topics = map[string]*ptoTopic{}
	c.mu.Unlock()
	if c.cancel != nil {
		c.cancel()
	}
}
func (c *PickTheOdds) worker(ctx context.Context, slot int, plans chan []ptoauth.Subscription) {
	defer c.wg.Done()
	// No connections for entirely unused slots. Keep established slots alive
	// when temporarily empty, avoiding reconnect churn and device caps.
	for {
		select {
		case <-ctx.Done():
			return
		case plan := <-plans:
			if len(plan) == 0 {
				continue
			}
			sendPTOPlan(plans, plan)
		}
		break
	}
	capWaits := 0
	for ctx.Err() == nil {
		acked := false
		err := c.Session.Stream(ctx, plans, func(s ptoauth.Subscription, raw json.RawMessage) bool {
			c.mu.Lock()
			defer c.mu.Unlock()
			if _, ok := c.selected[s.Game]; !ok {
				return false
			}
			t := c.topics[s.Key()]
			if t == nil {
				t = &ptoTopic{}
				c.topics[s.Key()] = t
			}
			if err := t.apply(raw, time.Now().UTC()); err != nil {
				delete(c.topics, s.Key())
				c.status.Resyncs++
				return true
			}
			c.status.Frames++
			return false
		}, func() {
			acked = true
			c.mu.Lock()
			c.socketAlive(slot, time.Now().UTC())
			c.mu.Unlock()
		})
		endedAt := time.Now()
		c.mu.Lock()
		c.connected[slot] = false
		c.ended[slot] = endedAt
		for _, s := range c.plans[slot] {
			delete(c.topics, s.Key())
		}
		c.mu.Unlock()
		if ctx.Err() != nil {
			return
		}
		var rejected *ptoauth.Rejected
		if errors.As(err, &rejected) {
			c.fail(err)
			return
		}
		if acked {
			capWaits = 0
		}
		// Slots reconnect staggered: when PTO drops every socket at once, three
		// simultaneous reconnects are what met the device cap (2026-11-15).
		delay := 30*time.Second + time.Duration(slot)*10*time.Second
		var wait *ptoauth.Wait
		if errors.As(err, &wait) {
			// Device cap / own open budget: only this slot backs off; the
			// others keep streaming. Dead sockets PTO still counts age out.
			capWaits++
			delay = ptoCapDelay(capWaits) + time.Duration(slot)*10*time.Second
			if wait.RetryAfter > delay {
				delay = wait.RetryAfter
			}
		}
		// A lone established socket ending (the others still up) is PTO
		// recycling it: ~hourly per socket, 2026-11-19..21, never two at once
		// bar the 11-20 09:08 outage. Reconnect in seconds -- 1 dead + 2 live
		// + 1 new is inside the device cap -- instead of losing the slot's
		// games for 30-50s each time. If another slot drops meanwhile it is a
		// mass drop after all and the staggered delay applies.
		quick := wait == nil && acked && !c.otherEnded(slot, endedAt.Add(-ptoMassDropWindow))
		retryIn := delay
		if quick {
			retryIn = ptoQuickReconnect
		}
		slog.Warn("PickTheOdds socket ended; reconnecting", "slot", slot, "error", err, "retry_in", retryIn)
		c.mu.Lock()
		c.socketErrors[slot] = err.Error()
		plan := append([]ptoauth.Subscription{}, c.plans[slot]...)
		c.mu.Unlock()
		if !bestSleep(ctx, retryIn) {
			return
		}
		if quick && c.otherEnded(slot, endedAt.Add(-ptoMassDropWindow)) {
			slog.Warn("PickTheOdds another socket also ended; staggering reconnect", "slot", slot, "retry_in", delay-retryIn)
			if !bestSleep(ctx, delay-retryIn) {
				return
			}
		}
		sendPTOPlan(plans, plan)
	}
}
func (c *PickTheOdds) loadPlayers(ctx context.Context) error {
	pending := map[string][]string{}
	queued := map[string]bool{}
	c.mu.Lock()
	for key, t := range c.topics {
		sport := strings.ToLower(strings.SplitN(key, ":", 2)[0])
		if sport == "english_premier" {
			sport = "epl"
		} else if sport == "eufa_champions" {
			sport = "ucl"
		}
		for _, m := range t.Rows {
			for _, cond := range m.Conditions {
				id := ptoScalar(cond.Player)
				// Marked requested only once its lookup succeeds (below), so an
				// unanswered lookup is retried rather than the player dropped.
				if id != "" && !c.requested[sport+":"+id] && !queued[sport+":"+id] {
					pending[sport] = append(pending[sport], id)
					queued[sport+":"+id] = true
				}
			}
		}
	}
	c.mu.Unlock()
	for sport, ids := range pending {
		for begin := 0; begin < len(ids); begin += 100 {
			end := begin + 100
			if end > len(ids) {
				end = len(ids)
			}
			var ints []int64
			for _, id := range ids[begin:end] {
				var n int64
				if _, err := fmt.Sscan(id, &n); err != nil || n <= 0 {
					return errors.New("PickTheOdds invalid player ID")
				}
				ints = append(ints, n)
			}
			d, err := c.Session.Query(ctx, "PTOPlayers", `query PTOPlayers($ids:[UInt]!,$league:LeagueEnum!) {players(ids:$ids,league:$league) {id name firstName lastName duplicatePlayerIdWarning}}`, map[string]any{"ids": ints, "league": ptoLeague(sport)})
			if err != nil {
				return err
			}
			var players []struct {
				ID                        json.RawMessage
				Name, FirstName, LastName string
				Duplicate                 json.RawMessage `json:"duplicatePlayerIdWarning"`
			}
			if err = json.Unmarshal(d["players"], &players); err != nil {
				return err
			}
			c.mu.Lock()
			for _, id := range ids[begin:end] {
				c.requested[sport+":"+id] = true
			}
			for _, p := range players {
				if v := ptoScalar(p.Duplicate); v != "" && v != "false" && v != "0" {
					continue
				}
				name := strings.TrimSpace(p.FirstName + " " + p.LastName)
				if name == "" {
					name = p.Name
				}
				key := ptoPlayerKey(name)
				if key != "" {
					c.players[sport+":"+ptoScalar(p.ID)] = key
				}
			}
			c.mu.Unlock()
		}
	}
	return nil
}
func (c *PickTheOdds) Status() PTOStatus {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.status
	s.Error = c.currentError()
	s.TicketExpires, s.TicketRenewals = c.Session.TicketStatus()
	s.Selected = append([]PTOSelected{}, s.Selected...)
	s.Unresolved = append([]string{}, s.Unresolved...)
	s.Books = len(c.books)
	s.Players = len(c.players)
	s.Sockets = 0
	s.ReadySubscriptions = 0
	for i, yes := range c.connected {
		if yes && time.Since(c.alive[i]) < 45*time.Second {
			s.Sockets++
		}
	}
	for _, t := range c.topics {
		if t.Ready {
			s.ReadySubscriptions++
		}
	}
	return s
}

// Called with mu held. A recovered socket clears only its own error: another
// socket may still be down, and terminal catalog/auth failures must survive.
func (c *PickTheOdds) socketAlive(slot int, at time.Time) {
	c.connected[slot] = true
	c.socketErrors[slot] = ""
	c.alive[slot] = at
	c.status.LastMessage = at
}

const (
	ptoQuickReconnect = 5 * time.Second
	ptoMassDropWindow = 15 * time.Second
	// A slot down for less than this is a reconnect hand-off, not an outage:
	// its error is kept for the log but not reported as the feed's error.
	ptoReportDownAfter = 20 * time.Second
)

// Whether any slot other than this one had a socket end after since.
func (c *PickTheOdds) otherEnded(slot int, since time.Time) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	for i, t := range c.ended {
		if i != slot && t.After(since) {
			return true
		}
	}
	return false
}

func (c *PickTheOdds) currentError() string {
	if c.status.Error != "" {
		return c.status.Error
	}
	if c.queryError != "" {
		return c.queryError
	}
	for i, err := range c.socketErrors {
		if err != "" && time.Since(c.ended[i]) >= ptoReportDownAfter {
			return err
		}
	}
	return ""
}
func (c *PickTheOdds) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	b := domain.Batch{Venue: c.Name(), Sport: sport, At: time.Now().UTC(), BookQuotes: map[string][]domain.Quote{}, Partial: true}
	for _, book := range c.books {
		b.BookQuotes[book.ID] = nil
	}
	if err := c.currentError(); err != "" {
		b.Warnings = append(b.Warnings, err)
	}
	for _, name := range c.status.Unresolved {
		b.Warnings = append(b.Warnings, "unresolved PTO fixture: "+name)
	}
	players := map[string]string{}
	for key, name := range c.players {
		if strings.HasPrefix(key, sport+":") {
			players[strings.TrimPrefix(key, sport+":")] = name
		}
	}
	for id, f := range c.lastFixtures {
		if f.Sport != sport {
			continue
		}
		if _, ok := c.selected[id]; !ok {
			b.Fixtures = append(b.Fixtures, f)
			b.CompleteFixtures = append(b.CompleteFixtures, id)
			delete(c.lastFixtures, id)
			delete(c.lastSent, id)
		}
	}
	// Each game's merged quotes, per book in topic order; laid out once at the
	// end (below) instead of appended into two growing slices per quote.
	type gameQuotes struct {
		order  map[string][]string
		merged map[string]map[string]domain.Quote
	}
	var games []gameQuotes
	for _, g := range c.selected {
		if g.Sport != sport || !eligible(g.Fixture, b.At) {
			continue
		}
		gamePlayers := players
		known := []string{}
		if c.PlayerNames != nil {
			known = c.PlayerNames(g.Fixture)
			gamePlayers = ptoMatchPlayers(players, known)
		}
		// Quote reconstruction and engine delivery run only when this game's
		// inputs change. A minute keyframe refreshes unchanged live prices.
		sig := fmt.Sprintf("%d:%d:%d:%s", g.Start, len(c.players), b.At.Unix()/60, strings.Join(known, ","))
		for slot, subs := range c.plans {
			fresh := c.connected[slot] && b.At.Sub(c.alive[slot]) <= 45*time.Second
			for _, s := range subs {
				if s.Game == g.ID {
					sig += fmt.Sprintf("|%s:%t", s.Category, fresh)
					if t := c.topics[s.Key()]; t != nil {
						sig += t.Epoch + ":" + t.Version
					}
				}
			}
		}
		// Parked books (rotated-out topics) not superseded by a live one.
		var parked []ptoParked
		for key, p := range c.parked {
			if p.sub.Game != g.ID || b.At.Sub(p.at) > ptoParkRetain || c.liveReady(key, b.At) {
				continue
			}
			parked = append(parked, p)
		}
		sort.Slice(parked, func(i, j int) bool { return parked[i].sub.Category < parked[j].sub.Category })
		for _, p := range parked {
			sig += fmt.Sprintf("|P%s:%s:%s:%d", p.sub.Category, p.topic.Epoch, p.topic.Version, p.at.UnixNano())
		}
		if c.lastSent[g.ID] == sig {
			continue
		}
		c.lastSent[g.ID] = sig
		c.lastFixtures[g.ID] = g.Fixture
		b.Fixtures = append(b.Fixtures, g.Fixture)
		b.CompleteFixtures = append(b.CompleteFixtures, g.ID)
		gameBad := 0
		// Two topics can price the same book's market; merge them leg by leg,
		// newest price first, rather than letting the later topic overwrite.
		merged := map[string]map[string]domain.Quote{}
		order := map[string][]string{}
		for slot, subscriptions := range c.plans {
			if !c.connected[slot] || b.At.Sub(c.alive[slot]) > 45*time.Second {
				continue
			}
			for _, s := range subscriptions {
				if s.Game != g.ID {
					continue
				}
				t := c.topics[s.Key()]
				if t == nil || !t.Ready {
					continue
				}
				qs, bad := parsePTOTopic(g, s.Category, *t, gamePlayers, c.books)
				gameBad += bad
				for book, rows := range qs {
					if merged[book] == nil {
						merged[book] = map[string]domain.Quote{}
					}
					for _, q := range rows {
						q.Observed = c.alive[slot]
						key := q.Identity()
						if old, ok := merged[book][key]; ok {
							q = mergePTOQuote(old, q)
						} else {
							order[book] = append(order[book], key)
						}
						merged[book][key] = q
					}
				}
			}
		}
		for _, p := range parked {
			qs, bad := parsePTOTopic(g, p.sub.Category, p.topic, gamePlayers, c.books)
			gameBad += bad
			for book, rows := range qs {
				if merged[book] == nil {
					merged[book] = map[string]domain.Quote{}
				}
				for _, q := range rows {
					q.Observed = p.at
					key := q.Identity()
					if old, ok := merged[book][key]; ok {
						q = mergePTOQuote(old, q)
					} else {
						order[book] = append(order[book], key)
					}
					merged[book][key] = q
				}
			}
		}
		games = append(games, gameQuotes{order, merged})
		c.badByGame[g.ID] = gameBad
	}
	// One exactly-sized array holds every quote, grouped by book (sorted), each
	// book's in game then topic order; BookQuotes[book] is its capped window
	// of it. Quotes and BookQuotes were two separately grown copies of every
	// quote: ~3 GB a minute of the server's allocation (2026-11-27).
	counts := map[string]int{}
	total := 0
	for _, gq := range games {
		for book, keys := range gq.order {
			counts[book] += len(keys)
			total += len(keys)
		}
	}
	books := make([]string, 0, len(counts))
	for book := range counts {
		books = append(books, book)
	}
	sort.Strings(books)
	all := make([]domain.Quote, 0, total)
	for _, book := range books {
		start := len(all)
		for _, gq := range games {
			for _, key := range gq.order[book] {
				all = append(all, gq.merged[book][key])
			}
		}
		b.BookQuotes[book] = all[start:len(all):len(all)]
	}
	if total > 0 {
		b.Quotes = all
	}
	c.status.Suspect = 0
	for _, n := range c.badByGame {
		c.status.Suspect += n
	}
	return b, nil
}
func (c *PickTheOdds) Wait() { c.wg.Wait(); _ = c.Session.Close() }

// liveReady: the topic is subscribed now, has its book, and its socket is
// live -- a parked copy of it is then superseded. Caller holds c.mu.
func (c *PickTheOdds) liveReady(key string, now time.Time) bool {
	t := c.topics[key]
	if t == nil || !t.Ready {
		return false
	}
	for slot, subs := range c.plans {
		for _, s := range subs {
			if s.Key() == key {
				return c.connected[slot] && now.Sub(c.alive[slot]) <= 45*time.Second
			}
		}
	}
	return false
}

// The service calls this after recording backpressure or a rejected apply.
// Re-emit the whole affected game set; fetching alone is not acknowledgement.
func (c *PickTheOdds) RetryBatch(b domain.Batch) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.lastSent = map[string]string{}
	for _, f := range b.Fixtures {
		c.lastFixtures[f.ID] = f
	}
}

// AuditSamples exports public market data only, never proof/session material.
func (c *PickTheOdds) AuditSamples() map[string]any {
	c.mu.Lock()
	defer c.mu.Unlock()
	out := map[string]any{}
	seen := map[string]bool{}
	keys := []string{}
	for key := range c.topics {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		t := c.topics[key]
		parts := strings.Split(key, ":")
		if len(parts) != 3 {
			continue
		}
		kind := parts[0] + ":" + parts[2]
		if seen[kind] {
			continue
		}
		seen[kind] = true
		rows := []ptoMarket{}
		ids := []int64{}
		for id := range t.Rows {
			ids = append(ids, id)
		}
		sort.Slice(ids, func(i, j int) bool { return ids[i] < ids[j] })
		for _, id := range ids {
			if len(rows) >= 16 {
				break
			}
			rows = append(rows, t.Rows[id])
		}
		g := c.selected[parts[1]]
		players := map[string]string{}
		for _, r := range rows {
			for _, cond := range r.Conditions {
				id := ptoScalar(cond.Player)
				players[id] = c.players[g.Sport+":"+id]
			}
		}
		out[kind] = map[string]any{"game": g, "rows": rows, "players": players}
	}
	return out
}

// mergePTOQuote joins two topics' copies of one book's market: each leg keeps
// the newer price, and the quote the later observation.
func mergePTOQuote(a, b domain.Quote) domain.Quote {
	out := a
	if b.Observed.After(out.Observed) {
		out.Observed = b.Observed
	}
	for i := range out.Legs {
		if l := b.Legs[i]; l.Odds > 1 && (out.Legs[i].Odds <= 1 || l.SourceAt.After(out.Legs[i].SourceAt)) {
			out.Legs[i] = l
		}
	}
	return out
}
