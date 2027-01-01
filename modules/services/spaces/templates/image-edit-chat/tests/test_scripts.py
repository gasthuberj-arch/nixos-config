"""Unit tests for image-edit-chat helper scripts."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from PIL import Image

TEMPLATE_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = TEMPLATE_DIR / "scripts"
IMAGE_PREP = SCRIPTS_DIR / "image_prep.py"
HF_FETCH = SCRIPTS_DIR / "hf_fetch.py"


def _load_hf_fetch():
    spec = importlib.util.spec_from_file_location("hf_fetch", HF_FETCH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {HF_FETCH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_cached_file(
    hf_home: Path,
    repo_id: str,
    rel_filename: str,
    content: bytes,
    rev: str = "abc123",
) -> Path:
    repo_dir = hf_home / "hub" / f"models--{repo_id.replace('/', '--')}"
    refs_dir = repo_dir / "refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    (refs_dir / "main").write_text(rev, encoding="utf-8")

    snap_file = repo_dir / "snapshots" / rev / rel_filename
    snap_file.parent.mkdir(parents=True, exist_ok=True)
    blobs_dir = repo_dir / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    blob_file = blobs_dir / f"blob_{Path(rel_filename).name}"
    blob_file.write_bytes(content)
    snap_file.symlink_to(blob_file)
    return snap_file


class ImagePrepTests(unittest.TestCase):
    def _run_prep(self, src: Path, dst: Path) -> dict[str, int]:
        proc = subprocess.run(
            [sys.executable, str(IMAGE_PREP), str(src), str(dst)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        return json.loads(proc.stdout)

    def test_exif_orientation_transposes_and_writes_rgb_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "rotated.jpg"
            dst = tmp_path / "out" / "prepared.png"

            img = Image.new("RGB", (800, 400), color=(10, 20, 30))
            exif = Image.Exif()
            exif[274] = 6  # Rotate 90 CW -> expected 400x800
            img.save(src, format="JPEG", exif=exif.tobytes())

            result = self._run_prep(src, dst)
            self.assertEqual(result["width"], 400)
            self.assertEqual(result["height"], 800)
            self.assertEqual(result["suggested_width"], 400)
            self.assertEqual(result["suggested_height"], 800)
            self.assertTrue(dst.is_file())

            with Image.open(dst) as saved:
                self.assertEqual(saved.format, "PNG")
                self.assertEqual(saved.mode, "RGB")
                self.assertEqual(saved.size, (400, 800))

    def test_suggested_dimensions_cover_aspect_and_bounds(self) -> None:
        cases = [
            ((1200, 2400), (512, 1024)),  # huge portrait
            ((2400, 1200), (1024, 512)),  # huge landscape
            ((512, 512), (512, 512)),     # square exact
            ((1000, 1000), (992, 992)),   # square rounded to 16
            ((100, 100), (256, 256)),     # tiny square clamped to min 256
            ((120, 60), (512, 256)),      # tiny landscape keeps 2:1
            ((4000, 200), (1024, 256)),   # extreme panorama clamped safely
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for idx, ((w, h), (exp_w, exp_h)) in enumerate(cases):
                with self.subTest(size=(w, h)):
                    src = tmp_path / f"in_{idx}.png"
                    dst = tmp_path / f"out_{idx}.png"
                    Image.new("RGBA", (w, h), color=(1, 2, 3, 255)).save(src)
                    result = self._run_prep(src, dst)
                    self.assertEqual(result["width"], w)
                    self.assertEqual(result["height"], h)
                    self.assertEqual(
                        (result["suggested_width"], result["suggested_height"]),
                        (exp_w, exp_h),
                    )
                    self.assertEqual(result["suggested_width"] % 16, 0)
                    self.assertEqual(result["suggested_height"] % 16, 0)

    def test_probe_mode_reads_exif_transposed_dimensions_and_handles_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "rotated_large.jpg"

            img = Image.new("RGB", (2048, 1024), color=(10, 20, 30))
            exif = Image.Exif()
            exif[274] = 6  # Rotate 90 CW -> 1024x2048 -> suggested 512x1024
            img.save(src, format="JPEG", exif=exif.tobytes())

            proc = subprocess.run(
                [sys.executable, str(IMAGE_PREP), "--probe", str(src)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            result = json.loads(proc.stdout)
            self.assertEqual(
                result,
                {
                    "width": 1024,
                    "height": 2048,
                    "suggested_width": 512,
                    "suggested_height": 1024,
                },
            )

            missing = subprocess.run(
                [sys.executable, str(IMAGE_PREP), "--probe", str(tmp_path / "missing.png")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(missing.returncode, 1)

            bad_usage = subprocess.run(
                [sys.executable, str(IMAGE_PREP), "--probe"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad_usage.returncode, 2)


class HfFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.hf_fetch = _load_hf_fetch()

    def _run_main(self, argv: list[str], env: dict[str, str] | None = None) -> tuple[int, list[dict]]:
        buf = io.StringIO()
        patch_env = mock.patch.dict(os.environ, env or {}, clear=False)
        with patch_env, redirect_stdout(buf):
            code = self.hf_fetch.main(argv)
        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        return code, events

    def test_resolve_repo_file_version_sorting_and_mmproj(self) -> None:
        chroma_files = [
            "Chroma-unlocked-v9.5-q4_k_m.gguf",
            "Chroma-unlocked-v48.2-q4_k_m.gguf",
            "Chroma-unlocked-v48.10-q4_k_m.gguf",
            "Chroma-unlocked-v48.10-q4_k_m-extra.gguf",
            "mmproj-Chroma-v99.0-q4_k_m.gguf",
            "README.md",
        ]
        with mock.patch.object(self.hf_fetch, "list_repo_files", return_value=chroma_files):
            picked = self.hf_fetch.resolve_repo_file("silveroxides/Chroma-GGUF", "q4_k_m", None)
            self.assertEqual(picked, "Chroma-unlocked-v48.10-q4_k_m.gguf")

            picked_mmproj = self.hf_fetch.resolve_repo_file(
                "silveroxides/Chroma-GGUF", "mmproj", None
            )
            self.assertEqual(picked_mmproj, "mmproj-Chroma-v99.0-q4_k_m.gguf")

            exact = self.hf_fetch.resolve_repo_file(
                "silveroxides/Chroma-GGUF", "README.md", None
            )
            self.assertEqual(exact, "README.md")

            with self.assertRaises(ValueError):
                self.hf_fetch.resolve_repo_file("silveroxides/Chroma-GGUF", "q8_0", None)

    def test_status_is_readonly_and_reports_cache_and_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hf_home = tmp_path / "hf"
            data_dir = tmp_path / "data"

            _make_cached_file(
                hf_home,
                "ffxvs/vae-flux",
                "ae.safetensors",
                b"vae-bytes",
            )
            incomplete_dir = (
                hf_home
                / "hub"
                / "models--unsloth--Qwen-Image-Edit-2511-GGUF"
                / "blobs"
            )
            incomplete_dir.mkdir(parents=True, exist_ok=True)
            (incomplete_dir / "deadbeef.incomplete").write_bytes(b"0123456789")

            preset = {
                "name": "Test Status Preset",
                "mode": "edit",
                "model_repo": "unsloth/Qwen-Image-Edit-2511-GGUF",
                "model_file": "Q4_K_M",
                "vae_repo": "ffxvs/vae-flux",
                "vae_file": "ae.safetensors",
            }
            preset_path = tmp_path / "preset.json"
            preset_path.write_text(json.dumps(preset), encoding="utf-8")

            code, events = self._run_main(
                ["--status", str(preset_path), "--data-dir", str(data_dir)],
                env={"HF_HOME": str(hf_home)},
            )
            self.assertEqual(code, 0)
            self.assertFalse(data_dir.exists())

            cache_events = {ev["slot"]: ev for ev in events if ev["event"] == "cache"}
            self.assertTrue(cache_events["vae"]["hit"])
            self.assertEqual(cache_events["vae"]["bytes"], len(b"vae-bytes"))
            self.assertFalse(cache_events["diffusion_model"]["hit"])
            self.assertEqual(cache_events["diffusion_model"]["partial_bytes"], 10)
            self.assertEqual(events[-1]["event"], "done")

    def test_fetch_symlinks_recipe_and_ndjson_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hf_home = tmp_path / "hf"
            data_dir = tmp_path / "data"

            vae_snap = _make_cached_file(
                hf_home,
                "Comfy-Org/Qwen-Image_ComfyUI",
                "split_files/vae/qwen_image_vae.safetensors",
                b"vae-data",
            )
            downloaded_model = _make_cached_file(
                hf_home,
                "unsloth/Qwen-Image-Edit-2511-GGUF",
                "qwen-image-edit-2511-Q4_K_M.gguf",
                b"model-data-1234",
            )
            lora_snap = _make_cached_file(
                hf_home,
                "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora",
                "bad:name<lora>.safetensors",
                b"lora-data",
            )
            llm_snap = _make_cached_file(
                hf_home,
                "unsloth/Qwen2.5-VL-7B-Instruct-GGUF",
                "Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf",
                b"llm-data",
            )

            repo_files = {
                "unsloth/Qwen-Image-Edit-2511-GGUF": ["qwen-image-edit-2511-Q4_K_M.gguf"],
                "Comfy-Org/Qwen-Image_ComfyUI": ["split_files/vae/qwen_image_vae.safetensors"],
                "unsloth/Qwen2.5-VL-7B-Instruct-GGUF": ["Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf"],
                "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora": ["bad:name<lora>.safetensors"],
            }

            def fake_download(repo_id, filename, token=None, local_files_only=False, tqdm_class=None):
                if repo_id == "unsloth/Qwen-Image-Edit-2511-GGUF" and local_files_only:
                    raise FileNotFoundError("cache miss")
                if repo_id == "unsloth/Qwen-Image-Edit-2511-GGUF":
                    if tqdm_class is not None:
                        bar = tqdm_class(total=15)
                        bar.update(15)
                    return str(downloaded_model)
                if repo_id == "Comfy-Org/Qwen-Image_ComfyUI":
                    return str(vae_snap)
                if repo_id == "unsloth/Qwen2.5-VL-7B-Instruct-GGUF":
                    return str(llm_snap)
                if repo_id == "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora":
                    return str(lora_snap)
                raise AssertionError(f"Unexpected download {repo_id} {filename}")

            qwen_preset = {
                "name": "Qwen-Image-Edit-2511 (Q4_K_M, Multimodal Edit)",
                "mode": "edit",
                "model_repo": "unsloth/Qwen-Image-Edit-2511-GGUF",
                "model_file": "Q4_K_M",
                "vae_repo": "Comfy-Org/Qwen-Image_ComfyUI",
                "vae_file": "split_files/vae/qwen_image_vae.safetensors",
                "llm_repo": "unsloth/Qwen2.5-VL-7B-Instruct-GGUF",
                "llm_file": "Q4_K_M",
                "lora_repo": "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora",
                "lora_file": "bad:name<lora>.safetensors",
                "lora_scale": 1.0,
                "steps": 20,
                "cfg_scale": 2.5,
                "sampler": "euler",
                "extra_model_args": "qwen_image_zero_cond_t=true",
            }
            preset_path = tmp_path / "qwen.json"
            preset_path.write_text(json.dumps(qwen_preset), encoding="utf-8")

            with (
                mock.patch.object(
                    self.hf_fetch,
                    "list_repo_files",
                    side_effect=lambda repo_id, token=None: repo_files[repo_id],
                ),
                mock.patch.object(self.hf_fetch, "hf_hub_download", side_effect=fake_download),
            ):
                code, events = self._run_main(
                    ["--fetch", str(preset_path)],
                    env={"HF_HOME": str(hf_home), "DATA_DIR": str(data_dir)},
                )

            self.assertEqual(code, 0)
            event_types = {ev["event"] for ev in events}
            for required in ("resolving", "cache", "progress", "symlink", "recipe", "done"):
                self.assertIn(required, event_types)

            prog = next(ev for ev in events if ev["event"] == "progress")
            self.assertIn("bytes", prog)
            self.assertIn("total", prog)
            self.assertIn("rate", prog)
            self.assertIn("eta_sec", prog)
            self.assertEqual(prog["file_index"], 1)
            self.assertEqual(prog["file_count"], 4)

            sd_models = data_dir / "sd-models"
            self.assertTrue((sd_models / "diffusion_models" / "qwen-image-edit-2511-Q4_K_M.gguf").is_symlink())
            self.assertTrue((sd_models / "vae" / "qwen_image_vae.safetensors").is_symlink())
            self.assertTrue((sd_models / "text_encoders" / "Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf").is_symlink())
            lora_entry = sd_models / "loras" / "bad_name_lora_.safetensors"
            self.assertTrue(lora_entry.is_file())
            self.assertFalse(lora_entry.is_symlink())
            self.assertTrue(os.path.samefile(lora_entry, lora_snap.resolve()))

            recipe_files = list((sd_models / "recipes").glob("*.json"))
            self.assertEqual(len(recipe_files), 1)
            recipe = json.loads(recipe_files[0].read_text(encoding="utf-8"))
            self.assertEqual(recipe["schema_version"], 1)
            self.assertEqual(recipe["id"], "qwen-image-edit-2511-q4-k-m-multimodal-edit")
            self.assertEqual(recipe["features"], ["ref_images"])
            self.assertEqual(recipe["context"], {"model_args": "qwen_image_zero_cond_t=true"})
            self.assertEqual(
                recipe["slots"],
                [
                    {"id": "diffusion_model", "required": True},
                    {"id": "vae", "required": True},
                    {"id": "llm", "required": True},
                ],
            )
            self.assertEqual(
                recipe["models"],
                {
                    "diffusion_model": "diffusion_models/qwen-image-edit-2511-Q4_K_M.gguf",
                    "vae": "vae/qwen_image_vae.safetensors",
                    "llm": "text_encoders/Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf",
                },
            )
            self.assertEqual(
                recipe["defaults"],
                {"steps": 20, "cfg_scale": 2.5, "sampling_method": "euler"},
            )
            for forbidden in ("diffusion_model", "vae", "llm", "clip_l", "t5xxl", "required_slots", "sample_params", "model_args"):
                self.assertNotIn(forbidden, recipe)

    def test_non_qwen_recipe_omits_model_args_and_token_never_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hf_home = tmp_path / "hf"
            data_dir = tmp_path / "data"

            fake_tok = "".join(["sample", "_", "env", "_", "cred", "_", "999"])
            model_snap = _make_cached_file(
                hf_home,
                "city96/FLUX.1-schnell-gguf",
                "flux1-schnell-Q4_K_S.gguf",
                b"flux",
            )
            vae_snap = _make_cached_file(
                hf_home,
                "ffxvs/vae-flux",
                "ae.safetensors",
                b"vae",
            )
            clip_snap = _make_cached_file(
                hf_home,
                "comfyanonymous/flux_text_encoders",
                "clip_l.safetensors",
                b"clip",
            )
            t5_snap = _make_cached_file(
                hf_home,
                "city96/t5-v1_1-xxl-encoder-gguf",
                "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
                b"t5",
            )
            snaps = {
                "city96/FLUX.1-schnell-gguf": str(model_snap),
                "ffxvs/vae-flux": str(vae_snap),
                "comfyanonymous/flux_text_encoders": str(clip_snap),
                "city96/t5-v1_1-xxl-encoder-gguf": str(t5_snap),
            }
            preset = {
                "name": "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)",
                "mode": "t2i",
                "model_repo": "city96/FLUX.1-schnell-gguf",
                "model_file": "flux1-schnell-Q4_K_S.gguf",
                "vae_repo": "ffxvs/vae-flux",
                "vae_file": "ae.safetensors",
                "clip_l_repo": "comfyanonymous/flux_text_encoders",
                "clip_l_file": "clip_l.safetensors",
                "t5xxl_repo": "city96/t5-v1_1-xxl-encoder-gguf",
                "t5xxl_file": "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
                "steps": 4,
                "cfg_scale": 1.0,
                "sampler": "euler",
            }
            preset_path = tmp_path / "flux.json"
            preset_path.write_text(json.dumps(preset), encoding="utf-8")

            with (
                mock.patch.object(
                    self.hf_fetch,
                    "list_repo_files",
                    side_effect=lambda repo_id, token=None: [Path(snaps[repo_id]).name],
                ),
                mock.patch.object(
                    self.hf_fetch,
                    "hf_hub_download",
                    side_effect=lambda repo_id, filename, token=None, local_files_only=False, tqdm_class=None: snaps[repo_id],
                ),
            ):
                code, events = self._run_main(
                    ["--fetch", str(preset_path), "--data-dir", str(data_dir)],
                    env={"HF_HOME": str(hf_home), "HF_TOKEN": fake_tok},
                )

            self.assertEqual(code, 0)
            self.assertNotIn(fake_tok, json.dumps(events))
            recipe_event = next(ev for ev in events if ev["event"] == "recipe")
            self.assertNotIn("context", recipe_event["recipe"])
            self.assertNotIn("features", recipe_event["recipe"])
            self.assertIn("clip_l", recipe_event["recipe"]["models"])
            self.assertIn("t5xxl", recipe_event["recipe"]["models"])

            # Error path must also redact HF_TOKEN
            with mock.patch.object(
                self.hf_fetch,
                "list_repo_files",
                side_effect=RuntimeError(f"upstream rejected {fake_tok}"),
            ):
                err_code, err_events = self._run_main(
                    ["--fetch", str(preset_path), "--data-dir", str(data_dir)],
                    env={"HF_HOME": str(hf_home), "HF_TOKEN": fake_tok},
                )

            self.assertNotEqual(err_code, 0)
            self.assertEqual(err_events[-1]["event"], "error")
            self.assertNotIn(fake_tok, json.dumps(err_events))

    def test_sync_recipes_only_syncs_cached_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hf_home = tmp_path / "hf"
            data_dir = tmp_path / "data"

            _make_cached_file(hf_home, "ffxvs/vae-flux", "ae.safetensors", b"vae")
            _make_cached_file(
                hf_home,
                "silveroxides/Chroma-GGUF",
                "Chroma-v48.0-q4_k_m.gguf",
                b"chroma",
            )
            presets = {
                "Chroma Cached": {
                    "mode": "t2i",
                    "model_repo": "silveroxides/Chroma-GGUF",
                    "model_file": "q4_k_m",
                    "vae_repo": "ffxvs/vae-flux",
                    "vae_file": "ae.safetensors",
                    "steps": 24,
                    "cfg_scale": 4.0,
                    "sampler": "euler",
                },
                "Missing Preset": {
                    "mode": "edit",
                    "model_repo": "org/missing-model",
                    "model_file": "Q4_K_M",
                    "vae_repo": "ffxvs/vae-flux",
                    "vae_file": "ae.safetensors",
                },
            }
            presets_path = tmp_path / "presets.json"
            presets_path.write_text(json.dumps(presets), encoding="utf-8")

            code, events = self._run_main(
                ["--sync-recipes", str(presets_path), "--data-dir", str(data_dir)],
                env={"HF_HOME": str(hf_home)},
            )
            self.assertEqual(code, 0)
            recipe_files = sorted(p.name for p in (data_dir / "sd-models" / "recipes").glob("*.json"))
            self.assertEqual(recipe_files, ["chroma-cached.json"])
            self.assertEqual(events[-1]["event"], "done")
            self.assertEqual(events[-1]["synced"], ["chroma-cached"])
            self.assertEqual(events[-1]["skipped"], ["missing-preset"])


    def test_progress_tqdm_tracks_xet_transfer_bar_and_eta(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            tqdm_cls = self.hf_fetch._make_progress_tqdm(
                "diffusion_model",
                "org/repo",
                "model.gguf",
                None,
                file_index=2,
                file_count=4,
            )
            tqdm_cls.emit_initial()
            transfer_bar = tqdm_cls(desc="Downloading bytes", total=1000)
            transfer_bar.update(500)
            transfer_bar.update_transfer(500)

        events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        self.assertGreaterEqual(len(events), 2)
        self.assertEqual(events[0]["bytes"], 0)
        self.assertEqual(events[0]["file_index"], 2)
        self.assertEqual(events[0]["file_count"], 4)
        self.assertIsNone(events[0]["eta_sec"])
        last = events[-1]
        self.assertEqual(last["bytes"], 1000)
        self.assertEqual(last["total"], 1000)
        self.assertGreater(last["rate"], 0)
        self.assertEqual(last["eta_sec"], 0.0)


class TestAppJsUploadBuffer(unittest.TestCase):
    def _run_upload_buffer_harness(self, test_body: str) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node not available to execute upload buffer DOM harness")

        app_js_path = TEMPLATE_DIR / "app" / "assets" / "js" / "app.js"
        source = app_js_path.read_text(encoding="utf-8")
        self.assertIn("function setupUploadBuffer(", source, "app.js must define setupUploadBuffer")

        # Strip ES imports and top-level liveSocket startup so we can execute setupUploadBuffer in Node.
        body = re.sub(r"^\s*import\s+.*$", "", source, flags=re.MULTILINE)
        body = re.sub(r"const liveSocket\s*=[\s\S]*?^\s*\}\)\s*$", "const liveSocket = null;", body, flags=re.MULTILINE)
        body = re.sub(r"^liveSocket\.connect\(\).*$", "", body, flags=re.MULTILINE)
        body = re.sub(r"^window\.liveSocket\s*=.*$", "", body, flags=re.MULTILINE)
        body = re.sub(r"^window\.studioIdleControl\s*=.*$", "", body, flags=re.MULTILINE)
        body = re.sub(r"^setupUploadBuffer\(\).*$", "", body, flags=re.MULTILINE)

        harness = r"""
const assert = require("node:assert/strict");

function makeDom() {
  const captureListeners = { input: [], change: [] };
  const bubbleListeners = { input: [], change: [] };
  const target = {
    hidden: false,
    documentElement: {},
    querySelector: () => null,
    getElementById: () => null,
    addEventListener(type, fn, opts) {
      if (type !== "change" && type !== "input") return;
      const isCapture = opts === true || (opts && opts.capture === true);
      (isCapture ? captureListeners[type] : bubbleListeners[type]).push(fn);
    },
  };
  function dispatch(type, input) {
    let stopped = false;
    const ev = {
      type,
      target: input,
      bubbles: true,
      stopImmediatePropagation() { stopped = true; },
      stopPropagation() { stopped = true; },
    };
    for (const fn of captureListeners[type]) {
      fn(ev);
      if (stopped) return;
    }
    for (const fn of bubbleListeners[type]) {
      fn(ev);
      if (stopped) return;
    }
  }
  return {
    doc: target,
    captureListeners,
    bubbleListeners,
    dispatch,
    dispatchChange(input) { dispatch("change", input); },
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
""" + body + test_body
        res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=15)
        self.assertEqual(
            res.returncode,
            0,
            f"upload buffer DOM harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        self.assertIn("HARNESS_OK", res.stdout)

    def test_upload_buffer_detaches_volatile_android_file_and_skips_oversized(self) -> None:
        self._run_upload_buffer_harness(r"""
setupUploadBuffer(dom.doc);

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
      dom.dispatch(ev.type, input);
      return true;
    },
  };

  const volatileFile = {
    name,
    type,
    size: payload.length,
    lastModified: 1700000000000,
    async arrayBuffer() {
      if (!input.connected) {
        const err = new Error("NotReadableError");
        err.name = "NotReadableError";
        throw err;
      }
      return payload.buffer.slice(payload.byteOffset, payload.byteOffset + payload.byteLength);
    },
  };
  input.files = [volatileFile];

  dom.bubbleListeners.change.length = 0;
  dom.bubbleListeners.change.push(async () => {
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

async function runOversizedCase() {
  let readCalled = false;
  let received = null;
  let doneResolve;
  const done = new Promise((r) => { doneResolve = r; });

  const input = {
    tagName: "INPUT",
    type: "file",
    dataset: {},
    files: [],
    dispatchEvent(ev) {
      dom.dispatch(ev.type, input);
      return true;
    },
  };

  const bigFile = {
    name: "huge.png",
    type: "image/png",
    size: 20 * 1024 * 1024 + 1,
    lastModified: 1700000000000,
    async arrayBuffer() {
      readCalled = true;
      return new ArrayBuffer(0);
    },
  };
  input.files = [bigFile];

  dom.bubbleListeners.change.length = 0;
  dom.bubbleListeners.change.push(() => {
    received = input.files[0];
    doneResolve();
  });

  dom.dispatchChange(input);
  await Promise.race([
    done,
    new Promise((_, rej) => origSetTimeout(() => rej(new Error("timed out")), 2000)),
  ]);
  assert.equal(readCalled, false, "oversized file must not be buffered in RAM");
  assert.equal(received, bigFile, "oversized file should pass through untouched for :too_large error");
}

(async () => {
  await runCase("1000008444.png", "image/png", "image/png", Buffer.from([0x89, 0x50, 0x4e, 0x47, 1, 2, 3, 4]));
  await runCase("1000008444.png", "", "image/png", Buffer.from([0x89, 0x50, 0x4e, 0x47, 5, 6, 7, 8]));
  await runOversizedCase();
  console.log("HARNESS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""")

    def test_upload_buffer_blocks_input_event_race_before_change(self) -> None:
        self._run_upload_buffer_harness(r"""
setupUploadBuffer(dom.doc);

(async () => {
  const payload = Buffer.from([0x89, 0x50, 0x4e, 0x47, 9, 8, 7, 6]);
  let inputEventsSeen = 0;
  let changeEventsSeen = 0;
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
      dom.dispatch(ev.type, input);
      return true;
    },
  };

  const volatileFile = {
    name: "1000008441.png",
    type: "image/png",
    size: payload.length,
    lastModified: 1700000000000,
    async arrayBuffer() {
      if (!input.connected) {
        const err = new Error("NotReadableError");
        err.name = "NotReadableError";
        throw err;
      }
      return payload.buffer.slice(payload.byteOffset, payload.byteOffset + payload.byteLength);
    },
  };
  input.files = [volatileFile];

  // Downstream LiveView-like listeners on both input and change
  dom.bubbleListeners.input.push(() => {
    inputEventsSeen += 1;
  });
  dom.bubbleListeners.change.push(async () => {
    changeEventsSeen += 1;
    // Simulate Android revoking the content:// URI before EntryUploader reads it
    input.connected = false;
    await Promise.resolve();
    const f = input.files[0];
    const buf = await f.arrayBuffer();
    received = { bytes: Buffer.from(buf), file: f };
    doneResolve();
  });

  // Simulate Brave/Chromium on Android firing input immediately before change
  dom.dispatch("input", input);
  dom.dispatch("change", input);

  await Promise.race([
    done,
    new Promise((_, rej) => origSetTimeout(() => rej(new Error("timed out")), 2000)),
  ]);
  // Flush microtasks/timers to verify no duplicate change event arrives
  await new Promise((r) => origSetTimeout(r, 20));

  assert.equal(inputEventsSeen, 0, "downstream input listener must not receive unbuffered volatile file");
  assert.equal(changeEventsSeen, 1, "downstream change listener must fire exactly once with buffered file");
  assert.equal(input.dataset.studioBuffering, undefined, "studioBuffering flag must be cleared");
  assert.equal(input.dataset.studioBuffered, undefined, "studioBuffered flag must be cleared");
  assert.notEqual(received.file, volatileFile, "downstream must receive buffered File, not volatile original");
  assert.deepEqual(received.bytes, payload, "buffered file bytes mismatch after revocation");
  console.log("HARNESS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""")


if __name__ == "__main__":
    unittest.main()
