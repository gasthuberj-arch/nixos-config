package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"
	"text/tabwriter"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/control"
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

type cli struct {
	clientFactory func(sock string) control.Client
	stdout        io.Writer
	stderr        io.Writer
}

func main() {
	c := &cli{
		clientFactory: func(sock string) control.Client {
			return control.NewUnixClient(sock)
		},
		stdout: os.Stdout,
		stderr: os.Stderr,
	}
	if err := c.run(os.Args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "spaces: %v\n", err)
		os.Exit(1)
	}
}

func run(args []string, client control.Client, stdout, stderr io.Writer) error {
	c := &cli{
		clientFactory: func(string) control.Client { return client },
		stdout:        stdout,
		stderr:        stderr,
	}
	return c.run(args)
}

func (c *cli) run(args []string) error {
	if len(args) < 1 {
		c.usage()
		return errors.New("missing command")
	}
	cmd := args[0]
	rest := args[1:]
	switch cmd {
	case "list", "ls":
		return c.cmdList(rest)
	case "init":
		return c.cmdInit(rest)
	case "clone":
		return c.cmdClone(rest)
	case "build":
		return c.cmdBuild(rest)
	case "up", "start":
		return c.cmdUp(rest)
	case "sleep", "stop":
		return c.cmdSleep(rest)
	case "logs":
		return c.cmdLogs(rest)
	case "gaming":
		return c.cmdGaming(rest)
	case "cache":
		return c.cmdCache(rest)
	case "help", "-h", "--help":
		c.usage()
		return nil
	default:
		return fmt.Errorf("unknown command %q", cmd)
	}
}

func (c *cli) newFlagSet(name string) *flag.FlagSet {
	fs := flag.NewFlagSet(name, flag.ContinueOnError)
	fs.SetOutput(c.stderr)
	return fs
}

func (c *cli) usage() {
	fmt.Fprint(c.stdout, `Usage: spaces <command> [options]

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

func (c *cli) cmdList(args []string) error {
	fs := c.newFlagSet("list")
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	asJSON := fs.Bool("json", false, "Print raw JSON")
	if err := fs.Parse(args); err != nil {
		return err
	}

	st, err := c.clientFactory(*sock).Status(context.Background())
	if err != nil {
		return err
	}
	if *asJSON {
		enc := json.NewEncoder(c.stdout)
		enc.SetIndent("", "  ")
		return enc.Encode(st)
	}

	if st.GPU.Available {
		fmt.Fprintf(c.stdout, "GPU: %s  VRAM: %d/%d MB  Busy: %d%%  Power: %.1f W  DPM: %s\n",
			st.GPU.Card, st.GPU.VRAMUsedMB, st.GPU.VRAMTotalMB, st.GPU.GPUBusyPct, st.GPU.PowerWatts, st.GPU.DPMLevel)
	}
	if st.Gaming.Active {
		fmt.Fprintf(c.stdout, "Gaming: ACTIVE (%s)\n", st.Gaming.Reason)
	} else {
		fmt.Fprintln(c.stdout, "Gaming: inactive (GPU available)")
	}
	fmt.Fprintf(c.stdout, "HF Cache: %s (%.2f GB)\n\n", st.CacheDir, float64(st.CacheSizeMB)/1024.0)

	tw := tabwriter.NewWriter(c.stdout, 0, 2, 2, ' ', 0)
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

func (c *cli) cmdInit(args []string) error {
	fs := c.newFlagSet("init")
	tmpl := fs.String("template", "gradio-rocm", "Template name under /etc/spaces/templates (e.g. gradio-rocm, gradio-vulkan, streamlit-cpu, llm-loop-lab, image-edit-studio, video-gen-studio)")
	dataDir := fs.String("data-dir", defaultDataDir, "Spaces data directory")
	templatesDir := fs.String("templates-dir", defaultTemplatesDir, "Templates directory")
	if err := fs.Parse(args); err != nil {
		return err
	}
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
	fmt.Fprintf(c.stdout, "Created %s from template %s.\nNext: spaces build %s\n", dst, *tmpl, slug)
	return nil
}

func (c *cli) cmdClone(args []string) error {
	fset := c.newFlagSet("clone")
	gpu := fset.String("gpu", "none", "GPU mode (none, rocm, vulkan)")
	dataDir := fset.String("data-dir", defaultDataDir, "Spaces data directory")
	if err := fset.Parse(args); err != nil {
		return err
	}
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
	cmd.Stdout = c.stdout
	cmd.Stderr = c.stderr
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
		fmt.Fprintf(c.stdout, "Generated %s (sdk=%s, port=%d)\n", dfPath, sdk, port)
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
	fmt.Fprintf(c.stdout, "Cloned into %s.\nReview Dockerfile & space.json, then run: spaces build %s\n", dst, slug)
	return nil
}

func (c *cli) cmdBuild(args []string) error {
	fs := c.newFlagSet("build")
	dataDir := fs.String("data-dir", defaultDataDir, "Spaces data directory")
	podmanSock := fs.String("podman-sock", defaultPodmanSock, "Podman socket path")
	if err := fs.Parse(args); err != nil {
		return err
	}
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
	cmd.Stdout = c.stdout
	cmd.Stderr = c.stderr
	cmd.Stdin = os.Stdin
	return cmd.Run()
}

func (c *cli) cmdUp(args []string) error {
	fs := c.newFlagSet("up")
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if fs.NArg() != 1 {
		return fmt.Errorf("usage: spaces up <slug>")
	}
	slug := fs.Arg(0)
	if err := space.ValidateSlug(slug); err != nil {
		return err
	}
	out, err := c.clientFactory(*sock).Start(context.Background(), slug)
	var conflict *control.StartConflictError
	if errors.As(err, &conflict) {
		return fmt.Errorf("GPU reserved for gaming; try again after gaming finishes")
	}
	if err != nil {
		return err
	}
	fmt.Fprintf(c.stdout, "Space %s: %s (%s)\n", slug, out.State, out.Message)
	return nil
}

func (c *cli) cmdSleep(args []string) error {
	fs := c.newFlagSet("sleep")
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	allGPU := fs.Bool("all-gpu", false, "Sleep all running local GPU Spaces")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *allGPU {
		out, err := c.clientFactory(*sock).SleepAllGPU(context.Background())
		if err != nil {
			return err
		}
		fmt.Fprintf(c.stdout, "Stopped %d GPU Space(s).\n", out.Stopped)
		return nil
	}
	if fs.NArg() != 1 {
		return fmt.Errorf("usage: spaces sleep <slug> | --all-gpu")
	}
	slug := fs.Arg(0)
	if err := space.ValidateSlug(slug); err != nil {
		return err
	}
	out, err := c.clientFactory(*sock).Sleep(context.Background(), slug)
	if err != nil {
		return err
	}
	fmt.Fprintf(c.stdout, "Space %s: %s\n", slug, out.State)
	return nil
}

func (c *cli) cmdLogs(args []string) error {
	fs := c.newFlagSet("logs")
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	tail := fs.Int("tail", 200, "Number of lines to show")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if fs.NArg() != 1 {
		return fmt.Errorf("usage: spaces logs <slug> [--tail N]")
	}
	slug := fs.Arg(0)
	if err := space.ValidateSlug(slug); err != nil {
		return err
	}
	out, err := c.clientFactory(*sock).Logs(context.Background(), slug, *tail)
	if err != nil {
		return err
	}
	fmt.Fprint(c.stdout, out.Logs)
	return nil
}

func (c *cli) cmdGaming(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("usage: spaces gaming lock|unlock|status [--source NAME]")
	}
	action := args[0]
	fs := c.newFlagSet("gaming")
	sock := fs.String("control-sock", defaultControlSock, "Control socket path")
	source := fs.String("source", "manual", "Lock source (manual, gamemode, sunshine)")
	if err := fs.Parse(args[1:]); err != nil {
		return err
	}

	client := c.clientFactory(*sock)
	switch action {
	case "lock":
		out, err := client.GamingLock(context.Background(), *source)
		if err != nil {
			return err
		}
		fmt.Fprintf(c.stdout, "Gaming lock acquired (source=%s, preempted=%d)\n", *source, out.StoppedGPUSpaces)
		return nil
	case "unlock":
		if _, err := client.GamingUnlock(context.Background(), *source); err != nil {
			return err
		}
		fmt.Fprintf(c.stdout, "Gaming lock released (source=%s)\n", *source)
		return nil
	case "status":
		st, err := client.Status(context.Background())
		if err != nil {
			return err
		}
		enc := json.NewEncoder(c.stdout)
		enc.SetIndent("", "  ")
		return enc.Encode(st.Gaming)
	default:
		return fmt.Errorf("unknown gaming action %q", action)
	}
}

func (c *cli) cmdCache(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("usage: spaces cache status|prune [--dir PATH]")
	}
	action := args[0]
	fset := c.newFlagSet("cache")
	dir := fset.String("dir", defaultCacheDir, "Shared Hugging Face cache directory")
	if err := fset.Parse(args[1:]); err != nil {
		return err
	}

	switch action {
	case "status":
		stats := control.InspectCache(*dir)
		if !stats.Exists {
			fmt.Fprintf(c.stdout, "Cache dir: %s (does not exist)\n", *dir)
			return nil
		}
		fmt.Fprintf(c.stdout, "Cache dir: %s\nSize: %.2f GB (%d MB)\n", *dir, float64(stats.Bytes)/(1024*1024*1024), stats.SizeMB)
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
		fmt.Fprintf(c.stdout, "Cleared %d item(s) from %s\n", len(entries), *dir)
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
