// Command tape builds and prices model-independent replay tapes
// (internal/tape): record the journal's market views once, then price them
// under any fair model in minutes instead of replaying the journal.
//
//	tape build    -data JOURNAL -dir TAPE [-budget 20m] [-until SEQ] [-stop FILE]
//	tape run      -tape TAPE -out CACHE [-patch JSON | -patch-file F] [-floor 0] [-until SEQ] [-price-all]
//	tape backtest -manifest ARCHIVE.json [-rules JSON | -rules-file F] [-bets]
//
// build and run print one JSON summary line; backtest prints the backtest's
// result (summary, breakdowns; -bets adds every selected bet).
package main

import (
	"bookviewer/internal/backtest"
	"bookviewer/internal/tape"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"runtime/debug"
	"time"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: tape build|run|backtest [flags]")
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "build":
		err = build(os.Args[2:])
	case "run":
		err = run(os.Args[2:])
	case "backtest":
		err = score(os.Args[2:])
	default:
		err = fmt.Errorf("unknown command %q (build, run, backtest)", os.Args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func build(args []string) error {
	fs := flag.NewFlagSet("build", flag.ContinueOnError)
	data := fs.String("data", "", "recording (journal) directory")
	dir := fs.String("dir", "", "tape directory")
	budget := fs.Duration("budget", 0, "stop (sealing what it has) after this long (0 = until caught up)")
	until := fs.Uint64("until", 0, "stop after this frame (0 = none)")
	stop := fs.String("stop", "", "stop once this file exists")
	memory := fs.Int64("memory", 4<<30, "soft heap limit in bytes (0 = none)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *data == "" || *dir == "" {
		return fmt.Errorf("build needs -data and -dir")
	}
	if *memory > 0 {
		debug.SetMemoryLimit(*memory)
	}
	sum, err := tape.Build(tape.BuildOptions{Data: *data, Dir: *dir, Budget: *budget, Until: *until, Stop: *stop})
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(sum)
}

func readJSONFlag(inline, file string) (json.RawMessage, error) {
	if inline != "" && file != "" {
		return nil, fmt.Errorf("give the JSON inline or as a file, not both")
	}
	if file != "" {
		b, err := os.ReadFile(file)
		return b, err
	}
	if inline == "" {
		return nil, nil
	}
	return json.RawMessage(inline), nil
}

func run(args []string) error {
	fs := flag.NewFlagSet("run", flag.ContinueOnError)
	dir := fs.String("tape", "", "tape directory")
	out := fs.String("out", "", "archive cache directory to write (empty or new)")
	profile := fs.String("profile", "experiment", "label written into every archive file")
	floor := fs.Float64("floor", 0, "keep stretches with EV at or above this (fraction)")
	patch := fs.String("patch", "", "JSON object merged onto each run's recorded fair config")
	patchFile := fs.String("patch-file", "", "file holding the patch")
	until := fs.Uint64("until", 0, "stop after this frame (0 = the whole tape)")
	all := fs.Bool("price-all", false, "run every changed market through the fair model (same archive, slower)")
	memory := fs.Int64("memory", 3<<30, "soft heap limit in bytes (0 = none)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *dir == "" || *out == "" {
		return fmt.Errorf("run needs -tape and -out")
	}
	p, err := readJSONFlag(*patch, *patchFile)
	if err != nil {
		return err
	}
	if *memory > 0 {
		debug.SetMemoryLimit(*memory)
	}
	// GOGC stays at its default: at 400 under a 6 GiB limit a full-history
	// run grew until the machine ran low on memory (2026-11-19). The run holds
	// the archive builder's open-game state (~2-3 GB at a busy slate) plus a
	// few batches of decoded frames.
	sum, err := tape.Run(tape.RunOptions{Tape: *dir, Out: *out, Profile: *profile, Floor: *floor, Patch: p, Until: *until, PriceAll: *all})
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(sum)
}

func score(args []string) error {
	fs := flag.NewFlagSet("backtest", flag.ContinueOnError)
	manifest := fs.String("manifest", "", "published archive manifest (archive.json)")
	rules := fs.String("rules", "", "backtest rules JSON (default: the page's default rules)")
	rulesFile := fs.String("rules-file", "", "file holding the rules")
	withBets := fs.Bool("bets", false, "include every selected bet")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *manifest == "" {
		return fmt.Errorf("backtest needs -manifest")
	}
	r := backtest.DefaultRules()
	raw, err := readJSONFlag(*rules, *rulesFile)
	if err != nil {
		return err
	}
	if len(raw) > 0 {
		if err := json.Unmarshal(raw, &r); err != nil {
			return fmt.Errorf("rules: %w", err)
		}
	}
	began := time.Now()
	ix := backtest.NewIndex(*manifest)
	if _, err := ix.Refresh(); err != nil {
		return err
	}
	bets, version, meta := ix.Snapshot()
	res, err := backtest.Run(bets, r)
	if err != nil {
		return err
	}
	res.Meta, res.Version = meta, version
	res.Millis = float64(time.Since(began).Microseconds()) / 1000
	if !*withBets {
		res.Bets = nil
		res.Curve = nil
	}
	return json.NewEncoder(os.Stdout).Encode(res)
}
