// Package httpops implements controlled outbound HTTP(S) execution on wharttest-node
// for the `http.request` JSON-RPC method.
//
// Security model (fail-closed, mirroring wharttest_plugin_sdk.outbound):
//   - Only http and https schemes; only standard HTTP methods.
//   - Hard IP blocklist (cloud metadata, link-local, multicast, unspecified, reserved 240/4)
//     is enforced on every resolved IP and can NEVER be bypassed by any allowlist.
//   - Explicit AllowedTargets allowlist is mandatory: an empty list denies every target.
//     Loopback addresses (127.0.0.1, ::1, localhost) are permitted ONLY when explicitly
//     matched by AllowedTargets (enabling local dev-server testing via a user's private node).
//   - DNS is resolved once before dialing and the TCP connection is pinned to the validated IP
//     (preventing DNS rebinding), while TLS SNI and Host header keep the original hostname.
//   - Redirects are not followed by default (matching API testing assertions); when enabled,
//     every hop is re-validated and sensitive headers are stripped on cross-origin redirects.
//   - Request headers and body are never logged or written to disk.
package httpops

import (
	"bytes"
	"compress/gzip"
	"compress/zlib"
	"context"
	"crypto/tls"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/policy"
)

const (
	defaultTimeoutMs        = 30_000
	minTimeoutMs            = 1_000
	hardMaxTimeoutMs        = 120_000
	defaultMaxResponseBytes = 2 * 1024 * 1024  // 2 MiB
	minResponseBytes        = 4 * 1024         // 4 KiB
	hardMaxResponseBytes    = 10 * 1024 * 1024 // 10 MiB
	maxRequestBodyBytes     = 5 * 1024 * 1024  // 5 MiB (matches backend SDK)
	maxRedirectHops         = 5
)

var allowedMethods = map[string]struct{}{
	http.MethodGet:     {},
	http.MethodPost:    {},
	http.MethodPut:     {},
	http.MethodPatch:   {},
	http.MethodDelete:  {},
	http.MethodHead:    {},
	http.MethodOptions: {},
}

// Hard-blocked networks that can never be opened by any allowlist entry.
var blockedPrefixes = mustParsePrefixes(
	"0.0.0.0/8",
	"100.100.100.200/32", // Alibaba Cloud ECS metadata
	"169.254.0.0/16",     // Link-local & AWS/GCP/Azure metadata
	"224.0.0.0/4",        // Multicast
	"240.0.0.0/4",        // Reserved
	"fe80::/10",          // IPv6 link-local
	"ff00::/8",           // IPv6 multicast
	"fd00:ec2::254/128",  // AWS IMDS IPv6
	"::/128",             // Unspecified IPv6
)

var embeddedLow32Prefixes = mustParsePrefixes(
	"64:ff9b::/96",       // RFC 6052 NAT64 well-known
	"64:ff9b:1::/48",     // RFC 8215 local-use NAT64
	"2001::/32",          // Teredo (inverted client addr, still checked conservatively)
	"::/96",              // Deprecated IPv4-compatible IPv6
)

func mustParsePrefixes(raw ...string) []netip.Prefix {
	out := make([]netip.Prefix, 0, len(raw))
	for _, s := range raw {
		out = append(out, netip.MustParsePrefix(s))
	}
	return out
}

// RequestError carries a structured outbound error code aligned with wharttest_plugin_sdk.outbound.
type RequestError struct {
	Code    string
	Message string
}

func (e *RequestError) Error() string {
	return fmt.Sprintf("%s: %s", e.Code, e.Message)
}

// RequestParams is the JSON-RPC payload for `http.request`.
type RequestParams struct {
	Method             string            `json:"method"`
	URL                string            `json:"url"`
	Headers            map[string]string `json:"headers,omitempty"`
	Body               string            `json:"body,omitempty"`
	BodyBase64         string            `json:"bodyBase64,omitempty"`
	AllowedTargets     []string          `json:"allowedTargets"`
	TimeoutMs          int               `json:"timeoutMs,omitempty"`
	MaxResponseBytes   int               `json:"maxResponseBytes,omitempty"`
	InsecureSkipVerify bool              `json:"insecureSkipVerify,omitempty"`
	FollowRedirects    bool              `json:"followRedirects,omitempty"`
	IncludeRawBody     bool              `json:"includeRawBody,omitempty"`
}

// ResponseResult matches wharttest_plugin_sdk.outbound.send() output shape.
type ResponseResult struct {
	StatusCode   int               `json:"statusCode"`
	StatusText   string            `json:"statusText"`
	DurationMs   int64             `json:"durationMs"`
	Size         int               `json:"size"`
	Headers      map[string]string `json:"headers"`
	Body         string            `json:"body"`
	BodyBase64   string            `json:"bodyBase64,omitempty"`
	Truncated    bool              `json:"truncated"`
	ContentType  string            `json:"contentType"`
	Error        *string           `json:"error"`
	FinalURL     string            `json:"finalUrl,omitempty"`
}

// Resolver allows tests to inject deterministic DNS resolution.
type Resolver interface {
	LookupIPAddr(ctx context.Context, host string) ([]net.IPAddr, error)
}

// Handler executes validated outbound HTTP requests on the local host.
type Handler struct {
	policy   *policy.Policy
	resolver Resolver
}

// NewHandler creates a Handler bounded by the local node policy.
func NewHandler(p *policy.Policy) *Handler {
	return &Handler{
		policy:   p,
		resolver: net.DefaultResolver,
	}
}

// NewHandlerWithResolver creates a Handler with a custom DNS resolver (for tests).
func NewHandlerWithResolver(p *policy.Policy, r Resolver) *Handler {
	if r == nil {
		r = net.DefaultResolver
	}
	return &Handler{policy: p, resolver: r}
}

type allowlist struct {
	addrs     map[netip.Addr]struct{}
	prefixes  []netip.Prefix
	hostnames map[string]struct{}
}

func (a allowlist) empty() bool {
	return len(a.addrs) == 0 && len(a.prefixes) == 0 && len(a.hostnames) == 0
}

func normalizeHostname(h string) string {
	return strings.TrimSuffix(strings.ToLower(strings.TrimSpace(h)), ".")
}

func parseAllowlist(entries []string) allowlist {
	al := allowlist{
		addrs:     make(map[netip.Addr]struct{}),
		hostnames: make(map[string]struct{}),
	}
	for _, raw := range entries {
		clean := strings.TrimSpace(raw)
		if clean == "" {
			continue
		}
		// Strip optional IPv6 brackets
		unbracketed := strings.TrimSuffix(strings.TrimPrefix(clean, "["), "]")
		if strings.Contains(unbracketed, "/") {
			if pfx, err := netip.ParsePrefix(unbracketed); err == nil {
				al.prefixes = append(al.prefixes, pfx.Masked())
			}
			continue
		}
		if addr, err := netip.ParseAddr(unbracketed); err == nil {
			al.addrs[addr.Unmap()] = struct{}{}
			continue
		}
		// Reject scheme/path/port/wildcard fragments in hostname entries (fail-closed)
		if strings.ContainsAny(clean, ":/?* \t\r\n") {
			continue
		}
		norm := normalizeHostname(clean)
		if norm != "" {
			al.hostnames[norm] = struct{}{}
		}
	}
	return al
}

func (a allowlist) matchesAddr(addr netip.Addr) bool {
	u := addr.Unmap()
	if _, ok := a.addrs[u]; ok {
		return true
	}
	for _, pfx := range a.prefixes {
		if pfx.Contains(u) {
			return true
		}
	}
	return false
}

func (a allowlist) matchesHost(host string) bool {
	norm := normalizeHostname(host)
	if norm == "" {
		return false
	}
	_, ok := a.hostnames[norm]
	return ok
}

func isBlockedAddr(raw netip.Addr) bool {
	addr := raw.Unmap()
	if !addr.IsValid() {
		return true
	}
	if addr.Is6() && !addr.IsLoopback() && !addr.IsUnspecified() {
		if embedded, ok := extractEmbeddedIPv4(addr); ok {
			if isBlockedAddr(embedded) {
				return true
			}
		}
	}
	if addr.IsMulticast() || addr.IsUnspecified() || addr.IsLinkLocalUnicast() || addr.IsLinkLocalMulticast() {
		return true
	}
	for _, pfx := range blockedPrefixes {
		if pfx.Contains(addr) {
			return true
		}
	}
	return false
}

func extractEmbeddedIPv4(addr netip.Addr) (netip.Addr, bool) {
	b := addr.As16()
	// 6to4: 2002::/16 embeds IPv4 in bytes [2:6]
	if b[0] == 0x20 && b[1] == 0x02 {
		return netip.AddrFrom4([4]byte{b[2], b[3], b[4], b[5]}), true
	}
	for _, pfx := range embeddedLow32Prefixes {
		if pfx.Contains(addr) {
			return netip.AddrFrom4([4]byte{b[12], b[13], b[14], b[15]}), true
		}
	}
	return netip.Addr{}, false
}

type resolvedTarget struct {
	parsedURL  *url.URL
	hostname   string
	port       string
	hostHeader string
	pinnedIP   netip.Addr
}

func (h *Handler) resolveTarget(ctx context.Context, rawURL string, al allowlist) (*resolvedTarget, error) {
	u, err := url.Parse(strings.TrimSpace(rawURL))
	if err != nil || u == nil {
		return nil, &RequestError{Code: "invalid_url", Message: "请求 URL 格式无效。"}
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" {
		return nil, &RequestError{Code: "invalid_url", Message: "仅允许 http 或 https 协议。"}
	}
	if u.User != nil {
		return nil, &RequestError{Code: "invalid_url", Message: "URL 不允许包含内嵌凭据。"}
	}
	hostname := u.Hostname()
	if hostname == "" {
		return nil, &RequestError{Code: "invalid_url", Message: "请求 URL 缺少主机名。"}
	}
	port := u.Port()
	if port == "" {
		if scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	} else {
		pNum, pErr := strconv.Atoi(port)
		if pErr != nil || pNum < 1 || pNum > 65535 {
			return nil, &RequestError{Code: "invalid_url", Message: "请求 URL 端口无效。"}
		}
	}

	if al.empty() {
		return nil, &RequestError{
			Code:    "target_not_allowed",
			Message: fmt.Sprintf("目标 %s 不在项目出网白名单中（当前白名单为空）。", hostname),
		}
	}

	var ips []netip.Addr
	if literal, parseErr := netip.ParseAddr(hostname); parseErr == nil {
		ips = []netip.Addr{literal.Unmap()}
	} else {
		looked, lookupErr := h.resolver.LookupIPAddr(ctx, hostname)
		if lookupErr != nil || len(looked) == 0 {
			return nil, &RequestError{
				Code:    "dns_error",
				Message: fmt.Sprintf("无法解析主机 %s。", hostname),
			}
		}
		for _, item := range looked {
			if addr, ok := netip.AddrFromSlice(item.IP); ok {
				ips = append(ips, addr.Unmap())
			}
		}
		if len(ips) == 0 {
			return nil, &RequestError{
				Code:    "dns_error",
				Message: fmt.Sprintf("无法解析主机 %s。", hostname),
			}
		}
	}

	// Hard IP blocklist runs BEFORE allowlist and rejects if ANY resolved IP is blocked.
	for _, ip := range ips {
		if isBlockedAddr(ip) {
			return nil, &RequestError{
				Code:    "target_blocked",
				Message: fmt.Sprintf("目标地址 %s 命中安全禁止网段，已拒绝访问。", hostname),
			}
		}
	}

	// Allowlist check: either the exact hostname is allowed, or EVERY resolved IP matches an allowed IP/CIDR.
	hostAllowed := al.matchesHost(hostname)
	if !hostAllowed {
		for _, ip := range ips {
			if !al.matchesAddr(ip) {
				return nil, &RequestError{
					Code:    "target_not_allowed",
					Message: fmt.Sprintf("目标 %s 未在项目出网白名单中，已拒绝访问。", hostname),
				}
			}
		}
	}

	// Prefer IPv4 when both v4 and v6 are returned (e.g. localhost -> 127.0.0.1 over ::1).
	pinned := ips[0]
	for _, ip := range ips {
		if ip.Is4() {
			pinned = ip
			break
		}
	}

	hostHeader := u.Host
	return &resolvedTarget{
		parsedURL:  u,
		hostname:   hostname,
		port:       port,
		hostHeader: hostHeader,
		pinnedIP:   pinned,
	}, nil
}

func (h *Handler) effectiveTimeout(reqMs int) time.Duration {
	ms := reqMs
	if ms <= 0 {
		ms = defaultTimeoutMs
	}
	maxMs := hardMaxTimeoutMs
	if h.policy != nil && h.policy.MaxExecTimeoutSeconds > 0 {
		policyMs := h.policy.MaxExecTimeoutSeconds * 1000
		if policyMs < maxMs {
			maxMs = policyMs
		}
	}
	if ms < minTimeoutMs {
		ms = minTimeoutMs
	}
	if ms > maxMs {
		ms = maxMs
	}
	return time.Duration(ms) * time.Millisecond
}

func effectiveMaxResponseBytes(reqMax int) int {
	n := reqMax
	if n <= 0 {
		n = defaultMaxResponseBytes
	}
	if n < minResponseBytes {
		n = minResponseBytes
	}
	if n > hardMaxResponseBytes {
		n = hardMaxResponseBytes
	}
	return n
}

func decodeRequestBody(params RequestParams) ([]byte, error) {
	if strings.TrimSpace(params.BodyBase64) != "" {
		raw, err := base64.StdEncoding.DecodeString(strings.TrimSpace(params.BodyBase64))
		if err != nil {
			return nil, &RequestError{Code: "request_error", Message: "bodyBase64 不是合法的 base64 编码。"}
		}
		if len(raw) > maxRequestBodyBytes {
			return nil, &RequestError{Code: "request_error", Message: "请求体过大（上限 5 MB）。"}
		}
		return raw, nil
	}
	raw := []byte(params.Body)
	if len(raw) > maxRequestBodyBytes {
		return nil, &RequestError{Code: "request_error", Message: "请求体过大（上限 5 MB）。"}
	}
	return raw, nil
}

func validateHeaders(raw map[string]string) (http.Header, error) {
	out := make(http.Header, len(raw))
	for k, v := range raw {
		name := strings.TrimSpace(k)
		if name == "" {
			continue
		}
		if strings.ContainsAny(name, "\r\n:") || strings.ContainsAny(v, "\r\n") {
			return nil, &RequestError{Code: "request_error", Message: "请求头包含非法换行或控制字符。"}
		}
		out.Set(name, v)
	}
	return out, nil
}

func flattenHeaders(h http.Header) map[string]string {
	out := make(map[string]string, len(h))
	for k, vals := range h {
		out[k] = strings.Join(vals, ", ")
	}
	return out
}

func isSameOrigin(a, b *url.URL) bool {
	if a == nil || b == nil {
		return false
	}
	portOf := func(u *url.URL) string {
		if p := u.Port(); p != "" {
			return p
		}
		if strings.EqualFold(u.Scheme, "https") {
			return "443"
		}
		return "80"
	}
	return strings.EqualFold(a.Scheme, b.Scheme) &&
		strings.EqualFold(a.Hostname(), b.Hostname()) &&
		portOf(a) == portOf(b)
}

func classifyTransportError(err error, timeout time.Duration) *RequestError {
	if err == nil {
		return nil
	}
	var reqErr *RequestError
	if errors.As(err, &reqErr) {
		return reqErr
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return &RequestError{
			Code:    "timeout",
			Message: fmt.Sprintf("请求超时（超过 %.0f 秒）。", timeout.Seconds()),
		}
	}
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		return &RequestError{
			Code:    "timeout",
			Message: fmt.Sprintf("请求超时（超过 %.0f 秒）。", timeout.Seconds()),
		}
	}
	var tlsErr tls.RecordHeaderError
	var unknownAuthErr interface{ Error() string }
	msg := err.Error()
	_ = unknownAuthErr
	if errors.As(err, &tlsErr) || strings.Contains(strings.ToLower(msg), "tls:") ||
		strings.Contains(strings.ToLower(msg), "x509:") {
		return &RequestError{
			Code:    "tls_error",
			Message: fmt.Sprintf("TLS 证书或握手失败：%s", msg),
		}
	}
	return &RequestError{
		Code:    "connect_error",
		Message: fmt.Sprintf("连接目标服务失败：%s", msg),
	}
}

func decompressIfNeeded(raw []byte, contentEncoding string, maxBytes int, truncated bool) ([]byte, bool) {
	enc := strings.ToLower(strings.TrimSpace(contentEncoding))
	if enc == "" || enc == "identity" || len(raw) == 0 {
		return raw, truncated
	}
	var r io.ReadCloser
	var err error
	switch enc {
	case "gzip":
		r, err = gzip.NewReader(bytes.NewReader(raw))
	case "deflate":
		r, err = zlib.NewReader(bytes.NewReader(raw))
	default:
		return raw, truncated
	}
	if err != nil {
		return raw, truncated
	}
	defer r.Close()
	limited := io.LimitReader(r, int64(maxBytes)+1)
	decoded, readErr := io.ReadAll(limited)
	if readErr != nil && len(decoded) == 0 {
		return raw, truncated
	}
	if len(decoded) > maxBytes {
		return decoded[:maxBytes], true
	}
	return decoded, truncated
}

// Do executes one validated HTTP request on the node.
func (h *Handler) Do(ctx context.Context, params RequestParams) (ResponseResult, error) {
	method := strings.ToUpper(strings.TrimSpace(params.Method))
	if method == "" {
		method = http.MethodGet
	}
	if _, ok := allowedMethods[method]; !ok {
		return ResponseResult{}, &RequestError{
			Code:    "request_error",
			Message: fmt.Sprintf("不支持的 HTTP 方法：%s。", method),
		}
	}
	bodyBytes, err := decodeRequestBody(params)
	if err != nil {
		return ResponseResult{}, err
	}
	reqHeaders, err := validateHeaders(params.Headers)
	if err != nil {
		return ResponseResult{}, err
	}

	al := parseAllowlist(params.AllowedTargets)
	timeout := h.effectiveTimeout(params.TimeoutMs)
	maxRespBytes := effectiveMaxResponseBytes(params.MaxResponseBytes)

	reqCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	currentURL := strings.TrimSpace(params.URL)
	currentMethod := method
	currentBody := bodyBytes
	currentHeaders := reqHeaders.Clone()

	started := time.Now()
	var prevURL *url.URL

	for hop := 0; hop <= maxRedirectHops; hop++ {
		target, resolveErr := h.resolveTarget(reqCtx, currentURL, al)
		if resolveErr != nil {
			return ResponseResult{}, resolveErr
		}
		if hop > 0 && !isSameOrigin(prevURL, target.parsedURL) {
			currentHeaders.Del("Authorization")
			currentHeaders.Del("Proxy-Authorization")
			currentHeaders.Del("Cookie")
		}

		var bodyReader io.Reader
		if len(currentBody) > 0 {
			bodyReader = bytes.NewReader(currentBody)
		}
		httpReq, buildErr := http.NewRequestWithContext(reqCtx, currentMethod, target.parsedURL.String(), bodyReader)
		if buildErr != nil {
			return ResponseResult{}, &RequestError{Code: "request_error", Message: buildErr.Error()}
		}
		for k, vals := range currentHeaders {
			if strings.EqualFold(k, "Host") && len(vals) > 0 {
				httpReq.Host = vals[0]
				continue
			}
			for _, v := range vals {
				httpReq.Header.Add(k, v)
			}
		}
		if len(currentBody) > 0 {
			httpReq.ContentLength = int64(len(currentBody))
		}

		dialer := &net.Dialer{Timeout: timeout}
		pinnedAddr := net.JoinHostPort(target.pinnedIP.String(), target.port)
		transport := &http.Transport{
			Proxy: nil, // Never inherit host HTTP_PROXY env vars
			DialContext: func(dCtx context.Context, network, _ string) (net.Conn, error) {
				return dialer.DialContext(dCtx, network, pinnedAddr)
			},
			DisableCompression: true, // Handle decompression explicitly with size cap
			TLSClientConfig: &tls.Config{
				ServerName:         target.hostname,
				InsecureSkipVerify: params.InsecureSkipVerify, //nolint:gosec // explicit per-environment setting
			},
		}
		client := &http.Client{
			Transport: transport,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
		}

		resp, doErr := client.Do(httpReq)
		if doErr != nil {
			transport.CloseIdleConnections()
			return ResponseResult{}, classifyTransportError(doErr, timeout)
		}

		// Handle optional redirect following with full re-validation on next hop.
		if params.FollowRedirects && isRedirectStatus(resp.StatusCode) {
			loc := strings.TrimSpace(resp.Header.Get("Location"))
			_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
			_ = resp.Body.Close()
			transport.CloseIdleConnections()
			if loc != "" {
				if hop == maxRedirectHops {
					return ResponseResult{}, &RequestError{
						Code:    "request_error",
						Message: fmt.Sprintf("重定向次数超过上限（%d 次）。", maxRedirectHops),
					}
				}
				nextURL, parseErr := target.parsedURL.Parse(loc)
				if parseErr != nil {
					return ResponseResult{}, &RequestError{Code: "invalid_url", Message: "重定向 Location 地址无效。"}
				}
				prevURL = target.parsedURL
				currentURL = nextURL.String()
				if resp.StatusCode == http.StatusSeeOther ||
					((resp.StatusCode == http.StatusMovedPermanently || resp.StatusCode == http.StatusFound) &&
						currentMethod == http.MethodPost) {
					currentMethod = http.MethodGet
					currentBody = nil
					currentHeaders.Del("Content-Length")
					currentHeaders.Del("Content-Type")
				}
				continue
			}
		}

		limited := io.LimitReader(resp.Body, int64(maxRespBytes)+1)
		rawBody, readErr := io.ReadAll(limited)
		_ = resp.Body.Close()
		transport.CloseIdleConnections()

		var readErrText *string
		if readErr != nil {
			msg := readErr.Error()
			readErrText = &msg
		}
		truncated := len(rawBody) > maxRespBytes
		if truncated {
			rawBody = rawBody[:maxRespBytes]
		}
		contentEncoding := resp.Header.Get("Content-Encoding")
		contentType := resp.Header.Get("Content-Type")
		rawBody, truncated = decompressIfNeeded(rawBody, contentEncoding, maxRespBytes, truncated)

		statusText := resp.Status
		prefix := strconv.Itoa(resp.StatusCode) + " "
		statusText = strings.TrimPrefix(statusText, prefix)

		res := ResponseResult{
			StatusCode:  resp.StatusCode,
			StatusText:  statusText,
			DurationMs:  time.Since(started).Milliseconds(),
			Size:        len(rawBody),
			Headers:     flattenHeaders(resp.Header),
			Body:        string(rawBody),
			Truncated:   truncated || readErrText != nil,
			ContentType: contentType,
			Error:       readErrText,
			FinalURL:    target.parsedURL.String(),
		}
		if params.IncludeRawBody {
			res.BodyBase64 = base64.StdEncoding.EncodeToString(rawBody)
		}
		return res, nil
	}

	return ResponseResult{}, &RequestError{Code: "request_error", Message: "请求未能完成。"}
}

func isRedirectStatus(code int) bool {
	return code == http.StatusMovedPermanently ||
		code == http.StatusFound ||
		code == http.StatusSeeOther ||
		code == http.StatusTemporaryRedirect ||
		code == http.StatusPermanentRedirect
}
