package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/focus"
	"context"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"
)

// Near games (within sbNearWindow) go ahead of far ones, far groups wait
// sbFarMinAge, and the +EV page's picked game (whole-game focus) goes first.
func TestSportsbetNearGamesFirstFarSlower(t *testing.T) {
	t.Cleanup(func() { focus.Default.Replace("game", nil) })
	now := time.Now().UTC()
	starts := map[string]time.Time{"far": now.Add(20 * time.Hour), "near": now.Add(time.Hour)}
	fetched := []string{}
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.HasSuffix(r.URL.Path, "/Events") {
			if r.URL.Query().Get("includeLiveEvents") != "" {
				return []any{}, nil
			}
			// Far game listed first, so listing order can't explain the result.
			return []any{
				Object{"id": "far", "competitionName": "NBA", "participant1": "Boston Celtics", "participant2": "San Antonio Spurs", "startTime": starts["far"].Unix()},
				Object{"id": "near", "competitionName": "NBA", "participant1": "Indiana Pacers", "participant2": "Chicago Bulls", "startTime": starts["near"].Unix()},
			}, nil
		}
		if strings.Contains(r.URL.Path, "SportsCard") {
			return Object{"marketGrouping": []any{
				Object{"id": "props", "marketList": []any{Object{"name": "4+ Made Threes"}}},
				Object{"id": "q1", "marketList": []any{Object{"name": "1st Quarter Total Points"}}},
			}}, nil
		}
		parts := strings.Split(r.URL.Path, "/")
		gid, ev := parts[len(parts)-2], parts[len(parts)-4]
		fetched = append(fetched, ev+":"+gid)
		if gid == "props" {
			return []any{Object{"name": "4+ Made Threes", "selections": []any{Object{"name": "Brandon Miller", "statusCode": "A", "price": Object{"winPrice": 2.2}}}}}, nil
		}
		return []any{Object{"name": "1st Quarter Total Points", "selections": []any{Object{"name": "Over 55.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}, Object{"name": "Under 55.5", "statusCode": "A", "price": Object{"winPrice": 1.9}}}}}, nil
	})
	s := &Sportsbet{HTTP: h}
	if _, err := s.Fetch(context.Background(), "nba"); err != nil {
		t.Fatal(err)
	}
	// Discovery reads each card's due Q1 early; the rotation after it puts
	// the near game's props ahead of the far game's quarter group.
	rot := []string{}
	for _, x := range fetched {
		if x != "near:q1" && x != "far:q1" {
			rot = append(rot, x)
		}
	}
	if strings.Join(rot, ",") != "near:props,far:props" {
		t.Fatalf("cold rotation: %v (all %v)", rot, fetched)
	}
	age := func(d time.Duration) {
		s.mu.Lock()
		for k, g := range s.groups {
			g.at, g.tried = time.Now().Add(-d), time.Now().Add(-d)
			s.groups[k] = g
		}
		s.mu.Unlock()
	}
	// 2.5 min old: the near game's groups are due, the far game's are not.
	age(150 * time.Second)
	fetched = nil
	if _, err := s.Fetch(context.Background(), "nba"); err != nil {
		t.Fatal(err)
	}
	for _, x := range fetched {
		if strings.HasPrefix(x, "far:") {
			t.Fatalf("far group re-read inside sbFarMinAge: %v", fetched)
		}
	}
	if len(fetched) != 2 {
		t.Fatalf("near groups not refreshed: %v", fetched)
	}
	// Past sbFarMinAge the far game is read too, after the near one.
	age(sbFarMinAge + 10*time.Second)
	fetched = nil
	if _, err := s.Fetch(context.Background(), "nba"); err != nil {
		t.Fatal(err)
	}
	if len(fetched) != 4 || !strings.HasPrefix(fetched[0], "near:") || !strings.HasPrefix(fetched[3], "far:") {
		t.Fatalf("near-before-far: %v", fetched)
	}
	// The +EV page picks the far game: its groups go first, even expired ones.
	f, _ := fixture("nba", "far", "Boston Celtics", "San Antonio Spurs", time.Unix(starts["far"].Unix(), 0))
	focus.Default.Touch("game", focus.FromFixture("", f, focus.Game, time.Now().Add(focus.GameTTL)))
	age(sbGroupMaxAge + time.Minute)
	fetched = nil
	if _, err := s.Fetch(context.Background(), "nba"); err != nil {
		t.Fatal(err)
	}
	// (Each card's due Q1 is still read during discovery, card by card.)
	pos := map[string]int{}
	for i, x := range fetched {
		pos[x] = i + 1
	}
	if pos["far:q1"] == 0 || pos["far:props"] == 0 || pos["near:props"] == 0 || pos["far:props"] > pos["near:props"] {
		t.Fatalf("picked game not refreshed first: %v", fetched)
	}
	_ = domain.Quote{}
}

// One near game must not take the whole budget: with the rotation short, an
// expired far group (6 min against its 4-min cadence) outranks a near prop
// group that is only 70s old (against 1 min).
func TestSportsbetFarGamesNotStarvedByNearOne(t *testing.T) {
	now := time.Now().UTC()
	fetched := []string{}
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.HasSuffix(r.URL.Path, "/Events") {
			if r.URL.Query().Get("includeLiveEvents") != "" {
				return []any{}, nil
			}
			es := []any{Object{"id": "near", "competitionName": "NBA", "participant1": "Indiana Pacers", "participant2": "Chicago Bulls", "startTime": now.Add(30 * time.Minute).Unix()}}
			for i, p := range [][2]string{{"Boston Celtics", "San Antonio Spurs"}, {"Miami Heat", "Cleveland Cavaliers"}, {"Denver Nuggets", "Toronto Raptors"}} {
				es = append(es, Object{"id": fmt.Sprint("far", i), "competitionName": "NBA", "participant1": p[0], "participant2": p[1], "startTime": now.Add(20 * time.Hour).Unix()})
			}
			return es, nil
		}
		if strings.Contains(r.URL.Path, "SportsCard") {
			gs := []any{}
			for i := 0; i < 8; i++ {
				gs = append(gs, Object{"id": fmt.Sprint("p", i), "marketList": []any{Object{"name": "4+ Made Threes"}}})
			}
			return Object{"marketGrouping": gs}, nil
		}
		parts := strings.Split(r.URL.Path, "/")
		fetched = append(fetched, parts[len(parts)-4])
		return []any{Object{"name": "4+ Made Threes", "selections": []any{Object{"name": "Brandon Miller", "statusCode": "A", "price": Object{"winPrice": 2.2}}}}}, nil
	})
	s := &Sportsbet{HTTP: h}
	for i := 0; i < 20; i++ { // cold: read everything
		if _, err := s.Fetch(context.Background(), "nba"); err != nil {
			t.Fatal(err)
		}
	}
	s.mu.Lock()
	for k, g := range s.groups {
		d := 6 * time.Minute
		if strings.Contains(k, ":near:") {
			d = 70 * time.Second
		}
		g.at, g.tried = time.Now().Add(-d), time.Now().Add(-d)
		s.groups[k] = g
	}
	s.lastFetch["nba"] = time.Now() // short period -> short rotation budget
	s.mu.Unlock()
	fetched = nil
	if _, err := s.Fetch(context.Background(), "nba"); err != nil {
		t.Fatal(err)
	}
	if len(fetched) == 0 || len(fetched) >= 32 {
		t.Fatalf("budget not short as the test needs: %v", fetched)
	}
	if fetched[0] == "near" {
		t.Fatalf("near game's barely-due groups went ahead of expired far groups: %v", fetched)
	}
}

// Live 2026-11-29: a near game whose groups never get back under ~1.3x their
// cadence must not keep far games' never-read groups out for good -- an
// unread group ages from when its card first listed it.
func TestSportsbetUnreadFarGroupsAgeIn(t *testing.T) {
	now := time.Now().UTC()
	fetched := []string{}
	farListed := false
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.HasSuffix(r.URL.Path, "/Events") {
			if r.URL.Query().Get("includeLiveEvents") != "" {
				return []any{}, nil
			}
			es := []any{Object{"id": "near", "competitionName": "NBA", "participant1": "Indiana Pacers", "participant2": "Chicago Bulls", "startTime": now.Add(30 * time.Minute).Unix()}}
			if farListed {
				es = append(es, Object{"id": "far", "competitionName": "NBA", "participant1": "Miami Heat", "participant2": "Cleveland Cavaliers", "startTime": now.Add(20 * time.Hour).Unix()})
			}
			return es, nil
		}
		if strings.Contains(r.URL.Path, "SportsCard") {
			gs := []any{}
			for i := 0; i < 40; i++ {
				gs = append(gs, Object{"id": fmt.Sprint("p", i), "marketList": []any{Object{"name": "4+ Made Threes"}}})
			}
			return Object{"marketGrouping": gs}, nil
		}
		parts := strings.Split(r.URL.Path, "/")
		fetched = append(fetched, parts[len(parts)-4])
		return []any{Object{"name": "4+ Made Threes", "selections": []any{Object{"name": "Brandon Miller", "statusCode": "A", "price": Object{"winPrice": 2.2}}}}}, nil
	})
	s := &Sportsbet{HTTP: h}
	for i := 0; i < 30; i++ {
		if _, err := s.Fetch(context.Background(), "nba"); err != nil {
			t.Fatal(err)
		}
	}
	setAges := func(seenAgo time.Duration) {
		s.mu.Lock()
		for k, g := range s.groups {
			if strings.Contains(k, ":near:") {
				g.at, g.tried = time.Now().Add(-90*time.Second), time.Now().Add(-90*time.Second) // 1.5x cadence
			} else {
				g.seen = time.Now().Add(-seenAgo)
			}
			s.groups[k] = g
		}
		s.lastFetch["nba"] = time.Now() // short rotation budget
		s.mu.Unlock()
	}
	run := func() []string {
		fetched = nil
		if _, err := s.Fetch(context.Background(), "nba"); err != nil {
			t.Fatal(err)
		}
		return fetched
	}
	farListed = true
	setAges(0)
	got := run() // far just listed: 1.25x vs the near game's 1.5x
	if len(got) == 0 || got[0] != "near" {
		t.Fatalf("just-listed far groups jumped a starved near game: %v", got)
	}
	setAges(2 * time.Minute) // far unread 2 min: 1.75x
	got = run()
	if len(got) == 0 || got[0] != "far" {
		t.Fatalf("far game's unread groups never aged in: %v", got)
	}
}
