package identity

import "testing"

func TestUCLClubScope(t *testing.T) {
	cases := map[string]string{"BV Borussia 09 Dortmund": "BVB", "Bor Dortmund": "BVB", "FK Bodø / Glimt": "BOG", "Bodoe/Glimt": "BOG", "Linzer Athletik Sport Klub": "LAS", "SlovanBratislava": "SLO", "Galatasaray Spor Kulübü": "GAL", "FC Sabah Masazir": "SAB", "PSV": "PSV", "Eindhoven": "PSV", "Manchester United": "MUN", "Bayern Munich": "BAY"}
	for name, want := range cases {
		if got := Resolve("ucl", name); got != want {
			t.Errorf("%s = %s want %s", name, got, want)
		}
	}
	for _, name := range []string{"Arsenal Women", "Bayern Munich U19", "Manchester", "United", "Fulham", "LASK Juniors"} {
		if got := Resolve("ucl", name); got != "" {
			t.Errorf("unsafe alias %s = %s", name, got)
		}
	}
	if Resolve("epl", "Bayern Munich") != "" {
		t.Fatal("UCL club leaked into EPL")
	}
}

func TestLaLigaClubScope(t *testing.T) {
	cases := map[string]string{"Real Sociedad de Futbol": "RSO", "Club Atletico de Madrid": "ATM", "Atlético Madrid": "ATM", "Deportivo Alaves": "ALA", "RCD Espanyol de Barcelona": "ESP", "FC Barcelona": "BAR", "Deportivo A Coruña": "DEP", "Racing Santander": "RAC", "Athletic Bilbao": "ATH", "Málaga": "MAL"}
	for name, want := range cases {
		if got := Resolve("laliga", name); got != want {
			t.Errorf("%s = %s want %s", name, got, want)
		}
	}
	for _, name := range []string{"Real", "Barcelona B", "Real Madrid Castilla", "Espanyol B", "Madrid", "Arsenal"} {
		if got := Resolve("laliga", name); got != "" {
			t.Errorf("unsafe alias %s = %s", name, got)
		}
	}
	if Resolve("ucl", "Racing Santander") != "" || Resolve("epl", "Sevilla") != "" {
		t.Fatal("La Liga club leaked into another competition")
	}
}
