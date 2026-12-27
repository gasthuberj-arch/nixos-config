package orchestrator

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/podman"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/space"
)

type fakeDetector struct {
	mu     sync.Mutex
	active bool
	reason string
}

func (f *fakeDetector) IsGamingActive() (bool, string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.active, f.reason
}

type fakeRuntime struct {
	mu      sync.Mutex
	servers map[string]*http.Server
	started []string
	stopped []string
	managed []podman.ManagedContainer
}

func newFakeRuntime() *fakeRuntime {
	return &fakeRuntime{servers: make(map[string]*http.Server)}
}

func (f *fakeRuntime) StartSpace(_ context.Context, spec podman.SpaceSpec) error {
	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", spec.HostPort))
	if err != nil {
		return err
	}
	srv := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok:" + spec.Slug))
	})}
	go srv.Serve(ln)
	f.mu.Lock()
	f.servers[spec.Slug] = srv
	f.started = append(f.started, spec.Slug)
	f.mu.Unlock()
	return nil
}

func (f *fakeRuntime) StopSpace(_ context.Context, slug string) error {
	f.mu.Lock()
	srv := f.servers[slug]
	delete(f.servers, slug)
	f.stopped = append(f.stopped, slug)
	f.mu.Unlock()
	if srv != nil {
		_ = srv.Close()
	}
	return nil
}

func (f *fakeRuntime) InspectState(_ context.Context, slug string) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.servers[slug] != nil {
		return "running", nil
	}
	return "", nil
}

func (f *fakeRuntime) ListManaged(_ context.Context) ([]podman.ManagedContainer, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]podman.ManagedContainer(nil), f.managed...), nil
}

func (f *fakeRuntime) ContainerLogs(_ context.Context, slug string, _ int) (string, error) {
	return "logs:" + slug, nil
}

func writeTestSpace(t *testing.T, root, slug, gpu, idle string) {
	t.Helper()
	dir := filepath.Join(root, slug)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	content := fmt.Sprintf(`{"title":%q,"sdk":"gradio","gpu":%q,"idle_timeout":%q}`, slug, gpu, idle)
	if err := os.WriteFile(filepath.Join(dir, "space.json"), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func waitForState(t *testing.T, m *Manager, slug, want string) SpaceStatus {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		st, err := m.GetSpace(slug)
		if err != nil {
			t.Fatalf("GetSpace(%s): %v", slug, err)
		}
		if st.State == want {
			return st
		}
		time.Sleep(25 * time.Millisecond)
	}
	st, _ := m.GetSpace(slug)
	t.Fatalf("space %s did not reach state %q (last=%+v)", slug, want, st)
	return st
}

func TestSingleGPUMutexAndConcurrentCPU(t *testing.T) {
	root := t.TempDir()
	writeTestSpace(t, root, "gpu-a", "rocm", "10m")
	writeTestSpace(t, root, "gpu-b", "vulkan", "10m")
	writeTestSpace(t, root, "cpu-c", "none", "10m")

	rt := newFakeRuntime()
	guard := gaming.NewGuard(&fakeDetector{}, 5*time.Second)
	m := NewManager(Config{
		DataDir:        root,
		DefaultIdle:    space.DefaultIdleTimeout,
		GamingPriority: true,
		HealthInterval: 20 * time.Millisecond,
	}, rt, guard)
	defer m.Shutdown(context.Background())

	if _, err := m.EnsureRunning(context.Background(), "gpu-a"); err != nil {
		t.Fatal(err)
	}
	waitForState(t, m, "gpu-a", StateRunning)

	// CPU space runs concurrently with GPU space.
	if _, err := m.EnsureRunning(context.Background(), "cpu-c"); err != nil {
		t.Fatal(err)
	}
	waitForState(t, m, "cpu-c", StateRunning)

	// Waking gpu-b MUST evict gpu-a while leaving cpu-c running.
	if _, err := m.EnsureRunning(context.Background(), "gpu-b"); err != nil {
		t.Fatal(err)
	}
	waitForState(t, m, "gpu-b", StateRunning)
	if st, _ := m.GetSpace("gpu-a"); st.State != StateSleeping {
		t.Fatalf("expected gpu-a evicted to sleeping, got %+v", st)
	}
	if st, _ := m.GetSpace("cpu-c"); st.State != StateRunning {
		t.Fatalf("expected cpu-c to remain running, got %+v", st)
	}
}

func TestGamingPreemptionAndWakeBlock(t *testing.T) {
	root := t.TempDir()
	writeTestSpace(t, root, "gpu-a", "rocm", "10m")
	writeTestSpace(t, root, "cpu-c", "none", "10m")

	rt := newFakeRuntime()
	det := &fakeDetector{}
	now := time.Now()
	guard := gaming.NewGuard(det, 30*time.Second)
	guard.SetClock(func() time.Time { return now })

	m := NewManager(Config{
		DataDir:        root,
		GamingPriority: true,
		HealthInterval: 20 * time.Millisecond,
	}, rt, guard)
	m.SetClock(func() time.Time { return now })
	defer m.Shutdown(context.Background())

	_, _ = m.EnsureRunning(context.Background(), "gpu-a")
	_, _ = m.EnsureRunning(context.Background(), "cpu-c")
	waitForState(t, m, "gpu-a", StateRunning)
	waitForState(t, m, "cpu-c", StateRunning)

	// Acquiring gaming lock MUST preempt gpu-a, leave cpu-c running, and block GPU wakes.
	_, count := m.AcquireGamingLock(context.Background(), "gamemode")
	if count != 1 {
		t.Fatalf("expected 1 preempted GPU space, got %d", count)
	}
	if st, _ := m.GetSpace("gpu-a"); st.State != StatePreempted {
		t.Fatalf("expected gpu-a preempted, got %+v", st)
	}
	if st, _ := m.GetSpace("cpu-c"); st.State != StateRunning {
		t.Fatalf("expected cpu-c untouched, got %+v", st)
	}
	if _, err := m.EnsureRunning(context.Background(), "gpu-a"); !errors.Is(err, ErrGamingActive) {
		t.Fatalf("expected ErrGamingActive during lock, got %v", err)
	}

	// Still blocked during cooldown.
	m.ReleaseGamingLock("gamemode")
	if _, err := m.EnsureRunning(context.Background(), "gpu-a"); !errors.Is(err, ErrGamingActive) {
		t.Fatalf("expected ErrGamingActive during cooldown, got %v", err)
	}

	// After cooldown expires, gpu-a wakes normally.
	now = now.Add(31 * time.Second)
	if _, err := m.EnsureRunning(context.Background(), "gpu-a"); err != nil {
		t.Fatalf("expected wake allowed after cooldown, got %v", err)
	}
	waitForState(t, m, "gpu-a", StateRunning)
}

func TestIdleReaperRespectsActiveStreams(t *testing.T) {
	root := t.TempDir()
	writeTestSpace(t, root, "cpu-a", "none", "1m")

	rt := newFakeRuntime()
	now := time.Now()
	m := NewManager(Config{
		DataDir:        root,
		HealthInterval: 20 * time.Millisecond,
	}, rt, gaming.NewGuard(&fakeDetector{}, 0))
	m.SetClock(func() time.Time { return now })
	defer m.Shutdown(context.Background())

	_, _ = m.EnsureRunning(context.Background(), "cpu-a")
	waitForState(t, m, "cpu-a", StateRunning)

	m.BeginStream("cpu-a")
	now = now.Add(5 * time.Minute)
	if reaped := m.ReapIdle(context.Background()); reaped != 0 {
		t.Fatalf("must not reap space with active streams, reaped=%d", reaped)
	}

	m.EndStream("cpu-a")
	now = now.Add(61 * time.Second)
	if reaped := m.ReapIdle(context.Background()); reaped != 1 {
		t.Fatalf("expected 1 reaped space, got %d", reaped)
	}
	if st, _ := m.GetSpace("cpu-a"); st.State != StateSleeping {
		t.Fatalf("expected sleeping after idle reap, got %+v", st)
	}
}
