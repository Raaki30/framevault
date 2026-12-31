# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec file for building standalone native Windows x64 FrameVault.exe."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

root = Path(SPECPATH).parent
icon_file = root / "assets" / "framevault.ico"
version_file = root / "packaging" / "windows_version_info.py"

datas = [
    (str(root / "frontend"), "frontend"),
    (str(root / "assets"), "assets"),
]
# Include OpenCV Haar cascades for offline local face/eye detection
datas += collect_data_files("cv2")

hiddenimports = (
    collect_submodules("uvicorn")
    + collect_submodules("fastapi")
    + collect_submodules("starlette")
    + collect_submodules("backend")
    + collect_submodules("anyio")
    + collect_submodules("pydantic")
    + ["rawpy", "pillow_heif", "webview", "h11"]
)

a = Analysis(
    [str(root / "desktop" / "launch_windows.py")],
    pathex=[str(root)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FrameVault",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    icon=str(icon_file) if icon_file.is_file() else None,
    version=str(version_file) if version_file.is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="FrameVault",
)
