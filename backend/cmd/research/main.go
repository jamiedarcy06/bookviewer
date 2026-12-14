// A small offline JSONL protocol keeps native replay independent of the live
// server binary. Each request receives exactly one response; diagnostics use stderr.
package main

import (
	"bookviewer/internal/archive"
	"bookviewer/internal/archivepub"
	"bookviewer/internal/fair"
	"bookviewer/internal/research"
	"bufio"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"runtime"
	"runtime/debug"
	"path/filepath"
	"time"
)

func main() {
	if len(os.Args) > 1 && os.Args[1] == "publish" {
		if err := publish(); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) > 1 && os.Args[1] == "adopt" {
		if err := adopt(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if len(os.Args) > 1 && os.Args[1] == "build" {
		if err := build(os.Args[2:]); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
func run() error {
	sc := bufio.NewScanner(os.Stdin)
	sc.Buffer(make([]byte, 64<<10), 128<<20)
	enc := json.NewEncoder(os.Stdout)
	var replay *research.Replay
	for sc.Scan() {
		var req struct {
			Op     string          `json:"op"`
			State  research.State  `json:"state"`
			Config json.RawMessage `json:"config"`
			Frame  research.Frame  `json:"frame"`
			Market string          `json:"market"`
			At     time.Time       `json:"at"`
		}
		if err := json.Unmarshal(sc.Bytes(), &req); err != nil {
			return err
		}
		var out any
		var err error
		switch req.Op {
		case "init":
			var override *fair.Config
			if len(req.Config) > 0 && string(req.Config) != "null" {
				c := fair.Default()
				if err = json.Unmarshal(req.Config, &c); err != nil {
					return err
				}
				override = &c
			}
			replay, err = research.New(req.State, override)
			out = map[string]bool{"ok": err == nil}
		case "frame":
			if replay == nil {
				return fmt.Errorf("init required")
			}
			out, err = replay.Apply(req.Frame)
		case "checkpoint":
			if replay == nil {
				return fmt.Errorf("init required")
			}
			out = replay.Checkpoint()
		case "inspect":
			if replay == nil {
				return fmt.Errorf("init required")
			}
			d, ok := replay.Inspect(req.Market, req.At)
			out = map[string]any{"found": ok, "detail": d}
		default:
			return fmt.Errorf("unknown research operation %q", req.Op)
		}
		if err != nil {
			return err
		}
		if err = enc.Encode(out); err != nil {
			return err
		}
	}
	return sc.Err()
}

// build continues the archive cache from its checkpoint (research/cache.py
// runs it; see internal/archive). One JSON summary line on stdout. With
// -serve it stays resident (archive.Session): each "step" line on stdin runs
// one pass and prints its summary; "checkpoint" checkpoints; EOF (or
// "close") checkpoints and exits -- so a parent that dies closes it cleanly.
func build(args []string) error {
	fs := flag.NewFlagSet("build", flag.ContinueOnError)
	data := fs.String("data", "", "recording (journal) directory")
	cache := fs.String("cache", "", "this profile's cache directory")
	profile := fs.String("profile", "", "model fingerprint written into every file")
	floor := fs.Float64("floor", 0, "keep stretches with EV at or above this (fraction)")
	budget := fs.Duration("budget", 0, "stop after this long and checkpoint (0 = until caught up)")
	stop := fs.String("stop", "", "stop and checkpoint once this file exists")
	memory := fs.Int64("memory", 6<<30, "soft heap limit in bytes (0 = none)")
	until := fs.Uint64("until", 0, "stop after applying this frame (0 = none)")
	serve := fs.Bool("serve", false, "stay resident; one pass per \"step\" line on stdin")
	shards := fs.Int("shards", 12, "partitions for a new cache (archive/shard.go; 0 = one builder). A cache keeps the layout it was started with")
	if err := fs.Parse(args); err != nil {
		return err
	}
	// archive.Open sets GOGC=400 (trading memory for GC time). With ~5 GB
	// live (the checkpoint was ~1.7 GB of JSON) one pass peaked at 22 GB and
	// pushed the machine out of memory (2026-11-14). Measured on one
	// checkpoint: no limit 80 s / 22 GB, 8 GiB 92 s / 8.6 GB, 6 GiB 129 s /
	// 7.6 GB, 3 GiB 202 s / 5.4 GB (below the live heap: the GC just churns).
	if *memory > 0 {
		debug.SetMemoryLimit(*memory)
	}
	if *data == "" || *cache == "" || *profile == "" {
		return fmt.Errorf("build needs -data, -cache and -profile")
	}
	o := archive.Options{Data: *data, Cache: *cache, Profile: *profile, Floor: *floor, Budget: *budget, Stop: *stop, Until: *until}
	// A cache with a single-builder checkpoint stays single; a new one (or
	// a sharded one) is built by partitions of canonical fixtures.
	sharded := archive.IsSharded(*cache) || (*shards > 0 && !fileExists(filepath.Join(*cache, "state.json.zst")))
	if !*serve {
		var summary archive.Summary
		var err error
		if sharded {
			summary, err = archive.RunShards(o, *shards)
		} else {
			summary, err = archive.Run(o)
		}
		if err != nil {
			return err
		}
		return json.NewEncoder(os.Stdout).Encode(summary)
	}
	var x interface {
		Step(time.Duration) (archive.Summary, error)
		Checkpoint() error
		Close() error
	}
	var err error
	if sharded {
		x, err = archive.OpenShards(o, *shards)
	} else {
		x, err = archive.Open(o)
	}
	if err != nil {
		return err
	}
	// Resident, the ~2 GB state is live between passes: GOGC=400 (Open's
	// batch setting) let every pass grow the heap to the memory limit.
	// Measured 2026-11-14: a ~3k-frame pass is ~20 s either way.
	debug.SetGCPercent(100)
	enc := json.NewEncoder(os.Stdout)
	sc := bufio.NewScanner(os.Stdin)
	for sc.Scan() {
		switch line := sc.Text(); line {
		case "step":
			summary, err := x.Step(o.Budget)
			if err != nil {
				x.Close()
				return err
			}
			if err := enc.Encode(summary); err != nil {
				x.Close()
				return err
			}
			// Hand the pass's transient memory (the open games' encoding)
			// back to the OS; only the state stays resident between passes.
			debug.FreeOSMemory()
			var m runtime.MemStats
			runtime.ReadMemStats(&m)
			fmt.Fprintf(os.Stderr, "archive builder: %d frames in %.1fs, %d MiB live\n", summary.Frames, summary.Seconds, m.HeapAlloc>>20)
		case "checkpoint":
			if err := x.Checkpoint(); err != nil {
				x.Close()
				return err
			}
			if err := enc.Encode(map[string]bool{"ok": true}); err != nil {
				x.Close()
				return err
			}
		case "close":
			return x.Close()
		default:
			x.Close()
			return fmt.Errorf("unknown build command %q", line)
		}
	}
	return x.Close()
}

// adopt renames a cache checkpoint's profile (archive.Adopt): research/cache.py
// does it for a predecessor profile declared to produce the same archive.
func adopt(args []string) error {
	fs := flag.NewFlagSet("adopt", flag.ContinueOnError)
	cache := fs.String("cache", "", "the cache directory")
	from := fs.String("from", "", "its current profile")
	to := fs.String("to", "", "the new profile")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *cache == "" || *from == "" || *to == "" {
		return fmt.Errorf("adopt needs -cache, -from and -to")
	}
	return archive.Adopt(*cache, *from, *to)
}

// publish writes the archive page's manifest + parts from the cache
// (internal/archivepub). Config on stdin, one JSON summary line on stdout.
func publish() error {
	var c archivepub.Config
	if err := json.NewDecoder(os.Stdin).Decode(&c); err != nil {
		return err
	}
	debug.SetMemoryLimit(2 << 30)
	s, err := archivepub.Publish(c)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(s)
}

func fileExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}
