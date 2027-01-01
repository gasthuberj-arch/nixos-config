package control

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/orchestrator"
)

type fakeController struct {
	status       orchestrator.SystemStatus
	spaces       map[string]orchestrator.SpaceStatus
	startErr     error
	sleepErr     error
	logsErr      error
	logsText     string
	lastTail     int
	lastSource   string
	sleepAllN    int
	gamingStatus gaming.Status
	lockStopped  int
}

func (f *fakeController) Status() orchestrator.SystemStatus {
	return f.status
}

func (f *fakeController) GetSpace(slug string) (orchestrator.SpaceStatus, error) {
	st, ok := f.spaces[slug]
	if !ok {
		return orchestrator.SpaceStatus{}, orchestrator.ErrSpaceNotFound
	}
	return st, nil
}

func (f *fakeController) EnsureRunning(_ context.Context, slug string) (orchestrator.SpaceStatus, error) {
	st, ok := f.spaces[slug]
	if !ok {
		return orchestrator.SpaceStatus{}, orchestrator.ErrSpaceNotFound
	}
	if f.startErr != nil {
		return st, f.startErr
	}
	st.State = orchestrator.StateWaking
	st.Message = "Starting container..."
	return st, nil
}

func (f *fakeController) Sleep(_ context.Context, slug string) error {
	if _, ok := f.spaces[slug]; !ok {
		return orchestrator.ErrSpaceNotFound
	}
	if f.sleepErr != nil {
		return f.sleepErr
	}
	st := f.spaces[slug]
	st.State = orchestrator.StateSleeping
	f.spaces[slug] = st
	return nil
}

func (f *fakeController) SleepAllGPU(_ context.Context, _ string) int {
	return f.sleepAllN
}

func (f *fakeController) AcquireGamingLock(_ context.Context, source string) (gaming.Status, int) {
	f.lastSource = source
	f.gamingStatus = gaming.Status{Active: true, Locked: true, Reason: "lock:" + source}
	return f.gamingStatus, f.lockStopped
}

func (f *fakeController) ReleaseGamingLock(source string) gaming.Status {
	f.lastSource = source
	f.gamingStatus = gaming.Status{Active: false, Locked: false}
	return f.gamingStatus
}

func (f *fakeController) Logs(_ context.Context, slug string, tail int) (string, error) {
	if _, ok := f.spaces[slug]; !ok {
		return "", orchestrator.ErrSpaceNotFound
	}
	if f.logsErr != nil {
		return "", f.logsErr
	}
	f.lastTail = tail
	return f.logsText, nil
}

func TestInspectCache(t *testing.T) {
	if got := InspectCache(""); got.Exists || got.Bytes != 0 || got.SizeMB != 0 {
		t.Fatalf("empty root should not exist, got %+v", got)
	}

	missing := filepath.Join(t.TempDir(), "does-not-exist")
	if got := InspectCache(missing); got.Exists || got.Bytes != 0 || got.SizeMB != 0 {
		t.Fatalf("missing dir should return Exists=false, got %+v", got)
	}

	tmp := t.TempDir()
	filePath := filepath.Join(tmp, "not-a-dir")
	if err := os.WriteFile(filePath, []byte("hello"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := InspectCache(filePath); got.Exists {
		t.Fatalf("regular file should return Exists=false, got %+v", got)
	}

	cacheDir := filepath.Join(tmp, "cache")
	subDir := filepath.Join(cacheDir, "models")
	if err := os.MkdirAll(subDir, 0o755); err != nil {
		t.Fatal(err)
	}
	twoMB := make([]byte, 2*1024*1024)
	if err := os.WriteFile(filepath.Join(subDir, "weights.bin"), twoMB, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(cacheDir, "config.json"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}
	got := InspectCache(cacheDir)
	wantBytes := int64(2*1024*1024 + 2)
	if !got.Exists || got.Bytes != wantBytes || got.SizeMB != 2 {
		t.Fatalf("unexpected cache stats: got %+v, want Exists=true Bytes=%d SizeMB=2", got, wantBytes)
	}
}

func TestControlAndPortalAPIHandlers(t *testing.T) {
	cacheDir := filepath.Join(t.TempDir(), "missing-cache")
	ctrl := &fakeController{
		status: orchestrator.SystemStatus{
			Spaces: []orchestrator.SpaceStatus{{Slug: "demo", State: orchestrator.StateSleeping}},
			GPU:    gaming.GPUTelemetry{Available: true, Card: "card1"},
		},
		spaces: map[string]orchestrator.SpaceStatus{
			"demo": {Slug: "demo", Title: "Demo", State: orchestrator.StateRunning, GPU: "rocm"},
		},
		logsText:    "line1\nline2\n",
		sleepAllN:   2,
		lockStopped: 1,
	}
	h := NewHandler(ctrl, "spaces.homelab.lan", cacheDir)
	v1 := h.ControlHandler()
	api := h.PortalAPIHandler()

	// Both /v1/status and /api/spaces return identical StatusResponse with CacheExists=false.
	for _, tc := range []struct {
		name    string
		handler http.Handler
		path    string
	}{
		{"v1", v1, "/v1/status"},
		{"api", api, "/api/spaces"},
	} {
		rec := httptest.NewRecorder()
		tc.handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, tc.path, nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("%s %s: expected 200, got %d", tc.name, tc.path, rec.Code)
		}
		var resp StatusResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
			t.Fatalf("%s decode: %v", tc.name, err)
		}
		if resp.CacheExists || resp.ApexHost != "spaces.homelab.lan" || resp.CacheDir != cacheDir || len(resp.Spaces) != 1 {
			t.Fatalf("%s unexpected response: %+v", tc.name, resp)
		}
	}

	// Status codes for /v1/spaces/<slug>/*.
	rec := httptest.NewRecorder()
	v1.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/spaces/demo/start", nil))
	if rec.Code != http.StatusAccepted {
		t.Fatalf("start expected 202, got %d", rec.Code)
	}

	ctrl.startErr = orchestrator.ErrGamingActive
	rec = httptest.NewRecorder()
	v1.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/spaces/demo/start", nil))
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("gaming conflict expected 503, got %d", rec.Code)
	}
	var conflict StartConflictResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &conflict); err != nil || conflict.Space.Slug != "demo" || conflict.Error == "" {
		t.Fatalf("unexpected conflict response: %+v err=%v", conflict, err)
	}
	ctrl.startErr = nil

	for _, tc := range []struct {
		name   string
		method string
		path   string
		want   int
	}{
		{"invalid path", http.MethodGet, "/v1/spaces/onlyslug", http.StatusNotFound},
		{"bad slug", http.MethodPost, "/v1/spaces/BAD_SLUG/start", http.StatusBadRequest},
		{"missing space start", http.MethodPost, "/v1/spaces/nope/start", http.StatusNotFound},
		{"missing space sleep", http.MethodPost, "/v1/spaces/nope/sleep", http.StatusNotFound},
		{"missing space logs", http.MethodGet, "/v1/spaces/nope/logs", http.StatusNotFound},
		{"wrong method", http.MethodGet, "/v1/spaces/demo/start", http.StatusMethodNotAllowed},
		{"unknown v1", http.MethodGet, "/v1/unknown", http.StatusNotFound},
	} {
		r := httptest.NewRecorder()
		v1.ServeHTTP(r, httptest.NewRequest(tc.method, tc.path, nil))
		if r.Code != tc.want {
			t.Errorf("%s: got %d, want %d (body=%s)", tc.name, r.Code, tc.want, r.Body.String())
		}
	}

	// Logs tail clamping (out of range falls back to 200).
	rec = httptest.NewRecorder()
	api.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/spaces/demo/logs?tail=9999", nil))
	if rec.Code != http.StatusOK || ctrl.lastTail != 200 {
		t.Fatalf("expected 200 and clamped tail=200, got code=%d tail=%d", rec.Code, ctrl.lastTail)
	}

	// Gaming lock/unlock via /api/* and /v1/* default source to "manual".
	rec = httptest.NewRecorder()
	api.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/api/gaming/lock", nil))
	if rec.Code != http.StatusOK || ctrl.lastSource != "manual" {
		t.Fatalf("portal lock failed: code=%d source=%q", rec.Code, ctrl.lastSource)
	}
	rec = httptest.NewRecorder()
	v1.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/v1/gaming/unlock?source=gamemode", nil))
	if rec.Code != http.StatusOK || ctrl.lastSource != "gamemode" {
		t.Fatalf("v1 unlock failed: code=%d source=%q", rec.Code, ctrl.lastSource)
	}

	// Internal error propagation returns 500.
	ctrl.logsErr = errors.New("boom")
	rec = httptest.NewRecorder()
	v1.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/v1/spaces/demo/logs", nil))
	if rec.Code != http.StatusInternalServerError {
		t.Fatalf("expected 500 on logs error, got %d", rec.Code)
	}

	// Unknown /api/* returns 404 JSON error.
	rec = httptest.NewRecorder()
	api.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/nope", nil))
	if rec.Code != http.StatusNotFound || !strings.Contains(rec.Body.String(), `"error"`) {
		t.Fatalf("expected 404 JSON on unknown /api route, got %d %s", rec.Code, rec.Body.String())
	}
}

func TestUnixClientRoundTrip(t *testing.T) {
	sock := filepath.Join(t.TempDir(), "control.sock")
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()

	ctrl := &fakeController{
		status: orchestrator.SystemStatus{
			Spaces: []orchestrator.SpaceStatus{{Slug: "demo", State: orchestrator.StateRunning}},
		},
		spaces: map[string]orchestrator.SpaceStatus{
			"demo": {Slug: "demo", Title: "Demo", State: orchestrator.StateRunning},
		},
		logsText:    "hello logs\n",
		sleepAllN:   3,
		lockStopped: 1,
	}
	h := NewHandler(ctrl, "spaces.homelab.lan", t.TempDir())
	srv := &http.Server{Handler: h.ControlHandler()}
	go srv.Serve(ln)
	defer srv.Close()

	client := NewUnixClient(sock)
	ctx := context.Background()

	st, err := client.Status(ctx)
	if err != nil || !st.CacheExists || len(st.Spaces) != 1 {
		t.Fatalf("Status failed: %+v err=%v", st, err)
	}

	started, err := client.Start(ctx, "demo")
	if err != nil || started.State != orchestrator.StateWaking {
		t.Fatalf("Start failed: %+v err=%v", started, err)
	}

	// 503 conflict preserves typed StartConflictError and ErrGamingActive match.
	ctrl.startErr = orchestrator.ErrGamingActive
	conflictSpace, err := client.Start(ctx, "demo")
	var conflict *StartConflictError
	if !errors.Is(err, orchestrator.ErrGamingActive) || !errors.As(err, &conflict) || conflictSpace.Slug != "demo" {
		t.Fatalf("expected StartConflictError wrapping ErrGamingActive, got space=%+v err=%v", conflictSpace, err)
	}
	ctrl.startErr = nil

	if _, err := client.Start(ctx, "missing"); err == nil {
		t.Fatalf("expected error for missing space")
	}

	logs, err := client.Logs(ctx, "demo", 50)
	if err != nil || logs.Logs != "hello logs\n" || ctrl.lastTail != 50 {
		t.Fatalf("Logs failed: %+v tail=%d err=%v", logs, ctrl.lastTail, err)
	}

	all, err := client.SleepAllGPU(ctx)
	if err != nil || all.Stopped != 3 {
		t.Fatalf("SleepAllGPU failed: %+v err=%v", all, err)
	}

	locked, err := client.GamingLock(ctx, "gamemode")
	if err != nil || !locked.Gaming.Active || locked.StoppedGPUSpaces != 1 {
		t.Fatalf("GamingLock failed: %+v err=%v", locked, err)
	}

	unlocked, err := client.GamingUnlock(ctx, "gamemode")
	if err != nil || unlocked.Gaming.Active {
		t.Fatalf("GamingUnlock failed: %+v err=%v", unlocked, err)
	}

	slept, err := client.Sleep(ctx, "demo")
	if err != nil || slept.State != orchestrator.StateSleeping {
		t.Fatalf("Sleep failed: %+v err=%v", slept, err)
	}
}
