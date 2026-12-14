package sgm

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/transport"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// Pick is one leg of a requested multi: a canonical engine market and side
// (0 = the market's first leg: team A / Over / Yes / Odd).
type Pick struct {
	Market string `json:"market"`
	Side   int    `json:"side"`
}

// LegView describes a requested leg as the engine sees it.
type LegView struct {
	Market  string   `json:"market"`
	Side    int      `json:"side"`
	Key     string   `json:"key"`
	Subject string   `json:"subject,omitempty"`
	Line    *float64 `json:"line,omitempty"`
	Label   string   `json:"label"`
	// No-vig fair probability of this side (fair.Blend), 0 when there is none.
	FairProb float64 `json:"fair_prob,omitempty"`
}

// BookResult is one book's price for the whole combination.
type BookResult struct {
	Venue  string `json:"venue"`
	Status string `json:"status"` // ok | unpriced | missing | error
	// Combined decimal price the book quoted for the multi.
	Odds float64 `json:"odds,omitempty"`
	// The book's own single prices for each leg (board), 0 = not listed.
	Singles []float64 `json:"singles,omitempty"`
	// Product of the singles: what a plain (uncorrelated) multi would pay.
	Product float64 `json:"product,omitempty"`
	// Odds / Product: < 1 = the book shortens the combination (it thinks the
	// legs are positively correlated, or charges extra margin); > 1 = it pays
	// more than the independent product.
	Ratio float64 `json:"ratio,omitempty"`
	// Odds x product of fair probabilities - 1: the multi's EV IF the legs
	// were independent (only when every leg has a fair).
	EVIndep *float64 `json:"ev_indep,omitempty"`
	Error   string   `json:"error,omitempty"`
	Note    string   `json:"note,omitempty"`
	MS      int64    `json:"ms"`
}

type Result struct {
	At      time.Time      `json:"at"`
	Fixture domain.Fixture `json:"fixture"`
	Legs    []LegView      `json:"legs"`
	// Product of fair probabilities -> "fair independent" odds.
	FairIndepOdds float64      `json:"fair_indep_odds,omitempty"`
	Books         []BookResult `json:"books"`
}

// Venues priced, in output order. Neds is deliberately absent: it is the same
// Entain book as Ladbrokes (identical price on every pair checked, 2026-11-12;
// api.neds.com.au takes Ladbrokes' ids verbatim if ever wanted).
var Venues = []string{"sportsbet", "ladbrokes", "pointsbet", "tab", "betr", "unibet", "tabtouch"}

func refVenue(v string) string { return v }

type Options struct {
	// TAB's Akamai front needs the board feed's exact header set
	// (feeds.TABHeaders); main passes it in (sgm can't import feeds).
	TABHeaders map[string]string
	// The board feed's TAB block pause (feeds.TAB.Blocked/NoteBlock): while
	// TAB's Akamai has the IP banned, SGM sends nothing to TAB either, and a
	// 403 that survives its handshake here parks the board feed too.
	TABBlocked   func() (time.Time, bool)
	TABNoteBlock func()
	// TAB is the board feed's Chrome-earned Akamai session
	// (feeds.TABSession, since 2026-12-08): TAB's lanes speak as Chrome with
	// it, and a 403 renews it (only a refusal of Chrome itself parks).
	TAB TABAccess
	Registry     *Registry
	Config     func() fair.Config
}

// TABAccess is feeds.TABSession as the pricer uses it.
type TABAccess interface {
	Configure(*transport.Scheduler) error
	Ensure(context.Context) error
	Rejected(context.Context, uint64) error
	Gen() uint64
	IsBlock(error) bool
}

type Pricer struct {
	detail func(string, time.Time) (domain.Market, bool)
	opts   Options
	sch    map[string][]*transport.Scheduler
	rr     atomic.Uint64
}

// A transport.Scheduler sends one request at a time (response, then the gap),
// so one scheduler per book capped pricing at 1/(latency+gap) -- under 1/s on
// TAB. Each book gets `lanes` schedulers (own connection + cookie jar), used
// round-robin. Overridable: BOOKVIEWER_SGM_LANES, BOOKVIEWER_SGM_GAP_MS, and
// per book with a _<VENUE> suffix (BOOKVIEWER_SGM_LANES_SPORTSBET=2).
// Each lane keeps the scheduler's own 429 backoff.
//
// Sportsbet stays at the original 1 lane: at 4 lanes x 150ms (~4-6 req/s
// sustained for ~5 min) its Akamai front 403'd ("Access Denied") every
// multi-pricer request, while the board feed on its own connection was
// untouched (2026-11-12). 1 lane x 250ms (~1/s) had run for an hour clean.
//
// Kambi (unibet + tabtouch: one API host, ap.offering-api.kambicdn.com) is
// rate-limited per IP across both brands AND the board feed: at 4 lanes each
// it 429'd within minutes and the unibet/tabtouch board polls caught a 429
// too (2026-11-12). One lane each; their SGM prices were identical anyway.
// TAB: one slow lane -- its Akamai blocks this IP on request volume (2026-12-08).
var venueLanes = map[string][2]int{"sportsbet": {1, 300}, "unibet": {1, 300}, "tabtouch": {1, 300}, "tab": {1, 2000}} // lanes, gap ms

func envInt(name string, def int) int {
	if n, err := strconv.Atoi(os.Getenv(name)); err == nil && n > 0 {
		return n
	}
	return def
}

func laneConfig(venue string) (int, time.Duration) {
	lanes, gap := envInt("BOOKVIEWER_SGM_LANES", 4), envInt("BOOKVIEWER_SGM_GAP_MS", 150)
	if c, ok := venueLanes[venue]; ok {
		lanes, gap = c[0], c[1]
	}
	suffix := "_" + strings.ToUpper(venue)
	return envInt("BOOKVIEWER_SGM_LANES"+suffix, lanes), time.Duration(envInt("BOOKVIEWER_SGM_GAP_MS"+suffix, gap)) * time.Millisecond
}

// New builds the books' schedulers, separate from the board feeds' so a
// burst of pricing can never delay a board fetch (and vice versa).
func New(ctx context.Context, detail func(string, time.Time) (domain.Market, bool), opts Options) (*Pricer, error) {
	if opts.Registry == nil {
		opts.Registry = Default
	}
	if opts.Config == nil {
		opts.Config = fair.Default
	}
	p := &Pricer{detail: detail, opts: opts, sch: map[string][]*transport.Scheduler{}}
	for _, v := range Venues {
		lanes, gap := laneConfig(v)
		for i := 0; i < lanes; i++ {
			s := transport.New(ctx, gap, nil)
			switch v {
			case "betr":
				s.UseHTTP1()
			case "tab":
				if opts.TAB != nil {
					if err := opts.TAB.Configure(s); err != nil {
						return nil, err
					}
				} else if err := s.UseBrowserTLSHTTP1(); err != nil {
					return nil, err
				}
			}
			p.sch[v] = append(p.sch[v], s)
		}
	}
	return p, nil
}

// lane picks the next scheduler of a book; one send keeps its lane (TAB's
// retry rides the cookie its first, 403'd request was handed).
func (p *Pricer) lane(venue string) *transport.Scheduler {
	ls := p.sch[venue]
	return ls[int(p.rr.Add(1)%uint64(len(ls)))]
}

type leg struct {
	pick   Pick
	m      domain.Market
	q      domain.Quote // this book's quote of the market
	ref    string       // this book's pricing id(s) for the side
	single float64
}

// Price quotes the same combination on every book at once (or only on
// `only`'s books when given: a sweep can skip a slow, single-lane book).
func (p *Pricer) Price(ctx context.Context, picks []Pick, only ...string) (Result, error) {
	venues := Venues
	if len(only) > 0 {
		venues = nil
		for _, v := range Venues {
			for _, o := range only {
				if o == v {
					venues = append(venues, v)
				}
			}
		}
		if len(venues) == 0 {
			return Result{}, fmt.Errorf("no SGM book among %v (books: %v)", only, Venues)
		}
	}
	now := time.Now()
	res := Result{At: now.UTC()}
	if len(picks) < 2 {
		return res, errors.New("a multi needs at least two legs")
	}
	markets := make([]domain.Market, len(picks))
	fairProd := 1.0
	for i, pk := range picks {
		m, ok := p.detail(pk.Market, now)
		if !ok {
			return res, fmt.Errorf("unknown market %q", pk.Market)
		}
		if pk.Side != 0 && pk.Side != 1 {
			return res, fmt.Errorf("side must be 0 or 1")
		}
		if i > 0 && m.Fixture.ID != markets[0].Fixture.ID {
			return res, errors.New("every leg must be from the same game")
		}
		markets[i] = m
		lv := LegView{Market: m.ID, Side: pk.Side, Key: m.Key, Subject: m.Subject, Line: m.Line}
		for _, q := range m.Quotes {
			if l := q.Legs[pk.Side].Label; l != "" {
				lv.Label = l
				break
			}
		}
		if f := fair.Blend(m, "", now, p.opts.Config()); f.Prob[pk.Side] > 0 {
			lv.FairProb = f.Prob[pk.Side]
			fairProd *= f.Prob[pk.Side]
		} else {
			fairProd = 0
		}
		res.Legs = append(res.Legs, lv)
	}
	res.Fixture = markets[0].Fixture
	if fairProd > 0 {
		res.FairIndepOdds = 1 / fairProd
	}
	out := make([]BookResult, len(venues))
	var wg sync.WaitGroup
	for i, v := range venues {
		wg.Add(1)
		go func(i int, v string) {
			defer wg.Done()
			out[i] = p.priceBook(ctx, v, picks, markets, fairProd)
		}(i, v)
	}
	wg.Wait()
	res.Books = out
	return res, nil
}

func (p *Pricer) priceBook(ctx context.Context, venue string, picks []Pick, markets []domain.Market, fairProd float64) BookResult {
	r := BookResult{Venue: venue}
	rv := refVenue(venue)
	legs := make([]leg, len(picks))
	missing := []string{}
	r.Singles = make([]float64, len(picks))
	r.Product = 1
	for i, pk := range picks {
		m := markets[i]
		q, ok := m.Quotes[rv]
		l := q.Legs[pk.Side]
		if !ok || !(l.Odds > 1) {
			missing = append(missing, fmt.Sprintf("leg %d not listed", i+1))
			r.Product = 0
			continue
		}
		ref, ok := p.opts.Registry.Leg(LegKey(rv, m.Fixture, q, pk.Side, l))
		if !ok {
			missing = append(missing, fmt.Sprintf("leg %d has no pricing id yet", i+1))
		}
		r.Singles[i] = l.Odds
		r.Product *= l.Odds
		legs[i] = leg{pick: pk, m: m, q: q, ref: ref, single: l.Odds}
	}
	if len(missing) > 0 {
		r.Status, r.Error = "missing", strings.Join(missing, "; ")
		return r
	}
	event, _ := p.opts.Registry.Event(rv, markets[0].Fixture)
	if event == "" && rv != "tab" {
		r.Status, r.Error = "missing", "no event id yet"
		return r
	}
	start := time.Now()
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	odds, note, err := p.call(ctx, venue, event, legs)
	r.MS = time.Since(start).Milliseconds()
	r.Note = note
	switch {
	case err != nil:
		r.Status, r.Error = "error", err.Error()
	case !(odds > 1):
		r.Status = "unpriced"
		if r.Error == "" {
			r.Error = "book returned no price"
		}
	default:
		r.Status, r.Odds = "ok", odds
		if r.Product > 0 {
			r.Ratio = odds / r.Product
		}
		if fairProd > 0 {
			ev := odds*fairProd - 1
			r.EVIndep = &ev
		}
	}
	return r
}

func requestID() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func (p *Pricer) send(ctx context.Context, venue, method, target string, headers map[string]string, body any, out any) (sendErr error) {
	sch := p.lane(venue)
	attempts := 1
	if venue == "tab" {
		if p.opts.TABBlocked != nil {
			if until, ok := p.opts.TABBlocked(); ok {
				return fmt.Errorf("TAB 403 (Akamai block): paused until %s", until.UTC().Format(time.RFC3339))
			}
		}
		if tab := p.opts.TAB; tab != nil {
			if err := tab.Ensure(ctx); err != nil {
				if tab.IsBlock(err) && p.opts.TABNoteBlock != nil {
					p.opts.TABNoteBlock()
				}
				return fmt.Errorf("TAB session: %w", err)
			}
			attempts = 2 // one renewal of the session on a 403
		} else {
			attempts = 3 // the first request of a session is Akamai's 403 cookie handshake
			defer func() {
				if sendErr != nil && strings.Contains(sendErr.Error(), "HTTP 403") && p.opts.TABNoteBlock != nil {
					p.opts.TABNoteBlock()
				}
			}()
		}
	}
	var err error
	for a := 0; a < attempts; a++ {
		var rd *bytes.Reader
		if body != nil {
			raw, e := json.Marshal(body)
			if e != nil {
				return e
			}
			rd = bytes.NewReader(raw)
		}
		var req *http.Request
		if rd != nil {
			req, err = http.NewRequestWithContext(ctx, method, target, rd)
		} else {
			req, err = http.NewRequestWithContext(ctx, method, target, nil)
		}
		if err != nil {
			return err
		}
		req.Header.Set("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:152.0) Gecko/20100101 Firefox/152.0")
		req.Header.Set("Accept", "application/json")
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		var gen uint64
		if venue == "tab" && p.opts.TAB != nil {
			gen = p.opts.TAB.Gen()
		}
		var raw []byte
		raw, _, err = sch.Do(ctx, req, "sgm", 0)
		if err != nil {
			if venue == "tab" && (strings.Contains(err.Error(), "HTTP 403") || errors.Is(err, transport.ErrNoBrowserPass)) {
				if tab := p.opts.TAB; tab != nil && a < attempts-1 {
					if e := tab.Rejected(ctx, gen); e != nil {
						if tab.IsBlock(e) && p.opts.TABNoteBlock != nil {
							p.opts.TABNoteBlock()
						}
						return fmt.Errorf("%v (renewing TAB session: %w)", err, e)
					}
				}
				continue
			}
			return err
		}
		d := json.NewDecoder(bytes.NewReader(raw))
		d.UseNumber()
		if e := d.Decode(out); e != nil {
			return fmt.Errorf("decode: %v: %.160s", e, raw)
		}
		return nil
	}
	return err
}

func parts(ref string, n int) ([]string, error) {
	s := strings.Split(ref, "|")
	if len(s) != n {
		return nil, fmt.Errorf("bad ref %q", ref)
	}
	return s, nil
}
func atoi(s string) (int64, error) { return strconv.ParseInt(strings.TrimSpace(s), 10, 64) }
func f64(v any) float64 {
	switch x := v.(type) {
	case json.Number:
		f, _ := x.Float64()
		return f
	case float64:
		return x
	case string:
		f, _ := strconv.ParseFloat(x, 64)
		return f
	}
	return 0
}
func frac(n, d any) float64 {
	nn, dd := f64(n), f64(d)
	if dd <= 0 {
		return 0
	}
	return 1 + nn/dd
}

func (p *Pricer) call(ctx context.Context, venue, event string, legs []leg) (float64, string, error) {
	switch venue {
	case "sportsbet":
		ev, err := parts(event, 3)
		if err != nil {
			return 0, "", err
		}
		var ids [3]int64
		for i := range ev {
			if ids[i], err = atoi(ev[i]); err != nil {
				return 0, "", fmt.Errorf("bad event ref %q", event)
			}
		}
		type outcome struct {
			Market  int64 `json:"marketExternalId"`
			Outcome int64 `json:"outcomeExternalId"`
		}
		os := []outcome{}
		for _, l := range legs {
			s, err := parts(l.ref, 2)
			if err != nil {
				return 0, "", err
			}
			m, e1 := atoi(s[0])
			o, e2 := atoi(s[1])
			if e1 != nil || e2 != nil {
				return 0, "", fmt.Errorf("bad ref %q", l.ref)
			}
			os = append(os, outcome{m, o})
		}
		body := map[string]any{"classExternalId": ids[0], "competitionExternalId": ids[1], "eventExternalId": ids[2], "outcomesExternalIds": os}
		var out struct {
			Price struct {
				Numerator   any `json:"numerator"`
				Denominator any `json:"denominator"`
			} `json:"price"`
		}
		err = p.send(ctx, venue, http.MethodPost, "https://www.sportsbet.com.au/apigw/multi-pricer/combinations/price",
			map[string]string{"Content-Type": "application/json", "apptoken": "cxp-desktop-web", "x-request-id": requestID(), "Origin": "https://www.sportsbet.com.au", "Referer": "https://www.sportsbet.com.au/"}, body, &out)
		return frac(out.Price.Numerator, out.Price.Denominator), "", err

	case "ladbrokes":
		sels := []map[string]string{}
		for _, l := range legs {
			s, err := parts(l.ref, 2)
			if err != nil {
				return 0, "", err
			}
			sels = append(sels, map[string]string{"market_id": s[0], "entrant_id": s[1]})
		}
		q, _ := json.Marshal(map[string]any{event: map[string]any{"event_id": event, "selections": sels}})
		host := "api.ladbrokes.com.au"
		var out struct {
			Prices map[string]struct {
				Available bool `json:"available"`
				Odds      struct {
					Numerator   any `json:"numerator"`
					Denominator any `json:"denominator"`
				} `json:"odds"`
				Redundant []any `json:"redundant_selections"`
			} `json:"prices"`
		}
		err := p.send(ctx, venue, http.MethodGet, "https://"+host+"/v2/same-game-multi/GetOdds?same_game_multies="+url.QueryEscape(string(q)),
			map[string]string{"Content-Type": "application/json"}, nil, &out)
		if err != nil {
			return 0, "", err
		}
		x, ok := out.Prices[event]
		if !ok || !x.Available {
			return 0, "not available", nil
		}
		note := ""
		if len(x.Redundant) > 0 {
			note = fmt.Sprintf("%d leg(s) redundant (implied by another)", len(x.Redundant))
		}
		return frac(x.Odds.Numerator, x.Odds.Denominator), note, nil

	case "pointsbet":
		sels := []map[string]string{}
		for _, l := range legs {
			s, err := parts(l.ref, 2)
			if err != nil {
				return 0, "", err
			}
			sels = append(sels, map[string]string{"MarketKey": s[0], "OutcomeKey": s[1]})
		}
		var out struct {
			Success bool   `json:"success"`
			Price   any    `json:"price"`
			Message string `json:"message"`
			Invalid any    `json:"invalidSelections"`
		}
		err := p.send(ctx, venue, http.MethodPost, "https://api.au.pointsbet.com/api/v2/sgm/price",
			map[string]string{"Content-Type": "application/json", "Origin": "https://pointsbet.com.au", "Referer": "https://pointsbet.com.au/"}, map[string]any{"EventKey": event, "SelectedOutcomes": sels}, &out)
		if err != nil {
			return 0, "", err
		}
		if !out.Success {
			msg := out.Message
			if out.Invalid != nil {
				b, _ := json.Marshal(out.Invalid)
				msg += " invalid=" + string(b)
			}
			return 0, strings.TrimSpace(msg), nil
		}
		return f64(out.Price), "", nil

	case "betr":
		mid, err := atoi(event)
		if err != nil {
			return 0, "", fmt.Errorf("bad event ref %q", event)
		}
		ms := []map[string]any{}
		for _, l := range legs {
			s, err := parts(l.ref, 6)
			if err != nil {
				return 0, "", err
			}
			ev, e1 := atoi(s[0])
			oc, e2 := atoi(s[1])
			fm, e3 := atoi(s[2])
			pts, e4 := strconv.ParseFloat(s[3], 64)
			if e1 != nil || e2 != nil || e3 != nil || e4 != nil {
				return 0, "", fmt.Errorf("bad ref %q", l.ref)
			}
			ms = append(ms, map[string]any{"EventId": ev, "OutcomeId": oc, "MarketType": s[4], "BetDetailTypeCode": s[5], "FixedWin": l.single, "FixedMarketId": fm, "Points": pts})
		}
		var out struct {
			Price   any `json:"Price"`
			ErrorNo any `json:"ErrorNo"`
			Message any `json:"ErrorMessage"`
		}
		err = p.send(ctx, venue, http.MethodPost, "https://web20-api.bluebet.com.au/SameGameMultiPrice",
			map[string]string{"Content-Type": "application/json", "Origin": "https://www.betr.com.au", "Referer": "https://www.betr.com.au/"}, map[string]any{"MasterEventID": mid, "Markets": ms}, &out)
		if err != nil {
			return 0, "", err
		}
		if f64(out.ErrorNo) != 0 {
			return 0, fmt.Sprintf("ErrorNo %v %v", out.ErrorNo, out.Message), nil
		}
		return f64(out.Price), "", nil

	case "unibet", "tabtouch":
		brand := map[string]string{"unibet": "ubau", "tabtouch": "rwwawa"}[venue]
		ids := []string{}
		for _, l := range legs {
			if _, err := atoi(l.ref); err != nil {
				return 0, "", fmt.Errorf("bad ref %q", l.ref)
			}
			ids = append(ids, l.ref)
		}
		var out struct {
			Selected struct {
				Decimal any `json:"decimal"`
			} `json:"selectedOdds"`
			Combinable []any `json:"combinableOutcomeIds"`
			Error      any   `json:"error"`
		}
		err := p.send(ctx, venue, http.MethodGet, "https://ap.offering-api.kambicdn.com/offering/v2018/"+brand+"/onDemandPricing/event/"+url.PathEscape(event)+"/outcome/"+strings.Join(ids, ",")+".json?lang=en_AU&market=AU&channel_id=1", nil, nil, &out)
		if err != nil {
			return 0, "", err
		}
		if out.Error != nil {
			b, _ := json.Marshal(out.Error)
			return 0, string(b), nil
		}
		return f64(out.Selected.Decimal) / 1000, "", nil

	case "tab":
		props := []map[string]any{}
		for _, l := range legs {
			id, err := atoi(l.ref)
			if err != nil {
				return 0, "", fmt.Errorf("bad ref %q", l.ref)
			}
			props = append(props, map[string]any{"type": "WIN", "propositionId": id})
		}
		h := map[string]string{}
		for k, v := range p.opts.TABHeaders {
			h[k] = v
		}
		h["Content-Type"] = "application/json"
		h["Accept"] = "application/json"
		body := map[string]any{"clientDetails": map[string]string{"jurisdiction": "NSW", "channel": "web"}, "bets": []any{map[string]any{"type": "FIXED_ODDS", "legs": []any{map[string]any{"type": "SAME_GAME_MULTI", "propositions": props}}}}, "returnValidationMatrix": true}
		var out struct {
			Bets []struct {
				Status string `json:"status"`
				Legs   []struct {
					Odds struct {
						Decimal any `json:"decimal"`
					} `json:"odds"`
				} `json:"legs"`
				Errors any `json:"errors"`
			} `json:"bets"`
		}
		err := p.send(ctx, venue, http.MethodPost, "https://api.beta.tab.com.au/v1/pricing-service/enquiry", h, body, &out)
		if err != nil {
			return 0, "", err
		}
		if len(out.Bets) == 0 || len(out.Bets[0].Legs) == 0 {
			return 0, "no bet in response", nil
		}
		b := out.Bets[0]
		if b.Status != "ok" {
			e, _ := json.Marshal(b.Errors)
			return 0, "status " + b.Status + " " + string(e), nil
		}
		return f64(b.Legs[0].Odds.Decimal), "", nil
	}
	return 0, "", fmt.Errorf("no pricer for %s", venue)
}

// Sorted returns the books priced ok, cheapest-first by Ratio (diagnostics).
func Sorted(r Result) []BookResult {
	out := []BookResult{}
	for _, b := range r.Books {
		if b.Status == "ok" {
			out = append(out, b)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Ratio < out[j].Ratio })
	return out
}
