# Mod Manager Toolkit – Feature and Search Overview

**Current documented version:** 0.120  
**Platform:** Windows 10/11  
**Project:** https://github.com/Mr-X88/Mod-Manager-Toolkit

This page summarizes what Mod Manager Toolkit does and maps common feature names to the relevant documentation. It is written in English and German so users can find the project with either language.

## MO2 ↔ Vortex profile transfer

**Also searched as:** MO2 to Vortex, Vortex to MO2, Mod Organizer 2 profile transfer, MO2 profile migration, Vortex profile migration, Mod Manager transfer tool.

Transfer selected profile data between Mod Organizer 2 and Vortex. Depending on manager, game and selected categories, this includes mod metadata, source archive names, versions, identifiers, profile membership, enabled state, FOMOD choices, plugin activation/load order, MO2 priorities/separators, Vortex rules and relationships, selected INIs, saves and LOOT user rules.

Read the main [README feature description](../README.md#profile-transfer--mo2--vortex).

## Mod matching

**Also searched as:** MO2 Vortex mod matching, mod matching tool, match installed mods, archive filename matching, Nexus mod ID matching.

Configurable ordered matching rules can use names, versions, archive filenames and available identifiers. Multiple fields within a rule are combined as AND conditions; multiple rules are tried as ordered OR alternatives. Ambiguous results are reported rather than silently guessed.

## Collections import and export

**Also searched as:** Vortex Collection manager, Vortex collection import, Vortex collection export, MO2 collection transfer, modlist package, collection migration tool.

Export and import Collection-related data from MO2/Vortex sources into supported MO2 profiles, Vortex profiles or native Vortex Collection workflows where the required native data exists. Toolkit packages use the .mvtb format; selected installed mod-file payloads can be stored in a separate .mods.zip sidecar.

Read the main [README Collections section](../README.md#collections--export-package-and-import).

## Backup and restore

**Also searched as:** MO2 backup, Vortex backup, mod manager backup and restore, profile backup, modlist backup.

Create .mvtbackup manager-state backups. Installed mod files and download archives can be included as optional separate payloads. Automatic rollback backups created before transfer/import operations contain manager state only.

## Cleanup and maintenance

**Also searched as:** MO2 cleanup, Vortex cleanup, remove unused mods, clean mod staging and downloads.

Preview manager-specific cleanup operations before applying them. Vortex staging, deployment and shared downloads receive special handling; ambiguous or protected data should be retained rather than guessed.

## Skyrim Special Edition version manager

**Also searched as:** Skyrim SE version manager, Skyrim Special Edition downgrade, Skyrim SE upgrade, Skyrim version switcher, Skyrim Steam patch, Skyrim GOG patch, SSEVSS patch manager.

Manage supported Skyrim Special Edition versions and compatible patch pairs. Steam and GOG patch mappings are separate and only used for matching source/target versions. The v0.113 feature baseline retained in v0.120 includes a small bundled offline SSEVSS catalog with 18 selected mappings (12 Steam and 6 GOG). This does not constitute a complete SSEVSS mirror. Skyrim Legendary Edition and Skyrim VR are not covered by this version-changing workflow.

## Deutsch: Funktions- und Suchbegriffe

- **MO2 zu Vortex übertragen:** ausgewählte Profildaten und Mod-Metadaten von Mod Organizer 2 nach Vortex migrieren.
- **Vortex zu MO2 übertragen:** ausgewählte Vortex-Profildaten zurück nach Mod Organizer 2 übertragen.
- **Mod Organizer 2 Profiltransfer:** Profile, Modzugehörigkeit, FOMOD-Auswahl, Pluginstatus und unterstützte Einstellungen übernehmen.
- **Vortex Collections importieren/exportieren:** Collection-Daten auslesen, paketieren und in unterstützte Ziele importieren.
- **Mod Matching:** Mods anhand von Namen, Version, Archivdateiname und verfügbaren Kennungen zuordnen.
- **MO2/Vortex Backup und Restore:** Verwaltungsdaten sichern und wiederherstellen, optionale Mod-Dateien/Downloads separat archivieren.
- **Skyrim SE Version ändern:** unterstützte Skyrim-Special-Edition-Versionen und passende Steam-/GOG-Patches verwalten.
- **Modmanager bereinigen:** nicht mehr benötigte Mod-Daten nach Vorschau und Schutzregeln aufräumen.

## Version 0.120 update

The missing-source-archive warning in transfer reports is now consistently labeled **Missing-import-data**. This changes reporting and localization only; archive detection and transfer logic are unchanged.

## Scope and limitations

Mod Manager Toolkit is a companion utility, not a replacement for MO2 or Vortex, not a Vortex extension, and not a general-purpose Nexus Mods downloader. Feature availability depends on the selected manager, game, source data and target capabilities. The Skyrim version manager is for Skyrim Special Edition only. Read the main [English README](../README.md) or [German README](../README.de.md) for requirements, supported formats, safety notes, licensing and release status.
