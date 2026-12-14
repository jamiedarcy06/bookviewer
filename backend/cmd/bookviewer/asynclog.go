package main

import (
	"fmt"
	"io"
	"log"
	"os"
	"sync"
	"sync/atomic"
)

// asyncLog decouples the server's log lines from the disk. The supervisor
// points stderr at operations/backend.log on the HDD, which the recording
// journal and other apps (predictfun's tape archive) keep busy: a write there
// could block for seconds, and log.Printf blocks every goroutine that logs
// behind it. On 2026-12-02 the feed loop spent 27 of 45 profiled seconds
// inside log writes. Lines now go through a buffered channel to one writer
// goroutine; if the buffer is full the line is dropped and counted (a note
// says how many), never waited for.
type asyncLog struct {
	lines   chan []byte
	dropped atomic.Int64
	done    chan struct{}
	once    sync.Once
}

func newAsyncLog(w io.Writer, depth int) *asyncLog {
	a := &asyncLog{lines: make(chan []byte, depth), done: make(chan struct{})}
	go func() {
		defer close(a.done)
		for line := range a.lines {
			if n := a.dropped.Swap(0); n > 0 {
				fmt.Fprintf(w, "asynclog: %d log lines dropped (output blocked)\n", n)
			}
			_, _ = w.Write(line)
		}
	}()
	return a
}

// Write never blocks; p is copied (log reuses its buffer).
func (a *asyncLog) Write(p []byte) (int, error) {
	line := append([]byte(nil), p...)
	select {
	case a.lines <- line:
	default:
		a.dropped.Add(1)
	}
	return len(p), nil
}

// Close flushes what is queued.
func (a *asyncLog) Close() {
	a.once.Do(func() { close(a.lines) })
	<-a.done
}

var serverLog = newAsyncLog(os.Stderr, 4096)

func init() { log.SetOutput(serverLog) }
