"""Hugging Face cache status, downloader, symlink manager, and sd-server recipe bridge."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    from huggingface_hub import hf_hub_download, list_repo_files
    from huggingface_hub.utils import tqdm as _hf_tqdm_base
except ImportError:  # pragma: no cover - exercised only without huggingface_hub installed
    def list_repo_files(repo_id: str, token: str | None = None) -> list[str]:
        raise RuntimeError("huggingface_hub is required to list repository files.")

    def hf_hub_download(
        repo_id: str,
        filename: str,
        token: str | None = None,
        local_files_only: bool = False,
        tqdm_class: Any = None,
    ) -> str:
        raise RuntimeError("huggingface_hub is required to download model files.")

    class _hf_tqdm_base:  # type: ignore[no-redef]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.total = kwargs.get("total")
            self.n = 0

        def update(self, n: float | None = 1) -> bool | None:
            if n:
                self.n += n
            return True

        def reset(self, total: float | None = None) -> None:
            if total is not None:
                self.total = total
            self.n = 0

        def close(self) -> None:
            pass


# (preset_prefix, recipe_slot, sd_models_subdir, required_for_recipe)
COMPONENTS: list[tuple[str, str, str, bool]] = [
    ("model", "diffusion_model", "diffusion_models", True),
    ("vae", "vae", "vae", True),
    ("clip_l", "clip_l", "text_encoders", True),
    ("t5xxl", "t5xxl", "text_encoders", True),
    ("llm", "llm", "text_encoders", True),
    ("llm_vision", "llm_vision", "text_encoders", True),
    ("lora", "lora", "loras", False),
]

VERSION_RE = re.compile(r"-v(\d+(?:\.\d+)*)")
WEIGHT_EXTS = (".gguf", ".safetensors", ".ckpt")
FALLBACK_EXTS = (".gguf", ".safetensors")
SCHEMA_VERSION = 1


def _redact(text: str, token: str | None) -> str:
    if token and len(token) >= 4 and token in text:
        return text.replace(token, "[REDACTED]")
    return text


def _emit(payload: dict[str, Any], token: str | None = None) -> None:
    raw = json.dumps(payload, separators=(",", ":"))
    print(_redact(raw, token), flush=True)


def sanitize_filename(filename: str) -> str:
    """Return a filesystem- and API-safe basename for sd-server symlinks."""
    base = Path(filename).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned or "model"


def slugify(name: str) -> str:
    """Return a lowercase hyphenated slug for recipe filenames."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return cleaned or "preset"


def resolve_from_files(files: list[str], repo_id: str, hint: str) -> str:
    """Pick the best weight file from a listing using version-aware matching."""
    clean_repo = repo_id.strip()
    clean_hint = hint.strip()
    if not clean_repo:
        raise ValueError("Missing repo_id for component.")
    if clean_hint in files:
        return clean_hint

    hint_low = clean_hint.lower()
    if hint_low:
        matches = [
            f
            for f in files
            if hint_low in f.lower() and f.lower().endswith(WEIGHT_EXTS)
        ]
        if matches:
            non_mmproj = [f for f in matches if "mmproj" not in f.lower()]
            candidates = (
                non_mmproj if non_mmproj and "mmproj" not in hint_low else matches
            )
            if any(VERSION_RE.search(c.lower()) for c in candidates):
                def _ver_key(name: str) -> tuple[tuple[int, ...], int, str]:
                    match = VERSION_RE.search(name.lower())
                    ver = tuple(int(p) for p in match.group(1).split(".")) if match else ()
                    return (ver, -len(name), name)

                candidates.sort(key=_ver_key, reverse=True)
            else:
                candidates.sort(key=lambda s: (len(s), s))
            return candidates[0]

    fallback = [
        f
        for f in files
        if f.lower().endswith(FALLBACK_EXTS) and "mmproj" not in f.lower()
    ]
    if not fallback:
        raise ValueError(f"Could not find matching weight '{clean_hint}' in {clean_repo}.")
    if clean_hint:
        raise ValueError(
            f"No file matching '{clean_hint}' in {clean_repo}. "
            f"Available: {', '.join(fallback[:8])}"
        )
    return sorted(fallback, key=len)[0]


def resolve_repo_file(repo_id: str, hint: str, token: str | None) -> str:
    """Resolve a Hugging Face repo file using the exact image-edit-studio rules."""
    clean_repo = repo_id.strip()
    if not clean_repo:
        raise ValueError("Missing repo_id for component.")
    tok = token.strip() if token else None
    files = list_repo_files(repo_id=clean_repo, token=tok)
    return resolve_from_files(files, clean_repo, hint)


def _hub_cache_dir(hf_home: Path) -> Path:
    override = os.environ.get("HUGGINGFACE_HUB_CACHE", "").strip()
    return Path(override) if override else hf_home / "hub"


def _repo_cache_dir(hf_home: Path, repo_id: str) -> Path:
    return _hub_cache_dir(hf_home) / f"models--{repo_id.replace('/', '--')}"


def _incomplete_bytes(repo_dir: Path) -> int:
    blobs_dir = repo_dir / "blobs"
    if not blobs_dir.is_dir():
        return 0
    total = 0
    for entry in blobs_dir.glob("*.incomplete"):
        try:
            total += entry.stat().st_size
        except OSError:
            pass
    return total


def _snapshot_dirs(repo_dir: Path) -> list[Path]:
    snaps_root = repo_dir / "snapshots"
    if not snaps_root.is_dir():
        return []
    ordered: list[Path] = []
    ref_main = repo_dir / "refs" / "main"
    if ref_main.is_file():
        rev = ref_main.read_text(encoding="utf-8").strip()
        candidate = snaps_root / rev
        if rev and candidate.is_dir():
            ordered.append(candidate)
    for child in sorted(snaps_root.iterdir()):
        if child.is_dir() and child not in ordered:
            ordered.append(child)
    return ordered


def _find_cached_local(hf_home: Path, repo_id: str, hint: str) -> tuple[str | None, Path | None, int]:
    """Read-only lookup of a cached snapshot matching repo_id and hint."""
    repo_dir = _repo_cache_dir(hf_home, repo_id)
    partial = _incomplete_bytes(repo_dir)
    if not repo_dir.is_dir():
        return None, None, partial

    for snap_dir in _snapshot_dirs(repo_dir):
        rel_files: list[str] = []
        for path in snap_dir.rglob("*"):
            if path.is_file() or path.is_symlink():
                try:
                    if path.exists():
                        rel_files.append(path.relative_to(snap_dir).as_posix())
                except OSError:
                    continue
        if not rel_files:
            continue
        try:
            picked = resolve_from_files(rel_files, repo_id, hint)
        except ValueError:
            continue
        target = snap_dir / picked
        try:
            size = target.stat().st_size
        except OSError:
            size = 0
        return picked, target, size

    return None, None, partial


def _configured_components(preset: dict[str, Any]) -> list[tuple[str, str, str, bool, str, str]]:
    items: list[tuple[str, str, str, bool, str, str]] = []
    for prefix, slot, subdir, required in COMPONENTS:
        repo_id = str(preset.get(f"{prefix}_repo") or "").strip()
        if not repo_id:
            continue
        hint = str(preset.get(f"{prefix}_file") or "").strip()
        items.append((prefix, slot, subdir, required, repo_id, hint))
    return items


def _ensure_link(link_path: Path, target_path: Path, prefer_hardlink: bool = False) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    resolved = target_path.resolve() if prefer_hardlink else target_path

    if prefer_hardlink and link_path.exists() and not link_path.is_symlink():
        try:
            if os.path.samefile(link_path, resolved):
                return
        except OSError:
            pass
    elif not prefer_hardlink and link_path.is_symlink():
        try:
            if os.readlink(link_path) == str(resolved):
                return
        except OSError:
            pass

    fd, tmp_name = tempfile.mkstemp(prefix=".link_", dir=link_path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_path.unlink(missing_ok=True)
    try:
        if prefer_hardlink:
            try:
                os.link(resolved, tmp_path)
            except OSError:
                tmp_path.symlink_to(target_path)
        else:
            tmp_path.symlink_to(target_path)
        os.replace(tmp_path, link_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".recipe_", suffix=".json", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def build_recipe(preset: dict[str, Any], slot_relpaths: dict[str, str]) -> dict[str, Any]:
    """Build an sd-server v1 recipe JSON dict matching model_catalog.cpp."""
    name = str(preset.get("name") or preset.get("slug") or "preset").strip()
    slug = slugify(str(preset.get("slug") or name))
    mode = str(preset.get("mode") or "both").strip().lower()
    active_slots = [slot for _, slot, _, required in COMPONENTS if required and slot in slot_relpaths]
    features = ["ref_images"] if mode in ("edit", "both") else []

    defaults: dict[str, Any] = {
        "steps": int(preset.get("steps") or 20),
        "cfg_scale": float(preset.get("cfg_scale") if preset.get("cfg_scale") is not None else 1.0),
        "sampling_method": str(preset.get("sampler") or "euler"),
    }
    guidance = preset.get("guidance")
    if guidance is not None and float(guidance) > 0:
        defaults["distilled_guidance"] = float(guidance)

    recipe: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "id": slug,
        "name": name,
        "slots": [{"id": slot, "required": True} for slot in active_slots],
        "models": {slot: slot_relpaths[slot] for slot in active_slots},
        "defaults": defaults,
    }
    if features:
        recipe["features"] = features

    extra_model_args = str(preset.get("extra_model_args") or "").strip()
    if extra_model_args:
        recipe["context"] = {"model_args": extra_model_args}

    return recipe


def _load_json_arg(raw: str) -> Any:
    candidate = Path(raw)
    if candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8"))
    stripped = raw.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        return json.loads(stripped)
    raise FileNotFoundError(f"Preset JSON file not found: {raw}")


def _normalize_presets(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        if "model_repo" in data:
            return [data]
        items: list[dict[str, Any]] = []
        for key, val in data.items():
            if isinstance(key, str) and isinstance(val, dict):
                entry = dict(val)
                entry.setdefault("name", key)
                items.append(entry)
        return items
    raise ValueError("Preset JSON must be an object or array of objects.")


def _make_progress_tqdm(
    slot: str,
    repo_id: str,
    filename: str,
    token: str | None,
    file_index: int = 1,
    file_count: int = 1,
):
    start_t = time.monotonic()
    last_emit = [0.0]
    state: dict[str, int] = {"n": 0, "net_n": 0, "total": 0}

    def _emit_progress(force: bool = False) -> None:
        now = time.monotonic()
        effective = max(state["n"], state["net_n"])
        total = state["total"]
        if total > 0:
            effective = min(effective, total)
        if not force and (now - last_emit[0]) < 0.25 and (total == 0 or effective < total):
            return
        last_emit[0] = now
        elapsed = max(now - start_t, 1e-6)
        rate = effective / elapsed if effective > 0 else 0.0
        eta_sec: float | None
        if total > 0 and effective >= total:
            eta_sec = 0.0
        elif total > 0 and rate > 0:
            eta_sec = round((total - effective) / rate, 1)
        else:
            eta_sec = None
        _emit(
            {
                "event": "progress",
                "slot": slot,
                "repo_id": repo_id,
                "file": filename,
                "file_index": file_index,
                "file_count": file_count,
                "bytes": effective,
                "total": total,
                "rate": round(rate, 2),
                "eta_sec": eta_sec,
            },
            token=token,
        )

    class _ProgressTqdm(_hf_tqdm_base):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["disable"] = True
            desc = str(kwargs.get("desc", ""))
            name = str(kwargs.get("name", ""))
            self._is_transfer = (desc == "Downloading bytes") or name.endswith(".transfer")
            total = kwargs.get("total")
            if total and int(total) > state["total"]:
                state["total"] = int(total)
            super().__init__(*args, **kwargs)

        def update(self, n: float | None = 1) -> bool | None:
            if n:
                if self._is_transfer:
                    state["net_n"] += int(n)
                else:
                    state["n"] += int(n)
                _emit_progress(force=False)
            return super().update(n)

        def update_transfer(self, n: float | None = 1) -> None:
            if n:
                state["net_n"] += int(n)
                _emit_progress(force=False)

        def set_transfer_postfix_str(self, s: str = "", refresh: bool = True) -> None:
            pass

        def reset(self, total: float | None = None) -> None:
            if total is not None and int(total) > state["total"]:
                state["total"] = int(total)
            if not self._is_transfer:
                state["n"] = 0
            super().reset(total=total)

    _ProgressTqdm.emit_initial = lambda: _emit_progress(force=True)  # type: ignore[attr-defined]
    return _ProgressTqdm


def cmd_status(args: argparse.Namespace, hf_home: Path, token: str | None) -> int:
    if args.status is None:
        presets_path = Path(args.data_dir) / "presets.json"
        if not presets_path.is_file():
            _emit({"event": "done", "presets": []}, token=token)
            return 0
        presets = _normalize_presets(json.loads(presets_path.read_text(encoding="utf-8")))
    else:
        presets = _normalize_presets(_load_json_arg(args.status))

    summaries: list[dict[str, Any]] = []
    for preset in presets:
        name = str(preset.get("name") or preset.get("slug") or "preset")
        slug = slugify(str(preset.get("slug") or name))
        all_cached = True
        for _, slot, _, required, repo_id, hint in _configured_components(preset):
            _emit(
                {
                    "event": "resolving",
                    "preset": slug,
                    "slot": slot,
                    "repo_id": repo_id,
                    "hint": hint,
                },
                token=token,
            )
            picked, target, size_or_partial = _find_cached_local(hf_home, repo_id, hint)
            if picked is not None and target is not None:
                _emit(
                    {
                        "event": "cache",
                        "preset": slug,
                        "slot": slot,
                        "repo_id": repo_id,
                        "file": picked,
                        "hit": True,
                        "bytes": size_or_partial,
                        "partial_bytes": 0,
                    },
                    token=token,
                )
            else:
                if required:
                    all_cached = False
                _emit(
                    {
                        "event": "cache",
                        "preset": slug,
                        "slot": slot,
                        "repo_id": repo_id,
                        "file": hint,
                        "hit": False,
                        "bytes": 0,
                        "partial_bytes": size_or_partial,
                    },
                    token=token,
                )
        summaries.append({"slug": slug, "name": name, "cached": all_cached})

    _emit({"event": "done", "presets": summaries}, token=token)
    return 0


def _resolve_model_dir(args: argparse.Namespace, data_dir: Path) -> Path:
    raw = (getattr(args, "model_dir", None) or os.environ.get("SD_MODEL_DIR") or "").strip()
    return Path(raw) if raw else data_dir / "sd-models"


def cmd_fetch(args: argparse.Namespace, hf_home: Path, data_dir: Path, token: str | None) -> int:
    preset_list = _normalize_presets(_load_json_arg(args.fetch))
    if len(preset_list) != 1:
        raise ValueError("--fetch expects a single preset JSON object.")
    preset = preset_list[0]
    name = str(preset.get("name") or preset.get("slug") or "preset")
    slug = slugify(str(preset.get("slug") or name))
    sd_models_dir = _resolve_model_dir(args, data_dir)

    slot_relpaths: dict[str, str] = {}
    files_map: dict[str, str] = {}

    components = _configured_components(preset)
    file_count = len(components)

    for file_index, (_, slot, subdir, _, repo_id, hint) in enumerate(components, start=1):
        _emit(
            {
                "event": "resolving",
                "preset": slug,
                "slot": slot,
                "repo_id": repo_id,
                "hint": hint,
            },
            token=token,
        )
        exact = resolve_repo_file(repo_id, hint, token)
        cached_path: Path | None = None
        try:
            local = hf_hub_download(
                repo_id=repo_id,
                filename=exact,
                token=token,
                local_files_only=True,
            )
            cached_path = Path(local)
        except Exception:
            cached_path = None

        if cached_path is not None and cached_path.exists():
            size = cached_path.stat().st_size
            _emit(
                {
                    "event": "cache",
                    "preset": slug,
                    "slot": slot,
                    "repo_id": repo_id,
                    "file": exact,
                    "hit": True,
                    "bytes": size,
                    "partial_bytes": 0,
                },
                token=token,
            )
            resolved_path = cached_path
        else:
            partial = _incomplete_bytes(_repo_cache_dir(hf_home, repo_id))
            _emit(
                {
                    "event": "cache",
                    "preset": slug,
                    "slot": slot,
                    "repo_id": repo_id,
                    "file": exact,
                    "hit": False,
                    "bytes": 0,
                    "partial_bytes": partial,
                },
                token=token,
            )
            tqdm_cls = _make_progress_tqdm(
                slot,
                repo_id,
                exact,
                token,
                file_index=file_index,
                file_count=file_count,
            )
            tqdm_cls.emit_initial()  # type: ignore[attr-defined]
            downloaded = hf_hub_download(
                repo_id=repo_id,
                filename=exact,
                token=token,
                tqdm_class=tqdm_cls,
            )
            resolved_path = Path(downloaded)

        safe_name = sanitize_filename(exact)
        link_path = sd_models_dir / subdir / safe_name
        _ensure_link(link_path, resolved_path, prefer_hardlink=(subdir == "loras"))
        rel_path = f"{subdir}/{safe_name}"
        slot_relpaths[slot] = rel_path
        files_map[slot] = str(link_path)
        _emit(
            {
                "event": "symlink",
                "preset": slug,
                "slot": slot,
                "subdir": subdir,
                "name": safe_name,
                "link": str(link_path),
                "target": str(resolved_path),
            },
            token=token,
        )

    recipe = build_recipe(preset, slot_relpaths)
    recipe_path = sd_models_dir / "recipes" / f"{slug}.json"
    _write_json_atomic(recipe_path, recipe)
    _emit(
        {
            "event": "recipe",
            "slug": slug,
            "path": str(recipe_path),
            "recipe": recipe,
        },
        token=token,
    )
    _emit(
        {
            "event": "done",
            "slug": slug,
            "recipe_path": str(recipe_path),
            "files": files_map,
        },
        token=token,
    )
    return 0


def cmd_sync_recipes(
    args: argparse.Namespace,
    hf_home: Path,
    data_dir: Path,
    token: str | None,
) -> int:
    if args.sync_recipes is None:
        presets_path = data_dir / "presets.json"
        if not presets_path.is_file():
            _emit({"event": "done", "synced": [], "skipped": []}, token=token)
            return 0
        presets = _normalize_presets(json.loads(presets_path.read_text(encoding="utf-8")))
    else:
        presets = _normalize_presets(_load_json_arg(args.sync_recipes))

    sd_models_dir = _resolve_model_dir(args, data_dir)
    synced: list[str] = []
    skipped: list[str] = []

    for preset in presets:
        name = str(preset.get("name") or preset.get("slug") or "preset")
        slug = slugify(str(preset.get("slug") or name))
        resolved: list[tuple[str, str, str, Path, int]] = []
        missing_required = False

        for _, slot, subdir, required, repo_id, hint in _configured_components(preset):
            picked, target, size_or_partial = _find_cached_local(hf_home, repo_id, hint)
            if picked is not None and target is not None:
                resolved.append((slot, subdir, picked, target, size_or_partial))
                _emit(
                    {
                        "event": "cache",
                        "preset": slug,
                        "slot": slot,
                        "repo_id": repo_id,
                        "file": picked,
                        "hit": True,
                        "bytes": size_or_partial,
                        "partial_bytes": 0,
                    },
                    token=token,
                )
            else:
                if required:
                    missing_required = True
                _emit(
                    {
                        "event": "cache",
                        "preset": slug,
                        "slot": slot,
                        "repo_id": repo_id,
                        "file": hint,
                        "hit": False,
                        "bytes": 0,
                        "partial_bytes": size_or_partial,
                    },
                    token=token,
                )

        if missing_required:
            skipped.append(slug)
            continue

        slot_relpaths: dict[str, str] = {}
        for slot, subdir, picked, target, _ in resolved:
            safe_name = sanitize_filename(picked)
            link_path = sd_models_dir / subdir / safe_name
            _ensure_link(link_path, target, prefer_hardlink=(subdir == "loras"))
            slot_relpaths[slot] = f"{subdir}/{safe_name}"
            _emit(
                {
                    "event": "symlink",
                    "preset": slug,
                    "slot": slot,
                    "subdir": subdir,
                    "name": safe_name,
                    "link": str(link_path),
                    "target": str(target),
                },
                token=token,
            )

        recipe = build_recipe(preset, slot_relpaths)
        recipe_path = sd_models_dir / "recipes" / f"{slug}.json"
        _write_json_atomic(recipe_path, recipe)
        synced.append(slug)
        _emit(
            {
                "event": "recipe",
                "slug": slug,
                "path": str(recipe_path),
                "recipe": recipe,
            },
            token=token,
        )

    _emit({"event": "done", "synced": synced, "skipped": skipped}, token=token)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage HF cache lookups, downloads, symlinks, and sd-server recipes.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--status",
        nargs="?",
        const="",
        default=None,
        metavar="PRESETS_JSON",
        help="Read-only cache status for preset(s).",
    )
    mode.add_argument(
        "--fetch",
        metavar="PRESET_JSON",
        help="Download missing weights, create symlinks, and write recipe JSON.",
    )
    mode.add_argument(
        "--sync-recipes",
        nargs="?",
        const="",
        default=None,
        metavar="PRESETS_JSON",
        help="Symlink cached components and write recipe JSONs without downloading.",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("DATA_DIR", "/data"),
        help="Data directory (defaults to DATA_DIR or /data).",
    )
    parser.add_argument(
        "--hf-home",
        default=os.environ.get("HF_HOME", "/cache/huggingface"),
        help="Hugging Face cache directory (defaults to HF_HOME or /cache/huggingface).",
    )
    parser.add_argument(
        "--model-dir",
        default=os.environ.get("SD_MODEL_DIR", ""),
        help="sd-server model root directory (defaults to SD_MODEL_DIR or <data-dir>/sd-models).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    token = os.environ.get("HF_TOKEN") or None
    data_dir = Path(args.data_dir)
    hf_home = Path(args.hf_home)

    try:
        if args.fetch is not None:
            return cmd_fetch(args, hf_home, data_dir, token)
        if args.sync_recipes is not None:
            args.sync_recipes = args.sync_recipes or None
            return cmd_sync_recipes(args, hf_home, data_dir, token)
        args.status = args.status or None
        return cmd_status(args, hf_home, token)
    except Exception as exc:
        _emit({"event": "error", "message": str(exc)}, token=token)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
