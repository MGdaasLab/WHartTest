package fsops

import (
	"encoding/base64"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
)

func TestFSRoundTripStatListAndGuards(t *testing.T) {
	base := t.TempDir()
	root := filepath.Join(base, "ws")
	outside := filepath.Join(base, "outside")
	if err := os.MkdirAll(root, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outside, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(outside, "secret.txt"), []byte("top-secret"), 0o600); err != nil {
		t.Fatal(err)
	}

	p, err := policy.New(policy.Config{AllowedRoots: []string{root}, MaxFileBytes: 4096})
	if err != nil {
		t.Fatal(err)
	}
	h := New(p)

	if cwdRes := h.GetCwd(); cwdRes["cwd"] != p.Workdir {
		t.Fatalf("unexpected cwd: %v", cwdRes)
	}

	// Write -> Stat -> Read -> List -> Delete.
	payload := base64.StdEncoding.EncodeToString([]byte("hello node"))
	writeRes, err := h.Write("dir/hello.txt", payload)
	if err != nil {
		t.Fatalf("Write failed: %v", err)
	}
	if writeRes["bytes"] != 10 {
		t.Fatalf("bytes = %v, want 10", writeRes["bytes"])
	}

	st, err := h.Stat("dir/hello.txt")
	if err != nil || !st.Exists || st.IsDir == nil || *st.IsDir || st.SizeBytes == nil || *st.SizeBytes != 10 {
		t.Fatalf("unexpected Stat: %+v err=%v", st, err)
	}

	readRes, err := h.Read("dir/hello.txt")
	if err != nil {
		t.Fatalf("Read failed: %v", err)
	}
	if readRes["contentB64"] != payload {
		t.Fatalf("content mismatch: %v", readRes["contentB64"])
	}

	// Escape symlink inside root must be excluded from fs.list.
	_ = os.Symlink(filepath.Join(outside, "secret.txt"), filepath.Join(root, "leak.txt"))
	listRes, err := h.List("", false)
	if err != nil {
		t.Fatalf("List failed: %v", err)
	}
	entries := listRes["entries"].([]ListEntry)
	if len(entries) != 1 || entries[0].Name != "dir" || !entries[0].IsDir {
		t.Fatalf("expected only dir entry (escaping symlink skipped), got %+v", entries)
	}

	recRes, err := h.List("", true)
	if err != nil {
		t.Fatalf("Recursive List failed: %v", err)
	}
	recEntries := recRes["entries"].([]ListEntry)
	if len(recEntries) != 1 || recEntries[0].Name != filepath.Join("dir", "hello.txt") {
		t.Fatalf("unexpected recursive entries: %+v", recEntries)
	}

	// Cannot delete allowed root itself.
	var pe *policy.PolicyError
	if _, err := h.Delete(root); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError deleting allowedRoot, got %v", err)
	}

	// Oversized write rejected.
	big := base64.StdEncoding.EncodeToString(make([]byte, 4097))
	if _, err := h.Write("big.bin", big); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError on oversized write, got %v", err)
	}

	if _, err := h.Delete("dir"); err != nil {
		t.Fatalf("Delete subdir failed: %v", err)
	}
	missing, err := h.Stat("dir/hello.txt")
	if err != nil || missing.Exists {
		t.Fatalf("expected missing after delete, got %+v err=%v", missing, err)
	}
}

func TestFSReadOnlyBlocksMutations(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "keep.txt"), []byte("ok"), 0o644); err != nil {
		t.Fatal(err)
	}
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}, ReadOnly: true})
	if err != nil {
		t.Fatal(err)
	}
	h := New(p)

	var pe *policy.PolicyError
	if _, err := h.Write("new.txt", base64.StdEncoding.EncodeToString([]byte("x"))); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError in readOnly write, got %v", err)
	}
	if _, err := h.Delete("keep.txt"); !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError in readOnly delete, got %v", err)
	}
}

func TestFSWriteModes(t *testing.T) {
	base := t.TempDir()
	p, err := policy.New(policy.Config{AllowedRoots: []string{base}, MaxFileBytes: 4096})
	if err != nil {
		t.Fatal(err)
	}
	h := New(p)
	payload := base64.StdEncoding.EncodeToString([]byte("goal"))

	// Default (no mode): legacy 0644 behavior, unchanged.
	if _, err := h.Write("default.txt", payload); err != nil {
		t.Fatalf("default Write failed: %v", err)
	}
	if st, err := os.Stat(filepath.Join(base, "default.txt")); err != nil || st.Mode().Perm() != 0o644 {
		t.Fatalf("default write mode = %v err=%v, want 0644", st.Mode().Perm(), err)
	}

	// Explicit 0600 (WHTEST-1407 goal channel): owner-only.
	if _, err := h.Write("goal0600.txt", payload, "0600"); err != nil {
		t.Fatalf("0600 Write failed: %v", err)
	}
	if st, err := os.Stat(filepath.Join(base, "goal0600.txt")); err != nil || st.Mode().Perm() != 0o600 {
		t.Fatalf("0600 write mode = %v err=%v, want 0600", st.Mode().Perm(), err)
	}

	// Numeric octal value 384 (= 0o600) accepted as well.
	if _, err := h.Write("goal384.txt", payload, "384"); err != nil {
		t.Fatalf("384 Write failed: %v", err)
	}
	if st, err := os.Stat(filepath.Join(base, "goal384.txt")); err != nil || st.Mode().Perm() != 0o600 {
		t.Fatalf("384 write mode = %v err=%v, want 0600", st.Mode().Perm(), err)
	}

	// Explicit 0644 accepted.
	if _, err := h.Write("explicit0644.txt", payload, "0644"); err != nil {
		t.Fatalf("0644 Write failed: %v", err)
	}
	if st, err := os.Stat(filepath.Join(base, "explicit0644.txt")); err != nil || st.Mode().Perm() != 0o644 {
		t.Fatalf("0644 write mode = %v err=%v, want 0644", st.Mode().Perm(), err)
	}

	// Explicit mode is enforced even when the file already exists with looser permissions.
	if err := os.WriteFile(filepath.Join(base, "preexisting.txt"), []byte("old"), 0o666); err != nil {
		t.Fatal(err)
	}
	if _, err := h.Write("preexisting.txt", payload, "0600"); err != nil {
		t.Fatalf("preexisting Write failed: %v", err)
	}
	if st, err := os.Stat(filepath.Join(base, "preexisting.txt")); err != nil || st.Mode().Perm() != 0o600 {
		t.Fatalf("preexisting write mode = %v err=%v, want 0600", st.Mode().Perm(), err)
	}

	// Anything else is rejected fail-closed and must not create the file.
	for _, bad := range []string{"0777", "600", "abc", "4200", "-1", "0640"} {
		if _, err := h.Write("bad-"+bad+".txt", payload, bad); err == nil {
			t.Fatalf("mode %q accepted, want rejection", bad)
		}
		if _, err := os.Stat(filepath.Join(base, "bad-"+bad+".txt")); !os.IsNotExist(err) {
			t.Fatalf("mode %q wrote a file anyway", bad)
		}
	}

	// At most one mode value may be passed.
	if _, err := h.Write("dup.txt", payload, "0600", "0644"); err == nil {
		t.Fatal("duplicate mode values accepted, want rejection")
	}
}

func TestFSWriteModeReadOnlyStillWins(t *testing.T) {
	root := t.TempDir()
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}, ReadOnly: true})
	if err != nil {
		t.Fatal(err)
	}
	h := New(p)
	var pe *policy.PolicyError
	_, err = h.Write("goal.txt", base64.StdEncoding.EncodeToString([]byte("x")), "0600")
	if !errors.As(err, &pe) {
		t.Fatalf("expected PolicyError in readOnly write with mode, got %v", err)
	}
}
