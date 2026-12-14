package ptoauth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
)

// SolvePoW reproduces the captured WASM: first nonce whose SHA-256 of
// UTF-8 challenge + ':' + decimal nonce has difficulty leading hex zeroes.
// Cross-checked against the real WASM and all 11 captured signed requests.
func SolvePoW(ctx context.Context, challenge string, difficulty int) (uint64, error) {
	if difficulty < 0 || difficulty > 6 {
		return 0, errors.New("unsupported proof-of-work difficulty")
	}
	prefix := strings.Repeat("0", difficulty)
	for nonce := uint64(0); ; nonce++ {
		if nonce%1024 == 0 {
			if err := ctx.Err(); err != nil {
				return 0, err
			}
		}
		h := sha256.Sum256([]byte(challenge + ":" + strconv.FormatUint(nonce, 10)))
		if strings.HasPrefix(hex.EncodeToString(h[:]), prefix) {
			return nonce, nil
		}
	}
}

// NativeState belongs to this process/key. Optional imported profile metadata
// is explicit; account credentials and human activity are never imported.
type NativeState struct {
	guard             *sync.Mutex
	Key               string          `json:"key_thumbprint"`
	WorkerID          string          `json:"worker_id"`
	Slot              int64           `json:"timestamp_slot"`
	LastIssuedMS      int64           `json:"last_issued_ms"`
	ClockOffsetMS     int64           `json:"clock_offset_ms"`
	TicketGenerations []int64         `json:"ticket_generations"`
	SocketOpens       []int64         `json:"socket_opens,omitempty"`
	Profile           *RuntimeProfile `json:"runtime_profile,omitempty"`
}

func NewNativeState(s *Signer) (NativeState, error) {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		return NativeState{}, err
	}
	return NativeState{guard: &sync.Mutex{}, Key: s.Thumbprint(), WorkerID: hex.EncodeToString(b) + "_worker", Slot: int64(b[0] % 64)}, nil
}

func LoadNativeState(path string, s *Signer) (NativeState, error) {
	b, err := readBounded(path)
	if os.IsNotExist(err) {
		return NewNativeState(s)
	}
	if err != nil {
		return NativeState{}, err
	}
	var state NativeState
	if json.Unmarshal(b, &state) != nil || state.Key != s.Thumbprint() || state.WorkerID == "" || state.Slot < 0 || state.Slot > 63 || len(state.TicketGenerations) > 500 || len(state.SocketOpens) > 500 || state.ClockOffsetMS < -86400000 || state.ClockOffsetMS > 86400000 {
		return NativeState{}, errors.New("invalid or key-mismatched native runtime state")
	}
	if err = state.Profile.validate(); err != nil {
		return NativeState{}, err
	}
	state.guard = &sync.Mutex{}
	return state, nil
}

func (n NativeState) Save(path string) error {
	b, err := json.Marshal(n)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(path), ".pto-state-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if err = f.Chmod(0600); err != nil {
		f.Close()
		return err
	}
	if _, err = f.Write(b); err != nil {
		f.Close()
		return err
	}
	if err = f.Sync(); err != nil {
		f.Close()
		return err
	}
	if err = f.Close(); err != nil {
		return err
	}
	return os.Rename(f.Name(), path)
}

func NativeUserAgent() string {
	return "bookviewer-pto-native/1 (" + runtime.Version() + "; " + runtime.GOOS + "/" + runtime.GOARCH + "; no DOM)"
}

type nativeFingerprint struct {
	Hardware   string `json:"hh"`
	Audio      string `json:"ah"`
	Renderer   string `json:"gr,omitempty"`
	Vendor     string `json:"gv,omitempty"`
	Extensions int    `json:"ge,omitempty"`
	MaxTexture int    `json:"gt,omitempty"`
}
type nativeVelocity struct {
	Sockets  int `json:"so"`
	Loads    int `json:"pl"`
	Tickets  int `json:"tk"`
	High     int `json:"hi"`
	NoClicks int `json:"nc"`
}
type nativeClaims struct {
	Claims
	Score       int               `json:"_v"`
	Flags       string            `json:"_c"`
	PoW         uint64            `json:"_pow"`
	Velocity    nativeVelocity    `json:"_vel"`
	DeviceFlags string            `json:"df"`
	WorkerID    string            `json:"tb"`
	LoggedIn    int               `json:"li"`
	UserAgent   string            `json:"ua"`
	IP          string            `json:"ip"`
	Fingerprint nativeFingerprint `json:"_fp"`
}

// By default NativeProof follows the captured no-window/no-fingerprint branch:
// score=0, WORKER_ENV + GPU_UNMEASURED, empty hardware/audio hashes, no GPU.
// This describes missing measurements; it does not assert a human browser.
// An explicit RuntimeProfile selects imported compatibility-test metadata.
func (s *Signer) NativeProof(ctx context.Context, method, raw, ticketIP string, state *NativeState) (string, error) {
	htu, err := target(method, raw)
	if err != nil {
		return "", err
	}
	if state == nil || state.Key != s.Thumbprint() || state.WorkerID == "" || state.Slot < 0 || state.Slot > 63 {
		return "", errors.New("invalid native runtime state")
	}
	if state.guard == nil {
		return "", errors.New("native state must be loaded or created before use")
	}
	state.guard.Lock()
	defer state.guard.Unlock()
	if err = state.Profile.validate(); err != nil {
		return "", err
	}
	if ticketIP != "" && net.ParseIP(ticketIP) == nil {
		return "", errors.New("invalid ticket IP")
	}
	clock := func() int64 { return time.Now().UnixMilli() + state.ClockOffsetMS }
	now := clock()
	pub, _ := json.Marshal(struct {
		X string `json:"x"`
		Y string `json:"y"`
	}{s.Public().X, s.Public().Y})
	prefix := string(pub)
	if len(prefix) > 32 {
		prefix = prefix[:32]
	}
	challenge := strconv.FormatInt(now/30000, 10) + ":" + htu + ":" + prefix
	nonce, err := SolvePoW(ctx, challenge, 4)
	if err != nil {
		return "", err
	}
	// Allocate a per-runtime slot without issuing a proof dated in the future.
	var stamp int64
	for {
		now = clock()
		stamp = now - now%64 + state.Slot
		if stamp > now {
			stamp -= 64
		}
		if stamp > state.LastIssuedMS {
			break
		}
		wait := time.NewTimer(time.Duration(state.LastIssuedMS+64-now) * time.Millisecond)
		select {
		case <-ctx.Done():
			wait.Stop()
			return "", ctx.Err()
		case <-wait.C:
		}
	}
	id := make([]byte, 16)
	if _, err = rand.Read(id); err != nil {
		return "", err
	}
	id[6] = (id[6] & 15) | 64
	id[8] = (id[8] & 63) | 128
	requestID := fmt.Sprintf("%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:])
	var recent []int64
	for _, ts := range state.TicketGenerations {
		if ts > time.Now().Add(-15*time.Minute).UnixMilli() {
			recent = append(recent, ts)
		}
	}
	state.TicketGenerations = recent
	velocity := nativeVelocity{Tickets: len(recent)}
	var sockets []int64
	for _, ts := range state.SocketOpens {
		if ts > time.Now().Add(-15*time.Minute).UnixMilli() {
			sockets = append(sockets, ts)
		}
	}
	state.SocketOpens = sockets
	velocity.Sockets = len(sockets)
	flags := ""
	if velocity.Tickets > 25 {
		velocity.High = 1
		flags = "TK"
	}
	if velocity.Sockets > 15 {
		velocity.High = 1
		if flags != "" {
			flags += ","
		}
		flags += "SO"
	}
	score, profileFlags, fingerprint := 0, "WORKER_ENV,GPU_UNMEASURED", nativeFingerprint{}
	if state.Profile != nil {
		score = state.Profile.Score
		profileFlags = state.Profile.Flags
		fingerprint = state.Profile.Fingerprint
	}
	proof, err := s.sign(nativeClaims{Claims: Claims{ID: requestID, Method: method, Target: htu, Issued: stamp / 1000, IssuedMS: stamp}, Score: score, Flags: profileFlags, PoW: nonce, Velocity: velocity, DeviceFlags: flags, WorkerID: state.WorkerID, UserAgent: state.UserAgent(), IP: ticketIP, Fingerprint: fingerprint})
	if err == nil {
		state.LastIssuedMS = stamp
	}
	return proof, err
}

func (n *NativeState) recordSocketOpen() {
	n.guard.Lock()
	defer n.guard.Unlock()
	n.SocketOpens = append(n.SocketOpens, time.Now().UnixMilli())
}
