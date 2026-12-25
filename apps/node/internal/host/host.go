// Package host probes local OS, architecture, distribution, and available shells.
package host

import (
	"os"
	"os/exec"
	"runtime"
	"strings"
)

// Profile describes the host machine sent during register and node.hello.
type Profile struct {
	Hostname string
	OSName   string
	Distro   string
	Arch     string
	Shells   []string
	// GOOS is runtime.GOOS (windows/linux/darwin): the package library's os
	// vocabulary maps onto it exactly, so platform matching never has to guess
	// darwin vs linux from the coarse posix/nt osName.
	GOOS string
}

// Detect inspects the local machine without shelling out to external commands.
func Detect() Profile {
	hostname, err := os.Hostname()
	if err != nil || strings.TrimSpace(hostname) == "" {
		if runtime.GOOS == "windows" {
			hostname = "windows-host"
		} else {
			hostname = "linux-host"
		}
	}

	osName := "posix"
	if runtime.GOOS == "windows" {
		osName = "nt"
	}

	return Profile{
		Hostname: hostname,
		OSName:   osName,
		Distro:   detectDistro(),
		Arch:     runtime.GOARCH,
		Shells:   detectShells(),
		GOOS:     runtime.GOOS,
	}
}

func detectDistro() string {
	switch runtime.GOOS {
	case "windows":
		return "Windows"
	case "darwin":
		return "macOS"
	case "linux":
		if raw, err := os.ReadFile("/etc/os-release"); err == nil {
			if name := parseOSReleasePrettyName(string(raw)); name != "" {
				return name
			}
		}
		return "Linux"
	default:
		return runtime.GOOS
	}
}

func parseOSReleasePrettyName(content string) string {
	var fallback string
	for _, line := range strings.Split(content, "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		v = strings.Trim(strings.TrimSpace(v), `"'`)
		if k == "PRETTY_NAME" && v != "" {
			return v
		}
		if k == "NAME" && fallback == "" && v != "" {
			fallback = v
		}
	}
	return fallback
}

func detectShells() []string {
	var shells []string
	if runtime.GOOS == "windows" {
		for _, exe := range []string{"pwsh", "powershell.exe", "cmd.exe"} {
			if _, err := exec.LookPath(exe); err == nil {
				shells = append(shells, strings.TrimSuffix(exe, ".exe"))
			}
		}
		if len(shells) == 0 {
			shells = []string{"powershell", "cmd"}
		}
		return shells
	}

	for _, exe := range []string{"bash", "sh"} {
		if _, err := exec.LookPath(exe); err == nil {
			shells = append(shells, exe)
		}
	}
	if len(shells) == 0 {
		shells = []string{"sh"}
	}
	return shells
}
