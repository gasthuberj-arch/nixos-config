package gaming

import (
	"bufio"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Target process names matched against /proc/<pid>/comm and basename of argv[0].
// Kept aligned with modules/services/gpu-power.nix (excluding idle sunshine daemon).
var defaultGamingTargets = []string{
	"retroarch",
	"dolphin-emu",
	"pcsx2",
	"pcsx2-qt",
	"rpcs3",
	"duckstation",
	"cemu",
	"ryubing",
	"ryujinx",
	"ppsspp",
	"ppsspp-qt",
	"pegasus-fe",
	"pegasus-frontend",
	"steam",
	"gamescope",
	"heroic",
	"wine",
	"wine64",
	"wineserver",
	"proton",
	"mangohud",
	"gamemoded",
}

// Sunshine streaming ports (47998-48010: video/audio/control/RTSP).
const (
	sunshinePortMin = 47998
	sunshinePortMax = 48010
)

// Detector inspects the host for live gaming or Sunshine streaming activity.
type Detector interface {
	IsGamingActive() (active bool, reason string)
}

// Status captures the current gaming lock state.
type Status struct {
	Active         bool      `json:"active"`
	Locked         bool      `json:"locked"`
	InCooldown     bool      `json:"in_cooldown"`
	Reason         string    `json:"reason,omitempty"`
	LockSources    []string  `json:"lock_sources,omitempty"`
	CooldownUntil  time.Time `json:"cooldown_until,omitempty"`
	CooldownRemain int       `json:"cooldown_remaining_sec,omitempty"`
}

// Guard tracks reference-counted explicit locks, live gaming detection, and release cooldown.
type Guard struct {
	mu            sync.Mutex
	detector      Detector
	cooldown      time.Duration
	now           func() time.Time
	locks         map[string]int
	lastActive    bool
	lastReason    string
	cooldownUntil time.Time
}

// NewGuard creates a Guard with the given live detector and cooldown duration.
func NewGuard(detector Detector, cooldown time.Duration) *Guard {
	return NewGuardWithClock(detector, cooldown, time.Now)
}

// NewGuardWithClock creates a Guard sharing an injected clock seam with the orchestrator.
func NewGuardWithClock(detector Detector, cooldown time.Duration, clock func() time.Time) *Guard {
	if cooldown < 0 {
		cooldown = 0
	}
	if clock == nil {
		clock = time.Now
	}
	return &Guard{
		detector: detector,
		cooldown: cooldown,
		now:      clock,
		locks:    make(map[string]int),
	}
}

// SetClock overrides the time function (intended for tests).
func (g *Guard) SetClock(fn func() time.Time) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.now = fn
}

// Acquire records an explicit gaming lock for source (e.g., "gamemode", "sunshine", "manual").
func (g *Guard) Acquire(source string) Status {
	if strings.TrimSpace(source) == "" {
		source = "manual"
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	g.locks[source]++
	g.lastActive = true
	g.lastReason = "lock:" + source
	g.cooldownUntil = time.Time{}
	return g.statusLocked(g.now(), true, "lock:"+source)
}

// Release removes an explicit gaming lock for source. If no locks remain and live gaming is inactive,
// cooldown starts.
func (g *Guard) Release(source string) Status {
	if strings.TrimSpace(source) == "" {
		source = "manual"
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.locks[source] > 0 {
		g.locks[source]--
		if g.locks[source] == 0 {
			delete(g.locks, source)
		}
	}
	return g.evaluateLocked()
}

// Status evaluates explicit locks, live detector, and cooldown window.
func (g *Guard) Status() Status {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.evaluateLocked()
}

func (g *Guard) evaluateLocked() Status {
	now := g.now()
	if len(g.locks) > 0 {
		var reason string
		for src := range g.locks {
			reason = "lock:" + src
			break
		}
		g.lastActive = true
		g.lastReason = reason
		g.cooldownUntil = time.Time{}
		return g.statusLocked(now, true, reason)
	}

	liveActive := false
	liveReason := ""
	if g.detector != nil {
		liveActive, liveReason = g.detector.IsGamingActive()
	}
	if liveActive {
		g.lastActive = true
		g.lastReason = liveReason
		g.cooldownUntil = time.Time{}
		return g.statusLocked(now, true, liveReason)
	}

	// Transition from active -> inactive starts cooldown.
	if g.lastActive {
		g.lastActive = false
		if g.cooldown > 0 {
			g.cooldownUntil = now.Add(g.cooldown)
		} else {
			g.cooldownUntil = time.Time{}
			g.lastReason = ""
		}
	}
	return g.statusLocked(now, false, g.lastReason)
}

func (g *Guard) statusLocked(now time.Time, active bool, reason string) Status {
	var sources []string
	for src, count := range g.locks {
		if count > 0 {
			sources = append(sources, src)
		}
	}
	inCooldown := false
	remain := 0
	if !active && !g.cooldownUntil.IsZero() {
		if now.Before(g.cooldownUntil) {
			inCooldown = true
			remain = int(g.cooldownUntil.Sub(now).Seconds())
			if remain < 1 {
				remain = 1
			}
			if reason == "" {
				reason = "cooldown"
			}
		} else {
			g.cooldownUntil = time.Time{}
			g.lastReason = ""
			reason = ""
		}
	}
	return Status{
		Active:         active || inCooldown,
		Locked:         active,
		InCooldown:     inCooldown,
		Reason:         reason,
		LockSources:    sources,
		CooldownUntil:  g.cooldownUntil,
		CooldownRemain: remain,
	}
}

// ProcDetector inspects /proc for gaming processes and active Sunshine client streams.
type ProcDetector struct {
	ProcDir string
	Targets map[string]bool
}

// NewProcDetector returns a detector reading from /proc.
func NewProcDetector() *ProcDetector {
	targets := make(map[string]bool, len(defaultGamingTargets))
	for _, t := range defaultGamingTargets {
		targets[strings.ToLower(t)] = true
	}
	return &ProcDetector{
		ProcDir: "/proc",
		Targets: targets,
	}
}

// IsGamingActive checks both running gaming processes and established Sunshine streaming sockets.
func (d *ProcDetector) IsGamingActive() (bool, string) {
	if procName := d.findGamingProcess(); procName != "" {
		return true, "process:" + procName
	}
	if port := d.findActiveSunshineStream(); port != 0 {
		return true, "sunshine-stream:" + strconv.Itoa(port)
	}
	return false, ""
}

func (d *ProcDetector) findGamingProcess() string {
	entries, err := os.ReadDir(d.ProcDir)
	if err != nil {
		return ""
	}
	for _, entry := range entries {
		if !entry.IsDir() {
			continue
		}
		if _, err := strconv.Atoi(entry.Name()); err != nil {
			continue
		}
		pdir := filepath.Join(d.ProcDir, entry.Name())
		if commBytes, err := os.ReadFile(filepath.Join(pdir, "comm")); err == nil {
			comm := strings.ToLower(strings.TrimSpace(string(commBytes)))
			if d.Targets[comm] {
				return comm
			}
		}
		if cmdBytes, err := os.ReadFile(filepath.Join(pdir, "cmdline")); err == nil && len(cmdBytes) > 0 {
			parts := strings.Split(string(cmdBytes), "\x00")
			base := strings.ToLower(filepath.Base(strings.TrimSpace(parts[0])))
			if d.Targets[base] {
				return base
			}
			// Check wrapper-launched Windows/Proton binaries in cmdline args.
			for _, arg := range parts[1:] {
				if strings.Contains(strings.ToLower(arg), "/proton") || strings.Contains(strings.ToLower(arg), "wineserver") {
					return "proton"
				}
			}
		}
	}
	return ""
}

func (d *ProcDetector) findActiveSunshineStream() int {
	for _, rel := range []string{"net/udp", "net/udp6", "net/tcp", "net/tcp6"} {
		path := filepath.Join(d.ProcDir, rel)
		if port := scanProcNetForSunshine(path); port != 0 {
			return port
		}
	}
	return 0
}

// scanProcNetForSunshine detects established/connected sockets (state "01") on Sunshine
// streaming ports (47998-48010). Listening sockets ("0A") and unconnected UDP ("07") are ignored.
func scanProcNetForSunshine(path string) int {
	f, err := os.Open(path)
	if err != nil {
		return 0
	}
	defer f.Close()

	scanner := bufio.NewScanner(f)
	first := true
	for scanner.Scan() {
		if first {
			first = false
			continue
		}
		fields := strings.Fields(scanner.Text())
		if len(fields) < 4 {
			continue
		}
		state := fields[3]
		if state != "01" {
			continue
		}
		localAddr := fields[1]
		idx := strings.LastIndexByte(localAddr, ':')
		if idx < 0 || idx+1 >= len(localAddr) {
			continue
		}
		port64, err := strconv.ParseUint(localAddr[idx+1:], 16, 16)
		if err != nil {
			continue
		}
		port := int(port64)
		if port >= sunshinePortMin && port <= sunshinePortMax {
			return port
		}
	}
	return 0
}

// GPUTelemetry holds RX 6700 XT / AMDGPU sysfs readings for display in the portal and CLI.
type GPUTelemetry struct {
	Available    bool    `json:"available"`
	Card         string  `json:"card,omitempty"`
	VRAMUsedMB   uint64  `json:"vram_used_mb"`
	VRAMTotalMB  uint64  `json:"vram_total_mb"`
	GPUBusyPct   int     `json:"gpu_busy_pct"`
	PowerWatts   float64 `json:"power_watts"`
	DPMLevel     string  `json:"dpm_level,omitempty"`
}

// ReadGPUTelemetry reads AMD GPU sysfs metrics from /sys/class/drm (or custom root for tests).
func ReadGPUTelemetry(drmRoot string) GPUTelemetry {
	if drmRoot == "" {
		drmRoot = "/sys/class/drm"
	}
	entries, err := os.ReadDir(drmRoot)
	if err != nil {
		return GPUTelemetry{}
	}
	for _, entry := range entries {
		name := entry.Name()
		if !strings.HasPrefix(name, "card") || strings.Contains(name, "-") {
			continue
		}
		devDir := filepath.Join(drmRoot, name, "device")
		vendor, err := readTrimmed(filepath.Join(devDir, "vendor"))
		if err != nil || vendor != "0x1002" {
			continue
		}
		tel := GPUTelemetry{
			Available: true,
			Card:      name,
		}
		if v, err := readUint64(filepath.Join(devDir, "mem_info_vram_used")); err == nil {
			tel.VRAMUsedMB = v / (1024 * 1024)
		}
		if v, err := readUint64(filepath.Join(devDir, "mem_info_vram_total")); err == nil {
			tel.VRAMTotalMB = v / (1024 * 1024)
		}
		if v, err := readUint64(filepath.Join(devDir, "gpu_busy_percent")); err == nil {
			tel.GPUBusyPct = int(v)
		}
		if lvl, err := readTrimmed(filepath.Join(devDir, "power_dpm_force_performance_level")); err == nil {
			tel.DPMLevel = lvl
		}
		if hwEntries, err := os.ReadDir(filepath.Join(devDir, "hwmon")); err == nil {
			for _, hw := range hwEntries {
				pPath := filepath.Join(devDir, "hwmon", hw.Name(), "power1_average")
				if uw, err := readUint64(pPath); err == nil {
					tel.PowerWatts = float64(uw) / 1_000_000.0
					break
				}
			}
		}
		return tel
	}
	return GPUTelemetry{}
}

func readTrimmed(path string) (string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(b)), nil
}

func readUint64(path string) (uint64, error) {
	s, err := readTrimmed(path)
	if err != nil {
		return 0, err
	}
	return strconv.ParseUint(s, 10, 64)
}
