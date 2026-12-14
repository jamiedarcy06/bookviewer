package feeds

import (
	"bookviewer/internal/identity"
	"bookviewer/internal/transport"
	"context"
	"fmt"
	"log"
	"sort"
	"strings"
	"sync"
	"time"
)

// TennisSchedule keeps identity's tennis pool = the main singles draws of the
// ATP/WTA tour events running now (see identity/tennis.go for why).
//
// ESPN's ATP/WTA scoreboards list each event whole (every round, qualifying
// included, per grouping). The ATP scoreboard carries tour events only
// (Challengers are never on it); the WTA one also carries WTA 125s, so a WTA
// event counts only when the WTA's own calendar (api.wtatennis.com, which
// names each event's level) has a tour-level event (250/500/1000/Grand Slam/
// Finals) in the same week at the same city or under the same name. Unknown
// = excluded. Groupings other than plain "Men's Singles"/"Women's Singles"
// (doubles, mixed, juniors' "Boys'/Girls'", wheelchair) and every round named
// "Qualifying..." are out.
type TennisSchedule struct {
	S *transport.Scheduler
	// AuditNames (BOOKVIEWER_TENNIS_AUDIT=1, scratch servers only) replaces
	// the tour-draw pool with a reference venue's whole board, every pair
	// admitted -- the off-season has no tour draw to run the app against.
	AuditNames func(context.Context) ([]string, error)

	mu        sync.Mutex
	levels    []wtaEvent
	levelsAt  time.Time
	lastOK    time.Time
	lastErr   string
	events    int
	players   int
	eventList []string
}

type wtaEvent struct {
	Level, City, Title string
	From, To           time.Time
}

var wtaTourLevels = map[string]bool{"WTA 250": true, "WTA 500": true, "WTA 1000": true, "Grand Slam": true, "Finals": true, "WTA Finals": true}

// Run refreshes every 15 minutes until ctx ends; a failed pass keeps the
// previous pool.
func (t *TennisSchedule) Run(ctx context.Context) {
	for {
		if err := t.Refresh(ctx); err != nil {
			log.Printf("tennis schedule: %v", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(15 * time.Minute):
		}
	}
}

func (t *TennisSchedule) Status() map[string]any {
	t.mu.Lock()
	defer t.mu.Unlock()
	return map[string]any{"ok_at": t.lastOK, "error": t.lastErr, "events": t.eventList, "players": t.players}
}

func (t *TennisSchedule) Refresh(ctx context.Context) error {
	now := time.Now().UTC()
	if t.AuditNames != nil {
		names, err := t.AuditNames(ctx)
		if err != nil {
			return err
		}
		identity.SetTennisAuditPool(names)
		t.mu.Lock()
		t.lastOK, t.lastErr, t.players, t.eventList = now, "", len(names), []string{"AUDIT POOL (not tour draws)"}
		t.mu.Unlock()
		return nil
	}
	if err := t.loadLevels(ctx, now); err != nil {
		log.Printf("tennis schedule: WTA calendar: %v", err)
	}
	t.mu.Lock()
	levels := append([]wtaEvent{}, t.levels...)
	t.mu.Unlock()
	players := map[string]identity.TennisPlayer{}
	events := map[string]*identity.TennisEvent{}
	var firstErr error
	ok := 0
	for _, tour := range []string{"atp", "wta"} {
		for _, d := range []time.Time{now.Add(-24 * time.Hour), now, now.Add(24 * time.Hour)} {
			var sb Object
			url := fmt.Sprintf("https://site.api.espn.com/apis/site/v2/sports/tennis/%s/scoreboard?dates=%s", tour, d.Format("20060102"))
			if _, err := t.S.JSON(ctx, url, nil, "board", 0, &sb); err != nil {
				if firstErr == nil {
					firstErr = err
				}
				continue
			}
			ok++
			parseTennisScoreboard(tour, sb, levels, players, events)
		}
	}
	if ok == 0 {
		t.mu.Lock()
		t.lastErr = fmt.Sprint(firstErr)
		t.mu.Unlock()
		return firstErr
	}
	ps := make([]identity.TennisPlayer, 0, len(players))
	for _, p := range players {
		ps = append(ps, p)
	}
	es := make([]identity.TennisEvent, 0, len(events))
	names := []string{}
	for _, e := range events {
		es = append(es, *e)
		names = append(names, fmt.Sprintf("%s %s (%s, %d)", strings.ToUpper(e.Tour), e.Name, e.Level, len(e.Players)))
	}
	sort.Strings(names)
	identity.SetTennisPool(ps, es)
	t.mu.Lock()
	t.lastOK, t.lastErr, t.events, t.players, t.eventList = now, "", len(es), len(ps), names
	if firstErr != nil {
		t.lastErr = "partial: " + firstErr.Error()
	}
	t.mu.Unlock()
	return nil
}

func (t *TennisSchedule) loadLevels(ctx context.Context, now time.Time) error {
	t.mu.Lock()
	fresh := now.Sub(t.levelsAt) < 6*time.Hour
	t.mu.Unlock()
	if fresh {
		return nil
	}
	var out Object
	url := fmt.Sprintf("https://api.wtatennis.com/tennis/tournaments/?page=0&pageSize=100&excludeLevels=ITF&from=%s&to=%s", now.Add(-14*24*time.Hour).Format("2006-01-02"), now.Add(14*24*time.Hour).Format("2006-01-02"))
	if _, err := t.S.JSON(ctx, url, map[string]string{"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, "board", 0, &out); err != nil {
		return err
	}
	levels := parseWTALevels(out)
	t.mu.Lock()
	t.levels, t.levelsAt = levels, now
	t.mu.Unlock()
	return nil
}

func parseWTALevels(out Object) []wtaEvent {
	var levels []wtaEvent
	for _, x := range arr(out["content"]) {
		m := obj(x)
		from, e1 := time.Parse("2006-01-02", str(m["startDate"]))
		to, e2 := time.Parse("2006-01-02", str(m["endDate"]))
		if e1 != nil || e2 != nil {
			continue
		}
		title := str(m["title"])
		if i := strings.Index(title, " - "); i > 0 {
			title = title[:i]
		}
		levels = append(levels, wtaEvent{Level: str(m["level"]), City: identity.Normalize(str(m["city"]), false), Title: identity.Normalize(title, false), From: from, To: to.Add(36 * time.Hour)})
	}
	return levels
}

// wtaLevel is the WTA calendar level of an ESPN WTA event, "" if none fits.
func wtaLevel(levels []wtaEvent, name, city string, from, to time.Time) string {
	name, city = identity.Normalize(name, false), identity.Normalize(city, false)
	for _, l := range levels {
		if from.After(l.To) || to.Before(l.From.Add(-36*time.Hour)) {
			continue
		}
		if (city != "" && l.City == city) || (name != "" && l.Title == name) {
			return l.Level
		}
	}
	return ""
}

func parseTennisScoreboard(tour string, sb Object, levels []wtaEvent, players map[string]identity.TennisPlayer, events map[string]*identity.TennisEvent) {
	for _, x := range arr(sb["events"]) {
		e := obj(x)
		from, to := stamp(e["date"]), stamp(e["endDate"])
		if from.IsZero() {
			from = stampLoose(str(e["date"]))
		}
		if to.IsZero() {
			to = stampLoose(str(e["endDate"]))
		}
		for _, gx := range arr(e["groupings"]) {
			g := obj(gx)
			grouping := str(obj(g["grouping"])["displayName"])
			gtour := map[string]string{"Men's Singles": "ATP", "Women's Singles": "WTA"}[grouping]
			if gtour == "" {
				continue
			}
			level := "ATP"
			if gtour == "WTA" {
				city := ""
				for _, cx := range arr(g["competitions"]) {
					if v := str(obj(obj(cx)["venue"])["fullName"]); v != "" {
						city, _, _ = strings.Cut(v, ",")
						break
					}
				}
				level = wtaLevel(levels, str(e["name"]), city, from, to)
				if !wtaTourLevels[level] {
					continue
				}
			}
			id := gtour + ":" + str(e["id"])
			ev := events[id]
			if ev == nil {
				ev = &identity.TennisEvent{ID: id, Tour: tour, Name: str(e["name"]), Level: level}
				events[id] = ev
			}
			in := map[string]bool{}
			for _, c := range ev.Players {
				in[c] = true
			}
			for _, cx := range arr(g["competitions"]) {
				c := obj(cx)
				if strings.HasPrefix(strings.ToLower(str(obj(c["round"])["displayName"])), "qualif") {
					continue
				}
				for _, px := range arr(c["competitors"]) {
					a := obj(obj(px)["athlete"])
					p, ok := tennisAthlete(gtour, str(obj(px)["id"]), a)
					if !ok {
						continue
					}
					players[p.Code] = p
					if !in[p.Code] {
						in[p.Code] = true
						ev.Players = append(ev.Players, p.Code)
					}
				}
			}
		}
	}
}

// tennisAthlete reads ESPN's athlete: the surname is shortName's tail ("F.
// Cina", "L. Romero Gormaz"), the given names displayName's head.
func tennisAthlete(tour, id string, a Object) (identity.TennisPlayer, bool) {
	display := strings.TrimSpace(str(a["displayName"]))
	short := strings.TrimSpace(str(a["shortName"]))
	if id == "" || display == "" || strings.EqualFold(display, "TBD") {
		return identity.TennisPlayer{}, false
	}
	last := short
	if i := strings.Index(short, ". "); i >= 0 && i <= 3 {
		last = strings.TrimSpace(short[i+2:])
	}
	first := ""
	if last != "" && strings.HasSuffix(strings.ToLower(display), strings.ToLower(last)) {
		first = strings.TrimSpace(display[:len(display)-len(last)])
	} else {
		parts := strings.Fields(display)
		if len(parts) < 2 {
			return identity.TennisPlayer{}, false
		}
		first, last = strings.Join(parts[:len(parts)-1], " "), parts[len(parts)-1]
	}
	return identity.TennisPlayer{Code: tour + "-" + id, First: first, Last: last, Name: display}, true
}

func stampLoose(s string) time.Time {
	for _, layout := range []string{"2006-01-02T15:04Z", "2006-01-02T15:04:05Z"} {
		if t, err := time.Parse(layout, s); err == nil {
			return t.UTC()
		}
	}
	return time.Time{}
}
