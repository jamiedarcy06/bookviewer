package backtest

// Manual sessions freeze the qualifying entry prices and rules. Only the next
// entries' allowlisted fields cross the API; closing/settlement data is released
// after an immutable decision. Decisions live separately from the larger queue.
import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"sync"
	"time"
)

type ManualCandidate struct {
	Bet      Selected     `json:"bet"`
	Recorded string       `json:"recorded"`
	Closing  *ManualClose `json:"closing,omitempty"`
}

// Keep only the identity/time of the frozen close, not its large source book.
type ManualClose struct {
	At          float64 `json:"at"`
	Recorded    string  `json:"recorded"`
	Method      string  `json:"method"`
	Provisional bool    `json:"provisional"`
}

func ManualClosing(c *Closing) *ManualClose {
	if c == nil {
		return nil
	}
	at, recorded := c.At, c.Recorded
	// A raw closing board can exist even when no confident closing fair did.
	if at <= 0 {
		at, recorded = c.FinalAt, c.FinalRecorded
	}
	return &ManualClose{At: at, Recorded: recorded, Method: c.Method, Provisional: c.Provisional}
}

const ManualLookahead = 3

func DefaultManualRules() Rules {
	r := DefaultRules()
	r.Exposure, r.SameGame = "none", ""
	r.MinOdds, r.MaxOdds = 1, math.MaxFloat64
	r.MinProbability, r.MaxProbability = .35, .65
	r.ProbabilityMoneylinesExempt = true
	return r
}

// ManualEntry deliberately has no result, close, duration or future path fields.
type ManualEntry struct {
	ID      string   `json:"id"`
	Sport   string   `json:"sport"`
	Match   string   `json:"match"`
	Market  string   `json:"market"`
	Outcome string   `json:"outcome"`
	Venue   string   `json:"venue"`
	Side    int      `json:"side"`
	Entry   float64  `json:"entry_ts"`
	Start   float64  `json:"start"`
	Odds    float64  `json:"odds"`
	Net     float64  `json:"net"`
	Fair    float64  `json:"fair"`
	EV      float64  `json:"ev"`
	Depth   *float64 `json:"depth"`
	Stake   float64  `json:"stake"`
	Sources []string `json:"sources"`
}

func manualEntry(b Selected) ManualEntry {
	return ManualEntry{b.ID, b.Sport, b.Match, b.Market, b.Outcome, b.Venue, b.Side, b.Entry, b.Start, b.Odds, b.Net, b.Fair, b.EV, b.Depth, b.Stake, b.Sources}
}

type ManualDecision struct {
	Action            string    `json:"action"`
	Note              string    `json:"note"`
	At                time.Time `json:"at"`
	Bet               Selected  `json:"bet"` // passed entries are revealed too, but never counted
	FairOverride      *float64  `json:"fair_override"`
	RecordedCloseFair *float64  `json:"recorded_close_fair"`
	RecordedCLV       *float64  `json:"recorded_clv"`
}

type ManualSession struct {
	ID        string           `json:"id"`
	Name      string           `json:"name"`
	Created   time.Time        `json:"created"`
	Rules     Rules            `json:"rules"`
	Total     int              `json:"total"`
	Finished  bool             `json:"finished"`
	Decisions []ManualDecision `json:"decisions"`
}

type ManualView struct {
	ManualSession
	Next          *ManualEntry    `json:"next"`
	Upcoming      []ManualEntry   `json:"upcoming"`
	Summary       Summary         `json:"summary"`
	Bankroll      float64         `json:"bankroll"`
	Return        *float64        `json:"return"`
	WeightedCLV   *float64        `json:"weighted_clv"`
	ClosingMarket json.RawMessage `json:"closing_market,omitempty"` // most recent saved decision only
}

var ErrManualConflict = errors.New("this entry has already changed; reload the session")
var manualID = regexp.MustCompile(`^[a-f0-9]{32}$`)

type ManualStore struct {
	mu         sync.Mutex
	dir        string
	queues     map[string]manualQueueCache
	queueOrder []string
}

type manualQueueCache struct {
	queue    []ManualCandidate
	modified time.Time
	size     int64
}

func NewManualStore(dir string) *ManualStore {
	return &ManualStore{dir: dir, queues: map[string]manualQueueCache{}}
}

func (s *ManualStore) write(path string, v any) error {
	if err := os.MkdirAll(s.dir, 0700); err != nil {
		return err
	}
	raw, err := json.Marshal(v)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(s.dir, ".manual-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(raw); err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), path)
}

func (s *ManualStore) paths(id string) (string, string, error) {
	if !manualID.MatchString(id) {
		return "", "", os.ErrNotExist
	}
	return filepath.Join(s.dir, id+".json"), filepath.Join(s.dir, id+".queue"), nil
}

func (s *ManualStore) load(id string) (ManualSession, []ManualCandidate, error) {
	var state ManualSession
	var queue []ManualCandidate
	p, q, err := s.paths(id)
	if err != nil {
		return state, nil, err
	}
	raw, err := os.ReadFile(p)
	if err != nil {
		return state, nil, err
	}
	if err = json.Unmarshal(raw, &state); err != nil {
		return state, nil, err
	}
	info, err := os.Stat(q)
	if err != nil {
		return state, nil, err
	}
	if cached, ok := s.queues[id]; ok && cached.size == info.Size() && cached.modified.Equal(info.ModTime()) {
		queue = cached.queue
	} else {
		raw, err = os.ReadFile(q)
		if err != nil {
			return state, nil, err
		}
		err = json.Unmarshal(raw, &queue)
		if err == nil {
			if _, ok := s.queues[id]; !ok {
				s.queueOrder = append(s.queueOrder, id)
			}
			s.queues[id] = manualQueueCache{queue, info.ModTime(), info.Size()}
			for len(s.queueOrder) > 4 {
				delete(s.queues, s.queueOrder[0])
				s.queueOrder = s.queueOrder[1:]
			}
		}
	}
	if err == nil && (len(state.Decisions) > len(queue) || state.Total != len(queue)) {
		err = errors.New("invalid manual session")
	}
	return state, queue, err
}

func manualView(state ManualSession, queue []ManualCandidate) ManualView {
	// Keep the frozen model close intact on disk; overrides affect reporting only.
	state.Decisions = append([]ManualDecision{}, state.Decisions...)
	for i := range state.Decisions {
		d := &state.Decisions[i]
		d.RecordedCloseFair, d.RecordedCLV = d.Bet.CloseFair, d.Bet.CLV
		if d.FairOverride != nil {
			fair := *d.FairOverride
			clv := d.Bet.Net*fair - 1
			d.Bet.CloseFair, d.Bet.CLV = &fair, &clv
			d.Bet.CloseMethod, d.Bet.CloseOneSided = "manual override", false
		}
	}
	taken := []Selected{}
	weighted, weight := 0.0, 0.0
	for _, d := range state.Decisions {
		if d.Action == "trade" {
			taken = append(taken, d.Bet)
			if d.Bet.CLV != nil {
				weighted += d.Bet.Stake * *d.Bet.CLV
				weight += d.Bet.Stake
			}
		}
	}
	v := ManualView{ManualSession: state, Summary: summarize(taken), Bankroll: state.Rules.Bankroll, Upcoming: []ManualEntry{}}
	v.Bankroll += v.Summary.Profit
	if state.Rules.Bankroll > 0 {
		x := v.Summary.Profit / state.Rules.Bankroll
		v.Return = &x
	}
	if weight > 0 {
		x := weighted / weight
		v.WeightedCLV = &x
	}
	if !state.Finished && len(state.Decisions) < len(queue) {
		e := manualEntry(queue[len(state.Decisions)].Bet)
		v.Next = &e
		for i := len(state.Decisions) + 1; i < len(queue) && i <= len(state.Decisions)+ManualLookahead; i++ {
			v.Upcoming = append(v.Upcoming, manualEntry(queue[i].Bet))
		}
	}
	return v
}

func (s *ManualStore) Create(name string, r Rules, queue []ManualCandidate) (ManualView, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	id := make([]byte, 16)
	if _, err := rand.Read(id); err != nil {
		return ManualView{}, err
	}
	state := ManualSession{ID: hex.EncodeToString(id), Name: name, Created: time.Now().UTC(), Rules: r, Total: len(queue), Decisions: []ManualDecision{}, Finished: len(queue) == 0}
	p, q, _ := s.paths(state.ID)
	if err := s.write(q, queue); err != nil {
		return ManualView{}, err
	}
	if err := s.write(p, state); err != nil {
		_ = os.Remove(q)
		return ManualView{}, err
	}
	return manualView(state, queue), nil
}

func (s *ManualStore) Get(id string) (ManualView, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	state, q, err := s.load(id)
	if err != nil {
		return ManualView{}, err
	}
	return manualView(state, q), nil
}

// Inspect bounds entry preloads and gates every closing read on a decision.
func (s *ManualStore) Inspect(id, entry string, closing bool) (ManualCandidate, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	state, q, err := s.load(id)
	if err != nil {
		return ManualCandidate{}, err
	}
	if closing {
		// A close is inaccessible until this exact position was decided.
		for i, d := range state.Decisions {
			if d.Bet.ID == entry {
				return q[i], nil
			}
		}
		return ManualCandidate{}, ErrManualConflict
	}
	if state.Finished {
		return ManualCandidate{}, ErrManualConflict
	}
	for i := len(state.Decisions); i < len(q) && i <= len(state.Decisions)+ManualLookahead; i++ {
		if q[i].Bet.ID == entry || entry == "" && i == len(state.Decisions) {
			return q[i], nil
		}
	}
	return ManualCandidate{}, ErrManualConflict
}

func (s *ManualStore) Decide(id, entry, action, note string) (ManualView, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	state, q, err := s.load(id)
	if err != nil {
		return ManualView{}, err
	}
	if action != "trade" && action != "pass" {
		return ManualView{}, errors.New("choose trade or pass")
	}
	// Retry after a lost response: acknowledge the exact saved decision only.
	for _, d := range state.Decisions {
		if d.Bet.ID == entry {
			if d.Action == action && d.Note == note {
				return manualView(state, q), nil
			}
			return ManualView{}, ErrManualConflict
		}
	}
	if state.Finished || len(state.Decisions) >= len(q) || q[len(state.Decisions)].Bet.ID != entry {
		return ManualView{}, ErrManualConflict
	}
	b := q[len(state.Decisions)].Bet
	state.Decisions = append(state.Decisions, ManualDecision{Action: action, Note: note, At: time.Now().UTC(), Bet: b})
	state.Finished = len(state.Decisions) == len(q)
	p, _, _ := s.paths(id)
	if err = s.write(p, state); err != nil {
		return ManualView{}, err
	}
	return manualView(state, q), nil
}

// OverrideFair is available only after the exact entry has been decided.
// nil restores the recorded close. Trade/pass, entry and settlement stay frozen.
func (s *ManualStore) OverrideFair(id, entry string, fair *float64) (ManualView, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if fair != nil && (math.IsNaN(*fair) || *fair < 0 || *fair > 1) {
		return ManualView{}, errors.New("closing fair must be between 0% and 100%")
	}
	state, q, err := s.load(id)
	if err != nil {
		return ManualView{}, err
	}
	for i := range state.Decisions {
		if state.Decisions[i].Bet.ID != entry {
			continue
		}
		state.Decisions[i].FairOverride = fair
		p, _, _ := s.paths(id)
		if err = s.write(p, state); err != nil {
			return ManualView{}, err
		}
		return manualView(state, q), nil
	}
	return ManualView{}, ErrManualConflict
}

func (s *ManualStore) Finish(id string) (ManualView, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	state, q, err := s.load(id)
	if err != nil {
		return ManualView{}, err
	}
	state.Finished = true
	p, _, _ := s.paths(id)
	if err = s.write(p, state); err != nil {
		return ManualView{}, err
	}
	return manualView(state, q), nil
}

func (s *ManualStore) List() ([]ManualSession, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	paths, err := filepath.Glob(filepath.Join(s.dir, "*.json"))
	if err != nil {
		return nil, err
	}
	out := []ManualSession{}
	for _, p := range paths {
		var state ManualSession
		raw, err := os.ReadFile(p)
		if err != nil {
			return nil, err
		}
		if err = json.Unmarshal(raw, &state); err != nil {
			return nil, err
		}
		out = append(out, state)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Created.After(out[j].Created) })
	return out, nil
}
