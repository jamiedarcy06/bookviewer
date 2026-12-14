package backtest

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func manualQueue() []ManualCandidate {
	win, loss, clv := 120.0, -100.0, .10
	return []ManualCandidate{
		{Bet: Selected{ID: "one", Match: "A v B", Stake: 100, Net: 2.2, Fair: .5, Status: "won", Profit: &win, CLV: &clv}, Recorded: "recorded-one"},
		{Bet: Selected{ID: "two", Match: "C v D", Stake: 100, Net: 2, Fair: .5, Status: "lost", Profit: &loss}, Recorded: "recorded-two"},
		{Bet: Selected{ID: "pending", Stake: 100, Net: 2, Fair: .5, Status: "pending"}},
	}
}

func TestManualDefaultFilters(t *testing.T) {
	r := DefaultManualRules()
	if r.MinOdds != 1 || r.MaxOdds != math.MaxFloat64 {
		t.Fatal("manual odds must be controlled by the probability bounds only", r)
	}
	if r.MinProbability != .35 || r.MaxProbability != .65 || !r.ProbabilityMoneylinesExempt || r.Exposure != "none" {
		t.Fatal(r)
	}
	if len(r.ExcludeBooks) != 2 || r.ExcludeBooks[0] != "polymarket" || r.ExcludeBooks[1] != "polymarket_us" {
		t.Fatal(r.ExcludeBooks)
	}
	bets := []*Bet{bet("poly", "polymarket", "player", 0, 1.5, 8500, "won"), bet("poly-us", "polymarket_us", "player", 0, 1.5, 8500, "won"), bet("tab", "tab", "player", 0, 1.5, 8500, "won")}
	res, err := Run(bets, r)
	if err != nil || len(res.Bets) != 1 || res.Bets[0].ID != "tab" {
		t.Fatal(res, err)
	}
}

func TestManualBlindDecisionsAndPersistence(t *testing.T) {
	dir := t.TempDir()
	s := NewManualStore(dir)
	r := DefaultRules()
	v, err := s.Create("test", r, manualQueue())
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(v)
	for _, bad := range []string{`"status":"won"`, `"recorded-one"`, `"close_fair"`, `"actual"`, `"profit":120`} {
		if strings.Contains(string(raw), bad) {
			t.Fatalf("future data leaked: %s in %s", bad, raw)
		}
	}
	if v.Next.ID != "one" || v.Summary.Entries != 0 {
		t.Fatal(v)
	}
	id := v.ID
	v, err = s.Decide(id, "one", "trade", "good market")
	if err != nil {
		t.Fatal(err)
	}
	if v.Summary.Entries != 1 || v.Summary.Profit != 120 || v.Bankroll != 1120 || *v.Return != .12 || *v.WeightedCLV != .1 || v.Next.ID != "two" {
		t.Fatal(v)
	}
	// A response lost in transit can be retried without a second position.
	if v, err = s.Decide(id, "one", "trade", "good market"); err != nil || len(v.Decisions) != 1 {
		t.Fatal(v, err)
	}
	if _, err = s.Decide(id, "one", "pass", ""); !errors.Is(err, ErrManualConflict) {
		t.Fatal(err)
	}
	if _, err = s.Decide(id, "pending", "trade", ""); !errors.Is(err, ErrManualConflict) {
		t.Fatal(err)
	}
	v, err = s.Decide(id, "two", "pass", "too wide")
	if err != nil {
		t.Fatal(err)
	}
	if v.Summary.Entries != 1 || v.Summary.Profit != 120 || len(v.Decisions) != 2 {
		t.Fatal(v)
	}
	// Reopening the store models a server restart.
	s = NewManualStore(dir)
	v, err = s.Get(id)
	if err != nil || v.Next.ID != "pending" || len(v.Decisions) != 2 {
		t.Fatal(v, err)
	}
	v, err = s.Decide(id, "pending", "trade", "")
	if err != nil || !v.Finished || v.Next != nil || v.Summary.Pending != 1 || v.Summary.Profit != 120 {
		t.Fatal(v, err)
	}
	sessions, err := s.List()
	if err != nil || len(sessions) != 1 {
		t.Fatal(sessions, err)
	}
}

func TestManualLookaheadAndClosingGate(t *testing.T) {
	s := NewManualStore(t.TempDir())
	q := manualQueue()
	q[0].Closing = &ManualClose{At: 9999, Recorded: "close-one", Method: "consensus"}
	for _, id := range []string{"four", "five", "six"} {
		q = append(q, ManualCandidate{Bet: Selected{ID: id, Stake: 100}})
	}
	v, err := s.Create("test", DefaultRules(), q)
	if err != nil {
		t.Fatal(err)
	}
	if len(v.Upcoming) != 3 || v.Upcoming[2].ID != "four" {
		t.Fatal(v.Upcoming)
	}
	if _, err = s.Inspect(v.ID, "four", false); err != nil {
		t.Fatal(err)
	}
	if _, err = s.Inspect(v.ID, "five", false); !errors.Is(err, ErrManualConflict) {
		t.Fatal("unbounded lookahead", err)
	}
	if _, err = s.Inspect(v.ID, "one", true); !errors.Is(err, ErrManualConflict) {
		t.Fatal("close before decision", err)
	}
	if _, err = s.Decide(v.ID, "one", "pass", ""); err != nil {
		t.Fatal(err)
	}
	c, err := s.Inspect(v.ID, "one", true)
	if err != nil || c.Closing.Recorded != "close-one" {
		t.Fatal(c, err)
	}
	if _, err = s.Inspect(v.ID, "five", false); err != nil {
		t.Fatal(err)
	}
	if _, err = s.Inspect(v.ID, "two", true); !errors.Is(err, ErrManualConflict) {
		t.Fatal("undecided close", err)
	}
	if _, err = s.Finish(v.ID); err != nil {
		t.Fatal(err)
	}
	if _, err = s.Inspect(v.ID, "one", true); err != nil {
		t.Fatal("review close after finish", err)
	}
	if _, err = s.Inspect(v.ID, "two", false); !errors.Is(err, ErrManualConflict) {
		t.Fatal(err)
	}
}

func TestManualConcurrentDecisionsAndFinish(t *testing.T) {
	s := NewManualStore(t.TempDir())
	v, err := s.Create("test", DefaultRules(), manualQueue())
	if err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := s.Decide(v.ID, "one", "trade", ""); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	got, err := s.Get(v.ID)
	if err != nil || got.Summary.Entries != 1 {
		t.Fatal(got, err)
	}
	got, err = s.Finish(v.ID)
	if err != nil || got.Next != nil || !got.Finished {
		t.Fatal(got, err)
	}
	if _, err = s.Decide(v.ID, "two", "pass", ""); !errors.Is(err, ErrManualConflict) {
		t.Fatal(err)
	}
	if _, err = s.Get("../escape"); !errors.Is(err, os.ErrNotExist) {
		t.Fatal(err)
	}
}

func TestManualFailedSaveDoesNotAdvance(t *testing.T) {
	dir := t.TempDir()
	s := NewManualStore(dir)
	v, err := s.Create("test", DefaultRules(), manualQueue())
	if err != nil {
		t.Fatal(err)
	}
	// Make replacing the state file fail, while leaving the queue readable.
	p := filepath.Join(dir, v.ID+".json")
	saved, _ := os.ReadFile(p)
	if err = os.Remove(p); err != nil {
		t.Fatal(err)
	}
	if err = os.Mkdir(p, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err = s.Decide(v.ID, "one", "trade", ""); err == nil {
		t.Fatal("expected persistence failure")
	}
	os.Remove(p)
	os.WriteFile(p, saved, 0600)
	got, err := s.Get(v.ID)
	if err != nil || len(got.Decisions) != 0 || got.Next.ID != "one" {
		t.Fatal(got, err)
	}
}

func TestManualClosingFairOverride(t *testing.T) {
	dir := t.TempDir()
	s := NewManualStore(dir)
	q := manualQueue()
	closeFair := .5
	q[0].Bet.CloseFair = &closeFair
	v, err := s.Create("fair", DefaultRules(), q)
	if err != nil {
		t.Fatal(err)
	}
	fair := .6
	if _, err = s.OverrideFair(v.ID, "one", &fair); !errors.Is(err, ErrManualConflict) {
		t.Fatal("undecided entry must stay blind", err)
	}
	if _, err = s.Decide(v.ID, "one", "trade", "original note"); err != nil {
		t.Fatal(err)
	}
	got, err := s.OverrideFair(v.ID, "one", &fair)
	if err != nil {
		t.Fatal(err)
	}
	d := got.Decisions[0]
	if d.FairOverride == nil || *d.Bet.CloseFair != .6 || math.Abs(*d.Bet.CLV-.32) > 1e-12 || math.Abs(*got.WeightedCLV-.32) > 1e-12 || d.Bet.CloseMethod != "manual override" {
		t.Fatalf("override: %+v", got)
	}
	if d.Note != "original note" || d.Action != "trade" || got.Summary.Profit != 120 || got.Next.ID != "two" || *d.RecordedCloseFair != .5 || *d.RecordedCLV != .1 {
		t.Fatalf("frozen data changed: %+v", got)
	}
	s = NewManualStore(dir)
	got, err = s.Get(v.ID)
	if err != nil || math.Abs(*got.WeightedCLV-.32) > 1e-12 {
		t.Fatal(got, err)
	}
	// A second decision/save must not accidentally persist the overridden close
	// into the original bet; passed entries never enter the portfolio CLV.
	if _, err = s.Decide(v.ID, "two", "pass", ""); err != nil {
		t.Fatal(err)
	}
	got, err = s.OverrideFair(v.ID, "two", &fair)
	if err != nil || math.Abs(*got.WeightedCLV-.32) > 1e-12 {
		t.Fatal(got, err)
	}
	for _, invalid := range []float64{-.01, 1.01, math.NaN(), math.Inf(1)} {
		if _, err = s.OverrideFair(v.ID, "one", &invalid); err == nil {
			t.Fatal("accepted invalid fair", invalid)
		}
	}
	if _, err = s.Finish(v.ID); err != nil {
		t.Fatal(err)
	}
	got, err = s.OverrideFair(v.ID, "one", nil)
	if err != nil || got.Decisions[0].FairOverride != nil || *got.Decisions[0].Bet.CloseFair != .5 || *got.WeightedCLV != .1 {
		t.Fatal(got, err)
	}
	// Missing model closes can be supplied, including certain 0/100% estimates.
	for _, fair := range []float64{0, 1} {
		got, err = s.OverrideFair(v.ID, "two", &fair)
		if err != nil || *got.Decisions[1].Bet.CloseFair != fair || *got.Decisions[1].Bet.CLV != 2*fair-1 {
			t.Fatal(got, err)
		}
	}
	got, err = s.OverrideFair(v.ID, "two", nil)
	if err != nil || got.Decisions[1].Bet.CloseFair != nil || got.Decisions[1].Bet.CLV != nil {
		t.Fatal(got, err)
	}
}
