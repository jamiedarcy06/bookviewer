package ptoauth

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/cookiejar"
	"regexp"
	"strings"
	"time"
)

// This is the public page URL in the supplied HAR, not a credential. The HAR
// page GET does not carry DPoP. We additionally sign our actual GET to honour
// the user's signed-requests-only constraint; page validation of it is unproven.
const bootstrapURL = "https://picktheodds.app/en/game/NBA/01a0bc95-8651-71dc-92df-a14feb18e841"

type BootstrapResult struct {
	Status            int       `json:"http_status"`
	Classification    string    `json:"classification"`
	ContentType       string    `json:"content_type"`
	ResponseHash      string    `json:"response_sha256,omitempty"`
	TicketFound       bool      `json:"ssr_ticket_found"`
	Expires           time.Time `json:"expires,omitempty"`
	SignatureVerified bool      `json:"signature_verified"`
	NetworkRequests   int       `json:"network_requests"`
}
type ProbeResult struct {
	Bootstrap BootstrapResult `json:"bootstrap"`
	Issuance  *IssueResult    `json:"issuance,omitempty"`
}

// BootstrapAndIssue is an isolated, two-request maximum experiment. It does
// not register a feed or access the collector's data/configuration. The same
// native key, user-agent, session state and cookie jar span both requests.
func (s *Signer) BootstrapAndIssue(ctx context.Context, state *NativeState) (ProbeResult, string, string, error) {
	jar, _ := cookiejar.New(nil)
	client := &http.Client{Jar: jar, Timeout: 20 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	return s.probe(ctx, state, client.Do)
}

func (s *Signer) probe(ctx context.Context, state *NativeState, send func(*http.Request) (*http.Response, error)) (ProbeResult, string, string, error) {
	boot, ssr, err := s.bootstrap(ctx, state, send)
	result := ProbeResult{Bootstrap: boot}
	if err != nil {
		return result, "", "", err
	}
	issued, client, err := s.issue(ctx, state, ssr, send)
	result.Issuance = &issued
	return result, ssr, client, err
}

var inlineScripts = regexp.MustCompile(`(?is)<script\b[^>]*>(.*?)</script\s*>`)
var inlineJWT = regexp.MustCompile(`eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+`)

func (s *Signer) bootstrap(ctx context.Context, state *NativeState, send func(*http.Request) (*http.Response, error)) (BootstrapResult, string, error) {
	result := BootstrapResult{}
	proof, err := s.NativeProof(ctx, "GET", bootstrapURL, "", state)
	if err != nil {
		return result, "", err
	}
	req, err := http.NewRequestWithContext(ctx, "GET", bootstrapURL, nil)
	if err != nil {
		return result, "", err
	}
	req.Header.Set("X-PTO-Auth", proof)
	req.Header.Set("User-Agent", state.UserAgent())
	req.Header.Set("Accept", "text/html")
	req.AddCookie(&http.Cookie{Name: "pto_dk", Value: s.Thumbprint()})
	result.NetworkRequests = 1
	response, err := send(req)
	if err != nil {
		result.Classification = "transport_error"
		return result, "", &Transient{Message: "signed bootstrap transport failed", Err: err}
	}
	defer response.Body.Close()
	result.Status = response.StatusCode
	result.ContentType = response.Header.Get("Content-Type")
	if server, e := http.ParseTime(response.Header.Get("Date")); e == nil {
		offset := server.Sub(time.Now()).Milliseconds()
		if offset >= -86400000 && offset <= 86400000 {
			state.ClockOffsetMS = offset
		}
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, 4*1024*1024+1))
	if err != nil || len(body) > 4*1024*1024 {
		result.Classification = "invalid_response"
		return result, "", errors.New("bootstrap response unreadable or oversized")
	}
	hash := sha256.Sum256(body)
	result.ResponseHash = hex.EncodeToString(hash[:])
	if response.Header.Get("Cf-Mitigated") == "challenge" || strings.Contains(string(body), "challenges.cloudflare.com/cdn-cgi/") || strings.Contains(string(body), "<title>Just a moment") {
		result.Classification = "edge_challenge"
		return result, "", errors.New("bootstrap intercepted by edge challenge; stopped without bypass or retry")
	}
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		result.Classification = "http_error_or_redirect"
		return result, "", errors.New("bootstrap returned non-success; no retry or redirect attempted")
	}
	for _, script := range inlineScripts.FindAllSubmatch(body, -1) {
		if !strings.Contains(string(script[1]), "__SESSION_TICKET") {
			continue
		}
		for _, candidate := range inlineJWT.FindAllString(string(script[1]), -1) {
			scope, _, e := priorTicket(candidate, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond))
			if e != nil || scope != "ssr" {
				continue
			}
			parts := strings.Split(candidate, ".")
			decoded, _ := enc.DecodeString(parts[1])
			var claims struct {
				Expires int64 `json:"exp"`
			}
			json.Unmarshal(decoded, &claims)
			result.TicketFound = true
			result.Expires = time.Unix(claims.Expires, 0).UTC()
			result.Classification = "ssr_ticket_obtained"
			return result, candidate, nil
		}
	}
	result.Classification = "no_valid_ssr_ticket"
	return result, "", errors.New("bootstrap HTML contained no fresh SSR ticket; stopped")
}
