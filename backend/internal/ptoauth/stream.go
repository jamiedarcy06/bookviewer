package ptoauth

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"sort"
	"time"

	"github.com/coder/websocket"
)

const socketURL = "wss://api.picktheodds.app/graphql"

// Both operations/variables come from the captured client source. No account
// Bearer credential is supplied or copied from the HAR for this probe.
const statusSubscription = `subscription GetServerStatus {serverStatus {serverStatusId gameCountByLeagueEnumIdx offlineBetMarketSites}}`
const oddsSubscription = `subscription BetCacheDeltasSubscription($r: InputBetCacheDeltasRequestType!) {
 bcd(r:$r) {e v b f r m {h c {t tm pl ou bv bx it ig v1 v2} l {s o mw al {o lq}}} u {h l {s o mw al {o lq}} x}}
}`

type StreamResult struct {
	UpgradeStatus       int             `json:"upgrade_status"`
	Acknowledged        bool            `json:"connection_acknowledged"`
	Frames              int             `json:"frames"`
	DataFrames          int             `json:"data_frames"`
	OddsFrames          int             `json:"odds_frames"`
	FullFrames          int             `json:"full_odds_frames"`
	DeltaFrames         int             `json:"delta_odds_frames"`
	Markets             int             `json:"markets_received"`
	ListingUpdates      int             `json:"listing_updates_received"`
	DistinctDataFrames  int             `json:"distinct_data_frames"`
	Pings               int             `json:"signed_pings_sent"`
	Pongs               int             `json:"signed_pongs_sent"`
	ServerPongs         int             `json:"server_pongs"`
	CloseCode           int             `json:"close_code,omitempty"`
	ServerError         string          `json:"server_error,omitempty"`
	ServerCode          string          `json:"server_code,omitempty"`
	ServerExtensionCode string          `json:"server_extension_code,omitempty"`
	ServerErrorField    string          `json:"server_error_field,omitempty"`
	DurationSeconds     float64         `json:"duration_seconds"`
	ControlFrames       []ControlFrame  `json:"control_frames,omitempty"`
	Ramp                *RampResult     `json:"ramp,omitempty"`
	Coverage            *CoverageResult `json:"coverage,omitempty"`
}
type ControlFrame struct {
	Type        string   `json:"type"`
	Seconds     float64  `json:"seconds"`
	PayloadKeys []string `json:"payload_keys"`
}
type socket interface {
	Read(context.Context) (websocket.MessageType, []byte, error)
	Write(context.Context, websocket.MessageType, []byte) error
	Close(websocket.StatusCode, string) error
	SetReadLimit(int64)
}

func (s *Signer) StreamProbe(ctx context.Context, state *NativeState, rawTicket string, seconds time.Duration) (StreamResult, error) {
	return s.streamProbe(ctx, state, rawTicket, seconds, nil)
}

func (s *Signer) StreamRamp(ctx context.Context, state *NativeState, ticket string, plan RampPlan) (StreamResult, error) {
	if e := plan.validate(); e != nil {
		return StreamResult{}, e
	}
	return s.streamProbe(ctx, state, ticket, plan.Duration(), &plan)
}

func (s *Signer) streamProbe(ctx context.Context, state *NativeState, rawTicket string, seconds time.Duration, plan *RampPlan, operations ...*coverageOperation) (StreamResult, error) {
	result := StreamResult{}
	_, ip, err := priorTicket(rawTicket, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond))
	if err != nil {
		return result, err
	}
	if _, err = ParseTicket(rawTicket, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond)); err != nil {
		return result, err
	}
	checked, _ := ParseTicket(rawTicket, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond))
	if checked.Metadata.Expires.Before(time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond + seconds + 30*time.Second)) {
		return result, errors.New("ticket would expire during probe; stopping locally before any request")
	}
	proof, err := s.NativeProof(ctx, "GET", socketURL, ip, state)
	if err != nil {
		return result, err
	}
	header := http.Header{"User-Agent": []string{state.UserAgent()}, "Origin": []string{"https://picktheodds.app"}, "X-PTO-Auth": []string{proof}, "X-Session-Ticket": []string{rawTicket}, "Cookie": []string{"pto_dk=" + s.Thumbprint()}}
	dialCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
	conn, response, err := websocket.Dial(dialCtx, socketURL, &websocket.DialOptions{HTTPHeader: header, Subprotocols: []string{"graphql-transport-ws"}})
	cancel()
	if response != nil {
		result.UpgradeStatus = response.StatusCode
	}
	if err != nil {
		result.ServerError = safeServerText(err.Error())
		return result, errors.New("signed WebSocket upgrade failed")
	}
	if conn.Subprotocol() != "graphql-transport-ws" {
		conn.Close(websocket.StatusProtocolError, "wrong subprotocol")
		return result, errors.New("server did not negotiate graphql-transport-ws")
	}
	state.recordSocketOpen()
	result, err = s.streamConfigured(ctx, state, rawTicket, ip, seconds, conn, result, plan, operations...)
	return result, err
}

func (s *Signer) stream(parent context.Context, state *NativeState, ticket, ip string, duration time.Duration, conn socket, result StreamResult) (StreamResult, error) {
	return s.streamConfigured(parent, state, ticket, ip, duration, conn, result, nil)
}

func (s *Signer) streamConfigured(parent context.Context, state *NativeState, ticket, ip string, duration time.Duration, conn socket, result StreamResult, plan *RampPlan, operations ...*coverageOperation) (StreamResult, error) {
	ctx, cancel := context.WithTimeout(parent, duration)
	defer cancel()
	defer conn.Close(websocket.StatusNormalClosure, "probe complete")
	conn.SetReadLimit(4 * 1024 * 1024)
	var coverage *coverageOperation
	if len(operations) > 0 {
		coverage = operations[0]
		conn.SetReadLimit(32 * 1024 * 1024)
		result.Coverage = &coverage.result
	}
	var ramp *rampRunner
	var rampTicks <-chan time.Time
	var release <-chan struct{}
	if plan != nil {
		ramp = newRamp(*plan)
		release = plan.Release
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()
		rampTicks = ticker.C
		conn.SetReadLimit(32 * 1024 * 1024)
	}
	started := time.Now()
	authPayload := func() (map[string]string, error) {
		if _, e := ParseTicket(ticket, s, time.Now().Add(time.Duration(state.ClockOffsetMS)*time.Millisecond)); e != nil {
			return nil, e
		}
		p, e := s.NativeProof(ctx, "GET", socketURL, ip, state)
		if e != nil {
			return nil, e
		}
		return map[string]string{"pto_auth": p, "session_ticket": ticket}, nil
	}
	write := func(value any) error {
		b, e := json.Marshal(value)
		if e != nil {
			return e
		}
		return conn.Write(ctx, websocket.MessageText, b)
	}
	payload, err := authPayload()
	if err != nil {
		return result, err
	}
	if err = write(map[string]any{"type": "connection_init", "payload": payload}); err != nil {
		return result, err
	}
	type reading struct {
		body []byte
		err  error
	}
	reads := make(chan reading, 1)
	go func() {
		for {
			_, b, e := conn.Read(ctx)
			select {
			case reads <- reading{b, e}:
			case <-ctx.Done():
				return
			}
			if e != nil {
				return
			}
		}
	}()
	// The captured createClient configuration leaves keepAlive at its default
	// zero. Respond to server pings; do not invent a client ping cadence.
	ackTimeout := time.NewTimer(8 * time.Second)
	defer ackTimeout.Stop()
	seen := map[string]bool{}
	finish := func(err error) (StreamResult, error) {
		result.DurationSeconds = time.Since(started).Seconds()
		if ramp != nil {
			ramp.progress("finished")
			result.Ramp = &ramp.result
			if err != nil {
				ramp.publish("stopped")
			}
		}
		return result, err
	}
	for {
		select {
		case <-release:
			return finish(nil)
		case now := <-rampTicks:
			if result.Acknowledged {
				done, e := ramp.tick(now, write)
				if e != nil {
					return finish(e)
				}
				if done {
					return finish(nil)
				}
			}
		case <-ctx.Done():
			if ramp != nil && !ramp.result.Completed {
				return finish(ctx.Err())
			}
			if !result.Acknowledged {
				return finish(errors.New("no WebSocket authentication acknowledgement"))
			}
			return finish(nil)
		case <-ackTimeout.C:
			if !result.Acknowledged {
				return finish(errors.New("WebSocket authentication acknowledgement timed out"))
			}
		case incoming := <-reads:
			if incoming.err != nil {
				if ctx.Err() != nil && result.Acknowledged {
					return finish(nil)
				}
				result.CloseCode = int(websocket.CloseStatus(incoming.err))
				result.ServerError = safeServerText(incoming.err.Error())
				return finish(errors.New("WebSocket closed before probe completed"))
			}
			result.Frames++
			var message struct {
				Type    string          `json:"type"`
				ID      string          `json:"id"`
				Payload json.RawMessage `json:"payload"`
			}
			if json.Unmarshal(incoming.body, &message) != nil {
				return finish(errors.New("invalid WebSocket JSON"))
			}
			if message.Type == "ping" || message.Type == "pong" || message.Type == "connection_ack" {
				var fields map[string]json.RawMessage
				json.Unmarshal(message.Payload, &fields)
				keys := make([]string, 0, len(fields))
				for key := range fields {
					keys = append(keys, key)
				}
				sort.Strings(keys)
				result.ControlFrames = append(result.ControlFrames, ControlFrame{Type: message.Type, Seconds: time.Since(started).Seconds(), PayloadKeys: keys})
			}
			switch message.Type {
			case "connection_ack":
				if result.Acknowledged {
					return finish(errors.New("duplicate acknowledgement"))
				}
				result.Acknowledged = true
				ackTimeout.Stop()
				if coverage != nil {
					if err = write(map[string]any{"id": "coverage", "type": "subscribe", "payload": map[string]any{"operationName": "CoverageProbe", "query": coverage.query, "variables": coverage.variables}}); err != nil {
						return finish(err)
					}
					continue
				}
				if ramp != nil {
					if !ramp.plan.SkipStatus {
						if err = write(map[string]any{"id": "status", "type": "subscribe", "payload": map[string]any{"operationName": "GetServerStatus", "query": statusSubscription, "variables": map[string]any{}}}); err != nil {
							return finish(err)
						}
					}
					continue
				}
				for _, subscription := range []struct {
					id, operation, query string
					vars                 any
				}{
					{"status", "GetServerStatus", statusSubscription, map[string]any{}},
					{"odds", "BetCacheDeltasSubscription", oddsSubscription, map[string]any{"r": map[string]any{"l": "NBA", "t": "MONEY_LINE", "g": "01a0bc95-8651-71dc-92df-a14feb18e841"}}},
				} {
					if err = write(map[string]any{"id": subscription.id, "type": "subscribe", "payload": map[string]any{"operationName": subscription.operation, "query": subscription.query, "variables": subscription.vars}}); err != nil {
						return finish(err)
					}
				}
			case "ping":
				p, e := authPayload()
				if e != nil {
					return finish(e)
				}
				// graphql-ws echoes the server's payload before adding fresh auth.
				// This preserves any heartbeat correlation/challenge fields.
				var echo map[string]any
				if len(message.Payload) > 0 && string(message.Payload) != "null" {
					if e = json.Unmarshal(message.Payload, &echo); e != nil {
						return finish(errors.New("invalid server ping payload"))
					}
				}
				if echo == nil {
					echo = map[string]any{}
				}
				for key, value := range p {
					echo[key] = value
				}
				if e = write(map[string]any{"type": "pong", "payload": echo}); e != nil {
					return finish(e)
				}
				result.Pongs++
			case "pong":
				result.ServerPongs++
			case "error":
				if ramp != nil {
					if sub := ramp.byID[message.ID]; sub != nil {
						ramp.result.FailedCategory = sub.Category
					}
				}
				diagnostic := graphQLDiagnostic(message.Payload)
				result.ServerError = diagnostic.Message
				result.ServerCode = diagnostic.Code
				result.ServerExtensionCode = diagnostic.Extensions.Code
				result.ServerErrorField = diagnostic.field()
				return finish(errors.New("subscription rejected"))
			case "complete":
				if coverage != nil && message.ID == "coverage" {
					return finish(errors.New("coverage subscription completed"))
				}
				if ramp != nil {
					if sub := ramp.byID[message.ID]; sub != nil {
						ramp.result.FailedCategory = sub.Category
						return finish(errors.New("category subscription ended during ramp"))
					}
				}
			case "next":
				if !result.Acknowledged {
					return finish(errors.New("data received before acknowledgement"))
				}
				var p struct {
					Data   map[string]json.RawMessage `json:"data"`
					Errors json.RawMessage            `json:"errors"`
				}
				if json.Unmarshal(message.Payload, &p) != nil {
					return finish(errors.New("invalid subscription payload"))
				}
				if len(p.Errors) > 0 && string(p.Errors) != "null" {
					if ramp != nil {
						if sub := ramp.byID[message.ID]; sub != nil {
							ramp.result.FailedCategory = sub.Category
						}
					}
					diagnostic := graphQLDiagnostic(p.Errors)
					result.ServerError = diagnostic.Message
					result.ServerCode = diagnostic.Code
					result.ServerExtensionCode = diagnostic.Extensions.Code
					result.ServerErrorField = diagnostic.field()
					return finish(errors.New("subscription returned GraphQL errors"))
				}
				result.DataFrames++
				if coverage != nil {
					if err = coverage.record(p.Data); err != nil {
						return finish(err)
					}
				}
				hash := sha256.Sum256(message.Payload)
				key := hex.EncodeToString(hash[:])
				if !seen[key] {
					seen[key] = true
					result.DistinctDataFrames++
				}
				if raw, ok := p.Data["bcd"]; ok && string(raw) != "null" {
					if ramp != nil {
						if err = ramp.record(message.ID, raw); err != nil {
							return finish(err)
						}
					}
					var odds struct {
						Full    bool              `json:"f"`
						Markets []json.RawMessage `json:"m"`
						Updates []json.RawMessage `json:"u"`
					}
					if json.Unmarshal(raw, &odds) != nil {
						return finish(errors.New("invalid odds frame"))
					}
					result.OddsFrames++
					if odds.Full {
						result.FullFrames++
					} else {
						result.DeltaFrames++
					}
					result.Markets += len(odds.Markets)
					result.ListingUpdates += len(odds.Updates)
				}
			}
		}
	}
}

type graphQLError struct {
	Message    string            `json:"message"`
	Code       string            `json:"code"`
	Path       []json.RawMessage `json:"path"`
	Extensions struct {
		Code string `json:"code"`
	} `json:"extensions"`
}

func (e graphQLError) field() string {
	if len(e.Path) == 0 {
		return ""
	}
	var field string
	_ = json.Unmarshal(e.Path[0], &field)
	return safeServerText(field)
}

func graphQLDiagnostic(raw json.RawMessage) graphQLError {
	var multiple []graphQLError
	var diagnostic graphQLError
	if json.Unmarshal(raw, &multiple) == nil && len(multiple) > 0 {
		diagnostic = multiple[0]
	} else {
		_ = json.Unmarshal(raw, &diagnostic)
	}
	if diagnostic.Message == "" {
		diagnostic.Message = "server returned an error without a readable message"
	}
	diagnostic.Message = safeServerText(diagnostic.Message)
	diagnostic.Code = safeServerText(diagnostic.Code)
	diagnostic.Extensions.Code = safeServerText(diagnostic.Extensions.Code)
	return diagnostic
}

func safeGraphQLErrors(raw json.RawMessage) string { return graphQLDiagnostic(raw).Message }
