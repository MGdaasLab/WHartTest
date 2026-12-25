//go:build darwin

package desktop

import "os/exec"

// OpenBrowser opens an HTTP(S) URL in the macOS default browser.
func OpenBrowser(rawURL string) error {
	clean, err := validateHTTPURL(rawURL)
	if err != nil {
		return err
	}
	return exec.Command("open", clean).Start()
}
