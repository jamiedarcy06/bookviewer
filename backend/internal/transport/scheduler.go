// Package transport owns all outbound requests. Cooldowns, route budgets and
// cancellation are checked at dispatch, never before an uncoordinated sleep.
package transport

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/cookiejar"
	"strconv"
	"sync"
	"time"
)

type Stats struct {
	Authenticated bool      `json:"authenticated"`
	Requests      uint64    `json:"requests"`
	Limited       uint64    `json:"limited"`
	Failed        uint64    `json:"failed"`
	Queued        int       `json:"queued"`
	Cooldown      time.Time `json:"cooldown_until"`
	IntervalMS    int64     `json:"interval_ms"`
	LastError     string    `json:"last_error,omitempty"`
	LastErrorAt   time.Time `json:"last_error_at"`
}
type job struct {
	ctx      context.Context
	req      *http.Request
	priority int
	route    string
	enqueued time.Time
	done     chan response
}
type response struct {
	body []byte
	err  error
	at   time.Time
}
type Scheduler struct {
	// Configure before producers start. Zero keeps the normal 32 MiB bound.
	// Unabated's compressed league snapshots can expand beyond 200 MiB.
	MaxResponseBytes int64
	client           interface {
		Do(*http.Request) (*http.Response, error)
	}
	incoming       chan *job
	done           chan struct{}
	mu             sync.RWMutex
	stats          Stats
	base           time.Duration
	routes         map[string]time.Duration
	isolated       map[string]bool
	signer         func(*http.Request) error
	manualCooldown time.Time
}

// Cooldown lets a collector park repeated non-429 access failures across all
// sports. Requests already queued are subject to the same dispatch gate.
func (s *Scheduler) Cooldown(d time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	until := time.Now().Add(d)
	if until.After(s.manualCooldown) {
		s.manualCooldown = until
	}
}

func (s *Scheduler) SetSigner(fn func(*http.Request) error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.signer = fn
	s.stats.Authenticated = fn != nil
}

// Isolate is configured before producers start. Endpoint-specific origin
// throttles still share global pacing, but do not park unrelated board routes.
func (s *Scheduler) Isolate(route string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.isolated == nil {
		s.isolated = map[string]bool{}
	}
	s.isolated[route] = true
}

func New(ctx context.Context, interval time.Duration, routes map[string]time.Duration) *Scheduler {
	jar, _ := cookiejar.New(nil)
	s := &Scheduler{client: &http.Client{Jar: jar, Timeout: 20 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}, incoming: make(chan *job, 256), done: make(chan struct{}), base: interval, routes: routes}
	go s.run(ctx)
	return s
}

// UseHTTP1 is configured before producers start for hosts which reject the
// standard client's HTTP/2 connection. TLS verification remains unchanged.
func (s *Scheduler) UseHTTP1() {
	tr := http.DefaultTransport.(*http.Transport).Clone()
	tr.ForceAttemptHTTP2 = false
	if tr.TLSClientConfig == nil {
		tr.TLSClientConfig = &tls.Config{}
	} else {
		tr.TLSClientConfig = tr.TLSClientConfig.Clone()
	}
	tr.TLSClientConfig.NextProtos = []string{"http/1.1"}
	tr.TLSNextProto = map[string]func(string, *tls.Conn) http.RoundTripper{}
	s.client.(*http.Client).Transport = tr
}
func (s *Scheduler) Stats() Stats { s.mu.RLock(); defer s.mu.RUnlock(); return s.stats }
func (s *Scheduler) JSON(ctx context.Context, url string, headers map[string]string, route string, priority int, out any) (time.Time, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return time.Time{}, err
	}
	req.Header.Set("User-Agent", "Bookviewer/2 (read-only market data)")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	raw, at, err := s.Do(ctx, req, route, priority)
	if err == nil && len(bytes.TrimSpace(raw)) == 0 {
		// An empty 200 decodes as a bare "EOF", which read like a dropped
		// connection. Pinnacle/Sportsbet serve one occasionally (an origin
		// hiccup behind the CDN): one paced re-read clears it; a second empty
		// body is reported for what it is.
		raw, at, err = s.Do(ctx, req.Clone(ctx), route, priority)
		if err == nil && len(bytes.TrimSpace(raw)) == 0 {
			err = fmt.Errorf("empty response body from %s", req.URL.Host)
		}
	}
	if err != nil {
		return at, err
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	return at, decoder.Decode(out)
}

// Do uses the same pacing/cooldown queue for catalogue RPC, login and plain
// document reads. Collectors construct only read operations; no wagering API.
func (s *Scheduler) Do(ctx context.Context, req *http.Request, route string, priority int) ([]byte, time.Time, error) {
	j := &job{ctx: ctx, req: req, route: route, priority: priority, enqueued: time.Now(), done: make(chan response, 1)}
	select {
	case s.incoming <- j:
	case <-ctx.Done():
		return nil, time.Time{}, ctx.Err()
	case <-s.done:
		return nil, time.Time{}, fmt.Errorf("scheduler stopped")
	}
	select {
	case r := <-j.done:
		return r.body, r.at, r.err
	case <-ctx.Done():
		return nil, time.Time{}, ctx.Err()
	case <-s.done:
		return nil, time.Time{}, fmt.Errorf("scheduler stopped")
	}
}

func retryAfter(value string, now time.Time) time.Duration {
	if n, err := strconv.ParseFloat(value, 64); err == nil && n >= 0 {
		return time.Duration(n * float64(time.Second))
	}
	if t, err := http.ParseTime(value); err == nil && t.After(now) {
		return t.Sub(now)
	}
	return 30 * time.Second
}
func (s *Scheduler) run(ctx context.Context) {
	defer close(s.done)
	pending := []*job{}
	next := time.Time{}
	blocked := time.Time{}
	routeNext := map[string]time.Time{}
	routeBlocked := map[string]time.Time{}
	every := s.base
	lastEase := time.Now()
	for {
		now := time.Now()
		s.mu.RLock()
		external := s.manualCooldown
		s.mu.RUnlock()
		if external.After(blocked) {
			blocked = external
		}
		best := -1
		bestScore := 1e20
		wake := time.Second
		live := pending[:0]
		for _, j := range pending {
			if j.ctx.Err() == nil {
				live = append(live, j)
			}
		}
		pending = live
		for i, j := range pending {
			due := next
			if blocked.After(due) {
				due = blocked
			}
			if routeNext[j.route].After(due) {
				due = routeNext[j.route]
			}
			if routeBlocked[j.route].After(due) {
				due = routeBlocked[j.route]
			}
			if due.After(now) {
				if d := due.Sub(now); d < wake {
					wake = d
				}
				continue
			}
			score := float64(j.priority)*20 - now.Sub(j.enqueued).Seconds()
			if score < bestScore {
				best, bestScore = i, score
			}
		}
		s.mu.Lock()
		s.stats.Queued = len(pending)
		s.stats.Cooldown = blocked
		s.stats.IntervalMS = every.Milliseconds()
		s.mu.Unlock()
		if best < 0 {
			timer := time.NewTimer(wake)
			select {
			case j := <-s.incoming:
				pending = append(pending, j)
			case <-timer.C:
			case <-ctx.Done():
				timer.Stop()
				return
			}
			timer.Stop()
			continue
		}
		j := pending[best]
		pending = append(pending[:best], pending[best+1:]...)
		res := response{}
		s.mu.RLock()
		signer := s.signer
		s.mu.RUnlock()
		if signer != nil {
			if err := signer(j.req); err != nil {
				j.done <- response{err: err}
				continue
			}
		}
		resp, err := s.client.Do(j.req)
		at := time.Now()
		res.at = at
		if err == nil {
			limit := s.MaxResponseBytes
			if limit <= 0 {
				limit = 32 << 20
			}
			body, readErr := io.ReadAll(io.LimitReader(resp.Body, limit+1))
			if int64(len(body)) > limit {
				readErr = fmt.Errorf("response exceeds %d MiB; reduce page size", limit>>20)
			}
			resp.Body.Close()
			err = readErr
			if resp.StatusCode == 429 {
				d := retryAfter(resp.Header.Get("Retry-After"), at)
				s.mu.RLock()
				isolated := s.isolated[j.route]
				s.mu.RUnlock()
				if isolated {
					routeBlocked[j.route] = at.Add(max(d, 10*time.Second))
				} else {
					blocked = at.Add(d)
					every = min(every*2, max(s.base*8, time.Second))
				}
				err = fmt.Errorf("HTTP 429; retry after %s", d)
				s.mu.Lock()
				s.stats.Limited++
				s.mu.Unlock()
			} else if resp.StatusCode >= 400 {
				err = fmt.Errorf("HTTP %d: %.180s", resp.StatusCode, string(body))
			} else {
				res.body = body
				if at.Sub(lastEase) > 2*time.Minute {
					every = max(s.base, every*4/5)
					lastEase = at
				}
			}
		}
		next = at.Add(every)
		routeNext[j.route] = at.Add(s.routes[j.route])
		res.err = err
		s.mu.Lock()
		s.stats.Requests++
		if err != nil {
			s.stats.Failed++
			s.stats.LastError = err.Error()
			s.stats.LastErrorAt = time.Now().UTC()
		}
		s.mu.Unlock()
		j.done <- res
		// Accept arrivals after dispatch as well as while idle; pending requests age
		// into priority so a continuous hot feed cannot starve first observations.
		for {
			select {
			case x := <-s.incoming:
				pending = append(pending, x)
			default:
				goto drained
			}
		}
	drained:
	}
}
