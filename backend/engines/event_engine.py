"""Event project management, rundown schedule integration, AI event classification,
and visual timeline intelligence (Phase 5).
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from backend.core.database import CatalogDatabase, utc_now_iso
from backend.engines.organization_engine import OrganizationEngine, PREDEFINED_FOLDER_TEMPLATES


def _extract_hhmm(ts: str | None) -> int | None:
    """Convert a timestamp or HH:MM string into minutes since midnight."""
    if not ts:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})", str(ts))
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _parse_epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    cleaned = str(ts).strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y:%m:%dT%H:%M:%S"):
        try:
            return datetime.strptime(cleaned[:19], fmt).timestamp()
        except Exception:
            continue
    return None


def _phase_display_name(folder_name: str) -> str:
    return re.sub(r"^\d+_", "", folder_name).replace("-", " ").title()


class EventEngine:
    """Manages event projects, phase templates, rundown schedules, classification, and timelines."""

    def __init__(self, db: CatalogDatabase, org_engine: OrganizationEngine) -> None:
        self.db = db
        self.org_engine = org_engine

    def list_events(self) -> list[dict[str, Any]]:
        events = self.db.query_all("SELECT * FROM events ORDER BY event_date DESC, id DESC")
        for ev in events:
            cnt = self.db.query_one("SELECT COUNT(*) AS cnt FROM event_photos WHERE event_id = ?", (ev["id"],))
            ev["photo_count"] = cnt["cnt"] if cnt else 0
            ev["phases"] = self.db.query_all(
                "SELECT * FROM event_phases WHERE event_id = ? ORDER BY folder_order ASC",
                (ev["id"],),
            )
        return events

    def create_event(
        self,
        name: str,
        event_date: str | None = None,
        duration_hours: float | None = None,
        location: str | None = None,
        event_type: str = "default_event",
        description: str | None = None,
        photographer: str | None = None,
        root_folder: str | None = None,
        custom_phases: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        templates = self.org_engine.get_folder_templates()
        tpl_key = event_type if event_type in templates else "default_event"
        code_base = re.sub(r"[^A-Za-z0-9]+", "_", name.strip()).strip("_").upper()[:28] or "EVENT"
        stamp = (event_date or utc_now_iso()[:10]).replace("-", "")[:8]
        project_code = f"{code_base}_{stamp}"

        now = utc_now_iso()
        with self.db.transaction() as conn:
            # Ensure unique project_code
            existing = conn.execute("SELECT id FROM events WHERE project_code = ?", (project_code,)).fetchone()
            if existing:
                project_code = f"{project_code}_{now[11:19].replace(':', '')}"

            cur = conn.execute(
                """
                INSERT INTO events (
                    project_code, name, event_date, duration_hours, location,
                    event_type, description, photographer, root_folder, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_code, name.strip(), event_date, duration_hours, location,
                    tpl_key, description, photographer, root_folder, now,
                ),
            )
            event_id = int(cur.lastrowid)

            if custom_phases:
                for idx, ph in enumerate(custom_phases, start=1):
                    fname = ph.get("folder_name") or f"{idx:02d}_{ph['name'].upper().replace(' ', '-')}"
                    conn.execute(
                        """
                        INSERT INTO event_phases (event_id, folder_order, name, folder_name, start_time, end_time)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (event_id, idx, ph["name"], fname, ph.get("start_time"), ph.get("end_time")),
                    )
            else:
                for idx, folder_name in enumerate(templates[tpl_key], start=1):
                    conn.execute(
                        """
                        INSERT INTO event_phases (event_id, folder_order, name, folder_name)
                        VALUES (?, ?, ?, ?)
                        """,
                        (event_id, idx, _phase_display_name(folder_name), folder_name),
                    )

        return self.get_event(event_id) or {}

    def get_event(self, event_id: int) -> dict[str, Any] | None:
        ev = self.db.query_one("SELECT * FROM events WHERE id = ?", (event_id,))
        if not ev:
            return None
        ev["phases"] = self.db.query_all(
            "SELECT * FROM event_phases WHERE event_id = ? ORDER BY folder_order ASC",
            (event_id,),
        )
        ev["photos"] = self.db.query_all(
            """
            SELECT ep.phase_id, ep.suggested_phase_id, ep.classification_confidence, ep.story_category,
                   p.id, p.filename, p.original_path, p.is_raw, p.flag, p.rating, p.color_label,
                   m.camera_model, m.captured_at,
                   a.face_count, a.scene_tags_json, a.recommendation AS ai_recommendation
            FROM event_photos ep
            JOIN photos p ON p.id = ep.photo_id
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            WHERE ep.event_id = ?
            ORDER BY COALESCE(m.captured_at, p.imported_at) ASC, p.id ASC
            """,
            (event_id,),
        )
        return ev

    def update_rundown(self, event_id: int, rundown_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Update start_time/end_time or add/rename phases for an event rundown."""
        with self.db.transaction() as conn:
            for item in rundown_items:
                if item.get("id"):
                    conn.execute(
                        """
                        UPDATE event_phases
                        SET name = COALESCE(?, name),
                            folder_name = COALESCE(?, folder_name),
                            start_time = ?,
                            end_time = ?
                        WHERE id = ? AND event_id = ?
                        """,
                        (item.get("name"), item.get("folder_name"), item.get("start_time"), item.get("end_time"), item["id"], event_id),
                    )
                else:
                    max_ord = conn.execute(
                        "SELECT COALESCE(MAX(folder_order), 0) FROM event_phases WHERE event_id = ?", (event_id,)
                    ).fetchone()[0]
                    nxt = int(max_ord) + 1
                    fname = item.get("folder_name") or f"{nxt:02d}_{item['name'].upper().replace(' ', '-')}"
                    conn.execute(
                        """
                        INSERT INTO event_phases (event_id, folder_order, name, folder_name, start_time, end_time)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (event_id, nxt, item["name"], fname, item.get("start_time"), item.get("end_time")),
                    )
        return self.db.query_all("SELECT * FROM event_phases WHERE event_id = ? ORDER BY folder_order ASC", (event_id,))

    def add_photos_to_event(self, event_id: int, photo_ids: list[int]) -> dict[str, Any]:
        with self.db.transaction() as conn:
            for pid in photo_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO event_photos (event_id, photo_id) VALUES (?, ?)",
                    (event_id, pid),
                )
        cnt = self.db.query_one("SELECT COUNT(*) AS cnt FROM event_photos WHERE event_id = ?", (event_id,))
        return {"event_id": event_id, "photo_count": cnt["cnt"] if cnt else 0}

    def assign_photo_phase(self, event_id: int, photo_id: int, phase_id: int | None) -> dict[str, Any]:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE event_photos SET phase_id = ? WHERE event_id = ? AND photo_id = ?",
                (phase_id, event_id, photo_id),
            )
        return {"event_id": event_id, "photo_id": photo_id, "phase_id": phase_id}

    def classify_event_photos(self, event_id: int, mode: str = "assisted") -> dict[str, Any]:
        """Suggest event phases combining rundown schedule, AI visual/face/scene signals,
        and chronological progression — never relying solely on timestamps.

        - mode='assisted': populates `suggested_phase_id` & confidence for photographer approval.
        - mode='automatic': populates both `suggested_phase_id` and `phase_id` for unassigned photos.
        """
        ev = self.get_event(event_id)
        if not ev:
            raise ValueError("Event not found")
        phases = ev["phases"]
        photos = ev["photos"]
        if not phases or not photos:
            return {"event_id": event_id, "classified": 0, "suggestions": []}

        # Filter out output-only utility folders (SELECTS/EDITS/EXPORTS) from classification targets
        stage_phases = [
            p for p in phases
            if not any(tok in p["folder_name"].upper() for tok in ("SELECT", "EDIT", "EXPORT"))
        ] or phases

        suggestions: list[dict[str, Any]] = []
        total_photos = len(photos)

        with self.db.transaction() as conn:
            for idx, photo in enumerate(photos):
                tags = json.loads(photo.get("scene_tags_json") or "[]")
                faces = int(photo.get("face_count") or 0)
                capture_min = _extract_hhmm(photo.get("captured_at"))

                best_phase = stage_phases[0]
                best_score = -1.0
                best_reason = "chronological placement"

                for p_idx, ph in enumerate(stage_phases):
                    score = 0.0
                    reasons: list[str] = []
                    pname = ph["folder_name"].upper()

                    # 1. Rundown schedule match (context, not hard rule)
                    st = _extract_hhmm(ph.get("start_time"))
                    et = _extract_hhmm(ph.get("end_time"))
                    if capture_min is not None and st is not None:
                        if et is not None and st <= capture_min <= et:
                            score += 0.55
                            reasons.append(f"captured within rundown ({ph['start_time']}–{ph['end_time']})")
                        elif et is None and abs(capture_min - st) <= 45:
                            score += 0.45
                            reasons.append(f"near rundown start ({ph['start_time']})")

                    # 2. Visual & face content signals
                    if faces >= 5 and any(k in pname for k in ("GROUP", "AUDIENCE", "CROWD")):
                        score += 0.45
                        reasons.append(f"{faces} faces detected")
                    elif 1 <= faces <= 3 and any(k in pname for k in ("PORTRAIT", "SPEAKER", "COUPLE", "MAIN", "INTERACTION", "CANDID")):
                        score += 0.30
                        reasons.append(f"{faces} subject face(s)")
                    elif faces == 0 and "detail_closeup" in tags and any(k in pname for k in ("DETAIL", "ATMOSPHERE")):
                        score += 0.42
                        reasons.append("detail/close-up visual composition")
                    elif faces == 0 and "architecture_venue" in tags and any(k in pname for k in ("SETUP", "PREP", "VENUE", "PRE-EVENT")):
                        score += 0.42
                        reasons.append("empty venue / setup scene")

                    # 3. Relative chronological position fallback
                    rel_photo = idx / max(1, total_photos - 1) if total_photos > 1 else 0.5
                    rel_phase = p_idx / max(1, len(stage_phases) - 1) if len(stage_phases) > 1 else 0.5
                    prox = max(0.0, 1.0 - abs(rel_photo - rel_phase) * 2.0) * 0.25
                    score += prox

                    if score > best_score:
                        best_score = score
                        best_phase = ph
                        best_reason = "; ".join(reasons) if reasons else "chronological event progression"

                confidence = round(min(0.98, max(0.35, best_score)), 2)
                if mode == "automatic" and photo.get("phase_id") is None:
                    conn.execute(
                        """
                        UPDATE event_photos
                        SET suggested_phase_id = ?, phase_id = ?, classification_confidence = ?
                        WHERE event_id = ? AND photo_id = ?
                        """,
                        (best_phase["id"], best_phase["id"], confidence, event_id, photo["id"]),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE event_photos
                        SET suggested_phase_id = ?, classification_confidence = ?
                        WHERE event_id = ? AND photo_id = ?
                        """,
                        (best_phase["id"], confidence, event_id, photo["id"]),
                    )
                suggestions.append({
                    "photo_id": photo["id"],
                    "filename": photo["filename"],
                    "suggested_phase_id": best_phase["id"],
                    "suggested_phase_name": best_phase["name"],
                    "suggested_folder": best_phase["folder_name"],
                    "confidence": confidence,
                    "reason": best_reason,
                })

        return {"event_id": event_id, "mode": mode, "classified": len(suggestions), "suggestions": suggestions}

    def approve_all_suggestions(self, event_id: int) -> dict[str, Any]:
        """Batch-approve AI suggested event phases (Mode B assisted workflow)."""
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE event_photos
                SET phase_id = suggested_phase_id
                WHERE event_id = ? AND suggested_phase_id IS NOT NULL
                """,
                (event_id,),
            )
            return {"event_id": event_id, "approved": cur.rowcount}

    def get_event_timeline(self, event_id: int, gap_threshold_minutes: float = 30.0) -> dict[str, Any]:
        """Return chronological timeline segments + intelligence (gaps, missing phases, camera switches)."""
        ev = self.get_event(event_id)
        if not ev:
            raise ValueError("Event not found")

        phases_by_id = {p["id"]: p for p in ev["phases"]}
        photos = ev["photos"]
        counts_per_phase: dict[int, int] = {p["id"]: 0 for p in ev["phases"]}

        timeline_items: list[dict[str, Any]] = []
        time_gaps: list[dict[str, Any]] = []
        camera_switches = 0
        prev_epoch: float | None = None
        prev_cam: str | None = None

        for photo in photos:
            assigned_id = photo.get("phase_id") or photo.get("suggested_phase_id")
            if assigned_id in counts_per_phase:
                counts_per_phase[assigned_id] += 1

            ep = _parse_epoch(photo.get("captured_at"))
            if ep is not None and prev_epoch is not None:
                gap_min = round((ep - prev_epoch) / 60.0, 1)
                if gap_min >= gap_threshold_minutes:
                    time_gaps.append({
                        "after_photo": timeline_items[-1]["filename"],
                        "before_photo": photo["filename"],
                        "gap_minutes": gap_min,
                    })
            if ep is not None:
                prev_epoch = ep

            cam = photo.get("camera_model")
            if cam and prev_cam and cam != prev_cam:
                camera_switches += 1
            if cam:
                prev_cam = cam

            ph = phases_by_id.get(assigned_id) if assigned_id else None
            timeline_items.append({
                "photo_id": photo["id"],
                "filename": photo["filename"],
                "captured_at": photo.get("captured_at"),
                "phase_id": assigned_id,
                "phase_name": ph["name"] if ph else "Unassigned",
                "camera_model": cam,
                "rating": photo.get("rating", 0),
                "flag": photo.get("flag", "unflagged"),
            })

        missing_phases = [
            {"id": p["id"], "name": p["name"], "folder_name": p["folder_name"]}
            for p in ev["phases"]
            if counts_per_phase.get(p["id"], 0) == 0
            and not any(tok in p["folder_name"].upper() for tok in ("SELECT", "EDIT", "EXPORT"))
        ]

        return {
            "event": {"id": ev["id"], "name": ev["name"], "event_date": ev["event_date"], "location": ev["location"]},
            "total_photos": len(timeline_items),
            "timeline": timeline_items,
            "intelligence": {
                "large_time_gaps": time_gaps,
                "missing_phases": missing_phases,
                "camera_switches": camera_switches,
            },
        }
