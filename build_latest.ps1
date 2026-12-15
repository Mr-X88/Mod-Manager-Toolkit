#requires -Version 5.1
<#
.SYNOPSIS
Builds the latest Mod Manager Toolkit source from GitHub main.
.DESCRIPTION
Downloads the current main-branch source archive, runs the repository build,
verifies the resulting executable and ZIP, and stores the result in Downloads.
Compatible with Windows PowerShell 5.1.
#>

[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Repository = "Mr-X88/Mod-Manager-Toolkit"
$WorkRoot = Join-Path $env:TEMP ("Mod-Manager-Toolkit-build-" + [guid]::NewGuid().ToString("N"))
$SourceZip = Join-Path $WorkRoot "latest-main-source.zip"
$ExtractRoot = Join-Path $WorkRoot "source"
$OriginalLocation = (Get-Location).Path
$BuildSucceeded = $false

try {
    Write-Host ""
    Write-Host "Mod Manager Toolkit - latest source build" -ForegroundColor Cyan
    Write-Host "Checking Python..." -ForegroundColor Cyan

    $PythonLauncher = Get-Command -Name "py.exe" -ErrorAction SilentlyContinue
    if (-not $PythonLauncher) {
        throw "Python Launcher (py.exe) was not found. Install Python 3.12 or 3.13 (64-bit) with the Python Launcher, then reopen PowerShell."
    }

    $PythonList = & $PythonLauncher.Source -0p 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) {
        throw "Could not list Python installations with py.exe -0p."
    }

    $SupportedPython = @("3.12", "3.13") |
        Where-Object {
            $PythonList -match ("(?<!\d)" + [regex]::Escape($_) + "(?!\d)")
        } |
        Select-Object -First 1

    if (-not $SupportedPython) {
        throw "Python 3.12 or 3.13 (64-bit) was not found. Install one of these versions with the Python Launcher."
    }

    Write-Host "Python selected: $SupportedPython" -ForegroundColor Green
    Write-Host "Downloading the current source from GitHub branch main..." -ForegroundColor Cyan

    New-Item -ItemType Directory -Path $WorkRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $ExtractRoot -Force | Out-Null

    $DownloadParameters = @{
        Uri = "https://codeload.github.com/$Repository/zip/refs/heads/main"
        OutFile = $SourceZip
        UseBasicParsing = $true
        ErrorAction = "Stop"
    }
    Invoke-WebRequest @DownloadParameters

    if (-not (Test-Path -LiteralPath $SourceZip -PathType Leaf)) {
        throw "The GitHub source archive was not downloaded."
    }

    if ((Get-Item -LiteralPath $SourceZip).Length -lt 1000) {
        throw "The downloaded GitHub source archive is unexpectedly small."
    }

    Expand-Archive -LiteralPath $SourceZip -DestinationPath $ExtractRoot -Force

    $ProjectDirectory = Get-ChildItem -LiteralPath $ExtractRoot -Directory |
        Where-Object {
            (Test-Path -LiteralPath (Join-Path $_.FullName "pyproject.toml") -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $_.FullName "build_windows.ps1") -PathType Leaf)
        } |
        Select-Object -First 1

    if (-not $ProjectDirectory) {
        throw "The downloaded source does not contain pyproject.toml and build_windows.ps1."
    }

    $ProjectRoot = $ProjectDirectory.FullName
    $VersionFile = Join-Path $ProjectRoot "src\mo2_vortex_bridge\version.py"

    if (-not (Test-Path -LiteralPath $VersionFile -PathType Leaf)) {
        throw "Application version file not found: $VersionFile"
    }

    $VersionMatch = Select-String -Path $VersionFile -Pattern '^APP_VERSION\s*=\s*"([^"]+)"$'
    if (-not $VersionMatch) {
        throw "Could not read APP_VERSION from the downloaded source."
    }

    $AppVersion = $VersionMatch.Matches[0].Groups[1].Value
    Write-Host "Source version: $AppVersion" -ForegroundColor Green
    Write-Host "Running the project's Windows build script..." -ForegroundColor Cyan
    Write-Host "The first build installs the required Python packages." -ForegroundColor DarkGray
    Write-Host ""

    $BuildScript = Join-Path $ProjectRoot "build_windows.ps1"

    # The build script throws on failed native build steps. Do not inspect
    # LASTEXITCODE here: it can contain a stale value after a PowerShell script.
    & $BuildScript -PythonVersion $SupportedPython

    $DownloadsRoot = $null
    $DownloadsRegistryPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
    $DownloadsGuidName = "{374DE290-123F-4565-9164-39C4925E467B}"

    try {
        $DownloadsValue = (Get-ItemProperty -LiteralPath $DownloadsRegistryPath -Name $DownloadsGuidName -ErrorAction Stop).$DownloadsGuidName
        if ($DownloadsValue) {
            $DownloadsRoot = [Environment]::ExpandEnvironmentVariables([string]$DownloadsValue)
        }
    }
    catch {
        $DownloadsRoot = $null
    }

    if ([string]::IsNullOrWhiteSpace($DownloadsRoot)) {
        $UserProfile = [Environment]::GetFolderPath("UserProfile")
        if ([string]::IsNullOrWhiteSpace($UserProfile)) {
            $UserProfile = $env:USERPROFILE
        }
        $DownloadsRoot = Join-Path $UserProfile "Downloads"
    }

    $BuildFolderName = "Mod-Manager-Toolkit-v$AppVersion-Windows-x64"
    $BuildFolder = Join-Path $DownloadsRoot $BuildFolderName
    $BuildArchive = Join-Path $DownloadsRoot ($BuildFolderName + ".zip")
    $ApplicationExe = Join-Path (Join-Path $BuildFolder "Mod Manager Toolkit") "Mod Manager Toolkit.exe"

    if (-not (Test-Path -LiteralPath $ApplicationExe -PathType Leaf)) {
        throw "The built application EXE was not found: $ApplicationExe"
    }

    if (-not (Test-Path -LiteralPath $BuildArchive -PathType Leaf)) {
        throw "The portable ZIP archive was not found: $BuildArchive"
    }

    $BuildSucceeded = $true
    Set-Location -LiteralPath $OriginalLocation
    Remove-Item -LiteralPath $WorkRoot -Recurse -Force -ErrorAction SilentlyContinue

    Write-Host ""
    Write-Host "BUILD SUCCESSFUL" -ForegroundColor Green
    Write-Host ""
    Write-Host "Application folder:" -ForegroundColor Cyan
    Write-Host $BuildFolder -ForegroundColor Green
    Write-Host ""
    Write-Host "ZIP archive:" -ForegroundColor Cyan
    Write-Host $BuildArchive -ForegroundColor Green
    Write-Host ""
    Write-Host "Both files are saved in your Windows Downloads folder." -ForegroundColor Green
    Write-Host "Temporary source and build files have been removed." -ForegroundColor Green
}
catch {
    try {
        Set-Location -LiteralPath $OriginalLocation
    }
    catch {
        # Keep the original error visible if the starting directory is unavailable.
    }

    Write-Host ""
    Write-Host ("BUILD FAILED: " + $_.Exception.Message) -ForegroundColor Red

    if (Test-Path -LiteralPath $WorkRoot) {
        Write-Host "Temporary files were kept for troubleshooting:" -ForegroundColor Yellow
        Write-Host $WorkRoot -ForegroundColor Yellow
    }

    throw
}
