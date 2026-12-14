package ptoauth

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"regexp"
	"strings"
	"time"
)

const issuanceURL = "https://picktheodds.app/api/session-ticket/refresh"

type IssueResult struct {
	Status          int             `json:"http_status"`
	Accepted        bool            `json:"accepted"`
	Classification  string          `json:"classification"`
	ContentType     string          `json:"content_type"`
	ResponseHash    string          `json:"response_sha256"`
	ServerError     string          `json:"server_error,omitempty"`
	ServerCode      string          `json:"server_code,omitempty"`
	PriorScope      string          `json:"prior_scope"`
	Runtime         string          `json:"runtime"`
	UserAgent       string          `json:"user_agent"`
	NetworkRequests int             `json:"network_requests"`
	Ticket          *TicketMetadata `json:"ticket,omitempty"`
}

var credentialLike = regexp.MustCompile(`[A-Za-z0-9_./+=-]{48,}`)

func safeServerText(text string) string {
	text = credentialLike.ReplaceAllString(text, "[redacted]")
	if len(text) > 300 {
		text = text[:300] + "..."
	}
	return text
}

// priorTicket accepts a structurally valid SSR bootstrap ticket or a client
// ticket already bound to this key. Issuer signatures cannot be verified here.
// Empty-ticket issuance exists in the captured client code but is not proven
// by its successful HAR exchange, which did use an SSR ticket.
func priorTicket(raw string, s *Signer, now time.Time) (scope, ip string, err error) {
	if raw == "" {
		return "none", "", nil
	}
	bad := errors.New("invalid, expired, or key-mismatched prior ticket")
	parts := strings.Split(raw, ".")
	if len(raw) > 65536 || len(parts) != 3 {
		return "", "", bad
	}
	header, e := enc.DecodeString(parts[0])
	if e != nil {
		return "", "", bad
	}
	var h struct {
		Algorithm string `json:"alg"`
	}
	if json.Unmarshal(header, &h) != nil || h.Algorithm != "HS256" {
		return "", "", bad
	}
	sig, e := enc.DecodeString(parts[2])
	if e != nil || len(sig) != 32 {
		return "", "", bad
	}
	body, e := enc.DecodeString(parts[1])
	if e != nil {
		return "", "", bad
	}
	var c struct {
		Scope   string `json:"scope"`
		IP      string `json:"ip"`
		Key     string `json:"jkt"`
		Issued  int64  `json:"iat"`
		Expires int64  `json:"exp"`
	}
	if json.Unmarshal(body, &c) != nil || c.Issued <= 0 || c.Issued > now.Add(5*time.Second).Unix() || c.Expires <= now.Unix() || c.Expires <= c.Issued {
		return "", "", bad
	}
	switch c.Scope {
	case "client":
		if _, e = ParseTicket(raw, s, now); e != nil {
			return "", "", bad
		}
	case "ssr":
		if c.Key != "" {
			return "", "", bad
		}
	default:
		return "", "", bad
	}
	if c.IP == "unknown" {
		c.IP = ""
	}
	if c.IP != "" && net.ParseIP(c.IP) == nil {
		return "", "", bad
	}
	return c.Scope, c.IP, nil
}

// Issue makes exactly one signed request to the captured refresh endpoint.
// There are no redirects, automated retries, page fetches, browser headers,
// proxy/TLS impersonation, copied cookies, or HAR credential reuse.
func (s *Signer) Issue(ctx context.Context, state *NativeState, prior string) (IssueResult, string, error) {
	client := &http.Client{Timeout: 20 * time.Second, CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }}
	return s.issue(ctx, state, prior, client.Do)
}

func (s *Signer) issue(ctx context.Context, state *NativeState, prior string, send func(*http.Request) (*http.Response, error)) (IssueResult, string, error) {
	result := IssueResult{}
	if state == nil {
		return result, "", errors.New("native runtime state required")
	}
	result.Runtime = state.RuntimeDescription()
	result.UserAgent = state.UserAgent()
	prior = strings.TrimSpace(prior)
	scope, ip, err := priorTicket(prior, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond))
	if err != nil {
		return result, "", err
	}
	result.PriorScope = scope
	proof, err := s.NativeProof(ctx, "POST", "/api/session-ticket/refresh", ip, state)
	if err != nil {
		return result, "", err
	}
	req, err := http.NewRequestWithContext(ctx, "POST", issuanceURL, nil)
	if err != nil {
		return result, "", err
	}
	req.Header.Set("X-PTO-Auth", proof)
	req.Header.Set("X-Session-Ticket", prior)
	req.Header.Set("User-Agent", state.UserAgent())
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Origin", "https://picktheodds.app")
	req.AddCookie(&http.Cookie{Name: "pto_dk", Value: s.Thumbprint()})
	result.NetworkRequests = 1
	resp, err := send(req)
	if err != nil {
		result.Classification = "transport_error"
		return result, "", &Transient{Message: "signed issuance transport failed", Err: err}
	}
	defer resp.Body.Close()
	result.Status = resp.StatusCode
	result.ContentType = resp.Header.Get("Content-Type")
	if server, e := http.ParseTime(resp.Header.Get("Date")); e == nil {
		offset := server.Sub(time.Now()).Milliseconds()
		if offset >= -86400000 && offset <= 86400000 {
			state.ClockOffsetMS = offset
		}
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 65537))
	if err != nil || len(body) > 65536 {
		result.Classification = "invalid_response"
		return result, "", errors.New("issuance response unreadable or oversized")
	}
	hash := sha256.Sum256(body)
	result.ResponseHash = hex.EncodeToString(hash[:])
	var diagnostic struct {
		Error   string `json:"error"`
		Message string `json:"message"`
		Code    string `json:"code"`
	}
	if json.Unmarshal(body, &diagnostic) == nil {
		result.ServerError = safeServerText(diagnostic.Error)
		if result.ServerError == "" {
			result.ServerError = safeServerText(diagnostic.Message)
		}
		result.ServerCode = safeServerText(diagnostic.Code)
	}
	if OriginUnanswered(resp.StatusCode) {
		result.Classification = "origin_unreachable"
		return result, "", &Transient{Message: fmt.Sprintf("signed issuance HTTP %d: origin unreachable", resp.StatusCode)}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		switch {
		case resp.StatusCode >= 300 && resp.StatusCode < 400:
			result.Classification = "redirect_not_followed"
		case resp.Header.Get("Cf-Mitigated") == "challenge" || strings.Contains(result.ContentType, "text/html") || strings.Contains(string(body), "challenges.cloudflare.com"):
			result.Classification = "edge_challenge_or_html"
		case strings.Contains(string(body), "TICKET_DENIED"):
			result.Classification = "ticket_denied"
		case strings.Contains(string(body), "TICKET_VERIFY_UNREACHABLE"):
			result.Classification = "ticket_verifier_unreachable"
		case resp.StatusCode == 429:
			result.Classification = "rate_limited"
		case resp.StatusCode == 401:
			result.Classification = "unauthorized"
		case resp.StatusCode == 403:
			result.Classification = "forbidden"
		default:
			result.Classification = "http_error"
		}
		return result, "", errors.New("signed issuance was not accepted; no retry attempted")
	}
	var response struct {
		Ticket string `json:"ticket"`
	}
	if json.Unmarshal(body, &response) != nil {
		result.Classification = "invalid_response"
		return result, "", errors.New("invalid issuance JSON")
	}
	ticket, err := ParseTicket(response.Ticket, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond))
	if err != nil {
		result.Classification = "invalid_or_mismatched_ticket"
		return result, "", errors.New("returned ticket failed expiry/scope/key-binding checks")
	}
	state.TicketGenerations = append(state.TicketGenerations, time.Now().UnixMilli())
	result.Ticket = &ticket.Metadata
	result.Accepted = true
	result.Classification = "client_ticket_issued"
	return result, response.Ticket, nil
}
