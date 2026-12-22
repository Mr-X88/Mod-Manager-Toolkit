# MMT – File-Time- und getrennte Plugin-Aktivierungs-/Reihenfolge-Adapter

**Dokumenttyp:** Technische Integrationsreferenz  
**Dokumentversion:** 0.2  
**Recherche-Stichtag:** 22.12.2026  
**Code-Basis:** MMT `main`, Commit `1e26f56bd2dcf978d2d3f898c85f4e240061d4638782a89b3b577b3da9ef89ab`  
**Status:** Dokumentation und Architekturvorgabe; noch keine neue Adapter-Implementierung

## 1. Zweck und Grundentscheidung

MMT soll das Prinzip „vollständige Plugin-Reihenfolge plus unabhängig gespeicherte Aktivierung“ gemeinsam modellieren. Die eigentliche Manager- und Spielformat-Integration bleibt getrennt.

Das bedeutet ausdrücklich **nicht**, für alle Bethesda-Spiele dieselben Dateien zu lesen oder zu schreiben. Die untersuchten Manager verwenden mehrere verschiedene Speicherformen:

- Morrowind: Vortex speichert eine profilbezogene Load-Order in seinem Redux-Zustand und synchronisiert sie für das aktive Profil mit `Morrowind.ini [Game Files]` und den Datei-Zeitstempeln. MO2 verwendet eine eigene Morrowind-Implementierung mit profilbezogener `loadorder.txt` und einer je nach `LocalSettings` profilbezogenen oder globalen `Morrowind.ini`.
- Klassische Gamebryo-Spiele: MO2 und Vortex verwenden normalerweise `plugins.txt` für Aktivierung und `loadorder.txt` für die vollständige Reihenfolge. Die Spielreihenfolge wird über Plugin-Dateizeitstempel abgebildet.
- Neuere Bethesda-Formate wie Skyrim SE und Fallout 4: explizite Aktivierungsmarkierungen in der Plugin-Liste; diese sind kein identisches Morrowind-/Legacy-Backend.

MMT benötigt daher eine **gemeinsame Zustandsdarstellung**, aber unterschiedliche Backend-Adapter und Manager-Pfadauflöser.

## 2. Gemeinsames kanonisches Datenmodell

Für jedes Plugin muss MMT mindestens folgende Informationen getrennt halten:

| Feld | Bedeutung |
|---|---|
| `plugin_name` | Originaler Dateiname inklusive Erweiterung |
| `plugin_key` | Case-insensitiver, spielbezogener Vergleichsschlüssel |
| `mod_id` / `origin_id` | Zugehöriger MO2-Mod, Vortex-Mod oder nativer Spiel-/DLC-Origin |
| `source_path` | Tatsächliche Datei, die der Manager für das Spiel bereitstellt |
| `position` | Eindeutiger Rang in der vollständigen Reihenfolge |
| `enabled` | Separater Status: `true`, `false` oder `unknown` |
| `plugin_kind` | Nur für das Spiel bestätigter Typ, beispielsweise ESM oder ESP |
| `origin_kind` | Verwalteter Mod, Spielbasis, DLC oder unbekannter Ursprung |

Verbindliche Semantik:

1. Die vollständige Reihenfolge enthält alle erkannten installierten Plugins, auch deaktivierte.
2. Aktivierung wird niemals allein aus der Aufnahme in die Reihenfolge abgeleitet.
3. Deaktivierte Plugins behalten ihre Position.
4. Eine fehlende Datei, ein unklarer Mod-Origin oder ein widersprüchlicher Aktivierungszustand bleibt als Diagnose sichtbar. MMT darf daraus keinen geratenen Zustand machen.
5. Primär- und DLC-Plugins werden pro Spiel definiert. Ein DLC wird nicht automatisch als aktiviert behandelt, nur weil es ein offizielles Plugin ist.
6. Plugin-Namen werden für Vergleiche normalisiert; die Originalschreibweise bleibt für Ausgabedateien erhalten.

## 3. Adapter-Architektur

### 3.1 Gemeinsames Zustandsmodell und Reihenfolge-Engine

Diese Schicht kennt keine festen Pfade wie `Morrowind.ini`, `plugins.txt` oder `Data Files`. Sie übernimmt Plugin-Einträge von einem Manager-Adapter, gleicht Inventar und gespeicherten Zustand ab und führt die vollständige Reihenfolge sowie den unabhängigen Aktivierungsstatus.

Sie muss:
- vollständige Reihenfolgen inklusive deaktivierter Plugins erhalten;
- doppelte IDs und mehrere mögliche Plugin-Origins erkennen;
- fehlende oder nicht lesbare Plugin-Dateien als unvollständig markieren;
- Aktivierung und Reihenfolge getrennt validieren;
- beim Schreiben einen Read-back aus der tatsächlich verwendeten Zielquelle ausführen;
- die vom Spiel erwartete Reihenfolge unabhängig vom Manager-Profilzustand prüfen.

### 3.2 Spielformat-Backend

Das Backend beschreibt pro Spiel mindestens:

- Spiel-ID und akzeptierte Aliase;
- erkannte Plugin-Erweiterungen und Datenverzeichnis;
- Inventar-Scan-Tiefe;
- Primär- und native Plugin-Liste;
- Aktivierungsformat und dessen Profil-/INI-Pfadregeln;
- Reihenfolge-Format (Dateizeitstempel oder managerverwaltete Liste);
- besondere Regeln für DLC, offizielle Dateien und Spielvarianten.

### 3.3 MO2-Adapter

MO2 muss über die virtuelle Dateisicht betrachtet werden. Die Plugin-Datei kann aus einem aktivierten MO2-Mod stammen und muss nicht physisch unter dem Spiel-Data-Verzeichnis liegen.

MO2 Core löst für das Setzen der Plugin-Zeitstempel den Datei-Origin über den virtuellen Verzeichniseintrag auf. Die tatsächliche Datei des Origins wird bearbeitet; ein beliebiger Staging-Pfad oder das Archiv ist kein Ersatz. Für die Gamebryo-Spiele verwendet MO2 die gemeinsame `GamebryoGamePlugins`-Implementierung; Skyrim hat eine darauf aufbauende Spezialisierung. Morrowind besitzt eine eigene `MorrowindGamePlugins`-Implementierung.

### 3.4 Vortex-Adapter

Vortex muss seine tatsächliche Plugin-Datei im bereitgestellten/deployten Spiel-Datenverzeichnis verwenden und sie – soweit vorhanden – über die Plugin-Attribute dem verwalteten Mod zuordnen.

**Morrowind ist ein besonderer Fall:** Vortex' Morrowind-Load-Order wird nicht einfach als gewöhnliche profil-lokale `plugins.txt`-/`loadorder.txt`-Dateikombination gespeichert. Der generische Vortex-Load-Order-Handler hält den Zustand unter `persistent.loadOrder[profileId]`. Der Morrowind-Adapter synchronisiert den Load-Order-Zustand des aktiven Profils mit den Spieldateien:
- Aktivierte Plugins werden in `Morrowind.ini [Game Files]` geschrieben.
- Die komplette Reihenfolge – einschließlich deaktivierter Plugins – wird über die Änderungszeitstempel der Plugin-Dateien abgebildet.
- Beim Profilwechsel lädt Vortex den profilbezogenen Redux-Zustand und synchronisiert das aktive Profil mit dem Spiel.

Ein MMT-Vortex-Adapter, der nur die Spiel-INI und Zeitstempel schreibt, aber `persistent.loadOrder[profileId]` nicht berücksichtigt, würde den profilbezogenen Vortex-Zustand nicht vollständig übertragen.

## 4. Bestätigte Spiele und Formatprofile

### 4.1 Morrowind – `morrowind_ini_filetime`

| Eigenschaft | MO2 | Vortex |
|---|---|---|
| Plugin-Verzeichnis | `Data Files` innerhalb der virtuellen MO2-Dateisicht | unmittelbare Einträge in Spiel-`Data Files` |
| Plugin-Typen | `.esm`, `.esp` | `.esm`, `.esp` |
| Aktivierung | `Morrowind.ini [Game Files]` | `Morrowind.ini [Game Files]` |
| Vollständige Reihenfolge | profilbezogene `loadorder.txt`; außerdem File-Time der tatsächlichen Plugin-Origin-Dateien | `persistent.loadOrder[profileId]` plus File-Time der Plugin-Dateien |
| INI-Pfad | Profil-`Morrowind.ini`, wenn MO2 `LocalSettings` aktiviert hat; andernfalls Game-Root-`Morrowind.ini` | Game-Root-`Morrowind.ini`, vom aktiven Vortex-Profil synchronisiert |

Wichtige Details:

- MO2 definiert `Morrowind.esm` als Primary Plugin. `Tribunal.esm` und `Bloodmoon.esm` sind als DLC-Plugins separat aufgeführt; daraus folgt nicht, dass MMT sie ungeprüft aktivieren darf.
- MO2 liest die tatsächliche Zeitstempel-Reihenfolge über den Plugin-Origin: verwaltete Mod-Dateien werden aus ihrem MO2-Origin gelesen, native Dateien aus dem Data-Verzeichnis.
- Vortex' Morrowind-Scan liest die unmittelbaren Einträge von `Data Files`; die untersuchte Implementierung scannt dieses Verzeichnis nicht rekursiv.
- Vortex' Morrowind-Validator liefert in der untersuchten Adapterregistrierung keine zusätzlichen spiel-spezifischen Invalidierungsregeln. MMT darf daraus keine Aussage ableiten, dass alle Abhängigkeiten geprüft seien.

**MMT-Backend-ID:** `morrowind_ini_filetime`

### 4.2 Klassische Gamebryo-Spiele – `classic_plugins_txt_filetime`

Diese Spiele teilen das Aktivierungs-/Reihenfolgeprinzip, aber nicht Morrowinds INI-Format.

| Spiel | Vortex-Format | MO2-Plugin-Implementierung | Einordnung |
|---|---|---|---|
| The Elder Scrolls IV: Oblivion | `original` | `GamebryoGamePlugins` | erste Erweiterungsgruppe |
| Fallout 3 | `original` | `GamebryoGamePlugins` | erste Erweiterungsgruppe |
| Fallout: New Vegas | `original` | `GamebryoGamePlugins` | erste Erweiterungsgruppe |
| The Elder Scrolls V: Skyrim – klassische Version | `original` | `SkyrimGamePlugins`, spezialisiert auf Gamebryo | erste Erweiterungsgruppe |

Gemeinsames Formatverhalten:

- `plugins.txt` beschreibt die aktiven Plugins.
- `loadorder.txt` enthält die vollständige Plugin-Reihenfolge.
- Deaktivierte Plugins können in `loadorder.txt` vorkommen, obwohl sie in der aktiven Liste nicht enthalten sind.
- MO2 setzt die Zeitstempel auf den tatsächlichen Dateien der virtuellen Plugin-Origins.
- Vortex' `original`-Persistor schreibt beide Listen und versieht die Plugin-Dateien anschließend mit Zeitstempeln in der vollständigen Reihenfolge.

**Wichtig für MMT:** Die bestehenden MMT-Pfade für `plugins.txt` und `loadorder.txt` sollen für diese Spiele weiterverwendet werden. Es ist nicht sinnvoll, einen zweiten Parser oder ein Morrowind-spezifisches INI-Backend für diese vier Spiele zu duplizieren. Die gemeinsame Datenmodell-/Validierungslogik kann geteilt werden; der native Dateiaustausch bleibt das klassische Profilformat.

**MMT-Backend-ID:** `classic_plugins_txt_filetime`

### 4.3 Spätere Kandidaten – vor Aufnahme gesondert validieren

| Spiel | Befund | Empfehlung |
|---|---|---|
| Enderal (klassisch) | Vortex führt es im `original`-Format. In den geprüften MO2-Dateien wurde kein eigenständiges, passendes MO2-Spielprofil verifiziert. | Erst nach MO2- und Profil-Roundtrip aufnehmen. |
| Oblivion Remastered | Vortex führt es in der `original`-Formatkonfiguration. Eine passende MO2-Implementierung wurde in der geprüften MO2-Bethesda-Codebasis nicht bestätigt. | Getrennt untersuchen; noch nicht als MO2/Vortex-Kandidat freigeben. |

### 4.4 Nicht Teil der ersten File-Time-Gruppe

| Spiel / Format | Vortex-Format | Behandlung |
|---|---|---|
| Skyrim Special Edition / Skyrim VR | `fallout4` | separates Aktivierungsmarker-Backend |
| Fallout 4 / Fallout 4 VR | `fallout4` | separates Creation-Plugin-Backend |
| Enderal Special Edition | `fallout4` | separates Aktivierungsmarker-Backend |
| Starfield | `fallout4` mit zusätzlichen Blueprint-Sonderfällen | separates Backend; Blueprint-Plugins werden vom Spiel verwaltet und dürfen nicht in die normalen Listen geschrieben werden |

Diese Formate dürfen nicht durch den klassischen Zeitstempel-Adapter verarbeitet werden. Insbesondere bei expliziten Markierungen bedeutet ein unmarkierter Eintrag nicht dasselbe wie ein fehlender Eintrag in einem klassischen Active-Only-`plugins.txt`.

## 5. Zeitstempel-Semantik

Die untersuchten Vortex-Implementierungen verwenden einen UTC-Anker am 01.01.2000 und einen Abstand von 24 Stunden pro Rang. MO2 verwendet für seine Windows-`FILETIME`-Werte denselben Tagesanker und Rangabstand.

| Rang | Beispielzeit |
|---:|---|
| 0 | 01.01.2000 |
| 1 | 02.01.2000 |
| 2 | 03.01.2000 |

Regeln für eine spätere MMT-Implementierung:

1. Zeitwerte korrekt in Unix-Zeit bzw. Windows `FILETIME` konvertieren.
2. Für jedes Plugin der vollständigen Reihenfolge einen eindeutigen, streng aufsteigenden Rang-Zeitwert verwenden – auch für deaktivierte Plugins.
3. Nur die aufgelöste Plugin-Datei bearbeiten; keine Archive, beliebigen Staging-Kopien oder andere Moddateien.
4. Bei fehlender Datei oder ungelöstem Origin nicht so tun, als sei die Zeitstempeländerung erfolgreich gewesen.
5. Nach dem Schreiben die Zeitstempel erneut lesen und prüfen, ob daraus exakt die erwartete Reihenfolge entsteht.
6. Wenn die native Manager-Integration die Spielzeitstempel selbst zuverlässig synchronisiert, soll MMT deren Profilzustand schreiben und sie nicht mit einem parallelen Timestamp-Writer übergehen.

Die letzte Regel ist wichtig: Die Zeitstempel-Mechanik ist das Spiel-Backend, aber der zuständige Manager kann eine eigene, profilbezogene Quelle der Wahrheit führen.

## 6. MMT-Bestand und tatsächliche Implementierungslücke

Der aktuelle MMT-Stand verfügt bereits über eine generische Bethesda-Profil-Dateiübertragung:
- MO2-Profil-`plugins.txt` und `loadorder.txt` werden als native Profil-Dateien erfasst.
- Vortex-Profil-`plugins.txt` und `loadorder.txt` werden aus dem ausgewählten Profilverzeichnis gelesen.
- Klassische Active-Only- und explizite Markerformate werden je nach Game-ID getrennt behandelt.
- Unbekannte Formate und Morrowind werden derzeit bewusst nicht als gewöhnliches `plugins.txt`-/`loadorder.txt`-Spiel behandelt.

Die konkrete Lücke ist daher **nicht** ein fehlender generischer Bethesda-Textparser. Es fehlt ein dedizierter Morrowind-Pfad, der alle drei Ebenen berücksichtigt:

1. MO2: Profil-`loadorder.txt`, `Morrowind.ini` abhängig von `LocalSettings`, tatsächliche MO2-Datei-Origins.
2. Vortex Quelle: `persistent.loadOrder[profileId]` des ausgewählten Profils plus tatsächliche Plugin-Dateien und `Morrowind.ini [Game Files]`.
3. Vortex Ziel: Profilbezogener Load-Order-Zustand muss für die Ziel-`profileId` gespeichert werden. Das aktuelle MMT-Profile-Transfer-Handoff schreibt absichtlich nicht direkt in Vortex' Live-`state.v2`. Deshalb kann MMT Morrowind nicht vollständig in einen Vortex-Zielprofilzustand importieren, indem es nur `Morrowind.ini` oder einen zusätzlichen `loadorder.txt`-Text ablegt.

Ein künftiger Morrowind-Vortex-Import muss einen sicheren, verifizierten Weg zum Schreiben des profilbezogenen Vortex-Load-Order-Zustands festlegen. Bis dahin muss MMT Morrowind für diese Zielrichtung als nicht vollständig unterstützt melden und darf keinen erfolgreichen Plugin-Order-Transfer vortäuschen.

Für MO2-Ziele muss außerdem geprüft werden, ob die Zielprofil-Einstellung `LocalSettings` aktiv ist. Wenn nicht, zeigt die MO2-Morrowind-Implementierung auf die gemeinsame Spiel-`Morrowind.ini`. MMT darf diese globale Datei nicht stillschweigend wie einen isolierten Profilzustand behandeln.

## 7. Geplanter Ablauf und Sicherheitsregeln

1. Spiel-ID und Manager-Installation eindeutig auflösen.
2. Zielprofil-ID bzw. MO2-Profil und lokale INI-Einstellungen bestimmen.
3. Plugin-Inventar ausschließlich aus der managerbezogenen Dateisicht lesen.
4. Jeden Plugin-Origin eindeutig zuordnen; Mehrdeutigkeit oder fehlende Datei diagnostizieren.
5. Vollständige Reihenfolge inklusive deaktivierter Plugins erfassen.
6. Aktivierungszustand unabhängig aus der jeweiligen nativen Quelle lesen.
7. Native Primär-Plugins nach dem konkreten Spielprofil behandeln.
8. Manager-Profilzustand und spielnative Dateien nur über den für diesen Manager bestätigten Weg aktualisieren.
9. Aktivierungsstatus, Reihenfolge und Datei-Origin getrennt zurücklesen.
10. Nur bei erfolgreichem Read-back den Plugin-Transfer als vollständig melden.

Profilwechsel und Fremdänderungen müssen berücksichtigt werden. Ein fremdes Schreiben in INI, Plugin-Listen oder Zeitstempel darf nicht kommentarlos überschrieben werden.

## 8. Akzeptanztests

Für Morrowind und die klassische Gamebryo-Gruppe sind mindestens diese Fälle abzudecken:

- Alle Plugins aktiv.
- Deaktivierte Plugins mitten in der Reihenfolge behalten ihren Rang.
- Dasselbe Plugin-Inventar mit zwei verschiedenen Aktivierungszuständen erzeugt unterschiedliche Aktivierungsdateien, aber dieselbe Reihenfolge.
- Primär-Plugin ist vorhanden bzw. fehlt.
- DLC-Plugin ist vorhanden, aber nicht automatisch aktiviert.
- Plugin stammt aus einem MO2-Mod-Origin und nicht aus dem physischen Data-Verzeichnis.
- Vortex-Plugin ist deployt und eindeutig einem Mod zugeordnet.
- Plugin verschwindet während Deployment, Purge oder Mod-Entfernung.
- Zwei Vortex-Profile besitzen verschiedene Morrowind-Reihenfolgen; ein Profilwechsel darf den jeweils anderen Zustand nicht überschreiben.
- Morrowind mit MO2 `LocalSettings=true` und `LocalSettings=false`.
- Externe Änderung an `Morrowind.ini`, `plugins.txt`, `loadorder.txt` oder Zeitstempeln.
- Zeitstempel-Read-back ergibt exakt die gespeicherte vollständige Reihenfolge.
- Nicht lesbarer oder unvollständiger Profilzustand wird als unvollständig ausgewiesen – niemals automatisch vervollständigt.

**Erste Testgruppe:** Morrowind, Oblivion, Fallout 3, Fallout: New Vegas und Skyrim Classic. Oblivion, Fallout 3, New Vegas und Skyrim Classic sind die vier zusätzlichen Spiele, die sich aus den geprüften MO2-/Vortex-Implementierungen für das gemeinsame Aktivierungs-/Reihenfolge-Modell ergeben.

## 9. Geprüfte Quellreferenzen

### Vortex – Commit `5e89845ceb5b760f1dfa13e69a827647a2cc0884`

- [Morrowind-Adapter: Inventar, INI-Aktivierung und File-Time-Reihenfolge](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/extensions/games/game-morrowind/src/loadorder.js)
- [Morrowind-Adapterregistrierung](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/extensions/games/game-morrowind/src/index.ts#L175-L185)
- [Profilbezogener Vortex-Load-Order-Speicher: `persistent.loadOrder[profileId]`](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/src/renderer/src/extensions/file_based_loadorder/reducers/loadOrder.ts#L38-L66)
- [Vortex Load-Order-Selector nach Profil-ID](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/src/renderer/src/extensions/file_based_loadorder/selectors.ts#L15-L46)
- [Profilwechsel und Synchronisierung des aktiven Load-Orders](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/src/renderer/src/extensions/file_based_loadorder/handlers.ts#L260-L283)
- [Gamebryo-Persistor: Listen schreiben und File-Time stempeln](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/src/renderer/src/extensions/gamebryo_plugin_management/util/PluginPersistor.ts#L590-L630)
- [Vortex-Spielprofile und Formatkennungen](https://github.com/Nexus-Mods/Vortex/blob/5e89845ceb5b760f1dfa13e69a827647a2cc0884/src/renderer/src/extensions/gamebryo_plugin_management/util/gameSupport.ts#L35-L210)

### Mod Organizer 2 – Core Commit `4ba22f0d8b6f9e08e44008b8395cd774551b4ebe`; Bethesda Game Plugin Commit `a6a23403134afe08645aa97d6d376aab9d2ba861`

- [Gamebryo: gemeinsame Aktivierungs- und Reihenfolge-Verarbeitung](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/gamebryo/gamebryogameplugins.cpp)
- [Gamebryo: File-Time als Load-Order-Mechanismus](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/gamebryo/gamegamebryo.cpp#L119-L125)
- [MO2 Core: Zeitstempel über tatsächlichen Datei-Origin setzen](https://github.com/ModOrganizer2/modorganizer/blob/4ba22f0d8b6f9e08e44008b8395cd774551b4ebe/src/pluginlist.cpp#L812-L860)
- [Morrowind: eigene INI- und Zeitstempel-Verarbeitung](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/morrowind/morrowindgameplugins.cpp)
- [Oblivion: Gamebryo-Plugin-Backend registrieren](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/oblivion/gameoblivion.cpp)
- [Fallout 3: Gamebryo-Plugin-Backend registrieren](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/fallout3/gamefallout3.cpp)
- [Fallout: New Vegas: Gamebryo-Plugin-Backend registrieren](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/falloutnv/gamefalloutnv.cpp)
- [Skyrim Classic: spezialisierte Gamebryo-Plugin-Klasse](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/skyrim/skyrimgameplugins.cpp)
- [Fallout 4: separates Creation-Plugin-Backend](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/games/fallout4/gamefallout4.cpp)
- [Creation-Format: Aktivierungsmarker und Plugin-Liste](https://github.com/ModOrganizer2/modorganizer-game_bethesda/blob/a6a23403134afe08645aa97d6d376aab9d2ba861/src/creation/creationgameplugins.cpp)

### MMT – Commit `1e26f56bd2dcf978d2d3f898c85f4e240061d4638782a89b3b577b3da9ef89ab`

- [Profil-Dateien erfassen, prüfen und schreiben](https://github.com/Mr-X88/Mod-Manager-Toolkit/blob/1e26f56bd2dcf978d2d3f898c85f4e240061d4638782a89b3b577b3da9ef89ab/src/mo2_vortex_bridge/profile_data.py)
- [Vortex Profile-Transfer als Handoff ohne direkten Live-`state.v2`-Schreibzugriff](https://github.com/Mr-X88/Mod-Manager-Toolkit/blob/1e26f56bd2dcf978d2d3f898c85f4e240061d4638782a89b3b577b3da9ef89ab/src/mo2_vortex_bridge/transfer.py)

## 10. Umsetzungsgrenze dieses Dokuments

Diese Datei ist eine Integrationsreferenz und kein Implementierungsnachweis. Die GitHub-Codeprüfung belegt die beschriebenen Quellpfade; sie ersetzt keine Live-Roundtrip-Tests mit installierten MO2- und Vortex-Profilen.

Die aktuelle MMT-Codebasis besitzt bereits die klassischen Bethesda-Profil-Dateipfade und Formatunterscheidungen. Der Morrowind-spezifische MO2-/Vortex-Profilzustand, die Morrowind-INI-Pfadregel, der Vortex-Redux-Zustand pro `profileId` und die tatsächliche Plugin-Origin-Zeitstempel-Synchronisierung müssen jedoch noch implementiert und live validiert werden. Bis dahin darf MMT Morrowind nicht als vollständig unterstützten Plugin-Order-Transfer ausweisen.
