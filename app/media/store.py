"""Local WebP portrait storage and resizing (inspired by tv-insights/app/media/store.py)."""
from __future__ import annotations

import hashlib
import io
import os
import re
import tempfile
from pathlib import Path

from app.config import get_settings

URL_PREFIX = "/media/img/"
MAX_PIXELS = 40_000_000
MIN_SIDE = 32
DEFAULT_PORTRAIT_SIDE = 480
QUALITY = 84
_NAME = re.compile(r"^[0-9a-f]{64}\.webp$")


class ImageRejected(ValueError):
    """Raised when fetched bytes are not a valid, sufficiently large image."""


def image_root() -> Path:
    return Path(get_settings().evidence_vault_root) / "images"


def file_for(name: str) -> Path | None:
    if not _NAME.match(name or ""):
        return None
    path = image_root() / name
    return path if path.is_file() else None


def to_webp(data: bytes, *, max_side: int = DEFAULT_PORTRAIT_SIDE, quality: int = QUALITY) -> tuple[bytes, int, int]:
    from PIL import Image, ImageOps, UnidentifiedImageError

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            if min(img.size) < MIN_SIDE:
                raise ImageRejected(f"too small ({img.size[0]}x{img.size[1]})")
            img = ImageOps.exif_transpose(img)
            if getattr(img, "n_frames", 1) > 1:
                img.seek(0)
            has_alpha = img.mode in ("RGBA", "LA", "P") and ("A" in img.mode or "transparency" in img.info)
            img = img.convert("RGBA" if has_alpha else "RGB")
            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, "WEBP", quality=quality, method=4)
            return out.getvalue(), img.size[0], img.size[1]
    except ImageRejected:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageRejected(f"not a readable image: {exc}"[:200]) from exc


def store_webp_bytes(raw_bytes: bytes, *, max_side: int = DEFAULT_PORTRAIT_SIDE) -> str:
    """Convert raw image bytes to WebP, store atomically, and return URL path."""
    webp_bytes, _, _ = to_webp(raw_bytes, max_side=max_side)
    name = f"{hashlib.sha256(webp_bytes).hexdigest()}.webp"
    folder = image_root()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    if not target.exists():
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".img-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(webp_bytes)
            os.replace(tmp, target)
        except Exception:
            Path(tmp).unlink(missing_ok=True)
            raise
    return f"{URL_PREFIX}{name}"
