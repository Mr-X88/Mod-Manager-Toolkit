param(
    [ValidateSet("Auto", "3.12", "3.13")]
    [string]$PythonVersion = "Auto",
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

function Get-PythonRuntimeInfo {
    param([Parameter(Mandatory = $true)][string]$Executable)

    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) {
        return $null
    }

    try {
        $InfoOutput = & $Executable -c "import json,struct,sys; print(json.dumps({'version':'%d.%d' % (sys.version_info[0],sys.version_info[1]),'bits':struct.calcsize('P')*8,'executable':sys.executable}))" 2>$null
        if ($LASTEXITCODE -ne 0) {
            return $null
        }

        $InfoLine = [string]($InfoOutput | Select-Object -Last 1)
        return ($InfoLine | ConvertFrom-Json -ErrorAction Stop)
    }
    catch {
        return $null
    }
}

function Get-InstalledPythonPaths {
    $Paths = New-Object System.Collections.Generic.List[string]

    $PathCommand = Get-Command -Name "python.exe" -ErrorAction SilentlyContinue
    if ($PathCommand -and $PathCommand.Source) {
        $Paths.Add([string]$PathCommand.Source)
    }

    $RegistryRoots = @(
        "HKCU:\Software\Python\PythonCore",
        "HKLM:\Software\Python\PythonCore",
        "HKLM:\Software\WOW6432Node\Python\PythonCore"
    )

    foreach ($RegistryRoot in $RegistryRoots) {
        if (-not (Test-Path -LiteralPath $RegistryRoot)) {
            continue
        }

        foreach ($VersionKey in (Get-ChildItem -LiteralPath $RegistryRoot -ErrorAction SilentlyContinue)) {
            $InstallKeyPath = Join-Path $VersionKey.PSPath "InstallPath"
            if (-not (Test-Path -LiteralPath $InstallKeyPath)) {
                continue
            }

            try {
                $InstallKey = Get-Item -LiteralPath $InstallKeyPath -ErrorAction Stop
                $ExecutablePath = [string]$InstallKey.GetValue("ExecutablePath")
                $InstallDirectory = [string]$InstallKey.GetValue("")

                if (-not [string]::IsNullOrWhiteSpace($ExecutablePath)) {
                    $Paths.Add($ExecutablePath)
                }
                elseif (-not [string]::IsNullOrWhiteSpace($InstallDirectory)) {
                    $Paths.Add((Join-Path $InstallDirectory "python.exe"))
                }
            }
            catch {
                # Ignore incomplete or inaccessible Python registry entries.
            }
        }
    }

    $UniquePaths = @{}
    foreach ($CandidatePath in $Paths) {
        if ([string]::IsNullOrWhiteSpace($CandidatePath)) {
            continue
        }
        $ExpandedPath = [Environment]::ExpandEnvironmentVariables($CandidatePath.Trim('"'))
        if (Test-Path -LiteralPath $ExpandedPath -PathType Leaf) {
            $UniquePaths[$ExpandedPath.ToLowerInvariant()] = $ExpandedPath
        }
    }

    return @($UniquePaths.Values)
}

function Resolve-PythonExecutable {
    param(
        [string]$RequestedVersion,
        [string]$RequestedExecutable
    )

    if (-not [string]::IsNullOrWhiteSpace($RequestedExecutable)) {
        $Resolved = $RequestedExecutable
        if (-not (Test-Path -LiteralPath $Resolved -PathType Leaf)) {
            $Command = Get-Command -Name $RequestedExecutable -ErrorAction SilentlyContinue
            if ($Command -and $Command.Source) {
                $Resolved = $Command.Source
            }
        }

        if (-not (Test-Path -LiteralPath $Resolved -PathType Leaf)) {
            throw "The selected Python executable does not exist: $RequestedExecutable"
        }

        $ExplicitInfo = Get-PythonRuntimeInfo -Executable $Resolved
        if (-not $ExplicitInfo) {
            throw "The selected Python executable could not be started: $Resolved"
        }
        if ($ExplicitInfo.version -notin @("3.12", "3.13") -or [int]$ExplicitInfo.bits -ne 64) {
            throw "The build requires Python 3.12 or 3.13 (64-bit). Selected runtime: Python $($ExplicitInfo.version), $($ExplicitInfo.bits)-bit."
        }
        if ($RequestedVersion -ne "Auto" -and $ExplicitInfo.version -ne $RequestedVersion) {
            throw "The selected executable is Python $($ExplicitInfo.version), but Python $RequestedVersion was requested."
        }

        return [PSCustomObject]@{
            Executable = [string]$ExplicitInfo.executable
            Version = [string]$ExplicitInfo.version
            Bits = [int]$ExplicitInfo.bits
        }
    }

    $CandidateMatches = New-Object System.Collections.Generic.List[object]
    foreach ($CandidatePath in (Get-InstalledPythonPaths)) {
        $Info = Get-PythonRuntimeInfo -Executable $CandidatePath
        if (-not $Info) {
            continue
        }
        if ($Info.version -notin @("3.12", "3.13") -or [int]$Info.bits -ne 64) {
            continue
        }
        if ($RequestedVersion -ne "Auto" -and $Info.version -ne $RequestedVersion) {
            continue
        }

        $CandidateMatches.Add([PSCustomObject]@{
            Executable = [string]$Info.executable
            Version = [string]$Info.version
            Bits = [int]$Info.bits
        })
    }

    if ($CandidateMatches.Count -gt 0) {
        return ($CandidateMatches | Sort-Object @{ Expression = { if ($_.Version -eq "3.13") { 0 } else { 1 } } } | Select-Object -First 1)
    }

    # The Python Launcher is an optional fallback, not a build requirement.
    $PythonLauncher = Get-Command -Name "py.exe" -ErrorAction SilentlyContinue
    if ($PythonLauncher) {
        $VersionsToTry = if ($RequestedVersion -eq "Auto") { @("3.13", "3.12") } else { @($RequestedVersion) }
        foreach ($VersionToTry in $VersionsToTry) {
            $LauncherOutput = & $PythonLauncher.Source "-$VersionToTry" -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -ne 0) {
                continue
            }
            $LauncherPython = [string]($LauncherOutput | Select-Object -Last 1)
            $LauncherInfo = Get-PythonRuntimeInfo -Executable $LauncherPython
            if ($LauncherInfo -and $LauncherInfo.version -eq $VersionToTry -and [int]$LauncherInfo.bits -eq 64) {
                return [PSCustomObject]@{
                    Executable = [string]$LauncherInfo.executable
                    Version = [string]$LauncherInfo.version
                    Bits = [int]$LauncherInfo.bits
                }
            }
        }
    }

    $DetectedPaths = (Get-InstalledPythonPaths) -join [Environment]::NewLine
    throw "No supported Python installation was detected. Install Python 3.12 or 3.13 (64-bit), or pass -PythonExe with its full python.exe path. Detected candidates: $DetectedPaths"
}

$SelectedPython = Resolve-PythonExecutable -RequestedVersion $PythonVersion -RequestedExecutable $PythonExe
$PythonVersion = $SelectedPython.Version
$BasePythonExe = $SelectedPython.Executable
Write-Host "Selected Python: $BasePythonExe" -ForegroundColor Green

$BuildVenv = Join-Path $ProjectRoot ".build-venv"
$BuildPython = Join-Path $BuildVenv "Scripts\python.exe"
$VersionFile = Join-Path $ProjectRoot "src\mo2_vortex_bridge\version.py"

if (-not (Test-Path -LiteralPath $VersionFile -PathType Leaf)) {
    throw "Application source not found. Open PowerShell in the extracted Mod Manager Toolkit repository. Missing: $VersionFile"
}

$VersionMatch = Select-String -Path $VersionFile -Pattern '^APP_VERSION\s*=\s*"([^"]+)"$'
if (-not $VersionMatch) {
    throw "Could not read APP_VERSION from $VersionFile"
}
$AppVersion = $VersionMatch.Matches[0].Groups[1].Value

# Resolve the actual Windows Downloads known folder, including redirected locations.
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
    # Use the standard Downloads location if Windows does not expose the known-folder registry value.
}

if ([string]::IsNullOrWhiteSpace($DownloadsRoot)) {
    $UserProfile = [Environment]::GetFolderPath("UserProfile")
    if ([string]::IsNullOrWhiteSpace($UserProfile)) {
        $UserProfile = $env:USERPROFILE
    }
    $DownloadsRoot = Join-Path $UserProfile "Downloads"
}

if (-not (Test-Path -LiteralPath $DownloadsRoot -PathType Container)) {
    New-Item -ItemType Directory -Path $DownloadsRoot -Force | Out-Null
}

$BuildFolderName = "Mod-Manager-Toolkit-v$AppVersion-Windows-x64"
$BuildOutputFolder = Join-Path $DownloadsRoot $BuildFolderName
$AppDist = Join-Path $BuildOutputFolder "Mod Manager Toolkit"
$ArchivePath = Join-Path $DownloadsRoot "$BuildFolderName.zip"
$BuildTempRoot = Join-Path $ProjectRoot ".build-temp"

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
    & $BasePythonExe -m venv $BuildVenv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the build virtual environment with $BasePythonExe." }
}

$PythonInfo = & $BuildPython -c "import struct,sys; print('%d.%d;%d' % (sys.version_info[0],sys.version_info[1],struct.calcsize('P')*8))" 2>&1
if ($LASTEXITCODE -ne 0) { throw "Could not start the build environment Python. Details: $PythonInfo" }
$PythonInfo = [string]($PythonInfo | Select-Object -Last 1)
if ($PythonInfo -ne "$PythonVersion;64") {
    throw "The build environment must use Python $PythonVersion 64-bit. Detected: $PythonInfo"
}

Write-Host "Building Mod Manager Toolkit v$AppVersion with Python $PythonInfo" -ForegroundColor Green
Write-Host "Build destination: $DownloadsRoot" -ForegroundColor Cyan

& $BuildPython -m pip install --upgrade pip setuptools wheel
if ($LASTEXITCODE -ne 0) { throw "Could not update Python build tooling." }

& $BuildPython -m pip install -e ".[direct-vortex]"
if ($LASTEXITCODE -ne 0) { throw "Could not install Mod Manager Toolkit and its optional direct-Vortex dependency." }

& $BuildPython -m pip install -r requirements-build.txt
if ($LASTEXITCODE -ne 0) { throw "Could not install PyInstaller." }

# Remove only the previous output for this exact application version.
if (Test-Path -LiteralPath $BuildOutputFolder) {
    Remove-Item -LiteralPath $BuildOutputFolder -Recurse -Force
}
if (Test-Path -LiteralPath $ArchivePath) {
    Remove-Item -LiteralPath $ArchivePath -Force
}
if (Test-Path -LiteralPath $BuildTempRoot) {
    Remove-Item -LiteralPath $BuildTempRoot -Recurse -Force
}
New-Item -ItemType Directory -Path $BuildOutputFolder -Force | Out-Null
New-Item -ItemType Directory -Path $BuildTempRoot -Force | Out-Null

# Use absolute source paths because PyInstaller resolves data paths in the spec file
# relative to the spec directory, which is the temporary .build-temp folder.
$AppEntryPoint = Join-Path $ProjectRoot "Mod_Manager_Toolkit.pyw"
$SourcePath = Join-Path $ProjectRoot "src"
$LanguagesPath = "$(Join-Path $ProjectRoot 'languages');languages"
$CleanupRulesPath = "$(Join-Path $ProjectRoot 'cleanup_rules');cleanup_rules"
$DocsPath = "$(Join-Path $ProjectRoot 'docs');docs"

foreach ($RequiredPath in @($AppEntryPoint, $SourcePath, (Join-Path $ProjectRoot "languages"), (Join-Path $ProjectRoot "cleanup_rules"), (Join-Path $ProjectRoot "docs"))) {
    if (-not (Test-Path -LiteralPath $RequiredPath)) {
        throw "Required PyInstaller input path not found: $RequiredPath"
    }
}

& $BuildPython -m PyInstaller --noconfirm --clean --windowed --onedir --name "Mod Manager Toolkit" --distpath $BuildOutputFolder --workpath $BuildTempRoot --specpath $BuildTempRoot --paths $SourcePath --collect-all "mo2_vortex_bridge" --collect-all "yaml" --collect-all "plyvel_next" --add-data $LanguagesPath --add-data $CleanupRulesPath --add-data $DocsPath $AppEntryPoint
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }

if (-not (Test-Path -LiteralPath $AppDist -PathType Container)) {
    throw "PyInstaller did not create the expected output folder: $AppDist"
}

foreach ($File in @(
    "README.md",
    "BUILDING.md",
    "BUILDING_SIMPLE_DE.md",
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

Compress-Archive -Path (Join-Path $AppDist "*") -DestinationPath $ArchivePath -CompressionLevel Optimal -Force
if (-not (Test-Path -LiteralPath $ArchivePath -PathType Leaf)) {
    throw "The portable release archive was not created: $ArchivePath"
}

# The temporary PyInstaller work files are not part of the finished build.
if (Test-Path -LiteralPath $BuildTempRoot) {
    Remove-Item -LiteralPath $BuildTempRoot -Recurse -Force
}

Write-Host ""
Write-Host "Portable build created successfully!" -ForegroundColor Green
Write-Host ""
Write-Host "Build folder:" -ForegroundColor Cyan
Write-Host $BuildOutputFolder -ForegroundColor Green
Write-Host ""
Write-Host "ZIP archive:" -ForegroundColor Cyan
Write-Host $ArchivePath -ForegroundColor Green
Write-Host ""
Write-Host "Both build outputs are saved in your Windows Downloads folder:" -ForegroundColor Green
Write-Host $DownloadsRoot -ForegroundColor Green
Write-Host ""
Write-Host "Test this build on a clean Windows machine before publishing it." -ForegroundColor Yellow
