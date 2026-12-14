// Standalone authentication experiment. Never starts the collector.
package main

import (
	"bookviewer/internal/ptoauth"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"time"
)

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
func run() error {
	dir := flag.String("credentials", "", "existing user-private native key/state directory")
	profileFile := flag.String("profile-file", "", "explicit captured runtime profile for the authorised compatibility test")
	prefix := flag.String("output-prefix", "bootstrap", "new ticket-file prefix; existing outputs are never overwritten")
	flag.Parse()
	if *dir == "" || flag.NArg() != 0 {
		return fmt.Errorf("--credentials is required")
	}
	if !regexp.MustCompile(`^[a-zA-Z0-9-]{1,60}$`).MatchString(*prefix) {
		return fmt.Errorf("invalid output prefix")
	}
	key := filepath.Join(*dir, "native.pem")
	stateFile := filepath.Join(*dir, "runtime.json")
	ssrFile := filepath.Join(*dir, *prefix+"-ssr.jwt")
	ticketFile := filepath.Join(*dir, *prefix+"-client.jwt")
	for _, p := range []string{ssrFile, ticketFile} {
		if _, err := os.Stat(p); !os.IsNotExist(err) {
			return fmt.Errorf("credential outputs must be new files")
		}
	}
	lock, err := os.OpenFile(stateFile+".lock", os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return fmt.Errorf("native state locked")
	}
	lock.Close()
	defer os.Remove(stateFile + ".lock")
	signer, err := ptoauth.Load(key)
	if err != nil {
		return err
	}
	state, err := ptoauth.LoadNativeState(stateFile, signer)
	if err != nil {
		return err
	}
	if *profileFile != "" {
		state.Profile, err = ptoauth.LoadRuntimeProfile(*profileFile)
		if err != nil {
			return err
		}
	}
	if err = state.Save(stateFile); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Second)
	defer cancel()
	result, ssr, client, probeErr := signer.BootstrapAndIssue(ctx, &state)
	if err = state.Save(stateFile); err != nil {
		return err
	}
	if ssr != "" {
		if err = ptoauth.WriteNew(ssrFile, []byte(ssr+"\n")); err != nil {
			return err
		}
	}
	if client != "" {
		if err = ptoauth.WriteNew(ticketFile, []byte(client+"\n")); err != nil {
			return err
		}
	}
	if err = json.NewEncoder(os.Stdout).Encode(result); err != nil {
		return err
	}
	return probeErr
}
