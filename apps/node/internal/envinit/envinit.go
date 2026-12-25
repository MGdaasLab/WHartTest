// Package envinit installs browser-execution components onto the node host from
// platform-dispatched offline packages (docs/执行节点架构.md §5.5).
//
// Trust contract: the control plane only ever sends "which component, which
// package (server-relative path + sha256)"; the download URL is built from the
// node's OWN server URL and the origin is re-verified here, all install logic
// lives in this binary, and the platform never ships executable scripts.
// Everything lands under the node's managed directory (~/.wharttest-node/env,
// user-level, no admin rights) — never system paths.
package envinit

import (
	"archive/tar"
	"archive/zip"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/envprobe"
	"github.com/ulikunitz/xz"
)

// Component names mirror envprobe / the package library's closed vocabulary.
const (
	ComponentNodejs     = "nodejs"
	ComponentPlaywright = "playwright"
	ComponentBrowser    = "browser"
)

const (
	downloadMaxAttempts  = 3
	downloadHTTPTimeout  = 10 * time.Minute
	installStalePartAge  = 24 * time.Hour
	stagingDirPrefix     = "staging-"
	dirNodejs            = "nodejs"
	dirPlaywright        = "playwright"
	dirBrowsers          = "browsers"
	currentLinkName      = "current"
	verifyTimeoutSeconds = 30
	extractFileMaxBytes  = 8 << 30
)

// Params is one env.init request.
type Params struct {
	Component   string `json:"component"`
	Version     string `json:"version"`
	PackagePath string `json:"packagePath"` // server-relative download path; joined with the node's own server URL
	SHA256      string `json:"sha256"`
	SizeBytes   int64  `json:"sizeBytes,omitempty"`
}

// Result reports one component install; failures carry a human-readable
// Message with OK=false instead of transport-level errors so the platform can
// render them verbatim on the node status page.
type Result struct {
	Component string `json:"component"`
	OK        bool   `json:"ok"`
	Version   string `json:"version,omitempty"`
	Path      string `json:"path,omitempty"`
	Message   string `json:"message,omitempty"`
}

// Installer performs one env.init request. Injected into the tunnel client
// (tests stub it); the production implementation serializes installs per node.
type Installer interface {
	Install(ctx context.Context, p Params) Result
}

type installer struct {
	serverOrigin string // scheme://host of the node's own control plane (same-origin check)
	serverBase   string // full server URL incl. base path (sub-path reverse proxies)
	nodeToken    string
	envDir       string
	client       *http.Client
	mu           sync.Mutex
	// verifyCmd runs the post-install version probe; seam for tests (Windows
	// cannot execute a fake node.exe).
	verifyCmd func(ctx context.Context, exe string, args ...string) (string, error)
}

// New builds the production installer. envDir empty → ~/.wharttest-node/env.
func New(serverURL, nodeToken, envDir string) Installer {
	origin := ""
	base := ""
	if u, err := url.Parse(strings.TrimSpace(serverURL)); err == nil && u.Host != "" {
		origin = u.Scheme + "://" + u.Host
		// 子路径反代部署（https://host/wharttest）下拼接必须保留基础路径，否则下载必 404
		base = strings.TrimRight(origin+u.Path, "/")
	}
	if strings.TrimSpace(envDir) == "" {
		envDir = envprobe.DefaultManagedDir()
	}
	return &installer{
		serverOrigin: origin,
		serverBase:   base,
		nodeToken:    strings.TrimSpace(nodeToken),
		envDir:       envDir,
		client:       &http.Client{Timeout: downloadHTTPTimeout},
		verifyCmd: func(ctx context.Context, exe string, args ...string) (string, error) {
			return envprobe.RunProbeCommandWithEnv(ctx, managedVerifyEnv(envDir), exe, args...)
		},
	}
}

// Install runs one component install: download (Range resume) → verify sha256
// → extract with path-slip/symlink guards → place at the fixed managed layout
// → verify the installed artifact actually runs. Installs are serialized.
func (in *installer) Install(ctx context.Context, p Params) Result {
	in.mu.Lock()
	defer in.mu.Unlock()
	result := Result{Component: p.Component}
	switch p.Component {
	case ComponentNodejs, ComponentPlaywright, ComponentBrowser:
	default:
		result.Message = fmt.Sprintf("未知组件 %q", p.Component)
		return result
	}
	if err := in.checkParams(p); err != nil {
		result.Message = err.Error()
		return result
	}
	downloadURL, err := in.buildDownloadURL(p.PackagePath)
	if err != nil {
		result.Message = err.Error()
		return result
	}

	if err := os.MkdirAll(in.envDir, 0o700); err != nil {
		result.Message = fmt.Sprintf("创建托管目录失败：%v", err)
		return result
	}
	// 文件名只用封闭词表里的组件名，version 不进路径（WHTEST-1648：含 ../ 的版本号不得越出托管目录）。
	partPath := filepath.Join(in.envDir, fmt.Sprintf("%s.download.part", p.Component))
	finalPath := partPath[:len(partPath)-len(".part")]
	if err := in.download(ctx, downloadURL, partPath, p.SHA256); err != nil {
		result.Message = fmt.Sprintf("下载失败：%v", err)
		return result
	}

	installPath, verify, err := in.placeComponent(ctx, p.Component, finalPath)
	// 归档在解包后即失去用途：无论安装成败都删掉，托管目录不留整包残留（WHTEST-1662）。
	_ = os.Remove(finalPath)
	if err != nil {
		result.Message = fmt.Sprintf("安装失败：%v", err)
		return result
	}
	version, verifyErr := verify(ctx)
	if verifyErr != nil {
		result.Message = fmt.Sprintf("安装完成但自检失败：%v", verifyErr)
		return result
	}
	result.OK = true
	result.Version = version
	result.Path = installPath
	return result
}

// versionCharsetRe pins what may reach filenames/logs: no separators, no traversal.
var versionCharsetRe = regexp.MustCompile(`^[A-Za-z0-9._+-]{1,64}$`)

func (in *installer) checkParams(p Params) error {
	if strings.TrimSpace(p.Version) == "" {
		return fmt.Errorf("version 必填")
	}
	if p.Version == "." || p.Version == ".." {
		return fmt.Errorf("version 不得是纯点段")
	}
	if !versionCharsetRe.MatchString(p.Version) {
		return fmt.Errorf("version 只允许字母数字与 . _ + - 字符，长度 1-64")
	}
	if strings.TrimSpace(p.PackagePath) == "" {
		return fmt.Errorf("packagePath 必填")
	}
	sum := strings.ToLower(strings.TrimSpace(p.SHA256))
	if len(sum) != 64 {
		return fmt.Errorf("sha256 必须是 64 位十六进制")
	}
	if _, err := hex.DecodeString(sum); err != nil {
		return fmt.Errorf("sha256 不是合法十六进制")
	}
	return nil
}

// buildDownloadURL joins the server-relative path with the node's own server
// URL and re-verifies the origin: the file channel only ever talks to the
// control plane the node already trusts, never an arbitrary host.
func (in *installer) buildDownloadURL(packagePath string) (string, error) {
	trimmed := strings.TrimSpace(packagePath)
	if !strings.HasPrefix(trimmed, "/") {
		return "", fmt.Errorf("packagePath 必须是服务端相对路径")
	}
	base, err := url.Parse(in.serverBase)
	if err != nil || base.Host == "" {
		return "", fmt.Errorf("节点未配置有效的控制面地址")
	}
	full, err := url.Parse(in.serverBase + trimmed)
	if err != nil {
		return "", fmt.Errorf("packagePath 非法：%v", err)
	}
	if full.Scheme != "http" && full.Scheme != "https" {
		return "", fmt.Errorf("下载地址只允许 http/https")
	}
	// 同源判定只看 scheme://host：基础路径允许不同（同源内拼接），换主机一律拒绝。
	if full.Scheme+"://"+full.Host != in.serverOrigin {
		return "", fmt.Errorf("下载地址必须与控制面同源")
	}
	return full.String(), nil
}

// download fetches the package with Range-based resume (the platform download
// endpoint supports partial content) and verifies sha256 over the whole file;
// a mismatch deletes the artifact so the next attempt starts clean.
func (in *installer) download(ctx context.Context, rawURL, partPath, expectSHA string) error {
	expect := strings.ToLower(strings.TrimSpace(expectSHA))
	var lastErr error
	for attempt := 1; attempt <= downloadMaxAttempts; attempt++ {
		done, err := in.downloadAttempt(ctx, rawURL, partPath, expect)
		if err != nil {
			lastErr = err
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(time.Duration(attempt) * time.Second):
			}
			continue
		}
		if done {
			// 校验通过才把 .part 转正；不通过则清掉重来，避免坏数据被复用。
			if err := os.Rename(partPath, strings.TrimSuffix(partPath, ".part")); err != nil {
				return err
			}
			return nil
		}
		// 整包下载完成但校验失败：清空缓存从头再来。
		lastErr = fmt.Errorf("sha256 校验不匹配（期望 %s）", expect)
		_ = os.Remove(partPath)
	}
	// 陈旧半包不留给下一次（超过一天的一律清掉）。
	if fi, err := os.Stat(partPath); err == nil && time.Since(fi.ModTime()) > installStalePartAge {
		_ = os.Remove(partPath)
	}
	if lastErr == nil {
		lastErr = fmt.Errorf("下载失败")
	}
	return lastErr
}

// downloadAttempt streams one HTTP attempt into partPath (resuming at its
// current size). Returns done=true only when the server reported the complete
// resource and the accumulated sha256 matches.
func (in *installer) downloadAttempt(ctx context.Context, rawURL, partPath, expect string) (bool, error) {
	var offset int64
	hash := sha256.New()
	f, err := os.OpenFile(partPath, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return false, err
	}
	defer f.Close()
	if fi, serr := f.Stat(); serr == nil && fi.Size() > 0 {
		offset = fi.Size()
		if _, err := f.Seek(0, io.SeekStart); err != nil {
			return false, err
		}
		// 断点续传要带上前缀一起算哈希：前缀若已损坏，最终校验必然失败并触发重下。
		if _, err := io.Copy(hash, f); err != nil {
			return false, err
		}
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return false, err
	}
	req.Header.Set("Authorization", "Bearer "+in.nodeToken)
	if offset > 0 {
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-", offset))
	}
	resp, err := in.client.Do(req)
	if err != nil {
		return false, err
	}
	defer func() {
		_ = resp.Body.Close()
	}()
	switch {
	case resp.StatusCode == http.StatusPartialContent && offset > 0:
		// 续传命中。
	case resp.StatusCode == http.StatusOK:
		// 服务端忽略了 Range（或首次下载）：从头写。
		if offset > 0 {
			if err := f.Truncate(0); err != nil {
				return false, err
			}
			if _, err := f.Seek(0, io.SeekStart); err != nil {
				return false, err
			}
			hash.Reset()
		}
	case resp.StatusCode == http.StatusRequestedRangeNotSatisfiable && offset > 0:
		// 已下完但上次没校验完：整包已在盘上、前缀哈希已在打开时算好，
		// 416 的错误响应体绝不能追加进包文件（WHTEST-1659）——直接走校验。
		_ = resp.Body.Close()
		return hex.EncodeToString(hash.Sum(nil)) == expect, nil
	default:
		return false, fmt.Errorf("服务端返回 %d", resp.StatusCode)
	}

	if _, err := io.Copy(io.MultiWriter(f, hash), resp.Body); err != nil {
		return false, err
	}
	if err := f.Sync(); err != nil {
		return false, err
	}
	return hex.EncodeToString(hash.Sum(nil)) == expect, nil
}

// placeComponent extracts the verified archive into the fixed managed layout
// and returns (installPath, verify func). Archive format is sniffed from the
// magic bytes (zip for Windows artifacts, tar.gz / tar.xz elsewhere — modes
// survive; tar.xz covers the official Node.js Linux builds).
func (in *installer) placeComponent(ctx context.Context, component, archivePath string) (string, func(context.Context) (string, error), error) {
	staging := filepath.Join(in.envDir, fmt.Sprintf("%s%d", stagingDirPrefix, time.Now().UnixNano()))
	if err := os.MkdirAll(staging, 0o700); err != nil {
		return "", nil, err
	}
	defer func() {
		if err := os.RemoveAll(staging); err != nil {
			_ = err
		}
	}()
	if err := extractArchive(archivePath, staging); err != nil {
		return "", nil, err
	}

	switch component {
	case ComponentNodejs:
		root, err := findRootWith(staging, managedNodeName())
		if err != nil {
			return "", nil, err
		}
		target := filepath.Join(in.envDir, dirNodejs, currentLinkName)
		exe := filepath.Join(target, managedNodeName())
		verify := func(vctx context.Context) (string, error) {
			return in.verifyCmd(vctx, exe, "--version")
		}
		if err := in.swapVerified(ctx, target, root, verify); err != nil {
			return "", nil, err
		}
		return target, verify, nil
	case ComponentPlaywright:
		root, err := findRootWith(staging, "node_modules")
		if err != nil {
			return "", nil, fmt.Errorf("包内找不到 node_modules（playwright 离线包约定）：%v", err)
		}
		target := filepath.Join(in.envDir, dirPlaywright, currentLinkName)
		shim := filepath.Join(target, managedShimName())
		verify := func(vctx context.Context) (string, error) {
			return in.verifyCmd(vctx, shim, "--version")
		}
		if err := in.swapVerified(ctx, target, root, verify); err != nil {
			return "", nil, err
		}
		return target, verify, nil
	case ComponentBrowser:
		browsers := filepath.Join(in.envDir, dirBrowsers)
		if err := os.MkdirAll(browsers, 0o700); err != nil {
			return "", nil, err
		}
		entries, err := os.ReadDir(staging)
		if err != nil {
			return "", nil, err
		}
		// 换装带回滚（WHTEST-1660）：同名 rev 的旧目录先挪 .backup，全部落位并确认
		// 浏览器可执行文件在位后才清理备份；中途任何失败都恢复原状，坏包毁不掉旧安装。
		type backup struct{ from, to string }
		var backups []backup
		var movedNew []string
		rollback := func() {
			// 无备份的新目录（全新 rev）回滚时必须删掉：坏包残留会被
			// latestChromiumTag 持续选中，毁掉后续正常初始化（WHTEST-1668）。
			for _, dir := range movedNew {
				_ = os.RemoveAll(dir)
			}
			for _, b := range backups {
				_ = os.RemoveAll(b.to)
				_ = os.Rename(b.from, b.to)
			}
		}
		moved := 0
		for _, entry := range entries {
			if !strings.HasPrefix(entry.Name(), "chromium-") || !entry.IsDir() {
				continue
			}
			target := filepath.Join(browsers, entry.Name())
			if _, err := os.Stat(target); err == nil {
				bak := target + ".backup"
				_ = os.RemoveAll(bak)
				if err := os.Rename(target, bak); err != nil {
					rollback()
					return "", nil, err
				}
				backups = append(backups, backup{from: bak, to: target})
			}
			if err := os.Rename(filepath.Join(staging, entry.Name()), target); err != nil {
				rollback()
				return "", nil, err
			}
			hadOldBefore := len(backups) > 0 && backups[len(backups)-1].to == target
			if !hadOldBefore {
				movedNew = append(movedNew, target)
			}
			moved++
		}
		if moved == 0 {
			rollback()
			return "", nil, fmt.Errorf("包内找不到 chromium-* 目录（浏览器包约定）")
		}
		installDir := filepath.Join(browsers, latestChromiumTag(browsers))
		exe := ""
		for _, rel := range envprobe.PlaywrightBrowserExeRels(runtime.GOOS) {
			cand := filepath.Join(installDir, rel)
			if fileExists(cand) {
				exe = cand
				break
			}
		}
		if exe == "" {
			rollback()
			return "", nil, fmt.Errorf("安装后找不到浏览器可执行文件")
		}
		for _, b := range backups {
			_ = os.RemoveAll(b.from)
		}
		return installDir, func(_ context.Context) (string, error) {
			return latestChromiumTag(browsers), nil
		}, nil
	default:
		return "", nil, fmt.Errorf("未知组件 %q", component)
	}
}

// --- archive helpers -------------------------------------------------------

// xzMagic is the 6-byte xz stream header (FD 37 7A 58 5A 00); reading that far
// also covers the shorter zip / gzip prefixes.
const xzMagic = "\xfd7zXZ\x00"

func extractArchive(archivePath, dest string) error {
	raw, err := os.Open(archivePath)
	if err != nil {
		return err
	}
	defer raw.Close()
	magic := make([]byte, len(xzMagic))
	if _, err := io.ReadFull(raw, magic); err != nil {
		return err
	}
	if _, err := raw.Seek(0, io.SeekStart); err != nil {
		return err
	}
	switch {
	case magic[0] == 'P' && magic[1] == 'K':
		return extractZip(raw, dest)
	case magic[0] == 0x1f && magic[1] == 0x8b:
		return extractTarGz(raw, dest)
	case string(magic) == xzMagic:
		return extractTarXz(raw, dest)
	default:
		return fmt.Errorf("不认识的包格式（只支持 zip / tar.gz / tar.xz）")
	}
}

// extractBudget caps the TOTAL uncompressed size of one archive extraction,
// measured on ACTUAL bytes written — header-declared sizes are attacker
// controlled and a lying small size must not bypass the cap (WHTEST-1675).
type extractBudget struct{ total int64 }

const extractTotalMaxBytes = 16 << 30

func (b *extractBudget) writer(w io.Writer) io.Writer {
	return &budgetWriter{w: w, b: b}
}

type budgetWriter struct {
	w io.Writer
	b *extractBudget
}

func (bw *budgetWriter) Write(p []byte) (int, error) {
	n, err := bw.w.Write(p)
	bw.b.total += int64(n)
	if bw.b.total > extractTotalMaxBytes {
		return n, fmt.Errorf("解包总量超过 %d MiB 上限，中止解包", extractTotalMaxBytes>>20)
	}
	return n, err
}

// safeJoin resolves name inside dest, rejecting absolute paths and .. escapes
// (fail-closed; the platform is trusted but extraction stays paranoid).
func safeJoin(dest, name string) (string, error) {
	cleaned := filepath.Clean(strings.TrimPrefix(filepath.ToSlash(name), "/"))
	if cleaned == "." || cleaned == "" {
		return "", fmt.Errorf("包内出现空路径条目")
	}
	if cleaned == ".." || strings.HasPrefix(cleaned, ".."+string(filepath.Separator)) || strings.HasPrefix(cleaned, "../") {
		return "", fmt.Errorf("包内出现路径穿越条目 %q", name)
	}
	target := filepath.Join(dest, filepath.FromSlash(cleaned))
	if !strings.HasPrefix(target, filepath.Clean(dest)+string(filepath.Separator)) && target != filepath.Clean(dest) {
		return "", fmt.Errorf("包内条目 %q 越出目标目录", name)
	}
	return target, nil
}

// extractTarGz / extractTarXz open their decompressor and share the same tar
// walker (path-slip guards, symlink rejection, write budget), so both formats
// stay under one set of extraction invariants.
func extractTarGz(r io.Reader, dest string) error {
	gz, err := gzip.NewReader(r)
	if err != nil {
		return fmt.Errorf("打开 gzip 流失败：%v", err)
	}
	defer gz.Close()
	return extractTarStream(tar.NewReader(gz), dest)
}

// extractTarXz handles the official Node.js Linux builds (LZMA2 xz streams;
// BCJ / delta filters are rejected by the decoder with a clear error).
func extractTarXz(r io.Reader, dest string) error {
	xr, err := xz.NewReader(r)
	if err != nil {
		return fmt.Errorf("打开 xz 流失败：%v", err)
	}
	return extractTarStream(tar.NewReader(xr), dest)
}

func extractTarStream(tr *tar.Reader, dest string) error {
	budget := &extractBudget{}
	for {
		header, err := tr.Next()
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return fmt.Errorf("读取 tar 流失败：%v", err)
		}
		switch header.Typeflag {
		case tar.TypeDir:
			target, err := safeJoin(dest, header.Name)
			if err != nil {
				return err
			}
			if err := os.MkdirAll(target, 0o755); err != nil {
				return err
			}
		case tar.TypeReg:
			target, err := safeJoin(dest, header.Name)
			if err != nil {
				return err
			}
			if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
				return err
			}
			out, err := os.OpenFile(target, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, os.FileMode(header.Mode)&0o777)
			if err != nil {
				return err
			}
			// 上限防包内声明超大文件撑爆磁盘（包本身已被 sha256 钉住，这里只做防御）。
			written, err := io.Copy(budget.writer(out), io.LimitReader(tr, extractFileMaxBytes))
			closeErr := out.Close()
			if err != nil || closeErr != nil {
				return fmt.Errorf("解包 %q 失败：%v", header.Name, err)
			}
			if written >= extractFileMaxBytes {
				return fmt.Errorf("包内条目 %q 超过单文件上限", header.Name)
			}
			if runtime.GOOS != "windows" && header.Mode&0o111 != 0 {
				if err := os.Chmod(target, os.FileMode(header.Mode)&0o777); err != nil {
					return err
				}
			}
		default:
			// 符号链接 / 硬链接 / 设备等一律拒绝（fail-closed）。
			return fmt.Errorf("包内出现不支持的条目类型 %q（typeflag=%d）", header.Name, header.Typeflag)
		}
	}
}

func extractZip(r io.ReaderAt, dest string) error {
	budget := &extractBudget{}
	size := int64(1 << 62)
	if f, ok := r.(*os.File); ok {
		if fi, err := f.Stat(); err == nil {
			size = fi.Size()
		}
	}
	zr, err := zip.NewReader(r, size)
	if err != nil {
		return fmt.Errorf("打开 zip 失败：%v", err)
	}
	for _, entry := range zr.File {
		if entry.FileInfo().IsDir() {
			target, err := safeJoin(dest, entry.Name)
			if err != nil {
				return err
			}
			if err := os.MkdirAll(target, 0o755); err != nil {
				return err
			}
			continue
		}
		if !entry.FileInfo().Mode().IsRegular() {
			return fmt.Errorf("包内出现不支持的条目 %q（非普通文件）", entry.Name)
		}
		target, err := safeJoin(dest, entry.Name)
		if err != nil {
			return err
		}
		if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
			return err
		}
		src, err := entry.Open()
		if err != nil {
			return err
		}
		out, err := os.OpenFile(target, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, entry.FileInfo().Mode()&0o777)
		if err != nil {
			_ = src.Close()
			return err
		}
		written, copyErr := io.Copy(budget.writer(out), src)
		closeErr := out.Close()
		srcErr := src.Close()
		if copyErr != nil || closeErr != nil || srcErr != nil {
			return fmt.Errorf("解包 %q 失败", entry.Name)
		}
		if written >= extractFileMaxBytes {
			return fmt.Errorf("包内条目 %q 超过单文件上限", entry.Name)
		}
	}
	return nil
}

// --- layout helpers --------------------------------------------------------

func managedNodeName() string {
	if runtime.GOOS == "windows" {
		return "node.exe"
	}
	return "node"
}

func managedShimName() string {
	if runtime.GOOS == "windows" {
		return "playwright.cmd"
	}
	return "playwright"
}

// findRootWith returns the staging subdir that directly contains wanted (the
// archive root itself, or its single top-level directory — packagers may or
// may not wrap contents in a versioned folder). wanted may be a file (node
// binary) or a directory (playwright's node_modules).
func findRootWith(staging, wanted string) (string, error) {
	if entryExists(filepath.Join(staging, wanted)) {
		return staging, nil
	}
	entries, err := os.ReadDir(staging)
	if err != nil {
		return "", err
	}
	dirs := 0
	single := ""
	for _, entry := range entries {
		if !entry.IsDir() {
			continue
		}
		dirs++
		single = entry.Name()
	}
	if dirs == 1 && entryExists(filepath.Join(staging, single, wanted)) {
		return filepath.Join(staging, single), nil
	}
	return "", fmt.Errorf("找不到 %s", wanted)
}

// swapVerified replaces target (…/current) with src and keeps the previous
// tree until the post-install verification passes: a bad package must never
// overwrite the last known-good install, and a failed verify rolls back
// (WHTEST-1652). The backup lives beside target and is removed on success.
func (in *installer) swapVerified(ctx context.Context, target, src string, verify func(context.Context) (string, error)) error {
	backup := target + ".backup"
	_ = os.RemoveAll(backup)
	hadOld := false
	if _, err := os.Stat(target); err == nil {
		if err := os.Rename(target, backup); err != nil {
			return err
		}
		hadOld = true
	}
	if err := os.MkdirAll(filepath.Dir(target), 0o700); err != nil {
		return err
	}
	if err := os.Rename(src, target); err != nil {
		if hadOld {
			_ = os.Rename(backup, target)
		}
		return err
	}
	if _, err := verify(ctx); err != nil {
		_ = os.RemoveAll(target)
		if hadOld {
			if rerr := os.Rename(backup, target); rerr != nil {
				return fmt.Errorf("自检失败且回滚失败：%v（原安装备份保留在 %s）", err, backup)
			}
		}
		return fmt.Errorf("装后自检失败：%v", err)
	}
	_ = os.RemoveAll(backup)
	return nil
}

func latestChromiumTag(browsers string) string {
	entries, err := os.ReadDir(browsers)
	if err != nil {
		return ""
	}
	bestName, bestTag := "", -1
	for _, entry := range entries {
		name := entry.Name()
		if !entry.IsDir() || !strings.HasPrefix(name, "chromium-") {
			continue
		}
		tag := 0
		if _, err := fmt.Sscanf(strings.TrimPrefix(name, "chromium-"), "%d", &tag); err != nil {
			continue
		}
		if tag >= bestTag {
			bestTag = tag
			bestName = name
		}
	}
	return bestName
}

func fileExists(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir()
}

// entryExists reports whether path exists as a file or directory (playwright's
// node_modules is a directory; fileExists would reject it).
func entryExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

// managedVerifyEnv puts the platform-provisioned Node dir first on PATH for
// post-install verification: a playwright shim shells out to bare `node`, which
// only resolves from the managed dir when Node.js was provisioned by env.init
// and is not on the host PATH (exec.run applies the same PATH rule).
func managedVerifyEnv(envDir string) []string {
	nodeDir := filepath.Join(envDir, dirNodejs, currentLinkName)
	base := os.Environ()
	if info, err := os.Stat(nodeDir); err != nil || !info.IsDir() {
		return base
	}
	out := make([]string, 0, len(base)+1)
	patched := false
	for _, entry := range base {
		key, value, ok := strings.Cut(entry, "=")
		isPath := key == "PATH"
		if runtime.GOOS == "windows" {
			isPath = strings.EqualFold(key, "PATH")
		}
		if ok && isPath {
			entry = "PATH=" + nodeDir + string(os.PathListSeparator) + value
			patched = true
		}
		out = append(out, entry)
	}
	if !patched {
		out = append(out, "PATH="+nodeDir)
	}
	return out
}
