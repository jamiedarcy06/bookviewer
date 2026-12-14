// Bounded shared-identity multi-socket capacity experiment; no collector.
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
	if e := run(); e != nil {
		fmt.Fprintln(os.Stderr, e)
		os.Exit(1)
	}
}
func run() error {
	dir := flag.String("credentials", "", "existing user-private key/state directory")
	ticketFile := flag.String("ticket-file", "", "fresh client ticket")
	planFile := flag.String("catalogue", "", "captured one-game category catalogue")
	connections := flag.Int("connections", 0, "bounded connection-count test, 1-46; one category per connection")
	flag.Parse()
	if *dir == "" || *ticketFile == "" || *planFile == "" || flag.NArg() != 0 {
		return fmt.Errorf("--credentials, --ticket-file and --catalogue are required")
	}
	stateFile := filepath.Join(*dir, "runtime.json")
	lock, e := os.OpenFile(stateFile+".lock", os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if e != nil {
		return fmt.Errorf("native state locked")
	}
	lock.Close()
	defer os.Remove(stateFile + ".lock")
	signer, e := ptoauth.Load(filepath.Join(*dir, "native.pem"))
	if e != nil {
		return e
	}
	state, e := ptoauth.LoadNativeState(stateFile, signer)
	if e != nil {
		return e
	}
	raw, e := os.ReadFile(*ticketFile)
	if e != nil {
		return e
	}
	catalog, e := ptoauth.LoadRampPlan(*planFile)
	if e != nil {
		return e
	}
	ctx, cancel := context.WithTimeout(context.Background(), 310*time.Second)
	defer cancel()
	if *connections != 0 {
		r, probeErr := signer.ConnectionCountProbe(ctx, &state, strings.TrimSpace(string(raw)), catalog, *connections, func(p ptoauth.ConnectionProgress) { _ = json.NewEncoder(os.Stderr).Encode(p) })
		if e = state.Save(stateFile); e != nil {
			return e
		}
		if e = json.NewEncoder(os.Stdout).Encode(r); e != nil {
			return e
		}
		return probeErr
	}
	r, probeErr := signer.ScopeProbe(ctx, &state, strings.TrimSpace(string(raw)), catalog, func(p ptoauth.ScopeProgress) { _ = json.NewEncoder(os.Stderr).Encode(p) })
	if e = state.Save(stateFile); e != nil {
		return e
	}
	if e = json.NewEncoder(os.Stdout).Encode(r); e != nil {
		return e
	}
	return probeErr
}
