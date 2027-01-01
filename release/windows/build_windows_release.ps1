# Reproducible Windows x64 Build & Packaging Script for FrameVault v4.1.0
# Outputs:
#   release/windows/FrameVault_4.1.0_x64_Portable.zip  (contains FrameVault.exe + runtime)
#   release/windows/FrameVault_Setup_4.1.0_x64.exe     (Inno Setup 6 per-user installer)
#   release/windows/FrameVault_4.1.0_x64.msi           (WiX Toolset v4 per-user MSI installer)
#   release/windows/SHA256SUMS.txt

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $RepoRoot

$ReleaseDir = Join-Path $RepoRoot "release\windows"
New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null

Write-Host "[1/5] Running automated unit & security tests..." -ForegroundColor Cyan
python -m unittest discover -s tests -v

Write-Host "[2/5] Building native Windows x64 FrameVault.exe via PyInstaller..." -ForegroundColor Cyan
pyinstaller --noconfirm --clean packaging\FrameVault.spec

$ExePath = Join-Path $RepoRoot "dist\FrameVault\FrameVault.exe"
if (-not (Test-Path $ExePath)) {
    throw "PyInstaller build failed: $ExePath not found."
}

Write-Host "[3/5] Packaging Portable x64 ZIP..." -ForegroundColor Cyan
$PortableZip = Join-Path $ReleaseDir "FrameVault_4.1.0_x64_Portable.zip"
if (Test-Path $PortableZip) { Remove-Item $PortableZip -Force }
Compress-Archive -Path (Join-Path $RepoRoot "dist\FrameVault\*") -DestinationPath $PortableZip

Write-Host "[4/5] Building Windows MSI Installer via WiX Toolset v4..." -ForegroundColor Cyan
$WixCmd = Get-Command wix -ErrorAction SilentlyContinue
if ($WixCmd) {
    $MsiOut = Join-Path $ReleaseDir "FrameVault_4.1.0_x64.msi"
    wix build -arch x64 (Join-Path $RepoRoot "packaging\FrameVault.wxs") -o $MsiOut
    Write-Host "Built MSI: $MsiOut" -ForegroundColor Green
} else {
    Write-Warning "WiX v4 ('wix') not found on PATH. Install with: dotnet tool install --global wix"
}

Write-Host "[5/5] Building Windows EXE Installer via Inno Setup 6..." -ForegroundColor Cyan
$IsccCandidates = @(
    (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
)
$IsccPath = $IsccCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if ($IsccPath) {
    & $IsccPath (Join-Path $RepoRoot "packaging\FrameVault_Installer.iss")
    Write-Host "Built Inno Setup installer in $ReleaseDir" -ForegroundColor Green
} else {
    Write-Warning "Inno Setup 6 (ISCC.exe) not found. Skipping Setup.exe build."
}

# Generate SHA-256 checksums for all built artifacts
$Artifacts = Get-ChildItem -Path $ReleaseDir -File | Where-Object { $_.Extension -in ".exe", ".msi", ".zip" }
$ChecksumFile = Join-Path $ReleaseDir "SHA256SUMS.txt"
$Lines = foreach ($f in $Artifacts) {
    $h = (Get-FileHash -Path $f.FullName -Algorithm SHA256).Hash.ToLower()
    "$h  $($f.Name)"
}
$Lines | Set-Content -Path $ChecksumFile -Encoding UTF8
Write-Host "Build complete. Checksums written to $ChecksumFile" -ForegroundColor Green
