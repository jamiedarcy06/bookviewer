package ptoauth

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"time"
)

type SecurityResult struct {
	HTTPStatus         int    `json:"http_status"`
	ServerState        string `json:"server_status"`
	BlockCode          string `json:"block_code,omitempty"`
	BlockTier          string `json:"block_tier,omitempty"`
	Reference          string `json:"reference,omitempty"`
	UnblockAvailableAt string `json:"unblock_available_at,omitempty"`
	Error              string `json:"error,omitempty"`
}

// SecurityStatus is the captured read-only public diagnostic, with an extra
// native proof/session envelope to honour signed-only outbound requests.
// It never invokes the site's unblock mutation or acts on server directives.
func (s *Signer) SecurityStatus(ctx context.Context, state *NativeState, ticket string) (SecurityResult, error) {
	result := SecurityResult{}
	_, ip, err := priorTicket(ticket, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond))
	if err != nil {
		return result, err
	}
	proof, err := s.NativeProof(ctx, "POST", "https://api.picktheodds.app/graphql", ip, state)
	if err != nil {
		return result, err
	}
	body, _ := json.Marshal(map[string]string{"operationName": "SecurityStatus", "query": "query SecurityStatus { user { securityStatus { serverStatusId blocked { code tier reference unblockAvailableAt } } } }"})
	req, err := http.NewRequestWithContext(ctx, "POST", "https://api.picktheodds.app/graphql", bytes.NewReader(body))
	if err != nil {
		return result, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", state.UserAgent())
	req.Header.Set("Origin", "https://picktheodds.app")
	req.Header.Set("X-PTO-Auth", proof)
	req.Header.Set("X-Session-Ticket", ticket)
	req.AddCookie(&http.Cookie{Name: "pto_dk", Value: s.Thumbprint()})
	client := &http.Client{Timeout: 15 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	response, err := client.Do(req)
	if err != nil {
		return result, errors.New("signed security-status request failed")
	}
	defer response.Body.Close()
	result.HTTPStatus = response.StatusCode
	b, err := io.ReadAll(io.LimitReader(response.Body, 65537))
	if err != nil || len(b) > 65536 {
		return result, errors.New("invalid security-status response")
	}
	type block struct {
		Code      string `json:"code"`
		Tier      string `json:"tier"`
		Available string `json:"unblockAvailableAt"`
		Reference string `json:"reference"`
	}
	var p struct {
		Data struct {
			User struct {
				Status struct {
					Server  string `json:"serverStatusId"`
					Blocked *block `json:"blocked"`
				} `json:"securityStatus"`
			} `json:"user"`
		} `json:"data"`
		Errors json.RawMessage `json:"errors"`
		Error  string          `json:"error"`
		Code   string          `json:"code"`
		Tier   string          `json:"tier"`
	}
	if json.Unmarshal(b, &p) != nil {
		return result, errors.New("non-JSON security-status response")
	}
	result.ServerState = p.Data.User.Status.Server
	if p.Data.User.Status.Blocked != nil {
		result.BlockCode = p.Data.User.Status.Blocked.Code
		result.BlockTier = p.Data.User.Status.Blocked.Tier
		result.UnblockAvailableAt = p.Data.User.Status.Blocked.Available
		result.Reference = safeServerText(p.Data.User.Status.Blocked.Reference)
	}
	result.Error = safeServerText(p.Error)
	if len(p.Errors) > 0 && string(p.Errors) != "null" {
		result.Error = safeGraphQLErrors(p.Errors)
	}
	if p.Code != "" {
		result.BlockCode = safeServerText(p.Code)
		result.BlockTier = safeServerText(p.Tier)
	}
	if result.Error != "" || result.BlockCode != "" || response.StatusCode != 200 {
		return result, errors.New("security status reported a block or error")
	}
	return result, nil
}
