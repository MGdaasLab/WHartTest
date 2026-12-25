// Package envprobe reports the node host's browser-execution readiness as a
// small structured snapshot: Node.js runtime, Playwright CLI, and one usable
// browser (system installation first, then the Playwright-managed cache).
//
// Probing is read-only telemetry (--version style commands and path checks);
// it never installs or mutates anything, so it runs regardless of the exec
// policy: the control plane only renders this snapshot, and a missing entry
// is a status hint, never an automatic installer trigger.
package envprobe

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

// Component names are a closed set agreed with the control plane; unknown
// names are dropped server-side, so adding one is a two-sided change.
const (
	ComponentNodejs     = "nodejs"
	ComponentPlaywright = "playwright"
	ComponentBrowser    = "browser"
)

// Probe result vocabulary. Status is always ok/missing; Kind is only set on
// the browser component.
const (
	StatusOK      = "ok"
	StatusMissing = "missing"

	KindChrome            = "chrome"
	KindEdge              = "edge"
	KindChromium          = "chromium"
	KindPlaywrightBrowser = "playwright-chromium"
)

const (
	// perCommandTimeout bounds one --version invocation: cold binary cache
	// misses under AV scanning can take seconds on Windows.
	perCommandTimeout = 9 * time.Second
	maxOutputBytes    = 4 * 1024
	// A present Playwright executable can still fail its first --version on a
	// cold Windows boot (AV scan / warm-up); retry a bounded number of times
	// with a short pause, each attempt carries its own timeout.
	playwrightProbeAttempts = 2
	playwrightRetryBackoff  = 500 * time.Millisecond
)

// Component is one probed piece of the environment.
type Component struct {
	Name    string `json:"name"`
	Status  string `json:"status"`
	Version string `json:"version,omitempty"`
	Path    string `json:"path,omitempty"`
	Kind    string `json:"kind,omitempty"`
}

// Report is the full snapshot sent as `node.environment` (after handshake)
// and returned by the `env.probe` RPC.
type Report struct {
	Components []Component `json:"components"`
	ProbedAt   string      `json:"probedAt"`
}

// Prober produces environment snapshots; injected into the tunnel client so
// tests (and later the managed-runtime directory from the provisioning slice)
// can replace machine probing without touching the protocol.
type Prober interface {
	Probe(ctx context.Context) Report
}

type prober struct {
	lookPath   func(name string) (string, error)
	runCmd     func(ctx context.Context, exe string, args ...string) (string, error)
	fileExists func(path string) bool
	readDir    func(path string) ([]os.DirEntry, error)
	cacheDir   func() (string, error)
	now        func() time.Time
	// managedDir is the platform-provisioned runtime dir (~/.wharttest-node/env);
	// empty disables managed lookups (tests).
	managedDir string
	// retryBackoff pauses between Playwright version attempts (zero disables
	// the wait for tests).
	retryBackoff time.Duration
}

// New returns the default host prober (managed dir = ~/.wharttest-node/env).
func New() Prober {
	return newProber(DefaultManagedDir())
}

// NewWithoutManaged probes PATH / system locations only (tests).
func NewWithoutManaged() Prober {
	return newProber("")
}

// NewWithManaged probes the given platform-provisioned dir in addition to PATH.
func NewWithManaged(dir string) Prober {
	return newProber(dir)
}

func newProber(managedDir string) *prober {
	return &prober{
		lookPath:     exec.LookPath,
		runCmd:       runCommand,
		fileExists:   isExecutableFile,
		readDir:      os.ReadDir,
		cacheDir:     playwrightCacheDir,
		now:          time.Now,
		managedDir:   managedDir,
		retryBackoff: playwrightRetryBackoff,
	}
}

// DefaultManagedDir is the platform-provisioned runtime root, next to the node
// state file: ~/.wharttest-node/env (user-level, no admin rights needed).
func DefaultManagedDir() string {
	home, err := os.UserHomeDir()
	if err != nil || strings.TrimSpace(home) == "" {
		return filepath.Join(".wharttest-node-env")
	}
	return filepath.Join(home, ".wharttest-node", "env")
}

// Probe runs every component probe sequentially; each command is bounded by
// perCommandTimeout so one hung tool cannot stall the whole report.
func (p *prober) Probe(ctx context.Context) Report {
	return Report{
		Components: []Component{
			p.probeNodejs(ctx),
			p.probePlaywright(ctx),
			p.probeBrowser(ctx),
		},
		ProbedAt: p.now().UTC().Format(time.RFC3339),
	}
}

func (p *prober) probeNodejs(ctx context.Context) Component {
	exe, err := p.lookPath("node")
	if err == nil {
		if version, verr := p.runCmd(ctx, exe, "--version"); verr == nil && version != "" {
			return Component{Name: ComponentNodejs, Status: StatusOK, Version: version, Path: exe}
		}
	}
	// 平台托管目录（env.init 装的运行时不在 PATH 上，探测按固定布局找）。
	if p.managedDir != "" {
		managed := filepath.Join(p.managedDir, "nodejs", "current", managedNodeExe(runtime.GOOS))
		if p.fileExists(managed) {
			if version, verr := p.runCmd(ctx, managed, "--version"); verr == nil && version != "" {
				return Component{Name: ComponentNodejs, Status: StatusOK, Version: version, Path: managed}
			}
		}
	}
	// 二进制在但跑不起来按缺失处理：状态页要反映的是「能不能用」，不是「存不存在」。
	return missingComponent(ComponentNodejs)
}

func (p *prober) probePlaywright(ctx context.Context) Component {
	// Only retry commands for an executable we actually located: a missing
	// component must stay a quick path check, never a retry loop.
	exe, err := p.lookPath("playwright")
	if err == nil {
		if version, ok := p.playwrightVersion(ctx, exe); ok {
			return Component{Name: ComponentPlaywright, Status: StatusOK, Version: version, Path: exe}
		}
	}
	if p.managedDir != "" {
		managed := filepath.Join(p.managedDir, "playwright", "current", managedPlaywrightShim(runtime.GOOS))
		if p.fileExists(managed) {
			if version, ok := p.playwrightVersion(ctx, managed); ok {
				return Component{Name: ComponentPlaywright, Status: StatusOK, Version: version, Path: managed}
			}
		}
	}
	return missingComponent(ComponentPlaywright)
}

// playwrightVersion runs --version with a small bounded retry. Each attempt
// is bounded by perCommandTimeout inside runCommand; the parent context still
// caps the whole probe.
func (p *prober) playwrightVersion(ctx context.Context, exe string) (string, bool) {
	for attempt := 1; attempt <= playwrightProbeAttempts; attempt++ {
		version, err := p.runCmd(ctx, exe, "--version")
		if err == nil && version != "" {
			return version, true
		}
		if attempt >= playwrightProbeAttempts || !p.waitProbeRetry(ctx) {
			break
		}
	}
	return "", false
}

func (p *prober) waitProbeRetry(ctx context.Context) bool {
	if ctx.Err() != nil {
		return false
	}
	if p.retryBackoff <= 0 {
		return true
	}
	timer := time.NewTimer(p.retryBackoff)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

func missingComponent(name string) Component {
	return Component{Name: name, Status: StatusMissing}
}

func isExecutableFile(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir()
}

// runCommand executes one fixed-argv probe command. npm-style shims
// (.cmd/.bat) on Windows cannot start directly and go through `cmd /c`;
// argv here is always code-controlled literals, never user input.
func runCommand(ctx context.Context, exe string, args ...string) (string, error) {
	return runCommandEnv(ctx, nil, exe, args...)
}

// runCommandEnv runs one fixed-argv command; env nil inherits the process
// environment, non-nil replaces it wholesale.
func runCommandEnv(ctx context.Context, env []string, exe string, args ...string) (string, error) {
	exe, args = wrapWindowsShim(exe, args)
	cmdCtx, cancel := context.WithTimeout(ctx, perCommandTimeout)
	defer cancel()
	cmd := exec.CommandContext(cmdCtx, exe, args...)
	if env != nil {
		cmd.Env = env
	}
	out, err := cmd.Output()
	if err != nil {
		return "", err
	}
	text := strings.TrimSpace(string(out))
	if len(text) > maxOutputBytes {
		text = text[:maxOutputBytes]
	}
	return text, nil
}

// wrapWindowsShim routes .cmd/.bat shims through cmd /c (Go cannot exec them
// directly); a no-op on Unix-style executables.
func wrapWindowsShim(exe string, args []string) (string, []string) {
	ext := strings.ToLower(filepath.Ext(exe))
	if ext != ".cmd" && ext != ".bat" {
		return exe, args
	}
	wrapped := make([]string, 0, len(args)+2)
	wrapped = append(wrapped, "/c", exe)
	wrapped = append(wrapped, args...)
	return "cmd", wrapped
}

// RunProbeCommand executes one fixed-argv version probe and returns trimmed
// stdout; shared with envinit's post-install verification (argv is always
// code-controlled, never user or control-plane input).
func RunProbeCommand(ctx context.Context, exe string, args ...string) (string, error) {
	return runCommand(ctx, exe, args...)
}

// RunProbeCommandWithEnv is RunProbeCommand with an explicit child environment
// (envinit passes PATH including the managed Node dir so playwright's shim can
// resolve bare `node` on hosts without a system runtime).
func RunProbeCommandWithEnv(ctx context.Context, env []string, exe string, args ...string) (string, error) {
	return runCommandEnv(ctx, env, exe, args...)
}

// managedNodeExe / managedPlaywrightShim: fixed layouts under the platform
// provisioned dir (<managed>/nodejs/current, <managed>/playwright/current).
func managedNodeExe(goos string) string {
	if goos == "windows" {
		return "node.exe"
	}
	return "node"
}

func managedPlaywrightShim(goos string) string {
	if goos == "windows" {
		return "playwright.cmd"
	}
	return "playwright"
}
