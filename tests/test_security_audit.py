"""Comprehensive security regression & penetration test suite for FrameVault.

Runs strictly against disposable temporary directories — never touches user files.
"""

from __future__ import annotations

import os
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
from backend.engines.ingestion_engine import scan_supported_images
from backend.engines.organization_engine import render_filename
from backend.engines.raw_engine import decode_image_preview


class TestFrameVaultSecurityAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="framevault_sec_"))
        self.data_dir = self.tmp / "data"
        self.src_dir = self.tmp / "shoot"
        self.org_dir = self.tmp / "organized"
        self.outside_dir = self.tmp / "outside_secret"
        self.src_dir.mkdir(parents=True)
        self.org_dir.mkdir(parents=True)
        self.outside_dir.mkdir(parents=True)

        Image.new("RGB", (320, 240), (60, 120, 180)).save(self.src_dir / "SAFE_01.JPG", quality=85)
        self.app = create_app(data_dir=self.data_dir, enforce_csrf=True)
        self.client_auth = TestClient(self.app, headers={"X-FrameVault-Token": self.app.state.session_token})
        self.client_unauth = TestClient(self.app)
        self.app.state.ingestion.start_import(str(self.src_dir), mode="reference", recursive=False, run_async=False)
        self.photo_id = self.client_auth.get("/api/photos").json()["items"][0]["id"]

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cors_dns_rebinding_csrf_and_security_headers(self) -> None:
        # 1. Security headers present and no wildcard CORS
        res = self.client_unauth.get("/api/health")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("access-control-allow-origin", {k.lower() for k in res.headers})
        self.assertIn("default-src 'self'", res.headers.get("content-security-policy", ""))
        self.assertEqual(res.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(res.headers.get("x-frame-options"), "DENY")
        self.assertEqual(res.headers.get("referrer-policy"), "no-referrer")
        self.assertEqual(res.headers.get("cache-control"), "no-store")
        # Sensitive local paths must not leak in /api/health
        self.assertNotIn("data_dir", res.json())
        self.assertNotIn("db_path", res.json()["database"])

        # 2. DNS rebinding Host header blocked
        bad_host = self.client_auth.get("/api/health", headers={"Host": "evil.attacker.com"})
        self.assertEqual(bad_host.status_code, 403)

        # 3. Cross-origin and cross-site requests blocked
        bad_origin = self.client_auth.post(
            "/api/database/backup",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(bad_origin.status_code, 403)

        bad_fetch = self.client_auth.post(
            "/api/database/backup",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(bad_fetch.status_code, 403)

        # 4. Mutating endpoint without X-FrameVault-Token blocked (403), with token succeeds (200)
        no_tok = self.client_unauth.patch(f"/api/photos/{self.photo_id}/curation", json={"flag": "pick"})
        self.assertEqual(no_tok.status_code, 403)

        with_tok = self.client_auth.patch(f"/api/photos/{self.photo_id}/curation", json={"flag": "pick"})
        self.assertEqual(with_tok.status_code, 200)

    def test_path_traversal_reserved_names_and_format_string_injection(self) -> None:
        # Subfolder traversal blocked
        for bad_sub in ("../../outside_secret", "../escape", "/etc/evil", "C:\\Windows\\System32", "CON", "NUL"):
            resp = self.client_auth.post(
                "/api/organization/preview",
                json={
                    "photo_ids": [self.photo_id],
                    "destination_root": str(self.org_dir),
                    "subfolder": bad_sub,
                },
            )
            self.assertEqual(resp.status_code, 400, f"Expected 400 for subfolder={bad_sub!r}")

        # Format-string attribute disclosure payload neutralized safely
        photo = {"filename": "IMG_01.JPG", "extension": ".jpg", "captured_at": "2026-12-25 10:00:00"}
        rendered = render_filename("{event.__class__.__init__.__globals__}_{seq:04d}", photo, 1, event_name="Test")
        self.assertNotIn("os", rendered.lower())
        self.assertNotIn("builtins", rendered.lower())
        self.assertTrue(rendered.endswith(".jpg"))

        # Backup restore traversal outside backups_dir blocked
        fake_bak = self.outside_dir / "evil.sqlite3"
        fake_bak.write_bytes(b"not a db")
        restore_resp = self.client_auth.post("/api/database/restore", json={"backup_path": str(fake_bak)})
        self.assertEqual(restore_resp.status_code, 400)

        # Relink to non-image file blocked
        txt_file = self.outside_dir / "secret.txt"
        txt_file.write_text("secret", encoding="utf-8")
        relink_resp = self.client_auth.post(f"/api/photos/{self.photo_id}/relink", json={"new_path": str(txt_file)})
        self.assertEqual(relink_resp.status_code, 400)

    def test_symlink_escape_blocked_during_scan_and_decode(self) -> None:
        secret_img = self.outside_dir / "PRIVATE.JPG"
        Image.new("RGB", (200, 200), (255, 0, 0)).save(secret_img, quality=85)
        link_path = self.src_dir / "LINKED_SECRET.JPG"
        try:
            os.symlink(secret_img, link_path)
        except OSError:
            self.skipTest("Symlink creation requires elevated privileges or Developer Mode on Windows")

        scanned = scan_supported_images(self.src_dir, recursive=True)
        scanned_names = [p.name for p in scanned]
        self.assertIn("SAFE_01.JPG", scanned_names)
        self.assertNotIn("LINKED_SECRET.JPG", scanned_names)

        dec = decode_image_preview(link_path)
        self.assertIsNone(dec.image)
        self.assertIn("Symlink", dec.error or "")

    def test_malformed_files_and_crafted_raw_dos_resilience(self) -> None:
        # 1. Zero-byte corrupted JPEG
        corrupt_jpg = self.src_dir / "CORRUPT.JPG"
        corrupt_jpg.write_bytes(b"")
        dec_corrupt = decode_image_preview(corrupt_jpg)
        self.assertIsNone(dec_corrupt.image)

        # 2. Crafted RAW with thousands of fake SOI/EOI markers (must finish quickly without O(N^2) hang)
        dos_cr2 = self.src_dir / "CRAFTED_DOS.CR2"
        dos_cr2.write_bytes((b"\xff\xd8\xff\x00" + b"\x00" * 50 + b"\xff\xd9") * 5000)
        t0 = time.perf_counter()
        dec_dos = decode_image_preview(dos_cr2)
        elapsed = time.perf_counter() - t0
        self.assertIsNone(dec_dos.image)
        self.assertLess(elapsed, 2.0, f"Crafted RAW took too long: {elapsed:.2f}s")

    def test_sql_injection_and_settings_allowlist(self) -> None:
        sqli = "' OR '1'='1; DROP TABLE photos; --"
        res = self.client_auth.get("/api/photos", params={"search": sqli, "camera": sqli, "keyword": sqli})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["total"], 0)
        # Verify photos table still intact
        self.assertEqual(self.client_auth.get("/api/photos").json()["total"], 1)

        # Settings allowlist strips unknown keys
        ai_cfg = self.client_auth.put("/api/ai/config", json={"__proto__": "evil", "injected_key": 123, "min_sharpness": 70.0}).json()
        self.assertNotIn("injected_key", ai_cfg)
        self.assertEqual(ai_cfg["min_sharpness"], 70.0)

    def test_frontend_xss_escaping_present(self) -> None:
        js_text = (ROOT / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function escapeHtml", js_text)
        self.assertNotIn("${p.filename}", js_text)
        self.assertNotIn("${d.filename}", js_text)
        self.assertNotIn("${ev.name}", js_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
