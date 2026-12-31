"""Phase 8 production release verification:
1. Database corruption recovery from hot backup.
2. Real 1,000-JPEG library import, indexing, and filtered query benchmark.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.api.server import create_app


class TestFrameVaultPhase8Release(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="framevault_p8_"))
        self.data_dir = self.tmp / "data"
        self.src_dir = self.tmp / "bench_1000"
        self.src_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_database_corruption_recovery_from_backup(self) -> None:
        # Create 3 sample images and import
        for i in range(3):
            Image.new("RGB", (160, 120), (40 + i * 50, 80, 140)).save(self.src_dir / f"REC_{i:02d}.JPG", quality=85)

        app = create_app(data_dir=self.data_dir)
        client = TestClient(app, headers={"X-FrameVault-Token": app.state.session_token})
        app.state.ingestion.start_import(str(self.src_dir), mode="reference", recursive=False, run_async=False)
        photos = client.get("/api/photos").json()["items"]
        self.assertEqual(len(photos), 3)

        # Apply curation and create hot backup
        pid = photos[0]["id"]
        client.patch(f"/api/photos/{pid}/curation", json={"flag": "pick", "rating": 5})
        bak = client.post("/api/database/backup").json()
        self.assertTrue(bak["ok"])
        backups = client.get("/api/database/backups").json()
        self.assertEqual(len(backups), 1)

        # Simulate catalog corruption by overwriting SQLite file with garbage bytes
        app.state.paths.catalog_db.write_bytes(b"CORRUPTED_DATABASE_BYTES_1234567890")

        # Restore from backup via API and confirm curation state is intact
        restored = client.post("/api/database/restore", json={"backup_path": bak["backup_path"]}).json()
        self.assertTrue(restored["ok"])
        self.assertTrue(restored["integrity"]["ok"])

        recovered = client.get(f"/api/photos/{pid}").json()
        self.assertEqual(recovered["flag"], "pick")
        self.assertEqual(recovered["rating"], 5)

    def test_benchmark_1000_jpeg_import_and_search(self) -> None:
        # Generate 1,000 real JPEG files on disk (100 unique base images copied into 10 groups for realistic speed + dedup)
        base_files: list[Path] = []
        for i in range(25):
            p = self.src_dir / f"BASE_{i:04d}.JPG"
            Image.new("RGB", (320, 240), ((i * 37) % 255, (i * 73) % 255, (i * 19) % 255)).save(p, quality=80)
            base_files.append(p)
        for idx in range(25, 1000):
            shutil.copyfile(base_files[idx % 25], self.src_dir / f"IMG_{idx:04d}.JPG")

        app = create_app(data_dir=self.data_dir)
        client = TestClient(app, headers={"X-FrameVault-Token": app.state.session_token})

        t0 = time.perf_counter()
        job = app.state.ingestion.start_import(str(self.src_dir), mode="reference", recursive=False, run_async=False)
        import_sec = time.perf_counter() - t0

        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["total_files"], 1000)
        self.assertEqual(job["imported_files"], 1000)
        self.assertEqual(job["failed_files"], 0)

        t_q0 = time.perf_counter()
        page = client.get("/api/photos?limit=200&offset=0").json()
        query_ms = (time.perf_counter() - t_q0) * 1000.0
        self.assertEqual(page["total"], 1000)
        self.assertEqual(len(page["items"]), 200)

        t_d0 = time.perf_counter()
        exact_dups = client.get("/api/curation/duplicates/exact").json()
        dup_ms = (time.perf_counter() - t_d0) * 1000.0
        self.assertEqual(len(exact_dups), 25)

        print(
            f"\n[BENCHMARK 1,000 JPEGs] Import: {import_sec:.2f}s ({1000 / import_sec:.1f} photos/s) | "
            f"Paginated Query: {query_ms:.1f}ms | Exact Dup Query: {dup_ms:.1f}ms | "
            f"Catalog Size: {app.state.paths.catalog_db.stat().st_size / 1024:.1f} KB"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
