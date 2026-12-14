package backtest

import (
	"encoding/json"
	"os"
	"testing"

	"github.com/klauspost/compress/zstd"
)

// TestReweightProbe checks re-weighting against real archive output: under
// the recorded multipliers every stretch with votes must re-price to exactly
// its recorded fair and EV. BOOKVIEWER_REWEIGHT_PROBE=<a builder cache's
// open.json.zst or a days/*.json.zst game file> (read raw, every stretch, not
// only the backtest index's last 6 h).
func TestReweightProbe(t *testing.T) {
	path := os.Getenv("BOOKVIEWER_REWEIGHT_PROBE")
	if path == "" {
		t.Skip("set BOOKVIEWER_REWEIGHT_PROBE to an archive cache .json.zst")
	}
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	z, err := zstd.NewReader(f, zstd.WithDecoderMaxWindow(1<<31))
	if err != nil {
		t.Fatal(err)
	}
	defer z.Close()
	type file struct {
		Bets []rawBet `json:"bets"`
	}
	var files []file
	dec := json.NewDecoder(z)
	tok, _ := dec.Token()
	if d, ok := tok.(json.Delim); ok && d == '[' {
		for dec.More() {
			var x file
			if err := dec.Decode(&x); err != nil {
				t.Fatal(err)
			}
			files = append(files, x)
		}
	} else {
		t.Fatal("expected open.json's array of game files")
	}
	ix := NewIndex("x")
	rw := newReweighter(nil)
	bets, points, voted, same, dropped, exchanges := 0, 0, 0, 0, 0, 0
	for _, fl := range files {
		for i := range fl.Bets {
			b := &fl.Bets[i].Bet
			bets++
			for _, q := range fl.Bets[i].Path {
				points++
				p := &Point{Odds: q.Odds, Net: q.Net, Fair: q.Fair, EV: q.EV, Q: ix.quality(q.Q)}
				if p.Q == nil || len(p.Q.Votes) == 0 {
					continue
				}
				voted++
				for _, v := range p.Q.Votes {
					if len(v.B) > 0 {
						exchanges++
						break
					}
				}
				got, ok := rw.point(b, p)
				if !ok {
					dropped++
					if dropped <= 5 {
						t.Errorf("recorded stretch dropped: %s %s %s %+v", b.ID, b.Market, b.Venue, p.Q.Votes)
					}
					continue
				}
				if got.Fair != p.Fair || got.EV != p.EV {
					if voted-same-dropped <= 5 {
						t.Errorf("%s %s side %d: fair %v vs recorded %v (EV %v vs %v) votes %+v", b.Market, b.Venue, b.Side, got.Fair, p.Fair, got.EV, p.EV, p.Q.Votes)
					}
					continue
				}
				same++
			}
		}
	}
	t.Logf("%d games, %d bets, %d stretches, %d with votes (%d with an exchange vote), %d reproduced exactly, %d dropped",
		len(files), bets, points, voted, exchanges, same, dropped)
	if voted == 0 || same != voted {
		t.Fatalf("reproduced %d of %d voted stretches", same, voted)
	}
}
