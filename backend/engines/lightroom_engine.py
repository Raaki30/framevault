"""Adobe Lightroom Classic & Desktop Integration Engine (FrameVault v4.0).

Capabilities:
- Auto-detect installed Adobe Lightroom Classic & Lightroom Desktop on Windows.
- Persist user-configured preferred Lightroom application path in SQLite settings.
- Launch Lightroom with 1 photo, multiple selected photos, or a folder while strictly
  preserving original RAW file paths (never modifies or moves originals).
- Open source folders or organized output folders in Windows Explorer.
- Provides honest Lightroom Classic Catalog "Add" workflow guidance (never falsely claims
  that launching an external RAW file silently registers it in a Lightroom catalog).
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
from pathlib import Path
from typing import Any

from backend.core.database import CatalogDatabase, utc_now_iso
from backend.core.security import is_symlink_or_reparse

SETTINGS_KEY = "lightroom_integration"

LIGHTROOM_CATALOG_WORKFLOW_NOTE = (
    "Opening original RAW files in Adobe Lightroom Classic opens the Import dialog. "
    "Select the 'Add' option at the top of the Import window so Lightroom registers your "
    "photos in your catalog in-place without copying or moving original files. "
    "FrameVault never modifies original RAW files or overwrites Lightroom edits."
)


class LightroomEngine:
    """Windows Adobe Lightroom Classic / Desktop & Explorer integration."""

    def __init__(self, db: CatalogDatabase) -> None:
        self.db = db

    def detect_installed_apps(self) -> list[dict[str, Any]]:
        """Auto-detect installed Adobe Lightroom Classic and Lightroom Desktop on Windows."""
        found: list[dict[str, Any]] = []
        seen_paths: set[str] = set()

        def _register(name: str, app_type: str, exe_path: Path) -> None:
            norm = str(exe_path).lower()
            if norm not in seen_paths and exe_path.is_file():
                seen_paths.add(norm)
                found.append({
                    "name": name,
                    "type": app_type,
                    "path": str(exe_path),
                    "exists": True,
                })

        if platform.system() == "Windows":
            prog_files = [
                os.environ.get("ProgramFiles", r"C:\Program Files"),
                os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                os.environ.get("LOCALAPPDATA", ""),
            ]
            # Standard Adobe installation paths
            for base in prog_files:
                if not base:
                    continue
                adobe_dir = Path(base) / "Adobe"
                if adobe_dir.is_dir():
                    for candidate in adobe_dir.glob("Adobe Lightroom Classic*"):
                        _register(candidate.name, "classic", candidate / "Lightroom.exe")
                    for candidate in adobe_dir.glob("Adobe Lightroom CC*"):
                        _register(candidate.name, "desktop", candidate / "lightroom.exe")
                    _register("Adobe Lightroom Desktop", "desktop", adobe_dir / "Adobe Lightroom" / "lightroom.exe")

            # Windows Registry App Paths lookup (safe read-only)
            try:
                import winreg  # type: ignore

                reg_keys = [
                    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Lightroom.exe", "Adobe Lightroom Classic", "classic"),
                    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\lightroom.exe", "Adobe Lightroom Desktop", "desktop"),
                ]
                for hive, subkey, label, app_type in reg_keys:
                    try:
                        with winreg.OpenKey(hive, subkey) as k:
                            val, _ = winreg.QueryValueEx(k, None)
                            if val:
                                _register(label, app_type, Path(str(val).strip('"')))
                    except OSError:
                        pass
            except Exception:
                pass

        return found

    def get_config(self) -> dict[str, Any]:
        detected = self.detect_installed_apps()
        row = self.db.query_one("SELECT value_json FROM app_settings WHERE key = ?", (SETTINGS_KEY,))
        saved = json.loads(row["value_json"]) if row else {}
        preferred_path = saved.get("preferred_path") or (detected[0]["path"] if detected else "")
        preferred_type = saved.get("preferred_type") or (detected[0]["type"] if detected else "classic")
        return {
            "platform": platform.system(),
            "detected_apps": detected,
            "preferred_path": preferred_path,
            "preferred_type": preferred_type,
            "configured": bool(preferred_path and Path(preferred_path).is_file()),
            "catalog_workflow_note": LIGHTROOM_CATALOG_WORKFLOW_NOTE,
        }

    def save_config(self, preferred_path: str, preferred_type: str = "classic") -> dict[str, Any]:
        cleaned_path = preferred_path.strip().strip('"')
        ptype = preferred_type if preferred_type in ("classic", "desktop") else "classic"
        payload = {"preferred_path": cleaned_path, "preferred_type": ptype}
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (SETTINGS_KEY, json.dumps(payload), utc_now_iso()),
            )
        return self.get_config()

    def _resolve_photo_paths(self, photo_ids: list[int]) -> list[str]:
        if not photo_ids:
            return []
        placeholders = ",".join("?" for _ in photo_ids)
        rows = self.db.query_all(
            f"SELECT id, original_path FROM photos WHERE id IN ({placeholders}) AND is_missing = 0",
            tuple(photo_ids),
        )
        valid: list[str] = []
        for r in rows:
            p = Path(r["original_path"])
            if p.exists() and not is_symlink_or_reparse(p):
                valid.append(str(p.resolve()))
        return valid

    def open_photos_in_lightroom(
        self,
        photo_ids: list[int] | None = None,
        scope: str = "selected",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Launch preferred Adobe Lightroom with original RAW/JPEG file paths."""
        cfg = self.get_config()
        if scope == "picked" and not photo_ids:
            rows = self.db.query_all("SELECT id FROM photos WHERE flag = 'pick' AND is_missing = 0")
            photo_ids = [r["id"] for r in rows]

        paths = self._resolve_photo_paths(photo_ids or [])
        if not paths:
            raise ValueError("No valid on-disk photos found to open in Lightroom.")

        exe_path = cfg.get("preferred_path") or ""
        if dry_run or platform.system() != "Windows":
            return {
                "launched": False,
                "simulated": True,
                "executable": exe_path or "Lightroom.exe (configure on Windows)",
                "file_count": len(paths),
                "original_paths_preserved": True,
                "paths": paths[:25],
                "catalog_workflow_note": LIGHTROOM_CATALOG_WORKFLOW_NOTE,
            }

        if not exe_path or not Path(exe_path).is_file():
            raise FileNotFoundError(
                "Adobe Lightroom executable was not found automatically. "
                "Please set the path to Lightroom.exe in Lightroom Settings."
            )

        # Launch without shell=True to prevent command injection; cap batch arg list cleanly
        subprocess.Popen([exe_path, *paths[:100]], shell=False)
        return {
            "launched": True,
            "simulated": False,
            "executable": exe_path,
            "file_count": len(paths[:100]),
            "original_paths_preserved": True,
            "catalog_workflow_note": LIGHTROOM_CATALOG_WORKFLOW_NOTE,
        }

    def open_folder_in_lightroom(self, folder_path: str, dry_run: bool = False) -> dict[str, Any]:
        target = Path(folder_path).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"Folder not found: {target}")
        cfg = self.get_config()
        exe_path = cfg.get("preferred_path") or ""
        if dry_run or platform.system() != "Windows":
            return {
                "launched": False,
                "simulated": True,
                "executable": exe_path or "Lightroom.exe",
                "folder_path": str(target),
                "catalog_workflow_note": LIGHTROOM_CATALOG_WORKFLOW_NOTE,
            }
        if not exe_path or not Path(exe_path).is_file():
            raise FileNotFoundError("Please configure Adobe Lightroom executable path in Settings.")
        subprocess.Popen([exe_path, str(target)], shell=False)
        return {
            "launched": True,
            "simulated": False,
            "executable": exe_path,
            "folder_path": str(target),
            "catalog_workflow_note": LIGHTROOM_CATALOG_WORKFLOW_NOTE,
        }

    def open_in_explorer(self, target_path: str, select_file: bool = False, dry_run: bool = False) -> dict[str, Any]:
        """Open source folder or organized output folder in Windows Explorer."""
        target = Path(target_path).expanduser().resolve()
        if not target.exists():
            raise FileNotFoundError(f"Path not found: {target}")
        if dry_run or platform.system() != "Windows":
            return {
                "opened": False,
                "simulated": True,
                "target_path": str(target),
                "select_file": select_file,
            }
        if select_file and target.is_file():
            subprocess.Popen(["explorer.exe", f"/select,{target}"], shell=False)
        else:
            folder = target if target.is_dir() else target.parent
            subprocess.Popen(["explorer.exe", str(folder)], shell=False)
        return {"opened": True, "simulated": False, "target_path": str(target)}
