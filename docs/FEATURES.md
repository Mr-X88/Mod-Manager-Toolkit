# Mod Manager Toolkit – Feature and Search Overview

**Current documented version:** 0.152  
**Platform:** Windows 10/11  
**Project:** https://github.com/Mr-X88/Mod-Manager-Toolkit  

This page summarizes what Mod Manager Toolkit does and maps common English feature names to the relevant documentation.

## MO2 ↔ Vortex profile transfer

**Also searched as:** MO2 to Vortex, Vortex to MO2, Mod Organizer 2 profile transfer, MO2 profile migration, Vortex profile migration, Mod Manager transfer tool.

Transfer selected profile data between Mod Organizer 2 and Vortex. Depending on manager, game and selected categories, this includes mod metadata, source archive names, versions, identifiers, profile membership, enabled state, FOMOD choices, plugin activation/load order, MO2 priorities/separators, Vortex rules and relationships, selected INIs, saves and LOOT user rules.

Read the main [README feature description](../README.md).

## Mod matching

**Also searched as:** MO2 Vortex mod matching, mod matching tool, match installed mods, archive filename matching, Nexus mod ID matching.

Configurable ordered matching rules can use names, versions, archive filenames and available identifiers. Multiple fields within a rule are combined as AND conditions; multiple rules are tried as ordered OR alternatives. Ambiguous results are reported rather than silently guessed.

## Collections import and export

**Also searched as:** Vortex Collection manager, Vortex collection import, Vortex collection export, MO2 collection transfer, modlist package, collection migration tool.

Export and import Collection-related data from MO2/Vortex sources into supported MO2 profiles, Vortex profiles or native Vortex Collection workflows where the required native data exists. Profile data is stored as JSON; selected installed mod-file payloads can be stored in a separate .mods.zip sidecar.

Read the main [README Collections section](../README.md).

## Backup and restore

**Also searched as:** MO2 backup, Vortex backup, mod manager backup and restore, profile backup, modlist backup.

Create .mvtbackup manager-state backups. Installed mod files and download archives can be included as optional separate payloads. Automatic rollback backups created before transfer/import operations contain manager state only.

## Cleanup and maintenance

**Also searched as:** MO2 cleanup, Vortex cleanup, remove unused mods, clean mod staging and downloads.

Preview manager-specific cleanup operations before applying them. Vortex staging, deployment and shared downloads receive special handling; ambiguous or protected data should be retained rather than guessed.

## Skyrim Special Edition version manager

**Also searched as:** Skyrim SE version manager, Skyrim Special Edition downgrade, Skyrim SE upgrade, Skyrim version switcher, Skyrim Steam patch, Skyrim GOG patch, SSEVSS patch manager.

Manage supported Skyrim Special Edition versions and compatible patch pairs. Steam and GOG patch mappings are separate and only used for matching source/target versions. The Toolkit includes a small bundled offline SSEVSS catalog with 18 selected mappings (12 Steam and 6 GOG). This does not constitute a complete SSEVSS mirror. Skyrim Legendary Edition and Skyrim VR are not covered by this version-changing workflow.

## Wabbajack lists

**Also searched as:** Wabbajack to Vortex, Wabbajack to MO2, install Wabbajack list without Premium.

Import a Wabbajack list into an MO2 profile, a Vortex profile or a native Vortex Collection, or export its metadata as JSON. MMT lists missing downloads with their pages, reuses archives and installed mods that are already there, and works out FOMOD choices from the file assignments of the list.

## Scope and limitations

Mod Manager Toolkit is a companion utility, not a replacement for MO2 or Vortex and not a general-purpose Nexus Mods downloader. Feature availability depends on the selected manager, game, source data and target capabilities. The Skyrim version manager is for Skyrim Special Edition only. Read the [main README](../README.md) for requirements, supported formats, safety notes, licensing and release status.
