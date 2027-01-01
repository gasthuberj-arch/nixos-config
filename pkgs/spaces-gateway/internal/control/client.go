package control

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/orchestrator"
)

const maxResponseBytes = 2 << 20

// StartConflictError is returned by Client.Start when the gateway responds with
// HTTP 503 because gaming priority currently reserves the GPU.
type StartConflictError struct {
	Message string
	Space   orchestrator.SpaceStatus
}

// Error implements error.
func (e *StartConflictError) Error() string {
	if e.Message != "" {
		return e.Message
	}
	return orchestrator.ErrGamingActive.Error()
}

// Unwrap lets callers match errors.Is(err, orchestrator.ErrGamingActive).
func (e *StartConflictError) Unwrap() error {
	return orchestrator.ErrGamingActive
}

// Client is the typed seam used by cmd/spaces to invoke the spaces-gateway
// control API, allowing CLI tests to inject an in-memory fake.
type Client interface {
	Status(ctx context.Context) (StatusResponse, error)
	Start(ctx context.Context, slug string) (orchestrator.SpaceStatus, error)
	Sleep(ctx context.Context, slug string) (orchestrator.SpaceStatus, error)
	SleepAllGPU(ctx context.Context) (SleepAllResponse, error)
	Logs(ctx context.Context, slug string, tail int) (SpaceLogsResponse, error)
	GamingLock(ctx context.Context, source string) (GamingLockResponse, error)
	GamingUnlock(ctx context.Context, source string) (GamingUnlockResponse, error)
}

// UnixClient is the Unix domain socket adapter implementing Client.
type UnixClient struct {
	socketPath string
	httpClient *http.Client
}

// NewUnixClient creates a Client that dials sockPath over a Unix domain socket.
func NewUnixClient(sockPath string) *UnixClient {
	d := &net.Dialer{Timeout: 5 * time.Second}
	return &UnixClient{
		socketPath: sockPath,
		httpClient: &http.Client{
			Transport: &http.Transport{
				DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
					return d.DialContext(ctx, "unix", sockPath)
				},
			},
			Timeout: 30 * time.Second,
		},
	}
}

// Status fetches GET /v1/status.
func (c *UnixClient) Status(ctx context.Context) (StatusResponse, error) {
	var out StatusResponse
	_, err := c.do(ctx, http.MethodGet, "/v1/status", &out)
	return out, err
}

// Start invokes POST /v1/spaces/<slug>/start. On HTTP 503 it decodes the
// StartConflictResponse and returns its Space alongside *StartConflictError.
func (c *UnixClient) Start(ctx context.Context, slug string) (orchestrator.SpaceStatus, error) {
	path := "/v1/spaces/" + url.PathEscape(slug) + "/start"
	code, body, err := c.doRaw(ctx, http.MethodPost, path)
	if err != nil {
		return orchestrator.SpaceStatus{}, err
	}
	if code == http.StatusServiceUnavailable {
		var conflict StartConflictResponse
		_ = json.Unmarshal(body, &conflict)
		return conflict.Space, &StartConflictError{
			Message: conflict.Error,
			Space:   conflict.Space,
		}
	}
	if code >= 400 {
		return orchestrator.SpaceStatus{}, formatHTTPError(http.MethodPost, path, code, body)
	}
	var out orchestrator.SpaceStatus
	if len(body) > 0 {
		if err := json.Unmarshal(body, &out); err != nil {
			return orchestrator.SpaceStatus{}, fmt.Errorf("decode response: %w", err)
		}
	}
	return out, nil
}

// Sleep invokes POST /v1/spaces/<slug>/sleep.
func (c *UnixClient) Sleep(ctx context.Context, slug string) (orchestrator.SpaceStatus, error) {
	var out orchestrator.SpaceStatus
	_, err := c.do(ctx, http.MethodPost, "/v1/spaces/"+url.PathEscape(slug)+"/sleep", &out)
	return out, err
}

// SleepAllGPU invokes POST /v1/sleep-all-gpu.
func (c *UnixClient) SleepAllGPU(ctx context.Context) (SleepAllResponse, error) {
	var out SleepAllResponse
	_, err := c.do(ctx, http.MethodPost, "/v1/sleep-all-gpu", &out)
	return out, err
}

// Logs invokes GET /v1/spaces/<slug>/logs?tail=<tail>.
func (c *UnixClient) Logs(ctx context.Context, slug string, tail int) (SpaceLogsResponse, error) {
	var out SpaceLogsResponse
	path := fmt.Sprintf("/v1/spaces/%s/logs?tail=%d", url.PathEscape(slug), tail)
	_, err := c.do(ctx, http.MethodGet, path, &out)
	return out, err
}

// GamingLock invokes POST /v1/gaming/lock?source=<source>.
func (c *UnixClient) GamingLock(ctx context.Context, source string) (GamingLockResponse, error) {
	var out GamingLockResponse
	_, err := c.do(ctx, http.MethodPost, "/v1/gaming/lock?source="+url.QueryEscape(source), &out)
	return out, err
}

// GamingUnlock invokes POST /v1/gaming/unlock?source=<source>.
func (c *UnixClient) GamingUnlock(ctx context.Context, source string) (GamingUnlockResponse, error) {
	var out GamingUnlockResponse
	_, err := c.do(ctx, http.MethodPost, "/v1/gaming/unlock?source="+url.QueryEscape(source), &out)
	return out, err
}

func (c *UnixClient) do(ctx context.Context, method, path string, out any) (int, error) {
	code, body, err := c.doRaw(ctx, method, path)
	if err != nil {
		return code, err
	}
	if code >= 400 {
		return code, formatHTTPError(method, path, code, body)
	}
	if out != nil && len(body) > 0 {
		if err := json.Unmarshal(body, out); err != nil {
			return code, fmt.Errorf("decode response: %w", err)
		}
	}
	return code, nil
}

func (c *UnixClient) doRaw(ctx context.Context, method, path string) (int, []byte, error) {
	req, err := http.NewRequestWithContext(ctx, method, "http://d"+path, nil)
	if err != nil {
		return 0, nil, err
	}
	resp, err := c.httpClient.Do(req)
	if err != nil {
		return 0, nil, fmt.Errorf("connect to %s: %w (is spaces-gateway running?)", c.socketPath, err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxResponseBytes))
	if err != nil {
		return resp.StatusCode, nil, err
	}
	return resp.StatusCode, body, nil
}

func formatHTTPError(method, path string, code int, body []byte) error {
	return fmt.Errorf("request %s %s failed (%d): %s", method, path, code, strings.TrimSpace(string(body)))
}
