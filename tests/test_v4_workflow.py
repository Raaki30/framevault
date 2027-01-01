"""FrameVault v4.0 Core Workflow Verification Suite:
1. Non-Destructive Instant Folder Scanning (reference-only + incremental added/renamed/modified/removed/unchanged)
2. RAW to JPEG Conversion Engine (5 presets, preview, resizing, custom naming, skip-existing, lifecycle stage)
3. Adobe Lightroom & Windows Explorer Integration (config, original path preservation, honest Add catalog note)
4. Google Drive OAuth 2.0 PKCE, Nested Folder Creation, Resumable Upload, Duplicate Skip & Shareable Link
5. Unified 5-Stage Delivery Workflow Summary (/api/workflow/summary)
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from backend.api.server import create_app


def _make_jpeg(path: Path, size: tuple[int, int] = (1200, 800), color: tuple[int, int, int] = (50, 110, 170)) -> None:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, size[0] - 40, size[1] - 40], outline=(240, 240, 240), width=4)
    img.save(path, format="JPEG", quality=92)


class MockGoogleDriveTransport:
    """Deterministic in-memory mock for Google OAuth 2.0 + Drive v3 Resumable Upload API."""

    def __init__(self) -> None:
        self.folders: list[dict[str, str]] = []
        self.uploaded_files: list[dict[str, object]] = []
        self._sessions: dict[str, dict[str, object]] = {}
        self._counter = 0

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: int = 30,
    ) -> tuple[int, dict[str, str], bytes]:
        if "oauth2.googleapis.com/token" in url:
            return 200, {}, json.dumps({
                "access_token": "mock_access_token_v4",
                "refresh_token": "mock_refresh_token_v4",
                "expires_in": 3600,
                "email": "studio@framevault.example",
            }).encode("utf-8")

        if method == "GET" and "/drive/v3/files" in url:
            qs = parse_qs(urlparse(url).query)
            q = qs.get("q", [""])[0]
            # Extract parent_id from "'<id>' in parents"
            parent = q.split("'")[1] if "'" in q else "root"
            matched = [f for f in self.folders if f["parent"] == parent]
            return 200, {}, json.dumps({"files": matched}).encode("utf-8")

        if method == "POST" and "/drive/v3/files" in url and "uploadType=resumable" not in url:
            body = json.loads((data or b"{}").decode("utf-8"))
            self._counter += 1
            fid = f"drv_folder_{self._counter}"
            folder = {
                "id": fid,
                "name": body["name"],
                "parent": (body.get("parents") or ["root"])[0],
                "webViewLink": f"https://drive.google.com/drive/folders/{fid}",
            }
            self.folders.append(folder)
            return 200, {}, json.dumps(folder).encode("utf-8")

        if method == "POST" and "uploadType=resumable" in url:
            body = json.loads((data or b"{}").decode("utf-8"))
            self._counter += 1
            sid = f"https://mock.upload/session/{self._counter}"
            self._sessions[sid] = {"meta": body, "bytes": 0}
            return 200, {"location": sid}, b""

        if method == "PUT" and url in self._sessions:
            sess = self._sessions[url]
            sess["bytes"] = int(sess["bytes"]) + len(data or b"")
            self._counter += 1
            fid = f"drv_file_{self._counter}"
            rec = {"id": fid, "name": sess["meta"]["name"], "parents": sess["meta"]["parents"], "size": sess["bytes"]}
            self.uploaded_files.append(rec)
            return 200, {}, json.dumps(rec).encode("utf-8")

        return 404, {}, b'{"error":"not_found"}'


class TestFrameVaultV4Workflow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="fv_v4_test_"))
        self.source_dir = self.tmp / "event_shoot"
        self.source_dir.mkdir(parents=True)
        self.export_dir = self.tmp / "jpeg_exports"
        self.appdata_dir = self.tmp / "appdata"

        _make_jpeg(self.source_dir / "IMG_1001.jpg", (1200, 800), (40, 90, 150))
        _make_jpeg(self.source_dir / "IMG_1002.jpg", (1200, 800), (150, 90, 40))
        _make_jpeg(self.source_dir / "IMG_1003.jpg", (1200, 800), (60, 140, 80))

        self.mock_drive = MockGoogleDriveTransport()
        self.app = create_app(data_dir=self.appdata_dir, enforce_csrf=True, drive_transport=self.mock_drive)
        self.client = TestClient(self.app)
        self.headers = {"X-FrameVault-Token": self.client.get("/api/session/token").json()["token"]}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_scan_and_wait(self) -> dict:
        res = self.client.post(
            "/api/scan/folder",
            json={"folder_path": str(self.source_dir), "recursive": True, "async_thumbnails": False},
            headers=self.headers,
        )
        self.assertEqual(res.status_code, 200)
        job_id = res.json()["id"]
        for _ in range(80):
            st = self.client.get(f"/api/scan/jobs/{job_id}").json()
            if st["status"] in ("completed", "failed"):
                return st
            time.sleep(0.05)
        self.fail("Scan job timed out")

    def test_1_instant_non_destructive_incremental_scan(self) -> None:
        # Initial scan: 3 added, originals never copied into appdata
        j1 = self._run_scan_and_wait()
        self.assertEqual(j1["status"], "completed")
        self.assertEqual(j1["added_files"], 3)
        self.assertEqual(j1["unchanged_files"], 0)

        photos = self.client.get("/api/photos").json()["items"]
        self.assertEqual(len(photos), 3)
        for p in photos:
            self.assertTrue(Path(p["original_path"]).resolve().is_relative_to(self.source_dir.resolve()))

        # Flag IMG_1001.jpg as Pick so we can verify rename preserves curation!
        p1 = next(p for p in photos if p["filename"] == "IMG_1001.jpg")
        self.client.patch(
            f"/api/photos/{p1['id']}/curation",
            json={"flag": "pick", "rating": 5},
            headers=self.headers,
        )

        # Rescan with zero changes -> 3 unchanged, 0 added
        j2 = self._run_scan_and_wait()
        self.assertEqual(j2["unchanged_files"], 3)
        self.assertEqual(j2["added_files"], 0)

        # Perform rename, add, modify, and remove simultaneously!
        (self.source_dir / "IMG_1001.jpg").rename(self.source_dir / "IMG_1001_RENAMED.jpg")
        _make_jpeg(self.source_dir / "IMG_1004.jpg", (1200, 800), (190, 50, 110))  # added
        _make_jpeg(self.source_dir / "IMG_1002.jpg", (1000, 700), (20, 20, 20))    # modified
        (self.source_dir / "IMG_1003.jpg").unlink()                                # removed

        j3 = self._run_scan_and_wait()
        self.assertEqual(j3["status"], "completed")
        self.assertEqual(j3["renamed_files"], 1)
        self.assertEqual(j3["added_files"], 1)
        self.assertEqual(j3["modified_files"], 1)
        self.assertEqual(j3["removed_files"], 1)

        # Verify renamed photo kept its Pick flag and 5-star rating!
        renamed_row = self.client.get(f"/api/photos/{p1['id']}").json()
        self.assertEqual(renamed_row["filename"], "IMG_1001_RENAMED.jpg")
        self.assertEqual(renamed_row["flag"], "pick")
        self.assertEqual(renamed_row["rating"], 5)

    def test_2_raw_to_jpeg_conversion_and_lightroom_integration(self) -> None:
        self._run_scan_and_wait()
        photos = self.client.get("/api/photos").json()["items"]
        # Mark 2 as Pick
        self.client.patch(
            "/api/photos/batch/curation",
            json={"photo_ids": [photos[0]["id"], photos[1]["id"]], "flag": "pick"},
            headers=self.headers,
        )

        # Presets & distinction notice
        pr = self.client.get("/api/convert/presets").json()
        self.assertEqual(len(pr["presets"]), 5)
        self.assertIn("Lightroom", pr["engine_notice"])

        # Preview before conversion
        prev = self.client.post(
            "/api/convert/preview",
            json={
                "output_dir": str(self.export_dir),
                "preset_id": "custom",
                "scope": "picked",
                "resize_mode": "long_edge",
                "resize_px": 600,
                "filename_pattern": "{orig}_{preset}",
            },
            headers=self.headers,
        ).json()
        self.assertEqual(prev["total_eligible"], 2)
        self.assertEqual(prev["conversion_type"], "direct_libraw")

        # Execute batch conversion synchronously
        job = self.client.post(
            "/api/convert/start",
            json={
                "output_dir": str(self.export_dir),
                "preset_id": "custom",
                "scope": "picked",
                "quality": 88,
                "color_space": "sRGB",
                "resize_mode": "long_edge",
                "resize_px": 600,
                "filename_pattern": "{orig}_{preset}",
                "skip_existing": True,
                "run_async": False,
            },
            headers=self.headers,
        ).json()
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["completed_files"], 2)
        exported = list(self.export_dir.glob("*.jpg"))
        self.assertEqual(len(exported), 2)
        with Image.open(exported[0]) as im:
            self.assertEqual(max(im.size), 600)

        # Second run with skip_existing=True skips both
        job2 = self.client.post(
            "/api/convert/start",
            json={
                "output_dir": str(self.export_dir),
                "preset_id": "custom",
                "scope": "picked",
                "filename_pattern": "{orig}_{preset}",
                "skip_existing": True,
                "run_async": False,
            },
            headers=self.headers,
        ).json()
        self.assertEqual(job2["skipped_files"], 2)
        self.assertEqual(job2["completed_files"], 0)

        # Lightroom integration & honest Add catalog workflow note
        lr_cfg = self.client.post(
            "/api/lightroom/config",
            json={"preferred_path": r"C:\Program Files\Adobe\Adobe Lightroom Classic\Lightroom.exe", "preferred_type": "classic"},
            headers=self.headers,
        ).json()
        self.assertIn("Add", lr_cfg["catalog_workflow_note"])

        lr_open = self.client.post(
            "/api/lightroom/open-photos",
            json={"scope": "picked", "dry_run": True},
            headers=self.headers,
        ).json()
        self.assertEqual(lr_open["file_count"], 2)
        self.assertTrue(lr_open["original_paths_preserved"])

        exp_open = self.client.post(
            "/api/explorer/open",
            json={"target_path": str(self.export_dir), "dry_run": True},
            headers=self.headers,
        ).json()
        self.assertEqual(exp_open["target_path"], str(self.export_dir.resolve()))

    def test_3_google_drive_oauth_nested_upload_duplicate_skip_and_workflow_summary(self) -> None:
        self._run_scan_and_wait()
        photos = self.client.get("/api/photos").json()["items"]
        self.client.patch(
            "/api/photos/batch/curation",
            json={"photo_ids": [photos[0]["id"], photos[1]["id"]], "flag": "pick"},
            headers=self.headers,
        )

        # Configure OAuth Client ID & complete PKCE OAuth flow
        self.client.post("/api/drive/config", json={"client_id": "test-client-id.apps.googleusercontent.com"}, headers=self.headers)
        oauth = self.client.post("/api/drive/oauth/start", json={}, headers=self.headers).json()
        self.assertIn("accounts.google.com/o/oauth2/v2/auth", oauth["auth_url"])

        cb = self.client.get(f"/api/drive/oauth/callback?code=mock_code&state={oauth['state']}")
        self.assertEqual(cb.status_code, 200)
        st = self.client.get("/api/drive/status").json()
        self.assertTrue(st["connected"])
        self.assertEqual(st["account_email"], "studio@framevault.example")

        # Upload Picked photos with category destination mapping
        mapping = {str(photos[0]["id"]): "01_Highlights", str(photos[1]["id"]): "02_Portraits"}
        up1 = self.client.post(
            "/api/drive/upload",
            json={
                "parent_folder_id": "root",
                "project_folder_name": "Campus_Event_2027",
                "category_mapping": mapping,
                "include_raw": False,
                "run_async": False,
            },
            headers=self.headers,
        ).json()
        self.assertEqual(up1["status"], "completed")
        self.assertEqual(up1["completed_files"], 2)
        self.assertEqual(up1["skipped_files"], 0)
        self.assertTrue(up1["share_link"].startswith("https://drive.google.com/drive/folders/"))
        self.assertEqual(len(self.mock_drive.uploaded_files), 2)

        # Re-run exact same upload -> duplicate detection skips both!
        up2 = self.client.post(
            "/api/drive/upload",
            json={
                "parent_folder_id": "root",
                "project_folder_name": "Campus_Event_2027",
                "category_mapping": mapping,
                "include_raw": False,
                "run_async": False,
            },
            headers=self.headers,
        ).json()
        self.assertEqual(up2["skipped_files"], 2)
        self.assertEqual(up2["completed_files"], 0)
        self.assertEqual(len(self.mock_drive.uploaded_files), 2)

        # Verify unified 5-stage workflow summary reflects real counts
        summary = self.client.get("/api/workflow/summary").json()
        self.assertEqual(summary["stages"]["source"], 3)
        self.assertEqual(summary["stages"]["curated"], 2)
        self.assertEqual(summary["stages"]["uploaded"], 2)
        self.assertTrue(summary["drive_connected"])

        # Disconnect cleanly
        disc = self.client.post("/api/drive/disconnect", headers=self.headers).json()
        self.assertFalse(disc["connected"])


if __name__ == "__main__":
    unittest.main()
