"""Intelligent Event-Based Auto-Organization Engine for FrameVault v3.0.

Supports 7 customizable photography event templates (including nested sections
for Campus Events, Weddings, Graduations, Concerts, Conferences, Corporate
Events, and General Sessions), automatic EXIF + visual + rundown classification,
unclassified highlighting, manual folder renaming/reassignment, custom naming
patterns, COPY-default physical organization, and 1-click rollback.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.core.database import CatalogDatabase
from backend.core.security import (
    assert_not_symlink,
    check_sufficient_disk_space,
    ensure_within_directory,
    validate_safe_folder_segment,
)
from backend.engines.ai_engine import AIAnalysisEngine
from backend.engines.organization_engine import OrganizationEngine

EVENT_TEMPLATES: dict[str, dict[str, Any]] = {
    "campus_event": {
        "label": "Campus Event",
        "keywords": ["campus", "kampus", "itb", "univ", "ukm", "himpunan", "oskm", "orientasi", "mahasiswa", "lfm", "student"],
        "folders": [
            "01_PRE_EVENT/Venue",
            "01_PRE_EVENT/Preparation",
            "02_GUEST_ARRIVAL/Registration",
            "03_OPENING/Opening_Ceremony",
            "04_MAIN_EVENT/Main_Activities",
            "05_INTERACTIONS/Group_Photos",
            "06_CLOSING/Closing_Moments",
            "07_BEST_PHOTOS",
            "08_SELECTS",
            "09_EXPORTS",
        ],
    },
    "wedding": {
        "label": "Wedding",
        "keywords": ["wedding", "nikah", "akad", "resepsi", "bride", "groom", "prewed", "bridal", "lamaran", "sangjit"],
        "folders": [
            "01_PREPARATION/Getting_Ready",
            "02_CEREMONY/Akad_Vows",
            "03_PORTRAITS/Couple_And_Family",
            "04_RECEPTION/Celebration",
            "05_BEST_PHOTOS",
            "06_SELECTS",
            "07_EXPORTS",
        ],
    },
    "graduation": {
        "label": "Graduation",
        "keywords": ["wisuda", "grad", "graduation", "commencement", "toga", "diploma"],
        "folders": [
            "01_ARRIVAL_PREP",
            "02_CEREMONY",
            "03_FAMILY_PORTRAITS",
            "04_CAMPUS_CANDIDS",
            "05_BEST_PHOTOS",
            "06_SELECTS",
        ],
    },
    "concert": {
        "label": "Concert / Stage",
        "keywords": ["concert", "konser", "stage", "gig", "festival", "band", "live", "music", "show", "panggung"],
        "folders": [
            "01_BACKSTAGE_SOUNDCHECK",
            "02_OPENING_ACT",
            "03_MAIN_PERFORMANCE",
            "04_CROWD_ATMOSPHERE",
            "05_BEST_PHOTOS",
            "06_SELECTS",
        ],
    },
    "conference": {
        "label": "Conference / Seminar",
        "keywords": ["conference", "seminar", "summit", "keynote", "symposium", "panel", "workshop", "talk"],
        "folders": [
            "01_VENUE_SETUP",
            "02_REGISTRATION",
            "03_KEYNOTE_SPEAKERS",
            "04_PANEL_SESSIONS",
            "05_NETWORKING",
            "06_BEST_PHOTOS",
            "07_EXPORTS",
        ],
    },
    "corporate": {
        "label": "Corporate Event",
        "keywords": ["corporate", "corp", "office", "company", "launch", "gala", "award", "meeting", "annual"],
        "folders": [
            "01_VENUE_BRANDING",
            "02_GUEST_ARRIVAL",
            "03_PRESENTATIONS",
            "04_TEAM_PORTRAITS",
            "05_BEST_PHOTOS",
            "06_EXPORTS",
        ],
    },
    "general": {
        "label": "General Photography Session",
        "keywords": ["portrait", "street", "travel", "shoot", "session", "editorial", "studio", "outdoor"],
        "folders": [
            "01_SESSION_START",
            "02_MAIN_SET",
            "03_DETAILS_CANDIDS",
            "04_BEST_PHOTOS",
            "05_SELECTS",
        ],
    },
}


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def _sanitize_nested_folder_path(raw_rel: str) -> str:
    """Validate and normalize a relative folder path such as '01_PRE_EVENT/Venue'."""
    parts = [p.strip() for p in re.split(r"[/\\]+", raw_rel or "") if p.strip()]
    if not parts:
        raise ValueError("Folder name cannot be empty.")
    safe_parts = [validate_safe_folder_segment(p) for p in parts]
    return "/".join(safe_parts)


def _sanitize_event_folder_name(raw_name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", (raw_name or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._")
    return validate_safe_folder_segment(cleaned or "Organized_Event")


class SmartAutoOrganizeEngine:
    def __init__(
        self,
        db: CatalogDatabase,
        ai_engine: AIAnalysisEngine,
        org_engine: OrganizationEngine,
    ) -> None:
        self.db = db
        self.ai_engine = ai_engine
        self.org_engine = org_engine

    def get_templates(self) -> list[dict[str, Any]]:
        return [
            {"id": tid, "label": info["label"], "folders": info["folders"]}
            for tid, info in EVENT_TEMPLATES.items()
        ]

    def _fetch_enriched_photos(self, photo_ids: list[int] | None = None) -> list[dict[str, Any]]:
        base_sql = """
            SELECT
                p.id, p.original_path, p.filename, p.directory_path, p.file_size,
                p.flag, p.rating, p.imported_at,
                m.captured_at, m.gps_lat, m.gps_lon,
                a.technical_score, a.sharpness_score, a.exposure_status,
                a.focus_status, a.composition_score, a.face_count,
                a.closed_eyes_detected, a.recommendation, a.scene_tags_json
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
        """
        if photo_ids:
            placeholders = ",".join("?" for _ in photo_ids)
            return self.db.query_all(
                f"{base_sql} WHERE p.id IN ({placeholders}) ORDER BY COALESCE(m.captured_at, p.imported_at) ASC, p.id ASC",
                tuple(photo_ids),
            )
        return self.db.query_all(f"{base_sql} ORDER BY COALESCE(m.captured_at, p.imported_at) ASC, p.id ASC")

    def analyze_library(
        self,
        photo_ids: list[int] | None = None,
        template_id: str | None = None,
        event_name: str | None = None,
        event_date: str | None = None,
        location: str | None = None,
        photographer: str | None = None,
        rundown: str | None = None,
    ) -> dict[str, Any]:
        """Auto-detect event type (or use chosen template), classify photos chronologically & visually."""
        photos = self._fetch_enriched_photos(photo_ids)
        if not photos:
            return {
                "empty": True,
                "total_photos": 0,
                "template_id": template_id or "general",
                "detected_event_type": "No Photos",
                "confidence": 0.0,
                "reasoning": "Import photos first to run Event Auto-Organization.",
                "suggested_event_name": "New_Event",
                "target_root_suggestion": "",
                "phases": [],
                "unclassified_photo_ids": [],
                "summary": {"total": 0, "picks": 0, "rejected": 0, "highlights": 0, "unclassified": 0},
            }

        unanalyzed_ids = [int(p["id"]) for p in photos if p.get("technical_score") is None]
        if unanalyzed_ids:
            try:
                self.ai_engine.analyze_photos(photo_ids=unanalyzed_ids[:500])
                photos = self._fetch_enriched_photos(photo_ids)
            except Exception:
                pass

        text_parts: list[str] = [str(event_name or "").lower(), str(location or "").lower(), str(rundown or "").lower()]
        folder_counter: Counter[str] = Counter()
        dates: list[datetime] = []
        face_photos = 0
        dark_photos = 0
        picks = 0
        rejected = 0

        for p in photos:
            fname = str(p.get("filename") or "").lower()
            dir_path = str(p.get("directory_path") or "")
            if dir_path:
                folder_counter[dir_path] += 1
                text_parts.append(Path(dir_path).name.lower())
            text_parts.append(fname)
            try:
                tags = json.loads(p.get("scene_tags_json") or "[]")
                if isinstance(tags, list):
                    text_parts.extend(str(t).lower() for t in tags)
            except Exception:
                pass

            dt = _parse_iso_dt(p.get("captured_at")) or _parse_iso_dt(p.get("imported_at"))
            if dt:
                dates.append(dt)
            if int(p.get("face_count") or 0) >= 1:
                face_photos += 1
            if str(p.get("exposure_status") or "").lower() in {"underexposed", "dark", "low_key"}:
                dark_photos += 1
            flag = str(p.get("flag") or "unflagged")
            if flag == "pick":
                picks += 1
            elif flag == "reject":
                rejected += 1

        corpus = " ".join(text_parts)
        total = len(photos)

        # Resolve template_id: explicit user choice > keyword match > visual heuristic
        chosen_tid = template_id if (template_id and template_id in EVENT_TEMPLATES) else None
        confidence = 0.85
        reasoning = ""

        if chosen_tid:
            detected_type = EVENT_TEMPLATES[chosen_tid]["label"]
            reasoning = f"Using selected '{detected_type}' template with chronological + AI quality classification."
            confidence = 0.92
        else:
            best_tid = "general"
            best_hits = 0
            for tid, info in EVENT_TEMPLATES.items():
                hits = sum(corpus.count(kw) for kw in info["keywords"])
                if hits > best_hits:
                    best_hits = hits
                    best_tid = tid
            if best_hits >= 1:
                chosen_tid = best_tid
                detected_type = EVENT_TEMPLATES[chosen_tid]["label"]
                confidence = min(0.96, 0.80 + min(best_hits, 8) * 0.02)
                reasoning = f"Auto-detected '{detected_type}' from folder/filename/project context ({best_hits} matches) and session timeline."
            elif dark_photos / max(total, 1) >= 0.45:
                chosen_tid = "concert"
                detected_type = EVENT_TEMPLATES[chosen_tid]["label"]
                confidence = 0.78
                reasoning = "Low-key stage/night lighting profile detected across frames."
            else:
                chosen_tid = "general"
                detected_type = EVENT_TEMPLATES[chosen_tid]["label"]
                confidence = 0.74
                reasoning = "Classified chronologically using EXIF capture sequence and local AI quality scores."

        template_folders = list(EVENT_TEMPLATES[chosen_tid]["folders"])
        # Separate special highlight/select/export folders from chronological story sections
        story_folders = [f for f in template_folders if not any(k in f for k in ("BEST_PHOTOS", "SELECTS", "EXPORTS"))]
        best_folder = next((f for f in template_folders if "BEST_PHOTOS" in f), story_folders[-1])
        selects_folder = next((f for f in template_folders if "SELECTS" in f), None)

        non_rejected = [p for p in photos if str(p.get("flag") or "unflagged") != "reject"]
        rejected_photos = [p for p in photos if str(p.get("flag") or "unflagged") == "reject"]

        scored = sorted(
            non_rejected,
            key=lambda x: (
                1 if str(x.get("flag") or "") == "pick" else 0,
                int(x.get("rating") or 0),
                float(x.get("technical_score") or 0.0),
            ),
            reverse=True,
        )
        best_count = max(1, min(len(non_rejected), max(picks, int(round(len(non_rejected) * 0.20))))) if non_rejected else 0
        best_ids = {int(p["id"]) for p in scored[:best_count]}

        phase_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        unclassified_ids: list[int] = []

        for p in non_rejected:
            if int(p["id"]) in best_ids:
                phase_buckets[best_folder].append(p)

        rest = [p for p in non_rejected if int(p["id"]) not in best_ids]
        n_rest = len(rest)
        for idx, p in enumerate(rest):
            if p.get("captured_at") is None and p.get("technical_score") is None:
                unclassified_ids.append(int(p["id"]))
            bucket_idx = min(len(story_folders) - 1, int((idx / max(n_rest, 1)) * len(story_folders)))
            phase_buckets[story_folders[bucket_idx]].append(p)

        # Also keep empty template folders visible (e.g. 08_SELECTS, 09_EXPORTS) so photographers see full structure
        if selects_folder and picks > 0:
            for p in non_rejected:
                if str(p.get("flag") or "") == "pick" and int(p["id"]) not in best_ids:
                    phase_buckets[selects_folder].append(p)

        if rejected_photos:
            phase_buckets["99_REJECTED_REVIEW"] = rejected_photos

        ordered_folders = list(template_folders)
        if phase_buckets.get("99_REJECTED_REVIEW"):
            ordered_folders.append("99_REJECTED_REVIEW")

        phases_payload = []
        for folder_name in ordered_folders:
            bucket = phase_buckets.get(folder_name, [])
            if not bucket and folder_name not in template_folders:
                continue
            phases_payload.append(
                {
                    "folder_name": folder_name,
                    "label": folder_name.replace("/", " / ").replace("_", " "),
                    "photo_count": len(bucket),
                    "photo_ids": [int(p["id"]) for p in bucket],
                    "sample_photo_ids": [int(p["id"]) for p in bucket[:4]],
                    "confidence": round(confidence if bucket else 1.0, 2),
                }
            )

        date_prefix = (event_date or "").strip() or (min(dates).strftime("%Y-%m-%d") if dates else datetime.now().strftime("%Y-%m-%d"))
        base_name = (event_name or "").strip() or detected_type
        slug = re.sub(r"[^A-Za-z0-9]+", "_", base_name).strip("_")
        suggested_event_name = f"{date_prefix}_{slug}"

        most_common_parent = folder_counter.most_common(1)[0][0] if folder_counter else str(Path.home() / "Pictures")
        target_root_suggestion = str(Path(most_common_parent).parent / "FrameVault_Organized")

        return {
            "empty": False,
            "total_photos": total,
            "template_id": chosen_tid,
            "detected_event_type": detected_type,
            "confidence": round(confidence, 2),
            "reasoning": reasoning,
            "suggested_event_name": suggested_event_name,
            "target_root_suggestion": target_root_suggestion,
            "phases": phases_payload,
            "unclassified_photo_ids": unclassified_ids,
            "summary": {
                "total": total,
                "picks": picks,
                "rejected": rejected,
                "highlights": len(best_ids),
                "unclassified": len(unclassified_ids),
            },
        }

    def execute_smart_organize(
        self,
        target_root: str,
        event_folder_name: str,
        phases: list[dict[str, Any]],
        operation: str = "copy",
        confirm_move: bool = False,
        include_rejected: bool = False,
        naming_template: str = "{orig}",
        location: str = "",
    ) -> dict[str, Any]:
        """Physically create event + nested phase folders and COPY/MOVE photos safely."""
        if operation not in {"copy", "move"}:
            raise ValueError("Operation must be 'copy' or 'move'.")
        if operation == "move" and not confirm_move:
            raise ValueError("MOVE requires explicit confirmation (confirm_move=True).")
        if not target_root or not target_root.strip():
            raise ValueError("Target destination folder is required.")

        root_path = Path(target_root).expanduser().resolve()
        assert_not_symlink(root_path)
        root_path.mkdir(parents=True, exist_ok=True)

        safe_event_name = _sanitize_event_folder_name(event_folder_name)
        event_dir = ensure_within_directory(root_path, root_path / safe_event_name)
        event_dir.mkdir(parents=True, exist_ok=True)

        all_items: list[tuple[str, list[int]]] = []
        total_photo_ids: list[int] = []
        empty_folders_to_create: list[str] = []

        for phase in phases:
            rel_folder = _sanitize_nested_folder_path(str(phase.get("folder_name") or ""))
            if rel_folder.startswith("99_REJECTED") and not include_rejected:
                continue
            pids = [int(pid) for pid in (phase.get("photo_ids") or [])]
            if pids:
                all_items.append((rel_folder, pids))
                total_photo_ids.extend(pids)
            else:
                empty_folders_to_create.append(rel_folder)

        if not total_photo_ids:
            raise ValueError("No photos assigned to organize.")

        if operation == "copy":
            placeholders = ",".join("?" for _ in total_photo_ids)
            rows = self.db.query_all(
                f"SELECT file_size FROM photos WHERE id IN ({placeholders})",
                tuple(total_photo_ids),
            )
            needed_bytes = sum(int(r.get("file_size") or 0) for r in rows)
            check_sufficient_disk_space(event_dir, needed_bytes)

        created_folders: list[dict[str, Any]] = []
        batch_ids: list[str] = []
        total_processed = 0
        errors: list[str] = []

        # Create empty template scaffold folders (e.g. 09_EXPORTS)
        for rel_folder in empty_folders_to_create:
            target_sub = ensure_within_directory(event_dir, event_dir / rel_folder)
            target_sub.mkdir(parents=True, exist_ok=True)
            created_folders.append({"folder_name": rel_folder, "path": str(target_sub), "photo_count": 0})

        for rel_folder, pids in all_items:
            phase_dir = ensure_within_directory(event_dir, event_dir / rel_folder)
            phase_dir.mkdir(parents=True, exist_ok=True)
            leaf_seg = phase_dir.name
            parent_dest = phase_dir.parent
            result = self.org_engine.execute_batch(
                photo_ids=pids,
                destination_root=str(parent_dest),
                operation=operation,
                confirm_move=confirm_move,
                naming_template=naming_template or "{orig}",
                subfolder=leaf_seg,
                event_name=safe_event_name,
                event_phase=leaf_seg,
                location=location or "",
            )
            batch_ids.append(result["batch_id"])
            count = int(result.get("executed_count", len(result.get("executed", []))))
            total_processed += count
            if result.get("errors"):
                errors.extend(str(e) for e in result["errors"])
            created_folders.append(
                {
                    "folder_name": rel_folder,
                    "path": str(phase_dir),
                    "photo_count": count,
                }
            )

        return {
            "status": "completed",
            "operation": operation,
            "event_dir": str(event_dir),
            "event_folder_name": safe_event_name,
            "total_organized": total_processed,
            "folders": created_folders,
            "batch_ids": batch_ids,
            "errors": errors,
        }
