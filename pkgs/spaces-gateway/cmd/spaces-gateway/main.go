package main

import (
	"context"
	"flag"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/orchestrator"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/podman"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/proxy"
)

func main() {
	var (
		listen          = flag.String("listen", "127.0.0.1:7850", "HTTP listen address")
		controlSock     = flag.String("control-sock", "/run/spaces/control.sock", "Unix control socket path")
		podmanSock      = flag.String("podman-sock", "/run/podman/podman.sock", "Podman Unix socket path")
		domain          = flag.String("domain", "homelab.lan", "Base homelab domain")
		subdomain       = flag.String("subdomain", "spaces", "Spaces portal subdomain")
		dataDir         = flag.String("data-dir", "/apps/spaces", "Directory containing Space manifests")
		modelCacheDir   = flag.String("model-cache-dir", "/downloads/hf-cache", "Shared Hugging Face cache directory")
		idleTimeout     = flag.Duration("idle-timeout", 15*time.Minute, "Default Space idle timeout")
		gamingPriority  = flag.Bool("gaming-priority", true, "Preempt GPU Spaces when gaming is active")
		gamingCooldown  = flag.Duration("gaming-cooldown", 30*time.Second, "Cooldown before GPU Spaces can wake after gaming ends")
		rocmGfxOverride = flag.String("rocm-gfx-override", "10.3.0", "HSA_OVERRIDE_GFX_VERSION value for ROCm Spaces")
	)
	flag.Parse()

	rt := podman.NewClient(*podmanSock)
	clock := time.Now
	guard := gaming.NewGuardWithClock(gaming.NewProcDetector(), *gamingCooldown, clock)
	mgr := orchestrator.NewManager(orchestrator.Config{
		DataDir:         *dataDir,
		ModelCacheDir:   *modelCacheDir,
		DefaultIdle:     *idleTimeout,
		ROCMGfxOverride: *rocmGfxOverride,
		GamingPriority:  *gamingPriority,
		Clock:           clock,
	}, rt, guard)

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	// Clean up orphaned containers from any previous unclean exit.
	reconcileCtx, cancelReconcile := context.WithTimeout(ctx, 20*time.Second)
	if err := mgr.ReconcileOrphans(reconcileCtx); err != nil {
		slog.Warn("orphan reconciliation skipped", "err", err)
	}
	cancelReconcile()
	if err := mgr.Reload(); err != nil {
		slog.Warn("initial space discovery failed", "err", err)
	}

	srv := proxy.NewServer(proxy.ServerConfig{
		Domain:        *domain,
		Subdomain:     *subdomain,
		ModelCacheDir: *modelCacheDir,
	}, mgr)

	// Control Unix socket for `spaces` CLI, GameMode hooks, and gpu-power.nix.
	if err := os.MkdirAll(filepath.Dir(*controlSock), 0o750); err != nil {
		slog.Error("create control socket dir", "err", err)
		os.Exit(1)
	}
	_ = os.Remove(*controlSock)
	ctrlLn, err := net.Listen("unix", *controlSock)
	if err != nil {
		slog.Error("listen control socket", "path", *controlSock, "err", err)
		os.Exit(1)
	}
	if err := os.Chmod(*controlSock, 0o660); err != nil {
		slog.Warn("chmod control socket", "path", *controlSock, "err", err)
	}
	ctrlHTTP := &http.Server{Handler: srv.ControlHandler()}
	go func() {
		if err := ctrlHTTP.Serve(ctrlLn); err != nil && err != http.ErrServerClosed {
			slog.Error("control socket server error", "err", err)
		}
	}()

	httpSrv := &http.Server{
		Addr:              *listen,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 15 * time.Second,
	}
	go func() {
		slog.Info("spaces-gateway listening", "addr", *listen, "control_sock", *controlSock, "domain", *subdomain+"."+*domain)
		if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			slog.Error("http server error", "err", err)
			os.Exit(1)
		}
	}()

	go mgr.RunLoops(ctx)

	<-ctx.Done()
	slog.Info("shutting down spaces-gateway")

	shutdownCtx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	_ = httpSrv.Shutdown(shutdownCtx)
	_ = ctrlHTTP.Shutdown(shutdownCtx)
	mgr.Shutdown(shutdownCtx)
	_ = os.Remove(*controlSock)
}
