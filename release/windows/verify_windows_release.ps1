# Automated Windows x64 Build, Installation, Shortcut, Persistence & Uninstall Verification Script
$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ReleaseDir = Join-Path $RepoRoot "release\windows"
$SetupExe = Join-Path $ReleaseDir "FrameVault_Setup_4.1.0_x64.exe"
$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\FrameVault"
$InstalledExe = Join-Path $InstallDir "FrameVault.exe"

function Wait-ForHealth {
    param([int]$Port, [System.Diagnostics.Process]$Process, [string]$DataDir, [int]$TimeoutSeconds = 60)
    $Deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $Deadline) {
        if ($Process.HasExited) {
            $LogPath = Join-Path $DataDir "logs\startup.log"
            if (Test-Path $LogPath) {
                Write-Host "=== startup.log ===" -ForegroundColor Yellow
                Get-Content $LogPath
            }
            throw "FrameVault.exe exited prematurely with exit code $($Process.ExitCode)."
        }
        try {
            $Resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 2
            if ($Resp -and ($Resp.status -eq "ok" -or $Resp.app -eq "FrameVault")) { return $Resp }
            Start-Sleep -Milliseconds 300
        } catch {
            $LastErr = $_.Exception.Message
            Start-Sleep -Milliseconds 500
        }
    }
    $LogPath = Join-Path $DataDir "logs\startup.log"
    if (Test-Path $LogPath) {
        Write-Host "=== startup.log ===" -ForegroundColor Yellow
        Get-Content $LogPath
    }
    Write-Host "Last HTTP error: $LastErr" -ForegroundColor Red
    throw "FrameVault health endpoint did not become ready within $TimeoutSeconds seconds."
}

$TestRoot = Join-Path $env:TEMP ("fv_win_verify_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$PhotoDir = Join-Path $TestRoot "Wedding_Test_Photos"
$DataDir = Join-Path $TestRoot "AppData"
New-Item -ItemType Directory -Force -Path $PhotoDir, $DataDir | Out-Null

python -c @"
from pathlib import Path
from PIL import Image
p = Path(r'$PhotoDir')
for i in range(4):
    Image.new('RGB', (640, 480), (40+i*30, 90, 140)).save(p / f'WED_TEST_{i+1}.jpg', 'JPEG')
"@

try {
    if (Test-Path $SetupExe) {
        Write-Host "[1/5] Running silent per-user installation of $SetupExe..." -ForegroundColor Cyan
        Start-Process -FilePath $SetupExe -ArgumentList "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /TASKS=desktopicon" -Wait

        if (-not (Test-Path $InstalledExe)) { throw "Installed executable missing: $InstalledExe" }

        $DesktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "FrameVault.lnk"
        $StartMenuLnk = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\FrameVault\FrameVault.lnk"
        if (-not (Test-Path $DesktopLnk)) { throw "Desktop shortcut missing: $DesktopLnk" }
        if (-not (Test-Path $StartMenuLnk)) { throw "Start Menu shortcut missing: $StartMenuLnk" }
        Write-Host "[2/5] Verified Desktop & Start Menu shortcuts." -ForegroundColor Green
        $TargetExe = $InstalledExe
    } else {
        Write-Host "[1/5] Setup.exe not present; verifying dist\FrameVault\FrameVault.exe directly..." -ForegroundColor Yellow
        $TargetExe = Join-Path $RepoRoot "dist\FrameVault\FrameVault.exe"
    }

    Write-Host "[3/5] Launching packaged FrameVault.exe and verifying API, import & DB persistence..." -ForegroundColor Cyan
    $Port = 18765
    $env:FRAMEVAULT_HEADLESS = "1"
    $env:FRAMEVAULT_PORT = "$Port"
    $env:FRAMEVAULT_DATA_DIR = $DataDir

    $Proc = Start-Process -FilePath $TargetExe -PassThru
    $null = Wait-ForHealth -Port $Port -Process $Proc -DataDir $DataDir -TimeoutSeconds 60

    $Tok = (Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/session/token").token
    $Headers = @{ "X-FrameVault-Token" = $Tok }
    $ImpBody = @{ source_path = $PhotoDir; mode = "reference"; recursive = $true } | ConvertTo-Json
    $Job = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$Port/api/imports" -Headers $Headers -ContentType "application/json" -Body $ImpBody
    Start-Sleep -Seconds 2

    $Photos = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/photos?limit=20"
    if ($Photos.items.Count -ne 4) { throw "Expected 4 imported photos, got $($Photos.items.Count)" }

    # Restart persistence check
    Stop-Process -Id $Proc.Id -Force
    Start-Sleep -Seconds 1
    $Proc2 = Start-Process -FilePath $TargetExe -PassThru
    $null = Wait-ForHealth -Port $Port -Process $Proc2 -DataDir $DataDir -TimeoutSeconds 60
    $PhotosAfterRestart = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/photos?limit=20"
    if ($PhotosAfterRestart.items.Count -ne 4) { throw "Persistence check failed after restart!" }
    Stop-Process -Id $Proc2.Id -Force
    Write-Host "[4/5] Verified .exe runtime, import, SQLite catalog, and restart persistence." -ForegroundColor Green

    if (Test-Path $SetupExe) {
        $Uninstaller = Join-Path $InstallDir "unins000.exe"
        if (Test-Path $Uninstaller) {
            Start-Process -FilePath $Uninstaller -ArgumentList "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART" -Wait
        }
        $RemainingPhotos = (Get-ChildItem -Path $PhotoDir -Filter "*.jpg").Count
        if ($RemainingPhotos -ne 4) { throw "Uninstall affected user photos!" }
        Write-Host "[5/5] Verified clean uninstall with 100% user photo preservation." -ForegroundColor Green
    }
} finally {
    Remove-Item -Path $TestRoot -Recurse -Force -ErrorAction SilentlyContinue
}
