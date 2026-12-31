"""Library search, multi-condition filtering, Manual Collections, and Smart Collections (Phase 4)."""

from __future__ import annotations

import json
from typing import Any

from backend.core.database import CatalogDatabase, utc_now_iso

DEFAULT_SMART_COLLECTIONS: list[dict[str, Any]] = [
    {"name": "All 5-Star Photographs", "rules": {"min_rating": 5}},
    {"name": "All RAW Photographs", "rules": {"raw_only": True}},
    {"name": "All Picks", "rules": {"flag": "pick"}},
    {"name": "Unreviewed Photos", "rules": {"flag": "unflagged", "max_rating": 0}},
    {"name": "Missing Camera Metadata", "rules": {"missing_metadata": True}},
]


def build_photo_query_clauses(filters: dict[str, Any]) -> tuple[str, list[Any]]:
    """Build parameterized SQL WHERE clauses from structured filter criteria."""
    clauses: list[str] = ["1=1"]
    params: list[Any] = []

    view = filters.get("view")
    if view == "picks":
        clauses.append("p.flag = 'pick'")
    elif view == "rejected":
        clauses.append("p.flag = 'reject'")
    elif view == "unreviewed":
        clauses.append("p.flag = 'unflagged' AND p.rating = 0")
    elif view == "five_star":
        clauses.append("p.rating = 5")
    elif view == "favorites":
        clauses.append("p.flag = 'pick' AND p.rating >= 4")
    elif view == "raw":
        clauses.append("p.is_raw = 1")
    elif view == "missing":
        clauses.append("p.is_missing = 1")
    elif view == "duplicates":
        clauses.append(
            "p.sha256 IN (SELECT sha256 FROM photos WHERE sha256 IS NOT NULL GROUP BY sha256 HAVING COUNT(*) > 1)"
        )

    if filters.get("search"):
        like = f"%{filters['search']}%"
        clauses.append(
            "(p.filename LIKE ? OR m.camera_model LIKE ? OR m.lens_model LIKE ? OR m.keywords_json LIKE ? OR m.caption LIKE ?)"
        )
        params.extend([like, like, like, like, like])

    if filters.get("folder"):
        clauses.append("p.directory_path = ?")
        params.append(filters["folder"])

    if filters.get("flag"):
        clauses.append("p.flag = ?")
        params.append(filters["flag"])

    if filters.get("min_rating") is not None:
        clauses.append("p.rating >= ?")
        params.append(int(filters["min_rating"]))

    if filters.get("max_rating") is not None:
        clauses.append("p.rating <= ?")
        params.append(int(filters["max_rating"]))

    if filters.get("color_label"):
        clauses.append("p.color_label = ?")
        params.append(filters["color_label"])

    if filters.get("raw_only"):
        clauses.append("p.is_raw = 1")

    if filters.get("extension"):
        ext = str(filters["extension"]).lower()
        if not ext.startswith("."):
            ext = "." + ext
        clauses.append("p.extension = ?")
        params.append(ext)

    if filters.get("camera"):
        clauses.append("(m.camera_model LIKE ? OR m.camera_make LIKE ?)")
        cam_like = f"%{filters['camera']}%"
        params.extend([cam_like, cam_like])

    if filters.get("lens"):
        clauses.append("m.lens_model LIKE ?")
        params.append(f"%{filters['lens']}%")

    if filters.get("keyword"):
        clauses.append("m.keywords_json LIKE ?")
        params.append(f"%{filters['keyword']}%")

    if filters.get("min_iso") is not None:
        clauses.append("m.iso >= ?")
        params.append(int(filters["min_iso"]))

    if filters.get("max_iso") is not None:
        clauses.append("m.iso <= ?")
        params.append(int(filters["max_iso"]))

    if filters.get("date_from"):
        clauses.append("COALESCE(m.captured_at, p.imported_at) >= ?")
        params.append(str(filters["date_from"]))

    if filters.get("date_to"):
        clauses.append("COALESCE(m.captured_at, p.imported_at) <= ?")
        params.append(str(filters["date_to"]) + "Z")

    if filters.get("missing_metadata"):
        clauses.append("(m.camera_model IS NULL OR m.captured_at IS NULL)")

    if filters.get("ai_recommendation"):
        clauses.append("a.recommendation = ?")
        params.append(filters["ai_recommendation"])

    if filters.get("pair_mode") == "combined":
        clauses.append(
            "(p.pair_group_id IS NULL OR p.is_raw = 1 OR NOT EXISTS ("
            "SELECT 1 FROM photos p2 WHERE p2.pair_group_id = p.pair_group_id AND p2.is_raw = 1))"
        )

    return " AND ".join(clauses), params


class LibraryEngine:
    """Manages global search, manual collections, and rule-based smart collections."""

    def __init__(self, db: CatalogDatabase) -> None:
        self.db = db
        self._ensure_default_smart_collections()

    def _ensure_default_smart_collections(self) -> None:
        existing = self.db.query_one("SELECT COUNT(*) AS cnt FROM collections WHERE collection_type = 'smart'")
        if existing and existing["cnt"] > 0:
            return
        now = utc_now_iso()
        with self.db.transaction() as conn:
            for item in DEFAULT_SMART_COLLECTIONS:
                conn.execute(
                    "INSERT INTO collections (name, collection_type, rules_json, created_at) VALUES (?, 'smart', ?, ?)",
                    (item["name"], json.dumps(item["rules"]), now),
                )

    def search_photos(
        self,
        filters: dict[str, Any],
        sort_by: str = "captured_desc",
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        where_sql, params = build_photo_query_clauses(filters)

        order_map = {
            "captured_desc": "COALESCE(m.captured_at, p.imported_at) DESC, p.id DESC",
            "captured_asc": "COALESCE(m.captured_at, p.imported_at) ASC, p.id ASC",
            "filename_asc": "p.filename ASC",
            "rating_desc": "p.rating DESC, p.id DESC",
            "imported_desc": "p.imported_at DESC, p.id DESC",
        }
        order_sql = order_map.get(sort_by, order_map["captured_desc"])

        total_row = self.db.query_one(
            f"""
            SELECT COUNT(*) AS cnt
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            WHERE {where_sql}
            """,
            tuple(params),
        )
        items = self.db.query_all(
            f"""
            SELECT
                p.id, p.original_path, p.filename, p.directory_path, p.extension,
                p.file_size, p.sha256, p.dhash, p.is_raw, p.pair_group_id,
                p.preview_source, p.width, p.height, p.orientation,
                p.flag, p.rating, p.color_label, p.is_missing, p.imported_at,
                m.camera_make, m.camera_model, m.lens_model, m.aperture,
                m.shutter_speed, m.iso, m.focal_length, m.captured_at,
                m.copyright, m.photographer, m.caption, m.keywords_json,
                a.sharpness_score, a.exposure_status, a.recommendation AS ai_recommendation, a.reasoning AS ai_reasoning
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            tuple(params + [limit, offset]),
        )
        return {"total": total_row["cnt"] if total_row else 0, "items": items}

    def list_collections(self) -> list[dict[str, Any]]:
        rows = self.db.query_all("SELECT * FROM collections ORDER BY collection_type DESC, name ASC")
        result: list[dict[str, Any]] = []
        for r in rows:
            if r["collection_type"] == "smart":
                rules = json.loads(r["rules_json"] or "{}")
                count = self.search_photos(rules, limit=1)["total"]
                result.append({**r, "rules": rules, "photo_count": count})
            else:
                cnt_row = self.db.query_one(
                    "SELECT COUNT(*) AS cnt FROM collection_photos WHERE collection_id = ?",
                    (r["id"],),
                )
                result.append({**r, "rules": None, "photo_count": cnt_row["cnt"] if cnt_row else 0})
        return result

    def create_collection(
        self,
        name: str,
        collection_type: str = "manual",
        rules: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if collection_type not in ("manual", "smart"):
            raise ValueError("collection_type must be 'manual' or 'smart'")
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO collections (name, collection_type, rules_json, created_at) VALUES (?, ?, ?, ?)",
                (name.strip(), collection_type, json.dumps(rules or {}) if collection_type == "smart" else None, now),
            )
            cid = int(cur.lastrowid)
        return self.db.query_one("SELECT * FROM collections WHERE id = ?", (cid,)) or {}

    def add_photos_to_collection(self, collection_id: int, photo_ids: list[int]) -> dict[str, Any]:
        with self.db.transaction() as conn:
            for idx, pid in enumerate(photo_ids):
                conn.execute(
                    "INSERT OR IGNORE INTO collection_photos (collection_id, photo_id, sort_order) VALUES (?, ?, ?)",
                    (collection_id, pid, idx),
                )
        cnt = self.db.query_one(
            "SELECT COUNT(*) AS cnt FROM collection_photos WHERE collection_id = ?", (collection_id,)
        )
        return {"collection_id": collection_id, "photo_count": cnt["cnt"] if cnt else 0}

    def get_collection_photos(self, collection_id: int, limit: int = 500, offset: int = 0) -> dict[str, Any]:
        col = self.db.query_one("SELECT * FROM collections WHERE id = ?", (collection_id,))
        if not col:
            raise ValueError("Collection not found")
        if col["collection_type"] == "smart":
            rules = json.loads(col["rules_json"] or "{}")
            return self.search_photos(rules, limit=limit, offset=offset)

        items = self.db.query_all(
            """
            SELECT p.*, m.camera_make, m.camera_model, m.lens_model, m.aperture,
                   m.shutter_speed, m.iso, m.focal_length, m.captured_at
            FROM collection_photos cp
            JOIN photos p ON p.id = cp.photo_id
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            WHERE cp.collection_id = ?
            ORDER BY cp.sort_order ASC, p.id ASC
            LIMIT ? OFFSET ?
            """,
            (collection_id, limit, offset),
        )
        return {"total": len(items), "items": items}
