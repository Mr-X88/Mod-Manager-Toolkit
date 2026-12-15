# Building Mod Manager Toolkit from source / Aus dem Quellcode bauen

## Schnellstart für Windows (Deutsch)

Du musst **kein Release-ZIP** wie Mod_Manager_Toolkit_v0.120.zip herunterladen und auch nicht erst in einen bestimmten Ordner wechseln.

Der folgende Block kann vollständig kopiert und in PowerShell eingefügt werden – auch wenn PowerShell in C:\Windows\System32 oder einem anderen Ordner geöffnet ist. Er lädt den **aktuellen Quellcode des GitHub-main-Branches**, baut daraus lokal die Windows-Version und speichert den fertigen Programmordner sowie die ZIP-Datei im Windows-Downloadordner.

### Voraussetzungen

- Windows 10 oder Windows 11 (64 Bit).
- PowerShell 5.1 oder neuer.
- Python 3.12 oder 3.13 (64 Bit), einschließlich **Python Launcher (py.exe)**.
- Internetverbindung für den Quellcode- und Paketdownload.

Git muss nicht installiert sein. Falls Python noch fehlt, installiere Python 3.12 oder 3.13 von [python.org](https://www.python.org/downloads/windows/). Achte im Installer darauf, den Python Launcher mitzuinstallieren. Öffne PowerShell danach erneut.

### Alles auf einmal kopieren und ausführen

1. PowerShell öffnen. Administratorrechte sind normalerweise nicht erforderlich.
2. Den **gesamten** folgenden Block kopieren.
3. In PowerShell einfügen und Enter drücken.
4. Warten, bis PowerShell **BUILD ERFOLGREICH** meldet.

~~~powershell
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Repository = "Mr-X88/Mod-Manager-Toolkit"
$WorkRoot = Join-Path $env:TEMP ("Mod-Manager-Toolkit-build-" + [guid]::NewGuid().ToString("N"))
$SourceZip = Join-Path $WorkRoot "latest-main-source.zip"
$ExtractRoot = Join-Path $WorkRoot "source"
$OriginalLocation = Get-Location
$BuildSucceeded = $false

try {
    # Check Python before downloading the source.
    $PythonLauncher = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if (-not $PythonLauncher) {
        throw "Python Launcher (py.exe) fehlt. Installiere Python 3.12 oder 3.13 (64 Bit) inklusive Python Launcher von https://www.python.org/downloads/windows/ und starte PowerShell danach erneut."
    }

    $PythonList = (& $PythonLauncher.Source -0p 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        throw "Die installierten Python-Versionen konnten nicht ermittelt werden. Bitte Python 3.12 oder 3.13 (64 Bit) inklusive Python Launcher installieren."
    }

    $SupportedPython = @("3.12", "3.13") |
        Where-Object { $PythonList -match ("(?<!\d)" + [regex]::Escape($_) + "(?!\d)") } |
        Select-Object -First 1

    if (-not $SupportedPython) {
        throw "Keine unterstützte Python-Version gefunden. Benötigt wird Python 3.12 oder 3.13 (64 Bit)."
    }

    Write-Host ""
    Write-Host "Python gefunden: $SupportedPython" -ForegroundColor Green
    Write-Host "Ermittle den aktuellsten Quellcode auf GitHub..." -ForegroundColor Cyan

    # Resolve the current main-branch commit, then download that exact source snapshot.
    $BranchInfo = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repository/branches/main" -Headers @{ "User-Agent" = "Mod-Manager-Toolkit-Build" }

    $CommitSha = [string]$BranchInfo.commit.sha
    if ($CommitSha -notmatch "^[0-9a-f]{40}$") {
        throw "GitHub hat keine gültige Commit-ID für den main-Branch zurückgegeben."
    }

    New-Item -ItemType Directory -Path $WorkRoot -Force | Out-Null
    Write-Host "Aktueller main-Commit: $CommitSha" -ForegroundColor Green
    Write-Host "Lade ausschließlich den Quellcode herunter (kein Release-Build)..." -ForegroundColor Cyan

    $SourceUrl = "https://codeload.github.com/$Repository/zip/$CommitSha"
    Invoke-WebRequest -Uri $SourceUrl -OutFile $SourceZip -UseBasicParsing

    if (-not (Test-Path -LiteralPath $SourceZip -PathType Leaf) -or (Get-Item -LiteralPath $SourceZip).Length -lt 1000) {
        throw "Der GitHub-Quellcode-Download ist fehlgeschlagen oder unvollständig."
    }

    New-Item -ItemType Directory -Path $ExtractRoot -Force | Out-Null
    Expand-Archive -LiteralPath $SourceZip -DestinationPath $ExtractRoot -Force

    # Find the project directory by its files; GitHub includes the commit ID in the directory name.
    $ProjectDirectory = Get-ChildItem -LiteralPath $ExtractRoot -Directory |
        Where-Object {
            (Test-Path -LiteralPath (Join-Path $_.FullName "pyproject.toml") -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $_.FullName "build_windows.ps1") -PathType Leaf)
        } |
        Select-Object -First 1

    if (-not $ProjectDirectory) {
        throw "Im heruntergeladenen GitHub-Quellcode wurden pyproject.toml und build_windows.ps1 nicht gefunden."
    }

    $ProjectRoot = $ProjectDirectory.FullName
    $VersionFile = Join-Path $ProjectRoot "src\mo2_vortex_bridge\version.py"
    $VersionMatch = Select-String -Path $VersionFile -Pattern '^APP_VERSION\s*=\s*"([^"]+)"$'

    if (-not $VersionMatch) {
        throw "Die Anwendungsversion konnte nicht aus dem Quellcode gelesen werden."
    }

    $AppVersion = $VersionMatch.Matches[0].Groups[1].Value
    Write-Host "Baue Mod Manager Toolkit v$AppVersion..." -ForegroundColor Cyan
    Write-Host "Der Build kann beim ersten Durchlauf einige Minuten benötigen." -ForegroundColor DarkGray

    # The project script selects Python and writes both outputs to the Windows Downloads folder.
    & (Join-Path $ProjectRoot "build_windows.ps1")

    if ($LASTEXITCODE -ne 0) {
        throw "Das Build-Skript wurde mit einem Fehler beendet."
    }

    # Resolve the same Downloads known folder used by build_windows.ps1.
    $DownloadsRoot = $null
    $DownloadsRegistryPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
    $DownloadsGuidName = "{374DE290-123F-4565-9164-39C4925E467B}"

    try {
        $DownloadsProperties = Get-ItemProperty -LiteralPath $DownloadsRegistryPath -ErrorAction Stop
        $DownloadsEntry = $DownloadsProperties.PSObject.Properties[$DownloadsGuidName]
        if ($DownloadsEntry -and $DownloadsEntry.Value) {
            $DownloadsRoot = [Environment]::ExpandEnvironmentVariables([string]$DownloadsEntry.Value)
        }
    }
    catch {
        # Use the normal Downloads path below if the known-folder value is unavailable.
    }

    if ([string]::IsNullOrWhiteSpace($DownloadsRoot)) {
        $DownloadsRoot = Join-Path ([Environment]::GetFolderPath("UserProfile")) "Downloads"
    }

    $BuildFolderName = "Mod-Manager-Toolkit-v$AppVersion-Windows-x64"
    $BuildFolder = Join-Path $DownloadsRoot $BuildFolderName
    $BuildArchive = Join-Path $DownloadsRoot ($BuildFolderName + ".zip")

    if (-not (Test-Path -LiteralPath $BuildFolder -PathType Container)) {
        throw "Der erwartete Build-Ordner wurde nicht gefunden: $BuildFolder"
    }
    if (-not (Test-Path -LiteralPath $BuildArchive -PathType Leaf)) {
        throw "Die fertige ZIP-Datei wurde nicht gefunden: $BuildArchive"
    }

    $BuildSucceeded = $true

    Write-Host ""
    Write-Host "BUILD ERFOLGREICH" -ForegroundColor Green
    Write-Host ""
    Write-Host "Fertiger Programmordner:" -ForegroundColor Cyan
    Write-Host $BuildFolder -ForegroundColor Green
    Write-Host ""
    Write-Host "Fertige ZIP-Datei:" -ForegroundColor Cyan
    Write-Host $BuildArchive -ForegroundColor Green
    Write-Host ""
    Write-Host "Verwendeter GitHub-Commit: $CommitSha" -ForegroundColor DarkGray
}
catch {
    Write-Host ""
    Write-Host "BUILD FEHLGESCHLAGEN: $($_.Exception.Message)" -ForegroundColor Red
    throw
}
finally {
    try {
        Set-Location -LiteralPath $OriginalLocation.Path
    }
    catch {
        # Keep the original build error visible if the starting directory is no longer available.
    }

    if ($BuildSucceeded) {
        Remove-Item -LiteralPath $WorkRoot -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host ""
        Write-Host "Temporäre Quelldateien wurden entfernt. Das fertige Build liegt im Downloadordner." -ForegroundColor Green
    }
    elseif (Test-Path -LiteralPath $WorkRoot) {
        Write-Host ""
        Write-Host "Quelldateien zur Fehlersuche wurden behalten unter:" -ForegroundColor Yellow
        Write-Host $WorkRoot -ForegroundColor Yellow
    }
}
~~~

### Was der Block automatisch erledigt

- Er funktioniert unabhängig davon, in welchem Ordner PowerShell geöffnet wurde – auch in C:\Windows\System32.
- Er fragt GitHub nach dem aktuellen Commit des Branches **main** und lädt genau diesen Quellstand.
- Er lädt **nicht** das Release-Archiv Mod_Manager_Toolkit_v0.120.zip und auch kein fertiges Programm herunter.
- Er verwendet das im Projekt enthaltene Build-Skript. Dieses erstellt eine eigene virtuelle Python-Umgebung, installiert die benötigten Pakete und baut die portable Windows-Anwendung.
- Das fertige Programm und die ZIP-Datei werden im tatsächlichen Windows-Downloadordner gespeichert – auch wenn dieser Ordner verschoben wurde.
- Nach erfolgreichem Build werden die temporären Quelldateien und die Build-Umgebung wieder gelöscht. Bei einem Fehler bleiben sie zur Fehlersuche erhalten.

Die Versionsnummer wird aus dem heruntergeladenen Quellcode gelesen. Wenn der main-Branch eine neuere Programmversion enthält, erhält das Build automatisch diese Versionsnummer.

## English quick-start

Copy the complete PowerShell block above and paste it into PowerShell. It can be started from any working directory; changing to the repository folder is not required.

The bootstrap checks for Python 3.12 or 3.13 (64-bit) and the Python Launcher, queries GitHub for the latest commit on the **main** branch, downloads that exact source snapshot from GitHub's source archive endpoint, and runs the repository's own Windows build script. It does **not** download the v0.120 release archive or a prebuilt application. Git is not required.

The resulting portable application folder and ZIP file are saved in the Windows Downloads known folder. The temporary source checkout and virtual environment are removed after a successful build. On failure, the temporary directory is kept and its path is printed.

## Build requirements and details

- Windows 10 or Windows 11, 64-bit.
- PowerShell 5.1 or later.
- Python 3.12 or 3.13, 64-bit, with Python Launcher (py.exe).
- Internet access for the GitHub source snapshot and Python build dependencies.
- No Git installation is required for the one-paste quick-start.

The build script selects Python 3.12 if available; otherwise it selects Python 3.13. It creates an isolated .build-venv, installs the application with the direct-vortex extra and the packages in requirements-build.txt, and runs PyInstaller in onedir mode.

## Run the application from a local source checkout (optional)

This is only needed for development or when you already have a source checkout. From the project directory, for Python 3.13:

~~~powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
~~~

For Python 3.12, replace 3.13 with 3.12.

## Run the tests (optional)

With the source environment activated:

~~~powershell
python -m unittest discover -s tests -v
~~~

Build output, virtual environments, Python bytecode and test caches are excluded from the repository. See the project README and LICENSE/NOTICE files for feature, license and attribution details.
