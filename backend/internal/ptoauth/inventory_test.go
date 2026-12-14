package ptoauth

import (
	"context"
	"encoding/json"
	"fmt"
	"testing"
	"time"
)

func TestInventoryCountsPricedCategoriesAndPacksAcrossGamesAndLeagues(t *testing.T) {
	now := time.Now().UTC()
	calls := 0
	encode := func(v any) json.RawMessage { b, _ := json.Marshal(v); return b }
	game := func(id string, start int64, cancelled bool) map[string]any {
		return map[string]any{"id": id, "startDateTime": start, "isCancelled": cancelled, "awayTeam": map[string]string{"name": "Away"}, "homeTeam": map[string]string{"name": "Home"}}
	}
	cats := func(props, other int) []string {
		var a []string
		for n := 0; n < props; n++ {
			a = append(a, fmt.Sprintf("PLAYER_PROP_FIXTURE_%d", n))
		}
		for n := 0; n < other; n++ {
			a = append(a, fmt.Sprintf("GAME_FIXTURE_%d", n))
		}
		return a
	}
	r, e := socketInventory(context.Background(), func(request any) (map[string]json.RawMessage, error) {
		calls++
		if calls == 1 {
			return map[string]json.RawMessage{"nba": encode([]any{game("a", now.Add(time.Hour).Unix(), false), game("b", now.Add(2*time.Hour).Unix(), false), game("past", now.Add(-time.Hour).Unix(), false), game("cancelled", now.Add(time.Hour).Unix(), true)}), "nfl": encode([]any{game("c", now.Add(3*time.Hour).Unix(), false)})}, nil
		}
		if calls != 2 {
			t.Fatal("unexpected requests")
		}
		return map[string]json.RawMessage{"g0": encode(cats(41, 74)), "g1": encode(cats(3, 2)), "g2": encode(cats(37, 63))}, nil
	}, now)
	if e != nil || len(r.Fixtures) != 3 || r.Leagues[0].Games != 2 || r.Leagues[0].PropSubscriptions != 44 || r.Leagues[1].PropSubscriptions != 37 || r.PropSubscriptions != 81 || r.AllSubscriptions != 220 || r.PropSockets40 != 3 || r.AllSockets40 != 6 || r.AllSockets32 != 7 {
		t.Fatal(r, e)
	}
}
