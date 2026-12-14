package httpapi

import (
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

// Research is published independently by Python using an atomic rename. HTTP
// requests only serve a cached snapshot; they never scan journals or run Python.
func archiveHandler(path string) http.Handler {
	root := archiveSnapshotHandler(path, true)
	var mu sync.Mutex
	cache := map[string]http.Handler{}
	valid := regexp.MustCompile(`^[a-f0-9]{64}\.json(\.gz)?$`)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		part := r.URL.Query().Get("part")
		if part == "" {
			root.ServeHTTP(w, r)
			return
		}
		if !valid.MatchString(part) {
			http.Error(w, "Invalid archive part", http.StatusBadRequest)
			return
		}
		mu.Lock()
		h := cache[part]
		if h == nil {
			// At most four bounded chunks remain cached. Immutable chunks
			// from a previous manifest stay readable during atomic publication.
			if len(cache) >= 4 {
				cache = map[string]http.Handler{}
			}
			h = archiveSnapshotHandler(filepath.Join(strings.TrimSuffix(path, filepath.Ext(path))+".parts", part), false)
			cache[part] = h
		}
		mu.Unlock()
		h.ServeHTTP(w, r)
	})
}

func archiveSnapshotHandler(path string, manifest bool) http.Handler {
	var mu sync.Mutex
	var modified time.Time
	var size int64
	var raw, compressed []byte
	var etag string
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-cache")
		w.Header().Set("Vary", "Accept-Encoding")
		fail := func(message string) {
			w.WriteHeader(http.StatusServiceUnavailable)
			_ = json.NewEncoder(w).Encode(map[string]string{"error": message})
		}
		info, err := os.Stat(path)
		if err != nil {
			fail("Archive unavailable. Run the Python research archive worker; live collection is independent.")
			return
		}
		if raw == nil || !info.ModTime().Equal(modified) || info.Size() != size {
			// Bound accidental/malformed publication without consuming unbounded RAM.
			limit := int64(16 << 20)
			if manifest {
				limit = 128 << 20
			} // compatibility with old version-1 publications
			if info.Size() > limit {
				fail("Archive exceeds 128 MiB; partition the research snapshot before serving.")
				return
			}
			f, err := os.Open(path)
			if err != nil {
				fail("Archive could not be opened.")
				return
			}
			var reader io.Reader = f
			var diskGzip *gzip.Reader
			if strings.HasSuffix(path, ".gz") {
				diskGzip, err = gzip.NewReader(f)
				if err != nil {
					_ = f.Close()
					fail("Invalid compressed archive partition.")
					return
				}
				reader = diskGzip
			}
			data, err := io.ReadAll(io.LimitReader(reader, limit+1))
			if diskGzip != nil {
				_ = diskGzip.Close()
			}
			_ = f.Close()
			var envelope struct {
				Version    int             `json:"version"`
				Bets       json.RawMessage `json:"bets"`
				Partitions json.RawMessage `json:"partitions"`
			}
			decodeErr := json.Unmarshal(data, &envelope)
			validEnvelope := envelope.Version == 1 && len(envelope.Bets) > 0 && envelope.Bets[0] == '['
			if manifest && envelope.Version == 2 && len(envelope.Partitions) > 0 && envelope.Partitions[0] == '[' {
				validEnvelope = true
			}
			if err != nil || int64(len(data)) > limit || decodeErr != nil || !validEnvelope {
				fail("Invalid research archive snapshot; previous data was not substituted.")
				return
			}
			var buf bytes.Buffer
			z := gzip.NewWriter(&buf)
			_, _ = z.Write(data)
			_ = z.Close()
			raw, compressed = data, buf.Bytes()
			modified, size = info.ModTime(), info.Size()
			etag = fmt.Sprintf("\"%x\"", sha256.Sum256(data))
		}
		w.Header().Set("ETag", etag)
		if r.Header.Get("If-None-Match") == etag {
			w.WriteHeader(http.StatusNotModified)
			return
		}
		// q=0 must not accidentally enable compression.
		acceptGzip := false
		for _, part := range strings.Split(r.Header.Get("Accept-Encoding"), ",") {
			parts := strings.Split(strings.TrimSpace(part), ";")
			if parts[0] == "gzip" {
				acceptGzip = len(parts) == 1 || strings.TrimSpace(parts[1]) != "q=0"
			}
		}
		if acceptGzip {
			w.Header().Set("Content-Encoding", "gzip")
			_, _ = w.Write(compressed)
		} else {
			_, _ = w.Write(raw)
		}
	})
}
