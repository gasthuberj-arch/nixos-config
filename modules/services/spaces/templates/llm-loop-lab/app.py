"""Plug-and-play GGUF LLM & NVIDIA Dory looped-transformer lab (Vulkan)."""

from __future__ import annotations

import atexit
import collections
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Generator, Iterator

import gradio as gr
import httpx
from huggingface_hub import hf_hub_download, list_repo_files
from huggingface_hub.utils import tqdm as hf_tqdm

DATA_DIR = Path("/data")
MODELS_DIR = DATA_DIR / "models"
PRESETS_FILE = DATA_DIR / "presets.json"
HF_CACHE_DIR = Path(os.environ.get("HF_HOME", "/cache/huggingface"))
LLAMA_HOST = "127.0.0.1"
LLAMA_PORT = 8081
LLAMA_BASE_URL = f"http://{LLAMA_HOST}:{LLAMA_PORT}"

ENGINE_PATHS: dict[str, tuple[str, str]] = {
    "mainline": ("/opt/llama-main/llama-server", "/opt/llama-main"),
    "dory": ("/opt/llama-dory/llama-server", "/opt/llama-dory"),
}

DEFAULT_PRESETS: dict[str, dict[str, Any]] = {
    "NVIDIA Dory 2.0 4B (Q4_K_M, Looped LM)": {
        "repo_id": "HollowRose/Dory2.0-4B-GGUF",
        "filename": "Q4_K_M",
        "engine": "dory",
        "ctx_size": 16384,
        "gpu_layers": 99,
        "num_loops": 2,
        "kv_mode": "last_loop",
        "extra_kv": "",
    },
    "NVIDIA Dory 2.0 4B (BF16 Official, Looped LM)": {
        "repo_id": "nvidia/NVIDIA-Nemotron-Labs-Dory2.0-4B-GGUF",
        "filename": ".gguf",
        "engine": "dory",
        "ctx_size": 8192,
        "gpu_layers": 99,
        "num_loops": 2,
        "kv_mode": "last_loop",
        "extra_kv": "",
    },
    "Qwen3 8B (Q4_K_M)": {
        "repo_id": "Qwen/Qwen3-8B-GGUF",
        "filename": "Q4_K_M",
        "engine": "mainline",
        "ctx_size": 16384,
        "gpu_layers": 99,
        "num_loops": 2,
        "kv_mode": "last_loop",
        "extra_kv": "",
    },
    "Gemma 3 12B IT (Q4_K_M)": {
        "repo_id": "ggml-org/gemma-3-12b-it-GGUF",
        "filename": "Q4_K_M",
        "engine": "mainline",
        "ctx_size": 8192,
        "gpu_layers": 99,
        "num_loops": 2,
        "kv_mode": "last_loop",
        "extra_kv": "",
    },
}


def ensure_dirs() -> None:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    HF_CACHE_DIR.mkdir(parents=True, exist_ok=True)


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


def save_custom_preset(
    name: str,
    repo_id: str,
    filename: str,
    engine: str,
    ctx_size: int,
    gpu_layers: int,
    num_loops: int,
    kv_mode: str,
    extra_kv: str,
) -> tuple[Any, str]:
    clean_name = name.strip()
    if not clean_name:
        return gr.update(), "Provide a preset name before saving."
    ensure_dirs()
    custom: dict[str, dict[str, Any]] = {}
    if PRESETS_FILE.is_file():
        try:
            loaded = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                custom = loaded
        except (OSError, json.JSONDecodeError):
            custom = {}
    custom[clean_name] = {
        "repo_id": repo_id.strip(),
        "filename": filename.strip(),
        "engine": engine,
        "ctx_size": int(ctx_size),
        "gpu_layers": int(gpu_layers),
        "num_loops": int(num_loops),
        "kv_mode": kv_mode,
        "extra_kv": extra_kv.strip(),
    }
    PRESETS_FILE.write_text(json.dumps(custom, indent=2) + "\n", encoding="utf-8")
    all_names = list(load_all_presets().keys())
    return (
        gr.update(choices=all_names, value=clean_name),
        f"Saved custom preset '{clean_name}' to {PRESETS_FILE}.",
    )


def scan_local_models() -> list[str]:
    ensure_dirs()
    return sorted(
        str(p.relative_to(MODELS_DIR))
        for p in MODELS_DIR.rglob("*.gguf")
        if p.is_file()
    )


def list_cached_ggufs() -> str:
    ensure_dirs()
    lines: list[str] = ["=== Local /data/models ==="]
    local_files = sorted(MODELS_DIR.rglob("*.gguf"))
    if local_files:
        for path in local_files:
            size_gb = path.stat().st_size / (1024**3)
            lines.append(f"  {path.relative_to(MODELS_DIR)} ({size_gb:.2f} GB)")
    else:
        lines.append("  (none)")

    lines.append(f"\n=== HF Cache ({HF_CACHE_DIR}) ===")
    hf_files = sorted(
        p for p in HF_CACHE_DIR.rglob("*.gguf") if p.is_file() or p.is_symlink()
    )
    if hf_files:
        seen: set[str] = set()
        for path in hf_files:
            rel = str(path.relative_to(HF_CACHE_DIR))
            if rel in seen:
                continue
            seen.add(rel)
            try:
                size_gb = path.stat().st_size / (1024**3)
                lines.append(f"  {rel} ({size_gb:.2f} GB)")
            except OSError:
                lines.append(f"  {rel} (unreadable)")
    else:
        lines.append("  (no cached .gguf files yet)")
    return "\n".join(lines)


def resolve_hf_gguf(repo_id: str, hint: str, token: str | None) -> str:
    clean_repo = repo_id.strip()
    if not clean_repo:
        raise ValueError("Hugging Face repo ID is required.")
    clean_hint = hint.strip()
    tok = token.strip() if token else None
    files = list_repo_files(repo_id=clean_repo, token=tok)
    ggufs = [
        f
        for f in files
        if f.lower().endswith(".gguf") and "mmproj" not in f.lower()
    ]
    if not ggufs:
        raise ValueError(f"No non-mmproj .gguf files found in {clean_repo}.")
    if clean_hint:
        if clean_hint in ggufs:
            return clean_hint
        hint_low = clean_hint.lower()
        exact_substr = [f for f in ggufs if hint_low in f.lower()]
        if exact_substr:
            exact_substr.sort(key=lambda s: (len(s), s))
            return exact_substr[0]
        raise ValueError(
            f"No .gguf matching '{clean_hint}' in {clean_repo}. "
            f"Available: {', '.join(ggufs[:8])}"
        )
    q4_matches = [f for f in ggufs if "q4_k_m" in f.lower()]
    if q4_matches:
        return sorted(q4_matches, key=len)[0]
    return sorted(ggufs, key=len)[0]


def inspect_hf_repo(repo_id: str, token: str) -> tuple[Any, str]:
    clean_repo = repo_id.strip()
    if not clean_repo:
        return gr.update(choices=[]), "Enter a Hugging Face repo ID first."
    try:
        tok = token.strip() if token else None
        files = list_repo_files(repo_id=clean_repo, token=tok)
        ggufs = sorted(f for f in files if f.lower().endswith(".gguf"))
        if not ggufs:
            return gr.update(choices=[]), f"No .gguf files found in {clean_repo}."
        default_pick = next(
            (f for f in ggufs if "q4_k_m" in f.lower() and "mmproj" not in f.lower()),
            ggufs[0],
        )
        return (
            gr.update(choices=ggufs, value=default_pick),
            f"Found {len(ggufs)} GGUF file(s) in {clean_repo}.",
        )
    except Exception as exc:
        return gr.update(choices=[]), f"Failed to inspect {clean_repo}: {exc}"


def detect_engine(engine_choice: str, identifier: str) -> str:
    if engine_choice in ("mainline", "dory"):
        return engine_choice
    if "dory" in identifier.lower():
        return "dory"
    return "mainline"


def build_override_kv(
    engine: str, num_loops: int, kv_mode: str, extra_kv: str
) -> str:
    parts: list[str] = []
    if engine == "dory":
        parts.append(f"dory2.num_loops=int:{int(num_loops)}")
        parts.append(f"dory2.recurrent_kv_cache_mode=str:{kv_mode}")
    if extra_kv.strip():
        for item in extra_kv.split(","):
            cleaned = item.strip()
            if cleaned:
                parts.append(cleaned)
    return ",".join(parts)


class LlamaServerManager:
    """Manages a single Vulkan llama-server subprocess at a time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._logs: collections.deque[str] = collections.deque(maxlen=400)
        self._help_cache: dict[str, str] = {}
        self.active_info: dict[str, Any] = {}

    def _get_env(self, lib_dir: str) -> dict[str, str]:
        env = os.environ.copy()
        existing = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{existing}" if existing else lib_dir
        env["HF_HOME"] = str(HF_CACHE_DIR)
        return env

    def _probe_help(self, engine: str) -> str:
        if engine in self._help_cache:
            return self._help_cache[engine]
        binary, lib_dir = ENGINE_PATHS[engine]
        if not Path(binary).exists():
            self._help_cache[engine] = ""
            return ""
        try:
            res = subprocess.run(
                [binary, "--help"],
                capture_output=True,
                text=True,
                timeout=10,
                env=self._get_env(lib_dir),
                check=False,
            )
            text = (res.stdout or "") + "\n" + (res.stderr or "")
        except Exception as exc:
            text = f"help probe failed: {exc}"
        self._help_cache[engine] = text
        return text

    def _reader(self, pipe: Any) -> None:
        try:
            for line in iter(pipe.readline, ""):
                self._logs.append(line.rstrip("\n"))
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def stop(self) -> str:
        with self._lock:
            return self._stop_locked()

    def _stop_locked(self) -> str:
        proc = self._proc
        self._proc = None
        self.active_info = {}
        if proc is None:
            return "No llama-server running."
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        self._logs.append("[spaces] llama-server stopped.")
        return "Unloaded model and freed VRAM."

    def logs_text(self) -> str:
        return "\n".join(self._logs) if self._logs else "(no llama-server logs yet)"

    def status_badge(self) -> str:
        with self._lock:
            if not self._proc or self._proc.poll() is not None:
                return "Idle (no model loaded — VRAM free)"
            info = self.active_info
        name = Path(info.get("model_path", "unknown")).name
        eng = info.get("engine", "mainline")
        ctx = info.get("ctx_size", "?")
        if eng == "dory":
            return (
                f"Active: **{name}** | engine=`dory` | "
                f"loops=`{info.get('num_loops')}` | kv=`{info.get('kv_mode')}` | ctx=`{ctx}`"
            )
        return f"Active: **{name}** | engine=`mainline` | ctx=`{ctx}`"

    def start_iter(
        self,
        model_path: str,
        engine: str,
        ctx_size: int,
        gpu_layers: int,
        num_loops: int,
        kv_mode: str,
        extra_kv: str,
        timeout_sec: int = 120,
    ) -> Generator[str, None, str]:
        binary, lib_dir = ENGINE_PATHS[engine]
        if not Path(binary).exists():
            raise RuntimeError(f"Binary not found: {binary}")

        help_text = self._probe_help(engine)
        cmd = [
            binary,
            "-m",
            model_path,
            "--host",
            LLAMA_HOST,
            "--port",
            str(LLAMA_PORT),
            "-c",
            str(int(ctx_size)),
            "-ngl",
            str(int(gpu_layers)),
        ]
        if "--jinja" in help_text:
            cmd.append("--jinja")
        if "--flash-attn" in help_text:
            cmd.extend(["--flash-attn", "auto"] if "auto" in help_text else ["--flash-attn"])
        override_kv = build_override_kv(engine, num_loops, kv_mode, extra_kv)
        if override_kv and "--override-kv" in help_text:
            cmd.extend(["--override-kv", override_kv])

        with self._lock:
            self._stop_locked()
            self._logs.clear()
            self._logs.append(f"[spaces] starting: {' '.join(cmd)}")
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=self._get_env(lib_dir),
            )
            self._proc = proc
            self.active_info = {
                "model_path": model_path,
                "engine": engine,
                "ctx_size": int(ctx_size),
                "gpu_layers": int(gpu_layers),
                "num_loops": int(num_loops),
                "kv_mode": kv_mode,
                "extra_kv": extra_kv,
                "override_kv": override_kv,
            }
            if proc.stdout is not None:
                threading.Thread(
                    target=self._reader, args=(proc.stdout,), daemon=True
                ).start()

        yield self.logs_text()
        deadline = time.monotonic() + timeout_sec
        with httpx.Client(timeout=2.0) as client:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    tail = "\n".join(list(self._logs)[-25:])
                    raise RuntimeError(
                        f"llama-server exited early (code {proc.returncode}).\n{tail}"
                    )
                try:
                    resp = client.get(f"{LLAMA_BASE_URL}/health")
                    if resp.status_code == 200:
                        return self.status_badge()
                except httpx.HTTPError:
                    pass
                yield self.logs_text()
                time.sleep(0.5)

        self.stop()
        tail = "\n".join(list(self._logs)[-25:])
        raise TimeoutError(
            f"Timed out waiting {timeout_sec}s for llama-server /health.\n{tail}"
        )

    def start(
        self,
        model_path: str,
        engine: str,
        ctx_size: int,
        gpu_layers: int,
        num_loops: int,
        kv_mode: str,
        extra_kv: str,
        timeout_sec: int = 120,
    ) -> str:
        gen = self.start_iter(
            model_path=model_path,
            engine=engine,
            ctx_size=ctx_size,
            gpu_layers=gpu_layers,
            num_loops=num_loops,
            kv_mode=kv_mode,
            extra_kv=extra_kv,
            timeout_sec=timeout_sec,
        )
        try:
            while True:
                next(gen)
        except StopIteration as stop:
            return str(stop.value)


MANAGER = LlamaServerManager()
atexit.register(MANAGER.stop)


def _handle_signal(_signum: int, _frame: Any) -> None:
    MANAGER.stop()
    raise SystemExit(0)


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


def apply_preset(preset_name: str) -> tuple[Any, ...]:
    preset = load_all_presets().get(preset_name, {})
    return (
        preset.get("repo_id", ""),
        preset.get("filename", ""),
        preset.get("engine", "auto"),
        preset.get("ctx_size", 16384),
        preset.get("gpu_layers", 99),
        preset.get("num_loops", 2),
        preset.get("kv_mode", "last_loop"),
        preset.get("extra_kv", ""),
    )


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
        yield f"Using cached `{clean_repo} :: {exact}`."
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

    yield f"Downloading `{exact}` from `{clean_repo}` — connecting…"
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
            msg = (
                f"Downloading `{exact}` — "
                f"{_fmt_bytes(n)} / {_fmt_bytes(total)} ({pct:.1f}%, {rate_mb:.1f} MB/s, {elapsed:.0f}s)"
            )
        elif total > 0 and net_n > 0:
            pct = min(100.0, (net_n / total) * 100.0)
            msg = (
                f"Downloading `{exact}` — "
                f"{_fmt_bytes(net_n)} / {_fmt_bytes(total)} net ({pct:.1f}%, {rate_mb:.1f} MB/s, {elapsed:.0f}s)"
            )
        elif net_n > 0:
            msg = f"Downloading `{exact}` — {_fmt_bytes(net_n)} ({rate_mb:.1f} MB/s, {elapsed:.0f}s)"
        else:
            msg = f"Downloading `{exact}` — connecting… ({elapsed:.0f}s)"
        yield msg

    if state["error"] is not None:
        raise state["error"]

    elapsed = max(time.monotonic() - state["start_t"], 1e-3)
    yield f"Downloaded `{exact}` ({elapsed:.1f}s)."
    return str(state["path"])


def resolve_model_file_iter(
    repo_id: str,
    filename_hint: str,
    selected_repo_file: str,
    local_rel: str,
    token: str,
) -> Generator[str, None, tuple[str, str]]:
    """Yields progress strings and returns (absolute_model_path, identifier_for_engine_detection)."""
    if local_rel and local_rel != "(none)":
        local_path = MODELS_DIR / local_rel
        if not local_path.is_file():
            raise FileNotFoundError(f"Local model not found: {local_path}")
        yield f"Using local model `{local_rel}`."
        return str(local_path), local_rel

    hint = selected_repo_file.strip() if selected_repo_file else filename_hint.strip()
    yield f"Resolving GGUF in `{repo_id.strip()}`…"
    exact_file = resolve_hf_gguf(repo_id, hint, token)
    local_path = yield from _download_with_progress(repo_id, exact_file, token)
    return local_path, f"{repo_id.strip()}/{exact_file}"


def load_model_action(
    repo_id: str,
    filename_hint: str,
    selected_repo_file: str,
    local_rel: str,
    engine_choice: str,
    num_loops: int,
    kv_mode: str,
    ctx_size: int,
    gpu_layers: int,
    extra_kv: str,
    token: str,
) -> Iterator[tuple[str, str, str]]:
    yield "Downloading / loading model…", "Resolving model files…", MANAGER.logs_text()
    try:
        res_gen = resolve_model_file_iter(
            repo_id, filename_hint, selected_repo_file, local_rel, token
        )
        try:
            while True:
                msg = next(res_gen)
                yield msg, msg, MANAGER.logs_text()
        except StopIteration as stop:
            model_path, ident = stop.value

        engine = detect_engine(engine_choice, ident)
        yield (
            f"Starting `llama-server` ({engine})…",
            f"Starting `llama-server` (`{engine}`) on `{Path(model_path).name}`…",
            MANAGER.logs_text(),
        )
        start_gen = MANAGER.start_iter(
            model_path=model_path,
            engine=engine,
            ctx_size=ctx_size,
            gpu_layers=gpu_layers,
            num_loops=num_loops,
            kv_mode=kv_mode,
            extra_kv=extra_kv,
        )
        try:
            while True:
                logs = next(start_gen)
                yield (
                    f"Starting `llama-server` ({engine})…",
                    "Waiting for `llama-server` `/health`…",
                    logs,
                )
        except StopIteration as stop:
            badge = str(stop.value)
        yield badge, f"Ready — {badge}", MANAGER.logs_text()
    except Exception as exc:
        err = f"Error: {exc}"
        yield err, err, MANAGER.logs_text()


def unload_model_action() -> tuple[str, str]:
    msg = MANAGER.stop()
    return f"Idle — {msg}", MANAGER.logs_text()


def chat_stream(
    user_message: str,
    history: list[dict[str, str]] | None,
    system_prompt: str,
    temperature: float,
    top_p: float,
    max_tokens: int,
) -> Iterator[tuple[list[dict[str, str]], str, str]]:
    msgs = list(history or [])
    if not user_message.strip():
        yield msgs, "", "Enter a message."
        return

    msgs.append({"role": "user", "content": user_message})
    msgs.append({"role": "assistant", "content": ""})

    payload_msgs: list[dict[str, str]] = []
    if system_prompt.strip():
        payload_msgs.append({"role": "system", "content": system_prompt.strip()})
    payload_msgs.extend(msgs[:-1])

    payload = {
        "model": "local-model",
        "messages": payload_msgs,
        "temperature": float(temperature),
        "top_p": float(top_p),
        "max_tokens": int(max_tokens),
        "stream": True,
    }

    started = time.perf_counter()
    first_tok_t: float | None = None
    tokens_est = 0
    reply = ""

    try:
        with httpx.Client(timeout=httpx.Timeout(connect=5.0, read=180.0, write=30.0, pool=5.0)) as client:
            with client.stream(
                "POST", f"{LLAMA_BASE_URL}/v1/chat/completions", json=payload
            ) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break
                    chunk = json.loads(data_str)
                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                    piece = delta.get("content") or ""
                    if not piece:
                        continue
                    if first_tok_t is None:
                        first_tok_t = time.perf_counter()
                    reply += piece
                    tokens_est += 1
                    msgs[-1]["content"] = reply
                    elapsed = max(time.perf_counter() - started, 1e-3)
                    tps = tokens_est / elapsed
                    yield msgs, "", f"{MANAGER.status_badge()} · ~{tokens_est} chunks · {tps:.1f} tok/s"
    except Exception as exc:
        msgs[-1]["content"] = f"[Error talking to llama-server: {exc}]"
        yield msgs, "", f"Chat error: {exc}"
        return

    total_elapsed = max(time.perf_counter() - started, 1e-3)
    ttft = (first_tok_t - started) if first_tok_t else total_elapsed
    tps = tokens_est / total_elapsed
    yield (
        msgs,
        "",
        f"{MANAGER.status_badge()} · {total_elapsed:.2f}s (TTFT {ttft:.2f}s) · ~{tps:.1f} tok/s",
    )


def run_loop_sweep(
    prompt: str,
    system_prompt: str,
    selected_loops: list[str],
    seed: int,
    temperature: float,
    max_tokens: int,
    repo_id: str,
    filename_hint: str,
    selected_repo_file: str,
    local_rel: str,
    kv_mode: str,
    ctx_size: int,
    gpu_layers: int,
    extra_kv: str,
    token: str,
) -> Iterator[tuple[str, str, str]]:
    if not prompt.strip():
        yield "Enter a prompt to sweep.", "", MANAGER.status_badge()
        return
    if not selected_loops:
        yield "Select at least one loop count.", "", MANAGER.status_badge()
        return

    try:
        res_gen = resolve_model_file_iter(
            repo_id, filename_hint, selected_repo_file, local_rel, token
        )
        try:
            while True:
                msg = next(res_gen)
                yield msg, "", msg
        except StopIteration as stop:
            model_path, _ = stop.value
    except Exception as exc:
        yield f"Model resolution failed: {exc}", "", MANAGER.status_badge()
        return

    loop_ints = sorted({int(x) for x in selected_loops})
    rows = [
        "| Loops | Tokens | Elapsed (s) | tok/s | Finish |",
        "|------:|-------:|------------:|------:|--------|",
    ]
    cards: list[str] = []

    messages: list[dict[str, str]] = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})
    messages.append({"role": "user", "content": prompt.strip()})

    for loops in loop_ints:
        yield (
            "\n".join(rows) + f"\n\n_Loading and running `num_loops={loops}`…_",
            "\n\n---\n\n".join(cards),
            f"Sweep running: `dory2.num_loops={loops}`",
        )
        try:
            MANAGER.start(
                model_path=model_path,
                engine="dory",
                ctx_size=ctx_size,
                gpu_layers=gpu_layers,
                num_loops=loops,
                kv_mode=kv_mode,
                extra_kv=extra_kv,
            )
            t0 = time.perf_counter()
            with httpx.Client(timeout=240.0) as client:
                resp = client.post(
                    f"{LLAMA_BASE_URL}/v1/chat/completions",
                    json={
                        "model": "local-model",
                        "messages": messages,
                        "temperature": float(temperature),
                        "max_tokens": int(max_tokens),
                        "seed": int(seed),
                        "stream": False,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
            elapsed = max(time.perf_counter() - t0, 1e-3)
            choice = data.get("choices", [{}])[0]
            content = choice.get("message", {}).get("content", "")
            finish = choice.get("finish_reason", "unknown")
            usage = data.get("usage", {})
            comp_toks = int(usage.get("completion_tokens", 0))
            tps = comp_toks / elapsed if comp_toks else 0.0
            rows.append(
                f"| {loops} | {comp_toks} | {elapsed:.2f} | {tps:.1f} | {finish} |"
            )
            cards.append(f"### Loops = {loops} ({comp_toks} tok, {tps:.1f} tok/s)\n\n{content}")
        except Exception as exc:
            rows.append(f"| {loops} | - | - | - | error |")
            cards.append(f"### Loops = {loops} (ERROR)\n\n```\n{exc}\n```")

        yield "\n".join(rows), "\n\n---\n\n".join(cards), MANAGER.status_badge()


def vulkan_summary() -> str:
    try:
        res = subprocess.run(
            ["vulkaninfo", "--summary"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        out = res.stdout or res.stderr
    except Exception as exc:
        out = f"vulkaninfo failed: {exc}"
    return f"HF_HOME={HF_CACHE_DIR}\nLLAMA_CACHE={os.environ.get('LLAMA_CACHE', 'unset')}\n\n{out.strip()}"


def refresh_local_dropdown() -> Any:
    return gr.update(choices=["(none)"] + scan_local_models(), value="(none)")


def build_ui() -> gr.Blocks:
    ensure_dirs()
    preset_names = list(DEFAULT_PRESETS.keys())
    all_presets = load_all_presets()
    first_name = preset_names[0]
    first = all_presets[first_name]

    with gr.Blocks(title="LLM & NVIDIA Dory Loop Lab") as demo:
        gr.Markdown(
            "# LLM & NVIDIA Dory Loop Lab\n"
            "Plug-and-play Vulkan `llama-server` runner with dual binaries: "
            "mainline `llama.cpp` + `nemotron-academia` Dory looped-transformer fork. "
            "Weights cache to `HF_HOME` on NVMe; nothing downloads on boot."
        )
        status_md = gr.Markdown(MANAGER.status_badge())

        with gr.Accordion("Model Loader (Plug & Play HF GGUF or Local /data/models)", open=True):
            with gr.Row():
                preset_dd = gr.Dropdown(
                    choices=list(all_presets.keys()),
                    value=first_name,
                    label="Preset",
                    scale=3,
                )
                preset_save_name = gr.Textbox(
                    label="Save Current as Preset",
                    placeholder="My Custom Model",
                    scale=2,
                )
                save_preset_btn = gr.Button("Save Preset", scale=1)

            with gr.Row():
                repo_tb = gr.Textbox(
                    label="Hugging Face Repo ID",
                    value=first["repo_id"],
                    placeholder="owner/model-GGUF",
                    scale=3,
                )
                hint_tb = gr.Textbox(
                    label="Filename / Quant Hint",
                    value=first["filename"],
                    placeholder="Q4_K_M or exact.gguf",
                    scale=2,
                )
                inspect_btn = gr.Button("Inspect HF Repo GGUFs", scale=1)

            with gr.Row():
                repo_file_dd = gr.Dropdown(
                    choices=[],
                    value=None,
                    allow_custom_value=True,
                    label="Exact HF GGUF File (optional override)",
                    scale=3,
                )
                local_dd = gr.Dropdown(
                    choices=["(none)"] + scan_local_models(),
                    value="(none)",
                    label="Or Local Drop-In (/data/models/*.gguf)",
                    scale=2,
                )
                refresh_local_btn = gr.Button("Refresh Local", scale=1)

            with gr.Row():
                engine_radio = gr.Radio(
                    choices=["auto", "mainline", "dory"],
                    value=first["engine"],
                    label="Engine Binary",
                )
                loops_slider = gr.Slider(
                    1, 8, value=first["num_loops"], step=1, label="Dory Loop Count"
                )
                kv_mode_radio = gr.Radio(
                    choices=["last_loop", "per_loop"],
                    value=first["kv_mode"],
                    label="Dory KV Cache Mode",
                )

            with gr.Row():
                ctx_slider = gr.Slider(
                    2048, 32768, value=first["ctx_size"], step=1024, label="Context Size"
                )
                ngl_slider = gr.Slider(
                    0, 99, value=first["gpu_layers"], step=1, label="GPU Layers (-ngl)"
                )
                extra_kv_tb = gr.Textbox(
                    label="Extra --override-kv",
                    value=first["extra_kv"],
                    placeholder="key=type:value,...",
                )
                token_tb = gr.Textbox(
                    label="HF Token (optional, in-memory only)",
                    type="password",
                    placeholder="Paste token only for gated repos",
                )

            with gr.Row():
                load_btn = gr.Button("Download & Load Model", variant="primary")
                unload_btn = gr.Button("Unload (Free VRAM)")
            loader_msg = gr.Markdown("")

        with gr.Tabs():
            with gr.Tab("Chat Playground"):
                chatbot = gr.Chatbot(type="messages", height=460, label="Chat")
                with gr.Row():
                    chat_input = gr.Textbox(
                        placeholder="Ask anything…",
                        show_label=False,
                        scale=5,
                    )
                    send_btn = gr.Button("Send", variant="primary", scale=1)
                    clear_btn = gr.Button("Clear", scale=1)
                with gr.Accordion("Sampling Settings", open=False):
                    chat_sys = gr.Textbox(
                        label="System Prompt",
                        value="You are a concise, helpful assistant.",
                    )
                    with gr.Row():
                        chat_temp = gr.Slider(0.0, 2.0, value=0.7, step=0.05, label="Temperature")
                        chat_top_p = gr.Slider(0.1, 1.0, value=0.9, step=0.05, label="Top-P")
                        chat_max_tok = gr.Slider(64, 4096, value=1024, step=64, label="Max Tokens")

            with gr.Tab("NVIDIA Dory Loop Sweep Lab"):
                gr.Markdown(
                    "Run the **exact same prompt & seed** across multiple Dory recurrence "
                    "loop counts to compare latency vs. reasoning depth."
                )
                sweep_prompt = gr.Textbox(
                    label="Test Prompt",
                    lines=3,
                    value="A bat and a ball cost $1.10 in total. The bat costs $1.00 more than the ball. How much does the ball cost? Explain step by step.",
                )
                sweep_sys = gr.Textbox(
                    label="System Prompt",
                    value="Think carefully and give a clear, verified answer.",
                )
                with gr.Row():
                    sweep_loops = gr.CheckboxGroup(
                        choices=["1", "2", "3", "4", "6", "8"],
                        value=["1", "2", "4"],
                        label="Loop Counts to Sweep",
                    )
                    sweep_seed = gr.Number(value=42, precision=0, label="Seed")
                    sweep_temp = gr.Slider(0.0, 1.5, value=0.2, step=0.05, label="Temperature")
                    sweep_max_tok = gr.Slider(64, 2048, value=512, step=64, label="Max Tokens")
                sweep_btn = gr.Button("Run Dory Loop Sweep", variant="primary")
                sweep_table = gr.Markdown("")
                sweep_outputs = gr.Markdown("")

            with gr.Tab("Cache, Logs & Vulkan GPU"):
                with gr.Row():
                    refresh_diag_btn = gr.Button("Refresh Diagnostics")
                vk_out = gr.Textbox(label="Vulkan Summary", lines=10, value=vulkan_summary)
                cache_out = gr.Textbox(label="Cached & Local GGUF Models", lines=10, value=list_cached_ggufs)
                logs_out = gr.Textbox(label="llama-server Logs", lines=16, value=MANAGER.logs_text)

        preset_dd.change(
            apply_preset,
            inputs=[preset_dd],
            outputs=[
                repo_tb,
                hint_tb,
                engine_radio,
                ctx_slider,
                ngl_slider,
                loops_slider,
                kv_mode_radio,
                extra_kv_tb,
            ],
        )
        save_preset_btn.click(
            save_custom_preset,
            inputs=[
                preset_save_name,
                repo_tb,
                hint_tb,
                engine_radio,
                ctx_slider,
                ngl_slider,
                loops_slider,
                kv_mode_radio,
                extra_kv_tb,
            ],
            outputs=[preset_dd, loader_msg],
        )
        inspect_btn.click(
            inspect_hf_repo,
            inputs=[repo_tb, token_tb],
            outputs=[repo_file_dd, loader_msg],
        )
        refresh_local_btn.click(refresh_local_dropdown, outputs=[local_dd])

        load_btn.click(
            load_model_action,
            inputs=[
                repo_tb,
                hint_tb,
                repo_file_dd,
                local_dd,
                engine_radio,
                loops_slider,
                kv_mode_radio,
                ctx_slider,
                ngl_slider,
                extra_kv_tb,
                token_tb,
            ],
            outputs=[status_md, loader_msg, logs_out],
        )
        unload_btn.click(unload_model_action, outputs=[status_md, logs_out])

        send_btn.click(
            chat_stream,
            inputs=[chat_input, chatbot, chat_sys, chat_temp, chat_top_p, chat_max_tok],
            outputs=[chatbot, chat_input, status_md],
        )
        chat_input.submit(
            chat_stream,
            inputs=[chat_input, chatbot, chat_sys, chat_temp, chat_top_p, chat_max_tok],
            outputs=[chatbot, chat_input, status_md],
        )
        clear_btn.click(lambda: ([], ""), outputs=[chatbot, chat_input])

        sweep_btn.click(
            run_loop_sweep,
            inputs=[
                sweep_prompt,
                sweep_sys,
                sweep_loops,
                sweep_seed,
                sweep_temp,
                sweep_max_tok,
                repo_tb,
                hint_tb,
                repo_file_dd,
                local_dd,
                kv_mode_radio,
                ctx_slider,
                ngl_slider,
                extra_kv_tb,
                token_tb,
            ],
            outputs=[sweep_table, sweep_outputs, status_md],
        )

        refresh_diag_btn.click(
            lambda: (vulkan_summary(), list_cached_ggufs(), MANAGER.logs_text()),
            outputs=[vk_out, cache_out, logs_out],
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
