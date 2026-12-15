param(
    [ValidateSet("Auto", "3.12", "3.13")]
    [string]$PythonVersion = "Auto"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

$PythonLauncher = Get-Command "py.exe" -ErrorAction SilentlyContinue
if (-not $PythonLauncher) {
    throw "Python Launcher (py.exe) was not found. Install Python 3.12 or 3.13 (64-bit), including the Python Launcher."
}

if ($PythonVersion -eq "Auto") {
    $LauncherList = & $PythonLauncher.Source -0p 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Could not list Python installations using 'py -0p'. Install Python 3.12 or 3.13 (64-bit)."
    }

    $AvailableText = $LauncherList | Out-String
    $PythonVersion = @("3.12", "3.13") |
        Where-Object { $AvailableText -match ("(?<!\d)" + [regex]::Escape($_) + "(?!\d)") } |
        Select-Object -First 1

    if (-not $PythonVersion) {
        throw "No supported Python installation was detected. Install Python 3.12 or 3.13 (64-bit). Detected installations: $AvailableText"
    }
}

$BuildVenv = Join-Path $ProjectRoot ".build-venv"
$BuildPython = Join-Path $BuildVenv "Scripts\python.exe"
$DistRoot = Join-Path $ProjectRoot "dist"
$AppDist = Join-Path $DistRoot "Mod Manager Toolkit"
$VersionFile = Join-Path $ProjectRoot "src\mo2_vortex_bridge\version.py"

if (-not (Test-Path -LiteralPath $VersionFile -PathType Leaf)) {
    throw "Application source not found. Open PowerShell in the extracted Mod Manager Toolkit repository. Missing: $VersionFile"
}

$VersionMatch = Select-String -Path $VersionFile -Pattern '^APP_VERSION\s*=\s*"([^"]+)"$'
if (-not $VersionMatch) {
    throw "Could not read APP_VERSION from $VersionFile"
}
$AppVersion = $VersionMatch.Matches[0].Groups[1].Value

$CreateVenv = $true
if (Test-Path -LiteralPath $BuildPython -PathType Leaf) {
    $ExistingInfo = & $BuildPython -c "import struct,sys; print('%d.%d;%d' % (sys.version_info[0],sys.version_info[1],struct.calcsize('P')*8))" 2>&1
    if ($LASTEXITCODE -eq 0 -and [string]($ExistingInfo | Select-Object -Last 1) -eq "$PythonVersion;64") {
        $CreateVenv = $false
    }
    else {
        Write-Host "Recreating the build environment for Python $PythonVersion x64..." -ForegroundColor Yellow
        Remove-Item -LiteralPath $BuildVenv -Recurse -Force
    }
}
elseif (Test-Path -LiteralPath $BuildVenv) {
    Remove-Item -LiteralPath $BuildVenv -Recurse -Force
}

if ($CreateVenv) {
    Write-Host "Creating an isolated Python $PythonVersion x64 build environment..." -ForegroundColor Cyan
    & $PythonLauncher.Source "-$PythonVersion" -m venv $BuildVenv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the build virtual environment with Python $PythonVersion." }
}

$PythonInfo = & $BuildPython -c "import struct,sys; print('%d.%d;%d' % (sys.version_info[0],sys.version_info[1],struct.calcsize('P')*8))" 2>&1
if ($LASTEXITCODE -ne 0) { throw "Could not start the build environment Python. Details: $PythonInfo" }
$PythonInfo = [string]($PythonInfo | Select-Object -Last 1)
if ($PythonInfo -ne "$PythonVersion;64") {
    throw "The build environment must use Python $PythonVersion 64-bit. Detected: $PythonInfo"
}

Write-Host "Building Mod Manager Toolkit v$AppVersion with Python $PythonInfo" -ForegroundColor Green

& $BuildPython -m pip install --upgrade pip setuptools wheel
if ($LASTEXITCODE -ne 0) { throw "Could not update Python build tooling." }

& $BuildPython -m pip install -e ".[direct-vortex]"
if ($LASTEXITCODE -ne 0) { throw "Could not install Mod Manager Toolkit and its optional direct-Vortex dependency." }

& $BuildPython -m pip install -r requirements-build.txt
if ($LASTEXITCODE -ne 0) { throw "Could not install PyInstaller." }

if (Test-Path -LiteralPath $DistRoot) {
    Remove-Item -LiteralPath $DistRoot -Recurse -Force
}

& $BuildPython -m PyInstaller --noconfirm --clean --windowed --onedir --name "Mod Manager Toolkit" --paths "src" --collect-all "mo2_vortex_bridge" --collect-all "yaml" --collect-all "plyvel_next" --add-data "languages;languages" --add-data "cleanup_rules;cleanup_rules" --add-data "docs;docs" "Mod_Manager_Toolkit.pyw"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }

if (-not (Test-Path -LiteralPath $AppDist -PathType Container)) {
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
    $SourceFile = Join-Path $ProjectRoot $File
    if (Test-Path -LiteralPath $SourceFile -PathType Leaf) {
        Copy-Item -LiteralPath $SourceFile -Destination $AppDist -Force
    }
}

$ArchivePath = Join-Path $DistRoot "Mod-Manager-Toolkit-v$AppVersion-Windows-x64.zip"
Compress-Archive -Path (Join-Path $AppDist "*") -DestinationPath $ArchivePath -CompressionLevel Optimal -Force
if (-not (Test-Path -LiteralPath $ArchivePath -PathType Leaf)) {
    throw "The portable release archive was not created: $ArchivePath"
}

Write-Host ""
Write-Host "Portable build created successfully:" -ForegroundColor Green
Write-Host $ArchivePath -ForegroundColor Green
Write-Host "Test this build on a clean Windows machine before publishing it." -ForegroundColor Yellow
