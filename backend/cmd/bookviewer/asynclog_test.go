package main

import (
	"bytes"
	"strings"
	"sync"
	"testing"
	"time"
)

type gatedWriter struct {
	gate chan struct{}
	mu   sync.Mutex
	buf  bytes.Buffer
}

func (g *gatedWriter) Write(p []byte) (int, error) {
	<-g.gate
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.buf.Write(p)
}

func TestAsyncLogNeverBlocksAndCountsDrops(t *testing.T) {
	g := &gatedWriter{gate: make(chan struct{})}
	a := newAsyncLog(g, 4)
	start := time.Now()
	for i := 0; i < 100; i++ {
		a.Write([]byte("line\n"))
	}
	if time.Since(start) > time.Second {
		t.Fatal("Write blocked on a stalled output")
	}
	close(g.gate)
	a.Close()
	out := g.buf.String()
	if !strings.Contains(out, "log lines dropped") || !strings.Contains(out, "line\n") {
		t.Fatalf("output %q", out)
	}
}
