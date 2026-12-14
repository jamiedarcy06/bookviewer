package httpapi

import (
	"bookviewer/internal/backtest"
	"bookviewer/internal/consensus"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/service"
	"encoding/json"
	"net/http"
	"strconv"
	"time"
)

type logMarketSnapshot struct {
	Market        domain.Market        `json:"market"`
	Fair          domain.Fair          `json:"fair"`
	At            time.Time            `json:"at"`
	Opportunities []domain.Opportunity `json:"opportunities"`
}

func (s *BetLogStore) bet(id string) (logRow, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, b := range s.data.Bets {
		if b["id"] == id {
			out := logRow{}
			for k, v := range b {
				out[k] = v
			}
			return out, true
		}
	}
	return nil, false
}

func betLogInspectorRoutes(mux *http.ServeMux, svc *service.Service, store *BetLogStore, archive *backtest.Service, respond func(http.ResponseWriter, any)) {
	if store == nil {
		return
	}
	mux.HandleFunc("GET /api/bet-log/bets/{id}/market", func(w http.ResponseWriter, r *http.Request) {
		b, ok := store.bet(r.PathValue("id"))
		if !ok {
			http.NotFound(w, r)
			return
		}
		side, err := strconv.Atoi(b["side"])
		if b["market_id"] == "" || err != nil || side < 0 || side >= domain.OutcomeCount(b["market"]) {
			http.Error(w, "This bet has no linked market. Recorded lines are unavailable for manually entered or legacy bets.", 404)
			return
		}
		var entry logMarketSnapshot
		_ = json.Unmarshal([]byte(b["entry_snapshot"]), &entry)
		at, _ := time.Parse(time.RFC3339Nano, b["created_at"])
		now := time.Now()
		sn := entry
		which := r.URL.Query().Get("at")
		closed := false
		var closeFair *float64
		method := ""
		if which == "entry" {
			if sn.Market.ID == "" {
				j := pointJournal.Load()
				if j == nil {
					http.Error(w, "No placement market snapshot or recording is available", 404)
					return
				}
				res, e := inspectPoint(j, b["market_id"], float64(at.UnixNano())/1e9, entry.Market.Fixture)
				if e != nil || !res.Found {
					http.Error(w, "No placement market was recorded", 404)
					return
				}
				sn = logMarketSnapshot{Market: res.Detail.Market, Fair: res.Detail.ByVenue[b["bookie"]], At: at, Opportunities: res.Detail.Rows}
			}
		} else if which == "last" {
			m, found := svc.Engine.Detail(b["market_id"], now)
			start := entry.Market.Fixture.Start
			if found {
				start = m.Fixture.Start
			}
			closed = (!start.IsZero() && !now.Before(start)) || (found && m.Fixture.Live)
			if !closed && found {
				sn = logMarketSnapshot{Market: m, Fair: consensus.Closing(m, b["bookie"], now, svc.Engine.Config()), At: now, Opportunities: fair.Evaluate(m, now, svc.Engine.Config(), -1)}
			} else if p, _, asn := autoClose(b); asn != nil {
				// The bet log's own tracked close (betlog_close.go): the last
				// confident read before the start.
				closed = !now.Before(asn.Market.Fixture.Start) || b["close_auto_final"] == "1"
				sn = *asn
				closeFair, method = &p, "tracked"
			} else {
				ab := archivedClose(b)
				if ab == nil && archive != nil {
					ab = archive.Index().RecordedBet(b["market_id"], b["bookie"], side)
				}
				if ab == nil || ab.Closing == nil || ab.Closing.Provisional || ab.Closing.At <= 0 {
					http.Error(w, "Current market is unavailable; the standard closing line has not been published yet. Refresh after the archive catches up.", 404)
					return
				}
				closed = true
				c := ab.Closing
				j := pointJournal.Load()
				if j == nil {
					http.Error(w, "No recording directory configured", 503)
					return
				}
				market := c.Recorded
				if market == "" {
					market = ab.Recorded
				}
				_ = http.NewResponseController(w).SetWriteDeadline(now.Add(5 * time.Minute))
				res, e := inspectPoint(j, market, c.At, standIn(ab))
				if e != nil || !res.Found {
					http.Error(w, "The recorded closing market is unavailable", 404)
					return
				}
				f := res.Detail.ByVenue[b["bookie"]]
				if c.Method == "consensus" {
					f = consensus.Consensus(res.Detail.Market, b["bookie"], epochTime(c.At), res.Config)
				}
				sn = logMarketSnapshot{Market: res.Detail.Market, Fair: f, At: epochTime(c.At), Opportunities: res.Detail.Rows}
				if c.Fair > 0 {
					v := c.Fair
					closeFair = &v
				}
				method = c.Method
			}
		} else {
			http.Error(w, "at must be entry or last", 400)
			return
		}
		respond(w, map[string]any{"snapshot": sn, "closed": closed, "close_fair": closeFair, "close_method": method})
	})
}

// The list uses the archive's resolved close directly; never rebuild journals for a table.
// A saved user fair takes precedence and also works for manually entered bets.
func logClosingFair(b logRow, archive *backtest.Service) *float64 {
	if p := logNumber(b, "close_fair"); p > 0 && p < 1 {
		return &p
	}
	if p, _, _ := autoClose(b); p > 0 {
		return &p
	}
	if p := logNumber(b, "close_archive_fair"); p > 0 && p < 1 {
		return &p
	}
	if archive == nil || b["market_id"] == "" {
		return nil
	}
	side, err := strconv.Atoi(b["side"])
	if err != nil {
		return nil
	}
	ab := archive.Index().RecordedBet(b["market_id"], b["bookie"], side)
	if ab == nil || ab.Closing == nil || ab.Closing.Provisional || ab.Closing.At <= 0 || ab.Closing.Fair <= 0 || ab.Closing.Fair >= 1 {
		return nil
	}
	p := ab.Closing.Fair
	return &p
}

// archivedClose is the archive's close copied onto the row (close_archive_*,
// written once before the archive was switched off, betlog_close.go
// mergeArchiveCloses) as the stand-in the journal inspector needs.
func archivedClose(b logRow) *backtest.Bet {
	p, at := logNumber(b, "close_archive_fair"), logNumber(b, "close_archive_at")
	if p <= 0 || p >= 1 || at <= 0 {
		return nil
	}
	ab := &backtest.Bet{Sport: b["sport"], Match: b["match"], Recorded: b["close_archive_recorded"],
		Closing: &backtest.Closing{At: at, Fair: p, Recorded: b["close_archive_recorded"], Method: b["close_archive_method"]}}
	if st := logNumber(b, "close_archive_start"); st > 0 {
		ab.Points = []backtest.Point{{Start: st}}
	}
	return ab
}
