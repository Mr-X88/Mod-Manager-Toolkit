# Prüfung externer Richtlinien und Integrationen

**Projekt:** Mod Manager Toolkit · **Version:** 0.111 · **Prüfdatum:** 13.12.2026

Dies ist eine technische Quellcode- und Richtlinienprüfung, keine Rechtsberatung und keine Genehmigung durch Nexus Mods oder Vortex. Richtlinien sollten vor jeder Veröffentlichung erneut geprüft werden.

## Zusammenfassung

| Plattform | Ergebnis | Auswirkung |
|---|---|---|
| Nexus API | Die Application-Name-/Version-Header sind vorhanden und API-Keys bleiben lokal. Im Quellcode ist aber keine Registrierung der öffentlichen Anwendung nachgewiesen. Nexus verlangt die Registrierung öffentlicher Anwendungen; persönliche Keys werden nur für Tests oder private Nutzung toleriert. | Vor öffentlicher API-Nutzung Registrierung bestätigen; persönliche Keys nicht als Ersatz für einen öffentlichen Application-Key verwenden. |
| Nexus-Website | Der Skyrim Version Manager ruft automatisiert eine Nexus-Files-Seite und ein Widget ab und analysiert HTML/JSON, um File-IDs auszulesen. Abschnitt 11 der Nexus-Nutzungsbedingungen verbietet automatisiertes Scraping, sofern keine Ausnahme gilt. | Konkreter Richtlinienkonflikt nach dem veröffentlichten Wortlaut. Scraper entfernen oder vor öffentlicher Aktivierung schriftliche Erlaubnis einholen. |
| Vortex | Verwendet, wo unterstützt, die Vortex-CLI und für ältere Versionen einen Offline-Zugriff auf lokale LevelDB-Daten. In den geprüften öffentlichen Vortex-Regeln wurde kein ausdrückliches Verbot für ein eigenständiges lokales Werkzeug gefunden. | Kein direkter Verstoß festgestellt; direkter LevelDB-Zugriff bleibt nicht offiziell, versionsabhängig und sicherheitskritisch. |
| Weitergabe von Mod-Dateien | Das Toolkit kann installierte Mods lokal paketieren, gewährt aber keine Weitergaberechte. | Drittanbieter-Mod-Payloads nur mit Erlaubnis/Lizenz der jeweiligen Autoren weitergeben. |

## 1. Nexus-Mods-Integration

Der Quellcode verwendet Nexus GraphQL v2 für ausgewählte Metadaten, API v3 für optionale Abhängigkeits-/Dateiabfragen und API v1 für ausgewählte Skyrim-Patch-Metadaten und Downloadlinks. API-Anfragen enthalten Application-Name und Application-Version. Ein in der GUI eingegebener API-Key bleibt im Arbeitsspeicher; optionale Abfragen lesen alternativ MVTB_NEXUS_API_KEY aus der Benutzerumgebung. Der geprüfte Code schreibt Keys nicht in Einstellungen, Pakete oder Logs.

Die geprüften API-Aufrufe nutzen feste Endpunkte und begrenzte Abfragen. Kein massenhafter Abruf des Nexus-Katalogs oder Hosting einer Nexus-Datenbank auf einem Toolkit-Server ist erkennbar. Der Skyrim-Ablauf verwendet standardmäßig die offizielle Browser-Downloadseite, wenn kein direkter API-Download verfügbar ist, und versucht nicht absichtlich Premium-Berechtigungen zu umgehen.

### 1.1 Registrierung öffentlicher API-Anwendungen

Die Nexus API Acceptable Use Policy sagt, persönliche API-Keys seien zum Experimentieren gedacht und würden für Entwicklungs-/Test- oder private Anwendungen toleriert. Sobald eine Anwendung öffentlich und für einen größeren Nutzerkreis vorgesehen ist, soll der Entwickler Nexus kontaktieren und die Anwendung registrieren lassen. Persönliche Keys sind kein unterstützter Ersatz für einen registrierten Application-Key einer öffentlichen Anwendung. Registrierte Anwendungen können Nexus SSO verwenden.

Das Toolkit befindet sich in einem öffentlichen GitHub-Repository und ist für allgemeine Nutzer gedacht. Aus dem Quellcode/Repository geht nicht hervor, dass Nexus die Anwendung bereits registriert oder genehmigt hat.

**Vor einer allgemeinen öffentlichen Verteilung der Nexus-fähigen Version erforderlich:** support@nexusmods.com kontaktieren, Test-Build und Quellcode einreichen, Registrierung abschließen und den zugelassenen Authentifizierungsweg verwenden (möglichst SSO). Bis dahin persönliche API-Keys nur für private Tests/Eigennutzung verwenden oder die API-Funktionen in einem breit verteilten Build deaktivieren.

Richtlinie: https://help.nexusmods.com/article/114-api-acceptable-use-policy

### 1.2 Automatisiertes Scraping der Nexus-Files-Seite

Die Funktion list_public_nexus_mod_files() in src/mo2_vortex_bridge/skyrim_patch_sources.py ruft automatisiert die SSEVSS-Files-Seite und als Fallback das Nexus-Widget Core/Libs/Common/Widgets/ModFilesTab ab. Anschließend analysiert sie HTML oder JSON und extrahiert Dateinamen und File-IDs. Die GUI ruft diese Funktion in src/mo2_vortex_bridge/skyrim_version_gui.py tatsächlich auf.

Das ist automatisierter Abruf und Parsing der Nexus-Website, keine normale API-Abfrage. Zusätzlich ruft der Verbindungstest ohne API-Key test_https_source() auf und sendet dadurch eine automatisierte HTTP-HEAD-Anfrage an dieselbe Nexus-Seite. Diese Abfrage analysiert die Antwort nicht, ist aber ein weiterer automatisierter Website-Zugriff und sollte bei einer möglichen Genehmigungsanfrage mit angegeben werden. Abschnitt 11 der Nexus-Nutzungsbedingungen untersagt Text-/Datamining und Web-Scraping im Zusammenhang mit der Website und zugehörigen Diensten. Das umfasst ausdrücklich automatisierte Programme/Werkzeuge, die Website-Daten abrufen oder kopieren. Für eine Ausnahme soll Nexus Support kontaktiert werden.

Die Funktion liest nur die Dateiliste einer bestimmten Mod und lädt darüber keine Mod-Payload herunter. Das begrenzte Ausmaß ändert aber nichts am automatisierten Scraping nach dem normalen Wortlaut von Abschnitt 11.

**Ergebnis: konkreter Richtlinienkonflikt, solange keine schriftliche Erlaubnis/Ausnahme vorliegt.** Die Nexus-Integration darf nicht als vollständig freigegeben beworben werden, solange dieser Weg ohne Genehmigung aktiv ist.

Empfohlene Korrektur:
- Einen offiziell dokumentierten und erlaubten API-Endpunkt nutzen, sofern Registrierung und Nutzungsgrenzen dies zulassen.
- Falls kein erlaubter API-Endpunkt verfügbar ist, die Files-Seite im normalen Browser öffnen und den Nutzer die File-ID manuell auswählen/eingeben lassen. Keine automatisierten Anfragen an Seite oder Widget senden.
- Manuellen Download als Standard behalten. Keine Browser-Automatisierung, Cloudflare-Umgehung, Premium-Umgehung oder versteckte CDN-URL-Ermittlung einbauen.
- Funktion und GUI-Aufruf entfernen/deaktivieren, bis ein genehmigter Ersatz bereitsteht.

Richtlinie: https://help.nexusmods.com/article/18-terms-of-service (Abschnitt 11).

### 1.3 Weitere Nexus-Punkte

- Für ausgewählte Skyrim-Dateimetadaten/Downloadlinks wird API v1 verwendet. Die AUP verbietet v1 nicht ausdrücklich; Endpunkte sollten mit der aktuellen offiziellen API-Dokumentation abgeglichen und bei vorhandenem Ersatz migriert werden.
- Abfragen nutzerinitiiert, begrenzt und rate-limit-bewusst halten; keine Katalogspiegelung.
- Application-Name und Application-Version korrekt halten.
- API-Keys niemals in Logs, Pakete, Backups oder Telemetrie schreiben.
- Mod-Payloads nur teilen, wenn die jeweiligen Autorenrechte dies erlauben. Abschnitt 22 der Nexus-Nutzungsbedingungen verlangt die erforderlichen Rechte/Genehmigungen für hochgeladene Inhalte.

## 2. Vortex-Integration

Das Toolkit ist ein eigenständiges Windows-Begleitprogramm, keine Vortex-Erweiterung und kein offizieller Vortex-Bestandteil.

Bei unterstützten dateibasierten Vortex-Datenbanken nutzt der Code Vortex-CLI-Befehle wie --get und --merge. Für ältere Vortex-Versionen mit LevelDB-Verzeichnis unter state.v2 gibt es zusätzlich einen direkten lokalen Zugriff über die optionale Abhängigkeit plyvel-next. Dieser Weg arbeitet erst, nachdem Vortex als geschlossen bestätigt wurde, und verwendet Snapshots/Backups, gezielte Patches, Read-after-write-Prüfung und Lock-Datei-Prüfungen.

In den geprüften öffentlichen Vortex-Regeln wurde kein ausdrückliches Verbot gefunden, das einem eigenständigen lokalen Verwaltungswerkzeug die Nutzung der Vortex-CLI oder die Bearbeitung einer geschlossenen lokalen Datenbank untersagt. Das Toolkit scheint Vortex selbst auch nicht mitzuliefern oder dessen Quellcode weiterzuverteilen.

**Ergebnis: kein direkter Vortex-Richtlinienverstoß festgestellt.** Dies ist keine offizielle Unterstützung oder Genehmigung. Direkte LevelDB-Schreibzugriffe sind eine selbst implementierte Kompatibilitätsschicht und keine dokumentierte öffentliche Extension-API. Vortex kann Schema oder Speicherformat ändern.

Sicherheitsanforderungen:
- Für unterstützte dateibasierte Datenbanken die Vortex-CLI bevorzugen.
- Direkte LevelDB-Schreibzugriffe auf gezielt getestete ältere Versionen begrenzen.
- Vortex vor jeder Änderung vollständig schließen.
- Vor Änderungen einen geprüften Snapshot anlegen und danach zurücklesen/verifizieren.
- Bei unbekanntem Datenbankformat sicher abbrechen.
- Vortex-Binärdateien/Quellcode nicht ohne Beachtung der Vortex-Lizenz weiterverteilen.

Referenz: https://github.com/Nexus-Mods/Vortex

## 3. Mod-Dateien und nutzergenerierte Inhalte

Collection-.mods.zip-Dateien und Backup-Zusatzarchive können vollständige Mods von Drittanbietern enthalten. Die GPL-Lizenz des Toolkits gilt für den Toolkit-Code, nicht für Mod-Dateien fremder Autoren. Ein Downloadrecht bedeutet nicht automatisch, dass ein Mod weiterverteilt werden darf.

Keine Drittanbieter-Moddateien oder Downloadarchive in öffentliche GitHub-Releases aufnehmen. Nutzer dürfen Payload-Archive nur teilen, wenn die Rechte und Lizenzen der jeweiligen Autoren dies zulassen. Abschnitt 22 der Nexus-Nutzungsbedingungen verlangt die erforderlichen Rechte/Genehmigungen für hochgeladene Inhalte.

## 4. Veröffentlichungs-Checkliste

Vor der Bewerbung der Nexus-Integration als öffentlich richtlinienkonform:
- [ ] Registrierung der Anwendung bei Nexus Mods oder schriftliche Bestätigung von Nexus Support einholen.
- [ ] Öffentliche Verwendung persönlicher Keys durch den genehmigten Authentifizierungsweg der registrierten Anwendung ersetzen.
- [ ] Nexus-Website-/Widget-Scraper entfernen oder eine schriftliche Ausnahme erhalten.
- [ ] API-Versionen und Endpunkte mit der aktuellen offiziellen Dokumentation abgleichen.
- [ ] Anfragen begrenzen, nutzerinitiiert und rate-limit-bewusst halten.
- [ ] API-Keys lokal halten und aus Logs, Backups und Exporten ausschließen.
- [ ] Mod-Payloads aus öffentlichen Releases heraushalten, sofern Autoren sie nicht ausdrücklich freigeben.

Für Vortex:
- [ ] Für unterstützte dateibasierte Zustände die Vortex-CLI bevorzugen.
- [ ] Direkte LevelDB-Schreibzugriffe auf getestete ältere Versionen beschränken.
- [ ] Vortex schließen und Zustand vor/nach Schreibvorgängen sichern/verifizieren.
- [ ] Bei unbekanntem Datenbankformat sicher abbrechen.

## 5. Fazit

Für die lokale MO2-/Vortex-Funktion wurde anhand der geprüften öffentlichen Vortex-Materialien kein offensichtlicher direkter Richtlinienverstoß gefunden. Der direkte Datenbankpfad für ältere Vortex-Versionen bleibt nicht offiziell und versionsabhängig.

Die Nexus-Integration ist **noch nicht für uneingeschränkte öffentliche Nutzung freigegeben**. Die Hauptgründe sind die Registrierungspflicht für öffentliche API-Anwendungen und ein aktiver automatisierter Website-Scraper, der dem klaren Wortlaut von Abschnitt 11 widerspricht, solange keine Ausnahme vorliegt.

## Offizielle Quellen

- Nexus API Acceptable Use Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy
- Nexus Terms of Service: https://help.nexusmods.com/article/18-terms-of-service
- Vortex-Repository: https://github.com/Nexus-Mods/Vortex
