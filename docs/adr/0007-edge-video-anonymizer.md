---
status: "accepted"
date: 2026-12-06
decision-makers: Johannes Gasthuber
---

# Zero-Persistence Edge Video Anonymizer (`edge-anonymizer`)

## Context and Problem Statement

Real-time human kinematic telemetry for industrial robotics and ergonomics workflows requires tracking pose keypoints from live 1080p camera feeds while upholding strict German and European workplace privacy constraints: raw, identifiable human video frames must never touch persistent storage (NVMe SSD), identifiable pixels must never cross the device boundary, and cross-frame worker tracking or re-identification must be impossible by design.

How should we architect, package, and isolate `edge-anonymizer` on NVIDIA Jetson Orin NX 16GB (`jetpack-nixos`, L4T R36.5.2, NixOS 26.05) so that DSGVO Art. 4 / Erwägungsgrund 26 and § 87 Abs. 1 Nr. 6 BetrVG compliance boundaries hold deterministically under audit?

## Decision Drivers

* **Zero disk persistence:** Raw camera buffers, intermediate `f32` inference tensors, and compiled TensorRT engine plans must live strictly in volatile RAM (`tmpfs` / `ZeroizeOnDrop` / `cudaMemsetAsync`) and never touch NVMe storage, swap, or core dumps.
* **Strict fail-closed behavior:** Inference errors or per-frame latency budget overruns (`> 33 ms`) must drop the frame entirely rather than passing unmasked pixels downstream, and any subject detected by the pose model when segmentation misses must still be masked.
* **No behavioral profiling (§ 87 Abs. 1 Nr. 6 BetrVG):** Output telemetry may emit only ephemeral per-frame indices (`subject_index: 0..N`) without cross-frame tracking, face recognition, or persistent re-ID embeddings.
* **Scoped NixOS packaging & L4T compatibility:** Keep global `nixpkgs.config.cudaSupport = false` on `orin-nx` (avoiding mass rebuilds of `ollama` / `llama-cpp`) while running hardware MJPEG decoding, FP16 TensorRT inference, and on-demand NVENC H.264 streaming at `>= 30 FPS`.
* **Defense-in-depth confinement:** Confine the runtime process with systemd namespace/device restrictions and expose RTSP/MQTT exclusively on loopback and Tailscale (`lo` + `tailscale0`), blocking LAN exposure.

## Considered Options

* **Direct TensorRT 10.7 C++ FFI shim (`pkgs-aarch64-trt`) + volatile `/mnt/ramdisk` NixOS service**
* ONNX Runtime (`ort`) built from source with CUDA/TensorRT Execution Providers enabled globally
* Python Ultralytics/GStreamer runtime outside Nix confinement

## Decision Outcome

Chosen option: **"Direct TensorRT 10.7 C++ FFI shim (`pkgs-aarch64-trt`) + volatile `/mnt/ramdisk` NixOS service"**, because it satisfies every compliance, latency, and Nix scoping requirement with deterministic sandbox builds and native hardware acceleration.

### Key Architectural Decisions

1. **Scoped TensorRT FFI vs. ORT Source Build:** `nixpkgs` 26.05 `onnxruntime` does not enable the TensorRT EP on Jetson, and building CUDA/TensorRT ORT from source triggers massive uncached C++/NVCC builds. Instead, `flake.nix` defines a dedicated `pkgs-aarch64-trt` package set (`cudaCapabilities = ["8.7"]`, `permittedInsecurePackages = ["cuda12.6-tensorrt-10.7.0.23"]`, `jetpack-nixos.overlays.default`) and `pkgs/edge-anonymizer/cpp/trt_shim.cpp` links directly against `libnvinfer` 10.7 and `cuda_cudart` 12.6 behind the shared Rust `InferenceBackend` trait (`TensorRtBackend` on `orin-nx`, dynamic `OrtCpuBackend` on `x86_64-linux`).
2. **Full-Chain Volatile Wipe & Fail-Closed Pipeline:**
   * GStreamer capture (`capture.rs`) uses a bounded capacity-1 channel and explicitly drops the `GstSample` before overwriting the underlying `GstBuffer` in-place via `map_writable().zeroize()`.
   * `RawFrame` and letterboxed `InputTensor` derive `ZeroizeOnDrop`; `trt_shim.cpp` executes `cudaMemsetAsync(d_input, 0, ...)` on GPU/unified `nvmap` memory immediately after inference.
   * Frames exceeding `max_inference_ms` (`33 ms`) or returning inference errors are dropped immediately without output.
   * `yolov8n-seg` silhouettes are dilated (`--mask-dilation-px 8`), supplemented by a fail-closed pose bounding-box fallback (`apply_pose_bbox_fallback`) whenever pose detects a subject missed by segmentation, and overwritten in-place with flat `(128, 128, 128)`. `RawFrame` and `InputTensor` are dropped before skeleton overlay, RTSP push, or MQTT publish.
3. **Zero-Persistence Host & Systemd Confinement (`modules/services/edge-anonymizer.nix`):**
   * Forces `swapDevices = lib.mkForce []`, `systemd.coredump.enable = false`, `kernel.core_pattern = "|/bin/false"`, `fs.suid_dumpable = 0`, `vm.swappiness = 0`, and mounts a 2 GiB `tmpfs` at `/mnt/ramdisk` (`noatime,nosuid,nodev,noexec`).
   * Uses `PrivateTmp = "disconnected"` (because host `/tmp` resides on ext4 NVMe) and redirects `HOME`, `XDG_CACHE_HOME`, `TMPDIR`, `CUDA_CACHE_PATH`, and `GST_REGISTRY` into `/mnt/ramdisk`.
   * Builds on `mkHardenedService` (`modules/core/hardening.nix`) with `ProtectSystem = "strict"`, `ReadOnlyPaths = [ cfg.modelsDir ]`, `ReadWritePaths = [ "/mnt/ramdisk" ]`, `LimitCORE = 0`, `DevicePolicy = "closed"`, and explicit non-glob `DeviceAllow=` entries (`char-17000000.gpu rw`, `char-host1x-fence rw`, `char-nvhost rw`, `char-nvidia-frontend rw`, `char-nvidia-caps rw`, `char-drm rw`, `char-video4linux rw`, `/dev/nvmap rw`, `/dev/v4l2-nvenc rw`, `/dev/v4l2-nvdec rw`).
   * Exposes an optional `volatileJournal = false` toggle (`services.journald.storage = "volatile"`) for whole-disk `iostat == 0` audit verification runs, and configures local `services.mosquitto` with `persistence = false`.
4. **Hardware Media Pipeline & Ephemeral Telemetry:**
   * USB capture (`Logitech Webcam C925e`) negotiates `1920x1080@30fps` `MJPG` decoded via `nvv4l2decoder mjpeg=1` (`jpegdec` fallback), and `GstRtspServer` (`shared = true`) runs `nvv4l2h264enc` on demand (0% encoding overhead when zero RTSP clients are connected).
   * `rumqttc` publishes QoS 0 JSON payloads containing only `frame_id`, `timestamp_ns`, `subject_count`, and per-frame left-to-right `subject_index: 0..N` COCO-17 keypoints.
5. **Pinned Weights & Network Isolation:**
   * Static `1x3x640x640` opset 17 simplified ONNX models (`yolov8n-seg.onnx`, `yolov8n-pose.onnx`) are published to GitHub Release `edge-anonymizer-models-v1` and pinned via `pkgs.fetchurl` + SRI SHA256 in `pkgs/edge-anonymizer/models.nix`.
   * RTSP (`:8554`) and MQTT (`:1883`) remain closed on LAN firewall interfaces and reachable exclusively over `lo` and `tailscale0` (`networking.firewall.trustedInterfaces = ["tailscale0"]`).

### Consequences

* **Good:** Zero persistent writes from `edge-anonymizer` (`write_bytes == 0` in `/proc/$PID/io` and `iotop`), zero unmasked pass-through under timeout/seg-miss conditions, isolated TensorRT/CUDA package scoping without rebuilding unrelated host packages, and full on-hardware L4T NVDEC/NVENC acceleration.
* **Bad / Trade-off:** Cold boot compiles TensorRT FP16 `.engine` files into `/mnt/ramdisk/trt-cache` (~45–60s one-time startup per boot) in exchange for never persisting compiled plans to NVMe.

### Confirmation

Confirmed by:
* `cargo test` and `cargo clippy --all-targets -- -D warnings` (covering `GstBuffer` drop-before-wipe, `ZeroizeOnDrop`, mask dilation, NMS, pose-bbox fallback, and fail-closed timeout/error drops).
* `nix build .#checks.x86_64-linux.pre-commit-check --no-link` and `nix flake check --no-build --all-systems`.
* On-hardware deployment and empirical audit recorded in [learning-records/0004-edge-anonymizer-lab.md](../../learning-records/0004-edge-anonymizer-lab.md).
