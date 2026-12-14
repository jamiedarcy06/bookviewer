package feeds

// A real, headed Chrome on its own profile, launched with only a DevTools port
// (no --enable-automation, not headless) and placed off-screen; driven over the
// DevTools protocol. Used by the TAB session gate (tab_gate.go).

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"time"

	"github.com/coder/websocket"
)

// ChromePath finds a Chromium browser: BOOKVIEWER_CHROME, then Chrome, then Edge.
func ChromePath() string {
	if p := os.Getenv("BOOKVIEWER_CHROME"); p != "" {
		return p
	}
	candidates := []string{
		filepath.Join(os.Getenv("ProgramFiles"), `Google\Chrome\Application\chrome.exe`),
		filepath.Join(os.Getenv("ProgramFiles(x86)"), `Google\Chrome\Application\chrome.exe`),
		filepath.Join(os.Getenv("LOCALAPPDATA"), `Google\Chrome\Application\chrome.exe`),
		filepath.Join(os.Getenv("ProgramFiles(x86)"), `Microsoft\Edge\Application\msedge.exe`),
		filepath.Join(os.Getenv("ProgramFiles"), `Microsoft\Edge\Application\msedge.exe`),
	}
	for _, p := range candidates {
		if st, err := os.Stat(p); err == nil && !st.IsDir() {
			return p
		}
	}
	return ""
}

// bestbookProfile is the gate's own Chrome profile (Chrome refuses a DevTools
// port on the default one). Kept between runs so cf_clearance makes later
// passes quick.
// chromeRun is a real, headed Chrome on its own profile, driven over its
// DevTools port: the browser target (conn) and its first tab (page).
type chromeRun struct {
	conn, page *cdpConn
	ua         string
	cmd        *exec.Cmd
	exited     chan struct{}
}

// Close closes Chrome (Browser.close, then a kill after 10s).
func (r *chromeRun) Close() {
	if r.page != nil {
		r.page.close()
	}
	if r.conn != nil {
		_, _ = r.conn.call(context.Background(), "Browser.close", nil)
		r.conn.close()
	}
	select {
	case <-r.exited:
	case <-time.After(10 * time.Second):
		_ = r.cmd.Process.Kill()
	}
}

// launchChrome starts Chrome on profile dir with only a DevTools port (no
// --enable-automation, not headless: an ordinary browser), its window
// off-screen, and connects to its first tab. label names the caller in errors.
func launchChrome(ctx context.Context, label, dir, size string) (*chromeRun, error) {
	exe := ChromePath()
	if exe == "" {
		return nil, fmt.Errorf("%s: no Chrome/Edge found (set BOOKVIEWER_CHROME)", label)
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	portFile := filepath.Join(dir, "DevToolsActivePort")
	// A copy left running (a crash mid-pass) would take our launch over and
	// keep its own port: close it first.
	if ws, err := devtoolsURL(portFile); err == nil {
		if conn, err := cdpDial(ctx, ws); err == nil {
			_, _ = conn.call(ctx, "Browser.close", nil)
			conn.close()
			time.Sleep(time.Second)
		}
	}
	_ = os.Remove(portFile)
	// Since ~2026-11-21 14:30 bestbook refuses a browser whose
	// navigator.webdriver is true (app.js: /t?wd=1 hands the token back), and a
	// DevTools port alone makes Chrome report true: AutomationControlled off
	// reports false (bestbook told the user to hide it). With that alone
	// Turnstile still never answered (fresh profile too, live 2026-11-21): the
	// off-screen window counted as occluded and the page was backgrounded, so
	// keep it running as if on screen. Both together passed in ~5s.
	cmd := exec.Command(exe, "--remote-debugging-port=0", "--user-data-dir="+dir,
		"--no-first-run", "--no-default-browser-check",
		"--disable-blink-features=AutomationControlled",
		"--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
		"--disable-background-timer-throttling",
		"--window-size="+size, "--window-position=-32000,-32000", "about:blank")
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("%s: start Chrome: %w", label, err)
	}
	r := &chromeRun{cmd: cmd, exited: make(chan struct{})}
	go func() { _ = cmd.Wait(); close(r.exited) }()
	ok := false
	defer func() {
		if !ok {
			r.Close()
		}
	}()
	var ws string
	for ws == "" {
		var err error
		if ws, err = devtoolsURL(portFile); err == nil {
			break
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-r.exited:
			return nil, fmt.Errorf("%s: Chrome exited before opening DevTools", label)
		case <-time.After(200 * time.Millisecond):
		}
	}
	conn, err := cdpDial(ctx, ws)
	if err != nil {
		return nil, fmt.Errorf("%s: DevTools: %w", label, err)
	}
	r.conn = conn
	var version struct {
		UserAgent string `json:"userAgent"`
	}
	raw, err := conn.call(ctx, "Browser.getVersion", nil)
	if err == nil {
		err = json.Unmarshal(raw, &version)
	}
	if err != nil || version.UserAgent == "" {
		return nil, fmt.Errorf("%s: no user agent: %v", label, err)
	}
	if strings.Contains(version.UserAgent, "Headless") {
		return nil, fmt.Errorf("%s: Chrome is headless (%s)", label, version.UserAgent)
	}
	r.ua = version.UserAgent
	// Pages are opened by navigating this tab over DevTools: launched with the
	// URL on the command line instead, Turnstile never completed (90s, live
	// 2026-11-20) where the same profile passed in ~5s this way.
	raw, err = conn.call(ctx, "Target.getTargets", nil)
	if err != nil {
		return nil, fmt.Errorf("%s: targets: %w", label, err)
	}
	var targets struct {
		TargetInfos []struct {
			TargetID string `json:"targetId"`
			Type     string `json:"type"`
		} `json:"targetInfos"`
	}
	_ = json.Unmarshal(raw, &targets)
	pageID := ""
	for _, t := range targets.TargetInfos {
		if t.Type == "page" && pageID == "" {
			pageID = t.TargetID
		}
	}
	if pageID == "" {
		return nil, fmt.Errorf("%s: Chrome opened no tab", label)
	}
	page, err := cdpDial(ctx, ws[:strings.Index(ws, "/devtools/")]+"/devtools/page/"+pageID)
	if err != nil {
		return nil, fmt.Errorf("%s: tab DevTools: %w", label, err)
	}
	r.page = page
	ok = true
	return r, nil
}

// eval runs a JS expression in the tab (promises awaited) and returns its value.
func (r *chromeRun) eval(ctx context.Context, expr string) (any, error) {
	raw, err := r.page.call(ctx, "Runtime.evaluate", map[string]any{"expression": expr, "returnByValue": true, "awaitPromise": true})
	if err != nil {
		return nil, err
	}
	var ev struct {
		Result struct {
			Value any `json:"value"`
		} `json:"result"`
		ExceptionDetails *struct {
			Text string `json:"text"`
		} `json:"exceptionDetails"`
	}
	if err := json.Unmarshal(raw, &ev); err != nil {
		return nil, err
	}
	if ev.ExceptionDetails != nil {
		return nil, fmt.Errorf("evaluate: %s", ev.ExceptionDetails.Text)
	}
	return ev.Result.Value, nil
}

// devtoolsURL reads Chrome's DevToolsActivePort file: port, then browser path.
func devtoolsURL(portFile string) (string, error) {
	raw, err := os.ReadFile(portFile)
	if err != nil {
		return "", err
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	if len(lines) < 2 {
		return "", fmt.Errorf("DevToolsActivePort incomplete")
	}
	return "ws://127.0.0.1:" + strings.TrimSpace(lines[0]) + strings.TrimSpace(lines[1]), nil
}

// cdpConn is the least of the DevTools protocol: browser-target calls, one at
// a time, events ignored.
type cdpConn struct {
	ws *websocket.Conn
	id atomic.Int64
}

func cdpDial(ctx context.Context, url string) (*cdpConn, error) {
	dctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ws, _, err := websocket.Dial(dctx, url, nil)
	if err != nil {
		return nil, err
	}
	ws.SetReadLimit(16 << 20)
	return &cdpConn{ws: ws}, nil
}

func (c *cdpConn) call(ctx context.Context, method string, params any) (json.RawMessage, error) {
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	id := c.id.Add(1)
	msg := map[string]any{"id": id, "method": method}
	if params != nil {
		msg["params"] = params
	}
	raw, _ := json.Marshal(msg)
	if err := c.ws.Write(ctx, websocket.MessageText, raw); err != nil {
		return nil, err
	}
	for {
		_, data, err := c.ws.Read(ctx)
		if err != nil {
			return nil, err
		}
		var reply struct {
			ID     int64           `json:"id"`
			Result json.RawMessage `json:"result"`
			Error  *struct {
				Message string `json:"message"`
			} `json:"error"`
		}
		if json.Unmarshal(data, &reply) != nil || reply.ID != id {
			continue
		}
		if reply.Error != nil {
			return nil, fmt.Errorf("%s: %s", method, reply.Error.Message)
		}
		return reply.Result, nil
	}
}

func (c *cdpConn) close() { _ = c.ws.Close(websocket.StatusNormalClosure, "") }

// bestSleep waits d, or returns false when ctx ends first.
func bestSleep(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return true
	}
}
