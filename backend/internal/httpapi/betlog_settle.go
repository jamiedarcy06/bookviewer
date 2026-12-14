package httpapi

// Auto-settlement of the real bet log. The grading itself stays in Python
// (research/cache.py settle_bet_log -> research.epl.settle, the archive's own
// rules over ESPN finals + box scores); it writes its verdicts to
// DATA/research/betlog_settlements.json and this applies them. Only a bet that
// is still open moves, and only to a final verdict (won/lost/void; push =
// void). A bet the user re-opens after an auto-settle is never auto-settled
// again (auto_settle = "off"), so a manual correction always sticks.
import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"time"
)

type logSettlement struct {
	Status    string `json:"status"`
	Actual    string `json:"actual"`
	Why       string `json:"why"`
	ID        string `json:"id"`
	FixtureID string `json:"fixture_id"`
	Market    string `json:"market"`
	Selection string `json:"selection"`
	Bookie    string `json:"bookie"`
}

var settledStatus = map[string]string{"won": "won", "lost": "lost", "void": "void", "push": "void"}

func (s *BetLogStore) settlementsPath() string {
	return filepath.Join(filepath.Dir(s.path), "research", "betlog_settlements.json")
}

// AutoSettle applies the research child's verdicts every interval.
func (s *BetLogStore) AutoSettle(ctx context.Context, every time.Duration) {
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		_, _ = s.applySettlements(time.Now())
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// applySettlements returns how many bets it settled.
func (s *BetLogStore) applySettlements(now time.Time) (int, error) {
	raw, err := os.ReadFile(s.settlementsPath())
	if errors.Is(err, os.ErrNotExist) {
		return 0, nil
	}
	if err != nil {
		return 0, err
	}
	verdicts := map[string]logSettlement{}
	if err = json.Unmarshal(raw, &verdicts); err != nil {
		return 0, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	out := append([]logRow{}, s.data.Bets...)
	n := 0
	for i, r := range out {
		if r["status"] != "open" || r["auto_settle"] == "off" {
			continue
		}
		key := r["request_id"]
		if key == "" {
			key = "id:" + r["id"]
		}
		v, ok := verdicts[key]
		status := settledStatus[v.Status]
		// The verdict must be for this exact bet (an id can be reused after a delete).
		if !ok || status == "" || v.ID != r["id"] || v.FixtureID != r["fixture_id"] || v.Market != r["market"] || v.Selection != r["selection"] {
			continue
		}
		row := logRow{}
		for k, x := range r {
			row[k] = x
		}
		row["status"], row["resolved_at"] = status, now.UTC().Format(time.RFC3339Nano)
		row["auto_settled"], row["settled_actual"], row["settled_why"] = v.Status, v.Actual, v.Why
		out[i] = row
		n++
	}
	if n == 0 {
		return 0, nil
	}
	d := s.data
	d.Bets = out
	if err = s.save(d); err != nil {
		return 0, err
	}
	s.data = d
	return n, nil
}
