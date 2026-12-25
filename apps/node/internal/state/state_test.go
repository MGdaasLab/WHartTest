package state

import (
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func TestSaveAndLoadStatePermissions(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "nested", "state.json")
	want := NodeState{
		Server:       "http://127.0.0.1:8080",
		NodeID:       "node-abc1234567",
		NodeToken:    "wht_node_secret_token",
		TenantID:     "t-1",
		Name:         "win-host-01",
		RegisteredAt: "2026-11-26T15:00:00Z",
	}

	if err := Save(path, want); err != nil {
		t.Fatalf("Save failed: %v", err)
	}

	got, err := Load(path)
	if err != nil {
		t.Fatalf("Load failed: %v", err)
	}
	if got != want {
		t.Fatalf("loaded = %+v, want %+v", got, want)
	}

	if runtime.GOOS != "windows" {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if mode := info.Mode().Perm(); mode != 0o600 {
			t.Fatalf("state file perm = %o, want 0600", mode)
		}
	}
}
