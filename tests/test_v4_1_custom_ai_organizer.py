"""FrameVault v4.1 Custom AI Folder Organizer Verification Suite:
- Freeform nested folder tree + optional descriptions
- Reusable custom folder templates (save, list, delete)
- Visual + semantic AI classification with confidence & short explanations
- Manual reassignment before approval
- Safe COPY-default disk execution, collision protection (no overwriting), path traversal blocking, and rollback
"""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from backend.api.server import create_app


def _make_img(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (800, 600)) -> None:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, size[0] - 40, size[1] - 40], outline=(min(255, color[0] + 40), min(255, color[1] + 40), min(255, color[2] + 40)), width=5)
    img.save(path, format="JPEG", quality=90)


class TestCustomAIFolderOrganizer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fv_v41_custom_"))
        self.src_dir = self.tmp / "shoot_photos"
        self.src_dir.mkdir(parents=True)
        self.dest_dir = self.tmp / "organized_dest"
        self.dest_dir.mkdir(parents=True)

        # Create visually distinct photos matching 3 different custom folder descriptions
        _make_img(self.src_dir / "stage_dark_01.jpg", (18, 16, 26))      # dark stage/night
        _make_img(self.src_dir / "outdoor_sun_02.jpg", (120, 195, 230))  # bright outdoor daylight
        _make_img(self.src_dir / "mono_bw_03.jpg", (128, 128, 128))      # monochrome B&W

        self.app = create_app(data_dir=self.tmp / "appdata", enforce_csrf=True)
        self.client = TestClient(self.app)
        self.headers = {"X-FrameVault-Token": self.client.get("/api/session/token").json()["token"]}

        # Instant non-destructive scan
        scan = self.client.post(
            "/api/scan/folder",
            json={"folder_path": str(self.src_dir), "recursive": True, "async_thumbnails": False},
            headers=self.headers,
        )
        self.assertEqual(scan.status_code, 200)
        jid = scan.json()["id"]
        for _ in range(60):
            if self.client.get(f"/api/scan/jobs/{jid}").json()["status"] == "completed":
                break
            time.sleep(0.05)

        self.custom_tree = [
            {
                "id": "n_stage",
                "name": "01_Stage",
                "description": "Stage performances",
                "children": [
                    {
                        "id": "n_stage_night",
                        "name": "Night_Lighting",
                        "description": "Dark moody stage spotlights and night concert photography",
                        "children": [],
                    }
                ],
            },
            {
                "id": "n_outdoor",
                "name": "02_Daylight_Outdoor",
                "description": "Bright natural daylight outdoor scenes and sunny skies",
                "children": [],
            },
            {
                "id": "n_mono",
                "name": "03_Monochrome",
                "description": "Black and white monochrome grayscale fine art photographs",
                "children": [],
            },
        ]

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_templates_save_list_delete(self) -> None:
        # Built-in starters exist by default
        res = self.client.get("/api/custom-organizer/templates")
        self.assertEqual(res.status_code, 200)
        starters = res.json()["templates"]
        self.assertGreaterEqual(len(starters), 2)

        # Save reusable custom template
        saved = self.client.post(
            "/api/custom-organizer/templates",
            json={"name": "My Campus Documentary", "description": "Reusable nested tree", "tree": self.custom_tree},
            headers=self.headers,
        )
        self.assertEqual(saved.status_code, 200)
        tpl = saved.json()
        self.assertEqual(tpl["name"], "My Campus Documentary")
        self.assertFalse(tpl["builtin"])

        # Verify listed
        listed = self.client.get("/api/custom-organizer/templates").json()["templates"]
        self.assertTrue(any(t["name"] == "My Campus Documentary" for t in listed))

        # Delete saved template
        deleted = self.client.delete(f"/api/custom-organizer/templates/{tpl['db_id']}", headers=self.headers)
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(deleted.json()["deleted"])

    def test_2_ai_classify_manual_reassign_execute_no_overwrite_and_rollback(self) -> None:
        # Classify photos into custom nested tree
        cls_res = self.client.post(
            "/api/custom-organizer/classify",
            json={"tree": self.custom_tree, "scope": "all"},
            headers=self.headers,
        )
        self.assertEqual(cls_res.status_code, 200)
        data = cls_res.json()
        self.assertFalse(data["empty"])
        self.assertEqual(data["total_photos"], 3)

        by_name = {a["filename"]: a for a in data["assignments"]}
        self.assertEqual(by_name["stage_dark_01.jpg"]["folder_path"], "01_Stage/Night_Lighting")
        self.assertEqual(by_name["outdoor_sun_02.jpg"]["folder_path"], "02_Daylight_Outdoor")
        self.assertEqual(by_name["mono_bw_03.jpg"]["folder_path"], "03_Monochrome")

        for a in data["assignments"]:
            self.assertGreaterEqual(a["confidence"], 0.4)
            self.assertTrue(a["explanation"])

        # Simulate manual reassignment of mono_bw_03.jpg before approval
        assignments = list(data["assignments"])
        for a in assignments:
            if a["filename"] == "mono_bw_03.jpg":
                a["folder_path"] = "01_Stage/Night_Lighting"

        # Execute COPY (default safe mode)
        ex1 = self.client.post(
            "/api/custom-organizer/execute",
            json={
                "target_root": str(self.dest_dir),
                "project_folder_name": "Campus_Showcase",
                "assignments": assignments,
                "all_folder_paths": data["all_folder_paths"],
                "operation": "copy",
            },
            headers=self.headers,
        )
        self.assertEqual(ex1.status_code, 200)
        r1 = ex1.json()
        self.assertEqual(r1["total_organized"], 3)
        proj = Path(r1["project_dir"])
        self.assertTrue((proj / "01_Stage" / "Night_Lighting" / "stage_dark_01.jpg").is_file())
        self.assertTrue((proj / "01_Stage" / "Night_Lighting" / "mono_bw_03.jpg").is_file())
        self.assertTrue((proj / "02_Daylight_Outdoor" / "outdoor_sun_02.jpg").is_file())
        # Empty folder 03_Monochrome still created cleanly
        self.assertTrue((proj / "03_Monochrome").is_dir())
        # Originals remain completely untouched
        self.assertEqual(len(list(self.src_dir.glob("*.jpg"))), 3)

        # Second COPY run must NOT overwrite existing files (appends _1)
        ex2 = self.client.post(
            "/api/custom-organizer/execute",
            json={
                "target_root": str(self.dest_dir),
                "project_folder_name": "Campus_Showcase",
                "assignments": assignments,
                "all_folder_paths": data["all_folder_paths"],
                "operation": "copy",
            },
            headers=self.headers,
        )
        self.assertEqual(ex2.status_code, 200)
        self.assertTrue((proj / "01_Stage" / "Night_Lighting" / "stage_dark_01_1.jpg").is_file())

        # Rollback batch 2 cleanly
        rb = self.client.post(
            "/api/custom-organizer/rollback",
            json={"batch_id": ex2.json()["batch_id"]},
            headers=self.headers,
        )
        self.assertEqual(rb.status_code, 200)
        self.assertEqual(rb.json()["reverted"], 3)
        self.assertFalse((proj / "01_Stage" / "Night_Lighting" / "stage_dark_01_1.jpg").exists())

    def test_3_security_blocks_path_traversal_in_custom_folders(self) -> None:
        bad_tree = [{"id": "bad", "name": "../../etc_escape", "description": "evil", "children": []}]
        res = self.client.post(
            "/api/custom-organizer/classify",
            json={"tree": bad_tree, "scope": "all"},
            headers=self.headers,
        )
        self.assertEqual(res.status_code, 400)


if __name__ == "__main__":
    unittest.main()
