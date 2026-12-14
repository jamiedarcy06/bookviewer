package ptoauth

import (
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"time"
)

type RampPlan struct {
	League            string             `json:"league"`
	GameID            string             `json:"game_id"`
	Categories        []string           `json:"categories"`
	Stages            []int              `json:"stages"`
	StageSeconds      int                `json:"stage_seconds"`
	SendIntervalMS    int                `json:"send_interval_ms"`
	SkipStatus        bool               `json:"skip_status,omitempty"`
	HoldAfterComplete bool               `json:"hold_after_complete,omitempty"`
	MaximumSeconds    int                `json:"maximum_seconds,omitempty"`
	Release           <-chan struct{}    `json:"-"`
	OnProgress        func(RampProgress) `json:"-"`
}
type RampSubscription struct {
	Category        string `json:"category"`
	Snapshots       int    `json:"snapshots"`
	Deltas          int    `json:"deltas"`
	InitialMarkets  int    `json:"initial_markets"`
	InitialListings int    `json:"initial_listings"`
	ListingUpdates  int    `json:"listing_updates"`
	Players         int    `json:"players"`
	Bytes           int    `json:"bytes"`
	players         map[string]bool
}
type RampProgress struct {
	Phase           string  `json:"phase"`
	Sent            int     `json:"sent"`
	Ready           int     `json:"ready"`
	Nonempty        int     `json:"nonempty"`
	Target          int     `json:"target"`
	Seconds         float64 `json:"seconds"`
	FullFrames      int     `json:"full_frames"`
	DeltaFrames     int     `json:"delta_frames"`
	InitialMarkets  int     `json:"initial_markets"`
	InitialListings int     `json:"initial_listings"`
}
type RampResult struct {
	Completed        bool                `json:"all_stages_completed"`
	StatusSubscribed bool                `json:"status_subscribed"`
	Sent             int                 `json:"sent"`
	Ready            int                 `json:"ready"`
	Nonempty         int                 `json:"nonempty"`
	FailedCategory   string              `json:"failed_category,omitempty"`
	InitialMarkets   int                 `json:"initial_markets"`
	InitialListings  int                 `json:"initial_listings"`
	UniquePlayers    int                 `json:"unique_players"`
	Stages           []RampProgress      `json:"completed_stages"`
	Subscriptions    []*RampSubscription `json:"subscriptions"`
}

func LoadRampPlan(path string) (RampPlan, error) {
	b, e := readBounded(path)
	if e != nil {
		return RampPlan{}, e
	}
	var p RampPlan
	if json.Unmarshal(b, &p) != nil {
		return p, errors.New("invalid ramp plan JSON")
	}
	return p, p.validate()
}
func (p RampPlan) validate() error {
	if p.League != "NBA" || !regexp.MustCompile(`^[a-fA-F0-9-]{36}$`).MatchString(p.GameID) || len(p.Categories) == 0 || len(p.Categories) > 128 || len(p.Stages) == 0 || p.StageSeconds < 15 || p.StageSeconds > 90 || p.SendIntervalMS < 200 || p.SendIntervalMS > 2000 || p.MaximumSeconds < 0 || p.MaximumSeconds > 600 {
		return errors.New("invalid bounded one-game ramp plan")
	}
	seen := map[string]bool{}
	for _, cat := range p.Categories {
		if !regexp.MustCompile(`^[A-Z][A-Z0-9_]{1,90}$`).MatchString(cat) || seen[cat] {
			return errors.New("invalid or duplicate category")
		}
		seen[cat] = true
	}
	previous := 0
	for _, n := range p.Stages {
		if n <= previous || n > len(p.Categories) {
			return errors.New("invalid ramp stages")
		}
		previous = n
	}
	return nil
}
func (p RampPlan) Duration() time.Duration {
	if p.MaximumSeconds > 0 {
		return time.Duration(p.MaximumSeconds) * time.Second
	}
	return time.Duration(p.StageSeconds*len(p.Stages))*time.Second + time.Duration(len(p.Categories)*p.SendIntervalMS)*time.Millisecond + 20*time.Second
}

type rampRunner struct {
	plan           RampPlan
	result         RampResult
	byID           map[string]*RampSubscription
	stage          int
	target         int
	nextSend       time.Time
	observingSince time.Time
	started        time.Time
}

func newRamp(p RampPlan) *rampRunner {
	return &rampRunner{plan: p, result: RampResult{StatusSubscribed: !p.SkipStatus}, byID: map[string]*RampSubscription{}, target: p.Stages[0], started: time.Now()}
}
func (r *rampRunner) progress(phase string) RampProgress {
	p := RampProgress{Phase: phase, Sent: r.result.Sent, Target: r.target, Seconds: time.Since(r.started).Seconds()}
	allPlayers := map[string]bool{}
	for _, s := range r.result.Subscriptions {
		if s.Snapshots > 0 {
			p.Ready++
		}
		if s.InitialMarkets > 0 {
			p.Nonempty++
		}
		p.FullFrames += s.Snapshots
		p.DeltaFrames += s.Deltas
		p.InitialMarkets += s.InitialMarkets
		p.InitialListings += s.InitialListings
		for player := range s.players {
			allPlayers[player] = true
		}
	}
	r.result.Ready = p.Ready
	r.result.Nonempty = p.Nonempty
	r.result.InitialMarkets = p.InitialMarkets
	r.result.InitialListings = p.InitialListings
	r.result.UniquePlayers = len(allPlayers)
	return p
}
func (r *rampRunner) publish(phase string) {
	p := r.progress(phase)
	if r.plan.OnProgress != nil {
		r.plan.OnProgress(p)
	}
}
func (r *rampRunner) tick(now time.Time, write func(any) error) (bool, error) {
	if r.result.Completed {
		return !r.plan.HoldAfterComplete, nil
	}
	if r.result.Sent < r.target {
		if now.Before(r.nextSend) {
			return false, nil
		}
		cat := r.plan.Categories[r.result.Sent]
		id := fmt.Sprintf("ramp-%d", r.result.Sent+1)
		if e := write(map[string]any{"id": id, "type": "subscribe", "payload": map[string]any{"operationName": "BetCacheDeltasSubscription", "query": oddsSubscription, "variables": map[string]any{"r": map[string]any{"l": r.plan.League, "t": cat, "g": r.plan.GameID}}}}); e != nil {
			return false, e
		}
		s := &RampSubscription{Category: cat, players: map[string]bool{}}
		r.byID[id] = s
		r.result.Subscriptions = append(r.result.Subscriptions, s)
		r.result.Sent++
		r.nextSend = now.Add(time.Duration(r.plan.SendIntervalMS) * time.Millisecond)
		if r.result.Sent == r.target {
			r.observingSince = now
			r.publish("observing")
		}
		return false, nil
	}
	if now.Sub(r.observingSince) < time.Duration(r.plan.StageSeconds)*time.Second {
		return false, nil
	}
	p := r.progress("stage_completed")
	if p.Ready < r.result.Sent {
		r.publish("missing_initial_snapshots")
		return false, errors.New("stage did not receive every initial snapshot; stopped before adding subscriptions")
	}
	r.result.Stages = append(r.result.Stages, p)
	r.publish("stage_completed")
	r.stage++
	if r.stage == len(r.plan.Stages) {
		r.result.Completed = true
		return !r.plan.HoldAfterComplete, nil
	}
	r.target = r.plan.Stages[r.stage]
	r.observingSince = time.Time{}
	return false, nil
}
func (r *rampRunner) record(id string, raw json.RawMessage) error {
	s := r.byID[id]
	if s == nil {
		return errors.New("odds frame used an unknown subscription id")
	}
	var f struct {
		Full    bool `json:"f"`
		Markets []struct {
			Conditions []struct {
				Player json.RawMessage `json:"pl"`
			} `json:"c"`
			Listings []json.RawMessage `json:"l"`
		} `json:"m"`
		Updates []json.RawMessage `json:"u"`
	}
	if json.Unmarshal(raw, &f) != nil {
		return errors.New("invalid ramp odds frame")
	}
	s.Bytes += len(raw)
	if f.Full {
		s.Snapshots++
		s.InitialMarkets = len(f.Markets)
		s.InitialListings = 0
		for _, m := range f.Markets {
			s.InitialListings += len(m.Listings)
		}
	} else {
		s.Deltas++
	}
	s.ListingUpdates += len(f.Updates)
	for _, m := range f.Markets {
		for _, c := range m.Conditions {
			key := string(c.Player)
			if key != "" && key != "null" && key != "0" {
				s.players[key] = true
			}
		}
	}
	s.Players = len(s.players)
	return nil
}
