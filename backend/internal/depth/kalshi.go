package depth

import (
	"bookviewer/internal/board"
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
)

// KalshiStream keeps every Kalshi contract on the board live off Kalshi's
// authenticated websocket (wss://api.elections.kalshi.com/trade-api/ws/v2,
// orderbook_delta channel). Checked live 2026-11-11:
//
//   - the handshake is signed exactly like a REST GET of /trade-api/ws/v2;
//   - subscribe {"cmd":"subscribe","params":{"channels":["orderbook_delta"],
//     "market_tickers":[...]}} answers {"type":"subscribed","msg":{"sid":N}};
//   - each market then gets an "orderbook_snapshot" whose yes_dollars_fp /
//     no_dollars_fp are the RESTING BIDS on each side as [["0.4600","543.47"]]
//     (price $, contracts), then "orderbook_delta"s {price_dollars, delta_fp,
//     side} -- a level's contracts change by delta_fp;
//   - every message on a sid carries seq; a gap means a lost delta, so the
//     socket is dropped and every book re-snapshotted;
//   - {"cmd":"update_subscription","params":{"sids":[N],"action":
//     "add_markets"|"delete_markets","market_tickers":[...]}} changes the set
//     on the open socket (answered {"type":"ok"}), so new markets never
//     cost a reconnect.
//
// A contract's Yes ASK is 1 - best No bid (buying Yes fills against the No
// bids), so "T|yes" = Bids: yes bids, Asks: flipped no bids, and "T|no" the
// mirror -- the same convention as the REST depth poller (rest.go), whose
// reads remain the fallback while the socket is down.
//
// Books are attached on change at most every kalshiFlush, and every book is
// re-stamped every kalshiRestamp while the socket is up (a quiet book on a
// live socket is current); the engine treats a Kalshi book younger than
// streamedBookFresh as the price itself.
const (
	kalshiWS        = "wss://api.elections.kalshi.com/trade-api/ws/v2"
	kalshiFlush     = time.Second
	kalshiRestamp   = time.Minute
	kalshiResync    = 10 * time.Second
	kalshiBatchSize = 500
)

type KalshiStreamStats struct {
	Wanted     int       `json:"wanted"`
	Subscribed int       `json:"subscribed"`
	Booked     int       `json:"booked"`
	Connected  bool      `json:"connected"`
	Connects   int       `json:"connects"`
	SeqGaps    int       `json:"seq_gaps"`
	Messages   uint64    `json:"messages"`
	LastMsg    time.Time `json:"last_message"`
	LastError  string    `json:"last_error,omitempty"`
}

type KalshiStream struct {
	Engine *engine.Engine
	// Sign signs the handshake (kalshiauth.Signer.Sign). The channel needs an
	// API key; without one the stream never starts.
	Sign  func(*http.Request) error
	mu    sync.RWMutex
	stats KalshiStreamStats
	wg    sync.WaitGroup
}

type kalshiBook struct{ yes, no map[float64]float64 }

func (s *KalshiStream) Status() KalshiStreamStats {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.stats
}
func (s *KalshiStream) Start(ctx context.Context) {
	if s.Sign == nil {
		return
	}
	s.wg.Add(1)
	go func() { defer s.wg.Done(); s.run(ctx) }()
}
func (s *KalshiStream) Wait() { s.wg.Wait() }

// wanted = every Kalshi instrument quoted on the board right now.
func (s *KalshiStream) wanted(now time.Time) map[string]bool {
	out := map[string]bool{}
	markets, _ := board.Shared(s.Engine, now, board.MaxAge)
	for _, m := range markets {
		q, ok := m.Quotes["kalshi"]
		if !ok {
			continue
		}
		for _, l := range q.Legs {
			if t, _, ok := strings.Cut(l.Ref, "|"); ok && t != "" {
				out[t] = true
			}
		}
	}
	return out
}
func (s *KalshiStream) run(ctx context.Context) {
	backoff := time.Second
	for ctx.Err() == nil {
		// Nothing to stream yet (the board is still loading): wait, don't dial.
		if len(s.wanted(time.Now())) == 0 {
			if !sleepCtx(ctx, kalshiResync) {
				return
			}
			continue
		}
		start := time.Now()
		err := s.connect(ctx)
		if ctx.Err() != nil {
			return
		}
		s.mu.Lock()
		s.stats.Connected = false
		s.stats.Subscribed = 0
		s.stats.Booked = 0
		s.stats.LastError = fmt.Sprint(err)
		s.mu.Unlock()
		if time.Since(start) > time.Minute {
			backoff = time.Second
		}
		if !sleepCtx(ctx, backoff) {
			return
		}
		backoff = min(30*time.Second, backoff*2)
	}
}
func sleepCtx(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return true
	}
}

type kalshiMsg struct {
	Type string `json:"type"`
	ID   int    `json:"id"`
	SID  int    `json:"sid"`
	Seq  int64  `json:"seq"`
	Msg  struct {
		SID          int         `json:"sid"`
		Code         int         `json:"code"`
		Text         string      `json:"msg"`
		MarketTicker string      `json:"market_ticker"`
		Yes          [][2]string `json:"yes_dollars_fp"`
		No           [][2]string `json:"no_dollars_fp"`
		Price        string      `json:"price_dollars"`
		Delta        string      `json:"delta_fp"`
		Side         string      `json:"side"`
	} `json:"msg"`
}

func (s *KalshiStream) connect(ctx context.Context) error {
	req, err := http.NewRequest(http.MethodGet, "https://api.elections.kalshi.com/trade-api/ws/v2", nil)
	if err != nil {
		return err
	}
	if err = s.Sign(req); err != nil {
		return err
	}
	dialCtx, cancelDial := context.WithTimeout(ctx, 20*time.Second)
	conn, _, err := websocket.Dial(dialCtx, kalshiWS, &websocket.DialOptions{HTTPHeader: req.Header})
	cancelDial()
	if err != nil {
		return err
	}
	defer conn.CloseNow()
	conn.SetReadLimit(32 << 20)
	child, cancel := context.WithCancel(ctx)
	defer cancel()
	s.mu.Lock()
	s.stats.Connected = true
	s.stats.Connects++
	s.mu.Unlock()

	nextID := 0
	send := func(cmd string, params map[string]any) error {
		nextID++
		raw, _ := json.Marshal(map[string]any{"id": nextID, "cmd": cmd, "params": params})
		wctx, wcancel := context.WithTimeout(child, 10*time.Second)
		defer wcancel()
		return conn.Write(wctx, websocket.MessageText, raw)
	}

	type incoming struct {
		raw []byte
		err error
	}
	in := make(chan incoming, 256)
	go func() {
		for {
			_, raw, err := conn.Read(child)
			select {
			case in <- incoming{raw, err}:
			case <-child.Done():
				return
			}
			if err != nil {
				return
			}
		}
	}()
	// Keepalive: Kalshi pings us (coder/websocket answers automatically); our
	// own ping finds a dead socket the read would otherwise wait on forever.
	go func() {
		t := time.NewTicker(20 * time.Second)
		defer t.Stop()
		for {
			select {
			case <-child.Done():
				return
			case <-t.C:
				pctx, pcancel := context.WithTimeout(child, 15*time.Second)
				err := conn.Ping(pctx)
				pcancel()
				if err != nil {
					cancel()
					return
				}
			}
		}
	}()

	sid := 0
	subscribed := map[string]bool{} // tickers sent (subscribe or add)
	pendingAdd := []string{}        // queued until the first subscribe is acked
	books := map[string]*kalshiBook{}
	written := map[string]domain.Depth{}
	dirty := map[string]bool{}
	var lastSeq int64

	resync := func(now time.Time) error {
		want := s.wanted(now)
		add, del := []string{}, []string{}
		for t := range want {
			if !subscribed[t] {
				add = append(add, t)
			}
		}
		for t := range subscribed {
			if !want[t] {
				del = append(del, t)
			}
		}
		sort.Strings(add)
		sort.Strings(del)
		if sid == 0 {
			// First subscribe carries one batch; the rest are added once its
			// sid is known.
			if len(subscribed) == 0 && len(add) > 0 {
				first := add[:min(kalshiBatchSize, len(add))]
				if err := send("subscribe", map[string]any{"channels": []string{"orderbook_delta"}, "market_tickers": first}); err != nil {
					return err
				}
				for _, t := range first {
					subscribed[t] = true
				}
				pendingAdd = append([]string{}, add[len(first):]...)
			}
		} else {
			add = append(pendingAdd, add...)
			pendingAdd = nil
			for i := 0; i < len(add); i += kalshiBatchSize {
				chunk := add[i:min(i+kalshiBatchSize, len(add))]
				if err := send("update_subscription", map[string]any{"sids": []int{sid}, "action": "add_markets", "market_tickers": chunk}); err != nil {
					return err
				}
				for _, t := range chunk {
					subscribed[t] = true
				}
			}
			for i := 0; i < len(del); i += kalshiBatchSize {
				chunk := del[i:min(i+kalshiBatchSize, len(del))]
				if err := send("update_subscription", map[string]any{"sids": []int{sid}, "action": "delete_markets", "market_tickers": chunk}); err != nil {
					return err
				}
				for _, t := range chunk {
					delete(subscribed, t)
					delete(books, t)
					delete(dirty, t)
					delete(written, t+"|yes")
					delete(written, t+"|no")
				}
			}
		}
		s.mu.Lock()
		s.stats.Wanted = len(want)
		s.stats.Subscribed = len(subscribed)
		s.stats.Booked = len(books)
		s.mu.Unlock()
		return nil
	}
	if err = resync(time.Now()); err != nil {
		return err
	}

	flush := func(now time.Time, all bool) {
		ds := []domain.Depth{}
		for t, b := range books {
			if !all && !dirty[t] {
				continue
			}
			yes, no := levelsOf(b.yes), levelsOf(b.no)
			for _, d := range []domain.Depth{
				{Venue: "kalshi", Ref: t + "|yes", At: now.UTC(), Bids: top(yes, true), Asks: top(flip(no), false)},
				{Venue: "kalshi", Ref: t + "|no", At: now.UTC(), Bids: top(no, true), Asks: top(flip(yes), false)},
			} {
				old, seen := written[d.Ref]
				if !all && seen && reflect.DeepEqual(old.Bids, d.Bids) && reflect.DeepEqual(old.Asks, d.Asks) {
					continue
				}
				ds = append(ds, d)
			}
		}
		if len(ds) == 0 {
			dirty = map[string]bool{}
			return
		}
		if err := s.Engine.AttachDepth(child, ds); err != nil {
			// Keep the books dirty; the next flush retries.
			s.mu.Lock()
			s.stats.LastError = "attach: " + err.Error()
			s.mu.Unlock()
			return
		}
		for _, d := range ds {
			written[d.Ref] = d
		}
		dirty = map[string]bool{}
	}

	flushT := time.NewTicker(kalshiFlush)
	defer flushT.Stop()
	restampT := time.NewTicker(kalshiRestamp)
	defer restampT.Stop()
	resyncT := time.NewTicker(kalshiResync)
	defer resyncT.Stop()
	for {
		var raw []byte
		select {
		case <-child.Done():
			return fmt.Errorf("kalshi socket closed: %w", child.Err())
		case now := <-flushT.C:
			flush(now, false)
			continue
		case now := <-restampT.C:
			flush(now, true)
			continue
		case now := <-resyncT.C:
			if err := resync(now); err != nil {
				return err
			}
			continue
		case got := <-in:
			if got.err != nil {
				return got.err
			}
			raw = got.raw
		}
		var m kalshiMsg
		if err := json.Unmarshal(raw, &m); err != nil {
			return fmt.Errorf("kalshi message: %w", err)
		}
		s.mu.Lock()
		s.stats.Messages++
		s.stats.LastMsg = time.Now()
		s.mu.Unlock()
		// seq runs per sid across EVERY message on it, "ok" replies included
		// (seen live: the update_subscription ok was seq 7 between deltas).
		if m.Seq != 0 {
			if lastSeq != 0 && m.Seq != lastSeq+1 {
				s.mu.Lock()
				s.stats.SeqGaps++
				s.mu.Unlock()
				return fmt.Errorf("kalshi seq gap %d -> %d", lastSeq, m.Seq)
			}
			lastSeq = m.Seq
		}
		switch m.Type {
		case "subscribed":
			sid = m.Msg.SID
			if err := resync(time.Now()); err != nil {
				return err
			}
		case "error":
			s.mu.Lock()
			s.stats.LastError = fmt.Sprintf("kalshi error %d: %s", m.Msg.Code, m.Msg.Text)
			s.mu.Unlock()
		case "orderbook_snapshot", "orderbook_delta":
			t := m.Msg.MarketTicker
			if !subscribed[t] {
				continue
			}
			if m.Type == "orderbook_snapshot" {
				b := &kalshiBook{yes: map[float64]float64{}, no: map[float64]float64{}}
				for _, l := range m.Msg.Yes {
					if p, q := number(l[0]), number(l[1]); p > 0 && q > 0 {
						b.yes[p] = q
					}
				}
				for _, l := range m.Msg.No {
					if p, q := number(l[0]), number(l[1]); p > 0 && q > 0 {
						b.no[p] = q
					}
				}
				books[t] = b
			} else {
				b := books[t]
				if b == nil {
					continue
				}
				side := b.yes
				if m.Msg.Side == "no" {
					side = b.no
				}
				p := number(m.Msg.Price)
				q := side[p] + number(m.Msg.Delta)
				if q <= 1e-9 {
					delete(side, p)
				} else {
					side[p] = q
				}
			}
			dirty[t] = true
		}
	}
}
func levelsOf(side map[float64]float64) [][2]float64 {
	out := make([][2]float64, 0, len(side))
	for p, q := range side {
		out = append(out, [2]float64{p, q})
	}
	return out
}
