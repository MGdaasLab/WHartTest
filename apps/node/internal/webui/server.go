package webui

import (
	"crypto/rand"
	"crypto/subtle"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"strconv"
	"strings"
	"time"
)

//go:embed static/index.html
var indexHTML []byte

const uiCookieName = "wht_node_ui"

// Server exposes the loopback-only HTTP UI server protected by random token + cookie + Host/Origin checks.
type Server struct {
	mgr            *Manager
	token          string
	listener       net.Listener
	httpSrv        *http.Server
	allowedHosts   map[string]struct{}
	allowedOrigins map[string]struct{}
	launchURL      string
	onShutdown     func()
}

// NewServer binds to a loopback TCP address (e.g. "127.0.0.1:0") and prepares the local UI server.
func NewServer(addr string, mgr *Manager, onShutdown func()) (*Server, error) {
	if mgr == nil {
		return nil, errors.New("manager cannot be nil")
	}
	cleanAddr := strings.TrimSpace(addr)
	if cleanAddr == "" {
		cleanAddr = "127.0.0.1:0"
	}
	hostPart, _, err := net.SplitHostPort(cleanAddr)
	if err != nil {
		return nil, fmt.Errorf("invalid --addr %q: %w", cleanAddr, err)
	}
	if !isLoopbackHost(hostPart) {
		return nil, fmt.Errorf("refusing non-loopback --addr %q: local UI may only bind 127.0.0.1, localhost, or ::1", cleanAddr)
	}

	rawToken := make([]byte, 32)
	if _, err := rand.Read(rawToken); err != nil {
		return nil, fmt.Errorf("generate UI token: %w", err)
	}
	token := hex.EncodeToString(rawToken)

	ln, err := net.Listen("tcp", cleanAddr)
	if err != nil {
		return nil, fmt.Errorf("listen on %q: %w", cleanAddr, err)
	}

	tcpAddr, ok := ln.Addr().(*net.TCPAddr)
	if !ok {
		_ = ln.Close()
		return nil, errors.New("unexpected listener address type")
	}
	portStr := strconv.Itoa(tcpAddr.Port)

	allowedHosts := map[string]struct{}{
		"127.0.0.1:" + portStr: {},
		"localhost:" + portStr: {},
		"[::1]:" + portStr:     {},
	}
	allowedOrigins := map[string]struct{}{
		"http://127.0.0.1:" + portStr: {},
		"http://localhost:" + portStr: {},
		"http://[::1]:" + portStr:     {},
	}

	urlHost := "127.0.0.1:" + portStr
	if tcpAddr.IP != nil && tcpAddr.IP.To4() == nil && tcpAddr.IP.Equal(net.IPv6loopback) {
		urlHost = "[::1]:" + portStr
	}

	s := &Server{
		mgr:            mgr,
		token:          token,
		listener:       ln,
		allowedHosts:   allowedHosts,
		allowedOrigins: allowedOrigins,
		launchURL:      "http://" + urlHost + "/?token=" + token,
		onShutdown:     onShutdown,
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/", s.handleRoot)
	mux.HandleFunc("/api/status", s.handleStatus)
	mux.HandleFunc("/api/connect", s.handleConnect)
	mux.HandleFunc("/api/disconnect", s.handleDisconnect)
	mux.HandleFunc("/api/reset", s.handleReset)
	mux.HandleFunc("/api/shutdown", s.handleShutdown)

	s.httpSrv = &http.Server{
		Handler:           s.guardMiddleware(mux),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      30 * time.Second,
	}
	return s, nil
}

// LaunchURL returns the initial URL containing the one-time exchange query token.
func (s *Server) LaunchURL() string {
	return s.launchURL
}

// BaseURL returns the cookie-authenticated loopback URL without query token or trailing slash.
func (s *Server) BaseURL() string {
	idx := strings.Index(s.launchURL, "?")
	base := s.launchURL
	if idx > 0 {
		base = s.launchURL[:idx]
	}
	return strings.TrimRight(base, "/")
}

// Token returns the secret UI token (intended for local tests).
func (s *Server) Token() string {
	return s.token
}

// Serve accepts HTTP connections until Shutdown is called.
func (s *Server) Serve() error {
	err := s.httpSrv.Serve(s.listener)
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

// Close gracefully stops the HTTP server.
func (s *Server) Close() error {
	return s.httpSrv.Close()
}

func (s *Server) guardMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, ok := s.allowedHosts[r.Host]; !ok {
			http.Error(w, "Forbidden: invalid Host header", http.StatusForbidden)
			return
		}
		if r.Method == http.MethodPost {
			if origin := strings.TrimSpace(r.Header.Get("Origin")); origin != "" {
				if _, ok := s.allowedOrigins[origin]; !ok {
					http.Error(w, "Forbidden: cross-origin request rejected", http.StatusForbidden)
					return
				}
			}
		}
		next.ServeHTTP(w, r)
	})
}

func (s *Server) hasValidAuth(r *http.Request) bool {
	if cookie, err := r.Cookie(uiCookieName); err == nil && constantTimeMatch(cookie.Value, s.token) {
		return true
	}
	if headerTok := strings.TrimSpace(r.Header.Get("X-UI-Token")); headerTok != "" && constantTimeMatch(headerTok, s.token) {
		return true
	}
	return false
}

func (s *Server) handleRoot(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" {
		http.NotFound(w, r)
		return
	}
	if r.Method != http.MethodGet {
		http.Error(w, "Method Not Allowed", http.StatusMethodNotAllowed)
		return
	}

	if qTok := r.URL.Query().Get("token"); qTok != "" && constantTimeMatch(qTok, s.token) {
		http.SetCookie(w, &http.Cookie{
			Name:     uiCookieName,
			Value:    s.token,
			Path:     "/",
			HttpOnly: true,
			SameSite: http.SameSiteStrictMode,
		})
		http.Redirect(w, r, "/", http.StatusSeeOther)
		return
	}

	if !s.hasValidAuth(r) {
		http.Error(w, "Forbidden: open the launch URL printed by wharttest-node", http.StatusForbidden)
		return
	}

	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("X-Frame-Options", "DENY")
	w.Header().Set("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(indexHTML)
}

func (s *Server) handleStatus(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeJSONError(w, http.StatusMethodNotAllowed, "method not allowed")
		return
	}
	if !s.hasValidAuth(r) {
		writeJSONError(w, http.StatusForbidden, "forbidden")
		return
	}
	writeJSON(w, http.StatusOK, s.mgr.Status())
}

func (s *Server) handleConnect(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSONError(w, http.StatusMethodNotAllowed, "method not allowed")
		return
	}
	if !s.hasValidAuth(r) {
		writeJSONError(w, http.StatusForbidden, "forbidden")
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
	var req ConnectRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSONError(w, http.StatusBadRequest, "请求 JSON 格式无效")
		return
	}
	if err := s.mgr.Connect(req); err != nil {
		writeJSONError(w, http.StatusBadRequest, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, s.mgr.Status())
}

func (s *Server) handleDisconnect(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSONError(w, http.StatusMethodNotAllowed, "method not allowed")
		return
	}
	if !s.hasValidAuth(r) {
		writeJSONError(w, http.StatusForbidden, "forbidden")
		return
	}
	s.mgr.Disconnect()
	writeJSON(w, http.StatusOK, s.mgr.Status())
}

func (s *Server) handleReset(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSONError(w, http.StatusMethodNotAllowed, "method not allowed")
		return
	}
	if !s.hasValidAuth(r) {
		writeJSONError(w, http.StatusForbidden, "forbidden")
		return
	}
	if err := s.mgr.ResetCredential(); err != nil {
		writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, s.mgr.Status())
}

func (s *Server) handleShutdown(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSONError(w, http.StatusMethodNotAllowed, "method not allowed")
		return
	}
	if !s.hasValidAuth(r) {
		writeJSONError(w, http.StatusForbidden, "forbidden")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
	if f, ok := w.(http.Flusher); ok {
		f.Flush()
	}
	if s.onShutdown != nil {
		go func() {
			time.Sleep(50 * time.Millisecond)
			s.onShutdown()
		}()
	}
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func writeJSONError(w http.ResponseWriter, status int, message string) {
	writeJSON(w, status, map[string]string{"error": message})
}

func constantTimeMatch(a, b string) bool {
	if len(a) == 0 || len(a) != len(b) {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1
}

func isLoopbackHost(host string) bool {
	clean := strings.Trim(strings.TrimSpace(host), "[]")
	if strings.EqualFold(clean, "localhost") {
		return true
	}
	ip := net.ParseIP(clean)
	return ip != nil && ip.IsLoopback()
}
