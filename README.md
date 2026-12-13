# Mod Manager Toolkit

**Version 0.111** · Windows 10/11 · Python 3.10+ (Python 3.12 recommended)

Mod Manager Toolkit is an independent open-source Windows companion for **Mod Organizer 2 (MO2)** and **Vortex**. It moves selected profile data and mod-manager metadata between the two managers, exports/imports Collection packages, backs up/restores manager state, provides cleanup tools, and manages supported **Skyrim Special Edition** game versions.

It does not replace MO2 or Vortex, install itself as a Vortex extension, or act as a general-purpose Nexus Mods downloader.

## Downloads

- **Portable Windows build:** [Latest Windows release](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod-Manager-Toolkit-v0.111-Windows-x64.zip)
- **Complete source package:** [Latest source release](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases/latest/download/Mod-Manager-Toolkit-v0.111-source.zip)
- **All releases:** [GitHub Releases](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases)

The Windows build is a portable ZIP, not an installer. Extract the complete folder and start Mod Manager Toolkit.exe with its supporting files in place. Release download links become active after the first Windows release has been built and published.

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

Nexus integration is optional and user-initiated. The source uses Nexus API metadata endpoints for selected profile/Collection dependency information and Skyrim patch metadata/download links. API requests include Application-Name and Application-Version headers. A GUI-entered API key is held in process memory; optional dependency lookups can also read MVTB_NEXUS_API_KEY from the user's environment. The key is not written to Toolkit settings, bundles or logs.

**Public-release compliance still needs attention:** Nexus Mods' API Acceptable Use Policy says a public-facing application intended for a wider audience must be registered; personal API keys are tolerated for testing or personal-use applications, not as a substitute for a registered public application. The current source also contains an active automated HTML/website parser for a Nexus Files page and widget in the Skyrim version workflow. Nexus Terms section 11 prohibits automated web scraping. Do not treat Nexus integration as approved until the application is registered and the scraping path has been replaced by an approved API/manual flow or explicitly permitted by Nexus Mods. See [the detailed policy review](docs/POLICY_COMPLIANCE.md).

The Toolkit does not host a mod catalogue, bulk-copy Nexus data to its own server, or bypass Nexus download entitlements. Users remain responsible for mod-author licenses and permissions when exporting or sharing installed mod-file payloads. Do not publish a .mods.zip or backup payload containing third-party mods unless redistribution is permitted by the relevant rights holders.

## Build from source

Requirements: Windows 10/11, Git and Python 3.12 (64-bit recommended).

```powershell
git clone https://github.com/Mr-X88/Mod-Manager-Toolkit.git
Set-Location Mod-Manager-Toolkit
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[direct-vortex]"
python .\Mod_Manager_Toolkit.pyw
```

Create the portable Windows build:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\build_windows.ps1 -PythonVersion 3.12
```

Run the tests:

```powershell
python -m unittest discover -s tests -v
```

See BUILDING.md for build details and the Windows release workflow.

## License, attribution and modified versions

Mod Manager Toolkit is licensed under **GNU GPL-3.0-or-later**, with additional attribution and modified-version terms in NOTICE.md. You may use, build, share, modify and redistribute the project under those terms.

Anyone distributing a modified version must clearly identify it as modified/unofficial, name the modifier, state the modification/release date and preserve a working link to the original repository:

**Original project:** https://github.com/Mr-X88/Mod-Manager-Toolkit

Third-party software, dependencies and external tools retain their own licenses; see THIRD_PARTY_NOTICES.md.

## Disclaimer

Mod Manager Toolkit is an independent community project. It is not affiliated with, endorsed by, or an official product of Nexus Mods, Mod Organizer 2, Vortex, Bethesda, Steam, GOG or the authors of external tools. Product names and trademarks belong to their respective owners.
