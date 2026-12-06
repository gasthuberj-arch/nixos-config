# Implementation Plan: Zero-Persistence Edge Video Anonymizer (`edge-anonymizer`)

> **Status:** Verified & design-settled via `grill-me` against live `orin-nx` (`johannes@192.168.178.72`) and `nixos-config` (`nixpkgs` 26.05 + `jetpack-nixos`).

---

## 1. Scope & Non-Negotiable Invariants

Build a Rust-based real-time video anonymization and 17-keypoint kinematic telemetry pipeline targeting **NVIDIA Jetson Orin NX 16GB (`Orin NX 16GB for DSBOARD-ORNX-LAN`, `p3767_0000`, `jetpack-nixos` JetPack 6 / L4T `R36.5.2`, NixOS 26.05)**, with foundational architecture building, unit-testing, and end-to-end execution on the x86_64 dev laptop (`personal-laptop`). `homelab` stays untouched in v1.

**Compliance Bar:** Portfolio / mock Betriebsrat audit reference prototype (AGPL-3.0 YOLOv8n weights are acceptable; `ollama` and persistent `/var/log/journal` remain enabled on `orin-nx` by default, with an optional `volatileJournal = false` module toggle for whole-disk `iostat == 0` audit runs).

**Hard Invariants (Must Hold Under Audit):**

* **Zero Disk Persistence:** Raw, unanonymized camera frames never touch non-volatile storage (NVMe SSD). Swap is forced empty (`swapDevices = lib.mkForce [];`), core dumps are disabled (`systemd.coredump.enable = false`, `kernel.core_pattern = "|/bin/false"`, `fs.suid_dumpable = 0`, `vm.swappiness = 0`), all volatile scratch/TensorRT engine cache state lives in a 2 GB `tmpfs` (`/mnt/ramdisk`, `noatime,nosuid,nodev,noexec,size=2048M`), and the systemd unit builds on `mkHardenedService` (`modules/core/hardening.nix`) with `ProtectSystem = "strict"`, `/mnt/ramdisk` as the sole writable path, `LimitCORE = 0`, and explicit `DeviceAllow=` entries (`char-nvhost rw`, `char-nvidia-frontend rw`, `char-drm rw`, `char-video4linux rw`, `/dev/nvmap rw`, `/dev/v4l2-nvenc rw`, `/dev/v4l2-nvdec rw` — note that systemd does **not** support `/dev/nvhost-*` globs).
* **Strict Fail-Closed & Full-Chain RAM Wipe (DSGVO Art. 4 / Erwägungsgrund 26):**
  * **Fail-closed:** On inference error or timeout (`> 33 ms`), drop the frame completely — zero unmasked pass-through.
  * **In-place anonymization:** Every detected human mask (dilated to remove hair/clothing edge bleed) is overwritten in-place in volatile RAM with a flat neutral color `(128, 128, 128)`.
  * **Full-chain RAM wipe:** Overwrite the GStreamer `GstBuffer` in-place via `map_writable` before dropping `GstSample`, wrap both `RawFrame` and the resized `640x640` `f32` inference tensor in `Zeroizing` (`zeroize` crate), call `cudaMemsetAsync(0)` on the GPU `nvmap` input buffer immediately after inference completes, and explicitly drop `RawFrame` before emitting anonymized frames to RTSP or telemetry to MQTT.
* **No Behavioral Profiling (§ 87 Abs. 1 Nr. 6 BetrVG):** Ephemeral per-frame indices (`subject_index: 0..N`) only — no cross-frame re-identification (no DeepSORT/ByteTrack/face embeddings).
* **Hardware Reality (NVENC Present & Logitech C925e Capture Constraints):**
  * Orin NX 16GB (`p3767_0000`) **has hardware NVENC/NVDEC/NVJPG** (`nvenc@154c0000: okay`, `nvdec@15480000: okay`, `/dev/v4l2-nvenc`, `/dev/v4l2-nvdec`). Video streaming uses on-demand hardware NVENC (`nvv4l2h264enc` via `nvidia-jetpack6.l4t-gstreamer` + `l4t-multimedia` + `nvvidconv`) on Orin NX via `GstRtspServer` (`shared = true`, 0% encoding effort when no RTSP client is connected), with `x264enc` on `x86_64-linux` and as runtime `--encoder auto|nvenc|x264` fallback.
  * The attached USB camera on `orin-nx` is a **Logitech Webcam C925e** (`046d:085b`, `/dev/v4l/by-id/usb-046d_Logitech_Webcam_C925e_AEA6BB7F-video-index0` -> `/dev/video0`). Because uncompressed `YUYV` at `1920x1080` is capped at `5.0 fps`, capture negotiates **`1920x1080@30fps` `MJPG`** (`image/jpeg`) and decodes via hardware `nvv4l2decoder mjpeg=1` (with `jpegdec` fallback), alongside `--source synthetic` (`videotestsrc` / RAM clip).
* **Latency & Throughput Target:** End-to-end `< 35 ms` at `>= 30 FPS` (`1080p30` MJPG input, `640x640` FP16 TensorRT sequential inference on one CUDA stream, `30 Hz` MQTT JSON telemetry).

---

## 2. Verified Hardware & Repo Reality

Empirical checks on `johannes@192.168.178.72` and pinned flake inputs revealed these key facts that shape the implementation:

* **Target Board (`orin-nx`):** `Orin NX 16GB for DSBOARD-ORNX-LAN` (8x Cortex-A78AE, 15 GiB RAM, 0 B swap, `476.9G` NVMe, L4T `R36.5.2`, `systemd 260.5`, GStreamer `1.26.11` in `nixpkgs` 26.05). Note `hosts/orin-nx/configuration.nix` currently sets `carrierBoard = "devkit"` and `nvargus-daemon` disabled; USB UVC capture (`v4l2src`) avoids carrier-board CSI DTB/ISP changes.
* **Power Mode:** `orin-nx` currently runs in **`15W` mode (profile 2)** (cores 0–3 capped at `1420 MHz`), because `jetson-performance-mode` in `hosts/orin-nx/configuration.nix` only sets CPU/GPU scaling governors. Use `jetpack-nixos`'s native `services.nvpmodel.profileNumber = 0` (MAXN) + `jetson_clocks`.
* **ONNX Runtime vs. Direct TensorRT:** Pinned `nixpkgs` 26.05 ships `onnxruntime` `1.24.4` with **no TensorRT EP**, and `nixpkgs-unstable` (`1.27.1`) builds CUDA/TensorRT ORT from source (heavy, uncached `big-parallel` C++/NVCC build). By contrast, `nvidia-jetpack6.cudaPackages.tensorrt` (`10.7.0.23`), `cuda_cudart` (`12.6.77`), and `l4t-gstreamer` evaluate cleanly **without** setting global `nixpkgs.config.cudaSupport = true` (keeping `ollama` / `llama-cpp` untouched). `cuda12.6-tensorrt-10.7.0.23` requires `permittedInsecurePackages = [ "cuda12.6-tensorrt-10.7.0.23" ]` (`CVE-2026-24188`).
* **Repo Conventions & Existing Bugs:**
  * Host entry points use `hosts/<host>/configuration.nix` (not `default.nix`), service options live under `homelab.services.*` using `mkHardenedService` (`modules/core/hardening.nix`), ADRs are numbered sequentially (`docs/adr/0007-*`), and learning records follow `learning-records/0004-*`.
  * `tailcat` does not exist in `nixpkgs` or this repo, and `tailscale` on `orin-nx` is currently `Logged out`.
  * `flake.nix` passes x86_64 `pkgs-unstable` into `orin-nx`'s `specialArgs`, and `deploy.sh` maps `orin) DEFAULT_IP="orin.lan"` rather than `orin-nx` (`192.168.178.72`). Both must be fixed.

---

## 3. Repository Placement & Architecture

```text
nixos-config/
├── flake.nix                                    # Fix aarch64 pkgs-unstable for orin-nx; expose packages.edge-anonymizer
├── deploy.sh                                    # Map `orin-nx` -> default IP `192.168.178.72`
├── scripts/
│   └── export-yolo-onnx.sh                      # Reproducible export: official Ultralytics .pt -> static 1x3x640x640 opset 17 ONNX
├── pkgs/edge-anonymizer/
│   ├── default.nix                              # buildRustPackage: `ort-cpu` (x86_64) vs `tensorrt` + `l4t-gstreamer` (orin-nx)
│   ├── Cargo.toml                               # Features: `ort-cpu`, `tensorrt`
│   ├── Cargo.lock
│   ├── cpp/
│   │   └── trt_shim.cpp                         # Thin C++ FFI wrapper over libnvinfer 10.7 + cudaMemsetAsync + /mnt/ramdisk/trt-cache
│   └── src/
│       ├── main.rs                              # CLI (--source, --backend, --encoder, --models-dir), thread wiring, shutdown
│       ├── capture.rs                           # GStreamer capture (v4l2src MJPG 1080p30 + nvv4l2decoder/jpegdec, synthetic), GstBuffer wipe
│       ├── inference.rs                         # `InferenceBackend` trait (`trt_shim` FP16 sequential on Orin NX, `ort` CPU on x86_64)
│       ├── anonymize.rs                         # `ZeroizeOnDrop` RawFrame + f32 tensor, fail-closed timeout/error drop, mask dilation & (128,128,128) wipe, skeleton overlay
│       ├── telemetry.rs                         # `rumqttc` 30 Hz QoS 0 JSON publisher
│       └── rtsp.rs                              # On-demand GstRtspServer (`nvv4l2h264enc` on Orin NX w/ `x264enc` fallback; `x264enc` on x86_64)
├── modules/services/
│   └── edge-anonymizer.nix                      # Deep module: `homelab.services.edgeAnonymizer.*`, tmpfs, mkHardenedService, volatileJournal toggle, mosquitto
├── hosts/orin-nx/
│   └── configuration.nix                        # Enables `homelab.services.edgeAnonymizer`, `services.nvpmodel.profileNumber = 0`, `jetson_clocks`, `tailscale0` trust
├── docs/
│   ├── plans/edge-anonymizer.md                 # This verified implementation plan
│   └── adr/0007-edge-video-anonymizer.md        # Architecture & DSGVO/BetrVG compliance boundary record
└── learning-records/
    └── 0004-edge-anonymizer-lab.md              # Benchmark & audit results (`tegrastats`, `iostat`, `iotop`, latency breakdown)
```

---

## 4. Phased Execution Plan

### Phase 0: Repo Preflight, Weight Export & Local Dev Harness (Dev Laptop)

*Goal: Fix repo plumbing, export pinned weights, and prove the Rust + GStreamer + `ort` CPU pipeline builds and tests cleanly in Nix on `x86_64-linux` before touching `orin-nx`.*

1. Fix `flake.nix` (`pkgs-unstable` architecture for `orin-nx`) and `deploy.sh` (`orin-nx` -> `192.168.178.72`).
2. Add `scripts/export-yolo-onnx.sh` to reproducibly export official Ultralytics `yolov8n-seg.pt` and `yolov8n-pose.pt` to static `1x3x640x640` opset 17 simplified ONNX (`yolov8n-seg.onnx` & `yolov8n-pose.onnx`), host them on a GitHub Release of `gasthuberj-arch/nixos-config`, and pin via `pkgs.fetchurl` + SHA256 in Nix (with CLI `--models-dir` override for local dev).
3. Scaffold `pkgs/edge-anonymizer/` with a single `InferenceBackend` trait and feature gates:
   * `ort-cpu` (default for `x86_64-linux` / `personal-laptop`): dynamic `ORT_DYLIB_PATH` against `nixpkgs` `onnxruntime` (`1.24.4`), `x264enc`.
   * `tensorrt` (for `orin-nx`): links thin C++ FFI shim (`cpp/trt_shim.cpp`) against `libnvinfer` + `cuda_cudart`.
4. Implement `--source synthetic` (`videotestsrc`) + `--backend cpu` + `--encoder x264` so the full pipeline (capture -> `ZeroizeOnDrop` -> anonymize -> MQTT + RTSP) compiles, unit-tests, and runs end-to-end on `personal-laptop` without a Jetson or webcam.
5. **Exit Gate:** `cargo test` passes unit tests for mask dilation, coordinate normalization, NMS, fail-closed frame drops, and zeroize drop behavior; `cargo clippy --all-targets -- -D warnings` passes; `nix build .#edge-anonymizer` succeeds offline in the Nix sandbox on `x86_64-linux`.

### Phase 1: Pure Nix TensorRT Shim & L4T GStreamer ABI Smoke Test (`orin-nx`)

*Goal: Validate the two hardest Jetson integration boundaries early — pure Nix TensorRT C++ shim and GStreamer `1.26.11` + L4T `R36.5.2` plugin ABI compatibility.*

1. Implement `cpp/trt_shim.cpp` (`build.rs` using `cc`) targeting `nvidia-jetpack6.cudaPackages.tensorrt` (`10.7.0.23`) and `cuda_cudart` (`12.6.77`) with `cudaCapabilities = [ "8.7" ]` and `permittedInsecurePackages = [ "cuda12.6-tensorrt-10.7.0.23" ]` scoped strictly to `edge-anonymizer` (no global `cudaSupport = true`).
2. Build FP16 TensorRT `.engine` files strictly into `/mnt/ramdisk/trt-cache` at startup (~45–60s cold-start on boot; zero NVMe write paths ever).
3. Run an early on-hardware GStreamer `1.26.11` + `nvidia-jetpack6.l4t-gstreamer` smoke test on `orin-nx` verifying `nvv4l2decoder mjpeg=1` and `nvv4l2h264enc` with the Logitech C925e (`1920x1080@30fps` `MJPG`); verify `x264enc` / `jpegdec` runtime fallbacks if any L4T GStreamer plugin hits an ABI mismatch.
4. **Exit Gate:** `nix flake check --no-build` evaluates `orin-nx` cleanly from `personal-laptop`; native build on `orin-nx` produces a TensorRT FP16 engine in `/mnt/ramdisk/trt-cache` and confirms NVENC (`nvv4l2h264enc`) or documented fallback pipeline behavior.

### Phase 2: Core Zero-Persistence & Fail-Closed Pipeline (`src/`)

*Goal: Complete the bounded, deterministic memory-wiping Rust pipeline across both `ort-cpu` and `tensorrt` backends.*

1. **Capture (`capture.rs`):** Bounded channel (`crossbeam::channel::bounded(1)`) dropping stale/newest frames rather than queueing raw frames in RAM. Supports `usb` (`v4l2src` negotiating `image/jpeg,width=1920,height=1080,framerate=30/1` -> `nvv4l2decoder mjpeg=1` / `jpegdec`) and `synthetic` (`videotestsrc`). Immediately wipes the `GstBuffer` via `map_writable` into zeros before dropping `GstSample`.
2. **Inference (`inference.rs`):** Sequential `yolov8n-seg` -> `yolov8n-pose` on a single CUDA stream via `trt_shim` (`fp16 = true`, explicit `cudaMemsetAsync(0)` on GPU `nvmap` input buffer immediately post-inference) on Orin NX, or `ort` CPU (`ORT_DYLIB_PATH`) on `x86_64-linux`. Enforces a strict per-frame inference budget (`> 33 ms` timeout or error triggers fail-closed drop).
3. **Anonymization (`anonymize.rs`):**
   * Owns `RawFrame` and resized `640x640` `f32` tensor (`#[derive(Zeroize, ZeroizeOnDrop)]`).
   * On inference error/timeout: drops `RawFrame` (triggering `ZeroizeOnDrop`) and emits nothing (strict fail-closed).
   * On success: decodes segmentation masks (`[1, 116, 8400]` + `[1, 32, 160, 160]`), dilates masks, overwrites human pixels in-place with `(128, 128, 128)`, extracts normalized 17-keypoint COCO pose (`[1, 56, 8400]`) with greedy NMS and draws skeleton overlay, then explicitly drops `RawFrame` before sending the anonymized buffer downstream.
4. **Dual Output (`telemetry.rs` & `rtsp.rs`):**
   * `rumqttc` publishes QoS 0 JSON payloads (`frame_id`, `timestamp_ns`, `subject_count`, `subjects[].{subject_index, upper_body, full_body}`) at 30 Hz to `127.0.0.1:1883` (proxied over Mosquitto on `0.0.0.0:1883` firewalled to `lo` + `tailscale0`).
   * `GstRtspServer` exposes `/anonymized` on `0.0.0.0:8554` with `shared = true`, using `nvv4l2h264enc` on Orin NX (`x264enc` on `x86_64` and fallback).
5. **Exit Gate:** End-to-end test on `personal-laptop` (`--source synthetic --backend cpu --encoder x264`) and `orin-nx` (`--source usb --backend tensorrt --encoder auto`) streams anonymized RTSP + 30 Hz MQTT JSON with zero `clippy -D warnings` diagnostics.

### Phase 3: Declarative `jetpack-nixos` Module & Hardening

*Goal: Enforce DSGVO / BetrVG guarantees at the kernel, systemd namespace, and Tailscale firewall layers.*

1. Create `modules/services/edge-anonymizer.nix` exposing `homelab.services.edgeAnonymizer`:
   * Forces `swapDevices = lib.mkForce [];`, `systemd.coredump.enable = false;`, and `sysctl` (`kernel.core_pattern = "|/bin/false"`, `fs.suid_dumpable = 0`, `vm.swappiness = 0`).
   * Declares 2 GB `tmpfs` at `/mnt/ramdisk` (`noatime,nosuid,nodev,noexec,size=2048M`).
   * Provides an optional `volatileJournal` (`default = false`) toggle (`services.journald.storage = "volatile"`) for whole-disk zero-write audit runs while preserving persistent journald + `ollama` by default.
   * Configures `services.mosquitto` listening on `0.0.0.0:1883` and firewalled strictly to `lo` + `tailscale0` (with `networking.firewall.trustedInterfaces = [ "tailscale0" ]`, matching `homelab`, `personal-laptop`, `rpi5`). Opens `:8554` & `:1883` only on `tailscale0`/`lo` (zero LAN ports exposed).
   * Sandboxes `edge-anonymizer.service` atop `mkHardenedService` (`modules/core/hardening.nix`) with `ProtectSystem = "strict"`, `ProtectHome = true`, `PrivateTmp = true`, `ReadOnlyPaths = [ cfg.modelsDir ]`, `ReadWritePaths = [ "/mnt/ramdisk" ]`, `LimitCORE = 0`, and valid `DeviceAllow=` entries: `char-nvhost rw`, `char-nvidia-frontend rw`, `char-drm rw`, `char-video4linux rw`, `/dev/nvmap rw`, `/dev/v4l2-nvenc rw`, `/dev/v4l2-nvdec rw`.
2. Update `hosts/orin-nx/configuration.nix` to enable `homelab.services.edgeAnonymizer`, switch power profile from default `15W` (2) to `services.nvpmodel.profileNumber = 0` (MAXN) + `jetson_clocks`, and trust `tailscale0`.
3. Write `docs/adr/0007-edge-video-anonymizer.md` documenting the architecture, zero-persistence boundary, direct TensorRT shim choice, and DSGVO/BetrVG compliance stance.
4. **Exit Gate:** `nix build .#checks.x86_64-linux.pre-commit-check` (`alejandra`, `statix`, `deadnix`, `gitleaks`) and `nix flake check --no-build` pass.

### Phase 4: Native Deployment, On-Hardware Audit & Benchmarking (`orin-nx`)

*Goal: Deploy natively to `orin-nx`, collect empirical proof for `learning-records/0004-edge-anonymizer-lab.md`, and run a mock Betriebsrat audit.*

1. Deploy natively on `orin-nx` via `./deploy.sh orin-nx` (using `--build-host` on `orin-nx`, no `binfmt`/QEMU needed).
2. Run and record the audit matrix:
   * **Zero Disk Write I/O (Process & Audit Toggle):** `sudo iotop -b -n 10 -o -p $(pgrep edge-anonymizer)` (`0.00 B/s`) and `sudo iostat -d -k 1 30 nvme0n1` (`kB_wr/s == 0.00` with `volatileJournal = true` and `ollama` paused during audit).
   * **Namespace & Device Confinement:** `cat /proc/$(pgrep edge-anonymizer)/mountinfo | grep rw` (only `/mnt/ramdisk`), `systemd-analyze security edge-anonymizer.service`, and `sysctl kernel.core_pattern fs.suid_dumpable vm.swappiness`.
   * **Throughput, Latency & Headroom:** `sudo tegrastats --interval 1000` (verify GPU load, thermal envelope in MAXN, and CPU headroom with RTSP client attached via NVENC vs. detached).
   * **Stream & Rate Verification (via `tailscale0` and local `127.0.0.1`):** `ffprobe rtsp://<orin-nx-tailscale-ip>:8554/anonymized` (`1920x1080`, `30/1`, `h264`) and `timeout 10 mosquitto_sub -h <orin-nx-tailscale-ip> -t "robotics/telemetry/kinematics" | wc -l` (`~300` msgs), plus verifying LAN port `192.168.178.72:8554` / `:1883` are blocked by firewall.
   * **Irreversibility & Fail-Closed Check:** Capture 1 frame to `/mnt/ramdisk/audit.png` and verify zero pixel variance `(128, 128, 128)` inside the dilated human silhouette; simulate inference timeout (`> 33 ms`) and verify frames are dropped rather than passed through.
3. Record all measured numbers in `learning-records/0004-edge-anonymizer-lab.md`.

---

## 5. Settled Design Decisions

1. **Compliance Bar:** Portfolio / mock Betriebsrat audit reference prototype (AGPL-3.0 YOLOv8n OK; `ollama` & persistent journald stay enabled by default with a `volatileJournal` audit toggle; `homelab` untouched in v1).
2. **Inference Architecture:** Thin C++ FFI shim (`cpp/trt_shim.cpp`) against prebuilt `nvidia-jetpack6.cudaPackages.tensorrt` (`10.7.0.23`) + `cuda_cudart` (`12.6.77`) on `orin-nx`, paired with dynamic `ort` CPU (`1.24.4`) on `x86_64-linux` behind a shared Rust `InferenceBackend` trait. CUDA/TensorRT and `permittedInsecurePackages = [ "cuda12.6-tensorrt-10.7.0.23" ]` (`CVE-2026-24188`) stay scoped to `edge-anonymizer`.
3. **Capture Source:** USB UVC **Logitech Webcam C925e** (`v4l2src` negotiating `1920x1080@30fps` `MJPG` -> hardware `nvv4l2decoder mjpeg=1` with `jpegdec` fallback) + `--source synthetic` (`videotestsrc`). No CSI/Argus work in v1.
4. **Video Encoding:** Hardware NVENC (`nvv4l2h264enc` via `l4t-gstreamer` + `l4t-multimedia`) on-demand via `GstRtspServer` (`shared = true`) on `orin-nx`, with `x264enc` on `x86_64-linux` and runtime `--encoder` fallback.
5. **Fail-Closed & Memory Wipe Boundary:** Strict fail-closed (drop frame on inference error or `> 33 ms` timeout) plus full-chain RAM wipe (`GstBuffer` in-place zeroing, `Zeroizing` `RawFrame` & `f32` tensor, `cudaMemsetAsync(0)` on GPU `nvmap` input buffer).
6. **Weights & Engine Cache:** Reproducibly exported `yolov8n-seg.onnx` & `yolov8n-pose.onnx` (static `1x3x640x640`, opset 17, simplified) hosted on a GitHub Release and pinned in `/nix/store` via `pkgs.fetchurl` + SHA256 (with `--models-dir` CLI override); SM 8.7 FP16 `.engine` files compiled strictly into `/mnt/ramdisk/trt-cache` on startup (~45–60s cold-start accepted for zero NVMe writes).
7. **Inference Concurrency:** Sequential `yolov8n-seg` -> `yolov8n-pose` on one CUDA stream first.
8. **Host Power Mode:** `services.nvpmodel.profileNumber = 0` (MAXN) + `jetson_clocks` replacing `15W` default mode.
9. **Networking:** `tailscale0` in `networking.firewall.trustedInterfaces`, Mosquitto (`:1883`) & RTSP (`:8554`) bound to `0.0.0.0` firewalled strictly to `lo` + `tailscale0` (zero LAN exposure, no `tailcat`).
10. **Build Strategy:** Full foundational Rust/GStreamer/`ort` crate builds and tests locally on `personal-laptop` (`x86_64-linux`), while NVIDIA/TensorRT/L4T deployment builds natively on `orin-nx` via `./deploy.sh orin-nx` (no `binfmt`/QEMU needed).

---

## 6. One-Time Manual Prerequisites

Before running Phase 1/4 deployment against `orin-nx`:

1. **Authenticate Tailscale on `orin-nx`:** SSH to `johannes@192.168.178.72` and run `sudo tailscale up` so `tailscale0` receives a Tailnet IPv4 address.
2. **Export & Publish ONNX Weights:** Run `scripts/export-yolo-onnx.sh` (once implemented in Phase 0) and attach `yolov8n-seg.onnx` & `yolov8n-pose.onnx` to a GitHub Release in `gasthuberj-arch/nixos-config` so `pkgs.fetchurl` SHA256 hashes can be pinned.
