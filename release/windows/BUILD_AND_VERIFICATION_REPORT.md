# FrameVault v4.1.0 — Windows Build & Installation Verification Report

**Build Target:** Windows 10 / Windows 11 (x64)  
**Application Version:** `4.1.0`  
**Local Preparation Environment:** Linux `x86_64` (Python 3.11, Node.js, Git)  
**Report Date:** 2026-12-31

---

## 1. Honest Artifact Status (Zero Fabricated Binaries)

This workspace runs on an isolated **Linux x64** VM without Windows cross-compilers, Wine, Docker, PyInstaller, Inno Setup (`iscc`), WiX (`wix`/`wixl`), or outbound internet access. Accordingly:

| Artifact / Deliverable | Status in This Linux Environment | Location |
|---|---|---|
| Multi-resolution Windows Icon (`.ico`, 7 sizes 16–256px) | **Built & Verified** (`36,778 bytes`, valid ICO header) | `assets/framevault.ico`, `release/windows/framevault.ico` |
| Windows PE Version Metadata (`VSVersionInfo`) | **Configured & Ready** | `packaging/windows_version_info.py` |
| PyInstaller Standalone Spec (`FrameVault.exe`, `console=False`) | **Configured & Frozen-Path Hardened** (`sys._MEIPASS`) | `packaging/FrameVault.spec` |
| WiX Toolset v4 Native MSI Installer (`FrameVault_4.1.0_x64.msi`) | **Configured & Ready** (per-user, Desktop + Start Menu shortcuts) | `packaging/FrameVault.wxs` |
| Inno Setup 6 EXE Installer (`FrameVault_Setup_4.1.0_x64.exe`) | **Configured & Ready** (per-user, Desktop + Start Menu shortcuts) | `packaging/FrameVault_Installer.iss` |
| Native `windows-latest` GitHub Actions CI/CD Release Workflow | **Configured & Ready** | `.github/workflows/build-windows-release.yml` |
| Reproducible Windows Build & Verification Scripts | **Configured & Ready** | `release/windows/build_windows_release.ps1`, `release/windows/verify_windows_release.ps1` |
| Compiled Windows Binaries (`.exe`, `.msi`, `Setup.exe`) | **Not compiled on Linux** — generated automatically by `windows-latest` CI or `build_windows_release.ps1` on Windows | Output path on Windows: `release/windows/` |

---

## 2. Windows Packaging Architecture & Hardening Completed

1. **PyInstaller Frozen-Bundle Compatibility (`sys._MEIPASS`):**
   - Added `get_resource_dir()` in `backend/core/config.py` and updated `backend/api/server.py` so bundled `frontend/` and `assets/` resolve reliably inside frozen `FrameVault.exe` without depending on development paths.
   - User database (`catalog.sqlite3`), thumbnail/preview caches, backups, quarantine, and logs resolve strictly to `%LOCALAPPDATA%\FrameVault`.
2. **Native Windowless Desktop Shell:**
   - Fixed `desktop/launch_windows.py` so PyWebView (Edge WebView2) is used first, and fallback Microsoft Edge `--app` mode waits on the window process (`proc.wait()`) instead of terminating the backend prematurely.
   - Configured `console=False`, embedded `framevault.ico`, and Windows `VSVersionInfo` (`4.1.0.0`) in `packaging/FrameVault.spec`.
3. **Least-Privilege Per-User Installers (MSI + Setup.exe):**
   - Both `FrameVault.wxs` (WiX v4 `.msi`) and `FrameVault_Installer.iss` (Inno Setup 6 `.exe`) install per-user under `%LOCALAPPDATA%\Programs\FrameVault` without requiring Administrator UAC elevation.
   - Both create Start Menu and Desktop shortcuts with `framevault.ico`, and uninstall cleanly without touching user photo libraries or catalog backups.

---

## 3. Automated Verification Results

### Executed & Passed Locally (Linux x64)
- **Automated Test & Security Regression Suite:** **17 / 17 tests PASSED** (`python3 -m unittest discover -s tests -v`), covering:
  - End-to-end import, thumbnail/preview generation, SQLite catalog persistence across restart, database corruption recovery, 1,000-JPEG benchmark (`~413 photos/s`, `13.0 ms` paginated query).
  - All 9 security hardening controls (localhost CSRF/CORS/DNS-rebinding protection, XSS escaping, path traversal & reserved Windows names, symlink rejection, template injection, crafted RAW DoS `< 0.05 s`, SQL injection).
  - v2.0 UI DOM binding audit (100% of `app.js` IDs exist in `index.html`), Smart Auto-Organize event detection + physical folder organization + rollback, Compare, and Delete Selected.
- **JavaScript Syntax Check (`node --check frontend/js/app.js`):** PASSED.
- **Windows Icon Binary Verification:** Verified `assets/framevault.ico` magic bytes (`00 00 01 00`) with 7 embedded resolutions (`16×16` to `256×256`).

### Automated on Windows (`windows-latest` CI Runner / Windows 10–11 Host)
When `.github/workflows/build-windows-release.yml` runs on GitHub Actions (`windows-latest`) or when `.\release\windows\build_windows_release.ps1` + `.\release\windows\verify_windows_release.ps1` are run on Windows 10/11:
1. Builds `dist\FrameVault\FrameVault.exe`, `release\windows\FrameVault_4.1.0_x64_Portable.zip`, `release\windows\FrameVault_4.1.0_x64.msi`, `release\windows\FrameVault_Setup_4.1.0_x64.exe`, and `release\windows\SHA256SUMS.txt`.
2. Executes silent per-user installation (`/VERYSILENT`), verifies `FrameVault.lnk` on Desktop and Start Menu, launches the installed `FrameVault.exe`, imports test photos, verifies SQLite persistence across restart, runs silent uninstallation, and verifies user photos remain untouched.
