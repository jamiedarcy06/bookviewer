package httpapi

// Live closing line for the real bet log (2026-11-27). The bet log's CLV used
// to come only from the research archive (backtest index, ~1.4 GB loaded on
// every bet-log view). With the archive switched off, each open bet placed
// from a market is tracked like a mock bet instead: until its game starts,
// every TrackEvery the market is re-read off the live board and its closing
// fair (consensus.Closing, as the inspector's pre-kickoff "Current" panel and
// mock bets use) is stored on the row with the market itself; once the start
// passes the last read is frozen as the close (close_auto_final = "1").
//
// Fields (all written only here; never user-editable):
//
//	close_auto_fair   probability of the bet side at the last confident read
//	close_auto_at     that read's time (RFC3339)
//	close_auto_final  "1" once the game started (the value is the close)
//	close_snapshot    JSON logMarketSnapshot of that read (inspector "At close")
import (
	"bookviewer/internal/consensus"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/service"
	"context"
	"encoding/json"
	"errors"
	"os"
	"strconv"
	"strings"
	"time"
)

// CloseSaveEvery bounds how often a merely-moved closing read is written
// (bet-log.json is rewritten whole); a freeze at kickoff saves at once.
var CloseSaveEvery = time.Minute

type closeRead struct {
	id, fair, at, snapshot string
	final                  bool
}

// TrackCloses keeps every open, market-linked bet's closing fair current until
// its start. Reads happen outside the store lock; only the merge takes it.
func (s *BetLogStore) TrackCloses(ctx context.Context, every time.Duration, svc *service.Service) {
	t := time.NewTicker(every)
	defer t.Stop()
	var dirtySince time.Time
	for {
		reads := s.closeReads(time.Now(), svc)
		if len(reads) > 0 {
			urgent := false
			for _, r := range reads {
				urgent = urgent || r.final
			}
			if dirtySince.IsZero() {
				dirtySince = time.Now()
			}
			s.applyCloses(reads, urgent || time.Since(dirtySince) >= CloseSaveEvery, &dirtySince)
		}
		select {
		case <-ctx.Done():
			s.applyCloses(nil, !dirtySince.IsZero(), &dirtySince)
			return
		case <-t.C:
		}
	}
}

// closeReads re-reads every tracked bet's market off the live board.
func (s *BetLogStore) closeReads(now time.Time, svc *service.Service) []closeRead {
	type want struct {
		id, market, bookie string
		side               int
		start              time.Time
		fair               string
	}
	s.mu.Lock()
	var ws []want
	for _, b := range s.data.Bets {
		if b["market_id"] == "" || b["close_auto_final"] == "1" {
			continue
		}
		side, err := strconv.Atoi(b["side"])
		if err != nil || side < 0 || side >= domain.OutcomeCount(b["market"]) {
			continue
		}
		var entry logMarketSnapshot
		_ = json.Unmarshal([]byte(b["entry_snapshot"]), &entry)
		start := entry.Market.Fixture.Start
		if sn := b["close_snapshot"]; sn != "" {
			var last logMarketSnapshot
			if json.Unmarshal([]byte(sn), &last) == nil && !last.Market.Fixture.Start.IsZero() {
				start = last.Market.Fixture.Start
			}
		}
		ws = append(ws, want{b["id"], b["market_id"], b["bookie"], side, start, b["close_auto_fair"]})
	}
	s.mu.Unlock()
	var out []closeRead
	cfg := svc.Engine.Config()
	for _, w := range ws {
		m, found := svc.Engine.Detail(w.market, now)
		if found && now.Before(m.Fixture.Start) && !m.Fixture.Live {
			f := consensus.Closing(m, w.bookie, now, cfg)
			if !f.Confident || f.Reason != "" || f.Prob[w.side] <= 0 || f.Prob[w.side] >= 1 {
				continue
			}
			p := strconv.FormatFloat(f.Prob[w.side], 'g', -1, 64)
			if p == w.fair {
				continue // nothing moved; keep the earlier read's time + snapshot
			}
			raw, err := json.Marshal(logMarketSnapshot{Market: m, Fair: f, At: now.UTC(), Opportunities: fair.Evaluate(m, now, cfg, -1)})
			if err != nil {
				continue
			}
			out = append(out, closeRead{id: w.id, fair: p, at: now.UTC().Format(time.RFC3339Nano), snapshot: string(raw)})
			continue
		}
		start := w.start
		if found {
			start = m.Fixture.Start
		}
		if (!start.IsZero() && !now.Before(start)) || (found && m.Fixture.Live) {
			out = append(out, closeRead{id: w.id, final: true})
		}
	}
	return out
}

func (s *BetLogStore) applyCloses(reads []closeRead, save bool, dirtySince *time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(reads) > 0 {
		byID := map[string]closeRead{}
		for _, r := range reads {
			byID[r.id] = r
		}
		bets := make([]logRow, len(s.data.Bets))
		for i, b := range s.data.Bets {
			r, ok := byID[b["id"]]
			if !ok || b["close_auto_final"] == "1" {
				bets[i] = b
				continue
			}
			v := logRow{}
			for k, x := range b {
				v[k] = x
			}
			if r.final {
				v["close_auto_final"] = "1"
			} else {
				v["close_auto_fair"], v["close_auto_at"], v["close_snapshot"] = r.fair, r.at, r.snapshot
			}
			bets[i] = v
		}
		s.data.Bets = bets
	}
	if save && s.save(s.data) == nil {
		*dirtySince = time.Time{}
	}
}

// autoClose is the tracked close for a row: its fair, whether it is final,
// and the snapshot behind it.
func autoClose(b logRow) (p float64, final bool, sn *logMarketSnapshot) {
	p = logNumber(b, "close_auto_fair")
	if p <= 0 || p >= 1 {
		return 0, false, nil
	}
	if raw := b["close_snapshot"]; raw != "" {
		var x logMarketSnapshot
		if json.Unmarshal([]byte(raw), &x) == nil && x.Market.ID != "" {
			sn = &x
		}
	}
	return p, b["close_auto_final"] == "1", sn
}

// archiveClose is one bet's archive close (bet-log.archive-closes.json, keyed
// by bet id), written by TestLiveExportArchiveCloses while the archive was
// still published.
type archiveClose struct {
	Fair     float64 `json:"fair"`
	At       float64 `json:"at"`
	Recorded string  `json:"recorded_market_id"`
	Method   string  `json:"method"`
	Start    float64 `json:"start"`
}

// mergeArchiveCloses applies DATA/bet-log.archive-closes.json once (renamed
// .applied afterwards), so bets keep their archive CLV with the archive off.
func (s *BetLogStore) mergeArchiveCloses() error {
	path := strings.TrimSuffix(s.path, ".json") + ".archive-closes.json"
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	closes := map[string]archiveClose{}
	if err = json.Unmarshal(raw, &closes); err != nil {
		return err
	}
	num := func(v float64) string { return strconv.FormatFloat(v, 'g', -1, 64) }
	for i, b := range s.data.Bets {
		c, ok := closes[b["id"]]
		if !ok || c.Fair <= 0 || c.Fair >= 1 {
			continue
		}
		v := logRow{}
		for k, x := range b {
			v[k] = x
		}
		v["close_archive_fair"], v["close_archive_at"], v["close_archive_recorded"] = num(c.Fair), num(c.At), c.Recorded
		v["close_archive_method"], v["close_archive_start"] = c.Method, num(c.Start)
		s.data.Bets[i] = v
	}
	if err = s.save(s.data); err != nil {
		return err
	}
	return os.Rename(path, path+".applied")
}

// OpenFixtures is the game of every bet whose close is still tracked (the
// CLV-only gate's list): market-linked and not yet frozen at kickoff.
func (s *BetLogStore) OpenFixtures() []domain.Fixture {
	s.mu.Lock()
	defer s.mu.Unlock()
	var fs []domain.Fixture
	for _, b := range s.data.Bets {
		if b["market_id"] == "" || b["close_auto_final"] == "1" {
			continue
		}
		var sn logMarketSnapshot
		for _, raw := range []string{b["close_snapshot"], b["entry_snapshot"]} {
			if raw != "" && json.Unmarshal([]byte(raw), &sn) == nil && sn.Market.Fixture.TeamA != "" {
				fs = append(fs, sn.Market.Fixture)
				break
			}
		}
	}
	return fs
}
