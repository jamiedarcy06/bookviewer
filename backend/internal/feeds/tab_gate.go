package feeds

// TAB's Akamai gate (since 2026-12-08 evening, user's call: "do this").
//
// After the 12:32 whole-IP block lapsed, TAB's API kept refusing every
// script from this IP -- plain curl and the tls-client Firefox profile over
// either protocol got an instant 403 and only a bm_so cookie, no session --
// while a real Chrome loaded TAB normally and its own API calls got 200. So a
// real, headed Chrome on its own profile (launchChrome: off-screen, DevTools
// port only, as BestBook's gate) opens TAB's NBA page, lets Akamai's sensor
// script run, and proves the API answers it with an in-page fetch. Its
// cookies (_abck, bm_sz, ak_bmsc, bm_s, bm_sv, ...) and UA are then sent by
// the Go client over the Chrome TLS/HTTP2 profile (transport.UseChromeTLS):
// 200, checked live. The same cookies over HTTP/1.1 403'd.
//
// One session for every TAB request (board feed, tennis, SGM pricer), renewed
// before tabPassMaxAge and after a 403. Chrome is opened at most once per
// tabRegateGap. If Chrome's own API fetch is refused, the IP itself is blocked
// (as at 12:32): ErrTABBlocked, and the feed parks (NoteBlock, 24h).

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"bookviewer/internal/transport"
)

// ErrTABBlocked: a real Chrome was refused too -- the IP is blocked.
var ErrTABBlocked = errors.New("TAB refuses a real Chrome on this IP (Akamai block)")

const (
	tabPassMaxAge = 45 * time.Minute // renew before Akamai's 1-2h cookies age out
	tabRegateGap  = 5 * time.Minute  // Chrome opened at most this often
	tabGatePage   = "https://www.tab.com.au/sports/betting/Basketball/competitions/NBA"
	tabGateProbe  = "https://api.beta.tab.com.au/v1/tab-info-service/sports/Basketball/competitions/NBA/matches?jurisdiction=NSW"
)

// TABSession is the Chrome-earned session every TAB scheduler shares.
type TABSession struct {
	Pass transport.BrowserPass

	mu       sync.Mutex // one gate at a time
	lastGate time.Time
	lastErr  error
	// Gate earns a session; nil = TABChromeGate. Replaceable in tests.
	Gate func(ctx context.Context) (string, []transport.PassCookie, error)
	now  func() time.Time
}

// Configure makes sch speak to TAB as Chrome with this session.
func (s *TABSession) Configure(sch *transport.Scheduler) error {
	return sch.UseChromeTLS(&s.Pass)
}

func (s *TABSession) clock() time.Time {
	if s.now != nil {
		return s.now()
	}
	return time.Now()
}

// Gen is the current session's generation (sent with a request, handed back
// to Rejected).
func (s *TABSession) Gen() uint64 { g, _, _ := s.Pass.State(); return g }

// IsBlock reports whether err means Chrome itself was refused.
func (*TABSession) IsBlock(err error) bool { return errors.Is(err, ErrTABBlocked) }

// Ensure earns a session if none is held or it is past tabPassMaxAge.
func (s *TABSession) Ensure(ctx context.Context) error {
	_, ok, earned := s.Pass.State()
	if ok && s.clock().Sub(earned) < tabPassMaxAge {
		return nil
	}
	return s.renew(ctx, 0, false)
}

// Rejected reports a 403 on session gen: earn a new one unless another
// request already did. nil = retry the request.
func (s *TABSession) Rejected(ctx context.Context, gen uint64) error {
	return s.renew(ctx, gen, true)
}

func (s *TABSession) renew(ctx context.Context, gen uint64, rejected bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	cur, ok, earned := s.Pass.State()
	now := s.clock()
	if rejected && cur != gen && ok {
		return nil // already renewed since that request was sent
	}
	if !rejected && ok && now.Sub(earned) < tabPassMaxAge {
		return nil // renewed while we waited
	}
	if !s.lastGate.IsZero() && now.Sub(s.lastGate) < tabRegateGap {
		if !rejected && ok {
			return nil // ageing but still held: keep using it
		}
		if s.lastErr != nil {
			return s.lastErr
		}
		return fmt.Errorf("TAB 403 with a fresh Chrome session; next Chrome pass after %s", s.lastGate.Add(tabRegateGap).Format("15:04:05"))
	}
	s.lastGate = now
	gate := s.Gate
	if gate == nil {
		gate = TABChromeGate
	}
	gctx, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()
	ua, cookies, err := gate(gctx)
	if err != nil {
		s.lastErr = err
		if errors.Is(err, ErrTABBlocked) {
			s.Pass.Clear()
		}
		log.Printf("tab: Chrome gate failed: %v", err)
		return err
	}
	s.lastErr = nil
	s.Pass.Set(ua, cookies, s.clock())
	log.Printf("tab: Chrome gate passed (%d cookies)", len(cookies))
	return nil
}

func tabProfile() string {
	base := os.Getenv("LOCALAPPDATA")
	if base == "" {
		base = os.TempDir()
	}
	return filepath.Join(base, "bookviewer-go", "tab-chrome")
}

// TABChromeGate opens TAB in a real Chrome, waits for Akamai's sensor, checks
// the API answers the page, and returns Chrome's UA and tab.com.au cookies.
func TABChromeGate(ctx context.Context) (string, []transport.PassCookie, error) {
	r, err := launchChrome(ctx, "TAB gate", tabProfile(), "1280,900")
	if err != nil {
		return "", nil, err
	}
	defer r.Close()
	if _, err := r.page.call(ctx, "Page.navigate", map[string]any{"url": tabGatePage}); err != nil {
		return "", nil, fmt.Errorf("TAB gate: open %s: %w", tabGatePage, err)
	}
	// Akamai's sensor posts within a few seconds of load (_abck then validates).
	// Probe only after the page settles: a too-early API call from the page
	// would itself count against the session.
	settle := time.After(8 * time.Second)
	lastStatus, shown := "", ""
	// Akamai's 403 carries no CORS headers, so the page's fetch of it fails as
	// "TypeError: Failed to fetch", not a status (caught live 2026-12-08
	// 22:45: the IP blocked again after ~950 requests in 32 min, TAB's own page
	// showed "Uh Oh! Something went wrong", and this gate didn't call it a
	// block -- so the feed kept knocking instead of parking).
	refused := func() bool {
		return lastStatus == "403" || strings.Contains(lastStatus, "Failed to fetch")
	}
	for {
		select {
		case <-ctx.Done():
			if refused() {
				return "", nil, fmt.Errorf("TAB gate: Chrome's API fetch refused (%q, page %q): %w", lastStatus, shown, ErrTABBlocked)
			}
			return "", nil, fmt.Errorf("TAB gate: API never answered Chrome (last %q, page %q): %w", lastStatus, shown, ctx.Err())
		case <-r.exited:
			return "", nil, fmt.Errorf("TAB gate: Chrome closed")
		case <-settle:
			settle = nil
		case <-time.After(3 * time.Second):
		}
		if v, err := r.eval(ctx, `document.title + " | " + (document.body ? document.body.innerText.slice(0, 200).replace(/\s+/g, " ") : "")`); err == nil {
			shown = fmt.Sprint(v)
		}
		if settle != nil {
			continue
		}
		v, err := r.eval(ctx, `fetch("`+tabGateProbe+`", {credentials: "include"}).then(r => String(r.status)).catch(e => "error " + e)`)
		if err != nil {
			lastStatus = err.Error()
			continue
		}
		lastStatus = fmt.Sprint(v)
		if lastStatus != "200" {
			if refused() && strings.Contains(shown, "Something went wrong") {
				return "", nil, fmt.Errorf("TAB gate: TAB's page failed and its API refused Chrome (%q): %w", lastStatus, ErrTABBlocked)
			}
			continue
		}
		raw, err := r.conn.call(ctx, "Storage.getCookies", nil)
		if err != nil {
			return "", nil, fmt.Errorf("TAB gate: cookies: %w", err)
		}
		cookies, err := parseCDPCookies(raw, "tab.com.au")
		if err != nil {
			return "", nil, fmt.Errorf("TAB gate: cookies: %w", err)
		}
		if len(cookies) == 0 {
			return "", nil, fmt.Errorf("TAB gate: Chrome holds no tab.com.au cookies")
		}
		return r.ua, cookies, nil
	}
}

// parseCDPCookies keeps Storage.getCookies' cookies under domain suffix.
func parseCDPCookies(raw []byte, suffix string) ([]transport.PassCookie, error) {
	var got struct {
		Cookies []struct {
			Name    string  `json:"name"`
			Value   string  `json:"value"`
			Domain  string  `json:"domain"`
			Expires float64 `json:"expires"`
			Session bool    `json:"session"`
		} `json:"cookies"`
	}
	if err := json.Unmarshal(raw, &got); err != nil {
		return nil, err
	}
	out := []transport.PassCookie{}
	for _, c := range got.Cookies {
		d := strings.TrimPrefix(strings.ToLower(c.Domain), ".")
		if d != suffix && !strings.HasSuffix(d, "."+suffix) {
			continue
		}
		pc := transport.PassCookie{Name: c.Name, Value: c.Value, Domain: c.Domain}
		if !c.Session && c.Expires > 0 {
			pc.Expires = time.Unix(int64(c.Expires), 0)
		}
		out = append(out, pc)
	}
	return out, nil
}
