package depth

import (
	"bookviewer/internal/board"
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"context"
	"encoding/json"
	"fmt"
	"github.com/coder/websocket"
	"reflect"
	"sort"
	"strconv"
	"sync"
	"time"
)

// ShardTokens caps the tokens on one socket. Polymarket silently ignores a
// subscribe frame past ~64KB (a token is ~80 bytes of JSON): live 2026-11-10,
// 700 tokens got 700 books, 800 got 1, 1000 got 0 -- with the socket still up
// and PONGing, so the stats read healthy while ~75% of tokens had no depth.
const ShardTokens = 500

type StreamStats struct {
	Wanted     int `json:"wanted"`
	Subscribed int `json:"subscribed"`
	// Booked = subscribed tokens Polymarket actually sent a book for on the
	// live sockets. Every subscribed token gets one (empty books too), so
	// Booked < Subscribed for long means a shard is being silently ignored.
	Booked    int    `json:"booked"`
	Uncovered int    `json:"uncovered"`
	Connected int    `json:"connected"`
	Shards    int    `json:"shards"`
	Messages  uint64 `json:"messages"`
	LastError string `json:"last_error,omitempty"`
}
type Stream struct {
	Engine    *engine.Engine
	MaxTokens int
	mu        sync.RWMutex
	stats     StreamStats
	wg        sync.WaitGroup
}
type orderbook struct {
	bids map[float64]float64
	asks map[float64]float64
	at   time.Time
}

func (s *Stream) Status() StreamStats { s.mu.RLock(); defer s.mu.RUnlock(); return s.stats }
func (s *Stream) Start(ctx context.Context) {
	s.wg.Add(1)
	go func() { defer s.wg.Done(); s.loop(ctx) }()
}
func (s *Stream) Wait() { s.wg.Wait() }
func (s *Stream) loop(ctx context.Context) {
	var active []string
	var stop context.CancelFunc
	var shardWG sync.WaitGroup
	defer func() {
		if stop != nil {
			stop()
		}
		shardWG.Wait()
	}()
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-ticker.C:
			hot := map[string]bool{}
			markets, rows := board.Shared(s.Engine, now, board.MaxAge)
			for _, r := range rows {
				hot[r.MarketID] = true
			}
			priority := map[string]int{}
			for _, m := range markets {
				q, ok := m.Quotes["polymarket"]
				if !ok {
					continue
				}
				rank := 2
				if hot[m.ID] {
					rank = 0
				} else if m.Fixture.Start.Sub(now) < 20*time.Minute {
					rank = 1
				}
				for _, l := range q.Legs {
					if l.Ref != "" {
						if old, ok := priority[l.Ref]; !ok || rank < old {
							priority[l.Ref] = rank
						}
					}
				}
			}
			tokens := make([]string, 0, len(priority))
			for t := range priority {
				tokens = append(tokens, t)
			}
			sort.Slice(tokens, func(i, j int) bool {
				if priority[tokens[i]] == priority[tokens[j]] {
					return tokens[i] < tokens[j]
				}
				return priority[tokens[i]] < priority[tokens[j]]
			})
			wanted := len(tokens)
			if s.MaxTokens > 0 && len(tokens) > s.MaxTokens {
				tokens = tokens[:s.MaxTokens]
			}
			sort.Strings(tokens)
			s.mu.Lock()
			s.stats.Wanted = wanted
			s.stats.Subscribed = len(tokens)
			s.stats.Uncovered = wanted - len(tokens)
			s.stats.Shards = (len(tokens) + ShardTokens - 1) / ShardTokens
			s.mu.Unlock()
			if reflect.DeepEqual(tokens, active) {
				continue
			}
			if stop != nil {
				stop()
				shardWG.Wait()
			}
			active = tokens
			var child context.Context
			child, stop = context.WithCancel(ctx)
			defer stop()
			for i := 0; i < len(tokens); i += ShardTokens {
				chunk := append([]string{}, tokens[i:min(i+ShardTokens, len(tokens))]...)
				shardWG.Add(1)
				go func() { defer shardWG.Done(); s.shard(child, chunk) }()
			}
		}
	}
}
func (s *Stream) shard(ctx context.Context, tokens []string) {
	backoff := time.Second
	for ctx.Err() == nil {
		err := s.connect(ctx, tokens)
		if ctx.Err() != nil {
			return
		}
		s.mu.Lock()
		s.stats.LastError = fmt.Sprint(err)
		s.mu.Unlock()
		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		backoff = min(30*time.Second, backoff*2)
	}
}
func (s *Stream) connect(ctx context.Context, tokens []string) error {
	conn, _, err := websocket.Dial(ctx, "wss://ws-subscriptions-clob.polymarket.com/ws/market", nil)
	if err != nil {
		return err
	}
	defer conn.CloseNow()
	conn.SetReadLimit(16 << 20)
	raw, _ := json.Marshal(map[string]any{"assets_ids": tokens, "type": "market"})
	if err = conn.Write(ctx, websocket.MessageText, raw); err != nil {
		return err
	}
	s.mu.Lock()
	s.stats.Connected++
	s.mu.Unlock()
	booked := 0
	defer func() { s.mu.Lock(); s.stats.Connected--; s.stats.Booked -= booked; s.mu.Unlock() }()
	child, cancel := context.WithCancel(ctx)
	defer cancel()
	pingDone := make(chan struct{})
	go func() {
		defer close(pingDone)
		ticker := time.NewTicker(10 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-child.Done():
				return
			case <-ticker.C:
				if e := conn.Write(child, websocket.MessageText, []byte("PING")); e != nil {
					cancel()
					return
				}
			}
		}
	}()
	defer func() { cancel(); <-pingDone }()
	books := map[string]*orderbook{}
	written := map[string]domain.Depth{}
	lastSeen := time.Now()
	pending := map[string]bool{}
	flushTicker := time.NewTicker(2 * time.Second)
	defer flushTicker.Stop()
	type incoming struct {
		raw []byte
		err error
	}
	in := make(chan incoming, 128)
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
	for {
		var raw []byte
		select {
		case <-child.Done():
			return child.Err()
		case got := <-in:
			if got.err != nil {
				return got.err
			}
			raw = got.raw
		case now := <-flushTicker.C:
			ds := []domain.Depth{}
			for token := range pending {
				b := books[token]
				bids, asks := [][2]float64{}, [][2]float64{}
				for p, q := range b.bids {
					bids = append(bids, [2]float64{p, q})
				}
				for p, q := range b.asks {
					asks = append(asks, [2]float64{p, q})
				}
				d := domain.Depth{Venue: "polymarket", Ref: token, At: now.UTC(), Bids: top(bids, true), Asks: top(asks, false)}
				old := written[token]
				if reflect.DeepEqual(old.Bids, d.Bids) && reflect.DeepEqual(old.Asks, d.Asks) {
					continue
				}
				ds = append(ds, d)
				written[token] = d
			}
			if err = s.Engine.AttachDepth(child, ds); err != nil {
				return err
			}
			pending = map[string]bool{}
			continue
		}
		if string(raw) == "PONG" {
			if time.Since(lastSeen) < time.Minute {
				continue
			}
			lastSeen = time.Now()
			ds := []domain.Depth{}
			for token, d := range written {
				d.At = lastSeen.UTC()
				ds = append(ds, d)
				written[token] = d
			}
			if err = s.Engine.AttachDepth(child, ds); err != nil {
				return err
			}
			continue
		}
		var messages []map[string]any
		if len(raw) > 0 && raw[0] == '[' {
			if err = json.Unmarshal(raw, &messages); err != nil {
				return err
			}
		} else {
			var m map[string]any
			if err = json.Unmarshal(raw, &m); err != nil {
				return err
			}
			messages = []map[string]any{m}
		}
		touched := map[string]bool{}
		now := time.Now().UTC()
		for _, m := range messages {
			kind, _ := m["event_type"].(string)
			if kind == "book" {
				token, _ := m["asset_id"].(string)
				b := &orderbook{bids: map[float64]float64{}, asks: map[float64]float64{}, at: now}
				readLevels := func(v any, to map[float64]float64) {
					xs, _ := v.([]any)
					for _, x := range xs {
						o, _ := x.(map[string]any)
						p, q := parseNumber(o["price"]), parseNumber(o["size"])
						if p > 0 && q > 0 {
							to[p] = q
						}
					}
				}
				readLevels(m["bids"], b.bids)
				readLevels(m["asks"], b.asks)
				if books[token] == nil {
					booked++
					s.mu.Lock()
					s.stats.Booked++
					s.mu.Unlock()
				}
				books[token] = b
				touched[token] = true
			} else if kind == "price_change" {
				changes, _ := m["price_changes"].([]any)
				for _, x := range changes {
					o, _ := x.(map[string]any)
					token, _ := o["asset_id"].(string)
					b := books[token]
					if b == nil {
						continue
					}
					p, q := parseNumber(o["price"]), parseNumber(o["size"])
					lv := b.asks
					if o["side"] == "BUY" {
						lv = b.bids
					}
					if q <= 0 {
						delete(lv, p)
					} else {
						lv[p] = q
					}
					b.at = now
					touched[token] = true
				}
			}
		}
		for token := range touched {
			pending[token] = true
		}
		s.mu.Lock()
		s.stats.Messages += uint64(len(messages))
		s.mu.Unlock()
	}
}
func parseNumber(v any) float64 {
	switch x := v.(type) {
	case float64:
		return x
	case string:
		f, _ := strconv.ParseFloat(x, 64)
		return f
	}
	return 0
}
