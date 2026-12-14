package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"regexp"
	"strings"
	"time"
)

// Kalshi tennis, read off settled events 2026-12-01 (ATP/WTA Finals):
//   - KX{ATP,WTA}MATCH: two mutually-exclusive contracts, yes_sub_title the
//     player's full name ("If Alexander Zverev wins the ... match ... after a
//     ball has been played"). occurrence_datetime is the scheduled slot.
//   - KX{ATP,WTA}SETWINNER: "{A} vs {B}: Set N Winner", one contract per
//     player; only Set 1 is mapped.
//   - KX{ATP,WTA}GTOTAL: "{A} vs {B}: Total Games", ladder of "Over 18.5
//     games" contracts (strike greater, floor = line; completed games in the
//     full match).
//   - KX{ATP,WTA}GSPREAD: "{Player} -5.5 games", strike greater 5.5 = the
//     game differential in that player's favour is above 5.5 -> Yes is the
//     player at -5.5, No the opponent at +5.5.
// KXATPSSPREAD / KXATPTOTALSETS / KXATPTIEBREAK had no settled contract to
// read and are left out; Challenger / doubles / exhibition series never.
var kalshiTennisSet = regexp.MustCompile(`:\s*Set (\d+) Winner$`)
var kalshiTennisGames = regexp.MustCompile(`(?i)^over ([\d.]+) games$`)
var kalshiTennisSpread = regexp.MustCompile(`(?i)^(.+?) -([\d.]+) games$`)

func (k *Kalshi) fetchTennis(ctx context.Context) (domain.Batch, error) {
	b := domain.Batch{Venue: k.Name(), Sport: "tennis", At: time.Now().UTC()}
	byPair := map[string]domain.Fixture{}
	var firstErr error
	for _, tour := range []string{"KXATP", "KXWTA"} {
		d, err := k.series(ctx, tour+"MATCH", 45*time.Second)
		if err != nil && d.at.IsZero() {
			firstErr = err
			continue
		}
		for _, x := range d.markets {
			e := obj(x)
			ms := arr(e["markets"])
			if len(ms) != 2 || !boolean(e["mutually_exclusive"]) {
				continue
			}
			a, bb := obj(ms[0]), obj(ms[1])
			start := stamp(a["occurrence_datetime"])
			f, ok := fixture("tennis", str(e["event_ticker"]), str(a["yes_sub_title"]), str(bb["yes_sub_title"]), start)
			if !ok || !eligibleScheduled(f, b.At) || byPair[f.TeamA+":"+f.TeamB].ID != "" {
				continue
			}
			b.Fixtures = append(b.Fixtures, f)
			byPair[f.TeamA+":"+f.TeamB] = f
			if q, ok := kalshiTennisWinner(f, "match_winner", a, bb, d.at); ok {
				b.Quotes = append(b.Quotes, q)
			}
		}
	}
	if len(b.Fixtures) == 0 {
		if firstErr != nil {
			return b, firstErr
		}
		return b, nil
	}
	pairOf := func(e Object) (domain.Fixture, bool) {
		title := str(e["title"])
		head, _, _ := strings.Cut(title, ":")
		a, bb, ok := titleTeams(head)
		if !ok {
			return domain.Fixture{}, false
		}
		fa, ok := fixture("tennis", "", a, bb, time.Now())
		if !ok {
			return domain.Fixture{}, false
		}
		f, ok := byPair[fa.TeamA+":"+fa.TeamB]
		return f, ok
	}
	for _, tour := range []string{"KXATP", "KXWTA"} {
		for _, suffix := range []string{"SETWINNER", "GTOTAL", "GSPREAD"} {
			d, err := k.series(ctx, tour+suffix, 120*time.Second)
			if err != nil && d.at.IsZero() {
				acquisitionWarning(&b, err)
				continue
			}
			for _, x := range d.markets {
				e := obj(x)
				f, ok := pairOf(e)
				if !ok {
					continue
				}
				ms := arr(e["markets"])
				switch suffix {
				case "SETWINNER":
					if m := kalshiTennisSet.FindStringSubmatch(str(e["title"])); m == nil || m[1] != "1" || len(ms) != 2 || !boolean(e["mutually_exclusive"]) {
						continue
					}
					if q, ok := kalshiTennisWinner(f, tennisSet1Winner, obj(ms[0]), obj(ms[1]), d.at); ok {
						b.Quotes = append(b.Quotes, q)
					}
				default:
					for _, mx := range ms {
						m := obj(mx)
						if m["status"] != nil && m["status"] != "active" || m["strike_type"] != "greater" || m["floor_strike"] == nil {
							continue
						}
						line := num(m["floor_strike"])
						yes, no := kalshiLeg(m, "yes"), kalshiLeg(m, "no")
						var q domain.Quote
						if suffix == "GTOTAL" {
							hit := kalshiTennisGames.FindStringSubmatch(strings.TrimSpace(str(m["yes_sub_title"])))
							if hit == nil || num(hit[1]) != line {
								continue
							}
							q = total(f, tennisTotalGames, "", line, yes, no, d.at)
						} else {
							hit := kalshiTennisSpread.FindStringSubmatch(strings.TrimSpace(str(m["yes_sub_title"])))
							if hit == nil || num(hit[2]) != line {
								continue
							}
							q, ok = spread(f, tennisGameLine, hit[1], -line, yes, no, d.at)
							if !ok {
								continue
							}
						}
						if pairOK(q) {
							b.Quotes = append(b.Quotes, q)
						}
					}
				}
			}
		}
	}
	return b, nil
}

// kalshiTennisWinner: two Yes contracts, one per player.
func kalshiTennisWinner(f domain.Fixture, key string, a, b Object, at time.Time) (domain.Quote, bool) {
	ia, ib := tennisSide(f, str(a["yes_sub_title"])), tennisSide(f, str(b["yes_sub_title"]))
	if ia < 0 || ib < 0 || ia == ib {
		return domain.Quote{}, false
	}
	var legs [2]domain.Leg
	legs[ia], legs[ib] = kalshiLeg(a, "yes"), kalshiLeg(b, "yes")
	q := tennisTwoWay(f, key, legs[0], legs[1], at)
	return q, pairOK(q)
}
