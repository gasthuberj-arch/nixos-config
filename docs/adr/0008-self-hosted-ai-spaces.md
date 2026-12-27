---
status: accepted
date: 2026-12-26
decision-makers: johannes
---

# ADR-0008: Self-Hosted AI Spaces on `homelab` (`spaces-gateway` + Podman)

## Context and Problem Statement

We want a self-hosted equivalent of Hugging Face Spaces on `homelab` to run interactive ML demos (Gradio, Streamlit, arbitrary Dockerfiles) behind our existing private Tailscale HTTPS + Caddy + Authelia SSO stack (`spaces.homelab.lan` and `<slug>.spaces.homelab.lan`).

`homelab` has a single AMD Radeon RX 6700 XT (12 GB VRAM, `gfx1031`) shared with Steam/Heroic/emulators/Sunshine game streaming, an impermanent root filesystem backed by NVMe ZFS (`rpool`) with an existing 50 GB ext4-on-ZVOL at `/var/lib/containers`, and a 3×4 TB SATA RAIDZ1 cold-storage pool configured to spin down when idle (`hdd-spindown.nix`).

How should we orchestrate, proxy, cache, and arbitrate GPU access for interactive AI Spaces without fighting NixOS declarativity, breaking the Sunshine Web UI, or causing gaming stutters/OOMs?

## Decision Drivers

* **Zero-rebuild iteration:** Adding, editing, cloning, or building a Space should not require `nixos-rebuild switch`.
* **Single-GPU VRAM safety:** The RX 6700 XT (12 GB) cannot reliably share VRAM between multiple models or between an AI model and a game.
* **Strict gaming priority:** Launching a game or Moonlight/Sunshine stream must preempt GPU Spaces immediately and prevent wakeups until gaming ends — without setting `services.sunshine.settings` (which makes `sunshine.conf` read-only and breaks the Sunshine Web UI).
* **Power & storage alignment:** Keep the SATA RAIDZ1 HDDs spun down for active demos and avoid snapshotting re-downloadable model weights.
* **Small, auditable NixOS surface:** Reuse stock Caddy and Authelia; avoid heavy multi-microservice platforms or unmaintained custom Caddy plugin builds.
* **YAGNI:** Defer Google Colab remote bursting until local `homelab` workflows are proven.

## Considered Options

1. **NixOS-native pure-Go `spaces-gateway` + rootful Podman** (`modules/services/spaces.nix`, `pkgs/spaces-gateway/`).
2. **Sablier + custom Caddy (`caddy.withPlugins`)**.
3. **Self-hosted PaaS (Coolify / Dokploy / Dokku)**.
4. **Full Hugging Face clone (CSGHub)**.

## Decision Outcome

Chosen option: **"NixOS-native pure-Go `spaces-gateway` + rootful Podman"**, because it is the only option that combines zero-dependency offline Nix builds (`vendorHash = null`), a single-GPU VRAM mutex, 3-layer gaming priority preemption, wake-on-request loading pages, a built-in portal UI, and `spaces clone`/`init`/`build` CLI ergonomics without replacing Caddy or introducing heavy external stacks.

### Key Architectural Choices

* **Storage & model cache:** Per-Space metadata and persistent `/data` live under `/apps/spaces/<slug>/`. Shared Hugging Face weights (`HF_HOME`) live on NVMe at `/downloads/hf-cache` (`rpool/nixos/downloads`, `com.sun:auto-snapshot=false` in `disko-config.nix`). This avoids snapshot bloat for re-downloadable weights and keeps cold-storage HDDs spun down while maintaining fast model load times. (Large archival/rarely used weights can later be parked manually under `/archive/hf-models` if NVMe space fills up.)
* **Container hardening & trust boundary:** Rootful Podman uses `/var/lib/containers`. Access to `/run/podman/podman.sock` is restricted to group `spaces` (`0660`), which is root-equivalent on `homelab` (same trust model as the `docker` group). Mitigations: `spaces-gateway` binds strictly to `127.0.0.1:7850` behind Caddy + Authelia SSO, and Space containers run with `cap_drop: ["ALL"]`, `no_new_privileges: true`, PIDs/memory limits, and loopback-only port bindings (`127.0.0.1:17800-17899`).
* **RX 6700 XT GPU profiles:**
  * `gpu: "rocm"` passes `/dev/kfd` and `/dev/dri` with `HSA_OVERRIDE_GFX_VERSION=10.3.0` (`gfx1031` -> `gfx1030`).
  * `gpu: "vulkan"` passes `/dev/dri` only (zero ROCm dependency; ideal for `llama.cpp` / `whisper.cpp` / `sd.cpp`).
  * `gpu: "none"` passes no GPU devices and runs concurrently with gaming.
* **Gaming Priority Preemption (without touching `services.sunshine.settings`):**
  1. `programs.gamemode.settings.custom` hooks call `spaces gaming lock|unlock --source gamemode`.
  2. A 3-second watchdog scans `/proc` for known gaming/emulator processes and connected sockets (`st == "01"`) on Sunshine streaming ports `47998-48010` (ignoring idle listening sockets).
  3. Manual `spaces gaming lock|unlock` and portal button, plus a `30s` cooldown after gaming ends.
* **Multi-level SSO:** Authelia's `*.homelab.lan` matches only one subdomain level, so `modules/services/authelia.nix` dynamically adds `*.spaces.homelab.lan` when Spaces is enabled.
* **YAGNI deferral:** Remote Google Colab burst bridging (`colab-bridge` / `gradio-colab`) is intentionally omitted from v1 and can be added later as an optional extension.

### Consequences

* **Good:** Zero NixOS rebuilds to iterate on Spaces; clean dark-mode portal UI; SSE (`FlushInterval: -1`) and WebSocket support; automatic idle sleep frees VRAM so `spindown-gpu` works; gaming never fights AI models for the RX 6700 XT.
* **Good:** Zero external Go module dependencies (`vendorHash = null`) and stock Caddy binary.
* **Bad:** Rootful `podman.sock` access is root-equivalent for members of the `spaces` group (`spaces-gateway` and `johannes`).
* **Bad:** Large ROCm PyTorch base images consume part of the 50 GB `/var/lib/containers` ZVOL (mitigated by weekly `virtualisation.podman.autoPrune`).

### Confirmation

* `nix build .#checks.x86_64-linux.spaces-gateway --no-link` runs `go test -v ./...` covering manifest validation, Podman Unix-socket payload contracts, gaming detector/cooldown logic, single-GPU mutex eviction, gaming preemption + 503 wake block, idle reaping with active streams, and SSE reverse proxying.
* `nix flake check --no-build --all-systems`, `nix build .#checks.x86_64-linux.pre-commit-check --no-link`, and `./scripts/check-authelia-v2.sh` validate Nix evaluation, linting, and Authelia access rules.
* Manual verification on `homelab`: launch `gradio-rocm` Space, verify VRAM allocation and idle sleep, verify second GPU Space evicts the first, and verify launching a GameMode game or Moonlight stream preempts the GPU Space within ~3 seconds.
