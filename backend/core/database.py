"""SQLite catalog database with WAL mode, integrity checks, and safe backups."""

from __future__ import annotations

import shutil
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from backend.core.config import ALL_SUPPORTED_EXTENSIONS
from backend.core.security import assert_not_symlink, ensure_within_directory

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    original_path TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    directory_path TEXT NOT NULL,
    extension TEXT NOT NULL,
    file_size INTEGER NOT NULL DEFAULT 0,
    file_mtime REAL NOT NULL DEFAULT 0,
    sha256 TEXT,
    dhash TEXT,
    is_raw INTEGER NOT NULL DEFAULT 0,
    pair_group_id TEXT,
    preview_source TEXT NOT NULL DEFAULT 'pending',
    thumbnail_path TEXT,
    preview_path TEXT,
    width INTEGER,
    height INTEGER,
    orientation INTEGER DEFAULT 1,
    flag TEXT NOT NULL DEFAULT 'unflagged' CHECK(flag IN ('pick', 'reject', 'unflagged')),
    rating INTEGER NOT NULL DEFAULT 0 CHECK(rating BETWEEN 0 AND 5),
    color_label TEXT CHECK(color_label IS NULL OR color_label IN ('red', 'yellow', 'green', 'blue', 'purple')),
    is_missing INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS photo_metadata (
    photo_id INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    camera_make TEXT,
    camera_model TEXT,
    lens_model TEXT,
    aperture REAL,
    shutter_speed TEXT,
    iso INTEGER,
    focal_length REAL,
    captured_at TEXT,
    gps_lat REAL,
    gps_lon REAL,
    copyright TEXT,
    photographer TEXT,
    caption TEXT,
    keywords_json TEXT DEFAULT '[]',
    raw_exif_json TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS ai_analysis (
    photo_id INTEGER PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
    technical_score REAL,
    sharpness_score REAL,
    exposure_status TEXT,
    focus_status TEXT,
    composition_score REAL,
    noise_level REAL,
    face_count INTEGER DEFAULT 0,
    closed_eyes_detected INTEGER DEFAULT 0,
    recommendation TEXT CHECK(recommendation IS NULL OR recommendation IN ('keep', 'review', 'reject')),
    reasoning TEXT,
    scene_tags_json TEXT DEFAULT '[]',
    embedding_json TEXT,
    analyzed_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_code TEXT UNIQUE,
    name TEXT NOT NULL,
    event_date TEXT,
    duration_hours REAL,
    location TEXT,
    event_type TEXT NOT NULL DEFAULT 'general',
    description TEXT,
    photographer TEXT,
    root_folder TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_phases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    folder_order INTEGER NOT NULL,
    name TEXT NOT NULL,
    folder_name TEXT NOT NULL,
    start_time TEXT,
    end_time TEXT
);

CREATE TABLE IF NOT EXISTS event_photos (
    event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    phase_id INTEGER REFERENCES event_phases(id) ON DELETE SET NULL,
    suggested_phase_id INTEGER REFERENCES event_phases(id) ON DELETE SET NULL,
    classification_confidence REAL,
    story_category TEXT,
    PRIMARY KEY (event_id, photo_id)
);

CREATE TABLE IF NOT EXISTS collections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    collection_type TEXT NOT NULL DEFAULT 'manual',
    event_id INTEGER REFERENCES events(id) ON DELETE SET NULL,
    rules_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collection_photos (
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (collection_id, photo_id)
);

CREATE TABLE IF NOT EXISTS similarity_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_type TEXT NOT NULL DEFAULT 'near_duplicate',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS similarity_group_members (
    group_id INTEGER NOT NULL REFERENCES similarity_groups(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    distance REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY (group_id, photo_id)
);

CREATE TABLE IF NOT EXISTS import_jobs (
    id TEXT PRIMARY KEY,
    source_path TEXT NOT NULL,
    destination_path TEXT,
    mode TEXT NOT NULL DEFAULT 'reference' CHECK(mode IN ('reference', 'copy')),
    status TEXT NOT NULL DEFAULT 'pending',
    total_files INTEGER NOT NULL DEFAULT 0,
    processed_files INTEGER NOT NULL DEFAULT 0,
    imported_files INTEGER NOT NULL DEFAULT 0,
    skipped_files INTEGER NOT NULL DEFAULT 0,
    failed_files INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS operation_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_type TEXT NOT NULL,
    source_path TEXT,
    destination_path TEXT,
    status TEXT NOT NULL,
    details_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Indexes for fast filtering and large libraries (10k-50k+ photos)
CREATE INDEX IF NOT EXISTS idx_photos_directory ON photos(directory_path);
CREATE INDEX IF NOT EXISTS idx_photos_sha256 ON photos(sha256);
CREATE INDEX IF NOT EXISTS idx_photos_dhash ON photos(dhash);
CREATE INDEX IF NOT EXISTS idx_photos_flag_rating ON photos(flag, rating);
CREATE INDEX IF NOT EXISTS idx_photos_is_raw ON photos(is_raw);
CREATE INDEX IF NOT EXISTS idx_photos_pair_group ON photos(pair_group_id);
CREATE INDEX IF NOT EXISTS idx_metadata_captured_at ON photo_metadata(captured_at);
CREATE INDEX IF NOT EXISTS idx_metadata_camera ON photo_metadata(camera_model);

CREATE TABLE IF NOT EXISTS scanned_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    folder_path TEXT NOT NULL UNIQUE,
    recursive INTEGER NOT NULL DEFAULT 1,
    last_scanned_at TEXT,
    file_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'idle'
);

CREATE TABLE IF NOT EXISTS scan_jobs (
    id TEXT PRIMARY KEY,
    folder_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    total_discovered INTEGER NOT NULL DEFAULT 0,
    indexed_files INTEGER NOT NULL DEFAULT 0,
    added_files INTEGER NOT NULL DEFAULT 0,
    modified_files INTEGER NOT NULL DEFAULT 0,
    renamed_files INTEGER NOT NULL DEFAULT 0,
    removed_files INTEGER NOT NULL DEFAULT 0,
    unchanged_files INTEGER NOT NULL DEFAULT 0,
    thumbnails_pending INTEGER NOT NULL DEFAULT 0,
    thumbnails_done INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS conversion_jobs (
    id TEXT PRIMARY KEY,
    preset TEXT NOT NULL,
    output_dir TEXT NOT NULL,
    total_files INTEGER NOT NULL DEFAULT 0,
    completed_files INTEGER NOT NULL DEFAULT 0,
    skipped_files INTEGER NOT NULL DEFAULT 0,
    failed_files INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    settings_json TEXT DEFAULT '{}',
    results_json TEXT DEFAULT '[]',
    error_message TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS drive_uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER REFERENCES photos(id) ON DELETE SET NULL,
    local_path TEXT NOT NULL,
    drive_file_id TEXT NOT NULL,
    drive_folder_id TEXT NOT NULL,
    drive_folder_path TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    file_mtime_ns INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'uploaded',
    uploaded_at TEXT NOT NULL,
    UNIQUE(local_path, drive_folder_id)
);


CREATE TABLE IF NOT EXISTS custom_folder_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    tree_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drive_upload_jobs (
    id TEXT PRIMARY KEY,
    root_folder_id TEXT,
    root_folder_name TEXT,
    share_link TEXT,
    total_files INTEGER NOT NULL DEFAULT 0,
    completed_files INTEGER NOT NULL DEFAULT 0,
    skipped_files INTEGER NOT NULL DEFAULT 0,
    failed_files INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    uploaded_bytes INTEGER NOT NULL DEFAULT 0,
    speed_bps REAL NOT NULL DEFAULT 0.0,
    eta_seconds REAL,
    status TEXT NOT NULL DEFAULT 'running',
    error_message TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT
);

"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class CatalogDatabase:
    """Thread-safe SQLite catalog manager."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        return conn

    def _init_schema(self) -> None:
        with self.transaction() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = [r[1] for r in conn.execute('PRAGMA table_info(ai_analysis)').fetchall()]
            if 'embedding_json' not in cols:
                conn.execute('ALTER TABLE ai_analysis ADD COLUMN embedding_json TEXT')
            pcols = [r[1] for r in conn.execute('PRAGMA table_info(photos)').fetchall()]
            if 'file_mtime_ns' not in pcols:
                conn.execute('ALTER TABLE photos ADD COLUMN file_mtime_ns INTEGER NOT NULL DEFAULT 0')
            if 'file_identity' not in pcols:
                conn.execute('ALTER TABLE photos ADD COLUMN file_identity TEXT')
            if 'lifecycle_stage' not in pcols:
                conn.execute("ALTER TABLE photos ADD COLUMN lifecycle_stage TEXT NOT NULL DEFAULT 'source'")
            conn.execute('CREATE INDEX IF NOT EXISTS idx_photos_identity ON photos(file_identity)')

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
                return [dict(row) for row in rows]
            finally:
                conn.close()

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(sql, params).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def check_integrity(self) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                result = conn.execute("PRAGMA integrity_check;").fetchall()
                messages = [row[0] for row in result]
                ok = len(messages) == 1 and messages[0] == "ok"
                return {"ok": ok, "messages": messages, "db_path": str(self.db_path)}
            finally:
                conn.close()

    def create_backup(self, backups_dir: Path | str) -> Path:
        backups_path = Path(backups_dir)
        backups_path.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_file = backups_path / f"catalog_backup_{stamp}.sqlite3"
        with self._lock:
            src = self._connect()
            dst = sqlite3.connect(str(backup_file))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        return backup_file

    def verify_missing_files(self) -> dict[str, int]:
        """Scan catalog paths against filesystem and flag missing or restored files."""
        rows = self.query_all("SELECT id, original_path, is_missing FROM photos")
        missing_ids: list[int] = []
        restored_ids: list[int] = []
        for row in rows:
            exists = Path(row["original_path"]).is_file()
            if not exists and not row["is_missing"]:
                missing_ids.append(row["id"])
            elif exists and row["is_missing"]:
                restored_ids.append(row["id"])

        now = utc_now_iso()
        with self.transaction() as conn:
            if missing_ids:
                conn.executemany(
                    "UPDATE photos SET is_missing = 1, updated_at = ? WHERE id = ?",
                    [(now, pid) for pid in missing_ids],
                )
            if restored_ids:
                conn.executemany(
                    "UPDATE photos SET is_missing = 0, updated_at = ? WHERE id = ?",
                    [(now, pid) for pid in restored_ids],
                )
        return {
            "checked": len(rows),
            "newly_missing": len(missing_ids),
            "restored": len(restored_ids),
        }

    def relink_photo(self, photo_id: int, new_path: str) -> bool:
        raw_p = Path(new_path).expanduser()
        try:
            assert_not_symlink(raw_p)
        except ValueError:
            return False
        resolved = raw_p.resolve()
        if not resolved.is_file() or resolved.suffix.lower() not in ALL_SUPPORTED_EXTENSIONS:
            return False
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE photos
                SET original_path = ?, filename = ?, directory_path = ?, is_missing = 0, updated_at = ?
                WHERE id = ?
                """,
                (str(resolved), resolved.name, str(resolved.parent), now, photo_id),
            )
            return cur.rowcount > 0

    def list_backups(self, backups_dir: Path | str) -> list[dict[str, Any]]:
        bdir = Path(backups_dir)
        if not bdir.is_dir():
            return []
        files = sorted(bdir.glob("catalog_backup_*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [{"filename": f.name, "path": str(f), "size_bytes": f.stat().st_size} for f in files]

    def restore_from_backup(self, backup_file: Path | str, backups_dir: Path | str | None = None) -> dict[str, Any]:
        raw_src = Path(backup_file).expanduser()
        assert_not_symlink(raw_src)
        src_path = ensure_within_directory(Path(backups_dir), raw_src) if backups_dir else raw_src.resolve()
        if not src_path.is_file():
            raise FileNotFoundError(f"Backup file not found: {src_path}")
        # Validate backup integrity before overwriting active catalog
        check_conn = sqlite3.connect(str(src_path))
        try:
            res = check_conn.execute("PRAGMA integrity_check;").fetchall()
            if not (len(res) == 1 and res[0][0] == "ok"):
                raise ValueError("Selected backup failed SQLite integrity check")
        finally:
            check_conn.close()

        with self._lock:
            # Remove stale WAL/SHM sidecars if active DB was corrupted
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(self.db_path) + suffix)
                if sidecar.exists():
                    sidecar.unlink()
            shutil.copy2(src_path, self.db_path)
            self._init_schema()
        return {"ok": True, "restored_from": str(src_path), "integrity": self.check_integrity()}
