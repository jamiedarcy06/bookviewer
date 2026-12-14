package transport

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestCooldownCheckedAtDispatch(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var mu sync.Mutex
	calls := []time.Time{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		calls = append(calls, time.Now())
		n := len(calls)
		mu.Unlock()
		if n == 1 {
			w.Header().Set("Retry-After", "0.12")
			w.WriteHeader(429)
			return
		}
		w.Write([]byte(`{}`))
	}))
	defer server.Close()
	s := New(ctx, 10*time.Millisecond, nil)
	var wg sync.WaitGroup
	for i := 0; i < 3; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); var x any; s.JSON(ctx, server.URL, nil, "board", 0, &x) }()
	}
	wg.Wait()
	if len(calls) != 3 {
		t.Fatalf("calls %d", len(calls))
	}
	if calls[1].Sub(calls[0]) < 115*time.Millisecond {
		t.Fatal("queued caller ignored cooldown")
	}
}
func TestEndpointCooldownDoesNotParkBoard(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/depth" {
			w.Header().Set("Retry-After", "60")
			w.WriteHeader(429)
		} else {
			w.Write([]byte(`{}`))
		}
	}))
	defer server.Close()
	s := New(ctx, time.Millisecond, nil)
	s.Isolate("depth")
	var x any
	s.JSON(ctx, server.URL+"/depth", nil, "depth", 1, &x)
	read, c := context.WithTimeout(ctx, time.Second)
	defer c()
	if _, err := s.JSON(read, server.URL, nil, "board", 0, &x); err != nil {
		t.Fatal("book throttle parked board", err)
	}
}

func TestCookieHandshakeAndQueuedRPC(t *testing.T) {
	for _, browser := range []bool{false, true} {
		t.Run(fmt.Sprint(browser), func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var calls int
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				if browser && r.Method != "GET" {
					t.Error("browser transport submitted a non-read request")
				}
				cookie, err := r.Cookie("handshake")
				if err != nil || cookie.Value != "ready" {
					http.SetCookie(w, &http.Cookie{Name: "handshake", Value: "ready", Path: "/"})
					w.WriteHeader(403)
					return
				}
				if r.Method == "POST" {
					raw, _ := io.ReadAll(r.Body)
					if string(raw) != `{"method":"listMarketCatalogue"}` {
						t.Error("RPC body changed")
					}
				}
				w.Write([]byte(`{"ok":true}`))
			}))
			defer server.Close()
			s := New(ctx, 5*time.Millisecond, nil)
			if browser {
				if err := s.UseBrowserTLS(); err != nil {
					t.Fatal(err)
				}
			}
			var result map[string]any
			if _, err := s.JSON(ctx, server.URL, nil, "board", 0, &result); err == nil {
				t.Fatal("first forbidden response hidden")
			}
			if _, err := s.JSON(ctx, server.URL, nil, "board", 0, &result); err != nil || result["ok"] != true {
				t.Fatalf("lost session cookie: %v %v", result, err)
			}
			if !browser {
				req, _ := http.NewRequestWithContext(ctx, "POST", server.URL, strings.NewReader(`{"method":"listMarketCatalogue"}`))
				if _, _, err := s.Do(ctx, req, "board", 0); err != nil {
					t.Fatal(err)
				}
			}
			if calls < 2 {
				t.Fatal("requests not dispatched")
			}
		})
	}
}
