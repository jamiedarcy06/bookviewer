package ptoauth

import (
	"encoding/json"
	"errors"
	"strings"
	"time"
)

// RuntimeProfile is explicit imported metadata for an authorised compatibility
// test. It is a captured measurement snapshot, not a fresh browser measurement.
// It never supplies keys, tickets, timestamps, PoW, IP, login or activity state.
type RuntimeProfile struct {
	Name         string            `json:"name"`
	UserAgent    string            `json:"user_agent"`
	Score        int               `json:"score"`
	Flags        string            `json:"flags"`
	Fingerprint  nativeFingerprint `json:"fingerprint"`
	CapturedAt   time.Time         `json:"captured_at"`
	SourceSHA256 string            `json:"source_sha256"`
}

func (p *RuntimeProfile) validate() error {
	if p == nil {
		return nil
	}
	if p.Name != "firefox-captured" || !strings.Contains(p.UserAgent, "Firefox/") || len(p.UserAgent) > 1024 || strings.ContainsAny(p.UserAgent, "\r\n") || p.Score < 0 || p.Score > 100 || len(p.Flags) > 256 || strings.ContainsAny(p.Flags, "\r\n") || p.Fingerprint.Hardware == "" || len(p.Fingerprint.Hardware) > 256 || len(p.Fingerprint.Audio) > 256 || len(p.Fingerprint.Renderer) > 512 || len(p.Fingerprint.Vendor) > 512 || p.Fingerprint.Extensions < 0 || p.Fingerprint.Extensions > 1024 || p.Fingerprint.MaxTexture < 0 || p.Fingerprint.MaxTexture > 1048576 || p.CapturedAt.IsZero() || p.CapturedAt.After(time.Now().Add(5*time.Minute)) || len(p.SourceSHA256) != 64 {
		return errors.New("invalid captured Firefox profile")
	}
	return nil
}

func LoadRuntimeProfile(path string) (*RuntimeProfile, error) {
	b, err := readBounded(path)
	if err != nil {
		return nil, err
	}
	var profile RuntimeProfile
	if json.Unmarshal(b, &profile) != nil {
		return nil, errors.New("invalid runtime profile JSON")
	}
	if err = profile.validate(); err != nil {
		return nil, err
	}
	return &profile, nil
}

func (n NativeState) UserAgent() string {
	if n.Profile != nil {
		return n.Profile.UserAgent
	}
	return NativeUserAgent()
}
func (n NativeState) RuntimeDescription() string {
	if n.Profile != nil {
		return "firefox-captured compatibility profile; imported measurements, native execution"
	}
	return "native-no-DOM; WORKER_ENV,GPU_UNMEASURED; hardware/audio unmeasured"
}
