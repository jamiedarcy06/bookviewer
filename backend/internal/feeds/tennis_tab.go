package feeds

import (
	"bookviewer/internal/domain"
	"context"
	"fmt"
	"net/url"
	"regexp"
	"strings"
	"time"
)

// TAB tennis (docs/tab.txt): /sports/Tennis lists competitions ("ATP",
// "WTA", "Challenger", "WTA 125 Tour", "ITF Mens", "... Doubles", "...
// Futures") with their open tournaments; one tournament read carries every
// match with every market inline (the competition-level matches shortcut is
// an Akamai 403 -- never call it). Only tour competitions are read; the
// fixture gate does the rest. betOption names: "Head To Head", "Line"/"Extra
// Line" (games), "Set Line", "Total Games Over/Under", "Total Sets
// Over/Under", "Player Total Games Over/Under", "1st Set Winner", and the
// set-scoped "Set Winner"/"Set Total Games Over/Under"/"Set Game Line" whose
// set is the "S{n}" token in the market's internal name. Labels carry a
// leading "S1 ", a trailing " S1" and a trailing " Games"/" Sets" that are
// stripped before parsing.
var tabTennisSetToken = regexp.MustCompile(`\bS(\d+)\b`)
var tabTennisLabelSet = regexp.MustCompile(`^S\d+\s+|\s+S\d+$`)
var tabTennisUnit = regexp.MustCompile(`(?i)\s+(games|sets)$`)

func tabTennisCompetition(name string) bool { return tennisTourCompetition(name) }

func tabTennisMarket(betOption, internal string) string {
	switch betOption {
	case "Head To Head":
		return "match_winner"
	case "Line", "Extra Line":
		return tennisGameLine
	case "Set Line":
		return tennisSetLine
	case "Total Games Over/Under":
		return tennisTotalGames
	case "Total Sets Over/Under":
		return tennisTotalSets
	case "Player Total Games Over/Under":
		return tennisPlayerGames
	case "1st Set Winner":
		return tennisSet1Winner
	case "Tiebreak in Match":
		return tennisTiebreak
	case "Total Games Odd/Even":
		return tennisOddEven
	case "Set Winner", "Set Total Games Over/Under", "Set Game Line":
		if m := tabTennisSetToken.FindStringSubmatch(internal); m == nil || m[1] != "1" {
			return ""
		}
		return map[string]string{"Set Winner": tennisSet1Winner, "Set Total Games Over/Under": tennisSet1TotalGames, "Set Game Line": tennisSet1GameLine}[betOption]
	}
	return ""
}

func (t *TAB) fetchTennis(ctx context.Context) (domain.Batch, error) {
	root := "https://api.beta.tab.com.au/v1/tab-info-service/sports/Tennis"
	var body Object
	at, err := t.get(ctx, root+"?jurisdiction=NSW", &body)
	if err != nil {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: t.Name(), Sport: "tennis", At: at, Partial: true}
	detailCtx, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	for _, cx := range arr(body["competitions"]) {
		c := obj(cx)
		if !tabTennisCompetition(str(c["name"])) {
			continue
		}
		for _, tx := range arr(c["tournaments"]) {
			tn := str(obj(tx)["name"])
			low := strings.ToLower(tn)
			if strings.Contains(low, "doubles") || strings.Contains(low, "qualif") {
				continue
			}
			if detailCtx.Err() != nil {
				acquisitionWarning(&b, detailCtx.Err())
				return t.cards.batch(b), nil
			}
			var tour Object
			read, err := t.get(detailCtx, root+"/competitions/"+url.PathEscape(str(c["name"]))+"/tournaments/"+url.PathEscape(tn)+"?jurisdiction=NSW", &tour)
			if err != nil {
				acquisitionWarning(&b, fmt.Errorf("%s: %w", tn, err))
				continue
			}
			for _, mx := range arr(tour["matches"]) {
				card := obj(mx)
				if strings.Contains(str(card["name"]), "/") {
					continue
				}
				f, ok := tabFixture("tennis", card)
				if !ok || !eligible(f, read) {
					continue
				}
				t.cards.put("tennis", f, parseTABTennis(f, card, read), read, true)
			}
		}
	}
	return t.cards.batch(b), nil
}

func parseTABTennis(f domain.Fixture, card Object, at time.Time) []domain.Quote {
	var out []domain.Quote
	for _, x := range arr(card["markets"]) {
		m := obj(x)
		if m["isOpen"] == false {
			continue
		}
		bet := str(m["betOption"])
		key := tabTennisMarket(bet, str(m["name"]))
		if key == "" {
			noteUnmapped("tab", "tennis", bet, "")
			continue
		}
		var sels []auSelection
		for _, px := range arr(m["propositions"]) {
			p := obj(px)
			if p["isOpen"] == false {
				continue
			}
			raw := str(p["name"])
			label := tabTennisUnit.ReplaceAllString(tabTennisLabelSet.ReplaceAllString(raw, ""), "")
			leg := priceLeg(label, num(p["returnWin"]))
			leg.VenueMarket, leg.VenueSelection = bet, raw
			sels = append(sels, auSelection{Label: label, Leg: sgmRef(leg, str(p["id"]))})
		}
		out = append(out, auQuotes(f, key, "", 0, sels, at)...)
	}
	return uniqueQuotes(out)
}
