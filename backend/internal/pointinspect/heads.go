package pointinspect

// Segment start times and run settings are immutable, even while the last
// segment grows or is renamed during compression. Keep them beside the SSD
// filters so restarting the server doesn't make every old entry cold again.
import (
	"bookviewer/internal/fair"
	"encoding/json"
	"os"
	"path/filepath"
	"time"
)

type diskHead struct {
	Version int          `json:"version"`
	First   time.Time    `json:"first"`
	Run     bool         `json:"run"`
	Config  *fair.Config `json:"config,omitempty"`
}

func (j *Journal) headPath(path string) string {
	if j.indexDir == "" {
		return ""
	}
	return filepath.Join(j.indexDir, filepath.Base(filepath.Dir(path)), segmentBase(path)+".head")
}

func (j *Journal) loadHead(path string) (head, bool) {
	dst := j.headPath(path)
	if dst == "" {
		return head{}, false
	}
	raw, err := os.ReadFile(dst)
	var h diskHead
	if err != nil || json.Unmarshal(raw, &h) != nil || h.Version != 1 || h.First.IsZero() {
		return head{}, false
	}
	return head{first: h.First, run: h.Run, cfg: h.Config}, true
}

func (j *Journal) saveHead(path string, h head) {
	dst := j.headPath(path)
	if dst == "" || h.first.IsZero() {
		return
	}
	raw, err := json.Marshal(diskHead{1, h.first, h.run, h.cfg})
	if err != nil || os.MkdirAll(filepath.Dir(dst), 0o755) != nil {
		return
	}
	f, err := os.CreateTemp(filepath.Dir(dst), ".head-*")
	if err != nil {
		return
	}
	defer os.Remove(f.Name())
	_, err = f.Write(raw)
	closeErr := f.Close()
	if err == nil && closeErr == nil {
		_ = os.Rename(f.Name(), dst)
	}
}
