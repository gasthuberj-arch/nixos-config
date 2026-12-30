"""Open-weight Image-to-Video & Text-to-Video studio (stable-diffusion.cpp Vulkan)."""

from __future__ import annotations

import json
import os
import random
import shlex
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Iterator

import gradio as gr
from huggingface_hub import hf_hub_download, list_repo_files
from huggingface_hub.utils import tqdm as hf_tqdm
from PIL import Image

DATA_DIR = Path("/data")
MODELS_DIR = DATA_DIR / "models"
OUTPUTS_DIR = DATA_DIR / "outputs"
PRESETS_FILE = DATA_DIR / "presets.json"
HF_CACHE_DIR = Path(os.environ.get("HF_HOME", "/cache/huggingface"))
SD_CLI_BIN = os.environ.get("SD_CLI_BIN", "/usr/local/bin/sd-cli")
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")

RUN_LOCK = threading.Lock()

RESOLUTION_CHOICES = [
    "512x320",
    "640x384",
    "704x480",
    "832x480",
]

DEFAULT_PRESETS: dict[str, dict[str, Any]] = {
    "Wan2.2 TI2V-5B (Q4_K_M — Text & Image to Video)": {
        "model_repo": "QuantStack/Wan2.2-TI2V-5B-GGUF",
        "model_file": "Q4_K_M",
        "vae_repo": "QuantStack/Wan2.2-TI2V-5B-GGUF",
        "vae_file": "wan2.2_vae.safetensors",
        "t5xxl_repo": "city96/umt5-xxl-encoder-gguf",
        "t5xxl_file": "umt5-xxl-encoder-Q4_K_M.gguf",
        "llm_repo": "",
        "llm_file": "",
        "sampler": "euler",
        "steps": 20,
        "cfg_scale": 5.0,
        "flow_shift": 5.0,
        "video_frames": 33,
        "fps": 16,
    },
    "Wan2.2 TI2V-5B (Q8_0 — Higher Quality)": {
        "model_repo": "QuantStack/Wan2.2-TI2V-5B-GGUF",
        "model_file": "Q8_0",
        "vae_repo": "QuantStack/Wan2.2-TI2V-5B-GGUF",
        "vae_file": "wan2.2_vae.safetensors",
        "t5xxl_repo": "city96/umt5-xxl-encoder-gguf",
        "t5xxl_file": "umt5-xxl-encoder-Q4_K_M.gguf",
        "llm_repo": "",
        "llm_file": "",
        "sampler": "euler",
        "steps": 20,
        "cfg_scale": 5.0,
        "flow_shift": 5.0,
        "video_frames": 33,
        "fps": 16,
    },
    "Wan2.1 T2V-1.3B (Q8_0 — Fast Lightweight T2V)": {
        "model_repo": "calcuis/wan-1.3b-gguf",
        "model_file": "wan2.1_t2v_1.3b-q8_0.gguf",
        "vae_repo": "Comfy-Org/Wan_2.1_ComfyUI_repackaged",
        "vae_file": "wan_2.1_vae.safetensors",
        "t5xxl_repo": "city96/umt5-xxl-encoder-gguf",
        "t5xxl_file": "umt5-xxl-encoder-Q4_K_M.gguf",
        "llm_repo": "",
        "llm_file": "",
        "sampler": "euler",
        "steps": 20,
        "cfg_scale": 5.0,
        "flow_shift": 5.0,
        "video_frames": 33,
        "fps": 16,
    },
    "Custom Video Model (HF Repo / Local /data/models)": {
        "model_repo": "",
        "model_file": "",
        "vae_repo": "",
        "vae_file": "",
        "t5xxl_repo": "",
        "t5xxl_file": "",
        "llm_repo": "",
        "llm_file": "",
        "sampler": "euler",
        "steps": 20,
        "cfg_scale": 5.0,
        "flow_shift": 5.0,
        "video_frames": 33,
        "fps": 16,
    },
}


def ensure_dirs() -> None:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    HF_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def probe_sd_cli_help() -> str:
    if not Path(SD_CLI_BIN).exists():
        return ""
    try:
        res = subprocess.run(
            [SD_CLI_BIN, "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return (res.stdout or "") + "\n" + (res.stderr or "")
    except Exception as exc:
        return f"sd-cli --help failed: {exc}"


SD_HELP_TEXT = probe_sd_cli_help()
TRACKED_FLAGS = [
    "--video-frames",
    "--fps",
    "--init-img",
    "--end-img",
    "--offload-to-cpu",
    "--vae-tiling",
    "--vae-tile-size",
    "--diffusion-fa",
    "--flash-attn",
    "--max-vram",
    "--flow-shift",
    "--llm",
]
SUPPORTED_FLAGS = {flag for flag in TRACKED_FLAGS if flag in SD_HELP_TEXT}


def load_all_presets() -> dict[str, dict[str, Any]]:
    presets = dict(DEFAULT_PRESETS)
    if PRESETS_FILE.is_file():
        try:
            custom = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))
            if isinstance(custom, dict):
                for key, val in custom.items():
                    if isinstance(key, str) and isinstance(val, dict):
                        presets[key] = val
        except (OSError, json.JSONDecodeError):
            pass
    return presets


def scan_local_models() -> list[str]:
    ensure_dirs()
    exts = {".gguf", ".safetensors", ".ckpt"}
    return sorted(
        str(p.relative_to(MODELS_DIR))
        for p in MODELS_DIR.rglob("*")
        if p.is_file() and p.suffix.lower() in exts
    )


def list_recent_clips(limit: int = 20) -> str:
    ensure_dirs()
    clips = sorted(
        (p for p in OUTPUTS_DIR.glob("*.mp4") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not clips:
        return "(no generated clips yet)"
    lines: list[str] = []
    for clip in clips[:limit]:
        size_mb = clip.stat().st_size / (1024**2)
        meta_path = clip.with_suffix(".json")
        prompt_snip = ""
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                prompt_snip = f" — {str(meta.get('prompt', ''))[:60]}"
            except (OSError, json.JSONDecodeError):
                pass
        lines.append(f"{clip.name} ({size_mb:.2f} MB){prompt_snip}")
    return "\n".join(lines)


def resolve_repo_file(repo_id: str, hint: str, token: str | None) -> str:
    clean_repo = repo_id.strip()
    clean_hint = hint.strip()
    if not clean_repo:
        raise ValueError("Missing repo_id for component.")
    tok = token.strip() if token else None
    files = list_repo_files(repo_id=clean_repo, token=tok)
    if clean_hint in files:
        return clean_hint

    hint_low = clean_hint.lower()
    if hint_low:
        matches = [
            f
            for f in files
            if hint_low in f.lower()
            and f.lower().endswith((".gguf", ".safetensors", ".ckpt"))
        ]
        if matches:
            matches.sort(key=lambda s: (len(s), s))
            return matches[0]

    fallback = [
        f for f in files if f.lower().endswith((".gguf", ".safetensors"))
    ]
    if not fallback:
        raise ValueError(f"No weight files found in {clean_repo}.")
    if clean_hint:
        raise ValueError(
            f"No file matching '{clean_hint}' in {clean_repo}. "
            f"Available: {', '.join(fallback[:8])}"
        )
    return sorted(fallback, key=len)[0]


def _fmt_bytes(n: float) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(val) < 1024.0 or unit == "GB":
            return f"{val:.0f} B" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} GB"


def _download_with_progress(
    repo_id: str,
    exact: str,
    token: str | None,
    log_lines: list[str],
    label: str,
) -> Generator[str, None, str]:
    clean_repo = repo_id.strip()
    tok = token.strip() if token else None
    try:
        cached = hf_hub_download(
            repo_id=clean_repo,
            filename=exact,
            token=tok,
            local_files_only=True,
        )
        log_lines.append(f"[cache] {label}: {clean_repo} :: {exact}")
        yield "\n".join(log_lines)
        return cached
    except Exception:
        pass

    lock = threading.Lock()
    state: dict[str, Any] = {
        "n": 0,
        "net_n": 0,
        "total": 0,
        "start_t": time.monotonic(),
        "path": None,
        "error": None,
    }
    done = threading.Event()

    class _ProgressTqdm(hf_tqdm):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["disable"] = True
            desc = str(kwargs.get("desc", ""))
            name = str(kwargs.get("name", ""))
            self._is_transfer = (desc == "Downloading bytes") or name.endswith(".transfer")
            total = kwargs.get("total")
            if total and not self._is_transfer:
                with lock:
                    if total > state["total"]:
                        state["total"] = total
            super().__init__(*args, **kwargs)

        def update(self, n: float | None = 1) -> bool | None:
            if n:
                with lock:
                    if self._is_transfer:
                        state["net_n"] += n
                    else:
                        state["n"] += n
            return super().update(n)

        def update_transfer(self, n: float | None = 1) -> None:
            if n:
                with lock:
                    state["net_n"] += n

        def set_transfer_postfix_str(self, s: str = "", refresh: bool = True) -> None:
            pass

        def reset(self, total: float | None = None) -> None:
            with lock:
                if total is not None and not self._is_transfer:
                    state["total"] = total
                if not self._is_transfer:
                    state["n"] = 0
            super().reset(total=total)

    def _worker() -> None:
        try:
            state["path"] = hf_hub_download(
                repo_id=clean_repo,
                filename=exact,
                token=tok,
                tqdm_class=_ProgressTqdm,
            )
        except Exception as exc:
            state["error"] = exc
        finally:
            done.set()

    log_lines.append(f"[download] {label}: {exact} — connecting…")
    prog_idx = len(log_lines) - 1
    yield "\n".join(log_lines)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

    while not done.wait(0.5):
        with lock:
            n = float(state["n"])
            net_n = float(state["net_n"])
            total = float(state["total"])
            elapsed = max(time.monotonic() - state["start_t"], 1e-3)
        shown = n if n > 0 else net_n
        rate_mb = (shown / (1024.0 * 1024.0)) / elapsed
        if total > 0 and n > 0:
            pct = min(100.0, (n / total) * 100.0)
            log_lines[prog_idx] = (
                f"[download] {label}: {exact} — "
                f"{_fmt_bytes(n)} / {_fmt_bytes(total)} ({pct:.1f}%, {rate_mb:.1f} MB/s, {elapsed:.0f}s)"
            )
        elif total > 0 and net_n > 0:
            pct = min(100.0, (net_n / total) * 100.0)
            log_lines[prog_idx] = (
                f"[download] {label}: {exact} — "
                f"{_fmt_bytes(net_n)} / {_fmt_bytes(total)} net ({pct:.1f}%, {rate_mb:.1f} MB/s, {elapsed:.0f}s)"
            )
        elif net_n > 0:
            log_lines[prog_idx] = (
                f"[download] {label}: {exact} — "
                f"{_fmt_bytes(net_n)} ({rate_mb:.1f} MB/s, {elapsed:.0f}s)"
            )
        else:
            log_lines[prog_idx] = (
                f"[download] {label}: {exact} — connecting… ({elapsed:.0f}s)"
            )
        yield "\n".join(log_lines)

    if state["error"] is not None:
        raise state["error"]

    elapsed = max(time.monotonic() - state["start_t"], 1e-3)
    log_lines[prog_idx] = f"[download] {label}: {exact} — done ({elapsed:.1f}s)"
    yield "\n".join(log_lines)
    return str(state["path"])


def _stream_subprocess(
    cmd: list[str],
    env: dict[str, str] | None,
    log_lines: list[str],
    timeout: int,
    max_lines: int = 200,
) -> Generator[str, None, int]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )
    lock = threading.Lock()
    tail: list[str] = []
    done = threading.Event()
    base_len = len(log_lines)

    def _reader() -> None:
        replace_last = False
        buf = ""
        try:
            pipe = proc.stdout
            if pipe is None:
                return
            while True:
                chunk = pipe.read(256)
                if not chunk:
                    break
                i = 0
                while i < len(chunk):
                    ch = chunk[i]
                    if ch == "\r":
                        if i + 1 < len(chunk) and chunk[i + 1] == "\n":
                            i += 1
                            with lock:
                                if replace_last and tail:
                                    tail[-1] = buf
                                else:
                                    tail.append(buf)
                                if len(tail) > max_lines:
                                    del tail[: len(tail) - max_lines]
                            buf = ""
                            replace_last = False
                        else:
                            with lock:
                                if replace_last and tail:
                                    tail[-1] = buf
                                else:
                                    tail.append(buf)
                                if len(tail) > max_lines:
                                    del tail[: len(tail) - max_lines]
                            buf = ""
                            replace_last = True
                    elif ch == "\n":
                        with lock:
                            if replace_last and tail:
                                tail[-1] = buf
                            else:
                                tail.append(buf)
                            if len(tail) > max_lines:
                                del tail[: len(tail) - max_lines]
                        buf = ""
                        replace_last = False
                    else:
                        buf += ch
                    i += 1
            if buf:
                with lock:
                    if replace_last and tail:
                        tail[-1] = buf
                    else:
                        tail.append(buf)
                    if len(tail) > max_lines:
                        del tail[: len(tail) - max_lines]
        except Exception:
            pass
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
            done.set()

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    deadline = time.monotonic() + timeout
    try:
        while not done.wait(0.5):
            if time.monotonic() > deadline:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
                done.wait(1.0)
                with lock:
                    log_lines[base_len:] = list(tail)
                raise TimeoutError(f"Command timed out after {timeout}s: {cmd[0]}")
            with lock:
                log_lines[base_len:] = list(tail)
            yield "\n".join(log_lines)

        rc = proc.wait(timeout=10)
        with lock:
            log_lines[base_len:] = list(tail)
        yield "\n".join(log_lines)
        return rc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        done.wait(1.0)


def fetch_component_iter(
    repo_id: str,
    file_hint: str,
    token: str | None,
    log_lines: list[str],
    label: str,
) -> Generator[str, None, str | None]:
    if not repo_id.strip() and not file_hint.strip():
        return None
    if not repo_id.strip():
        candidate = MODELS_DIR / file_hint.strip()
        if not candidate.is_file():
            candidate = Path(file_hint.strip())
        if not candidate.is_file():
            raise FileNotFoundError(f"Local {label} not found: {file_hint}")
        log_lines.append(f"[local] {label}: {candidate}")
        yield "\n".join(log_lines)
        return str(candidate)

    log_lines.append(f"[hf] resolving {label}: {repo_id.strip()} ({file_hint.strip() or 'auto'})…")
    yield "\n".join(log_lines)
    exact = resolve_repo_file(repo_id, file_hint, token)
    log_lines[-1] = f"[hf] {label}: {repo_id.strip()} :: {exact}"
    path = yield from _download_with_progress(repo_id, exact, token, log_lines, label)
    return path


def parse_resolution(res_str: str) -> tuple[int, int]:
    parts = res_str.lower().split("x", 1)
    return int(parts[0]), int(parts[1])


def append_vram_flags(
    cmd: list[str],
    offload_cpu: bool,
    vae_tiling: bool,
    use_fa: bool,
    max_vram_gb: int,
) -> None:
    if offload_cpu and "--offload-to-cpu" in SUPPORTED_FLAGS:
        cmd.append("--offload-to-cpu")
    if vae_tiling and "--vae-tiling" in SUPPORTED_FLAGS:
        cmd.append("--vae-tiling")
        if "--vae-tile-size" in SUPPORTED_FLAGS:
            cmd.extend(["--vae-tile-size", "256x256"])
    if use_fa:
        if "--diffusion-fa" in SUPPORTED_FLAGS:
            cmd.append("--diffusion-fa")
        elif "--flash-attn" in SUPPORTED_FLAGS:
            cmd.extend(["--flash-attn", "off,diffusion=on"])
    if max_vram_gb > 0 and "--max-vram" in SUPPORTED_FLAGS:
        cmd.extend(["--max-vram", str(int(max_vram_gb))])


def transcode_to_mp4_iter(
    raw_avi: Path, out_mp4: Path, log_lines: list[str]
) -> Generator[str, None, None]:
    ff_cmd = [
        FFMPEG_BIN,
        "-y",
        "-i",
        str(raw_avi),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    log_lines.append(f"[ffmpeg] {' '.join(ff_cmd)}")
    yield "\n".join(log_lines)
    rc = yield from _stream_subprocess(ff_cmd, None, log_lines, timeout=300)
    if rc != 0 or not out_mp4.is_file():
        tail = "\n".join(log_lines[-20:])
        raise RuntimeError(f"ffmpeg transcode failed (exit {rc}):\n{tail}")


def run_video_gen(
    preset_name: str,
    local_model: str,
    task: str,
    prompt: str,
    negative_prompt: str,
    resolution: str,
    video_frames: int,
    fps: int,
    steps: int,
    cfg_scale: float,
    flow_shift: float,
    seed: int,
    max_vram_gb: int,
    offload_cpu: bool,
    vae_tiling: bool,
    use_fa: bool,
    extra_flags: str,
    token: str,
    start_image: Image.Image | None = None,
    end_image: Image.Image | None = None,
) -> Iterator[tuple[str | None, str]]:
    if not prompt.strip():
        yield None, "Enter a motion / scene prompt."
        return
    if not Path(SD_CLI_BIN).exists():
        yield None, f"sd-cli binary not found at {SD_CLI_BIN}."
        return

    preset = load_all_presets().get(preset_name)
    if not preset:
        yield None, f"Unknown preset: {preset_name}"
        return

    actual_seed = int(seed) if int(seed) >= 0 else random.randint(1, 2_147_483_647)
    width, height = parse_resolution(resolution)
    log_lines: list[str] = [
        f"[spaces] task={task} preset='{preset_name}' {width}x{height} "
        f"frames={int(video_frames)} fps={int(fps)} seed={actual_seed}"
    ]
    yield None, "\n".join(log_lines)

    if not RUN_LOCK.acquire(blocking=False):
        log_lines.append("[spaces] Another job is running; waiting for GPU lock…")
        yield None, "\n".join(log_lines)
        RUN_LOCK.acquire()

    try:
        with tempfile.TemporaryDirectory(prefix="sd-vid-") as tmpdir:
            tmp = Path(tmpdir)
            raw_avi = tmp / "raw.avi"
            try:
                cmd = [SD_CLI_BIN, "-M", "vid_gen"]

                extra_components = [
                    (arg, repo_k, file_k, label)
                    for arg, repo_k, file_k, label in [
                        ("--vae", "vae_repo", "vae_file", "vae"),
                        ("--t5xxl", "t5xxl_repo", "t5xxl_file", "t5xxl"),
                        ("--llm", "llm_repo", "llm_file", "llm"),
                    ]
                    if preset.get(repo_k, "").strip() or preset.get(file_k, "").strip()
                ]
                total_steps = (0 if (local_model and local_model != "(none)") else 1) + len(extra_components)
                step_num = 0

                if local_model and local_model != "(none)":
                    local_path = MODELS_DIR / local_model
                    if not local_path.is_file():
                        yield None, f"Local model not found: {local_path}"
                        return
                    cmd.extend(["--diffusion-model", str(local_path)])
                    log_lines.append(f"[local] diffusion_model: {local_path}")
                    yield None, "\n".join(log_lines)
                else:
                    step_num += 1
                    label = f"diffusion_model ({step_num}/{total_steps})"
                    dl_gen = fetch_component_iter(
                        preset.get("model_repo", ""),
                        preset.get("model_file", ""),
                        token,
                        log_lines,
                        label,
                    )
                    main_model: str | None = None
                    try:
                        while True:
                            yield None, next(dl_gen)
                    except StopIteration as stop:
                        main_model = stop.value
                    if not main_model:
                        yield (
                            None,
                            "Select a Hugging Face preset or a local diffusion model under /data/models/.",
                        )
                        return
                    cmd.extend(["--diffusion-model", main_model])

                for arg, repo_k, file_k, comp_label in extra_components:
                    step_num += 1
                    label = f"{comp_label} ({step_num}/{total_steps})"
                    dl_gen = fetch_component_iter(
                        preset.get(repo_k, ""),
                        preset.get(file_k, ""),
                        token,
                        log_lines,
                        label,
                    )
                    comp_path: str | None = None
                    try:
                        while True:
                            yield None, next(dl_gen)
                    except StopIteration as stop:
                        comp_path = stop.value
                    if comp_path:
                        cmd.extend([arg, comp_path])

                if start_image is not None:
                    start_path = tmp / "start.png"
                    start_image.convert("RGB").save(start_path)
                    init_flag = "--init-img" if "--init-img" in SUPPORTED_FLAGS else "-i"
                    cmd.extend([init_flag, str(start_path)])

                if end_image is not None and "--end-img" in SUPPORTED_FLAGS:
                    end_path = tmp / "end.png"
                    end_image.convert("RGB").save(end_path)
                    cmd.extend(["--end-img", str(end_path)])

                cmd.extend(
                    [
                        "-p",
                        prompt.strip(),
                        "-W",
                        str(width),
                        "-H",
                        str(height),
                        "--steps",
                        str(int(steps)),
                        "--cfg-scale",
                        f"{float(cfg_scale):.2f}",
                        "--sampling-method",
                        str(preset.get("sampler", "euler")),
                        "-s",
                        str(actual_seed),
                        "-o",
                        str(raw_avi),
                    ]
                )
                if negative_prompt.strip():
                    cmd.extend(["-n", negative_prompt.strip()])
                if "--video-frames" in SUPPORTED_FLAGS:
                    cmd.extend(["--video-frames", str(int(video_frames))])
                if "--fps" in SUPPORTED_FLAGS:
                    cmd.extend(["--fps", str(int(fps))])
                if float(flow_shift) > 0 and "--flow-shift" in SUPPORTED_FLAGS:
                    cmd.extend(["--flow-shift", f"{float(flow_shift):.2f}"])

                append_vram_flags(cmd, offload_cpu, vae_tiling, use_fa, max_vram_gb)

                if extra_flags.strip():
                    cmd.extend(shlex.split(extra_flags))

                log_lines.append(f"[exec] {' '.join(cmd)}")
                yield None, "\n".join(log_lines)
                t0 = time.perf_counter()
                env = os.environ.copy()
                env["HF_HOME"] = str(HF_CACHE_DIR)
                sub_gen = _stream_subprocess(cmd, env, log_lines, timeout=1800)
                rc = 1
                try:
                    while True:
                        yield None, next(sub_gen)
                except StopIteration as stop:
                    rc = stop.value
                finally:
                    sub_gen.close()
                elapsed = time.perf_counter() - t0
                log_lines.append(f"[spaces] exit={rc} elapsed={elapsed:.1f}s")

                if rc != 0 or not raw_avi.is_file():
                    yield None, "\n".join(log_lines)
                    return

                ensure_dirs()
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                out_mp4 = OUTPUTS_DIR / f"{stamp}-{actual_seed}.mp4"
                ff_gen = transcode_to_mp4_iter(raw_avi, out_mp4, log_lines)
                try:
                    while True:
                        yield None, next(ff_gen)
                except StopIteration:
                    pass
                finally:
                    ff_gen.close()

                meta = {
                    "task": task,
                    "preset": preset_name,
                    "prompt": prompt.strip(),
                    "negative_prompt": negative_prompt.strip(),
                    "width": width,
                    "height": height,
                    "video_frames": int(video_frames),
                    "fps": int(fps),
                    "steps": int(steps),
                    "cfg_scale": float(cfg_scale),
                    "flow_shift": float(flow_shift),
                    "seed": actual_seed,
                    "elapsed_sec": round(elapsed, 2),
                }
                out_mp4.with_suffix(".json").write_text(
                    json.dumps(meta, indent=2) + "\n", encoding="utf-8"
                )
                log_lines.append(f"[saved] {out_mp4}")
                yield str(out_mp4), "\n".join(log_lines)
            except Exception as exc:
                log_lines.append(f"[error] {exc}")
                yield None, "\n".join(log_lines)
    finally:
        RUN_LOCK.release()


def handle_i2v(
    preset: str,
    local: str,
    start: Image.Image | None,
    end: Image.Image | None,
    prompt: str,
    neg: str,
    res: str,
    frames: int,
    fps: int,
    steps: int,
    cfg: float,
    shift: float,
    seed: int,
    off: bool,
    tile: bool,
    fa: bool,
    mv: int,
    extra: str,
    tok: str,
) -> Iterator[tuple[str | None, str]]:
    yield from run_video_gen(
        preset_name=preset,
        local_model=local,
        task="i2v",
        prompt=prompt,
        negative_prompt=neg,
        resolution=res,
        video_frames=frames,
        fps=fps,
        steps=steps,
        cfg_scale=cfg,
        flow_shift=shift,
        seed=seed,
        max_vram_gb=mv,
        offload_cpu=off,
        vae_tiling=tile,
        use_fa=fa,
        extra_flags=extra,
        token=tok,
        start_image=start,
        end_image=end,
    )


def handle_t2v(
    preset: str,
    local: str,
    prompt: str,
    neg: str,
    res: str,
    frames: int,
    fps: int,
    steps: int,
    cfg: float,
    shift: float,
    seed: int,
    off: bool,
    tile: bool,
    fa: bool,
    mv: int,
    extra: str,
    tok: str,
) -> Iterator[tuple[str | None, str]]:
    yield from run_video_gen(
        preset_name=preset,
        local_model=local,
        task="t2v",
        prompt=prompt,
        negative_prompt=neg,
        resolution=res,
        video_frames=frames,
        fps=fps,
        steps=steps,
        cfg_scale=cfg,
        flow_shift=shift,
        seed=seed,
        max_vram_gb=mv,
        offload_cpu=off,
        vae_tiling=tile,
        use_fa=fa,
        extra_flags=extra,
        token=tok,
    )


def save_custom_preset(
    name: str,
    model_repo: str,
    model_file: str,
    vae_repo: str,
    vae_file: str,
    t5xxl_repo: str,
    t5xxl_file: str,
    llm_repo: str,
    llm_file: str,
    sampler: str,
    steps: int,
    cfg_scale: float,
    flow_shift: float,
) -> tuple[Any, Any, str]:
    clean = name.strip()
    if not clean:
        return gr.update(), gr.update(), "Enter a preset name."
    ensure_dirs()
    custom: dict[str, dict[str, Any]] = {}
    if PRESETS_FILE.is_file():
        try:
            loaded = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                custom = loaded
        except (OSError, json.JSONDecodeError):
            custom = {}
    custom[clean] = {
        "model_repo": model_repo.strip(),
        "model_file": model_file.strip(),
        "vae_repo": vae_repo.strip(),
        "vae_file": vae_file.strip(),
        "t5xxl_repo": t5xxl_repo.strip(),
        "t5xxl_file": t5xxl_file.strip(),
        "llm_repo": llm_repo.strip(),
        "llm_file": llm_file.strip(),
        "sampler": sampler.strip() or "euler",
        "steps": int(steps),
        "cfg_scale": float(cfg_scale),
        "flow_shift": float(flow_shift),
        "video_frames": 33,
        "fps": 16,
    }
    PRESETS_FILE.write_text(json.dumps(custom, indent=2) + "\n", encoding="utf-8")
    names = list(load_all_presets().keys())
    return (
        gr.update(choices=names, value=clean),
        gr.update(choices=names, value=clean),
        f"Saved preset '{clean}' to {PRESETS_FILE}.",
    )


def preset_defaults(preset_name: str) -> tuple[int, float, float, int, int]:
    p = load_all_presets().get(preset_name, {})
    return (
        int(p.get("steps", 20)),
        float(p.get("cfg_scale", 5.0)),
        float(p.get("flow_shift", 5.0)),
        int(p.get("video_frames", 33)),
        int(p.get("fps", 16)),
    )


def diagnostics_text() -> str:
    try:
        res = subprocess.run(
            ["vulkaninfo", "--summary"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        vk = (res.stdout or res.stderr).strip()
    except Exception as exc:
        vk = f"vulkaninfo failed: {exc}"
    flags = ", ".join(sorted(SUPPORTED_FLAGS)) or "(none detected)"
    return (
        f"HF_HOME={HF_CACHE_DIR}\n"
        f"sd-cli={SD_CLI_BIN}\n"
        f"Detected flags: {flags}\n\n"
        f"{vk}"
    )


def refresh_local_choices() -> tuple[Any, Any, str]:
    items = scan_local_models()
    choices = ["(none)"] + items
    summary = "\n".join(items) if items else "(no local models in /data/models yet)"
    return gr.update(choices=choices), gr.update(choices=choices), summary


UPLOAD_BUFFER_HEAD = r"""<script>
(function() {
  if (window.__spacesUploadBufferInstalled) return;
  window.__spacesUploadBufferInstalled = true;

  var MAX_BUFFER_BYTES = 64 * 1024 * 1024;
  var RETRY_DELAYS_MS = [0, 150, 400, 800];
  var EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".heif": "image/heif"
  };

  function guessMime(name) {
    if (!name) return "";
    var dot = name.lastIndexOf(".");
    if (dot === -1) return "";
    return EXT_MIME[name.slice(dot).toLowerCase()] || "";
  }

  function readOnce(file) {
    if (typeof file.arrayBuffer === "function") {
      return file.arrayBuffer();
    }
    return new Promise(function(resolve, reject) {
      var reader = new FileReader();
      reader.onload = function() { resolve(reader.result); };
      reader.onerror = function() { reject(reader.error || new Error("FileReader failed")); };
      reader.readAsArrayBuffer(file);
    });
  }

  function readFileWithRetry(file) {
    var idx = 0;
    function attempt() {
      var delay = RETRY_DELAYS_MS[idx];
      idx += 1;
      return new Promise(function(resolve) {
        if (delay > 0) setTimeout(resolve, delay);
        else resolve();
      }).then(function() {
        return readOnce(file);
      }).catch(function(err) {
        if (idx < RETRY_DELAYS_MS.length) return attempt();
        throw err;
      });
    }
    return attempt();
  }

  // Gradio 5.50.0 unmounts <input type="file"> on upload start (before fetch reads it),
  // which causes NotReadableError / Failed to fetch on Android content:// URIs.
  // Detach selected files into RAM in the capture phase before Gradio handles the event.
  document.addEventListener("change", function(e) {
    var input = e.target;
    if (!input || input.tagName !== "INPUT" || String(input.type).toLowerCase() !== "file") return;
    if (input.dataset && input.dataset.spacesBuffered === "1") {
      delete input.dataset.spacesBuffered;
      return;
    }
    if (!input.files || !input.files.length || typeof DataTransfer === "undefined") return;

    var origFiles = Array.from(input.files);
    e.stopImmediatePropagation();

    Promise.all(origFiles.map(function(f) {
      if (f.size > MAX_BUFFER_BYTES) return f;
      return readFileWithRetry(f).then(function(buf) {
        return new File([buf], f.name || "upload.png", {
          type: f.type || guessMime(f.name),
          lastModified: f.lastModified || Date.now()
        });
      }).catch(function() {
        return f;
      });
    })).then(function(buffered) {
      try {
        var dt = new DataTransfer();
        buffered.forEach(function(f) { dt.items.add(f); });
        input.files = dt.files;
      } catch (err) {
        // Leave input.files as-is if the browser rejects reassignment.
      }
      if (!input.dataset) input.dataset = {};
      input.dataset.spacesBuffered = "1";
      input.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }, true);
})();
</script>"""


def build_ui() -> gr.Blocks:
    ensure_dirs()
    all_presets = load_all_presets()
    preset_names = list(all_presets.keys())
    default_preset = preset_names[0]
    local_choices = ["(none)"] + scan_local_models()

    with gr.Blocks(title="Video Gen Studio (Vulkan)", head=UPLOAD_BUFFER_HEAD) as demo:
        gr.Markdown(
            "# Open-Weight Video Gen Studio (I2V & T2V)\n"
            "Wan2.2 / Wan2.1 / custom GGUF video models via `stable-diffusion.cpp` Vulkan + `ffmpeg` H.264 MP4 output. "
            "Tuned for RX 6700 XT (12 GB VRAM) with CPU offload and tiled VAE."
        )

        with gr.Accordion("Shared VRAM & Auth Options", open=False):
            with gr.Row():
                offload_cb = gr.Checkbox(value=True, label="--offload-to-cpu (recommended)")
                tiling_cb = gr.Checkbox(value=True, label="--vae-tiling (256x256)")
                fa_cb = gr.Checkbox(value=True, label="Flash Attention (if supported)")
                max_vram_slider = gr.Slider(6, 11, value=9, step=1, label="--max-vram (GB)")
            with gr.Row():
                extra_flags_tb = gr.Textbox(label="Extra sd-cli flags")
                token_tb = gr.Textbox(
                    label="HF Token (optional, in-memory only)",
                    type="password",
                    placeholder="Only needed for gated repos",
                )

        with gr.Tabs():
            with gr.Tab("Image-to-Video (I2V)"):
                with gr.Row():
                    with gr.Column():
                        i2v_preset = gr.Dropdown(
                            choices=preset_names, value=default_preset, label="Video Preset"
                        )
                        i2v_local = gr.Dropdown(
                            choices=local_choices,
                            value="(none)",
                            label="Local Diffusion Model Override (/data/models)",
                        )
                        with gr.Row():
                            i2v_start = gr.Image(type="pil", label="Start Frame (--init-img)")
                            i2v_end = gr.Image(
                                type="pil", label="End Frame (optional, --end-img)"
                            )
                        i2v_prompt = gr.Textbox(
                            label="Motion / Scene Prompt",
                            lines=3,
                            placeholder="Describe camera movement and action…",
                        )
                        i2v_neg = gr.Textbox(label="Negative Prompt (optional)", lines=1)
                        with gr.Row():
                            i2v_res = gr.Dropdown(
                                RESOLUTION_CHOICES, value="704x480", label="Resolution"
                            )
                            i2v_frames = gr.Slider(
                                17, 81, value=33, step=4, label="Video Frames"
                            )
                            i2v_fps = gr.Slider(8, 24, value=16, step=1, label="FPS")
                        with gr.Row():
                            i2v_steps = gr.Slider(1, 50, value=20, step=1, label="Steps")
                            i2v_cfg = gr.Slider(1.0, 10.0, value=5.0, step=0.5, label="CFG")
                            i2v_shift = gr.Slider(
                                0.0, 12.0, value=5.0, step=0.5, label="Flow Shift"
                            )
                            i2v_seed = gr.Number(value=-1, precision=0, label="Seed (-1 random)")
                        i2v_btn = gr.Button("Generate I2V Clip", variant="primary")
                    with gr.Column():
                        i2v_out = gr.Video(label="Generated MP4")
                        i2v_log = gr.Textbox(label="sd-cli & ffmpeg Log", lines=16)

            with gr.Tab("Text-to-Video (T2V)"):
                with gr.Row():
                    with gr.Column():
                        t2v_preset = gr.Dropdown(
                            choices=preset_names, value=default_preset, label="Video Preset"
                        )
                        t2v_local = gr.Dropdown(
                            choices=local_choices,
                            value="(none)",
                            label="Local Diffusion Model Override (/data/models)",
                        )
                        t2v_prompt = gr.Textbox(
                            label="Prompt",
                            lines=3,
                            placeholder="Describe the video clip…",
                        )
                        t2v_neg = gr.Textbox(label="Negative Prompt (optional)", lines=1)
                        with gr.Row():
                            t2v_res = gr.Dropdown(
                                RESOLUTION_CHOICES, value="704x480", label="Resolution"
                            )
                            t2v_frames = gr.Slider(
                                17, 81, value=33, step=4, label="Video Frames"
                            )
                            t2v_fps = gr.Slider(8, 24, value=16, step=1, label="FPS")
                        with gr.Row():
                            t2v_steps = gr.Slider(1, 50, value=20, step=1, label="Steps")
                            t2v_cfg = gr.Slider(1.0, 10.0, value=5.0, step=0.5, label="CFG")
                            t2v_shift = gr.Slider(
                                0.0, 12.0, value=5.0, step=0.5, label="Flow Shift"
                            )
                            t2v_seed = gr.Number(value=-1, precision=0, label="Seed (-1 random)")
                        t2v_btn = gr.Button("Generate T2V Clip", variant="primary")
                    with gr.Column():
                        t2v_out = gr.Video(label="Generated MP4")
                        t2v_log = gr.Textbox(label="sd-cli & ffmpeg Log", lines=16)

            with gr.Tab("Plug-and-Play Models & Clips"):
                gr.Markdown("### Add Custom Video Preset (persisted to `/data/presets.json`)")
                with gr.Row():
                    p_name = gr.Textbox(label="Preset Name", placeholder="My Wan / LTX Model")
                    p_sampler = gr.Textbox(label="Sampler", value="euler")
                    p_steps = gr.Number(value=20, precision=0, label="Steps")
                    p_cfg = gr.Number(value=5.0, label="CFG")
                    p_shift = gr.Number(value=5.0, label="Flow Shift")
                with gr.Row():
                    p_m_repo = gr.Textbox(label="Diffusion Model HF Repo")
                    p_m_file = gr.Textbox(label="Diffusion Model File / Quant")
                    p_v_repo = gr.Textbox(label="VAE HF Repo")
                    p_v_file = gr.Textbox(label="VAE File")
                with gr.Row():
                    p_t5_repo = gr.Textbox(label="T5-XXL HF Repo")
                    p_t5_file = gr.Textbox(label="T5-XXL File")
                    p_llm_repo = gr.Textbox(label="LLM HF Repo (optional, e.g. LTX)")
                    p_llm_file = gr.Textbox(label="LLM File")
                p_save_btn = gr.Button("Save Video Preset", variant="primary")
                p_msg = gr.Markdown("")

                with gr.Row():
                    refresh_local_btn = gr.Button("Refresh Local /data/models")
                    refresh_clips_btn = gr.Button("Refresh Clips & Diagnostics")
                local_list_tb = gr.Textbox(
                    label="Local Models in /data/models",
                    lines=4,
                    value=lambda: "\n".join(scan_local_models()) or "(none yet)",
                )
                clips_tb = gr.Textbox(
                    label="Recent MP4 Clips (/data/outputs)",
                    lines=8,
                    value=list_recent_clips,
                )
                diag_tb = gr.Textbox(
                    label="Vulkan & sd-cli Diagnostics", lines=12, value=diagnostics_text
                )

        i2v_preset.change(
            preset_defaults,
            inputs=[i2v_preset],
            outputs=[i2v_steps, i2v_cfg, i2v_shift, i2v_frames, i2v_fps],
        )
        t2v_preset.change(
            preset_defaults,
            inputs=[t2v_preset],
            outputs=[t2v_steps, t2v_cfg, t2v_shift, t2v_frames, t2v_fps],
        )

        i2v_btn.click(
            handle_i2v,
            inputs=[
                i2v_preset,
                i2v_local,
                i2v_start,
                i2v_end,
                i2v_prompt,
                i2v_neg,
                i2v_res,
                i2v_frames,
                i2v_fps,
                i2v_steps,
                i2v_cfg,
                i2v_shift,
                i2v_seed,
                offload_cb,
                tiling_cb,
                fa_cb,
                max_vram_slider,
                extra_flags_tb,
                token_tb,
            ],
            outputs=[i2v_out, i2v_log],
        )

        t2v_btn.click(
            handle_t2v,
            inputs=[
                t2v_preset,
                t2v_local,
                t2v_prompt,
                t2v_neg,
                t2v_res,
                t2v_frames,
                t2v_fps,
                t2v_steps,
                t2v_cfg,
                t2v_shift,
                t2v_seed,
                offload_cb,
                tiling_cb,
                fa_cb,
                max_vram_slider,
                extra_flags_tb,
                token_tb,
            ],
            outputs=[t2v_out, t2v_log],
        )

        p_save_btn.click(
            save_custom_preset,
            inputs=[
                p_name,
                p_m_repo,
                p_m_file,
                p_v_repo,
                p_v_file,
                p_t5_repo,
                p_t5_file,
                p_llm_repo,
                p_llm_file,
                p_sampler,
                p_steps,
                p_cfg,
                p_shift,
            ],
            outputs=[i2v_preset, t2v_preset, p_msg],
        )
        refresh_local_btn.click(
            refresh_local_choices,
            outputs=[i2v_local, t2v_local, local_list_tb],
        )
        refresh_clips_btn.click(
            lambda: (list_recent_clips(), diagnostics_text()),
            outputs=[clips_tb, diag_tb],
        )

    return demo


if __name__ == "__main__":
    app = build_ui()
    app.queue()
    app.launch(
        server_name=os.environ.get("GRADIO_SERVER_NAME", "0.0.0.0"),
        server_port=int(os.environ.get("GRADIO_SERVER_PORT", "7860")),
        allowed_paths=[str(DATA_DIR)],
    )
