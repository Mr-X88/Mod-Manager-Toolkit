# Mod Manager Toolkit

**Version 0.111** · Windows 10/11 · Python 3.10+ (Python 3.12 empfohlen)

Das Mod Manager Toolkit ist ein eigenständiges Open-Source-Begleitprogramm für **Mod Organizer 2 (MO2)** und **Vortex**. Es überträgt ausgewählte Profildaten und Mod-Verwaltungsinformationen zwischen beiden Programmen, exportiert/importiert Collections, erstellt und öffnet Backups, bietet Bereinigungsfunktionen und verwaltet unterstützte Versionen von **Skyrim Special Edition**.

Es ersetzt weder MO2 noch Vortex, installiert keine Vortex-Erweiterung und ist kein allgemeiner Nexus-Mod-Downloader.

## Funktionen

### Profile Transfer — MO2 ↔ Vortex

Profile können in beide Richtungen übertragen werden. Je nach ausgewählten Datenkategorien, Quellprofil und Spielunterstützung können übernommen werden:

- Mod-Namen, ursprüngliche Archivnamen, Versionen, Nexus-IDs, Quellen, Kategorien und Mod-Typen.
- FOMOD-Installationsauswahl und weitere verfügbare Installationsmetadaten.
- Profilmitgliedschaft, Aktivierungsstatus und modbezogene Verwaltungsdaten.
- MO2-Prioritäten und Separatoren sowie Vortex-Regeln und Beziehungen wie Requires, Recommends, Provides und Incompatible.
- Plugin-Aktivierung und Ladereihenfolge. Ausdrücklich deaktivierte Quell-Plugins sollen nicht automatisch aktiviert werden.
- Profilbezogene Spiel-INIs, Plugin-Order-Dateien, Spielstände und LOOT-Benutzerregeln, sofern vorhanden und ausgewählt.
- Vortex-Downloadzuordnungen und manager-spezifische IDs, wenn sie zuverlässig auflösbar sind.

**Mod Matching** verwendet geordnete Regeln: Felder innerhalb einer Zeile sind UND-Bedingungen; mehrere Zeilen werden als geordnete ODER-Alternativen versucht. Mehrdeutige Zuordnungen werden gemeldet statt geraten.

### Collections — Export, Paketierung und Import

Collection-Daten können aus MO2- oder Vortex-Profilen exportiert und in folgende Ziele importiert werden:

- Ein MO2-Profil.
- Ein neues Vortex-Profil.
- Eine native Vortex Collection, wenn das Paket die erforderlichen Collection-Daten enthält.

Unterstützte Eingaben sind Vortex collection.json, Toolkit .mvtb und Toolkit Profile Data JSON. Profile Data JSON ist ein Toolkit-Austauschformat und keine native MO2-Profil-Datei oder rohe Vortex collection.json.

Collections können Mod-Mitgliedschaft, Required-/Recommended-Zuordnungen, Phasen, Regeln, Vortex-Beziehungen, Profilstatus und ausgewählte Profildaten erhalten. Optionale installierte Mod-Dateien werden in einer separaten .mods.zip gespeichert. 7-Zip wird bevorzugt; Python ZIP dient als Fallback. Das Zusatzarchiv muss beim Paket liegen oder separat ausgewählt werden.

### Backup & Restore

MO2- und Vortex-Verwaltungsdaten werden in .mvtbackup gesichert. Installierte Mod-Dateien und Download-Archive können unabhängig voneinander in einer zusätzlichen *_mod-files.zip gespeichert werden. Bei der Wiederherstellung kann das Hauptbackup ohne große Nutzdaten eingespielt werden. Automatische Rollback-Backups vor Profile Transfer und Collections enthalten nur Verwaltungsdaten. Ältere vollständige .mvtbackup-Dateien bleiben unterstützt.

### Cleanup & Wartung

Vor Löschvorgängen erstellt das Toolkit eine Vorschau. Je nach Manager und Spiel können bereinigt werden:

- Mods, die von keinem relevanten Profil mehr verwendet werden.
- Mods, die in allen Profilen deaktiviert sind.
- Installierte Mod-Datensätze und Mod-Daten des ausgewählten Spiels.
- Download-Archive, die keinem installierten Mod zugeordnet sind.
- Eine ausgewählte Spielkategorie mit den zugehörigen Verwaltungsdaten.
- Dateien eines ausgewählten Spielordners anhand expliziter Schutzregeln.

MO2 und Vortex benötigen unterschiedliche Bereinigungswege. Vortex-Staging, Deployment und gemeinsam genutzte Downloads werden gesondert behandelt. Unklare oder geschützte Dateien werden nicht auf Verdacht gelöscht. Die Vorschau muss vor dem Anwenden geprüft werden.

### Skyrim Special Edition Version Manager

Ein separates Werkzeug für unterstützte Skyrim-Special-Edition-Installationen. Es erkennt die EXE-Version und den Storefront-Typ, zeigt kompatible Quellen, prüft lokale Patch-/Build-Dateien und kann unterstützte Patches/Builds mit Fortschritt und Rollback-Schutz anwenden.

- **Steam-Vollversionen:** Reliquary wird für Katalogerkennung, Download und Integritätsprüfung verwendet.
- **Steam- und GOG-Patches:** SSEVSS-Patches werden nur bei exakt passendem Store-/Ausgangs-/Zielversionspaar angewendet. Steam- und GOG-Patches sind nicht austauschbar.
- **Manuelle Patch-Dateien:** lokale ZIP-/7z-/RAR-Dateien können ausgewählt und geprüft werden.
- **Eigene HTTPS-Quelle:** Download-only; unverschlüsseltes HTTP wird abgelehnt.

Der Versionsmanager unterstützt nur Skyrim Special Edition. Skyrim Legendary Edition und Skyrim VR werden von diesem Versionswechsel-Werkzeug nicht abgedeckt. Epic- und Xbox-/Microsoft-Store-Installationen können erkannt werden, haben aber keine integrierte verifizierte automatische Patchquelle. Die GOG-Unterstützung hängt von den verfügbaren SSEVSS-Paaren ab; dokumentierte Ausgangsversionen sind 1.6.659, 1.6.1170 und 1.6.1179.

## Unterstützte Modmanager und Spiele

| Modmanager | Unterstützung |
|---|---|
| Mod Organizer 2 | Profile lesen und schreiben für erkannte Instanzen und unterstützte Spielkonfigurationen. |
| Vortex | Profile, Collections, Verwaltungsdaten und Download-/Staging-Metadaten für erkannte Instanzen. |
| Andere Modmanager | Derzeit nicht als direkte Quell- oder Zielmanager unterstützt. |

Die Cross-Manager-Spielzuordnung enthält explizite Identitäten für:

- **The Elder Scrolls:** Skyrim Legendary Edition, Skyrim Special Edition, Skyrim VR, Oblivion, Morrowind und The Elder Scrolls Online.
- **Fallout:** Fallout 3, Fallout 4, Fallout 4 VR und Fallout: New Vegas.
- **Weitere Spiele:** Starfield, Cyberpunk 2077, Enderal (einschließlich Special Edition), Dragon Age: Origins, Darkest Dungeon, Dark Souls, Divinity: Original Sin 2, Kerbal Space Program, Kingdom Come: Deliverance, Mount & Blade II: Bannerlord, No Man's Sky, Stardew Valley, The Witcher 3: Wild Hunt und Valheim.

Diese Liste beschreibt Spiel-ID-Zuordnungen, **nicht die Garantie, dass jede Funktion bei jedem Spiel verfügbar ist**. Das Spiel muss von der installierten Manager-/Spielerweiterung erkannt werden und benötigte Quelldaten müssen vorhanden sein. Plugin-Aktivierung, Ladereihenfolge, Spielstände, INIs und Skyrim-Patching sind spielabhängig. Anniversary Edition wird als Skyrim-Special-Edition-Laufzeitkontext behandelt, nicht als eigene Spielidentität.

## Formate und Werkzeuge

- **.mvtb:** Toolkit-Collection-Paket; aktuelle Exporte sind lesbare JSON-Container, ältere ZIP-basierte Pakete bleiben unterstützt.
- **Profile Data JSON:** Toolkit-Austauschformat.
- **.mods.zip:** optionale Mod-Dateien für Collections.
- **.mvtbackup:** Hauptdatei eines Verwaltungsdaten-Backups.
- ***_mod-files.zip:** optionales Backup-Zusatzarchiv für installierte Mods und/oder Downloads.
- **7-Zip:** optional für schnelleres Archivieren/Entpacken; Python ZIP ist der Fallback.
- **plyvel-next:** optionaler Zugriff auf ältere Vortex-LevelDB-Datenbanken.
- **Reliquary / hpatchz:** externe Werkzeuge für den Skyrim-SE-Version-Workflow; eigene Lizenzen beachten.

## Voraussetzungen und Grenzen

- Unterstützte Desktop-Plattform: Windows 10/11.
- Python 3.10 oder neuer für Quellcode-Ausführung; Python 3.12 wird empfohlen und für Windows-Builds verwendet.
- Direkter Zugriff auf ältere Vortex-LevelDB-Datenbanken benötigt eine kompatible plyvel-next-Installation über das direct-vortex-Extra. Unterstützte aktuelle dateibasierte Vortex-Datenbanken werden soweit möglich über die Vortex-CLI bearbeitet.
- MO2 und Vortex müssen für Datenbankzugriffe und Schreibvorgänge vollständig geschlossen sein.
- Fehlende Mod-Dateien, Nexus-IDs, Spielstände oder Metadaten können nicht rekonstruiert werden.
- Nicht jede managerspezifische Einstellung hat ein Gegenstück im anderen Manager; nicht übertragbare Felder werden soweit möglich in Austauschmetadaten erhalten oder gemeldet.
- Automatisierte Tests ersetzen keinen realen Windows-Test mit den installierten Managern und Spielen.

## Nexus-Mods-Integration und Richtlinienstatus

Die Nexus-Integration ist optional und nutzerinitiiert. Der Quellcode verwendet Nexus-API-Metadatenendpunkte für ausgewählte Profil-/Collection-Abhängigkeiten sowie Skyrim-Patch-Metadaten und Downloadlinks. API-Anfragen enthalten Application-Name und Application-Version. Ein in der GUI eingegebener API-Key bleibt im Arbeitsspeicher; optionale Abfragen lesen alternativ MVTB_NEXUS_API_KEY aus der Benutzerumgebung. Der Key wird nicht in Einstellungen, Pakete oder Logs geschrieben.

**Vor einer allgemeinen öffentlichen Veröffentlichung bestehen offene Nexus-Richtlinienpunkte:** Öffentliche Anwendungen müssen bei Nexus registriert werden; persönliche API-Keys sind laut AUP nur für Tests oder private Nutzung vorgesehen. Außerdem enthält der Quellcode einen aktiven automatisierten HTML-/Website-Parser für eine Nexus-Files-Seite und ein Widget im Skyrim-Version-Workflow. Abschnitt 11 der Nexus-Nutzungsbedingungen verbietet automatisiertes Web-Scraping. Die Integration darf erst als freigegeben beworben werden, wenn die Anwendung registriert und der Scraping-Weg ersetzt oder ausdrücklich genehmigt wurde. Details: [Richtlinienprüfung auf Deutsch](docs/POLICY_COMPLIANCE.de.md).

Das Toolkit betreibt keinen Mod-Katalog, spiegelt keine großen Nexus-Datenbestände auf einen eigenen Server und umgeht keine Downloadberechtigungen. Nutzer müssen die Lizenzen und Erlaubnisse der Mod-Autoren beachten. Drittanbieter-Mod-Payloads dürfen nicht öffentlich geteilt werden, sofern die Rechteinhaber dies nicht erlauben.

## Selbst bauen

Voraussetzungen: Windows 10/11, Git und Python 3.12 (64 Bit empfohlen).

```powershell
git clone Mr-X88/Mod-Manager-Toolkit.git
Set-Location Mod-Manager-Toolkit
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
```

Portablen Windows-Build erstellen:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1 -PythonVersion 3.12
```

Tests ausführen:

```powershell
python -m unittest discover -s tests -v
```

Details stehen in BUILDING.md.

## Lizenz und modifizierte Versionen

GNU GPL-3.0-or-later mit zusätzlichen Attribution- und Kennzeichnungshinweisen in NOTICE.md. Modifizierte Weitergaben müssen als verändert/inoffiziell gekennzeichnet sein, Bearbeiter und Datum nennen und auf das Originalprojekt verweisen:

Mr-X88/Mod-Manager-Toolkit

Das Toolkit ist ein unabhängiges Community-Projekt und steht in keiner offiziellen Verbindung zu Nexus Mods, MO2, Vortex, Bethesda, Steam, GOG oder den Autoren externer Werkzeuge.
