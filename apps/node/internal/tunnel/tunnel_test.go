package tunnel

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/envprobe"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/host"
	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
)

func TestWSURLAndHTTPJoinPath(t *testing.T) {
	u, err := WSURLFromHTTP("https://wharttest.example.com/prefix/")
	if err != nil || u != "wss://wharttest.example.com/prefix/api/ws/nodes/connect" {
		t.Fatalf("got (%q, %v)", u, err)
	}
	u2, err := WSURLFromHTTP("http://127.0.0.1:8080")
	if err != nil || u2 != "ws://127.0.0.1:8080/api/ws/nodes/connect" {
		t.Fatalf("got (%q, %v)", u2, err)
	}
}

// WHTEST-761: when a newer instance takes over the same node credential the control
// plane closes this tunnel with 4409; the client must stop reconnecting immediately
// (exactly one connection) instead of kicking the new instance back offline.
func TestTunnelReplacedByNewerConnectionStopsReconnect(t *testing.T) {
	root := t.TempDir()
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}})
	if err != nil {
		t.Fatal(err)
	}

	var upgrader = websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	var connCount atomic.Int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/ws/nodes/connect" {
			http.NotFound(w, r)
			return
		}
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		connCount.Add(1)

		var hello IncomingFrame
		if err := conn.ReadJSON(&hello); err != nil {
			return
		}
		_ = conn.WriteJSON(map[string]any{
			"jsonrpc": "2.0",
			"id":      hello.ID,
			"result":  map[string]any{"status": "accepted", "heartbeatSeconds": 1},
		})
		// A newer connection for the same credential attached: supersede this tunnel.
		_ = conn.WriteControl(
			websocket.CloseMessage,
			websocket.FormatCloseMessage(4409, "Replaced by new node connection"),
			time.Now().Add(time.Second),
		)
	}))
	defer srv.Close()

	var mu sync.Mutex
	var statuses []string
	client, err := NewClient(ClientConfig{
		ServerURL:   srv.URL,
		NodeToken:   "wht_node_abc",
		DisplayName: "replaced-node",
		Policy:      p,
		Profile:     host.Detect(),
		OnStatusChange: func(status string, detail string) {
			mu.Lock()
			statuses = append(statuses, status)
			mu.Unlock()
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	start := time.Now()
	runErr := client.Run(ctx)
	if !errors.Is(runErr, ErrReplaced) {
		t.Fatalf("expected ErrReplaced after 4409 takeover, got %v", runErr)
	}
	if n := connCount.Load(); n != 1 {
		t.Fatalf("expected exactly 1 connection (no reconnect fight), got %d", n)
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("Run should stop promptly on takeover, took %s", elapsed)
	}
	mu.Lock()
	last := statuses[len(statuses)-1]
	mu.Unlock()
	if last != "replaced" {
		t.Fatalf("expected final status %q, got %q (all: %v)", "replaced", last, statuses)
	}
}

func TestTunnelRegisterRPCAndUnauthorizedStop(t *testing.T) {
	root := t.TempDir()
	outside := filepath.Dir(root)
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}})
	if err != nil {
		t.Fatal(err)
	}

	var upgrader = websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	var connCount atomic.Int32
	var rpcDone = make(chan struct{})
	var closeOnce sync.Once

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/nodes/register":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"nodeId":"node-test123","nodeToken":"wht_node_abc","tenantId":"t-1","name":"lab-node","osName":"posix","heartbeatSeconds":5}`))
		case "/api/ws/nodes/connect":
			if r.Header.Get("Authorization") != "Bearer wht_node_abc" {
				http.Error(w, "unauthorized", http.StatusUnauthorized)
				return
			}
			conn, err := upgrader.Upgrade(w, r, nil)
			if err != nil {
				return
			}
			defer conn.Close()

			attempt := connCount.Add(1)
			// Read hello.
			var hello IncomingFrame
			if err := conn.ReadJSON(&hello); err != nil {
				return
			}
			if attempt >= 2 {
				_ = conn.WriteControl(
					websocket.CloseMessage,
					websocket.FormatCloseMessage(4401, "revoked"),
					time.Now().Add(time.Second),
				)
				return
			}

			_ = conn.WriteJSON(map[string]any{
				"jsonrpc": "2.0",
				"id":      hello.ID,
				"result":  map[string]any{"status": "accepted", "heartbeatSeconds": 1},
			})

			// 1. Send fs.write RPC.
			_ = conn.WriteJSON(map[string]any{
				"jsonrpc": "2.0",
				"id":      "rpc-1",
				"method":  "fs.write",
				"params":  map[string]any{"path": "hello.txt", "contentB64": "aGVsbG8="},
			})
			var r1 IncomingFrame
			if err := conn.ReadJSON(&r1); err != nil || r1.Error != nil {
				t.Errorf("fs.write response err=%v frame=%+v", err, r1)
				return
			}

			// 2. Send escaping fs.read RPC -> expects node_policy_denied.
			_ = conn.WriteJSON(map[string]any{
				"jsonrpc": "2.0",
				"id":      "rpc-2",
				"method":  "fs.read",
				"params":  map[string]any{"path": filepath.Join(outside, "nope.txt")},
			})
			for {
				var r2 IncomingFrame
				if err := conn.ReadJSON(&r2); err != nil {
					t.Errorf("fs.read read err=%v", err)
					return
				}
				if r2.Method == "node.heartbeat" {
					_ = conn.WriteJSON(map[string]any{"jsonrpc": "2.0", "id": r2.ID, "result": map[string]any{"ok": true}})
					continue
				}
				if r2.Error == nil || r2.Error.Code != "node_policy_denied" {
					t.Errorf("expected node_policy_denied, got %+v", r2.Error)
				}
				break
			}
			closeOnce.Do(func() { close(rpcDone) })
			// Drop connection abruptly to trigger reconnect -> 4401 revocation on attempt 2.
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	reg, err := Register(context.Background(), srv.URL, "wht_reg_1", "", host.Detect())
	if err != nil || reg.NodeID != "node-test123" {
		t.Fatalf("Register = (%+v, %v)", reg, err)
	}

	client, err := NewClient(ClientConfig{
		ServerURL:   srv.URL,
		NodeToken:   reg.NodeToken,
		DisplayName: reg.Name,
		Policy:      p,
		Profile:     host.Detect(),
	})
	if err != nil {
		t.Fatal(err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	runErr := client.Run(ctx)
	if !errors.Is(runErr, ErrUnauthorized) {
		t.Fatalf("expected ErrUnauthorized after 4401 revoke, got %v", runErr)
	}
	select {
	case <-rpcDone:
	default:
		t.Fatal("RPC sequence did not finish before Run exited")
	}

	raw, err := os.ReadFile(filepath.Join(root, "hello.txt"))
	if err != nil || string(raw) != "hello" {
		t.Fatalf("written file mismatch: (%q, %v)", string(raw), err)
	}
	_ = json.RawMessage{}
}

// TestFSWriteModePassthrough pins the RPC-layer contract for the optional fs.write mode
// (WHTEST-1407): strings "0600"/"0644" and their numeric 384/420 forms reach the file, an
// absent/null mode keeps the legacy 0644 behavior, and any other shape is rejected
// fail-closed with a policy error — the file must not be created.
func TestFSWriteModePassthrough(t *testing.T) {
	root := t.TempDir()
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}, MaxFileBytes: 1 << 20})
	if err != nil {
		t.Fatal(err)
	}
	client, err := NewClient(ClientConfig{
		ServerURL:   "http://127.0.0.1:1",
		NodeToken:   "wht_node_fs_mode",
		DisplayName: "fs-write-mode",
		Policy:      p,
		Profile:     host.Detect(),
	})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	payload := base64.StdEncoding.EncodeToString([]byte("goal"))

	dispatch := func(t *testing.T, modeJSON string) (map[string]any, error) {
		t.Helper()
		var raw string
		if modeJSON == "" {
			raw = fmt.Sprintf(`{"path":"goal.txt","contentB64":%q}`, payload)
		} else {
			raw = fmt.Sprintf(`{"path":"goal.txt","contentB64":%q,"mode":%s}`, payload, modeJSON)
		}
		result, err := client.DispatchRPC(ctx, "rpc-fs-mode", "fs.write", json.RawMessage(raw))
		if err != nil {
			return nil, err
		}
		typed, ok := result.(map[string]any)
		if !ok {
			t.Fatalf("unexpected dispatch result type %T", result)
		}
		return typed, nil
	}
	fileMode := func(t *testing.T) os.FileMode {
		t.Helper()
		st, err := os.Stat(filepath.Join(root, "goal.txt"))
		if err != nil {
			t.Fatalf("goal.txt stat failed: %v", err)
		}
		return st.Mode().Perm()
	}

	// Absent mode: legacy 0644 behavior, byte-for-byte unchanged.
	if _, err := dispatch(t, ""); err != nil {
		t.Fatalf("write without mode failed: %v", err)
	}
	if got := fileMode(t); got != 0o644 {
		t.Fatalf("default mode = %v, want 0644", got)
	}
	// Explicit null behaves like absent.
	if _, err := dispatch(t, "null"); err != nil {
		t.Fatalf("write with null mode failed: %v", err)
	}
	if got := fileMode(t); got != 0o644 {
		t.Fatalf("null mode = %v, want 0644", got)
	}
	// Legal strings: 0600 / 0644 take effect.
	if _, err := dispatch(t, `"0600"`); err != nil {
		t.Fatalf("write with 0600 failed: %v", err)
	}
	if got := fileMode(t); got != 0o600 {
		t.Fatalf("0600 mode = %v, want 0600", got)
	}
	if _, err := dispatch(t, `"0644"`); err != nil {
		t.Fatalf("write with 0644 failed: %v", err)
	}
	if got := fileMode(t); got != 0o644 {
		t.Fatalf("0644 mode = %v, want 0644", got)
	}
	// Legal numeric forms (JSON numbers): 384 = 0o600.
	if _, err := dispatch(t, "384"); err != nil {
		t.Fatalf("write with numeric mode failed: %v", err)
	}
	if got := fileMode(t); got != 0o600 {
		t.Fatalf("numeric mode = %v, want 0600", got)
	}
	// Illegal values are rejected fail-closed with a readable policy error; the previous
	// file mode must stay untouched.
	var pe *policy.PolicyError
	for _, bad := range []string{`"0777"`, `"600"`, "4200", "true", "[]", `"abc"`} {
		if _, err := dispatch(t, bad); !errors.As(err, &pe) {
			t.Fatalf("mode %s accepted, want PolicyError, got %v", bad, err)
		}
	}
	if got := fileMode(t); got != 0o600 {
		t.Fatalf("file mode changed by rejected writes: %v, want 0600", got)
	}
}

// fakeEnvProber is an injected Prober pinning the env.probe dispatch contract.
type fakeEnvProber struct{ report envprobe.Report }

func (f fakeEnvProber) Probe(context.Context) envprobe.Report { return f.report }

// TestEnvProbeDispatch pins env.probe (2026-12-16): read-only telemetry deliberately
// outside the exec policy — it returns the injected snapshot verbatim even on a
// readOnly policy, and accepts no params from the control plane.
func TestEnvProbeDispatch(t *testing.T) {
	root := t.TempDir()
	p, err := policy.New(policy.Config{AllowedRoots: []string{root}, ReadOnly: true})
	if err != nil {
		t.Fatal(err)
	}
	want := envprobe.Report{
		Components: []envprobe.Component{
			{Name: envprobe.ComponentNodejs, Status: envprobe.StatusOK, Version: "v22.13.1"},
			{Name: envprobe.ComponentBrowser, Status: envprobe.StatusMissing},
		},
		ProbedAt: "2026-12-16T08:00:00Z",
	}
	client, err := NewClient(ClientConfig{
		ServerURL:   "http://127.0.0.1:1",
		NodeToken:   "wht_node_env_probe",
		DisplayName: "env-probe",
		Policy:      p,
		Profile:     host.Detect(),
		EnvProber:   fakeEnvProber{report: want},
	})
	if err != nil {
		t.Fatal(err)
	}
	got, err := client.DispatchRPC(context.Background(), "rpc-env", "env.probe", json.RawMessage("{}"))
	if err != nil {
		t.Fatalf("env.probe failed: %v", err)
	}
	typed, ok := got.(envprobe.Report)
	if !ok {
		t.Fatalf("unexpected dispatch result type %T", got)
	}
	if len(typed.Components) != 2 || typed.Components[0].Version != "v22.13.1" || typed.ProbedAt != want.ProbedAt {
		t.Fatalf("env.probe snapshot mismatch: %+v", typed)
	}
}
