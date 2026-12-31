@echo off
title FrameVault v2.0 — Windows App Builder & Installer
echo ============================================================
echo   FrameVault v2.0 — Native Windows App Builder
echo ============================================================
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERROR] Python 3.11+ not found. Please install Python from python.org and check "Add Python to PATH".
    pause
    exit /b 1
)

if not exist ".venv" (
    echo [1/4] Creating local runtime environment...
    python -m venv .venv
)

echo [2/4] Installing dependencies & PyInstaller...
call .venv\Scripts\activate.bat
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt pyinstaller

echo [3/4] Running security & functional verification tests...
python -m unittest discover -s tests -v
if %errorlevel% neq 0 (
    echo [ERROR] Tests failed. Aborting build.
    pause
    exit /b 1
)

echo [4/4] Compiling standalone native FrameVault.exe (windowless, no console)...
pyinstaller --noconfirm --clean packaging\FrameVault.spec

if exist "dist\FrameVault\FrameVault.exe" (
    echo.
    echo [SUCCESS] Built standalone Windows application:
    echo   dist\FrameVault\FrameVault.exe
    echo.
    set /p LAUNCH="Launch FrameVault.exe now? (Y/N): "
    if /i "%LAUNCH%"=="Y" start "" "dist\FrameVault\FrameVault.exe"
) else (
    echo [ERROR] Build did not produce FrameVault.exe.
)
pause
