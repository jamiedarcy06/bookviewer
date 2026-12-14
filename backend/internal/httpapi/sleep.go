package httpapi

// Sleep (CLV-only) scheduling from the UI (2026-12-06). Writes the same
// DATA/operations/sleep.json that `go_operations.py sleep` writes; the
// supervisor reads it, restarts the backend with -clv-only inside the window
// and back in full mode after (scripts/go_operations.py sleep_window).

import (
	"bookviewer/internal/feeds"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"time"
)

var sleepDir string

// EnableSleep serves /api/sleep, keeping the schedule in dir (DATA/operations).
func EnableSleep(dir string) { sleepDir = dir }

type sleepWindow struct {
	From       float64 `json:"from"`
	Until      float64 `json:"until"`
	FromLocal  string  `json:"from_local,omitempty"`
	UntilLocal string  `json:"until_local,omitempty"`
}

type sleepState struct {
	Scheduled *sleepWindow `json:"scheduled"` // nil = none
	ClvOnly   bool         `json:"clv_only"`  // this process runs gated
	Games     int          `json:"games"`     // games the gate admits
}

func sleepPath() string { return filepath.Join(sleepDir, "sleep.json") }

func readSleep(now time.Time) *sleepWindow {
	raw, err := os.ReadFile(sleepPath())
	if err != nil {
		return nil
	}
	var w sleepWindow
	if json.Unmarshal(raw, &w) != nil || w.Until <= float64(now.Unix()) {
		return nil
	}
	return &w
}

func writeSleep(from, until time.Time) error {
	if err := os.MkdirAll(sleepDir, 0o755); err != nil {
		return err
	}
	raw, err := json.MarshalIndent(sleepWindow{
		From: float64(from.Unix()), Until: float64(until.Unix()),
		FromLocal: from.Local().Format("2006-01-02T15:04-07:00"), UntilLocal: until.Local().Format("2006-01-02T15:04-07:00"),
	}, "", "  ")
	if err != nil {
		return err
	}
	tmp := sleepPath() + ".tmp"
	if err = os.WriteFile(tmp, raw, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, sleepPath())
}

func sleepRoutes(mux *http.ServeMux, respond func(http.ResponseWriter, any)) {
	state := func() sleepState {
		on, games := feeds.Gated()
		return sleepState{Scheduled: readSleep(time.Now()), ClvOnly: on, Games: games}
	}
	mux.HandleFunc("GET /api/sleep", func(w http.ResponseWriter, r *http.Request) {
		if sleepDir == "" {
			http.Error(w, "sleep is not configured", http.StatusNotFound)
			return
		}
		respond(w, state())
	})
	// POST {"until": RFC3339[, "from": RFC3339]} schedules; {"wake": true} cancels.
	mux.HandleFunc("POST /api/sleep", func(w http.ResponseWriter, r *http.Request) {
		if sleepDir == "" {
			http.Error(w, "sleep is not configured", http.StatusNotFound)
			return
		}
		if origin := r.Header.Get("Origin"); origin != "" {
			u, err := url.Parse(origin)
			if err != nil || u.Host != r.Host {
				http.Error(w, "Cross-origin request rejected", http.StatusForbidden)
				return
			}
		}
		var body struct {
			From  string `json:"from"`
			Until string `json:"until"`
			Wake  bool   `json:"wake"`
		}
		decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1024))
		decoder.DisallowUnknownFields()
		if decoder.Decode(&body) != nil {
			http.Error(w, "bad request", http.StatusBadRequest)
			return
		}
		if body.Wake {
			if err := os.Remove(sleepPath()); err != nil && !errors.Is(err, os.ErrNotExist) {
				http.Error(w, err.Error(), http.StatusInternalServerError)
				return
			}
			respond(w, state())
			return
		}
		now := time.Now()
		from := now
		if body.From != "" {
			t, err := time.Parse(time.RFC3339, body.From)
			if err != nil {
				http.Error(w, "from must be RFC3339", http.StatusBadRequest)
				return
			}
			from = t
		}
		until, err := time.Parse(time.RFC3339, body.Until)
		if err != nil || !until.After(now) || !until.After(from) || until.Sub(now) > 7*24*time.Hour {
			http.Error(w, "until must be RFC3339, in the future, after from and within 7 days", http.StatusBadRequest)
			return
		}
		if err = writeSleep(from, until); err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		respond(w, state())
	})
}
