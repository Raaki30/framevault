"""Automated verification suite for FrameVault Phases 5, 6, and 7."""

from __future__ import annotations

import shutil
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


def _make_scene_jpeg(path: Path, bg: tuple[int, int, int], accent: tuple[int, int, int], captured_at: str, camera: str = "Canon EOS R6") -> None:
    img = Image.new("RGB", (640, 480), bg)
    draw = ImageDraw.Draw(img)
    # Crisp structural lines for sharp composition
    for x in range(40, 600, 28):
        draw.line([(x, 40), (x, 440)], fill=accent, width=2)
    draw.rectangle([180, 120, 460, 360], outline=(255, 255, 255), width=4)
    exif = img.getexif()
    exif[271] = "Canon"
    exif[272] = camera
    exif[306] = captured_at
    img.save(path, format="JPEG", quality=92, exif=exif)


class TestFrameVaultPhases5To7(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="framevault_p57_"))
        self.data_dir = self.tmp / "data"
        self.grad_dir = self.tmp / "shoot_graduation"
        self.concert_dir = self.tmp / "shoot_concert"
        self.grad_dir.mkdir(parents=True)
        self.concert_dir.mkdir(parents=True)

        # Event 1 (Graduation): 08:15 Prep, 10:30 Main Ceremony, 16:00 Closing (creates >30m time gaps)
        _make_scene_jpeg(self.grad_dir / "GRAD_01_PREP.JPG", (110, 120, 130), (220, 220, 220), "2026:12:25 08:15:00", "Canon EOS R6")
        _make_scene_jpeg(self.grad_dir / "GRAD_02_MAIN.JPG", (35, 95, 165), (245, 210, 90), "2026:12:25 10:30:00", "Canon EOS R6")
        _make_scene_jpeg(self.grad_dir / "GRAD_03_CLOSE.JPG", (50, 130, 80), (240, 240, 240), "2026:12:25 16:00:00", "Sony A7 IV")

        # Event 2 (Concert): visually similar blue/gold lighting to GRAD_02_MAIN for cross-event discovery
        _make_scene_jpeg(self.concert_dir / "CONCERT_01_STAGE.JPG", (35, 95, 165), (245, 210, 90), "2026:12:28 20:00:00", "Canon EOS R6")

        self.app = create_app(data_dir=self.data_dir)
        self.client = TestClient(self.app, headers={"X-FrameVault-Token": self.app.state.session_token})
        self.app.state.ingestion.start_import(str(self.grad_dir), mode="reference", recursive=True, run_async=False)
        self.app.state.ingestion.start_import(str(self.concert_dir), mode="reference", recursive=True, run_async=False)

        self.photos = self.client.get("/api/photos?sort_by=filename_asc").json()["items"]
        self.by_name = {p["filename"]: p for p in self.photos}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_phases_5_6_7_end_to_end(self) -> None:
        # --- PHASE 6: Local AI Analysis ---
        caps = self.client.get("/api/ai/capabilities").json()
        self.assertTrue(caps["offline_local"])
        self.assertTrue(caps["face_cascade_ready"])

        cfg = self.client.put("/api/ai/config", json={"enable_scene_tags": True}).json()
        self.assertTrue(cfg["enable_scene_tags"])

        ai_res = self.client.post("/api/ai/analyze", json={}).json()
        self.assertEqual(ai_res["analyzed"], 4)
        self.assertEqual(sum(ai_res["summary"].values()), 4)
        for item in ai_res["items"]:
            self.assertIn(item["recommendation"], ("keep", "review", "reject"))
            self.assertTrue(len(item["reasoning"]) > 10)

        # --- PHASE 5: Event Project, Rundown, Classification & Timeline ---
        ev = self.client.post(
            "/api/events",
            json={
                "name": "ITB Graduation Ceremony 2026",
                "event_date": "2026-12-25",
                "location": "Bandung",
                "event_type": "graduation",
                "photographer": "Rafif Pramatya",
            },
        ).json()
        self.assertEqual(len(ev["phases"]), 8)
        phases_by_folder = {p["folder_name"]: p for p in ev["phases"]}

        # Configure rundown windows
        rundown = self.client.put(
            f"/api/events/{ev['id']}/rundown",
            json={
                "items": [
                    {"id": phases_by_folder["01_PREPARATION"]["id"], "start_time": "08:00", "end_time": "09:00"},
                    {"id": phases_by_folder["04_MAIN-CEREMONY"]["id"], "start_time": "10:00", "end_time": "12:00"},
                    {"id": phases_by_folder["08_CLOSING"]["id"], "start_time": "15:30", "end_time": "16:30"},
                ]
            },
        ).json()
        self.assertEqual(len(rundown), 8)

        # Attach graduation photos & run Mode B (assisted) AI event classification
        grad_ids = [
            self.by_name["GRAD_01_PREP.JPG"]["id"],
            self.by_name["GRAD_02_MAIN.JPG"]["id"],
            self.by_name["GRAD_03_CLOSE.JPG"]["id"],
        ]
        attach = self.client.post(f"/api/events/{ev['id']}/photos", json={"photo_ids": grad_ids}).json()
        self.assertEqual(attach["photo_count"], 3)

        cls_res = self.client.post(f"/api/events/{ev['id']}/classify", json={"mode": "assisted"}).json()
        self.assertEqual(cls_res["classified"], 3)
        sug_map = {s["filename"]: s["suggested_folder"] for s in cls_res["suggestions"]}
        self.assertEqual(sug_map["GRAD_01_PREP.JPG"], "01_PREPARATION")
        self.assertEqual(sug_map["GRAD_02_MAIN.JPG"], "04_MAIN-CEREMONY")
        self.assertEqual(sug_map["GRAD_03_CLOSE.JPG"], "08_CLOSING")

        # Approve suggestions & verify Timeline Intelligence
        approved = self.client.post(f"/api/events/{ev['id']}/approve-suggestions").json()
        self.assertEqual(approved["approved"], 3)

        timeline = self.client.get(f"/api/events/{ev['id']}/timeline?gap_minutes=30").json()
        self.assertEqual(timeline["total_photos"], 3)
        self.assertEqual(len(timeline["intelligence"]["large_time_gaps"]), 2)
        self.assertEqual(timeline["intelligence"]["camera_switches"], 1)
        self.assertGreaterEqual(len(timeline["intelligence"]["missing_phases"]), 4)

        # --- PHASE 7: Storytelling Curation & Portfolio Intelligence ---
        story = self.client.get(f"/api/events/{ev['id']}/story").json()
        self.assertEqual(len(story["coverage"]), 8)
        self.assertGreaterEqual(len(story["recommended_sequence"]), 2)
        self.assertTrue(all("why" in step for step in story["recommended_sequence"]))

        curated = self.client.post(
            f"/api/events/{ev['id']}/story/collections",
            json={"preset": "storytelling_sequence"},
        ).json()
        self.assertEqual(curated["photo_count"], len(story["recommended_sequence"]))

        # Portfolio candidates + Cross-Event visual discovery
        cands = self.client.get("/api/portfolio/candidates?limit=10").json()
        self.assertEqual(len(cands), 4)
        self.assertGreater(cands[0]["portfolio_score"], 0)

        main_id = self.by_name["GRAD_02_MAIN.JPG"]["id"]
        disc = self.client.get(f"/api/portfolio/discover/{main_id}").json()
        self.assertGreaterEqual(len(disc["matches"]), 1)
        top_match = disc["matches"][0]
        self.assertEqual(top_match["filename"], "CONCERT_01_STAGE.JPG")
        self.assertFalse(top_match["same_folder"])
        self.assertGreater(top_match["similarity"], 0.95)


if __name__ == "__main__":
    unittest.main(verbosity=2)
