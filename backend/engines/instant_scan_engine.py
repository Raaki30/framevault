"""Non-Destructive Instant Folder Scanning Engine (FrameVault v4.0).

Reference-only photo library indexer designed for 10,000-100,000+ photos:
- Never copies original photos; stores absolute source paths in SQLite.
- Incremental delta scanning using (file_size, file_mtime_ns, fast_file_identity).
- Detects added, modified, renamed (preserving flags/ratings/AI/thumbnails), and removed files.
- Extracts EXIF metadata (camera, lens, focal length, shutter, aperture, ISO, capture time, GPS).
- Generates lightweight thumbnails and previews asynchronously so users can browse immediately.
"""

from __future__ import annotations

import hashlib
import os
import queue
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from backend.core.config import ALL_SUPPORTED_EXTENSIONS, AppPaths, RAW_EXTENSIONS
from backend.core.database import CatalogDatabase, utc_now_iso
from backend.core.security import is_symlink_or_reparse
from backend.engines.raw_engine import extract_metadata
from backend.engines.thumbnail_engine import ThumbnailEngine


def compute_fast_file_identity(path: Path, file_size: int) -> str:
    """Fast content fingerprint (head 64KB + tail 64KB + size) for rename detection.

    Avoids reading entire 50MB+ RAW files while reliably identifying renamed files.
    """
    h = hashlib.blake2b(digest_size=16)
    h.update(str(file_size).encode("ascii"))
    chunk = 65536
    try:
        with path.open("rb") as f:
            head = f.read(chunk)
            h.update(head)
            if file_size > chunk * 2:
                f.seek(max(0, file_size - chunk))
                h.update(f.read(chunk))
    except OSError:
        h.update(path.name.encode("utf-8", errors="ignore"))
    return h.hexdigest()


class InstantScanEngine:
    """Non-destructive reference-based incremental folder scanner with async thumbnail worker."""

    def __init__(self, db: CatalogDatabase, paths: AppPaths, max_workers: int = 4) -> None:
        self.db = db
        self.paths = paths
        self.thumb_engine = ThumbnailEngine(paths)
        self._thumb_queue: queue.Queue[tuple[int, str, str]] = queue.Queue()
        self._thumb_executor = ThreadPoolExecutor(max_workers=max(2, max_workers), thread_name_prefix="fv-thumb")
        self._lock = threading.RLock()

    def list_scanned_folders(self) -> list[dict[str, Any]]:
        return self.db.query_all(
            "SELECT * FROM scanned_folders ORDER BY last_scanned_at DESC"
        )

    def get_scan_job(self, job_id: str) -> dict[str, Any] | None:
        return self.db.query_one("SELECT * FROM scan_jobs WHERE id = ?", (job_id,))

    def list_scan_jobs(self, limit: int = 15) -> list[dict[str, Any]]:
        return self.db.query_all(
            "SELECT * FROM scan_jobs ORDER BY started_at DESC LIMIT ?", (limit,)
        )

    def start_instant_scan(
        self,
        folder_path: str | Path,
        recursive: bool = True,
        async_thumbnails: bool = True,
    ) -> dict[str, Any]:
        """Start a non-destructive reference scan in a background thread and return job immediately."""
        root = Path(folder_path).expanduser().resolve()
        if not root.exists() or not root.is_dir():
            raise FileNotFoundError(f"Folder does not exist: {root}")
        if is_symlink_or_reparse(root):
            raise ValueError(f"Symlink or junction folder is not allowed: {root}")

        job_id = f"scan_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO scanned_folders (folder_path, recursive, last_scanned_at, file_count, status)
                VALUES (?, ?, ?, 0, 'scanning')
                ON CONFLICT(folder_path) DO UPDATE SET
                    recursive = excluded.recursive,
                    status = 'scanning'
                """,
                (str(root), 1 if recursive else 0, now),
            )
            conn.execute(
                """
                INSERT INTO scan_jobs (id, folder_path, status, started_at)
                VALUES (?, ?, 'running', ?)
                """,
                (job_id, str(root), now),
            )

        t = threading.Thread(
            target=self._run_scan_job,
            args=(job_id, root, recursive, async_thumbnails),
            daemon=True,
            name=f"fv-scan-{job_id[-6:]}",
        )
        t.start()
        return self.get_scan_job(job_id) or {"id": job_id, "status": "running", "folder_path": str(root)}

    def scan_folder_sync(
        self,
        folder_path: str | Path,
        recursive: bool = True,
        wait_for_thumbnails: bool = True,
    ) -> dict[str, Any]:
        """Synchronous convenience wrapper (useful for tests & CLI verification)."""
        root = Path(folder_path).expanduser().resolve()
        if not root.exists() or not root.is_dir():
            raise FileNotFoundError(f"Folder does not exist: {root}")
        if is_symlink_or_reparse(root):
            raise ValueError(f"Symlink or junction folder is not allowed: {root}")

        job_id = f"scan_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO scanned_folders (folder_path, recursive, last_scanned_at, file_count, status)
                VALUES (?, ?, ?, 0, 'scanning')
                ON CONFLICT(folder_path) DO UPDATE SET
                    recursive = excluded.recursive,
                    status = 'scanning'
                """,
                (str(root), 1 if recursive else 0, now),
            )
            conn.execute(
                "INSERT INTO scan_jobs (id, folder_path, status, started_at) VALUES (?, ?, 'running', ?)",
                (job_id, str(root), now),
            )
        self._run_scan_job(job_id, root, recursive, async_thumbnails=not wait_for_thumbnails)
        return self.get_scan_job(job_id) or {}

    def _discover_files(self, root: Path, recursive: bool) -> list[tuple[Path, int, int, float]]:
        """Fast os.scandir walker skipping symlinks/junctions."""
        discovered: list[tuple[Path, int, int, float]] = []
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        p = Path(entry.path)
                        if is_symlink_or_reparse(p):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if recursive:
                                    stack.append(p)
                            elif entry.is_file(follow_symlinks=False):
                                ext = p.suffix.lower()
                                if ext in ALL_SUPPORTED_EXTENSIONS:
                                    st = entry.stat(follow_symlinks=False)
                                    discovered.append((p.resolve(), st.st_size, st.st_mtime_ns, st.st_mtime))
                        except OSError:
                            continue
            except OSError:
                continue
        return discovered

    def _run_scan_job(self, job_id: str, root: Path, recursive: bool, async_thumbnails: bool) -> None:
        try:
            discovered = self._discover_files(root, recursive)
            self._update_job(job_id, total_discovered=len(discovered))

            root_str = str(root)
            prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep

            # Load existing records under this root for O(1) incremental diff
            existing_rows = self.db.query_all(
                """
                SELECT id, original_path, file_size, file_mtime, file_mtime_ns,
                       file_identity, thumbnail_path, preview_path, is_missing
                FROM photos
                WHERE original_path = ? OR original_path LIKE ?
                """,
                (root_str, prefix + "%"),
            )
            by_path: dict[str, dict[str, Any]] = {r["original_path"]: r for r in existing_rows}
            discovered_paths: set[str] = {str(p) for p, _, _, _ in discovered}

            # Candidate removed paths (on-disk path disappeared)
            missing_candidates = [r for path_str, r in by_path.items() if path_str not in discovered_paths]
            missing_by_identity: dict[str, list[dict[str, Any]]] = {}
            for r in missing_candidates:
                ident = r.get("file_identity")
                if ident:
                    missing_by_identity.setdefault(ident, []).append(r)

            added = 0
            modified = 0
            renamed = 0
            unchanged = 0
            thumb_tasks: list[tuple[int, Path]] = []
            matched_missing_ids: set[int] = set()
            now = utc_now_iso()

            for idx, (file_path, fsize, fmtime_ns, fmtime) in enumerate(discovered, start=1):
                path_str = str(file_path)
                existing = by_path.get(path_str)

                # Case 1: Unchanged file (same path, same size, same mtime) -> SKIP work completely!
                if existing is not None:
                    same_size = int(existing.get("file_size") or 0) == fsize
                    prev_ns = int(existing.get("file_mtime_ns") or 0)
                    same_mtime = (prev_ns == fmtime_ns) if prev_ns else (abs(float(existing.get("file_mtime") or 0) - fmtime) < 0.001)
                    if same_size and same_mtime and not existing.get("is_missing"):
                        unchanged += 1
                        if idx % 200 == 0:
                            self._update_job(job_id, indexed_files=idx, unchanged_files=unchanged)
                        continue

                    # Case 2: Modified file -> update metadata & refresh thumbnail
                    ident = compute_fast_file_identity(file_path, fsize)
                    meta = extract_metadata(file_path)
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE photos
                            SET file_size = ?, file_mtime = ?, file_mtime_ns = ?,
                                file_identity = ?, is_missing = 0, updated_at = ?
                            WHERE id = ?
                            """,
                            (fsize, fmtime, fmtime_ns, ident, now, existing["id"]),
                        )
                        self._upsert_metadata(conn, existing["id"], meta)
                    modified += 1
                    thumb_tasks.append((existing["id"], file_path))
                else:
                    # Case 3: Check if this new path is a RENAME of a missing file (same fast identity!)
                    ident = compute_fast_file_identity(file_path, fsize)
                    candidates = missing_by_identity.get(ident)
                    if candidates:
                        old_row = candidates.pop(0)
                        matched_missing_ids.add(old_row["id"])
                        with self.db.transaction() as conn:
                            conn.execute(
                                """
                                UPDATE photos
                                SET original_path = ?, filename = ?, directory_path = ?,
                                    file_mtime = ?, file_mtime_ns = ?, is_missing = 0, updated_at = ?
                                WHERE id = ?
                                """,
                                (path_str, file_path.name, str(file_path.parent), fmtime, fmtime_ns, now, old_row["id"]),
                            )
                        renamed += 1
                        # Existing thumbnail & AI analysis remain valid — no regeneration needed!
                    else:
                        # Case 4: Brand new file -> insert reference immediately & queue async thumbnail
                        ext = file_path.suffix.lower()
                        is_raw = 1 if ext in RAW_EXTENSIONS else 0
                        meta = extract_metadata(file_path)
                        with self.db.transaction() as conn:
                            cur = conn.execute(
                                """
                                INSERT INTO photos (
                                    original_path, filename, directory_path, extension,
                                    file_size, file_mtime, file_mtime_ns, file_identity,
                                    is_raw, preview_source, lifecycle_stage, imported_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'source', ?, ?)
                                """,
                                (
                                    path_str,
                                    file_path.name,
                                    str(file_path.parent),
                                    ext,
                                    fsize,
                                    fmtime,
                                    fmtime_ns,
                                    ident,
                                    is_raw,
                                    now,
                                    now,
                                ),
                            )
                            photo_id = int(cur.lastrowid)
                            self._upsert_metadata(conn, photo_id, meta)
                        added += 1
                        thumb_tasks.append((photo_id, file_path))

                if idx % 100 == 0 or idx == len(discovered):
                    self._update_job(
                        job_id,
                        indexed_files=idx,
                        added_files=added,
                        modified_files=modified,
                        renamed_files=renamed,
                        unchanged_files=unchanged,
                        thumbnails_pending=len(thumb_tasks),
                    )

            # Case 5: Removed files (missing from disk and not matched as renames)
            removed = 0
            truly_removed = [r["id"] for r in missing_candidates if r["id"] not in matched_missing_ids and not r.get("is_missing")]
            if truly_removed:
                with self.db.transaction() as conn:
                    placeholders = ",".join("?" for _ in truly_removed)
                    conn.execute(
                        f"UPDATE photos SET is_missing = 1, updated_at = ? WHERE id IN ({placeholders})",
                        (now, *truly_removed),
                    )
                removed = len(truly_removed)

            # Update scanned_folders summary
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE scanned_folders
                    SET last_scanned_at = ?, file_count = ?, status = 'ready'
                    WHERE folder_path = ?
                    """,
                    (utc_now_iso(), len(discovered), root_str),
                )

            self._update_job(
                job_id,
                indexed_files=len(discovered),
                added_files=added,
                modified_files=modified,
                renamed_files=renamed,
                removed_files=removed,
                unchanged_files=unchanged,
                thumbnails_pending=len(thumb_tasks),
                status="indexing_thumbnails" if thumb_tasks and async_thumbnails else "running",
            )

            # Generate lightweight thumbnails/previews (async background or sync)
            if thumb_tasks:
                if async_thumbnails:
                    threading.Thread(
                        target=self._process_thumbnails_batch,
                        args=(job_id, thumb_tasks),
                        daemon=True,
                        name=f"fv-thumbs-{job_id[-6:]}",
                    ).start()
                else:
                    self._process_thumbnails_batch(job_id, thumb_tasks)
            else:
                self._update_job(job_id, status="completed", completed_at=utc_now_iso())

        except Exception as exc:
            self._update_job(job_id, status="failed", error_message=str(exc), completed_at=utc_now_iso())
            with self.db.transaction() as conn:
                conn.execute("UPDATE scanned_folders SET status = 'error' WHERE folder_path = ?", (str(root),))

    def _process_thumbnails_batch(self, job_id: str, tasks: list[tuple[int, Path]]) -> None:
        done = 0
        for photo_id, file_path in tasks:
            try:
                ident = compute_fast_file_identity(file_path, file_path.stat().st_size)
                assets = self.thumb_engine.generate_for_file(file_path, ident)
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE photos
                        SET thumbnail_path = ?, preview_path = ?, width = ?, height = ?,
                            dhash = COALESCE(?, dhash), preview_source = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            str(assets.thumbnail_path) if assets.thumbnail_path else None,
                            str(assets.preview_path) if assets.preview_path else None,
                            assets.width,
                            assets.height,
                            assets.dhash,
                            assets.preview_source,
                            utc_now_iso(),
                            photo_id,
                        ),
                    )
            except Exception:
                pass
            done += 1
            if done % 10 == 0 or done == len(tasks):
                self._update_job(job_id, thumbnails_done=done)

        self._update_job(job_id, thumbnails_done=done, status="completed", completed_at=utc_now_iso())

    def _upsert_metadata(self, conn: Any, photo_id: int, meta: Any) -> None:
        def _g(key: str, default: Any = None) -> Any:
            if isinstance(meta, dict):
                return meta.get(key, default)
            return getattr(meta, key, default)

        raw_exif = _g("raw_exif_json", None)
        if raw_exif is None:
            import json as _json
            raw_dict = _g("raw_exif", None)
            raw_exif = _json.dumps(raw_dict) if isinstance(raw_dict, dict) else "{}"

        conn.execute(
            """
            INSERT INTO photo_metadata (
                photo_id, camera_make, camera_model, lens_model,
                aperture, shutter_speed, iso, focal_length,
                captured_at, gps_lat, gps_lon, raw_exif_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(photo_id) DO UPDATE SET
                camera_make = COALESCE(excluded.camera_make, camera_make),
                camera_model = COALESCE(excluded.camera_model, camera_model),
                lens_model = COALESCE(excluded.lens_model, lens_model),
                aperture = COALESCE(excluded.aperture, aperture),
                shutter_speed = COALESCE(excluded.shutter_speed, shutter_speed),
                iso = COALESCE(excluded.iso, iso),
                focal_length = COALESCE(excluded.focal_length, focal_length),
                captured_at = COALESCE(excluded.captured_at, captured_at),
                gps_lat = COALESCE(excluded.gps_lat, gps_lat),
                gps_lon = COALESCE(excluded.gps_lon, gps_lon),
                raw_exif_json = COALESCE(excluded.raw_exif_json, raw_exif_json)
            """,
            (
                photo_id,
                _g("camera_make"),
                _g("camera_model"),
                _g("lens_model"),
                _g("aperture"),
                _g("shutter_speed"),
                _g("iso"),
                _g("focal_length"),
                _g("captured_at"),
                _g("gps_lat"),
                _g("gps_lon"),
                raw_exif,
            ),
        )

    def _update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE scan_jobs SET {cols} WHERE id = ?", vals)
