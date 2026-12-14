package backtest

// Frozen inspector snapshots belong to the manual session, just like its queue.
// They are optional caches; authorisation must precede every read in the API.
import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
)

func (s *ManualStore) snapshotPath(id, entry string, closing bool) string {
	if !manualID.MatchString(id) {
		return ""
	}
	kind := "entry"
	if closing {
		kind = "close"
	}
	h := sha256.Sum256([]byte(entry + "|" + kind))
	return filepath.Join(s.dir, id+".market-v1-"+hex.EncodeToString(h[:])+".view")
}

func (s *ManualStore) MarketSnapshot(id, entry string, closing bool) json.RawMessage {
	path := s.snapshotPath(id, entry, closing)
	if path == "" {
		return nil
	}
	raw, err := os.ReadFile(path)
	if err != nil || !json.Valid(raw) {
		return nil
	}
	var identity struct {
		Entry string `json:"entry_id"`
	}
	if json.Unmarshal(raw, &identity) != nil || identity.Entry != entry {
		return nil
	}
	return raw
}

func (s *ManualStore) SaveMarketSnapshot(id, entry string, closing bool, body any) {
	// json.Marshal returns []byte, which encoding/json otherwise base64-encodes.
	if raw, ok := body.([]byte); ok {
		body = json.RawMessage(raw)
	}
	path := s.snapshotPath(id, entry, closing)
	if path == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.write(path, body) != nil {
		return
	}
	// Bound each session to 128 entry/closing views. Evict only rebuildable
	// snapshots; the queue and decisions are never touched.
	paths, _ := filepath.Glob(filepath.Join(s.dir, id+".market-v1-*.view"))
	if len(paths) <= 128 {
		return
	}
	type item struct {
		path string
		at   int64
	}
	files := make([]item, 0, len(paths))
	for _, p := range paths {
		if info, err := os.Stat(p); err == nil {
			files = append(files, item{p, info.ModTime().UnixNano()})
		}
	}
	sort.Slice(files, func(i, j int) bool { return files[i].at < files[j].at })
	for i := 0; i < len(files)-128; i++ {
		_ = os.Remove(files[i].path)
	}
}
