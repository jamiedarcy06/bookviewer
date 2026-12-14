package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/identity"
	"encoding/json"
	"os"
	"strings"
	"testing"
	"time"
)

func TestPlayerActionLabelsJoinOrdinaryProps(t *testing.T) {
	at := time.Now()
	f, _ := fixture("nba", "g", "Clippers", "Pelicans", at.Add(time.Hour))
	for _, action := range []string{"to get", "to score"} {
		qs := auQuotes(f, "nba_player_points", "", 0, []auSelection{{Label: "Zion Williamson " + action + " 25+", Leg: priceLeg("", 2)}}, at)
		if len(qs) != 1 || qs[0].Subject != "zion williamson" || *qs[0].Line != 24.5 {
			t.Fatal(qs)
		}
	}
}

func TestTABCapturedNFLPlayerIdentity(t *testing.T) {
	raw, err := os.ReadFile("testdata/australian/tab_nfl_chicago.json")
	if err != nil {
		t.Fatal(err)
	}
	var saved struct {
		Fixture domain.Fixture
		At      time.Time
		Card    Object
	}
	if err = json.Unmarshal(raw, &saved); err != nil {
		t.Fatal(err)
	}
	qs := parseTAB(saved.Fixture, saved.Card, saved.At)
	found := map[string]bool{}
	for _, q := range qs {
		if !strings.Contains(q.Market, "_player_") {
			continue
		}
		if strings.HasPrefix(q.Subject, "b ") || strings.HasPrefix(q.Subject, "c ") || strings.HasPrefix(q.Subject, "swift ") || !identity.IndividualPlayer(q.Subject) {
			t.Fatalf("unresolved TAB player %+v", q)
		}
		found[q.Subject] = true
	}
	for _, name := range []string{"baker mayfield", "caleb williams", "dandre swift", "bucky irving"} {
		if !found[name] {
			t.Fatal("missing", name)
		}
	}
}

func TestTABInitialsStayUnresolvedWhenAmbiguous(t *testing.T) {
	for _, raw := range []string{"DJ Moore (BUF)", "DJ Moore 100+ Yds", "DJ Moore Over 50.5 Yds"} {
		if got := tabPlayerLabel(raw, nil); got != raw {
			t.Fatalf("ordinary first-name order reversed: %s -> %s", raw, got)
		}
	}
	for raw, want := range map[string]string{"MOORE DJ 100+ Yds": "dj moore 100+ Yds", "HOCKENSON TJ Ovr 40.5": "tj hockenson Ovr 40.5"} {
		if got := tabPlayerLabel(raw, nil); got != want {
			t.Fatal(raw, got, want)
		}
	}
	if full, ok := tabFullPlayer("HOCKENSON TJ (MIN)"); !ok || full != "tj hockenson" {
		t.Fatal(full, ok)
	}
	label := "J Williams Over 20.5"
	roster := map[string]bool{"jalen williams": true, "jaylin williams": true}
	if got := tabPlayerLabel(label, roster); got != label {
		t.Fatal("ambiguous initial guessed", got)
	}
	delete(roster, "jaylin williams")
	if got := tabPlayerLabel(label, roster); got != "jalen williams Over 20.5" {
		t.Fatal(got)
	}
}

func TestTABCapturedInitialGivenNames(t *testing.T) {
	raw, err := os.ReadFile("testdata/australian/tab_nfl.json")
	if err != nil {
		t.Fatal(err)
	}
	var saved struct {
		Fixture domain.Fixture
		At      time.Time
		Card    Object
	}
	if err = json.Unmarshal(raw, &saved); err != nil {
		t.Fatal(err)
	}
	found := false
	for _, q := range parseTAB(saved.Fixture, saved.Card, saved.At) {
		if q.Subject == "moore dj" || q.Subject == "hockenson t j" {
			t.Fatal(q)
		}
		if q.Subject == "dj moore" {
			found = true
		}
	}
	if !found {
		t.Fatal("DJ Moore props missing")
	}
}
