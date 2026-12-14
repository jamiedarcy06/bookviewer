// Read-only, signed inventory for socket planning. Does not open WebSockets.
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
	dir := flag.String("credentials", "", "existing private credential directory")
	ticket := flag.String("ticket-file", "", "fresh client ticket")
	schema := flag.Bool("schema", false, "read subscription input metadata only, with no streams")
	coverage := flag.Bool("coverage-schema", false, "inspect query roots and broad coverage inputs, with no streams")
	types := flag.String("schema-types", "", "comma-separated schema type names to inspect (maximum 12)")
	flag.Parse()
	if *dir == "" || *ticket == "" || flag.NArg() != 0 {
		return fmt.Errorf("--credentials and --ticket-file required")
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
	raw, e := os.ReadFile(*ticket)
	if e != nil {
		return e
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	if *schema || *coverage || *types != "" {
		inspect := signer.SubscriptionSchema
		if *coverage {
			inspect = signer.CoverageSchema
		}
		if *types != "" {
			inspect = func(ctx context.Context, state *ptoauth.NativeState, ticket string) (map[string]json.RawMessage, error) {
				return signer.CoverageTypes(ctx, state, ticket, strings.Split(*types, ","))
			}
		}
		r, readErr := inspect(ctx, &state, strings.TrimSpace(string(raw)))
		if e = state.Save(stateFile); e != nil {
			return e
		}
		if e = json.NewEncoder(os.Stdout).Encode(r); e != nil {
			return e
		}
		return readErr
	}
	r, readErr := signer.SocketInventory(ctx, &state, strings.TrimSpace(string(raw)))
	if e = state.Save(stateFile); e != nil {
		return e
	}
	if e = json.NewEncoder(os.Stdout).Encode(r); e != nil {
		return e
	}
	return readErr
}
