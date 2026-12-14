package main

import (
	"log"
	"net"
	"net/http"
	_ "net/http/pprof" // registers /debug/pprof on http.DefaultServeMux
	"os"
)

// A loopback-only profiling listener (added 2026-11-15 to find where the live
// server's CPU and memory go): go tool pprof http://127.0.0.1:4101/debug/pprof/profile
// BOOKVIEWER_PPROF=off disables it, or names another loopback address. The
// app's own routes use their own mux, so nothing else is exposed here.
func init() {
	addr := os.Getenv("BOOKVIEWER_PPROF")
	if addr == "off" {
		return
	}
	if addr == "" {
		addr = "127.0.0.1:4101"
	}
	if host, _, err := net.SplitHostPort(addr); err != nil || net.ParseIP(host) == nil || !net.ParseIP(host).IsLoopback() {
		log.Printf("pprof listener %q: not a loopback address, disabled", addr)
		return
	}
	go func() {
		if err := http.ListenAndServe(addr, nil); err != nil {
			log.Printf("pprof listener %s: %v", addr, err)
		}
	}()
}
