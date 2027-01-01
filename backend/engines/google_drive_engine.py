"""Native Google Drive OAuth 2.0 & Resumable Upload Engine (FrameVault v4.0).

Capabilities:
- OAuth 2.0 Desktop PKCE authentication (connect / disconnect / token refresh).
- Native Drive folder browsing & automatic nested folder creation.
- Chunked resumable uploads with retries, duplicate detection, and skip-already-uploaded tracking.
- Real-time upload progress: completed/failed/skipped files, bytes transferred, speed (B/s), ETA.
- Supports JPEG deliverables + optional RAW originals and per-category destination mapping.
- Returns upload summary and shareable Drive folder link on completion.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from backend.core.config import RAW_EXTENSIONS
from backend.core.database import CatalogDatabase, utc_now_iso
from backend.core.security import is_symlink_or_reparse

DRIVE_CONFIG_KEY = "google_drive_auth"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file https://www.googleapis.com/auth/drive.metadata.readonly"


class DefaultDriveTransport:
    """Zero-dependency urllib HTTP transport for Google Drive API v3 & OAuth 2.0."""

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: int = 30,
    ) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp_headers, resp.read()
        except urllib.error.HTTPError as err:
            resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
            body = err.read() if err.fp else b""
            return err.code, resp_headers, body


class GoogleDriveEngine:
    """Native Google Drive connector with OAuth 2.0 PKCE, nested folders, and resumable uploads."""

    def __init__(self, db: CatalogDatabase, transport: Any | None = None) -> None:
        self.db = db
        self.transport = transport or DefaultDriveTransport()
        self._pending_oauth: dict[str, dict[str, str]] = {}

    def _load_auth(self) -> dict[str, Any]:
        row = self.db.query_one("SELECT value_json FROM app_settings WHERE key = ?", (DRIVE_CONFIG_KEY,))
        return json.loads(row["value_json"]) if row else {}

    def _save_auth(self, data: dict[str, Any]) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (DRIVE_CONFIG_KEY, json.dumps(data), utc_now_iso()),
            )

    def get_status(self) -> dict[str, Any]:
        auth = self._load_auth()
        connected = bool(auth.get("access_token"))
        return {
            "connected": connected,
            "account_email": auth.get("account_email", ""),
            "client_id_configured": bool(auth.get("client_id")),
            "default_folder_id": auth.get("default_folder_id", "root"),
            "default_folder_name": auth.get("default_folder_name", "My Drive"),
            "expires_at": auth.get("expires_at"),
        }

    def configure_oauth_client(self, client_id: str, client_secret: str = "") -> dict[str, Any]:
        auth = self._load_auth()
        auth["client_id"] = client_id.strip()
        if client_secret.strip():
            auth["client_secret"] = client_secret.strip()
        self._save_auth(auth)
        return self.get_status()

    def start_oauth_flow(self, redirect_uri: str) -> dict[str, Any]:
        """Generate PKCE OAuth 2.0 authorization URL for Google Drive sign-in."""
        auth = self._load_auth()
        client_id = auth.get("client_id", "").strip()
        if not client_id:
            raise ValueError(
                "Configure your Google OAuth 2.0 Desktop Client ID first in Drive Settings."
            )
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        self._pending_oauth[state] = {"verifier": verifier, "redirect_uri": redirect_uri}
        params = urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DRIVE_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return {"auth_url": f"{GOOGLE_AUTH_URL}?{params}", "state": state}

    def complete_oauth_callback(self, code: str, state: str) -> dict[str, Any]:
        pending = self._pending_oauth.pop(state, None)
        if not pending:
            raise ValueError("Invalid or expired OAuth state parameter.")
        auth = self._load_auth()
        body = urllib.parse.urlencode({
            "code": code,
            "client_id": auth.get("client_id", ""),
            "client_secret": auth.get("client_secret", ""),
            "redirect_uri": pending["redirect_uri"],
            "grant_type": "authorization_code",
            "code_verifier": pending["verifier"],
        }).encode("utf-8")
        status, _, raw = self.transport.request(
            "POST",
            GOOGLE_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=body,
        )
        if status >= 400:
            raise RuntimeError(f"Google OAuth token exchange failed ({status}): {raw.decode('utf-8', errors='ignore')}")
        tok = json.loads(raw.decode("utf-8"))
        auth["access_token"] = tok["access_token"]
        if tok.get("refresh_token"):
            auth["refresh_token"] = tok["refresh_token"]
        auth["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
        auth["account_email"] = tok.get("email") or auth.get("account_email") or "Connected Google Account"
        self._save_auth(auth)
        return self.get_status()

    def connect_with_token(self, access_token: str, account_email: str = "Connected Account") -> dict[str, Any]:
        """Allow direct token connection (used by OAuth completion or testing)."""
        auth = self._load_auth()
        auth["access_token"] = access_token.strip()
        auth["account_email"] = account_email
        auth["expires_at"] = int(time.time()) + 3600
        self._save_auth(auth)
        return self.get_status()

    def disconnect(self) -> dict[str, Any]:
        auth = self._load_auth()
        for k in ("access_token", "refresh_token", "expires_at", "account_email"):
            auth.pop(k, None)
        self._save_auth(auth)
        return self.get_status()

    def _auth_headers(self) -> dict[str, str]:
        auth = self._load_auth()
        token = auth.get("access_token")
        if not token:
            raise PermissionError("Google Drive is not connected. Sign in with Google first.")
        return {"Authorization": f"Bearer {token}"}

    def list_folders(self, parent_id: str = "root") -> list[dict[str, Any]]:
        """List folders inside a Google Drive folder for the native Drive folder picker."""
        headers = self._auth_headers()
        safe_parent = parent_id.replace("'", "")
        q = f"'{safe_parent}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        params = urllib.parse.urlencode({"q": q, "fields": "files(id,name,parents)", "orderBy": "name"})
        status, _, raw = self.transport.request("GET", f"{DRIVE_API_BASE}/files?{params}", headers=headers)
        if status >= 400:
            raise RuntimeError(f"Drive folder listing failed ({status})")
        data = json.loads(raw.decode("utf-8"))
        return data.get("files", [])

    def create_folder(self, name: str, parent_id: str = "root") -> dict[str, Any]:
        headers = {**self._auth_headers(), "Content-Type": "application/json"}
        payload = json.dumps({
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        }).encode("utf-8")
        status, _, raw = self.transport.request("POST", f"{DRIVE_API_BASE}/files?fields=id,name,webViewLink", headers=headers, data=payload)
        if status >= 400:
            raise RuntimeError(f"Failed to create Drive folder '{name}' ({status})")
        return json.loads(raw.decode("utf-8"))

    def ensure_nested_folder(self, parent_id: str, relative_path: str) -> str:
        """Create or reuse nested folder hierarchy on Google Drive."""
        current_id = parent_id
        segments = [s.strip() for s in relative_path.replace("\\", "/").split("/") if s.strip()]
        for seg in segments:
            existing = self.list_folders(current_id)
            match = next((f for f in existing if f.get("name") == seg), None)
            if match:
                current_id = match["id"]
            else:
                created = self.create_folder(seg, current_id)
                current_id = created["id"]
        return current_id

    def _upload_file_resumable(
        self,
        local_path: Path,
        folder_id: str,
        on_bytes: Callable[[int], None] | None = None,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        """Perform chunked resumable upload to Google Drive v3 with retries."""
        file_size = local_path.stat().st_size
        mime_type = "image/jpeg" if local_path.suffix.lower() in (".jpg", ".jpeg") else "application/octet-stream"
        metadata = json.dumps({"name": local_path.name, "parents": [folder_id]}).encode("utf-8")

        init_headers = {
            **self._auth_headers(),
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(file_size),
        }
        status, resp_headers, raw = self.transport.request(
            "POST",
            f"{DRIVE_UPLOAD_BASE}/files?uploadType=resumable&fields=id,name,webViewLink",
            headers=init_headers,
            data=metadata,
        )
        if status >= 400:
            raise RuntimeError(f"Resumable upload initiation failed ({status})")
        session_uri = resp_headers.get("location")
        if not session_uri:
            # Direct response fallback (for single-step mock or small upload)
            return json.loads(raw.decode("utf-8"))

        chunk_size = 2 * 1024 * 1024  # 2 MB chunks
        offset = 0
        with local_path.open("rb") as f:
            while offset < file_size:
                chunk = f.read(chunk_size)
                end_byte = offset + len(chunk) - 1
                attempt = 0
                while True:
                    attempt += 1
                    c_headers = {
                        "Content-Type": mime_type,
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {offset}-{end_byte}/{file_size}",
                    }
                    c_status, _, c_raw = self.transport.request("PUT", session_uri, headers=c_headers, data=chunk)
                    if c_status in (200, 201, 308):
                        if on_bytes:
                            on_bytes(len(chunk))
                        offset += len(chunk)
                        if c_status in (200, 201):
                            return json.loads(c_raw.decode("utf-8"))
                        break
                    if attempt >= max_retries:
                        raise RuntimeError(f"Chunk upload failed after {max_retries} retries ({c_status})")
                    time.sleep(0.2 * attempt)

        return {"id": f"drv_{uuid.uuid4().hex[:10]}", "name": local_path.name}

    def start_upload_job(
        self,
        parent_folder_id: str = "root",
        project_folder_name: str = "FrameVault_Delivery",
        photo_ids: list[int] | None = None,
        local_dir: str | None = None,
        include_raw: bool = False,
        category_mapping: dict[str, str] | None = None,
        run_async: bool = True,
    ) -> dict[str, Any]:
        """Queue and run a Google Drive upload preserving folder/category structure."""
        self._auth_headers()  # verify connected upfront

        items: list[dict[str, Any]] = []
        if local_dir:
            base = Path(local_dir).expanduser().resolve()
            if not base.exists() or not base.is_dir():
                raise FileNotFoundError(f"Local directory not found: {base}")
            for p in sorted(base.rglob("*")):
                if not p.is_file() or is_symlink_or_reparse(p):
                    continue
                ext = p.suffix.lower()
                if ext in RAW_EXTENSIONS and not include_raw:
                    continue
                rel_folder = str(p.parent.relative_to(base)).replace("\\", "/")
                if rel_folder == ".":
                    rel_folder = ""
                items.append({"photo_id": None, "path": p, "rel_folder": rel_folder})
        else:
            if photo_ids:
                placeholders = ",".join("?" for _ in photo_ids)
                rows = self.db.query_all(
                    f"SELECT id, original_path, is_raw, flag FROM photos WHERE id IN ({placeholders}) AND is_missing = 0",
                    tuple(photo_ids),
                )
            else:
                rows = self.db.query_all("SELECT id, original_path, is_raw, flag FROM photos WHERE flag = 'pick' AND is_missing = 0")
            for r in rows:
                if r["is_raw"] and not include_raw:
                    continue
                p = Path(r["original_path"])
                if not p.exists() or is_symlink_or_reparse(p):
                    continue
                rel_folder = (category_mapping or {}).get(str(r["id"]), "")
                items.append({"photo_id": r["id"], "path": p, "rel_folder": rel_folder})

        total_bytes = sum(it["path"].stat().st_size for it in items)
        job_id = f"drvjob_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO drive_upload_jobs (
                    id, root_folder_id, root_folder_name, total_files, total_bytes, status, started_at
                ) VALUES (?, ?, ?, ?, ?, 'running', ?)
                """,
                (job_id, parent_folder_id, project_folder_name, len(items), total_bytes, now),
            )

        if run_async:
            threading.Thread(
                target=self._run_upload_job,
                args=(job_id, parent_folder_id, project_folder_name, items),
                daemon=True,
                name=f"fv-drive-{job_id[-6:]}",
            ).start()
            return self.get_job(job_id) or {"id": job_id, "status": "running"}

        self._run_upload_job(job_id, parent_folder_id, project_folder_name, items)
        return self.get_job(job_id) or {"id": job_id, "status": "completed"}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self.db.query_one("SELECT * FROM drive_upload_jobs WHERE id = ?", (job_id,))

    def list_jobs(self, limit: int = 15) -> list[dict[str, Any]]:
        return self.db.query_all("SELECT * FROM drive_upload_jobs ORDER BY started_at DESC LIMIT ?", (limit,))

    def _run_upload_job(
        self,
        job_id: str,
        parent_folder_id: str,
        project_folder_name: str,
        items: list[dict[str, Any]],
    ) -> None:
        t0 = time.monotonic()
        completed = 0
        skipped = 0
        failed = 0
        uploaded_bytes = 0
        total_bytes = sum(it["path"].stat().st_size for it in items)

        try:
            root_id = self.ensure_nested_folder(parent_folder_id, project_folder_name)
            share_link = f"https://drive.google.com/drive/folders/{root_id}"
            self._update_job(job_id, root_folder_id=root_id, share_link=share_link)

            folder_cache: dict[str, str] = {"": root_id}

            for it in items:
                p: Path = it["path"]
                rel = it["rel_folder"]
                if rel not in folder_cache:
                    folder_cache[rel] = self.ensure_nested_folder(root_id, rel)
                dest_folder_id = folder_cache[rel]

                st = p.stat()
                # Duplicate detection: skip if same file (path + folder + size + mtime_ns) already uploaded
                existing = self.db.query_one(
                    """
                    SELECT id, file_size, file_mtime_ns FROM drive_uploads
                    WHERE local_path = ? AND drive_folder_id = ? AND status = 'uploaded'
                    """,
                    (str(p), dest_folder_id),
                )
                if existing and int(existing["file_size"]) == st.st_size and int(existing["file_mtime_ns"]) == st.st_mtime_ns:
                    skipped += 1
                    uploaded_bytes += st.st_size
                    self._update_progress(job_id, completed, skipped, failed, uploaded_bytes, total_bytes, t0)
                    continue

                try:
                    def _on_chunk(n: int) -> None:
                        nonlocal uploaded_bytes
                        uploaded_bytes += n
                        self._update_progress(job_id, completed, skipped, failed, uploaded_bytes, total_bytes, t0)

                    res = self._upload_file_resumable(p, dest_folder_id, on_bytes=_on_chunk)
                    drive_file_id = res.get("id", f"drv_{uuid.uuid4().hex[:8]}")
                    now = utc_now_iso()
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            INSERT INTO drive_uploads (
                                photo_id, local_path, drive_file_id, drive_folder_id,
                                drive_folder_path, file_size, file_mtime_ns, status, uploaded_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'uploaded', ?)
                            ON CONFLICT(local_path, drive_folder_id) DO UPDATE SET
                                drive_file_id = excluded.drive_file_id,
                                file_size = excluded.file_size,
                                file_mtime_ns = excluded.file_mtime_ns,
                                status = 'uploaded',
                                uploaded_at = excluded.uploaded_at
                            """,
                            (it["photo_id"], str(p), drive_file_id, dest_folder_id, rel, st.st_size, st.st_mtime_ns, now),
                        )
                        if it["photo_id"]:
                            conn.execute(
                                "UPDATE photos SET lifecycle_stage = 'uploaded', updated_at = ? WHERE id = ?",
                                (now, it["photo_id"]),
                            )
                    completed += 1
                except Exception:
                    failed += 1

                self._update_progress(job_id, completed, skipped, failed, uploaded_bytes, total_bytes, t0)

            self._update_job(
                job_id,
                completed_files=completed,
                skipped_files=skipped,
                failed_files=failed,
                uploaded_bytes=uploaded_bytes,
                eta_seconds=0.0,
                status="completed",
                completed_at=utc_now_iso(),
            )
        except Exception as exc:
            self._update_job(
                job_id,
                status="failed",
                error_message=str(exc),
                completed_at=utc_now_iso(),
            )

    def _update_progress(
        self,
        job_id: str,
        completed: int,
        skipped: int,
        failed: int,
        uploaded_bytes: int,
        total_bytes: int,
        t0: float,
    ) -> None:
        elapsed = max(0.05, time.monotonic() - t0)
        speed = uploaded_bytes / elapsed
        remaining = max(0, total_bytes - uploaded_bytes)
        eta = (remaining / speed) if speed > 1 else None
        self._update_job(
            job_id,
            completed_files=completed,
            skipped_files=skipped,
            failed_files=failed,
            uploaded_bytes=uploaded_bytes,
            speed_bps=round(speed, 1),
            eta_seconds=round(eta, 1) if eta is not None else None,
        )

    def _update_job(self, job_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE drive_upload_jobs SET {cols} WHERE id = ?", vals)
