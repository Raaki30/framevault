"""Native Windows Explorer dialogs & Windows Recycle Bin integration.

Provides zero-dependency native Windows OS integration:
- Native Windows Explorer folder picker (via pywebview if active, or STA PowerShell WinForms/COM dialog)
- Native Windows Explorer multi-file picker for RAW + standard photos
- Native Windows Recycle Bin deletion via Shell32 SHFileOperationW (FO_DELETE + FOF_ALLOWUNDO)
"""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def send_to_windows_recycle_bin(file_path: str | Path) -> bool:
    """Move a file to the native Windows Recycle Bin using Shell32 SHFileOperationW.

    Returns True if moved to Recycle Bin on Windows, False on non-Windows or failure.
    """
    if sys.platform != "win32":
        return False

    path_str = str(Path(file_path).resolve())
    if not Path(path_str).exists():
        return False

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", ctypes.c_bool),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    # SHFileOperationW requires double-null-terminated string
    op.pFrom = path_str + "\0\0"
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI

    res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return res == 0 and not op.fAnyOperationsAborted


def pick_folder_native(title: str = "Select Photo Folder", initial_dir: str | None = None) -> dict[str, Any]:
    """Open native Windows Explorer folder picker dialog."""
    if sys.platform != "win32":
        return {
            "supported": False,
            "cancelled": True,
            "path": None,
            "message": "Native Windows Explorer dialog is available on Windows 10/11.",
        }

    # Modern Windows Explorer folder picker using OpenFileDialog folder-hack / FolderBrowserDialog (STA thread)
    init_escaped = (initial_dir or "").replace("'", "''")
    title_escaped = title.replace("'", "''")
    ps_script = f"""
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$dlg = New-Object System.Windows.Forms.FolderBrowserDialog
$dlg.Description = '{title_escaped}'
$dlg.UseDescriptionForTitle = $true
$dlg.ShowNewFolderButton = $true
if ('{init_escaped}' -ne '' -and (Test-Path '{init_escaped}')) {{
    $dlg.SelectedPath = '{init_escaped}'
}}
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$result = $dlg.ShowDialog($owner)
$owner.Dispose()
if ($result -eq [System.Windows.Forms.DialogResult]::OK) {{
    @{{ supported = $true; cancelled = $false; path = $dlg.SelectedPath }} | ConvertTo-Json -Compress
}} else {{
    @{{ supported = $true; cancelled = $true; path = $null }} | ConvertTo-Json -Compress
}}
"""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=180,
            shell=False,
        )
        out = (proc.stdout or "").strip()
        if out:
            return json.loads(out)
        return {"supported": True, "cancelled": True, "path": None}
    except Exception as exc:
        return {"supported": False, "cancelled": True, "path": None, "message": str(exc)}


def pick_files_native(title: str = "Select Photos to Import", initial_dir: str | None = None) -> dict[str, Any]:
    """Open native Windows Explorer multi-file picker for RAW and standard images."""
    if sys.platform != "win32":
        return {
            "supported": False,
            "cancelled": True,
            "paths": [],
            "message": "Native Windows Explorer file picker is available on Windows 10/11.",
        }

    init_escaped = (initial_dir or "").replace("'", "''")
    title_escaped = title.replace("'", "''")
    filter_str = (
        "All Supported Photos|*.jpg;*.jpeg;*.png;*.tif;*.tiff;*.webp;*.heic;*.heif;"
        "*.cr2;*.cr3;*.nef;*.arw;*.raf;*.rw2;*.orf;*.pef;*.dng|"
        "RAW Photos|*.cr2;*.cr3;*.nef;*.arw;*.raf;*.rw2;*.orf;*.pef;*.dng|"
        "All Files|*.*"
    )
    ps_script = f"""
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$dlg = New-Object System.Windows.Forms.OpenFileDialog
$dlg.Title = '{title_escaped}'
$dlg.Filter = '{filter_str}'
$dlg.Multiselect = $true
if ('{init_escaped}' -ne '' -and (Test-Path '{init_escaped}')) {{
    $dlg.InitialDirectory = '{init_escaped}'
}}
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$result = $dlg.ShowDialog($owner)
$owner.Dispose()
if ($result -eq [System.Windows.Forms.DialogResult]::OK) {{
    @{{ supported = $true; cancelled = $false; paths = @($dlg.FileNames) }} | ConvertTo-Json -Compress
}} else {{
    @{{ supported = $true; cancelled = $true; paths = @() }} | ConvertTo-Json -Compress
}}
"""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=180,
            shell=False,
        )
        out = (proc.stdout or "").strip()
        if out:
            data = json.loads(out)
            if isinstance(data.get("paths"), str):
                data["paths"] = [data["paths"]]
            return data
        return {"supported": True, "cancelled": True, "paths": []}
    except Exception as exc:
        return {"supported": False, "cancelled": True, "paths": [], "message": str(exc)}
