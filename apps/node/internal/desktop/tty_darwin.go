//go:build darwin

package desktop

import (
	"os"

	"golang.org/x/sys/unix"
)

// IsTerminal reports whether f is connected to an interactive macOS TTY/PTY.
func IsTerminal(f *os.File) bool {
	if f == nil {
		return false
	}
	_, err := unix.IoctlGetTermios(int(f.Fd()), unix.TIOCGETA)
	return err == nil
}
