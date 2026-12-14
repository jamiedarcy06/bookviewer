package feeds

// Unabated's website snapshots are public CDN documents, not the separately
// licensed data.unabated.com API. The website appends a UUID v4 cache buster
// (module 68223 / 740, inspected 2026-11-08); it is not a credential. Never
// copy browser session cookies into the collector. Keep snapshot time as the
// observation time: fetching an old CDN object must not make its prices fresh.
import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type Unabated struct {
	HTTP
	BaseURL string
	soccer  *PolyUS
	mu      sync.RWMutex
	cache   map[string]unabatedCache
	gates   map[string]*sync.Mutex
}
type unabatedCache struct {
	Screen domain.Batch
	Poly   domain.Batch
	Loaded time.Time
	Failed time.Time
	Error  error
}
type UnabatedPolyUS struct{ Source *Unabated }

func (*UnabatedPolyUS) Name() string                { return "polymarket_us" }
func (*UnabatedPolyUS) PollInterval() time.Duration { return time.Minute }
func (p *UnabatedPolyUS) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	if domain.IsSoccer(sport) {
		p.Source.mu.Lock()
		if p.Source.soccer == nil {
			p.Source.soccer = &PolyUS{HTTP: p.Source.HTTP}
		}
		source := p.Source.soccer
		p.Source.mu.Unlock()
		return source.Fetch(ctx, sport)
	}
	c, err := p.Source.refresh(ctx, sport)
	return c.Poly, err
}
func (c *Unabated) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	cached, err := c.refresh(ctx, sport)
	return cached.Screen, err
}
func (c *Unabated) refresh(ctx context.Context, sport string) (unabatedCache, error) {
	c.mu.Lock()
	if c.gates == nil {
		c.gates = map[string]*sync.Mutex{}
	}
	gate := c.gates[sport]
	if gate == nil {
		gate = &sync.Mutex{}
		c.gates[sport] = gate
	}
	c.mu.Unlock()
	gate.Lock()
	defer gate.Unlock()
	c.mu.RLock()
	cached := c.cache[sport]
	c.mu.RUnlock()
	if cached.Error != nil && time.Since(cached.Failed) < time.Minute {
		return unabatedCache{}, cached.Error
	}
	if time.Since(cached.Loaded) < time.Minute {
		return cached, nil
	}
	screen, poly, err := c.fetch(ctx, sport)
	if err != nil {
		c.mu.Lock()
		if c.cache == nil {
			c.cache = map[string]unabatedCache{}
		}
		c.cache[sport] = unabatedCache{Failed: time.Now(), Error: err}
		c.mu.Unlock()
		return unabatedCache{}, err
	}
	cached = unabatedCache{Screen: screen, Poly: poly, Loaded: time.Now()}
	c.mu.Lock()
	if c.cache == nil {
		c.cache = map[string]unabatedCache{}
	}
	c.cache[sport] = cached
	c.mu.Unlock()
	return cached, nil
}

type unabatedSnapshot struct {
	Snapshot string                     `json:"snapshotStartedAtUtc"`
	Odds     map[string][]unabatedGroup `json:"odds"`
	Teams    map[string]struct {
		Name string `json:"name"`
	} `json:"teams"`
	People map[string]struct {
		First string `json:"firstName"`
		Last  string `json:"lastName"`
	} `json:"people"`
	Sources []unabatedSource `json:"marketSources"`
}
type unabatedSource struct {
	ID          int    `json:"id"`
	Name        string `json:"name"`
	Active      bool   `json:"isActive"`
	Inactive    bool   `json:"isInactiveFeed"`
	Status      int    `json:"statusId"`
	PropsStatus int    `json:"propsStatusId"`
	Game        bool   `json:"isEnabledForGameOdds"`
	Props       bool   `json:"isEnabledForProps"`
}
type unabatedGroup struct {
	Event   int64  `json:"eventId"`
	Start   string `json:"eventStart"`
	Status  int    `json:"statusId"`
	Bet     int    `json:"betTypeId"`
	Period  int    `json:"periodTypeId"`
	Person  int64  `json:"personId"`
	Team    int64  `json:"teamId"`
	Live    bool   `json:"live"`
	SubType string `json:"betSubType"`
	Teams   map[string]struct {
		ID int64 `json:"id"`
	} `json:"eventTeams"`
	Sides map[string]map[string]unabatedLine `json:"sides"`
}
type unabatedLine struct {
	Points      *float64       `json:"points"`
	Price       float64        `json:"price"`
	SourcePrice float64        `json:"sourcePrice"`
	Format      int            `json:"sourceFormat"`
	Liquidity   *float64       `json:"liquidity"`
	Status      int            `json:"statusId"`
	Blurred     bool           `json:"isBlurred"`
	Disabled    bool           `json:"disabled"`
	Override    any            `json:"overrideType"`
	Expired     bool           `json:"feedFreshnessExpired"`
	Expires     string         `json:"freshnessExpiresAt"`
	Modified    string         `json:"modifiedOn"`
	SourceData  string         `json:"sourceData"`
	Alternates  []unabatedLine `json:"alternateLines"`
}

var unabatedLeagues = map[string]int{"epl": 28, "ucl": 29, "laliga": 26, "nfl": 1, "ncaaf": 2, "nba": 3, "ncaab": 4}

// Explicitly verified conventional books only. Synthetic lines, exchanges,
// Pinnacle, market makers and DFS are not independent soft-book observations.
var unabatedBooks = map[int]bool{1: true, 2: true, 4: true, 5: true, 9: true, 10: true, 17: true, 18: true, 20: true, 22: true, 23: true, 24: true, 25: true, 26: true, 27: true, 29: true, 30: true, 32: true, 35: true, 36: true, 38: true, 39: true, 40: true, 59: true, 60: true, 69: true, 78: true, 80: true, 86: true, 91: true, 95: true, 98: true, 99: true}
var unabatedFootball = map[int]string{11: "rush_attempts", 12: "rush_yards", 13: "pass_completions", 14: "pass_yards", 15: "receptions", 16: "rec_yards", 61: "pass_attempts", 62: "interceptions", 65: "pass_tds", 216: "touchdowns"}
var unabatedBasketball = map[int]string{69: "threes", 70: "assists", 71: "blocks", 73: "points", 74: "pts_ast", 75: "pts_reb", 76: "pra", 77: "rebounds", 78: "reb_ast", 81: "steals"}

func (*Unabated) Name() string                { return "unabated" }
func (*Unabated) PollInterval() time.Duration { return time.Minute }
func unabatedVersion() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	b[6] = (b[6] & 15) | 64
	b[8] = (b[8] & 63) | 128
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[:4], b[4:6], b[6:8], b[8:10], b[10:]), nil
}
func (c *Unabated) fetch(ctx context.Context, sport string) (domain.Batch, domain.Batch, error) {
	league, ok := unabatedLeagues[sport]
	if !ok {
		return domain.Batch{}, domain.Batch{}, fmt.Errorf("unsupported sport %q", sport)
	}
	base := c.BaseURL
	if base == "" {
		base = "https://content.unabated.com"
	}
	b := domain.Batch{Venue: c.Name(), Sport: sport}
	poly := domain.Batch{Venue: "polymarket_us", Feed: "unabated", Sport: sport}
	fixtures := map[string]domain.Fixture{}
	eplEvents := map[int64]unabatedGroup{}
	var eplStraight unabatedSnapshot
	for _, name := range []string{"odds", "propodds"} {
		var body unabatedSnapshot
		var at time.Time
		var err error
		// One retry for a transport failure: 1 read in ~7600 died on a
		// pooled keep-alive connection CloudFront had silently dropped
		// (WSAETIMEDOUT, 2026-11-20; 20s body timeouts 2026-11-19), and the
		// failed refresh then blanked Unabated + Poly US for a minute. The
		// broken connection leaves the pool, so the retry dials afresh. An
		// HTTP status (4xx/5xx/429) is an answer and is not retried.
		for attempt := 0; attempt < 2; attempt++ {
			v, verr := unabatedVersion()
			if verr != nil {
				return b, poly, verr
			}
			body = unabatedSnapshot{}
			at, err = c.get(ctx, fmt.Sprintf("%s/markets/v2/league/%d/%s.json?v=%s", base, league, name, v), &body)
			if err == nil || ctx.Err() != nil || !transportFailure(err) {
				break
			}
		}
		if err != nil {
			return b, poly, fmt.Errorf("unabated %s: %w", name, err)
		}
		observed := stamp(body.Snapshot)
		if body.Odds == nil || observed.IsZero() || observed.After(at.Add(5*time.Second)) {
			return b, poly, fmt.Errorf("unabated %s: missing or invalid snapshot (%s)", name, body.Snapshot)
		}
		if domain.IsSoccer(sport) {
			if name == "odds" {
				eplStraight = body
				for _, rows := range body.Odds {
					for _, r := range rows {
						if r.Teams["0"].ID != 0 && r.Teams["1"].ID != 0 {
							eplEvents[r.Event] = r
						}
					}
				}
			} else {
				for id, t := range eplStraight.Teams {
					if _, ok := body.Teams[id]; !ok {
						body.Teams[id] = t
					}
				}
				for key, rows := range body.Odds {
					for i, r := range rows {
						if r.Person == 0 {
							continue
						}
						parent, ok := eplEvents[r.Event]
						if !ok || stamp(parent.Start).Sub(stamp(r.Start)).Abs() > time.Minute {
							continue
						}
						rows[i].Teams = parent.Teams
					}
					body.Odds[key] = rows
				}
			}
		}
		part, pp := parseUnabated(sport, body, observed, at, name == "propodds")
		for _, f := range part.Fixtures {
			fixtures[f.ID] = f
		}
		b.Quotes = append(b.Quotes, part.Quotes...)
		poly.Quotes = append(poly.Quotes, pp.Quotes...)
	}
	for _, f := range fixtures {
		b.Fixtures = append(b.Fixtures, f)
	}
	sort.Slice(b.Fixtures, func(i, j int) bool { return b.Fixtures[i].ID < b.Fixtures[j].ID })
	b.Quotes = uniqueQuotes(b.Quotes)
	sort.Slice(b.Quotes, func(i, j int) bool { return b.Quotes[i].Identity() < b.Quotes[j].Identity() })
	b.At = time.Now().UTC()
	poly.Fixtures = b.Fixtures
	poly.Quotes = uniqueQuotes(poly.Quotes)
	sort.Slice(poly.Quotes, func(i, j int) bool { return poly.Quotes[i].Identity() < poly.Quotes[j].Identity() })
	poly.At = b.At
	return b, poly, nil
}

// A request that never got an HTTP answer: dial/read failures, timeouts and
// truncated bodies (net.Error covers *url.Error and the client's body-read
// timeout). The scheduler reports status codes as plain errors, never these.
func transportFailure(err error) bool {
	var ne net.Error
	return errors.As(err, &ne) || errors.Is(err, io.ErrUnexpectedEOF)
}

func unabatedAvailable(l unabatedLine, now time.Time) bool {
	if l.Status != 1 || l.Blurred || l.Disabled || l.Override != nil || l.Expired || math.Abs(l.Price) < 100 {
		return false
	}
	return l.Expires == "" || stamp(l.Expires).After(now)
}

func parseUnabated(sport string, body unabatedSnapshot, at, now time.Time, props bool) (domain.Batch, domain.Batch) {
	b := domain.Batch{Venue: "unabated", Sport: sport, At: at}
	poly := domain.Batch{Venue: "polymarket_us", Feed: "unabated", Sport: sport, At: at}
	polyGroups := map[string]domain.Quote{}
	sources := map[string]unabatedSource{}
	for _, s := range body.Sources {
		status, enabled := s.Status, s.Game
		if props {
			status, enabled = s.PropsStatus, s.Props
		}
		if s.Active && !s.Inactive && enabled && (status == 1 || status == 2) {
			sources[fmt.Sprintf("ms%d", s.ID)] = s
		}
	}
	fs := map[string]domain.Fixture{}
	groups := map[string]domain.Quote{}
	for group, rows := range body.Odds {
		if !strings.HasPrefix(group, fmt.Sprintf("lg%d:", unabatedLeagues[sport])) || !strings.HasSuffix(group, ":pregame") {
			continue
		}
		for _, r := range rows {
			// Soccer's Milestone-Alt is a named player's ordinary N+ ladder;
			// its points are ALREADY N-0.5. Keep the exact verified subtype,
			// leaving game variants and other sports' subtype rules unchanged.
			eplMilestone := domain.IsSoccer(sport) && r.Person != 0 && r.SubType == "Milestone-Alt"
			if r.Live || r.Status != 1 || r.SubType != "" && !eplMilestone {
				continue
			}
			home := body.Teams[strconv.FormatInt(r.Teams["1"].ID, 10)].Name
			away := body.Teams[strconv.FormatInt(r.Teams["0"].ID, 10)].Name
			f, ok := fixture(sport, strconv.FormatInt(r.Event, 10), home, away, stamp(r.Start))
			// Unabated stamps the scheduled slot too (01:00Z for a 01:10 tip).
			if !ok || !eligibleScheduled(f, now) {
				continue
			}
			fs[f.ID] = f
			for sk, books := range r.Sides {
				side := -1
				if strings.HasPrefix(sk, "si0:") {
					side = 0
				} else if strings.HasPrefix(sk, "si1:") {
					side = 1
				} else if domain.IsSoccer(sport) && strings.HasPrefix(sk, "si2:") {
					side = 2
				}
				if side < 0 {
					continue
				}
				for book, line := range books {
					s, ok := sources[book]
					if !ok || (!unabatedBooks[s.ID] && s.ID != 111) || line.Blurred || line.Disabled || line.Override != nil {
						continue
					}
					lines := append([]unabatedLine{line}, line.Alternates...)
					for _, l := range lines {
						if !unabatedAvailable(l, now) {
							continue
						}
						q, outSide, ok := unabatedContract(f, r, side, l.Points, body)
						if !ok {
							continue
						}
						if s.ID == 111 {
							key := q.Identity()
							old, exists := polyGroups[key]
							if !exists {
								old = q
							}
							if previous := old.Legs[outSide]; validLeg(previous) && stamp(l.Modified).Before(previous.SourceAt) {
								continue
							}
							leg := q.Legs[outSide]
							leg.Odds = american(l.Price)
							leg.Via = "Unabated"
							leg.SourceAt = stamp(l.Modified)
							var ref struct {
								Kind       string
								MarketSlug string
								Long       bool
							}
							if json.Unmarshal([]byte(l.SourceData), &ref) == nil && ref.Kind == "polymarket-us-exact-v1" && ref.MarketSlug != "" {
								leg.Ref = ref.MarketSlug + "|short"
								if ref.Long {
									leg.Ref = ref.MarketSlug + "|long"
								}
							}
							// USD amount already converted by Unabated, never multiply by odds again.
							if l.Liquidity != nil && domain.Finite(*l.Liquidity) && *l.Liquidity >= 0 {
								leg.Levels = []domain.Level{{Odds: leg.Odds, Stake: *l.Liquidity}}
								leg.DepthAt = at
								leg.DepthVia = "unabated"
							}
							old.Legs[outSide] = leg
							polyGroups[key] = old
							continue
						}
						key := q.Identity()
						old, exists := groups[key]
						if !exists {
							old = q
						}
						leg := old.Legs[outSide]
						odds := american(l.Price)
						bp := domain.BookPrice{Book: s.Name, Odds: odds, Since: stamp(l.Modified)}
						found := false
						for j, p := range leg.ViaBooks {
							if p.Book == s.Name {
								found = true
								if bp.Since.After(p.Since) {
									leg.ViaBooks[j] = bp
								}
								break
							}
						}
						if !found {
							leg.ViaBooks = append(leg.ViaBooks, bp)
						}
						old.Legs[outSide] = leg
						groups[key] = old
					}
				}
			}
		}
	}
	for _, f := range fs {
		b.Fixtures = append(b.Fixtures, f)
	}
	poly.Fixtures = b.Fixtures
	for _, q := range groups {
		for i, l := range q.Legs[:domain.OutcomeCount(q.Market)] {
			sort.Slice(l.ViaBooks, func(i, j int) bool { return l.ViaBooks[i].Book < l.ViaBooks[j].Book })
			for _, p := range l.ViaBooks {
				if p.Odds > l.Odds {
					l.Odds = p.Odds
					l.Via = p.Book
					l.SourceAt = p.Since
				}
			}
			l.Delayed = true
			q.Legs[i] = l
		}
		if pairOK(q) {
			b.Quotes = append(b.Quotes, q)
		}
	}
	for _, q := range polyGroups {
		// Both asks are observed in one snapshot. The complementary ask is a
		// synthetic bid, not an independently fetched exchange bid.
		for i, l := range q.Legs[:2] {
			if validLeg(l) {
				l.Ask = 1 / l.Odds
			}
			if other := q.Legs[1-i]; validLeg(other) {
				l.Bid = 1 - 1/other.Odds
			}
			q.Legs[i] = l
		}
		if pairOK(q) {
			poly.Quotes = append(poly.Quotes, q)
		}
	}
	return b, poly
}

func unabatedContract(f domain.Fixture, r unabatedGroup, side int, line *float64, body unabatedSnapshot) (domain.Quote, int, bool) {
	if domain.IsSoccer(f.Sport) {
		return eplUnabatedContract(f, r, side, line, body)
	}
	q := domain.Quote{Fixture: f.ID, Observed: stamp(body.Snapshot), EVEligible: true}
	out := side
	if r.Person != 0 {
		if r.Period != 1 || line == nil {
			return q, 0, false
		}
		rules := unabatedFootball
		if f.Sport == "nba" || f.Sport == "ncaab" {
			rules = unabatedBasketball
		}
		suffix := rules[r.Bet]
		if suffix == "" {
			return q, 0, false
		}
		p := body.People[strconv.FormatInt(r.Person, 10)]
		who := identity.Player(strings.TrimSpace(p.First + " " + p.Last))
		if who == "" {
			return q, 0, false
		}
		l := *line
		// Touchdowns come as "N+" milestones (Points 1 = anytime scorer):
		// Over N-0.5 like every other book. Read raw, Unabated's anytime TD
		// sat alone at line 1 (live 2026-11-12).
		if suffix == "touchdowns" && l == math.Trunc(l) {
			l -= .5
		}
		q = total(f, f.Sport+"_player_"+suffix, who, l, domain.Leg{}, domain.Leg{}, q.Observed)
		return q, out, true
	}
	prefix := ""
	switch r.Period {
	case 1:
	case 2:
		prefix = "h1_"
	case 4:
		if f.Sport == "ncaab" {
			return q, 0, false
		}
		prefix = "q1_"
	default:
		return q, 0, false
	}
	switch r.Bet {
	case 1:
		if r.Period != 1 {
			return q, 0, false
		}
		q.Market = "match_winner"
		q.Legs = [3]domain.Leg{{Label: f.NameA}, {Label: f.NameB}}
		t := body.Teams[strconv.FormatInt(r.Teams[strconv.Itoa(side)].ID, 10)].Name
		if identity.Resolve(f.Sport, t) == f.TeamB {
			out = 1
		} else if identity.Resolve(f.Sport, t) == f.TeamA {
			out = 0
		} else {
			return q, 0, false
		}
	case 2:
		if line == nil {
			return q, 0, false
		}
		t := body.Teams[strconv.FormatInt(r.Teams[strconv.Itoa(side)].ID, 10)].Name
		var ok bool
		q, ok = spread(f, f.Sport+"_"+prefix+"line", t, *line, domain.Leg{}, domain.Leg{}, q.Observed)
		if !ok {
			return q, 0, false
		}
		if identity.Resolve(f.Sport, t) == f.TeamA {
			out = 0
		} else {
			out = 1
		}
	case 3, 4:
		if line == nil {
			return q, 0, false
		}
		subject := ""
		suffix := "total_points"
		if r.Bet == 4 {
			suffix = "team_total_points"
			subject = identity.Resolve(f.Sport, body.Teams[strconv.FormatInt(r.Team, 10)].Name)
			if subject != f.TeamA && subject != f.TeamB {
				return q, 0, false
			}
		}
		q = total(f, f.Sport+"_"+prefix+suffix, subject, *line, domain.Leg{}, domain.Leg{}, q.Observed)
	default:
		return q, 0, false
	}
	return q, out, true
}

// Used by fixture-based audits without retaining hundreds of MB of raw fields.
func decodeUnabated(raw []byte) (unabatedSnapshot, error) {
	var s unabatedSnapshot
	err := json.Unmarshal(raw, &s)
	return s, err
}
