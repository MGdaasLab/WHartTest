// Package execops executes allowlisted commands under local guardrails and manages process trees.
package execops

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
)

// ExecParams specifies arguments for JSON-RPC exec.run.
type ExecParams struct {
	Command   []string
	Cwd       string
	TimeoutMs int
}

// ExecResult matches WHartTest node exec.run result payload.
type ExecResult struct {
	ExitCode   int    `json:"exitCode"`
	TimedOut   bool   `json:"timedOut"`
	DurationMs int64  `json:"durationMs"`
	StdoutB64  string `json:"stdoutB64"`
	StderrB64  string `json:"stderrB64"`
}

// Runner coordinates guarded subprocess execution and process-tree cancellation.
type Runner struct {
	policy *policy.Policy
	// managedNodeDir is the platform-provisioned Node dir (<env>/nodejs/current,
	// from env.init). Empty disables managed resolution: bare "node" then only
	// resolves via the host PATH as before (tests, unprovisioned hosts).
	managedNodeDir string

	mu     sync.Mutex
	active map[string]context.CancelFunc
}

// New constructs a Runner backed by p, without managed-node resolution.
func New(p *policy.Policy) *Runner {
	return &Runner{
		policy: p,
		active: make(map[string]context.CancelFunc),
	}
}

// NewWithManagedNode constructs a Runner that, in addition to the host PATH,
// resolves bare "node" from the provisioned dir and prepends that dir to the
// child's PATH. The managed binary only takes over when it actually exists, so
// a half-provisioned dir never shadows a working system install.
func NewWithManagedNode(p *policy.Policy, managedNodeDir string) *Runner {
	r := New(p)
	r.managedNodeDir = strings.TrimSpace(managedNodeDir)
	return r
}

// ManagedNodeDir returns the provisioned Node dir used for bare-node
// resolution ("" when disabled).
func (r *Runner) ManagedNodeDir() string {
	return r.managedNodeDir
}

// managedNodeBinaryName is the provisioned Node executable name per GOOS.
func managedNodeBinaryName(goos string) string {
	if goos == "windows" {
		return "node.exe"
	}
	return "node"
}

// resolveManagedCommand maps a bare managed-binary command name onto the
// provisioned executable. Anything else (other names, path-qualified commands,
// missing binary) passes through unchanged so system resolution keeps working.
func (r *Runner) resolveManagedCommand(name string, stat func(string) (os.FileInfo, error), goos string) string {
	if r.managedNodeDir == "" || strings.ContainsAny(name, `\/`) {
		return ""
	}
	// 命令名匹配裸名或带扩展名（"node" / "node.exe"）：Windows 上用户敲的是裸名，
	// 系统解析靠 PATHEXT 补 .exe，托管解析必须对两种写法都认。
	binary := managedNodeBinaryName(goos)
	if !strings.EqualFold(name, binary) && !strings.EqualFold(name, strings.TrimSuffix(binary, ".exe")) {
		return ""
	}
	exe := filepath.Join(r.managedNodeDir, binary)
	if info, err := stat(exe); err != nil || info.IsDir() {
		return ""
	}
	return exe
}

// prependManagedPath puts the provisioned Node dir first on the child's PATH
// (after the policy env filter) so the script's own child processes (npx,
// node-gyp, .bin shims) resolve the provisioned runtime too. A dir that does
// not exist on disk is skipped: unprovisioned hosts keep their exact prior env.
func (r *Runner) prependManagedPath(environ []string, stat func(string) (os.FileInfo, error)) []string {
	if r.managedNodeDir == "" {
		return environ
	}
	if info, err := stat(r.managedNodeDir); err != nil || !info.IsDir() {
		return environ
	}
	out := make([]string, 0, len(environ)+1)
	patched := false
	for _, entry := range environ {
		key, value, ok := strings.Cut(entry, "=")
		// On Unix "path" is a different variable than "PATH"; only rewrite the
		// exact name there (Windows env names are case-insensitive).
		isPath := key == "PATH"
		if runtime.GOOS == "windows" {
			isPath = strings.EqualFold(key, "PATH")
		}
		if ok && isPath {
			entry = "PATH=" + r.managedNodeDir + string(os.PathListSeparator) + value
			patched = true
		}
		out = append(out, entry)
	}
	if !patched {
		out = append(out, "PATH="+r.managedNodeDir)
	}
	return out
}

// ActiveExecIDs snapshots currently running exec IDs for heartbeats.
func (r *Runner) ActiveExecIDs() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.active) == 0 {
		return nil
	}
	ids := make([]string, 0, len(r.active))
	for id := range r.active {
		ids = append(ids, id)
	}
	return ids
}

// Kill terminates a single active execution by execID.
func (r *Runner) Kill(execID string) bool {
	r.mu.Lock()
	cancel, ok := r.active[execID]
	r.mu.Unlock()
	if !ok || cancel == nil {
		return false
	}
	cancel()
	return true
}

// KillAll terminates every active execution (used when WS tunnel closes or process exits).
func (r *Runner) KillAll() {
	r.mu.Lock()
	cancels := make([]context.CancelFunc, 0, len(r.active))
	for _, cancel := range r.active {
		if cancel != nil {
			cancels = append(cancels, cancel)
		}
	}
	r.mu.Unlock()
	for _, cancel := range cancels {
		cancel()
	}
}

// isWindowsAppsStub reports whether exePath is a Windows Store app-execution-alias stub
// (under %LOCALAPPDATA%\Microsoft\WindowsApps). Such reparse-point stubs cannot be launched
// with a UNC current directory (CreateProcess fails with "directory name is invalid"),
// unlike powershell.exe / cmd.exe / a real pwsh install which handle UNC cwd fine.
func isWindowsAppsStub(exePath string) bool {
	return strings.Contains(strings.ToLower(exePath), `\microsoft\windowsapps\`)
}

// resolveExecCwd allows UNC working directories on Windows for normal executables:
// powershell.exe handles UNC natively and cmd.exe falls back to %SystemRoot% with a warning,
// so blanket-rejecting UNC broke legacy network-share execution (WHTEST-1016). Only Windows
// Store app-execution-alias stubs are rejected, and with a spawn-style error (NOT PolicyError)
// so the tunnel maps it to node_exec_error -> exit 127 -> AgentScope PowerShell falls back to
// powershell.exe. lookPath is injected for testability; a lookup failure passes through so the
// real spawn surfaces its own node_exec_error.
func resolveExecCwd(goos, resolvedCwd, executable string, lookPath func(string) (string, error)) (string, error) {
	if goos != "windows" || !policy.IsUNCPath(resolvedCwd) {
		return resolvedCwd, nil
	}
	exePath := executable
	if lookPath != nil && !strings.ContainsAny(exePath, `\/`) {
		if resolved, err := lookPath(exePath); err == nil {
			exePath = resolved
		}
	}
	if isWindowsAppsStub(exePath) {
		return "", fmt.Errorf(
			"Windows Store 应用执行别名 %q 无法在 UNC/网络路径（%s）中启动；请改用 powershell.exe，或在节点「允许访问目录」中配置 Windows 本地盘符目录（如 C:\\Users\\...）。",
			executable, resolvedCwd,
		)
	}
	return resolvedCwd, nil
}

// Run executes params.Command under Path Jail, command denylist, env allowlist, and process-group control.
func (r *Runner) Run(ctx context.Context, execID string, params ExecParams) (ExecResult, error) {
	if r.policy.ReadOnly {
		return ExecResult{}, &policy.PolicyError{Message: "节点处于只读模式（readOnly=true），禁止执行 Shell。"}
	}
	if !r.policy.AllowShell {
		return ExecResult{}, &policy.PolicyError{Message: "节点本地策略禁止执行 Shell（allowShell=false）。"}
	}
	if err := r.policy.CheckCommand(params.Command); err != nil {
		return ExecResult{}, err
	}
	cwd, err := r.policy.ResolvePath(params.Cwd)
	if err != nil {
		return ExecResult{}, err
	}
	cwd, err = resolveExecCwd(runtime.GOOS, cwd, params.Command[0], exec.LookPath)
	if err != nil {
		return ExecResult{}, err
	}

	timeoutMs := params.TimeoutMs
	if timeoutMs <= 0 {
		timeoutMs = 120_000
	}
	timeout := time.Duration(timeoutMs) * time.Millisecond
	maxTimeout := time.Duration(r.policy.MaxExecTimeoutSeconds) * time.Second
	if timeout < time.Second {
		timeout = time.Second
	}
	if timeout > maxTimeout {
		timeout = maxTimeout
	}

	runCtx, cancelRun := context.WithCancel(ctx)
	timerCtx, cancelTimer := context.WithTimeout(runCtx, timeout)
	defer cancelTimer()
	defer cancelRun()

	if execID != "" {
		r.mu.Lock()
		r.active[execID] = cancelRun
		r.mu.Unlock()
		defer func() {
			r.mu.Lock()
			delete(r.active, execID)
			r.mu.Unlock()
		}()
	}

	stdoutBuf := &limitedBuffer{max: r.policy.MaxOutputBytes}
	stderrBuf := &limitedBuffer{max: r.policy.MaxOutputBytes}

	command := params.Command
	if exe := r.resolveManagedCommand(command[0], os.Stat, runtime.GOOS); exe != "" {
		command = append([]string{exe}, command[1:]...)
	}
	cmd := exec.Command(command[0], command[1:]...)
	cmd.Dir = cwd
	cmd.Env = r.prependManagedPath(r.policy.FilteredEnv(os.Environ()), os.Stat)
	cmd.Stdout = stdoutBuf
	cmd.Stderr = stderrBuf
	configureCommand(cmd)

	started := time.Now()
	if err := cmd.Start(); err != nil {
		return ExecResult{}, fmt.Errorf("start command %q: %w", command[0], err)
	}

	killFn, cleanupFn := attachProcess(cmd)
	defer cleanupFn()

	waitDone := make(chan struct{})
	var watcherWG sync.WaitGroup
	watcherWG.Add(1)
	go func() {
		defer watcherWG.Done()
		select {
		case <-timerCtx.Done():
			killFn()
		case <-waitDone:
		}
	}()

	waitErr := cmd.Wait()
	close(waitDone)
	watcherWG.Wait()

	durationMs := time.Since(started).Milliseconds()
	timedOut := errors.Is(timerCtx.Err(), context.DeadlineExceeded) && runCtx.Err() == nil
	killed := runCtx.Err() != nil

	exitCode := 0
	if waitErr != nil {
		var exitErr *exec.ExitError
		if errors.As(waitErr, &exitErr) {
			exitCode = exitErr.ExitCode()
		} else {
			exitCode = -1
		}
	}
	if timedOut || killed {
		exitCode = -1
	}

	outBytes := stdoutBuf.Bytes()
	errBytes := stderrBuf.Bytes()
	if timedOut && len(errBytes) == 0 {
		errBytes = []byte("timed out")
	}

	return ExecResult{
		ExitCode:   exitCode,
		TimedOut:   timedOut,
		DurationMs: durationMs,
		StdoutB64:  base64.StdEncoding.EncodeToString(outBytes),
		StderrB64:  base64.StdEncoding.EncodeToString(errBytes),
	}, nil
}

// limitedBuffer keeps up to max bytes while draining excess output so child pipes never stall.
type limitedBuffer struct {
	mu  sync.Mutex
	max int
	buf []byte
}

func (b *limitedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	remain := b.max - len(b.buf)
	if remain > 0 {
		if len(p) <= remain {
			b.buf = append(b.buf, p...)
		} else {
			b.buf = append(b.buf, p[:remain]...)
		}
	}
	return len(p), nil
}

func (b *limitedBuffer) Bytes() []byte {
	b.mu.Lock()
	defer b.mu.Unlock()
	cp := make([]byte, len(b.buf))
	copy(cp, b.buf)
	return cp
}
