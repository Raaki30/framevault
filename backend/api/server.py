"""FastAPI local backend server for FrameVault (Phases 1–7)."""

from __future__ import annotations

import json
import os
import string
import sys
from pathlib import Path
from typing import Any

from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.core.config import APP_NAME, APP_VERSION, AppPaths, get_resource_dir
from backend.core.security import generate_session_token, is_valid_localhost_host
from backend.core.database import CatalogDatabase
from backend.engines.ai_engine import AIAnalysisEngine
from backend.engines.curation_engine import CurationEngine
from backend.engines.event_engine import EventEngine
from backend.engines.ingestion_engine import IngestionEngine
from backend.engines.library_engine import LibraryEngine
from backend.engines.metadata_engine import MetadataEngine
from backend.engines.organization_engine import OrganizationEngine
from backend.engines.raw_engine import get_engine_capabilities
from backend.engines.story_portfolio_engine import StoryPortfolioEngine
from backend.engines.smart_organize_engine import SmartAutoOrganizeEngine
from backend.engines.ai_culling_engine import AICullingEngine
from backend.core.native_dialogs import pick_folder_native, pick_files_native
from backend.engines.thumbnail_engine import ThumbnailEngine
from backend.engines.instant_scan_engine import InstantScanEngine
from backend.engines.raw_conversion_engine import RawConversionEngine
from backend.engines.lightroom_engine import LightroomEngine
from backend.engines.google_drive_engine import GoogleDriveEngine
from backend.engines.custom_ai_organizer_engine import CustomAIOrganizerEngine


class ImportRequest(BaseModel):
    source_path: str
    destination_path: str | None = None
    mode: str = Field(default="reference", pattern="^(reference|copy)$")
    recursive: bool = True


class JobControlRequest(BaseModel):
    action: str = Field(pattern="^(pause|resume|cancel)$")


class CurationUpdateRequest(BaseModel):
    flag: str | None = Field(default=None, pattern="^(pick|reject|unflagged)$")
    rating: int | None = Field(default=None, ge=0, le=5)
    color_label: str | None = "__unset__"


class BatchCurationRequest(CurationUpdateRequest):
    photo_ids: list[int]


class CompareRequest(BaseModel):
    photo_ids: list[int] = Field(min_length=2, max_length=4)


class SafeRemoveRequest(BaseModel):
    photo_ids: list[int]
    mode: str = Field(default="recycle_bin", pattern="^(catalog_only|remove_from_catalog|quarantine|recycle_bin)$")


class PhotoIdsRequest(BaseModel):
    photo_ids: list[int] | None = None


class SmartAnalyzeRequest(BaseModel):
    photo_ids: list[int] | None = None
    template_id: str | None = None
    event_name: str | None = None
    event_date: str | None = None
    location: str | None = None
    photographer: str | None = None
    rundown: str | None = None


class SmartExecuteRequest(BaseModel):
    target_root: str
    event_folder_name: str
    phases: list[dict[str, Any]]
    operation: str = Field(default="copy", pattern="^(copy|move)$")
    confirm_move: bool = False
    include_rejected: bool = False
    naming_template: str = "{orig}"
    location: str = ""


class NativeDialogRequest(BaseModel):
    title: str | None = None
    initial_dir: str | None = None


class AICullRunRequest(BaseModel):
    photo_ids: list[int] | None = None
    force: bool = False


class SmartRollbackRequest(BaseModel):
    batch_ids: list[str]


class RelinkRequest(BaseModel):
    new_path: str


class RestoreBackupRequest(BaseModel):
    backup_path: str


class CollectionCreateRequest(BaseModel):
    name: str
    collection_type: str = Field(default="manual", pattern="^(manual|smart)$")
    rules: dict[str, Any] | None = None


class CollectionAddPhotosRequest(BaseModel):
    photo_ids: list[int]


class BatchMetadataRequest(BaseModel):
    photo_ids: list[int]
    copyright_text: str | None = None
    photographer: str | None = None
    caption: str | None = None
    keywords: list[str] | None = None
    keywords_mode: str = Field(default="replace", pattern="^(replace|append)$")
    write_sidecar: bool = True


class SaveFolderTemplateRequest(BaseModel):
    template_name: str
    folders: list[str]


class CreateFolderStructureRequest(BaseModel):
    root_dir: str
    template_name: str = "default_event"


class OrganizationBatchRequest(BaseModel):
    photo_ids: list[int]
    destination_root: str
    operation: str = Field(default="copy", pattern="^(copy|move)$")
    confirm_move: bool = False
    naming_template: str = "{date}_{event}_{seq:04d}"
    subfolder: str = ""
    event_name: str = "Event"
    event_phase: str = "General"
    location: str = ""


class EventCreateRequest(BaseModel):
    name: str
    event_date: str | None = None
    duration_hours: float | None = None
    location: str | None = None
    event_type: str = "default_event"
    description: str | None = None
    photographer: str | None = None
    root_folder: str | None = None
    custom_phases: list[dict[str, Any]] | None = None


class RundownUpdateRequest(BaseModel):
    items: list[dict[str, Any]]


class AssignPhaseRequest(BaseModel):
    phase_id: int | None = None


class EventClassifyRequest(BaseModel):
    mode: str = Field(default="assisted", pattern="^(assisted|automatic)$")


class CuratedCollectionRequest(BaseModel):
    preset: str = Field(default="storytelling_sequence")




class InstantScanRequest(BaseModel):
    folder_path: str
    recursive: bool = True
    async_thumbnails: bool = True


class ConvertRequest(BaseModel):
    output_dir: str
    preset_id: str = "client_delivery"
    photo_ids: list[int] | None = None
    scope: str = "picked"
    quality: int | None = None
    color_space: str | None = None
    resize_mode: str | None = None
    resize_px: int | None = None
    preserve_metadata: bool | None = None
    filename_pattern: str | None = None
    skip_existing: bool | None = True
    run_async: bool = True


class LightroomConfigRequest(BaseModel):
    preferred_path: str
    preferred_type: str = "classic"


class LightroomOpenPhotosRequest(BaseModel):
    photo_ids: list[int] | None = None
    scope: str = "selected"
    dry_run: bool = False


class LightroomOpenFolderRequest(BaseModel):
    folder_path: str
    dry_run: bool = False


class ExplorerOpenRequest(BaseModel):
    target_path: str
    select_file: bool = False
    dry_run: bool = False


class DriveConfigRequest(BaseModel):
    client_id: str
    client_secret: str = ""


class DriveOAuthStartRequest(BaseModel):
    redirect_uri: str | None = None


class DriveCreateFolderRequest(BaseModel):
    name: str
    parent_id: str = "root"


class DriveUploadRequest(BaseModel):
    parent_folder_id: str = "root"
    project_folder_name: str = "FrameVault_Delivery"
    photo_ids: list[int] | None = None
    local_dir: str | None = None
    include_raw: bool = False
    category_mapping: dict[str, str] | None = None
    run_async: bool = True




class CustomTemplateSaveRequest(BaseModel):
    name: str
    description: str = ""
    tree: list[dict[str, Any]]


class CustomClassifyRequest(BaseModel):
    tree: list[dict[str, Any]]
    photo_ids: list[int] | None = None
    scope: str = "all"
    collection_id: int | None = None


class CustomExecuteRequest(BaseModel):
    target_root: str
    project_folder_name: str = "Custom_Organized_Project"
    assignments: list[dict[str, Any]]
    all_folder_paths: list[str] | None = None
    operation: str = Field(default="copy", pattern="^(copy|move)$")
    confirm_move: bool = False


class CustomRollbackRequest(BaseModel):
    batch_id: str


def create_app(data_dir: Path | str | None = None, enforce_csrf: bool = True, drive_transport: Any | None = None) -> FastAPI:
    paths = AppPaths(data_dir)
    paths.ensure_dirs()

    db = CatalogDatabase(paths.catalog_db)
    thumb_engine = ThumbnailEngine(paths)
    ingestion_engine = IngestionEngine(db, thumb_engine)
    curation_engine = CurationEngine(db)
    library_engine = LibraryEngine(db)
    metadata_engine = MetadataEngine(db)
    organization_engine = OrganizationEngine(db)
    ai_engine = AIAnalysisEngine(db)
    event_engine = EventEngine(db, organization_engine)
    story_engine = StoryPortfolioEngine(db, library_engine)
    smart_org_engine = SmartAutoOrganizeEngine(db, ai_engine, organization_engine)
    ai_culling_engine = AICullingEngine(db, ai_engine, curation_engine)
    instant_scan_engine = InstantScanEngine(db, paths)
    raw_conversion_engine = RawConversionEngine(db)
    lightroom_engine = LightroomEngine(db)
    google_drive_engine = GoogleDriveEngine(db, transport=drive_transport)
    custom_org_engine = CustomAIOrganizerEngine(db, ai_engine)

    app = FastAPI(title=APP_NAME, version=APP_VERSION)
    session_token = generate_session_token()
    app.state.session_token = session_token

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        # 1. Block DNS rebinding via Host header allowlist
        if not is_valid_localhost_host(request.headers.get("host")):
            return JSONResponse({"detail": "Forbidden host header"}, status_code=403)

        # 2. Block cross-site / cross-origin requests (same-origin local desktop app only)
        sec_fetch = (request.headers.get("sec-fetch-site") or "").lower()
        if sec_fetch == "cross-site":
            return JSONResponse({"detail": "Cross-site requests are forbidden"}, status_code=403)

        origin = request.headers.get("origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                return JSONResponse({"detail": "Cross-origin requests are forbidden"}, status_code=403)

        # 3. Require per-session CSRF token on mutating API endpoints
        if enforce_csrf and request.url.path.startswith("/api/") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
            provided = request.headers.get("x-framevault-token") or ""
            if provided != session_token:
                return JSONResponse({"detail": "Missing or invalid X-FrameVault-Token"}, status_code=403)

        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    app.state.paths = paths
    app.state.db = db
    app.state.ingestion = ingestion_engine
    app.state.curation = curation_engine
    app.state.library = library_engine
    app.state.metadata = metadata_engine
    app.state.organization = organization_engine
    app.state.ai = ai_engine
    app.state.events = event_engine
    app.state.story = story_engine

    # --- Health & Filesystem ---
    @app.get("/api/session/token")
    def get_session_token() -> dict[str, str]:
        return {"token": session_token}

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        caps = get_engine_capabilities()
        caps.pop("exiftool_path", None)
        integ = db.check_integrity()
        return {
            "status": "ok",
            "app": APP_NAME,
            "version": APP_VERSION,
            "database": {"ok": integ["ok"]},
            "capabilities": {
                **caps,
                "ai": ai_engine.get_ai_capabilities(),
            },
        }

    @app.get("/api/filesystem/browse")
    def browse_filesystem(path: str | None = None) -> dict[str, Any]:
        if not path:
            if sys.platform == "win32":
                drives = [
                    {"name": f"{d}:\\", "path": f"{d}:\\", "is_dir": True}
                    for d in string.ascii_uppercase
                    if os.path.exists(f"{d}:\\")
                ]
                return {"current": "", "parent": None, "entries": drives}
            target = Path.home()
        else:
            target = Path(path).expanduser().resolve()

        if not target.exists() or not target.is_dir():
            raise HTTPException(status_code=404, detail=f"Directory not found: {target}")

        entries: list[dict[str, Any]] = []
        try:
            for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                if item.name.startswith("."):
                    continue
                if item.is_dir():
                    entries.append({"name": item.name, "path": str(item), "is_dir": True})
        except PermissionError:
            raise HTTPException(status_code=403, detail=f"Permission denied: {target}")

        parent = str(target.parent) if target.parent != target else None
        return {"current": str(target), "parent": parent, "entries": entries}

    # --- Ingestion ---
    @app.post("/api/imports")
    def start_import(req: ImportRequest) -> dict[str, Any]:
        try:
            return ingestion_engine.start_import(
                source_path=req.source_path,
                destination_path=req.destination_path,
                mode=req.mode,
                recursive=req.recursive,
                run_async=True,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/imports")
    def list_imports(limit: int = Query(default=20, ge=1, le=100)) -> list[dict[str, Any]]:
        return ingestion_engine.list_jobs(limit=limit)

    @app.get("/api/imports/{job_id}")
    def get_import_status(job_id: str) -> dict[str, Any]:
        job = ingestion_engine.get_job_status(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Import job not found")
        return job

    @app.post("/api/imports/{job_id}/control")
    def control_import(job_id: str, req: JobControlRequest) -> dict[str, Any]:
        return ingestion_engine.control_job(job_id, req.action)

    # --- Library Stats & Multi-Condition Search ---
    @app.get("/api/library/stats")
    def library_stats() -> dict[str, Any]:
        row = db.query_one(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN flag = 'pick' THEN 1 ELSE 0 END) AS picks,
                SUM(CASE WHEN flag = 'reject' THEN 1 ELSE 0 END) AS rejected,
                SUM(CASE WHEN flag = 'unflagged' AND rating = 0 THEN 1 ELSE 0 END) AS unreviewed,
                SUM(CASE WHEN rating = 5 THEN 1 ELSE 0 END) AS five_star,
                SUM(CASE WHEN flag = 'pick' AND rating >= 4 THEN 1 ELSE 0 END) AS favorites,
                SUM(CASE WHEN is_raw = 1 THEN 1 ELSE 0 END) AS raw_files,
                SUM(CASE WHEN is_missing = 1 THEN 1 ELSE 0 END) AS missing_files
            FROM photos
            """
        ) or {}
        dup_row = db.query_one(
            """
            SELECT COUNT(*) AS dup_groups FROM (
                SELECT sha256 FROM photos WHERE sha256 IS NOT NULL GROUP BY sha256 HAVING COUNT(*) > 1
            )
            """
        ) or {"dup_groups": 0}
        folders = db.query_all(
            "SELECT directory_path, COUNT(*) AS count FROM photos GROUP BY directory_path ORDER BY directory_path"
        )
        return {
            "total": row.get("total") or 0,
            "picks": row.get("picks") or 0,
            "rejected": row.get("rejected") or 0,
            "unreviewed": row.get("unreviewed") or 0,
            "five_star": row.get("five_star") or 0,
            "favorites": row.get("favorites") or 0,
            "raw_files": row.get("raw_files") or 0,
            "missing_files": row.get("missing_files") or 0,
            "exact_duplicate_groups": dup_row.get("dup_groups") or 0,
            "folders": folders,
        }

    @app.get("/api/photos")
    def list_photos(
        view: str = Query(default="all"),
        search: str | None = None,
        folder: str | None = None,
        flag: str | None = None,
        min_rating: int | None = Query(default=None, ge=0, le=5),
        max_rating: int | None = Query(default=None, ge=0, le=5),
        color_label: str | None = None,
        raw_only: bool = False,
        extension: str | None = None,
        camera: str | None = None,
        lens: str | None = None,
        keyword: str | None = None,
        min_iso: int | None = None,
        max_iso: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        ai_recommendation: str | None = None,
        pair_mode: str = Query(default="separate", pattern="^(separate|combined)$"),
        sort_by: str = Query(default="captured_desc"),
        limit: int = Query(default=200, ge=1, le=2000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        filters = {
            "view": view, "search": search, "folder": folder, "flag": flag,
            "min_rating": min_rating, "max_rating": max_rating, "color_label": color_label,
            "raw_only": raw_only, "extension": extension, "camera": camera, "lens": lens,
            "keyword": keyword, "min_iso": min_iso, "max_iso": max_iso,
            "date_from": date_from, "date_to": date_to,
            "ai_recommendation": ai_recommendation, "pair_mode": pair_mode,
        }
        return library_engine.search_photos(filters=filters, sort_by=sort_by, limit=limit, offset=offset)

    @app.get("/api/photos/{photo_id}")
    def get_photo_detail(photo_id: int) -> dict[str, Any]:
        row = db.query_one(
            """
            SELECT p.*, m.camera_make, m.camera_model, m.lens_model, m.aperture,
                   m.shutter_speed, m.iso, m.focal_length, m.captured_at,
                   m.gps_lat, m.gps_lon, m.copyright, m.photographer, m.caption, m.keywords_json,
                   a.technical_score, a.sharpness_score, a.exposure_status, a.focus_status,
                   a.composition_score, a.face_count, a.closed_eyes_detected,
                   a.recommendation AS ai_recommendation, a.reasoning AS ai_reasoning, a.scene_tags_json
            FROM photos p
            LEFT JOIN photo_metadata m ON m.photo_id = p.id
            LEFT JOIN ai_analysis a ON a.photo_id = p.id
            WHERE p.id = ?
            """,
            (photo_id,),
        )
        if not row:
            raise HTTPException(status_code=404, detail="Photo not found")
        row["keywords"] = json.loads(row.get("keywords_json") or "[]")
        row["scene_tags"] = json.loads(row.get("scene_tags_json") or "[]")
        if row.get("pair_group_id"):
            row["paired_assets"] = db.query_all(
                "SELECT id, filename, extension, is_raw, original_path FROM photos WHERE pair_group_id = ? AND id != ?",
                (row["pair_group_id"], photo_id),
            )
        else:
            row["paired_assets"] = []
        return row

    @app.get("/api/photos/{photo_id}/thumbnail")
    def get_thumbnail(photo_id: int) -> FileResponse:
        row = db.query_one("SELECT thumbnail_path FROM photos WHERE id = ?", (photo_id,))
        if not row or not row["thumbnail_path"] or not Path(row["thumbnail_path"]).is_file():
            raise HTTPException(status_code=404, detail="Thumbnail unavailable")
        return FileResponse(row["thumbnail_path"], media_type="image/jpeg")

    @app.get("/api/photos/{photo_id}/preview")
    def get_preview(photo_id: int) -> FileResponse:
        row = db.query_one("SELECT preview_path FROM photos WHERE id = ?", (photo_id,))
        if not row or not row["preview_path"] or not Path(row["preview_path"]).is_file():
            raise HTTPException(status_code=404, detail="Preview unavailable")
        return FileResponse(row["preview_path"], media_type="image/jpeg")

    # --- Phase 2: Compare View ---
    @app.post("/api/photos/compare")
    def compare_photos(req: CompareRequest) -> dict[str, Any]:
        return {"items": curation_engine.analyze_compare_set(req.photo_ids)}

    # --- Phase 3: Curation, Multi-Pass, Duplicates, Settings ---
    @app.patch("/api/photos/batch/curation")
    def batch_update_curation(req: BatchCurationRequest) -> dict[str, Any]:
        items = curation_engine.batch_update_curation(
            photo_ids=req.photo_ids, flag=req.flag, rating=req.rating, color_label=req.color_label
        )
        return {"updated": len(items), "items": items}

    @app.patch("/api/photos/{photo_id}/curation")
    def update_curation(photo_id: int, req: CurationUpdateRequest) -> dict[str, Any]:
        updated = curation_engine.update_photo_curation(
            photo_id=photo_id, flag=req.flag, rating=req.rating, color_label=req.color_label
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Photo not found")
        return updated

    @app.post("/api/photos/remove")
    def remove_photos_safe(req: SafeRemoveRequest) -> dict[str, Any]:
        return curation_engine.remove_photos_safe(
            photo_ids=req.photo_ids,
            mode=req.mode,
            quarantine_dir=paths.quarantine_dir if req.mode in ("quarantine", "recycle_bin") else None,
        )

    @app.get("/api/curation/settings")
    def get_curation_settings() -> dict[str, Any]:
        return curation_engine.get_settings()

    @app.put("/api/curation/settings")
    def save_curation_settings(updates: dict[str, Any]) -> dict[str, Any]:
        return curation_engine.save_settings(updates)

    @app.post("/api/curation/multipass/pass1")
    def run_pass1_screen(req: PhotoIdsRequest) -> dict[str, Any]:
        return curation_engine.run_pass1_technical_screen(req.photo_ids)

    @app.get("/api/curation/multipass/summary")
    def multipass_summary() -> dict[str, Any]:
        return curation_engine.get_multipass_summary()

    @app.get("/api/curation/duplicates/exact")
    def exact_duplicates() -> list[dict[str, Any]]:
        return curation_engine.find_exact_duplicates()

    @app.get("/api/curation/duplicates/near")
    def near_duplicates(max_distance: int = Query(default=8, ge=0, le=32)) -> list[dict[str, Any]]:
        return curation_engine.find_near_duplicates(max_hamming_distance=max_distance)

    @app.get("/api/curation/duplicates/bursts")
    def burst_sequences(max_gap_seconds: float = Query(default=3.0, ge=0.5, le=60.0)) -> list[dict[str, Any]]:
        return curation_engine.find_burst_sequences(max_gap_seconds=max_gap_seconds)

    # --- Phase 4: Collections, Metadata/XMP, Physical Organization ---
    @app.get("/api/collections")
    def list_collections() -> list[dict[str, Any]]:
        return library_engine.list_collections()

    @app.post("/api/collections")
    def create_collection(req: CollectionCreateRequest) -> dict[str, Any]:
        try:
            return library_engine.create_collection(req.name, req.collection_type, req.rules)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/collections/{collection_id}/photos")
    def add_to_collection(collection_id: int, req: CollectionAddPhotosRequest) -> dict[str, Any]:
        return library_engine.add_photos_to_collection(collection_id, req.photo_ids)

    @app.get("/api/collections/{collection_id}/photos")
    def get_collection_photos(collection_id: int) -> dict[str, Any]:
        try:
            return library_engine.get_collection_photos(collection_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.patch("/api/metadata/batch")
    def batch_update_metadata(req: BatchMetadataRequest) -> dict[str, Any]:
        return metadata_engine.batch_update_metadata(
            photo_ids=req.photo_ids, copyright_text=req.copyright_text, photographer=req.photographer,
            caption=req.caption, keywords=req.keywords, keywords_mode=req.keywords_mode, write_sidecar=req.write_sidecar,
        )

    @app.get("/api/organization/templates")
    def get_org_templates() -> dict[str, list[str]]:
        return organization_engine.get_folder_templates()

    @app.post("/api/organization/templates")
    def save_org_template(req: SaveFolderTemplateRequest) -> dict[str, list[str]]:
        return organization_engine.save_custom_template(req.template_name, req.folders)

    @app.post("/api/organization/create-folders")
    def create_org_folders(req: CreateFolderStructureRequest) -> dict[str, Any]:
        try:
            return organization_engine.create_folder_structure(req.root_dir, req.template_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/organization/preview")
    def preview_org_batch(req: OrganizationBatchRequest) -> dict[str, Any]:
        try:
            return organization_engine.preview_batch(
                photo_ids=req.photo_ids, destination_root=req.destination_root, operation=req.operation,
                naming_template=req.naming_template, subfolder=req.subfolder, event_name=req.event_name,
                event_phase=req.event_phase, location=req.location,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/organization/execute")
    def execute_org_batch(req: OrganizationBatchRequest) -> dict[str, Any]:
        try:
            return organization_engine.execute_batch(
                photo_ids=req.photo_ids, destination_root=req.destination_root, operation=req.operation,
                confirm_move=req.confirm_move, naming_template=req.naming_template, subfolder=req.subfolder,
                event_name=req.event_name, event_phase=req.event_phase, location=req.location,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/organization/batches/{batch_id}/rollback")
    def rollback_org_batch(batch_id: str) -> dict[str, Any]:
        try:
            return organization_engine.rollback_batch(batch_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/organization/logs")
    def list_org_logs(limit: int = Query(default=30, ge=1, le=200)) -> list[dict[str, Any]]:
        return organization_engine.list_operation_logs(limit=limit)

    # --- Phase 5: Event Management, Rundown & Timeline ---
    @app.get("/api/events")
    def list_events() -> list[dict[str, Any]]:
        return event_engine.list_events()

    @app.post("/api/events")
    def create_event(req: EventCreateRequest) -> dict[str, Any]:
        return event_engine.create_event(**req.model_dump())

    @app.get("/api/events/{event_id}")
    def get_event(event_id: int) -> dict[str, Any]:
        ev = event_engine.get_event(event_id)
        if not ev:
            raise HTTPException(status_code=404, detail="Event not found")
        return ev

    @app.put("/api/events/{event_id}/rundown")
    def update_event_rundown(event_id: int, req: RundownUpdateRequest) -> list[dict[str, Any]]:
        return event_engine.update_rundown(event_id, req.items)

    @app.post("/api/events/{event_id}/photos")
    def add_event_photos(event_id: int, req: CollectionAddPhotosRequest) -> dict[str, Any]:
        return event_engine.add_photos_to_event(event_id, req.photo_ids)

    @app.patch("/api/events/{event_id}/photos/{photo_id}/phase")
    def assign_event_photo_phase(event_id: int, photo_id: int, req: AssignPhaseRequest) -> dict[str, Any]:
        return event_engine.assign_photo_phase(event_id, photo_id, req.phase_id)

    @app.post("/api/events/{event_id}/classify")
    def classify_event_photos(event_id: int, req: EventClassifyRequest) -> dict[str, Any]:
        try:
            return event_engine.classify_event_photos(event_id, mode=req.mode)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/events/{event_id}/approve-suggestions")
    def approve_event_suggestions(event_id: int) -> dict[str, Any]:
        return event_engine.approve_all_suggestions(event_id)

    @app.get("/api/events/{event_id}/timeline")
    def get_event_timeline(event_id: int, gap_minutes: float = Query(default=30.0, ge=1.0)) -> dict[str, Any]:
        try:
            return event_engine.get_event_timeline(event_id, gap_threshold_minutes=gap_minutes)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # --- Phase 6: Local AI Analysis ---
    @app.get("/api/ai/capabilities")
    def get_ai_capabilities() -> dict[str, Any]:
        return ai_engine.get_ai_capabilities()

    @app.get("/api/ai/config")
    def get_ai_config() -> dict[str, Any]:
        return ai_engine.get_config()

    @app.put("/api/ai/config")
    def save_ai_config(updates: dict[str, Any]) -> dict[str, Any]:
        return ai_engine.save_config(updates)

    @app.post("/api/ai/analyze")
    def run_ai_analysis(req: PhotoIdsRequest) -> dict[str, Any]:
        return ai_engine.analyze_photos(req.photo_ids)

    # --- Phase 7: Storytelling & Portfolio Intelligence ---
    @app.get("/api/events/{event_id}/story")
    def get_event_story(event_id: int) -> dict[str, Any]:
        return story_engine.analyze_event_story(event_id)

    @app.post("/api/events/{event_id}/story/collections")
    def create_story_collection(event_id: int, req: CuratedCollectionRequest) -> dict[str, Any]:
        try:
            return story_engine.create_curated_event_collection(event_id, preset=req.preset)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/portfolio/candidates")
    def get_portfolio_candidates(limit: int = Query(default=24, ge=1, le=200)) -> list[dict[str, Any]]:
        return story_engine.get_portfolio_candidates(limit=limit)

    @app.get("/api/portfolio/discover/{photo_id}")
    def discover_cross_event(photo_id: int, limit: int = Query(default=8, ge=1, le=50)) -> dict[str, Any]:
        return story_engine.discover_cross_event_similar(photo_id=photo_id, limit=limit)

    # --- Database Safety ---
    @app.post("/api/database/backup")
    def backup_database() -> dict[str, Any]:
        backup_path = db.create_backup(paths.backups_dir)
        return {"ok": True, "backup_path": str(backup_path)}

    @app.get("/api/database/backups")
    def list_database_backups() -> list[dict[str, Any]]:
        return db.list_backups(paths.backups_dir)

    @app.post("/api/database/restore")
    def restore_database_backup(req: RestoreBackupRequest) -> dict[str, Any]:
        try:
            return db.restore_from_backup(req.backup_path, backups_dir=paths.backups_dir)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/database/verify-files")
    def verify_files() -> dict[str, int]:
        return db.verify_missing_files()

    @app.post("/api/photos/{photo_id}/relink")
    def relink_photo(photo_id: int, req: RelinkRequest) -> dict[str, Any]:
        ok = db.relink_photo(photo_id, req.new_path)
        if not ok:
            raise HTTPException(status_code=400, detail="Relink failed: file not found or photo ID invalid")
        return {"ok": True, "photo_id": photo_id, "original_path": req.new_path}

    # --- v2.0 Smart Auto-Organize (1-Click Event Detection & Physical Organization) ---
    # --- v3.0 Native Windows Explorer Dialogs ---
    @app.post("/api/native/pick-folder")
    def native_pick_folder(req: NativeDialogRequest | None = None) -> dict[str, Any]:
        return pick_folder_native(
            title=(req.title if req and req.title else "Select Photo Folder"),
            initial_dir=(req.initial_dir if req else None),
        )

    @app.post("/api/native/pick-files")
    def native_pick_files(req: NativeDialogRequest | None = None) -> dict[str, Any]:
        return pick_files_native(
            title=(req.title if req and req.title else "Select Photos to Import"),
            initial_dir=(req.initial_dir if req else None),
        )

    # --- v3.0 Explainable 10-Category AI Photo Culling ---
    @app.get("/api/ai-culling/overview")
    def ai_culling_overview() -> dict[str, Any]:
        return ai_culling_engine.get_culling_overview()

    @app.post("/api/ai-culling/run")
    def ai_culling_run(req: AICullRunRequest | None = None) -> dict[str, Any]:
        return ai_culling_engine.run_full_cull_analysis(
            photo_ids=(req.photo_ids if req else None),
            force=(req.force if req else False),
        )

    @app.get("/api/smart-organize/templates")
    def smart_organize_templates() -> dict[str, Any]:
        return {"templates": smart_org_engine.get_templates()}

    @app.post("/api/smart-organize/analyze")
    def smart_organize_analyze(req: SmartAnalyzeRequest | None = None) -> dict[str, Any]:
        return smart_org_engine.analyze_library(
            photo_ids=(req.photo_ids if req else None),
            template_id=(req.template_id if req else None),
            event_name=(req.event_name if req else None),
            event_date=(req.event_date if req else None),
            location=(req.location if req else None),
            photographer=(req.photographer if req else None),
            rundown=(req.rundown if req else None),
        )

    @app.post("/api/smart-organize/execute")
    def smart_organize_execute(req: SmartExecuteRequest) -> dict[str, Any]:
        try:
            return smart_org_engine.execute_smart_organize(
                target_root=req.target_root,
                event_folder_name=req.event_folder_name,
                phases=req.phases,
                operation=req.operation,
                confirm_move=req.confirm_move,
                include_rejected=req.include_rejected,
                naming_template=req.naming_template,
                location=req.location,
            )
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/smart-organize/rollback")
    def smart_organize_rollback(req: SmartRollbackRequest) -> dict[str, Any]:
        results = []
        for bid in req.batch_ids:
            try:
                results.append(organization_engine.rollback_batch(bid))
            except Exception as exc:
                results.append({"batch_id": bid, "error": str(exc)})
        return {"ok": True, "results": results}


    # --- v4.0 Unified Workflow Summary ---
    @app.get("/api/workflow/summary")
    def workflow_summary() -> dict[str, Any]:
        total = db.query_one("SELECT COUNT(*) AS c FROM photos WHERE is_missing = 0") or {"c": 0}
        curated = db.query_one("SELECT COUNT(*) AS c FROM photos WHERE is_missing = 0 AND flag = 'pick'") or {"c": 0}
        organized = db.query_one("SELECT COUNT(*) AS c FROM operation_logs WHERE operation_type IN ('copy', 'move') AND status = 'completed'") or {"c": 0}
        edited = db.query_one("SELECT COUNT(*) AS c FROM photos WHERE is_missing = 0 AND lifecycle_stage IN ('edited', 'uploaded')") or {"c": 0}
        uploaded = db.query_one("SELECT COUNT(*) AS c FROM drive_uploads WHERE status = 'uploaded'") or {"c": 0}
        folders = instant_scan_engine.list_scanned_folders()
        lr_cfg = lightroom_engine.get_config()
        drv_st = google_drive_engine.get_status()
        return {
            "stages": {
                "source": int(total["c"]),
                "curated": int(curated["c"]),
                "organized": int(organized["c"]),
                "edited": int(edited["c"]),
                "uploaded": int(uploaded["c"]),
            },
            "scanned_folders": folders,
            "lightroom_configured": lr_cfg["configured"],
            "drive_connected": drv_st["connected"],
        }

    # --- v4.0 Non-Destructive Instant Folder Scanning ---
    @app.post("/api/scan/folder")
    def scan_folder(req: InstantScanRequest) -> dict[str, Any]:
        try:
            return instant_scan_engine.start_instant_scan(
                folder_path=req.folder_path,
                recursive=req.recursive,
                async_thumbnails=req.async_thumbnails,
            )
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/scan/jobs/{job_id}")
    def get_scan_job(job_id: str) -> dict[str, Any]:
        job = instant_scan_engine.get_scan_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Scan job not found")
        return job

    @app.get("/api/scan/folders")
    def list_scanned_folders() -> dict[str, Any]:
        return {"folders": instant_scan_engine.list_scanned_folders()}

    # --- v4.0 RAW to JPEG Conversion Engine (LibRaw) ---
    @app.get("/api/convert/presets")
    def convert_presets() -> dict[str, Any]:
        return raw_conversion_engine.get_presets()

    @app.post("/api/convert/preview")
    def convert_preview(req: ConvertRequest) -> dict[str, Any]:
        overrides = {
            "quality": req.quality,
            "color_space": req.color_space,
            "resize_mode": req.resize_mode,
            "resize_px": req.resize_px,
            "preserve_metadata": req.preserve_metadata,
            "filename_pattern": req.filename_pattern,
            "skip_existing": req.skip_existing,
        }
        return raw_conversion_engine.preview_conversion(
            output_dir=req.output_dir,
            preset_id=req.preset_id,
            photo_ids=req.photo_ids,
            scope=req.scope,
            overrides=overrides,
        )

    @app.post("/api/convert/start")
    def convert_start(req: ConvertRequest) -> dict[str, Any]:
        overrides = {
            "quality": req.quality,
            "color_space": req.color_space,
            "resize_mode": req.resize_mode,
            "resize_px": req.resize_px,
            "preserve_metadata": req.preserve_metadata,
            "filename_pattern": req.filename_pattern,
            "skip_existing": req.skip_existing,
        }
        try:
            return raw_conversion_engine.start_conversion_job(
                output_dir=req.output_dir,
                preset_id=req.preset_id,
                photo_ids=req.photo_ids,
                scope=req.scope,
                overrides=overrides,
                run_async=req.run_async,
            )
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/convert/jobs/{job_id}")
    def get_convert_job(job_id: str) -> dict[str, Any]:
        job = raw_conversion_engine.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Conversion job not found")
        return job

    @app.get("/api/convert/jobs")
    def list_convert_jobs() -> dict[str, Any]:
        return {"jobs": raw_conversion_engine.list_jobs()}

    # --- v4.0 Adobe Lightroom & Windows Explorer Integration ---
    @app.get("/api/lightroom/config")
    def get_lightroom_config() -> dict[str, Any]:
        return lightroom_engine.get_config()

    @app.post("/api/lightroom/config")
    def save_lightroom_config(req: LightroomConfigRequest) -> dict[str, Any]:
        return lightroom_engine.save_config(req.preferred_path, req.preferred_type)

    @app.post("/api/lightroom/open-photos")
    def lightroom_open_photos(req: LightroomOpenPhotosRequest) -> dict[str, Any]:
        try:
            return lightroom_engine.open_photos_in_lightroom(
                photo_ids=req.photo_ids,
                scope=req.scope,
                dry_run=req.dry_run,
            )
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/lightroom/open-folder")
    def lightroom_open_folder(req: LightroomOpenFolderRequest) -> dict[str, Any]:
        try:
            return lightroom_engine.open_folder_in_lightroom(req.folder_path, dry_run=req.dry_run)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/explorer/open")
    def explorer_open(req: ExplorerOpenRequest) -> dict[str, Any]:
        try:
            return lightroom_engine.open_in_explorer(
                req.target_path,
                select_file=req.select_file,
                dry_run=req.dry_run,
            )
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # --- v4.0 Google Drive Integration ---
    @app.get("/api/drive/status")
    def drive_status() -> dict[str, Any]:
        return google_drive_engine.get_status()

    @app.post("/api/drive/config")
    def drive_config(req: DriveConfigRequest) -> dict[str, Any]:
        return google_drive_engine.configure_oauth_client(req.client_id, req.client_secret)

    @app.post("/api/drive/oauth/start")
    def drive_oauth_start(request: Request, req: DriveOAuthStartRequest | None = None) -> dict[str, Any]:
        redirect_uri = (req.redirect_uri if req and req.redirect_uri else f"{str(request.base_url).rstrip('/')}/api/drive/oauth/callback")
        try:
            return google_drive_engine.start_oauth_flow(redirect_uri)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/drive/oauth/callback", response_class=HTMLResponse)
    def drive_oauth_callback(code: str = Query(...), state: str = Query(...)) -> HTMLResponse:
        try:
            google_drive_engine.complete_oauth_callback(code, state)
            return HTMLResponse(
                "<html><body style='background:#09090b;color:#f4f4f5;font-family:Segoe UI,sans-serif;padding:40px;'>"
                "<h2>Google Drive Connected</h2><p>You can close this window and return to FrameVault.</p></body></html>"
            )
        except Exception as exc:
            return HTMLResponse(
                f"<html><body style='background:#09090b;color:#ef4444;font-family:Segoe UI,sans-serif;padding:40px;'>"
                f"<h2>Google Drive Authorization Failed</h2><p>{exc}</p></body></html>",
                status_code=400,
            )

    @app.post("/api/drive/disconnect")
    def drive_disconnect() -> dict[str, Any]:
        return google_drive_engine.disconnect()

    @app.get("/api/drive/folders")
    def drive_list_folders(parent_id: str = Query(default="root")) -> dict[str, Any]:
        try:
            return {"parent_id": parent_id, "folders": google_drive_engine.list_folders(parent_id)}
        except (PermissionError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/drive/folders")
    def drive_create_folder(req: DriveCreateFolderRequest) -> dict[str, Any]:
        try:
            return google_drive_engine.create_folder(req.name, req.parent_id)
        except (PermissionError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/drive/upload")
    def drive_upload(req: DriveUploadRequest) -> dict[str, Any]:
        try:
            return google_drive_engine.start_upload_job(
                parent_folder_id=req.parent_folder_id,
                project_folder_name=req.project_folder_name,
                photo_ids=req.photo_ids,
                local_dir=req.local_dir,
                include_raw=req.include_raw,
                category_mapping=req.category_mapping,
                run_async=req.run_async,
            )
        except (PermissionError, FileNotFoundError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/drive/jobs/{job_id}")
    def drive_get_job(job_id: str) -> dict[str, Any]:
        job = google_drive_engine.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Drive upload job not found")
        return job

    @app.get("/api/drive/jobs")
    def drive_list_jobs() -> dict[str, Any]:
        return {"jobs": google_drive_engine.list_jobs()}


    # --- v4.1 Custom AI Folder Organizer ---
    @app.get("/api/custom-organizer/templates")
    def custom_org_list_templates() -> dict[str, Any]:
        return {"templates": custom_org_engine.list_templates()}

    @app.post("/api/custom-organizer/templates")
    def custom_org_save_template(req: CustomTemplateSaveRequest) -> dict[str, Any]:
        try:
            return custom_org_engine.save_template(req.name, req.tree, req.description)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/custom-organizer/templates/{db_id}")
    def custom_org_delete_template(db_id: int) -> dict[str, Any]:
        return custom_org_engine.delete_template(db_id)

    @app.post("/api/custom-organizer/classify")
    def custom_org_classify(req: CustomClassifyRequest) -> dict[str, Any]:
        try:
            return custom_org_engine.classify_preview(
                tree=req.tree,
                photo_ids=req.photo_ids,
                scope=req.scope,
                collection_id=req.collection_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/custom-organizer/execute")
    def custom_org_execute(req: CustomExecuteRequest) -> dict[str, Any]:
        try:
            return custom_org_engine.execute_assignments(
                target_root=req.target_root,
                project_folder_name=req.project_folder_name,
                assignments=req.assignments,
                all_folder_paths=req.all_folder_paths,
                operation=req.operation,
                confirm_move=req.confirm_move,
            )
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/custom-organizer/rollback")
    def custom_org_rollback(req: CustomRollbackRequest) -> dict[str, Any]:
        return custom_org_engine.rollback_batch(req.batch_id)

    frontend_dir = get_resource_dir() / "frontend"
    if frontend_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")

    return app

