# FrameVault v1.0.0 — Local-First AI Photo Curation & DAM for Windows

FrameVault is a local-first Windows desktop application combining Photo Mechanic–style browsing, Lightroom Classic–style cataloging and culling, local OpenCV/ONNX AI analysis, event-aware folder organization, storytelling curation, and Portfolio Intelligence.

## Quick Start on Windows 10 / 11

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python desktop\launch_windows.py
```

### Building a Standalone Windows Executable & Installer

```powershell
.\packaging\build_windows.ps1
```

This runs the automated test suite, bundles `dist\FrameVault\FrameVault.exe` via PyInstaller (`packaging/FrameVault.spec`), and compiles `FrameVault_Setup_1.0.0.exe` if Inno Setup 6 is installed (`packaging/FrameVault_Installer.iss`).

## Optional Native Enhancements on Windows
- **Full RAW Demosaicing**: `rawpy` (LibRaw) is included in `requirements.txt` for full 16-bit decoding of CR2, CR3, NEF, ARW, RAF, RW2, ORF, PEF, and DNG when embedded JPEG previews are absent or 100% RAW decode is requested.
- **Extended Makernote EXIF**: Place `exiftool.exe` on your Windows `PATH` for extended lens/camera metadata extraction (Pillow EXIF parser is built in as zero-dependency fallback).

## Running Automated Tests & 1,000-Photo Benchmark

```powershell
python -m unittest discover -s tests -v
```

See `docs/USER_GUIDE.md` for workflow instructions and `DEVELOPMENT_PROGRESS.md` for the full Phase 1–8 status and acceptance audit.
