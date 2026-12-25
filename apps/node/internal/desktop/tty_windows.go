//go:build windows

package desktop

import (
	"os"

	"golang.org/x/sys/windows"
)

// IsTerminal reports whether f is connected to a Windows Console handle.
func IsTerminal(f *os.File) bool {
	if f == nil {
		return false
	}
	var mode uint32
	return windows.GetConsoleMode(windows.Handle(f.Fd()), &mode) == nil
}
