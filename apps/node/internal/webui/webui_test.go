package webui

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/cookiejar"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestWebUISecurityConnectDisconnectAndReset(t *testing.T) {
	dir := t.TempDir()
	workspace := filepath.Join(dir, "ws")
	if err := os.MkdirAll(workspace, 0o755); err != nil {
		t.Fatal(err)
	}
	stateFile := filepath.Join(dir, "state.json")
	policyFile := filepath.Join(dir, "node-policy.yaml")

	var upgrader = websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	var wsConnected atomic.Bool
	mockCP := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/nodes/register":
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"nodeId":"node-ui-1","nodeToken":"wht_node_ui_secret","tenantId":"t-1","name":"ui-box","osName":"posix","heartbeatSeconds":5}`))
		case "/api/ws/nodes/connect":
			conn, err := upgrader.Upgrade(w, r, nil)
			if err != nil {
				return
			}
			defer conn.Close()
			var hello map[string]any
			if err := conn.ReadJSON(&hello); err != nil {
				return
			}
			_ = conn.WriteJSON(map[string]any{
				"jsonrpc": "2.0",
				"id":      hello["id"],
				"result":  map[string]any{"status": "accepted", "heartbeatSeconds": 5},
			})
			wsConnected.Store(true)
			for {
				if _, _, err := conn.ReadMessage(); err != nil {
					return
				}
			}
		default:
			http.NotFound(w, r)
		}
	}))
	defer mockCP.Close()

	appCtx, cancelApp := context.WithCancel(context.Background())
	defer cancelApp()

	mgr, err := NewManager(appCtx, stateFile, policyFile, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Shutdown()

	srv, err := NewServer("127.0.0.1:0", mgr, cancelApp)
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	go func() {
		_ = srv.Serve()
	}()

	// Non-loopback bind must be rejected fail-closed.
	if _, err := NewServer("0.0.0.0:0", mgr, nil); err == nil {
		t.Fatal("expected rejection for non-loopback --addr")
	}

	// Unauthenticated API access must return 403.
	unauthRes, err := http.Get(srv.BaseURL() + "/api/status")
	if err != nil {
		t.Fatal(err)
	}
	_ = unauthRes.Body.Close()
	if unauthRes.StatusCode != http.StatusForbidden {
		t.Fatalf("unauth /api/status = %d, want 403", unauthRes.StatusCode)
	}

	// DNS rebinding Host header rejected.
	reqBadHost, _ := http.NewRequest(http.MethodGet, srv.LaunchURL(), nil)
	reqBadHost.Host = "evil.example.com"
	badHostRes, err := (&http.Client{}).Do(reqBadHost)
	if err != nil {
		t.Fatal(err)
	}
	_ = badHostRes.Body.Close()
	if badHostRes.StatusCode != http.StatusForbidden {
		t.Fatalf("bad Host = %d, want 403", badHostRes.StatusCode)
	}

	// Exchange ?token= for HttpOnly SameSite=Strict cookie.
	jar, _ := cookiejar.New(nil)
	client := &http.Client{Jar: jar}
	pageRes, err := client.Get(srv.LaunchURL())
	if err != nil {
		t.Fatal(err)
	}
	var pageBuf bytes.Buffer
	_, _ = pageBuf.ReadFrom(pageRes.Body)
	_ = pageRes.Body.Close()
	if pageRes.StatusCode != http.StatusOK {
		t.Fatalf("authenticated page = %d, want 200", pageRes.StatusCode)
	}
	if !strings.Contains(pageBuf.String(), `color-scheme`) {
		t.Fatal("expected color-scheme declaration in UI HTML")
	}

	// Cross-origin POST rejected even with valid cookie.
	csrfReq, _ := http.NewRequest(http.MethodPost, srv.BaseURL()+"/api/disconnect", bytes.NewReader([]byte(`{}`)))
	csrfReq.Header.Set("Origin", "https://evil.example")
	csrfRes, err := client.Do(csrfReq)
	if err != nil {
		t.Fatal(err)
	}
	_ = csrfRes.Body.Close()
	if csrfRes.StatusCode != http.StatusForbidden {
		t.Fatalf("cross-origin POST = %d, want 403", csrfRes.StatusCode)
	}

	// Valid POST /api/connect registers, writes state/policy, connects tunnel, and omits nodeToken.
	payload, _ := json.Marshal(ConnectRequest{
		Server:            mockCP.URL,
		RegistrationToken: "wht_reg_test",
		AllowedRoots:      []string{workspace},
		ReadOnly:          false,
		AllowShell:        true,
	})
	connRes, err := client.Post(srv.BaseURL()+"/api/connect", "application/json", bytes.NewReader(payload))
	if err != nil {
		t.Fatal(err)
	}
	var bodyBuf bytes.Buffer
	_, _ = bodyBuf.ReadFrom(connRes.Body)
	_ = connRes.Body.Close()
	if connRes.StatusCode != http.StatusOK {
		t.Fatalf("connect failed (%d): %s", connRes.StatusCode, bodyBuf.String())
	}
	if strings.Contains(bodyBuf.String(), "wht_node_ui_secret") {
		t.Fatal("UI status leaked nodeToken!")
	}

	// Wait for tunnel to reach online.
	deadline := time.Now().Add(5 * time.Second)
	var snap StatusSnapshot
	for time.Now().Before(deadline) {
		stRes, err := client.Get(srv.BaseURL() + "/api/status")
		if err == nil {
			_ = json.NewDecoder(stRes.Body).Decode(&snap)
			_ = stRes.Body.Close()
			if snap.Status == "online" && wsConnected.Load() {
				break
			}
		}
		time.Sleep(50 * time.Millisecond)
	}
	if snap.Status != "online" {
		t.Fatalf("expected online status, got %+v", snap)
	}

	// WHTEST-1056：配置页「宿主环境」的默认工作目录 / 策略文件 / 凭证文件三项靠 workdir / policyFile /
	// stateFile 生成全文 title。三个字段必须以完整的 JSON 键名原样带出，不能截断或省略。
	var rawStatus map[string]any
	stRes, err := client.Get(srv.BaseURL() + "/api/status")
	if err != nil {
		t.Fatal(err)
	}
	statusBytes, err := io.ReadAll(stRes.Body)
	_ = stRes.Body.Close()
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(statusBytes, &rawStatus); err != nil {
		t.Fatalf("decode status: %v", err)
	}
	for key, want := range map[string]string{
		"workdir":    snap.Workdir,
		"policyFile": policyFile,
		"stateFile":  stateFile,
	} {
		got, _ := rawStatus[key].(string)
		if got == "" || (want != "" && got != want) {
			t.Fatalf("status.%s = %q, want the full path %q", key, got, want)
		}
	}

	// Disconnect -> stopped.
	discRes, err := client.Post(srv.BaseURL()+"/api/disconnect", "application/json", bytes.NewReader([]byte(`{}`)))
	if err != nil {
		t.Fatal(err)
	}
	_ = json.NewDecoder(discRes.Body).Decode(&snap)
	_ = discRes.Body.Close()
	if snap.Status != "stopped" || !snap.HasSavedCredential {
		t.Fatalf("unexpected disconnect state: %+v", snap)
	}

	// Reset -> unconfigured and deletes state file.
	resetRes, err := client.Post(srv.BaseURL()+"/api/reset", "application/json", bytes.NewReader([]byte(`{}`)))
	if err != nil {
		t.Fatal(err)
	}
	_ = json.NewDecoder(resetRes.Body).Decode(&snap)
	_ = resetRes.Body.Close()
	if snap.Status != "unconfigured" || snap.HasSavedCredential {
		t.Fatalf("unexpected reset state: %+v", snap)
	}
	if _, err := os.Stat(stateFile); !os.IsNotExist(err) {
		t.Fatalf("expected stateFile removed, err=%v", err)
	}
	_ = url.Values{}
}

// TestWebUIHTMLContract 守护内嵌控制台的页面契约：脚本依赖的元素 id / 表单字段、API 路径、
// 明暗配色机制与桌面双列 / 窄屏单列布局断点，避免布局调整时丢失既有功能。
func TestWebUIHTMLContract(t *testing.T) {
	page := string(indexHTML)
	required := []string{
		"color-scheme",
		"max-width: 1480px",
		"max-width: 900px",
		"grid-template-columns: minmax(0, 600px) minmax(0, 1fr)",
	}
	for _, id := range []string{
		"ui-title", "status-badge", "lang-btn", "alert-box", "node-form",
		"saved-cred-bar", "lbl-saved", "saved-node-id", "reset-btn",
		"lbl-server", "f-server", "lbl-name", "f-name",
		"lbl-token", "f-token", "lbl-roots", "f-roots",
		"lbl-readonly", "f-readonly", "lbl-shell", "f-shell",
		"connect-btn", "disconnect-btn", "quit-btn",
		"m-os-lbl", "m-os", "m-workdir-lbl", "m-workdir",
		"m-policy-lbl", "m-policy", "m-state-lbl", "m-state",
		"lbl-logs", "status-detail", "log-box",
	} {
		required = append(required, `id="`+id+`"`)
	}
	for _, field := range []string{"server", "name", "registrationToken", "allowedRoots", "readOnly", "allowShell"} {
		required = append(required, `name="`+field+`"`)
	}
	for _, endpoint := range []string{"/api/status", "/api/connect", "/api/disconnect", "/api/reset", "/api/shutdown"} {
		required = append(required, `'`+endpoint+`'`)
	}
	for _, marker := range required {
		if !strings.Contains(page, marker) {
			t.Errorf("embedded UI HTML missing required marker %q", marker)
		}
	}
	if strings.Contains(page, "<script src") || strings.Contains(page, "<link ") {
		t.Error("embedded UI HTML must not reference external scripts or stylesheets")
	}
}
