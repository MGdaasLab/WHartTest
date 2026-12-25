//go:build windows

package desktop

import "os/exec"

// OpenBrowser opens an HTTP(S) URL in the Windows default browser.
func OpenBrowser(rawURL string) error {
	clean, err := validateHTTPURL(rawURL)
	if err != nil {
		return err
	}
	return exec.Command("rundll32", "url.dll,FileProtocolHandler", clean).Start()
}
