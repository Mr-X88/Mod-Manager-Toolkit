# Mod Manager Toolkit – Build from the latest GitHub source

## Schnellstart für Windows (Deutsch)

Du musst **kein Release-ZIP** wie `Mod_Manager_Toolkit_v0.120.zip` herunterladen, Git installieren oder das Projekt manuell entpacken.

Der folgende kurze PowerShell-Block kann vollständig kopiert und eingefügt werden – auch wenn PowerShell in `C:\Windows\System32` oder einem anderen Ordner geöffnet ist. Er lädt das aktuelle Build-Hilfsskript von GitHub herunter. Dieses lädt anschließend den **aktuellen Quellcode des Branches `main`**, baut daraus die Windows-Anwendung und speichert das Ergebnis im Windows-Downloadordner.

### Voraussetzungen

- Windows 10 oder Windows 11 (64 Bit).
- Windows PowerShell 5.1 oder neuer.
- Python 3.12 oder 3.13 (64 Bit), einschließlich **Python Launcher (`py.exe`)**.
- Internetverbindung.

Git muss nicht installiert sein. Falls Python noch fehlt, installiere Python 3.12 oder 3.13 von [python.org](https://www.python.org/downloads/windows/). Achte im Installer darauf, den Python Launcher mitzuinstallieren.

### Alles auf einmal kopieren und ausführen

1. PowerShell öffnen. Administratorrechte sind normalerweise nicht erforderlich.
2. Den **gesamten** folgenden Block kopieren.
3. In PowerShell einfügen und Enter drücken.
4. Warten, bis **BUILD ERFOLGREICH** und die beiden Speicherpfade angezeigt werden.

~~~powershell
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$BootstrapPath = Join-Path $env:TEMP "Build-Mod-Manager-Toolkit.ps1"
$BootstrapUrl = "https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/build_latest.ps1"

Write-Host "Lade das aktuelle Build-Skript von GitHub..." -ForegroundColor Cyan
Invoke-WebRequest -Uri $BootstrapUrl -OutFile $BootstrapPath -UseBasicParsing

if (-not (Test-Path -LiteralPath $BootstrapPath -PathType Leaf)) {
    throw "Das Build-Skript konnte nicht heruntergeladen werden."
}

& $BootstrapPath
~~~

Das ist alles. Du musst weder `cd` noch `Set-Location` verwenden. Der Block funktioniert auch aus `C:\Windows\System32`.

### Was automatisch passiert

- Das aktuelle Build-Hilfsskript wird von [GitHub](https://github.com/Mr-X88/Mod-Manager-Toolkit/blob/main/build_latest.ps1) geladen.
- Das Hilfsskript lädt den Quellcode direkt aus dem aktuellen Branch `main` – **nicht** das Release-ZIP und keine fertige EXE.
- Die Versionsnummer wird aus dem Quellcode gelesen.
- Das vorhandene `build_windows.ps1` erstellt eine isolierte Python-Build-Umgebung, installiert die Abhängigkeiten und baut die Anwendung mit PyInstaller.
- Programmordner und ZIP-Datei werden im tatsächlichen Windows-Downloadordner gespeichert.
- Nach erfolgreichem Build werden temporäre Quell- und Build-Dateien entfernt. Bei einem Fehler bleiben die temporären Dateien zur Fehlersuche erhalten.

Die heruntergeladene Quelle entspricht dem Stand von `main`, der beim Start des Build-Hilfsskripts auf GitHub verfügbar ist.

## English quick-start

Copy the complete PowerShell block above and paste it into Windows PowerShell 5.1. It works from any current directory, including `C:\Windows\System32`.

The short bootstrap downloads `build_latest.ps1` from this repository's current `main` branch. That helper downloads the current source archive for `main`, then runs the repository's own `build_windows.ps1`. It does **not** download a release ZIP or a prebuilt executable. Git is not required.

Requirements: Windows 10/11 (64-bit), Windows PowerShell 5.1 or later, Python 3.12 or 3.13 (64-bit) with the Python Launcher (`py.exe`), and internet access. The portable application folder and ZIP file are saved in the Windows Downloads folder.

## Build requirements and details

- Windows 10 or Windows 11, 64-bit.
- Windows PowerShell 5.1 or later.
- Python 3.12 or 3.13, 64-bit, with Python Launcher (`py.exe`).
- Internet access for the GitHub source snapshot and Python build dependencies.
- No Git installation is required for the one-paste quick-start.

The build helper selects Python 3.12 if available; otherwise it selects Python 3.13. It uses the project build script to install the application with the `direct-vortex` extra and the packages in `requirements-build.txt`, then runs PyInstaller in onedir mode.

## Run the application from a local source checkout (optional)

This is only needed for development or when you already have a source checkout. From the project directory, for Python 3.13:

~~~powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
~~~

For Python 3.12, replace `3.13` with `3.12`.

## Run the tests (optional)

With the source environment activated:

~~~powershell
python -m unittest discover -s tests -v
~~~

Build output, virtual environments, Python bytecode and test caches are excluded from the repository. See the project README and LICENSE/NOTICE files for feature, license and attribution details.
