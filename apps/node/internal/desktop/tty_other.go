//go:build !linux && !darwin && !windows

package desktop

import "os"

// IsTerminal falls back to character-device detection on other platforms.
func IsTerminal(f *os.File) bool {
	if f == nil {
		return false
	}
	info, err := f.Stat()
	if err != nil {
		return false
	}
	return info.Mode()&os.ModeCharDevice != 0
}
