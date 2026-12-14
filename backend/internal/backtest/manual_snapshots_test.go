package backtest

import (
	"encoding/json"
	"os"
	"testing"
)

func TestManualSnapshotsPersistAndSeparateEntryFromClose(t *testing.T) {
	dir := t.TempDir()
	s := NewManualStore(dir)
	v, err := s.Create("snapshot", DefaultManualRules(), manualQueue())
	if err != nil {
		t.Fatal(err)
	}
	s.SaveMarketSnapshot(v.ID, "one", false, map[string]any{"entry_id": "one", "fair": .4})
	s = NewManualStore(dir)
	var body map[string]any
	if err := json.Unmarshal(s.MarketSnapshot(v.ID, "one", false), &body); err != nil || body["fair"] != .4 {
		t.Fatal(body, err)
	}
	if s.MarketSnapshot(v.ID, "one", true) != nil || s.MarketSnapshot(v.ID, "two", false) != nil {
		t.Fatal("snapshot identity collision")
	}
	if s.MarketSnapshot("../escape", "one", false) != nil {
		t.Fatal("invalid session path")
	}
	if err := os.WriteFile(s.snapshotPath(v.ID, "one", false), []byte("partial"), 0o600); err != nil {
		t.Fatal(err)
	}
	if s.MarketSnapshot(v.ID, "one", false) != nil {
		t.Fatal("accepted corrupt cache")
	}
	s.SaveMarketSnapshot(v.ID, "one", false, []byte(`{"entry_id":"one","fair":0.6}`))
	var cached struct {
		Entry string  `json:"entry_id"`
		Fair  float64 `json:"fair"`
	}
	if err := json.Unmarshal(s.MarketSnapshot(v.ID, "one", false), &cached); err != nil || cached.Entry != "one" || cached.Fair != .6 {
		t.Fatal("snapshot was encoded as a string", cached, err)
	}
	if err := os.WriteFile(s.snapshotPath(v.ID, "one", false), []byte(`"eyJlbnRyeV9pZCI6Im9uZSJ9"`), 0o600); err != nil {
		t.Fatal(err)
	}
	if s.MarketSnapshot(v.ID, "one", false) != nil {
		t.Fatal("accepted a legacy base64 snapshot")
	}
}

func TestManualQueueCacheInvalidates(t *testing.T) {
	s := NewManualStore(t.TempDir())
	v, err := s.Create("queue", DefaultManualRules(), manualQueue())
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.Get(v.ID); err != nil {
		t.Fatal(err)
	}
	if len(s.queues) != 1 {
		t.Fatal("queue was not cached")
	}
	_, path, _ := s.paths(v.ID)
	if err = os.WriteFile(path, []byte("[]"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err = s.Get(v.ID); err == nil {
		t.Fatal("stale cached queue masked a changed queue")
	}
}
