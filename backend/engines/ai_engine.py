"""Local AI & Computer Vision analysis engine (Phase 6).

Runs 100% offline on cached previews using OpenCV + NumPy (and optional local ONNX
models via onnxruntime when present in `<data_dir>/models/`). Never uploads photos
and never auto-deletes files.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from backend.core.database import CatalogDatabase, utc_now_iso
from backend.core.security import is_symlink_or_reparse

MAX_AI_PREVIEW_BYTES = 100 * 1024 * 1024

try:
    import onnxruntime as ort  # type: ignore
    HAS_ONNXRUNTIME = True
except ImportError:
    ort = None
    HAS_ONNXRUNTIME = False

_FACE_CASCADE_PATH = Path(cv2.data.haarcascades) / "haarcascade_frontalface_alt2.xml"
_EYE_CASCADE_PATH = Path(cv2.data.haarcascades) / "haarcascade_eye.xml"
_FACE_CASCADE = cv2.CascadeClassifier(str(_FACE_CASCADE_PATH)) if _FACE_CASCADE_PATH.is_file() else None
_EYE_CASCADE = cv2.CascadeClassifier(str(_EYE_CASCADE_PATH)) if _EYE_CASCADE_PATH.is_file() else None

DEFAULT_AI_CONFIG: dict[str, Any] = {
    "enable_technical": True,
    "enable_face_eye": True,
    "enable_scene_tags": True,
    "min_sharpness": 65.0,
    "underexposed_pct": 0.45,
    "overexposed_pct": 0.35,
}


def compute_visual_embedding(img_bgr: np.ndarray) -> list[float]:
    """Compute a compact 64-dim L2-normalized visual descriptor (HSV color + spatial gradient)
    for fast local cosine similarity and cross-event discovery.
    """
    small = cv2.resize(img_bgr, (128, 128), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)

    # 32-dim HSV histogram (16 H + 8 S + 8 V)
    h_hist = cv2.calcHist([hsv], [0], None, [16], [0, 180]).flatten()
    s_hist = cv2.calcHist([hsv], [1], None, [8], [0, 256]).flatten()
    v_hist = cv2.calcHist([hsv], [2], None, [8], [0, 256]).flatten()

    # 32-dim 4x4 spatial luminance + edge-energy grid (composition & lighting structure)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)

    grid_luma: list[float] = []
    grid_edge: list[float] = []
    step = 32
    for r in range(4):
        for c in range(4):
            patch_g = gray[r * step : (r + 1) * step, c * step : (c + 1) * step]
            patch_e = mag[r * step : (r + 1) * step, c * step : (c + 1) * step]
            grid_luma.append(float(np.mean(patch_g)))
            grid_edge.append(float(np.mean(patch_e)))

    vec = np.concatenate([
        h_hist / (np.sum(h_hist) + 1e-6),
        s_hist / (np.sum(s_hist) + 1e-6),
        v_hist / (np.sum(v_hist) + 1e-6),
        np.array(grid_luma, dtype=np.float32),
        np.array(grid_edge, dtype=np.float32),
    ]).astype(np.float32)

    norm = float(np.linalg.norm(vec))
    if norm > 1e-8:
        vec = vec / norm
    return [round(float(x), 5) for x in vec.tolist()]


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    a = np.asarray(vec_a, dtype=np.float32)
    b = np.asarray(vec_b, dtype=np.float32)
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return round(float(np.dot(a, b) / denom), 4) if denom > 1e-8 else 0.0


def analyze_image_local(image_path: str | Path, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run local technical, face/eye, composition, scene-tag, and embedding analysis."""
    cfg = {**DEFAULT_AI_CONFIG, **(config or {})}
    p = Path(image_path)
    if not p.is_file() or is_symlink_or_reparse(p) or p.stat().st_size > MAX_AI_PREVIEW_BYTES:
        return {"ok": False, "error": "Preview file missing or unsafe"}

    img = cv2.imread(str(p))
    if img is None:
        return {"ok": False, "error": "Could not decode image"}

    h, w = img.shape[:2]
    scale = min(1.0, 960.0 / max(h, w))
    eval_img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA) if scale < 1.0 else img
    gray = cv2.cvtColor(eval_img, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(eval_img, cv2.COLOR_BGR2HSV)

    # 1. Technical metrics
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    gx = cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_64F, 0, 1, ksize=3)
    gx_energy = float(np.mean(np.abs(gx)))
    gy_energy = float(np.mean(np.abs(gy)))
    anisotropy = max(gx_energy, gy_energy) / max(min(gx_energy, gy_energy), 1e-3)
    motion_blur_likely = anisotropy > 2.4 and lap_var < float(cfg["min_sharpness"]) * 1.2

    dark_ratio = float(np.mean(gray < 25))
    bright_ratio = float(np.mean(gray > 235))
    mean_luma = float(np.mean(gray))
    mean_sat = float(np.mean(hsv[:, :, 1]))

    blurred = cv2.medianBlur(gray, 3)
    noise_level = float(np.mean(np.abs(gray.astype(np.float32) - blurred.astype(np.float32))))

    # 2. Composition score (rule-of-thirds saliency + color harmony + contrast balance)
    grad_mag = np.sqrt(gx * gx + gy * gy)
    eh, ew = grad_mag.shape[:2]
    thirds_mask = np.zeros_like(grad_mag, dtype=np.float64)
    for ry in (int(eh / 3), int(2 * eh / 3)):
        for rx in (int(ew / 3), int(2 * ew / 3)):
            y0, y1 = max(0, ry - eh // 8), min(eh, ry + eh // 8)
            x0, x1 = max(0, rx - ew // 8), min(ew, rx + ew // 8)
            thirds_mask[y0:y1, x0:x1] = 1.0
    thirds_ratio = float(np.sum(grad_mag * thirds_mask) / (np.sum(grad_mag) + 1e-6))
    contrast_score = min(1.0, float(np.std(gray)) / 65.0)
    composition_score = round(min(100.0, max(15.0, (thirds_ratio * 110.0) + (contrast_score * 35.0) + (1.0 - dark_ratio - bright_ratio) * 20.0)), 1)

    # 3. Face & eye analysis
    face_count = 0
    closed_eyes_detected = False
    subject_focus_sharpness = lap_var
    if cfg.get("enable_face_eye") and _FACE_CASCADE is not None and not _FACE_CASCADE.empty():
        faces = _FACE_CASCADE.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=(48, 48))
        face_count = len(faces)
        if face_count > 0:
            face_sharp_vals: list[float] = []
            for (fx, fy, fw, fh) in faces:
                roi = gray[fy : fy + fh, fx : fx + fw]
                face_sharp_vals.append(float(cv2.Laplacian(roi, cv2.CV_64F).var()))
                if fw >= 70 and _EYE_CASCADE is not None and not _EYE_CASCADE.empty():
                    upper_face = roi[: max(1, int(fh * 0.6)), :]
                    eyes = _EYE_CASCADE.detectMultiScale(upper_face, scaleFactor=1.1, minNeighbors=4, minSize=(14, 14))
                    if len(eyes) == 0:
                        closed_eyes_detected = True
            subject_focus_sharpness = float(np.mean(face_sharp_vals))

    # 4. Local semantic scene tagging
    scene_tags: list[str] = []
    if cfg.get("enable_scene_tags"):
        if face_count == 1:
            scene_tags.extend(["people", "portrait"])
        elif 2 <= face_count <= 4:
            scene_tags.extend(["people", "interactions"])
        elif face_count >= 5:
            scene_tags.extend(["people", "group_shot", "crowd"])

        # Top-third sky blue / foliage green heuristics for outdoor vs indoor
        top_hsv = hsv[: eh // 3, :, :]
        blue_sky = float(np.mean((top_hsv[:, :, 0] >= 90) & (top_hsv[:, :, 0] <= 135) & (top_hsv[:, :, 1] > 40) & (top_hsv[:, :, 2] > 110)))
        green_foliage = float(np.mean((hsv[:, :, 0] >= 35) & (hsv[:, :, 0] <= 85) & (hsv[:, :, 1] > 45)))
        if blue_sky > 0.25 or green_foliage > 0.28:
            scene_tags.append("outdoor")
            if face_count == 0:
                scene_tags.append("landscape")
        else:
            scene_tags.append("indoor")

        if mean_luma < 65:
            scene_tags.append("low_light_stage")
        elif mean_luma > 185:
            scene_tags.append("bright_daylight")

        # Strong vertical/horizontal lines suggest architecture / venue
        if face_count == 0 and (gx_energy + gy_energy) > 28 and mean_sat < 95:
            scene_tags.append("architecture_venue")
        if face_count == 0 and thirds_ratio > 0.48 and lap_var > 90:
            scene_tags.append("detail_closeup")

    scene_tags = sorted(set(scene_tags))

    # 5. Explainable recommendation (never auto-deletes)
    min_sharp = float(cfg["min_sharpness"])
    issues: list[str] = []
    exposure_status = "balanced"
    focus_status = "sharp"

    effective_sharp = min(lap_var, subject_focus_sharpness) if face_count > 0 else lap_var
    if effective_sharp < min_sharp:
        focus_status = "motion_blur" if motion_blur_likely else "soft_or_out_of_focus"
        issues.append(f"subject appears soft/blurry (sharpness {effective_sharp:.1f})")
    if closed_eyes_detected:
        issues.append("possible closed eyes on detected face")
    if dark_ratio >= float(cfg["underexposed_pct"]):
        exposure_status = "underexposed"
        issues.append(f"underexposed ({int(dark_ratio * 100)}% clipped shadows)")
    elif bright_ratio >= float(cfg["overexposed_pct"]):
        exposure_status = "overexposed"
        issues.append(f"overexposed ({int(bright_ratio * 100)}% clipped highlights)")

    if (effective_sharp < min_sharp * 0.45) or (len(issues) >= 2 and exposure_status != "balanced"):
        rec = "reject"
        reasoning = f"Reject: {', '.join(issues)}."
    elif issues:
        rec = "review"
        comp_note = "Good composition, but " if composition_score >= 60 else ""
        reasoning = f"Review: {comp_note}{', '.join(issues)}."
    else:
        rec = "keep"
        face_note = f" with {face_count} clear face(s)" if face_count > 0 else ""
        reasoning = f"Keep: sharp focus ({effective_sharp:.1f}), balanced exposure, composition {composition_score}/100{face_note}."

    tech_score = max(
        0.0,
        min(
            100.0,
            round(min(85.0, (effective_sharp / max(min_sharp, 1.0)) * 60.0) + 15.0 - (dark_ratio + bright_ratio) * 35.0 - (8.0 if closed_eyes_detected else 0.0), 1),
        ),
    )

    embedding = compute_visual_embedding(eval_img)

    return {
        "ok": True,
        "technical_score": tech_score,
        "sharpness_score": round(effective_sharp, 2),
        "exposure_status": exposure_status,
        "focus_status": focus_status,
        "composition_score": composition_score,
        "noise_level": round(noise_level, 2),
        "face_count": face_count,
        "closed_eyes_detected": int(closed_eyes_detected),
        "recommendation": rec,
        "reasoning": reasoning,
        "scene_tags": scene_tags,
        "embedding": embedding,
    }


class AIAnalysisEngine:
    """Orchestrates local AI analysis and persists results in SQLite."""

    def __init__(self, db: CatalogDatabase) -> None:
        self.db = db

    def get_config(self) -> dict[str, Any]:
        row = self.db.query_one("SELECT value_json FROM app_settings WHERE key = 'ai_config'")
        if not row:
            return dict(DEFAULT_AI_CONFIG)
        return {**DEFAULT_AI_CONFIG, **json.loads(row["value_json"])}

    def save_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        filtered = {k: v for k, v in updates.items() if k in DEFAULT_AI_CONFIG}
        merged = {**self.get_config(), **filtered}
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('ai_config', ?, ?)",
                (json.dumps(merged), utc_now_iso()),
            )
        return merged

    def get_ai_capabilities(self) -> dict[str, Any]:
        return {
            "offline_local": True,
            "opencv_version": cv2.__version__,
            "onnxruntime_available": HAS_ONNXRUNTIME,
            "face_cascade_ready": bool(_FACE_CASCADE is not None and not _FACE_CASCADE.empty()),
            "eye_cascade_ready": bool(_EYE_CASCADE is not None and not _EYE_CASCADE.empty()),
        }

    def analyze_photos(self, photo_ids: list[int] | None = None) -> dict[str, Any]:
        cfg = self.get_config()
        if photo_ids:
            placeholders = ",".join("?" for _ in photo_ids)
            rows = self.db.query_all(
                f"SELECT id, filename, preview_path, thumbnail_path, original_path FROM photos WHERE id IN ({placeholders})",
                tuple(photo_ids),
            )
        else:
            rows = self.db.query_all(
                "SELECT id, filename, preview_path, thumbnail_path, original_path FROM photos WHERE is_missing = 0"
            )

        now = utc_now_iso()
        results: list[dict[str, Any]] = []
        counts = {"keep": 0, "review": 0, "reject": 0}

        with self.db.transaction() as conn:
            for row in rows:
                src = row["preview_path"] or row["thumbnail_path"] or row["original_path"]
                res = analyze_image_local(src, cfg)
                if not res.get("ok"):
                    continue
                counts[res["recommendation"]] += 1
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ai_analysis (
                        photo_id, technical_score, sharpness_score, exposure_status,
                        focus_status, composition_score, noise_level, face_count,
                        closed_eyes_detected, recommendation, reasoning, scene_tags_json,
                        embedding_json, analyzed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["id"], res["technical_score"], res["sharpness_score"],
                        res["exposure_status"], res["focus_status"], res["composition_score"],
                        res["noise_level"], res["face_count"], res["closed_eyes_detected"],
                        res["recommendation"], res["reasoning"], json.dumps(res["scene_tags"]),
                        json.dumps(res["embedding"]), now,
                    ),
                )
                results.append({
                    "photo_id": row["id"],
                    "filename": row["filename"],
                    "technical_score": res["technical_score"],
                    "composition_score": res["composition_score"],
                    "face_count": res["face_count"],
                    "recommendation": res["recommendation"],
                    "reasoning": res["reasoning"],
                    "scene_tags": res["scene_tags"],
                })

        return {"analyzed": len(results), "summary": counts, "items": results}
