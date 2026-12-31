"""Story-based photo curation & cross-event Portfolio Intelligence engine (Phase 7)."""

from __future__ import annotations

import json
from typing import Any

from backend.core.database import CatalogDatabase, utc_now_iso
from backend.engines.ai_engine import cosine_similarity
from backend.engines.library_engine import LibraryEngine

STORY_CATEGORIES: list[tuple[str, str]] = [
    ("establishing", "Establishing Shots"),
    ("preparation", "Preparation"),
    ("main_action", "Main Action"),
    ("reactions", "Reactions"),
    ("details", "Details"),
    ("interactions", "Interactions"),
    ("behind_the_scenes", "Behind the Scenes"),
    ("closing", "Closing Moments"),
]

STORY_EXPLANATIONS: dict[str, str] = {
    "establishing": "Establishes the venue, scale, and atmosphere of the event.",
    "preparation": "Builds anticipation by showing setup and behind-the-curtain readiness.",
    "main_action": "Anchors the core highlight and primary subject of the event.",
    "reactions": "Adds emotional resonance through audience or participant responses.",
    "details": "Provides visual texture and pacing between wider scenes.",
    "interactions": "Captures human connection and candid interpersonal moments.",
    "behind_the_scenes": "Reveals authentic crew, backstage, and candid context.",
    "closing": "Brings narrative closure with finale or group commemorative moments.",
}


def _infer_story_category(photo: dict[str, Any], phase_folder: str) -> str:
    pf = (phase_folder or "").upper()
    tags = set(json.loads(photo.get("scene_tags_json") or "[]"))
    faces = int(photo.get("face_count") or 0)

    if any(k in pf for k in ("CLOSING", "GROUP", "FINALE")):
        return "closing"
    if any(k in pf for k in ("BEHIND", "BACKSTAGE")):
        return "behind_the_scenes"
    if any(k in pf for k in ("PREP", "SETUP", "SOUNDCHECK", "PRE-EVENT", "REGISTRATION")):
        return "preparation"
    if any(k in pf for k in ("DETAIL", "ATMOSPHERE")) or "detail_closeup" in tags:
        return "details"
    if any(k in pf for k in ("AUDIENCE", "CROWD")) or faces >= 4:
        return "reactions"
    if any(k in pf for k in ("INTERACTION", "CANDID", "NETWORKING", "FAMILY", "RECEPTION")) or (2 <= faces <= 3):
        return "interactions"
    if any(k in pf for k in ("VENUE", "OPENING", "DOORS")) or "architecture_venue" in tags or "landscape" in tags:
        return "establishing"
    return "main_action"


class StoryPortfolioEngine:
    """Provides 8-beat story coverage, narrative sequence curation, and Portfolio Intelligence."""

    def __init__(self, db: CatalogDatabase, library_engine: LibraryEngine) -> None:
        self.db = db
        self.library = library_engine

    def analyze_event_story(self, event_id: int) -> dict[str, Any]:
        """Classify event photos into the 8 story categories, compute coverage dashboard,
        and build a recommended narrative sequence with explanations.
        """
        rows = self.db.query_all(
            """
            SELECT ep.photo_id, ep.phase_id, ep.suggested_phase_id, ep.story_category,
                   ph.folder_name, ph.name AS phase_name,
                   p.filename, p.flag, p.rating, p.is_raw,
                   m.captured_at,
                   a.technical_score, a.composition_score, a.face_count, a.scene_tags_json
            FROM event_photos ep
            JOIN photos p ON p.id = ep.photo_id
            LEFT JOIN event_phases ph ON ph.id = COALESCE(ep.phase_id, ep.suggested_phase_id)
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            WHERE ep.event_id = ?
            ORDER BY COALESCE(m.captured_at, p.imported_at) ASC, p.id ASC
            """,
            (event_id,),
        )

        by_cat: dict[str, list[dict[str, Any]]] = {key: [] for key, _ in STORY_CATEGORIES}

        with self.db.transaction() as conn:
            for r in rows:
                cat = r.get("story_category") or _infer_story_category(r, r.get("folder_name") or "")
                if cat not in by_cat:
                    cat = "main_action"
                conn.execute(
                    "UPDATE event_photos SET story_category = ? WHERE event_id = ? AND photo_id = ?",
                    (cat, event_id, r["photo_id"]),
                )
                quality = (
                    (r.get("rating") or 0) * 15.0
                    + (20.0 if r.get("flag") == "pick" else (-25.0 if r.get("flag") == "reject" else 0.0))
                    + (r.get("technical_score") or 50.0) * 0.4
                    + (r.get("composition_score") or 50.0) * 0.3
                )
                by_cat[cat].append({**r, "story_category": cat, "narrative_score": round(quality, 1)})

        coverage: list[dict[str, Any]] = []
        recommended_sequence: list[dict[str, Any]] = []

        for key, label in STORY_CATEGORIES:
            members = sorted(by_cat[key], key=lambda x: x["narrative_score"], reverse=True)
            cnt = len(members)
            status = "strong" if cnt >= 2 else ("limited" if cnt == 1 else "missing")
            coverage.append({"category": key, "label": label, "count": cnt, "status": status})

            if members:
                top = members[0]
                recommended_sequence.append({
                    "step": len(recommended_sequence) + 1,
                    "photo_id": top["photo_id"],
                    "filename": top["filename"],
                    "category": key,
                    "category_label": label,
                    "narrative_score": top["narrative_score"],
                    "why": STORY_EXPLANATIONS[key],
                })

        return {
            "event_id": event_id,
            "total_event_photos": len(rows),
            "coverage": coverage,
            "recommended_sequence": recommended_sequence,
        }

    def create_curated_event_collection(self, event_id: int, preset: str) -> dict[str, Any]:
        """Create a virtual curated collection (zero file duplication) for an event."""
        ev = self.db.query_one("SELECT name FROM events WHERE id = ?", (event_id,))
        if not ev:
            raise ValueError("Event not found")

        story = self.analyze_event_story(event_id)
        rows = self.db.query_all(
            """
            SELECT ep.photo_id, ep.story_category, p.flag, p.rating, a.technical_score, a.composition_score
            FROM event_photos ep
            JOIN photos p ON p.id = ep.photo_id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            WHERE ep.event_id = ?
            ORDER BY p.rating DESC, COALESCE(a.technical_score, 0) DESC
            """,
            (event_id,),
        )

        preset_titles = {
            "full_documentation": "Full Event Documentation",
            "best_of_event": "Best of Event",
            "social_media": "Social Media Selection",
            "press_media": "Press / Media Selection",
            "portfolio": "Portfolio Selection",
            "behind_the_scenes": "Behind-the-Scenes Collection",
            "storytelling_sequence": "Storytelling Sequence",
        }
        if preset not in preset_titles:
            raise ValueError(f"Unknown curated collection preset: {preset}")

        if preset == "storytelling_sequence":
            selected_ids = [item["photo_id"] for item in story["recommended_sequence"]]
        elif preset == "full_documentation":
            selected_ids = [r["photo_id"] for r in rows if r["flag"] != "reject"]
        elif preset == "best_of_event":
            selected_ids = [r["photo_id"] for r in rows if r["flag"] == "pick" or r["rating"] >= 4][:30]
        elif preset == "social_media":
            selected_ids = [r["photo_id"] for r in rows if r["flag"] != "reject"][:15]
        elif preset == "press_media":
            selected_ids = [r["photo_id"] for r in rows if r["flag"] != "reject" and r["story_category"] in ("establishing", "main_action", "reactions", "closing")][:20]
        elif preset == "portfolio":
            selected_ids = [r["photo_id"] for r in rows if r["rating"] == 5 or ((r.get("composition_score") or 0) >= 65 and (r.get("technical_score") or 0) >= 65)][:12]
        else:  # behind_the_scenes
            selected_ids = [r["photo_id"] for r in rows if r["story_category"] in ("behind_the_scenes", "preparation")]

        col_name = f"{ev['name']} — {preset_titles[preset]}"
        col = self.library.create_collection(col_name, collection_type="manual")
        with self.db.transaction() as conn:
            conn.execute("UPDATE collections SET event_id = ? WHERE id = ?", (event_id, col["id"]))
        res = self.library.add_photos_to_collection(col["id"], selected_ids)
        return {"collection": col, "photo_count": res["photo_count"], "photo_ids": selected_ids}

    def get_portfolio_candidates(self, limit: int = 24) -> list[dict[str, Any]]:
        """Rank strongest photographs across all projects/folders for portfolio consideration."""
        rows = self.db.query_all(
            """
            SELECT p.id, p.filename, p.directory_path, p.flag, p.rating, p.is_raw, p.dhash,
                   m.camera_model, m.captured_at,
                   a.technical_score, a.sharpness_score, a.composition_score,
                   a.exposure_status, a.scene_tags_json, a.reasoning
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            WHERE p.is_missing = 0 AND p.flag != 'reject'
            """
        )

        candidates: list[dict[str, Any]] = []
        seen_dhashes: set[str] = set()
        for r in rows:
            tech = float(r.get("technical_score") or 50.0)
            comp = float(r.get("composition_score") or 50.0)
            rating_bonus = (r.get("rating") or 0) * 8.0
            pick_bonus = 10.0 if r.get("flag") == "pick" else 0.0
            uniqueness_penalty = 12.0 if (r.get("dhash") and r["dhash"] in seen_dhashes) else 0.0
            if r.get("dhash"):
                seen_dhashes.add(r["dhash"])

            portfolio_score = round(
                min(100.0, max(0.0, tech * 0.4 + comp * 0.4 + rating_bonus + pick_bonus - uniqueness_penalty)),
                1,
            )
            tags = json.loads(r.get("scene_tags_json") or "[]")
            suggested_bucket = (
                "Best Portraits" if "portrait" in tags
                else "Best Documentary" if "interactions" in tags or "crowd" in tags
                else "Best Event Photography"
            )
            candidates.append({
                "photo_id": r["id"],
                "filename": r["filename"],
                "directory_path": r["directory_path"],
                "rating": r["rating"],
                "flag": r["flag"],
                "portfolio_score": portfolio_score,
                "technical_score": tech,
                "composition_score": comp,
                "suggested_collection": suggested_bucket,
                "scene_tags": tags,
                "note": "Recommended candidate — photographer retains final decision.",
            })

        candidates.sort(key=lambda x: x["portfolio_score"], reverse=True)
        return candidates[:limit]

    def discover_cross_event_similar(self, photo_id: int, limit: int = 8) -> dict[str, Any]:
        """Find visually similar photographs from other projects/folders using 64-dim visual embeddings."""
        anchor = self.db.query_one(
            """
            SELECT p.id, p.filename, p.directory_path, a.embedding_json
            FROM photos p
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            WHERE p.id = ?
            """,
            (photo_id,),
        )
        if not anchor or not anchor.get("embedding_json"):
            return {"anchor_id": photo_id, "matches": [], "note": "Run AI analysis first to generate visual embeddings."}

        anchor_vec = json.loads(anchor["embedding_json"])
        others = self.db.query_all(
            """
            SELECT p.id, p.filename, p.directory_path, p.rating, p.flag, a.embedding_json, a.scene_tags_json
            FROM photos p
            JOIN ai_analysis a ON a.photo_id = p.id
            WHERE p.id != ? AND a.embedding_json IS NOT NULL
            """,
            (photo_id,),
        )

        scored: list[dict[str, Any]] = []
        for o in others:
            sim = cosine_similarity(anchor_vec, json.loads(o["embedding_json"]))
            scored.append({
                "photo_id": o["id"],
                "filename": o["filename"],
                "directory_path": o["directory_path"],
                "same_folder": o["directory_path"] == anchor["directory_path"],
                "similarity": sim,
                "rating": o["rating"],
                "scene_tags": json.loads(o.get("scene_tags_json") or "[]"),
            })

        # Prefer cross-folder/cross-event matches first, then highest similarity
        scored.sort(key=lambda x: (x["same_folder"], -x["similarity"]))
        return {"anchor_id": photo_id, "anchor_filename": anchor["filename"], "matches": scored[:limit]}
