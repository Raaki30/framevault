"""Dedicated Batch RAW to JPEG Conversion Engine (FrameVault v4.0).

Uses LibRaw (rawpy) for real full-resolution RAW demosaicing (CR2, CR3, NEF, ARW, RAF, DNG)
and Pillow for TIFF/JPEG exports. Never renames RAW extensions or substitutes low-res
embedded previews for full-resolution conversions.

Clearly distinguishes direct LibRaw conversions from Lightroom-rendered exports.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from backend.core.config import RAW_EXTENSIONS
from backend.core.database import CatalogDatabase, utc_now_iso
from backend.core.security import (
    assert_not_symlink,
    check_sufficient_disk_space,
    safe_render_naming_template,
)

try:
    import rawpy  # type: ignore
    HAS_LIBRAW = True
except Exception:  # pragma: no cover
    rawpy = None
    HAS_LIBRAW = False


CONVERTIBLE_EXTENSIONS = frozenset({
    ".cr2", ".cr3", ".nef", ".arw", ".raf", ".dng", ".orf", ".rw2", ".pef",
    ".tif", ".tiff", ".jpg", ".jpeg", ".png",
})

EXPORT_PRESETS: dict[str, dict[str, Any]] = {
    "social_media": {
        "id": "social_media",
        "name": "Social Media",
        "description": "Optimized for Instagram, Threads, and social sharing (2048px long edge, sRGB, Q85).",
        "quality": 85,
        "color_space": "sRGB",
        "resize_mode": "long_edge",
        "resize_px": 2048,
        "preserve_metadata": False,
        "filename_pattern": "{orig}_social",
    },
    "web_delivery": {
        "id": "web_delivery",
        "name": "Web Delivery",
        "description": "Fast-loading web galleries and portfolios (1920px long edge, sRGB, Q82).",
        "quality": 82,
        "color_space": "sRGB",
        "resize_mode": "long_edge",
        "resize_px": 1920,
        "preserve_metadata": True,
        "filename_pattern": "{orig}_web",
    },
    "client_delivery": {
        "id": "client_delivery",
        "name": "Client Delivery",
        "description": "High-quality client gallery deliverables (3840px long edge, sRGB, Q92, full EXIF).",
        "quality": 92,
        "color_space": "sRGB",
        "resize_mode": "long_edge",
        "resize_px": 3840,
        "preserve_metadata": True,
        "filename_pattern": "{orig}_client",
    },
    "full_resolution": {
        "id": "full_resolution",
        "name": "Full Resolution",
        "description": "Original native sensor dimensions at archival JPEG quality (Q96, full EXIF).",
        "quality": 96,
        "color_space": "sRGB",
        "resize_mode": "original",
        "resize_px": 0,
        "preserve_metadata": True,
        "filename_pattern": "{orig}_full",
    },
    "custom": {
        "id": "custom",
        "name": "Custom",
        "description": "Full manual control over JPEG quality, color space, resolution, and naming.",
        "quality": 90,
        "color_space": "sRGB",
        "resize_mode": "original",
        "resize_px": 0,
        "preserve_metadata": True,
        "filename_pattern": "{orig}",
    },
}


class RawConversionEngine:
    """Batch LibRaw -> JPEG export engine with presets, resizing, color-space & queue progress."""

    def __init__(self, db: CatalogDatabase) -> None:
        self.db = db

    def get_presets(self) -> dict[str, Any]:
        return {
            "libraw_available": HAS_LIBRAW,
            "engine_notice": (
                "Direct LibRaw RAW-to-JPEG conversion produces clean, neutral camera-white-balance JPEGs "
                "directly from sensor data. It is distinct from Lightroom-rendered exports, which apply "
                "Lightroom Develop presets, masks, and XMP tone curves."
            ),
            "presets": list(EXPORT_PRESETS.values()),
            "supported_formats": sorted(CONVERTIBLE_EXTENSIONS),
        }

    def _resolve_target_photos(
        self,
        photo_ids: list[int] | None = None,
        scope: str = "picked",
    ) -> list[dict[str, Any]]:
        if photo_ids:
            placeholders = ",".join("?" for _ in photo_ids)
            return self.db.query_all(
                f"""
                SELECT p.*, m.camera_model, m.lens_model, m.captured_at
                FROM photos p
                LEFT JOIN photo_metadata m ON m.photo_id = p.id
                WHERE p.id IN ({placeholders}) AND p.is_missing = 0
                ORDER BY p.id ASC
                """,
                tuple(photo_ids),
            )
        if scope == "picked":
            return self.db.query_all(
                """
                SELECT p.*, m.camera_model, m.lens_model, m.captured_at
                FROM photos p
                LEFT JOIN photo_metadata m ON m.photo_id = p.id
                WHERE p.flag = 'pick' AND p.is_missing = 0
                ORDER BY COALESCE(m.captured_at, p.imported_at) ASC
                """
            )
        return self.db.query_all(
            """
            SELECT p.*, m.camera_model, m.lens_model, m.captured_at
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            WHERE p.is_missing = 0
            ORDER BY COALESCE(m.captured_at, p.imported_at) ASC
            """
        )

    def _merge_settings(self, preset_id: str, overrides: dict[str, Any]) -> dict[str, Any]:
        base = dict(EXPORT_PRESETS.get(preset_id, EXPORT_PRESETS["client_delivery"]))
        for key in ("quality", "color_space", "resize_mode", "resize_px", "preserve_metadata", "filename_pattern", "skip_existing"):
            if key in overrides and overrides[key] is not None:
                base[key] = overrides[key]
        base["quality"] = max(50, min(100, int(base.get("quality", 90))))
        cs = str(base.get("color_space", "sRGB"))
        base["color_space"] = "AdobeRGB" if cs.lower().replace(" ", "") in ("adobergb", "adobe_rgb") else "sRGB"
        rm = str(base.get("resize_mode", "original"))
        base["resize_mode"] = rm if rm in ("original", "long_edge", "short_edge") else "original"
        base["resize_px"] = max(0, min(16000, int(base.get("resize_px") or 0)))
        base["preserve_metadata"] = bool(base.get("preserve_metadata", True))
        base["skip_existing"] = bool(base.get("skip_existing", True))
        base["filename_pattern"] = str(base.get("filename_pattern") or "{orig}")
        return base

    def _render_output_filename(self, photo: dict[str, Any], settings: dict[str, Any], seq: int) -> str:
        orig_stem = Path(photo["filename"]).stem
        captured = (photo.get("captured_at") or photo.get("imported_at") or datetime.now().isoformat())[:10]
        ctx = {
            "orig": orig_stem,
            "date": captured,
            "camera": (photo.get("camera_model") or "CAM").replace(" ", "_"),
            "lens": (photo.get("lens_model") or "LENS").replace(" ", "_"),
            "preset": settings["id"],
            "seq": seq,
        }
        stem = safe_render_naming_template(settings["filename_pattern"], ctx)
        return f"{stem}.jpg"

    def preview_conversion(
        self,
        output_dir: str,
        preset_id: str = "client_delivery",
        photo_ids: list[int] | None = None,
        scope: str = "picked",
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Preview exact conversion plan before executing."""
        settings = self._merge_settings(preset_id, overrides or {})
        out_path = Path(output_dir).expanduser().resolve()
        photos = self._resolve_target_photos(photo_ids=photo_ids, scope=scope)

        plan_items = []
        will_skip = 0
        raw_count = 0
        for idx, p in enumerate(photos, start=1):
            ext = Path(p["original_path"]).suffix.lower()
            if ext not in CONVERTIBLE_EXTENSIONS:
                continue
            if ext in RAW_EXTENSIONS:
                raw_count += 1
            out_name = self._render_output_filename(p, settings, idx)
            dest = out_path / out_name
            exists = dest.exists()
            if exists and settings["skip_existing"]:
                will_skip += 1
            plan_items.append({
                "photo_id": p["id"],
                "source_filename": p["filename"],
                "is_raw": bool(p["is_raw"]),
                "output_filename": out_name,
                "already_exists": exists,
            })

        return {
            "conversion_type": "direct_libraw",
            "distinction_note": (
                "Direct RAW-to-JPEG conversion via LibRaw (neutral camera white balance). "
                "For Lightroom Develop edits, export from Adobe Lightroom Classic."
            ),
            "output_dir": str(out_path),
            "settings": settings,
            "total_eligible": len(plan_items),
            "raw_count": raw_count,
            "will_skip_existing": will_skip,
            "sample_items": plan_items[:20],
        }

    def start_conversion_job(
        self,
        output_dir: str,
        preset_id: str = "client_delivery",
        photo_ids: list[int] | None = None,
        scope: str = "picked",
        overrides: dict[str, Any] | None = None,
        run_async: bool = True,
    ) -> dict[str, Any]:
        settings = self._merge_settings(preset_id, overrides or {})
        out_path = Path(output_dir).expanduser().resolve()
        out_path.mkdir(parents=True, exist_ok=True)
        assert_not_symlink(out_path)

        photos = self._resolve_target_photos(photo_ids=photo_ids, scope=scope)
        eligible = [p for p in photos if Path(p["original_path"]).suffix.lower() in CONVERTIBLE_EXTENSIONS]

        job_id = f"conv_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO conversion_jobs (
                    id, preset, output_dir, total_files, status, settings_json, started_at
                ) VALUES (?, ?, ?, ?, 'running', ?, ?)
                """,
                (job_id, settings["id"], str(out_path), len(eligible), json.dumps(settings), now),
            )

        if run_async:
            threading.Thread(
                target=self._execute_job,
                args=(job_id, out_path, eligible, settings),
                daemon=True,
                name=f"fv-conv-{job_id[-6:]}",
            ).start()
            return self.get_job(job_id) or {"id": job_id, "status": "running"}

        self._execute_job(job_id, out_path, eligible, settings)
        return self.get_job(job_id) or {"id": job_id, "status": "completed"}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM conversion_jobs WHERE id = ?", (job_id,))
        if not row:
            return None
        row["settings"] = json.loads(row.get("settings_json") or "{}")
        row["results"] = json.loads(row.get("results_json") or "[]")
        return row

    def list_jobs(self, limit: int = 15) -> list[dict[str, Any]]:
        rows = self.db.query_all("SELECT * FROM conversion_jobs ORDER BY started_at DESC LIMIT ?", (limit,))
        for r in rows:
            r["settings"] = json.loads(r.get("settings_json") or "{}")
        return rows

    def _decode_to_pil(self, src: Path, color_space: str) -> tuple[Image.Image, bytes | None]:
        """Decode RAW via LibRaw full-res demosaic, or standard image via Pillow."""
        ext = src.suffix.lower()
        if ext in RAW_EXTENSIONS:
            if not HAS_LIBRAW:
                raise RuntimeError("LibRaw (rawpy) is not installed in this environment.")
            cs_enum = rawpy.ColorSpace.Adobe if color_space == "AdobeRGB" else rawpy.ColorSpace.sRGB
            with rawpy.imread(str(src)) as raw:
                rgb = raw.postprocess(
                    use_camera_wb=True,
                    output_color=cs_enum,
                    no_auto_bright=False,
                    output_bps=8,
                )
            img = Image.fromarray(rgb, mode="RGB")
            return img, None

        with Image.open(src) as im:
            exif_bytes = im.info.get("exif")
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            return im.copy(), exif_bytes

    def _resize_image(self, img: Image.Image, mode: str, target_px: int) -> Image.Image:
        if mode == "original" or target_px <= 0:
            return img
        w, h = img.size
        if mode == "long_edge":
            long_side = max(w, h)
            if long_side <= target_px:
                return img
            scale = target_px / float(long_side)
        else:  # short_edge
            short_side = min(w, h)
            if short_side <= target_px:
                return img
            scale = target_px / float(short_side)
        new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
        return img.resize(new_size, Image.Resampling.LANCZOS)

    def _execute_job(
        self,
        job_id: str,
        out_dir: Path,
        photos: list[dict[str, Any]],
        settings: dict[str, Any],
    ) -> None:
        completed = 0
        skipped = 0
        failed = 0
        results: list[dict[str, Any]] = []

        try:
            # Rough disk-space preflight (assume ~4MB per output JPEG)
            check_sufficient_disk_space(out_dir, max(1, len(photos)) * 4 * 1024 * 1024)

            for idx, p in enumerate(photos, start=1):
                src = Path(p["original_path"])
                out_name = self._render_output_filename(p, settings, idx)
                dest = out_dir / out_name

                if dest.exists() and settings["skip_existing"]:
                    skipped += 1
                    results.append({"photo_id": p["id"], "output_path": str(dest), "status": "skipped"})
                    self._update_job(job_id, completed_files=completed, skipped_files=skipped, failed_files=failed)
                    continue

                try:
                    if not src.exists():
                        raise FileNotFoundError(f"Source file missing: {src}")
                    assert_not_symlink(src)
                    img, exif_bytes = self._decode_to_pil(src, settings["color_space"])
                    img = self._resize_image(img, settings["resize_mode"], settings["resize_px"])

                    save_kwargs: dict[str, Any] = {
                        "format": "JPEG",
                        "quality": settings["quality"],
                        "optimize": True,
                        "subsampling": 0 if settings["quality"] >= 92 else 2,
                    }
                    if settings["preserve_metadata"] and exif_bytes:
                        save_kwargs["exif"] = exif_bytes

                    img.save(dest, **save_kwargs)
                    completed += 1
                    results.append({
                        "photo_id": p["id"],
                        "output_path": str(dest),
                        "width": img.width,
                        "height": img.height,
                        "size_bytes": dest.stat().st_size,
                        "conversion_type": "direct_libraw" if src.suffix.lower() in RAW_EXTENSIONS else "pillow_jpeg",
                        "status": "converted",
                    })
                    # Advance photo lifecycle_stage to 'edited' (unless already 'uploaded')
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE photos
                            SET lifecycle_stage = CASE WHEN lifecycle_stage = 'uploaded' THEN 'uploaded' ELSE 'edited' END,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (utc_now_iso(), p["id"]),
                        )
                except Exception as exc:
                    failed += 1
                    results.append({"photo_id": p["id"], "source": str(src), "status": "failed", "error": str(exc)})

                self._update_job(job_id, completed_files=completed, skipped_files=skipped, failed_files=failed)

            self._update_job(
                job_id,
                completed_files=completed,
                skipped_files=skipped,
                failed_files=failed,
                status="completed",
                results_json=json.dumps(results),
                completed_at=utc_now_iso(),
            )
        except Exception as exc:
            self._update_job(
                job_id,
                status="failed",
                error_message=str(exc),
                results_json=json.dumps(results),
                completed_at=utc_now_iso(),
            )

    def _update_job(self, job_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE conversion_jobs SET {cols} WHERE id = ?", vals)
