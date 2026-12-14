package main

import (
	"os"
	"runtime/debug"
)

// A soft heap limit for the live server. With no limit, GOGC=100 lets the heap
// grow to twice the live set before collecting: ~3 GB live (mostly the
// backtest index) showed as 7 GB in Task Manager (2026-11-26). Under the limit
// the GC simply runs earlier; it is soft, so a larger live set still works
// (the runtime caps GC CPU rather than failing). GOMEMLIMIT in the environment
// takes precedence, BOOKVIEWER_MEMLIMIT=off disables it.
//
// 3 GiB since 2026-11-27: the backtest index (most of that 3 GB live set) now
// loads only while the archive page is in use, leaving ~1.9 GB live.
const defaultMemLimit = 3 << 30

// gcPercent: with the limit set, GOGC=100 still collected at twice the live
// set (~2.3 GB of a 1.17 GB live heap, 2026-12-02), well under the limit the
// process may use anyway. At 300 the limit is the effective trigger, so each
// GC cycle covers ~50% more allocation for the same RSS ceiling. Without a
// limit (GOMEMLIMIT / off) GOGC is left alone, or the heap could grow 4x.
const gcPercent = 300

func init() {
	if os.Getenv("GOMEMLIMIT") != "" || os.Getenv("BOOKVIEWER_MEMLIMIT") == "off" {
		return
	}
	debug.SetMemoryLimit(defaultMemLimit)
	if os.Getenv("GOGC") == "" {
		debug.SetGCPercent(gcPercent)
	}
}
