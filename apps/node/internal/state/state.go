// Package state persists registered node credentials atomically with 0600 permissions.
package state

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// NodeState stores durable registration output from /api/v1/nodes/register.
type NodeState struct {
	Server       string `json:"server"`
	NodeID       string `json:"nodeId"`
	NodeToken    string `json:"nodeToken"`
	TenantID     string `json:"tenantId"`
	ProjectID    string `json:"projectId,omitempty"`
	Name         string `json:"name"`
	RegisteredAt string `json:"registeredAt"`
}

// DefaultStatePath returns ~/.wharttest-node/state.json (falling back to cwd).
func DefaultStatePath() string {
	home, err := os.UserHomeDir()
	if err != nil || strings.TrimSpace(home) == "" {
		return ".wharttest-node-state.json"
	}
	return filepath.Join(home, ".wharttest-node", "state.json")
}

// Save writes st atomically to path with restrictive file permissions (0600).
func Save(path string, st NodeState) error {
	cleanPath := strings.TrimSpace(path)
	if cleanPath == "" {
		return errors.New("state file path cannot be empty")
	}
	dir := filepath.Dir(cleanPath)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("create state dir %q: %w", dir, err)
	}

	raw, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return fmt.Errorf("encode state json: %w", err)
	}
	raw = append(raw, '\n')

	tmp, err := os.CreateTemp(dir, ".wharttest-node-state-*.tmp")
	if err != nil {
		return fmt.Errorf("create temp state file: %w", err)
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()

	if _, err := tmp.Write(raw); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("write temp state file: %w", err)
	}
	if err := tmp.Chmod(0o600); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("chmod state file: %w", err)
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		return fmt.Errorf("sync temp state file: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("close temp state file: %w", err)
	}
	if err := os.Rename(tmpName, cleanPath); err != nil {
		return fmt.Errorf("rename state file: %w", err)
	}
	cleanup = false
	_ = os.Chmod(cleanPath, 0o600)
	return nil
}

// Load reads and validates NodeState from path.
func Load(path string) (NodeState, error) {
	cleanPath := strings.TrimSpace(path)
	if cleanPath == "" {
		return NodeState{}, errors.New("state file path cannot be empty")
	}
	raw, err := os.ReadFile(cleanPath)
	if err != nil {
		return NodeState{}, fmt.Errorf("read state file %q: %w", cleanPath, err)
	}
	var st NodeState
	if err := json.Unmarshal(raw, &st); err != nil {
		return NodeState{}, fmt.Errorf("parse state file %q: %w", cleanPath, err)
	}
	st.Server = strings.TrimSpace(st.Server)
	st.NodeID = strings.TrimSpace(st.NodeID)
	st.NodeToken = strings.TrimSpace(st.NodeToken)
	st.TenantID = strings.TrimSpace(st.TenantID)
	st.ProjectID = strings.TrimSpace(st.ProjectID)
	st.Name = strings.TrimSpace(st.Name)
	if st.NodeToken == "" {
		return NodeState{}, fmt.Errorf("state file %q is missing nodeToken", cleanPath)
	}
	return st, nil
}

// Remove deletes state file at path if present (ignoring non-existent file).
func Remove(path string) error {
	cleanPath := strings.TrimSpace(path)
	if cleanPath == "" {
		return nil
	}
	err := os.Remove(cleanPath)
	if err != nil && !os.IsNotExist(err) {
		return fmt.Errorf("remove state file %q: %w", cleanPath, err)
	}
	return nil
}
