package ptoauth

// Production session ownership: one persistent identity, one state lock, signed
// requests only. All sockets share ticket renewal and serialized proof state.
import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
)

type Rejected struct{ Message string }

func (e *Rejected) Error() string { return e.Message }

// Transient is a request that never got an HTTP answer (timeout, reset, DNS,
// TLS). The server refused nothing, so callers may retry it later with backoff.
// Anything the server did answer -- any status, GraphQL error or challenge --
// stays a terminal Rejected. Caught live 2026-11-09: one timed-out player
// lookup was wrapped as Rejected and stopped the whole feed for good.
type Transient struct {
	Message string
	Err     error
}

func (e *Transient) Error() string {
	if e.Err == nil {
		return e.Message
	}
	return e.Message + ": " + e.Err.Error()
}
func (e *Transient) Unwrap() error { return e.Err }

// OriginUnanswered reports a Cloudflare 52x status: Cloudflare answered
// because PickTheOdds' origin did not (down, refused the edge, timed out, TLS
// to origin failed). PTO itself refused nothing, so it is Transient like a
// timeout. Caught live 2026-11-12: one catalogue 522 at 05:19 stopped the feed
// for the rest of the night.
//
// 502/503/504 (bad gateway / unavailable / gateway timeout) are the same
// class from PTO's own load balancer: no backend was there to refuse us, so
// they are retried too. Caught live 2026-11-13 21:11Z: every socket dropped
// at once (a PTO deploy/restart) and the reconnect's one 503 stopped the feed
// for 6+ hours. Retrying can't run away: failed upgrades are not socket opens,
// so the 12-per-15-min device budget is untouched, and the stream waits 30s
// between attempts. A plain 500 (the app answered with an error) and every
// 4xx stay terminal.
func OriginUnanswered(status int) bool {
	return (status >= 502 && status <= 504) || (status >= 520 && status <= 526) || status == 530
}

// Wait is a socket refusal that only means "not now": PTO's per-device
// connection cap (ws_connection_cap), or our own 12-opens-per-15-min budget.
// The caller backs off (at least RetryAfter, when set) and tries again; it is
// never a reason to stop the feed. Caught live 2026-11-15 15:38Z: all three
// sockets dropped at once, reconnected together 30s later while PTO still
// counted the dead ones, got "Too many open connections from this device",
// and the feed treated it as terminal -- down 9+ hours.
type Wait struct {
	Message    string
	RetryAfter time.Duration
}

func (e *Wait) Error() string { return e.Message }

// connectionCap reports PTO's per-device socket cap. Observed live both as a
// WebSocket "error" before connection_ack (code ws_connection_cap) and as a
// subscription error carrying only the message.
func connectionCap(d graphQLError) bool {
	return d.Code == "ws_connection_cap" || d.Extensions.Code == "ws_connection_cap" ||
		strings.Contains(strings.ToLower(d.Message), "too many open connections")
}

type Session struct {
	mu       sync.Mutex
	signer   *Signer
	state    NativeState
	path     string
	ticket   string
	closed   bool
	lock     *os.File
	renewals int
	expires  time.Time
}

func OpenSession(dir, profile string) (*Session, error) {
	p := filepath.Join(dir, "runtime.json")
	f, err := openSessionLock(p + ".lock")
	if err != nil {
		return nil, errors.New("PickTheOdds runtime is owned by another process")
	}
	s := &Session{path: p, lock: f}
	s.signer, err = Load(filepath.Join(dir, "native.pem"))
	if err == nil {
		s.state, err = LoadNativeState(p, s.signer)
	}
	if err == nil && profile != "" {
		s.state.Profile, err = LoadRuntimeProfile(profile)
	}
	if err != nil {
		f.Close()
		os.Remove(p + ".lock")
		return nil, err
	}
	return s, nil
}

func (s *Session) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return nil
	}
	s.closed = true
	err := s.state.Save(s.path)
	if s.lock != nil {
		_ = s.lock.Close()
	}
	os.Remove(s.path + ".lock")
	return err
}

func (s *Session) ticketLocked(ctx context.Context) error {
	if s.closed {
		return errors.New("PickTheOdds session closed")
	}
	now := time.Now().Add(time.Duration(s.state.ClockOffsetMS) * time.Millisecond)
	if s.ticket != "" {
		t, err := ParseTicket(s.ticket, s.signer, now)
		if err != nil {
			return &Rejected{"PickTheOdds ticket expired; restart session explicitly"}
		}
		if t.Metadata.Expires.After(now.Add(2 * time.Minute)) {
			return nil
		}
		_, raw, err := s.signer.Issue(ctx, &s.state, s.ticket)
		if err != nil {
			// The current ticket is still valid; a renewal that never reached the
			// server can be tried again before it expires.
			var transient *Transient
			if errors.As(err, &transient) {
				return &Transient{Message: "PickTheOdds signed renewal failed", Err: err}
			}
			return &Rejected{"PickTheOdds signed renewal failed: " + err.Error()}
		}
		s.ticket = raw
		s.renewals++
	} else {
		_, _, raw, err := s.signer.BootstrapAndIssue(ctx, &s.state)
		if err != nil {
			return &Rejected{"PickTheOdds signed bootstrap failed: " + err.Error()}
		}
		s.ticket = raw
	}
	if t, err := ParseTicket(s.ticket, s.signer, time.Now().Add(time.Duration(s.state.ClockOffsetMS)*time.Millisecond)); err == nil {
		s.expires = t.Metadata.Expires
	}
	return s.state.Save(s.path)
}

func (s *Session) TicketStatus() (time.Time, int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.expires, s.renewals
}

func (s *Session) Query(ctx context.Context, operation, query string, variables any) (map[string]json.RawMessage, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := s.ticketLocked(ctx); err != nil {
		return nil, err
	}
	r, err := s.signer.readGraphQL(ctx, &s.state, s.ticket, map[string]any{"operationName": operation, "query": query, "variables": variables})
	if save := s.state.Save(s.path); err == nil {
		err = save
	}
	// No automated retries of HTTP/GraphQL rejections (including rate caps).
	// A request that got no answer at all is passed on as Transient.
	if err != nil {
		var transient *Transient
		if errors.As(err, &transient) {
			return nil, transient
		}
		return nil, &Rejected{err.Error()}
	}
	return r, nil
}

func (s *Session) auth(ctx context.Context) (map[string]string, string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := s.ticketLocked(ctx); err != nil {
		return nil, "", err
	}
	_, ip, err := priorTicket(s.ticket, s.signer, time.Now().Add(time.Duration(s.state.ClockOffsetMS)*time.Millisecond))
	if err != nil {
		return nil, "", err
	}
	proof, err := s.signer.NativeProof(ctx, "GET", socketURL, ip, &s.state)
	if err != nil {
		return nil, "", err
	}
	if err = s.state.Save(s.path); err != nil {
		return nil, "", err
	}
	return map[string]string{"pto_auth": proof, "session_ticket": s.ticket}, s.state.UserAgent(), nil
}

type Subscription struct{ League, Game, Category string }

func (s Subscription) Key() string { return s.League + ":" + s.Game + ":" + s.Category }

// Stream holds at most 40 raw topics, reconciles in place, and always starts
// from a full snapshot after reconnect. No cached price survives a disconnect.
// Returning true from onFrame requests a fresh full snapshot for that topic.
func (s *Session) Stream(ctx context.Context, plans <-chan []Subscription, onFrame func(Subscription, json.RawMessage) bool, onAlive func()) error {
	auth, ua, err := s.auth(ctx)
	if err != nil {
		return err
	}
	s.mu.Lock()
	now := time.Now().UnixMilli()
	var recent []int64
	for _, t := range s.state.SocketOpens {
		if now-t < 15*60*1000 {
			recent = append(recent, t)
		}
	}
	if len(recent) >= 12 {
		s.mu.Unlock()
		// Wait until enough opens age out of the window for one more.
		sort.Slice(recent, func(i, j int) bool { return recent[i] < recent[j] })
		free := time.Duration(recent[len(recent)-12]+15*60*1000-now)*time.Millisecond + time.Second
		return &Wait{"PickTheOdds reconnect budget exhausted; waiting without opening more sockets", free}
	}
	thumb := s.signer.Thumbprint()
	s.mu.Unlock()
	header := http.Header{"User-Agent": {ua}, "Origin": {"https://picktheodds.app"}, "X-PTO-Auth": {auth["pto_auth"]}, "X-Session-Ticket": {auth["session_ticket"]}, "Cookie": {"pto_dk=" + thumb}}
	dial, cancel := context.WithTimeout(ctx, 15*time.Second)
	conn, response, err := websocket.Dial(dial, socketURL, &websocket.DialOptions{HTTPHeader: header, Subprotocols: []string{"graphql-transport-ws"}})
	cancel()
	if err != nil {
		if response != nil && OriginUnanswered(response.StatusCode) {
			return fmt.Errorf("PickTheOdds WebSocket HTTP %d (origin unreachable)", response.StatusCode)
		}
		if response != nil && response.StatusCode >= 400 {
			return &Rejected{fmt.Sprintf("PickTheOdds WebSocket HTTP %d", response.StatusCode)}
		}
		return errors.New("PickTheOdds socket transport failed")
	}
	defer conn.Close(websocket.StatusNormalClosure, "collector stopping")
	conn.SetReadLimit(32 << 20)
	if conn.Subprotocol() != "graphql-transport-ws" {
		return &Rejected{"PickTheOdds wrong socket subprotocol"}
	}
	opened := time.Now()
	s.mu.Lock()
	s.state.recordSocketOpen()
	err = s.state.Save(s.path)
	s.mu.Unlock()
	if err != nil {
		return err
	}
	write := func(v any) error {
		b, e := json.Marshal(v)
		if e != nil {
			return e
		}
		w, stop := context.WithTimeout(ctx, 10*time.Second)
		defer stop()
		return conn.Write(w, websocket.MessageText, b)
	}
	// The init uses a distinct fresh proof from the upgrade.
	auth, _, err = s.auth(ctx)
	if err != nil {
		return err
	}
	if err = write(map[string]any{"type": "connection_init", "payload": auth}); err != nil {
		return err
	}
	type packet struct {
		body []byte
		err  error
	}
	reads := make(chan packet, 1)
	readCtx, stopRead := context.WithCancel(ctx)
	defer stopRead()
	go func() {
		for {
			_, b, e := conn.Read(readCtx)
			select {
			case reads <- packet{b, e}:
			case <-readCtx.Done():
				return
			}
			if e != nil {
				return
			}
		}
	}()
	active := map[string]Subscription{}
	byKey := map[string]string{}
	desired := map[string]Subscription{}
	seq := 0
	acked := false
	ackTimer := time.NewTimer(8 * time.Second)
	defer ackTimer.Stop()
	idle := time.NewTimer(45 * time.Second)
	defer idle.Stop()
	tick := time.NewTicker(250 * time.Millisecond)
	defer tick.Stop()
	resynced := map[string]time.Time{}
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ackTimer.C:
			if !acked {
				return errors.New("PickTheOdds acknowledgement timed out")
			}
		case <-idle.C:
			return errors.New("PickTheOdds socket heartbeat timed out")
		case plan := <-plans:
			if len(plan) > 40 {
				return errors.New("PickTheOdds internal plan exceeds 40 topics")
			}
			desired = map[string]Subscription{}
			for _, p := range plan {
				desired[p.Key()] = p
			}
		case <-tick.C:
			if !acked {
				continue
			}
			for id, p := range active {
				if _, ok := desired[p.Key()]; !ok {
					if err = write(map[string]any{"id": id, "type": "complete"}); err != nil {
						return err
					}
					delete(active, id)
					delete(byKey, p.Key())
				}
			}
			keys := []string{}
			for key := range desired {
				if byKey[key] == "" {
					keys = append(keys, key)
				}
			}
			sort.Strings(keys)
			if len(keys) > 0 {
				p := desired[keys[0]]
				seq++
				id := fmt.Sprintf("pto-%d", seq)
				if err = write(map[string]any{"id": id, "type": "subscribe", "payload": map[string]any{"operationName": "BetCacheDeltasSubscription", "query": oddsSubscription, "variables": map[string]any{"r": map[string]any{"l": p.League, "g": p.Game, "t": p.Category}}}}); err != nil {
					return err
				}
				active[id] = p
				byKey[p.Key()] = id
			}
		case r := <-reads:
			if r.err != nil {
				code := websocket.CloseStatus(r.err)
				if code == 4401 || code == 4403 || code == 4408 || code == 4429 {
					return &Rejected{fmt.Sprintf("PickTheOdds socket rejected (%d)", code)}
				}
				return errors.New("PickTheOdds socket disconnected (" + closeDetail(r.err) + ", up " + time.Since(opened).Round(time.Second).String() + ")")
			}
			if !idle.Stop() {
				select {
				case <-idle.C:
				default:
				}
			}
			idle.Reset(45 * time.Second)
			var m struct {
				Type, ID string
				Payload  json.RawMessage
			}
			if json.Unmarshal(r.body, &m) != nil {
				return errors.New("PickTheOdds invalid socket JSON")
			}
			switch m.Type {
			case "connection_ack":
				if acked {
					return &Rejected{"PickTheOdds duplicate acknowledgement"}
				}
				acked = true
				ackTimer.Stop()
				onAlive()
			case "ping":
				var echo map[string]any
				if len(m.Payload) > 0 && string(m.Payload) != "null" {
					if json.Unmarshal(m.Payload, &echo) != nil {
						return errors.New("invalid PickTheOdds ping")
					}
				}
				if echo == nil {
					echo = map[string]any{}
				}
				a, _, e := s.auth(ctx)
				if e != nil {
					return e
				}
				for k, v := range a {
					echo[k] = v
				}
				if err = write(map[string]any{"type": "pong", "payload": echo}); err != nil {
					return err
				}
				onAlive()
			case "error":
				if d := graphQLDiagnostic(m.Payload); connectionCap(d) {
					return &Wait{Message: "PickTheOdds device connection cap: " + d.Message}
				}
				return &Rejected{"PickTheOdds subscription rejected: " + safeGraphQLErrors(m.Payload)}
			case "complete":
				if _, ok := active[m.ID]; ok {
					return &Rejected{"PickTheOdds active subscription ended"}
				}
			case "next":
				if !acked {
					return &Rejected{"PickTheOdds data before acknowledgement"}
				}
				p, ok := active[m.ID]
				if !ok {
					continue
				}
				if _, wanted := desired[p.Key()]; !wanted {
					continue
				}
				var body struct {
					Data   map[string]json.RawMessage
					Errors json.RawMessage
				}
				if json.Unmarshal(m.Payload, &body) != nil {
					return errors.New("PickTheOdds invalid data")
				}
				if len(body.Errors) > 0 && string(body.Errors) != "null" && string(body.Errors) != "[]" {
					return &Rejected{"PickTheOdds data rejected: " + safeGraphQLErrors(body.Errors)}
				}
				raw := body.Data["bcd"]
				if len(raw) == 0 || string(raw) == "null" {
					return errors.New("PickTheOdds missing delta")
				}
				if onFrame(p, raw) {
					if time.Since(resynced[p.Key()]) < time.Minute {
						return &Rejected{"PickTheOdds repeated delta discontinuity"}
					}
					resynced[p.Key()] = time.Now()
					if err = write(map[string]any{"id": m.ID, "type": "complete"}); err != nil {
						return err
					}
					delete(active, m.ID)
					delete(byKey, p.Key())
				}
				onAlive()
			}
		}
	}
}

// How a socket ended, for the log: PTO's close frame (code + reason, which
// PTO writes itself) or the transport failure. Until 2026-11-21 every drop
// read just "socket disconnected", ~hourly per socket, cause unknown.
func closeDetail(err error) string {
	var ce websocket.CloseError
	if errors.As(err, &ce) {
		d := fmt.Sprintf("close %d", int(ce.Code))
		if r := strings.TrimSpace(ce.Reason); r != "" {
			if len(r) > 80 {
				r = r[:80]
			}
			d += " " + strconv.Quote(r)
		}
		return d
	}
	msg := err.Error()
	if len(msg) > 120 {
		msg = msg[len(msg)-120:]
	}
	return "no close frame: " + msg
}
