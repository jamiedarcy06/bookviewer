// Read-only catalog inspection using the same native transports as collection.
package main

import (
	"bookviewer/internal/feeds"
	"bookviewer/internal/transport"
	"context"
	"flag"
	"fmt"
	"net/http"
	"os"
	"strings"
	"time"
)

func main() {
	venue := flag.String("venue", "", "venue transport")
	url := flag.String("url", "", "public catalog URL")
	out := flag.String("out", "", "raw output")
	flag.Parse()
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Second)
	defer cancel()
	s := transport.New(ctx, time.Second, nil)
	s.MaxResponseBytes = 256 << 20
	h := map[string]string{}
	switch *venue {
	case "pointsbet":
		if e := s.UseBrowserTLS(); e != nil {
			panic(e)
		}
		h = map[string]string{"Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9", "Origin": "https://pointsbet.com.au", "Referer": "https://pointsbet.com.au/"}
	case "tab":
		sess := &feeds.TABSession{} // Chrome-earned Akamai session (feeds/tab_gate.go)
		if e := sess.Configure(s); e != nil {
			panic(e)
		}
		if e := sess.Ensure(ctx); e != nil {
			panic(e)
		}
		h = feeds.TABHeaders()
	case "ladbrokes":
		h = map[string]string{"Content-Type": "application/json"}
	case "betr":
		s.UseHTTP1()
		h = map[string]string{"Accept": "application/json", "Content-Type": "application/json", "Origin": "https://www.betr.com.au", "Referer": "https://www.betr.com.au/"}
	case "sportsbet":
		h = map[string]string{"Accept": "application/json", "apptoken": "cxp-desktop-web", "channel": "cxp", "Referer": "https://www.sportsbet.com.au/"}
	case "fourcasters":
		raw, _ := os.ReadFile("../.env")
		for _, l := range strings.Split(string(raw), "\n") {
			k, v, ok := strings.Cut(strings.TrimSpace(l), "=")
			if ok && k == "FOURCASTERS_API_KEY" {
				h["Authorization"] = strings.Trim(v, "\"'\r ")
			}
		}
	}
	for i := 0; i < 3; i++ {
		r, e := http.NewRequestWithContext(ctx, "GET", *url, nil)
		if e != nil {
			panic(e)
		}
		for k, v := range h {
			r.Header.Set(k, v)
		}
		raw, at, e := s.Do(ctx, r, "board", 0)
		if e != nil {
			if *venue == "tab" && strings.Contains(e.Error(), "HTTP 403:") && i < 2 {
				continue
			}
			panic(e)
		}
		if e = os.WriteFile(*out, raw, 0600); e != nil {
			panic(e)
		}
		fmt.Println(*venue, at, len(raw), *out)
		return
	}
}
