"""Uncensored plug-and-play image editor & T2I studio (stable-diffusion.cpp Vulkan)."""

from __future__ import annotations

import json
import os
import random
import re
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

RUN_LOCK = threading.Lock()

RESOLUTION_CHOICES = [
    "512x512",
    "768x768",
    "1024x1024",
    "832x1216",
    "1216x832",
]

DEFAULT_PRESETS: dict[str, dict[str, Any]] = {
    "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)": {
        "mode": "edit",
        "kind": "diffusion_model",
        "model_repo": "QuantStack/FLUX.1-Kontext-dev-GGUF",
        "model_file": "Q4_K_S",
        "vae_repo": "ffxvs/vae-flux",
        "vae_file": "ae.safetensors",
        "clip_l_repo": "comfyanonymous/flux_text_encoders",
        "clip_l_file": "clip_l.safetensors",
        "t5xxl_repo": "city96/t5-v1_1-xxl-encoder-gguf",
        "t5xxl_file": "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
        "llm_repo": "",
        "llm_file": "",
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": "",
        "lora_file": "",
        "lora_scale": 1.0,
        "cfg_scale": 1.0,
        "guidance": 2.5,
        "steps": 20,
        "sampler": "euler",
        "extra_model_args": "",
    },
    "Qwen-Image-Edit-2511 (Q4_K_M, Multimodal Edit)": {
        "mode": "edit",
        "kind": "diffusion_model",
        "model_repo": "unsloth/Qwen-Image-Edit-2511-GGUF",
        "model_file": "Q4_K_M",
        "vae_repo": "Comfy-Org/Qwen-Image_ComfyUI",
        "vae_file": "split_files/vae/qwen_image_vae.safetensors",
        "clip_l_repo": "",
        "clip_l_file": "",
        "t5xxl_repo": "",
        "t5xxl_file": "",
        "llm_repo": "unsloth/Qwen2.5-VL-7B-Instruct-GGUF",
        "llm_file": "Q4_K_M",
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": "",
        "lora_file": "",
        "lora_scale": 1.0,
        "cfg_scale": 2.5,
        "guidance": 0.0,
        "steps": 20,
        "sampler": "euler",
        "extra_model_args": "qwen_image_zero_cond_t=true",
    },
    "Qwen-Image-Edit-2511 + MCNL NSFW LoRA (Q4_K_M, Multimodal Edit)": {
        "mode": "edit",
        "kind": "diffusion_model",
        "model_repo": "unsloth/Qwen-Image-Edit-2511-GGUF",
        "model_file": "Q4_K_M",
        "vae_repo": "Comfy-Org/Qwen-Image_ComfyUI",
        "vae_file": "split_files/vae/qwen_image_vae.safetensors",
        "clip_l_repo": "",
        "clip_l_file": "",
        "t5xxl_repo": "",
        "t5xxl_file": "",
        "llm_repo": "unsloth/Qwen2.5-VL-7B-Instruct-GGUF",
        "llm_file": "Q4_K_M",
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora",
        "lora_file": "qwen-image-edit-plus-nsfw-lora.safetensors",
        "lora_scale": 1.0,
        "cfg_scale": 2.5,
        "guidance": 0.0,
        "steps": 20,
        "sampler": "euler",
        "extra_model_args": "qwen_image_zero_cond_t=true",
    },
    "Ideogram 4.6 dev + 3-Step Distill LoRA (Q4_K_M, Fast Edit & T2I)": {
        "mode": "both",
        "kind": "diffusion_model",
        "model_repo": "leejet/Ideogram-4.6-dev-GGUF",
        "model_file": "ideogram_4.6-Q4_K_M.gguf",
        "vae_repo": "Comfy-Org/flux2-dev",
        "vae_file": "split_files/vae/flux2-vae.safetensors",
        "clip_l_repo": "",
        "clip_l_file": "",
        "t5xxl_repo": "",
        "t5xxl_file": "",
        "llm_repo": "unsloth/Qwen3-VL-8B-Instruct-GGUF",
        "llm_file": "Qwen3-VL-8B-Instruct-Q4_K_M.gguf",
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": "lvladikov/Ideogram-4.6-dev-Distill-3steps-eDMD-LADD-LoRA",
        "lora_file": "ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors",
        "lora_scale": 1.0,
        "cfg_scale": 1.0,
        "guidance": 0.0,
        "steps": 3,
        "sampler": "euler",
        "extra_model_args": "",
    },
    "Ideogram 4.6 dev (Q4_K_M, 12-Step Edit & T2I)": {
        "mode": "both",
        "kind": "diffusion_model",
        "model_repo": "leejet/Ideogram-4.6-dev-GGUF",
        "model_file": "ideogram_4.6-Q4_K_M.gguf",
        "vae_repo": "Comfy-Org/flux2-dev",
        "vae_file": "split_files/vae/flux2-vae.safetensors",
        "clip_l_repo": "",
        "clip_l_file": "",
        "t5xxl_repo": "",
        "t5xxl_file": "",
        "llm_repo": "unsloth/Qwen3-VL-8B-Instruct-GGUF",
        "llm_file": "Qwen3-VL-8B-Instruct-Q4_K_M.gguf",
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": "",
        "lora_file": "",
        "lora_scale": 1.0,
        "cfg_scale": 1.0,
        "guidance": 0.0,
        "steps": 12,
        "sampler": "euler",
        "extra_model_args": "",
    },
    "Chroma Unlocked (Q4_K_M, Uncensored T2I)": {
        "mode": "t2i",
        "kind": "diffusion_model",
        "model_repo": "silveroxides/Chroma-GGUF",
        "model_file": "q4_k_m",
        "vae_repo": "ffxvs/vae-flux",
        "vae_file": "ae.safetensors",
        "clip_l_repo": "",
        "clip_l_file": "",
        "t5xxl_repo": "city96/t5-v1_1-xxl-encoder-gguf",
        "t5xxl_file": "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
        "llm_repo": "",
        "llm_file": "",
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": "",
        "lora_file": "",
        "lora_scale": 1.0,
        "cfg_scale": 4.0,
        "guidance": 0.0,
        "steps": 24,
        "sampler": "euler",
        "extra_model_args": "",
    },
    "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)": {
        "mode": "t2i",
        "kind": "diffusion_model",
        "model_repo": "city96/FLUX.1-schnell-gguf",
        "model_file": "Q4_K_S",
        "vae_repo": "ffxvs/vae-flux",
        "vae_file": "ae.safetensors",
        "clip_l_repo": "comfyanonymous/flux_text_encoders",
        "clip_l_file": "clip_l.safetensors",
        "t5xxl_repo": "city96/t5-v1_1-xxl-encoder-gguf",
        "t5xxl_file": "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
        "llm_repo": "",
        "llm_file": "",
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": "",
        "lora_file": "",
        "lora_scale": 1.0,
        "cfg_scale": 1.0,
        "guidance": 0.0,
        "steps": 4,
        "sampler": "euler",
        "extra_model_args": "",
    },
    "Custom Local Checkpoint (/data/models)": {
        "mode": "both",
        "kind": "checkpoint",
        "model_repo": "",
        "model_file": "",
        "vae_repo": "",
        "vae_file": "",
        "clip_l_repo": "",
        "clip_l_file": "",
        "t5xxl_repo": "",
        "t5xxl_file": "",
        "llm_repo": "",
        "llm_file": "",
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": "",
        "lora_file": "",
        "lora_scale": 1.0,
        "cfg_scale": 5.5,
        "guidance": 0.0,
        "steps": 24,
        "sampler": "euler_a",
        "extra_model_args": "",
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
    "--offload-to-cpu",
    "--vae-tiling",
    "--diffusion-fa",
    "--flash-attn",
    "--ref-image",
    "--init-img",
    "--mask",
    "--model-args",
    "--guidance",
    "--flow-shift",
    "--max-vram",
    "--lora-model-dir",
    "--lora-apply-mode",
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


def list_gallery_images(limit: int = 24) -> list[str]:
    ensure_dirs()
    files = sorted(
        (p for p in OUTPUTS_DIR.glob("*.png") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return [str(p) for p in files[:limit]]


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
            non_mmproj = [f for f in matches if "mmproj" not in f.lower()]
            candidates = non_mmproj if non_mmproj and "mmproj" not in hint_low else matches
            ver_pat = re.compile(r"-v(\d+(?:\.\d+)*)")
            if any(ver_pat.search(c.lower()) for c in candidates):
                def _ver_key(name: str) -> tuple[tuple[int, ...], int, str]:
                    m = ver_pat.search(name.lower())
                    ver = tuple(int(p) for p in m.group(1).split(".")) if m else ()
                    return (ver, -len(name), name)

                candidates.sort(key=_ver_key, reverse=True)
            else:
                candidates.sort(key=lambda s: (len(s), s))
            return candidates[0]

    fallback = [
        f
        for f in files
        if f.lower().endswith((".gguf", ".safetensors")) and "mmproj" not in f.lower()
    ]
    if not fallback:
        raise ValueError(f"Could not find matching weight '{clean_hint}' in {clean_repo}.")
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
    if not file_hint.strip() and not repo_id.strip():
        return None
    # Allow direct local path under /data/models/
    if not repo_id.strip():
        candidate = MODELS_DIR / file_hint.strip()
        if not candidate.is_file():
            candidate = Path(file_hint.strip())
        if not candidate.is_file():
            raise FileNotFoundError(f"Local {label} file not found: {file_hint}")
        log_lines.append(f"[local] {label}: {candidate}")
        yield "\n".join(log_lines)
        return str(candidate)

    log_lines.append(f"[hf] resolving {label}: {repo_id.strip()} ({file_hint.strip() or 'auto'})…")
    yield "\n".join(log_lines)
    exact = resolve_repo_file(repo_id, file_hint, token)
    log_lines[-1] = f"[hf] {label}: {repo_id.strip()} :: {exact}"
    local_path = yield from _download_with_progress(repo_id, exact, token, log_lines, label)
    return local_path


def parse_resolution(res_str: str) -> tuple[int, int]:
    parts = res_str.lower().split("x", 1)
    return int(parts[0]), int(parts[1])


def append_vram_flags(
    cmd: list[str], offload_cpu: bool, vae_tiling: bool, use_fa: bool
) -> None:
    if offload_cpu and "--offload-to-cpu" in SUPPORTED_FLAGS:
        cmd.append("--offload-to-cpu")
    if vae_tiling and "--vae-tiling" in SUPPORTED_FLAGS:
        cmd.append("--vae-tiling")
    if use_fa:
        if "--diffusion-fa" in SUPPORTED_FLAGS:
            cmd.append("--diffusion-fa")
        elif "--flash-attn" in SUPPORTED_FLAGS:
            cmd.extend(["--flash-attn", "on"])


def save_output_with_meta(src_png: Path, meta: dict[str, Any]) -> Path:
    ensure_dirs()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_png = OUTPUTS_DIR / f"{stamp}-{meta.get('seed', 0)}.png"
    out_json = out_png.with_suffix(".json")
    out_png.write_bytes(src_png.read_bytes())
    out_json.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return out_png


def run_sd_cli(
    preset_name: str,
    local_ckpt: str,
    task: str,
    prompt: str,
    negative_prompt: str,
    resolution: str,
    steps: int,
    cfg_scale: float,
    guidance: float,
    seed: int,
    strength: float,
    offload_cpu: bool,
    vae_tiling: bool,
    use_fa: bool,
    extra_flags: str,
    token: str,
    ref_image: Image.Image | None = None,
    init_image: Image.Image | None = None,
    mask_image: Image.Image | None = None,
) -> Iterator[tuple[str | None, str]]:
    if not prompt.strip():
        yield None, "Enter a prompt."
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
    log_lines: list[str] = [f"[spaces] task={task} preset='{preset_name}' seed={actual_seed}"]
    yield None, "\n".join(log_lines)

    if not RUN_LOCK.acquire(blocking=False):
        log_lines.append("[spaces] Another job is running; waiting for GPU lock…")
        yield None, "\n".join(log_lines)
        RUN_LOCK.acquire()

    try:
        with tempfile.TemporaryDirectory(prefix="sd-space-") as tmpdir:
            tmp = Path(tmpdir)
            out_tmp = tmp / "out.png"
            try:
                cmd = [SD_CLI_BIN]
                extra_components = [
                    (arg, repo_k, file_k, label)
                    for arg, repo_k, file_k, label in [
                        ("--vae", "vae_repo", "vae_file", "vae"),
                        ("--clip_l", "clip_l_repo", "clip_l_file", "clip_l"),
                        ("--t5xxl", "t5xxl_repo", "t5xxl_file", "t5xxl"),
                        ("--llm", "llm_repo", "llm_file", "llm"),
                        ("--llm_vision", "llm_vision_repo", "llm_vision_file", "llm_vision"),
                    ]
                    if preset.get(repo_k, "").strip() or preset.get(file_k, "").strip()
                ]
                lora_repo = str(preset.get("lora_repo", "")).strip()
                lora_file = str(preset.get("lora_file", "")).strip()
                lora_scale = float(preset.get("lora_scale", 1.0))
                has_lora = bool((lora_repo or lora_file) and lora_scale != 0.0)
                total_steps = (
                    (0 if (local_ckpt and local_ckpt != "(none)") else 1)
                    + len(extra_components)
                    + (1 if has_lora else 0)
                )
                step_num = 0
                effective_prompt = prompt.strip()

                # Handle local checkpoint override or preset components
                if local_ckpt and local_ckpt != "(none)":
                    ckpt_path = MODELS_DIR / local_ckpt
                    if not ckpt_path.is_file():
                        yield None, f"Local checkpoint not found: {ckpt_path}"
                        return
                    if preset.get("kind") == "checkpoint":
                        cmd.extend(["-m", str(ckpt_path)])
                    else:
                        cmd.extend(["--diffusion-model", str(ckpt_path)])
                    log_lines.append(f"[local] model: {ckpt_path}")
                    yield None, "\n".join(log_lines)
                else:
                    if preset.get("kind") == "checkpoint":
                        yield (
                            None,
                            "Select a local file in /data/models/ or choose a Hugging Face preset.",
                        )
                        return
                    step_num += 1
                    dl_gen = fetch_component_iter(
                        preset.get("model_repo", ""),
                        preset.get("model_file", ""),
                        token,
                        log_lines,
                        f"diffusion_model ({step_num}/{total_steps})",
                    )
                    main_model: str | None = None
                    try:
                        while True:
                            yield None, next(dl_gen)
                    except StopIteration as stop:
                        main_model = stop.value
                    if not main_model:
                        yield None, "Preset is missing diffusion model configuration."
                        return
                    cmd.extend(["--diffusion-model", main_model])

                for arg, repo_k, file_k, comp_label in extra_components:
                    step_num += 1
                    dl_gen = fetch_component_iter(
                        preset.get(repo_k, ""),
                        preset.get(file_k, ""),
                        token,
                        log_lines,
                        f"{comp_label} ({step_num}/{total_steps})",
                    )
                    comp_path: str | None = None
                    try:
                        while True:
                            yield None, next(dl_gen)
                    except StopIteration as stop:
                        comp_path = stop.value
                    if comp_path:
                        cmd.extend([arg, comp_path])

                if has_lora:
                    if "--lora-model-dir" not in SUPPORTED_FLAGS:
                        log_lines.append(
                            "[error] sd-cli binary does not report --lora-model-dir support; "
                            "cannot apply preset LoRA."
                        )
                        yield None, "\n".join(log_lines)
                        return
                    step_num += 1
                    dl_gen = fetch_component_iter(
                        lora_repo,
                        lora_file,
                        token,
                        log_lines,
                        f"lora ({step_num}/{total_steps})",
                    )
                    lora_path: str | None = None
                    try:
                        while True:
                            yield None, next(dl_gen)
                    except StopIteration as stop:
                        lora_path = stop.value
                    if lora_path:
                        lora_dir = tmp / "loras"
                        lora_dir.mkdir(parents=True, exist_ok=True)
                        safe_name = re.sub(r"[:<>]+", "_", Path(lora_path).name)
                        staged_lora = lora_dir / safe_name
                        staged_lora.symlink_to(Path(os.path.abspath(lora_path)))
                        cmd.extend(["--lora-model-dir", str(lora_dir)])
                        lora_stem = staged_lora.stem
                        if not re.search(
                            rf"<lora:{re.escape(lora_stem)}:",
                            effective_prompt,
                            flags=re.IGNORECASE,
                        ):
                            effective_prompt = (
                                f"{effective_prompt} <lora:{lora_stem}:{lora_scale:.2f}>"
                            )

                if ref_image is not None:
                    ref_path = tmp / "ref.png"
                    ref_image.convert("RGB").save(ref_path)
                    ref_flag = "--ref-image" if "--ref-image" in SUPPORTED_FLAGS else "-r"
                    cmd.extend([ref_flag, str(ref_path)])

                if init_image is not None:
                    init_path = tmp / "init.png"
                    init_image.convert("RGB").save(init_path)
                    init_flag = "--init-img" if "--init-img" in SUPPORTED_FLAGS else "-i"
                    cmd.extend([init_flag, str(init_path), "--strength", f"{float(strength):.2f}"])

                if mask_image is not None and "--mask" in SUPPORTED_FLAGS:
                    mask_path = tmp / "mask.png"
                    mask_image.convert("L").save(mask_path)
                    cmd.extend(["--mask", str(mask_path)])

                cmd.extend(
                    [
                        "-p",
                        effective_prompt,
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
                        str(out_tmp),
                    ]
                )
                if negative_prompt.strip():
                    cmd.extend(["-n", negative_prompt.strip()])
                if float(guidance) > 0 and "--guidance" in SUPPORTED_FLAGS:
                    cmd.extend(["--guidance", f"{float(guidance):.2f}"])
                model_args = str(preset.get("extra_model_args", "")).strip()
                if model_args and "--model-args" in SUPPORTED_FLAGS:
                    cmd.extend(["--model-args", model_args])

                append_vram_flags(cmd, offload_cpu, vae_tiling, use_fa)

                if extra_flags.strip():
                    cmd.extend(shlex.split(extra_flags))

                log_lines.append(f"[exec] {' '.join(cmd)}")
                yield None, "\n".join(log_lines)
                t0 = time.perf_counter()
                env = os.environ.copy()
                env["HF_HOME"] = str(HF_CACHE_DIR)
                sub_gen = _stream_subprocess(cmd, env, log_lines, timeout=900)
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

                if rc != 0 or not out_tmp.is_file():
                    yield None, "\n".join(log_lines)
                    return

                meta: dict[str, Any] = {
                    "task": task,
                    "preset": preset_name,
                    "prompt": prompt.strip(),
                    "negative_prompt": negative_prompt.strip(),
                    "width": width,
                    "height": height,
                    "steps": int(steps),
                    "cfg_scale": float(cfg_scale),
                    "guidance": float(guidance),
                    "strength": float(strength),
                    "seed": actual_seed,
                    "elapsed_sec": round(elapsed, 2),
                }
                if has_lora:
                    meta.update(
                        {
                            "lora_repo": lora_repo,
                            "lora_file": lora_file,
                            "lora_scale": lora_scale,
                        }
                    )
                saved = save_output_with_meta(out_tmp, meta)
                log_lines.append(f"[saved] {saved}")
                yield str(saved), "\n".join(log_lines)
            except Exception as exc:
                log_lines.append(f"[error] {exc}")
                yield None, "\n".join(log_lines)
    finally:
        RUN_LOCK.release()


def extract_editor_images(
    editor_val: dict[str, Any] | Image.Image | None,
) -> tuple[Image.Image | None, Image.Image | None]:
    if editor_val is None:
        return None, None
    if isinstance(editor_val, Image.Image):
        return editor_val.convert("RGB"), None
    bg = editor_val.get("background")
    if bg is None:
        bg = editor_val.get("composite")
    if bg is None:
        return None, None
    base_img = bg.convert("RGB")
    layers = editor_val.get("layers") or []
    if not layers:
        return base_img, None

    mask = Image.new("L", base_img.size, 0)
    has_strokes = False
    for layer in layers:
        if layer is None:
            continue
        rgba = layer.convert("RGBA")
        if rgba.size != base_img.size:
            rgba = rgba.resize(base_img.size)
        alpha = rgba.getchannel("A")
        if alpha.getbbox() is not None:
            has_strokes = True
            binary = alpha.point(lambda a: 255 if a > 10 else 0)
            mask = Image.composite(Image.new("L", base_img.size, 255), mask, binary)
    return base_img, (mask if has_strokes else None)


def handle_inpaint(
    editor_val: Any,
    preset_name: str,
    local_ckpt: str,
    prompt: str,
    negative_prompt: str,
    resolution: str,
    steps: int,
    cfg_scale: float,
    guidance: float,
    seed: int,
    strength: float,
    offload_cpu: bool,
    vae_tiling: bool,
    use_fa: bool,
    extra_flags: str,
    token: str,
) -> Iterator[tuple[str | None, str]]:
    init_img, mask_img = extract_editor_images(editor_val)
    if init_img is None:
        yield None, "Upload a base image into the editor canvas first."
        return
    task = "inpaint" if mask_img is not None else "img2img"
    yield from run_sd_cli(
        preset_name=preset_name,
        local_ckpt=local_ckpt,
        task=task,
        prompt=prompt,
        negative_prompt=negative_prompt,
        resolution=resolution,
        steps=steps,
        cfg_scale=cfg_scale,
        guidance=guidance,
        seed=seed,
        strength=strength,
        offload_cpu=offload_cpu,
        vae_tiling=vae_tiling,
        use_fa=use_fa,
        extra_flags=extra_flags,
        token=token,
        init_image=init_img,
        mask_image=mask_img,
    )


def handle_edit(
    preset: str,
    local: str,
    img: Image.Image | None,
    prompt: str,
    neg: str,
    res: str,
    steps: int,
    cfg: float,
    guid: float,
    seed: int,
    off: bool,
    tile: bool,
    fa: bool,
    extra: str,
    tok: str,
) -> Iterator[tuple[str | None, str]]:
    yield from run_sd_cli(
        preset_name=preset,
        local_ckpt=local,
        task="edit",
        prompt=prompt,
        negative_prompt=neg,
        resolution=res,
        steps=steps,
        cfg_scale=cfg,
        guidance=guid,
        seed=seed,
        strength=1.0,
        offload_cpu=off,
        vae_tiling=tile,
        use_fa=fa,
        extra_flags=extra,
        token=tok,
        ref_image=img,
    )


def handle_t2i(
    preset: str,
    local: str,
    prompt: str,
    neg: str,
    res: str,
    steps: int,
    cfg: float,
    guid: float,
    seed: int,
    off: bool,
    tile: bool,
    fa: bool,
    extra: str,
    tok: str,
) -> Iterator[tuple[str | None, str]]:
    yield from run_sd_cli(
        preset_name=preset,
        local_ckpt=local,
        task="t2i",
        prompt=prompt,
        negative_prompt=neg,
        resolution=res,
        steps=steps,
        cfg_scale=cfg,
        guidance=guid,
        seed=seed,
        strength=1.0,
        offload_cpu=off,
        vae_tiling=tile,
        use_fa=fa,
        extra_flags=extra,
        token=tok,
    )


def save_custom_preset(
    name: str,
    mode: str,
    kind: str,
    model_repo: str,
    model_file: str,
    vae_repo: str,
    vae_file: str,
    clip_l_repo: str,
    clip_l_file: str,
    t5xxl_repo: str,
    t5xxl_file: str,
    llm_repo: str,
    llm_file: str,
    sampler: str,
    steps: int,
    cfg_scale: float,
    guidance: float,
    extra_model_args: str,
    lora_repo: str = "",
    lora_file: str = "",
    lora_scale: float = 1.0,
) -> tuple[Any, Any, Any, str]:
    clean = name.strip()
    if not clean:
        return gr.update(), gr.update(), gr.update(), "Enter a preset name."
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
        "mode": mode,
        "kind": kind,
        "model_repo": model_repo.strip(),
        "model_file": model_file.strip(),
        "vae_repo": vae_repo.strip(),
        "vae_file": vae_file.strip(),
        "clip_l_repo": clip_l_repo.strip(),
        "clip_l_file": clip_l_file.strip(),
        "t5xxl_repo": t5xxl_repo.strip(),
        "t5xxl_file": t5xxl_file.strip(),
        "llm_repo": llm_repo.strip(),
        "llm_file": llm_file.strip(),
        "llm_vision_repo": "",
        "llm_vision_file": "",
        "lora_repo": lora_repo.strip(),
        "lora_file": lora_file.strip(),
        "lora_scale": float(lora_scale),
        "sampler": sampler.strip() or "euler",
        "steps": int(steps),
        "cfg_scale": float(cfg_scale),
        "guidance": float(guidance),
        "extra_model_args": extra_model_args.strip(),
    }
    PRESETS_FILE.write_text(json.dumps(custom, indent=2) + "\n", encoding="utf-8")
    names = list(load_all_presets().keys())
    return (
        gr.update(choices=names, value=clean),
        gr.update(choices=names, value=clean),
        gr.update(choices=names, value=clean),
        f"Saved preset '{clean}' to {PRESETS_FILE}.",
    )


def preset_defaults(preset_name: str) -> tuple[float, float, int]:
    p = load_all_presets().get(preset_name, {})
    return (
        float(p.get("cfg_scale", 1.0)),
        float(p.get("guidance", 0.0)),
        int(p.get("steps", 20)),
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


def refresh_local_choices() -> tuple[Any, Any, Any, str]:
    items = scan_local_models()
    choices = ["(none)"] + items
    summary = "\n".join(items) if items else "(no local models in /data/models yet)"
    return (
        gr.update(choices=choices),
        gr.update(choices=choices),
        gr.update(choices=choices),
        summary,
    )


def send_image_to_editor(img_path: str | None) -> Any:
    if not img_path or not Path(img_path).is_file():
        return gr.update()
    return Image.open(img_path).convert("RGB")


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
    local_choices = ["(none)"] + scan_local_models()

    with gr.Blocks(title="Image Edit & T2I Studio (Vulkan)", head=UPLOAD_BUFFER_HEAD) as demo:
        gr.Markdown(
            "# Uncensored Image Edit & T2I Studio\n"
            "Zero safety checkers · `stable-diffusion.cpp` Vulkan backend tuned for RX 6700 XT (12 GB VRAM). "
            "Shared FLUX/T5/VAE weights cache once in `HF_HOME` on NVMe."
        )

        with gr.Accordion("Shared VRAM & Auth Options", open=False):
            with gr.Row():
                offload_cb = gr.Checkbox(value=True, label="--offload-to-cpu (recommended for 12 GB)")
                tiling_cb = gr.Checkbox(value=True, label="--vae-tiling")
                fa_cb = gr.Checkbox(value=True, label="Flash Attention (if supported)")
            with gr.Row():
                extra_flags_tb = gr.Textbox(
                    label="Extra sd-cli flags",
                    placeholder="e.g. --flow-shift 3.0",
                )
                token_tb = gr.Textbox(
                    label="HF Token (optional, in-memory only)",
                    type="password",
                    placeholder="Only needed for gated repos",
                )

        with gr.Tabs():
            with gr.Tab("Instruction Image Editor"):
                with gr.Row():
                    with gr.Column():
                        edit_preset = gr.Dropdown(
                            choices=preset_names,
                            value="FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)",
                            label="Edit Preset",
                        )
                        edit_local = gr.Dropdown(
                            choices=local_choices,
                            value="(none)",
                            label="Local Model Override (/data/models)",
                        )
                        edit_in = gr.Image(type="pil", label="Input Reference Image")
                        edit_prompt = gr.Textbox(
                            label="Edit Instruction",
                            lines=3,
                            placeholder="Describe the edit to make…",
                        )
                        edit_neg = gr.Textbox(label="Negative Prompt (optional)", lines=1)
                        with gr.Row():
                            edit_res = gr.Dropdown(RESOLUTION_CHOICES, value="768x768", label="Resolution")
                            edit_steps = gr.Slider(1, 50, value=20, step=1, label="Steps")
                            edit_cfg = gr.Slider(0.5, 12.0, value=1.0, step=0.5, label="CFG")
                            edit_guid = gr.Slider(0.0, 10.0, value=2.5, step=0.5, label="Guidance")
                            edit_seed = gr.Number(value=-1, precision=0, label="Seed (-1 random)")
                        edit_btn = gr.Button("Run Edit", variant="primary")
                    with gr.Column():
                        edit_out = gr.Image(type="filepath", label="Edited Output", interactive=False)
                        use_next_btn = gr.Button("Use Output as Next Input")
                        edit_log = gr.Textbox(label="sd-cli Log", lines=14)

            with gr.Tab("Mask Inpaint & Img2Img"):
                with gr.Row():
                    with gr.Column():
                        inp_preset = gr.Dropdown(
                            choices=preset_names,
                            value="Custom Local Checkpoint (/data/models)",
                            label="Preset",
                        )
                        inp_local = gr.Dropdown(
                            choices=local_choices,
                            value="(none)",
                            label="Local Checkpoint (/data/models)",
                        )
                        inp_editor = gr.ImageEditor(
                            type="pil",
                            label="Draw Mask Over Region to Edit (leave blank for Img2Img)",
                        )
                        inp_prompt = gr.Textbox(label="Prompt", lines=2)
                        inp_neg = gr.Textbox(label="Negative Prompt (optional)", lines=1)
                        with gr.Row():
                            inp_res = gr.Dropdown(RESOLUTION_CHOICES, value="768x768", label="Resolution")
                            inp_strength = gr.Slider(0.1, 1.0, value=0.75, step=0.05, label="Strength")
                            inp_steps = gr.Slider(1, 50, value=24, step=1, label="Steps")
                            inp_cfg = gr.Slider(0.5, 12.0, value=5.5, step=0.5, label="CFG")
                            inp_guid = gr.Slider(0.0, 10.0, value=0.0, step=0.5, label="Guidance")
                            inp_seed = gr.Number(value=-1, precision=0, label="Seed (-1 random)")
                        inp_btn = gr.Button("Run Inpaint / Img2Img", variant="primary")
                    with gr.Column():
                        inp_out = gr.Image(type="filepath", label="Result")
                        inp_log = gr.Textbox(label="sd-cli Log", lines=14)

            with gr.Tab("Text-to-Image"):
                with gr.Row():
                    with gr.Column():
                        t2i_preset = gr.Dropdown(
                            choices=preset_names,
                            value="Chroma Unlocked (Q4_K_M, Uncensored T2I)",
                            label="T2I Preset",
                        )
                        t2i_local = gr.Dropdown(
                            choices=local_choices,
                            value="(none)",
                            label="Local Checkpoint Override (/data/models)",
                        )
                        t2i_prompt = gr.Textbox(label="Prompt", lines=3)
                        t2i_neg = gr.Textbox(label="Negative Prompt (optional)", lines=1)
                        with gr.Row():
                            t2i_res = gr.Dropdown(RESOLUTION_CHOICES, value="1024x1024", label="Resolution")
                            t2i_steps = gr.Slider(1, 50, value=24, step=1, label="Steps")
                            t2i_cfg = gr.Slider(0.5, 12.0, value=4.0, step=0.5, label="CFG")
                            t2i_guid = gr.Slider(0.0, 10.0, value=0.0, step=0.5, label="Guidance")
                            t2i_seed = gr.Number(value=-1, precision=0, label="Seed (-1 random)")
                        t2i_btn = gr.Button("Generate Image", variant="primary")
                    with gr.Column():
                        t2i_out = gr.Image(type="filepath", label="Generated Output", interactive=False)
                        send_to_edit_btn = gr.Button("Send Output to Instruction Editor")
                        t2i_log = gr.Textbox(label="sd-cli Log", lines=14)

            with gr.Tab("Plug-and-Play Models & Gallery"):
                gr.Markdown("### Add Custom Preset (persisted to `/data/presets.json`)")
                with gr.Row():
                    p_name = gr.Textbox(label="Preset Name", placeholder="My Custom FLUX / SDXL")
                    p_mode = gr.Dropdown(["edit", "t2i", "both"], value="both", label="Mode")
                    p_kind = gr.Dropdown(["diffusion_model", "checkpoint"], value="diffusion_model", label="Kind")
                    p_sampler = gr.Textbox(label="Sampler", value="euler")
                with gr.Row():
                    p_m_repo = gr.Textbox(label="Model HF Repo")
                    p_m_file = gr.Textbox(label="Model File / Quant Hint")
                    p_v_repo = gr.Textbox(label="VAE HF Repo")
                    p_v_file = gr.Textbox(label="VAE File")
                with gr.Row():
                    p_cl_repo = gr.Textbox(label="CLIP-L Repo")
                    p_cl_file = gr.Textbox(label="CLIP-L File")
                    p_t5_repo = gr.Textbox(label="T5-XXL Repo")
                    p_t5_file = gr.Textbox(label="T5-XXL File")
                with gr.Row():
                    p_llm_repo = gr.Textbox(label="LLM Repo (Qwen-Edit)")
                    p_llm_file = gr.Textbox(label="LLM File / Quant")
                    p_args = gr.Textbox(label="Extra --model-args")
                with gr.Row():
                    p_lora_repo = gr.Textbox(label="LoRA HF Repo (optional)")
                    p_lora_file = gr.Textbox(label="LoRA File (optional)")
                    p_lora_scale = gr.Number(value=1.0, label="LoRA Scale")
                with gr.Row():
                    p_steps = gr.Number(value=20, precision=0, label="Steps")
                    p_cfg = gr.Number(value=1.0, label="CFG")
                    p_guid = gr.Number(value=0.0, label="Guidance")
                    p_save_btn = gr.Button("Save Preset", variant="primary")
                p_msg = gr.Markdown("")

                with gr.Row():
                    refresh_local_btn = gr.Button("Refresh Local /data/models")
                    refresh_gallery_btn = gr.Button("Refresh Gallery & Diagnostics")
                local_list_tb = gr.Textbox(
                    label="Local Models in /data/models",
                    lines=5,
                    value=lambda: "\n".join(scan_local_models()) or "(none yet)",
                )
                gallery = gr.Gallery(
                    label="Recent Outputs (/data/outputs)",
                    value=list_gallery_images,
                    columns=4,
                    height=320,
                )
                diag_tb = gr.Textbox(label="Vulkan & sd-cli Diagnostics", lines=12, value=diagnostics_text)

        edit_preset.change(
            preset_defaults,
            inputs=[edit_preset],
            outputs=[edit_cfg, edit_guid, edit_steps],
        )
        t2i_preset.change(
            preset_defaults,
            inputs=[t2i_preset],
            outputs=[t2i_cfg, t2i_guid, t2i_steps],
        )
        inp_preset.change(
            preset_defaults,
            inputs=[inp_preset],
            outputs=[inp_cfg, inp_guid, inp_steps],
        )

        edit_btn.click(
            handle_edit,
            inputs=[
                edit_preset,
                edit_local,
                edit_in,
                edit_prompt,
                edit_neg,
                edit_res,
                edit_steps,
                edit_cfg,
                edit_guid,
                edit_seed,
                offload_cb,
                tiling_cb,
                fa_cb,
                extra_flags_tb,
                token_tb,
            ],
            outputs=[edit_out, edit_log],
        )
        use_next_btn.click(send_image_to_editor, inputs=[edit_out], outputs=[edit_in])

        inp_btn.click(
            handle_inpaint,
            inputs=[
                inp_editor,
                inp_preset,
                inp_local,
                inp_prompt,
                inp_neg,
                inp_res,
                inp_steps,
                inp_cfg,
                inp_guid,
                inp_seed,
                inp_strength,
                offload_cb,
                tiling_cb,
                fa_cb,
                extra_flags_tb,
                token_tb,
            ],
            outputs=[inp_out, inp_log],
        )

        t2i_btn.click(
            handle_t2i,
            inputs=[
                t2i_preset,
                t2i_local,
                t2i_prompt,
                t2i_neg,
                t2i_res,
                t2i_steps,
                t2i_cfg,
                t2i_guid,
                t2i_seed,
                offload_cb,
                tiling_cb,
                fa_cb,
                extra_flags_tb,
                token_tb,
            ],
            outputs=[t2i_out, t2i_log],
        )
        send_to_edit_btn.click(send_image_to_editor, inputs=[t2i_out], outputs=[edit_in])

        p_save_btn.click(
            save_custom_preset,
            inputs=[
                p_name,
                p_mode,
                p_kind,
                p_m_repo,
                p_m_file,
                p_v_repo,
                p_v_file,
                p_cl_repo,
                p_cl_file,
                p_t5_repo,
                p_t5_file,
                p_llm_repo,
                p_llm_file,
                p_sampler,
                p_steps,
                p_cfg,
                p_guid,
                p_args,
                p_lora_repo,
                p_lora_file,
                p_lora_scale,
            ],
            outputs=[edit_preset, inp_preset, t2i_preset, p_msg],
        )
        refresh_local_btn.click(
            refresh_local_choices,
            outputs=[edit_local, inp_local, t2i_local, local_list_tb],
        )
        refresh_gallery_btn.click(
            lambda: (list_gallery_images(), diagnostics_text()),
            outputs=[gallery, diag_tb],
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
