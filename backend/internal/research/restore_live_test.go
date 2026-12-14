package research

import (
	"bookviewer/internal/journal"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"os"
	"strconv"
	"testing"
)

var errEnough = errors.New("enough")

// TestLiveExactRestore: a replay checkpointed at RESTORE_AT (through JSON)
// and resumed must view every later frame exactly as an uninterrupted one
// (RESTORE_DATA journal, through RESTORE_UNTIL).
func TestLiveExactRestore(t *testing.T) {
	data := os.Getenv("RESTORE_DATA")
	at, _ := strconv.ParseUint(os.Getenv("RESTORE_AT"), 10, 64)
	until, _ := strconv.ParseUint(os.Getenv("RESTORE_UNTIL"), 10, 64)
	if data == "" || at == 0 || until <= at {
		t.Skip("RESTORE_DATA/RESTORE_AT/RESTORE_UNTIL not set")
	}
	digest := func(v View) [32]byte {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return sha256.Sum256(b)
	}
	cont, err := New(State{}, nil)
	if err != nil {
		t.Fatal(err)
	}
	var resumed *Replay
	split, _ := New(State{}, nil)
	frames, differ := 0, 0
	err = journal.ReadFrom(data, 0, func(f journal.Frame, rs []journal.Record) error {
		if f.Seq > until {
			return errEnough
		}
		fr := Frame{Seq: f.Seq, At: f.At, Records: rs}
		v1, err := cont.View(fr)
		if err != nil {
			return err
		}
		if f.Seq <= at {
			if _, err := split.View(fr); err != nil {
				return err
			}
			if f.Seq == at {
				raw, err := json.Marshal(split.Checkpoint())
				if err != nil {
					return err
				}
				var st State
				if err := json.Unmarshal(raw, &st); err != nil {
					return err
				}
				if resumed, err = New(st, nil); err != nil {
					return err
				}
				split = nil
				t.Logf("checkpoint at %d: %d bytes", at, len(raw))
			}
			return nil
		}
		v2, err := resumed.View(fr)
		if err != nil {
			return err
		}
		frames++
		if digest(v1) != digest(v2) {
			differ++
			if differ <= 3 {
				t.Errorf("frame %d differs: changed %d vs %d, hidden %d vs %d, pruned %d vs %d", f.Seq,
					len(v1.Changed), len(v2.Changed), len(v1.Hidden), len(v2.Hidden), len(v1.Pruned), len(v2.Pruned))
			}
		}
		return nil
	})
	if err != nil && !errors.Is(err, errEnough) {
		t.Fatal(err)
	}
	t.Logf("%d frames after the restore compared, %d differ", frames, differ)
	if frames == 0 {
		t.Fatal("nothing compared")
	}
}
