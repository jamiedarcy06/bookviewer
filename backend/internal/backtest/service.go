package backtest

import (
	"encoding/json"
	"log"
	"runtime/debug"
	"sync"
	"sync/atomic"
	"time"
)

// Service owns the index and precomputed results: the default rules and the
// most recently requested rule sets are recomputed whenever the index moves,
// so the page (which asks for its saved rules on load) is served instantly.
//
// The index is loaded on demand and dropped after IdleUnload without a
// request (2026-11-27): held permanently it was ~1.4 GB of the live server's
// ~3 GB heap, which kept the heap against its 4 GiB soft limit and the GC
// running near-continuously (~35% of the server's CPU) for a page that is
// opened rarely. The first request after an unload sees Status "ready":false
// (the page already shows "warming") and the load takes a few seconds.
type Service struct {
	manifest string
	ix       atomic.Pointer[Index]
	lastUse  atomic.Int64 // unix nanos of the last Index()/Get

	mu     sync.Mutex
	cache  map[string]*Result // canonical rules JSON -> result at the current index
	recent []string           // most recent first, canonical rules JSON
	wake   chan struct{}
}

const keepRecent = 8

func NewService(manifest string) *Service {
	s := &Service{manifest: manifest, cache: map[string]*Result{}, wake: make(chan struct{}, 1)}
	s.ix.Store(NewIndex(manifest))
	def, _ := json.Marshal(DefaultRules())
	s.recent = []string{string(def)}
	go s.loop()
	return s
}

// IdleUnload is how long the index stays loaded with no request.
var IdleUnload = 20 * time.Minute

// Index returns the current index, marking it in use (and waking the loader
// if it isn't loaded yet).
func (s *Service) Index() *Index {
	s.use()
	return s.ix.Load()
}

func (s *Service) use() {
	prev := s.lastUse.Swap(time.Now().UnixNano())
	if prev == 0 || time.Since(time.Unix(0, prev)) > IdleUnload {
		s.Reload()
	}
}

func (s *Service) idle() bool {
	last := s.lastUse.Load()
	return last == 0 || time.Since(time.Unix(0, last)) > IdleUnload
}

// Reload asks the loop to re-check the manifest now.
func (s *Service) Reload() {
	select {
	case s.wake <- struct{}{}:
	default:
	}
}

func (s *Service) loop() {
	loaded := false
	for {
		if s.idle() {
			if loaded {
				s.ix.Store(NewIndex(s.manifest))
				s.mu.Lock()
				s.cache = map[string]*Result{}
				s.mu.Unlock()
				loaded = false
				debug.FreeOSMemory()
				log.Printf("backtest index: unloaded after %s idle", IdleUnload)
			}
			select {
			case <-s.wake:
			case <-time.After(time.Minute):
			}
			continue
		}
		loaded = true
		ix := s.ix.Load()
		began := time.Now()
		moved, err := ix.Refresh()
		if err != nil {
			ix.setErr(err)
			log.Printf("backtest index: %v", err)
		} else if moved {
			_, _, meta := ix.snapshot()
			log.Printf("backtest index: %d positions, %d points in %.1fs", meta.Positions, meta.Points, time.Since(began).Seconds())
			s.precompute()
		}
		select {
		case <-s.wake:
		case <-time.After(2 * time.Minute):
		}
	}
}

func (s *Service) precompute() {
	s.mu.Lock()
	keys := append([]string(nil), s.recent...)
	s.cache = map[string]*Result{}
	s.mu.Unlock()
	for _, k := range keys {
		var r Rules
		if json.Unmarshal([]byte(k), &r) == nil {
			_, _ = s.get(r)
		}
	}
}

// Get returns the result for rules at the current index, computing it at
// most once per index version.
func (s *Service) Get(r Rules) (*Result, error) {
	s.use()
	return s.get(r)
}

// get is Get without marking the index in use (the loader's precompute).
func (s *Service) get(r Rules) (*Result, error) {
	if err := r.validate(); err != nil {
		return nil, err
	}
	raw, _ := json.Marshal(r)
	key := string(raw)
	bets, version, meta := s.ix.Load().snapshot()
	s.mu.Lock()
	s.touch(key)
	if res := s.cache[key]; res != nil && res.Version == version {
		s.mu.Unlock()
		return res, nil
	}
	s.mu.Unlock()
	began := time.Now()
	res, err := Run(bets, r)
	if err != nil {
		return nil, err
	}
	res.Meta, res.Version, res.Millis = meta, version, float64(time.Since(began).Microseconds())/1000
	s.mu.Lock()
	if len(s.cache) > 4*keepRecent {
		s.cache = map[string]*Result{}
	}
	s.cache[key] = res
	s.mu.Unlock()
	return res, nil
}

func (s *Service) touch(key string) {
	out := []string{key}
	for _, k := range s.recent {
		if k != key && len(out) < keepRecent {
			out = append(out, k)
		}
	}
	s.recent = out
}
