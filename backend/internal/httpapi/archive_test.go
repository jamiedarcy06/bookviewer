package httpapi

import (
	"bytes"
	"compress/gzip"
	"io"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestArchivePublication(t *testing.T) {
	path := filepath.Join(t.TempDir(), "archive.json")
	h := archiveHandler(path)
	request := func(encoding, etag string) *httptest.ResponseRecorder {
		r := httptest.NewRequest("GET", "/api/archive", nil)
		r.Header.Set("Accept-Encoding", encoding)
		r.Header.Set("If-None-Match", etag)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		return w
	}
	if w := request("", ""); w.Code != 503 {
		t.Fatal(w.Code)
	}
	publish := func(data string) {
		t.Helper()
		temp := path + ".tmp"
		if err := os.WriteFile(temp, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(temp, path); err != nil {
			t.Fatal(err)
		}
	}
	data := `{"version":1,"bets":[]}`
	publish(data)
	w := request("gzip", "")
	if w.Code != 200 || w.Header().Get("Content-Encoding") != "gzip" {
		t.Fatal(w.Code, w.Header())
	}
	z, err := gzip.NewReader(w.Body)
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(z)
	_ = z.Close()
	if string(b) != data {
		t.Fatal(string(b))
	}
	etag := w.Header().Get("ETag")
	if w = request("", etag); w.Code != 304 {
		t.Fatal(w.Code)
	}
	if w = request("gzip;q=0", ""); w.Header().Get("Content-Encoding") != "" || w.Body.String() != data {
		t.Fatal(w.Header(), w.Body.String())
	}
	publish(`{"version":1,"bets":[{"id":"new"}]}`)
	if w = request("", etag); w.Code != 200 || w.Header().Get("ETag") == etag {
		t.Fatal(w.Code, w.Body.String())
	}
	publish(`{"version":2,"bets":[]}`)
	if w = request("", ""); w.Code != 503 {
		t.Fatal(w.Code)
	}
}

func TestPartitionedArchive(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "archive.json")
	part := strings.Repeat("a", 64) + ".json"
	if err := os.Mkdir(filepath.Join(root, "archive.parts"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(`{"version":2,"partitions":[]}`), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "archive.parts", part), []byte(`{"version":1,"bets":[{"id":"old"}]}`), 0600); err != nil {
		t.Fatal(err)
	}
	var zipped bytes.Buffer
	z := gzip.NewWriter(&zipped)
	_, _ = z.Write([]byte(`{"version":1,"bets":[{"id":"compressed"}]}`))
	_ = z.Close()
	if err := os.WriteFile(filepath.Join(root, "archive.parts", part+".gz"), zipped.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
	h := archiveHandler(path)
	for _, test := range []struct {
		query    string
		code     int
		contains string
	}{
		{"?part=" + part + ".gz", 200, `"id":"compressed"`},
		{"", 200, `"version":2`}, {"?part=" + part, 200, `"id":"old"`}, {"?part=../archive.json", 400, "Invalid"}, {"?part=" + strings.Repeat("b", 64) + ".json", 503, "unavailable"},
	} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest("GET", "/api/archive"+test.query, nil))
		if w.Code != test.code || !strings.Contains(w.Body.String(), test.contains) {
			t.Fatal(test, w.Code, w.Body.String())
		}
	}
}
