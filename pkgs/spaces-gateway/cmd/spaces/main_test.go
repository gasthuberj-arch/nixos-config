package main

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/control"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/orchestrator"
)

type fakeControlClient struct {
	statusResp   control.StatusResponse
	startResp    orchestrator.SpaceStatus
	startErr     error
	sleepResp    orchestrator.SpaceStatus
	sleepAllResp control.SleepAllResponse
	logsResp     control.SpaceLogsResponse
	lockResp     control.GamingLockResponse
	unlockResp   control.GamingUnlockResponse

	lastSlug   string
	lastTail   int
	lastSource string
}

func (f *fakeControlClient) Status(context.Context) (control.StatusResponse, error) {
	return f.statusResp, nil
}
func (f *fakeControlClient) Start(_ context.Context, slug string) (orchestrator.SpaceStatus, error) {
	f.lastSlug = slug
	return f.startResp, f.startErr
}
func (f *fakeControlClient) Sleep(_ context.Context, slug string) (orchestrator.SpaceStatus, error) {
	f.lastSlug = slug
	return f.sleepResp, nil
}
func (f *fakeControlClient) SleepAllGPU(context.Context) (control.SleepAllResponse, error) {
	return f.sleepAllResp, nil
}
func (f *fakeControlClient) Logs(_ context.Context, slug string, tail int) (control.SpaceLogsResponse, error) {
	f.lastSlug = slug
	f.lastTail = tail
	return f.logsResp, nil
}
func (f *fakeControlClient) GamingLock(_ context.Context, source string) (control.GamingLockResponse, error) {
	f.lastSource = source
	return f.lockResp, nil
}
func (f *fakeControlClient) GamingUnlock(_ context.Context, source string) (control.GamingUnlockResponse, error) {
	f.lastSource = source
	return f.unlockResp, nil
}

func TestCmdInitSubstitutesSlugAndPreservesExecutableMode(t *testing.T) {
	tmp := t.TempDir()
	templatesDir := filepath.Join(tmp, "templates")
	dataDir := filepath.Join(tmp, "spaces")
	tmplDir := filepath.Join(templatesDir, "demo-tmpl")
	if err := os.MkdirAll(tmplDir, 0o755); err != nil {
		t.Fatal(err)
	}

	if err := os.WriteFile(
		filepath.Join(tmplDir, "space.json"),
		[]byte(`{"title":"__SLUG__","sdk":"gradio","gpu":"vulkan"}`+"\n"),
		0o644,
	); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(
		filepath.Join(tmplDir, "smoke.sh"),
		[]byte("#!/usr/bin/env bash\nSLUG=\"${1:-__SLUG__}\"\necho \"$SLUG\"\n"),
		0o755,
	); err != nil {
		t.Fatal(err)
	}

	var stdout, stderr bytes.Buffer
	err := run([]string{
		"init",
		"--templates-dir", templatesDir,
		"--data-dir", dataDir,
		"--template", "demo-tmpl",
		"my-space",
	}, nil, &stdout, &stderr)
	if err != nil {
		t.Fatalf("cmdInit failed: %v", err)
	}

	dst := filepath.Join(dataDir, "my-space")
	mfBytes, err := os.ReadFile(filepath.Join(dst, "space.json"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(mfBytes), `"title":"my-space"`) {
		t.Errorf("space.json did not substitute __SLUG__: %s", string(mfBytes))
	}

	smokePath := filepath.Join(dst, "smoke.sh")
	smokeBytes, err := os.ReadFile(smokePath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(smokeBytes), `SLUG="${1:-my-space}"`) {
		t.Errorf("smoke.sh did not substitute __SLUG__: %s", string(smokeBytes))
	}
	info, err := os.Stat(smokePath)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode()&0o111 == 0 {
		t.Errorf("smoke.sh lost executable bit: mode=%o", info.Mode())
	}

	dataSubdir := filepath.Join(dst, "data")
	if st, err := os.Stat(dataSubdir); err != nil || !st.IsDir() {
		t.Errorf("expected data directory at %s, err=%v", dataSubdir, err)
	}

	stdout.Reset()
	err = run([]string{
		"init",
		"--templates-dir", templatesDir,
		"--data-dir", dataDir,
		"--template", "missing-tmpl",
		"other-space",
	}, nil, &stdout, &stderr)
	if err == nil {
		t.Fatal("expected error for missing template, got nil")
	}
	if !strings.Contains(err.Error(), "demo-tmpl") {
		t.Errorf("expected error to list available template demo-tmpl, got: %v", err)
	}
}

func TestCLICommandsWithFakeClient(t *testing.T) {
	fc := &fakeControlClient{
		statusResp: control.StatusResponse{
			Spaces: []orchestrator.SpaceStatus{
				{Slug: "demo", SDK: "gradio", GPU: "rocm", State: orchestrator.StateRunning, IdleRemainingSec: 120, ActiveStreams: 1},
			},
			GPU:         gaming.GPUTelemetry{Available: true, Card: "card1", VRAMUsedMB: 512, VRAMTotalMB: 12288, GPUBusyPct: 10, PowerWatts: 25.5, DPMLevel: "auto"},
			Gaming:      gaming.Status{Active: false},
			ApexHost:    "spaces.homelab.lan",
			CacheDir:    "/downloads/hf-cache",
			CacheSizeMB: 2048,
			CacheExists: true,
		},
		startResp:    orchestrator.SpaceStatus{Slug: "demo", State: orchestrator.StateWaking, Message: "Starting..."},
		sleepResp:    orchestrator.SpaceStatus{Slug: "demo", State: orchestrator.StateSleeping},
		sleepAllResp: control.SleepAllResponse{Stopped: 2},
		logsResp:     control.SpaceLogsResponse{Slug: "demo", Logs: "log line\n"},
		lockResp:     control.GamingLockResponse{Gaming: gaming.Status{Active: true, Reason: "lock:gamemode"}, StoppedGPUSpaces: 1},
		unlockResp:   control.GamingUnlockResponse{Gaming: gaming.Status{Active: false}},
	}

	var out, errBuf bytes.Buffer
	if err := run([]string{"list"}, fc, &out, &errBuf); err != nil {
		t.Fatalf("list failed: %v", err)
	}
	if !strings.Contains(out.String(), "https://demo.spaces.homelab.lan") || !strings.Contains(out.String(), "sleep in 120s (streams: 1)") {
		t.Fatalf("unexpected list output:\n%s", out.String())
	}

	// Verify `list --json` stays pretty-printed with 2-space indentation for awk in smoke.sh.
	out.Reset()
	if err := run([]string{"list", "--json"}, fc, &out, &errBuf); err != nil {
		t.Fatalf("list --json failed: %v", err)
	}
	if !strings.Contains(out.String(), "\n  \"spaces\": [") {
		t.Fatalf("expected pretty-printed JSON with 2-space indent, got:\n%s", out.String())
	}

	// Up success and gaming conflict.
	out.Reset()
	if err := run([]string{"up", "demo"}, fc, &out, &errBuf); err != nil {
		t.Fatalf("up failed: %v", err)
	}
	if !strings.Contains(out.String(), "Space demo: waking (Starting...)") {
		t.Fatalf("unexpected up output: %q", out.String())
	}

	fc.startErr = &control.StartConflictError{Message: "GPU reserved for gaming"}
	if err := run([]string{"up", "demo"}, fc, &out, &errBuf); err == nil || !strings.Contains(err.Error(), "GPU reserved for gaming") {
		t.Fatalf("expected gaming conflict error, got: %v", err)
	}
	fc.startErr = nil

	// Sleep single and --all-gpu.
	out.Reset()
	if err := run([]string{"sleep", "demo"}, fc, &out, &errBuf); err != nil || !strings.Contains(out.String(), "Space demo: sleeping") {
		t.Fatalf("sleep failed: %q err=%v", out.String(), err)
	}
	out.Reset()
	if err := run([]string{"sleep", "--all-gpu"}, fc, &out, &errBuf); err != nil || !strings.Contains(out.String(), "Stopped 2 GPU Space(s).") {
		t.Fatalf("sleep --all-gpu failed: %q err=%v", out.String(), err)
	}

	// Logs.
	out.Reset()
	if err := run([]string{"logs", "--tail", "42", "demo"}, fc, &out, &errBuf); err != nil || out.String() != "log line\n" || fc.lastTail != 42 {
		t.Fatalf("logs failed: %q tail=%d err=%v", out.String(), fc.lastTail, err)
	}

	// Gaming lock/unlock/status.
	out.Reset()
	if err := run([]string{"gaming", "lock", "--source", "gamemode"}, fc, &out, &errBuf); err != nil || fc.lastSource != "gamemode" || !strings.Contains(out.String(), "preempted=1") {
		t.Fatalf("gaming lock failed: %q source=%q err=%v", out.String(), fc.lastSource, err)
	}
	out.Reset()
	if err := run([]string{"gaming", "unlock", "--source", "gamemode"}, fc, &out, &errBuf); err != nil || fc.lastSource != "gamemode" || !strings.Contains(out.String(), "released") {
		t.Fatalf("gaming unlock failed: %q source=%q err=%v", out.String(), fc.lastSource, err)
	}
	out.Reset()
	if err := run([]string{"gaming", "status"}, fc, &out, &errBuf); err != nil || !strings.Contains(out.String(), "\n  \"active\": false") {
		t.Fatalf("gaming status failed: %q err=%v", out.String(), err)
	}

	// Cache status (existing and missing) and prune.
	cacheDir := filepath.Join(t.TempDir(), "hf-cache")
	missingDir := filepath.Join(t.TempDir(), "missing-cache")
	out.Reset()
	if err := run([]string{"cache", "status", "--dir", missingDir}, nil, &out, &errBuf); err != nil || !strings.Contains(out.String(), "does not exist") {
		t.Fatalf("cache status missing failed: %q err=%v", out.String(), err)
	}
	if err := os.MkdirAll(cacheDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(cacheDir, "blob"), make([]byte, 1024*1024), 0o644); err != nil {
		t.Fatal(err)
	}
	out.Reset()
	if err := run([]string{"cache", "status", "--dir", cacheDir}, nil, &out, &errBuf); err != nil || !strings.Contains(out.String(), "(1 MB)") {
		t.Fatalf("cache status existing failed: %q err=%v", out.String(), err)
	}
	out.Reset()
	if err := run([]string{"cache", "prune", "--dir", cacheDir}, nil, &out, &errBuf); err != nil || !strings.Contains(out.String(), "Cleared 1 item(s)") {
		t.Fatalf("cache prune failed: %q err=%v", out.String(), err)
	}
}
