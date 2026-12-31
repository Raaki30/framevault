"""Automated Phase 1 verification suite for FrameVault.

Tests real filesystem operations, synthetic CR2/RAW embedded-JPEG extraction,
EXIF metadata parsing, RAW+JPEG pairing, exact & perceptual duplicate detection,
safe COPY ingestion (preserving originals), SQLite persistence across restarts,
missing-file detection & relinking, and FastAPI HTTP endpoints.
"""

from __future__ import annotations

import io
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.api.server import create_app
from backend.core.config import AppPaths
from backend.core.database import CatalogDatabase
from backend.engines.curation_engine import CurationEngine
from backend.engines.ingestion_engine import IngestionEngine
from backend.engines.thumbnail_engine import ThumbnailEngine


def _make_sample_jpeg(path: Path, color: tuple[int, int, int], camera: str = "Canon EOS 4000D") -> None:
    img = Image.new("RGB", (640, 480), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([80, 60, 560, 420], outline=(255, 255, 255), width=6)
    draw.ellipse([220, 140, 420, 340], fill=(240, 200, 80))

    exif = img.getexif()
    exif[271] = "Canon"          # Make
    exif[272] = camera           # Model
    exif[306] = "2026:12:25 10:30:00"  # DateTime
    exif[274] = 1                # Orientation
    img.save(path, format="JPEG", quality=92, exif=exif)


def _make_synthetic_cr2_with_embedded_jpeg(path: Path, color: tuple[int, int, int]) -> None:
    """Build a valid minimal CR2-like container header + embedded EXIF JPEG preview."""
    buf = io.BytesIO()
    img = Image.new("RGB", (800, 600), color)
    draw = ImageDraw.Draw(img)
    draw.line([(0, 0), (800, 600)], fill=(255, 255, 255), width=8)
    exif = img.getexif()
    exif[271] = "Canon"
    exif[272] = "Canon EOS R6"
    exif[306] = "2026:12:25 11:00:00"
    img.save(buf, format="JPEG", quality=90, exif=exif)
    jpeg_bytes = buf.getvalue()

    # CR2 magic header (II*\0 + offset + CR\x02\x00) followed by padding and embedded JPEG preview
    cr2_header = b"II\x2a\x00" + struct.pack("<I", 16) + b"CR\x02\x00" + b"\x00" * 64
    path.write_bytes(cr2_header + jpeg_bytes + b"\x00" * 128)


class TestFrameVaultPhase1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="framevault_test_"))
        self.data_dir = self.tmp / "data"
        self.src_dir = self.tmp / "camera_card"
        self.dst_dir = self.tmp / "library_copy"
        self.src_dir.mkdir(parents=True)

        # Create realistic mixed test library:
        # 1. RAW+JPEG pair (IMG_0001.CR2 + IMG_0001.JPG)
        _make_synthetic_cr2_with_embedded_jpeg(self.src_dir / "IMG_0001.CR2", (30, 80, 150))
        _make_sample_jpeg(self.src_dir / "IMG_0001.JPG", (30, 80, 150), camera="Canon EOS R6")

        # 2. Exact duplicate pair (IMG_0002.JPG & IMG_0002_COPY.JPG)
        _make_sample_jpeg(self.src_dir / "IMG_0002.JPG", (140, 40, 60))
        shutil.copy2(self.src_dir / "IMG_0002.JPG", self.src_dir / "IMG_0002_COPY.JPG")

        # 3. Distinct photo in subfolder (recursive scan test)
        sub = self.src_dir / "subfolder"
        sub.mkdir()
        _make_sample_jpeg(sub / "IMG_0003.JPG", (20, 120, 90), camera="Sony A7 IV")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_end_to_end_phase1_pipeline_and_restart_persistence(self) -> None:
        paths = AppPaths(self.data_dir)
        paths.ensure_dirs()
        db = CatalogDatabase(paths.catalog_db)
        thumbs = ThumbnailEngine(paths)
        ingest = IngestionEngine(db, thumbs)
        curation = CurationEngine(db)

        # 1. Safe COPY import
        job = ingest.start_import(
            source_path=str(self.src_dir),
            destination_path=str(self.dst_dir),
            mode="copy",
            recursive=True,
            run_async=False,
        )
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["total_files"], 5)
        self.assertEqual(job["imported_files"], 5)
        self.assertEqual(job["failed_files"], 0)

        # Originals must remain untouched
        self.assertTrue((self.src_dir / "IMG_0001.CR2").is_file())
        self.assertTrue((self.dst_dir / "IMG_0001.CR2").is_file())

        # 2. Verify RAW embedded preview extraction + EXIF + RAW+JPEG pairing
        cr2 = db.query_one("SELECT p.*, m.camera_model FROM photos p LEFT JOIN photo_metadata m ON m.photo_id = p.id WHERE p.filename = 'IMG_0001.CR2'")
        jpg = db.query_one("SELECT * FROM photos WHERE filename = 'IMG_0001.JPG'")
        self.assertIsNotNone(cr2)
        self.assertEqual(cr2["is_raw"], 1)
        self.assertEqual(cr2["preview_source"], "embedded_jpeg")
        self.assertTrue(Path(cr2["thumbnail_path"]).is_file())
        self.assertTrue(Path(cr2["preview_path"]).is_file())
        self.assertEqual(cr2["camera_model"], "Canon EOS R6")
        self.assertIsNotNone(cr2["pair_group_id"])
        self.assertEqual(cr2["pair_group_id"], jpg["pair_group_id"])

        # 3. Incremental re-import should skip unchanged files
        job2 = ingest.start_import(
            source_path=str(self.dst_dir),
            mode="reference",
            recursive=True,
            run_async=False,
        )
        self.assertEqual(job2["skipped_files"], 5)
        self.assertEqual(job2["imported_files"], 0)

        # 4. Exact duplicate & near-duplicate detection
        exact_dups = curation.find_exact_duplicates()
        self.assertEqual(len(exact_dups), 1)
        self.assertEqual(exact_dups[0]["count"], 2)

        near_dups = curation.find_near_duplicates(max_hamming_distance=8)
        self.assertGreaterEqual(len(near_dups), 1)

        # 5. Apply curation & verify persistence after reopening DB (simulated restart)
        curation.update_photo_curation(cr2["id"], flag="pick", rating=5, color_label="green")
        db_reopened = CatalogDatabase(paths.catalog_db)
        reloaded = db_reopened.query_one("SELECT flag, rating, color_label FROM photos WHERE id = ?", (cr2["id"],))
        self.assertEqual(reloaded, {"flag": "pick", "rating": 5, "color_label": "green"})

        # 6. Database integrity check, backup, and missing-file detection/relink
        self.assertTrue(db_reopened.check_integrity()["ok"])
        backup = db_reopened.create_backup(paths.backups_dir)
        self.assertTrue(backup.is_file())

        moved_target = self.dst_dir / "subfolder" / "IMG_0003_MOVED.JPG"
        shutil.move(self.dst_dir / "subfolder" / "IMG_0003.JPG", moved_target)
        verify_res = db_reopened.verify_missing_files()
        self.assertEqual(verify_res["newly_missing"], 1)

        missing_row = db_reopened.query_one("SELECT id FROM photos WHERE is_missing = 1")
        self.assertTrue(db_reopened.relink_photo(missing_row["id"], str(moved_target)))
        self.assertEqual(db_reopened.verify_missing_files()["newly_missing"], 0)

    def test_fastapi_http_endpoints(self) -> None:
        app = create_app(data_dir=self.data_dir)
        client = TestClient(app, headers={"X-FrameVault-Token": app.state.session_token})

        health = client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["database"]["ok"])

        # Browse local folder
        browse = client.get(f"/api/filesystem/browse?path={self.src_dir}")
        self.assertEqual(browse.status_code, 200)
        self.assertEqual(len(browse.json()["entries"]), 1)

        # Trigger import synchronously via engine, then verify HTTP endpoints
        app.state.ingestion.start_import(str(self.src_dir), mode="reference", recursive=True, run_async=False)

        stats = client.get("/api/library/stats").json()
        self.assertEqual(stats["total"], 5)
        self.assertEqual(stats["raw_files"], 1)
        self.assertEqual(stats["exact_duplicate_groups"], 1)

        # Combined RAW+JPEG pair mode hides JPEG companion
        sep = client.get("/api/photos?pair_mode=separate").json()
        comb = client.get("/api/photos?pair_mode=combined").json()
        self.assertEqual(sep["total"], 5)
        self.assertEqual(comb["total"], 4)

        # Update curation via PATCH and fetch thumbnail
        pid = sep["items"][0]["id"]
        patch = client.patch(f"/api/photos/{pid}/curation", json={"flag": "pick", "rating": 4, "color_label": "blue"})
        self.assertEqual(patch.status_code, 200)
        self.assertEqual(patch.json()["rating"], 4)

        thumb = client.get(f"/api/photos/{pid}/thumbnail")
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(thumb.headers["content-type"], "image/jpeg")

        # Verify frontend HTML is served at /
        index = client.get("/")
        self.assertEqual(index.status_code, 200)
        self.assertIn("FrameVault", index.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
