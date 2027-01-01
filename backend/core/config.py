"""FrameVault core configuration and local-first path management."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "FrameVault"
APP_VERSION = "4.1.0"

# Supported RAW camera formats (LibRaw + embedded preview parser)
RAW_EXTENSIONS: frozenset[str] = frozenset({
    ".cr2", ".cr3",  # Canon
    ".nef", ".nrw",  # Nikon
    ".arw", ".srf", ".sr2",  # Sony
    ".raf",          # Fujifilm
    ".rw2",          # Panasonic
    ".orf",          # Olympus / OM System
    ".pef",          # Pentax
    ".dng",          # Adobe DNG
    ".iiq", ".3fr", ".rwl", ".srw", ".x3f",
})

# Standard image formats
STANDARD_EXTENSIONS: frozenset[str] = frozenset({
    ".jpg", ".jpeg",
    ".png",
    ".tif", ".tiff",
    ".webp",
    ".heic", ".heif",
    ".psd",
    ".bmp",
})

ALL_SUPPORTED_EXTENSIONS: frozenset[str] = RAW_EXTENSIONS | STANDARD_EXTENSIONS

THUMBNAIL_MAX_PX = 360
PREVIEW_MAX_PX = 1800
JPEG_QUALITY_THUMB = 82
JPEG_QUALITY_PREVIEW = 88




def get_resource_dir() -> Path:
    """Resolve bundled resources both in source mode and PyInstaller frozen Windows .exe."""
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        return Path(meipass)
    return Path(__file__).resolve().parents[2]


def get_default_data_dir() -> Path:
    """Return OS-appropriate local application data directory."""
    env_override = os.environ.get("FRAMEVAULT_DATA_DIR")
    if env_override:
        return Path(env_override).expanduser().resolve()

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / APP_NAME
        return Path.home() / "AppData" / "Local" / APP_NAME

    return Path.home() / ".framevault"


class AppPaths:
    """Resolved workspace directories for catalog, caches, quarantine, logs, and backups."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.root = Path(data_dir).expanduser().resolve() if data_dir else get_default_data_dir()
        self.catalog_db = self.root / "catalog.sqlite3"
        self.thumb_cache = self.root / "cache" / "thumbnails"
        self.preview_cache = self.root / "cache" / "previews"
        self.backups_dir = self.root / "backups"
        self.quarantine_dir = self.root / "quarantine"
        self.logs_dir = self.root / "logs"

    def ensure_dirs(self) -> None:
        for directory in (
            self.root,
            self.thumb_cache,
            self.preview_cache,
            self.backups_dir,
            self.quarantine_dir,
            self.logs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
