"""FrameVault v3.0 Redesign Verification Suite:
- 10-category explainable AI Photo Culling (/api/ai-culling/run & /overview)
- 7-template Event Auto-Organization including nested Campus Event folders & rollback
- Native Windows Explorer picker endpoints structured JSON fallback
- Safe Delete via Recycle Bin mode (graceful quarantine fallback on non-Windows)
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFilter

from backend.api.server import create_app


def _make_sharp_image(path: Path, color: tuple[int, int, int]) -> None:
    img = Image.new("RGB", (640, 480), color)
    draw = ImageDraw.Draw(img)
    for x in range(20, 620, 28):
        draw.line([(x, 20), (x, 460)], fill=(255, 255, 255), width=2)
    for y in range(20, 460, 28):
        draw.line([(20, y), (620, y)], fill=(15, 15, 15), width=2)
    img.save(path, format="JPEG", quality=92)


def _make_blurry_dark_image(path: Path) -> None:
    img = Image.new("RGB", (640, 480), (14, 14, 18))
    img = img.filter(ImageFilter.GaussianBlur(radius=8))
    img.save(path, format="JPEG", quality=85)


class TestFrameVaultV3Redesign(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fv_v3_test_"))
        self.photos_dir = self.tmp / "campus_shoot"
        self.photos_dir.mkdir(parents=True)
        self.output_dir = self.tmp / "organized_output"
        self.output_dir.mkdir(parents=True)

        # Create varied test photos (sharp, blurry/dark, near-duplicate)
        _make_sharp_image(self.photos_dir / "IMG_0001.jpg", (40, 90, 160))
        _make_sharp_image(self.photos_dir / "IMG_0002.jpg", (42, 92, 162))  # near-dup burst
        _make_sharp_image(self.photos_dir / "IMG_0003.jpg", (180, 110, 50))
        _make_blurry_dark_image(self.photos_dir / "IMG_0004.jpg")

        self.app = create_app(data_dir=self.tmp / "appdata", enforce_csrf=True)
        self.client = TestClient(self.app)
        tok_res = self.client.get("/api/session/token")
        self.assertEqual(tok_res.status_code, 200)
        self.headers = {"X-FrameVault-Token": tok_res.json()["token"]}

        # Import test photos
        imp = self.client.post(
            "/api/imports",
            json={"source_path": str(self.photos_dir), "mode": "reference", "recursive": True},
            headers=self.headers,
        )
        self.assertEqual(imp.status_code, 200)
        job_id = imp.json().get("id") or imp.json().get("job_id")
        for _ in range(40):
            st = self.client.get(f"/api/imports/{job_id}").json()
            if st["status"] in ("completed", "failed"):
                break
        self.assertEqual(st["status"], "completed")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_10_category_explainable_ai_culling(self) -> None:
        run_res = self.client.post(
            "/api/ai-culling/run",
            json={"force": True},
            headers=self.headers,
        )
        self.assertEqual(run_res.status_code, 200)
        data = run_res.json()
        self.assertEqual(data["total_photos"], 4)
        self.assertEqual(len(data["categories"]), 10)

        cat_ids = {c["id"] for c in data["categories"]}
        expected = {
            "recommended_picks",
            "best_in_group",
            "potential_keepers",
            "out_of_focus",
            "motion_blur",
            "poor_exposure",
            "closed_eyes",
            "near_duplicates",
            "suspected_duplicates",
            "uncertain",
        }
        self.assertEqual(cat_ids, expected)

        # Every analyzed item must have explanation, confidence, recommendation, and metrics
        self.assertEqual(len(data["items"]), 4)
        for item in data["items"]:
            self.assertTrue(item["explanation"])
            self.assertIn(item["ai_recommendation"], ("keep", "review", "reject"))
            self.assertGreaterEqual(item["confidence"], 0.0)
            self.assertLessEqual(item["confidence"], 1.0)
            self.assertIn("metrics", item)

        # Verify overview endpoint matches
        ov_res = self.client.get("/api/ai-culling/overview")
        self.assertEqual(ov_res.status_code, 200)
        self.assertEqual(len(ov_res.json()["categories"]), 10)

    def test_7_templates_and_campus_event_nested_organize_and_rollback(self) -> None:
        tpl_res = self.client.get("/api/smart-organize/templates")
        self.assertEqual(tpl_res.status_code, 200)
        templates = tpl_res.json().get("templates", [])
        self.assertEqual(len(templates), 7)
        tpl_ids = {t["id"] for t in templates}
        self.assertIn("campus_event", tpl_ids)
        self.assertIn("wedding", tpl_ids)
        self.assertIn("graduation", tpl_ids)

        # Analyze with explicit Campus Event template
        an_res = self.client.post(
            "/api/smart-organize/analyze",
            json={
                "template_id": "campus_event",
                "event_name": "ITB_Open_House_2026",
                "event_date": "2026-10-12",
                "location": "Bandung",
            },
            headers=self.headers,
        )
        self.assertEqual(an_res.status_code, 200)
        plan = an_res.json()
        self.assertFalse(plan.get("empty"))
        self.assertGreaterEqual(len(plan["phases"]), 1)

        # Execute COPY organization
        ex_res = self.client.post(
            "/api/smart-organize/execute",
            json={
                "target_root": str(self.output_dir),
                "event_folder_name": plan["suggested_event_name"],
                "phases": plan["phases"],
                "operation": "copy",
                "include_rejected": True,
                "naming_template": "{date}_{phase}_{seq}",
                "location": "Bandung",
            },
            headers=self.headers,
        )
        self.assertEqual(ex_res.status_code, 200)
        ex_data = ex_res.json()
        self.assertEqual(ex_data["total_organized"], 4)
        event_dir = Path(ex_data["event_dir"])
        self.assertTrue(event_dir.exists())
        copied_files = list(event_dir.rglob("*.jpg"))
        self.assertEqual(len(copied_files), 4)

        # Rollback cleanly
        rb_res = self.client.post(
            "/api/smart-organize/rollback",
            json={"batch_ids": ex_data["batch_ids"]},
            headers=self.headers,
        )
        self.assertEqual(rb_res.status_code, 200)
        remaining_files = list(event_dir.rglob("*.jpg")) if event_dir.exists() else []
        self.assertEqual(len(remaining_files), 0)

    def test_recycle_bin_safe_delete_and_native_picker_fallback(self) -> None:
        # Native picker endpoints return structured JSON cleanly on Linux
        pf = self.client.post(
            "/api/native/pick-folder",
            json={"title": "Test Picker"},
            headers=self.headers,
        )
        self.assertEqual(pf.status_code, 200)
        self.assertIn("supported", pf.json())

        pfiles = self.client.post(
            "/api/native/pick-files",
            json={"title": "Test Files"},
            headers=self.headers,
        )
        self.assertEqual(pfiles.status_code, 200)
        self.assertIn("supported", pfiles.json())

        # Delete 1 photo using recycle_bin mode (falls back to safe quarantine on Linux)
        photos = self.client.get("/api/photos").json()["items"]
        target_id = photos[0]["id"]
        rm = self.client.post(
            "/api/photos/remove",
            json={"photo_ids": [target_id], "mode": "recycle_bin"},
            headers=self.headers,
        )
        self.assertEqual(rm.status_code, 200)
        remaining = self.client.get("/api/photos").json()["items"]
        self.assertEqual(len(remaining), 3)


if __name__ == "__main__":
    unittest.main()
