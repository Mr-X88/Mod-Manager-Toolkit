param(
    [ValidateSet("Auto", "3.12", "3.13")]
    [string]$PythonVersion = "Auto"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

function Get-PythonInfo {
    param([Parameter(Mandatory = $true)][string]$Executable)
    try {
        $Output = & $Executable -c "import json,struct,sys; print(json.dumps({'version':'%d.%d' % (sys.version_info[0],sys.version_info[1]),'bits':struct.calcsize('P')*8,'executable':sys.executable}))" 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        return ([string]($Output | Select-Object -Last 1) | ConvertFrom-Json -ErrorAction Stop)
    }
    catch { return $null }
}

function Resolve-BuildPython {
    param([Parameter(Mandatory = $true)][string]$RequestedVersion)
    $Candidates = New-Object System.Collections.Generic.List[string]
    $PathPython = Get-Command -Name "python.exe" -ErrorAction SilentlyContinue
    if ($PathPython -and $PathPython.Source) { $Candidates.Add([string]$PathPython.Source) }

    $Launcher = Get-Command -Name "py.exe" -ErrorAction SilentlyContinue
    $Versions = if ($RequestedVersion -eq "Auto") { @("3.13", "3.12") } else { @($RequestedVersion) }
    if ($Launcher) {
        foreach ($Version in $Versions) {
            $Resolved = & $Launcher.Source "-$Version" -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                $Candidate = [string]($Resolved | Select-Object -Last 1)
                if (-not [string]::IsNullOrWhiteSpace($Candidate)) { $Candidates.Add($Candidate) }
            }
        }
    }

    foreach ($Candidate in ($Candidates | Select-Object -Unique)) {
        $Info = Get-PythonInfo -Executable $Candidate
        if (-not $Info) { continue }
        if ($Info.version -notin @("3.12", "3.13") -or [int]$Info.bits -ne 64) { continue }
        if ($RequestedVersion -ne "Auto" -and $Info.version -ne $RequestedVersion) { continue }
        return [PSCustomObject]@{
            Executable = [string]$Info.executable
            Version = [string]$Info.version
            Bits = [int]$Info.bits
        }
    }
    throw "No supported Python runtime was found. Install Python 3.12 or 3.13 (64-bit), or use -PythonVersion to select an installed version."
}

$Python = Resolve-BuildPython -RequestedVersion $PythonVersion
$PythonVersion = $Python.Version
$BasePython = $Python.Executable
Write-Host "Selected Python: $BasePython ($PythonVersion, $($Python.Bits)-bit)" -ForegroundColor Green

$VersionFile = Join-Path $ProjectRoot "src\mo2_vortex_bridge\version.py"
if (-not (Test-Path -LiteralPath $VersionFile -PathType Leaf)) { throw "Missing application version file: $VersionFile" }
$VersionMatch = Select-String -Path $VersionFile -Pattern '^APP_VERSION\s*=\s*"([^"]+)"$'
if (-not $VersionMatch) { throw "Could not read APP_VERSION from $VersionFile" }
$AppVersion = $VersionMatch.Matches[0].Groups[1].Value

$BuildVenv = Join-Path $ProjectRoot ".build-venv"
$BuildPython = Join-Path $BuildVenv "Scripts\python.exe"
$DistRoot = Join-Path $ProjectRoot "dist"
$AppDist = Join-Path $DistRoot "Mod Manager Toolkit"
$BuildTemp = Join-Path $ProjectRoot ".build-temp"
$ArchivePath = Join-Path $DistRoot "Mod-Manager-Toolkit-v$AppVersion-Windows-x64.zip"

$CreateVenv = $true
if (Test-Path -LiteralPath $BuildPython -PathType Leaf) {
    $Existing = Get-PythonInfo -Executable $BuildPython
    if ($Existing -and $Existing.version -eq $PythonVersion -and [int]$Existing.bits -eq 64) {
        $CreateVenv = $false
    } else {
        Remove-Item -LiteralPath $BuildVenv -Recurse -Force
    }
} elseif (Test-Path -LiteralPath $BuildVenv) {
    Remove-Item -LiteralPath $BuildVenv -Recurse -Force
}

if ($CreateVenv) {
    & $BasePython -m venv $BuildVenv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the isolated build environment." }
}

$BuildInfo = Get-PythonInfo -Executable $BuildPython
if (-not $BuildInfo -or $BuildInfo.version -ne $PythonVersion -or [int]$BuildInfo.bits -ne 64) {
    throw "The isolated build environment does not use Python $PythonVersion x64."
}

& $BuildPython -m pip install --upgrade pip setuptools wheel
if ($LASTEXITCODE -ne 0) { throw "Could not install Python build tooling." }
& $BuildPython -m pip install -e ".[direct-vortex]"
if ($LASTEXITCODE -ne 0) { throw "Could not install Mod Manager Toolkit and direct-Vortex dependencies." }
& $BuildPython -m pip install -r requirements-build.txt
if ($LASTEXITCODE -ne 0) { throw "Could not install PyInstaller." }

foreach ($Required in @(
    "Mod_Manager_Toolkit.pyw", "languages", "cleanup_rules", "docs",
    "src\mo2_vortex_bridge\version.py"
)) {
    if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot $Required))) {
        throw "Required build input is missing: $Required"
    }
}

if (Test-Path -LiteralPath $DistRoot) { Remove-Item -LiteralPath $DistRoot -Recurse -Force }
if (Test-Path -LiteralPath $BuildTemp) { Remove-Item -LiteralPath $BuildTemp -Recurse -Force }
New-Item -ItemType Directory -Path $DistRoot -Force | Out-Null
New-Item -ItemType Directory -Path $BuildTemp -Force | Out-Null

$SourcePath = Join-Path $ProjectRoot "src"
$LanguagesData = "$(Join-Path $ProjectRoot 'languages');languages"
$CleanupData = "$(Join-Path $ProjectRoot 'cleanup_rules');cleanup_rules"
$DocsData = "$(Join-Path $ProjectRoot 'docs');docs"
& $BuildPython -m PyInstaller --noconfirm --clean --windowed --onedir `
    --name "Mod Manager Toolkit" `
    --distpath $DistRoot `
    --workpath $BuildTemp `
    --specpath $BuildTemp `
    --paths $SourcePath `
    --collect-all "mo2_vortex_bridge" `
    `
    --collect-all "plyvel_next" `
    --add-data $LanguagesData `
    --add-data $CleanupData `
    --add-data $DocsData `
    (Join-Path $ProjectRoot "Mod_Manager_Toolkit.pyw")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed to create the Windows application." }
if (-not (Test-Path -LiteralPath $AppDist -PathType Container)) { throw "PyInstaller output folder missing: $AppDist" }

foreach ($File in @(
    "README.md", "BUILDING.md", "LICENSE", "NOTICE.md", "FORKING.md",
    "UPSTREAM_REPOSITORY_URL.txt", "THIRD_PARTY_NOTICES.md"
)) {
    $SourceFile = Join-Path $ProjectRoot $File
    if (Test-Path -LiteralPath $SourceFile -PathType Leaf) {
        Copy-Item -LiteralPath $SourceFile -Destination $AppDist -Force
    }
}

Compress-Archive -Path (Join-Path $AppDist "*") -DestinationPath $ArchivePath -CompressionLevel Optimal -Force
if (-not (Test-Path -LiteralPath $ArchivePath -PathType Leaf)) { throw "Portable Windows ZIP was not created: $ArchivePath" }
if (Test-Path -LiteralPath $BuildTemp) { Remove-Item -LiteralPath $BuildTemp -Recurse -Force }
Write-Host "Portable build created: $ArchivePath" -ForegroundColor Green
Write-Host "Test the build on a clean Windows machine before publishing it." -ForegroundColor Yellow
