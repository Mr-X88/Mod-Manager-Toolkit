# Mod Manager Toolkit – MO2-/Vortex-Profiltransfer, Collections, Backup & Skyrim-SE-Version-Manager

**Version 0.120** · Windows 10/11 · Python 3.10+ (Python 3.12 empfohlen)

**Mod Manager Toolkit** ist ein Open-Source-Windows-Werkzeug für **Mod Organizer 2 (MO2) und Vortex**. Es überträgt MO2-Profile zu Vortex und Vortex-Profile zurück zu MO2, migriert Mod-Metadaten, ordnet Mods zu, importiert und exportiert Vortex Collections, sichert und restauriert Modmanager-Daten, bereinigt ungenutzte Mod-Daten und verwaltet unterstützte Versionen von **Skyrim Special Edition (Skyrim SE)**.

Typische Suchanfragen und Anwendungsfälle sind **MO2 zu Vortex übertragen**, **Vortex zu Mod Organizer 2**, **MO2 Profiltransfer**, **Vortex Collection importieren/exportieren**, **Modmanager Backup und Wiederherstellung** sowie **Skyrim SE Version Manager**.

Es ersetzt weder MO2 noch Vortex, installiert keine Vortex-Erweiterung und ist kein allgemeiner Nexus-Mod-Downloader.

## Download- und Release-Status

Die neueste lokal geprüfte Quellversion ist **v0.120**. Auf GitHub ist derzeit noch der ältere Release **v0.113** veröffentlicht; das v0.120-Quellarchiv wurde noch nicht in dieses Repository hochgeladen und ist noch kein GitHub-Release-Download. Ein fertiger Windows-Build v0.120 steht deshalb auf GitHub noch nicht bereit.

Das geprüfte Quellarchiv v0.120 ist 4.979.481 Bytes groß; SHA-256: `e5c519ace4bdb20a36f87b8b575e0a38467be573af5f12bb9cba40d3d0b7ed45`. Der Windows-Release-Workflow ist bereits auf `source/Mod_Manager_Toolkit_v0.120_source.zip` umgestellt. Sobald genau dieses geprüfte Archiv hinzugefügt wurde, führt GitHub Actions Tests und Windows-Build aus und veröffentlicht anschließend Quellcode- und Windows-ZIP als Release-Assets. Der ältere Release v0.113 bleibt bis dahin der letzte öffentliche Download.

## Funktionen schnell finden

Das Projekt ist auch für folgende Suchbegriffe und Aufgaben relevant:

- **MO2 zu Vortex / Vortex zu MO2:** ein Mod-Organizer-2-Profil zu Vortex übertragen oder Vortex-Profildaten zurück nach MO2 migrieren.
- **Mod Organizer 2 Profiltransfer:** Mod-Metadaten, Profilzugehörigkeit, FOMOD-Auswahl, Pluginstatus und unterstützte Profileinstellungen übernehmen.
- **Vortex Collection Manager:** Collection-Daten exportieren, paketieren und importieren; native Vortex-Collection-Abläufe, soweit unterstützt.
- **Mod Matching Tool:** Quellmods anhand konfigurierbarer Namen, Versionen, Archivnamen und Kennungen installierten Zielmods zuordnen.
- **Modmanager Backup & Restore:** Verwaltungsdaten von MO2/Vortex sichern und wiederherstellen; Mod-Dateien und Downloads optional in getrennten Archiven.
- **Skyrim SE Version Manager / Skyrim Downgrade und Upgrade:** unterstützte Skyrim-Special-Edition-Versionen und passende Steam-/GOG-Patchpaare verwalten.

Eine zweisprachige Funktionsübersicht steht in [docs/FEATURES.md](docs/FEATURES.md).

## Neu in Version 0.120

- Die Warnung zu fehlenden Quellarchiven wird in Transferberichten einheitlich als **Missing-import-data** angezeigt.
- Es handelt sich ausschließlich um eine Änderung der Warnmeldung und ihrer Lokalisierung. Erkennung, Kopieren und Übertragungsverhalten von Archiven bleiben unverändert.
- Der integrierte SSEVSS-Offline-Katalog aus v0.113 bleibt enthalten (18 ausgewählte Zuordnungen: 12 Steam und 6 GOG); benutzereigene File-ID-Zuordnungen haben weiterhin Vorrang.
- Der Parser der Nexus-Files-Seite, die automatische Erreichbarkeitsabfrage und die GUI-Eingabe für API-Keys bleiben entfernt.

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

Die Änderungen in v0.112/v0.113 entfernen den automatischen Parser für die Nexus-Files-Seite und das Nexus-Widget, die automatische Erreichbarkeitsabfrage der Files-Seite, die API-Key-Eingabe in der GUI, den Umgebungsvariablenpfad `MVTB_NEXUS_API_KEY` sowie den beschriebenen API-Key-basierten REST-Abfrageweg.

Version 0.113 enthält einen kleinen **lokalen SSEVSS-Offline-Katalog** mit nur den ausgewählten Zuordnungen, die der Skyrim-Special-Edition-Version-Manager benötigt:

- 18 ausgewählte Patch-Zuordnungen: 12 Steam und 6 GOG.
- Jede Zuordnung enthält die erforderliche Mod-/File-Identität und Patch-Metadaten, um die passende Nexus-Dateiseite zu öffnen.
- Bereits gespeicherte benutzereigene File-ID-Zuordnungen bleiben erhalten und haben Vorrang.
- Der Toolkit-Katalog wird lokal genutzt. Die Nexus-Files-Seite wird nicht wiederholt automatisch abgefragt oder ausgelesen; der Nutzer startet und beendet den manuellen Download im Browser.

Es handelt sich um eine kuratierte Auswahl, nicht um eine Kopie der vollständigen SSEVSS-Dateiliste. Das Toolkit lädt Dateien nicht automatisch über die Files-Seite herunter und umgeht keine Downloadberechtigungen.

**Verbleibender Integrationshinweis:** Die Anwendung verwendet weiterhin keyless Nexus GraphQL v2 für ausgewählte Profil-/Collection-Metadaten. Aus dem Repository geht nicht hervor, dass Nexus Mods die öffentliche Anwendung registriert oder genehmigt hat. Die Nexus-Integration darf daher nicht als offiziell genehmigt dargestellt werden. Vor öffentlicher Verteilung sind die aktuelle [Nexus API Acceptable Use Policy](https://help.nexusmods.com/article/114-api-acceptable-use-policy) und die [Nutzungsbedingungen](https://help.nexusmods.com/article/18-terms-of-service) erneut zu prüfen.

Nutzer müssen die Lizenzen und Erlaubnisse der Mod-Autoren beachten. Drittanbieter-Mod-Payloads dürfen nicht öffentlich geteilt werden, sofern die Rechteinhaber dies nicht erlauben.

## Selbst bauen

**Aktuelle Einschränkung des Repositorys:** Das GitHub-Repository enthält derzeit Projektdokumentation und den Release-Workflow, aber noch nicht den vollständigen Anwendungscode. Ein bloßer Klon dieses Repositorys reicht daher noch nicht aus, um die Anwendung auszuführen oder zu bauen.

Das geprüfte v0.120-Archiv ist die aktuelle Quellversion, wurde aber noch nicht unter `source/` eingecheckt oder als GitHub-Release-Asset veröffentlicht. Sobald `Mod_Manager_Toolkit_v0.120_source.zip` dort oder als Release-Download verfügbar ist, das vollständige Quellcodepaket entpacken und PowerShell im Projektverzeichnis öffnen.

Voraussetzungen: Windows 10/11, Git und Python 3.12 (64 Bit empfohlen).

```powershell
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

Weitere Details stehen in [BUILDING.md](BUILDING.md). Der GitHub-Actions-Workflow ist auf v0.120 eingestellt und startet, sobald das passende geprüfte Quellcodearchiv hinzugefügt wurde.

## Lizenz und modifizierte Versionen

GNU GPL-3.0-or-later mit zusätzlichen Attribution- und Kennzeichnungshinweisen in NOTICE.md. Modifizierte Weitergaben müssen als verändert/inoffiziell gekennzeichnet sein, Bearbeiter und Datum nennen und auf das Originalprojekt verweisen:

Mr-X88/Mod-Manager-Toolkit

Das Toolkit ist ein unabhängiges Community-Projekt und steht in keiner offiziellen Verbindung zu Nexus Mods, MO2, Vortex, Bethesda, Steam, GOG oder den Autoren externer Werkzeuge.
