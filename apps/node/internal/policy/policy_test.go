package policy

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestResolvePathJailAndSymlinks(t *testing.T) {
	base := t.TempDir()
	root := filepath.Join(base, "root")
	outside := filepath.Join(base, "outside")
	if err := os.MkdirAll(root, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outside, 0o755); err != nil {
		t.Fatal(err)
	}

	p, err := New(Config{AllowedRoots: []string{root}})
	if err != nil {
		t.Fatalf("New policy: %v", err)
	}

	// Empty resolves to workdir.
	got, err := p.ResolvePath("")
	if err != nil || got != p.Workdir {
		t.Fatalf("empty path = (%q, %v), want %q", got, err, p.Workdir)
	}

	// Existing and non-existent paths within root succeed.
	subNew, err := p.ResolvePath("nested/sub/new.txt")
	if err != nil {
		t.Fatalf("nested new path rejected: %v", err)
	}
	if !strings.HasPrefix(subNew, p.Workdir) {
		t.Fatalf("unexpected resolved path %q", subNew)
	}

	// Parent traversal escapes root -> PolicyError.
	var pe *PolicyError
	if _, err := p.ResolvePath("../outside/secret.txt"); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError on traversal, got %v", err)
	}

	// Sibling prefix trick (root_other) escapes root -> PolicyError.
	sibling := filepath.Join(base, "root_other", "file.txt")
	if _, err := p.ResolvePath(sibling); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError on sibling prefix, got %v", err)
	}

	// Windows drive/UNC on POSIX -> PolicyError.
	if runtime.GOOS != "windows" {
		if _, err := p.ResolvePath(`C:\Windows\System32`); !errors.As(err, &pe) {
			t.Fatalf("expected PolicyError on Windows path on POSIX, got %v", err)
		}
		if _, err := p.ResolvePath(`..\outside\file`); !errors.As(err, &pe) {
			t.Fatalf("expected PolicyError on backslash traversal, got %v", err)
		}
	}

	// Symlink escaping outside root -> PolicyError.
	escapeLink := filepath.Join(root, "escape")
	if err := os.Symlink(outside, escapeLink); err != nil {
		t.Skipf("symlink unsupported in env: %v", err)
	}
	if _, err := p.ResolvePath("escape/secret.txt"); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError on symlink escape, got %v", err)
	}

	// Dangling symlink pointing outside root -> PolicyError.
	dangling := filepath.Join(root, "dangling")
	if err := os.Symlink(filepath.Join(outside, "future.txt"), dangling); err == nil {
		if _, err := p.ResolvePath("dangling"); !errors.As(err, &pe) {
			t.Fatalf("expected PolicyError on dangling symlink, got %v", err)
		}
	}
}

func TestCommandDenylistAndFilteredEnv(t *testing.T) {
	root := t.TempDir()
	p, err := New(Config{AllowedRoots: []string{root}})
	if err != nil {
		t.Fatal(err)
	}

	var pe *PolicyError
	if err := p.CheckCommand([]string{"bash", "-lc", "RM -rf /"}); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError for rm -rf /, got %v", err)
	}
	if err := p.CheckCommand([]string{"curl", "http://169.254.169.254/latest"}); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError for metadata IP, got %v", err)
	}
	if err := p.CheckCommand([]string{"echo", "hello"}); err != nil {
		t.Fatalf("safe command rejected: %v", err)
	}

	env := p.FilteredEnv([]string{"PATH=/usr/bin", "DATABASE_URL=postgres://secret", "home=/tmp/u"})
	joined := strings.Join(env, "\n")
	if strings.Contains(joined, "DATABASE_URL") {
		t.Fatalf("secret env leaked: %v", env)
	}
	if !strings.Contains(joined, "PATH=/usr/bin") || !strings.Contains(joined, "home=/tmp/u") {
		t.Fatalf("allowlisted env missing: %v", env)
	}
}

func TestYAMLAllowShellAndCLIOverridesCannotRelax(t *testing.T) {
	root := t.TempDir()
	sub := filepath.Join(root, "sub")
	outside := t.TempDir()
	if err := os.MkdirAll(sub, 0o755); err != nil {
		t.Fatal(err)
	}

	yamlPath := filepath.Join(root, "node-policy.yaml")
	content := "allowedRoots:\n  - " + root + "\nreadOnly: false\nallowShell: false\n"
	if err := os.WriteFile(yamlPath, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}

	p, err := LoadFromFile(yamlPath)
	if err != nil {
		t.Fatal(err)
	}
	if p.AllowShell {
		t.Fatal("expected allowShell=false from YAML")
	}
	if p.CanExecuteShell() {
		t.Fatal("CanExecuteShell should be false")
	}

	// Expanding --root outside YAML must be rejected.
	var pe *PolicyError
	if err := p.ApplyCLIOverrides([]string{outside}, "", false); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError expanding outside YAML allowedRoots, got %v", err)
	}

	// Narrowing --root inside YAML and enabling --read-only works.
	if err := p.ApplyCLIOverrides([]string{sub}, "", true); err != nil {
		t.Fatalf("unexpected error narrowing roots: %v", err)
	}
	if !p.ReadOnly {
		t.Fatal("expected ReadOnly=true after CLI override")
	}
	if len(p.AllowedRoots) != 1 || p.AllowedRoots[0] != sub {
		// EvalSymlinks on /tmp on macOS etc. might resolve sub; check suffix.
		if !strings.HasSuffix(p.AllowedRoots[0], "sub") {
			t.Fatalf("expected narrowed root to sub, got %v", p.AllowedRoots)
		}
	}

	// Default AllowShell when omitted is true.
	rendered, err := DefaultPolicyYAML([]string{root})
	if err != nil {
		t.Fatal(err)
	}
	yamlPath2 := filepath.Join(root, "default.yaml")
	if err := os.WriteFile(yamlPath2, []byte(rendered), 0o600); err != nil {
		t.Fatal(err)
	}
	p2, err := LoadFromFile(yamlPath2)
	if err != nil {
		t.Fatal(err)
	}
	if !p2.AllowShell || p2.ReadOnly {
		t.Fatalf("unexpected defaults: allowShell=%v readOnly=%v", p2.AllowShell, p2.ReadOnly)
	}
}

func TestWindowsUNCDefaultRootAndWorkdirAdaptation(t *testing.T) {
	// 1. IsUNCPath detection.
	uncCases := []struct {
		input string
		want  bool
	}{
		{`\\wsl.localhost\Ubuntu\home\tester\code`, true},
		{`\\server\share\dir`, true},
		{`//wsl.localhost/Ubuntu/home/tester`, true},
		{`  \\wsl.localhost\Ubuntu  `, true},
		{`C:\Users\tester\Code`, false},
		{`/home/tester/code`, false},
	}
	for _, tc := range uncCases {
		if got := IsUNCPath(tc.input); got != tc.want {
			t.Fatalf("IsUNCPath(%q) = %v, want %v", tc.input, got, tc.want)
		}
	}

	// 2. resolveDefaultRoot falls back from Windows UNC cwd to home / USERPROFILE / SystemDrive.
	homeOK := func() (string, error) { return `C:\Users\tester`, nil }
	homeUNC := func() (string, error) { return `\\fileserver\homes\tester`, nil }
	homeErr := func() (string, error) { return "", errors.New("no home") }
	uncCwd := func() (string, error) { return `\\wsl.localhost\Ubuntu\home\tester\dist`, nil }
	localCwd := func() (string, error) { return `D:\work`, nil }

	got, err := resolveDefaultRoot("windows", uncCwd, homeOK, func(string) string { return "" })
	if err != nil || got != `C:\Users\tester` {
		t.Fatalf("uncCwd + homeOK = (%q, %v), want C:\\Users\\tester", got, err)
	}

	got, err = resolveDefaultRoot("windows", uncCwd, homeUNC, func(k string) string {
		if k == "USERPROFILE" {
			return `C:\Users\tester`
		}
		return ""
	})
	if err != nil || got != `C:\Users\tester` {
		t.Fatalf("uncCwd + homeUNC + USERPROFILE = (%q, %v), want C:\\Users\\tester", got, err)
	}

	got, err = resolveDefaultRoot("windows", uncCwd, homeErr, func(k string) string {
		if k == "SystemDrive" {
			return "C:"
		}
		return ""
	})
	if err != nil || got != `C:\` {
		t.Fatalf("uncCwd + SystemDrive = (%q, %v), want C:\\", got, err)
	}

	got, err = resolveDefaultRoot("windows", localCwd, homeOK, func(string) string { return "" })
	if err != nil || got != `D:\work` {
		t.Fatalf("localCwd on windows = (%q, %v), want D:\\work", got, err)
	}

	got, err = resolveDefaultRoot("linux", uncCwd, homeOK, func(string) string { return "" })
	if err != nil || got != `\\wsl.localhost\Ubuntu\home\tester\dist` {
		t.Fatalf("linux should preserve getwd, got (%q, %v)", got, err)
	}

	// 3. selectPreferredWorkdir prefers a local drive root for the DEFAULT workdir on Windows.
	//    Explicit configured workdir (incl. UNC) is now honored verbatim — no silent rewrite
	//    (WHTEST-1016); see TestExplicitWorkdirHonored.
	mixedRoots := []string{
		`\\wsl.localhost\Ubuntu\home\tester\code\wharttest\apps\node\dist`,
		`C:\Users\tester\Code`,
	}
	if wd := selectPreferredWorkdir("windows", mixedRoots); wd != `C:\Users\tester\Code` {
		t.Fatalf("selectPreferredWorkdir(windows) = %q, want C:\\Users\\tester\\Code", wd)
	}
	if wd := selectPreferredWorkdir("linux", mixedRoots); wd != mixedRoots[0] {
		t.Fatalf("selectPreferredWorkdir(linux) = %q, want %q", wd, mixedRoots[0])
	}

	uncOnly := []string{`\\wsl.localhost\Ubuntu\home\tester\dist`}
	if wd := selectPreferredWorkdir("windows", uncOnly); wd != uncOnly[0] {
		t.Fatalf("selectPreferredWorkdir(windows uncOnly) = %q, want %q", wd, uncOnly[0])
	}
}

func TestExplicitWorkdirHonored(t *testing.T) {
	root := t.TempDir()
	sub := filepath.Join(root, "sub")
	if err := os.MkdirAll(sub, 0o755); err != nil {
		t.Fatal(err)
	}
	// Explicit workdir within allowedRoots is honored exactly, not rewritten to roots[0].
	p, err := New(Config{AllowedRoots: []string{root}, Workdir: sub})
	if err != nil {
		t.Fatal(err)
	}
	resolvedSub, _ := filepath.EvalSymlinks(sub)
	if p.Workdir != sub && p.Workdir != resolvedSub {
		t.Fatalf("explicit workdir = %q, want %q (honored, not rewritten)", p.Workdir, sub)
	}

	// CLI --workdir override is honored too.
	sub2 := filepath.Join(root, "sub2")
	if err := os.MkdirAll(sub2, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := p.ApplyCLIOverrides(nil, sub2, false); err != nil {
		t.Fatal(err)
	}
	resolvedSub2, _ := filepath.EvalSymlinks(sub2)
	if p.Workdir != sub2 && p.Workdir != resolvedSub2 {
		t.Fatalf("CLI workdir = %q, want %q", p.Workdir, sub2)
	}
}
