package cliwizard

import (
	"bytes"
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCLIWizardFreshAndReconnect(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v1/nodes/register" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"nodeId":"node-cli-1","nodeToken":"wht_node_cli_tok","tenantId":"t-1","name":"headless-1","osName":"posix","heartbeatSeconds":5}`))
			return
		}
		http.NotFound(w, r)
	}))
	defer srv.Close()

	dir := t.TempDir()
	ws := filepath.Join(dir, "ws")
	if err := os.MkdirAll(ws, 0o755); err != nil {
		t.Fatal(err)
	}
	stateFile := filepath.Join(dir, "state.json")
	policyFile := filepath.Join(dir, "node-policy.yaml")

	// 1. Fresh interactive setup.
	input := strings.Join([]string{
		srv.URL,
		"wht_reg_headless",
		ws,
		"headless-custom",
		"n",
		"y",
	}, "\n") + "\n"

	var out bytes.Buffer
	res, err := Run(context.Background(), strings.NewReader(input), &out, stateFile, policyFile)
	if err != nil {
		t.Fatalf("fresh Run failed: %v\nout=%s", err, out.String())
	}
	if res.NodeID != "node-cli-1" || res.DisplayName != "headless-custom" || !res.Policy.AllowShell || res.Policy.ReadOnly {
		t.Fatalf("unexpected fresh result: %+v", res)
	}

	// 2. Second launch detects saved state and reuses it on Enter.
	var out2 bytes.Buffer
	res2, err := Run(context.Background(), strings.NewReader("\n"), &out2, stateFile, policyFile)
	if err != nil {
		t.Fatalf("reconnect Run failed: %v\nout=%s", err, out2.String())
	}
	if res2.NodeToken != "wht_node_cli_tok" || res2.NodeID != "node-cli-1" {
		t.Fatalf("unexpected reconnect result: %+v", res2)
	}
}
