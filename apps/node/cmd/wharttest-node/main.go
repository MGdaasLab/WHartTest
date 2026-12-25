// Command wharttest-node is the standalone cross-platform execution node daemon
// for WHartTest Control Plane.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"runtime"
	"strings"
	"syscall"
	"time"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/cliwizard"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/desktop"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/host"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/state"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/tunnel"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/version"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/webui"
)

type multiStringFlag []string

func (m *multiStringFlag) String() string {
	return strings.Join(*m, ",")
}

func (m *multiStringFlag) Set(value string) error {
	trimmed := strings.TrimSpace(value)
	if trimmed != "" {
		*m = append(*m, trimmed)
	}
	return nil
}

func main() {
	os.Exit(runCLI(os.Args[1:]))
}

func runCLI(args []string) int {
	if len(args) == 0 {
		if desktop.HasGraphicalDisplay() {
			return cmdUI(nil)
		}
		if desktop.IsTerminal(os.Stdin) {
			return cmdCLI(nil)
		}
		printUsage()
		return 2
	}
	switch args[0] {
	case "ui":
		return cmdUI(args[1:])
	case "cli":
		return cmdCLI(args[1:])
	case "join":
		return cmdJoin(args[1:])
	case "run":
		return cmdRun(args[1:])
	case "init-policy":
		return cmdInitPolicy(args[1:])
	case "version", "-v", "--version":
		fmt.Printf(
			"wharttest-node %s (%s/%s, commit=%s, built=%s)\n",
			version.Version,
			runtime.GOOS,
			runtime.GOARCH,
			version.Commit,
			version.BuildTime,
		)
		return 0
	case "help", "-h", "--help":
		printUsage()
		return 0
	default:
		fmt.Fprintf(os.Stderr, "Unknown subcommand %q\n\n", args[0])
		printUsage()
		return 2
	}
}

func printUsage() {
	fmt.Fprintln(os.Stderr, `WHartTest Execution Node Daemon (wharttest-node)

Usage:
  wharttest-node               Auto-launch local Web UI (desktop) or CLI wizard (headless TTY)
  wharttest-node <command> [flags]

Commands:
  ui           Launch local browser configuration & status UI (loopback-only)
  cli          Interactive terminal setup wizard for headless machines
  join         Register with one-time token, save state, and connect WS tunnel
  run          Reconnect using saved state file (or explicit --node-token)
  init-policy  Generate a starter node-policy.yaml template
  version      Print version and platform details`)
}

func loadAndMergePolicy(configPath string, roots []string, workdir string, readOnly bool) (*policy.Policy, error) {
	var (
		p   *policy.Policy
		err error
	)
	if strings.TrimSpace(configPath) != "" {
		p, err = policy.LoadFromFile(strings.TrimSpace(configPath))
		if err != nil {
			return nil, err
		}
		if err := p.ApplyCLIOverrides(roots, workdir, readOnly); err != nil {
			return nil, err
		}
		return p, nil
	}

	p, err = policy.New(policy.Config{
		AllowedRoots: roots,
		Workdir:      workdir,
		ReadOnly:     readOnly,
	})
	return p, err
}

func cmdJoin(args []string) int {
	fs := flag.NewFlagSet("join", flag.ContinueOnError)
	var (
		serverURL     string
		token         string
		registerToken string
		configPath    string
		roots         multiStringFlag
		workdir       string
		name          string
		readOnly      bool
		stateFile     string
		once          bool
	)
	fs.StringVar(&serverURL, "server", "http://127.0.0.1:8080", "Control Plane HTTP(S) base URL")
	fs.StringVar(&token, "token", "", "One-time registration token from /api/v1/nodes/tokens")
	fs.StringVar(&registerToken, "register-token", "", "Alias for --token")
	fs.StringVar(&configPath, "config", "", "Path to local node-policy.yaml")
	fs.Var(&roots, "root", "Allowed workspace root (repeatable)")
	fs.StringVar(&workdir, "workdir", "", "Default working directory inside allowed roots")
	fs.StringVar(&name, "name", "", "Optional display name overriding minted token label")
	fs.BoolVar(&readOnly, "read-only", false, "Disable Write/Delete/Shell mutations")
	fs.StringVar(&stateFile, "state-file", state.DefaultStatePath(), "Path to save node credential JSON")
	fs.BoolVar(&once, "once", false, "Register and write state file, then exit without connecting")
	if err := fs.Parse(args); err != nil {
		return 2
	}

	regToken := strings.TrimSpace(token)
	if regToken == "" {
		regToken = strings.TrimSpace(registerToken)
	}
	if regToken == "" {
		fmt.Fprintln(os.Stderr, "error: --token (or --register-token) is required")
		return 2
	}

	p, err := loadAndMergePolicy(configPath, roots, workdir, readOnly)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}

	prof := host.Detect()
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	logger := log.New(os.Stderr, "", log.LstdFlags)
	reg, err := tunnel.Register(ctx, serverURL, regToken, name, prof)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}

	resolvedName := resolveDisplayName(name, reg.Name, reg.NodeID, prof.Hostname)
	saved := state.NodeState{
		Server:       strings.TrimRight(strings.TrimSpace(serverURL), "/"),
		NodeID:       reg.NodeID,
		NodeToken:    reg.NodeToken,
		TenantID:     reg.TenantID,
		ProjectID:    reg.ProjectID,
		Name:         resolvedName,
		RegisteredAt: time.Now().UTC().Format(time.RFC3339),
	}
	if err := state.Save(stateFile, saved); err != nil {
		fmt.Fprintf(os.Stderr, "error saving state to %q: %v\n", stateFile, err)
		return 1
	}

	logger.Printf("[node-agent] registered nodeId=%s name=%s state=%s", reg.NodeID, resolvedName, stateFile)
	if once {
		return 0
	}

	return serveTunnel(ctx, logger, saved.Server, saved.NodeToken, resolvedName, p, prof)
}

func cmdRun(args []string) int {
	fs := flag.NewFlagSet("run", flag.ContinueOnError)
	var (
		stateFile  string
		serverURL  string
		nodeToken  string
		configPath string
		roots      multiStringFlag
		workdir    string
		name       string
		readOnly   bool
	)
	fs.StringVar(&stateFile, "state-file", state.DefaultStatePath(), "Path to saved node credential JSON")
	fs.StringVar(&serverURL, "server", "", "Override Control Plane HTTP(S) base URL")
	fs.StringVar(&nodeToken, "node-token", "", "Explicit node credential token (or WHARTTEST_NODE_TOKEN)")
	fs.StringVar(&configPath, "config", "", "Path to local node-policy.yaml")
	fs.Var(&roots, "root", "Allowed workspace root (repeatable)")
	fs.StringVar(&workdir, "workdir", "", "Default working directory inside allowed roots")
	fs.StringVar(&name, "name", "", "Override node display name")
	fs.BoolVar(&readOnly, "read-only", false, "Disable Write/Delete/Shell mutations")
	if err := fs.Parse(args); err != nil {
		return 2
	}

	var saved state.NodeState
	if _, statErr := os.Stat(stateFile); statErr == nil {
		loaded, err := state.Load(stateFile)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		saved = loaded
	}

	effServer := strings.TrimSpace(serverURL)
	if effServer == "" {
		effServer = strings.TrimSpace(saved.Server)
	}
	if effServer == "" {
		effServer = "http://127.0.0.1:8080"
	}

	effToken := strings.TrimSpace(nodeToken)
	if effToken == "" {
		effToken = strings.TrimSpace(os.Getenv("WHARTTEST_NODE_TOKEN"))
	}
	if effToken == "" {
		effToken = strings.TrimSpace(saved.NodeToken)
	}
	if effToken == "" {
		fmt.Fprintf(os.Stderr, "error: no credential found in %q or --node-token / WHARTTEST_NODE_TOKEN; run `wharttest-node join` first\n", stateFile)
		return 2
	}

	p, err := loadAndMergePolicy(configPath, roots, workdir, readOnly)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}

	prof := host.Detect()
	resolvedName := resolveDisplayName(name, saved.Name, saved.NodeID, prof.Hostname)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	logger := log.New(os.Stderr, "", log.LstdFlags)
	return serveTunnel(ctx, logger, effServer, effToken, resolvedName, p, prof)
}

func cmdInitPolicy(args []string) int {
	fs := flag.NewFlagSet("init-policy", flag.ContinueOnError)
	var (
		output string
		roots  multiStringFlag
		force  bool
	)
	fs.StringVar(&output, "output", "node-policy.yaml", "Output YAML file path")
	fs.Var(&roots, "root", "Allowed workspace root (repeatable)")
	fs.BoolVar(&force, "force", false, "Overwrite existing policy file")
	if err := fs.Parse(args); err != nil {
		return 2
	}

	if !force {
		if _, err := os.Stat(output); err == nil {
			fmt.Fprintf(os.Stderr, "error: %q already exists (pass --force to overwrite)\n", output)
			return 1
		}
	}

	content, err := policy.DefaultPolicyYAML(roots)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}
	if err := os.WriteFile(output, []byte(content), 0o600); err != nil {
		fmt.Fprintf(os.Stderr, "error writing %q: %v\n", output, err)
		return 1
	}
	fmt.Printf("Wrote node policy template to %s\n", output)
	return 0
}

func resolveDisplayName(cliName, serverOrSavedName, nodeID, hostname string) string {
	if clean := strings.TrimSpace(cliName); clean != "" {
		return clean
	}
	if clean := strings.TrimSpace(serverOrSavedName); clean != "" && clean != strings.TrimSpace(nodeID) {
		return clean
	}
	return hostname
}

func serveTunnel(
	ctx context.Context,
	logger *log.Logger,
	serverURL string,
	nodeToken string,
	displayName string,
	p *policy.Policy,
	prof host.Profile,
) int {
	client, err := tunnel.NewClient(tunnel.ClientConfig{
		ServerURL:   serverURL,
		NodeToken:   nodeToken,
		DisplayName: displayName,
		Policy:      p,
		Profile:     prof,
		Logger:      logger,
		OnConnected: func() {
			logger.Printf(
				"[node-agent] connected to %s | os=%s arch=%s readOnly=%v allowShell=%v roots=%v",
				serverURL,
				prof.OSName,
				prof.Arch,
				p.ReadOnly,
				p.AllowShell,
				p.AllowedRoots,
			)
		},
	})
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}

	runErr := client.Run(ctx)
	if runErr == nil || errors.Is(runErr, context.Canceled) {
		logger.Println("[node-agent] stopped.")
		return 0
	}
	if errors.Is(runErr, tunnel.ErrUnauthorized) {
		logger.Printf("[node-agent] exiting: %v", runErr)
		return 1
	}
	if errors.Is(runErr, tunnel.ErrReplaced) {
		// A newer instance took over this node credential; stop quietly instead of
		// reconnecting and kicking it back offline (WHTEST-761).
		logger.Printf("[node-agent] stopped: %v", runErr)
		return 0
	}
	logger.Printf("[node-agent] exited with error: %v", runErr)
	return 1
}

func cmdUI(args []string) int {
	fs := flag.NewFlagSet("ui", flag.ContinueOnError)
	var (
		addr       string
		noBrowser  bool
		stateFile  string
		configPath string
	)
	fs.StringVar(&addr, "addr", "127.0.0.1:0", "Loopback bind address for local configuration UI")
	fs.BoolVar(&noBrowser, "no-browser", false, "Print launch URL without opening system browser")
	fs.StringVar(&stateFile, "state-file", state.DefaultStatePath(), "Path to node credential JSON")
	fs.StringVar(&configPath, "config", "", "Path to local node-policy.yaml (defaults next to state file)")
	if err := fs.Parse(args); err != nil {
		return 2
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	mgr, err := webui.NewManager(ctx, stateFile, configPath, os.Stderr)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}
	defer mgr.Shutdown()

	if err := mgr.AutoStartIfConfigured(); err != nil {
		mgr.Logger().Printf("[node-ui] auto-start skipped: %v", err)
	}

	srv, err := webui.NewServer(addr, mgr, stop)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}

	serveErrCh := make(chan error, 1)
	go func() {
		serveErrCh <- srv.Serve()
	}()

	launchURL := srv.LaunchURL()
	fmt.Printf("WHartTest Node UI: %s\n", launchURL)
	mgr.Logger().Printf("[node-ui] listening at %s", srv.BaseURL())
	if !noBrowser {
		if err := desktop.OpenBrowser(launchURL); err != nil {
			mgr.Logger().Printf("[node-ui] open browser failed (%v); open the URL above manually", err)
		}
	}

	select {
	case <-ctx.Done():
		_ = srv.Close()
		<-serveErrCh
		return 0
	case serveErr := <-serveErrCh:
		if serveErr != nil {
			fmt.Fprintf(os.Stderr, "error: local UI server failed: %v\n", serveErr)
			return 1
		}
		return 0
	}
}

func cmdCLI(args []string) int {
	fs := flag.NewFlagSet("cli", flag.ContinueOnError)
	var (
		stateFile  string
		configPath string
	)
	fs.StringVar(&stateFile, "state-file", state.DefaultStatePath(), "Path to node credential JSON")
	fs.StringVar(&configPath, "config", "", "Path to local node-policy.yaml (defaults next to state file)")
	if err := fs.Parse(args); err != nil {
		return 2
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	res, err := cliwizard.Run(ctx, os.Stdin, os.Stdout, stateFile, configPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 1
	}

	prof := host.Detect()
	logger := log.New(os.Stderr, "", log.LstdFlags)
	return serveTunnel(ctx, logger, res.ServerURL, res.NodeToken, res.DisplayName, res.Policy, prof)
}
