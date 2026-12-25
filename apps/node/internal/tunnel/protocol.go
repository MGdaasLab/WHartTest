// Package tunnel implements Control Plane registration, WSS transport, and JSON-RPC 2.0 dispatch.
package tunnel

import (
	"encoding/json"
	"fmt"
	"net/url"
	"strings"
)

// RPCError represents a JSON-RPC 2.0 error payload.
type RPCError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

// IncomingFrame captures either a Server->Node RPC request or an ack response.
type IncomingFrame struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      any             `json:"id,omitempty"`
	Method  string          `json:"method,omitempty"`
	Params  json.RawMessage `json:"params,omitempty"`
	Result  json.RawMessage `json:"result,omitempty"`
	Error   *RPCError       `json:"error,omitempty"`
}

// OutgoingRequest sends a JSON-RPC request/notification from Node to Control Plane.
type OutgoingRequest struct {
	JSONRPC string `json:"jsonrpc"`
	ID      string `json:"id,omitempty"`
	Method  string `json:"method"`
	Params  any    `json:"params,omitempty"`
}

// OutgoingResponse replies to a Server -> Node JSON-RPC request.
type OutgoingResponse struct {
	JSONRPC string    `json:"jsonrpc"`
	ID      any       `json:"id"`
	Result  any       `json:"result,omitempty"`
	Error   *RPCError `json:"error,omitempty"`
}

// HTTPJoinPath builds an HTTP(S) endpoint URL from base serverURL and relative API path.
func HTTPJoinPath(serverURL, relPath string) (string, error) {
	parsed, err := parseServerURL(serverURL)
	if err != nil {
		return "", err
	}
	basePath := strings.TrimRight(parsed.Path, "/")
	if !strings.HasPrefix(relPath, "/") {
		relPath = "/" + relPath
	}
	parsed.Path = basePath + relPath
	parsed.RawQuery = ""
	parsed.Fragment = ""
	return parsed.String(), nil
}

// WSURLFromHTTP maps http(s)://... server URLs to ws(s)://.../api/ws/nodes/connect.
func WSURLFromHTTP(serverURL string) (string, error) {
	parsed, err := parseServerURL(serverURL)
	if err != nil {
		return "", err
	}
	switch strings.ToLower(parsed.Scheme) {
	case "https", "wss":
		parsed.Scheme = "wss"
	case "http", "ws":
		parsed.Scheme = "ws"
	default:
		return "", fmt.Errorf("unsupported server URL scheme %q", parsed.Scheme)
	}
	basePath := strings.TrimRight(parsed.Path, "/")
	parsed.Path = basePath + "/api/ws/nodes/connect"
	parsed.RawQuery = ""
	parsed.Fragment = ""
	return parsed.String(), nil
}

func parseServerURL(raw string) (*url.URL, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, fmt.Errorf("server URL cannot be empty")
	}
	if !strings.Contains(trimmed, "://") {
		trimmed = "http://" + trimmed
	}
	parsed, err := url.Parse(trimmed)
	if err != nil {
		return nil, fmt.Errorf("invalid server URL %q: %w", raw, err)
	}
	if strings.TrimSpace(parsed.Host) == "" {
		return nil, fmt.Errorf("server URL %q is missing host", raw)
	}
	return parsed, nil
}
