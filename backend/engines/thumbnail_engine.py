"""Thumbnail, preview cache, and perceptual hash (dHash) generator."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from backend.core.config import (
    AppPaths,
    JPEG_QUALITY_PREVIEW,
    JPEG_QUALITY_THUMB,
    PREVIEW_MAX_PX,
    THUMBNAIL_MAX_PX,
)
from backend.engines.raw_engine import decode_image_preview


@dataclass
class GeneratedAssets:
    thumbnail_path: str | None
    preview_path: str | None
    preview_source: str
    width: int | None
    height: int | None
    orientation: int
    dhash: str | None
    error: str | None = None


def compute_dhash(image: Image.Image, hash_size: int = 8) -> str:
    """Compute a 64-bit perceptual difference hash (dHash) as a 16-char hex string."""
    gray = image.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = np.asarray(gray, dtype=np.int16)
    diff = pixels[:, 1:] > pixels[:, :-1]
    bits = 0
    for bit in diff.flatten():
        bits = (bits << 1) | int(bool(bit))
    return f"{bits:016x}"


def hamming_distance_hex(hash_a: str | None, hash_b: str | None) -> int:
    """Compute Hamming distance between two hex perceptual hashes."""
    if not hash_a or not hash_b:
        return 64
    try:
        return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()
    except ValueError:
        return 64


class ThumbnailEngine:
    """Generates and caches grid thumbnails and loupe previews keyed by SHA-256."""

    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths
        self.paths.ensure_dirs()

    def generate_for_file(self, file_path: Path, content_hash: str) -> GeneratedAssets:
        thumb_file = self.paths.thumb_cache / f"{content_hash[:24]}_thumb.jpg"
        preview_file = self.paths.preview_cache / f"{content_hash[:24]}_preview.jpg"

        decoded = decode_image_preview(file_path, full_raw=False)
        if decoded.image is None:
            return GeneratedAssets(
                thumbnail_path=None,
                preview_path=None,
                preview_source=decoded.preview_source,
                width=None,
                height=None,
                orientation=decoded.orientation,
                dhash=None,
                error=decoded.error,
            )

        img = decoded.image
        dhash = compute_dhash(img)

        if not thumb_file.is_file():
            thumb = img.copy()
            thumb.thumbnail((THUMBNAIL_MAX_PX, THUMBNAIL_MAX_PX), Image.Resampling.LANCZOS)
            thumb.save(thumb_file, format="JPEG", quality=JPEG_QUALITY_THUMB, optimize=True)

        if not preview_file.is_file():
            preview = img.copy()
            preview.thumbnail((PREVIEW_MAX_PX, PREVIEW_MAX_PX), Image.Resampling.LANCZOS)
            preview.save(preview_file, format="JPEG", quality=JPEG_QUALITY_PREVIEW, optimize=True)

        return GeneratedAssets(
            thumbnail_path=str(thumb_file),
            preview_path=str(preview_file),
            preview_source=decoded.preview_source,
            width=decoded.width,
            height=decoded.height,
            orientation=decoded.orientation,
            dhash=dhash,
        )
