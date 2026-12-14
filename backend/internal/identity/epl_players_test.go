package identity

import "testing"

func TestEPLPlayerAliases(t *testing.T) {
	for raw, want := range map[string]string{"Mathis Rayan Cherki": "rayan cherki", "Allan Andrade Elias": "allan", "Kudus Mohammed": "mohammed kudus", "Martin Ødegaard": "martin odegaard", "Jørgen Strand Larsen": "jorgen strand larsen", "Yegor Yarmolyuk": "yehor yarmoliuk", "Josh Ko Acheampong": "josh acheampong"} {
		if got := EPLPlayer(raw); got != want {
			t.Fatal(raw, got, want)
		}
	}
	if EPLPlayer("J Williams") != "j williams" || Player("Gonzalo") != "gonzalo" {
		t.Fatal("guessed initial or leaked soccer aliases")
	}
}
