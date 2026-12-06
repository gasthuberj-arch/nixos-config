# Edge Video Anonymizer (`edge-anonymizer`) Lab Audit & Benchmarks

Empirical verification and benchmark record for `edge-anonymizer` deployed declaratively on `orin-nx` (see [ADR-0007](../docs/adr/0007-edge-video-anonymizer.md) and [edge-anonymizer.md](../docs/plans/edge-anonymizer.md)).

## Environment

- **Board & OS:** NVIDIA Jetson Orin NX 16GB (`Orin NX 16GB for DSBOARD-ORNX-LAN`, `p3767_0000`), L4T `R36.5.2`, Linux `5.15.199`, NixOS `26.05` (`aarch64-linux`).
- **Camera:** Logitech Webcam C925e (`1920x1080@30fps` `MJPG` via `/dev/v4l/by-id/usb-046d_Logitech_Webcam_C925e_AEA6BB7F-video-index0`).
- **Models & Inference:** Pinned `yolov8n-seg.onnx` + `yolov8n-pose.onnx` (`1x3x640x640`, opset 17, GitHub Release `edge-anonymizer-models-v1`) compiled to FP16 TensorRT 10.7 engines (`9.5 MiB` + `9.3 MiB`) in `/mnt/ramdisk/trt-cache` (`tmpfs`, `2048 MiB`).
- **Power Profile (`MAXN` + `maxClock`):** `nvpmodel -q` -> `MAXN` (`0`), `tpc_pg_mask = 240` (`Active GPU TPCs: 4`), CPUs `0–7` @ `1984000 kHz`, GPU @ `918000000 Hz`, EMC @ `3199000000 Hz`.

---

## Before vs. After Optimization & Power Mode

| Metric | Baseline (`15W` mode 2, column-major `dilate_mask`) | Production (`MAXN` mode 0 + `maxClock`, row-major `dilate_mask` + LUT `letterbox`) |
|---|---|---|
| Inference latency (`last_infer_ms`) | `25 ms` | **`12 ms`** (`13 ms` occasional; frame 1 warmup `87–91 ms` dropped fail-closed) |
| Total pipeline latency (`last_total_ms`) | `47–63 ms` | **`18 ms`** (0 RTSP clients) / **`20 ms`** (1 active NVENC RTSP client) |
| Throughput | `~20.5 FPS` | **`30.0 FPS`** (`242` frames / `8.068 s`) |
| `< 35 ms` real-time target | Missed | **Met** (`18–20 ms`) |

---

## On-Hardware Compliance & Audit Matrix

| Audit Check | Command / Verification | Measured Result |
|---|---|---|
| Runtime & plugin environment | `sudo -u edge-anonymizer <bin> --check-env --models-dir <store> --trt-cache-dir /mnt/ramdisk/trt-cache` | `features=tensorrt`; all 9 GStreamer elements (`v4l2src`, `videotestsrc`, `jpegdec`, `nvv4l2decoder`, `nvvidconv`, `x264enc`, `nvv4l2h264enc`, `appsink`, `appsrc`) `ok`; ONNX models & FP16 `.engine` files `exists=true` |
| Volatile tmpfs cache | `findmnt /mnt/ramdisk` | `tmpfs` (`rw,nosuid,nodev,noexec,noatime,size=2097152k,mode=755`) |
| Process disk writes | `sudo cat /proc/$PID/io` & `sudo iotop -b -n 10 -d 1 -o -p $PID` | `write_bytes: 0`, `cancelled_write_bytes: 0`; `0.00 B/s` disk write across 10 `iotop` samples |
| Whole-disk baseline (`volatileJournal = false`) | `iostat -d -k 1 5 nvme0n1` | `0.00 kB_wrtn/s` during idle intervals; `224.00 kB_wrtn` periodic burst from host persistent services (toggle `volatileJournal = true` for `0` whole-disk writes) |
| Writable mounts inside service namespace | `sudo awk '$6 ~ /(^\|,)rw(,\|$)/ {print $5, $9, $10}' /proc/$PID/mountinfo` | Only virtual/RAM mounts (`/mnt/ramdisk` `tmpfs`, `/tmp` `tmpfs`, `/var/tmp` `tmpfs`, `/run`, `/dev`, `/dev/shm`, `/sys`, `/proc`); **zero** `/dev/nvme0n1*` or `ext4` rw mounts |
| Systemd security score | `systemd-analyze security edge-anonymizer.service` | **`3.3 OK :-)`** |
| Kernel swap & core dump hardening | `sysctl kernel.core_pattern fs.suid_dumpable vm.swappiness` & `swapon --show` | `kernel.core_pattern = \|/bin/false`, `fs.suid_dumpable = 0`, `vm.swappiness = 0`, `swapon: []` |
| Tegrastats (0 RTSP clients) | `sudo timeout 5 tegrastats --interval 1000` | `NVENC off`, `NVJPG 4%@729`, `NVJPG1 3–4%@729`, `VIC 2%@729`, `GR3D_FREQ 27–49%@[917]`, `tj@34.16–34.38C`, `VDD_IN` `9.7–17.3 W` |
| Tegrastats (1 active RTSP client) | `timeout 10 ffmpeg -rtsp_transport tcp -i rtsp://127.0.0.1:8554/anonymized -f null -` + `tegrastats` | `NVENC 6–7%@793`, `NVJPG 3–5%@729`, `NVJPG1 3–4%@729`, `VIC 2%@729`, `GR3D_FREQ 0–51%@[917]`, `tj@34.81–35.06C`, `VDD_IN` `9.5–21.1 W` |
| RTSP stream format | `ffprobe -v error -show_streams -rtsp_transport tcp rtsp://127.0.0.1:8554/anonymized` | `h264 (Constrained Baseline)`, `1920x1080`, `yuv420p`, `30/1` FPS |
| MQTT telemetry rate & schema | `timeout 10 mosquitto_sub -h 127.0.0.1 -p 1883 -t "robotics/telemetry/kinematics"` | `300` msgs in 10s (`30.0 Hz`); `{"frame_id":4401,"timestamp_ns":147699529204,"subject_count":0,"subjects":[]}` (ephemeral per-frame indices only) |
| Network isolation | `iptables -S` on `orin-nx` + TCP probe from `personal-laptop` (`192.168.178.72:8554`, `:1883`) | `nixos-fw` trusts `tailscale0` and `lo`; LAN TCP connections to `:8554` and `:1883` both blocked/dropped |
| Fail-closed latency overrun | `--source usb --backend tensorrt --max-inference-ms 1` (5s) | `processed_frames=0`, `dropped_frames=130` (`Fail-closed: inference exceeded latency budget` at `infer_ms=12 budget_ms=1`) |
| In-place pixel irreversibility | `--audit-ppm /mnt/ramdisk/audit.ppm` (USB) & `--source synthetic --backend mock --audit-ppm /mnt/ramdisk/audit-mock.ppm` | `P6 1920x1080` (`6220800` bytes); mock run produced `276,265` exact `(128, 128, 128)` pixels (`283,226` masked pixels pre-skeleton overlay); temporary files deleted |

---

## Key Engineering Lessons

1. **L4T GStreamer shells out to `lsmod | grep 'nvgpu'`:** `libgstnvvideo4linux2.so` checks Tegra vs. dGPU mode at plugin probe time by spawning `sh -c "lsmod | grep 'nvgpu' > /dev/null"`. Without `kmod` and `gnugrep` wrapped into `PATH` (and cleared stale `gst-registry.bin`), `nvv4l2decoder` silently degrades to dGPU mode and fails with `no property "mjpeg"`.
2. **Tegra `DeviceAllow=` major numbers (`17000000.gpu`):** `/dev/nvgpu/igpu0/*` and `/dev/nvhost-*-gpu` use `/proc/devices` class `17000000.gpu` (majors 490/491) rather than `nvhost`. Strict `DevicePolicy=closed` confinement requires `char-17000000.gpu rw`, `char-host1x-fence rw`, and `char-nvidia-caps rw` alongside `char-nvhost`, `char-nvidia-frontend`, `char-drm`, `char-video4linux`, `/dev/nvmap`, `/dev/v4l2-nvenc`, and `/dev/v4l2-nvdec`.
3. **`PrivateTmp=disconnected` vs. `PrivateTmp=true`:** When host `/tmp` resides on ext4 (`/dev/nvme0n1p1`), `PrivateTmp=true` bind-mounts an NVMe directory read-write inside the service namespace. `PrivateTmp=disconnected` (systemd 260+) isolates `/tmp` and `/var/tmp` into pure volatile `tmpfs` mounts.
4. **`nvpmodel` `TPC_PG_MASK` golden context lock:** Switching power profiles that alter GPU TPC gating (`15W` `252` -> `MAXN` `240`) fails live once CUDA has initialized a GPU golden context (`NVPM WARN: Reboot required`). Use `./deploy.sh orin-nx --boot`, reboot once, and order GPU services `after = ["nvpmodel.service"]`.
5. **Drop `GstSample` before `GstBuffer::get_mut()`:** Calling `sample.buffer_owned()` while `sample` is still in scope leaves buffer refcount `>= 2`, so `get_mut()` always returns `None`. Drop `sample` first, then zeroize `map_writable()`.
6. **Fail-closed pose fallback & wrapped process names:** If `yolov8n-pose` detects a subject missed by `yolov8n-seg`, `apply_pose_bbox_fallback` fills the bounding box before dilation so no subject receives a skeleton without pixel masking. Under `makeWrapper`, the executable `comm` is `.edge-anonymize` (`.edge-anonymizer-wrapped`), so inspect runtime PIDs via `systemctl show -p MainPID --value edge-anonymizer.service`.
