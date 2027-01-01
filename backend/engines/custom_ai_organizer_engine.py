"""Custom AI Folder Organizer Engine (FrameVault v4.1).

Key concept: Users freely design nested folder structures (with optional descriptions
explaining what kinds of photos belong in each folder); AI analyzes each photo's visual
content & EXIF metadata, matches it against the user's folder descriptions, presents an
editable preview with confidence + explanations, and upon approval creates the folders
on disk safely (COPY default, zero accidental overwriting, full rollback).
"""

from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from backend.core.database import CatalogDatabase, utc_now_iso
from backend.core.security import (
    assert_not_symlink,
    check_sufficient_disk_space,
    ensure_within_directory,
    validate_safe_folder_segment,
)
from backend.engines.ai_engine import AIAnalysisEngine


# Visual/semantic cue lexicon mapping user description keywords -> visual feature evaluators
SEMANTIC_CUES: list[tuple[str, set[str]]] = [
    ("portrait", {"portrait", "portraits", "headshot", "headshots", "closeup", "close-up", "face", "faces", "person", "subject", "solo", "bride", "groom", "speaker", "speakers", "presenter", "model", "potret", "wajah"}),
    ("group", {"group", "groups", "crowd", "audience", "guests", "team", "family", "friends", "participants", "people", "committee", "panitia", "peserta", "penonton", "keluarga", "bersama"}),
    ("stage_dark", {"stage", "concert", "keynote", "speech", "talk", "spotlight", "night", "evening", "afterparty", "party", "club", "dark", "moody", "drama", "dramatic", "panggung", "malam", "konser", "sambutan"}),
    ("outdoor_bright", {"outdoor", "outdoors", "daylight", "sun", "sunny", "sky", "nature", "park", "garden", "street", "golden", "sunset", "sunrise", "landscape", "scenic", "exterior", "luar", "alam", "pemandangan"}),
    ("venue_wide", {"venue", "room", "hall", "interior", "architecture", "building", "wide", "establishing", "setup", "empty", "decor", "decoration", "booth", "campus", "gedung", "ruangan", "dekorasi", "lokasi"}),
    ("detail_still", {"detail", "details", "macro", "ring", "rings", "bouquet", "flowers", "food", "drink", "product", "object", "still", "flatlay", "cake", "badge", "merch", "benda", "makanan", "produk"}),
    ("action_candid", {"candid", "action", "movement", "motion", "dance", "dancing", "laugh", "laughing", "smile", "moment", "moments", "sport", "sports", "running", "activity", "workshop", "kegiatan", "momen"}),
    ("early_prep", {"prep", "preparation", "pre-event", "before", "getting", "ready", "arrival", "registration", "morning", "opening", "persiapan", "registrasi", "pembukaan", "awal"}),
    ("late_closing", {"closing", "finale", "end", "ending", "award", "awards", "certificate", "farewell", "wrap", "penutupan", "akhir", "penghargaan"}),
    ("warm_tone", {"warm", "golden", "amber", "sunset", "cozy", "vintage", "hangat", "senja"}),
    ("cool_tone", {"cool", "blue", "cold", "neon", "modern", "clean", "biru", "dingin"}),
    ("monochrome", {"bw", "b&w", "black", "white", "monochrome", "grayscale", "hitam", "putih"}),
    ("vertical", {"vertical", "story", "stories", "reel", "reels", "instagram", "tall"}),
    ("horizontal", {"horizontal", "wide", "banner", "wallpaper", "cinema", "cinematic"}),
    ("best_sharp", {"best", "highlight", "highlights", "favorite", "favorites", "hero", "featured", "cover", "portfolio", "sharp", "utama", "terbaik"}),
]

STARTER_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "starter_event",
        "name": "Event Coverage Starter",
        "description": "Balanced nested structure for talks, workshops, and campus or corporate events.",
        "builtin": True,
        "tree": [
            {
                "id": "f_venue",
                "name": "01_Venue_and_Setup",
                "description": "Wide establishing shots of the venue, empty room, decorations, signage, and pre-event setup",
                "children": [],
            },
            {
                "id": "f_stage",
                "name": "02_Stage_and_Speakers",
                "description": "Speakers, presenters, keynote talks, stage spotlights, and close-up portraits on stage",
                "children": [
                    {
                        "id": "f_stage_close",
                        "name": "Speaker_Portraits",
                        "description": "Sharp close-up portraits of individual speakers and presenters",
                        "children": [],
                    },
                    {
                        "id": "f_stage_wide",
                        "name": "Stage_Wide",
                        "description": "Wide shots of the stage, slides, and dramatic stage lighting",
                        "children": [],
                    },
                ],
            },
            {
                "id": "f_people",
                "name": "03_Audience_and_Candid",
                "description": "Crowd reactions, audience members, group photos, candid moments, and networking",
                "children": [],
            },
            {
                "id": "f_details",
                "name": "04_Details_and_Highlights",
                "description": "Close-up details, badges, food, products, and best hero highlight shots",
                "children": [],
            },
        ],
    },
    {
        "id": "starter_story",
        "name": "Documentary 4-Act Story",
        "description": "Narrative photo-essay structure separated by visual mood and story progression.",
        "builtin": True,
        "tree": [
            {
                "id": "s_act1",
                "name": "01_Context_and_Place",
                "description": "Wide outdoor or interior establishing scenes showing architecture, environment, and atmosphere",
                "children": [],
            },
            {
                "id": "s_act2",
                "name": "02_Intimate_Portraits",
                "description": "Close-up human portraits, faces, expressions, and quiet personal moments",
                "children": [],
            },
            {
                "id": "s_act3",
                "name": "03_Action_and_Interaction",
                "description": "Candid movement, people interacting in groups, dynamic energy, and key events",
                "children": [],
            },
            {
                "id": "s_act4",
                "name": "04_Closing_and_Details",
                "description": "Quiet details, objects, warm moody evening frames, and reflective closing shots",
                "children": [],
            },
        ],
    },
]


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9&-]+", (text or "").lower()))


def flatten_folder_tree(tree: list[dict[str, Any]], parent_path: str = "") -> list[dict[str, Any]]:
    """Flatten nested user folder tree into validated relative paths with inherited context."""
    flat: list[dict[str, Any]] = []
    for node in tree or []:
        raw_name = str(node.get("name") or "").strip()
        if not raw_name:
            continue
        safe_seg = validate_safe_folder_segment(raw_name)
        if not safe_seg:
            continue
        rel_path = f"{parent_path}/{safe_seg}" if parent_path else safe_seg
        desc = str(node.get("description") or "").strip()
        children = node.get("children") or []
        flat.append({
            "id": str(node.get("id") or f"f_{len(flat)+1}"),
            "name": safe_seg,
            "path": rel_path,
            "description": desc,
            "has_children": bool(children),
        })
        if children:
            flat.extend(flatten_folder_tree(children, rel_path))
    return flat


class CustomAIOrganizerEngine:
    """User-defined nested folder tree + visual-content AI classifier + safe disk execution."""

    def __init__(self, db: CatalogDatabase, ai_engine: AIAnalysisEngine) -> None:
        self.db = db
        self.ai_engine = ai_engine

    # ---------------- Reusable Templates (SQLite) ----------------
    def list_templates(self) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT id, name, description, tree_json, created_at, updated_at FROM custom_folder_templates ORDER BY updated_at DESC"
        )
        saved = [
            {
                "id": f"tpl_{r['id']}",
                "db_id": r["id"],
                "name": r["name"],
                "description": r["description"],
                "builtin": False,
                "tree": json.loads(r["tree_json"] or "[]"),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
        return saved + STARTER_TEMPLATES

    def save_template(self, name: str, tree: list[dict[str, Any]], description: str = "") -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Template name cannot be empty.")
        # Validate every folder segment in the tree before saving
        flat = flatten_folder_tree(tree)
        if not flat:
            raise ValueError("Template must contain at least one valid folder.")
        now = utc_now_iso()
        tree_json = json.dumps(tree)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO custom_folder_templates (name, description, tree_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    description = excluded.description,
                    tree_json = excluded.tree_json,
                    updated_at = excluded.updated_at
                """,
                (clean_name, description.strip(), tree_json, now, now),
            )
            row = conn.execute(
                "SELECT id, name, description, tree_json, updated_at FROM custom_folder_templates WHERE name = ?",
                (clean_name,),
            ).fetchone()
        return {
            "id": f"tpl_{row['id']}",
            "db_id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "builtin": False,
            "tree": json.loads(row["tree_json"]),
            "updated_at": row["updated_at"],
        }

    def delete_template(self, db_id: int) -> dict[str, Any]:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM custom_folder_templates WHERE id = ?", (db_id,))
        return {"deleted": cur.rowcount > 0, "db_id": db_id}

    # ---------------- Visual Feature Extraction ----------------
    def _extract_visual_profile(self, photo: dict[str, Any], timeline_pos: float) -> dict[str, Any]:
        """Extract real visual properties (color tone, brightness, faces, complexity, orientation)."""
        img_path = Path(photo.get("preview_path") or photo.get("thumbnail_path") or photo["original_path"])
        brightness = 0.5
        saturation = 0.4
        warmth = 0.0
        edge_density = 0.1
        is_bw = False
        face_count = int(photo.get("face_count") or 0)
        aspect = 1.5

        w = photo.get("width") or 0
        h = photo.get("height") or 0
        if w > 0 and h > 0:
            aspect = float(w) / float(h)

        if img_path.is_file():
            arr = cv2.imread(str(img_path))
            if arr is not None and arr.size > 0:
                ih, iw = arr.shape[:2]
                if not (w and h):
                    aspect = float(iw) / float(max(1, ih))
                small = cv2.resize(arr, (256, max(64, int(256 * ih / max(1, iw)))))
                hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
                brightness = float(np.mean(hsv[:, :, 2])) / 255.0
                saturation = float(np.mean(hsv[:, :, 1])) / 255.0
                is_bw = saturation < 0.08

                # Warmth: R - B normalized (-1..+1)
                b_mean = float(np.mean(small[:, :, 0]))
                r_mean = float(np.mean(small[:, :, 2]))
                warmth = (r_mean - b_mean) / 255.0

                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                edges = cv2.Canny(gray, 80, 180)
                edge_density = float(np.mean(edges > 0))

        sharpness = float(photo.get("sharpness_score") or 0.65)
        focal = float(photo.get("focal_length") or 0.0)
        iso = int(photo.get("iso") or 0)
        scene_tags = set()
        try:
            scene_tags = {str(t).lower() for t in json.loads(photo.get("scene_tags_json") or "[]")}
        except Exception:
            pass

        return {
            "brightness": round(brightness, 3),
            "saturation": round(saturation, 3),
            "warmth": round(warmth, 3),
            "edge_density": round(edge_density, 3),
            "is_bw": is_bw,
            "face_count": face_count,
            "aspect": round(aspect, 2),
            "sharpness": round(sharpness, 3),
            "focal_length": focal,
            "iso": iso,
            "scene_tags": scene_tags,
            "timeline_pos": round(timeline_pos, 3),
            "filename_tokens": _tokenize(photo.get("filename", "") + " " + Path(photo.get("directory_path", "")).name),
        }

    def _score_photo_for_folder(
        self,
        photo: dict[str, Any],
        vis: dict[str, Any],
        folder: dict[str, Any],
        folder_index: int,
        total_folders: int,
    ) -> tuple[float, list[str]]:
        """Score how well a photo matches a user-defined folder's name & description."""
        folder_text = f"{folder['path'].replace('/', ' ')} {folder['description']}"
        tokens = _tokenize(folder_text)

        # Determine active semantic cues from folder name + description
        active_cues: set[str] = set()
        for cue_name, vocab in SEMANTIC_CUES:
            if tokens & vocab:
                active_cues.add(cue_name)

        score = 0.25  # Neutral baseline
        reasons: list[str] = []

        # Direct keyword overlap with filename / source folder / AI scene tags
        direct_hits = (tokens & (vis["filename_tokens"] | vis["scene_tags"])) - {"img", "dsc", "jpg", "jpeg", "raw", "01", "02", "03", "04"}
        if direct_hits:
            score += min(0.45, 0.22 * len(direct_hits))
            reasons.append(f"matches keywords ({', '.join(sorted(direct_hits)[:3])})")

        # Visual cue matching
        if "portrait" in active_cues:
            if vis["face_count"] == 1:
                score += 0.42
                reasons.append("1 prominent face detected")
            elif vis["face_count"] == 2:
                score += 0.26
                reasons.append("2 subjects detected")
            elif vis["focal_length"] >= 50:
                score += 0.16
                reasons.append(f"portrait focal length ({int(vis['focal_length'])}mm)")

        if "group" in active_cues:
            if vis["face_count"] >= 3:
                score += 0.46
                reasons.append(f"{vis['face_count']} faces/group detected")
            elif vis["edge_density"] > 0.14 and vis["aspect"] >= 1.2:
                score += 0.20
                reasons.append("wide multi-subject composition")

        if "stage_dark" in active_cues:
            if vis["brightness"] < 0.38:
                score += 0.38
                reasons.append(f"low-light/stage exposure (brightness {int(vis['brightness']*100)}%)")
            if vis["iso"] >= 1600:
                score += 0.15
                reasons.append(f"high-ISO indoor/stage lighting (ISO {vis['iso']})")

        if "outdoor_bright" in active_cues:
            if vis["brightness"] >= 0.52 and vis["saturation"] >= 0.22:
                score += 0.34
                reasons.append(f"bright natural daylight ({int(vis['brightness']*100)}% luminance)")
            elif vis["brightness"] >= 0.48:
                score += 0.18
                reasons.append("bright daylight tone")

        if "venue_wide" in active_cues:
            if vis["face_count"] == 0 and vis["aspect"] >= 1.2:
                score += 0.36
                reasons.append("wide scene with no close-up faces")
            if 0 < vis["focal_length"] <= 35:
                score += 0.18
                reasons.append(f"wide-angle lens ({int(vis['focal_length'])}mm)")

        if "detail_still" in active_cues:
            if vis["face_count"] == 0 and vis["edge_density"] < 0.16:
                score += 0.32
                reasons.append("clean object/detail framing without faces")
            elif vis["face_count"] == 0:
                score += 0.18
                reasons.append("non-portrait detail frame")

        if "action_candid" in active_cues:
            if vis["edge_density"] >= 0.11:
                score += 0.24
                reasons.append("dynamic visual activity")
            if vis["face_count"] >= 1:
                score += 0.14

        if "warm_tone" in active_cues and vis["warmth"] > 0.06:
            score += 0.32
            reasons.append("warm color palette")

        if "cool_tone" in active_cues and vis["warmth"] < -0.05:
            score += 0.32
            reasons.append("cool blue-leaning color tone")

        if "monochrome" in active_cues and vis["is_bw"]:
            score += 0.48
            reasons.append("monochrome/B&W color profile")

        if "vertical" in active_cues and vis["aspect"] < 0.9:
            score += 0.34
            reasons.append("vertical portrait orientation")

        if "horizontal" in active_cues and vis["aspect"] > 1.25:
            score += 0.26
            reasons.append("horizontal wide aspect ratio")

        if "best_sharp" in active_cues:
            if photo.get("flag") == "pick" or vis["sharpness"] >= 0.72:
                score += 0.30
                reasons.append(f"high sharpness ({int(vis['sharpness']*100)}/100)")

        # Chronological alignment for early/late cues or ordered folders
        if "early_prep" in active_cues and vis["timeline_pos"] <= 0.35:
            score += 0.28
            reasons.append("captured early in shoot timeline")
        elif "late_closing" in active_cues and vis["timeline_pos"] >= 0.68:
            score += 0.28
            reasons.append("captured near end of shoot timeline")
        elif not reasons and total_folders > 1:
            # Gentle chronological tie-breaker when no explicit visual cue matched
            expected_pos = folder_index / float(max(1, total_folders - 1))
            dist = abs(vis["timeline_pos"] - expected_pos)
            score += max(0.0, 0.18 * (1.0 - dist))
            reasons.append("chronological sequence fit")

        # Prefer leaf folders slightly over parent container folders when both exist
        if not folder.get("has_children"):
            score += 0.04

        return score, reasons

    # ---------------- Classification Preview ----------------
    def classify_preview(
        self,
        tree: list[dict[str, Any]],
        photo_ids: list[int] | None = None,
        scope: str = "all",
        collection_id: int | None = None,
    ) -> dict[str, Any]:
        """Analyze selected photos and classify each into the user's custom folder tree."""
        folders = flatten_folder_tree(tree)
        if not folders:
            raise ValueError("Please define at least one folder in your custom structure.")

        # Prefer leaf folders as primary targets if a parent has subfolders, while keeping all valid paths available
        target_folders = [f for f in folders if not f["has_children"]] or folders

        # Resolve photos by scope
        if collection_id:
            photos = self.db.query_all(
                """
                SELECT p.*, m.camera_model, m.lens_model, m.focal_length, m.iso, m.captured_at,
                       a.sharpness_score, a.face_count, a.scene_tags_json
                FROM collection_photos cp
                JOIN photos p ON p.id = cp.photo_id
                LEFT JOIN photo_metadata m ON m.photo_id = p.id
                LEFT JOIN ai_analysis a ON a.photo_id = p.id
                WHERE cp.collection_id = ? AND p.is_missing = 0
                ORDER BY COALESCE(m.captured_at, p.imported_at) ASC
                """,
                (collection_id,),
            )
        elif photo_ids:
            placeholders = ",".join("?" for _ in photo_ids)
            photos = self.db.query_all(
                f"""
                SELECT p.*, m.camera_model, m.lens_model, m.focal_length, m.iso, m.captured_at,
                       a.sharpness_score, a.face_count, a.scene_tags_json
                FROM photos p
                LEFT JOIN photo_metadata m ON m.photo_id = p.id
                LEFT JOIN ai_analysis a ON a.photo_id = p.id
                WHERE p.id IN ({placeholders}) AND p.is_missing = 0
                ORDER BY COALESCE(m.captured_at, p.imported_at) ASC
                """,
                tuple(photo_ids),
            )
        elif scope == "picked":
            photos = self.db.query_all(
                """
                SELECT p.*, m.camera_model, m.lens_model, m.focal_length, m.iso, m.captured_at,
                       a.sharpness_score, a.face_count, a.scene_tags_json
                FROM photos p
                LEFT JOIN photo_metadata m ON m.photo_id = p.id
                LEFT JOIN ai_analysis a ON a.photo_id = p.id
                WHERE p.flag = 'pick' AND p.is_missing = 0
                ORDER BY COALESCE(m.captured_at, p.imported_at) ASC
                """
            )
        else:
            photos = self.db.query_all(
                """
                SELECT p.*, m.camera_model, m.lens_model, m.focal_length, m.iso, m.captured_at,
                       a.sharpness_score, a.face_count, a.scene_tags_json
                FROM photos p
                LEFT JOIN photo_metadata m ON m.photo_id = p.id
                LEFT JOIN ai_analysis a ON a.photo_id = p.id
                WHERE p.is_missing = 0
                ORDER BY COALESCE(m.captured_at, p.imported_at) ASC
                """
            )

        if not photos:
            return {
                "empty": True,
                "total_photos": 0,
                "folders": target_folders,
                "assignments": [],
                "groups": [],
            }

        # Ensure baseline AI analysis exists for unanalyzed photos
        unanalyzed = [p["id"] for p in photos if p.get("sharpness_score") is None]
        if unanalyzed:
            self.ai_engine.analyze_photos(photo_ids=unanalyzed)
            # Refresh AI metrics
            placeholders = ",".join("?" for _ in unanalyzed)
            ai_rows = {
                r["photo_id"]: r
                for r in self.db.query_all(
                    f"SELECT photo_id, sharpness_score, face_count, scene_tags_json FROM ai_analysis WHERE photo_id IN ({placeholders})",
                    tuple(unanalyzed),
                )
            }
            for p in photos:
                if p["id"] in ai_rows:
                    p.update(ai_rows[p["id"]])

        assignments: list[dict[str, Any]] = []
        grouped: dict[str, list[dict[str, Any]]] = {f["path"]: [] for f in target_folders}

        total_n = max(1, len(photos) - 1)
        for idx, p in enumerate(photos):
            timeline_pos = idx / float(total_n) if len(photos) > 1 else 0.5
            vis = self._extract_visual_profile(p, timeline_pos)

            scored: list[tuple[float, dict[str, Any], list[str]]] = []
            for f_idx, f in enumerate(target_folders):
                sc, rs = self._score_photo_for_folder(p, vis, f, f_idx, len(target_folders))
                scored.append((sc, f, rs))
            scored.sort(key=lambda x: x[0], reverse=True)

            best_score, best_folder, best_reasons = scored[0]
            second_score = scored[1][0] if len(scored) > 1 else 0.25
            margin = max(0.0, best_score - second_score)
            confidence = round(min(0.97, max(0.42, 0.52 + (best_score - 0.25) * 0.55 + margin * 0.35)), 2)

            reason_text = (
                f"Assigned to '{best_folder['name']}': " + "; ".join(best_reasons[:3]) + "."
                if best_reasons
                else f"Best overall visual fit for '{best_folder['name']}'."
            )

            item = {
                "photo_id": p["id"],
                "filename": p["filename"],
                "flag": p.get("flag", "unflagged"),
                "rating": p.get("rating", 0),
                "is_raw": bool(p.get("is_raw")),
                "folder_path": best_folder["path"],
                "confidence": confidence,
                "explanation": reason_text,
            }
            assignments.append(item)
            grouped[best_folder["path"]].append(item)

        groups = [
            {
                "id": f["id"],
                "name": f["name"],
                "path": f["path"],
                "description": f["description"],
                "photo_count": len(grouped[f["path"]]),
                "items": grouped[f["path"]],
            }
            for f in target_folders
        ]

        return {
            "empty": False,
            "total_photos": len(photos),
            "folders": target_folders,
            "all_folder_paths": [f["path"] for f in folders],
            "assignments": assignments,
            "groups": groups,
        }

    # ---------------- Safe Execution on Disk (COPY default, No Overwrite, Rollback) ----------------
    def execute_assignments(
        self,
        target_root: str,
        project_folder_name: str,
        assignments: list[dict[str, Any]],
        all_folder_paths: list[str] | None = None,
        operation: str = "copy",
        confirm_move: bool = False,
    ) -> dict[str, Any]:
        """Create user-defined nested folders on disk and copy/move photos safely without overwriting."""
        if operation not in ("copy", "move"):
            raise ValueError("Operation must be 'copy' or 'move'.")
        if operation == "move" and not confirm_move:
            raise ValueError("Moving original files requires explicit confirmation.")

        root = Path(target_root).expanduser().resolve()
        assert_not_symlink(root)
        safe_project = validate_safe_folder_segment(project_folder_name or "Custom_Organized_Project")
        if not safe_project:
            safe_project = "Custom_Organized_Project"
        project_dir = ensure_within_directory(root, root / safe_project)
        project_dir.mkdir(parents=True, exist_ok=True)

        # Create all requested folder paths (even empty ones so user's exact tree exists on disk)
        created_folders: set[str] = set()
        for raw_rel in (all_folder_paths or []):
            safe_rel = validate_safe_folder_segment(raw_rel)
            if safe_rel:
                fdir = ensure_within_directory(project_dir, project_dir / safe_rel)
                fdir.mkdir(parents=True, exist_ok=True)
                created_folders.add(str(fdir))

        # Preflight disk space check for COPY
        photo_ids = [int(a["photo_id"]) for a in assignments if a.get("photo_id") is not None]
        if not photo_ids:
            raise ValueError("No photo assignments provided.")
        placeholders = ",".join("?" for _ in photo_ids)
        rows = {
            r["id"]: r
            for r in self.db.query_all(
                f"SELECT id, original_path, filename, file_size FROM photos WHERE id IN ({placeholders})",
                tuple(photo_ids),
            )
        }

        if operation == "copy":
            total_bytes = sum(int(rows[pid]["file_size"] or 0) for pid in photo_ids if pid in rows)
            check_sufficient_disk_space(project_dir, total_bytes)

        batch_id = f"customorg_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        completed = 0
        failed = 0
        records: list[dict[str, Any]] = []

        for a in assignments:
            pid = int(a["photo_id"])
            row = rows.get(pid)
            if not row:
                continue
            src = Path(row["original_path"])
            if not src.exists():
                failed += 1
                continue
            assert_not_symlink(src)

            safe_rel = validate_safe_folder_segment(str(a.get("folder_path") or "Unassigned"))
            dest_dir = ensure_within_directory(project_dir, project_dir / (safe_rel or "Unassigned"))
            dest_dir.mkdir(parents=True, exist_ok=True)
            created_folders.add(str(dest_dir))

            # Prevent accidental overwriting by auto-suffixing _1, _2, ...
            dest = dest_dir / src.name
            counter = 1
            while dest.exists():
                dest = dest_dir / f"{src.stem}_{counter}{src.suffix}"
                counter += 1

            try:
                if operation == "copy":
                    shutil.copy2(src, dest)
                else:
                    shutil.move(str(src), str(dest))
                    with self.db.transaction() as conn:
                        conn.execute(
                            "UPDATE photos SET original_path = ?, directory_path = ?, updated_at = ? WHERE id = ?",
                            (str(dest), str(dest.parent), now, pid),
                        )

                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        INSERT INTO operation_logs (operation_type, source_path, destination_path, status, details_json, created_at)
                        VALUES (?, ?, ?, 'completed', ?, ?)
                        """,
                        (
                            operation,
                            str(src),
                            str(dest),
                            json.dumps({"batch_id": batch_id, "photo_id": pid, "folder_path": safe_rel}),
                            now,
                        ),
                    )
                completed += 1
                records.append({"photo_id": pid, "destination": str(dest), "folder_path": safe_rel})
            except Exception:
                failed += 1

        return {
            "batch_id": batch_id,
            "operation": operation,
            "project_dir": str(project_dir),
            "folders_created": len(created_folders),
            "total_organized": completed,
            "failed": failed,
            "records": records,
        }

    def rollback_batch(self, batch_id: str) -> dict[str, Any]:
        """Undo a Custom AI Folder Organizer batch cleanly."""
        logs = self.db.query_all(
            "SELECT * FROM operation_logs WHERE details_json LIKE ? AND status = 'completed' ORDER BY id DESC",
            (f'%"{batch_id}"%',),
        )
        reverted = 0
        now = utc_now_iso()
        for log in logs:
            op = log["operation_type"]
            src = Path(log["source_path"])
            dest = Path(log["destination_path"])
            details = json.loads(log.get("details_json") or "{}")
            try:
                if op == "copy" and dest.exists():
                    dest.unlink()
                    reverted += 1
                elif op == "move" and dest.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dest), str(src))
                    if details.get("photo_id"):
                        with self.db.transaction() as conn:
                            conn.execute(
                                "UPDATE photos SET original_path = ?, directory_path = ?, updated_at = ? WHERE id = ?",
                                (str(src), str(src.parent), now, details["photo_id"]),
                            )
                    reverted += 1
                with self.db.transaction() as conn:
                    conn.execute("UPDATE operation_logs SET status = 'rolled_back' WHERE id = ?", (log["id"],))
            except Exception:
                pass
        return {"batch_id": batch_id, "reverted": reverted}
