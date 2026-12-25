//go:build !windows && !darwin

package desktop

import "os/exec"

// OpenBrowser opens an HTTP(S) URL via xdg-open on Linux/BSD desktops.
func OpenBrowser(rawURL string) error {
	clean, err := validateHTTPURL(rawURL)
	if err != nil {
		return err
	}
	return exec.Command("xdg-open", clean).Start()
}
