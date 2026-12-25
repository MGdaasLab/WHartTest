package envprobe

import (
	"context"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

func newTestProber(lookPath func(string) (string, error), runCmd func(context.Context, string, ...string) (string, error), existing map[string]bool) *prober {
	return &prober{
		lookPath: lookPath,
		runCmd:   runCmd,
		fileExists: func(path string) bool {
			return existing[path]
		},
		readDir:  os.ReadDir,
		cacheDir: func() (string, error) { return "", os.ErrNotExist },
		now:      func() time.Time { return time.Date(2026, 12, 16, 8, 0, 0, 0, time.UTC) },
	}
}

func okRunCmd(version string) func(context.Context, string, ...string) (string, error) {
	return func(context.Context, string, ...string) (string, error) { return version, nil }
}

func componentByName(t *testing.T, report Report, name string) Component {
	t.Helper()
	for _, comp := range report.Components {
		if comp.Name == name {
			return comp
		}
	}
	t.Fatalf("component %q missing from report", name)
	return Component{}
}

func TestProbeAllMissing(t *testing.T) {
	p := newTestProber(
		func(string) (string, error) { return "", os.ErrNotExist },
		okRunCmd(""),
		nil,
	)
	report := p.Probe(context.Background())
	if got := len(report.Components); got != 3 {
		t.Fatalf("expected 3 components, got %d", got)
	}
	for _, name := range []string{ComponentNodejs, ComponentPlaywright, ComponentBrowser} {
		if comp := componentByName(t, report, name); comp.Status != StatusMissing {
			t.Fatalf("%s: expected missing, got %q", name, comp.Status)
		}
	}
	if report.ProbedAt != "2026-12-16T08:00:00Z" {
		t.Fatalf("ProbedAt not UTC RFC3339: %q", report.ProbedAt)
	}
}

func TestProbeToolsOK(t *testing.T) {
	p := newTestProber(
		func(name string) (string, error) {
			if name == "node" {
				return "/usr/bin/node", nil
			}
			if name == "playwright" {
				return "/usr/local/bin/playwright", nil
			}
			return "", os.ErrNotExist
		},
		func(_ context.Context, exe string, _ ...string) (string, error) {
			if exe == "/usr/bin/node" {
				return "v22.13.1", nil
			}
			return "Version 1.49.1", nil
		},
		nil,
	)
	report := p.Probe(context.Background())
	node := componentByName(t, report, ComponentNodejs)
	if node.Status != StatusOK || node.Version != "v22.13.1" || node.Path != "/usr/bin/node" {
		t.Fatalf("nodejs probe wrong: %+v", node)
	}
	pw := componentByName(t, report, ComponentPlaywright)
	if pw.Status != StatusOK || pw.Version != "Version 1.49.1" {
		t.Fatalf("playwright probe wrong: %+v", pw)
	}
}

func TestProbeToolPresentButBrokenIsMissing(t *testing.T) {
	p := newTestProber(
		func(string) (string, error) { return "/usr/bin/node", nil },
		func(context.Context, string, ...string) (string, error) {
			return "", context.DeadlineExceeded
		},
		nil,
	)
	report := p.Probe(context.Background())
	if comp := componentByName(t, report, ComponentNodejs); comp.Status != StatusMissing {
		t.Fatalf("broken node binary must report missing, got %q", comp.Status)
	}
}

// A present Playwright executable whose first --version fails (cold Windows
// boot / AV scan timeout) must be retried and then report ok.
func TestProbePlaywrightRetriesTransientVersionFailure(t *testing.T) {
	attempts := 0
	p := newTestProber(
		func(name string) (string, error) {
			if name == "playwright" {
				return "/usr/local/bin/playwright", nil
			}
			return "", os.ErrNotExist
		},
		func(_ context.Context, exe string, _ ...string) (string, error) {
			if exe != "/usr/local/bin/playwright" {
				t.Fatalf("unexpected command: %q", exe)
			}
			attempts++
			if attempts == 1 {
				return "", context.DeadlineExceeded
			}
			return "Version 1.49.1", nil
		},
		nil,
	)
	report := p.Probe(context.Background())
	pw := componentByName(t, report, ComponentPlaywright)
	if pw.Status != StatusOK || pw.Version != "Version 1.49.1" || pw.Path != "/usr/local/bin/playwright" {
		t.Fatalf("playwright probe should recover on second attempt: %+v", pw)
	}
	if attempts != 2 {
		t.Fatalf("expected 2 attempts, got %d", attempts)
	}
}

// Retries are bounded: a persistently broken Playwright still reports missing
// after at most playwrightProbeAttempts attempts.
func TestProbePlaywrightRetryIsBounded(t *testing.T) {
	attempts := 0
	p := newTestProber(
		func(name string) (string, error) {
			if name == "playwright" {
				return "/usr/local/bin/playwright", nil
			}
			return "", os.ErrNotExist
		},
		func(context.Context, string, ...string) (string, error) {
			attempts++
			return "", context.DeadlineExceeded
		},
		nil,
	)
	report := p.Probe(context.Background())
	if comp := componentByName(t, report, ComponentPlaywright); comp.Status != StatusMissing {
		t.Fatalf("persistently broken playwright must report missing, got %+v", comp)
	}
	if attempts != playwrightProbeAttempts {
		t.Fatalf("expected %d attempts, got %d", playwrightProbeAttempts, attempts)
	}
}

// A genuinely missing Playwright is decided by path checks alone; no version
// command (and no retry) runs.
func TestProbePlaywrightMissingSkipsVersionCommand(t *testing.T) {
	attempts := 0
	p := newTestProber(
		func(string) (string, error) { return "", os.ErrNotExist },
		func(context.Context, string, ...string) (string, error) {
			attempts++
			return "Version 1.49.1", nil
		},
		nil,
	)
	report := p.Probe(context.Background())
	if comp := componentByName(t, report, ComponentPlaywright); comp.Status != StatusMissing {
		t.Fatalf("missing playwright must report missing, got %+v", comp)
	}
	if attempts != 0 {
		t.Fatalf("missing playwright must not execute version commands, got %d", attempts)
	}
}

func TestProbeSystemBrowserPreferred(t *testing.T) {
	candidates := systemBrowserCandidates()
	if len(candidates) == 0 {
		t.Fatal("no browser candidates for this GOOS")
	}
	existing := map[string]bool{candidates[0].path: true}
	p := newTestProber(
		func(string) (string, error) { return "", os.ErrNotExist },
		okRunCmd("Google Chrome 131.0.0.0"),
		existing,
	)
	report := p.Probe(context.Background())
	comp := componentByName(t, report, ComponentBrowser)
	if comp.Status != StatusOK || comp.Kind != candidates[0].kind || comp.Path != candidates[0].path {
		t.Fatalf("browser probe wrong: %+v", comp)
	}
	if runtime.GOOS != "windows" && comp.Version != "Google Chrome 131.0.0.0" {
		t.Fatalf("unix browser version must come from --version: %+v", comp)
	}
}

// realStatExceptSystem mirrors the production fileExists (os.Stat, file only) but
// pretends no system browser is installed, so tests can exercise the Playwright
// cache path on a machine that actually has Chrome/Edge.
func realStatExceptSystem() func(string) bool {
	sysCandidates := map[string]bool{}
	for _, cand := range systemBrowserCandidates() {
		sysCandidates[cand.path] = true
	}
	return func(path string) bool {
		if sysCandidates[path] {
			return false
		}
		info, err := os.Stat(path)
		return err == nil && !info.IsDir()
	}
}

func TestProbePlaywrightCacheFallback(t *testing.T) {
	cache := t.TempDir()
	for _, name := range []string{"chromium-1140", "chromium-999", "chromium-bad", "firefox-100", "not-a-browser"} {
		if err := os.Mkdir(filepath.Join(cache, name), 0o755); err != nil {
			t.Fatal(err)
		}
		exePath := filepath.Join(cache, name, PlaywrightBrowserExeRels(runtime.GOOS)[0])
		if err := os.MkdirAll(filepath.Dir(exePath), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(exePath, []byte("exe"), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	p := newTestProber(
		func(string) (string, error) { return "", os.ErrNotExist },
		okRunCmd(""),
		nil,
	)
	p.cacheDir = func() (string, error) { return cache, nil }
	// 缓存目录的可用性判定走真实 os.Stat（台架的 fileExists 是按 map 的假件）。
	p.fileExists = realStatExceptSystem()
	report := p.Probe(context.Background())
	comp := componentByName(t, report, ComponentBrowser)
	wantExe := filepath.Join(cache, "chromium-1140", PlaywrightBrowserExeRels(runtime.GOOS)[0])
	// Path 必须是浏览器可执行文件本身（消费方拿它直接 launch），不是构建目录。
	if comp.Status != StatusOK || comp.Kind != KindPlaywrightBrowser || comp.Version != "chromium-1140" || comp.Path != wantExe {
		t.Fatalf("playwright cache fallback wrong: %+v (want exe %q)", comp, wantExe)
	}
}

// TestProbePlaywrightCacheHalfInstall pins the fail-closed cache check: a
// chromium-* dir without the browser executable (half install / partially
// cleaned) must not report the browser as ready.
func TestProbePlaywrightCacheHalfInstall(t *testing.T) {
	cache := t.TempDir()
	if err := os.Mkdir(filepath.Join(cache, "chromium-1148"), 0o755); err != nil {
		t.Fatal(err)
	}
	p := newTestProber(
		func(string) (string, error) { return "", os.ErrNotExist },
		okRunCmd(""),
		nil,
	)
	p.cacheDir = func() (string, error) { return cache, nil }
	p.fileExists = realStatExceptSystem()
	report := p.Probe(context.Background())
	if comp := componentByName(t, report, ComponentBrowser); comp.Status != StatusMissing {
		t.Fatalf("half-installed cache must report missing, got %+v", comp)
	}
}

func TestVersionLikeDirName(t *testing.T) {
	cases := map[string]string{
		"131.0.6778.85": "131.0.6778.85",
		"127.0":         "127.0",
		"Application":   "",
		"":              "",
		"1a.2":          "",
		"149.1.77-rc":   "",
		"0":             "0",
	}
	for input, want := range cases {
		if got := versionLikeDirName(input); got != want {
			t.Fatalf("versionLikeDirName(%q) = %q, want %q", input, got, want)
		}
	}
}

func TestWrapWindowsShim(t *testing.T) {
	exe, args := wrapWindowsShim(`C:\npm\playwright.cmd`, []string{"--version"})
	if exe != "cmd" || len(args) != 3 || args[0] != "/c" || args[1] != `C:\npm\playwright.cmd` || args[2] != "--version" {
		t.Fatalf("shim wrap wrong: %q %v", exe, args)
	}
	exe, args = wrapWindowsShim("/usr/bin/playwright", []string{"--version"})
	if exe != "/usr/bin/playwright" || len(args) != 1 {
		t.Fatalf("unix path must pass through: %q %v", exe, args)
	}
}
