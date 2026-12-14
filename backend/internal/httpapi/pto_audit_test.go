package httpapi

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestPTOAuditAccessAndCache(t *testing.T) {
	calls := 0
	mux := http.NewServeMux()
	registerPTOAudit(mux, func(ctx context.Context, league, game, hashes string) (any, error) {
		calls++
		if _, ok := ctx.Deadline(); !ok {
			t.Fatal("missing deadline")
		}
		return map[string]string{"league": "EPL"}, nil
	}, func(w http.ResponseWriter, _ any) { w.WriteHeader(http.StatusOK) })
	for _, tc := range []struct {
		method, remote, origin string
		want                   int
	}{
		{"GET", "192.0.2.1:1234", "", http.StatusForbidden},
		{"GET", "127.0.0.1:1234", "https://other.example", http.StatusForbidden},
		{"POST", "127.0.0.1:1234", "", http.StatusMethodNotAllowed},
		{"HEAD", "127.0.0.1:1234", "", http.StatusMethodNotAllowed},
		{"GET", "127.0.0.1:1234", "", http.StatusOK},
		{"GET", "[::1]:1234", "", http.StatusOK},
	} {
		r := httptest.NewRequest(tc.method, "http://localhost/api/audit/pto", nil)
		r.RemoteAddr = tc.remote
		r.Header.Set("Origin", tc.origin)
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, r)
		if w.Code != tc.want {
			t.Fatalf("%s %s: got %d, want %d", tc.method, tc.remote, w.Code, tc.want)
		}
	}
	if calls != 1 {
		t.Fatalf("queries = %d, want 1", calls)
	}
}
