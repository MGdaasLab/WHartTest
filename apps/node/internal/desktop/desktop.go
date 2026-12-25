// Package desktop detects graphical vs headless environments and opens the local UI in the default browser.
package desktop

import (
	"fmt"
	"net/url"
	"os"
	"runtime"
	"strings"
)

// HasGraphicalDisplay reports whether the current environment supports launching a desktop browser.
func HasGraphicalDisplay() bool {
	if strings.TrimSpace(os.Getenv("WHARTTEST_NODE_HEADLESS")) == "1" {
		return false
	}
	switch runtime.GOOS {
	case "windows":
		return true
	case "darwin":
		if strings.TrimSpace(os.Getenv("SSH_CONNECTION")) != "" && strings.TrimSpace(os.Getenv("DISPLAY")) == "" {
			return false
		}
		return true
	default:
		return strings.TrimSpace(os.Getenv("DISPLAY")) != "" ||
			strings.TrimSpace(os.Getenv("WAYLAND_DISPLAY")) != ""
	}
}

func validateHTTPURL(raw string) (string, error) {
	parsed, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return "", fmt.Errorf("invalid URL %q: %w", raw, err)
	}
	if parsed.Scheme != "http" && parsed.Scheme != "https" {
		return "", fmt.Errorf("refusing non-HTTP URL scheme %q", parsed.Scheme)
	}
	if parsed.Host == "" {
		return "", fmt.Errorf("missing host in URL %q", raw)
	}
	return parsed.String(), nil
}
