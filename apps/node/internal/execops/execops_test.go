package execops

import (
	"context"
	"encoding/base64"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
)

func TestRunSuccessTimeoutKillAndGuards(t *testing.T) {
	root := t.TempDir()
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}, MaxOutputBytes: 4096})
	if err != nil {
		t.Fatal(err)
	}
	r := New(p)

	// 1. Safe execution filters environment and captures stdout.
	t.Setenv("SECRET_DB_PASS", "super-secret")
	cmd := []string{"sh", "-c", "echo hi:$SECRET_DB_PASS"}
	if runtime.GOOS == "windows" {
		cmd = []string{"cmd", "/c", "echo hi:%SECRET_DB_PASS%"}
	}
	res, err := r.Run(context.Background(), "exec-1", ExecParams{Command: cmd, TimeoutMs: 5000})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}
	if res.ExitCode != 0 || res.TimedOut {
		t.Fatalf("unexpected result: %+v", res)
	}
	outBytes, _ := base64.StdEncoding.DecodeString(res.StdoutB64)
	if strings.Contains(string(outBytes), "super-secret") {
		t.Fatalf("secret leaked into child env: %q", string(outBytes))
	}

	// 2. Denied command blocked locally.
	var pe *policy.PolicyError
	if _, err := r.Run(context.Background(), "exec-deny", ExecParams{Command: []string{"sh", "-c", "rm -rf /"}}); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError on denied command, got %v", err)
	}

	// 3. Timeout kills process cleanly.
	sleepCmd := []string{"sh", "-c", "sleep 10"}
	if runtime.GOOS == "windows" {
		sleepCmd = []string{"powershell", "-Command", "Start-Sleep -Seconds 10"}
	}
	resTO, err := r.Run(context.Background(), "exec-to", ExecParams{Command: sleepCmd, TimeoutMs: 1000})
	if err != nil {
		t.Fatalf("Timeout Run returned err: %v", err)
	}
	if !resTO.TimedOut || resTO.ExitCode != -1 {
		t.Fatalf("expected TimedOut=true and ExitCode=-1, got %+v", resTO)
	}

	// 4. Explicit Kill cancels running execution immediately.
	doneCh := make(chan ExecResult, 1)
	errCh := make(chan error, 1)
	go func() {
		res, err := r.Run(context.Background(), "exec-kill-1", ExecParams{Command: sleepCmd, TimeoutMs: 15000})
		doneCh <- res
		errCh <- err
	}()

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if len(r.ActiveExecIDs()) > 0 {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if !r.Kill("exec-kill-1") {
		t.Fatal("expected Kill(exec-kill-1) to return true")
	}

	select {
	case resKill := <-doneCh:
		runErr := <-errCh
		if runErr != nil {
			t.Fatalf("killed run returned error: %v", runErr)
		}
		if resKill.ExitCode != -1 {
			t.Fatalf("expected ExitCode=-1 after kill, got %+v", resKill)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for killed process")
	}
}

func TestAllowShellFalseBlocked(t *testing.T) {
	root := t.TempDir()
	allowShell := false
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}, AllowShell: &allowShell})
	if err != nil {
		t.Fatal(err)
	}
	r := New(p)
	var pe *policy.PolicyError
	if _, err := r.Run(context.Background(), "exec-no-shell", ExecParams{Command: []string{"echo", "x"}}); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError when allowShell=false, got %v", err)
	}
}

func TestResolveExecCwdWindowsUNC(t *testing.T) {
	uncCwd := `\\wsl.localhost\Ubuntu\home\tester\code\dist`
	localCwd := `C:\Users\tester\Code`

	// lookPath stub resolving bare names to concrete (non-stub) Windows install paths.
	system32 := func(name string) (string, error) {
		switch strings.ToLower(name) {
		case "powershell", "powershell.exe":
			return `C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe`, nil
		case "cmd", "cmd.exe":
			return `C:\Windows\System32\cmd.exe`, nil
		case "pwsh", "pwsh.exe":
			return `C:\Program Files\PowerShell\7\pwsh.exe`, nil
		}
		return "", errors.New("not found")
	}
	storeStub := func(string) (string, error) {
		return `C:\Users\tester\AppData\Local\Microsoft\WindowsApps\pwsh.exe`, nil
	}

	// 1. UNC cwd allowed for powershell.exe / cmd / real pwsh (legacy network-share execution).
	for _, exe := range []string{"powershell.exe", "cmd", "pwsh"} {
		got, err := resolveExecCwd("windows", uncCwd, exe, system32)
		if err != nil || got != uncCwd {
			t.Fatalf("UNC cwd + %s = (%q, %v), want passthrough %q", exe, got, err, uncCwd)
		}
	}

	// 2. Windows Store pwsh stub under UNC cwd -> spawn-style error (NOT PolicyError) so the
	//    tunnel maps node_exec_error -> exit 127 -> AgentScope PowerShell falls back.
	var pe *policy.PolicyError
	_, err := resolveExecCwd("windows", uncCwd, "pwsh", storeStub)
	if err == nil {
		t.Fatal("expected error for Windows Store stub under UNC cwd")
	}
	if errors.As(err, &pe) {
		t.Fatalf("stub rejection must NOT be PolicyError (would block fallback), got %v", err)
	}
	if !strings.Contains(err.Error(), "powershell.exe") {
		t.Fatalf("error should hint powershell.exe fallback, got %q", err.Error())
	}

	// 3. Explicit full path to a WindowsApps stub is also rejected (spawn-style).
	if _, err := resolveExecCwd("windows", uncCwd, `C:\Users\tester\AppData\Local\Microsoft\WindowsApps\pwsh.exe`, nil); err == nil || errors.As(err, &pe) {
		t.Fatalf("explicit stub path: want spawn-style error, got %v", err)
	}

	// 4. lookPath failure passes through (real spawn surfaces its own node_exec_error).
	got, err := resolveExecCwd("windows", uncCwd, "unknown-exe", func(string) (string, error) { return "", errors.New("nf") })
	if err != nil || got != uncCwd {
		t.Fatalf("lookPath failure should pass through, got (%q, %v)", got, err)
	}

	// 5. Windows local-drive cwd and non-Windows GOOS pass through unchanged.
	got, err = resolveExecCwd("windows", localCwd, "pwsh", storeStub)
	if err != nil || got != localCwd {
		t.Fatalf("local cwd = (%q, %v), want %q", got, err, localCwd)
	}
	got, err = resolveExecCwd("linux", uncCwd, "pwsh", storeStub)
	if err != nil || got != uncCwd {
		t.Fatalf("linux cwd = (%q, %v), want passthrough", got, err)
	}
}

func TestResolveManagedCommand(t *testing.T) {
	dir := t.TempDir()
	bin := filepath.Join(dir, managedNodeBinaryName(runtime.GOOS))
	if err := os.WriteFile(bin, []byte("fake"), 0o755); err != nil {
		t.Fatal(err)
	}
	r := NewWithManagedNode(nil, dir)
	stat := os.Stat

	if r.ManagedNodeDir() != dir {
		t.Fatalf("ManagedNodeDir should expose the configured dir: %q", r.ManagedNodeDir())
	}
	if New(nil).ManagedNodeDir() != "" {
		t.Fatal("disabled runner must report empty managed dir")
	}

	if got := r.resolveManagedCommand("node", stat, runtime.GOOS); got != bin {
		t.Fatalf("bare node should resolve to managed binary, got %q", got)
	}
	if runtime.GOOS == "windows" && r.resolveManagedCommand("NODE", stat, runtime.GOOS) != bin {
		t.Fatal("windows bare-name match must be case-insensitive")
	}
	if got := r.resolveManagedCommand("python", stat, runtime.GOOS); got != "" {
		t.Fatalf("other names must pass through, got %q", got)
	}
	if got := r.resolveManagedCommand(filepath.Join(dir, "node"), stat, runtime.GOOS); got != "" {
		t.Fatalf("path-qualified commands must pass through, got %q", got)
	}

	// 缺二进制的托管目录不得接管：半安装不能遮蔽系统 node。
	empty := NewWithManagedNode(nil, t.TempDir())
	if got := empty.resolveManagedCommand("node", stat, runtime.GOOS); got != "" {
		t.Fatalf("missing managed binary must pass through, got %q", got)
	}
	// 未启用托管解析时恒透传。
	if got := New(nil).resolveManagedCommand("node", stat, runtime.GOOS); got != "" {
		t.Fatalf("disabled runner must pass through, got %q", got)
	}
}

func TestPrependManagedPath(t *testing.T) {
	dir := t.TempDir()
	r := NewWithManagedNode(nil, dir)
	env := []string{"PATH=/usr/bin", "HOME=/home/u"}

	got := r.prependManagedPath(env, os.Stat)
	if len(got) != 2 {
		t.Fatalf("prepend must keep entry count: %v", got)
	}
	wantPath := "PATH=" + dir + string(os.PathListSeparator) + "/usr/bin"
	if got[0] != wantPath {
		t.Fatalf("PATH not prepended: got %q want %q", got[0], wantPath)
	}
	if got[1] != env[1] {
		t.Fatalf("non-PATH entries must pass through: %q", got[1])
	}

	// 目录不存在（未初始化机器）时 env 原样返回。
	missing := NewWithManagedNode(nil, filepath.Join(t.TempDir(), "nope"))
	if got := missing.prependManagedPath(env, os.Stat); len(got) != 2 || got[0] != env[0] {
		t.Fatalf("missing managed dir must keep env unchanged, got %v", got)
	}

	// 子进程没有 PATH 时补一条。
	got = r.prependManagedPath([]string{"HOME=/home/u"}, os.Stat)
	if len(got) != 2 || got[1] != "PATH="+dir {
		t.Fatalf("missing PATH must be appended: %v", got)
	}

	// 未启用时透传。
	if got := New(nil).prependManagedPath(env, os.Stat); len(got) != 2 || got[0] != env[0] {
		t.Fatalf("disabled runner must keep env unchanged, got %v", got)
	}
}

// TestManagedNodeE2E 用真实可执行文件冒充 node（Windows 无法执行假 node.exe）：
// 裸名 "node" 必须落到托管目录，且子进程 PATH 的第一项就是托管目录。
func TestManagedNodeE2E(t *testing.T) {
	root := t.TempDir()
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}, MaxOutputBytes: 65536})
	if err != nil {
		t.Fatal(err)
	}
	managed := t.TempDir()
	nodeName := managedNodeBinaryName(runtime.GOOS)
	src := os.Getenv("COMSPEC")
	argv := []string{"node", "/c", "echo", "%PATH%"}
	if runtime.GOOS == "windows" {
		if src == "" {
			t.Skip("COMSPEC unavailable")
		}
	} else {
		src = "/bin/sh"
		argv = []string{"node", "-c", "echo $PATH"}
	}
	dst := filepath.Join(managed, nodeName)
	data, err := os.ReadFile(src)
	if err != nil {
		t.Skipf("cannot read %s: %v", src, err)
	}
	if err := os.WriteFile(dst, data, 0o755); err != nil {
		t.Fatal(err)
	}

	r := NewWithManagedNode(p, managed)
	res, err := r.Run(context.Background(), "exec-managed", ExecParams{Command: argv, TimeoutMs: 10000})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}
	if res.ExitCode != 0 {
		t.Fatalf("managed node exec failed: %+v", res)
	}
	out, _ := base64.StdEncoding.DecodeString(res.StdoutB64)
	if !strings.Contains(strings.ToLower(string(out)), strings.ToLower(managed)) {
		t.Fatalf("child PATH must start with managed dir, got: %s", string(out))
	}
}
