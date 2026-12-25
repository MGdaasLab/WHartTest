package envinit

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"testing"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/envprobe"
	"github.com/ulikunitz/xz"
)

func sha(content []byte) string {
	sum := sha256.Sum256(content)
	return hex.EncodeToString(sum[:])
}

func buildTarGz(entries map[string][]byte) []byte {
	names := make([]string, 0, len(entries))
	for name := range entries {
		names = append(names, name)
	}
	sort.Strings(names)
	var buf bytes.Buffer
	gw := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gw)
	for _, name := range names {
		content := entries[name]
		hdr := &tar.Header{Name: name, Mode: 0o755, Size: int64(len(content)), Typeflag: tar.TypeReg}
		if err := tw.WriteHeader(hdr); err != nil {
			panic(err)
		}
		if _, err := tw.Write(content); err != nil {
			panic(err)
		}
	}
	if err := tw.Close(); err != nil {
		panic(err)
	}
	if err := gw.Close(); err != nil {
		panic(err)
	}
	return buf.Bytes()
}

func buildZip(entries map[string][]byte) []byte {
	names := make([]string, 0, len(entries))
	for name := range entries {
		names = append(names, name)
	}
	sort.Strings(names)
	var buf bytes.Buffer
	zw := zip.NewWriter(&buf)
	for _, name := range names {
		fh := &zip.FileHeader{Name: name, Method: zip.Deflate}
		fh.SetMode(0o755)
		w, err := zw.CreateHeader(fh)
		if err != nil {
			panic(err)
		}
		if _, err := w.Write(entries[name]); err != nil {
			panic(err)
		}
	}
	if err := zw.Close(); err != nil {
		panic(err)
	}
	return buf.Bytes()
}

func buildTarXz(entries map[string][]byte) []byte {
	names := make([]string, 0, len(entries))
	for name := range entries {
		names = append(names, name)
	}
	sort.Strings(names)
	var buf bytes.Buffer
	xw, err := xz.NewWriter(&buf)
	if err != nil {
		panic(err)
	}
	tw := tar.NewWriter(xw)
	for _, name := range names {
		content := entries[name]
		hdr := &tar.Header{Name: name, Mode: 0o755, Size: int64(len(content)), Typeflag: tar.TypeReg}
		if err := tw.WriteHeader(hdr); err != nil {
			panic(err)
		}
		if _, err := tw.Write(content); err != nil {
			panic(err)
		}
	}
	if err := tw.Close(); err != nil {
		panic(err)
	}
	if err := xw.Close(); err != nil {
		panic(err)
	}
	return buf.Bytes()
}

func serve(content []byte) *httptest.Server {
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Length", fmt.Sprint(len(content)))
		_, _ = w.Write(content)
	}))
}

func newTestInstaller(t *testing.T, serverURL, envDir string, verify func(context.Context, string, ...string) (string, error)) *installer {
	t.Helper()
	in := New(serverURL, "wht_node_test", envDir).(*installer)
	if verify != nil {
		in.verifyCmd = verify
	}
	return in
}

func TestCheckParamsRejectsVersionTraversal(t *testing.T) {
	in := newTestInstaller(t, "http://ctrl.example:8080", t.TempDir(), nil)
	for _, bad := range []string{"../../etc", "a/b", `x\y`, "..", ""} {
		if err := in.checkParams(Params{Component: ComponentNodejs, Version: bad, PackagePath: "/d", SHA256: sha([]byte("x"))}); err == nil {
			t.Fatalf("version %q must be rejected", bad)
		}
	}
	if err := in.checkParams(Params{Component: ComponentNodejs, Version: "v22.13.1+build_1", PackagePath: "/d", SHA256: sha([]byte("x"))}); err != nil {
		t.Fatalf("benign version rejected: %v", err)
	}
}

func TestBuildDownloadURLOriginLocked(t *testing.T) {
	in := newTestInstaller(t, "http://ctrl.example:8080", t.TempDir(), nil)
	if _, err := in.buildDownloadURL("/api/v1/nodes/env-package-files/x/download"); err != nil {
		t.Fatalf("same-origin path must pass: %v", err)
	}
	for _, bad := range []string{"http://evil.example/x", "ftp://ctrl.example/x", "api/v1/nodes/...", ""} {
		if _, err := in.buildDownloadURL(bad); err == nil {
			t.Fatalf("packagePath %q must be rejected", bad)
		}
	}
}

func TestInstallBrowserLayout(t *testing.T) {
	rel := envprobe.PlaywrightBrowserExeRels(runtime.GOOS)[0]
	pkg := buildTarGz(map[string][]byte{
		filepath.Join("chromium-1148", rel):  []byte("browser-binary"),
		filepath.Join("chromium-1147", rel):  []byte("older"),
		filepath.Join("chromium-1148", "IE"): []byte("x"),
	})
	ts := serve(pkg)
	defer ts.Close()
	envDir := t.TempDir()
	in := newTestInstaller(t, ts.URL, envDir, nil)
	result := in.Install(context.Background(), Params{
		Component:   ComponentBrowser,
		Version:     "1148",
		PackagePath: "/download",
		SHA256:      sha(pkg),
	})
	if !result.OK {
		t.Fatalf("browser install failed: %s", result.Message)
	}
	installed := filepath.Join(envDir, dirBrowsers, "chromium-1148", rel)
	if !fileExists(installed) {
		t.Fatalf("browser not at managed layout: %s", installed)
	}
	if result.Path != filepath.Join(envDir, dirBrowsers, "chromium-1148") {
		t.Fatalf("result path wrong: %q", result.Path)
	}
	// 换代安装：1149 到位后不再回落到 1148（findChromium 语义由 envprobe 保证，这里只钉文件落位）。
	if _, err := os.Stat(filepath.Join(envDir, dirBrowsers, "chromium-1147", rel)); err != nil {
		t.Fatalf("older dir must coexist until pruned: %v", err)
	}
}

func TestInstallPlaywrightLayout(t *testing.T) {
	// WHTEST-2178：node_modules 是目录，findRootWith 曾用只认文件的 fileExists 判定，
	// 导致 Playwright 离线包每次都在解包后报「包内找不到 node_modules」。
	pkg := buildZip(map[string][]byte{
		"node_modules/playwright/cli.js":       []byte("console.log('1.66.0')"),
		"node_modules/playwright/package.json": []byte(`{"name":"playwright","version":"1.66.0"}`),
		managedShimName():                      []byte("@echo off\nnode cli.js %*"),
	})
	ts := serve(pkg)
	defer ts.Close()
	envDir := t.TempDir()
	var verifyExe string
	in := newTestInstaller(t, ts.URL, envDir, func(_ context.Context, exe string, args ...string) (string, error) {
		verifyExe = exe
		if len(args) == 0 || args[0] != "--version" {
			t.Fatalf("verify args wrong: %v", args)
		}
		return "1.66.0", nil
	})
	result := in.Install(context.Background(), Params{
		Component:   ComponentPlaywright,
		Version:     "1.66.0",
		PackagePath: "/download",
		SHA256:      sha(pkg),
	})
	if !result.OK {
		t.Fatalf("playwright install failed: %s", result.Message)
	}
	if result.Version != "1.66.0" {
		t.Fatalf("verify result missing: %+v", result)
	}
	root := filepath.Join(envDir, dirPlaywright, currentLinkName)
	if verifyExe != filepath.Join(root, managedShimName()) {
		t.Fatalf("verify must run the installed shim: %q", verifyExe)
	}
	if !fileExists(filepath.Join(root, "node_modules", "playwright", "cli.js")) {
		t.Fatal("node_modules missing at managed layout")
	}
	if !fileExists(filepath.Join(root, managedShimName())) {
		t.Fatal("shim missing at managed layout")
	}
}

func TestInstallPlaywrightWrappedSingleDir(t *testing.T) {
	// 打包器可能把内容包在单个顶层版本目录里，findRootWith 需要继续支持。
	pkg := buildTarGz(map[string][]byte{
		"playwright-cli-1.66.0/node_modules/playwright/cli.js":       []byte("console.log('1.66.0')"),
		"playwright-cli-1.66.0/node_modules/playwright/package.json": []byte(`{"name":"playwright"}`),
		"playwright-cli-1.66.0/" + managedShimName():                 []byte("#!/bin/sh\nnode cli.js \"$@\""),
	})
	ts := serve(pkg)
	defer ts.Close()
	envDir := t.TempDir()
	in := newTestInstaller(t, ts.URL, envDir, func(context.Context, string, ...string) (string, error) {
		return "1.66.0", nil
	})
	result := in.Install(context.Background(), Params{
		Component:   ComponentPlaywright,
		Version:     "1.66.0",
		PackagePath: "/download",
		SHA256:      sha(pkg),
	})
	if !result.OK {
		t.Fatalf("wrapped playwright install failed: %s", result.Message)
	}
	root := filepath.Join(envDir, dirPlaywright, currentLinkName)
	if !fileExists(filepath.Join(root, managedShimName())) || !fileExists(filepath.Join(root, "node_modules", "playwright", "cli.js")) {
		t.Fatal("wrapped package must land node_modules and shim under current")
	}
	if _, err := os.Stat(filepath.Join(root, "playwright-cli-1.66.0")); !os.IsNotExist(err) {
		t.Fatalf("wrapper dir must not be nested under current: %v", err)
	}
}

func TestInstallPlaywrightMissingNodeModules(t *testing.T) {
	pkg := buildZip(map[string][]byte{
		"playwright/cli.js": []byte("x"),
		managedShimName():   []byte("shim"),
	})
	ts := serve(pkg)
	defer ts.Close()
	envDir := t.TempDir()
	in := newTestInstaller(t, ts.URL, envDir, nil)
	result := in.Install(context.Background(), Params{
		Component:   ComponentPlaywright,
		Version:     "1.66.0",
		PackagePath: "/download",
		SHA256:      sha(pkg),
	})
	if result.OK {
		t.Fatal("package without node_modules must fail")
	}
	if !contains(result.Message, "node_modules") {
		t.Fatalf("message should name node_modules: %q", result.Message)
	}
}

func TestManagedVerifyEnvPrependsManagedNode(t *testing.T) {
	envDir := t.TempDir()
	nodeDir := filepath.Join(envDir, dirNodejs, currentLinkName)
	if err := os.MkdirAll(nodeDir, 0o700); err != nil {
		t.Fatal(err)
	}
	env := managedVerifyEnv(envDir)
	found := false
	for _, entry := range env {
		key, value, ok := strings.Cut(entry, "=")
		if ok && strings.EqualFold(key, "PATH") {
			if strings.HasPrefix(value, nodeDir+string(os.PathListSeparator)) || value == nodeDir {
				found = true
			}
		}
	}
	if !found {
		t.Fatalf("managed node dir must lead PATH: %v", env)
	}
	// 未装 nodejs 托管组件时保持宿主 PATH 原样。
	empty := managedVerifyEnv(t.TempDir())
	for _, entry := range empty {
		if strings.Contains(entry, nodeDir) {
			t.Fatalf("unexpected managed dir without nodejs install: %q", entry)
		}
	}
}

func TestInstallNodejsLayoutAndSwap(t *testing.T) {
	nodeName := managedNodeName()
	var pkg []byte
	if runtime.GOOS == "windows" {
		pkg = buildZip(map[string][]byte{nodeName: []byte("fake"), "LICENSE": []byte("mit")})
	} else {
		pkg = buildTarGz(map[string][]byte{nodeName: []byte("#!/bin/sh\necho v9.9.9\n")})
	}
	ts := serve(pkg)
	defer ts.Close()
	envDir := t.TempDir()
	// 旧安装存在：换装必须替换 current 且不留旧文件。
	if err := os.MkdirAll(filepath.Join(envDir, dirNodejs, currentLinkName), 0o700); err != nil {
		t.Fatal(err)
	}
	old := filepath.Join(envDir, dirNodejs, currentLinkName, "old.txt")
	if err := os.WriteFile(old, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	in := newTestInstaller(t, ts.URL, envDir, func(context.Context, string, ...string) (string, error) {
		return "v9.9.9", nil
	})
	result := in.Install(context.Background(), Params{
		Component:   ComponentNodejs,
		Version:     "9.9.9",
		PackagePath: "/download",
		SHA256:      sha(pkg),
	})
	if !result.OK {
		t.Fatalf("nodejs install failed: %s", result.Message)
	}
	if result.Version != "v9.9.9" {
		t.Fatalf("verify result missing: %+v", result)
	}
	if _, err := os.Stat(old); !os.IsNotExist(err) {
		t.Fatalf("old install must be replaced: %v", err)
	}
	if !fileExists(filepath.Join(envDir, dirNodejs, currentLinkName, nodeName)) {
		t.Fatal("node binary missing at managed layout")
	}
}

func TestInstallChecksumMismatchFailsClean(t *testing.T) {
	pkg := buildTarGz(map[string][]byte{"node": []byte("payload")})
	ts := serve(pkg)
	defer ts.Close()
	envDir := t.TempDir()
	in := newTestInstaller(t, ts.URL, envDir, nil)
	result := in.Install(context.Background(), Params{
		Component:   ComponentNodejs,
		Version:     "1",
		PackagePath: "/download",
		SHA256:      sha([]byte("not-this")),
	})
	if result.OK {
		t.Fatal("checksum mismatch must fail the install")
	}
	if !contains(result.Message, "sha256") {
		t.Fatalf("message should name the checksum: %q", result.Message)
	}
	if fileExists(filepath.Join(envDir, dirNodejs, currentLinkName)) {
		t.Fatal("failed install must not touch the managed layout")
	}
	if _, err := os.Stat(filepath.Join(envDir, "nodejs-1.download")); !os.IsNotExist(err) {
		t.Fatal("verified artifact must not linger after failure")
	}
}

func contains(s, sub string) bool {
	return len(s) >= len(sub) && (func() bool {
		for i := 0; i+len(sub) <= len(s); i++ {
			if s[i:i+len(sub)] == sub {
				return true
			}
		}
		return false
	})()
}

func TestExtractTarGzRejectsPathEscape(t *testing.T) {
	var buf bytes.Buffer
	gw := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gw)
	if err := tw.WriteHeader(&tar.Header{Name: "../evil.txt", Mode: 0o644, Size: 1, Typeflag: tar.TypeReg}); err != nil {
		t.Fatal(err)
	}
	if _, err := tw.Write([]byte("x")); err != nil {
		t.Fatal(err)
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	if err := gw.Close(); err != nil {
		t.Fatal(err)
	}
	dest := t.TempDir()
	if err := extractTarGz(&buf, dest); err == nil {
		t.Fatal("path traversal entry must be rejected")
	}
	if _, err := os.Stat(filepath.Join(dest, "..", "evil.txt")); !os.IsNotExist(err) {
		t.Fatal("escaped file must not exist")
	}
}

func TestExtractTarRejectsSymlink(t *testing.T) {
	var buf bytes.Buffer
	gw := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gw)
	if err := tw.WriteHeader(&tar.Header{Name: "link", Linkname: "/etc/passwd", Typeflag: tar.TypeSymlink}); err != nil {
		t.Fatal(err)
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	if err := gw.Close(); err != nil {
		t.Fatal(err)
	}
	if err := extractTarGz(&buf, t.TempDir()); err == nil {
		t.Fatal("symlink entry must be rejected")
	}
}

// TestDownloadResume pins the Range resume contract with the package library:
// a pre-seeded .part plus a 206 continuation completes the file and the
// accumulated sha256 matches, so big browser packages survive drops.
func TestDownloadResume(t *testing.T) {
	full := []byte("0123456789abcdef")
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rangeHeader := r.Header.Get("Range")
		if rangeHeader == "bytes=8-" {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes 8-%d/%d", len(full)-1, len(full)))
			w.Header().Set("Content-Length", fmt.Sprint(len(full)-8))
			w.WriteHeader(http.StatusPartialContent)
			_, _ = w.Write(full[8:])
			return
		}
		w.Header().Set("Content-Length", fmt.Sprint(len(full)))
		_, _ = w.Write(full)
	}))
	defer ts.Close()
	envDir := t.TempDir()
	part := filepath.Join(envDir, "browser-1.download.part")
	if err := os.WriteFile(part, full[:8], 0o600); err != nil {
		t.Fatal(err)
	}
	in := newTestInstaller(t, ts.URL, envDir, nil)
	done, err := in.downloadAttempt(context.Background(), ts.URL+"/download", part, sha(full))
	if err != nil {
		t.Fatalf("resume attempt failed: %v", err)
	}
	if !done {
		t.Fatal("resumed download must verify clean")
	}
	got, err := os.ReadFile(part)
	if err != nil || string(got) != string(full) {
		t.Fatalf("resumed file wrong: %v %q", err, got)
	}
}

// TestInstallNodejsTarXz covers the official Node.js Linux/arm64 download
// format (tar.xz): the full Install path — sniff, decompress, place, verify —
// must behave exactly like tar.gz.
func TestInstallNodejsTarXz(t *testing.T) {
	nodeName := managedNodeName()
	pkg := buildTarXz(map[string][]byte{nodeName: []byte("#!/bin/sh\necho v22.13.1\n")})
	ts := serve(pkg)
	defer ts.Close()
	envDir := t.TempDir()
	in := newTestInstaller(t, ts.URL, envDir, func(context.Context, string, ...string) (string, error) {
		return "v22.13.1", nil
	})
	result := in.Install(context.Background(), Params{
		Component:   ComponentNodejs,
		Version:     "22.13.1",
		PackagePath: "/download",
		SHA256:      sha(pkg),
	})
	if !result.OK {
		t.Fatalf("tar.xz nodejs install failed: %s", result.Message)
	}
	if result.Version != "v22.13.1" {
		t.Fatalf("verify result missing: %+v", result)
	}
	if !fileExists(filepath.Join(envDir, dirNodejs, currentLinkName, nodeName)) {
		t.Fatal("node binary missing at managed layout after tar.xz install")
	}
}

func TestExtractArchiveRejectsUnknownFormat(t *testing.T) {
	path := filepath.Join(t.TempDir(), "pkg.bin")
	if err := os.WriteFile(path, []byte("BZh9not-supported"), 0o600); err != nil {
		t.Fatal(err)
	}
	err := extractArchive(path, t.TempDir())
	if err == nil || !contains(err.Error(), "tar.xz") {
		t.Fatalf("unknown format must name all supported formats: %v", err)
	}
}
