//go:build linux

package desktop

import (
	"os"

	"golang.org/x/sys/unix"
)

// IsTerminal reports whether f is connected to an interactive Linux TTY/PTY.
func IsTerminal(f *os.File) bool {
	if f == nil {
		return false
	}
	_, err := unix.IoctlGetTermios(int(f.Fd()), unix.TCGETS)
	return err == nil
}
