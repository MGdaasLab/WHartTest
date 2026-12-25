package tunnel

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/MGdaasLab/WHartTest/apps/node/internal/host"
)

// RegisterResponse contains long-lived node credentials returned by POST /api/v1/nodes/register.
type RegisterResponse struct {
	NodeID           string `json:"nodeId"`
	NodeToken        string `json:"nodeToken"`
	TenantID         string `json:"tenantId"`
	ProjectID        string `json:"projectId"`
	Name             string `json:"name"`
	OSName           string `json:"osName"`
	Distro           string `json:"distro"`
	Arch             string `json:"arch"`
	HeartbeatSeconds int    `json:"heartbeatSeconds"`
}

// Register exchanges a one-time registration token for persistent node credentials.
func Register(
	ctx context.Context,
	serverURL string,
	registrationToken string,
	displayName string,
	profile host.Profile,
) (RegisterResponse, error) {
	endpoint, err := HTTPJoinPath(serverURL, "/api/v1/nodes/register")
	if err != nil {
		return RegisterResponse{}, err
	}

	payload := map[string]string{
		"registrationToken": strings.TrimSpace(registrationToken),
		"name":              strings.TrimSpace(displayName),
		"osName":            profile.OSName,
		"distro":            profile.Distro,
		"arch":              profile.Arch,
	}
	bodyBytes, err := json.Marshal(payload)
	if err != nil {
		return RegisterResponse{}, err
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
	if err != nil {
		return RegisterResponse{}, err
	}
	req.Header.Set("Content-Type", "application/json")

	client := &http.Client{Timeout: 15 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return RegisterResponse{}, fmt.Errorf("request %s failed: %w", endpoint, err)
	}
	defer resp.Body.Close()

	respBytes, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return RegisterResponse{}, fmt.Errorf("read register response: %w", err)
	}

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		var errBody struct {
			Code    string `json:"code"`
			Message string `json:"message"`
			Detail  string `json:"detail"`
		}
		_ = json.Unmarshal(respBytes, &errBody)
		msg := errBody.Message
		if msg == "" {
			msg = errBody.Detail
		}
		if msg == "" {
			msg = strings.TrimSpace(string(respBytes))
		}
		if errBody.Code != "" {
			return RegisterResponse{}, fmt.Errorf("register failed (HTTP %d, %s): %s", resp.StatusCode, errBody.Code, msg)
		}
		return RegisterResponse{}, fmt.Errorf("register failed (HTTP %d): %s", resp.StatusCode, msg)
	}

	var out RegisterResponse
	if err := json.Unmarshal(respBytes, &out); err != nil {
		return RegisterResponse{}, fmt.Errorf("decode register response: %w", err)
	}
	if strings.TrimSpace(out.NodeToken) == "" {
		return RegisterResponse{}, fmt.Errorf("register response missing nodeToken")
	}
	return out, nil
}
