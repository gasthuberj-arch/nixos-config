package gaming

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

type fakeDetector struct {
	active bool
	reason string
}

func (f *fakeDetector) IsGamingActive() (bool, string) {
	return f.active, f.reason
}

func TestGuardLocksAndCooldown(t *testing.T) {
	det := &fakeDetector{}
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)
	g := NewGuard(det, 30*time.Second)
	g.SetClock(func() time.Time { return now })

	if st := g.Status(); st.Active {
		t.Fatalf("expected inactive initially, got %+v", st)
	}

	g.Acquire("gamemode")
	g.Acquire("manual")
	if st := g.Status(); !st.Active || !st.Locked {
		t.Fatalf("expected locked active, got %+v", st)
	}

	// Releasing one lock keeps guard locked.
	st := g.Release("gamemode")
	if !st.Active || !st.Locked {
		t.Fatalf("expected still locked with manual remaining, got %+v", st)
	}

	// Releasing last lock starts cooldown.
	st = g.Release("manual")
	if !st.Active || st.Locked || !st.InCooldown {
		t.Fatalf("expected cooldown active, got %+v", st)
	}

	now = now.Add(15 * time.Second)
	if st := g.Status(); !st.Active || !st.InCooldown {
		t.Fatalf("expected still in cooldown at 15s, got %+v", st)
	}

	now = now.Add(20 * time.Second)
	if st := g.Status(); st.Active || st.InCooldown {
		t.Fatalf("expected inactive after cooldown expired, got %+v", st)
	}
}

func TestGuardLiveDetectorTriggersCooldown(t *testing.T) {
	det := &fakeDetector{active: true, reason: "process:steam"}
	now := time.Date(2026, 12, 26, 12, 0, 0, 0, time.UTC)
	g := NewGuard(det, 20*time.Second)
	g.SetClock(func() time.Time { return now })

	if st := g.Status(); !st.Active || !st.Locked || st.Reason != "process:steam" {
		t.Fatalf("expected live gaming active, got %+v", st)
	}

	det.active = false
	det.reason = ""
	st := g.Status()
	if !st.Active || !st.InCooldown {
		t.Fatalf("expected cooldown after live gaming stopped, got %+v", st)
	}

	now = now.Add(21 * time.Second)
	if st := g.Status(); st.Active {
		t.Fatalf("expected inactive after cooldown, got %+v", st)
	}
}

func TestProcDetectorProcessesAndSunshineSockets(t *testing.T) {
	tmp := t.TempDir()
	det := NewProcDetector()
	det.ProcDir = tmp

	write := func(rel, data string) {
		t.Helper()
		full := filepath.Join(tmp, rel)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(data), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	// Idle sunshine listening TCP (0A) and unconnected UDP (07) must NOT trigger gaming mode.
	write("net/tcp", "  sl  local_address rem_address   st\n   0: 00000000:BB8A 00000000:0000 0A\n") // 0xBB8A == 48010
	write("net/udp", "  sl  local_address rem_address   st\n   0: 00000000:BB7E 00000000:0000 07\n") // 0xBB7E == 47998
	write("100/comm", "sunshine\n")
	write("100/cmdline", "/run/wrappers/bin/sunshine\x00")
	if active, reason := det.IsGamingActive(); active {
		t.Fatalf("idle sunshine should not trigger gaming mode, got reason=%q", reason)
	}

	// Established UDP socket (01) on port 47998 (0xBB7E) MUST trigger gaming mode.
	write("net/udp", "  sl  local_address rem_address   st\n   0: 0100007F:BB7E 0200007F:D431 01\n")
	if active, reason := det.IsGamingActive(); !active || reason != "sunshine-stream:47998" {
		t.Fatalf("expected sunshine-stream:47998, got active=%v reason=%q", active, reason)
	}

	// Clear socket and add a game process.
	write("net/udp", "  sl  local_address rem_address   st\n")
	write("200/comm", "heroic\n")
	write("200/cmdline", "/nix/store/xyz/bin/heroic\x00")
	if active, reason := det.IsGamingActive(); !active || reason != "process:heroic" {
		t.Fatalf("expected process:heroic, got active=%v reason=%q", active, reason)
	}
}

func TestReadGPUTelemetry(t *testing.T) {
	tmp := t.TempDir()
	dev := filepath.Join(tmp, "card1", "device")
	hw := filepath.Join(dev, "hwmon", "hwmon3")
	if err := os.MkdirAll(hw, 0o755); err != nil {
		t.Fatal(err)
	}
	mustWrite := func(p, v string) {
		t.Helper()
		if err := os.WriteFile(p, []byte(v), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	mustWrite(filepath.Join(dev, "vendor"), "0x1002\n")
	mustWrite(filepath.Join(dev, "mem_info_vram_used"), "2147483648\n")
	mustWrite(filepath.Join(dev, "mem_info_vram_total"), "12884901888\n")
	mustWrite(filepath.Join(dev, "gpu_busy_percent"), "42\n")
	mustWrite(filepath.Join(dev, "power_dpm_force_performance_level"), "auto\n")
	mustWrite(filepath.Join(hw, "power1_average"), "37500000\n")

	tel := ReadGPUTelemetry(tmp)
	if !tel.Available || tel.Card != "card1" || tel.VRAMUsedMB != 2048 || tel.VRAMTotalMB != 12288 || tel.GPUBusyPct != 42 || tel.DPMLevel != "auto" || tel.PowerWatts != 37.5 {
		t.Fatalf("unexpected telemetry: %+v", tel)
	}
}
