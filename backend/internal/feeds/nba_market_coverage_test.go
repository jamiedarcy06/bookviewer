package feeds

import (
	"bookviewer/internal/domain"
	"compress/gzip"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strings"
	"testing"
	"time"
)

func nbaCapture(t *testing.T, name string) Object {
	t.Helper()
	f, err := os.Open("testdata/" + name + ".json.gz")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	z, err := gzip.NewReader(f)
	if err != nil {
		t.Fatal(err)
	}
	defer z.Close()
	var out Object
	if err := json.NewDecoder(z).Decode(&out); err != nil {
		t.Fatal(err)
	}
	return out
}

// Captured from the public NBA feeds on 2026-11-23, MEM at CHA.
func TestKalshiNBAPeriodsAndRaces(t *testing.T) {
	data := nbaCapture(t, "nba_kalshi_period_race")
	now := time.Now().UTC()
	f, _ := fixture("nba", "game", "Memphis", "Charlotte", now.Add(time.Hour))
	cache := map[string]detail{}
	for suffix, key := range kalshiNBAGame {
		e := obj(data[suffix])
		qs := parseKalshiGame(f, key, e, now)
		if len(qs) == 0 {
			t.Fatalf("%s dropped", suffix)
		}
		cache["KXNBA"+suffix] = detail{now, []any{e}}
		for _, q := range qs {
			if err := q.Validate(); err != nil {
				t.Fatal(err)
			}
			if q.Market != key || !q.Observed.Equal(now) {
				t.Fatalf("wrong identity: %+v", q)
			}
		}
		q, m := qs[0], obj(arr(e["markets"])[0])
		if suffix == "RACE" {
			if len(qs) != 1 || *q.Line != 10 || !strings.HasSuffix(q.Legs[0].Ref, "-CHA|yes") || !strings.HasSuffix(q.Legs[1].Ref, "-MEM|yes") {
				t.Fatalf("race orientation/threshold: %+v", q)
			}
		} else if strings.HasSuffix(key, "_line") {
			if *q.Line != -num(m["floor_strike"]) || q.Legs[0].Ref != str(m["ticker"])+"|yes" {
				t.Fatalf("spread flipped: %+v", q)
			}
		} else if *q.Line != num(m["floor_strike"]) {
			t.Fatalf("total strike: %+v", q)
		}
	}
	// Exercise Fetch too: race event tickers have an extra '-10' segment,
	// so joining solely on the old GAME ticker suffix would drop them.
	code := "26NOV23MEMCHA"
	cache["KXNBAGAME"] = detail{now, []any{Object{"event_ticker": "KXNBAGAME-" + code, "mutually_exclusive": true, "markets": []any{
		Object{"yes_sub_title": "Memphis", "occurrence_datetime": f.Start.Add(3 * time.Hour).Format(time.RFC3339), "yes_ask_dollars": ".5"},
		Object{"yes_sub_title": "Charlotte", "yes_ask_dollars": ".5"},
	}}}}
	for _, s := range []string{"SPREAD", "TOTAL"} {
		cache["KXNBA"+s] = detail{now, nil}
	}
	for s := range kalshiPlayer["nba"] {
		cache["KXNBA"+s] = detail{now, nil}
	}
	for s := range kalshiGameExtra["nba"] {
		cache["KXNBA"+s] = detail{now, nil}
	}
	k := &Kalshi{cache: cache}
	b, err := k.Fetch(context.Background(), "nba")
	if err != nil {
		t.Fatal(err)
	}
	keys := map[string]bool{}
	for _, q := range b.Quotes {
		keys[q.Market] = true
	}
	for _, key := range kalshiNBAGame {
		if !keys[key] {
			t.Errorf("Fetch missing %s", key)
		}
	}
}

func TestKalshiRaceRejectsAmbiguousTeamsAndThresholds(t *testing.T) {
	now := time.Now()
	f, _ := fixture("nba", "game", "Memphis", "Charlotte", now.Add(time.Hour))
	for _, change := range []string{"duplicate", "unknown", "threshold", "inactive", "notexclusive"} {
		e := obj(nbaCapture(t, "nba_kalshi_period_race")["RACE"])
		m := obj(arr(e["markets"])[0])
		switch change {
		case "duplicate":
			m["yes_sub_title"] = obj(arr(e["markets"])[1])["yes_sub_title"]
		case "unknown":
			m["yes_sub_title"] = "Unknown team"
		case "threshold":
			obj(m["custom_strike"])["Points"] = "20"
		case "inactive":
			m["status"] = "closed"
		case "notexclusive":
			e["mutually_exclusive"] = false
		}
		if qs := parseKalshiGame(f, "nba_race_to_points", e, now); len(qs) != 0 {
			t.Errorf("accepted %s", change)
		}
	}
}

func TestSportsbetCapturedFullPlayerLadders(t *testing.T) {
	data := nbaCapture(t, "nba_sportsbet_ladders")
	now := time.Now()
	f, _ := fixture("nba", "game", "Memphis", "Charlotte", now.Add(time.Hour))
	for _, gid := range []string{"710", "567", "568", "569"} {
		ms := arr(obj(data["groups"])[gid])
		qs := uniqueQuotes(parseSportsbet(f, ms, now))
		if len(qs) < len(ms) {
			t.Fatalf("group %s: %d markets -> only %d quotes", gid, len(ms), len(qs))
		}
		for _, q := range qs {
			if q.Subject == "" || q.Line == nil || !domain.HalfLine(*q.Line) {
				t.Fatalf("bad prop: %+v", q)
			}
			if err := q.Validate(); err != nil {
				t.Fatal(err)
			}
		}
		if gid != "710" {
			continue
		}
		for n := 1; n <= 8; n++ {
			found := false
			for _, q := range qs {
				if q.Subject != "brandon miller" || q.Market != "nba_player_threes" || *q.Line != float64(n)-.5 {
					continue
				}
				found = true
				if q.Legs[0].Odds <= 1 {
					t.Fatalf("no %d+ price", n)
				}
				if n == 4 && (q.Legs[0].Odds != 2.2 || q.Legs[1].Odds != 1.64) {
					t.Fatalf("4+ and O/U did not merge: %+v", q)
				}
			}
			if !found {
				t.Errorf("Miller %d+ threes missing", n)
			}
		}
	}
}

func TestSportsbetLargeSlateCollectsBeyondOldGroupCeiling(t *testing.T) {
	data := nbaCapture(t, "nba_sportsbet_ladders")
	now := time.Now().UTC()
	reads := 0
	h := mockSweep(t, func(r *http.Request) (any, error) {
		if strings.HasSuffix(r.URL.Path, "/Events") {
			if r.URL.Query().Get("includeLiveEvents") != "" {
				return []any{}, nil
			}
			es := []any{}
			for i := 0; i < 8; i++ {
				es = append(es, Object{"id": fmt.Sprint(i), "competitionName": "NBA", "participant1": "Memphis", "participant2": "Charlotte", "startTime": now.Add(time.Hour).Unix()})
			}
			return es, nil
		}
		if strings.Contains(r.URL.Path, "SportsCard") {
			return data["card"], nil
		}
		reads++
		parts := strings.Split(r.URL.Path, "/")
		gid := parts[len(parts)-2]
		if ms := obj(data["groups"])[gid]; ms != nil {
			return ms, nil
		}
		return []any{}, nil
	})
	s := &Sportsbet{HTTP: h}
	if _, err := s.Fetch(context.Background(), "nba"); err != nil {
		t.Fatal(err)
	}
	if reads <= 28 {
		t.Fatalf("still limited to %d group reads", reads)
	}
	// Known unsupported headings never consume a group request.
	for id := range s.groups {
		if strings.HasSuffix(id, ":590") || strings.HasSuffix(id, ":297") {
			t.Errorf("requested unsupported group %s", id)
		}
	}
}

func TestSportsbetPartialInlineGroupStillFetchesFullLadder(t *testing.T) {
	for _, preview := range []bool{false, true} {
		t.Run(fmt.Sprint(preview), func(t *testing.T) {
			now := time.Now().UTC()
			selection := Object{"name": "Brandon Miller", "statusCode": "A", "price": Object{"winPrice": 2.2}}
			first := Object{"name": "1+ Made Threes", "selections": []any{}}
			if preview {
				first["selections"] = []any{selection}
			}
			reads := 0
			h := mockSweep(t, func(r *http.Request) (any, error) {
				if strings.HasSuffix(r.URL.Path, "/Events") {
					if r.URL.Query().Get("includeLiveEvents") != "" {
						return []any{}, nil
					}
					return []any{Object{"id": "9", "competitionName": "NBA", "participant1": "Memphis", "participant2": "Charlotte", "startTime": now.Add(time.Hour).Unix()}}, nil
				}
				if strings.Contains(r.URL.Path, "SportsCard") {
					return Object{"marketGrouping": []any{Object{"id": "710", "marketList": []any{first, Object{"name": "4+ Made Threes"}}}}}, nil
				}
				reads++
				return []any{Object{"name": "4+ Made Threes", "selections": []any{selection}}}, nil
			})
			s := &Sportsbet{HTTP: h}
			b, err := s.Fetch(context.Background(), "nba")
			if err != nil {
				t.Fatal(err)
			}
			if reads != 1 || len(b.Quotes) != 1 || *b.Quotes[0].Line != 3.5 {
				t.Fatalf("preview hid 4+ ladder: reads=%d %+v", reads, b.Quotes)
			}
		})
	}
}
