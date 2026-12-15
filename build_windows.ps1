param(
    [string]$PythonVersion = "3.12"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

$BuildVenv = Join-Path $ProjectRoot ".build-venv"
$BuildPython = Join-Path $BuildVenv "Scripts\python.exe"
$DistRoot = Join-Path $ProjectRoot "dist"
$AppDist = Join-Path $DistRoot "Mod Manager Toolkit"
$VersionFile = Join-Path $ProjectRoot "src\mo2_vortex_bridge\version.py"
$VersionMatch = Select-String -Path $VersionFile -Pattern '^APP_VERSION\s*=\s*"([^"]+)"$'
if (-not $VersionMatch) {
    throw "Could not read APP_VERSION from $VersionFile"
}
$AppVersion = $VersionMatch.Matches[0].Groups[1].Value

if (-not (Test-Path $BuildPython)) {
    & py "-$PythonVersion" -m venv $BuildVenv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the build virtual environment." }
}

& $BuildPython -m pip install --upgrade pip setuptools wheel
if ($LASTEXITCODE -ne 0) { throw "Could not update Python build tooling." }

& $BuildPython -m pip install -e ".[direct-vortex]"
if ($LASTEXITCODE -ne 0) { throw "Could not install Mod Manager Toolkit and its optional direct-Vortex dependency." }

& $BuildPython -m pip install -r requirements-build.txt
if ($LASTEXITCODE -ne 0) { throw "Could not install PyInstaller." }

if (Test-Path $DistRoot) {
    Remove-Item -Recurse -Force $DistRoot
}

& $BuildPython -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --onedir `
    --name "Mod Manager Toolkit" `
    --paths "src" `
    --collect-all "mo2_vortex_bridge" `
    --collect-all "yaml" `
    --collect-all "plyvel_next" `
    --add-data "languages;languages" `
    --add-data "cleanup_rules;cleanup_rules" `
    --add-data "docs;docs" `
    "Mod_Manager_Toolkit.pyw"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }

if (-not (Test-Path $AppDist)) {
    throw "PyInstaller did not create the expected output folder: $AppDist"
}

foreach ($File in @(
    "README.md",
    "BUILDING.md",
    "LICENSE",
    "NOTICE.md",
    "FORKING.md",
    "UPSTREAM_REPOSITORY_URL.txt",
    "THIRD_PARTY_NOTICES.md"
)) {
    Copy-Item (Join-Path $ProjectRoot $File) -Destination $AppDist -Force
}

$ArchivePath = Join-Path $DistRoot "Mod-Manager-Toolkit-v$AppVersion-Windows-x64.zip"
Compress-Archive -Path (Join-Path $AppDist "*") -DestinationPath $ArchivePath -CompressionLevel Optimal -Force
if (-not (Test-Path $ArchivePath)) {
    throw "The portable release archive was not created: $ArchivePath"
}

Write-Host "Portable build created: $ArchivePath" -ForegroundColor Green
Write-Host "Test this build on a clean Windows machine before publishing it." -ForegroundColor Yellow
