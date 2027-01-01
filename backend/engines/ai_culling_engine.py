"""Professional 10-Category Explainable AI Photo Culling Engine for FrameVault v3.0.

Groups real analyzed photographs into 10 actionable diagnostic categories with
clear, human-readable explanations, confidence scores, technical measurements,
and burst/duplicate peer references.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from backend.core.database import CatalogDatabase
from backend.engines.ai_engine import AIAnalysisEngine
from backend.engines.curation_engine import CurationEngine

CULLING_CATEGORIES: list[dict[str, str]] = [
    {"id": "recommended_picks", "label": "Recommended Picks", "group": "keep", "desc": "Technically sharp, well-exposed, and visually strong."},
    {"id": "best_in_group", "label": "Best in Group", "group": "keep", "desc": "Sharpest, highest-scoring photo from each burst or similar sequence."},
    {"id": "potential_keepers", "label": "Potential Keepers", "group": "review", "desc": "Solid photographs worth a quick manual check."},
    {"id": "out_of_focus", "label": "Out of Focus", "group": "issue", "desc": "Significant focus or sharpness deficit detected."},
    {"id": "motion_blur", "label": "Motion Blur", "group": "issue", "desc": "Directional blur or camera shake detected."},
    {"id": "poor_exposure", "label": "Poor Exposure", "group": "issue", "desc": "Underexposed shadows or blown highlights detected."},
    {"id": "closed_eyes", "label": "Closed Eyes / Expressions", "group": "issue", "desc": "Detected subjects with closed eyes or blinking."},
    {"id": "near_duplicates", "label": "Near Duplicates", "group": "duplicate", "desc": "Visually similar shots grouped with their sharper peer."},
    {"id": "suspected_duplicates", "label": "Suspected Duplicates", "group": "duplicate", "desc": "Exact or near-identical redundant files."},
    {"id": "uncertain", "label": "Uncertain (Review)", "group": "review", "desc": "Low AI confidence — manual photographer decision recommended."},
]


class AICullingEngine:
    def __init__(
        self,
        db: CatalogDatabase,
        ai_engine: AIAnalysisEngine,
        curation_engine: CurationEngine,
    ) -> None:
        self.db = db
        self.ai_engine = ai_engine
        self.curation_engine = curation_engine

    def run_full_cull_analysis(self, photo_ids: list[int] | None = None, force: bool = False) -> dict[str, Any]:
        """Run local AI analysis on unanalyzed photos (or all if force=True), then return full 10-category breakdown."""
        if force:
            self.ai_engine.analyze_photos(photo_ids=photo_ids)
        else:
            if photo_ids:
                placeholders = ",".join("?" for _ in photo_ids)
                unanalyzed = self.db.query_all(
                    f"""
                    SELECT p.id FROM photos p
                    LEFT JOIN ai_analysis a ON a.photo_id = p.id
                    WHERE p.id IN ({placeholders}) AND a.photo_id IS NULL
                    """,
                    tuple(photo_ids),
                )
            else:
                unanalyzed = self.db.query_all(
                    """
                    SELECT p.id FROM photos p
                    LEFT JOIN ai_analysis a ON a.photo_id = p.id
                    WHERE a.photo_id IS NULL
                    """
                )
            if unanalyzed:
                self.ai_engine.analyze_photos(photo_ids=[int(r["id"]) for r in unanalyzed])

        return self.get_culling_overview()

    def get_culling_overview(self) -> dict[str, Any]:
        """Compute all 10 actionable AI culling categories and per-photo explanations."""
        rows = self.db.query_all(
            """
            SELECT
                p.id, p.filename, p.original_path, p.directory_path, p.extension,
                p.is_raw, p.file_size, p.width, p.height, p.sha256, p.dhash,
                p.flag, p.rating, p.color_label,
                m.camera_model, m.lens_model, m.captured_at, m.iso, m.aperture, m.shutter_speed,
                a.technical_score, a.sharpness_score, a.exposure_status, a.focus_status,
                a.composition_score, a.noise_level, a.face_count, a.closed_eyes_detected,
                a.recommendation, a.reasoning, a.scene_tags_json, a.analyzed_at
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            ORDER BY COALESCE(m.captured_at, p.imported_at) DESC, p.id DESC
            """
        )

        if not rows:
            return {
                "total_photos": 0,
                "analyzed_count": 0,
                "categories": [{**c, "count": 0, "photo_ids": []} for c in CULLING_CATEGORIES],
                "items": [],
            }

        by_id = {int(r["id"]): r for r in rows}

        # 1. Exact duplicate map (sha256)
        sha_groups: dict[str, list[int]] = defaultdict(list)
        for r in rows:
            if r.get("sha256"):
                sha_groups[str(r["sha256"])].append(int(r["id"]))

        exact_dup_peers: dict[int, list[int]] = {}
        suspected_dup_ids: set[int] = set()
        for sha, pids in sha_groups.items():
            if len(pids) >= 2:
                # Keep the first (or highest-rated) as primary; mark redundant copies
                ordered = sorted(
                    pids,
                    key=lambda pid: (
                        int(by_id[pid].get("rating") or 0),
                        float(by_id[pid].get("technical_score") or 0.0),
                        -pid,
                    ),
                    reverse=True,
                )
                primary = ordered[0]
                for dup_id in ordered[1:]:
                    suspected_dup_ids.add(dup_id)
                    exact_dup_peers[dup_id] = [primary]

        # 2. Near-duplicate / burst groups via CurationEngine
        near_data = self.curation_engine.find_near_duplicates()
        near_groups = near_data.get("groups", []) if isinstance(near_data, dict) else []
        best_in_group_ids: set[int] = set()
        near_dup_better_peer: dict[int, dict[str, Any]] = {}
        related_peers: dict[int, list[int]] = defaultdict(list)

        for grp in near_groups:
            members = grp.get("photos", [])
            if len(members) < 2:
                continue
            member_ids = [int(m["id"]) for m in members if int(m["id"]) in by_id]
            if len(member_ids) < 2:
                continue
            ranked = sorted(
                member_ids,
                key=lambda pid: (
                    float(by_id[pid].get("sharpness_score") or 0.0),
                    float(by_id[pid].get("technical_score") or 0.0),
                    -int(by_id[pid].get("closed_eyes_detected") or 0),
                ),
                reverse=True,
            )
            winner_id = ranked[0]
            best_in_group_ids.add(winner_id)
            for pid in ranked:
                related_peers[pid] = [other for other in ranked if other != pid][:5]
            for loser_id in ranked[1:]:
                near_dup_better_peer[loser_id] = {
                    "id": winner_id,
                    "filename": by_id[winner_id]["filename"],
                    "sharpness": float(by_id[winner_id].get("sharpness_score") or 0.0),
                }

        cat_members: dict[str, list[int]] = {c["id"]: [] for c in CULLING_CATEGORIES}
        items: list[dict[str, Any]] = []
        analyzed_count = 0

        for r in rows:
            pid = int(r["id"])
            analyzed = r.get("technical_score") is not None
            if analyzed:
                analyzed_count += 1

            tech = float(r.get("technical_score") if r.get("technical_score") is not None else 0.5)
            sharp = float(r.get("sharpness_score") if r.get("sharpness_score") is not None else 0.5)
            comp = float(r.get("composition_score") if r.get("composition_score") is not None else 0.5)
            noise = float(r.get("noise_level") if r.get("noise_level") is not None else 0.2)
            exp_status = str(r.get("exposure_status") or "balanced").lower()
            focus_status = str(r.get("focus_status") or "acceptable").lower()
            closed_eyes = bool(r.get("closed_eyes_detected"))
            face_count = int(r.get("face_count") or 0)

            cats: list[str] = []
            reasons: list[str] = []
            ai_rec = "review"
            confidence = 0.72

            # Diagnostic issue checks (a photo can belong to multiple categories)
            if analyzed and (sharp < 0.32 or focus_status in {"blurry", "out_of_focus", "soft"}):
                cats.append("out_of_focus")
                reasons.append("Main subject appears significantly out of focus.")

            if analyzed and (sharp < 0.42 and noise > 0.45):
                cats.append("motion_blur")
                reasons.append("Motion blur or camera shake detected across high-frequency edges.")

            if analyzed and exp_status in {"underexposed", "overexposed", "dark", "blown", "poor"}:
                cats.append("poor_exposure")
                reasons.append(f"Exposure issue detected ({exp_status.replace('_', ' ')}).")

            if analyzed and closed_eyes:
                cats.append("closed_eyes")
                reasons.append("Detected subject appears to have closed eyes or blinking.")

            if pid in suspected_dup_ids:
                cats.append("suspected_duplicates")
                primary_id = exact_dup_peers[pid][0]
                reasons.append(f"Identical duplicate of {by_id[primary_id]['filename']}.")

            if pid in near_dup_better_peer:
                cats.append("near_duplicates")
                peer = near_dup_better_peer[pid]
                reasons.append(f"Similar to {peer['filename']}, which has stronger sharpness.")

            if pid in best_in_group_ids:
                cats.append("best_in_group")

            # Primary recommendation & confidence
            has_hard_issue = any(c in cats for c in ("out_of_focus", "motion_blur", "closed_eyes", "suspected_duplicates"))
            if not analyzed:
                cats.append("uncertain")
                ai_rec = "review"
                confidence = 0.40
                explanation = "Review manually: Photo has not been analyzed by AI yet."
            elif has_hard_issue or (pid in near_dup_better_peer and sharp < 0.55):
                ai_rec = "reject"
                confidence = 0.88 if ("out_of_focus" in cats or "suspected_duplicates" in cats) else 0.79
                explanation = "Reject recommendation: " + " ".join(reasons)
            elif tech >= 0.65 and sharp >= 0.50 and "poor_exposure" not in cats:
                cats.append("recommended_picks")
                ai_rec = "keep"
                confidence = min(0.96, round(0.75 + tech * 0.2, 2))
                extra = " Best frame in its burst group." if pid in best_in_group_ids else ""
                explanation = f"Keep recommendation: Sharp subject, balanced exposure, and strong composition.{extra}"
            elif tech >= 0.48 and not has_hard_issue:
                cats.append("potential_keepers")
                ai_rec = "review"
                confidence = 0.68
                explanation = (
                    "Review manually: " + " ".join(reasons)
                    if reasons
                    else "Potential keeper: Acceptable technical quality worth manual review."
                )
            else:
                cats.append("uncertain")
                ai_rec = "review"
                confidence = 0.52
                explanation = (
                    "Review manually: AI confidence is low due to lighting or ambiguous focus."
                    if not reasons
                    else "Review manually: " + " ".join(reasons)
                )

            for cid in cats:
                cat_members[cid].append(pid)

            conf_label = "High" if confidence >= 0.80 else ("Medium" if confidence >= 0.62 else "Low")
            items.append(
                {
                    "id": pid,
                    "filename": r["filename"],
                    "original_path": r["original_path"],
                    "directory_path": r["directory_path"],
                    "is_raw": bool(r["is_raw"]),
                    "flag": r["flag"],
                    "rating": int(r["rating"] or 0),
                    "color_label": r["color_label"],
                    "camera_model": r.get("camera_model"),
                    "ai_recommendation": ai_rec,
                    "confidence": round(confidence, 2),
                    "confidence_label": conf_label,
                    "explanation": explanation,
                    "categories": cats,
                    "related_photo_ids": related_peers.get(pid, exact_dup_peers.get(pid, [])),
                    "metrics": {
                        "technical": round(tech * 100),
                        "sharpness": round(sharp * 100),
                        "composition": round(comp * 100),
                        "noise": round(noise * 100),
                        "exposure": exp_status,
                        "focus": focus_status,
                        "faces": face_count,
                        "closed_eyes": closed_eyes,
                    },
                }
            )

        categories_out = [
            {
                **c,
                "count": len(cat_members[c["id"]]),
                "photo_ids": cat_members[c["id"]],
            }
            for c in CULLING_CATEGORIES
        ]

        return {
            "total_photos": len(rows),
            "analyzed_count": analyzed_count,
            "categories": categories_out,
            "items": items,
        }
