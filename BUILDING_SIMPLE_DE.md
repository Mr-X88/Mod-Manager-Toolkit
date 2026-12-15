# Mod Manager Toolkit selbst bauen - einfache Anleitung

## Du musst nur eine Zeile kopieren

Mit diesem Befehl wird die **aktuelle Version aus dem GitHub-Quellcode** heruntergeladen und auf deinem Windows-PC selbst gebaut.

Es wird **nicht** das fertige Release-ZIP von GitHub als Build-Grundlage verwendet.

### Schritt 1

Windows PowerShell oeffnen.

Du musst nicht in einen bestimmten Ordner wechseln. Auch wenn dort **PS C:\WINDOWS\System32>** steht, ist das in Ordnung.

### Schritt 2

Kopiere diese **eine komplette Zeile**:

~~~powershell
$ErrorActionPreference='Stop'; Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $p=Join-Path $env:TEMP 'Mod_Manager_Toolkit.pyw'; if(Test-Path -LiteralPath $p){Remove-Item -LiteralPath $p -Force}; Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/Mr-X88/Mod-Manager-Toolkit/main/Mod_Manager_Toolkit.pyw' -OutFile $p -ErrorAction Stop; if(-not(Test-Path -LiteralPath $p -PathType Leaf)){throw 'Build bootstrap download failed.'}; Start-Process -FilePath $p -ArgumentList '--build-bootstrap'
~~~

Fuege die Zeile in PowerShell ein und druecke Enter.

**Wichtig:** Kopiere nur die Befehlszeile aus dem Codefeld. Nicht den Text **PS C:\WINDOWS\System32>** davor. Die Zeile ist absichtlich einzeilig, damit PowerShell keinen mehrzeiligen Scriptblock waehrend des Einfuegens vorzeitig ausfuehrt. Wenn sie auf deinem Bildschirm optisch umbricht, ist das nur die Anzeige und kein echter Zeilenumbruch im Befehl.

### Schritt 3

Es oeffnet sich ein Fenster zur Auswahl der Python-Installation:

1. Das Skript sucht nach installierten Python-Versionen.
2. Angezeigt werden nur Python 3.12 und 3.13 mit 64 Bit.
3. Waehle die Python-Installation aus, die fuer den Build verwendet werden soll.
4. Danach laedt das Skript den aktuellen Quellcode aus dem Branch **main** herunter.
5. Es startet den Build in einem eigenen PowerShell-Fenster und installiert die benoetigten Pakete in einer getrennten Build-Umgebung.
6. Es erstellt beide Build-Ergebnisse: den Programmordner mit der EXE und das portable ZIP-Archiv.
7. Am Ende zeigt PowerShell die Speicherorte an.

Der erste Build kann laenger dauern, weil Python-Pakete heruntergeladen und installiert werden.

## Wo liegen die fertigen Builds?

Beide Ergebnisse liegen in deinem Windows-Downloadordner:

- Programmordner: **Mod-Manager-Toolkit-v<VERSION>-Windows-x64**
- ZIP-Datei: **Mod-Manager-Toolkit-v<VERSION>-Windows-x64.zip**

Der Programmordner enthaelt die startbare Anwendung **Mod Manager Toolkit.exe** samt benoetigten Dateien. Das ZIP enthaelt denselben Programmordner.

Die Versionsnummer wird automatisch aus dem aktuellen Quellcode gelesen.

## Voraussetzungen

- Windows 10 oder Windows 11 (64 Bit).
- Python 3.12 oder 3.13 (64 Bit).
- Tcl/Tk-Komponente der normalen Python-Installation fuer das Auswahlfenster.
- Internetverbindung.
- Die Windows-Dateizuordnung fuer .pyw-Dateien sollte auf Python zeigen.

**Wichtig:** Der Python Launcher **py.exe** ist nicht erforderlich. Der Bootstrap erkennt Python-Installationen direkt und uebergibt den ausgewaehlten vollstaendigen Pfad zu python.exe an das Build-Skript.

Git musst du nicht installieren. Administratorrechte sind normalerweise nicht erforderlich.

Python fehlt? Lade es hier herunter: [Python fuer Windows](https://www.python.org/downloads/windows/). Achte beim Installieren darauf, dass Tcl/Tk und die Python-Dateizuordnungen aktiviert sind.

## Wenn etwas schiefgeht

Wenn keine passende Python-Version gefunden wird, installiere Python 3.12 oder 3.13 in 64 Bit.

Wenn eine Fehlermeldung erscheint, kopiere bitte die rote Fehlermeldung und die letzten Zeilen des PowerShell-Fensters. Das Skript behaelt bei einem Build-Fehler die temporaeren Quelldateien und zeigt deren Speicherort an.

## Was wird heruntergeladen?

Es werden die aktuelle Datei Mod_Manager_Toolkit.pyw, der aktuelle Quellcode und die benoetigten Python-Build-Pakete heruntergeladen. Das Programm und das portable ZIP werden lokal auf deinem PC gebaut. Das fertige Release-ZIP von GitHub wird nicht als Grundlage verwendet.
