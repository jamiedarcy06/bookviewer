package ptoauth

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"io"
	"os"
	"time"
)

// Run keeps proofs and credentials out of ordinary output. Only issue sends
// a request; other actions remain offline.
func Run(args []string, w io.Writer) error {
	if len(args) == 0 {
		return errors.New("usage: pto-auth keygen|proof|ticket-check|headers|ws-init|issue [flags] (only issue uses network)")
	}
	action := args[0]
	switch action {
	case "keygen", "proof", "ticket-check", "headers", "ws-init", "issue":
	default:
		return errors.New("unknown pto-auth action")
	}
	fs := flag.NewFlagSet("pto-auth "+action, flag.ContinueOnError)
	fs.SetOutput(w)
	path := fs.String("key", "", "persistent P-256 PKCS#8 private-key file")
	output := fs.String("out", "", "new output file; existing files are never overwritten")
	method := fs.String("method", "POST", "captured target's request method")
	target := fs.String("target", "https://api.picktheodds.app/graphql", "captured proof target")
	ticketPath := fs.String("ticket-file", "", "server-issued session ticket bound to this key; never a HAR")
	statePath := fs.String("state", "", "native runtime state file (required for issue)")
	probeEmpty := fs.Bool("probe-empty", false, "diagnostic only: test empty-ticket issuance (live server requires SSR)")
	if err := fs.Parse(args[1:]); err != nil {
		return err
	}
	if fs.NArg() != 0 || *path == "" {
		return errors.New("--key is required; positional arguments are not accepted")
	}
	if action == "keygen" {
		s, err := New()
		if err != nil {
			return err
		}
		if err = s.Save(*path); err != nil {
			return err
		}
		return json.NewEncoder(w).Encode(map[string]any{"key_thumbprint": s.Thumbprint(), "public_jwk": s.Public(), "network_requests": 0})
	}
	s, err := Load(*path)
	if err != nil {
		return err
	}
	if action == "issue" {
		if *ticketPath == "" && !*probeEmpty {
			return errors.New("issue requires --ticket-file with a fresh SSR or same-key client ticket; empty-ticket issuance returned MISSING_SESSION_TICKET in the live test")
		}
		if *output == "" || *statePath == "" {
			return errors.New("issue requires --out and --state; optional --ticket-file supplies an SSR or same-key client ticket")
		}
		if _, e := os.Stat(*output); !os.IsNotExist(e) {
			return errors.New("ticket output must be a new file")
		}
		lock, e := os.OpenFile(*statePath+".lock", os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if e != nil {
			return errors.New("cannot acquire native state lock")
		}
		lock.Close()
		defer os.Remove(*statePath + ".lock")
		state, e := LoadNativeState(*statePath, s)
		if e != nil {
			return e
		}
		// Persist the identity before any request; preserve it on rejection too.
		if e = state.Save(*statePath); e != nil {
			return e
		}
		var prior string
		if *ticketPath != "" {
			b, e := readBounded(*ticketPath)
			if e != nil {
				return e
			}
			prior = string(b)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
		defer cancel()
		result, raw, issueErr := s.Issue(ctx, &state, prior)
		if e = state.Save(*statePath); e != nil {
			return e
		}
		if result.Accepted {
			if e = WriteNew(*output, []byte(raw+"\n")); e != nil {
				return e
			}
		}
		if e = json.NewEncoder(w).Encode(result); e != nil {
			return e
		}
		return issueErr
	}
	now := time.Now().UTC()
	if action == "proof" {
		if *output == "" {
			return errors.New("--out is required; proofs are not printed")
		}
		p, err := s.Proof(*method, *target, now)
		if err != nil {
			return err
		}
		if err = WriteNew(*output, []byte(p+"\n")); err != nil {
			return err
		}
		return json.NewEncoder(w).Encode(map[string]any{"written": *output, "key_thumbprint": s.Thumbprint(), "network_requests": 0, "attestation_included": false})
	}
	if *ticketPath == "" {
		return errors.New("--ticket-file is required; this tool cannot mint or bootstrap server tickets")
	}
	t, err := LoadTicket(*ticketPath, s, now)
	if err != nil {
		return err
	}
	if action == "ticket-check" {
		return json.NewEncoder(w).Encode(t.Metadata)
	}
	if *output == "" {
		return errors.New("--out is required; credential envelopes are not printed")
	}
	var value any
	if action == "headers" {
		value, err = s.Headers(*method, *target, t, now)
	} else {
		value, err = s.ConnectionInit(t, now)
	}
	if err != nil {
		return err
	}
	b, err := json.MarshalIndent(value, "", "  ")
	if err != nil {
		return err
	}
	if err = WriteNew(*output, append(b, '\n')); err != nil {
		return err
	}
	return json.NewEncoder(w).Encode(map[string]any{"written": *output, "network_requests": 0, "attestation_included": false, "ticket_signature_verified": false})
}
