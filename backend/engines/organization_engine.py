"""Physical file organization engine (Phase 4): folder templates, naming templates,
collision-safe dry-run preview, COPY-default execution, MOVE confirmation, and rollback.
"""

from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from backend.core.database import CatalogDatabase, utc_now_iso
from backend.core.security import (
    assert_not_symlink,
    check_sufficient_disk_space,
    ensure_within_directory,
    safe_render_naming_template,
    validate_safe_folder_segment,
)

PREDEFINED_FOLDER_TEMPLATES: dict[str, list[str]] = {
    "default_event": [
        "01_PRE-EVENT",
        "02_SETUP-PREPARATION",
        "03_GUEST-ARRIVAL",
        "04_OPENING",
        "05_MAIN-EVENT",
        "06_INTERACTIONS-CANDIDS",
        "07_DETAILS-ATMOSPHERE",
        "08_BEHIND-THE-SCENES",
        "09_CLOSING",
        "10_GROUP-PHOTOGRAPHS",
        "11_SELECTS",
        "12_EDITS",
        "13_EXPORTS",
    ],
    "concert": [
        "01_PRE-EVENT",
        "02_SOUNDCHECK",
        "03_BACKSTAGE",
        "04_DOORS-OPEN",
        "05_OPENING-ACT",
        "06_MAIN-PERFORMANCE",
        "07_AUDIENCE",
        "08_CROWD-INTERACTIONS",
        "09_CLOSING",
    ],
    "graduation": [
        "01_PREPARATION",
        "02_GUEST-ARRIVAL",
        "03_OPENING-CEREMONY",
        "04_MAIN-CEREMONY",
        "05_GRADUATE-PORTRAITS",
        "06_FAMILY-PORTRAITS",
        "07_GROUP-PHOTOS",
        "08_CLOSING",
    ],
    "wedding": [
        "01_PREPARATION",
        "02_CEREMONY",
        "03_COUPLE-PORTRAITS",
        "04_FAMILY",
        "05_RECEPTION",
        "06_CANDID",
        "07_DETAILS",
        "08_CLOSING",
    ],
    "conference": [
        "01_REGISTRATION",
        "02_OPENING",
        "03_KEYNOTE",
        "04_SESSIONS",
        "05_SPEAKERS",
        "06_NETWORKING",
        "07_AUDIENCE",
        "08_CLOSING",
    ],
    "campus_event": [
        "01_PREPARATION",
        "02_VENUE",
        "03_OPENING",
        "04_MAIN-ACTIVITIES",
        "05_PARTICIPANTS",
        "06_DOCUMENTATION",
        "07_BEHIND-THE-SCENES",
        "08_CLOSING",
    ],
}


def _sanitize_token(value: str | None, fallback: str = "Unknown") -> str:
    text = (value or "").strip()
    if not text:
        return fallback
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or fallback


def render_filename(
    template: str,
    photo: dict[str, Any],
    seq_num: int,
    event_name: str = "Event",
    event_phase: str = "General",
    location: str = "",
) -> str:
    """Render a safe filename from template tokens preserving original extension."""
    captured = str(photo.get("captured_at") or photo.get("imported_at") or "00000000")
    digits = re.findall(r"\d+", captured)
    date_tok = "".join(digits[:3])[:8] if len(digits) >= 3 else "00000000"
    time_tok = "".join(digits[3:6])[:6] if len(digits) >= 6 else "000000"

    orig_stem = Path(photo["filename"]).stem
    ext = photo["extension"]

    context = {
        "date": date_tok,
        "time": time_tok,
        "orig": _sanitize_token(orig_stem, "IMG"),
        "camera": _sanitize_token(photo.get("camera_model") or photo.get("camera_make"), "Camera"),
        "lens": _sanitize_token(photo.get("lens_model"), "Lens"),
        "location": _sanitize_token(location, "Location"),
        "event": _sanitize_token(event_name, "Event"),
        "phase": _sanitize_token(event_phase, "Phase"),
        "seq": seq_num,
    }
    rendered = safe_render_naming_template(template, context)
    return f"{rendered}{ext}"


class OrganizationEngine:
    """Physical folder templates, naming previews, safe COPY/MOVE execution, and rollback."""

    def __init__(self, db: CatalogDatabase) -> None:
        self.db = db

    def get_folder_templates(self) -> dict[str, list[str]]:
        row = self.db.query_one("SELECT value_json FROM app_settings WHERE key = 'custom_folder_templates'")
        custom = json.loads(row["value_json"]) if row else {}
        return {**PREDEFINED_FOLDER_TEMPLATES, **custom}

    def save_custom_template(self, template_name: str, folders: list[str]) -> dict[str, list[str]]:
        key_name = _sanitize_token(template_name).lower()
        row = self.db.query_one("SELECT value_json FROM app_settings WHERE key = 'custom_folder_templates'")
        custom = json.loads(row["value_json"]) if row else {}
        safe_folders = [validate_safe_folder_segment(f) for f in folders if f.strip()]
        custom[key_name] = [f for f in safe_folders if f]
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('custom_folder_templates', ?, ?)",
                (json.dumps(custom), utc_now_iso()),
            )
        return self.get_folder_templates()

    def create_folder_structure(self, root_dir: str, template_name: str = "default_event") -> dict[str, Any]:
        templates = self.get_folder_templates()
        if template_name not in templates:
            raise ValueError(f"Unknown folder template: {template_name}")
        root = Path(root_dir).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        created: list[str] = []
        for sub in templates[template_name]:
            safe_sub = validate_safe_folder_segment(sub)
            target = ensure_within_directory(root, root / safe_sub)
            target.mkdir(parents=True, exist_ok=True)
            created.append(str(target))
        return {"root": str(root), "template": template_name, "created_folders": created}

    def preview_batch(
        self,
        photo_ids: list[int],
        destination_root: str,
        operation: str = "copy",
        naming_template: str = "{date}_{event}_{seq:04d}",
        subfolder: str = "",
        event_name: str = "Event",
        event_phase: str = "General",
        location: str = "",
    ) -> dict[str, Any]:
        """Generate a complete dry-run preview without modifying any files on disk."""
        if operation not in ("copy", "move"):
            raise ValueError("Operation must be 'copy' or 'move'")
        if not photo_ids:
            return {"operation": operation, "items": [], "conflicts": 0}

        placeholders = ",".join("?" for _ in photo_ids)
        rows = self.db.query_all(
            f"""
            SELECT p.*, m.camera_make, m.camera_model, m.lens_model, m.captured_at
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            WHERE p.id IN ({placeholders})
            ORDER BY COALESCE(m.captured_at, p.imported_at) ASC, p.id ASC
            """,
            tuple(photo_ids),
        )

        root_resolved = Path(destination_root).expanduser().resolve()
        assert_not_symlink(root_resolved)
        dst_base = root_resolved
        if subfolder.strip():
            safe_sub = validate_safe_folder_segment(subfolder)
            dst_base = ensure_within_directory(root_resolved, root_resolved / safe_sub)

        planned_paths: set[str] = set()
        items: list[dict[str, Any]] = []
        conflicts = 0

        for idx, photo in enumerate(rows, start=1):
            src = Path(photo["original_path"])
            proposed_name = render_filename(
                template=naming_template,
                photo=photo,
                seq_num=idx,
                event_name=event_name,
                event_phase=event_phase,
                location=location,
            )
            dst = dst_base / proposed_name
            collision_resolved = False
            suffix_idx = 1
            while dst.exists() or str(dst).lower() in planned_paths:
                collision_resolved = True
                stem = Path(proposed_name).stem
                ext = Path(proposed_name).suffix
                dst = dst_base / f"{stem}_{suffix_idx:03d}{ext}"
                suffix_idx += 1

            if collision_resolved:
                conflicts += 1
            planned_paths.add(str(dst).lower())

            items.append({
                "photo_id": photo["id"],
                "source_path": str(src),
                "destination_path": str(dst),
                "proposed_filename": dst.name,
                "extension": photo["extension"],
                "is_raw": bool(photo["is_raw"]),
                "operation": operation,
                "collision_resolved": collision_resolved,
                "source_exists": src.is_file(),
            })

        return {
            "operation": operation,
            "destination_dir": str(dst_base),
            "total": len(items),
            "conflicts_auto_resolved": conflicts,
            "requires_move_confirmation": operation == "move",
            "items": items,
        }

    def execute_batch(
        self,
        photo_ids: list[int],
        destination_root: str,
        operation: str = "copy",
        confirm_move: bool = False,
        naming_template: str = "{date}_{event}_{seq:04d}",
        subfolder: str = "",
        event_name: str = "Event",
        event_phase: str = "General",
        location: str = "",
    ) -> dict[str, Any]:
        """Execute a collision-safe physical COPY (default) or explicitly confirmed MOVE batch."""
        if operation == "move" and not confirm_move:
            raise ValueError("MOVE operation requires explicit confirmation (confirm_move=True). Default is COPY.")

        plan = self.preview_batch(
            photo_ids=photo_ids,
            destination_root=destination_root,
            operation=operation,
            naming_template=naming_template,
            subfolder=subfolder,
            event_name=event_name,
            event_phase=event_phase,
            location=location,
        )

        batch_id = f"org_{uuid.uuid4().hex[:10]}"
        executed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        now = utc_now_iso()

        if operation == "copy":
            req_bytes = sum(Path(it["source_path"]).stat().st_size for it in plan["items"] if Path(it["source_path"]).is_file())
            check_sufficient_disk_space(Path(plan["destination_dir"]), req_bytes)

        for item in plan["items"]:
            src = Path(item["source_path"])
            dst = Path(item["destination_path"])
            assert_not_symlink(src)
            ensure_within_directory(Path(destination_root), dst)
            if not src.is_file():
                failed.append({**item, "error": "Source file missing"})
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if operation == "copy":
                    shutil.copy2(src, dst)
                    # Also copy XMP sidecar if present
                    src_xmp = src.with_suffix(".xmp")
                    if src_xmp.is_file():
                        shutil.copy2(src_xmp, dst.with_suffix(".xmp"))
                else:
                    shutil.move(str(src), str(dst))
                    src_xmp = src.with_suffix(".xmp")
                    if src_xmp.is_file():
                        shutil.move(str(src_xmp), str(dst.with_suffix(".xmp")))
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE photos
                            SET original_path = ?, filename = ?, directory_path = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (str(dst), dst.name, str(dst.parent), now, item["photo_id"]),
                        )

                executed.append(item)
            except Exception as exc:
                failed.append({**item, "error": str(exc)})

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO operation_logs (operation_type, source_path, destination_path, status, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    f"organize_{operation}",
                    batch_id,
                    plan["destination_dir"],
                    "completed" if not failed else "partial",
                    json.dumps({
                        "batch_id": batch_id,
                        "operation": operation,
                        "executed": executed,
                        "failed": failed,
                    }),
                    now,
                ),
            )

        return {
            "batch_id": batch_id,
            "operation": operation,
            "executed_count": len(executed),
            "failed_count": len(failed),
            "executed": executed,
            "failed": failed,
        }

    def rollback_batch(self, batch_id: str) -> dict[str, Any]:
        """Rollback a previously executed organize batch safely."""
        row = self.db.query_one(
            "SELECT * FROM operation_logs WHERE source_path = ? AND operation_type IN ('organize_copy', 'organize_move') ORDER BY id DESC LIMIT 1",
            (batch_id,),
        )
        if not row:
            raise ValueError(f"Batch not found: {batch_id}")

        details = json.loads(row["details_json"])
        operation = details["operation"]
        rolled_back = 0
        now = utc_now_iso()

        for item in reversed(details.get("executed", [])):
            src = Path(item["source_path"])
            dst = Path(item["destination_path"])
            if operation == "copy":
                if dst.is_file():
                    dst.unlink()
                    dst_xmp = dst.with_suffix(".xmp")
                    if dst_xmp.is_file():
                        dst_xmp.unlink()
                    rolled_back += 1
            elif operation == "move":
                if dst.is_file() and not src.exists():
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(src))
                    dst_xmp = dst.with_suffix(".xmp")
                    if dst_xmp.is_file():
                        shutil.move(str(dst_xmp), str(src.with_suffix(".xmp")))
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE photos
                            SET original_path = ?, filename = ?, directory_path = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (str(src), src.name, str(src.parent), now, item["photo_id"]),
                        )
                    rolled_back += 1

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO operation_logs (operation_type, source_path, destination_path, status, details_json, created_at)
                VALUES ('organize_rollback', ?, ?, 'completed', ?, ?)
                """,
                (batch_id, row["destination_path"], json.dumps({"rolled_back": rolled_back}), now),
            )

        return {"batch_id": batch_id, "operation": operation, "rolled_back": rolled_back}

    def list_operation_logs(self, limit: int = 30) -> list[dict[str, Any]]:
        return self.db.query_all("SELECT * FROM operation_logs ORDER BY id DESC LIMIT ?", (limit,))
