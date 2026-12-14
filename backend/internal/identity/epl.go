package identity

import (
	_ "embed"
	"encoding/json"
)

// Exact, league-scoped aliases shared with the offline result grader.
// Never match an ambiguous nickname, women's/youth side or other club.
//go:embed epl_teams.json
var eplTeams []byte

func registerEPL() {
	t := table{Lookup: map[string]string{}, Names: map[string]string{}}
	var clubs map[string][]string
	if err := json.Unmarshal(eplTeams, &clubs); err != nil {
		panic(err)
	}
	for code, names := range clubs {
		t.Names[code] = names[0]
		for _, name := range names {
			key := Normalize(name, true)
			if old := t.Lookup[key]; old != "" && old != code {
				panic("ambiguous EPL team alias")
			}
			t.Lookup[key] = code
		}
	}
	tables["epl"] = t
}
