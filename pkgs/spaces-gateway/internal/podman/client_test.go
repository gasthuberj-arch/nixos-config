package podman

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
)

func TestBuildCreatePayloadModes(t *testing.T) {
	rocm := BuildCreatePayload(SpaceSpec{
		Slug:            "flux",
		Image:           "localhost/homelab-space-flux:latest",
		GPU:             "rocm",
		HostPort:        17800,
		ContainerPort:   7860,
		MemoryBytes:     8 << 30,
		DataDir:         "/apps/spaces/flux/data",
		ModelCacheDir:   "/downloads/hf-cache",
		MountHFCache:    true,
		ROCMGfxOverride: "10.3.0",
		Env:             map[string]string{"PYTHONUNBUFFERED": "0", "CUSTOM": "1"},
	})
	if rocm.NoNewPrivileges != true || len(rocm.CapDrop) != 1 || rocm.CapDrop[0] != "ALL" {
		t.Fatalf("expected hardened defaults, got %+v", rocm)
	}
	if rocm.PortMappings[0].HostIP != "127.0.0.1" || rocm.PortMappings[0].HostPort != 17800 {
		t.Fatalf("expected loopback port mapping, got %+v", rocm.PortMappings)
	}
	if len(rocm.Devices) != 2 || rocm.Devices[0].Path != "/dev/kfd" || rocm.Devices[1].Path != "/dev/dri" {
		t.Fatalf("expected rocm devices, got %+v", rocm.Devices)
	}
	if rocm.Env["HSA_OVERRIDE_GFX_VERSION"] != "10.3.0" || rocm.Env["HF_HOME"] != "/cache/huggingface" {
		t.Fatalf("missing rocm/hf env: %+v", rocm.Env)
	}
	if rocm.Env["PYTHONUNBUFFERED"] != "0" || rocm.Env["CUSTOM"] != "1" {
		t.Fatalf("user env should override defaults: %+v", rocm.Env)
	}

	vulkan := BuildCreatePayload(SpaceSpec{
		Slug:          "llama",
		Image:         "localhost/homelab-space-llama:latest",
		GPU:           "vulkan",
		HostPort:      17801,
		ContainerPort: 7860,
		MountHFCache:  false,
	})
	if len(vulkan.Devices) != 1 || vulkan.Devices[0].Path != "/dev/dri" {
		t.Fatalf("expected vulkan /dev/dri only, got %+v", vulkan.Devices)
	}
	if _, ok := vulkan.Env["HSA_OVERRIDE_GFX_VERSION"]; ok {
		t.Fatalf("vulkan should not set HSA_OVERRIDE_GFX_VERSION")
	}
	if _, ok := vulkan.Env["HF_HOME"]; ok {
		t.Fatalf("MountHFCache=false should not set HF_HOME")
	}
}

func TestClientUnixSocketContract(t *testing.T) {
	sock := filepath.Join(t.TempDir(), "podman.sock")
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()

	var seenCreate createRequest
	var started bool
	var stopped bool
	mux := http.NewServeMux()
	mux.HandleFunc("/v4.0.0/libpod/containers/create", func(w http.ResponseWriter, r *http.Request) {
		if err := json.NewDecoder(r.Body).Decode(&seenCreate); err != nil {
			t.Errorf("decode create body: %v", err)
		}
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{"Id":"abc123"}`))
	})
	mux.HandleFunc("/v4.0.0/libpod/containers/homelab-space-demo/start", func(w http.ResponseWriter, r *http.Request) {
		started = true
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("/v4.0.0/libpod/containers/homelab-space-demo/stop", func(w http.ResponseWriter, r *http.Request) {
		stopped = true
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("/v4.0.0/libpod/containers/homelab-space-demo", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	})
	mux.HandleFunc("/v4.0.0/libpod/containers/json", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`[{"Id":"abc123","Names":["homelab-space-demo"],"State":"running","Labels":{"homelab.spaces.managed":"true","homelab.spaces.slug":"demo","homelab.spaces.gpu":"rocm"}}]`))
	})
	mux.HandleFunc("/v4.0.0/libpod/containers/homelab-space-demo/logs", func(w http.ResponseWriter, r *http.Request) {
		msg := []byte("hello world\n")
		hdr := make([]byte, 8)
		hdr[0] = 1
		binary.BigEndian.PutUint32(hdr[4:8], uint32(len(msg)))
		_, _ = w.Write(append(hdr, msg...))
	})

	srv := &http.Server{Handler: mux}
	go srv.Serve(ln)
	defer srv.Close()

	client := NewClient(sock)
	ctx := context.Background()
	dataDir := filepath.Join(t.TempDir(), "data")
	if err := client.StartSpace(ctx, SpaceSpec{
		Slug:          "demo",
		Image:         "localhost/homelab-space-demo:latest",
		GPU:           "rocm",
		HostPort:      17800,
		ContainerPort: 7860,
		DataDir:       dataDir,
	}); err != nil {
		t.Fatalf("StartSpace failed: %v", err)
	}
	if !started || seenCreate.Name != "homelab-space-demo" {
		t.Fatalf("unexpected start state: started=%v name=%q", started, seenCreate.Name)
	}

	list, err := client.ListManaged(ctx)
	if err != nil || len(list) != 1 || list[0].Labels[SlugLabel] != "demo" {
		t.Fatalf("unexpected ListManaged result: %+v err=%v", list, err)
	}

	logs, err := client.ContainerLogs(ctx, "demo", 50)
	if err != nil || strings.TrimSpace(logs) != "hello world" {
		t.Fatalf("unexpected logs: %q err=%v", logs, err)
	}

	if err := client.StopSpace(ctx, "demo"); err != nil || !stopped {
		t.Fatalf("StopSpace failed: stopped=%v err=%v", stopped, err)
	}
}
