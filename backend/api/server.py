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
from fastapi.responses import FileResponse, JSONResponse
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
from backend.engines.thumbnail_engine import ThumbnailEngine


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
    mode: str = Field(default="catalog_only", pattern="^(catalog_only|quarantine)$")


class PhotoIdsRequest(BaseModel):
    photo_ids: list[int] | None = None


class SmartAnalyzeRequest(BaseModel):
    photo_ids: list[int] | None = None


class SmartExecuteRequest(BaseModel):
    target_root: str
    event_folder_name: str
    phases: list[dict[str, Any]]
    operation: str = Field(default="copy", pattern="^(copy|move)$")
    confirm_move: bool = False
    include_rejected: bool = False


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


def create_app(data_dir: Path | str | None = None, enforce_csrf: bool = True) -> FastAPI:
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
            quarantine_dir=paths.quarantine_dir if req.mode == "quarantine" else None,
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
    @app.post("/api/smart-organize/analyze")
    def smart_organize_analyze(req: SmartAnalyzeRequest | None = None) -> dict[str, Any]:
        pids = req.photo_ids if req else None
        return smart_org_engine.analyze_library(photo_ids=pids)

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

    frontend_dir = get_resource_dir() / "frontend"
    if frontend_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")

    return app

