package tunnel

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math/rand"
	"net/http"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/envinit"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/envprobe"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/execops"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/fsops"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/host"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/httpops"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
)

const (
	wsCloseNodeUnauthorized = 4401
	wsCloseNodeReplaced     = 4409
	defaultHeartbeatSeconds = 5
	wsMaxReadBytes          = 12 * 1024 * 1024
	wsWriteWait             = 30 * time.Second
	// envProbeTimeout bounds the whole environment snapshot (three probes,
	// each internally bounded including Playwright retries); slow probes must
	// never block the tunnel's read loop — the report goroutine only shares
	// the write mutex.
	envProbeTimeout = 30 * time.Second
	// envInitTimeout bounds one package install: a 200MB browser package at
	// intranet speeds plus extraction — generous, still bounded.
	envInitTimeout = 30 * time.Minute
)

// ErrUnauthorized indicates the node credential is invalid or revoked (stop reconnecting).
var ErrUnauthorized = errors.New("node credential rejected or revoked by control plane")

// ErrReplaced indicates a newer tunnel for the same credential took over (stop reconnecting
// so two local instances do not keep kicking each other offline, WHTEST-761).
var ErrReplaced = errors.New("node connection replaced by a newer instance")

// ClientConfig configures a persistent WebSocket tunnel client.
type ClientConfig struct {
	ServerURL      string
	NodeToken      string
	DisplayName    string
	Policy         *policy.Policy
	Profile        host.Profile
	Logger         *log.Logger
	OnConnected    func()
	OnStatusChange func(status string, detail string)
	// EnvProber produces the host environment snapshot reported as
	// node.environment right after the handshake and returned by env.probe;
	// nil uses the default read-only host prober (tests inject a fake).
	EnvProber envprobe.Prober
	// EnvDir is the platform-provisioned runtime dir (~/.wharttest-node/env):
	// probes also look here, and env.init installs land under it.
	EnvDir string
	// EnvInit installs platform-dispatched packages (env.init RPC); nil uses
	// the production installer bound to ServerURL + NodeToken (tests inject).
	EnvInit envinit.Installer
}

// Client manages the reverse WebSocket connection, heartbeats, and JSON-RPC execution.
type Client struct {
	wsURL          string
	nodeToken      string
	displayName    string
	policy         *policy.Policy
	profile        host.Profile
	fs             *fsops.Handler
	exec           *execops.Runner
	http           *httpops.Handler
	envProber      envprobe.Prober
	envInit        envinit.Installer
	log            *log.Logger
	onConnected    func()
	onStatusChange func(status string, detail string)

	writeMu sync.Mutex
}

// NewClient constructs a WS tunnel Client validated against cfg.
func NewClient(cfg ClientConfig) (*Client, error) {
	if cfg.Policy == nil {
		return nil, errors.New("policy cannot be nil")
	}
	if strings.TrimSpace(cfg.NodeToken) == "" {
		return nil, errors.New("nodeToken cannot be empty")
	}
	wsURL, err := WSURLFromHTTP(cfg.ServerURL)
	if err != nil {
		return nil, err
	}
	logger := cfg.Logger
	if logger == nil {
		logger = log.Default()
	}
	name := strings.TrimSpace(cfg.DisplayName)
	if name == "" {
		name = cfg.Profile.Hostname
	}
	envDir := strings.TrimSpace(cfg.EnvDir)
	// envDir 空时与探测、env.init 同口径回落默认托管目录，三者必须定位同一份安装。
	if envDir == "" {
		envDir = envprobe.DefaultManagedDir()
	}
	envProber := cfg.EnvProber
	if envProber == nil {
		envProber = envprobe.NewWithManaged(envDir)
	}
	envInit := cfg.EnvInit
	if envInit == nil {
		envInit = envinit.New(cfg.ServerURL, cfg.NodeToken, envDir)
	}
	return &Client{
		wsURL:          wsURL,
		nodeToken:      strings.TrimSpace(cfg.NodeToken),
		displayName:    name,
		policy:         cfg.Policy,
		profile:        cfg.Profile,
		fs:             fsops.New(cfg.Policy),
		exec:           execops.NewWithManagedNode(cfg.Policy, filepath.Join(envDir, "nodejs", "current")),
		http:           httpops.NewHandler(cfg.Policy),
		envProber:      envProber,
		envInit:        envInit,
		log:            logger,
		onConnected:    cfg.OnConnected,
		onStatusChange: cfg.OnStatusChange,
	}, nil
}

func (c *Client) notifyStatus(status string, detail string) {
	if c.onStatusChange != nil {
		c.onStatusChange(status, detail)
	}
}

// Capabilities returns host capabilities matching local guardrails.
func (c *Client) Capabilities() []string {
	if c.policy.CanExecuteShell() {
		return []string{"shell", "fs", "http"}
	}
	return []string{"fs", "http"}
}

// Run maintains the reverse WS tunnel with exponential backoff until ctx is cancelled,
// the control plane rejects/revokes the node credential (ErrUnauthorized), or a newer
// connection for the same credential supersedes this tunnel (ErrReplaced).
func (c *Client) Run(ctx context.Context) error {
	defer c.exec.KillAll()

	backoff := time.Second
	const maxBackoff = 30 * time.Second

	for {
		if ctx.Err() != nil {
			c.notifyStatus("stopped", "")
			return ctx.Err()
		}

		c.notifyStatus("connecting", "")
		wasReady := false
		err := c.connectAndServe(ctx, func() {
			wasReady = true
			backoff = time.Second
			c.notifyStatus("online", "")
			if c.onConnected != nil {
				c.onConnected()
			}
		})

		if ctx.Err() != nil {
			c.notifyStatus("stopped", "")
			return ctx.Err()
		}
		if errors.Is(err, ErrUnauthorized) {
			c.notifyStatus("unauthorized", err.Error())
			return err
		}
		if errors.Is(err, ErrReplaced) {
			c.notifyStatus("replaced", err.Error())
			return err
		}

		detail := ""
		if err != nil {
			detail = err.Error()
			c.log.Printf("[node-tunnel] disconnected (%v); reconnecting in %s...", err, backoff)
		}
		c.notifyStatus("reconnecting", detail)
		if !wasReady {
			backoff = min(backoff*2, maxBackoff)
		} else {
			backoff = time.Second
		}

		jitter := time.Duration(rand.Int63n(int64(backoff/4) + 1))
		timer := time.NewTimer(backoff + jitter)
		select {
		case <-ctx.Done():
			timer.Stop()
			c.notifyStatus("stopped", "")
			return ctx.Err()
		case <-timer.C:
		}
	}
}

func (c *Client) connectAndServe(ctx context.Context, onReady func()) error {
	dialer := websocket.Dialer{
		HandshakeTimeout: 15 * time.Second,
	}
	headers := http.Header{}
	headers.Set("Authorization", "Bearer "+c.nodeToken)

	conn, resp, err := dialer.DialContext(ctx, c.wsURL, headers)
	if err != nil {
		if resp != nil && (resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden) {
			return fmt.Errorf("%w (HTTP %d)", ErrUnauthorized, resp.StatusCode)
		}
		return err
	}
	defer func() {
		c.exec.KillAll()
		_ = conn.Close()
	}()

	conn.SetReadLimit(wsMaxReadBytes)

	helloParams := map[string]any{
		"token":        c.nodeToken,
		"name":         c.displayName,
		"osName":       c.profile.OSName,
		"goos":         c.profile.GOOS,
		"distro":       c.profile.Distro,
		"arch":         c.profile.Arch,
		"shells":       c.profile.Shells,
		"workdir":      c.policy.Workdir,
		"allowedRoots": c.policy.AllowedRoots,
		"readOnly":     c.policy.ReadOnly,
		"capabilities": c.Capabilities(),
	}
	if err := c.writeJSON(conn, OutgoingRequest{
		JSONRPC: "2.0",
		ID:      "hello-1",
		Method:  "node.hello",
		Params:  helloParams,
	}); err != nil {
		return fmt.Errorf("send node.hello: %w", err)
	}

	_ = conn.SetReadDeadline(time.Now().Add(15 * time.Second))
	_, rawAck, err := conn.ReadMessage()
	if err != nil {
		return classifyWSError("read node.hello ack", err)
	}

	var ack IncomingFrame
	if err := json.Unmarshal(rawAck, &ack); err != nil {
		return fmt.Errorf("parse node.hello ack: %w", err)
	}
	if ack.Error != nil {
		if ack.Error.Code == "node_unauthorized" {
			return fmt.Errorf("%w: %s", ErrUnauthorized, ack.Error.Message)
		}
		return fmt.Errorf("handshake rejected (%s): %s", ack.Error.Code, ack.Error.Message)
	}

	hbSeconds := defaultHeartbeatSeconds
	var helloRes struct {
		HeartbeatSeconds int `json:"heartbeatSeconds"`
	}
	if len(ack.Result) > 0 && json.Unmarshal(ack.Result, &helloRes) == nil {
		if helloRes.HeartbeatSeconds >= 1 && helloRes.HeartbeatSeconds <= 60 {
			hbSeconds = helloRes.HeartbeatSeconds
		}
	}
	hbInterval := time.Duration(hbSeconds) * time.Second
	readTimeout := max(45*time.Second, hbInterval*6+10*time.Second)

	_ = conn.SetReadDeadline(time.Now().Add(readTimeout))
	conn.SetPingHandler(func(appData string) error {
		_ = conn.SetReadDeadline(time.Now().Add(readTimeout))
		c.writeMu.Lock()
		defer c.writeMu.Unlock()
		return conn.WriteControl(websocket.PongMessage, []byte(appData), time.Now().Add(wsWriteWait))
	})

	if onReady != nil {
		onReady()
	}

	connCtx, cancelConn := context.WithCancel(ctx)
	defer cancelConn()

	var auxWG sync.WaitGroup
	// Environment snapshot: probe in the background so slow version lookups
	// never delay the tunnel coming online; the report goes out once and a
	// control-plane env.probe RPC can refresh it on demand.
	auxWG.Add(1)
	go func() {
		defer auxWG.Done()
		probeCtx, cancelProbe := context.WithTimeout(connCtx, envProbeTimeout)
		defer cancelProbe()
		report := c.envProber.Probe(probeCtx)
		if err := c.writeJSON(conn, OutgoingRequest{
			JSONRPC: "2.0",
			ID:      "env-1",
			Method:  "node.environment",
			Params:  report,
		}); err != nil {
			c.log.Printf("[node-tunnel] send node.environment: %v", err)
		}
	}()
	// Unblock ReadMessage cleanly when ctx is cancelled.
	auxWG.Add(1)
	go func() {
		defer auxWG.Done()
		<-connCtx.Done()
		c.writeMu.Lock()
		_ = conn.WriteControl(
			websocket.CloseMessage,
			websocket.FormatCloseMessage(websocket.CloseNormalClosure, "shutdown"),
			time.Now().Add(2*time.Second),
		)
		c.writeMu.Unlock()
		_ = conn.Close()
	}()

	// Periodic heartbeat keeps connection liveness & updates lastSeenAt.
	auxWG.Add(1)
	go func() {
		defer auxWG.Done()
		ticker := time.NewTicker(hbInterval)
		defer ticker.Stop()
		seq := 0
		for {
			select {
			case <-connCtx.Done():
				return
			case <-ticker.C:
				seq++
				err := c.writeJSON(conn, OutgoingRequest{
					JSONRPC: "2.0",
					ID:      fmt.Sprintf("hb-%d", seq),
					Method:  "node.heartbeat",
					Params: map[string]any{
						"activeExecIds": c.exec.ActiveExecIDs(),
					},
				})
				if err != nil {
					cancelConn()
					return
				}
			}
		}
	}()

	var rpcWG sync.WaitGroup
	defer func() {
		cancelConn()
		rpcWG.Wait()
		auxWG.Wait()
	}()

	for {
		_, raw, err := conn.ReadMessage()
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return classifyWSError("ws read", err)
		}
		_ = conn.SetReadDeadline(time.Now().Add(readTimeout))

		var frame IncomingFrame
		if err := json.Unmarshal(raw, &frame); err != nil {
			continue
		}
		if strings.TrimSpace(frame.Method) == "" {
			continue
		}

		rpcWG.Add(1)
		go func(f IncomingFrame) {
			defer rpcWG.Done()
			res, dispatchErr := c.DispatchRPC(connCtx, fmt.Sprint(f.ID), f.Method, f.Params)
			if f.ID == nil {
				return
			}
			respMsg := OutgoingResponse{
				JSONRPC: "2.0",
				ID:      f.ID,
			}
			if dispatchErr != nil {
				code := "node_exec_error"
				msg := dispatchErr.Error()
				var pe *policy.PolicyError
				var he *httpops.RequestError
				if errors.As(dispatchErr, &pe) {
					code = "node_policy_denied"
				} else if errors.As(dispatchErr, &he) {
					code = he.Code
					msg = he.Message
				}
				respMsg.Error = &RPCError{
					Code:    code,
					Message: msg,
				}
			} else {
				respMsg.Result = res
			}
			if werr := c.writeJSON(conn, respMsg); werr != nil {
				cancelConn()
			}
		}(frame)
	}
}

func (c *Client) writeJSON(conn *websocket.Conn, payload any) error {
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	_ = conn.SetWriteDeadline(time.Now().Add(wsWriteWait))
	return conn.WriteJSON(payload)
}

// DispatchRPC executes one incoming JSON-RPC 2.0 method against local FS/exec handlers.
func (c *Client) DispatchRPC(ctx context.Context, rpcID string, method string, rawParams json.RawMessage) (any, error) {
	switch method {
	case "fs.getcwd":
		return c.fs.GetCwd(), nil
	case "fs.expanduser":
		var p struct {
			Path string `json:"path"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		return c.fs.ExpandUser(p.Path)
	case "fs.stat":
		var p struct {
			Path string `json:"path"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		return c.fs.Stat(p.Path)
	case "fs.list":
		var p struct {
			Path      string `json:"path"`
			Recursive bool   `json:"recursive"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		return c.fs.List(p.Path, p.Recursive)
	case "fs.read":
		var p struct {
			Path string `json:"path"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		return c.fs.Read(p.Path)
	case "fs.write":
		// mode is optional (WHTEST-1407 goal files need owner-only): accepted values are the
		// strings "0600"/"0644" or their numeric 384/420 forms; absent/null falls back to the
		// legacy 0644 behavior, anything else is rejected fail-closed by fsops.Handler.Write —
		// a typoed mode must never widen the file's permissions.
		var p struct {
			Path       string          `json:"path"`
			ContentB64 string          `json:"contentB64"`
			Mode       json.RawMessage `json:"mode"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		mode, err := decodeWriteMode(p.Mode)
		if err != nil {
			return nil, err
		}
		return c.fs.Write(p.Path, p.ContentB64, mode)
	case "fs.delete":
		var p struct {
			Path string `json:"path"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		return c.fs.Delete(p.Path)
	case "exec.run":
		var p struct {
			ExecID    string   `json:"execId"`
			Command   []string `json:"command"`
			Cwd       string   `json:"cwd"`
			TimeoutMs int      `json:"timeoutMs"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		execID := strings.TrimSpace(p.ExecID)
		if execID == "" {
			execID = rpcID
		}
		return c.exec.Run(ctx, execID, execops.ExecParams{
			Command:   p.Command,
			Cwd:       p.Cwd,
			TimeoutMs: p.TimeoutMs,
		})
	case "exec.kill":
		var p struct {
			ExecID string `json:"execId"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		ok := c.exec.Kill(strings.TrimSpace(p.ExecID))
		return map[string]any{"ok": ok, "execId": strings.TrimSpace(p.ExecID)}, nil
	case "http.request":
		var p httpops.RequestParams
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		return c.http.Do(ctx, p)
	case "env.probe":
		// Read-only telemetry, deliberately outside the exec policy: it runs
		// --version style commands owned by the node itself, never argv from
		// the control plane, and never mutates anything.
		probeCtx, cancelProbe := context.WithTimeout(ctx, envProbeTimeout)
		defer cancelProbe()
		return c.envProber.Probe(probeCtx), nil
	case "env.init":
		// 平台只派「装哪个组件、用哪个包」；下载校验解包安装全部是节点本地逻辑
		//（origin 校验 + sha256 + 防穿越解包 + 固定托管布局），不接受任何控制面代码。
		var p struct {
			Component   string `json:"component"`
			Version     string `json:"version"`
			PackagePath string `json:"packagePath"`
			SHA256      string `json:"sha256"`
			SizeBytes   int64  `json:"sizeBytes"`
		}
		if err := decodeParams(rawParams, &p); err != nil {
			return nil, err
		}
		initCtx, cancelInit := context.WithTimeout(ctx, envInitTimeout)
		defer cancelInit()
		return c.envInit.Install(initCtx, envinit.Params{
			Component:   p.Component,
			Version:     p.Version,
			PackagePath: p.PackagePath,
			SHA256:      p.SHA256,
			SizeBytes:   p.SizeBytes,
		}), nil
	default:
		return nil, fmt.Errorf("unsupported RPC method %q", method)
	}
}

func decodeParams(raw json.RawMessage, dst any) error {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" || trimmed == "null" {
		return nil
	}
	return json.Unmarshal(raw, dst)
}

// decodeWriteMode normalizes the optional fs.write mode JSON value into the string accepted by
// fsops.Handler.Write: JSON strings pass through verbatim, JSON numbers are stringified (so
// 384/420 reach the 0600/0644 forms), absent/null means the legacy default. Any other shape
// (bool/array/object) is rejected fail-closed with a readable policy error instead of letting
// a garbled mode silently widen the file's permissions.
func decodeWriteMode(raw json.RawMessage) (string, error) {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" || trimmed == "null" {
		return "", nil
	}
	var text string
	if err := json.Unmarshal(raw, &text); err == nil {
		return text, nil
	}
	var number json.Number
	if err := json.Unmarshal(raw, &number); err == nil {
		return number.String(), nil
	}
	return "", &policy.PolicyError{
		Message: "fs.write mode 仅接受 0600/0644（或数值形式 384/420）",
	}
}

func classifyWSError(op string, err error) error {
	var closeErr *websocket.CloseError
	if errors.As(err, &closeErr) {
		switch closeErr.Code {
		case wsCloseNodeUnauthorized:
			return fmt.Errorf("%w (%d: %s)", ErrUnauthorized, closeErr.Code, closeErr.Text)
		case wsCloseNodeReplaced:
			return fmt.Errorf("%w (%d: %s)", ErrReplaced, closeErr.Code, closeErr.Text)
		}
	}
	return fmt.Errorf("%s: %w", op, err)
}
