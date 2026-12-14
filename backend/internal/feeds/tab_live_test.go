package feeds

import (
	"context"
	"os"
	"testing"
	"time"

	"bookviewer/internal/transport"
)

// Live: the Chrome gate earns a session and the TAB feed reads NBA with it
// (BOOKVIEWER_LIVE_TEST=1; opens Chrome off-screen).
func TestTABChromeGateLive(t *testing.T) {
	if os.Getenv("BOOKVIEWER_LIVE_TEST") != "1" {
		t.Skip("opt-in network audit")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Minute)
	defer cancel()
	sess := &TABSession{}
	s := transport.New(ctx, time.Second, nil)
	if err := sess.Configure(s); err != nil {
		t.Fatal(err)
	}
	c := &TAB{HTTP: HTTP{S: s, Headers: TABHeaders()}, Session: sess}
	for pass := 1; pass <= 2; pass++ {
		start := time.Now()
		b, err := c.Fetch(ctx, "nba")
		if err != nil {
			t.Fatalf("pass %d: %v", pass, err)
		}
		t.Logf("pass %d: %d quotes, %d warnings %v (%s)", pass, len(b.Quotes), len(b.Warnings), b.Warnings, time.Since(start).Round(time.Millisecond))
		if len(b.Warnings) > 0 {
			t.Fatalf("pass %d warnings: %v", pass, b.Warnings)
		}
	}
	if st := s.Stats(); st.Failed > 0 {
		t.Fatalf("failed requests: %+v", st)
	}
}
