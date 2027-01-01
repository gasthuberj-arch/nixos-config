package proxy

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/control"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/orchestrator"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/podman"
)

type sseRuntime struct {
	ln   net.Listener
	port int
	srv  *http.Server
}

func newSSERuntime(t *testing.T) *sseRuntime {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	return &sseRuntime{
		ln:   ln,
		port: ln.Addr().(*net.TCPAddr).Port,
	}
}

func (r *sseRuntime) StartSpace(_ context.Context, spec podman.SpaceSpec) error {
	ln := r.ln
	if ln == nil {
		var err error
		ln, err = net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			return err
		}
		r.ln = ln
		r.port = ln.Addr().(*net.TCPAddr).Port
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, req *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("space-body:" + spec.Slug))
	})
	mux.HandleFunc("/events", func(w http.ResponseWriter, req *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		flusher, ok := w.(http.Flusher)
		if !ok {
			http.Error(w, "no flusher", 500)
			return
		}
		_, _ = w.Write([]byte("data: first\n\n"))
		flusher.Flush()
		time.Sleep(50 * time.Millisecond)
		_, _ = w.Write([]byte("data: second\n\n"))
		flusher.Flush()
	})
	mux.HandleFunc("/gradio_api/upload_progress", func(w http.ResponseWriter, req *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("data: {\"msg\":\"backend:" + req.URL.Query().Get("upload_id") + "\"}\n\n"))
	})
	r.srv = &http.Server{Handler: mux}
	go r.srv.Serve(ln)
	return nil
}

func (r *sseRuntime) StopSpace(_ context.Context, _ string) error {
	if r.srv != nil {
		err := r.srv.Close()
		r.srv = nil
		r.ln = nil
		return err
	}
	if r.ln != nil {
		err := r.ln.Close()
		r.ln = nil
		return err
	}
	return nil
}

func (r *sseRuntime) ListManaged(_ context.Context) ([]podman.ManagedContainer, error) {
	return nil, nil
}
func (r *sseRuntime) ContainerLogs(_ context.Context, slug string, _ int) (string, error) {
	return "log-" + slug, nil
}

func TestProxyWakeSSEAndGamingBlock(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "demo")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "space.json"), []byte(`{"title":"Demo","sdk":"gradio","gpu":"rocm"}`), 0o644); err != nil {
		t.Fatal(err)
	}

	rt := newSSERuntime(t)
	guard := gaming.NewGuard(nil, 0)
	mgr := orchestrator.NewManager(orchestrator.Config{
		DataDir:        root,
		ModelCacheDir:  t.TempDir(),
		GamingPriority: true,
		HealthInterval: 20 * time.Millisecond,
		AllocatePort: func(map[int]bool) (int, error) {
			return rt.port, nil
		},
	}, rt, guard)
	defer mgr.Shutdown(context.Background())

	srv := NewServer(ServerConfig{
		Domain:        "homelab.lan",
		Subdomain:     "spaces",
		ModelCacheDir: t.TempDir(),
	}, mgr)
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	// Health check works.
	resp, err := http.Get(ts.URL + "/healthz")
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("healthz failed: resp=%v err=%v", resp, err)
	}
	resp.Body.Close()

	// Apex portal renders HTML.
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/", nil)
	req.Host = "spaces.homelab.lan"
	resp, err = http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("portal failed: %v %v", resp, err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(body), "Homelab Spaces") {
		t.Fatalf("unexpected portal body")
	}

	// Portal /api/spaces delegates to internal/control.
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/api/spaces", nil)
	req.Host = "spaces.homelab.lan"
	resp, err = http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("portal /api/spaces failed: %v %v", resp, err)
	}
	var st control.StatusResponse
	if err := json.NewDecoder(resp.Body).Decode(&st); err != nil {
		t.Fatalf("decode /api/spaces: %v", err)
	}
	resp.Body.Close()
	if st.ApexHost != "spaces.homelab.lan" || len(st.Spaces) != 1 || st.Spaces[0].Slug != "demo" {
		t.Fatalf("unexpected /api/spaces payload: %+v", st)
	}

	// First hit to subdomain triggers async wake and returns 503 waking page.
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/", nil)
	req.Host = "demo.spaces.homelab.lan"
	resp, err = http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 waking page, got %v err=%v", resp, err)
	}
	wbody, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(wbody), "Waking Demo") {
		t.Fatalf("expected waking page HTML, got %q", string(wbody))
	}

	// Wait until running.
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if sp, _ := mgr.GetSpace("demo"); sp.State == orchestrator.StateRunning {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}

	// Proxied request succeeds.
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/", nil)
	req.Host = "demo.spaces.homelab.lan"
	resp, err = http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("expected proxied 200, got %v err=%v", resp, err)
	}
	pbody, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if string(pbody) != "space-body:demo" {
		t.Fatalf("unexpected proxied body: %q", string(pbody))
	}

	// SSE stream flushes incrementally.
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/events", nil)
	req.Host = "demo.spaces.homelab.lan"
	resp, err = http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("SSE failed: %v %v", resp, err)
	}
	reader := bufio.NewReader(resp.Body)
	line1, err := reader.ReadString('\n')
	if err != nil || !strings.Contains(line1, "first") {
		t.Fatalf("expected first SSE event, got %q err=%v", line1, err)
	}
	resp.Body.Close()

	// Gradio 5.50.0 bug workaround: upload_progress with undefined or empty upload_id
	// must return 200 SSE done immediately instead of proxying a 404 from the backend.
	for _, query := range []string{"?upload_id=undefined", "?upload_id=", ""} {
		req, _ = http.NewRequest(http.MethodGet, ts.URL+"/gradio_api/upload_progress"+query, nil)
		req.Host = "demo.spaces.homelab.lan"
		resp, err = http.DefaultClient.Do(req)
		if err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("upload_progress%s failed: resp=%v err=%v", query, resp, err)
		}
		if ct := resp.Header.Get("Content-Type"); ct != "text/event-stream; charset=utf-8" {
			t.Fatalf("upload_progress%s unexpected Content-Type: %q", query, ct)
		}
		upBody, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if string(upBody) != "data: {\"msg\":\"done\"}\n\n" {
			t.Fatalf("upload_progress%s unexpected body: %q", query, string(upBody))
		}
	}

	// Real upload_id must still be proxied through to the backend.
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/gradio_api/upload_progress?upload_id=abc123", nil)
	req.Host = "demo.spaces.homelab.lan"
	resp, err = http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != http.StatusOK {
		t.Fatalf("upload_progress?upload_id=abc123 failed: resp=%v err=%v", resp, err)
	}
	upBody, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if string(upBody) != "data: {\"msg\":\"backend:abc123\"}\n\n" {
		t.Fatalf("expected backend proxy response for real upload_id, got %q", string(upBody))
	}

	// Gaming lock preempts and shows Reserved for Gaming page.
	mgr.AcquireGamingLock(context.Background(), "manual")
	req, _ = http.NewRequest(http.MethodGet, ts.URL+"/", nil)
	req.Host = "demo.spaces.homelab.lan"
	resp, err = http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 gaming locked, got %v err=%v", resp, err)
	}
	lbody, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(lbody), "Reserved for Gaming") {
		t.Fatalf("expected gaming locked HTML, got %q", string(lbody))
	}
}
