"""Normalize uploaded reference images with EXIF transpose and atomic RGB PNG output."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

MAX_SIDE = 1024
MIN_SIDE = 256
SIZE_MULTIPLE = 16


def suggest_dimensions(
    width: int,
    height: int,
    max_side: int = MAX_SIDE,
    min_side: int = MIN_SIDE,
    multiple: int = SIZE_MULTIPLE,
) -> tuple[int, int]:
    """Return (width, height) preserving aspect ratio within [min_side, max_side]."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions: {width}x{height}")

    w = float(width)
    h = float(height)

    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        w *= scale
        h *= scale

    if min(w, h) < min_side:
        scale = min_side / min(w, h)
        if max(w, h) * scale <= max_side:
            w *= scale
            h *= scale
        else:
            cap = max_side / max(w, h)
            w *= cap
            h *= cap

    sw = int(round(w / multiple)) * multiple
    sh = int(round(h / multiple)) * multiple
    sw = max(min_side, min(max_side, sw))
    sh = max(min_side, min(max_side, sh))
    return sw, sh


def prepare_image(src: Path, dst: Path) -> dict[str, int]:
    """Apply EXIF orientation transpose and atomically write an RGB PNG to dst."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as opened:
        transposed = ImageOps.exif_transpose(opened)
        rgb = transposed.convert("RGB")
        width, height = rgb.size
        suggested_width, suggested_height = suggest_dimensions(width, height)

        fd, tmp_name = tempfile.mkstemp(prefix=".image_prep_", suffix=".png", dir=dst.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                rgb.save(handle, format="PNG")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, dst)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    return {
        "width": width,
        "height": height,
        "suggested_width": suggested_width,
        "suggested_height": suggested_height,
    }


def probe_image(path: Path) -> dict[str, int]:
    """Read EXIF-transposed dimensions and suggested clamped dimensions."""
    with Image.open(path) as opened:
        transposed = ImageOps.exif_transpose(opened)
        width, height = transposed.size
        suggested_width, suggested_height = suggest_dimensions(width, height)

    return {
        "width": width,
        "height": height,
        "suggested_width": suggested_width,
        "suggested_height": suggested_height,
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 2 and args[0] == "--probe":
        src = Path(args[1])
        if not src.is_file():
            print(f"error: source file not found: {src}", file=sys.stderr)
            return 1

        try:
            info = probe_image(src)
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

        print(json.dumps(info))
        return 0

    if len(args) != 2:
        print("usage: image_prep.py SRC DST | --probe PATH", file=sys.stderr)
        return 2

    src = Path(args[0])
    dst = Path(args[1])
    if not src.is_file():
        print(f"error: source file not found: {src}", file=sys.stderr)
        return 1

    try:
        info = prepare_image(src, dst)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
