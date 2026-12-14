// Isolated, bounded native streaming experiment. Does not start the collector.
package main

import (
	"bookviewer/internal/ptoauth"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
func run() error {
	dir := flag.String("credentials", "", "user-private key/state directory")
	seconds := flag.Int("seconds", 45, "bounded stream duration (10-120 seconds)")
	statusOnly := flag.Bool("security-status", false, "one signed read-only security-status check, no WebSocket")
	withoutTicket := flag.Bool("without-ticket", false, "public security-status diagnostic only; omit an expired session ticket")
	ticketFile := flag.String("ticket-file", "", "explicit client ticket file; defaults to bootstrap-client.jwt")
	rampFile := flag.String("ramp-plan", "", "bounded one-game staged subscription plan")
	coverage := flag.String("coverage", "", "bounded coverage experiment: legacy-global, legacy-game, delta-game, legacy-control, legacy-pair, lowholds, expectedvalues, arbitrages")
	flag.Parse()
	if *dir == "" || flag.NArg() != 0 || *seconds < 10 || *seconds > 120 {
		return fmt.Errorf("--credentials required; --seconds must be 10-120")
	}
	if *withoutTicket && !*statusOnly {
		return fmt.Errorf("--without-ticket is only valid for the public security-status diagnostic")
	}
	if *coverage != "" && (*statusOnly || *rampFile != "") {
		return fmt.Errorf("coverage cannot be combined with security-status or ramp")
	}
	stateFile := filepath.Join(*dir, "runtime.json")
	lock, err := os.OpenFile(stateFile+".lock", os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return fmt.Errorf("native state locked")
	}
	lock.Close()
	defer os.Remove(stateFile + ".lock")
	signer, err := ptoauth.Load(filepath.Join(*dir, "native.pem"))
	if err != nil {
		return err
	}
	state, err := ptoauth.LoadNativeState(stateFile, signer)
	if err != nil {
		return err
	}
	var raw []byte
	if !*withoutTicket {
		if *ticketFile == "" {
			*ticketFile = filepath.Join(*dir, "bootstrap-client.jwt")
		}
		raw, err = os.ReadFile(*ticketFile)
		if err != nil {
			return err
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(*seconds+20)*time.Second)
	defer cancel()
	if *rampFile != "" {
		if *statusOnly {
			return fmt.Errorf("ramp cannot be combined with security-status")
		}
		plan, e := ptoauth.LoadRampPlan(*rampFile)
		if e != nil {
			return e
		}
		plan.OnProgress = func(p ptoauth.RampProgress) { _ = json.NewEncoder(os.Stderr).Encode(p) }
		rampCtx, stop := context.WithTimeout(context.Background(), plan.Duration()+20*time.Second)
		defer stop()
		result, rampErr := signer.StreamRamp(rampCtx, &state, strings.TrimSpace(string(raw)), plan)
		if err = state.Save(stateFile); err != nil {
			return err
		}
		if err = json.NewEncoder(os.Stdout).Encode(result); err != nil {
			return err
		}
		return rampErr
	}
	if *statusOnly {
		result, statusErr := signer.SecurityStatus(ctx, &state, strings.TrimSpace(string(raw)))
		if err = state.Save(stateFile); err != nil {
			return err
		}
		if err = json.NewEncoder(os.Stdout).Encode(result); err != nil {
			return err
		}
		return statusErr
	}
	var result ptoauth.StreamResult
	var streamErr error
	if *coverage != "" {
		result, streamErr = signer.StreamCoverage(ctx, &state, strings.TrimSpace(string(raw)), *coverage, time.Duration(*seconds)*time.Second)
	} else {
		result, streamErr = signer.StreamProbe(ctx, &state, strings.TrimSpace(string(raw)), time.Duration(*seconds)*time.Second)
	}
	if err = state.Save(stateFile); err != nil {
		return err
	}
	if err = json.NewEncoder(os.Stdout).Encode(result); err != nil {
		return err
	}
	return streamErr
}
