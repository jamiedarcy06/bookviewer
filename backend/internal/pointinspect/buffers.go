package pointinspect

// Entry, closing and nearby markets repeatedly read the same sealed segments.
// Share decoded bytes across those scans; retain at most 256 MiB in the cache.
import (
	"bytes"
	"container/list"
	"io"
	"strings"
	"sync"
)

type segmentBuffer struct {
	path string
	raw  []byte
}
type segmentBuffers struct {
	mu          sync.Mutex
	limit, used int
	items       map[string]*list.Element
	order       *list.List
	flights     map[string]chan struct{}
}

func newSegmentBuffers(limit int) *segmentBuffers {
	return &segmentBuffers{limit: limit, items: map[string]*list.Element{}, order: list.New(), flights: map[string]chan struct{}{}}
}

func (c *segmentBuffers) open(path string) (io.ReadCloser, error) {
	// The live raw tail changes. It must always be read from the journal.
	if strings.HasSuffix(path, ".jsonl") {
		return openWhole(path)
	}
	for {
		c.mu.Lock()
		if e := c.items[path]; e != nil {
			c.order.MoveToFront(e)
			raw := e.Value.(segmentBuffer).raw
			c.mu.Unlock()
			return io.NopCloser(bytes.NewReader(raw)), nil
		}
		wait, busy := c.flights[path]
		if !busy {
			c.flights[path] = make(chan struct{})
		}
		c.mu.Unlock()
		if !busy {
			break
		}
		<-wait
	}
	finish := func(raw []byte) {
		c.mu.Lock()
		defer c.mu.Unlock()
		if raw != nil {
			for (c.used+len(raw) > c.limit || c.order.Len() >= 64) && c.order.Len() > 0 {
				e := c.order.Back()
				old := e.Value.(segmentBuffer)
				c.used -= len(old.raw)
				delete(c.items, old.path)
				c.order.Remove(e)
			}
			c.items[path] = c.order.PushFront(segmentBuffer{path, raw})
			c.used += len(raw)
		}
		close(c.flights[path])
		delete(c.flights, path)
	}
	r, err := openWhole(path)
	if err != nil {
		finish(nil)
		return nil, err
	}
	// Oversized segments stream as before rather than escaping the cache bound.
	max := c.limit / 4
	raw, err := io.ReadAll(io.LimitReader(r, int64(max)+1))
	if err != nil {
		r.Close()
		finish(nil)
		return nil, err
	}
	if len(raw) > max {
		finish(nil)
		return struct {
			io.Reader
			io.Closer
		}{io.MultiReader(bytes.NewReader(raw), r), r}, nil
	}
	err = r.Close()
	if err != nil {
		finish(nil)
		return nil, err
	}
	finish(raw)
	return io.NopCloser(bytes.NewReader(raw)), nil
}
