"""Curation engine (Phases 1–3): flags, ratings, color labels, batch ops,
customizable shortcuts/meanings, OpenCV technical screening, and similarity/burst grouping.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from backend.core.database import CatalogDatabase, utc_now_iso
from backend.core.native_dialogs import send_to_windows_recycle_bin
from backend.core.security import is_symlink_or_reparse

MAX_CV_PREVIEW_BYTES = 100 * 1024 * 1024
from backend.engines.thumbnail_engine import hamming_distance_hex

VALID_FLAGS = frozenset({"pick", "reject", "unflagged"})
VALID_COLORS = frozenset({"red", "yellow", "green", "blue", "purple", None})

DEFAULT_CURATION_SETTINGS: dict[str, Any] = {
    "shortcuts": {
        "pick": "p",
        "reject": "x",
        "unflag": "u",
        "loupe": " ",
        "compare": "c",
        "delete": "Delete",
        "next": "ArrowRight",
        "prev": "ArrowLeft",
        "metadata_overlay": "i",
    },
    "star_definitions": {
        "1": "Technically acceptable",
        "2": "Usable",
        "3": "Good photograph",
        "4": "Excellent photograph",
        "5": "Portfolio-worthy",
    },
    "color_meanings": {
        "red": "Needs attention / Retouch",
        "yellow": "Review / Second pass",
        "green": "Approved / Client ready",
        "blue": "Social / Press",
        "purple": "Portfolio candidate",
    },
    "technical_thresholds": {
        "min_sharpness": 65.0,
        "underexposed_pct": 0.45,
        "overexposed_pct": 0.35,
    },
}


def compute_technical_metrics(image_path: str | Path) -> dict[str, Any]:
    """Compute objective sharpness, exposure, and contrast metrics via OpenCV."""
    p = Path(image_path)
    if not p.is_file() or is_symlink_or_reparse(p) or p.stat().st_size > MAX_CV_PREVIEW_BYTES:
        return {"ok": False, "error": "Preview file missing or unsafe"}

    img = cv2.imread(str(p))
    if img is None:
        return {"ok": False, "error": "Failed to read image"}

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    # Resize consistently for comparable sharpness metrics across resolutions
    h, w = gray.shape[:2]
    scale = min(1.0, 900.0 / max(h, w))
    if scale < 1.0:
        gray_eval = cv2.resize(gray, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    else:
        gray_eval = gray

    lap_var = float(cv2.Laplacian(gray_eval, cv2.CV_64F).var())
    gx = cv2.Sobel(gray_eval, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray_eval, cv2.CV_64F, 0, 1, ksize=3)
    tenengrad = float(np.mean(gx * gx + gy * gy))

    mean_luma = float(np.mean(gray_eval))
    contrast_std = float(np.std(gray_eval))
    dark_ratio = float(np.mean(gray_eval < 25))
    bright_ratio = float(np.mean(gray_eval > 235))

    # High-frequency noise proxy via median blur residual
    blurred = cv2.medianBlur(gray_eval, 3)
    noise_est = float(np.mean(np.abs(gray_eval.astype(np.float32) - blurred.astype(np.float32))))

    return {
        "ok": True,
        "sharpness_score": round(lap_var, 2),
        "focus_tenengrad": round(tenengrad, 2),
        "mean_brightness": round(mean_luma, 1),
        "contrast": round(contrast_std, 1),
        "dark_clip_ratio": round(dark_ratio, 3),
        "bright_clip_ratio": round(bright_ratio, 3),
        "noise_level": round(noise_est, 2),
    }


def _parse_iso_ts(ts: str | None) -> float | None:
    if not ts:
        return None
    cleaned = ts.strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y:%m:%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(cleaned[:19], fmt[:17] if "%z" not in fmt else fmt).timestamp()
        except Exception:
            continue
    try:
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return None


class CurationEngine:
    """Manages persistent curation metadata, multi-pass culling, and duplicate/burst grouping."""

    def __init__(self, db: CatalogDatabase) -> None:
        self.db = db

    def get_settings(self) -> dict[str, Any]:
        row = self.db.query_one("SELECT value_json FROM app_settings WHERE key = 'curation_settings'")
        if not row:
            return json.loads(json.dumps(DEFAULT_CURATION_SETTINGS))
        stored = json.loads(row["value_json"])
        merged = json.loads(json.dumps(DEFAULT_CURATION_SETTINGS))
        for k, v in stored.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k].update(v)
            else:
                merged[k] = v
        return merged

    def save_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        current = self.get_settings()
        for k, v in updates.items():
            if k not in DEFAULT_CURATION_SETTINGS:
                continue
            if isinstance(v, dict) and isinstance(current.get(k), dict):
                allowed_sub = DEFAULT_CURATION_SETTINGS[k]
                current[k].update({sk: sv for sk, sv in v.items() if sk in allowed_sub})
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('curation_settings', ?, ?)",
                (json.dumps(current), now),
            )
        return current

    def update_photo_curation(
        self,
        photo_id: int,
        flag: str | None = None,
        rating: int | None = None,
        color_label: str | None = "__unset__",
    ) -> dict[str, Any] | None:
        results = self.batch_update_curation([photo_id], flag=flag, rating=rating, color_label=color_label)
        return results[0] if results else None

    def batch_update_curation(
        self,
        photo_ids: list[int],
        flag: str | None = None,
        rating: int | None = None,
        color_label: str | None = "__unset__",
    ) -> list[dict[str, Any]]:
        if not photo_ids:
            return []
        updates: list[str] = []
        params: list[Any] = []

        if flag is not None:
            if flag not in VALID_FLAGS:
                raise ValueError(f"Invalid flag: {flag}")
            updates.append("flag = ?")
            params.append(flag)

        if rating is not None:
            if not (0 <= int(rating) <= 5):
                raise ValueError("Rating must be between 0 and 5")
            updates.append("rating = ?")
            params.append(int(rating))

        if color_label != "__unset__":
            if color_label == "":
                color_label = None
            if color_label not in VALID_COLORS:
                raise ValueError(f"Invalid color_label: {color_label}")
            updates.append("color_label = ?")
            params.append(color_label)

        placeholders = ",".join("?" for _ in photo_ids)
        if updates:
            updates.append("updated_at = ?")
            params.append(utc_now_iso())
            with self.db.transaction() as conn:
                conn.execute(
                    f"UPDATE photos SET {', '.join(updates)} WHERE id IN ({placeholders})",
                    tuple(params + list(photo_ids)),
                )

        return self.db.query_all(
            f"SELECT * FROM photos WHERE id IN ({placeholders}) ORDER BY id",
            tuple(photo_ids),
        )

    def remove_photos_safe(
        self,
        photo_ids: list[int],
        mode: str = "catalog_only",
        quarantine_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Safe removal: never silently deletes originals.

        - 'catalog_only': removes records from SQLite catalog; original files stay untouched.
        - 'quarantine': moves original files to local FrameVault quarantine folder (recoverable) & removes from catalog.
        """
        if not photo_ids:
            return {"removed": 0, "mode": mode}
        if mode == "remove_from_catalog":
            mode = "catalog_only"
        if mode not in ("catalog_only", "quarantine", "recycle_bin"):
            raise ValueError("mode must be 'catalog_only', 'quarantine', or 'recycle_bin'")

        placeholders = ",".join("?" for _ in photo_ids)
        rows = self.db.query_all(
            f"SELECT id, original_path, filename FROM photos WHERE id IN ({placeholders})",
            tuple(photo_ids),
        )
        moved_files: list[dict[str, str]] = []
        if mode == "recycle_bin":
            for r in rows:
                src = Path(r["original_path"])
                if src.is_file():
                    recycled = send_to_windows_recycle_bin(src)
                    if recycled:
                        moved_files.append({"from": str(src), "to": "Windows Recycle Bin"})
                    elif quarantine_dir is not None:
                        quarantine_dir.mkdir(parents=True, exist_ok=True)
                        dst = quarantine_dir / src.name
                        idx = 1
                        while dst.exists():
                            dst = quarantine_dir / f"{src.stem}_{idx}{src.suffix}"
                            idx += 1
                        shutil.move(str(src), str(dst))
                        moved_files.append({"from": str(src), "to": str(dst)})
        elif mode == "quarantine":
            if quarantine_dir is None:
                raise ValueError("quarantine_dir is required for quarantine mode")
            quarantine_dir.mkdir(parents=True, exist_ok=True)
            for r in rows:
                src = Path(r["original_path"])
                if src.is_file():
                    dst = quarantine_dir / src.name
                    idx = 1
                    while dst.exists():
                        dst = quarantine_dir / f"{src.stem}_{idx}{src.suffix}"
                        idx += 1
                    shutil.move(str(src), str(dst))
                    moved_files.append({"from": str(src), "to": str(dst)})

        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(f"DELETE FROM photos WHERE id IN ({placeholders})", tuple(photo_ids))
            conn.execute(
                """
                INSERT INTO operation_logs (operation_type, source_path, destination_path, status, details_json, created_at)
                VALUES (?, NULL, ?, 'completed', ?, ?)
                """,
                (
                    f"remove_{mode}",
                    str(quarantine_dir) if quarantine_dir else None,
                    json.dumps({"photo_ids": photo_ids, "moved_files": moved_files}),
                    now,
                ),
            )
        return {"removed": len(rows), "mode": mode, "moved_files": moved_files}

    def analyze_compare_set(self, photo_ids: list[int]) -> list[dict[str, Any]]:
        """Return photo details + live OpenCV sharpness/exposure metrics for Compare View (2–4 photos)."""
        if not photo_ids:
            return []
        placeholders = ",".join("?" for _ in photo_ids)
        rows = self.db.query_all(
            f"""
            SELECT p.*, m.camera_make, m.camera_model, m.lens_model, m.aperture,
                   m.shutter_speed, m.iso, m.focal_length, m.captured_at
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            WHERE p.id IN ({placeholders})
            """,
            tuple(photo_ids),
        )
        by_id = {r["id"]: r for r in rows}
        ordered = [by_id[pid] for pid in photo_ids if pid in by_id]
        for item in ordered:
            src = item.get("preview_path") or item.get("thumbnail_path") or item.get("original_path")
            item["metrics"] = compute_technical_metrics(src) if src else {"ok": False}

        # Mark sharpest frame among compared photos
        valid_sharp = [
            (i, x["metrics"].get("sharpness_score", -1.0))
            for i, x in enumerate(ordered)
            if x["metrics"].get("ok")
        ]
        if valid_sharp:
            best_idx = max(valid_sharp, key=lambda pair: pair[1])[0]
            for i, x in enumerate(ordered):
                x["is_sharpest_in_group"] = i == best_idx
        return ordered

    def run_pass1_technical_screen(self, photo_ids: list[int] | None = None) -> dict[str, Any]:
        """Pass 1 guided culling: evaluate technical sharpness & exposure on previews,
        storing explainable assessments in ai_analysis without auto-deleting anything.
        """
        settings = self.get_settings()["technical_thresholds"]
        min_sharp = float(settings["min_sharpness"])
        under_pct = float(settings["underexposed_pct"])
        over_pct = float(settings["overexposed_pct"])

        if photo_ids:
            placeholders = ",".join("?" for _ in photo_ids)
            rows = self.db.query_all(
                f"SELECT id, filename, preview_path, thumbnail_path FROM photos WHERE id IN ({placeholders})",
                tuple(photo_ids),
            )
        else:
            rows = self.db.query_all("SELECT id, filename, preview_path, thumbnail_path FROM photos WHERE is_missing = 0")

        flagged_defects: list[dict[str, Any]] = []
        analyzed = 0
        now = utc_now_iso()

        with self.db.transaction() as conn:
            for row in rows:
                src = row["preview_path"] or row["thumbnail_path"]
                if not src:
                    continue
                metrics = compute_technical_metrics(src)
                if not metrics.get("ok"):
                    continue
                analyzed += 1
                sharp = metrics["sharpness_score"]
                dark = metrics["dark_clip_ratio"]
                bright = metrics["bright_clip_ratio"]

                issues: list[str] = []
                exposure_status = "balanced"
                focus_status = "sharp"

                if sharp < min_sharp:
                    focus_status = "soft_or_blurry"
                    issues.append(f"low sharpness ({sharp:.1f} < {min_sharp:.0f})")
                if dark >= under_pct:
                    exposure_status = "underexposed"
                    issues.append(f"heavy shadow clipping ({int(dark * 100)}%)")
                elif bright >= over_pct:
                    exposure_status = "overexposed"
                    issues.append(f"heavy highlight clipping ({int(bright * 100)}%)")

                if len(issues) >= 2 or sharp < min_sharp * 0.45:
                    rec = "reject"
                    reason = f"Reject candidate: {', '.join(issues)}."
                elif issues:
                    rec = "review"
                    reason = f"Review: {', '.join(issues)}."
                else:
                    rec = "keep"
                    reason = f"Keep: sharp ({sharp:.1f}) with balanced exposure."

                tech_score = max(0.0, min(100.0, round(min(100.0, sharp / max(min_sharp, 1.0) * 65.0) - (dark + bright) * 30.0, 1)))

                conn.execute(
                    """
                    INSERT OR REPLACE INTO ai_analysis (
                        photo_id, technical_score, sharpness_score, exposure_status,
                        focus_status, noise_level, recommendation, reasoning, analyzed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["id"], tech_score, sharp, exposure_status,
                        focus_status, metrics["noise_level"], rec, reason, now,
                    ),
                )
                if rec in ("reject", "review"):
                    flagged_defects.append({
                        "photo_id": row["id"],
                        "filename": row["filename"],
                        "recommendation": rec,
                        "reasoning": reason,
                        "sharpness_score": sharp,
                        "exposure_status": exposure_status,
                    })

        return {
            "analyzed": analyzed,
            "defect_candidates": len(flagged_defects),
            "items": flagged_defects,
        }

    def find_exact_duplicates(self) -> list[dict[str, Any]]:
        """Return groups of photos sharing identical SHA-256 content hashes."""
        dup_hashes = self.db.query_all(
            """
            SELECT sha256, COUNT(*) AS cnt
            FROM photos
            WHERE sha256 IS NOT NULL
            GROUP BY sha256
            HAVING cnt > 1
            """
        )
        groups: list[dict[str, Any]] = []
        for row in dup_hashes:
            members = self.db.query_all(
                "SELECT id, filename, original_path, file_size, is_raw, flag, rating FROM photos WHERE sha256 = ? ORDER BY id",
                (row["sha256"],),
            )
            groups.append({"sha256": row["sha256"], "count": row["cnt"], "photos": members})
        return groups

    def find_near_duplicates(self, max_hamming_distance: int = 8) -> list[dict[str, Any]]:
        """Cluster visually similar photos using 64-bit dHash Hamming distance."""
        rows = self.db.query_all(
            "SELECT id, filename, original_path, dhash, sha256, is_raw, flag, rating FROM photos WHERE dhash IS NOT NULL ORDER BY id"
        )
        visited: set[int] = set()
        groups: list[dict[str, Any]] = []

        for i, base in enumerate(rows):
            if base["id"] in visited:
                continue
            cluster = [base]
            for other in rows[i + 1 :]:
                if other["id"] in visited:
                    continue
                dist = hamming_distance_hex(base["dhash"], other["dhash"])
                if dist <= max_hamming_distance:
                    cluster.append({**other, "hamming_distance": dist})
                    visited.add(other["id"])
            if len(cluster) > 1:
                visited.add(base["id"])
                groups.append({"anchor_id": base["id"], "count": len(cluster), "photos": cluster})
        return groups

    def find_burst_sequences(self, max_gap_seconds: float = 3.0) -> list[dict[str, Any]]:
        """Detect rapid burst sequences taken within max_gap_seconds of each other."""
        rows = self.db.query_all(
            """
            SELECT p.id, p.filename, p.flag, p.rating, p.is_raw, m.captured_at, m.camera_model
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            WHERE m.captured_at IS NOT NULL
            ORDER BY m.captured_at ASC, p.id ASC
            """
        )
        timed = [(r, _parse_iso_ts(r["captured_at"])) for r in rows]
        timed = [(r, ts) for r, ts in timed if ts is not None]

        bursts: list[dict[str, Any]] = []
        current: list[tuple[dict[str, Any], float]] = []
        for item in timed:
            if not current:
                current = [item]
            elif item[1] - current[-1][1] <= max_gap_seconds:
                current.append(item)
            else:
                if len(current) >= 2:
                    bursts.append({
                        "start_time": current[0][0]["captured_at"],
                        "end_time": current[-1][0]["captured_at"],
                        "count": len(current),
                        "photos": [x[0] for x in current],
                    })
                current = [item]
        if len(current) >= 2:
            bursts.append({
                "start_time": current[0][0]["captured_at"],
                "end_time": current[-1][0]["captured_at"],
                "count": len(current),
                "photos": [x[0] for x in current],
            })
        return bursts

    def get_multipass_summary(self) -> dict[str, Any]:
        """Return progress metrics across the 4 guided culling passes."""
        stats = self.db.query_one(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN flag = 'reject' THEN 1 ELSE 0 END) AS rejected,
                SUM(CASE WHEN flag = 'pick' THEN 1 ELSE 0 END) AS picks,
                SUM(CASE WHEN rating >= 3 THEN 1 ELSE 0 END) AS rated_3plus,
                SUM(CASE WHEN rating >= 4 THEN 1 ELSE 0 END) AS rated_4plus,
                SUM(CASE WHEN rating = 5 THEN 1 ELSE 0 END) AS rated_5
            FROM photos
            """
        ) or {}
        ai_row = self.db.query_one(
            """
            SELECT
                COUNT(*) AS screened,
                SUM(CASE WHEN recommendation = 'reject' THEN 1 ELSE 0 END) AS tech_rejects,
                SUM(CASE WHEN recommendation = 'review' THEN 1 ELSE 0 END) AS tech_reviews
            FROM ai_analysis
            """
        ) or {}
        return {
            "pass1_technical": {
                "screened": ai_row.get("screened") or 0,
                "reject_candidates": ai_row.get("tech_rejects") or 0,
                "review_candidates": ai_row.get("tech_reviews") or 0,
                "already_rejected": stats.get("rejected") or 0,
            },
            "pass2_similarity": {
                "exact_duplicate_groups": len(self.find_exact_duplicates()),
                "near_duplicate_groups": len(self.find_near_duplicates()),
                "burst_groups": len(self.find_burst_sequences()),
            },
            "pass3_artistic": {
                "picks": stats.get("picks") or 0,
                "rated_3plus": stats.get("rated_3plus") or 0,
            },
            "pass4_final": {
                "rated_4plus": stats.get("rated_4plus") or 0,
                "five_star": stats.get("rated_5") or 0,
                "total": stats.get("total") or 0,
            },
        }
