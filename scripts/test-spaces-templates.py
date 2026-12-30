#!/usr/bin/env python3
"""Regression tests for Space Gradio templates (streaming progress + preset resolution).

Uses lightweight stubs for gradio, huggingface_hub, PIL, and httpx so it runs
fast anywhere with stdlib Python 3.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = REPO_ROOT / "modules" / "services" / "spaces" / "templates"


def _make_stub_modules(hf_state: dict) -> dict[str, types.ModuleType]:
    class _ClickRecorder:
        def __init__(self, comp_name: str, registry: list) -> None:
            self._name = comp_name
            self._registry = registry

        def click(self, fn=None, inputs=None, outputs=None, **kwargs):
            self._registry.append(
                {
                    "component": self._name,
                    "event": "click",
                    "fn": fn,
                    "inputs": inputs or [],
                    "outputs": outputs or [],
                }
            )
            return self

        def change(self, fn=None, inputs=None, outputs=None, **kwargs):
            self._registry.append(
                {
                    "component": self._name,
                    "event": "change",
                    "fn": fn,
                    "inputs": inputs or [],
                    "outputs": outputs or [],
                }
            )
            return self

        def submit(self, fn=None, inputs=None, outputs=None, **kwargs):
            self._registry.append(
                {
                    "component": self._name,
                    "event": "submit",
                    "fn": fn,
                    "inputs": inputs or [],
                    "outputs": outputs or [],
                }
            )
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    events: list = []
    components: list = []
    gradio = types.ModuleType("gradio")
    gradio._events = events
    gradio._components = components

    def _comp_factory(kind: str):
        def _ctor(*args, **kwargs):
            label = kwargs.get("label") or (args[0] if args and isinstance(args[0], str) else kind)
            rec = _ClickRecorder(f"{kind}:{label}", events)
            rec.kind = kind
            rec.label = label
            rec.kwargs = kwargs
            components.append(rec)
            return rec

        return _ctor

    for name in (
        "Blocks",
        "Markdown",
        "Accordion",
        "Row",
        "Column",
        "Tabs",
        "Tab",
        "Dropdown",
        "Textbox",
        "Checkbox",
        "CheckboxGroup",
        "Slider",
        "Number",
        "Button",
        "Image",
        "ImageEditor",
        "Video",
        "Gallery",
        "Radio",
        "Chatbot",
    ):
        setattr(gradio, name, _comp_factory(name))
    gradio.update = lambda **kwargs: {"__update__": kwargs}

    class _BaseTqdm:
        def __init__(self, *args, **kwargs):
            self.total = kwargs.get("total")
            self.n = kwargs.get("initial", 0)
            self.desc = kwargs.get("desc", "")

        def update(self, n=1):
            self.n += n

        def reset(self, total=None):
            if total is not None:
                self.total = total
            self.n = 0

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

    hf_utils = types.ModuleType("huggingface_hub.utils")
    hf_utils.tqdm = _BaseTqdm

    hf = types.ModuleType("huggingface_hub")
    hf.utils = hf_utils

    def _list_repo_files(repo_id: str, token=None):
        return list(hf_state.get("repo_files", {}).get(repo_id, []))

    def _hf_hub_download(repo_id: str, filename: str, token=None, local_files_only=False, tqdm_class=None, **kwargs):
        hf_state["downloads"].append(
            {
                "repo_id": repo_id,
                "filename": filename,
                "local_files_only": local_files_only,
                "tqdm_class": tqdm_class,
            }
        )
        if local_files_only:
            if hf_state.get("cache_hit", False):
                return f"/fake-cache/{filename}"
            raise FileNotFoundError(f"not in local cache: {filename}")
        delay = hf_state.get("download_delay", 0.0)
        if tqdm_class is not None:
            bar = tqdm_class(total=1000, unit="B", desc=filename)
            time.sleep(delay / 2)
            bar.update(400)
            time.sleep(delay / 2)
            bar.update(600)
            bar.close()
        else:
            time.sleep(delay)
        return f"/fake-cache/{filename}"

    hf.list_repo_files = _list_repo_files
    hf.hf_hub_download = _hf_hub_download

    pil = types.ModuleType("PIL")
    pil_img = types.ModuleType("PIL.Image")

    class _FakeImage:
        def convert(self, mode):
            return self

        def save(self, path):
            Path(path).write_bytes(b"png")

    pil_img.Image = _FakeImage
    pil_img.new = lambda *a, **k: _FakeImage()
    pil_img.composite = lambda *a, **k: _FakeImage()
    pil_img.open = lambda *a, **k: _FakeImage()
    pil.Image = pil_img

    httpx = types.ModuleType("httpx")

    class _FakeResp:
        def __init__(self, status_code=200, json_data=None):
            self.status_code = status_code
            self._json = json_data or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._json

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            calls = hf_state.setdefault("health_calls", 0) + 1
            hf_state["health_calls"] = calls
            return _FakeResp(200 if calls >= hf_state.get("health_ready_on", 1) else 503)

        def post(self, url, json=None):
            return _FakeResp(
                200,
                {
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"completion_tokens": 2},
                },
            )

    httpx.Client = _FakeClient
    httpx.Timeout = lambda *a, **k: None
    httpx.HTTPError = Exception

    return {
        "gradio": gradio,
        "huggingface_hub": hf,
        "huggingface_hub.utils": hf_utils,
        "PIL": pil,
        "PIL.Image": pil_img,
        "httpx": httpx,
    }


def _load_template(slug: str, hf_state: dict):
    stubs = _make_stub_modules(hf_state)
    mod_name = f"space_tpl_{slug.replace('-', '_')}"
    app_path = TEMPLATES / slug / "app.py"
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(mod_name, app_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        # Avoid mkdir on /data or /cache during import
        with mock.patch.object(Path, "mkdir", lambda *a, **k: None):
            spec.loader.exec_module(mod)
    return mod, stubs["gradio"]._events


class _FakePopen:
    def __init__(self, lines: list[str], delay: float = 0.08, returncode: int = 0, on_finish=None):
        self._lines = lines
        self._delay = delay
        self._on_finish = on_finish
        self.returncode = None
        self._final_rc = returncode
        self.stdout = self._make_pipe()

    def _make_pipe(self):
        r_data = "".join(self._lines)
        chunks = [c for c in r_data.splitlines(keepends=True)]
        state = {"i": 0, "done": False}

        class _Pipe:
            def readline(inner_self):
                if state["i"] >= len(chunks):
                    if not state["done"]:
                        state["done"] = True
                        if self._on_finish:
                            self._on_finish()
                        self.returncode = self._final_rc
                    return ""
                time.sleep(self._delay)
                out = chunks[state["i"]]
                state["i"] += 1
                return out

            def read(inner_self, n=-1):
                if state["i"] >= len(chunks):
                    if not state["done"]:
                        state["done"] = True
                        if self._on_finish:
                            self._on_finish()
                        self.returncode = self._final_rc
                    return ""
                time.sleep(self._delay)
                out = chunks[state["i"]]
                state["i"] += 1
                return out

            def close(inner_self):
                pass

        return _Pipe()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        deadline = time.time() + (timeout or 5)
        while self.returncode is None and time.time() < deadline:
            time.sleep(0.01)
        if self.returncode is None:
            self.returncode = self._final_rc
        return self.returncode

    def terminate(self):
        self.returncode = self._final_rc

    def kill(self):
        self.returncode = self._final_rc


def _find_click(events: list, label_substr: str):
    for ev in events:
        if ev["event"] == "click" and label_substr in ev["component"]:
            return ev
    raise AssertionError(f"Could not find click handler containing {label_substr!r}; got {[e['component'] for e in events if e['event']=='click']}")


def _assert_upload_buffer_head(tc: unittest.TestCase, mod):
    with tempfile.TemporaryDirectory() as tmp:
        mod.DATA_DIR = Path(tmp)
        mod.MODELS_DIR = Path(tmp) / "models"
        mod.OUTPUTS_DIR = Path(tmp) / "outputs"
        mod.PRESETS_FILE = Path(tmp) / "presets.json"
        mod.HF_CACHE_DIR = Path(tmp) / "hf"
        demo = mod.build_ui()

    tc.assertIn("head", demo.kwargs, "gr.Blocks must receive head=UPLOAD_BUFFER_HEAD")
    head = demo.kwargs["head"]
    tc.assertIsInstance(head, str)
    match = re.search(r"<script>(.*)</script>", head, re.DOTALL)
    tc.assertIsNotNone(match, "head must contain a <script>...</script> block")
    script = match.group(1)

    node_bin = shutil.which("node")
    if node_bin is None:
        tc.skipTest("node not available to execute upload buffer DOM harness")

    harness = r"""
const assert = require("node:assert/strict");

function makeDom() {
  const captureListeners = [];
  const bubbleListeners = [];
  const doc = {
    addEventListener(type, fn, opts) {
      if (type !== "change") return;
      const isCapture = opts === true || (opts && opts.capture === true);
      (isCapture ? captureListeners : bubbleListeners).push(fn);
    },
  };
  return {
    doc,
    captureListeners,
    bubbleListeners,
    dispatchChange(input) {
      let stopped = false;
      const ev = {
        target: input,
        bubbles: true,
        stopImmediatePropagation() { stopped = true; },
        stopPropagation() { stopped = true; },
      };
      for (const fn of captureListeners) {
        fn(ev);
        if (stopped) return;
      }
      for (const fn of bubbleListeners) {
        fn(ev);
        if (stopped) return;
      }
    },
  };
}

class MockFile {
  constructor(parts, name, opts = {}) {
    this._parts = parts;
    this.name = name;
    this.type = opts.type || "";
    this.lastModified = opts.lastModified || 0;
    const bufs = parts.map((p) => {
      if (p instanceof ArrayBuffer) return new Uint8Array(p);
      if (ArrayBuffer.isView(p)) return new Uint8Array(p.buffer, p.byteOffset, p.byteLength);
      return Buffer.from(String(p));
    });
    this._bytes = Buffer.concat(bufs);
    this.size = this._bytes.length;
  }
  async arrayBuffer() {
    return this._bytes.buffer.slice(this._bytes.byteOffset, this._bytes.byteOffset + this._bytes.byteLength);
  }
}

class MockDataTransfer {
  constructor() {
    this._files = [];
    this.items = { add: (f) => this._files.push(f) };
  }
  get files() {
    return this._files;
  }
}

class MockEvent {
  constructor(type, opts = {}) {
    this.type = type;
    this.bubbles = !!opts.bubbles;
  }
}

const dom = makeDom();
globalThis.window = globalThis;
globalThis.document = dom.doc;
globalThis.DataTransfer = MockDataTransfer;
globalThis.File = MockFile;
globalThis.Event = MockEvent;
const origSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => {
  if (ms && ms > 1000) return origSetTimeout(fn, ms);
  return origSetTimeout(fn, 0);
};

// Execute extracted UPLOAD_BUFFER_HEAD script
""" + script + r"""

async function runCase(name, type, expectedType, payload) {
  let received = null;
  let doneResolve;
  const done = new Promise((r) => { doneResolve = r; });

  const input = {
    tagName: "INPUT",
    type: "file",
    dataset: {},
    connected: true,
    files: [],
    dispatchEvent(ev) {
      if (ev.type === "change") dom.dispatchChange(input);
      return true;
    },
  };

  // Android content:// File: readable ONLY while input.connected === true.
  const volatileFile = {
    name,
    type,
    size: payload.length,
    lastModified: 1700000000000,
    async arrayBuffer() {
      if (!input.connected) {
        const err = new Error("The requested file could not be read, typically due to permission problems that have occurred after a reference to a file was acquired.");
        err.name = "NotReadableError";
        throw err;
      }
      return payload.buffer.slice(payload.byteOffset, payload.byteOffset + payload.byteLength);
    },
  };
  input.files = [volatileFile];

  // Simulate Gradio 5.50.0 Upload.svelte bubble listener: unmounts <input>, awaits tick, reads File
  dom.bubbleListeners.length = 0;
  dom.bubbleListeners.push(async () => {
    input.connected = false;
    await Promise.resolve();
    const f = input.files[0];
    const buf = await f.arrayBuffer();
    received = { bytes: Buffer.from(buf), type: f.type, name: f.name };
    doneResolve();
  });

  dom.dispatchChange(input);
  await Promise.race([
    done,
    new Promise((_, rej) => origSetTimeout(() => rej(new Error("timed out")), 2000)),
  ]);
  assert.ok(received, "bubble handler did not run");
  assert.deepEqual(received.bytes, payload, "buffered file bytes mismatch");
  assert.equal(received.type, expectedType, `expected MIME ${expectedType}, got ${received.type}`);
  assert.equal(received.name, name);
}

(async () => {
  await runCase("1000007583.jpg", "image/jpeg", "image/jpeg", Buffer.from([0xff, 0xd8, 0xff, 0xe0, 1, 2, 3, 4]));
  await runCase("1000007583.jpg", "", "image/jpeg", Buffer.from([0xff, 0xd8, 0xff, 0xe0, 5, 6, 7, 8]));
  console.log("HARNESS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=15)
    tc.assertEqual(
        res.returncode,
        0,
        f"upload buffer DOM harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
    )
    tc.assertIn("HARNESS_OK", res.stdout)


class _BlockingFakePopen:
    """Fake Popen that yields one line, then blocks until terminate()/kill() is called."""

    def __init__(self, run_lock: threading.Lock, line: str = "[INFO] loading\n"):
        self._run_lock = run_lock
        self._stopped = threading.Event()
        self._line = line
        self._sent_line = False
        self.returncode = None
        self.terminated = False
        self.lock_held_at_terminate = None
        self.stdout = self._make_pipe()

    def _make_pipe(self):
        parent = self

        class _Pipe:
            def read(self, n=-1):
                if not parent._sent_line:
                    parent._sent_line = True
                    return parent._line
                parent._stopped.wait(timeout=5)
                return ""

            def close(self):
                pass

        return _Pipe()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._stopped.wait(timeout=timeout or 5):
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 5)
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.lock_held_at_terminate = self._run_lock.locked()
        self.returncode = -15
        self._stopped.set()

    def kill(self):
        self.terminated = True
        self.lock_held_at_terminate = self._run_lock.locked()
        self.returncode = -9
        self._stopped.set()


class TestVideoGenStudio(unittest.TestCase):
    def test_click_handlers_are_generators_not_lambdas(self):
        hf_state = {"downloads": [], "repo_files": {}}
        mod, events = _load_template("video-gen-studio", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            mod.build_ui()

        for label in ("Generate I2V Clip", "Generate T2V Clip"):
            ev = _find_click(events, label)
            fn = ev["fn"]
            self.assertNotEqual(fn.__name__, "<lambda>", f"{label} must not be wrapped in lambda")
            self.assertTrue(
                inspect.isgeneratorfunction(fn),
                f"{label} handler {fn} must be a generator function for Gradio streaming",
            )

    def test_run_video_gen_streams_download_and_subprocess_progress(self):
        hf_state = {
            "downloads": [],
            "download_delay": 1.2,
            "cache_hit": False,
            "repo_files": {
                "QuantStack/Wan2.2-TI2V-5B-GGUF": ["Wan2.2-TI2V-5B-Q4_K_M.gguf", "VAE/Wan2.2_VAE.safetensors"],
                "city96/umt5-xxl-encoder-gguf": ["umt5-xxl-encoder-Q4_K_M.gguf"],
            },
        }
        mod, _ = _load_template("video-gen-studio", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "sd-cli"
            fake_bin.write_text("#!/bin/sh\n")
            mod.SD_CLI_BIN = str(fake_bin)
            mod.SUPPORTED_FLAGS = {"--offload-to-cpu", "--vae-tiling", "--video-frames", "--fps"}

            def _fake_popen(cmd, *args, **kwargs):
                if cmd[0] == str(fake_bin):
                    out_idx = cmd.index("-o") + 1
                    out_file = Path(cmd[out_idx])
                    return _FakePopen(
                        ["[INFO] loading model\n", "[INFO] step 1/20\n", "[INFO] step 2/20\n"],
                        delay=0.35,
                        on_finish=lambda: out_file.write_bytes(b"avi"),
                    )
                # ffmpeg
                out_mp4 = Path(cmd[-1])
                return _FakePopen(["frame=10\n"], delay=0.05, on_finish=lambda: out_mp4.write_bytes(b"mp4"))

            with mock.patch.object(mod.subprocess, "Popen", side_effect=_fake_popen), \
                 mock.patch.object(mod.subprocess, "run", side_effect=AssertionError("subprocess.run must not be used for sd-cli")):
                gen = mod.run_video_gen(
                    preset_name="Wan2.2 TI2V-5B (Q4_K_M — Text & Image to Video)",
                    local_model="(none)",
                    task="t2v",
                    prompt="a cat walking",
                    negative_prompt="",
                    resolution="512x320",
                    video_frames=17,
                    fps=16,
                    steps=2,
                    cfg_scale=5.0,
                    flow_shift=5.0,
                    seed=42,
                    max_vram_gb=9,
                    offload_cpu=True,
                    vae_tiling=True,
                    use_fa=False,
                    extra_flags="",
                    token="",
                )
                self.assertTrue(inspect.isgenerator(gen), "run_video_gen must return a generator")
                updates = list(gen)

            self.assertGreaterEqual(len(updates), 4, f"expected streamed updates, got {len(updates)}")
            # Verify download passed tqdm_class for real downloads
            real_dls = [d for d in hf_state["downloads"] if not d["local_files_only"]]
            self.assertTrue(real_dls, "expected non-cached download calls")
            self.assertTrue(all(d["tqdm_class"] is not None for d in real_dls), "hf_hub_download must pass tqdm_class")
            # Verify intermediate log showed live download progress and step output
            joined = "\n".join(u[1] for u in updates[:-1])
            self.assertIn("download", joined.lower())
            self.assertIn("step 1/20", joined)
            # Final update returns saved mp4 path
            self.assertIsNotNone(updates[-1][0])
            self.assertTrue(str(updates[-1][0]).endswith(".mp4"))

    def test_wan21_t2v_preset_resolves_t2v_not_fun_control(self):
        hf_state = {
            "downloads": [],
            "repo_files": {
                "calcuis/wan-1.3b-gguf": [
                    "wan2.1-fun-control-1.3b-q8_0.gguf",
                    "wan2.1-fun-inpaint-1.3b-q8_0.gguf",
                    "wan2.1_t2v_1.3b-q8_0.gguf",
                ]
            },
        }
        mod, _ = _load_template("video-gen-studio", hf_state)
        preset = mod.DEFAULT_PRESETS["Wan2.1 T2V-1.3B (Q8_0 — Fast Lightweight T2V)"]
        resolved = mod.resolve_repo_file(preset["model_repo"], preset["model_file"], None)
        self.assertIn("t2v", resolved.lower())
        self.assertNotIn("fun-control", resolved.lower())

    def test_upload_buffer_head_detaches_file_before_input_unmount(self):
        hf_state = {"downloads": [], "repo_files": {}}
        mod, _ = _load_template("video-gen-studio", hf_state)
        _assert_upload_buffer_head(self, mod)

    def test_closing_generator_terminates_subprocess_before_releasing_lock(self):
        hf_state = {
            "downloads": [],
            "cache_hit": True,
            "repo_files": {
                "QuantStack/Wan2.2-TI2V-5B-GGUF": ["Wan2.2-TI2V-5B-Q4_K_M.gguf", "VAE/Wan2.2_VAE.safetensors"],
                "city96/umt5-xxl-encoder-gguf": ["umt5-xxl-encoder-Q4_K_M.gguf"],
            },
        }
        mod, _ = _load_template("video-gen-studio", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "sd-cli"
            fake_bin.write_text("#!/bin/sh\n")
            mod.SD_CLI_BIN = str(fake_bin)
            mod.SUPPORTED_FLAGS = {"--offload-to-cpu", "--vae-tiling", "--video-frames", "--fps"}

            fake_proc = _BlockingFakePopen(mod.RUN_LOCK)
            with mock.patch.object(mod.subprocess, "Popen", return_value=fake_proc):
                gen = mod.run_video_gen(
                    preset_name="Wan2.2 TI2V-5B (Q4_K_M — Text & Image to Video)",
                    local_model="(none)",
                    task="t2v",
                    prompt="a cat walking",
                    negative_prompt="",
                    resolution="512x320",
                    video_frames=17,
                    fps=16,
                    steps=2,
                    cfg_scale=5.0,
                    flow_shift=5.0,
                    seed=42,
                    max_vram_gb=9,
                    offload_cpu=True,
                    vae_tiling=True,
                    use_fa=False,
                    extra_flags="",
                    token="",
                )
                saw_line = False
                for _ in range(20):
                    _, log_txt = next(gen)
                    if "[INFO] loading" in log_txt:
                        saw_line = True
                        break
                self.assertTrue(saw_line, "did not observe subprocess output before closing generator")
                self.assertTrue(mod.RUN_LOCK.locked())
                gen.close()

            self.assertTrue(fake_proc.terminated, "closing generator must terminate running subprocess")
            self.assertTrue(
                fake_proc.lock_held_at_terminate,
                "subprocess must be terminated before RUN_LOCK is released",
            )
            self.assertFalse(mod.RUN_LOCK.locked(), "RUN_LOCK must be released after closing generator")


class TestImageEditStudio(unittest.TestCase):
    def test_click_handlers_are_generators_not_lambdas(self):
        hf_state = {"downloads": [], "repo_files": {}}
        mod, events = _load_template("image-edit-studio", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            mod.build_ui()

        for label in ("Run Edit", "Run Inpaint / Img2Img", "Generate Image"):
            ev = _find_click(events, label)
            fn = ev["fn"]
            self.assertNotEqual(fn.__name__, "<lambda>", f"{label} must not be wrapped in lambda")
            self.assertTrue(
                inspect.isgeneratorfunction(fn),
                f"{label} handler {fn} must be a generator function for Gradio streaming",
            )

    def test_run_sd_cli_streams_download_and_subprocess_progress(self):
        hf_state = {
            "downloads": [],
            "download_delay": 1.1,
            "cache_hit": False,
            "repo_files": {
                "QuantStack/FLUX.1-Kontext-dev-GGUF": ["flux1-kontext-dev-Q4_K_S.gguf"],
                "ffxvs/vae-flux": ["ae.safetensors"],
                "comfyanonymous/flux_text_encoders": ["clip_l.safetensors"],
                "city96/t5-v1_1-xxl-encoder-gguf": ["t5-v1_1-xxl-encoder-Q4_K_M.gguf"],
            },
        }
        mod, _ = _load_template("image-edit-studio", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "sd-cli"
            fake_bin.write_text("#!/bin/sh\n")
            mod.SD_CLI_BIN = str(fake_bin)
            mod.SUPPORTED_FLAGS = {"--offload-to-cpu", "--vae-tiling"}

            def _fake_popen(cmd, *args, **kwargs):
                out_idx = cmd.index("-o") + 1
                out_file = Path(cmd[out_idx])
                return _FakePopen(
                    ["[INFO] loading flux\n", "[INFO] sampling 1/20\n"],
                    delay=0.35,
                    on_finish=lambda: out_file.write_bytes(b"png"),
                )

            with mock.patch.object(mod.subprocess, "Popen", side_effect=_fake_popen):
                gen = mod.run_sd_cli(
                    preset_name="FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)",
                    local_ckpt="(none)",
                    task="edit",
                    prompt="make it sunny",
                    negative_prompt="",
                    resolution="512x512",
                    steps=2,
                    cfg_scale=1.0,
                    guidance=2.5,
                    seed=7,
                    strength=1.0,
                    offload_cpu=True,
                    vae_tiling=True,
                    use_fa=False,
                    extra_flags="",
                    token="",
                )
                self.assertTrue(inspect.isgenerator(gen), "run_sd_cli must return a generator")
                updates = list(gen)

            self.assertGreaterEqual(len(updates), 4)
            joined = "\n".join(u[1] for u in updates[:-1])
            self.assertIn("download", joined.lower())
            self.assertIn("sampling 1/20", joined)
            self.assertIsNotNone(updates[-1][0])
            self.assertTrue(str(updates[-1][0]).endswith(".png"))

    def test_chroma_preset_resolves_newest_not_v18(self):
        hf_state = {
            "downloads": [],
            "repo_files": {
                "silveroxides/Chroma-GGUF": [
                    "chroma-unlocked-v18/chroma-unlocked-v18-Q4_K_M.gguf",
                    "chroma-unlocked-v28/chroma-unlocked-v28-Q4_K_M.gguf",
                    "chroma-unlocked-v29/chroma-unlocked-v29-Q4_K_M.gguf",
                    "chroma-unlocked-v29.5/chroma-unlocked-v29.5-Q4_K_M.gguf",
                ]
            },
        }
        mod, _ = _load_template("image-edit-studio", hf_state)
        preset = mod.DEFAULT_PRESETS["Chroma Unlocked (Q4_K_M, Uncensored T2I)"]
        resolved = mod.resolve_repo_file(preset["model_repo"], preset["model_file"], None)
        self.assertIn("v29.5", resolved)

    def test_upload_buffer_head_detaches_file_before_input_unmount(self):
        hf_state = {"downloads": [], "repo_files": {}}
        mod, _ = _load_template("image-edit-studio", hf_state)
        _assert_upload_buffer_head(self, mod)

    def test_output_images_are_not_interactive(self):
        hf_state = {"downloads": [], "repo_files": {}}
        mod, _ = _load_template("image-edit-studio", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            mod.build_ui()

        by_label = {c.label: c for c in mod.gr._components if c.kind == "Image"}
        for label in ("Edited Output", "Generated Output"):
            self.assertIn(label, by_label)
            self.assertIs(
                by_label[label].kwargs.get("interactive"),
                False,
                f"{label} should set interactive=False so it does not show an upload dropzone",
            )

    def test_closing_generator_terminates_subprocess_before_releasing_lock(self):
        hf_state = {
            "downloads": [],
            "cache_hit": True,
            "repo_files": {
                "QuantStack/FLUX.1-Kontext-dev-GGUF": ["flux1-kontext-dev-Q4_K_S.gguf"],
                "ffxvs/vae-flux": ["ae.safetensors"],
                "comfyanonymous/flux_text_encoders": ["clip_l.safetensors"],
                "city96/t5-v1_1-xxl-encoder-gguf": ["t5-v1_1-xxl-encoder-Q4_K_M.gguf"],
            },
        }
        mod, _ = _load_template("image-edit-studio", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "sd-cli"
            fake_bin.write_text("#!/bin/sh\n")
            mod.SD_CLI_BIN = str(fake_bin)
            mod.SUPPORTED_FLAGS = {"--offload-to-cpu", "--vae-tiling"}

            fake_proc = _BlockingFakePopen(mod.RUN_LOCK)
            with mock.patch.object(mod.subprocess, "Popen", return_value=fake_proc):
                gen = mod.run_sd_cli(
                    preset_name="FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)",
                    local_ckpt="(none)",
                    task="edit",
                    prompt="make the shirt blue",
                    negative_prompt="",
                    resolution="512x512",
                    steps=2,
                    cfg_scale=1.0,
                    guidance=2.5,
                    seed=7,
                    strength=1.0,
                    offload_cpu=True,
                    vae_tiling=True,
                    use_fa=False,
                    extra_flags="",
                    token="",
                )
                saw_line = False
                for _ in range(20):
                    _, log_txt = next(gen)
                    if "[INFO] loading" in log_txt:
                        saw_line = True
                        break
                self.assertTrue(saw_line, "did not observe subprocess output before closing generator")
                self.assertTrue(mod.RUN_LOCK.locked())
                gen.close()

            self.assertTrue(fake_proc.terminated, "closing generator must terminate running subprocess")
            self.assertTrue(
                fake_proc.lock_held_at_terminate,
                "subprocess must be terminated before RUN_LOCK is released",
            )
            self.assertFalse(mod.RUN_LOCK.locked(), "RUN_LOCK must be released after closing generator")

    def test_qwen_nsfw_lora_preset_stages_lora_dir_and_injects_prompt_tag(self):
        hf_state = {
            "downloads": [],
            "cache_hit": True,
            "repo_files": {
                "unsloth/Qwen-Image-Edit-2511-GGUF": ["qwen-image-edit-2511-Q4_K_M.gguf"],
                "Comfy-Org/Qwen-Image_ComfyUI": ["split_files/vae/qwen_image_vae.safetensors"],
                "unsloth/Qwen2.5-VL-7B-Instruct-GGUF": ["Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf"],
                "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora": [
                    "qwen-image-edit-plus-nsfw-lora.safetensors"
                ],
            },
        }
        mod, _ = _load_template("image-edit-studio", hf_state)
        captured_cmd: list[str] = []
        staged_is_symlink = False

        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "sd-cli"
            fake_bin.write_text("#!/bin/sh\n")
            mod.SD_CLI_BIN = str(fake_bin)
            mod.SUPPORTED_FLAGS = {
                "--offload-to-cpu",
                "--vae-tiling",
                "--model-args",
                "--lora-model-dir",
            }

            def _fake_popen(cmd, *args, **kwargs):
                nonlocal staged_is_symlink
                captured_cmd.extend(cmd)
                lora_dir = Path(cmd[cmd.index("--lora-model-dir") + 1])
                staged_lora = lora_dir / "qwen-image-edit-plus-nsfw-lora.safetensors"
                staged_is_symlink = staged_lora.is_symlink()
                out_file = Path(cmd[cmd.index("-o") + 1])
                return _FakePopen(["[INFO] ok\n"], delay=0.05, on_finish=lambda: out_file.write_bytes(b"png"))

            with mock.patch.object(mod.subprocess, "Popen", side_effect=_fake_popen):
                updates = list(
                    mod.run_sd_cli(
                        preset_name="Qwen-Image-Edit-2511 + MCNL NSFW LoRA (Q4_K_M, Multimodal Edit)",
                        local_ckpt="(none)",
                        task="edit",
                        prompt="nsfw edit",
                        negative_prompt="",
                        resolution="512x512",
                        steps=2,
                        cfg_scale=2.5,
                        guidance=0.0,
                        seed=42,
                        strength=1.0,
                        offload_cpu=True,
                        vae_tiling=True,
                        use_fa=False,
                        extra_flags="",
                        token="",
                    )
                )

            saved_png = updates[-1][0]
            self.assertIsNotNone(saved_png)
            self.assertIn("--lora-model-dir", captured_cmd)
            self.assertTrue(staged_is_symlink, "staged LoRA file must be a symlink inside --lora-model-dir")
            self.assertEqual(
                captured_cmd[captured_cmd.index("-p") + 1],
                "nsfw edit <lora:qwen-image-edit-plus-nsfw-lora:1.00>",
            )
            self.assertEqual(
                captured_cmd[captured_cmd.index("--model-args") + 1],
                "qwen_image_zero_cond_t=true",
            )
            meta = json.loads(Path(saved_png).with_suffix(".json").read_text(encoding="utf-8"))
            self.assertEqual(meta["prompt"], "nsfw edit")
            self.assertEqual(meta["lora_repo"], "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora")
            self.assertEqual(meta["lora_file"], "qwen-image-edit-plus-nsfw-lora.safetensors")
            self.assertEqual(meta["lora_scale"], 1.0)

    def test_qwen_nsfw_lora_preset_respects_manual_lora_tag_in_prompt(self):
        hf_state = {
            "downloads": [],
            "cache_hit": True,
            "repo_files": {
                "unsloth/Qwen-Image-Edit-2511-GGUF": ["qwen-image-edit-2511-Q4_K_M.gguf"],
                "Comfy-Org/Qwen-Image_ComfyUI": ["split_files/vae/qwen_image_vae.safetensors"],
                "unsloth/Qwen2.5-VL-7B-Instruct-GGUF": ["Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf"],
                "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora": [
                    "qwen-image-edit-plus-nsfw-lora.safetensors"
                ],
            },
        }
        mod, _ = _load_template("image-edit-studio", hf_state)
        captured_cmd: list[str] = []

        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "sd-cli"
            fake_bin.write_text("#!/bin/sh\n")
            mod.SD_CLI_BIN = str(fake_bin)
            mod.SUPPORTED_FLAGS = {
                "--offload-to-cpu",
                "--vae-tiling",
                "--model-args",
                "--lora-model-dir",
            }

            def _fake_popen(cmd, *args, **kwargs):
                captured_cmd.extend(cmd)
                out_file = Path(cmd[cmd.index("-o") + 1])
                return _FakePopen(["[INFO] ok\n"], delay=0.05, on_finish=lambda: out_file.write_bytes(b"png"))

            with mock.patch.object(mod.subprocess, "Popen", side_effect=_fake_popen):
                list(
                    mod.run_sd_cli(
                        preset_name="Qwen-Image-Edit-2511 + MCNL NSFW LoRA (Q4_K_M, Multimodal Edit)",
                        local_ckpt="(none)",
                        task="edit",
                        prompt="nsfw edit <lora:qwen-image-edit-plus-nsfw-lora:0.7>",
                        negative_prompt="",
                        resolution="512x512",
                        steps=2,
                        cfg_scale=2.5,
                        guidance=0.0,
                        seed=42,
                        strength=1.0,
                        offload_cpu=True,
                        vae_tiling=True,
                        use_fa=False,
                        extra_flags="",
                        token="",
                    )
                )

            prompt_arg = captured_cmd[captured_cmd.index("-p") + 1]
            self.assertEqual(prompt_arg.count("<lora:"), 1)
            self.assertIn("0.7", prompt_arg)

    def test_lora_preset_fails_cleanly_when_sd_cli_lacks_lora_flag(self):
        hf_state = {
            "downloads": [],
            "cache_hit": True,
            "repo_files": {
                "unsloth/Qwen-Image-Edit-2511-GGUF": ["qwen-image-edit-2511-Q4_K_M.gguf"],
                "Comfy-Org/Qwen-Image_ComfyUI": ["split_files/vae/qwen_image_vae.safetensors"],
                "unsloth/Qwen2.5-VL-7B-Instruct-GGUF": ["Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf"],
                "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora": [
                    "qwen-image-edit-plus-nsfw-lora.safetensors"
                ],
            },
        }
        mod, _ = _load_template("image-edit-studio", hf_state)

        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "sd-cli"
            fake_bin.write_text("#!/bin/sh\n")
            mod.SD_CLI_BIN = str(fake_bin)
            mod.SUPPORTED_FLAGS = {"--offload-to-cpu", "--model-args"}

            with mock.patch.object(mod.subprocess, "Popen") as mock_popen:
                updates = list(
                    mod.run_sd_cli(
                        preset_name="Qwen-Image-Edit-2511 + MCNL NSFW LoRA (Q4_K_M, Multimodal Edit)",
                        local_ckpt="(none)",
                        task="edit",
                        prompt="nsfw edit",
                        negative_prompt="",
                        resolution="512x512",
                        steps=2,
                        cfg_scale=2.5,
                        guidance=0.0,
                        seed=42,
                        strength=1.0,
                        offload_cpu=True,
                        vae_tiling=True,
                        use_fa=False,
                        extra_flags="",
                        token="",
                    )
                )

            mock_popen.assert_not_called()
            self.assertIsNone(updates[-1][0])
            self.assertIn("--lora-model-dir", updates[-1][1])

    def test_ideogram_4_6_3step_preset_wires_components_and_lora(self):
        hf_state = {
            "downloads": [],
            "cache_hit": True,
            "repo_files": {
                "leejet/Ideogram-4.6-dev-GGUF": ["ideogram_4.6-Q4_K_M.gguf"],
                "Comfy-Org/flux2-dev": ["split_files/vae/flux2-vae.safetensors"],
                "unsloth/Qwen3-VL-8B-Instruct-GGUF": ["Qwen3-VL-8B-Instruct-Q4_K_M.gguf"],
                "lvladikov/Ideogram-4.6-dev-Distill-3steps-eDMD-LADD-LoRA": [
                    "ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors"
                ],
            },
        }
        mod, _ = _load_template("image-edit-studio", hf_state)
        fast_name = "Ideogram 4.6 dev + 3-Step Distill LoRA (Q4_K_M, Fast Edit & T2I)"
        base_name = "Ideogram 4.6 dev (Q4_K_M, 12-Step Edit & T2I)"
        self.assertEqual(mod.preset_defaults(fast_name), (1.0, 0.0, 3))
        self.assertEqual(mod.preset_defaults(base_name), (1.0, 0.0, 12))

        captured_cmd: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.OUTPUTS_DIR = Path(tmp) / "outputs"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "sd-cli"
            fake_bin.write_text("#!/bin/sh\n")
            mod.SD_CLI_BIN = str(fake_bin)
            mod.SUPPORTED_FLAGS = {"--offload-to-cpu", "--vae-tiling", "--lora-model-dir"}

            def _fake_popen(cmd, *args, **kwargs):
                captured_cmd.extend(cmd)
                out_file = Path(cmd[cmd.index("-o") + 1])
                return _FakePopen(["[INFO] ok\n"], delay=0.05, on_finish=lambda: out_file.write_bytes(b"png"))

            with mock.patch.object(mod.subprocess, "Popen", side_effect=_fake_popen):
                updates = list(
                    mod.run_sd_cli(
                        preset_name=fast_name,
                        local_ckpt="(none)",
                        task="t2i",
                        prompt="neon sign reading homelab",
                        negative_prompt="",
                        resolution="1024x1024",
                        steps=3,
                        cfg_scale=1.0,
                        guidance=0.0,
                        seed=42,
                        strength=1.0,
                        offload_cpu=True,
                        vae_tiling=True,
                        use_fa=False,
                        extra_flags="",
                        token="",
                    )
                )

            self.assertIsNotNone(updates[-1][0])
            for flag in ("--diffusion-model", "--vae", "--llm", "--lora-model-dir"):
                self.assertIn(flag, captured_cmd)
            self.assertIn(
                "ideogram_4.6-Q4_K_M.gguf",
                captured_cmd[captured_cmd.index("--diffusion-model") + 1],
            )
            self.assertIn(
                "flux2-vae.safetensors",
                captured_cmd[captured_cmd.index("--vae") + 1],
            )
            self.assertIn(
                "Qwen3-VL-8B-Instruct-Q4_K_M.gguf",
                captured_cmd[captured_cmd.index("--llm") + 1],
            )
            self.assertEqual(
                captured_cmd[captured_cmd.index("-p") + 1],
                "neon sign reading homelab <lora:ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui:1.00>",
            )


class TestLLMLoopLab(unittest.TestCase):
    def test_load_button_streams_and_updates_loader_msg(self):
        hf_state = {
            "downloads": [],
            "download_delay": 1.1,
            "cache_hit": False,
            "health_ready_on": 2,
            "repo_files": {
                "HollowRose/Dory2.0-4B-GGUF": ["Dory2.0-4B-Q4_K_M.gguf"],
            },
        }
        mod, events = _load_template("llm-loop-lab", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            mod.build_ui()

        ev = _find_click(events, "Download & Load Model")
        self.assertTrue(
            inspect.isgeneratorfunction(ev["fn"]),
            "load_model_action must be a generator function",
        )
        self.assertEqual(
            len(ev["outputs"]),
            3,
            f"load_btn.click must output (status_md, loader_msg, logs_out), got {len(ev['outputs'])}",
        )

        # Streamed execution checks
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "llama-server"
            fake_bin.write_text("#!/bin/sh\n")
            mod.ENGINE_PATHS = {"dory": (str(fake_bin), tmp), "mainline": (str(fake_bin), tmp)}
            mod.MANAGER._help_cache["dory"] = "--jinja --override-kv"
            with mock.patch.object(
                mod.subprocess,
                "Popen",
                side_effect=lambda *a, **k: _FakePopen(["ggml_vulkan: RX 6700 XT\n", "listening\n"], delay=0.4),
            ):
                updates = list(
                    mod.load_model_action(
                        "HollowRose/Dory2.0-4B-GGUF",
                        "Q4_K_M",
                        "",
                        "(none)",
                        "dory",
                        2,
                        "last_loop",
                        8192,
                        99,
                        "",
                        "",
                    )
                )
        self.assertGreaterEqual(len(updates), 3)
        self.assertTrue(all(len(u) == 3 for u in updates))
        loader_msgs = "\n".join(u[1] for u in updates[:-1])
        self.assertIn("download", loader_msgs.lower())

    def test_run_loop_sweep_yields_during_download(self):
        hf_state = {
            "downloads": [],
            "download_delay": 1.1,
            "cache_hit": False,
            "health_ready_on": 1,
            "repo_files": {
                "HollowRose/Dory2.0-4B-GGUF": ["Dory2.0-4B-Q4_K_M.gguf"],
            },
        }
        mod, _ = _load_template("llm-loop-lab", hf_state)
        with tempfile.TemporaryDirectory() as tmp:
            mod.DATA_DIR = Path(tmp)
            mod.MODELS_DIR = Path(tmp) / "models"
            mod.PRESETS_FILE = Path(tmp) / "presets.json"
            mod.HF_CACHE_DIR = Path(tmp) / "hf"
            fake_bin = Path(tmp) / "llama-server"
            fake_bin.write_text("#!/bin/sh\n")
            mod.ENGINE_PATHS = {"dory": (str(fake_bin), tmp), "mainline": (str(fake_bin), tmp)}
            mod.MANAGER._help_cache["dory"] = "--jinja --override-kv"
            with mock.patch.object(
                mod.subprocess,
                "Popen",
                side_effect=lambda *a, **k: _FakePopen(["ready\n"], delay=0.1),
            ):
                updates = list(
                    mod.run_loop_sweep(
                        "2+2?",
                        "concise",
                        ["1"],
                        42,
                        0.2,
                        64,
                        "HollowRose/Dory2.0-4B-GGUF",
                        "Q4_K_M",
                        "",
                        "(none)",
                        "last_loop",
                        4096,
                        99,
                        "",
                        "",
                    )
                )
        status_msgs = "\n".join(u[2] for u in updates[:-1])
        self.assertIn("download", status_msgs.lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
