<#
.SYNOPSIS
    Builds FrameVault standalone Windows desktop executable and optional Inno Setup installer.
.EXAMPLE
    .\packaging\build_windows.ps1
#>

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "=== FrameVault v1.0.0 Windows Build ===" -ForegroundColor Cyan

if (-not (Test-Path ".venv")) {
    python -m venv .venv
}

& .\.venv\Scripts\Activate.ps1
pip install --upgrade pip
pip install -r requirements.txt pyinstaller

Write-Host "Running automated verification suite before packaging..." -ForegroundColor Yellow
python -m unittest discover -s tests -v

Write-Host "Building standalone FrameVault.exe via PyInstaller..." -ForegroundColor Yellow
pyinstaller --noconfirm --clean packaging\FrameVault.spec

Write-Host "Build complete: dist\FrameVault\FrameVault.exe" -ForegroundColor Green

$iscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if (Test-Path $iscc) {
    Write-Host "Compiling Windows installer via Inno Setup..." -ForegroundColor Yellow
    & $iscc packaging\FrameVault_Installer.iss
    Write-Host "Installer created in dist_installer\" -ForegroundColor Green
} else {
    Write-Host "Inno Setup 6 not found. Install Inno Setup 6 and compile packaging\FrameVault_Installer.iss to generate Setup.exe." -ForegroundColor DarkYellow
}
