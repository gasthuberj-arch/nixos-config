package orchestrator

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"path/filepath"
	"sort"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/podman"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/space"
)

const (
	StateSleeping  = "sleeping"
	StateWaking    = "waking"
	StateRunning   = "running"
	StateStopping  = "stopping"
	StatePreempted = "preempted"
	StateError     = "error"

	portRangeStart = 17800
	portRangeEnd   = 17899
)

var (
	ErrSpaceNotFound = errors.New("space not found")
	ErrGamingActive  = errors.New("GPU reserved for gaming")
)

// Config controls orchestrator behavior and optional seams for testing.
type Config struct {
	DataDir         string
	ModelCacheDir   string
	DefaultIdle     time.Duration
	ROCMGfxOverride string
	DRMRoot         string
	GamingPriority  bool
	HealthInterval  time.Duration
	ReapInterval    time.Duration
	GamingPoll      time.Duration
	StopTimeout     time.Duration
	Clock           func() time.Time
	TelemetryReader func() gaming.GPUTelemetry
	ReadinessProbe  func(ctx context.Context, hostPort int, healthPath string) bool
	AllocatePort    func(inUse map[int]bool) (int, error)
}

// SpaceStatus is the public snapshot returned to the portal UI, API, and CLI.
type SpaceStatus struct {
	Slug              string `json:"slug"`
	Title             string `json:"title"`
	Description       string `json:"description,omitempty"`
	SDK               string `json:"sdk"`
	GPU               string `json:"gpu"`
	Port              int    `json:"port"`
	HostPort          int    `json:"host_port,omitempty"`
	State             string `json:"state"`
	Message           string `json:"message,omitempty"`
	Error             string `json:"error,omitempty"`
	ActiveStreams     int    `json:"active_streams"`
	IdleTimeout       string `json:"idle_timeout"`
	IdleRemainingSec  int    `json:"idle_remaining_sec,omitempty"`
	LastActivity      string `json:"last_activity,omitempty"`
	CacheMounted      bool   `json:"mount_hf_cache"`
}

// SystemStatus aggregates all Spaces, GPU telemetry, and gaming priority state.
type SystemStatus struct {
	Spaces []SpaceStatus       `json:"spaces"`
	GPU    gaming.GPUTelemetry `json:"gpu"`
	Gaming gaming.Status       `json:"gaming"`
}

type spaceEntry struct {
	manifest      space.Manifest
	state         string
	message       string
	lastErr       string
	hostPort      int
	activeStreams int
	lastActivity  time.Time
	wakeCancel    context.CancelFunc
}

// Manager coordinates Space container lifecycles, single-GPU exclusivity,
// idle auto-sleep, and gaming priority preemption.
type Manager struct {
	cfg            Config
	runtime        podman.Runtime
	gaming         *gaming.Guard
	now            atomic.Pointer[func() time.Time]
	telemetry      func() gaming.GPUTelemetry
	readinessProbe func(ctx context.Context, hostPort int, healthPath string) bool
	allocatePortFn func(inUse map[int]bool) (int, error)

	mu     sync.Mutex
	gpuMu  sync.Mutex
	spaces map[string]*spaceEntry
}

// NewManager creates an orchestrator Manager.
func NewManager(cfg Config, runtime podman.Runtime, guard *gaming.Guard) *Manager {
	if cfg.DefaultIdle <= 0 {
		cfg.DefaultIdle = space.DefaultIdleTimeout
	}
	if cfg.HealthInterval <= 0 {
		cfg.HealthInterval = 500 * time.Millisecond
	}
	if cfg.ReapInterval <= 0 {
		cfg.ReapInterval = 15 * time.Second
	}
	if cfg.GamingPoll <= 0 {
		cfg.GamingPoll = 3 * time.Second
	}
	if cfg.StopTimeout <= 0 {
		cfg.StopTimeout = 15 * time.Second
	}
	clock := cfg.Clock
	if clock == nil {
		clock = time.Now
	}
	telemetry := cfg.TelemetryReader
	if telemetry == nil {
		drmRoot := cfg.DRMRoot
		telemetry = func() gaming.GPUTelemetry {
			return gaming.ReadGPUTelemetry(drmRoot)
		}
	}
	probe := cfg.ReadinessProbe
	if probe == nil {
		httpClient := &http.Client{
			Timeout: 2 * time.Second,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
		}
		probe = func(ctx context.Context, hostPort int, healthPath string) bool {
			healthURL := fmt.Sprintf("http://127.0.0.1:%d%s", hostPort, healthPath)
			req, err := http.NewRequestWithContext(ctx, http.MethodGet, healthURL, nil)
			if err != nil {
				return false
			}
			resp, err := httpClient.Do(req)
			if err != nil {
				return false
			}
			resp.Body.Close()
			return resp.StatusCode < 500
		}
	}
	allocPort := cfg.AllocatePort
	if allocPort == nil {
		allocPort = defaultAllocatePort
	}
	m := &Manager{
		cfg:            cfg,
		runtime:        runtime,
		gaming:         guard,
		telemetry:      telemetry,
		readinessProbe: probe,
		allocatePortFn: allocPort,
		spaces:         make(map[string]*spaceEntry),
	}
	m.now.Store(&clock)
	return m
}

func defaultAllocatePort(inUse map[int]bool) (int, error) {
	for p := portRangeStart; p <= portRangeEnd; p++ {
		if !inUse[p] {
			return p, nil
		}
	}
	return 0, errors.New("no free host ports in 17800-17899")
}

// SetClock overrides time.Now (intended for tests).
func (m *Manager) SetClock(fn func() time.Time) {
	if fn == nil {
		fn = time.Now
	}
	m.now.Store(&fn)
}

func (m *Manager) clockNow() time.Time {
	return (*m.now.Load())()
}

// ReconcileOrphans stops any leftover homelab.spaces.managed containers on startup.
func (m *Manager) ReconcileOrphans(ctx context.Context) error {
	list, err := m.runtime.ListManaged(ctx)
	if err != nil {
		return err
	}
	for _, c := range list {
		slug := c.Labels[podman.SlugLabel]
		if slug == "" {
			continue
		}
		slog.Info("cleaning up orphaned managed container", "slug", slug, "state", c.State)
		if err := m.runtime.StopSpace(ctx, slug); err != nil {
			slog.Warn("failed cleaning orphaned container", "slug", slug, "err", err)
		}
	}
	return nil
}

// Reload rescans dataDir for space.json manifests while preserving live runtime state.
func (m *Manager) Reload() error {
	manifests, err := space.Discover(m.cfg.DataDir, m.cfg.DefaultIdle)
	if err != nil {
		return err
	}
	seen := make(map[string]bool, len(manifests))
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, mf := range manifests {
		seen[mf.Slug] = true
		if entry, ok := m.spaces[mf.Slug]; ok {
			entry.manifest = mf
		} else {
			m.spaces[mf.Slug] = &spaceEntry{
				manifest: mf,
				state:    StateSleeping,
			}
		}
	}
	for slug, entry := range m.spaces {
		if !seen[slug] && entry.state == StateSleeping {
			delete(m.spaces, slug)
		}
	}
	return nil
}

// RunLoops starts the idle reaper and gaming preemption watchdogs until ctx is cancelled.
func (m *Manager) RunLoops(ctx context.Context) {
	reapTicker := time.NewTicker(m.cfg.ReapInterval)
	defer reapTicker.Stop()
	gameTicker := time.NewTicker(m.cfg.GamingPoll)
	defer gameTicker.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-reapTicker.C:
			m.ReapIdle(ctx)
		case <-gameTicker.C:
			if m.cfg.GamingPriority && m.gaming != nil {
				st := m.gaming.Status()
				if st.Active {
					m.PreemptGPU(ctx, st.Reason)
				}
			}
		}
	}
}

// Shutdown gracefully stops all running/waking Spaces.
func (m *Manager) Shutdown(ctx context.Context) {
	m.mu.Lock()
	var slugs []string
	for slug, entry := range m.spaces {
		if entry.state == StateRunning || entry.state == StateWaking {
			if entry.wakeCancel != nil {
				entry.wakeCancel()
				entry.wakeCancel = nil
			}
			slugs = append(slugs, slug)
		}
	}
	m.mu.Unlock()

	for _, slug := range slugs {
		stopCtx, cancel := context.WithTimeout(ctx, m.cfg.StopTimeout)
		_ = m.Sleep(stopCtx, slug)
		cancel()
	}
}

// Status returns a full snapshot of Spaces, RX 6700 XT telemetry, and gaming mode.
func (m *Manager) Status() SystemStatus {
	_ = m.Reload()
	var gStatus gaming.Status
	if m.gaming != nil {
		gStatus = m.gaming.Status()
	}
	// Read GPU sysfs telemetry and gaming status outside m.mu so /proc and sysfs
	// walks never block concurrent proxy traffic or state transitions.
	gpuTel := m.telemetry()
	now := m.clockNow()
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]SpaceStatus, 0, len(m.spaces))
	for _, e := range m.spaces {
		out = append(out, m.snapshotLocked(e, now))
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Slug < out[j].Slug })
	return SystemStatus{
		Spaces: out,
		GPU:    gpuTel,
		Gaming: gStatus,
	}
}

// GetSpace returns the snapshot and target backend port for slug.
func (m *Manager) GetSpace(slug string) (SpaceStatus, error) {
	_ = m.Reload()
	now := m.clockNow()
	m.mu.Lock()
	defer m.mu.Unlock()
	e, ok := m.spaces[slug]
	if !ok {
		return SpaceStatus{}, ErrSpaceNotFound
	}
	return m.snapshotLocked(e, now), nil
}

func (m *Manager) snapshotLocked(e *spaceEntry, now time.Time) SpaceStatus {
	st := SpaceStatus{
		Slug:          e.manifest.Slug,
		Title:         e.manifest.Title,
		Description:   e.manifest.Description,
		SDK:           e.manifest.SDK,
		GPU:           e.manifest.GPU,
		Port:          e.manifest.Port,
		HostPort:      e.hostPort,
		State:         e.state,
		Message:       e.message,
		Error:         e.lastErr,
		ActiveStreams: e.activeStreams,
		IdleTimeout:   e.manifest.IdleTimeout,
		CacheMounted:  e.manifest.CacheMounted,
	}
	if !e.lastActivity.IsZero() {
		st.LastActivity = e.lastActivity.UTC().Format(time.RFC3339)
		if e.state == StateRunning {
			rem := int((e.manifest.IdleDuration - now.Sub(e.lastActivity)).Seconds())
			if rem < 0 {
				rem = 0
			}
			st.IdleRemainingSec = rem
		}
	}
	return st
}

// EnsureRunning initiates async startup if sleeping/preempted/error, returning the current snapshot.
// Returns ErrGamingActive if a local GPU Space is requested while gaming priority is active.
func (m *Manager) EnsureRunning(ctx context.Context, slug string) (SpaceStatus, error) {
	_ = m.Reload()
	_ = ctx

	now := m.clockNow()
	m.mu.Lock()
	e, ok := m.spaces[slug]
	if !ok {
		m.mu.Unlock()
		return SpaceStatus{}, ErrSpaceNotFound
	}
	if e.state == StateRunning {
		e.lastActivity = now
		snap := m.snapshotLocked(e, now)
		m.mu.Unlock()
		return snap, nil
	}
	needGamingCheck := e.manifest.IsLocalGPU() && m.cfg.GamingPriority && m.gaming != nil
	if !needGamingCheck {
		if e.state == StateWaking {
			snap := m.snapshotLocked(e, now)
			m.mu.Unlock()
			return snap, nil
		}
		wakeCtx, cancel := context.WithCancel(context.Background())
		e.state = StateWaking
		e.message = "Starting container..."
		e.lastErr = ""
		e.wakeCancel = cancel
		mf := e.manifest
		snap := m.snapshotLocked(e, now)
		m.mu.Unlock()

		go m.wakeSequence(wakeCtx, mf)
		return snap, nil
	}
	m.mu.Unlock()

	// Evaluate gaming status outside m.mu so /proc scans never hold the manager lock.
	gst := m.gaming.Status()

	now = m.clockNow()
	m.mu.Lock()
	e, ok = m.spaces[slug]
	if !ok {
		m.mu.Unlock()
		return SpaceStatus{}, ErrSpaceNotFound
	}
	if e.state == StateRunning {
		e.lastActivity = now
		snap := m.snapshotLocked(e, now)
		m.mu.Unlock()
		return snap, nil
	}
	if e.manifest.IsLocalGPU() && gst.Active {
		snap := m.snapshotLocked(e, now)
		snap.Message = "GPU reserved for gaming (" + gst.Reason + ")"
		m.mu.Unlock()
		return snap, ErrGamingActive
	}
	if e.state == StateWaking {
		snap := m.snapshotLocked(e, now)
		m.mu.Unlock()
		return snap, nil
	}

	// Transition to waking and launch async startup goroutine with a detached
	// context so client disconnects cannot cancel an in-flight container boot.
	wakeCtx, cancel := context.WithCancel(context.Background())
	e.state = StateWaking
	e.message = "Starting container..."
	e.lastErr = ""
	e.wakeCancel = cancel
	mf := e.manifest
	snap := m.snapshotLocked(e, now)
	m.mu.Unlock()

	go m.wakeSequence(wakeCtx, mf)
	return snap, nil
}

func (m *Manager) wakeSequence(ctx context.Context, mf space.Manifest) {
	if mf.IsLocalGPU() {
		m.gpuMu.Lock()
		defer m.gpuMu.Unlock()

		// Re-check gaming lock after acquiring gpuMu.
		if m.cfg.GamingPriority && m.gaming != nil {
			if gst := m.gaming.Status(); gst.Active {
				m.setState(mf.Slug, StatePreempted, "Preempted by gaming ("+gst.Reason+")", "", 0)
				return
			}
		}

		// Single-GPU mutex: evict any other running/waking local GPU Space first.
		for _, other := range m.otherActiveGPUSpaces(mf.Slug) {
			m.setMessage(mf.Slug, "Evicting GPU Space "+other+"...")
			stopCtx, cancel := context.WithTimeout(ctx, m.cfg.StopTimeout)
			_ = m.stopAndMark(stopCtx, other, StateSleeping, "Evicted by "+mf.Slug)
			cancel()
		}
	}

	if ctx.Err() != nil {
		return
	}

	hostPort, err := m.allocatePort(mf.Slug)
	if err != nil {
		m.setState(mf.Slug, StateError, "", err.Error(), 0)
		return
	}
	m.setHostPort(mf.Slug, hostPort)
	m.setMessage(mf.Slug, "Launching Podman container...")

	spec := podman.SpaceSpec{
		Slug:            mf.Slug,
		Image:           mf.Image,
		GPU:             mf.GPU,
		HostPort:        hostPort,
		ContainerPort:   mf.Port,
		MemoryBytes:     mf.MemoryBytes,
		DataDir:         filepath.Join(m.cfg.DataDir, mf.Slug, "data"),
		ModelCacheDir:   m.cfg.ModelCacheDir,
		MountHFCache:    mf.CacheMounted,
		ROCMGfxOverride: m.cfg.ROCMGfxOverride,
		Env:             mf.Env,
	}
	if err := m.runtime.StartSpace(ctx, spec); err != nil {
		if ctx.Err() != nil {
			return
		}
		m.setState(mf.Slug, StateError, "", err.Error(), 0)
		return
	}

	m.setMessage(mf.Slug, "Waiting for app readiness...")
	healthURL := fmt.Sprintf("http://127.0.0.1:%d%s", hostPort, mf.HealthPath)
	deadline := m.clockNow().Add(mf.StartupDuration)
	for {
		if ctx.Err() != nil {
			return
		}
		if m.cfg.GamingPriority && mf.IsLocalGPU() && m.gaming != nil {
			if gst := m.gaming.Status(); gst.Active {
				stopCtx, cancel := context.WithTimeout(context.Background(), m.cfg.StopTimeout)
				_ = m.stopAndMark(stopCtx, mf.Slug, StatePreempted, "Preempted by gaming ("+gst.Reason+")")
				cancel()
				return
			}
		}
		if m.readinessProbe(ctx, hostPort, mf.HealthPath) {
			now := m.clockNow()
			m.mu.Lock()
			if e, ok := m.spaces[mf.Slug]; ok && e.state == StateWaking {
				e.state = StateRunning
				e.message = ""
				e.lastErr = ""
				e.lastActivity = now
				e.wakeCancel = nil
			}
			m.mu.Unlock()
			return
		}
		if m.clockNow().After(deadline) {
			stopCtx, cancel := context.WithTimeout(context.Background(), m.cfg.StopTimeout)
			_ = m.runtime.StopSpace(stopCtx, mf.Slug)
			cancel()
			m.setState(mf.Slug, StateError, "", "timed out waiting for "+healthURL, 0)
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(m.cfg.HealthInterval):
		}
	}
}

// Sleep gracefully stops the Space container and resets state to sleeping.
func (m *Manager) Sleep(ctx context.Context, slug string) error {
	m.mu.Lock()
	if _, ok := m.spaces[slug]; !ok {
		m.mu.Unlock()
		return ErrSpaceNotFound
	}
	m.mu.Unlock()
	return m.stopAndMark(ctx, slug, StateSleeping, "")
}

// SleepAllGPU gracefully stops all running or waking local GPU Spaces.
func (m *Manager) SleepAllGPU(ctx context.Context, reason string) int {
	return m.stopGPUSpaces(ctx, StateSleeping, reason)
}

// PreemptGPU stops all running or waking local GPU Spaces and marks them preempted.
func (m *Manager) PreemptGPU(ctx context.Context, reason string) int {
	msg := "Preempted by gaming"
	if reason != "" {
		msg = "Preempted by gaming (" + reason + ")"
	}
	return m.stopGPUSpaces(ctx, StatePreempted, msg)
}

func (m *Manager) stopGPUSpaces(ctx context.Context, targetState, message string) int {
	m.mu.Lock()
	var slugs []string
	for slug, e := range m.spaces {
		if e.manifest.IsLocalGPU() && (e.state == StateRunning || e.state == StateWaking) {
			slugs = append(slugs, slug)
		}
	}
	m.mu.Unlock()

	stopped := 0
	for _, slug := range slugs {
		slog.Info("stopping GPU space", "slug", slug, "state", targetState, "reason", message)
		if err := m.stopAndMark(ctx, slug, targetState, message); err == nil {
			stopped++
		}
	}
	return stopped
}

func (m *Manager) stopAndMark(ctx context.Context, slug, targetState, message string) error {
	m.mu.Lock()
	e, ok := m.spaces[slug]
	if !ok {
		m.mu.Unlock()
		return ErrSpaceNotFound
	}
	if e.wakeCancel != nil {
		e.wakeCancel()
		e.wakeCancel = nil
	}
	e.state = StateStopping
	e.message = "Stopping container..."
	m.mu.Unlock()

	err := m.runtime.StopSpace(ctx, slug)
	m.mu.Lock()
	if e, ok := m.spaces[slug]; ok {
		e.state = targetState
		e.message = message
		e.hostPort = 0
		if err != nil {
			e.lastErr = err.Error()
		} else {
			e.lastErr = ""
		}
	}
	m.mu.Unlock()
	return err
}

// ReapIdle stops any running Space with zero active streams whose idle timeout elapsed.
func (m *Manager) ReapIdle(ctx context.Context) int {
	now := m.clockNow()
	m.mu.Lock()
	var toSleep []string
	for slug, e := range m.spaces {
		if e.state == StateRunning && e.activeStreams == 0 && now.Sub(e.lastActivity) > e.manifest.IdleDuration {
			toSleep = append(toSleep, slug)
		}
	}
	m.mu.Unlock()

	reaped := 0
	for _, slug := range toSleep {
		slog.Info("auto-sleeping idle space", "slug", slug)
		stopCtx, cancel := context.WithTimeout(ctx, m.cfg.StopTimeout)
		if err := m.Sleep(stopCtx, slug); err == nil {
			reaped++
		}
		cancel()
	}
	return reaped
}

// AcquireGamingLock locks the GPU for source and immediately preempts active local GPU Spaces.
func (m *Manager) AcquireGamingLock(ctx context.Context, source string) (gaming.Status, int) {
	if m.gaming == nil {
		return gaming.Status{}, 0
	}
	st := m.gaming.Acquire(source)
	n := m.PreemptGPU(ctx, st.Reason)
	return st, n
}

// ReleaseGamingLock releases source's lock on the GPU.
func (m *Manager) ReleaseGamingLock(source string) gaming.Status {
	if m.gaming == nil {
		return gaming.Status{}
	}
	return m.gaming.Release(source)
}

// GamingStatus returns the current gaming lock status.
func (m *Manager) GamingStatus() gaming.Status {
	if m.gaming == nil {
		return gaming.Status{}
	}
	return m.gaming.Status()
}

// TrackStream marks an active proxied stream on slug, refreshing lastActivity
// on entry and returning an idempotent release callback that decrements the
// stream count and refreshes lastActivity on exit.
func (m *Manager) TrackStream(slug string) (release func()) {
	now := m.clockNow()
	m.mu.Lock()
	if e, ok := m.spaces[slug]; ok {
		e.activeStreams++
		e.lastActivity = now
	}
	m.mu.Unlock()

	var once sync.Once
	return func() {
		once.Do(func() {
			relNow := m.clockNow()
			m.mu.Lock()
			if e, ok := m.spaces[slug]; ok {
				if e.activeStreams > 0 {
					e.activeStreams--
				}
				e.lastActivity = relNow
			}
			m.mu.Unlock()
		})
	}
}

// Logs retrieves the last tail lines from the Space container.
func (m *Manager) Logs(ctx context.Context, slug string, tail int) (string, error) {
	m.mu.Lock()
	_, ok := m.spaces[slug]
	m.mu.Unlock()
	if !ok {
		return "", ErrSpaceNotFound
	}
	return m.runtime.ContainerLogs(ctx, slug, tail)
}

func (m *Manager) otherActiveGPUSpaces(excludeSlug string) []string {
	m.mu.Lock()
	defer m.mu.Unlock()
	var others []string
	for slug, e := range m.spaces {
		if slug == excludeSlug {
			continue
		}
		if e.manifest.IsLocalGPU() && (e.state == StateRunning || e.state == StateWaking) {
			others = append(others, slug)
		}
	}
	sort.Strings(others)
	return others
}

func (m *Manager) allocatePort(slug string) (int, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	used := make(map[int]bool, len(m.spaces))
	for s, e := range m.spaces {
		if s == slug && e.hostPort != 0 {
			return e.hostPort, nil
		}
		if e.hostPort != 0 {
			used[e.hostPort] = true
		}
	}
	return m.allocatePortFn(used)
}

func (m *Manager) setMessage(slug, msg string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if e, ok := m.spaces[slug]; ok {
		e.message = msg
	}
}

func (m *Manager) setHostPort(slug string, port int) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if e, ok := m.spaces[slug]; ok {
		e.hostPort = port
	}
}

func (m *Manager) setState(slug, state, msg, errMsg string, hostPort int) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if e, ok := m.spaces[slug]; ok {
		e.state = state
		e.message = msg
		e.lastErr = errMsg
		e.hostPort = hostPort
		if state != StateWaking {
			e.wakeCancel = nil
		}
	}
}
