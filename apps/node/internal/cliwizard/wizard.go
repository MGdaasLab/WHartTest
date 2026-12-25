// Package cliwizard implements the interactive terminal setup wizard for headless hosts.
package cliwizard

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/host"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/state"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/tunnel"
)

// Result holds validated configuration ready to connect the WS tunnel.
type Result struct {
	ServerURL   string
	NodeToken   string
	NodeID      string
	DisplayName string
	Policy      *policy.Policy
}

// Run interactively collects configuration or reuses saved credentials on headless terminals.
func Run(
	ctx context.Context,
	in io.Reader,
	out io.Writer,
	stateFile string,
	policyFile string,
) (Result, error) {
	if strings.TrimSpace(stateFile) == "" {
		stateFile = state.DefaultStatePath()
	}
	if strings.TrimSpace(policyFile) == "" {
		policyFile = policy.DefaultPolicyPath(stateFile)
	}

	reader := bufio.NewReader(in)
	prof := host.Detect()

	// Fast path when stateFile already exists.
	if _, statErr := os.Stat(stateFile); statErr == nil {
		saved, err := state.Load(stateFile)
		if err == nil && saved.NodeToken != "" {
			fmt.Fprintf(
				out,
				"检测到已保存节点凭证：nodeId=%s name=%s server=%s\n",
				saved.NodeID,
				saved.Name,
				saved.Server,
			)
			reuse, err := promptYesNo(reader, out, "使用已保存凭证直接连接？[Y/n]: ", true)
			if err != nil {
				return Result{}, err
			}
			if reuse {
				pol, err := loadOrPromptPolicy(reader, out, policyFile)
				if err != nil {
					return Result{}, err
				}
				server := saved.Server
				if server == "" {
					server = "http://127.0.0.1:8080"
				}
				displayName := saved.Name
				if displayName == "" || displayName == saved.NodeID {
					displayName = prof.Hostname
				}
				return Result{
					ServerURL:   server,
					NodeToken:   saved.NodeToken,
					NodeID:      saved.NodeID,
					DisplayName: displayName,
					Policy:      pol,
				}, nil
			}
		}
	}

	serverURL, err := promptLine(reader, out, "控制面地址 (默认 http://127.0.0.1:8080): ")
	if err != nil {
		return Result{}, err
	}
	if serverURL == "" {
		serverURL = "http://127.0.0.1:8080"
	}
	if _, err := tunnel.WSURLFromHTTP(serverURL); err != nil {
		return Result{}, fmt.Errorf("无效控制面地址：%w", err)
	}

	var regToken string
	for regToken == "" {
		regToken, err = promptLine(reader, out, "一次性注册令牌 (--token): ")
		if err != nil {
			return Result{}, err
		}
		if regToken == "" {
			fmt.Fprintln(out, "注册令牌不能为空，请从平台「执行节点 → 接入节点」复制。")
		}
	}

	cwd, cwdErr := policy.DefaultRoot()
	if cwdErr != nil {
		cwd = "."
	}
	rootsRaw, err := promptLine(reader, out, fmt.Sprintf("允许访问目录（逗号分隔，默认 %s）: ", cwd))
	if err != nil {
		return Result{}, err
	}
	roots := splitCommaPaths(rootsRaw)
	if len(roots) == 0 {
		roots = []string{cwd}
	}

	displayName, err := promptLine(reader, out, "节点显示名称（留空沿用令牌标签/主机名）: ")
	if err != nil {
		return Result{}, err
	}

	readOnly, err := promptYesNo(reader, out, "启用只读模式（禁止写文件与 Shell）[y/N]: ", false)
	if err != nil {
		return Result{}, err
	}
	allowShell := false
	if !readOnly {
		allowShell, err = promptYesNo(reader, out, "允许执行 Shell [Y/n]: ", true)
		if err != nil {
			return Result{}, err
		}
	}

	pol, err := policy.New(policy.Config{
		AllowedRoots: roots,
		ReadOnly:     readOnly,
		AllowShell:   &allowShell,
	})
	if err != nil {
		return Result{}, fmt.Errorf("本地目录策略无效：%w", err)
	}

	regCtx, cancelReg := context.WithTimeout(ctx, 20*time.Second)
	reg, regErr := tunnel.Register(regCtx, serverURL, regToken, displayName, prof)
	cancelReg()
	if regErr != nil {
		return Result{}, regErr
	}

	resolvedName := strings.TrimSpace(displayName)
	if resolvedName == "" {
		if reg.Name != "" && reg.Name != reg.NodeID {
			resolvedName = reg.Name
		} else {
			resolvedName = prof.Hostname
		}
	}

	if err := pol.SaveToFile(policyFile); err != nil {
		return Result{}, fmt.Errorf("保存本地策略失败：%w", err)
	}
	saved := state.NodeState{
		Server:       strings.TrimRight(serverURL, "/"),
		NodeID:       reg.NodeID,
		NodeToken:    reg.NodeToken,
		TenantID:     reg.TenantID,
		ProjectID:    reg.ProjectID,
		Name:         resolvedName,
		RegisteredAt: time.Now().UTC().Format(time.RFC3339),
	}
	if err := state.Save(stateFile, saved); err != nil {
		return Result{}, fmt.Errorf("保存节点凭据失败：%w", err)
	}

	fmt.Fprintf(out, "节点注册成功：nodeId=%s（凭据已保存至 %s）\n", saved.NodeID, stateFile)
	return Result{
		ServerURL:   saved.Server,
		NodeToken:   saved.NodeToken,
		NodeID:      saved.NodeID,
		DisplayName: saved.Name,
		Policy:      pol,
	}, nil
}

func loadOrPromptPolicy(reader *bufio.Reader, out io.Writer, policyFile string) (*policy.Policy, error) {
	if _, statErr := os.Stat(policyFile); statErr == nil {
		pol, err := policy.LoadFromFile(policyFile)
		if err == nil {
			return pol, nil
		}
		fmt.Fprintf(out, "读取策略文件 %s 失败（%v），请重新指定根目录。\n", policyFile, err)
	}
	cwd, err := policy.DefaultRoot()
	if err != nil {
		cwd = "."
	}
	rootsRaw, err := promptLine(reader, out, fmt.Sprintf("允许访问目录（逗号分隔，默认 %s）: ", cwd))
	if err != nil {
		return nil, err
	}
	roots := splitCommaPaths(rootsRaw)
	if len(roots) == 0 {
		roots = []string{cwd}
	}
	pol, err := policy.New(policy.Config{AllowedRoots: roots})
	if err != nil {
		return nil, err
	}
	_ = pol.SaveToFile(policyFile)
	return pol, nil
}

func promptLine(reader *bufio.Reader, out io.Writer, prompt string) (string, error) {
	fmt.Fprint(out, prompt)
	line, err := reader.ReadString('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		return "", err
	}
	if err != nil && len(line) == 0 {
		return "", io.EOF
	}
	return strings.TrimSpace(line), nil
}

func promptYesNo(reader *bufio.Reader, out io.Writer, prompt string, defaultYes bool) (bool, error) {
	answer, err := promptLine(reader, out, prompt)
	if err != nil {
		return false, err
	}
	if answer == "" {
		return defaultYes, nil
	}
	switch strings.ToLower(answer) {
	case "y", "yes", "true", "1":
		return true, nil
	case "n", "no", "false", "0":
		return false, nil
	default:
		return defaultYes, nil
	}
}

func splitCommaPaths(raw string) []string {
	parts := strings.Split(raw, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if clean := strings.TrimSpace(p); clean != "" {
			out = append(out, clean)
		}
	}
	return out
}
