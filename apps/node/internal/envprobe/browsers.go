package envprobe

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
)

type browserCandidate struct {
	path string
	kind string
}

// probeBrowser implements the agreed preference: use whatever the machine
// already has (system Chrome → Edge → Chromium) before considering the
// Playwright-managed cache, and report "missing" only when none applies —
// the provisioning slice decides later whether to install a browser.
func (p *prober) probeBrowser(ctx context.Context) Component {
	for _, cand := range systemBrowserCandidates() {
		if !p.fileExists(cand.path) {
			continue
		}
		version := p.browserVersion(ctx, cand.path)
		return Component{Name: ComponentBrowser, Status: StatusOK, Kind: cand.kind, Version: version, Path: cand.path}
	}
	// 平台托管浏览器目录（env.init 解包的官方缓存布局）优先于机器上的默认缓存。
	if p.managedDir != "" {
		if comp := p.findChromium(filepath.Join(p.managedDir, "browsers"), KindPlaywrightBrowser); comp != nil {
			return *comp
		}
	}
	if comp := p.findChromium(mustPlaywrightCacheDir(p.cacheDir), KindPlaywrightBrowser); comp != nil {
		return *comp
	}
	return missingComponent(ComponentBrowser)
}

// browserVersion returns a best-effort version string: on Unix `--version`
// prints reliably; on Windows (GUI-subsystem exes print nothing) Chrome and
// Edge live inside a versioned `Application\<ver>` directory, so the parent
// directory name is the version when it looks like one.
func (p *prober) browserVersion(ctx context.Context, path string) string {
	if runtime.GOOS == "windows" {
		return versionLikeDirName(filepath.Base(filepath.Dir(path)))
	}
	out, err := p.runCmd(ctx, path, "--version")
	if err != nil {
		return ""
	}
	return out
}

func versionLikeDirName(name string) string {
	if name == "" || !strings.ContainsFunc(name, func(r rune) bool { return r >= '0' && r <= '9' }) {
		return ""
	}
	for _, r := range name {
		if (r < '0' || r > '9') && r != '.' {
			return ""
		}
	}
	return name
}

func systemBrowserCandidates() []browserCandidate {
	switch runtime.GOOS {
	case "windows":
		return windowsBrowserCandidates()
	case "darwin":
		return []browserCandidate{
			{"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", KindChrome},
			{"/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", KindEdge},
			{"/Applications/Chromium.app/Contents/MacOS/Chromium", KindChromium},
		}
	default:
		return []browserCandidate{
			{"/usr/bin/google-chrome", KindChrome},
			{"/usr/bin/google-chrome-stable", KindChrome},
			{"/usr/bin/chromium", KindChromium},
			{"/usr/bin/chromium-browser", KindChromium},
			{"/usr/bin/microsoft-edge", KindEdge},
			{"/usr/bin/microsoft-edge-stable", KindEdge},
			{"/snap/bin/chromium", KindChromium},
			{"/opt/google/chrome/chrome", KindChrome},
		}
	}
}

func windowsBrowserCandidates() []browserCandidate {
	programFiles := os.Getenv("ProgramFiles")
	programFilesX86 := os.Getenv("ProgramFiles(x86)")
	if programFilesX86 == "" {
		programFilesX86 = programFiles
	}
	localAppData := os.Getenv("LocalAppData")
	candidates := make([]browserCandidate, 0, 7)
	add := func(base string, rel string, kind string) {
		if base == "" {
			return
		}
		candidates = append(candidates, browserCandidate{filepath.Join(base, rel), kind})
	}
	add(programFiles, `Google\Chrome\Application\chrome.exe`, KindChrome)
	add(programFilesX86, `Google\Chrome\Application\chrome.exe`, KindChrome)
	add(localAppData, `Google\Chrome\Application\chrome.exe`, KindChrome)
	add(programFilesX86, `Microsoft\Edge\Application\msedge.exe`, KindEdge)
	add(programFiles, `Microsoft\Edge\Application\msedge.exe`, KindEdge)
	add(localAppData, `Microsoft\Edge\Application\msedge.exe`, KindEdge)
	add(localAppData, `Chromium\Application\chrome.exe`, KindChromium)
	return candidates
}

// PlaywrightBrowserExeRels lists the browser executables (relative to the
// chromium-<build> dir) that must exist for a cache entry to count as a
// usable browser — an empty or half-deleted cache dir must not report "ok".
// Shared with envinit's post-install verification.
func PlaywrightBrowserExeRels(goos string) []string {
	switch goos {
	case "windows":
		return []string{filepath.Join("chrome-win", "chrome.exe"), filepath.Join("chrome-win64", "chrome.exe")}
	case "darwin":
		return []string{filepath.Join("chrome-mac", "Chromium.app", "Contents", "MacOS", "Chromium")}
	default:
		return []string{filepath.Join("chrome-linux", "chrome")}
	}
}

// findChromium scans dir for chromium-<build> entries (highest build tag wins)
// that actually contain the browser executable; returns nil when none applies.
// Path reports the browser executable itself (not the build dir) so consumers
// can launch it directly without knowing the per-OS layout.
func (p *prober) findChromium(dir string, kind string) *Component {
	if dir == "" {
		return nil
	}
	entries, err := p.readDir(dir)
	if err != nil {
		return nil
	}
	exeRels := PlaywrightBrowserExeRels(runtime.GOOS)
	bestName := ""
	bestTag := -1
	bestExe := ""
	for _, entry := range entries {
		name := entry.Name()
		if !entry.IsDir() || !strings.HasPrefix(name, "chromium-") {
			continue
		}
		tag, err := strconv.Atoi(strings.TrimPrefix(name, "chromium-"))
		if err != nil || tag < bestTag {
			continue
		}
		dirPath := filepath.Join(dir, name)
		exeRel := ""
		for _, rel := range exeRels {
			if p.fileExists(filepath.Join(dirPath, rel)) {
				exeRel = rel
				break
			}
		}
		if exeRel == "" {
			// 半安装 / 已清理的缓存目录不算浏览器就绪，继续看更旧或更新的目录。
			continue
		}
		bestTag = tag
		bestName = name
		bestExe = filepath.Join(dirPath, exeRel)
	}
	if bestName == "" {
		return nil
	}
	return &Component{
		Name:    ComponentBrowser,
		Status:  StatusOK,
		Kind:    kind,
		Version: bestName,
		Path:    bestExe,
	}
}

func mustPlaywrightCacheDir(cacheDir func() (string, error)) string {
	dir, err := cacheDir()
	if err != nil {
		return ""
	}
	return dir
}

func playwrightCacheDir() (string, error) {
	switch runtime.GOOS {
	case "windows":
		local := os.Getenv("LocalAppData")
		if local == "" {
			return "", errors.New("LocalAppData is not set")
		}
		return filepath.Join(local, "ms-playwright"), nil
	case "darwin":
		home, err := os.UserHomeDir()
		if err != nil {
			return "", err
		}
		return filepath.Join(home, "Library", "Caches", "ms-playwright"), nil
	default:
		if cache := os.Getenv("XDG_CACHE_HOME"); cache != "" {
			return filepath.Join(cache, "ms-playwright"), nil
		}
		home, err := os.UserHomeDir()
		if err != nil {
			return "", err
		}
		return filepath.Join(home, ".cache", "ms-playwright"), nil
	}
}
