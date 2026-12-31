"""FrameVault v2.0 UX, Smart Auto-Organize, Delete Selected & Zero-Broken-Button Verification."""

from __future__ import annotations

import re
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from backend.api.server import create_app


class TestFrameVaultV2UXAndSmartOrganize(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "app_data"
        self.shoot_dir = self.root / "Wedding_Akad_Shoot"
        self.shoot_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir = self.root / "Organized_Output"

        for i in range(8):
            img = Image.new("RGB", (640, 480), color=(40 + i * 22, 80 + i * 15, 130 + i * 10))
            img.save(self.shoot_dir / f"IMG_wedding_{i+1:03d}.jpg", "JPEG", quality=92)

        self.app = create_app(data_dir=self.data_dir, enforce_csrf=True)
        self.client = TestClient(self.app)
        token_resp = self.client.get("/api/session/token")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-FrameVault-Token": token_resp.json()["token"]}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_zero_broken_dom_bindings_in_frontend(self) -> None:
        """Every DOM ID referenced via $('id') in app.js must exist in index.html."""
        frontend_dir = Path(__file__).resolve().parents[1] / "frontend"
        html = (frontend_dir / "index.html").read_text(encoding="utf-8")
        js = (frontend_dir / "js" / "app.js").read_text(encoding="utf-8")

        html_ids = set(re.findall(r'\bid="([^"]+)"', html))
        js_ids = set(re.findall(r'\$\("([^"]+)"\)', js))
        missing = sorted(js_ids - html_ids)
        self.assertEqual(missing, [], f"Broken DOM IDs referenced in app.js: {missing}")

    def test_smart_auto_organize_detect_execute_and_rollback(self) -> None:
        # 1. Import photos
        imp = self.client.post(
            "/api/imports",
            json={"source_path": str(self.shoot_dir), "mode": "reference", "recursive": True},
            headers=self.headers,
        )
        self.assertEqual(imp.status_code, 200)
        job_id = imp.json().get("id") or imp.json().get("job_id")
        for _ in range(40):
            polled = self.client.get(f"/api/imports/{job_id}").json()
            if polled["status"] == "completed":
                break
            time.sleep(0.05)
        self.assertEqual(polled["status"], "completed")

        # 2. Smart Auto-Analyze (should auto-detect Wedding)
        an = self.client.post("/api/smart-organize/analyze", json={}, headers=self.headers)
        self.assertEqual(an.status_code, 200)
        plan = an.json()
        self.assertFalse(plan["empty"])
        self.assertEqual(plan["detected_event_type"], "Wedding")
        self.assertGreaterEqual(len(plan["phases"]), 2)
        self.assertEqual(plan["total_photos"], 8)

        # 3. Execute physical folder organization (COPY default)
        exe = self.client.post(
            "/api/smart-organize/execute",
            json={
                "target_root": str(self.out_dir),
                "event_folder_name": plan["suggested_event_name"],
                "phases": plan["phases"],
                "operation": "copy",
                "include_rejected": False,
            },
            headers=self.headers,
        )
        self.assertEqual(exe.status_code, 200, exe.text)
        res = exe.json()
        self.assertEqual(res["total_organized"], 8)
        event_dir = Path(res["event_dir"])
        self.assertTrue(event_dir.is_dir())
        copied_files = list(event_dir.rglob("*.jpg"))
        self.assertEqual(len(copied_files), 8)

        # 4. Rollback safely
        rb = self.client.post(
            "/api/smart-organize/rollback",
            json={"batch_ids": res["batch_ids"]},
            headers=self.headers,
        )
        self.assertEqual(rb.status_code, 200)
        self.assertEqual(len(list(event_dir.rglob("*.jpg"))), 0)

    def test_delete_selected_and_compare_flow(self) -> None:
        imp = self.client.post(
            "/api/imports",
            json={"source_path": str(self.shoot_dir), "mode": "reference", "recursive": True},
            headers=self.headers,
        )
        job_id = imp.json().get("id") or imp.json().get("job_id")
        for _ in range(40):
            if self.client.get(f"/api/imports/{job_id}").json()["status"] == "completed":
                break
            time.sleep(0.05)

        photos = self.client.get("/api/photos?limit=20").json()["items"]
        self.assertEqual(len(photos), 8)

        # Compare first 2 photos
        cmp_res = self.client.post(
            "/api/photos/compare",
            json={"photo_ids": [photos[0]["id"], photos[1]["id"]]},
            headers=self.headers,
        )
        self.assertEqual(cmp_res.status_code, 200)
        self.assertEqual(len(cmp_res.json()["items"]), 2)

        # Delete Selected (quarantine mode)
        del_res = self.client.post(
            "/api/photos/remove",
            json={"photo_ids": [photos[0]["id"], photos[1]["id"]], "mode": "quarantine"},
            headers=self.headers,
        )
        self.assertEqual(del_res.status_code, 200)
        remaining = self.client.get("/api/photos?limit=20").json()["items"]
        self.assertEqual(len(remaining), 6)


if __name__ == "__main__":
    unittest.main()
