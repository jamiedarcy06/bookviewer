package identity

import (
	_ "embed"
	"encoding/json"
)

// Exact first-team aliases from ESPN's Champions League roster and native
// catalogs captured 2026-11-24. No substring/nickname matching across clubs.
//go:embed ucl_teams.json
var uclTeams []byte

// La Liga: ESPN soccer/esp.1's 2026-27 roster plus each venue's spelling,
// captured 2026-12-01. Same exact-alias rules as the Champions League table.
//go:embed laliga_teams.json
var laligaTeams []byte

func registerUCL() {
	registerSoccerTable("ucl", "Champions League", uclTeams)
	registerSoccerTable("laliga", "La Liga", laligaTeams)
}

func registerSoccerTable(sport, label string, raw []byte) {
	t := table{Lookup: map[string]string{}, Names: map[string]string{}}
	var clubs map[string][]string
	if err := json.Unmarshal(raw, &clubs); err != nil {
		panic(err)
	}
	for code, names := range clubs {
		t.Names[code] = names[0]
		for _, name := range names {
			k := Normalize(name, true)
			if old := t.Lookup[k]; old != "" && old != code {
				panic("ambiguous " + label + " club alias: " + name)
			}
			t.Lookup[k] = code
		}
	}
	tables[sport] = t
}
