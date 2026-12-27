package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"
	"text/tabwriter"
	"time"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/orchestrator"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/space"
)

const (
	defaultControlSock  = "/run/spaces/control.sock"
	defaultPodmanSock   = "/run/podman/podman.sock"
	defaultDataDir      = "/apps/spaces"
	defaultTemplatesDir = "/etc/spaces/templates"
	defaultCacheDir     = "/downloads/hf-cache"
)

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(1)
	}
	cmd := os.Args[1]
	args := os.Args[2:]
	var err error
	switch cmd {
	case "list", "ls":
		err = cmdList(args)
	case "init":
		err = cmdInit(args)
	case "clone":
		err = cmdClone(args)
	case "build":
		err = cmdBuild(args)
	case "up", "start":
		err = cmdUp(args)
	case "sleep", "stop":
		err = cmdSleep(args)
	case "logs":
		err = cmdLogs(args)
	case "gaming":
		err = cmdGaming(args)
	case "cache":
		err = cmdCache(args)
	case "help", "-h", "--help":
		usage()
	default:
		err = fmt.Errorf("unknown command %q", cmd)
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "spaces: %v\n", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Print(`Usage: spaces <command> [options]

Commands:
  list                              List Spaces, states, GPU VRAM, and gaming mode
  init <slug> [flags]               Scaffold a new Space from /etc/spaces/templates
  clone <hf-url> [slug] [flags]     Clone a Hugging Face Space repository
  build <slug> [flags]              Build Space container image via Podman
  up <slug>                         Wake a Space container
  sleep <slug> | --all-gpu          Sleep a Space (or all running GPU Spaces)
  logs <slug> [--tail N]            Show Space container logs
  gaming lock|unlock|status         Manage gaming priority GPU lock
  cache status|prune                Inspect or clear the shared HF cache
`)
}

func controlClient(sock string) *http.Client {
	d := &net.Dialer{Timeout: 5 * time.Second}
	return &http.Client{
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return d.DialContext(ctx, "unix", sock)
			},
		},
		Timeout: 30 * time.Second,
	}
}

func controlReq(sock, method, path string, out any) (int, error) {
	c := controlClient(sock)
	req, err := http.NewRequest(method, "http://d"+path, nil)
	if err != nil {
		return 0, err
	}
	resp, err := c.Do(req)
	if err != nil {
		return 0, fmt.Errorf("connect to %s: %w (is spaces-gateway running?)", sock, err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 2<<20))
	if err != nil {
		return resp.StatusCode, err
	}
	if out != nil && len(body) > 0 {
		if err := json.Unmarshal(body, out); err != nil {
			return resp.StatusCode, fmt.Errorf("decode response: %w", err)
		}
	}
	if resp.StatusCode >= 400 && resp.StatusCode != http.StatusServiceUnavailable {
		return resp.StatusCode, fmt.Errorf("request %s %s failed (%d): %s", method, path, resp.StatusCode, strings.TrimSpace(string(body)))
	}
	return resp.StatusCode, nil
}

type statusPayload struct {
	Spaces      []orchestrator.SpaceStatus `json:"spaces"`
	GPU         gaming.GPUTelemetry        `json:"gpu"`
	Gaming      gaming.Status              `json:"gaming"`
	ApexHost    string                     `json:"apex_host"`
	CacheDir    string                     `json:"cache_dir"`
	CacheSizeMB int64                      `json:"cache_size_mb"`
}

func cmdList(args []string) error {
	fs := flag.NewFlagSet("list", flag.ExitOnError)
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	asJSON := fs.Bool("json", false, "Print raw JSON")
	_ = fs.Parse(args)

	var st statusPayload
	if _, err := controlReq(*sock, http.MethodGet, "/v1/status", &st); err != nil {
		return err
	}
	if *asJSON {
		enc := json.NewEncoder(os.Stdout)
		enc.SetIndent("", "  ")
		return enc.Encode(st)
	}

	if st.GPU.Available {
		fmt.Printf("GPU: %s  VRAM: %d/%d MB  Busy: %d%%  Power: %.1f W  DPM: %s\n",
			st.GPU.Card, st.GPU.VRAMUsedMB, st.GPU.VRAMTotalMB, st.GPU.GPUBusyPct, st.GPU.PowerWatts, st.GPU.DPMLevel)
	}
	if st.Gaming.Active {
		fmt.Printf("Gaming: ACTIVE (%s)\n", st.Gaming.Reason)
	} else {
		fmt.Println("Gaming: inactive (GPU available)")
	}
	fmt.Printf("HF Cache: %s (%.2f GB)\n\n", st.CacheDir, float64(st.CacheSizeMB)/1024.0)

	tw := tabwriter.NewWriter(os.Stdout, 0, 2, 2, ' ', 0)
	fmt.Fprintln(tw, "SLUG\tSDK\tGPU\tSTATE\tURL\tINFO")
	for _, sp := range st.Spaces {
		info := sp.Message
		if sp.State == orchestrator.StateRunning {
			info = fmt.Sprintf("sleep in %ds (streams: %d)", sp.IdleRemainingSec, sp.ActiveStreams)
		} else if sp.Error != "" {
			info = sp.Error
		}
		fmt.Fprintf(tw, "%s\t%s\t%s\t%s\thttps://%s.%s\t%s\n",
			sp.Slug, sp.SDK, sp.GPU, sp.State, sp.Slug, st.ApexHost, info)
	}
	return tw.Flush()
}

func cmdInit(args []string) error {
	fs := flag.NewFlagSet("init", flag.ExitOnError)
	tmpl := fs.String("template", "gradio-rocm", "Template name under /etc/spaces/templates (e.g. gradio-rocm, gradio-vulkan, streamlit-cpu, llm-loop-lab, image-edit-studio, video-gen-studio)")
	dataDir := fs.String("data-dir", defaultDataDir, "Spaces data directory")
	templatesDir := fs.String("templates-dir", defaultTemplatesDir, "Templates directory")
	_ = fs.Parse(args)
	if fs.NArg() != 1 {
		return fmt.Errorf("usage: spaces init <slug> [--template <name>] (available under %s)", *templatesDir)
	}
	slug := fs.Arg(0)
	if err := space.ValidateSlug(slug); err != nil {
		return err
	}
	src := filepath.Join(*templatesDir, *tmpl)
	if info, err := os.Stat(src); err != nil || !info.IsDir() {
		var avail []string
		if entries, readErr := os.ReadDir(*templatesDir); readErr == nil {
			for _, e := range entries {
				if e.IsDir() {
					avail = append(avail, e.Name())
				}
			}
		}
		if len(avail) > 0 {
			return fmt.Errorf("template %q not found in %s (available: %s)", *tmpl, *templatesDir, strings.Join(avail, ", "))
		}
		return fmt.Errorf("template %q not found in %s", *tmpl, *templatesDir)
	}
	dst := filepath.Join(*dataDir, slug)
	if _, err := os.Stat(dst); err == nil {
		return fmt.Errorf("space directory %s already exists", dst)
	}
	if err := copyDir(src, dst); err != nil {
		return err
	}
	if err := ensureSharedDataDir(filepath.Join(dst, "data")); err != nil {
		return err
	}
	// Replace template slug placeholder in space.json and smoke.sh if present.
	for _, rel := range []struct {
		name string
		mode os.FileMode
	}{
		{name: "space.json", mode: 0o644},
		{name: "smoke.sh", mode: 0o755},
	} {
		p := filepath.Join(dst, rel.name)
		if raw, err := os.ReadFile(p); err == nil {
			updated := strings.ReplaceAll(string(raw), "__SLUG__", slug)
			_ = os.WriteFile(p, []byte(updated), rel.mode)
		}
	}
	fmt.Printf("Created %s from template %s.\nNext: spaces build %s\n", dst, *tmpl, slug)
	return nil
}

func cmdClone(args []string) error {
	fset := flag.NewFlagSet("clone", flag.ExitOnError)
	gpu := fset.String("gpu", "none", "GPU mode (none, rocm, vulkan)")
	dataDir := fset.String("data-dir", defaultDataDir, "Spaces data directory")
	_ = fset.Parse(args)
	if fset.NArg() < 1 || fset.NArg() > 2 {
		return fmt.Errorf("usage: spaces clone <hf-space-url> [slug] [--gpu none|rocm|vulkan]")
	}
	repoURL := fset.Arg(0)
	var slug string
	if fset.NArg() == 2 {
		slug = fset.Arg(1)
	} else {
		trimmed := strings.TrimSuffix(strings.TrimSuffix(repoURL, "/"), ".git")
		base := filepath.Base(trimmed)
		slug = strings.ToLower(strings.ReplaceAll(base, "_", "-"))
	}
	if err := space.ValidateSlug(slug); err != nil {
		return fmt.Errorf("derived slug invalid (%w); pass an explicit slug", err)
	}
	dst := filepath.Join(*dataDir, slug)
	if _, err := os.Stat(dst); err == nil {
		return fmt.Errorf("destination %s already exists", dst)
	}
	cmd := exec.Command("git", "clone", "--depth", "1", repoURL, dst)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("git clone failed: %w", err)
	}

	fm, _ := space.ParseREADMEFrontmatter(filepath.Join(dst, "README.md"))
	sdk := fm.SDK
	if sdk != "gradio" && sdk != "streamlit" && sdk != "docker" {
		if _, err := os.Stat(filepath.Join(dst, "Dockerfile")); err == nil {
			sdk = "docker"
		} else {
			sdk = "gradio"
		}
	}
	port := fm.AppPort
	if port == 0 {
		if sdk == "streamlit" {
			port = 8501
		} else {
			port = 7860
		}
	}
	title := fm.Title
	if title == "" {
		title = slug
	}

	// Generate a Dockerfile if the cloned Space does not already provide one.
	dfPath := filepath.Join(dst, "Dockerfile")
	if _, err := os.Stat(dfPath); err != nil {
		pyVer := fm.PythonVersion
		if pyVer == "" {
			pyVer = "3.11"
		}
		appFile := fm.AppFile
		if appFile == "" {
			appFile = "app.py"
		}
		var runCmd string
		if sdk == "streamlit" {
			runCmd = fmt.Sprintf(`["streamlit", "run", %q, "--server.address=0.0.0.0", "--server.port=%d", "--server.headless=true"]`, appFile, port)
		} else {
			runCmd = fmt.Sprintf(`["python", %q]`, appFile)
		}
		df := fmt.Sprintf(`FROM python:%s-slim
WORKDIR /app
COPY . /app
RUN if [ -f requirements.txt ]; then pip install --no-cache-dir -r requirements.txt; fi
EXPOSE %d
CMD %s
`, pyVer, port, runCmd)
		if err := os.WriteFile(dfPath, []byte(df), 0o644); err != nil {
			return err
		}
		fmt.Printf("Generated %s (sdk=%s, port=%d)\n", dfPath, sdk, port)
	}

	mountCache := true
	mf := space.Manifest{
		Title:        title,
		Description:  "Cloned from " + repoURL,
		SDK:          sdk,
		Port:         port,
		GPU:          *gpu,
		IdleTimeout:  "15m",
		MountHFCache: &mountCache,
	}
	raw, _ := json.MarshalIndent(mf, "", "  ")
	if err := os.WriteFile(filepath.Join(dst, "space.json"), append(raw, '\n'), 0o644); err != nil {
		return err
	}
	_ = ensureSharedDataDir(filepath.Join(dst, "data"))
	fmt.Printf("Cloned into %s.\nReview Dockerfile & space.json, then run: spaces build %s\n", dst, slug)
	return nil
}

func cmdBuild(args []string) error {
	fs := flag.NewFlagSet("build", flag.ExitOnError)
	dataDir := fs.String("data-dir", defaultDataDir, "Spaces data directory")
	podmanSock := fs.String("podman-sock", defaultPodmanSock, "Podman socket path")
	_ = fs.Parse(args)
	if fs.NArg() != 1 {
		return fmt.Errorf("usage: spaces build <slug>")
	}
	slug := fs.Arg(0)
	if err := space.ValidateSlug(slug); err != nil {
		return err
	}
	dir := filepath.Join(*dataDir, slug)
	tag := space.DefaultImagePrefix + slug + ":latest"
	cmd := exec.Command("podman", "--remote", "--url", "unix://"+*podmanSock, "build", "-t", tag, dir)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	cmd.Stdin = os.Stdin
	return cmd.Run()
}

func cmdUp(args []string) error {
	fs := flag.NewFlagSet("up", flag.ExitOnError)
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	_ = fs.Parse(args)
	if fs.NArg() != 1 {
		return fmt.Errorf("usage: spaces up <slug>")
	}
	slug := fs.Arg(0)
	if err := space.ValidateSlug(slug); err != nil {
		return err
	}
	var out map[string]any
	code, err := controlReq(*sock, http.MethodPost, "/v1/spaces/"+slug+"/start", &out)
	if code == http.StatusServiceUnavailable {
		return fmt.Errorf("GPU reserved for gaming; try again after gaming finishes")
	}
	if err != nil {
		return err
	}
	fmt.Printf("Space %s: %v (%v)\n", slug, out["state"], out["message"])
	return nil
}

func cmdSleep(args []string) error {
	fs := flag.NewFlagSet("sleep", flag.ExitOnError)
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	allGPU := fs.Bool("all-gpu", false, "Sleep all running local GPU Spaces")
	_ = fs.Parse(args)
	if *allGPU {
		var out map[string]int
		if _, err := controlReq(*sock, http.MethodPost, "/v1/sleep-all-gpu", &out); err != nil {
			return err
		}
		fmt.Printf("Stopped %d GPU Space(s).\n", out["stopped"])
		return nil
	}
	if fs.NArg() != 1 {
		return fmt.Errorf("usage: spaces sleep <slug> | --all-gpu")
	}
	slug := fs.Arg(0)
	if err := space.ValidateSlug(slug); err != nil {
		return err
	}
	var out orchestrator.SpaceStatus
	if _, err := controlReq(*sock, http.MethodPost, "/v1/spaces/"+slug+"/sleep", &out); err != nil {
		return err
	}
	fmt.Printf("Space %s: %s\n", slug, out.State)
	return nil
}

func cmdLogs(args []string) error {
	fs := flag.NewFlagSet("logs", flag.ExitOnError)
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	tail := fs.Int("tail", 200, "Number of lines to show")
	_ = fs.Parse(args)
	if fs.NArg() != 1 {
		return fmt.Errorf("usage: spaces logs <slug> [--tail N]")
	}
	slug := fs.Arg(0)
	if err := space.ValidateSlug(slug); err != nil {
		return err
	}
	var out struct {
		Logs string `json:"logs"`
	}
	if _, err := controlReq(*sock, http.MethodGet, fmt.Sprintf("/v1/spaces/%s/logs?tail=%d", slug, *tail), &out); err != nil {
		return err
	}
	fmt.Print(out.Logs)
	return nil
}

func cmdGaming(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("usage: spaces gaming lock|unlock|status [--source NAME]")
	}
	action := args[0]
	fs := flag.NewFlagSet("gaming", flag.ExitOnError)
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	source := fs.String("source", "manual", "Lock source (manual, gamemode, sunshine)")
	_ = fs.Parse(args[1:])

	switch action {
	case "lock":
		var out map[string]any
		if _, err := controlReq(*sock, http.MethodPost, "/v1/gaming/lock?source="+url.QueryEscape(*source), &out); err != nil {
			return err
		}
		fmt.Printf("Gaming lock acquired (source=%s, preempted=%v)\n", *source, out["stopped_gpu_spaces"])
		return nil
	case "unlock":
		var out map[string]any
		if _, err := controlReq(*sock, http.MethodPost, "/v1/gaming/unlock?source="+url.QueryEscape(*source), &out); err != nil {
			return err
		}
		fmt.Printf("Gaming lock released (source=%s)\n", *source)
		return nil
	case "status":
		var st statusPayload
		if _, err := controlReq(*sock, http.MethodGet, "/v1/status", &st); err != nil {
			return err
		}
		enc := json.NewEncoder(os.Stdout)
		enc.SetIndent("", "  ")
		return enc.Encode(st.Gaming)
	default:
		return fmt.Errorf("unknown gaming action %q", action)
	}
}

func cmdCache(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("usage: spaces cache status|prune [--dir PATH]")
	}
	action := args[0]
	fset := flag.NewFlagSet("cache", flag.ExitOnError)
	dir := fset.String("dir", defaultCacheDir, "Shared Hugging Face cache directory")
	_ = fset.Parse(args[1:])

	switch action {
	case "status":
		var total int64
		_ = filepath.WalkDir(*dir, func(_ string, d fs.DirEntry, err error) error {
			if err == nil && !d.IsDir() {
				if info, err := d.Info(); err == nil {
					total += info.Size()
				}
			}
			return nil
		})
		fmt.Printf("Cache dir: %s\nSize: %.2f GB (%d MB)\n", *dir, float64(total)/(1024*1024*1024), total/(1024*1024))
		return nil
	case "prune":
		entries, err := os.ReadDir(*dir)
		if err != nil {
			return err
		}
		for _, e := range entries {
			if err := os.RemoveAll(filepath.Join(*dir, e.Name())); err != nil {
				return err
			}
		}
		fmt.Printf("Cleared %d item(s) from %s\n", len(entries), *dir)
		return nil
	default:
		return fmt.Errorf("unknown cache action %q", action)
	}
}

// ensureSharedDataDir creates dir with setgid group-writable mode (2775) and
// assigns group "spaces" when available so capability-dropped containers and
// host members of the spaces group can both read and write /data.
func ensureSharedDataDir(dir string) error {
	if err := os.MkdirAll(dir, 0o2775); err != nil {
		return err
	}
	if err := os.Chmod(dir, 0o2775); err != nil {
		return err
	}
	if g, err := user.LookupGroup("spaces"); err == nil {
		if gid, convErr := strconv.Atoi(g.Gid); convErr == nil {
			_ = os.Chown(dir, -1, gid)
		}
	}
	return nil
}

func copyDir(src, dst string) error {
	return filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		mode := os.FileMode(0o644)
		if info, err := d.Info(); err == nil && info.Mode()&0o111 != 0 {
			mode = 0o755
		}
		return os.WriteFile(target, data, mode)
	})
}
