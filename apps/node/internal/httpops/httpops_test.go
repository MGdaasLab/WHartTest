package httpops

import (
	"compress/gzip"
	"context"
	"encoding/base64"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
)

type fakeResolver struct {
	records map[string][]string
}

func (f fakeResolver) LookupIPAddr(_ context.Context, host string) ([]net.IPAddr, error) {
	ips, ok := f.records[strings.ToLower(host)]
	if !ok {
		return nil, errors.New("no such host")
	}
	out := make([]net.IPAddr, 0, len(ips))
	for _, s := range ips {
		out = append(out, net.IPAddr{IP: net.ParseIP(s)})
	}
	return out, nil
}

func mustDefaultPolicy(t *testing.T) *policy.Policy {
	t.Helper()
	p, err := policy.New(policy.Config{AllowedRoots: []string{t.TempDir()}})
	if err != nil {
		t.Fatalf("policy.New: %v", err)
	}
	return p
}

func TestDo_EmptyAllowlistDeniedFailClosed(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	h := NewHandler(mustDefaultPolicy(t))
	_, err := h.Do(context.Background(), RequestParams{
		Method:         "GET",
		URL:            srv.URL,
		AllowedTargets: nil,
	})
	var reqErr *RequestError
	if !errors.As(err, &reqErr) || reqErr.Code != "target_not_allowed" {
		t.Fatalf("expected target_not_allowed, got %v", err)
	}
}

func TestDo_LoopbackAllowedWhenExplicitlyWhitelisted(t *testing.T) {
	var seenHeader string
	var seenBody string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenHeader = r.Header.Get("X-Custom")
		b, _ := io.ReadAll(r.Body)
		seenBody = string(b)
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("X-Resp", "ok")
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{"hello":"local"}`))
	}))
	defer srv.Close()

	h := NewHandler(mustDefaultPolicy(t))
	res, err := h.Do(context.Background(), RequestParams{
		Method:         "POST",
		URL:            srv.URL + "/api/items",
		Headers:        map[string]string{"X-Custom": "token-123", "Content-Type": "application/json"},
		Body:           `{"name":"demo"}`,
		AllowedTargets: []string{"127.0.0.1"},
	})
	if err != nil {
		t.Fatalf("expected success, got %v", err)
	}
	if res.StatusCode != http.StatusCreated {
		t.Fatalf("status=%d want 201", res.StatusCode)
	}
	if seenHeader != "token-123" || seenBody != `{"name":"demo"}` {
		t.Fatalf("unexpected upstream request header=%q body=%q", seenHeader, seenBody)
	}
	if res.Body != `{"hello":"local"}` || res.Headers["X-Resp"] != "ok" {
		t.Fatalf("unexpected response %+v", res)
	}
}

func TestDo_HardBlockedMetadataCannotBeAllowed(t *testing.T) {
	h := NewHandlerWithResolver(mustDefaultPolicy(t), fakeResolver{
		records: map[string][]string{
			"meta.evil.local": {"169.254.169.254"},
			"ali.evil.local":  {"100.100.100.200"},
			"v6.evil.local":   {"::ffff:169.254.169.254"},
		},
	})
	cases := []struct {
		url     string
		allowed []string
	}{
		{"http://169.254.169.254/latest/meta-data/", []string{"169.254.169.254", "169.254.0.0/16"}},
		{"http://meta.evil.local/", []string{"meta.evil.local"}},
		{"http://ali.evil.local/", []string{"ali.evil.local", "100.100.100.200"}},
		{"http://v6.evil.local/", []string{"v6.evil.local"}},
	}
	for _, tc := range cases {
		_, err := h.Do(context.Background(), RequestParams{
			URL:            tc.url,
			AllowedTargets: tc.allowed,
		})
		var reqErr *RequestError
		if !errors.As(err, &reqErr) || reqErr.Code != "target_blocked" {
			t.Fatalf("url=%s expected target_blocked, got %v", tc.url, err)
		}
	}
}

func TestDo_RedirectsNotFollowedByDefaultAndRevalidatedWhenEnabled(t *testing.T) {
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("final:" + r.Header.Get("Authorization")))
	}))
	defer target.Close()

	hop := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL, http.StatusFound)
	}))
	defer hop.Close()

	h := NewHandler(mustDefaultPolicy(t))
	// Default: does not follow redirect
	res, err := h.Do(context.Background(), RequestParams{
		URL:            hop.URL,
		AllowedTargets: []string{"127.0.0.1"},
	})
	if err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if res.StatusCode != http.StatusFound {
		t.Fatalf("expected 302, got %d", res.StatusCode)
	}

	// FollowRedirects: strips Authorization on cross-origin redirect (different ephemeral port)
	res2, err := h.Do(context.Background(), RequestParams{
		URL:             hop.URL,
		Headers:         map[string]string{"Authorization": "Bearer secret"},
		AllowedTargets:  []string{"127.0.0.1"},
		FollowRedirects: true,
	})
	if err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if res2.StatusCode != http.StatusOK || res2.Body != "final:" {
		t.Fatalf("expected stripped auth on cross-origin redirect, got status=%d body=%q", res2.StatusCode, res2.Body)
	}

	// Redirect to blocked metadata IP must fail closed
	evilHop := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "http://169.254.169.254/latest", http.StatusFound)
	}))
	defer evilHop.Close()
	_, err = h.Do(context.Background(), RequestParams{
		URL:             evilHop.URL,
		AllowedTargets:  []string{"127.0.0.1"},
		FollowRedirects: true,
	})
	var reqErr *RequestError
	if !errors.As(err, &reqErr) || reqErr.Code != "target_blocked" {
		t.Fatalf("expected target_blocked on redirect hop, got %v", err)
	}
}

func TestDo_GzipDecompressionAndTruncation(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Encoding", "gzip")
		w.Header().Set("Content-Type", "text/plain")
		gz := gzip.NewWriter(w)
		_, _ = gz.Write([]byte(strings.Repeat("a", 8192)))
		_ = gz.Close()
	}))
	defer srv.Close()

	h := NewHandler(mustDefaultPolicy(t))
	res, err := h.Do(context.Background(), RequestParams{
		URL:              srv.URL,
		AllowedTargets:   []string{"127.0.0.1"},
		MaxResponseBytes: 4096,
		IncludeRawBody:   true,
	})
	if err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if !res.Truncated || res.Size != 4096 || len(res.Body) != 4096 {
		t.Fatalf("expected truncated 4096 body, got truncated=%v size=%d len=%d", res.Truncated, res.Size, len(res.Body))
	}
	decoded, err := base64.StdEncoding.DecodeString(res.BodyBase64)
	if err != nil || len(decoded) != 4096 {
		t.Fatalf("unexpected bodyBase64 len=%d err=%v", len(decoded), err)
	}
}

func TestDo_TLSSkipVerify(t *testing.T) {
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("secure-ok"))
	}))
	defer srv.Close()

	h := NewHandler(mustDefaultPolicy(t))
	// Self-signed cert fails without InsecureSkipVerify
	_, err := h.Do(context.Background(), RequestParams{
		URL:            srv.URL,
		AllowedTargets: []string{"127.0.0.1"},
	})
	var reqErr *RequestError
	if !errors.As(err, &reqErr) || reqErr.Code != "tls_error" {
		t.Fatalf("expected tls_error for self-signed cert, got %v", err)
	}

	// Succeeds when InsecureSkipVerify is true
	res, err := h.Do(context.Background(), RequestParams{
		URL:                srv.URL,
		AllowedTargets:     []string{"127.0.0.1"},
		InsecureSkipVerify: true,
	})
	if err != nil || res.StatusCode != http.StatusOK || res.Body != "secure-ok" {
		t.Fatalf("expected success with InsecureSkipVerify, got res=%+v err=%v", res, err)
	}
}
