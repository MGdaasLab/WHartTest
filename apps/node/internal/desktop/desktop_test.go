package desktop

import (
	"os"
	"runtime"
	"testing"
)

func TestHasGraphicalDisplayAndValidation(t *testing.T) {
	t.Setenv("WHARTTEST_NODE_HEADLESS", "1")
	if HasGraphicalDisplay() {
		t.Fatal("expected false when WHARTTEST_NODE_HEADLESS=1")
	}

	if runtime.GOOS != "windows" && runtime.GOOS != "darwin" {
		t.Setenv("WHARTTEST_NODE_HEADLESS", "")
		t.Setenv("DISPLAY", "")
		t.Setenv("WAYLAND_DISPLAY", "")
		if HasGraphicalDisplay() {
			t.Fatal("expected false without DISPLAY or WAYLAND_DISPLAY")
		}
		t.Setenv("DISPLAY", ":0")
		if !HasGraphicalDisplay() {
			t.Fatal("expected true with DISPLAY=:0")
		}
	}

	if IsTerminal(nil) {
		t.Fatal("nil file cannot be a terminal")
	}
	if devNull, err := os.Open(os.DevNull); err == nil {
		defer devNull.Close()
		if IsTerminal(devNull) {
			t.Fatal("/dev/null or NUL must not be detected as an interactive terminal")
		}
	}

	if _, err := validateHTTPURL("javascript:alert(1)"); err == nil {
		t.Fatal("expected rejection for javascript: URL")
	}
	if got, err := validateHTTPURL("http://127.0.0.1:8080/?token=abc"); err != nil || got == "" {
		t.Fatalf("unexpected validation error: %v", err)
	}
}
