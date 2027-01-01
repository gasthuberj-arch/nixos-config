package orchestrator

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/podman"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/space"
)

type fakeClock struct {
	mu sync.Mutex
	t  time.Time
}

func newFakeClock(t time.Time) *fakeClock {
	return &fakeClock{t: t}
}

func (c *fakeClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}

func (c *fakeClock) Advance(d time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.t = c.t.Add(d)
}

type fakeDetector struct {
	mu     sync.Mutex
	active bool
	reason string
	onCall func()
}

func (f *fakeDetector) IsGamingActive() (bool, string) {
	f.mu.Lock()
	active, reason, cb := f.active, f.reason, f.onCall
	f.mu.Unlock()
	if cb != nil {
		cb()
	}
	return active, reason
}

type fakeRuntime struct {
	mu      sync.Mutex
	running map[int]string
	started []string
	stopped []string
	managed []podman.ManagedContainer
}

func newFakeRuntime() *fakeRuntime {
	return &fakeRuntime{running: make(map[int]string)}
}

func (f *fakeRuntime) StartSpace(_ context.Context, spec podman.SpaceSpec) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.running[spec.HostPort] = spec.Slug
	f.started = append(f.started, spec.Slug)
	return nil
}

func (f *fakeRuntime) StopSpace(_ context.Context, slug string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	for port, s := range f.running {
		if s == slug {
			delete(f.running, port)
		}
	}
	f.stopped = append(f.stopped, slug)
	return nil
}

func (f *fakeRuntime) isPortReady(port int) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	_, ok := f.running[port]
	return ok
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
		time.Sleep(10 * time.Millisecond)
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
	clk := newFakeClock(time.Now())
	guard := gaming.NewGuardWithClock(&fakeDetector{}, 5*time.Second, clk.Now)
	m := NewManager(Config{
		DataDir:        root,
		DefaultIdle:    space.DefaultIdleTimeout,
		GamingPriority: true,
		HealthInterval: 10 * time.Millisecond,
		Clock:          clk.Now,
		ReadinessProbe: func(_ context.Context, port int, _ string) bool {
			return rt.isPortReady(port)
		},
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
	clk := newFakeClock(time.Now())
	guard := gaming.NewGuardWithClock(det, 30*time.Second, clk.Now)

	m := NewManager(Config{
		DataDir:        root,
		GamingPriority: true,
		HealthInterval: 10 * time.Millisecond,
		Clock:          clk.Now,
		ReadinessProbe: func(_ context.Context, port int, _ string) bool {
			return rt.isPortReady(port)
		},
	}, rt, guard)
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
	clk.Advance(31 * time.Second)
	if _, err := m.EnsureRunning(context.Background(), "gpu-a"); err != nil {
		t.Fatalf("expected wake allowed after cooldown, got %v", err)
	}
	waitForState(t, m, "gpu-a", StateRunning)
}

func TestIdleReaperAndIdempotentTrackStream(t *testing.T) {
	root := t.TempDir()
	writeTestSpace(t, root, "cpu-a", "none", "1m")

	rt := newFakeRuntime()
	clk := newFakeClock(time.Now())
	guard := gaming.NewGuardWithClock(&fakeDetector{}, 0, clk.Now)
	m := NewManager(Config{
		DataDir:        root,
		HealthInterval: 10 * time.Millisecond,
		Clock:          clk.Now,
		ReadinessProbe: func(_ context.Context, port int, _ string) bool {
			return rt.isPortReady(port)
		},
	}, rt, guard)
	defer m.Shutdown(context.Background())

	_, _ = m.EnsureRunning(context.Background(), "cpu-a")
	waitForState(t, m, "cpu-a", StateRunning)

	release1 := m.TrackStream("cpu-a")
	release2 := m.TrackStream("cpu-a")
	if st, _ := m.GetSpace("cpu-a"); st.ActiveStreams != 2 {
		t.Fatalf("expected 2 active streams, got %d", st.ActiveStreams)
	}

	// Calling release1 twice must decrement only once.
	release1()
	release1()
	if st, _ := m.GetSpace("cpu-a"); st.ActiveStreams != 1 {
		t.Fatalf("expected 1 active stream after duplicate release, got %d", st.ActiveStreams)
	}

	clk.Advance(5 * time.Minute)
	if reaped := m.ReapIdle(context.Background()); reaped != 0 {
		t.Fatalf("must not reap space with active streams, reaped=%d", reaped)
	}

	release2()
	clk.Advance(61 * time.Second)
	if reaped := m.ReapIdle(context.Background()); reaped != 1 {
		t.Fatalf("expected 1 reaped space, got %d", reaped)
	}
	if st, _ := m.GetSpace("cpu-a"); st.State != StateSleeping {
		t.Fatalf("expected sleeping after idle reap, got %+v", st)
	}
}

func TestStatusAndEnsureRunningReleaseMutexBeforeExternalCalls(t *testing.T) {
	root := t.TempDir()
	writeTestSpace(t, root, "gpu-a", "rocm", "1m")

	rt := newFakeRuntime()
	det := &fakeDetector{}
	var m *Manager
	var telemetryCalled, detectorCalled bool

	det.onCall = func() {
		detectorCalled = true
		// Re-entering GetSpace acquires m.mu; if m.mu were held here this would deadlock.
		if _, err := m.GetSpace("gpu-a"); err != nil {
			t.Errorf("GetSpace inside detector callback failed: %v", err)
		}
	}

	guard := gaming.NewGuardWithClock(det, 0, time.Now)
	m = NewManager(Config{
		DataDir:        root,
		GamingPriority: true,
		HealthInterval: 10 * time.Millisecond,
		TelemetryReader: func() gaming.GPUTelemetry {
			telemetryCalled = true
			if _, err := m.GetSpace("gpu-a"); err != nil {
				t.Errorf("GetSpace inside telemetry callback failed: %v", err)
			}
			return gaming.GPUTelemetry{Available: true, Card: "card0", VRAMTotalMB: 12288}
		},
		ReadinessProbe: func(_ context.Context, port int, _ string) bool {
			return rt.isPortReady(port)
		},
		AllocatePort: func(inUse map[int]bool) (int, error) {
			return 19001, nil
		},
	}, rt, guard)
	defer m.Shutdown(context.Background())

	st := m.Status()
	if !telemetryCalled || !detectorCalled {
		t.Fatalf("expected telemetry and detector called (telemetry=%v detector=%v)", telemetryCalled, detectorCalled)
	}
	if !st.GPU.Available || st.GPU.Card != "card0" {
		t.Fatalf("unexpected telemetry snapshot: %+v", st.GPU)
	}

	detectorCalled = false
	if _, err := m.EnsureRunning(context.Background(), "gpu-a"); err != nil {
		t.Fatalf("EnsureRunning failed: %v", err)
	}
	if !detectorCalled {
		t.Fatalf("expected detector called in EnsureRunning")
	}
	running := waitForState(t, m, "gpu-a", StateRunning)
	if running.HostPort != 19001 {
		t.Fatalf("expected injected AllocatePort 19001, got %d", running.HostPort)
	}
}
