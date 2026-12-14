package httpapi

import (
	"bookviewer/internal/backtest"
	"bookviewer/internal/consensus"
	"encoding/json"
	"errors"
	"net/http"
	"sync"
)

type manualMarketError struct {
	status  int
	message string
	retry   bool
}

func (e *manualMarketError) Error() string { return e.message }

// This builder is private: speculative closing reads never cross HTTP until
// Store.Inspect has authorised the exact saved decision.
func manualMarketSnapshot(store *backtest.ManualStore, svc *backtest.Service, id string, c backtest.ManualCandidate, closing bool) (json.RawMessage, error) {
	b := c.Bet
	if cached := store.MarketSnapshot(id, b.ID, closing); cached != nil {
		return cached, nil
	}
	market, at := c.Recorded, b.Entry
	which := "entry"
	if closing {
		which = "close"
		if c.Closing == nil && svc != nil {
			if ready, _ := svc.Index().Status()["ready"].(bool); !ready {
				return nil, &manualMarketError{http.StatusServiceUnavailable, "Archive is warming. The closing inspector will load automatically.", true}
			}
			if source := svc.Index().Bet(b.ID); source != nil {
				c.Closing = backtest.ManualClosing(source.Closing)
			}
		}
		if c.Closing == nil || c.Closing.At <= 0 || c.Closing.Provisional {
			return nil, &manualMarketError{http.StatusNotFound, "no final closing market was recorded for this position", false}
		}
		at = c.Closing.At
		if c.Closing.Recorded != "" {
			market = c.Closing.Recorded
		}
	}
	j := pointJournal.Load()
	if j == nil {
		return nil, &manualMarketError{http.StatusServiceUnavailable, "no recording directory configured", false}
	}
	if market == "" {
		return nil, &manualMarketError{http.StatusNotFound, "this archive has no recorded market identity", false}
	}
	fixture := standIn(&backtest.Bet{Sport: b.Sport, Match: b.Match, Points: []backtest.Point{{Start: b.Start}}})
	res, err := inspectPoint(j, market, at, fixture)
	if err != nil {
		return nil, err
	}
	if !res.Found {
		return nil, &manualMarketError{http.StatusNotFound, "no recorded market at this inspection time", false}
	}
	f, ok := res.Detail.ByVenue[b.Venue]
	if !ok {
		f = res.Detail.Fair
	}
	if closing && c.Closing.Method == "consensus" {
		f = consensus.Consensus(res.Detail.Market, b.Venue, epochTime(at), res.Config)
	}
	body := map[string]any{"at": epochTime(at), "entry_id": b.ID, "requested": which, "market": res.Detail.Market, "fair": f, "opportunities": res.Detail.Rows, "consensus": consensus.Consensus(res.Detail.Market, b.Venue, epochTime(at), res.Config), "recorded": true}
	raw, err := json.Marshal(body)
	if err != nil {
		return nil, err
	}
	store.SaveMarketSnapshot(id, b.ID, closing, json.RawMessage(raw))
	return raw, nil
}

// Two builds and at most eight queued candidates. Preload the close while its
// entry is being reviewed, with no speculative fair/result in the response.
type manualClosePreloader struct {
	store         *backtest.ManualStore
	build         func(string, backtest.ManualCandidate) (json.RawMessage, error)
	pending       sync.Map
	slots, active chan struct{}
}

func newManualClosePreloader(store *backtest.ManualStore, build func(string, backtest.ManualCandidate) (json.RawMessage, error)) *manualClosePreloader {
	return &manualClosePreloader{store: store, build: build, slots: make(chan struct{}, 8), active: make(chan struct{}, 2)}
}
func (p *manualClosePreloader) warm(id string, c backtest.ManualCandidate) {
	if p.store.MarketSnapshot(id, c.Bet.ID, true) != nil {
		return
	}
	key := id + "|" + c.Bet.ID
	if _, busy := p.pending.LoadOrStore(key, struct{}{}); busy {
		return
	}
	select {
	case p.slots <- struct{}{}:
	default:
		p.pending.Delete(key)
		return
	}
	// Reserve free capacity before spawning, so the current entry takes the
	// first slot ahead of lookahead candidates, irrespective of scheduling.
	reserved := false
	select {
	case p.active <- struct{}{}:
		reserved = true
	default:
	}
	go func() {
		defer func() { <-p.slots; p.pending.Delete(key) }()
		if !reserved {
			p.active <- struct{}{}
		}
		defer func() { <-p.active }()
		_, _ = p.build(id, c)
	}()
}
func (p *manualClosePreloader) view(v backtest.ManualView) backtest.ManualView {
	if n := len(v.Decisions); n > 0 {
		v.ClosingMarket = p.store.MarketSnapshot(v.ID, v.Decisions[n-1].Bet.ID, true)
	}
	entries := append([]backtest.ManualEntry{}, v.Upcoming...)
	if v.Next != nil {
		entries = append([]backtest.ManualEntry{*v.Next}, entries...)
	}
	for _, entry := range entries {
		if c, err := p.store.Inspect(v.ID, entry.ID, false); err == nil {
			p.warm(v.ID, c)
		}
	}
	return v
}

// Preserve the existing retry/status semantics in both foreground and preload.
func manualMarketFailure(err error) (int, map[string]any) {
	var e *manualMarketError
	if errors.As(err, &e) {
		return e.status, map[string]any{"error": e.message, "retry": e.retry}
	}
	return http.StatusBadRequest, map[string]any{"error": err.Error()}
}
