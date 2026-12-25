// Package policy implements local non-relaxable host execution guardrails
// (Path Jail, command denylist, env allowlist, read-only & shell toggles).
package policy

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"

	"gopkg.in/yaml.v3"
)

const (
	defaultMaxTimeoutSeconds = 300
	minTimeoutSeconds        = 5
	maxTimeoutSeconds        = 3600
	defaultMaxOutputBytes    = 1_048_576
	defaultMaxFileBytes      = 8_388_608
	minSizeBytes             = 4096
)

// DefaultCommandDenylist blocks catastrophic or cloud-metadata commands locally.
var DefaultCommandDenylist = []string{
	`(^|\s)rm\s+-rf\s+/`,
	`(^|\s)(format-volume|mkfs|shutdown|reboot|poweroff)\b`,
	`remove-item\b[^\n]*-recurse[^\n]*\b[a-z]:\\(\s|$)`,
	`169\.254\.169\.254`,
}

// DefaultEnvAllowlist prevents leaking host secrets (DB creds, cloud keys, tokens).
var DefaultEnvAllowlist = []string{
	"PATH",
	"PATHEXT",
	"SYSTEMROOT",
	"COMSPEC",
	"WINDIR",
	"TEMP",
	"TMP",
	"USERPROFILE",
	"USERNAME",
	"HOMEDRIVE",
	"HOMEPATH",
	"APPDATA",
	"LOCALAPPDATA",
	"PROGRAMDATA",
	"PROGRAMFILES",
	"PROGRAMFILES(X86)",
	"HOME",
	"LANG",
	"LC_ALL",
	"TERM",
}

var winDrivePrefixRe = regexp.MustCompile(`^[A-Za-z]:`)

// PolicyError marks a request rejected by local node security policy.
type PolicyError struct {
	Message string
}

func (e *PolicyError) Error() string {
	return e.Message
}

// Config configures a local node policy. AllowShell uses *bool so omitted YAML defaults to true.
type Config struct {
	AllowedRoots          []string `yaml:"allowedRoots"`
	Workdir               string   `yaml:"workdir,omitempty"`
	ReadOnly              bool     `yaml:"readOnly"`
	AllowShell            *bool    `yaml:"allowShell,omitempty"`
	CommandDenylist       []string `yaml:"commandDenylist"`
	EnvAllowlist          []string `yaml:"envAllowlist"`
	MaxExecTimeoutSeconds int      `yaml:"maxExecTimeoutSeconds"`
	MaxOutputBytes        int      `yaml:"maxOutputBytes"`
	MaxFileBytes          int      `yaml:"maxFileBytes"`
}

// Policy enforces local Path Jail, command denylist, and minimal env filtering.
type Policy struct {
	AllowedRoots          []string
	Workdir               string
	ReadOnly              bool
	AllowShell            bool
	CommandDenylist       []string
	EnvAllowlist          []string
	MaxExecTimeoutSeconds int
	MaxOutputBytes        int
	MaxFileBytes          int

	fromConfig  bool
	denyRegexes []*regexp.Regexp
	envAllowSet map[string]struct{}
}

// IsUNCPath reports whether raw starts with a Windows UNC prefix (\\server\share or //server/share).
func IsUNCPath(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	return strings.HasPrefix(trimmed, `\\`) || strings.HasPrefix(trimmed, `//`)
}

// DefaultRoot resolves the default allowed root directory, avoiding Windows UNC paths when possible.
func DefaultRoot() (string, error) {
	return resolveDefaultRoot(runtime.GOOS, os.Getwd, os.UserHomeDir, os.Getenv)
}

func resolveDefaultRoot(
	goos string,
	getwd func() (string, error),
	userHome func() (string, error),
	getenv func(string) string,
) (string, error) {
	cwd, err := getwd()
	if goos != "windows" {
		return cwd, err
	}
	if err == nil && strings.TrimSpace(cwd) != "" && !IsUNCPath(cwd) {
		return cwd, nil
	}
	if home, homeErr := userHome(); homeErr == nil {
		if trimmed := strings.TrimSpace(home); trimmed != "" && !IsUNCPath(trimmed) {
			return trimmed, nil
		}
	}
	if up := strings.TrimSpace(getenv("USERPROFILE")); up != "" && !IsUNCPath(up) {
		return up, nil
	}
	if sd := strings.TrimSpace(getenv("SystemDrive")); sd != "" {
		if !strings.HasSuffix(sd, `\`) && !strings.HasSuffix(sd, `/`) {
			sd += `\`
		}
		if !IsUNCPath(sd) {
			return sd, nil
		}
	}
	if err == nil && strings.TrimSpace(cwd) != "" {
		return cwd, nil
	}
	return "", err
}

// PreferredWorkdir selects the best default working directory from allowed roots.
func PreferredWorkdir(roots []string) string {
	return selectPreferredWorkdir(runtime.GOOS, roots)
}

func selectPreferredWorkdir(goos string, roots []string) string {
	if len(roots) == 0 {
		return ""
	}
	if goos == "windows" {
		for _, root := range roots {
			if !IsUNCPath(root) {
				return root
			}
		}
	}
	return roots[0]
}

// LoadFromFile parses and normalizes a YAML node-policy file.
func LoadFromFile(path string) (*Policy, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read policy file %q: %w", path, err)
	}
	var cfg Config
	if err := yaml.Unmarshal(raw, &cfg); err != nil {
		return nil, fmt.Errorf("parse policy yaml %q: %w", path, err)
	}
	p, err := New(cfg)
	if err != nil {
		return nil, err
	}
	p.fromConfig = true
	return p, nil
}

// New constructs and validates a Policy from Config.
func New(cfg Config) (*Policy, error) {
	rawRoots := make([]string, 0, len(cfg.AllowedRoots))
	for _, r := range cfg.AllowedRoots {
		trimmed := strings.TrimSpace(r)
		if trimmed != "" {
			rawRoots = append(rawRoots, trimmed)
		}
	}
	if len(rawRoots) == 0 {
		cwd, err := DefaultRoot()
		if err != nil {
			return nil, fmt.Errorf("resolve default working directory: %w", err)
		}
		rawRoots = []string{cwd}
	}

	normalizedRoots := make([]string, 0, len(rawRoots))
	seen := make(map[string]struct{}, len(rawRoots))
	for _, root := range rawRoots {
		resolved, err := resolveRealPath(root)
		if err != nil {
			return nil, fmt.Errorf("invalid allowedRoot %q: %w", root, err)
		}
		key := canonicalPathKey(resolved)
		if _, ok := seen[key]; ok {
			continue
		}
		seen[key] = struct{}{}
		normalizedRoots = append(normalizedRoots, resolved)
	}

	allowShell := true
	if cfg.AllowShell != nil {
		allowShell = *cfg.AllowShell
	}

	denylist := make([]string, 0)
	for _, pat := range cfg.CommandDenylist {
		if trimmed := strings.TrimSpace(pat); trimmed != "" {
			denylist = append(denylist, trimmed)
		}
	}
	if len(denylist) == 0 && cfg.CommandDenylist == nil {
		denylist = append(denylist, DefaultCommandDenylist...)
	}

	denyRegexes := make([]*regexp.Regexp, 0, len(denylist))
	for _, pat := range denylist {
		compiled, err := regexp.Compile("(?i)(?:" + pat + ")")
		if err != nil {
			return nil, fmt.Errorf("invalid commandDenylist pattern %q: %w", pat, err)
		}
		denyRegexes = append(denyRegexes, compiled)
	}

	envList := make([]string, 0)
	for _, key := range cfg.EnvAllowlist {
		if trimmed := strings.TrimSpace(key); trimmed != "" {
			envList = append(envList, strings.ToUpper(trimmed))
		}
	}
	if len(envList) == 0 && cfg.EnvAllowlist == nil {
		envList = append(envList, DefaultEnvAllowlist...)
	}
	envAllowSet := make(map[string]struct{}, len(envList))
	for _, key := range envList {
		envAllowSet[strings.ToUpper(key)] = struct{}{}
	}

	maxTimeout := cfg.MaxExecTimeoutSeconds
	if maxTimeout <= 0 {
		maxTimeout = defaultMaxTimeoutSeconds
	}
	if maxTimeout < minTimeoutSeconds {
		maxTimeout = minTimeoutSeconds
	}
	if maxTimeout > maxTimeoutSeconds {
		maxTimeout = maxTimeoutSeconds
	}

	maxOutput := cfg.MaxOutputBytes
	if maxOutput <= 0 {
		maxOutput = defaultMaxOutputBytes
	}
	if maxOutput < minSizeBytes {
		maxOutput = minSizeBytes
	}

	maxFile := cfg.MaxFileBytes
	if maxFile <= 0 {
		maxFile = defaultMaxFileBytes
	}
	if maxFile < minSizeBytes {
		maxFile = minSizeBytes
	}

	p := &Policy{
		AllowedRoots:          normalizedRoots,
		Workdir:               selectPreferredWorkdir(runtime.GOOS, normalizedRoots),
		ReadOnly:              cfg.ReadOnly,
		AllowShell:            allowShell,
		CommandDenylist:       denylist,
		EnvAllowlist:          envList,
		MaxExecTimeoutSeconds: maxTimeout,
		MaxOutputBytes:        maxOutput,
		MaxFileBytes:          maxFile,
		denyRegexes:           denyRegexes,
		envAllowSet:           envAllowSet,
	}

	if wd := strings.TrimSpace(cfg.Workdir); wd != "" {
		resolvedWD, err := p.ResolvePath(wd)
		if err != nil {
			return nil, fmt.Errorf("workdir %q must reside within allowedRoots: %w", wd, err)
		}
		// 显式配置的 workdir 一律照单全收（含 UNC）：UNC 执行已放行（WHTEST-1016），
		// 不再静默改写为首个非 UNC 根目录，避免破坏依赖网络路径的存量执行方式。
		p.Workdir = resolvedWD
	}

	return p, nil
}

// ApplyCLIOverrides tightens policy with CLI flags.
// If policy was loaded from node-policy.yaml, CLI roots cannot expand beyond YAML allowedRoots.
func (p *Policy) ApplyCLIOverrides(roots []string, workdir string, readOnly bool) error {
	if readOnly {
		p.ReadOnly = true
	}

	cleanRoots := make([]string, 0, len(roots))
	for _, r := range roots {
		if t := strings.TrimSpace(r); t != "" {
			cleanRoots = append(cleanRoots, t)
		}
	}

	if len(cleanRoots) > 0 {
		resolvedRoots := make([]string, 0, len(cleanRoots))
		seen := make(map[string]struct{}, len(cleanRoots))
		for _, root := range cleanRoots {
			resolved, err := resolveRealPath(root)
			if err != nil {
				return &PolicyError{Message: fmt.Sprintf("invalid --root %q: %v", root, err)}
			}
			if p.fromConfig && !p.isWithinAllowedRoots(resolved) {
				return &PolicyError{
					Message: fmt.Sprintf("--root %q cannot expand outside configured node-policy.yaml allowedRoots (%v)", root, p.AllowedRoots),
				}
			}
			key := canonicalPathKey(resolved)
			if _, ok := seen[key]; ok {
				continue
			}
			seen[key] = struct{}{}
			resolvedRoots = append(resolvedRoots, resolved)
		}
		p.AllowedRoots = resolvedRoots
		if !p.isWithinAllowedRoots(p.Workdir) {
			p.Workdir = selectPreferredWorkdir(runtime.GOOS, p.AllowedRoots)
		}
	}

	if wd := strings.TrimSpace(workdir); wd != "" {
		resolvedWD, err := p.ResolvePath(wd)
		if err != nil {
			return err
		}
		p.Workdir = resolvedWD
	}

	return nil
}

// CanExecuteShell reports whether shell execution is permitted by local guardrails.
func (p *Policy) CanExecuteShell() bool {
	return !p.ReadOnly && p.AllowShell
}

// ResolvePath verifies rawPath (or empty -> Workdir) stays strictly inside AllowedRoots.
func (p *Policy) ResolvePath(rawPath string) (string, error) {
	text := strings.TrimSpace(rawPath)
	if text == "" {
		return p.Workdir, nil
	}

	if runtime.GOOS != "windows" {
		if winDrivePrefixRe.MatchString(text) || strings.HasPrefix(text, `\\`) {
			return "", &PolicyError{
				Message: fmt.Sprintf("路径 %q 超出节点允许根目录范围：%v", rawPath, p.AllowedRoots),
			}
		}
		if strings.Contains(text, `\`) {
			altText := strings.ReplaceAll(text, `\`, "/")
			if _, err := p.resolveSingle(altText, rawPath); err != nil {
				return "", err
			}
		}
	}

	return p.resolveSingle(text, rawPath)
}

func (p *Policy) resolveSingle(candidateInput, displayInput string) (string, error) {
	candidate := candidateInput
	if !filepath.IsAbs(candidate) {
		candidate = filepath.Join(p.Workdir, candidate)
	}
	resolved, err := resolveRealPath(candidate)
	if err != nil {
		return "", err
	}
	if !p.isWithinAllowedRoots(resolved) {
		return "", &PolicyError{
			Message: fmt.Sprintf("路径 %q 超出节点允许根目录范围：%v", displayInput, p.AllowedRoots),
		}
	}
	return resolved, nil
}

// IsAllowedRoot returns true when resolved matches one of the configured root directories itself.
func (p *Policy) IsAllowedRoot(resolved string) bool {
	key := canonicalPathKey(resolved)
	for _, root := range p.AllowedRoots {
		if canonicalPathKey(root) == key {
			return true
		}
	}
	return false
}

// CheckCommand enforces CommandDenylist against argv.
func (p *Policy) CheckCommand(argv []string) error {
	if len(argv) == 0 {
		return &PolicyError{Message: "exec.run requires non-empty command argv list"}
	}
	joined := strings.Join(argv, " ")
	for _, re := range p.denyRegexes {
		if re.MatchString(joined) {
			return &PolicyError{
				Message: fmt.Sprintf("命令命中节点本地禁止规则，已被拦截：%s", re.String()),
			}
		}
		for _, arg := range argv {
			if re.MatchString(arg) {
				return &PolicyError{
					Message: fmt.Sprintf("命令命中节点本地禁止规则，已被拦截：%s", re.String()),
				}
			}
		}
	}
	return nil
}

// FilteredEnv filters process environment variables through EnvAllowlist.
func (p *Policy) FilteredEnv(environ []string) []string {
	out := make([]string, 0, len(environ))
	for _, entry := range environ {
		k, _, ok := strings.Cut(entry, "=")
		if !ok {
			continue
		}
		if _, allowed := p.envAllowSet[strings.ToUpper(k)]; allowed {
			out = append(out, entry)
		}
	}
	return out
}

func (p *Policy) isWithinAllowedRoots(resolved string) bool {
	for _, root := range p.AllowedRoots {
		rNorm := root
		tNorm := resolved
		if runtime.GOOS == "windows" {
			rNorm = strings.ToLower(root)
			tNorm = strings.ToLower(resolved)
		}
		rel, err := filepath.Rel(rNorm, tNorm)
		if err != nil {
			continue
		}
		if rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))) {
			return true
		}
	}
	return false
}

func canonicalPathKey(path string) string {
	clean := filepath.Clean(path)
	if runtime.GOOS == "windows" {
		return strings.ToLower(clean)
	}
	return clean
}

// resolveRealPath resolves symlinks safely even if the leaf file/dir does not exist yet,
// while rejecting dangling symlinks so a broken symlink cannot smuggle writes outside roots.
func resolveRealPath(raw string) (string, error) {
	absPath, err := filepath.Abs(raw)
	if err != nil {
		return "", &PolicyError{Message: fmt.Sprintf("无法规范化路径 %q: %v", raw, err)}
	}
	absPath = filepath.Clean(absPath)

	if _, lerr := os.Lstat(absPath); lerr == nil {
		resolved, err := filepath.EvalSymlinks(absPath)
		if err != nil {
			return "", &PolicyError{Message: fmt.Sprintf("路径 %q 包含无效或悬空符号链接: %v", raw, err)}
		}
		return filepath.Clean(resolved), nil
	} else if !os.IsNotExist(lerr) {
		return "", &PolicyError{Message: fmt.Sprintf("无法检查路径 %q: %v", raw, lerr)}
	}

	cur := absPath
	var tail []string
	for {
		parent := filepath.Dir(cur)
		base := filepath.Base(cur)
		if parent == cur {
			break
		}
		tail = append(tail, base)
		cur = parent

		if _, lerr := os.Lstat(cur); lerr == nil {
			resolvedAncestor, err := filepath.EvalSymlinks(cur)
			if err != nil {
				return "", &PolicyError{Message: fmt.Sprintf("路径 %q 上级包含悬空符号链接: %v", raw, err)}
			}
			full := resolvedAncestor
			for i := len(tail) - 1; i >= 0; i-- {
				full = filepath.Join(full, tail[i])
			}
			return filepath.Clean(full), nil
		} else if !os.IsNotExist(lerr) {
			return "", &PolicyError{Message: fmt.Sprintf("无法检查路径 %q: %v", raw, lerr)}
		}
	}

	resolved, err := filepath.EvalSymlinks(cur)
	if err != nil {
		return "", &PolicyError{Message: fmt.Sprintf("路径 %q 无法解析: %v", raw, err)}
	}
	for i := len(tail) - 1; i >= 0; i-- {
		resolved = filepath.Join(resolved, tail[i])
	}
	return filepath.Clean(resolved), nil
}

// DefaultPolicyYAML renders an editable starter node-policy.yaml document.
func DefaultPolicyYAML(roots []string) (string, error) {
	cleanRoots := make([]string, 0, len(roots))
	for _, r := range roots {
		if t := strings.TrimSpace(r); t != "" {
			cleanRoots = append(cleanRoots, t)
		}
	}
	if len(cleanRoots) == 0 {
		cwd, err := DefaultRoot()
		if err != nil {
			cwd = "."
		}
		cleanRoots = []string{cwd}
	}
	allowShell := true
	cfg := Config{
		AllowedRoots:          cleanRoots,
		Workdir:               selectPreferredWorkdir(runtime.GOOS, cleanRoots),
		ReadOnly:              false,
		AllowShell:            &allowShell,
		CommandDenylist:       append([]string(nil), DefaultCommandDenylist...),
		EnvAllowlist:          append([]string(nil), DefaultEnvAllowlist...),
		MaxExecTimeoutSeconds: defaultMaxTimeoutSeconds,
		MaxOutputBytes:        defaultMaxOutputBytes,
		MaxFileBytes:          defaultMaxFileBytes,
	}
	raw, err := yaml.Marshal(&cfg)
	if err != nil {
		return "", err
	}
	header := "# WHartTest Execution Node local security policy (cannot be relaxed remotely).\n"
	return header + string(raw), nil
}

// DefaultPolicyPath returns the sibling node-policy.yaml path next to stateFile.
func DefaultPolicyPath(stateFile string) string {
	clean := strings.TrimSpace(stateFile)
	if clean == "" {
		return "node-policy.yaml"
	}
	return filepath.Join(filepath.Dir(clean), "node-policy.yaml")
}

// SaveToFile writes p as YAML atomically with restrictive permissions (0600).
func (p *Policy) SaveToFile(path string) error {
	cleanPath := strings.TrimSpace(path)
	if cleanPath == "" {
		return fmt.Errorf("policy file path cannot be empty")
	}
	dir := filepath.Dir(cleanPath)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("create policy dir %q: %w", dir, err)
	}

	allowShell := p.AllowShell
	cfg := Config{
		AllowedRoots:          append([]string(nil), p.AllowedRoots...),
		Workdir:               p.Workdir,
		ReadOnly:              p.ReadOnly,
		AllowShell:            &allowShell,
		CommandDenylist:       append([]string(nil), p.CommandDenylist...),
		EnvAllowlist:          append([]string(nil), p.EnvAllowlist...),
		MaxExecTimeoutSeconds: p.MaxExecTimeoutSeconds,
		MaxOutputBytes:        p.MaxOutputBytes,
		MaxFileBytes:          p.MaxFileBytes,
	}
	raw, err := yaml.Marshal(&cfg)
	if err != nil {
		return fmt.Errorf("marshal policy yaml: %w", err)
	}
	content := append([]byte("# WHartTest Execution Node local security policy (cannot be relaxed remotely).\n"), raw...)

	tmp, err := os.CreateTemp(dir, ".node-policy-*.tmp")
	if err != nil {
		return fmt.Errorf("create temp policy file: %w", err)
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()

	if _, err := tmp.Write(content); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("write temp policy file: %w", err)
	}
	if err := tmp.Chmod(0o600); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("chmod temp policy file: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("sync temp policy file: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("close temp policy file: %w", err)
	}
	if err := os.Rename(tmpName, cleanPath); err != nil {
		return fmt.Errorf("rename policy file: %w", err)
	}
	cleanup = false
	_ = os.Chmod(cleanPath, 0o600)
	return nil
}
