# Mod Manager Toolkit selbst bauen - einfache Anleitung

## Du musst nur eine Zeile kopieren

Mit diesem Befehl wird die **aktuelle Version aus dem GitHub-Quellcode** heruntergeladen und auf deinem Windows-PC selbst gebaut.

Es wird **nicht** das Release-ZIP **Mod_Manager_Toolkit_v0.120.zip** heruntergeladen.

### Schritt 1

Windows PowerShell öffnen.

Du musst nicht in einen bestimmten Ordner wechseln. Auch wenn dort **PS C:\WINDOWS\System32>** steht, ist das in Ordnung.

### Schritt 2

Kopiere diese **eine komplette Zeile**:

~~~powershell
$ErrorActionPreference='Stop'; Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $p=Join-Path $env:TEMP 'MMT-Build.ps1'; if(Test-Path -LiteralPath $p){Remove-Item -LiteralPath $p -Force}; Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/build_latest.ps1' -OutFile $p -ErrorAction Stop; if(-not(Test-Path -LiteralPath $p -PathType Leaf)){throw 'Build helper download failed.'}; & $p
~~~

Fuege die Zeile in PowerShell ein und druecke Enter.

**Wichtig:** Kopiere nur die Befehlszeile aus dem Codefeld. Nicht den Text **PS C:\WINDOWS\System32>** davor. Die Zeile ist absichtlich einzeilig, damit PowerShell keinen mehrzeiligen Scriptblock waehrend des Einfuegens vorzeitig ausfuehrt. Wenn sie auf deinem Bildschirm optisch umbricht, ist das nur die Anzeige und kein echter Zeilenumbruch im Befehl.

### Schritt 3

Das Skript erledigt den Rest:

1. Es prueft, ob Python 3.12 oder 3.13 (64 Bit) installiert ist.
2. Es laedt das aktuelle Build-Skript von diesem GitHub-Projekt.
3. Es laedt den aktuellen Quellcode aus dem Branch **main**.
4. Es installiert die benoetigten Python-Pakete in einer eigenen Build-Umgebung.
5. Es erstellt das Windows-Programm und eine ZIP-Datei.
6. Es zeigt am Ende die Speicherorte an.

Der erste Build kann laenger dauern, weil Python-Pakete heruntergeladen und installiert werden.

## Wo liegt das fertige Build?

Beide Dateien liegen in deinem Windows-Downloadordner:

- Programmordner: **Mod-Manager-Toolkit-v<VERSION>-Windows-x64**
- ZIP-Datei: **Mod-Manager-Toolkit-v<VERSION>-Windows-x64.zip**

Die Versionsnummer wird automatisch aus dem aktuellen Quellcode gelesen.

## Voraussetzungen

- Windows 10 oder Windows 11 (64 Bit).
- Python 3.12 oder 3.13 (64 Bit), inklusive Python Launcher (**py.exe**).
- Internetverbindung.

Git musst du nicht installieren. Administratorrechte sind normalerweise nicht erforderlich.

Python fehlt? Lade es hier herunter: [Python fuer Windows](https://www.python.org/downloads/windows/). Waehle beim Installieren auch den **Python Launcher** aus. Danach PowerShell neu oeffnen.

## Wenn etwas schiefgeht

Wenn eine Fehlermeldung erscheint, kopiere bitte die rote Fehlermeldung und die letzten Zeilen der PowerShell-Ausgabe. Das Skript behaelt bei einem Fehler die temporaeren Dateien und zeigt deren Speicherort an.

## Was wird heruntergeladen?

Es werden nur der aktuelle Quellcode und die benoetigten Python-Build-Pakete heruntergeladen. Das Programm wird lokal auf deinem PC gebaut. Das fertige Release-ZIP von GitHub wird nicht als Grundlage verwendet.
