# Downloads the current main-branch source and builds the portable Windows application.
# Compatible with Windows PowerShell 5.1.

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Repository = "Mr-X88/Mod-Manager-Toolkit"
$WorkRoot = Join-Path $env:TEMP ("Mod-Manager-Toolkit-build-" + [guid]::NewGuid().ToString("N"))
$SourceZip = Join-Path $WorkRoot "latest-main-source.zip"
$ExtractRoot = Join-Path $WorkRoot "source"
$OriginalLocation = Get-Location

try {
    # Check that a supported 64-bit Python installation is available.
    $PythonLauncher = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if (-not $PythonLauncher) {
        throw "Python Launcher (py.exe) wurde nicht gefunden. Installiere Python 3.12 oder 3.13 (64 Bit) inklusive Python Launcher von https://www.python.org/downloads/windows/ und starte PowerShell danach erneut."
    }

    $PythonList = (& $PythonLauncher.Source -0p 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        throw "Die installierten Python-Versionen konnten nicht ermittelt werden."
    }

    $SupportedPython = @("3.12", "3.13") |
        Where-Object { $PythonList -match ("(?<!\d)" + [regex]::Escape($_) + "(?!\d)") } |
        Select-Object -First 1

    if (-not $SupportedPython) {
        throw "Python 3.12 oder 3.13 (64 Bit) wurde nicht gefunden. Bitte Python inklusive Python Launcher installieren."
    }

    Write-Host ""
    Write-Host "Python gefunden: $SupportedPython" -ForegroundColor Green
    Write-Host "Lade den aktuellen Quellcode des GitHub-main-Branches..." -ForegroundColor Cyan

    New-Item -ItemType Directory -Path $WorkRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $ExtractRoot -Force | Out-Null

    # Download the current branch archive directly. This avoids assumptions about
    # Git commit ID length (SHA-1 vs. SHA-256) and never downloads a release asset.
    $SourceUrl = "https://codeload.github.com/$Repository/zip/refs/heads/main"
    Invoke-WebRequest -Uri $SourceUrl -OutFile $SourceZip -UseBasicParsing

    if (-not (Test-Path -LiteralPath $SourceZip -PathType Leaf) -or (Get-Item -LiteralPath $SourceZip).Length -lt 1000) {
        throw "Der GitHub-Quellcode-Download ist fehlgeschlagen oder unvollständig."
    }

    Expand-Archive -LiteralPath $SourceZip -DestinationPath $ExtractRoot -Force

    # Locate the project root without relying on the archive's generated folder name.
    $ProjectDirectory = Get-ChildItem -LiteralPath $ExtractRoot -Directory |
        Where-Object {
            (Test-Path -LiteralPath (Join-Path $_.FullName "pyproject.toml") -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $_.FullName "build_windows.ps1") -PathType Leaf)
        } |
        Select-Object -First 1

    if (-not $ProjectDirectory) {
        throw "Im heruntergeladenen Quellcode wurden pyproject.toml und build_windows.ps1 nicht gefunden."
    }

    $ProjectRoot = $ProjectDirectory.FullName
    $VersionFile = Join-Path $ProjectRoot "src\mo2_vortex_bridge\version.py"
    if (-not (Test-Path -LiteralPath $VersionFile -PathType Leaf)) {
        throw "Die Versionsdatei fehlt: $VersionFile"
    }

    $VersionMatch = Select-String -Path $VersionFile -Pattern '^APP_VERSION\s*=\s*"([^"]+)"$'
    if (-not $VersionMatch) {
        throw "Die Anwendungsversion konnte nicht aus dem Quellcode gelesen werden."
    }

    $AppVersion = $VersionMatch.Matches[0].Groups[1].Value
    Write-Host "Quellstand: GitHub main" -ForegroundColor Green
    Write-Host "Baue Mod Manager Toolkit v$AppVersion mit Python $SupportedPython..." -ForegroundColor Cyan
    Write-Host "Beim ersten Build werden die benötigten Pakete installiert." -ForegroundColor DarkGray
    Write-Host ""

    # Run the repository's own build script. It stores both outputs in Downloads.
    & (Join-Path $ProjectRoot "build_windows.ps1") -PythonVersion $SupportedPython

    if ($LASTEXITCODE -ne 0) {
        throw "Das Build-Skript wurde mit einem Fehlercode beendet: $LASTEXITCODE"
    }

    # Verify the output in the Windows Downloads known folder.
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
        # Fall back to the standard Downloads location if Windows has no registry value.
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
        throw "Die fertige Programmdatei wurde nicht gefunden: $ApplicationExe"
    }
    if (-not (Test-Path -LiteralPath $BuildArchive -PathType Leaf)) {
        throw "Die fertige ZIP-Datei wurde nicht gefunden: $BuildArchive"
    }

    # Return to the original directory before removing the temporary source tree.
    Set-Location -LiteralPath $OriginalLocation.Path
    Remove-Item -LiteralPath $WorkRoot -Recurse -Force -ErrorAction SilentlyContinue

    Write-Host ""
    Write-Host "BUILD ERFOLGREICH" -ForegroundColor Green
    Write-Host ""
    Write-Host "Fertiger Programmordner:" -ForegroundColor Cyan
    Write-Host $BuildFolder -ForegroundColor Green
    Write-Host ""
    Write-Host "Fertige ZIP-Datei:" -ForegroundColor Cyan
    Write-Host $BuildArchive -ForegroundColor Green
    Write-Host ""
    Write-Host "Die temporären Quelldateien wurden entfernt." -ForegroundColor Green
}
catch {
    try {
        Set-Location -LiteralPath $OriginalLocation.Path
    }
    catch {
        # Preserve the original build error.
    }

    Write-Host ""
    Write-Host "BUILD FEHLGESCHLAGEN: $($_.Exception.Message)" -ForegroundColor Red
    if (Test-Path -LiteralPath $WorkRoot) {
        Write-Host "Temporäre Dateien zur Fehlersuche liegen unter:" -ForegroundColor Yellow
        Write-Host $WorkRoot -ForegroundColor Yellow
    }
    throw
}
