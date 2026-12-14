# Prüfung externer Richtlinien und Integrationen

**Projekt:** Mod Manager Toolkit · **Dokumentierter Stand:** 0.113 · **Aktualisierung:** 14.12.2026

Dies ist eine technische Quellcode- und Richtlinienprüfung, keine Rechtsberatung und keine Genehmigung durch Nexus Mods oder Vortex. Richtlinien sollten vor jeder Veröffentlichung erneut geprüft werden.

## Zusammenfassung

| Plattform | Aktueller dokumentierter Stand | Auswirkung |
|---|---|---|
| Nexus API | Die GUI-API-Key-Funktion, der Pfad `MVTB_NEXUS_API_KEY` und der zuvor beschriebene API-Key-basierte REST-Abfrageweg wurden entfernt. Keyless Nexus GraphQL v2 wird weiterhin für ausgewählte Profil-/Collection-Metadaten verwendet. | Keine Nexus-Genehmigung behaupten. Vor einer breiten Veröffentlichung aktuelle AUP sowie Registrierung/Genehmigung einer öffentlichen Anwendung prüfen. |
| Nexus-Website | Der automatische Files-Seiten-/Widget-Parser und die automatische Erreichbarkeitsabfrage wurden laut dokumentierten Änderungen v0.112/v0.113 entfernt. Version 0.113 verwendet einen integrierten Offline-Katalog mit 18 ausgewählten SSEVSS-Patchzuordnungen. | Der Katalog ist eine lokale Auswahl, kein automatisierter Scraper und kein vollständiger Spiegel. Der manuelle Browser-Download bleibt nutzerinitiiert. |
| Vortex | Verwendet, wo unterstützt, die Vortex-CLI und für ältere Versionen einen Offline-Zugriff auf lokale LevelDB-Daten. | In der vorherigen Prüfung wurde kein direkter Verstoß festgestellt; direkter LevelDB-Zugriff bleibt nicht offiziell, versionsabhängig und sicherheitskritisch. |
| Weitergabe von Mod-Dateien | Das Toolkit kann installierte Mods lokal paketieren, gewährt aber keine Weitergaberechte. | Drittanbieter-Mod-Payloads nur mit Erlaubnis/Lizenz der jeweiligen Autoren weitergeben. |

Diese Seite dokumentiert den Funktionsstand v0.113 und die zuvor festgehaltenen Richtlinienbefunde. Das vollständige v0.113-Quellcodearchiv liegt noch nicht in diesem GitHub-Repository, daher wurden die v0.113-Änderungen **noch nicht unabhängig anhand des vollständigen Repository-Quellcodes erneut geprüft**. Dies ist keine Rechtsberatung und keine Genehmigung durch Nexus Mods oder Vortex. Richtlinien vor jeder öffentlichen Veröffentlichung erneut prüfen.

## 1. Nexus-Mods-Integration

### 1.1 Aktuell für v0.113 dokumentierter Stand

Die Projektänderungen v0.112/v0.113 entfernen folgende ältere Funktionen:

- GUI-Eingabe eines Nexus-API-Keys.
- Auslesen von `MVTB_NEXUS_API_KEY` aus der Umgebungsvariable.
- API-Key-basierte REST-Abfragen der Skyrim-Files-Liste und verwandter optionaler Metadaten.
- Automatische Aufrufe der Nexus-Files-Seite und des Endpunkts `Core/Libs/Common/Widgets/ModFilesTab`, einschließlich HTML-/JSON-Auswertung für File-IDs.
- Automatische HTTP-HEAD-Erreichbarkeitsprüfung der Nexus-Files-Seite.

Version 0.113 ergänzt einen integrierten **SSEVSS-Offline-Katalog** mit 18 ausgewählten Ausgangs-/Zielversions-Paaren (12 Steam und 6 GOG). Gespeichert werden nur die für den Skyrim-Special-Edition-Version-Manager nötigen Informationen, einschließlich Nexus-Mod-/File-Identität und Patch-Metadaten. Benutzereigene File-ID-Zuordnungen haben weiterhin Vorrang vor den integrierten Einträgen.

Der Katalog ist eine kuratierte lokale Auswahl und keine vollständige Kopie der 65 SSEVSS-Dateieinträge. Das Toolkit verwendet die Einträge lokal und ruft die Nexus-Files-Seite nicht regelmäßig ab oder liest sie automatisch aus. Bei bekannten Katalogeinträgen wird die passende Dateiseite im Browser geöffnet; der Nutzer führt den manuellen Download selbst aus. Nicht im Katalog enthaltene Einträge verwenden weiterhin einen normalen Browser-/Manuellauswahl-Weg.

**Wichtige Prüfungsgrenze:** Das vollständige v0.113-Quellcodearchiv wurde diesem GitHub-Repository noch nicht hinzugefügt. Die Aussagen zu entfernten und hinzugefügten Funktionen beruhen auf den dokumentierten Projektänderungen v0.112/v0.113 und müssen vor einer formellen Veröffentlichung anhand des Quellcodearchivs verifiziert werden.

### 1.2 Verbleibende API- und Fragen zur öffentlichen Anwendung

Die Anwendung verwendet laut aktuellem Projektstand weiterhin keyless Nexus GraphQL v2 für ausgewählte Profil-/Collection-Metadaten. In der vorherigen Prüfung fand sich im Repository kein Nachweis einer Registrierung oder Genehmigung durch Nexus. Dass die API-Key-GUI und die API-Key-Umgebungsvariable entfernt wurden, belegt für sich allein nicht, dass die GraphQL-Nutzung genehmigt oder von Nexus-Richtlinien ausgenommen ist.

Vor einer breiten öffentlichen Verteilung müssen die aktuelle API-Dokumentation und Acceptable Use Policy geprüft und bei Unklarheiten Nexus Support zu Registrierung oder erforderlichen Genehmigungen kontaktiert werden. Die Integration darf nur dann als offiziell genehmigt bezeichnet werden, wenn Nexus diesen Status bestätigt hat.

Richtlinie: https://help.nexusmods.com/article/114-api-acceptable-use-policy

### 1.3 Nutzerdaten und manuelle Downloads

- Manuelle Downloads bleiben nutzerinitiiert und erfolgen im normalen Browser.
- Keine Browser-Sitzungen automatisieren, Cloudflare umgehen, Premium-Beschränkungen aushebeln oder versteckte CDN-URLs ermitteln.
- Automatisches Auslesen der Files-Seite/des Widgets nicht ohne schriftliche Erlaubnis von Nexus erneut einführen.
- Zukünftige API-Abfragen müssen begrenzt und rate-limit-bewusst sein und gegebenenfalls die Anforderungen an registrierte Anwendungen beachten.
- Mod-Payloads nur teilen, wenn die jeweiligen Autorenrechte dies erlauben. Abschnitt 22 der Nexus-Nutzungsbedingungen verlangt die erforderlichen Rechte/Genehmigungen für hochgeladene Inhalte.

Richtlinie: https://help.nexusmods.com/article/18-terms-of-service

## 2. Vortex-Integration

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
- [ ] Prüfen, ob die verbleibende keyless GraphQL-v2-Nutzung eine Anwendungsregistrierung oder weitere Genehmigung erfordert.
- [ ] Anhand des vollständigen v0.113-Quellcodearchivs bestätigen, dass Files-Seiten-/Widget-Scraper, Erreichbarkeitsabfrage und API-Key-Funktionen entfernt sind.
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

Die Nexus-Integration ist **noch nicht für uneingeschränkte öffentliche Nutzung freigegeben**. Der zuvor dokumentierte Website-Scraping-Weg wurde laut Änderungsstand v0.112/v0.113 entfernt, muss aber anhand des vollständigen Quellcodearchivs verifiziert werden. Keyless GraphQL-v2-Zugriffe bestehen weiterhin; Registrierung und Genehmigung für eine öffentliche Anwendung sind noch nicht bestätigt.

## Offizielle Quellen

- Nexus API Acceptable Use Policy: https://help.nexusmods.com/article/114-api-acceptable-use-policy
- Nexus Terms of Service: https://help.nexusmods.com/article/18-terms-of-service
- Vortex-Repository: https://github.com/Nexus-Mods/Vortex
