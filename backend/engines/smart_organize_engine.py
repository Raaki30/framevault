"""Smart Auto-Organize Engine for FrameVault v2.0.

Automatically inspects imported photos (EXIF timestamps, filename/folder cues,
local AI scene tags, exposure/lighting profile, face counts, and quality scores)
to detect what event the photos belong to, segment them into meaningful phase
folders, and physically organize them in one click with full rollback safety.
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

EVENT_KEYWORD_RULES: list[tuple[str, list[str], list[str]]] = [
    (
        "Wedding",
        ["wedding", "nikah", "akad", "resepsi", "bride", "groom", "prewed", "bridal", "lamaran", "sangjit"],
        ["01_Preparation", "02_Ceremony", "03_Portraits", "04_Reception_Highlights"],
    ),
    (
        "Graduation",
        ["wisuda", "grad", "graduation", "commencement", "toga", "campus", "kampus", "itb", "univ"],
        ["01_Arrival_Prep", "02_Ceremony", "03_Family_Portraits", "04_Campus_Highlights"],
    ),
    (
        "Concert & Stage",
        ["concert", "konser", "stage", "gig", "festival", "band", "live", "music", "show", "panggung"],
        ["01_Backstage_Warmup", "02_Opening_Act", "03_Main_Performance", "04_Stage_Highlights"],
    ),
    (
        "Corporate & Seminar",
        ["corp", "corporate", "seminar", "conference", "workshop", "meeting", "summit", "talk", "office", "launch"],
        ["01_Registration", "02_Keynote_Sessions", "03_Networking_Group", "04_Key_Highlights"],
    ),
    (
        "Sports & Action",
        ["sport", "race", "run", "marathon", "football", "soccer", "basket", "match", "turnamen", "lomba"],
        ["01_Warmup", "02_Main_Action", "03_Finish_Podium", "04_Best_Action"],
    ),
    (
        "Portrait Session",
        ["portrait", "potret", "studio", "headshot", "model", "fashion", "editorial", "lookbook", "family"],
        ["01_Look_1", "02_Look_2", "03_Closeups_Details", "04_Hero_Portraits"],
    ),
    (
        "Travel & Street",
        ["travel", "trip", "vacation", "liburan", "street", "city", "mountain", "beach", "pantai", "gunung", "tour"],
        ["01_Morning_Start", "02_Exploration", "03_Golden_Hour", "04_Best_Shots"],
    ),
]


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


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

    def _fetch_enriched_photos(self, photo_ids: list[int] | None = None) -> list[dict[str, Any]]:
        base_sql = """
            SELECT
                p.id, p.original_path, p.filename, p.directory_path, p.file_size,
                p.flag, p.rating, p.imported_at,
                m.captured_at,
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

    def analyze_library(self, photo_ids: list[int] | None = None) -> dict[str, Any]:
        """Auto-detect event type, phases, and folder layout for the library or selected photos."""
        photos = self._fetch_enriched_photos(photo_ids)
        if not photos:
            return {
                "empty": True,
                "total_photos": 0,
                "detected_event_type": "No Photos",
                "confidence": 0.0,
                "reasoning": "Import photos first to enable Smart Auto-Organize.",
                "suggested_event_name": "New_Event",
                "target_root_suggestion": "",
                "phases": [],
                "summary": {"total": 0, "picks": 0, "rejected": 0, "highlights": 0},
            }

        # Run fast local AI analysis on any unanalyzed photos first (capped to keep latency crisp)
        unanalyzed_ids = [int(p["id"]) for p in photos if p.get("technical_score") is None]
        if unanalyzed_ids:
            try:
                self.ai_engine.analyze_photos(photo_ids=unanalyzed_ids[:500])
                photos = self._fetch_enriched_photos(photo_ids)
            except Exception:
                pass

        text_corpus_parts: list[str] = []
        folder_counter: Counter[str] = Counter()
        dates: list[datetime] = []
        face_photos = 0
        group_photos = 0
        dark_photos = 0
        picks = 0
        rejected = 0

        for p in photos:
            fname = str(p.get("filename") or "").lower()
            dir_path = str(p.get("directory_path") or "")
            parent_name = Path(dir_path).name.lower() if dir_path else ""
            if dir_path:
                folder_counter[dir_path] += 1
            text_corpus_parts.append(fname)
            text_corpus_parts.append(parent_name)

            try:
                tags = json.loads(p.get("scene_tags_json") or "[]")
                if isinstance(tags, list):
                    text_corpus_parts.extend(str(t).lower() for t in tags)
            except Exception:
                pass

            dt = _parse_iso_dt(p.get("captured_at")) or _parse_iso_dt(p.get("imported_at"))
            if dt:
                dates.append(dt)

            fc = int(p.get("face_count") or 0)
            if fc >= 1:
                face_photos += 1
            if fc >= 3:
                group_photos += 1

            exp_status = str(p.get("exposure_status") or "").lower()
            if exp_status in {"underexposed", "dark", "low_key"}:
                dark_photos += 1

            flag = str(p.get("flag") or "unflagged")
            if flag == "pick":
                picks += 1
            elif flag == "reject":
                rejected += 1

        corpus = " ".join(text_corpus_parts)
        total = len(photos)
        face_ratio = face_photos / max(total, 1)
        group_ratio = group_photos / max(total, 1)
        dark_ratio = dark_photos / max(total, 1)

        # Detect event type via keyword cues first, then visual/temporal heuristics
        detected_type = "Photo Event"
        confidence = 0.74
        reasoning = "Detected chronological session structure from EXIF timestamps and local AI visual scores."
        phase_names = ["01_Opening", "02_Main_Moments", "03_Portraits_Details", "04_Highlights"]

        best_kw_hits = 0
        best_rule: tuple[str, list[str], list[str]] | None = None
        for ev_type, keywords, default_phases in EVENT_KEYWORD_RULES:
            hits = sum(corpus.count(kw) for kw in keywords)
            if hits > best_kw_hits:
                best_kw_hits = hits
                best_rule = (ev_type, keywords, default_phases)

        if best_rule and best_kw_hits >= 1:
            detected_type, _, phase_names = best_rule
            confidence = min(0.96, 0.80 + min(best_kw_hits, 8) * 0.02)
            reasoning = f"Auto-detected '{detected_type}' from folder/filename & scene cues ({best_kw_hits} matches) + session timeline."
        else:
            span_hours = 0.0
            if len(dates) >= 2:
                span_hours = (max(dates) - min(dates)).total_seconds() / 3600.0
            if dark_ratio >= 0.45:
                detected_type = "Concert & Stage"
                phase_names = ["01_Opening_Set", "02_Main_Stage", "03_Closeups", "04_Stage_Highlights"]
                confidence = 0.78
                reasoning = "Low-key stage/night lighting profile detected across frames."
            elif face_ratio >= 0.50 and group_ratio < 0.20:
                detected_type = "Portrait Session"
                phase_names = ["01_Look_1", "02_Look_2", "03_Closeups", "04_Hero_Portraits"]
                confidence = 0.82
                reasoning = f"High portrait presence ({int(face_ratio * 100)}% of photos contain faces)."
            elif group_ratio >= 0.25 and span_hours >= 2.0:
                detected_type = "Wedding / Celebration"
                phase_names = ["01_Preparation", "02_Main_Event", "03_Group_Portraits", "04_Highlights"]
                confidence = 0.80
                reasoning = f"Multi-hour timeline ({span_hours:.1f}h) with frequent group portraits."
            elif face_ratio < 0.20:
                detected_type = "Travel & Outdoor"
                phase_names = ["01_Start", "02_Exploration", "03_Scenery", "04_Best_Shots"]
                confidence = 0.76
                reasoning = "Environmental, landscape, and architectural framing detected."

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
        highlight_count = (
            max(1, min(len(non_rejected), max(picks, int(round(len(non_rejected) * 0.25)))))
            if non_rejected
            else 0
        )
        highlight_ids = {int(p["id"]) for p in scored[:highlight_count]}

        phase_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        highlight_folder = phase_names[-1]
        for p in non_rejected:
            if int(p["id"]) in highlight_ids:
                phase_buckets[highlight_folder].append(p)

        chronological_rest = [p for p in non_rejected if int(p["id"]) not in highlight_ids]
        main_phases = phase_names[:-1] if len(phase_names) > 1 else [phase_names[0]]
        n_rest = len(chronological_rest)
        for idx, p in enumerate(chronological_rest):
            bucket_idx = min(len(main_phases) - 1, int((idx / max(n_rest, 1)) * len(main_phases)))
            phase_buckets[main_phases[bucket_idx]].append(p)

        if rejected_photos:
            phase_buckets["99_Rejected_Review"] = rejected_photos

        ordered_folders = [fn for fn in phase_names if phase_buckets.get(fn)]
        if phase_buckets.get("99_Rejected_Review"):
            ordered_folders.append("99_Rejected_Review")

        phases_payload = []
        for folder_name in ordered_folders:
            bucket = phase_buckets[folder_name]
            label = re.sub(r"^\d+_", "", folder_name).replace("_", " ")
            phases_payload.append(
                {
                    "folder_name": folder_name,
                    "label": label,
                    "photo_count": len(bucket),
                    "photo_ids": [int(p["id"]) for p in bucket],
                    "sample_photo_ids": [int(p["id"]) for p in bucket[:4]],
                }
            )

        date_prefix = min(dates).strftime("%Y-%m-%d") if dates else datetime.now().strftime("%Y-%m-%d")
        slug = re.sub(r"[^A-Za-z0-9]+", "_", detected_type).strip("_")
        suggested_event_name = f"{date_prefix}_{slug}"

        most_common_parent = folder_counter.most_common(1)[0][0] if folder_counter else str(Path.home() / "Pictures")
        target_root_suggestion = str(Path(most_common_parent).parent / "FrameVault_Organized")

        return {
            "empty": False,
            "total_photos": total,
            "detected_event_type": detected_type,
            "confidence": round(confidence, 2),
            "reasoning": reasoning,
            "suggested_event_name": suggested_event_name,
            "target_root_suggestion": target_root_suggestion,
            "phases": phases_payload,
            "summary": {
                "total": total,
                "picks": picks,
                "rejected": rejected,
                "highlights": len(highlight_ids),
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
    ) -> dict[str, Any]:
        """Physically create event + phase folders and COPY/MOVE photos safely."""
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
        for phase in phases:
            folder_seg = validate_safe_folder_segment(str(phase.get("folder_name") or ""))
            if folder_seg == "99_Rejected_Review" and not include_rejected:
                continue
            pids = [int(pid) for pid in (phase.get("photo_ids") or [])]
            if pids:
                all_items.append((folder_seg, pids))
                total_photo_ids.extend(pids)

        if not total_photo_ids:
            raise ValueError("No photos selected to organize.")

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

        for folder_seg, pids in all_items:
            phase_dir = ensure_within_directory(event_dir, event_dir / folder_seg)
            phase_dir.mkdir(parents=True, exist_ok=True)
            result = self.org_engine.execute_batch(
                photo_ids=pids,
                destination_root=str(event_dir),
                operation=operation,
                confirm_move=confirm_move,
                naming_template="{orig}",
                subfolder=folder_seg,
                event_name=safe_event_name,
                event_phase=folder_seg,
            )
            batch_ids.append(result["batch_id"])
            count = int(result.get("executed_count", len(result.get("executed", []))))
            total_processed += count
            if result.get("errors"):
                errors.extend(str(e) for e in result["errors"])
            created_folders.append(
                {
                    "folder_name": folder_seg,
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
