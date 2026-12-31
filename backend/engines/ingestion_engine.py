"""Photo ingestion engine: recursive scan, SHA-256 dedup, RAW+JPEG pairing, background jobs."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.core.config import ALL_SUPPORTED_EXTENSIONS, RAW_EXTENSIONS
from backend.core.security import assert_not_symlink, check_sufficient_disk_space, is_symlink_or_reparse

ALLOWED_JOB_COLUMNS = frozenset({
    "status", "total_files", "processed_files", "imported_files",
    "skipped_files", "failed_files", "error_message", "completed_at",
})
from backend.core.database import CatalogDatabase, utc_now_iso
from backend.engines.raw_engine import extract_metadata, is_raw_file
from backend.engines.thumbnail_engine import ThumbnailEngine


def compute_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def scan_supported_images(source_dir: Path, recursive: bool = True) -> list[Path]:
    """Discover all supported RAW and standard image files under source_dir."""
    discovered: list[Path] = []
    if is_symlink_or_reparse(source_dir):
        return []
    if source_dir.is_file():
        if source_dir.suffix.lower() in ALL_SUPPORTED_EXTENSIONS:
            return [source_dir.resolve()]
        return []

    if not source_dir.is_dir():
        return []

    if recursive:
        for root, dirs, files in os.walk(source_dir, followlinks=False):
            dirs[:] = [d for d in dirs if not is_symlink_or_reparse(Path(root) / d)]
            for name in files:
                p = Path(root) / name
                if not is_symlink_or_reparse(p) and p.suffix.lower() in ALL_SUPPORTED_EXTENSIONS:
                    discovered.append(p.resolve())
    else:
        for p in source_dir.iterdir():
            if not is_symlink_or_reparse(p) and p.is_file() and p.suffix.lower() in ALL_SUPPORTED_EXTENSIONS:
                discovered.append(p.resolve())

    discovered.sort()
    return discovered


@dataclass
class _JobControl:
    pause_event: threading.Event
    cancel_event: threading.Event
    started_monotonic: float


class IngestionEngine:
    """Asynchronous local-first photo ingestion engine.

    Safety guarantees:
    - Never deletes original files.
    - Supports 'reference' (catalog in place) or 'copy' (default safe copy to destination).
    - Incremental: skips unchanged already-cataloged files.
    """

    def __init__(self, db: CatalogDatabase, thumb_engine: ThumbnailEngine) -> None:
        self.db = db
        self.thumb_engine = thumb_engine
        self._jobs: dict[str, _JobControl] = {}
        self._lock = threading.Lock()

    def start_import(
        self,
        source_path: str,
        destination_path: str | None = None,
        mode: str = "reference",
        recursive: bool = True,
        run_async: bool = True,
    ) -> dict[str, Any]:
        src = Path(source_path).expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"Source path does not exist: {src}")
        if mode not in ("reference", "copy"):
            raise ValueError("Import mode must be 'reference' or 'copy'")
        if mode == "copy" and not destination_path:
            raise ValueError("destination_path is required when mode='copy'")

        job_id = f"imp_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO import_jobs (
                    id, source_path, destination_path, mode, status, started_at
                ) VALUES (?, ?, ?, ?, 'running', ?)
                """,
                (job_id, str(src), destination_path, mode, now),
            )

        pause_ev = threading.Event()
        pause_ev.set()  # set = not paused
        cancel_ev = threading.Event()
        ctrl = _JobControl(pause_ev, cancel_ev, time.monotonic())
        with self._lock:
            self._jobs[job_id] = ctrl

        if run_async:
            thread = threading.Thread(
                target=self._run_job,
                args=(job_id, src, Path(destination_path).expanduser().resolve() if destination_path else None, mode, recursive, ctrl),
                daemon=True,
            )
            thread.start()
        else:
            self._run_job(
                job_id,
                src,
                Path(destination_path).expanduser().resolve() if destination_path else None,
                mode,
                recursive,
                ctrl,
            )

        return self.get_job_status(job_id) or {"id": job_id, "status": "running"}

    def control_job(self, job_id: str, action: str) -> dict[str, Any]:
        with self._lock:
            ctrl = self._jobs.get(job_id)
        if not ctrl:
            return {"ok": False, "message": "Job is not active"}

        if action == "pause":
            ctrl.pause_event.clear()
            self._update_job(job_id, status="paused")
        elif action == "resume":
            ctrl.pause_event.set()
            self._update_job(job_id, status="running")
        elif action == "cancel":
            ctrl.cancel_event.set()
            ctrl.pause_event.set()
            self._update_job(job_id, status="cancelling")
        else:
            raise ValueError("Action must be pause, resume, or cancel")

        return {"ok": True, "job": self.get_job_status(job_id)}

    def get_job_status(self, job_id: str) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM import_jobs WHERE id = ?", (job_id,))
        if not row:
            return None
        with self._lock:
            ctrl = self._jobs.get(job_id)
        eta_seconds: float | None = None
        if ctrl and row["status"] == "running" and row["processed_files"] > 0:
            elapsed = time.monotonic() - ctrl.started_monotonic
            rate = row["processed_files"] / max(elapsed, 0.001)
            remaining = max(0, row["total_files"] - row["processed_files"])
            eta_seconds = round(remaining / max(rate, 0.001), 1)
        row["eta_seconds"] = eta_seconds
        return row

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.db.query_all(
            "SELECT * FROM import_jobs ORDER BY started_at DESC LIMIT ?", (limit,)
        )

    def _update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        for k in fields:
            if k not in ALLOWED_JOB_COLUMNS:
                raise ValueError(f"Disallowed job column: {k}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE import_jobs SET {cols} WHERE id = ?", tuple(vals))

    def _safe_copy(self, src: Path, src_root: Path, dst_root: Path) -> Path:
        rel = src.name if src == src_root else src.relative_to(src_root)
        target = dst_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            # Prevent silent overwrite: keep existing if identical size+hash, else suffix
            if target.stat().st_size == src.stat().st_size and compute_sha256(target) == compute_sha256(src):
                return target.resolve()
            stem, suffix = target.stem, target.suffix
            idx = 1
            while True:
                candidate = target.with_name(f"{stem}_{idx}{suffix}")
                if not candidate.exists():
                    target = candidate
                    break
                idx += 1
        shutil.copy2(src, target)
        return target.resolve()

    def _compute_pair_groups(self, files: list[Path]) -> dict[Path, str]:
        """Group RAW+JPEG files sharing the same parent directory and filename stem."""
        by_key: dict[tuple[Path, str], list[Path]] = {}
        for p in files:
            key = (p.parent, p.stem.lower())
            by_key.setdefault(key, []).append(p)

        pair_map: dict[Path, str] = {}
        for (parent, stem), members in by_key.items():
            if len(members) >= 2:
                has_raw = any(m.suffix.lower() in RAW_EXTENSIONS for m in members)
                has_jpg = any(m.suffix.lower() in (".jpg", ".jpeg") for m in members)
                if has_raw and has_jpg:
                    group_id = hashlib.md5(f"{parent}|{stem}".encode("utf-8")).hexdigest()[:16]
                    for m in members:
                        pair_map[m] = group_id
        return pair_map

    def _run_job(
        self,
        job_id: str,
        src: Path,
        dst: Path | None,
        mode: str,
        recursive: bool,
        ctrl: _JobControl,
    ) -> None:
        try:
            files = scan_supported_images(src, recursive=recursive)
            self._update_job(job_id, total_files=len(files))

            if mode == "copy" and dst is not None:
                dst.mkdir(parents=True, exist_ok=True)
                total_bytes = sum(f.stat().st_size for f in files if f.is_file())
                check_sufficient_disk_space(dst, total_bytes)

            # Determine pair groups on source paths (preserved on copy)
            pair_map = self._compute_pair_groups(files)

            processed = 0
            imported = 0
            skipped = 0
            failed = 0

            for file_path in files:
                ctrl.pause_event.wait()
                if ctrl.cancel_event.is_set():
                    self._update_job(
                        job_id,
                        status="cancelled",
                        processed_files=processed,
                        imported_files=imported,
                        skipped_files=skipped,
                        failed_files=failed,
                        completed_at=utc_now_iso(),
                    )
                    return

                try:
                    catalog_file = self._safe_copy(file_path, src, dst) if (mode == "copy" and dst) else file_path
                    stat = catalog_file.stat()
                    existing = self.db.query_one(
                        "SELECT id, file_size, file_mtime FROM photos WHERE original_path = ?",
                        (str(catalog_file),),
                    )
                    if existing and existing["file_size"] == stat.st_size and abs(existing["file_mtime"] - stat.st_mtime) < 0.01:
                        skipped += 1
                    else:
                        sha256 = compute_sha256(catalog_file)
                        assets = self.thumb_engine.generate_for_file(catalog_file, sha256)
                        meta = extract_metadata(catalog_file)
                        now = utc_now_iso()
                        pair_group_id = pair_map.get(file_path)

                        with self.db.transaction() as conn:
                            if existing:
                                photo_id = existing["id"]
                                conn.execute(
                                    """
                                    UPDATE photos SET
                                        file_size = ?, file_mtime = ?, sha256 = ?, dhash = ?,
                                        is_raw = ?, pair_group_id = ?, preview_source = ?,
                                        thumbnail_path = ?, preview_path = ?, width = ?, height = ?,
                                        orientation = ?, is_missing = 0, updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (
                                        stat.st_size, stat.st_mtime, sha256, assets.dhash,
                                        1 if is_raw_file(catalog_file) else 0, pair_group_id,
                                        assets.preview_source, assets.thumbnail_path, assets.preview_path,
                                        assets.width, assets.height, meta.orientation or assets.orientation,
                                        now, photo_id,
                                    ),
                                )
                            else:
                                cur = conn.execute(
                                    """
                                    INSERT INTO photos (
                                        original_path, filename, directory_path, extension,
                                        file_size, file_mtime, sha256, dhash, is_raw,
                                        pair_group_id, preview_source, thumbnail_path, preview_path,
                                        width, height, orientation, imported_at, updated_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        str(catalog_file), catalog_file.name, str(catalog_file.parent),
                                        catalog_file.suffix.lower(), stat.st_size, stat.st_mtime,
                                        sha256, assets.dhash, 1 if is_raw_file(catalog_file) else 0,
                                        pair_group_id, assets.preview_source, assets.thumbnail_path,
                                        assets.preview_path, assets.width, assets.height,
                                        meta.orientation or assets.orientation, now, now,
                                    ),
                                )
                                photo_id = int(cur.lastrowid)

                            conn.execute(
                                """
                                INSERT OR REPLACE INTO photo_metadata (
                                    photo_id, camera_make, camera_model, lens_model,
                                    aperture, shutter_speed, iso, focal_length,
                                    captured_at, gps_lat, gps_lon, copyright,
                                    photographer, caption, raw_exif_json
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    photo_id, meta.camera_make, meta.camera_model, meta.lens_model,
                                    meta.aperture, meta.shutter_speed, meta.iso, meta.focal_length,
                                    meta.captured_at, meta.gps_lat, meta.gps_lon, meta.copyright,
                                    meta.photographer, meta.caption, json.dumps(meta.raw_exif),
                                ),
                            )
                        imported += 1
                except Exception:
                    failed += 1

                processed += 1
                if processed % 5 == 0 or processed == len(files):
                    self._update_job(
                        job_id,
                        processed_files=processed,
                        imported_files=imported,
                        skipped_files=skipped,
                        failed_files=failed,
                    )

            self._update_job(
                job_id,
                status="completed",
                processed_files=processed,
                imported_files=imported,
                skipped_files=skipped,
                failed_files=failed,
                completed_at=utc_now_iso(),
            )
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO operation_logs (operation_type, source_path, destination_path, status, details_json, created_at)
                    VALUES ('import', ?, ?, 'completed', ?, ?)
                    """,
                    (
                        str(src),
                        str(dst) if dst else None,
                        json.dumps({"job_id": job_id, "imported": imported, "skipped": skipped, "failed": failed}),
                        utc_now_iso(),
                    ),
                )
        except Exception as exc:
            self._update_job(
                job_id,
                status="failed",
                error_message=str(exc),
                completed_at=utc_now_iso(),
            )
        finally:
            with self._lock:
                self._jobs.pop(job_id, None)
