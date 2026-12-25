// Package fsops handles JSON-RPC 2.0 fs.* filesystem primitives confined by policy.Policy.
package fsops

import (
	"encoding/base64"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
)

const maxRecursiveListEntries = 500

// Handler serves fs.* RPC calls bounded by a local Policy.
type Handler struct {
	policy *policy.Policy
}

// New creates a Handler guarded by p.
func New(p *policy.Policy) *Handler {
	return &Handler{policy: p}
}

// StatResult matches WHartTest node fs.stat response shape.
type StatResult struct {
	Exists    bool    `json:"exists"`
	Name      string  `json:"name,omitempty"`
	IsDir     *bool   `json:"isDir,omitempty"`
	SizeBytes *int64  `json:"sizeBytes,omitempty"`
	Mtime     float64 `json:"mtime,omitempty"`
}

// ListEntry represents an item returned by fs.list.
type ListEntry struct {
	Name      string  `json:"name"`
	IsDir     bool    `json:"isDir"`
	SizeBytes *int64  `json:"sizeBytes"`
	Mtime     float64 `json:"mtime"`
}

// GetCwd handles fs.getcwd.
func (h *Handler) GetCwd() map[string]any {
	return map[string]any{"cwd": h.policy.Workdir}
}

// ExpandUser handles fs.expanduser, ensuring expanded paths remain inside AllowedRoots.
func (h *Handler) ExpandUser(rawPath string) (map[string]any, error) {
	expanded := strings.TrimSpace(rawPath)
	if expanded == "~" || strings.HasPrefix(expanded, "~/") || strings.HasPrefix(expanded, `~\`) {
		home, err := os.UserHomeDir()
		if err != nil {
			return nil, fmt.Errorf("resolve home directory: %w", err)
		}
		if expanded == "~" {
			expanded = home
		} else {
			expanded = filepath.Join(home, expanded[2:])
		}
	}
	resolved, err := h.policy.ResolvePath(expanded)
	if err != nil {
		return nil, err
	}
	return map[string]any{"path": resolved}, nil
}

// Stat handles fs.stat.
func (h *Handler) Stat(rawPath string) (StatResult, error) {
	target, err := h.policy.ResolvePath(rawPath)
	if err != nil {
		return StatResult{}, err
	}
	info, err := os.Stat(target)
	if err != nil {
		if os.IsNotExist(err) {
			return StatResult{Exists: false}, nil
		}
		return StatResult{}, err
	}
	name := filepath.Base(target)
	if name == "" || name == "." {
		name = target
	}
	isDir := info.IsDir()
	var sizePtr *int64
	if !isDir {
		sz := info.Size()
		sizePtr = &sz
	}
	return StatResult{
		Exists:    true,
		Name:      name,
		IsDir:     &isDir,
		SizeBytes: sizePtr,
		Mtime:     float64(info.ModTime().UnixNano()) / 1e9,
	}, nil
}

// List handles fs.list (flat or recursive up to 500 entries), skipping symlink escapes.
func (h *Handler) List(rawPath string, recursive bool) (map[string]any, error) {
	input := strings.TrimSpace(rawPath)
	if input == "" {
		input = h.policy.Workdir
	}
	target, err := h.policy.ResolvePath(input)
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(target)
	if err != nil || !info.IsDir() {
		return map[string]any{"entries": []ListEntry{}}, nil
	}

	entries := make([]ListEntry, 0)
	if recursive {
		walkErr := filepath.WalkDir(target, func(fullPath string, d fs.DirEntry, walkItemErr error) error {
			if walkItemErr != nil {
				return nil
			}
			if len(entries) >= maxRecursiveListEntries {
				return fs.SkipAll
			}
			if fullPath == target {
				return nil
			}
			// Never leak or traverse symlinks pointing outside AllowedRoots.
			if d.Type()&os.ModeSymlink != 0 {
				if _, err := h.policy.ResolvePath(fullPath); err != nil {
					if d.IsDir() {
						return filepath.SkipDir
					}
					return nil
				}
			}
			st, err := os.Stat(fullPath)
			if err != nil || st.IsDir() {
				return nil
			}
			rel, err := filepath.Rel(target, fullPath)
			if err != nil {
				return nil
			}
			sz := st.Size()
			entries = append(entries, ListEntry{
				Name:      rel,
				IsDir:     false,
				SizeBytes: &sz,
				Mtime:     float64(st.ModTime().UnixNano()) / 1e9,
			})
			return nil
		})
		if walkErr != nil && !errors.Is(walkErr, fs.SkipAll) {
			return nil, walkErr
		}
		return map[string]any{"entries": entries}, nil
	}

	dirItems, err := os.ReadDir(target)
	if err != nil {
		return nil, err
	}
	for _, item := range dirItems {
		fullPath := filepath.Join(target, item.Name())
		// Skip broken symlinks or symlinks resolving outside AllowedRoots.
		if _, err := h.policy.ResolvePath(fullPath); err != nil {
			continue
		}
		st, err := os.Stat(fullPath)
		if err != nil {
			continue
		}
		isDir := st.IsDir()
		var sizePtr *int64
		if !isDir {
			sz := st.Size()
			sizePtr = &sz
		}
		entries = append(entries, ListEntry{
			Name:      item.Name(),
			IsDir:     isDir,
			SizeBytes: sizePtr,
			Mtime:     float64(st.ModTime().UnixNano()) / 1e9,
		})
	}
	sort.Slice(entries, func(i, j int) bool {
		if entries[i].IsDir != entries[j].IsDir {
			return entries[i].IsDir
		}
		return strings.ToLower(entries[i].Name) < strings.ToLower(entries[j].Name)
	})
	return map[string]any{"entries": entries}, nil
}

// Read handles fs.read with MaxFileBytes guard.
func (h *Handler) Read(rawPath string) (map[string]any, error) {
	if strings.TrimSpace(rawPath) == "" {
		return nil, errors.New("fs.read requires path")
	}
	target, err := h.policy.ResolvePath(rawPath)
	if err != nil {
		return nil, err
	}
	st, err := os.Stat(target)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, fmt.Errorf("文件不存在：%s", target)
		}
		return nil, err
	}
	if st.IsDir() {
		return nil, fmt.Errorf("目标路径是目录而非文件：%s", target)
	}
	if st.Size() > int64(h.policy.MaxFileBytes) {
		return nil, &policy.PolicyError{
			Message: fmt.Sprintf("文件体积超出限制（%d > %d 字节）：%s", st.Size(), h.policy.MaxFileBytes, target),
		}
	}
	data, err := os.ReadFile(target)
	if err != nil {
		return nil, err
	}
	return map[string]any{
		"contentB64": base64.StdEncoding.EncodeToString(data),
	}, nil
}

// Write handles fs.write, enforcing ReadOnly, Path Jail, and MaxFileBytes.
//
// mode is optional (variadic keeps every existing call site compile-compatible): only the
// octal strings "0600"/"0644" (or their numeric 384/420 forms) are accepted; empty falls back
// to 0644 with byte-identical legacy behavior. WHTEST-1407 goal files must land owner-only.
func (h *Handler) Write(rawPath, contentB64 string, mode ...string) (map[string]any, error) {
	if len(mode) > 1 {
		return nil, &policy.PolicyError{Message: "fs.write mode 最多只接受一个取值。"}
	}
	requested := ""
	if len(mode) == 1 {
		requested = mode[0]
	}
	return h.WriteWithMode(rawPath, contentB64, requested)
}

// WriteWithMode is Write with an explicit permission value; see Write for the accepted shapes.
func (h *Handler) WriteWithMode(rawPath, contentB64, mode string) (map[string]any, error) {
	if h.policy.ReadOnly {
		return nil, &policy.PolicyError{Message: "节点处于只读模式（readOnly=true），禁止写入文件。"}
	}
	perm, explicit, err := parseWriteFileMode(mode)
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(rawPath) == "" {
		return nil, &policy.PolicyError{Message: "fs.write requires explicit file path"}
	}
	target, err := h.policy.ResolvePath(rawPath)
	if err != nil {
		return nil, err
	}
	data, err := base64.StdEncoding.DecodeString(contentB64)
	if err != nil {
		return nil, fmt.Errorf("invalid contentB64: %w", err)
	}
	if len(data) > h.policy.MaxFileBytes {
		return nil, &policy.PolicyError{
			Message: fmt.Sprintf("写入体积超出限制（%d > %d 字节）", len(data), h.policy.MaxFileBytes),
		}
	}
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		return nil, err
	}
	if err := os.WriteFile(target, data, perm); err != nil {
		return nil, err
	}
	// os.WriteFile only applies perm at create time; an explicit mode must win over any
	// pre-existing file's mode so a requested 0600 can never silently stay world-readable.
	if explicit {
		if err := os.Chmod(target, perm); err != nil {
			return nil, err
		}
	}
	return map[string]any{
		"ok":    true,
		"bytes": len(data),
		"path":  target,
	}, nil
}

// parseWriteFileMode maps an explicit fs.write mode value to an os.FileMode.
//
// Fail-closed: anything besides 0600/0644 (octal strings "0600"/"0644" or their numeric
// 384/420 forms) is rejected — a typoed mode must never widen the file's permissions.
func parseWriteFileMode(raw string) (os.FileMode, bool, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return 0o644, false, nil
	}
	if trimmed == "0600" || trimmed == "0644" {
		parsed, _ := strconv.ParseUint(trimmed, 8, 32)
		return os.FileMode(parsed), true, nil
	}
	parsed, err := strconv.ParseUint(trimmed, 10, 32)
	if err != nil || (parsed != 0o600 && parsed != 0o644) {
		return 0, false, &policy.PolicyError{
			Message: fmt.Sprintf("fs.write mode 仅接受 0600/0644，收到：%q", trimmed),
		}
	}
	return os.FileMode(parsed), true, nil
}

// Delete handles fs.delete while blocking ReadOnly mode and root deletion.
func (h *Handler) Delete(rawPath string) (map[string]any, error) {
	if h.policy.ReadOnly {
		return nil, &policy.PolicyError{Message: "节点处于只读模式（readOnly=true），禁止删除文件。"}
	}
	if strings.TrimSpace(rawPath) == "" {
		return nil, &policy.PolicyError{Message: "fs.delete requires explicit target path"}
	}
	target, err := h.policy.ResolvePath(rawPath)
	if err != nil {
		return nil, err
	}
	if h.policy.IsAllowedRoot(target) {
		return nil, &policy.PolicyError{Message: fmt.Sprintf("禁止删除节点允许根目录本身：%s", target)}
	}
	if err := os.RemoveAll(target); err != nil {
		return nil, err
	}
	return map[string]any{"ok": true}, nil
}
