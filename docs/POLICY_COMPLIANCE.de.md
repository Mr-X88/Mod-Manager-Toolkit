# Prüfung externer Richtlinien und Integrationen

**Projekt:** Mod Manager Toolkit · **Version:** 0.112 · **Prüfdatum:** 13.12.2026

Dies ist eine technische Quellcode- und Richtlinienprüfung, keine Rechtsberatung und keine Genehmigung durch Nexus Mods oder Vortex. Richtlinien können sich ändern und sollten vor jeder Veröffentlichung erneut geprüft werden.

## Zusammenfassung

| Plattform | Aktueller Stand | Ergebnis |
|---|---|---|
| Nexus-Website | Keine automatisierten Files-Seiten-, Widget- oder HEAD-Abfragen mehr im Skyrim-Version-Workflow. Die Seite wird nur nach einer Nutzeraktion im normalen Browser geöffnet. | Der zuvor festgestellte Website-Scraping-Pfad wurde entfernt. |
| Nexus API | Persönliche API-Key-Oberfläche, Umgebungsvariable, Key-Validierung und Key-gestützte REST-Dateiabfragen wurden entfernt. Die optionale GraphQL-v2-Abfrage für ausgewählte Mod-Seiten-Metadaten bleibt ohne persönlichen Key bestehen. | Keine persönlichen API-Keys mehr. Registrierungsvorgaben für öffentliche Anwendungen bleiben wegen der verbleibenden API-Nutzung mit Nexus zu klären. |
| Vortex | Vortex-CLI, wo unterstützt; lokaler, offline arbeitender LevelDB-Kompatibilitätspfad für ältere Versionen. | Kein direkter Verstoß gegen die geprüften öffentlichen Vortex-Regeln festgestellt; direkte Datenbankzugriffe bleiben inoffiziell und versionsabhängig. |
| Mod-Dateien | Übertragung/Backup von Mod-Dateien ist als lokaler Vorgang zwischen Mod-Managern auf demselben PC beschrieben und in der Oberfläche mit einem Rechtehinweis versehen. | Das Toolkit erteilt keine Rechte zur Weitergabe fremder Mods. Nutzer müssen Autorenlizenzen beachten. |

## 1. Nexus Mods

### 1.1 Automatisierter Website-Zugriff

Im Skyrim-Version-Workflow wurden die frühere Funktion zum Abrufen der öffentlichen SSEVSS-Files-Seite, der Abruf des internen `ModFilesTab`-Widgets und das HTML-/JSON-Parsing der Antworten entfernt. Auch der frühere HTTP-HEAD-Verbindungstest gegen eine Nexus-Seite wurde entfernt: `test_https_source()` lehnt Nexus-URLs ab, statt eine Anfrage zu senden.

Der aktuelle SSEVSS-Ablauf arbeitet mit einem Offline-Katalog:

- `src/mo2_vortex_bridge/data/ssevss-file-id-map.json` ist die mitgelieferte Katalogdatei. Sie enthält in dieser Version bewusst keine erfundenen oder aus Test-Fixtures übernommenen File-IDs.
- Zusätzlich liest das Programm die vorhandene lokale Datei `ssevss-file-id-map.json` im benutzerspezifischen Toolkit-Datenordner. Bereits gespeicherte Zuordnungen früherer lokaler Installationen bleiben dadurch nutzbar.
- Ist noch keine Zuordnung vorhanden, öffnet das Programm nach Nutzeraktion die offizielle Nexus-Files-Seite im normalen Browser. Der Benutzer wählt dort die exakte Patchdatei, kopiert deren numerische `file_id` aus der URL und kann sie im Toolkit eingeben. Nach Bestätigung wird nur die Zuordnung Store/Ausgangsversion/Zielversion/File-ID/Dateiname lokal gespeichert.
- Bei späteren Starts wird die lokale Zuordnung ohne Netzwerkabfrage verwendet. Die passende offizielle dateispezifische Manual-Download-Seite wird im Browser geöffnet (`?tab=files&file_id=...&nmm=0`). Das Toolkit ruft die Mod-Datei nicht selbst über diesen Browser-Link ab.

Die manuelle Browseröffnung einer von Nexus bereitgestellten Seite ist technisch nicht dasselbe wie ein automatisierter Abruf und Parser der Website. Abschnitt 11 der Nexus-Nutzungsbedingungen untersagt automatisiertes Scraping und Data Mining. Der zuvor vorhandene automatisierte Files-Seiten-/Widget-Zugriff wurde deshalb aus dem Programm entfernt. Das Verhalten der Website selbst im Browser liegt außerhalb des vom Toolkit durchgeführten Netzwerkzugriffs.

Richtlinie: https://help.nexusmods.com/article/18-terms-of-service (Abschnitt 11).

### 1.2 Persönliche API-Keys und verbleibende GraphQL-Nutzung

Entfernt wurden:

- API-Key-Eingabefeld und zugehörige GUI-Einstellungen.
- Lesen der Umgebungsvariablen `MVTB_NEXUS_API_KEY`.
- Key-Validierung und Key-gestützte REST-Abfragen für optionale Datei-/Abhängigkeitsdetails.
- Die dafür verwendete `nexus_dependencies.py`-Implementierung sowie die Key-basierten Skyrim-REST-Download- und File-Listen-Funktionen.

Es gibt im Toolkit daher keine Funktion mehr, die einen persönlichen Nexus-API-Key abfragt, entgegennimmt oder speichert.

**Verbleibend:** Die optionale Profil-/Collection-Metadatenanreicherung verwendet weiterhin `src/mo2_vortex_bridge/nexus_mod_requirements.py` und den Nexus-GraphQL-v2-Endpunkt. Diese Abfragen benötigen keinen persönlichen API-Key und werden bei ausgewählten Profil-/Exportvorgängen ausgeführt. Sie können Mod-Seiten-Anforderungen und – soweit angefordert – Dateiidentitäts-Metadaten für die exakte Zuordnung auslesen. Das ist weiterhin eine Nutzung der Nexus-API.

Die Nexus API Acceptable Use Policy beschreibt persönliche API-Keys als für Experimente vorgesehen und für Entwicklungs-/Test- oder private Anwendungen toleriert. Für öffentliche Anwendungen, die für einen größeren Nutzerkreis gedacht sind, sieht die Richtlinie eine Registrierung bzw. Abstimmung mit Nexus vor. Da das Toolkit weiterhin optionale GraphQL-Abfragen ausführt, sollte vor einer allgemeinen öffentlichen Verteilung geklärt werden, ob und in welcher Form die Anwendung registriert werden muss. Die Entfernung persönlicher API-Keys hebt diese mögliche Registrierungsvorgabe nicht automatisch auf.

Richtlinie: https://help.nexusmods.com/article/114-api-acceptable-use-policy

### 1.3 Download- und Berechtigungsverhalten

- Skyrim SSEVSS-Datei-Links werden ausschließlich nach Nutzeraktion im normalen Browser geöffnet.
- Es wird kein Nexus-Dateipayload durch einen versteckten CDN-Link oder durch eine automatische Browser-Sitzung ermittelt.
- Es wurde keine absichtliche Umgehung von Premium-Downloadberechtigungen festgestellt.
- Die optionale GraphQL-Metadatenanreicherung bleibt nutzerinitiiert und auf ausgewählte Mod-IDs begrenzt; sie spiegelt keinen vollständigen Nexus-Katalog und hostet keine Nexus-Moddatenbank auf einem Toolkit-Server.

## 2. Vortex-Integration

Das Toolkit ist ein eigenständiges Windows-Begleitprogramm, keine Vortex-Erweiterung und kein offizieller Vortex-Bestandteil.

Bei unterstützten dateibasierten Vortex-Datenbanken nutzt der Code Vortex-eigene CLI-Befehle wie `--get` und `--merge`. Für ältere Vortex-Versionen mit LevelDB-Verzeichnis unter `state.v2` gibt es zusätzlich einen direkten lokalen Zugriff über die optionale Abhängigkeit `plyvel-next`. Dieser Weg wird nur bei geschlossenem Vortex verwendet und umfasst Sicherungen/Snapshots, gezielte Patches, Read-after-write-Prüfung und Lock-Datei-Prüfungen.

In den geprüften öffentlichen Vortex-Regeln wurde kein ausdrückliches Verbot gefunden, das einem eigenständigen lokalen Verwaltungswerkzeug die Nutzung der Vortex-CLI oder die Bearbeitung einer geschlossenen lokalen Datenbank untersagt. Das Toolkit liefert Vortex selbst nicht mit und verteilt auch nicht dessen Quellcode.

**Ergebnis: kein direkter Vortex-Richtlinienverstoß festgestellt.** Dies ist keine offizielle Unterstützung oder Genehmigung. Direkte LevelDB-Schreibzugriffe sind eine inoffizielle, versionsabhängige Kompatibilitätsschicht und keine dokumentierte öffentliche Extension-API.

Sicherheitsanforderungen:
- Für unterstützte dateibasierte Datenbanken die Vortex-CLI bevorzugen.
- Direkte LevelDB-Schreibzugriffe auf gezielt getestete ältere Versionen begrenzen.
- Vortex vor Änderungen vollständig schließen.
- Vor Änderungen einen geprüften Snapshot anlegen und danach zurücklesen/verifizieren.
- Bei unbekanntem Datenbankformat sicher abbrechen.

Referenz: https://github.com/Nexus-Mods/Vortex

## 3. Mod-Dateien und nutzergenerierte Inhalte

Die Collection-`.mods.zip`-Funktion und optionale Backup-Zusatzarchive können lokal installierte Mod-Dateien von Drittanbietern enthalten. Ein sichtbarer Hinweis in Transfer, Collections und Backup/Restore erklärt, dass diese Funktionen für die lokale Übertragung und persönliche Sicherung zwischen den auf demselben PC verwendeten Mod-Managern vorgesehen sind. Die Anwendung lädt diese Mod-Payloads nicht zu Nexus Mods oder einem anderen fremden Server hoch und veröffentlicht sie nicht.

Dieser Anwendungshinweis ersetzt keine Mod-Lizenz und gibt keine Weitergaberechte. Die GPL-Lizenz des Toolkits gilt für den Toolkit-Code, nicht für Mod-Dateien fremder Autoren. Ein Downloadrecht bedeutet nicht automatisch, dass ein Mod weiterverteilt oder öffentlich geteilt werden darf. Nexus' Nutzungsbedingungen verlangen von Uploadern, dass sie die erforderlichen Rechte und Genehmigungen für hochgeladene Inhalte besitzen.

Keine Mod-Payloads Dritter in öffentliche GitHub-Releases aufnehmen, sofern die jeweiligen Rechteinhaber dies nicht ausdrücklich erlauben. Nutzer sollten `.mods.zip`- und Backup-Zusatzarchive nur lokal verwenden oder nur mit ausdrücklicher Berechtigung weitergeben.

Richtlinie: https://help.nexusmods.com/article/18-terms-of-service (Abschnitt 22).

## 4. Veröffentlichungs-Checkliste

- [x] Automatisierte Nexus-Files-Seiten-/Widget-Abfrage und HTML-/JSON-Parser aus dem Skyrim-Version-Workflow entfernt.
- [x] Automatisierter HEAD-Test gegen Nexus-Seiten entfernt.
- [x] SSEVSS-File-ID-Zuordnungen werden lokal gelesen und nach manueller Nutzerbestätigung lokal gespeichert.
- [x] Persönliche API-Key-Eingabe, Umgebungsvariablenpfad und Key-gestützte REST-Abfragen entfernt.
- [ ] Registrierung/Anforderungen für die verbleibende öffentliche GraphQL-API-Nutzung mit Nexus Mods abklären.
- [x] Mod-Dateiübertragung im UI als lokaler Vorgang zwischen den Mod-Managern auf demselben PC kennzeichnen.
- [x] Hinweis auf Autorenlizenzen und fehlende automatische Weitergaberechte ergänzt.

Für Vortex:
- [ ] Direkte LevelDB-Schreibzugriffe auf konkret getestete ältere Vortex-Versionen begrenzen.
- [ ] Vortex vor Datenbank-Schreibvorgängen schließen und Datenbankzustand vorher/nachher sichern bzw. verifizieren.
- [ ] Bei unbekanntem Datenbankformat sicher abbrechen.

## 5. Fazit

Die frühere automatisierte Abfrage und Auswertung der Nexus-Files-Seite wurde entfernt. Das Öffnen einer offiziellen Files-/Manual-Download-Seite erfolgt nur nach Nutzeraktion im normalen Browser; genaue File-IDs stammen aus einer lokalen, einmalig manuell bestätigten Zuordnung. Persönliche Nexus-API-Keys werden nicht mehr verwendet.

Eine optionale keylose GraphQL-API-Nutzung bleibt bestehen. Deshalb ist die Anwendung nicht pauschal als von Nexus genehmigt zu bezeichnen; die Registrierungsvorgaben für die öffentliche Nutzung dieser API sollten mit Nexus abgeklärt werden. Für die geprüfte Vortex-Integration wurde kein direkter Richtlinienverstoß gefunden; die direkte lokale LevelDB-Kompatibilität bleibt allerdings inoffiziell und versionsabhängig.

## Offizielle Quellen

- Nexus API Acceptable Use Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy
- Nexus Terms of Service: https://help.nexusmods.com/article/18-terms-of-service
- Vortex-Repository: https://github.com/Nexus-Mods/Vortex
