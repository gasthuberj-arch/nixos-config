// Package control defines the deep typed boundary for spaces-gateway's
// control plane: DTOs, cache inspection, the shared HTTP handler serving both
// /v1/* (Unix control socket) and /api/* (portal UI), and the UnixClient
// adapter consumed by cmd/spaces.
package control

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/orchestrator"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/space"
)

// StatusResponse is the JSON payload returned by GET /v1/status and GET /api/spaces.
type StatusResponse struct {
	Spaces      []orchestrator.SpaceStatus `json:"spaces"`
	GPU         gaming.GPUTelemetry        `json:"gpu"`
	Gaming      gaming.Status              `json:"gaming"`
	ApexHost    string                     `json:"apex_host"`
	CacheDir    string                     `json:"cache_dir"`
	CacheSizeMB int64                      `json:"cache_size_mb"`
	CacheExists bool                       `json:"cache_exists"`
}

// CacheStats summarizes the shared Hugging Face model cache directory on disk.
type CacheStats struct {
	Bytes  int64
	SizeMB int64
	Exists bool
}

// SleepAllResponse is returned by POST /v1/sleep-all-gpu.
type SleepAllResponse struct {
	Stopped int `json:"stopped"`
}

// GamingLockResponse is returned by POST /v1/gaming/lock and POST /api/gaming/lock.
type GamingLockResponse struct {
	Gaming           gaming.Status `json:"gaming"`
	StoppedGPUSpaces int           `json:"stopped_gpu_spaces"`
}

// GamingUnlockResponse is returned by POST /v1/gaming/unlock and POST /api/gaming/unlock.
type GamingUnlockResponse struct {
	Gaming gaming.Status `json:"gaming"`
}

// SpaceLogsResponse is returned by GET /v1/spaces/<slug>/logs and GET /api/spaces/<slug>/logs.
type SpaceLogsResponse struct {
	Slug string `json:"slug"`
	Logs string `json:"logs"`
}

// StartConflictResponse is returned with HTTP 503 when starting a GPU Space
// while gaming priority is active.
type StartConflictResponse struct {
	Error string                   `json:"error"`
	Space orchestrator.SpaceStatus `json:"space"`
}

// ErrorResponse is the standard JSON error envelope across control and portal APIs.
type ErrorResponse struct {
	Error string `json:"error"`
}

// HealthResponse is returned by GET /healthz.
type HealthResponse struct {
	Status string `json:"status"`
}

// InspectCache checks whether root exists as a directory and sums the byte size
// of all non-directory entries beneath it in a single walk.
func InspectCache(root string) CacheStats {
	if root == "" {
		return CacheStats{}
	}
	info, err := os.Stat(root)
	if err != nil || !info.IsDir() {
		return CacheStats{}
	}
	var total int64
	_ = filepath.WalkDir(root, func(_ string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return nil
		}
		if !d.IsDir() {
			if fi, fiErr := d.Info(); fiErr == nil {
				total += fi.Size()
			}
		}
		return nil
	})
	return CacheStats{
		Bytes:  total,
		SizeMB: total / (1024 * 1024),
		Exists: true,
	}
}

// Controller is the narrow interface implemented by *orchestrator.Manager and
// adapted by Handler for both the Unix control socket and portal HTTP API.
type Controller interface {
	Status() orchestrator.SystemStatus
	GetSpace(slug string) (orchestrator.SpaceStatus, error)
	EnsureRunning(ctx context.Context, slug string) (orchestrator.SpaceStatus, error)
	Sleep(ctx context.Context, slug string) error
	SleepAllGPU(ctx context.Context, reason string) int
	AcquireGamingLock(ctx context.Context, source string) (gaming.Status, int)
	ReleaseGamingLock(source string) gaming.Status
	Logs(ctx context.Context, slug string, tail int) (string, error)
}

// Handler translates HTTP requests on /v1/* and /api/* onto a Controller using
// shared typed handlers so routing, validation, and status codes stay localized.
type Handler struct {
	ctrl     Controller
	apexHost string
	cacheDir string
}

// NewHandler constructs a control Handler bound to ctrl.
func NewHandler(ctrl Controller, apexHost, cacheDir string) *Handler {
	return &Handler{
		ctrl:     ctrl,
		apexHost: apexHost,
		cacheDir: cacheDir,
	}
}

// ControlHandler returns the HTTP handler mounted on /run/spaces/control.sock (/v1/*).
func (h *Handler) ControlHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		switch {
		case r.Method == http.MethodGet && path == "/v1/status":
			h.handleStatus(w, r)
		case r.Method == http.MethodPost && path == "/v1/sleep-all-gpu":
			h.handleSleepAllGPU(w, r)
		case r.Method == http.MethodPost && path == "/v1/gaming/lock":
			h.handleGamingLock(w, r)
		case r.Method == http.MethodPost && path == "/v1/gaming/unlock":
			h.handleGamingUnlock(w, r)
		case strings.HasPrefix(path, "/v1/spaces/"):
			h.handleSpaceAPI(w, r, strings.TrimPrefix(path, "/v1/spaces/"))
		default:
			WriteJSON(w, http.StatusNotFound, ErrorResponse{Error: "not found"})
		}
	})
}

// PortalAPIHandler returns the HTTP handler serving the browser portal API (/api/*).
func (h *Handler) PortalAPIHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		switch {
		case r.Method == http.MethodGet && path == "/api/spaces":
			h.handleStatus(w, r)
		case r.Method == http.MethodPost && path == "/api/gaming/lock":
			h.handleGamingLock(w, r)
		case r.Method == http.MethodPost && path == "/api/gaming/unlock":
			h.handleGamingUnlock(w, r)
		case strings.HasPrefix(path, "/api/spaces/"):
			h.handleSpaceAPI(w, r, strings.TrimPrefix(path, "/api/spaces/"))
		default:
			WriteJSON(w, http.StatusNotFound, ErrorResponse{Error: "not found"})
		}
	})
}

func (h *Handler) handleStatus(w http.ResponseWriter, _ *http.Request) {
	st := h.ctrl.Status()
	cache := InspectCache(h.cacheDir)
	WriteJSON(w, http.StatusOK, StatusResponse{
		Spaces:      st.Spaces,
		GPU:         st.GPU,
		Gaming:      st.Gaming,
		ApexHost:    h.apexHost,
		CacheDir:    h.cacheDir,
		CacheSizeMB: cache.SizeMB,
		CacheExists: cache.Exists,
	})
}

func (h *Handler) handleSleepAllGPU(w http.ResponseWriter, r *http.Request) {
	n := h.ctrl.SleepAllGPU(r.Context(), "manual sleep-all-gpu")
	WriteJSON(w, http.StatusOK, SleepAllResponse{Stopped: n})
}

func (h *Handler) handleGamingLock(w http.ResponseWriter, r *http.Request) {
	src := r.URL.Query().Get("source")
	if src == "" {
		src = "manual"
	}
	st, stopped := h.ctrl.AcquireGamingLock(r.Context(), src)
	WriteJSON(w, http.StatusOK, GamingLockResponse{
		Gaming:           st,
		StoppedGPUSpaces: stopped,
	})
}

func (h *Handler) handleGamingUnlock(w http.ResponseWriter, r *http.Request) {
	src := r.URL.Query().Get("source")
	if src == "" {
		src = "manual"
	}
	st := h.ctrl.ReleaseGamingLock(src)
	WriteJSON(w, http.StatusOK, GamingUnlockResponse{Gaming: st})
}

func (h *Handler) handleSpaceAPI(w http.ResponseWriter, r *http.Request, rest string) {
	parts := strings.Split(strings.Trim(rest, "/"), "/")
	if len(parts) != 2 {
		WriteJSON(w, http.StatusNotFound, ErrorResponse{Error: "invalid path"})
		return
	}
	slug, action := parts[0], parts[1]
	if err := space.ValidateSlug(slug); err != nil {
		WriteJSON(w, http.StatusBadRequest, ErrorResponse{Error: err.Error()})
		return
	}

	switch {
	case action == "start" && r.Method == http.MethodPost:
		st, err := h.ctrl.EnsureRunning(r.Context(), slug)
		if errors.Is(err, orchestrator.ErrSpaceNotFound) {
			WriteJSON(w, http.StatusNotFound, ErrorResponse{Error: err.Error()})
			return
		}
		if errors.Is(err, orchestrator.ErrGamingActive) {
			WriteJSON(w, http.StatusServiceUnavailable, StartConflictResponse{
				Error: err.Error(),
				Space: st,
			})
			return
		}
		if err != nil {
			WriteJSON(w, http.StatusInternalServerError, ErrorResponse{Error: err.Error()})
			return
		}
		WriteJSON(w, http.StatusAccepted, st)
	case action == "sleep" && r.Method == http.MethodPost:
		if err := h.ctrl.Sleep(r.Context(), slug); err != nil {
			code := http.StatusInternalServerError
			if errors.Is(err, orchestrator.ErrSpaceNotFound) {
				code = http.StatusNotFound
			}
			WriteJSON(w, code, ErrorResponse{Error: err.Error()})
			return
		}
		st, _ := h.ctrl.GetSpace(slug)
		WriteJSON(w, http.StatusOK, st)
	case action == "logs" && r.Method == http.MethodGet:
		tail := 200
		if q := r.URL.Query().Get("tail"); q != "" {
			if n, err := strconv.Atoi(q); err == nil && n > 0 && n <= 2000 {
				tail = n
			}
		}
		logs, err := h.ctrl.Logs(r.Context(), slug, tail)
		if errors.Is(err, orchestrator.ErrSpaceNotFound) {
			WriteJSON(w, http.StatusNotFound, ErrorResponse{Error: err.Error()})
			return
		}
		if err != nil {
			WriteJSON(w, http.StatusInternalServerError, ErrorResponse{Error: err.Error()})
			return
		}
		WriteJSON(w, http.StatusOK, SpaceLogsResponse{Slug: slug, Logs: logs})
	default:
		WriteJSON(w, http.StatusMethodNotAllowed, ErrorResponse{Error: "unsupported action"})
	}
}

// WriteJSON encodes v as JSON and writes it with Content-Type: application/json.
func WriteJSON(w http.ResponseWriter, code int, v any) {
	var buf bytes.Buffer
	_ = json.NewEncoder(&buf).Encode(v)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_, _ = w.Write(buf.Bytes())
}
