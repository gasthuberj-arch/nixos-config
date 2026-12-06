# Jetson Orin NX (`orin-nx`) Reference

Host-specific hardware, CUDA/TensorRT packaging, and workflow constraints for `hosts/orin-nx/`.

## Hardware & Host Defaults

- **Board & OS:** Orin NX 16GB (`p3767_0000`, `Orin NX 16GB for DSBOARD-ORNX-LAN`), L4T `R36.5.2`, NixOS `26.05` (`aarch64-linux`).
- **SSH target:** `johannes@192.168.178.72`.
- **Media accelerators:** Orin NX **includes** hardware NVENC, NVDEC, and NVJPG (`nvenc@154c0000`, `nvdec@15480000`, `/dev/v4l2-nvenc`, `/dev/v4l2-nvdec`).
- **Power mode:** Boots in `15W` (`nvpmodel` ID `2`), capping CPUs and clocks. Use `jetpack-nixos`'s `services.nvpmodel.profileNumber = 0` (`MAXN`) + `hardware.nvidia-jetpack.maxClock = true` (`jetson_clocks`) for full performance. Changing `profileNumber` across `TPC_PG_MASK` boundaries (e.g., `15W` -> `MAXN`) after a GPU golden context has already been created in the current boot requires `./deploy.sh orin-nx --boot` plus a reboot, and GPU services (`edge-anonymizer`, `ollama`) should be ordered `after = ["nvpmodel.service"]`.
- **Graphics driver:** `hardware.graphics.enable = false` by default on `orin-nx`, so `/run/opengl-driver/lib` is absent unless enabled.

## CUDA, TensorRT & L4T Packaging Gotchas

- **Scope CUDA overlays:** Keep global `nixpkgs.config.cudaSupport = false` on `orin-nx`. Import a dedicated `aarch64-linux` package set (like `pkgs-aarch64-trt` in `flake.nix`) with `cudaCapabilities = ["8.7"]`, `permittedInsecurePackages = ["cuda12.6-tensorrt-10.7.0.23"]`, and `jetpack-nixos.overlays.default`.
- **ONNX Runtime vs. TensorRT:** Pinned `nixpkgs 26.05` `onnxruntime` does not ship TensorRT EP on NixOS Jetson; `edge-anonymizer` links TensorRT 10.7 directly via C++ FFI (`pkgs/edge-anonymizer/cpp/trt_shim.cpp`).
- **CUDA CRT headers on `aarch64-linux`:** `cudaPackages.cuda_crt` is marked unsupported on `aarch64-linux` in CUDA 12.6. Use `cudaPackages.cuda_nvcc` (`crt/host_defines.h`) for C++ builds needing CUDA runtime headers.
- **L4T GStreamer wrapping:** `nvidia-jetpack6.l4t-gstreamer` elements (`nvv4l2decoder`, `nvvidconv`, `nvv4l2h264enc`) require wrapping `GST_PLUGIN_SYSTEM_PATH_1_0`, `LD_LIBRARY_PATH` (`l4t-cuda`, `l4t-core`, `l4t-multimedia`, `l4t-nvsci`, `l4t-dla-compiler`, `tensorrt`, and `cuda_cudart` libs), and `PATH` with `kmod` + `gnugrep` (`libgstnvvideo4linux2.so` invokes `lsmod | grep 'nvgpu'` to enable Tegra mode; missing `lsmod` causes `nvv4l2decoder` to fall back to dGPU mode without the `mjpeg` property — see `pkgs/edge-anonymizer/default.nix`).
- **Systemd `DeviceAllow=`:** Wildcard globs like `/dev/nvhost-*` fail systemd unit validation. Use `/proc/devices` classes and explicit device nodes instead (`/dev/nvgpu/igpu0/*` and `/dev/nvhost-*-gpu` use major 490/491 `17000000.gpu`, not `nvhost`):
  - `char-17000000.gpu rw`, `char-host1x-fence rw`, `char-nvhost rw`, `char-nvidia-frontend rw`, `char-nvidia-caps rw`, `char-drm rw`, `char-video4linux rw`, `/dev/nvmap rw`, `/dev/v4l2-nvenc rw`, `/dev/v4l2-nvdec rw`.

## Build, Preview & Deploy Workflow

- **Fast package iteration:** Run `./scripts/build-orin-pkg.sh <attr>` (evaluates `.#packages.aarch64-linux.<attr>.drvPath` locally first, then `rsync`s and builds natively on `orin-nx`).
- **Full NixOS switch:** Run `./deploy.sh orin-nx`.
- **On-device binary check:** Run `<bin> --check-env` inside `/dev/shm/<attr>-result` to verify GStreamer factories, TensorRT engines, and wrapped library visibility without external scripts.

## NixOS `uv` Scripts

- `uv` running Nix-packaged Python ignores `NIX_LD_LIBRARY_PATH`. Scripts using binary Python wheels (`opencv`, `onnxruntime`, `torch`) must export `LD_LIBRARY_PATH` containing `stdenv.cc.cc.lib`, `libglvnd`, and `zlib` (see `scripts/export-yolo-onnx.sh`).
