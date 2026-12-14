package main

import (
	"reflect"
	"testing"
)

func TestSportsConfiguration(t *testing.T) {
	t.Setenv("BOOKVIEWER_SPORTS", "")
	if defaultSports() != "nba,nfl,ncaab,ncaaf,epl,ucl,laliga,tennis" {
		t.Fatal("default collection should include NBA, NFL, NCAAB, NCAAF, EPL, Champions League, La Liga and tennis")
	}
	t.Setenv("BOOKVIEWER_SPORTS", "nba,ncaab")
	sports, err := parseSports(defaultSports())
	if err != nil || !reflect.DeepEqual(sports, []string{"nba", "ncaab"}) {
		t.Fatalf("environment selection: %v, %v", sports, err)
	}
	sports, err = parseSports(" NFL, nba, NFL ")
	if err != nil || !reflect.DeepEqual(sports, []string{"nfl", "nba"}) {
		t.Fatalf("normalized selection: %v, %v", sports, err)
	}
	for _, value := range []string{"", "nba,", "nba,mlb"} {
		if _, err := parseSports(value); err == nil {
			t.Fatalf("accepted invalid selection %q", value)
		}
	}
}
