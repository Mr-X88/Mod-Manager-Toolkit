# Mod Manager Toolkit – MO2 ↔ Vortex Profile Transfer, Collections & Skyrim SE Version Manager

**Version 0.120** · Windows 10/11 · Python 3.10+ (Python 3.12 recommended)

**Mod Manager Toolkit** is an open-source Windows tool for **Mod Organizer 2 (MO2) and Vortex**. It helps transfer MO2 profiles to Vortex and Vortex profiles to MO2, migrate mod metadata, match installed mods, import and export Vortex Collections, back up and restore mod-manager data, clean up unused mod data, and manage supported **Skyrim Special Edition (Skyrim SE)** versions.

Common use cases include **MO2 to Vortex migration**, **Vortex to Mod Organizer 2 transfer**, **MO2/Vortex profile migration**, **Vortex Collection import/export**, **mod manager backup and restore**, and **Skyrim SE version management**.

It does not replace MO2 or Vortex, install itself as a Vortex extension, or act as a general-purpose Nexus Mods downloader.

## Downloads and release status

- **Repository:** [Mod Manager Toolkit on GitHub](https://github.com/Mr-X88/Mod-Manager-Toolkit)
- **Release history and notes:** [GitHub Releases](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases)

### Latest downloads

These permanent links point to the latest published release containing the standard asset names:

- **Source package:** [Mod_Manager_Toolkit_source.zip](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod_Manager_Toolkit_source.zip)
- **Source SHA256:** [Mod_Manager_Toolkit_source.zip.sha256](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod_Manager_Toolkit_source.zip.sha256)
- **Portable Windows application:** [Mod_Manager_Toolkit_Windows-x64.zip](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod_Manager_Toolkit_Windows-x64.zip)
- **Windows ZIP SHA256:** [Mod_Manager_Toolkit_Windows-x64.zip.sha256](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod_Manager_Toolkit_Windows-x64.zip.sha256)

The `Publish release assets` GitHub Actions workflow attaches these fixed filenames to each release. The existing v0.120 release uses a legacy tag and asset name; run that workflow once manually from the `main` branch with release tag `Mod_Manager_Toolkit_v0.120.zip` to add the stable aliases and Windows build. New releases use tags such as `v0.121` and publish the standard assets automatically.

The complete **v0.120 application source is committed directly to the main branch**. You can also get the buildable project using **Code > Download ZIP** or by cloning this repository. A ready-built Windows executable package is a separate release asset and is not implied by the source-code download.

## Find a feature

This project may also be relevant when searching for:

- **MO2 to Vortex / Vortex to MO2:** transfer a Mod Organizer 2 profile to Vortex or migrate Vortex profile data back to MO2.
- **Mod Organizer 2 profile transfer:** move selected mod metadata, profile membership, FOMOD choices, plugin state and supported profile settings.
- **Vortex Collection manager:** export, package and import collection data, including native Vortex Collection workflows where supported.
- **Mod matching tool:** match source mods to installed or downloaded target mods using configurable name, version, archive and identifier rules.
- **Mod manager backup and restore:** save and restore MO2/Vortex manager state, with optional separate archives for installed mod files and downloads.
- **Skyrim SE version manager / Skyrim downgrade and upgrade patches:** manage supported Skyrim Special Edition versions and compatible Steam/GOG patch pairs.

A feature and search overview is available in [docs/FEATURES.md](docs/FEATURES.md).

## Latest changes in v0.120

- Standardized the missing-source-archive warning in transfer reports under the label **Missing-import-data**.
- This is a reporting/localization change only: archive detection, archive copying, and transfer behavior are unchanged.
- Retains the curated offline SSEVSS patch catalog introduced in v0.113 (18 selected mappings: 12 Steam and 6 GOG), with user File-ID mappings taking precedence.
- The Nexus Files-page parser and automatic reachability probe remain removed; the local catalog is used instead. The GUI API-key workflow and API-key environment-variable lookup also remain removed.

## Main features

### Profile Transfer — MO2 ↔ Vortex

Transfer selected data in either direction between detected MO2 and Vortex instances. Depending on the source profile, selected data categories, and the target game's capabilities, a transfer can include:

- Mod names, source archive names, versions, Nexus identifiers, source URLs, categories and mod types.
- FOMOD installation choices and available installation metadata.
- Profile membership, enabled/disabled state, mod metadata and manager-specific identities.
- MO2 priority and separators; Vortex before/after rules and relationship data such as requires, recommends, provides and incompatibilities.
- Plugin activation and load order, including preservation of explicitly disabled source plugins where the source provides the status.
- Profile-specific game INIs, plugin-order files, saves and LOOT user rules where available and selected.
- Vortex download associations and manager-specific identifiers where they can be resolved reliably.

**Configurable Mod Matching** uses ordered rows. Fields within one row are AND conditions; rows are tried as ordered OR alternatives. Matching can use names, versions, archive filenames and available identifiers. Ambiguous matches are reported rather than guessed.

MO2 instances are discovered from their configuration and executable layout. Vortex instances can use numbered or custom user-data locations. Vortex must be closed for operations that need exclusive access to its local database.

### Collections — export, package and import

Collection data can be exported from MO2 or Vortex profiles and imported into:

- An MO2 profile.
- A new Vortex profile.
- A native Vortex Collection when the package contains the required Collection data.

Supported inputs include Vortex collection.json, Toolkit .mvtb packages and Toolkit Profile Data JSON. Profile Data JSON is a Toolkit interchange envelope; it is not a native MO2 profile file or a raw Vortex collection.json.

Packages can preserve mod membership, required/recommended status, phases, ordering/rules, Vortex relationships, profile status and selected profile data. Package members and integrity metadata are checked before import.

Installed mod contents are optional. When selected, they are placed in a separate .mods.zip sidecar rather than inside the readable .mvtb manifest. The sidecar includes a file inventory and integrity metadata. 7-Zip is used where available for multithreaded archive work; Python ZIP support is the fallback. The sidecar must accompany the package or be selected separately.

### Backup & Restore

Create manager-state backups for MO2 or Vortex as .mvtbackup files. The main backup contains selected profiles, configuration, metadata and manager records.

Large payloads are separated from the main backup:

- Installed mod files can be stored in an optional additional *_mod-files.zip archive.
- Download archives have a separate option and can be included independently.
- Restore can apply the main manager-state backup without restoring either payload category. The sidecar is checked and only selected payload categories are restored.

Automatic rollback backups before Profile Transfer or Collections Import contain manager state only; they do not duplicate tens of gigabytes of installed mods or downloads. Older full .mvtbackup files remain supported.

### Cleanup & maintenance

The cleanup workflow provides a preview before destructive operations. Depending on manager and game, it can plan removal of:

- Mods no longer installed/used by relevant profiles.
- Mods disabled in every profile.
- All installed mod records and their mod data for the selected game.
- Download archives not associated with installed mods.
- A selected game category and its manager records/data.
- Selected game-folder files according to explicit protection rules.

MO2 and Vortex cleanup paths are manager-specific. Vortex staging, deployment and shared downloads receive special handling. Uncertain or protected data is retained rather than guessed. Always inspect the preview before applying cleanup.

### Skyrim Special Edition Version Manager

A separate version-management workflow for supported Skyrim Special Edition installations. It identifies the installed executable version and detectable storefront, shows compatible sources, validates local patch/build files, downloads supported sources and applies supported patches/builds with progress and rollback protection.

- **Steam full builds:** uses the external Reliquary tool for catalog identification, download and verification.
- **Steam and GOG patches:** supports compatible Skyrim SE Version Swapper Suite (SSEVSS) source-to-target patches where an exact patch exists. Steam and GOG patches are not interchangeable.
- **Manual patch files:** local ZIP/7z/RAR files can be selected and validated. Unknown or mismatched patches are not automatically executed.
- **Custom HTTPS source:** download-only; plain HTTP is rejected.

This version manager covers Skyrim Special Edition only. Skyrim Legendary Edition and Skyrim VR are not covered by this version-changing workflow. Epic and Xbox/Microsoft Store installations may be detected, but no verified automatic patch source is currently integrated. GOG coverage depends on the exact SSEVSS patch pairs available; documented source versions include 1.6.659, 1.6.1170 and 1.6.1179.

## Supported managers and game mappings

| Manager | Current support |
|---|---|
| Mod Organizer 2 | Source/target profile reading and writing for detected instances and supported game configurations. |
| Vortex | Source/target profiles, Collections, manager state and download/staging metadata for detected instances. |
| Other managers | Not currently supported as direct source or target managers. |

The cross-manager identity table includes:

- **The Elder Scrolls:** Skyrim Legendary Edition, Skyrim Special Edition, Skyrim VR, Oblivion, Morrowind and The Elder Scrolls Online.
- **Fallout:** Fallout 3, Fallout 4, Fallout 4 VR and Fallout: New Vegas.
- **Other mapped games:** Starfield, Cyberpunk 2077, Enderal (including Special Edition), Dragon Age: Origins, Darkest Dungeon, Dark Souls, Divinity: Original Sin 2, Kerbal Space Program, Kingdom Come: Deliverance, Mount & Blade II: Bannerlord, No Man's Sky, Stardew Valley, The Witcher 3: Wild Hunt and Valheim.

These are explicit game-identity mappings, **not a promise that every Toolkit feature is equally supported for every game**. The game must also be detected by the installed manager/game extension and the source metadata must exist. Plugin activation, load order, saves, INIs and Skyrim patching are game-dependent. Skyrim Anniversary Edition is treated as Skyrim Special Edition content/runtime context, not a separate game identity.

## Formats and external tools

| Format/tool | Purpose |
|---|---|
| .mvtb | Toolkit Collection package; current exports are readable JSON containers. Older ZIP-based .mvtb packages are also supported. |
| .json | Toolkit Profile Data JSON interchange envelope, identified by its container marker. |
| .mods.zip | Optional installed-mod payload for Collection packages. |
| .mvtbackup | Main manager-state backup. |
| *_mod-files.zip | Optional backup sidecar for installed mod files and/or download archives. |
| 7-Zip | Optional faster archive creation/extraction; built-in ZIP support is the fallback. |
| plyvel-next | Optional legacy Vortex LevelDB access on supported Python versions. |
| Reliquary / hpatchz | External tools used by the Skyrim SE version workflow; their own licenses apply. |

## Requirements and limitations

- Windows 10/11 is the supported desktop platform.
- Python 3.10 or later is required for source execution; Python 3.12 is recommended and used by the Windows build workflow.
- Optional direct legacy Vortex LevelDB access requires a compatible plyvel-next installation via the direct-vortex package extra. Supported current file-backed Vortex databases are handled through Vortex's own CLI where possible.
- MO2 and Vortex should be fully closed before operations that write manager state or need exclusive database access.
- The Toolkit reads data available in the selected manager/profile. It cannot recreate missing mod files, unknown Nexus IDs, saves or metadata.
- Not every manager-specific setting has an equivalent in the other manager; unsupported fields are preserved in interchange metadata where possible or reported as not transferable.
- Automated tests do not replace a real Windows test against the user's MO2/Vortex installations, game files, 7-Zip, Steam/GOG authentication or Nexus account.

## Nexus Mods integration and policy status

The v0.112/v0.113 changes remove the automated Nexus Files-page/widget parser, the automatic Nexus Files-page reachability probe, the GUI API-key entry, the `MVTB_NEXUS_API_KEY` environment-variable path, and the API-key-based REST lookup workflow described in older documentation.

Version 0.113 includes a small **offline SSEVSS patch catalog** containing only selected mappings required by the Skyrim Special Edition Version Manager:

- 18 selected source-to-target patch mappings: 12 Steam and 6 GOG.
- Each mapping stores the relevant mod/file identity and patch metadata needed to open the corresponding Nexus file page.
- Existing user-defined File-ID mappings take precedence over the built-in catalog.
- The Toolkit uses the local catalog without repeatedly querying or scraping the Nexus Files page. The user completes the manual download in the browser.

This is a curated subset, not a copy of the complete SSEVSS file list. The Toolkit does not automatically download files from the Nexus Files page or bypass download entitlements.

**Remaining integration caveat:** the current application still uses keyless Nexus GraphQL v2 for selected profile/Collection metadata. The repository does not establish that Nexus Mods has registered or approved the public application. Do not describe the Nexus integration as officially approved; recheck the current [Nexus API Acceptable Use Policy](https://help.nexusmods.com/article/114-api-acceptable-use-policy) and [Terms of Service](https://help.nexusmods.com/article/18-terms-of-service) before public distribution.

Users remain responsible for mod-author licenses and permissions when exporting or sharing installed mod-file payloads. Do not publish a `.mods.zip` or backup payload containing third-party mods unless redistribution is permitted by the relevant rights holders.

## Build from source

The English [BUILDING.md](BUILDING.md) guide makes the **source-only ZIP package the recommended primary method**. Its one-line source-package bootstrap downloads one consistent GitHub main-branch snapshot, selects approved project files, verifies required content and creates a SHA256 sidecar. It does not call the GitHub REST API, create an EXE or bundle a Python runtime.

The separate **one-line Windows application build is an alternative** for cases where you specifically need a ready-to-run EXE and portable application ZIP, for example to use the Toolkit on a PC without Python. That route uses Python 3.12/3.13 (64-bit) and PyInstaller. It is not needed to inspect, share or package the source code.

## License, attribution and modified versions

Mod Manager Toolkit is licensed under **GNU GPL-3.0-or-later**, with additional attribution and modified-version terms in NOTICE.md. You may use, build, share, modify and redistribute the project under those terms.

Anyone distributing a modified version must clearly identify it as modified/unofficial, name the modifier, state the modification/release date and preserve a working link to the original repository:

**Original project:** https://github.com/Mr-X88/Mod-Manager-Toolkit

Third-party software, dependencies and external tools retain their own licenses; see THIRD_PARTY_NOTICES.md.

## Disclaimer

Mod Manager Toolkit is an independent community project. It is not affiliated with, endorsed by, or an official product of Nexus Mods, Mod Organizer 2, Vortex, Bethesda, Steam, GOG or the authors of external tools. Product names and trademarks belong to their respective owners.
