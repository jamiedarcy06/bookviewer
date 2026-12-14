package transport

import (
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"
)

// BrowserPass is a session a real browser earned (TAB's Akamai cookies since
// 2026-12-08: feeds.TABSession). Every scheduler configured with UseChromeTLS
// sends its User-Agent and cookies, and folds the cookies the API sets back
// into it, so all lanes (board feed, SGM pricer) ride one session.
//
// It keeps its own cookie store: tls-client's jar dedupes cookies by NAME
// across domains, and TAB sets bm_sv on both .tab.com.au and .beta.tab.com.au.
type BrowserPass struct {
	mu      sync.RWMutex
	gen     uint64
	ua      string
	earned  time.Time
	cookies map[passKey]passCookie
}

type passKey struct{ name, domain string } // domain lower-case, no leading dot
type passCookie struct {
	value    string
	hostOnly bool
	expires  time.Time // zero = session
}

// PassCookie is one cookie as the browser held it. Domain as DevTools gives
// it: a leading dot = a domain cookie, none = host-only.
type PassCookie struct {
	Name, Value, Domain string
	Expires             time.Time
}

// Set replaces the session whole and returns its generation.
func (p *BrowserPass) Set(ua string, cookies []PassCookie, earned time.Time) uint64 {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.gen++
	p.ua = ua
	p.earned = earned
	p.cookies = map[passKey]passCookie{}
	for _, c := range cookies {
		d := strings.ToLower(c.Domain)
		p.cookies[passKey{c.Name, strings.TrimPrefix(d, ".")}] = passCookie{value: c.Value, hostOnly: !strings.HasPrefix(d, "."), expires: c.Expires}
	}
	return p.gen
}

// Clear drops the session (the next request must earn a new one).
func (p *BrowserPass) Clear() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.gen++
	p.ua = ""
	p.cookies = nil
}

// State reports the generation, whether a session is held, and when it was earned.
func (p *BrowserPass) State() (gen uint64, ok bool, earned time.Time) {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.gen, p.ua != "", p.earned
}

func passMatches(key passKey, c passCookie, host string) bool {
	if c.hostOnly {
		return host == key.domain
	}
	return host == key.domain || strings.HasSuffix(host, "."+key.domain)
}

// header returns the UA and the Cookie header for host ("" if none).
func (p *BrowserPass) header(host string, now time.Time) (string, string, uint64) {
	host = strings.ToLower(host)
	p.mu.RLock()
	defer p.mu.RUnlock()
	type kv struct {
		key passKey
		c   passCookie
	}
	var sent []kv
	for k, c := range p.cookies {
		if (c.expires.IsZero() || c.expires.After(now)) && passMatches(k, c, host) {
			sent = append(sent, kv{k, c})
		}
	}
	// Stable order: longer (more specific) domains first, as browsers send.
	sort.Slice(sent, func(i, j int) bool {
		if len(sent[i].key.domain) != len(sent[j].key.domain) {
			return len(sent[i].key.domain) > len(sent[j].key.domain)
		}
		return sent[i].key.name < sent[j].key.name
	})
	parts := make([]string, 0, len(sent))
	for _, s := range sent {
		parts = append(parts, s.key.name+"="+s.c.value)
	}
	return p.ua, strings.Join(parts, "; "), p.gen
}

// update folds a response's Set-Cookie into the session it was sent with;
// a reply to an older generation is ignored.
func (p *BrowserPass) update(gen uint64, host string, h http.Header, now time.Time) {
	cs := (&http.Response{Header: h}).Cookies()
	if len(cs) == 0 {
		return
	}
	host = strings.ToLower(host)
	p.mu.Lock()
	defer p.mu.Unlock()
	if gen != p.gen || p.cookies == nil {
		return
	}
	for _, c := range cs {
		d := strings.TrimPrefix(strings.ToLower(c.Domain), ".")
		hostOnly := d == ""
		if hostOnly {
			d = host
		} else if host != d && !strings.HasSuffix(host, "."+d) {
			continue // not a domain this host may set
		}
		key := passKey{c.Name, d}
		exp := c.Expires
		if c.MaxAge > 0 {
			exp = now.Add(time.Duration(c.MaxAge) * time.Second)
		}
		if c.MaxAge < 0 || (!exp.IsZero() && !exp.After(now)) {
			delete(p.cookies, key)
			continue
		}
		p.cookies[key] = passCookie{value: c.Value, hostOnly: hostOnly, expires: exp}
	}
}
