// Bounded production-parser audit. No collector registration or journal writes.
package main

import (
	"bookviewer/internal/feeds"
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
	dir := flag.String("credentials", "", "existing private key/state directory")
	seconds := flag.Int("seconds", 45, "bounded warmup seconds (20-120)")
	output := flag.String("out", "", "public odds audit output file")
	sports := flag.String("sports", "nba,nfl", "NBA/NFL leagues to audit")
	flag.Parse()
	if *dir == "" || *output == "" || *seconds < 20 || *seconds > 120 {
		return fmt.Errorf("--credentials and --out required; --seconds 20-120")
	}
	s, err := ptoauth.OpenSession(*dir, filepath.Join(*dir, "firefox-profile.json"))
	if err != nil {
		return err
	}
	defer s.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	c := &feeds.PickTheOdds{Session: s, Sports: strings.Split(*sports, ","), Direct: map[string]bool{"pinnacle": true, "polymarket": true, "polymarket_us": true, "kalshi": true, "novig": true, "fourcasters": true}}
	prep, stop := context.WithTimeout(ctx, 90*time.Second)
	err = c.Prepare(prep)
	stop()
	if err != nil {
		return err
	}
	c.Start(ctx)
	timer := time.NewTimer(time.Duration(*seconds) * time.Second)
	defer timer.Stop()
	tick := time.NewTicker(5 * time.Second)
	defer tick.Stop()
	waiting := true
	for waiting {
		select {
		case <-timer.C:
			waiting = false
		case <-tick.C:
			st := c.Status()
			fmt.Fprintf(os.Stderr, "PTO audit: %d/%d topics, %d sockets, %d players, error=%s\n", st.ReadySubscriptions, st.Subscriptions, st.Sockets, st.Players, st.Error)
			if st.Stopped {
				waiting = false
			}
		}
	}
	counts := map[string]any{}
	for _, sport := range []string{"nba", "nfl"} {
		b, e := c.Fetch(ctx, sport)
		if e != nil {
			return e
		}
		books := map[string]int{}
		markets := map[string]int{}
		samples := map[string]any{}
		for book, qs := range b.BookQuotes {
			if len(qs) > 0 {
				books[book] = len(qs)
			}
			for _, q := range qs {
				markets[q.Market]++
				if samples[q.Market] == nil {
					samples[q.Market] = q
				}
			}
		}
		counts[sport] = map[string]any{"fixtures": b.Fixtures, "quotes": len(b.Quotes), "books": books, "markets": markets, "samples": samples}
	}
	status := c.Status()
	result := map[string]any{"status": status, "counts": counts, "raw_samples": c.AuditSamples(), "books": c.Books()}
	b, err := json.MarshalIndent(result, "", "  ")
	cancel()
	c.Wait()
	if err != nil {
		return err
	}
	if err = os.WriteFile(*output, b, 0600); err != nil {
		return err
	}
	if status.Stopped {
		return fmt.Errorf("PTO audit stopped: %s", status.Error)
	}
	return nil
}
