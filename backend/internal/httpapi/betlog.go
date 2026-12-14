package httpapi

// Personal real-money ledger, separate from mock bets and research recordings.
// Legacy CSVs are imported once; the original files are never rewritten.
import (
	"bookviewer/internal/backtest"
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"encoding/csv"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

type logRow map[string]string
type betLogData struct {
	Bets   []logRow `json:"bets"`
	Ledger []logRow `json:"ledger"`
	Bonus  []logRow `json:"bonus_bets"`
}
type BetLogStore struct {
	mu      sync.Mutex
	path    string
	data    betLogData
	archive *backtest.Service
	players *playerTeams // player -> team for the bet slip's conflict check
	// confMemo: confidence rated from an entry snapshot (betlog_confidence.go).
	confMemo map[string]*domain.Confidence
}

func OpenBetLog(path, legacy string) (*BetLogStore, error) {
	s := &BetLogStore{path: path, data: betLogData{[]logRow{}, []logRow{}, []logRow{}},
		players: &playerTeams{path: filepath.Join(filepath.Dir(path), "research", "results.json")}}
	b, err := os.ReadFile(path)
	if err == nil {
		if err = json.Unmarshal(b, &s.data); err != nil {
			return nil, err
		}
		if err = s.mergeArchiveCloses(); err != nil {
			return nil, err
		}
		return s, nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	for _, x := range []struct {
		name string
		dest *[]logRow
	}{{"bets.csv", &s.data.Bets}, {"ledger.csv", &s.data.Ledger}, {"bonus_bets.csv", &s.data.Bonus}} {
		f, e := os.Open(filepath.Join(legacy, x.name))
		if errors.Is(e, os.ErrNotExist) {
			continue
		}
		if e != nil {
			return nil, e
		}
		rows, e := csv.NewReader(f).ReadAll()
		f.Close()
		if e != nil {
			return nil, fmt.Errorf("%s: %w", x.name, e)
		}
		if len(rows) == 0 {
			continue
		}
		for _, cells := range rows[1:] {
			r := logRow{}
			for i, k := range rows[0] {
				r[strings.TrimPrefix(k, "\ufeff")] = cells[i]
			}
			*x.dest = append(*x.dest, r)
		}
	}
	if err = s.save(s.data); err != nil {
		return nil, err
	}
	return s, nil
}
func (s *BetLogStore) save(d betLogData) error {
	b, err := json.MarshalIndent(d, "", "  ")
	if err != nil {
		return err
	}
	if err = os.MkdirAll(filepath.Dir(s.path), 0700); err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(s.path), "bet-log-*.tmp")
	if err != nil {
		return err
	}
	name := f.Name()
	defer os.Remove(name)
	if _, err = f.Write(b); err == nil {
		err = f.Sync()
	}
	ce := f.Close()
	if err != nil {
		return err
	}
	if ce != nil {
		return ce
	}
	return os.Rename(name, s.path)
}
func logNumber(r logRow, k string) float64 { v, _ := strconv.ParseFloat(r[k], 64); return v }
func logBool(r logRow, k string) bool      { return r[k] == "1" || strings.EqualFold(r[k], "true") }
func logProfit(r logRow) float64 {
	if r["status"] == "flagged" || r["status"] == "open" || r["status"] == "void" {
		return 0
	}
	if r["status"] == "lost" {
		if logBool(r, "snr_bonus") {
			return 0
		}
		return -logNumber(r, "stake")
	}
	p := logNumber(r, "stake") * (fair.Net(r["bookie"], logNumber(r, "price")) - 1)
	if r["bookie"] == "betfair" {
		p = logNumber(r, "stake") * (logNumber(r, "price") - 1)
		rate := map[string]float64{"tennis": .06, "mlb": .06, "afl": .06, "nrl": .10, "nfl": .06, "nba": .06, "ncaab": .06, "ncaaf": .06, "racing": .10}[r["sport"]]
		p *= 1 - rate
	}
	return p
}
func logSummary(bets, ledger []logRow) map[string]float64 {
	s := map[string]float64{}
	for _, b := range bets {
		if b["status"] == "flagged" {
			s["flags"]++
			continue
		}
		s["bets"]++
		s["bets_"+b["status"]]++
		if b["status"] == "open" {
			s["open_stake"] += logNumber(b, "stake")
			if !logBool(b, "snr_bonus") {
				s["open_cash_stake"] += logNumber(b, "stake")
			}
		} else {
			s["realized_profit"] += logProfit(b)
			if !logBool(b, "snr_bonus") && b["status"] != "void" {
				s["settled_stake"] += logNumber(b, "stake")
			}
		}
	}
	for _, r := range ledger {
		s[r["kind"]] += logNumber(r, "amount")
	}
	s["net_deposited"] = s["deposit"] - s["withdrawal"]
	s["cash_available"] = s["net_deposited"] + s["realized_profit"] - s["open_cash_stake"]
	return s
}
func (s *BetLogStore) snapshot() any {
	s.mu.Lock()
	defer s.mu.Unlock()
	books := map[string]bool{}
	bets := []map[string]any{}
	for _, r := range s.data.Bets {
		v := map[string]any{}
		for k, x := range r {
			if k == "entry_snapshot" || k == "close_snapshot" || k == "confidence" {
				continue
			}
			v[k] = x
		}
		v["profit"] = logProfit(r)
		// EV at placement: net price x the placement fair (the user's, else
		// the model's at logging).
		v["ev"] = nil
		for _, k := range []string{"fair", "model_fair"} {
			if p := logNumber(r, k); p > 0 && p < 1 {
				v["ev"] = fair.Net(r["bookie"], logNumber(r, "price"))*p - 1
				break
			}
		}
		if c := s.logConfidence(r); c != nil {
			v["confidence"] = c
		}
		v["clv"] = nil
		if p := logClosingFair(r, s.archive); p != nil {
			v["effective_close_fair"] = *p
			v["clv"] = fair.Net(r["bookie"], logNumber(r, "price"))**p - 1
			v["clv_manual"] = r["close_fair"] != ""
			// Tracked close still moving (game not started yet).
			v["clv_provisional"] = r["close_fair"] == "" && r["close_auto_fair"] != "" && r["close_auto_final"] != "1"
		}
		bets = append(bets, v)
		books[r["bookie"]] = true
	}
	for _, r := range s.data.Ledger {
		books[r["bookie"]] = true
	}
	sort.Slice(bets, func(i, j int) bool { return fmt.Sprint(bets[i]["created_at"]) > fmt.Sprint(bets[j]["created_at"]) })
	names := []string{}
	for k := range books {
		names = append(names, k)
	}
	sort.Strings(names)
	balances := []map[string]any{}
	for _, bk := range names {
		bs, ls := []logRow{}, []logRow{}
		for _, r := range s.data.Bets {
			if r["bookie"] == bk {
				bs = append(bs, r)
			}
		}
		for _, r := range s.data.Ledger {
			if r["bookie"] == bk {
				ls = append(ls, r)
			}
		}
		v := map[string]any{"bookie": bk}
		for k, x := range logSummary(bs, ls) {
			v[k] = x
		}
		balances = append(balances, v)
	}
	return map[string]any{"bets": bets, "ledger": s.data.Ledger, "bonus_bets": s.data.Bonus, "summary": logSummary(s.data.Bets, s.data.Ledger), "bookie_balances": balances}
}
func validateLog(r logRow, kind string) error {
	for _, k := range []string{"bookie", "created_at"} {
		if strings.TrimSpace(r[k]) == "" {
			return fmt.Errorf("%s is required", k)
		}
	}
	if _, err := time.Parse(time.RFC3339Nano, r["created_at"]); err != nil {
		return errors.New("invalid placed/transfer time")
	}
	keys := []string{"amount"}
	if kind == "bets" {
		keys = []string{"price", "stake"}
		if r["status"] == "flagged" && r["stake"] == "0" {
			keys = []string{"price"}
		}
		for _, key := range []string{"fair", "close_fair"} {
			if r[key] != "" {
				v, err := strconv.ParseFloat(r[key], 64)
				if err != nil || math.IsNaN(v) || math.IsInf(v, 0) || v <= 0 || v >= 1 {
					return fmt.Errorf("%s must be a probability between 0 and 1", key)
				}
			}
		}
		for _, k := range []string{"sport", "match", "market", "selection"} {
			if strings.TrimSpace(r[k]) == "" {
				return fmt.Errorf("%s is required", k)
			}
		}
		switch r["status"] {
		case "open", "won", "lost", "void", "flagged":
		default:
			return errors.New("invalid bet status")
		}
	} else if r["kind"] != "deposit" && r["kind"] != "withdrawal" {
		return errors.New("invalid transfer kind")
	}
	for _, k := range keys {
		v, e := strconv.ParseFloat(r[k], 64)
		if e != nil || math.IsNaN(v) || math.IsInf(v, 0) || v <= 0 || (k == "price" && v <= 1) {
			return fmt.Errorf("invalid %s", k)
		}
	}
	// Python CSVs store True/False; keep imported rows editable without changing their meaning.
	bonus := strings.ToLower(r["snr_bonus"])
	if bonus != "" && bonus != "true" && bonus != "false" && bonus != "1" && bonus != "0" {
		return errors.New("invalid bonus flag")
	}
	return nil
}
func (s *BetLogStore) mutate(kind, id, method string, fields logRow) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	d := s.data
	rows := s.data.Bets
	if kind == "ledger" {
		rows = s.data.Ledger
	}
	out := append([]logRow{}, rows...)
	if method == "POST" {
		if kind == "bets" && fields["request_id"] != "" {
			for _, row := range rows {
				if row["request_id"] == fields["request_id"] {
					return nil
				}
			}
		}
		max := 0
		for _, r := range rows {
			n, _ := strconv.Atoi(r["id"])
			if n > max {
				max = n
			}
		}
		fields["id"] = strconv.Itoa(max + 1)
		if fields["created_at"] == "" {
			fields["created_at"] = time.Now().UTC().Format(time.RFC3339Nano)
		}
		if kind == "bets" {
			if fields["status"] == "" {
				fields["status"] = "open"
			}
			fields["source"] = "manual"
		}
		if e := validateLog(fields, kind); e != nil {
			return e
		}
		out = append(out, fields)
	} else {
		found := false
		for i, r := range rows {
			if r["id"] != id {
				continue
			}
			found = true
			if method == "DELETE" {
				out = append(out[:i], out[i+1:]...)
				break
			}
			v := logRow{}
			for k, x := range r {
				v[k] = x
			}
			for k, x := range fields {
				v[k] = x
			}
			if e := validateLog(v, kind); e != nil {
				return e
			}
			if kind == "bets" {
				if v["status"] == "open" {
					v["resolved_at"] = ""
					// Re-opened after an auto-settle: the user is correcting it,
					// so never auto-settle this bet again (betlog_settle.go).
					if r["status"] != "open" && r["auto_settled"] != "" {
						v["auto_settle"] = "off"
					}
				} else if v["status"] != r["status"] {
					v["resolved_at"] = time.Now().UTC().Format(time.RFC3339Nano)
				}
			}
			out[i] = v
			break
		}
		if !found {
			return os.ErrNotExist
		}
	}
	if kind == "bets" {
		d.Bets = out
	} else {
		d.Ledger = out
	}
	if err := s.save(d); err != nil {
		return err
	}
	s.data = d
	return nil
}
func betLogRoutes(mux *http.ServeMux, s *BetLogStore, respond func(http.ResponseWriter, any)) {
	if s == nil {
		return
	}
	mux.HandleFunc("GET /api/bet-log", func(w http.ResponseWriter, r *http.Request) { respond(w, s.snapshot()) })
	for _, kind := range []string{"bets", "ledger"} {
		mux.HandleFunc("GET /api/bet-log/"+kind+".csv", func(w http.ResponseWriter, r *http.Request) {
			s.mu.Lock()
			defer s.mu.Unlock()
			rows := s.data.Bets
			if kind == "ledger" {
				rows = s.data.Ledger
			}
			keys := map[string]bool{}
			for _, row := range rows {
				for k := range row {
					if k == "close_snapshot" {
						continue
					}
					keys[k] = true
				}
			}
			headers := []string{}
			for k := range keys {
				headers = append(headers, k)
			}
			sort.Strings(headers)
			w.Header().Set("Content-Type", "text/csv; charset=utf-8")
			w.Header().Set("Content-Disposition", `attachment; filename="`+kind+`.csv"`)
			cw := csv.NewWriter(w)
			_ = cw.Write(headers)
			for _, row := range rows {
				cells := []string{}
				for _, k := range headers {
					v := row[k]
					if len(v) > 0 && strings.ContainsAny(v[:1], "=+\t\r@") {
						v = "'" + v
					}
					cells = append(cells, v)
				}
				_ = cw.Write(cells)
			}
			cw.Flush()
		})
		for _, method := range []string{"POST", "PATCH", "DELETE"} {
			pattern := method + " /api/bet-log/" + kind
			if method != "POST" {
				pattern += "/{id}"
			}
			mux.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) {
				if origin := r.Header.Get("Origin"); origin != "" {
					u, e := url.Parse(origin)
					if e != nil || u.Host != r.Host {
						http.Error(w, "Cross-origin request rejected", 403)
						return
					}
				}
				fields := logRow{}
				if method != "DELETE" {
					if !strings.HasPrefix(r.Header.Get("Content-Type"), "application/json") {
						http.Error(w, "JSON required", 415)
						return
					}
					dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 16384))
					if dec.Decode(&fields) != nil || fields == nil || dec.Decode(new(any)) != io.EOF {
						http.Error(w, "Invalid JSON", 400)
						return
					}
					allowed := " bookie created_at notes "
					if kind == "bets" {
						allowed += "sport match market selection price stake status snr_bonus "
						allowed += "fair close_fair "
					} else {
						allowed += "kind amount "
					}
					for k := range fields {
						if !strings.Contains(allowed, " "+k+" ") {
							http.Error(w, "Field not editable: "+k, 400)
							return
						}
					}
				}
				err := s.mutate(kind, r.PathValue("id"), method, fields)
				if err != nil {
					code := 400
					if errors.Is(err, os.ErrNotExist) {
						code = 404
					}
					var pe *os.PathError
					if errors.As(err, &pe) && code != 404 {
						code = 500
					}
					http.Error(w, err.Error(), code)
					return
				}
				respond(w, map[string]bool{"ok": true})
			})
		}
	}
}
