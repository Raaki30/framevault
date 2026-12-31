"""Automated verification suite for FrameVault Phases 2, 3, and 4."""

from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.api.server import create_app


def _make_sharp_jpeg(path: Path, captured_at: str, camera: str = "Canon EOS 4000D") -> None:
    img = Image.new("RGB", (640, 480), (110, 125, 140))
    draw = ImageDraw.Draw(img)
    for x in range(20, 620, 16):
        draw.line([(x, 20), (x, 460)], fill=(240, 240, 240), width=2)
    for y in range(20, 460, 16):
        draw.line([(20, y), (620, y)], fill=(30, 30, 30), width=2)
    exif = img.getexif()
    exif[271] = "Canon"
    exif[272] = camera
    exif[306] = captured_at
    img.save(path, format="JPEG", quality=92, exif=exif)


def _make_blurry_dark_jpeg(path: Path, captured_at: str) -> None:
    img = Image.new("RGB", (640, 480), (8, 8, 10))
    draw = ImageDraw.Draw(img)
    draw.rectangle([200, 150, 440, 330], fill=(22, 22, 24))
    img = img.filter(ImageFilter.GaussianBlur(radius=10))
    exif = img.getexif()
    exif[271] = "Canon"
    exif[272] = "Canon EOS 4000D"
    exif[306] = captured_at
    img.save(path, format="JPEG", quality=85, exif=exif)


class TestFrameVaultPhases2To4(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="framevault_p24_"))
        self.data_dir = self.tmp / "data"
        self.src_dir = self.tmp / "shoot"
        self.org_dir = self.tmp / "organized"
        self.src_dir.mkdir(parents=True)

        # Burst of 2 sharp frames 1 second apart + 1 blurry/dark defect frame
        _make_sharp_jpeg(self.src_dir / "IMG_1001.JPG", "2026:12:25 10:30:00", "Canon EOS 4000D")
        _make_sharp_jpeg(self.src_dir / "IMG_1002.JPG", "2026:12:25 10:30:01", "Canon EOS 4000D")
        _make_blurry_dark_jpeg(self.src_dir / "IMG_1003_BLUR.JPG", "2026:12:25 10:35:00")

        self.app = create_app(data_dir=self.data_dir)
        self.client = TestClient(self.app, headers={"X-FrameVault-Token": self.app.state.session_token})
        self.app.state.ingestion.start_import(str(self.src_dir), mode="reference", recursive=True, run_async=False)
        self.photos = self.client.get("/api/photos?sort_by=filename_asc").json()["items"]
        self.by_name = {p["filename"]: p for p in self.photos}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_phase2_compare_view_sharpness_ranking(self) -> None:
        sharp_id = self.by_name["IMG_1001.JPG"]["id"]
        blur_id = self.by_name["IMG_1003_BLUR.JPG"]["id"]

        res = self.client.post("/api/photos/compare", json={"photo_ids": [sharp_id, blur_id]})
        self.assertEqual(res.status_code, 200)
        items = res.json()["items"]
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0]["is_sharpest_in_group"])
        self.assertFalse(items[1]["is_sharpest_in_group"])
        self.assertGreater(items[0]["metrics"]["sharpness_score"], items[1]["metrics"]["sharpness_score"])

    def test_phase3_multipass_bursts_settings_and_safe_remove(self) -> None:
        # Pass 1 OpenCV technical screen
        p1 = self.client.post("/api/curation/multipass/pass1", json={}).json()
        self.assertEqual(p1["analyzed"], 3)
        defect_names = [x["filename"] for x in p1["items"]]
        self.assertIn("IMG_1003_BLUR.JPG", defect_names)

        # Pass 2 burst detection (IMG_1001 & IMG_1002 are 1s apart)
        bursts = self.client.get("/api/curation/duplicates/bursts?max_gap_seconds=3").json()
        self.assertEqual(len(bursts), 1)
        self.assertEqual(bursts[0]["count"], 2)

        # Batch curation + custom settings persistence
        ids = [self.by_name["IMG_1001.JPG"]["id"], self.by_name["IMG_1002.JPG"]["id"]]
        batch = self.client.patch(
            "/api/photos/batch/curation",
            json={"photo_ids": ids, "flag": "pick", "rating": 4, "color_label": "green"},
        )
        self.assertEqual(batch.status_code, 200)
        self.assertEqual(batch.json()["updated"], 2)

        upd_settings = self.client.put(
            "/api/curation/settings",
            json={"star_definitions": {"5": "Exhibition Print"}},
        ).json()
        self.assertEqual(upd_settings["star_definitions"]["5"], "Exhibition Print")

        # Multi-pass summary reflects picks & screened counts
        summary = self.client.get("/api/curation/multipass/summary").json()
        self.assertEqual(summary["pass1_technical"]["screened"], 3)
        self.assertEqual(summary["pass3_artistic"]["picks"], 2)

        # Safe quarantine removal of blurry photo
        blur_id = self.by_name["IMG_1003_BLUR.JPG"]["id"]
        rem = self.client.post("/api/photos/remove", json={"photo_ids": [blur_id], "mode": "quarantine"}).json()
        self.assertEqual(rem["removed"], 1)
        self.assertFalse((self.src_dir / "IMG_1003_BLUR.JPG").exists())
        self.assertTrue(Path(rem["moved_files"][0]["to"]).is_file())

    def test_phase4_search_collections_xmp_and_physical_organization_with_rollback(self) -> None:
        id1 = self.by_name["IMG_1001.JPG"]["id"]
        id2 = self.by_name["IMG_1002.JPG"]["id"]
        orig_sha1 = hashlib.sha256((self.src_dir / "IMG_1001.JPG").read_bytes()).hexdigest()

        # Batch curation + metadata + XMP sidecar (twice to verify .xmp.bak backup)
        self.client.patch("/api/photos/batch/curation", json={"photo_ids": [id1], "flag": "pick", "rating": 5})
        meta1 = self.client.patch(
            "/api/metadata/batch",
            json={
                "photo_ids": [id1],
                "photographer": "Rafif Pramatya",
                "copyright_text": "© 2026 Rafif",
                "caption": "ITB Graduation Keynote",
                "keywords": ["graduation", "keynote"],
                "write_sidecar": True,
            },
        ).json()
        self.assertEqual(meta1["updated"], 1)
        xmp_path = self.src_dir / "IMG_1001.xmp"
        self.assertTrue(xmp_path.is_file())
        self.assertIn("ITB Graduation Keynote", xmp_path.read_text(encoding="utf-8"))

        # Second metadata edit creates .xmp.bak and keeps original image hash identical
        self.client.patch(
            "/api/metadata/batch",
            json={"photo_ids": [id1], "keywords": ["itb"], "keywords_mode": "append", "write_sidecar": True},
        )
        self.assertTrue((self.src_dir / "IMG_1001.xmp.bak").is_file())
        self.assertEqual(hashlib.sha256((self.src_dir / "IMG_1001.JPG").read_bytes()).hexdigest(), orig_sha1)

        # Multi-condition search
        search = self.client.get("/api/photos?camera=Canon&flag=pick&min_rating=5&keyword=graduation").json()
        self.assertEqual(search["total"], 1)
        self.assertEqual(search["items"][0]["filename"], "IMG_1001.JPG")

        # Smart Collection & Manual Collection
        smart = self.client.post(
            "/api/collections",
            json={"name": "Canon 5-Star Picks", "collection_type": "smart", "rules": {"camera": "Canon", "min_rating": 5, "flag": "pick"}},
        ).json()
        smart_photos = self.client.get(f"/api/collections/{smart['id']}/photos").json()
        self.assertEqual(smart_photos["total"], 1)

        manual = self.client.post("/api/collections", json={"name": "Press Selects", "collection_type": "manual"}).json()
        self.client.post(f"/api/collections/{manual['id']}/photos", json={"photo_ids": [id1, id2]})
        self.assertEqual(self.client.get(f"/api/collections/{manual['id']}/photos").json()["total"], 2)

        # Physical folder template creation + custom template
        self.client.post("/api/organization/templates", json={"template_name": "MiniEvent", "folders": ["01_RAW", "02_SELECTS"]})
        created = self.client.post(
            "/api/organization/create-folders",
            json={"root_dir": str(self.org_dir), "template_name": "graduation"},
        ).json()
        self.assertEqual(len(created["created_folders"]), 8)
        self.assertTrue((self.org_dir / "04_MAIN-CEREMONY").is_dir())

        # Dry-run preview with naming template
        preview = self.client.post(
            "/api/organization/preview",
            json={
                "photo_ids": [id1, id2],
                "destination_root": str(self.org_dir),
                "operation": "copy",
                "subfolder": "04_MAIN-CEREMONY",
                "naming_template": "{date}_{event}_{camera}_{seq:04d}",
                "event_name": "Graduation",
            },
        ).json()
        self.assertEqual(preview["total"], 2)
        self.assertTrue(preview["items"][0]["proposed_filename"].startswith("20261225_Graduation_Canon_EOS_4000D_0001"))

        # COPY execution preserves originals and copies XMP sidecar
        copy_res = self.client.post(
            "/api/organization/execute",
            json={
                "photo_ids": [id1, id2],
                "destination_root": str(self.org_dir),
                "operation": "copy",
                "subfolder": "04_MAIN-CEREMONY",
                "naming_template": "{date}_{event}_{seq:04d}",
                "event_name": "Graduation",
            },
        ).json()
        self.assertEqual(copy_res["executed_count"], 2)
        self.assertTrue((self.src_dir / "IMG_1001.JPG").is_file())
        copied_file = Path(copy_res["executed"][0]["destination_path"])
        self.assertTrue(copied_file.is_file())
        self.assertTrue(copied_file.with_suffix(".xmp").is_file())

        # Rollback COPY removes copied files while leaving originals untouched
        rb_copy = self.client.post(f"/api/organization/batches/{copy_res['batch_id']}/rollback").json()
        self.assertEqual(rb_copy["rolled_back"], 2)
        self.assertFalse(copied_file.exists())
        self.assertTrue((self.src_dir / "IMG_1001.JPG").is_file())

        # MOVE without explicit confirmation must be rejected (400)
        bad_move = self.client.post(
            "/api/organization/execute",
            json={
                "photo_ids": [id2],
                "destination_root": str(self.org_dir),
                "operation": "move",
                "confirm_move": False,
                "subfolder": "04_MAIN-CEREMONY",
            },
        )
        self.assertEqual(bad_move.status_code, 400)

        # MOVE with explicit confirmation succeeds, updates catalog path, and rolls back cleanly
        move_res = self.client.post(
            "/api/organization/execute",
            json={
                "photo_ids": [id2],
                "destination_root": str(self.org_dir),
                "operation": "move",
                "confirm_move": True,
                "subfolder": "04_MAIN-CEREMONY",
            },
        ).json()
        moved_path = Path(move_res["executed"][0]["destination_path"])
        self.assertTrue(moved_path.is_file())
        self.assertFalse((self.src_dir / "IMG_1002.JPG").exists())
        self.assertEqual(self.client.get(f"/api/photos/{id2}").json()["original_path"], str(moved_path))

        rb_move = self.client.post(f"/api/organization/batches/{move_res['batch_id']}/rollback").json()
        self.assertEqual(rb_move["rolled_back"], 1)
        self.assertTrue((self.src_dir / "IMG_1002.JPG").is_file())
        self.assertEqual(self.client.get(f"/api/photos/{id2}").json()["original_path"], str((self.src_dir / "IMG_1002.JPG").resolve()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
