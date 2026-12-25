// Package webui hosts the loopback-only embedded configuration UI and node runtime manager.
package webui

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/host"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/state"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/tunnel"
)

const maxLogLines = 200

// LogRing captures recent log lines in memory while optionally mirroring to stderr.
type LogRing struct {
	mu      sync.Mutex
	lines   []string
	partial bytes.Buffer
	tee     io.Writer
}

// NewLogRing builds a LogRing with bounded history.
func NewLogRing(tee io.Writer) *LogRing {
	return &LogRing{tee: tee}
}

func (l *LogRing) Write(p []byte) (int, error) {
	l.mu.Lock()
	if l.tee != nil {
		_, _ = l.tee.Write(p)
	}
	for _, b := range p {
		if b == '\n' {
			l.appendLineLocked(strings.TrimRight(l.partial.String(), "\r"))
			l.partial.Reset()
		} else {
			_ = l.partial.WriteByte(b)
		}
	}
	l.mu.Unlock()
	return len(p), nil
}

func (l *LogRing) appendLineLocked(line string) {
	if line == "" {
		return
	}
	l.lines = append(l.lines, line)
	if len(l.lines) > maxLogLines {
		drop := len(l.lines) - maxLogLines
		l.lines = append([]string(nil), l.lines[drop:]...)
	}
}

// Lines returns a chronological snapshot of captured log lines.
func (l *LogRing) Lines() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	out := make([]string, len(l.lines), len(l.lines)+1)
	copy(out, l.lines)
	if l.partial.Len() > 0 {
		out = append(out, strings.TrimRight(l.partial.String(), "\r"))
	}
	return out
}

// ConnectRequest carries configuration submitted from the local Web UI.
type ConnectRequest struct {
	Server            string   `json:"server"`
	RegistrationToken string   `json:"registrationToken"`
	Name              string   `json:"name"`
	AllowedRoots      []string `json:"allowedRoots"`
	Workdir           string   `json:"workdir"`
	ReadOnly          bool     `json:"readOnly"`
	AllowShell        bool     `json:"allowShell"`
}

// StatusSnapshot exposes non-secret node state & policy to the authenticated local UI.
type StatusSnapshot struct {
	Status                string   `json:"status"`
	StatusDetail          string   `json:"statusDetail"`
	Server                string   `json:"server"`
	NodeID                string   `json:"nodeId"`
	Name                  string   `json:"name"`
	HasSavedCredential    bool     `json:"hasSavedCredential"`
	OSName                string   `json:"osName"`
	Distro                string   `json:"distro"`
	Arch                  string   `json:"arch"`
	AllowedRoots          []string `json:"allowedRoots"`
	Workdir               string   `json:"workdir"`
	ReadOnly              bool     `json:"readOnly"`
	AllowShell            bool     `json:"allowShell"`
	MaxExecTimeoutSeconds int      `json:"maxExecTimeoutSeconds"`
	StateFile             string   `json:"stateFile"`
	PolicyFile            string   `json:"policyFile"`
	Logs                  []string `json:"logs"`
}

// Manager coordinates persisted state, policy YAML, and the active tunnel client.
type Manager struct {
	appCtx     context.Context
	stateFile  string
	policyFile string
	profile    host.Profile
	logs       *LogRing
	logger     *log.Logger

	opMu sync.Mutex // serializes Connect / Disconnect / ResetCredential / Shutdown
	mu   sync.Mutex // guards state fields briefly; never held while waiting on goroutines

	status       string
	statusDetail string
	saved        state.NodeState
	hasSaved     bool
	pol          *policy.Policy
	activeCancel context.CancelFunc
	activeDone   chan struct{}
}

// NewManager initializes a Manager loading any existing stateFile / policyFile from disk.
func NewManager(
	appCtx context.Context,
	stateFile string,
	policyFile string,
	tee io.Writer,
) (*Manager, error) {
	if strings.TrimSpace(stateFile) == "" {
		stateFile = state.DefaultStatePath()
	}
	if strings.TrimSpace(policyFile) == "" {
		policyFile = policy.DefaultPolicyPath(stateFile)
	}

	ring := NewLogRing(tee)
	logger := log.New(ring, "", log.LstdFlags)

	var (
		pol *policy.Policy
		err error
	)
	if _, statErr := os.Stat(policyFile); statErr == nil {
		pol, err = policy.LoadFromFile(policyFile)
		if err != nil {
			logger.Printf("[node-ui] failed to load %s (%v), falling back to safe defaults", policyFile, err)
			pol = nil
		}
	}
	if pol == nil {
		pol, err = policy.New(policy.Config{})
		if err != nil {
			return nil, fmt.Errorf("init default policy: %w", err)
		}
	}

	m := &Manager{
		appCtx:     appCtx,
		stateFile:  stateFile,
		policyFile: policyFile,
		profile:    host.Detect(),
		logs:       ring,
		logger:     logger,
		status:     "unconfigured",
		pol:        pol,
	}

	if _, statErr := os.Stat(stateFile); statErr == nil {
		loaded, err := state.Load(stateFile)
		if err != nil {
			logger.Printf("[node-ui] ignoring unreadable state %s: %v", stateFile, err)
		} else {
			m.saved = loaded
			m.hasSaved = true
			m.status = "stopped"
		}
	}

	return m, nil
}

// Logger exposes the tee logger bound to the UI log ring.
func (m *Manager) Logger() *log.Logger {
	return m.logger
}

// AutoStartIfConfigured immediately starts the tunnel when a saved credential already exists.
func (m *Manager) AutoStartIfConfigured() error {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	m.mu.Lock()
	hasSaved := m.hasSaved
	saved := m.saved
	pol := m.pol
	m.mu.Unlock()

	if !hasSaved || saved.NodeToken == "" {
		return nil
	}
	if saved.Server == "" {
		saved.Server = "http://127.0.0.1:8080"
	}
	return m.startTunnelLocked(saved, pol)
}

// Connect saves policy, optionally registers a new token, persists state, and connects the tunnel.
func (m *Manager) Connect(req ConnectRequest) error {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	serverURL := strings.TrimRight(strings.TrimSpace(req.Server), "/")
	if serverURL == "" {
		serverURL = "http://127.0.0.1:8080"
	}
	if _, err := tunnel.WSURLFromHTTP(serverURL); err != nil {
		return fmt.Errorf("控制面地址无效：%w", err)
	}

	roots := make([]string, 0, len(req.AllowedRoots))
	for _, r := range req.AllowedRoots {
		if t := strings.TrimSpace(r); t != "" {
			roots = append(roots, t)
		}
	}
	if len(roots) == 0 {
		return errors.New("请至少配置一个允许访问的工作目录（allowedRoots）")
	}

	m.mu.Lock()
	prevPol := m.pol
	prevSaved := m.saved
	prevHasSaved := m.hasSaved
	m.mu.Unlock()

	allowShell := req.AllowShell
	cfg := policy.Config{
		AllowedRoots:          roots,
		Workdir:               strings.TrimSpace(req.Workdir),
		ReadOnly:              req.ReadOnly,
		AllowShell:            &allowShell,
		CommandDenylist:       append([]string(nil), prevPol.CommandDenylist...),
		EnvAllowlist:          append([]string(nil), prevPol.EnvAllowlist...),
		MaxExecTimeoutSeconds: prevPol.MaxExecTimeoutSeconds,
		MaxOutputBytes:        prevPol.MaxOutputBytes,
		MaxFileBytes:          prevPol.MaxFileBytes,
	}
	newPol, err := policy.New(cfg)
	if err != nil {
		return fmt.Errorf("目录策略校验失败：%w", err)
	}

	regToken := strings.TrimSpace(req.RegistrationToken)
	cliName := strings.TrimSpace(req.Name)

	var nextState state.NodeState
	if regToken != "" {
		regCtx, cancelReg := context.WithTimeout(m.appCtx, 20*time.Second)
		reg, regErr := tunnel.Register(regCtx, serverURL, regToken, cliName, m.profile)
		cancelReg()
		if regErr != nil {
			return regErr
		}
		effName := resolveDisplayName(cliName, reg.Name, reg.NodeID, m.profile.Hostname)
		nextState = state.NodeState{
			Server:       serverURL,
			NodeID:       reg.NodeID,
			NodeToken:    reg.NodeToken,
			TenantID:     reg.TenantID,
			ProjectID:    reg.ProjectID,
			Name:         effName,
			RegisteredAt: time.Now().UTC().Format(time.RFC3339),
		}
		m.logger.Printf("[node-ui] registered nodeId=%s name=%s", nextState.NodeID, nextState.Name)
	} else {
		if !prevHasSaved || prevSaved.NodeToken == "" {
			return errors.New("首次连接请填写一次性注册令牌（来自平台「执行节点 → 接入节点」）")
		}
		nextState = prevSaved
		nextState.Server = serverURL
		if cliName != "" {
			nextState.Name = cliName
		} else if nextState.Name == "" || nextState.Name == nextState.NodeID {
			nextState.Name = m.profile.Hostname
		}
	}

	if err := newPol.SaveToFile(m.policyFile); err != nil {
		return fmt.Errorf("保存本地策略失败：%w", err)
	}
	if err := state.Save(m.stateFile, nextState); err != nil {
		return fmt.Errorf("保存节点凭据失败：%w", err)
	}

	m.stopActiveTunnel()

	m.mu.Lock()
	m.pol = newPol
	m.saved = nextState
	m.hasSaved = true
	m.mu.Unlock()

	return m.startTunnelLocked(nextState, newPol)
}

// Disconnect stops any active WS tunnel while preserving saved credentials and policy on disk.
func (m *Manager) Disconnect() {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	m.stopActiveTunnel()
	m.mu.Lock()
	if m.hasSaved {
		m.status = "stopped"
	} else {
		m.status = "unconfigured"
	}
	m.statusDetail = ""
	m.mu.Unlock()
	m.logger.Println("[node-ui] disconnected by user.")
}

// ResetCredential disconnects the tunnel and deletes the persisted credential state file.
func (m *Manager) ResetCredential() error {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	m.stopActiveTunnel()
	if err := state.Remove(m.stateFile); err != nil {
		return err
	}

	m.mu.Lock()
	m.saved = state.NodeState{}
	m.hasSaved = false
	m.status = "unconfigured"
	m.statusDetail = ""
	m.mu.Unlock()

	m.logger.Printf("[node-ui] cleared saved credential at %s", m.stateFile)
	return nil
}

// Shutdown stops any running tunnel when the process exits.
func (m *Manager) Shutdown() {
	m.opMu.Lock()
	defer m.opMu.Unlock()
	m.stopActiveTunnel()
}

// Status returns a sanitized snapshot safe to serialize to the local Web UI.
func (m *Manager) Status() StatusSnapshot {
	m.mu.Lock()
	defer m.mu.Unlock()

	roots := append([]string(nil), m.pol.AllowedRoots...)
	server := m.saved.Server
	if server == "" {
		server = "http://127.0.0.1:8080"
	}
	return StatusSnapshot{
		Status:                m.status,
		StatusDetail:          m.statusDetail,
		Server:                server,
		NodeID:                m.saved.NodeID,
		Name:                  m.saved.Name,
		HasSavedCredential:    m.hasSaved,
		OSName:                m.profile.OSName,
		Distro:                m.profile.Distro,
		Arch:                  m.profile.Arch,
		AllowedRoots:          roots,
		Workdir:               m.pol.Workdir,
		ReadOnly:              m.pol.ReadOnly,
		AllowShell:            m.pol.AllowShell,
		MaxExecTimeoutSeconds: m.pol.MaxExecTimeoutSeconds,
		StateFile:             m.stateFile,
		PolicyFile:            m.policyFile,
		Logs:                  m.logs.Lines(),
	}
}

func (m *Manager) stopActiveTunnel() {
	m.mu.Lock()
	cancel := m.activeCancel
	done := m.activeDone
	m.activeCancel = nil
	m.activeDone = nil
	m.mu.Unlock()

	if cancel != nil {
		cancel()
	}
	if done != nil {
		<-done
	}
}

func (m *Manager) startTunnelLocked(st state.NodeState, pol *policy.Policy) error {
	m.stopActiveTunnel()

	tunCtx, cancel := context.WithCancel(m.appCtx)
	done := make(chan struct{})

	client, err := tunnel.NewClient(tunnel.ClientConfig{
		ServerURL:   st.Server,
		NodeToken:   st.NodeToken,
		DisplayName: st.Name,
		Policy:      pol,
		Profile:     m.profile,
		Logger:      m.logger,
		OnConnected: func() {
			m.logger.Printf(
				"[node-agent] connected to %s | nodeId=%s roots=%v",
				st.Server,
				st.NodeID,
				pol.AllowedRoots,
			)
		},
		OnStatusChange: func(status string, detail string) {
			m.mu.Lock()
			// Only update status if this tunnel instance is still the active one.
			if m.activeDone == done {
				m.status = status
				m.statusDetail = detail
			}
			m.mu.Unlock()
		},
	})
	if err != nil {
		cancel()
		close(done)
		return err
	}

	m.mu.Lock()
	m.activeCancel = cancel
	m.activeDone = done
	m.status = "connecting"
	m.statusDetail = ""
	m.mu.Unlock()

	go func() {
		defer close(done)
		err := client.Run(tunCtx)
		if err != nil && !errors.Is(err, context.Canceled) {
			m.logger.Printf("[node-agent] tunnel exited: %v", err)
		}
	}()

	return nil
}

func resolveDisplayName(cliName, serverName, nodeID, hostname string) string {
	if clean := strings.TrimSpace(cliName); clean != "" {
		return clean
	}
	if clean := strings.TrimSpace(serverName); clean != "" && clean != strings.TrimSpace(nodeID) {
		return clean
	}
	return hostname
}
