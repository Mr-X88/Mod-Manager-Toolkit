# Mod Manager Toolkit

**Version 0.152** · Windows 10/11 · Python 3.10+ (Python 3.12 recommended)

Mod Manager Toolkit is a standalone, open-source companion for **Mod Organizer 2 (MO2)** and **Vortex**. It is designed to move profiles and mod-manager metadata between the two managers, package and import Collections, create and restore backups, clean up manager data, and manage supported **Skyrim Special Edition** game versions.

It does not replace MO2 or Vortex and is not a general-purpose Nexus Mods downloader. For the optional MO2 archive installer, the Toolkit deploys its own Python plugin only into the selected MO2 instance under `plugins`; other MO2 plugins are left untouched.

## Downloads

- **Portable Windows build and complete source packages:** [GitHub Releases](https://github.com/Mr-X88/Mod-Manager-Toolkit/releases)

The Windows build is distributed as a portable ZIP, not as an installer. Extract the complete folder and start `Mod Manager Toolkit.exe`. Keep the executable together with its supporting runtime files.

> Release assets become available when the first tagged Windows release has been built and published. Until then, use the source/build instructions below.

A short overview of all features is in [docs/FEATURES.md](docs/FEATURES.md).

## Latest changes in v0.152
- Restored the four Wabbajack Bunny CDN host remaps used by Wabbajack itself. The aliases for authored files, mirror, patches and test files are mapped to their current official hosts before downloading; they are not treated as unsupported obsolete URLs.
- Restored MO2's supported four-column `categories.dat` parser alongside the current three-column format. Embedded Nexus category IDs are read when present, and explicit `nexuscatmap.dat` entries take precedence.
- Restored cleanup of obsolete MMT-generated Vortex requirement/DLC separator folders after Vortex-to-MO2 transfers. Only recognized empty metadata-only separators not used by the newly created profile are removed; non-empty folders and active separators are preserved, and modified profile `modlist.txt` files receive backups.
- Restored normalization of malformed Vortex mod `type` values: a non-string value such as JSON `null` becomes the native default empty-string ID when type transfer is disabled, while valid target type IDs remain untouched.
- Tightened manifest validation so every profile must contain a `mods` array (which may be empty), matching the Collection/Profile Data importer contract.
- Corrected the Collection and backup documentation: legacy `.mvtb` files are no longer external Collections-import inputs, and older main `.mvtbackup` manifest versions are not accepted by the current restore path. The `.mvtb` container remains an internal Profile Transfer/temporary interchange format.


- Integrated the expanded FOMOD reconstruction engine and its forward simulator into the existing Toolkit adapter. Standard XML-text flag values are read, FOMOD flag identifiers retain native case-sensitive semantics, and uncertain external runtime dependencies remain tri-state/unknown rather than being guessed.
- Collections import offers **Transfer the mod files themselves** only while an existing mod files archive is selected.
- Profile Transfer has a Vortex instance selector for the source as well.
- FOMOD Plus data which MMT keeps in Vortex is compared with the current Vortex choice by its content. Transfers from Vortex no longer report equal data as changed, and a choice changed in Vortex is used instead of the kept one.
- Transfers to Vortex reuse the download entry of an archive which Vortex already lists. Before, every transfer after a cleanup added one more entry per archive, and Vortex showed the same version several times. Variants of a mod share one entry.
- A Vortex instance without any profile can be a transfer target again.
- Delete & Clean keeps an archive which another mod uses through its own download entry.
- Pages which a FOMOD installer did not show no longer count in FOMOD Version Matching. FOMOD Plus saves their default options, Vortex saves them empty, so the same choice looked different and a second variant was created. MMT reads the ModuleConfig.xml for this only if the saved names differ, and writes such pages empty to Vortex.
- Writing FOMOD choices to Vortex reads every archive only once.
- Added explicit output records for groups proven to be hidden by FOMOD step/group visibility conditions. These records are marked `not_applicable_hidden`, are excluded from active-group completeness counts, and are not represented as an empty user selection.
- Tightened the Vortex saved-selection cross-check: a group omitted from one side is tolerated only when the other side proves that it is hidden and has no selected or deselected options. Missing visible groups remain mismatches.
- Preserved fail-closed behavior for unknown root module dependencies and invalid group-constraint searches; the legacy fallback is not allowed to turn either state into a guessed selection.
- Added focused regression coverage for flag case/text semantics, hidden group rows, Vortex empty hidden groups, visible-group omissions, hidden-group conflicts and unknown visibility.
- FOMOD choices that are missing or incomplete are now worked out in two named steps, in every transfer (MO2 or Vortex as source or target, Collections, Wabbajack). **File Assignment** comes first and works like the Wabbajack compiler: it finds the archive member behind every installed file, by size and CRC-32, and reads the choices from that; a missing file, or one that an option would have replaced, rules the option out. No combinations are tried. **Installation Simulation**, the previous method, follows when a choice is still open and starts with what File Assignment has proven. File Assignment first tries with the files of the mod alone; the plugins, enabled mods and game folder of the profile are read only if a choice is still open, and then every folder just once per run. Files with the size and CRC-32 of the installed file are not unpacked again. The archive check that comes before reads several archives at the same time: MMT starts with a number that fits processor, free memory and kind of drive and raises it (up to 32) only while that gets more work done. What the check has read is kept until the archive file changes, so conversion, file check and reconstruction do not open the archive list and `ModuleConfig.xml` again. The run log names the method for every mod and `summary.log` counts them. If several choices remain, MMT replays each of them with the overwrite order of MO2 and of Vortex. Only when all give the same files with the same content (size and CRC-32), the options that change nothing are left out: they are not activated, and the completion window and `summary.log` name them. FOMOD Version Matching does not count them as a difference. If the files would differ, the choice stays open; MMT does not guess. For MO2 the game folder of the instance, its overwrite folder and the masters the game loads itself now count when a page or option depends on other files. A simulation that ends at its search limit no longer reports a choice as certain.
- New **MMTools list** (`%APPDATA%\MO2VortexTransferBridge\MMTools list\mm_tools.txt`, one line per tool: `Nexus mod ID | name of the .exe | shown name | start from the mod folder`). After every transfer or import into an MO2 or Vortex profile, MMT compares the enabled mods of the target profile with the list. A listed mod that contains the .exe, also in a subfolder, is added as a tool. If a tool with the same .exe name exists, it is not added twice; only its path is corrected when it is not the start location of the list. Start arguments and all other tools stay as they are. Tools belong to all profiles: a Vortex path that works for the profile deployed so far is kept until the new file is deployed. The last value sets the start location: `false` is the place where the manager deploys the file, `true` (preset for Pandora Behaviour Engine) the folder of the mod. MO2 deploys virtually while a program runs. A `Root` program such as SKSE therefore gets its path in the game folder, where Root Builder puts it before the start; for any other program MO2 needs the path in the mod folder and starts it from the virtual `Data` folder itself. The completion window and `summary.log` name every added or corrected tool.
- A native Vortex Collection made by MMT can now fetch missing archives itself: **Vortex > Collections > the Collection > Resume** (Nexus login needed; without Premium Vortex asks for one click per file). Archives of a Wabbajack list that no transferred mod uses are optional there. If nothing is missing, the Collection stays editable in the Workshop as before.
- The profile selection for Wabbajack lists shows the **Collection Modification Packs**: active mods that the author of the list made for it. MMT asks whether to include them, also if the list has only one profile. Without them, their downloads, plugins and entries in the mod order are left out.
- An unfinished archive installer queue of an earlier run no longer blocks a new import once the mod manager is closed.
- File names with special characters in 7z and RAR archives are read correctly (7-Zip is asked for UTF-8).
- FOMOD reconstruction diagnostics now separate the visible-group completion count from proven hidden groups. Reports use `Groups resolved: resolved / visible`, followed by `Hidden groups` and `All wizard groups`; hidden rows no longer inflate the resolved numerator.
- FOMOD archive identity diagnostics now include the decompressed `ModuleConfig.xml` byte count, the archive index's uncompressed size when available, and whether those two sizes agree. The SHA-256 continues to identify the exact raw archive member bytes.

## Previous changes in v0.146
- Removed remaining MMT-only backward-compatibility readers, migrations and aliases where the current schema has a defined replacement. Current Profile Data and Collection JSON fields are authoritative; legacy duplicate hash/identity fields are no longer used as fallback sources.
- Removed automatic discovery of obsolete root-level `state.json` / `vortex-state.json` files. Vortex live `state.v2` databases and full-state JSON backups remain supported; users can still explicitly choose a valid full-state backup.
- Removed dependency endpoint inference from old Bridge metadata that omitted `targetReferenceField`. The current reference schema must identify its target explicitly.
- Removed the older direct-game-root Skyrim patch backup layout. Current structured backup folders remain supported.
- Removed a filename-basename alias used only by older MMT Vortex archive records; archive lookups use the canonical archive filename and still reject ambiguous local matches.
- Removed legacy `.mvtb` files as external Collections-import inputs. The `.mvtb` container remains available internally for Profile Transfer and temporary Bridge operations.

## Previous changes in v0.145
- Wabbajack archive hashes are written to the canonical `archive.hash` field with `xxHash64` / Base64 metadata. Collections and Profile Transfer retrieve this value through the shared Mod Matching pipeline.
- Wabbajack `Archives[].Size` is stored as the exact archive byte count. Missing, negative, Boolean or malformed values remain unknown (`null`) instead of being fabricated as `0` bytes.
- Native Vortex ICollection metadata now prefers the canonical paired `archive.fileName` and `archive.sizeBytes` values over stale Vortex/Nexus fallback metadata. The metadata fallback is used only when the canonical archive size is absent.
- MO2 Profile Transfer now resolves archive filename lookups in nested download folders through one shared unique-basename resolver for both size and xxHash64. If more than one nested archive has the same basename, both fields remain unresolved rather than selecting different copies.

## Previous changes in v0.144
- Swapped the order of the two archive metadata calculation options in Profile Transfer and Collections: `Calculate Archive file size` now appears above `Calculate Archive file Hash`. Their defaults and calculation behavior are unchanged.
- Corrected archive metadata capture so the physical archive filename and exact byte size are read from the same resolved local archive path in one capture step. When Vortex reports a stale metadata filename but its linked download points to a differently named local archive, MMT now exports the actual local filename with that same file's size.
- The Mod Matching catalog now accepts one paired archive metadata record and derives `Archive filename` and `Archive file size` from it in the same insertion function. They remain two separate selectable/indexed matching IDs, but cannot take their values from different archive records.
- Applied paired archive metadata to Vortex installed downloads, unlinked downloads, Collection/profile manifests, MO2 download-folder lookups and Vortex-to-MO2 mapping snapshots. If an actual local archive cannot be resolved, MMT does not invent a size or pair an unrelated file's size with the metadata filename.

## Previous changes in v0.142
- Collections JSON now records the exact archive file size in bytes when enabled.
- Added `Archive file size` as a Mod Matching field; new default rows are Nexus File ID AND Nexus Mod ID OR Archive file name AND Archive file size OR Name AND Version.
- Added `Calculate Archive file size` to Profile Transfer and Collections, enabled by default.
- Archive sizes are read from filesystem metadata; they are not content hashes and are used as a fast matching filter.


- Added **Archive file Hash** as a selectable Mod Matching ID in both Profile Transfer and Collections. It compares exact Wabbajack-compatible xxHash64 values, so archive content can be matched even when the archive filename differs. Target-side MO2 and Vortex downloads are hashed on demand when this matching field is selected.
- Added **Calculate Archive file Hash** under **Mod metadata → Archive filename and format** in Profile Transfer and Collections. It is unchecked by default; when enabled, locally available source archives are streamed through xxHash64 and saved as Base64 in the profile/Collection JSON metadata (`archive.hash`). Existing saved hashes are preserved when calculation is disabled.
- Uses bounded streaming reads for large ZIP/7z/RAR archive files, without loading an entire archive into memory.
- Added localized labels for English, German, Arabic, Spanish, French and Portuguese, with registered UI placeholders in the remaining language catalogs.

- Corrected metadata-only Wabbajack exports so the generic MMT profile list reflects real MO2 `modlist.txt` membership and activation state instead of treating archive records as enabled profile mods. Archive/download records remain a separate data layer, and the source profile's MO2 priority is preserved independently.
- Malformed or path-only Wabbajack `HashRelativePath` arrays remain unresolved until the physical archive and its content can be verified; filename-prefix guessing is not used as a substitute for a hash.
- Added a post-export information/warning dialog when embedded MO2 `meta.ini` files contain no FOMOD Plus selections, or when some detected entries cannot be parsed. The JSON export still completes successfully.
- Added **Transfer Deactivated Mods** to Profile Transfer and Collections under **Profile settings and rules**, immediately above **Dependencies**. It is unchecked by default; when enabled, deactivated source-profile members are included while keeping their disabled state. Optional Collection recommendations are not mistaken for deactivated source-profile mods.
- Added English strings only for the new checkbox and FOMOD export notices. Other language catalogs are intentionally left unchanged.

## Previous changes in v0.139

- Extended metadata-only Wabbajack export with MO2 profile inline data: active/disabled plugins, plugin order, and active/disabled mod entries are read from embedded `plugins.txt`, `loadorder.txt`, and `modlist.txt` files. Inline members are read by `SourceDataID` and verified against their declared size and xxHash64 before parsing.
- Reused MMT's existing FOMOD Plus parser to read `[Plugins] FOMOD Plus\fomod` from the per-mod `mods/<mod>/meta.ini` payload that Wabbajack embeds as an `InlineFile`. When exactly matched to an archive, the parsed selections are attached to the normal Profile Data `fomod` field and native Collection choices. Ambiguous/unmatched metadata is preserved only in the Wabbajack extension; absent data remains unknown. Wabbajack does not embed MO2's global `fomod.db`, so that database is not available in a metadata-only export.
- Kept the archive filename in the normal `archive.fileName` field and the original full Wabbajack name in `extensions.wabbajack.originalArchiveName`. The analysis still downloads no mod archives and never starts the Wabbajack installer.

## Previous changes in v0.138

- Added metadata-only Wabbajack analysis from either a selected online gallery list or a local `.wabbajack` file. The online action downloads only the original list file (reusing a verified cached copy when available), reads the embedded `modlist` description, and exports a normal MMT Profile Data JSON file. It never starts the Wabbajack CLI and never downloads referenced mod archives.
- Captures every Wabbajack archive record, including archive name, size, xxHash64, download-state type, source IDs/URLs, versions, author/name metadata and all linked install directives. Official game-file archives are retained in the Wabbajack extension but excluded from the regular installable mod list.
- Preserves full sanitized archive `Meta` content and additional ModList header fields (including other games and image references) in `extensions.wabbajack`, while redacting credential fields and machine-local paths.
- Adds the metadata-only analysis/export action to the Wabbajack UI and writes the result in the same integrity-checked `mvtb-json` envelope used by Collection Profile Data exports.

## Previous changes in v0.137

- Replaced the incorrect one-shot download of `authored-files.wabbajack.org` URLs with Wabbajack's native CDN protocol. The Toolkit now retrieves the gzip-compressed `definition.json.gz`, validates its declared size/hash and part map, downloads `/parts/{index}` with up to four concurrent requests, verifies every part's xxHash64, assembles each part at its declared offset, and verifies the final file against the gallery's Wabbajack xxHash64 and byte-size metadata.
- Added Wabbajack's legacy Bunny CDN host remaps (`wabbajack.b-cdn.net`, mirror, patches and test files) and the official retry behavior: up to six attempts per definition/part request with exponential delays. A missing definition (HTTP 404) is not retried; transient CDN failures and bad part hashes are retried independently.
- Added offline regression tests for definition/part retrieval, legacy host remapping, transient 503/429 responses, corrupt-part retries, permanent 404 responses, invalid part offsets, output cleanup and full-file verification.

## Previous changes in v0.136

- Improved original `.wabbajack` downloads with bounded retries for transient CDN errors and incomplete/incorrect responses. Short error bodies such as a 989-byte HTML/XML response are detected, described in the log (content type and sanitized preview), and never mistaken for a valid list. The expected byte size and Wabbajack xxHash64 must still match before the destination is replaced.
- Removed automatic network catalogue loading when opening the Wabbajack tab. The tab now displays the last cached snapshot locally; an explicit **Refresh catalogue** click is required to fetch all repositories and global catalogue overlays.
- Added **Refresh selected pack**, which fetches only the repository JSON that contains the chosen modlist, updates only that list in the UI/cache, and leaves all other cached entries untouched. The full refresh remains available separately.
- Added stable translation placeholders for the new refresh and catalogue-empty-state messages in all non-English language catalogs.

## Latest changes in v0.135

- Fixed original Wabbajack-list downloads when the upstream URL contains filenames with spaces, apostrophes or Unicode characters. URL path/query components are safely percent-encoded before the request; existing percent escapes and signed query delimiters are preserved. Gallery JSON fetches use the same URL normalization.

## Previous changes in v0.134

- Added English catalogue entries for all Wabbajack UI, status, local-file, profile-selection, download and import messages. The 141 Wabbajack keys now have stable `UITEXT` placeholders in every non-English locale.
- Added a localized progress label for loading individual Wabbajack repositories. Wabbajack UI strings no longer rely on untranslated key names or the previous deferred-localization exception.
- Preserved the existing translated values for explicitly exempt, fully translated keys while regenerating the UI placeholder worklist.
- Prepared an English-only placeholder matrix. Other locale translations remain pending and are represented by their reserved placeholders.

## Previous changes in v0.133

- Fixed the Wabbajack gallery crash when an auxiliary catalogue entry was already known. Ordered identity keys are now compared member-by-member against the known-identity set, avoiding the tuple/set `&` TypeError.
- Made the upstream Wabbajack JSON reader tolerate trailing commas before `}` or `]`, while keeping normal JSON validation strict and preserving commas inside strings. A malformed optional catalogue can no longer prevent the remaining gallery sources from loading solely because of trailing commas.
- Added regression coverage for repeated/unique auxiliary catalogue identities and JSON files containing trailing commas or otherwise invalid syntax.

## Previous changes in v0.132

- Expanded the Wabbajack gallery with the public search index, allowed tags and legacy-tag mappings, modlist health reports (`passed`, `failed`, `updating`, `mirrored`), and the disabled, unlisted, utility and CI catalogues. Search now covers the added metadata and includes game, status and tag filters. Optional catalogues fail independently, so a missing report does not blank the gallery.
- Added direct import of a local `.wabbajack` file. The Toolkit validates the archive and reads its embedded `modlist` metadata without extracting the archive; an adjacent `.meta.json` can supplement or override metadata. The game domain can be entered manually when it is absent.
- Made Wabbajack profile selection conservative: exact profile metadata or an MO2 `otherprofiles.txt` hint can identify a primary profile. When multiple candidates remain ambiguous, the user selects the source profile; active mod counts are only a recommendation and no longer silently decide the transfer.
- Added verified download and export of the original `.wabbajack` file. Downloads are checked against the list's Wabbajack xxHash64 and byte-size metadata; existing cached files are revalidated before reuse.
- Added a direct install-and-transfer workflow. MMT installs the list itself into a separate temporary MO2 instance, then reuses its existing transfer path for the selected MO2 or Vortex target. The Wabbajack program is not needed: MMT unpacks the archives (7z and RAR with 7-Zip), applies the patches of the list, builds BSA archives, and checks every archive and every installed file from an archive against the hash in the list. The original list and Wabbajack mod-download cache are kept; the temporary instance is removed only after a successful transfer. Texture conversion, BA2 building, Morrowind BSA files and old patch formats are not built in; MMT names such steps before anything is downloaded and uses an installed Wabbajack for these lists. MMT detects it by itself, finds the matching `<version>/cli/wabbajack-cli.exe` and runs only that program, never the GUI or the batch file. MMT downloads direct links and files from Wabbajack's own server itself. Nexus Mods allows automated downloads only for Premium accounts, so MMT does not download these files itself. It copies matching archives from your MO2, Vortex and Windows download folders (checked by hash) and lists the rest with their pages. **Analyze and export metadata JSON** also works out the FOMOD choices of the mods whose archives are available locally and stores them in the JSON. The import tab uses them: matching mods get the choices, and with the archive file installer missing mods and other variants are installed with them. The JSON contains no mod files, so changes the author of the list made to files and mods without a download are only transferred by the Wabbajack import itself.

Before the installation MMT checks the profiles: which mods use FOMOD, where their choices come from, and whether Mod Matching and FOMOD Version Matching find the mod in the target. The profile selection shows the numbers per profile, the preflight list the result for every mod: **No FOMOD**, **FOMOD Plus** (choices saved in the list), **Wabbajack FOMOD** (worked out from the file assignments of the list), **Wabbajack FOMOD and Plus** (both give the same choices), **Different FOMOD settings installed** (the target has the mod with other choices; a second variant is installed), **FOMOD not known** (uses FOMOD, but the choices are not certain) and, if an archive is not there yet, **Checked after download**. Only what the profile still needs is installed. The Wabbajack tab offers the same options as the Collections import: MO2 profile, Vortex profile or native Vortex Collection as target, data selection, mod files, backup and Mod Matching. Each tab remembers its own values. As in Profile Transfer, MMT itself installs every mod: it copies the finished mod files, writes the profile, the Nexus IDs and the FOMOD data, puts the archive files into the download folder of MO2 or Vortex and links them with their mods. MO2 and Vortex are not opened for this. In Vortex you then choose the profile and run **Deploy Mods**. FOMOD Plus stores nothing for mods without FOMOD, so MMT looks into the archive to find out; for archives that are not downloaded yet it reads the public file list of Nexus Mods (only game, mod and file numbers are sent). A Wabbajack list rarely has FOMOD Plus data, but it names the archive member behind every installed file. As soon as the archive is there, MMT uses these assignments and the `ModuleConfig.xml` to work out the missing choices, keeps them for this list, and adds them to the transferred mods. If more than one choice fits and they do not all install the same files, the data stays missing; MMT does not guess. An installed mod replaces the mod of the list only if it has no FOMOD, has the same FOMOD choices, or holds exactly the same files; otherwise a second variant is installed (a native Vortex Collection still keeps the installed mod). **Check again** repeats the check and **Continue** stays disabled until every listed file is there. **Download with Wabbajack** asks MO2 or Vortex for its mod folder and opens Wabbajack with a list of only the mods that manager still needs. Wabbajack installs into its own folder `MMT Wabbajack Downloads` beside that mod folder; **Check again** recognizes the finished installation and **Continue** transfers it. The manager's own folders are never given to Wabbajack, because it deletes unknown files where it installs and marks other archives in its download folder as removed. Wabbajack itself only knows the game folder of Steam, GOG or Epic. It never writes there, but some lists need original game files; MMT copies these (checked by hash) from the game folder set in MO2 or Vortex into Wabbajack's download folder, writes that game folder into installed settings files that name one, and shows its version and any file that does not match. **Download with MO2** (target MO2) writes a build file for the plugin [MO2 Collection Installer](https://www.nexusmods.com/site/mods/2350) with the mods that have no FOMOD or whose choices are known. If the mod files are not transferred, the temporary instance is kept.
- Added FOMOD selection reconstruction for ordinary MO2 installations. It prefers exact per-mod FOMOD Plus data and existing MMT metadata. The MO2-wide `fomod.db` is treated only as a version-unbound hint and is checked against the exact original archive before it can be trusted. The fast pass compares installed target paths and uncompressed file sizes; ambiguous matches are checked byte-for-byte. Unsupported/conditional groups remain unknown rather than being guessed.
- Wabbajack's downloaded mod archives remain in its configured Wabbajack download cache. If the mod files are transferred, MMT also copies the archives of the installed mods into the download folder of the target manager and links them.
- Added regression tests for FOMOD Plus formats, the two-stage reconstruction, Wabbajack hash verification and gallery metadata.
- Wabbajack integration strings remain English in this release; translation work is intentionally deferred.

## Previous changes in v0.130

- Profile Transfer and Collections now run a second configured Mod Matching pass after native Archive file Installer jobs have finished and the target manager state has been re-read.
- The first-pass target mapping is retained and merged with targets from successfully completed archive installations. Failed, cancelled, missing or unresolved installs are not added to the metadata target list.
- The second pass evaluates the user's configured Mod Matching rows against a per-source candidate scope. This prevents a previously FOMOD-mismatched variant from making the newly installed variant falsely ambiguous.
- FOMOD Version Matching is performed only before installation in Phase 2; it is explicitly disabled during the post-install pass. Native FOMOD selections are preserved when Phase 4 applies the remaining metadata.
- MO2's native queue result is treated as an eligible-target boundary only; the reported installed folder must still pass the configured Mod Matching rows before metadata is applied.

## Previous changes in v0.129

- Enabled **FOMOD Archive file Installer Mode** for Vortex profile archive installs in both Profile Transfer and Collections > Import to Vortex Profile. The native Vortex Collection destination remains on Vortex’s own collection installer.
- Vortex archive jobs now register a preserved copy of each selected archive through Vortex's native Downloads manager, then invoke its public `start-install-download` event with the selected target `profileId`.
- When the source FOMOD selection is complete, saved choices are validated against the queued archive's `fomod/ModuleConfig.xml` and translated to Vortex's native `{ type: "fomod", options: [...] }` selection format. MO2 plugin names are resolved to the target archive's exact plugin indices; Vortex-origin choices are revalidated rather than blindly trusting saved indices.
- Vortex runs the native FOMOD installer unattended only when all saved choices map uniquely and satisfy the required group cardinality. Missing, partial, ambiguous or mismatched choices fall back to Vortex's normal interactive FOMOD dialog instead of guessing.
- The completed Vortex install callback is still verified against the actual installed mod record. The queue is tied to the newly created target profile, and the post-install pass preserves the FOMOD selections generated by Vortex.
- The FOMOD archive option is now enabled for both MO2 and Vortex Direct DB destinations in Profile Transfer and Collections > Import, provided the main Archive file Installer and FOMOD metadata selection are enabled.

## Previous changes in v0.128

- Fixed Reliquary post-download and post-install verification: the selected catalog ID and the hash-identified Skyrim version label must both match. A matching catalog ID can no longer hide a different installed build.
- Applied the same strict read-back verification after direct Reliquary switches, automatic download-and-promote operations, and promotion of an already downloaded build. A target that cannot be identified is not reported as successfully installed.
- Unified SSEVSS file comparison progress phases so each phase uses one translation key throughout the operation.
- Added the missing target-version validation message in all 20 language catalogs and completed the remaining active translations for Vortex Engine Injector, Reliquary action messages, import notice labels and the Skyrim version source labels.
- Kept official patch/tool names and established acronyms unchanged as intentional proper names; the localization audit now distinguishes these from untranslated explanatory UI text.
- Made tests that assert German worker messages configure a stable German catalog and restore the previous localization state after each test.
- Added regression tests for Reliquary catalog-ID/label disagreement and missing post-identification labels.

## Previous changes in v0.127

- **Transfer the mod files themselves** and **Archive file Installer** are now mutually exclusive in Profile Transfer. Selecting one turns the other off; both can remain disabled for metadata/profile-only transfers.
- Auto Root Injector is nested directly below **Transfer the mod files themselves** and is available only when direct mod-file transfer is enabled.
- Added a shared Archive file Installer / FOMOD Archive file Installer Mode explanation translated in all 20 language catalogs.
- Collections > Import > Mod files now uses the same mutually exclusive direct-file and archive-install choices. Vortex Profile imports can run the native Vortex archive queue, wait for the real installer result, then re-read the installed mods before applying remaining metadata.
- Added regression tests for the mutually exclusive choices, checkbox placement, language coverage and localization worklist reservation.

## Previous changes in v0.125

- Cleaned the project root: localization QA worklists now live under `localization/worklists/`, while generated translation audits and internal reports are stored under `reports/`.
- Added a deterministic, allowlisted source-package builder and SHA-256 sidecar. Generated reports and temporary build files are excluded from release ZIPs.
- Updated the Windows build to support Python 3.12 and 3.13 (64-bit), and aligned the GitHub build/release workflows with the current project layout.

## Previous changes in v0.123

- Added default-enabled **FOMOD Version Matching** to Profile Transfer and Collection Import. It runs after ordinary Mod Matching for every candidate, including a single candidate, and distinguishes match, mismatch and unknown legacy data.
- FOMOD normalization is comparison-only. Original persisted choice records and transferred mod files are not rewritten.
- Added a Bridge-owned MO2 Python plugin that hands archive installs to MO2's native installation pipeline and manages a multi-archive queue.
- MO2 download-archive discovery is parallelized during read-only preflight. Native MO2 archive installs are deliberately serialized because MO2's installation manager handles one active archive installation at a time.
- Automatic FOMOD choice replay is limited to static XML installers whose saved selection can be validated safely. Scripted and conditional installers remain with MO2's native selection wizard.
- Archive file Installer is available for MO2 targets only in this version. FOMOD Version Matching remains available for Vortex data as well.

## Previous changes in v0.119

- Vortex game-category cleanup fingerprints now track stable file/link identity rather than mutable size, modification-time and permission metadata. This prevents a harmless metadata touch on a deployment target from invalidating a reviewed cleanup preview.
- Replaced files are still detected through their device/file IDs (and creation time when available); each manifest-owned target is revalidated again immediately before it is unlinked. Files that no longer resolve to their staged source remain preserved.

## Previous changes in v0.118

- Vortex-directed imports now validate real download archive files before creating or updating Vortex download records.
- If an archive exists in the source or destination download folder, the Toolkit calculates its actual MD5 and byte size and writes them to the Vortex download record and its nested file metadata. Existing stale or missing values are repaired from the file itself.
- Vortex-to-Vortex transfers resolve the source Vortex download folder separately from the destination folder; they no longer copy a `finished` state without verifying the actual archive.
- The shared archive-integrity reconciliation covers MO2 → Vortex, Vortex → Vortex, Collection package → Vortex profile, Profile Data → Vortex profile, and both native Vortex Collection import paths when **Import mod files** is selected.
- Collection `.mods.zip` sidecars contain installed mod folders, not the original Nexus/download archives. Collection membership remains portable even when those original archive bytes are not part of the package.
- When neither the destination nor the source contains an archive file, the Toolkit creates a destination-local Vortex download placeholder in `queued` state using the available mod, version, Nexus and archive-filename metadata. It is never marked `finished` and receives no invented MD5 or byte size.
- Existing Vortex download rows whose archive files are missing, mismatched or unverifiable are reported in the archive mapping report and are not silently reused. The old row is preserved; the mod is linked to a new verified row or queued placeholder as appropriate.
- If source archive bytes are present, they must be copied/reused and hashed successfully before a new `finished` row is registered. A copy/verification failure is reported instead of being disguised as a missing-file placeholder.
- The report and mapping CSV expose queued placeholder counts, invalid existing download-row counts, the old archive ID, placeholder reason/state and the resolution applied.

## Previous changes in v0.116

- Skyrim full-build installation now uses a five-phase progress plan that mirrors Profile Transfer.
- The right side of the progress display shows the current phase, for example `2/5`, and appends the real byte counter when one is available.
- The overall bar advances through separate segments for downloaded-build verification, file comparison, original-file backup, changed-file copy and final installation verification.
- Empty phases do not invent byte totals; the phase number remains visible while no measurable byte progress exists.

- Updated **Manage Skyrim Version** to use the same progress display as Profile Transfer.
- The current phase/status appears on the left, while the actual processed/total byte counter appears separately on the right.
- The bar shows the real percentage for file hashing, reference-file checks, working-copy creation, source-file restoration, verification, backups and changed-file copying.
- Operations without a measurable total (such as hpatchz builds without native progress output) show the phase without inventing a percentage.
- Completion and failure states remain visible in the shared progress display.

- The game-folder protection inventory was expanded against official game-file manifests, including version-specific Skyrim SE Bink DLLs, missing Skyrim LE / Skyrim VR vanilla files, and Fallout: New Vegas runtime files.
- Only explicit known vanilla files are protected. The rules do not use blanket `*.ini`, `*.dll`, `Data/*.bsa`, or `Data/Strings/*` patterns.
- First-run user files, logs, caches, crash dumps, and SKSE / mod preloader files are not protected automatically. Skyrim VR's `Skyrim.ini` is a deliberate exception because that exact file is shipped in the official VR depot; user-profile files under `Documents\My Games` are outside the selected game folder.
- Existing user-customized protection lists are upgraded additively; custom entries are preserved.

## What it can do

### 1. Profile Transfer — MO2 ↔ Vortex

Move selected profile data in either direction between an existing MO2 instance and a Vortex instance. The Toolkit reads the selected source profile and builds a target profile using the data that the source manager actually contains.

Depending on the selected data categories and the capabilities of the source and target game extension, transfers can include:

- Mod names, original archive names, versions, Nexus identifiers, source URLs, categories and mod types.
- FOMOD installer choices and other installation metadata when the source has recorded them.
- Profile membership, enabled/disabled state and mod-specific metadata.
- MO2 priority and separator information, plus Vortex before/after rules and native relationship metadata such as requires, recommends, provides and incompatibilities.
- Plugin activation and load order. Explicitly disabled source plugins are not intentionally promoted to enabled plugins during profile transfer.
- Game-specific plugin-order adapters: Morrowind uses its profile-aware INI/File-Time model, classic Bethesda titles use the original `plugins.txt` / `loadorder.txt` family, and newer explicit-marker formats remain separate. See [the adapter reference](docs/FILETIME_PLUGIN_ORDER_ADAPTER.md) and [the Bethesda compatibility matrix](docs/BETHESDA_PLUGIN_ORDER_MATRIX.md).
- Profile-specific game INI files, plugin-order files and saves when available and selected.
- Vortex download associations and manager-specific identifiers where they can be reliably resolved.

**Configurable Mod Matching** supports ordered matching rows: fields inside one row are combined as AND conditions; rows are tried as ordered OR alternatives. Matching can use names, versions, archive filenames and identifiers available in the source/target metadata. Ambiguous matches are reported rather than silently guessed.

MO2 instances are discovered from their configuration and executable layout. Vortex user-data instances can be selected independently, including numbered or custom instances. Vortex must be closed for operations that need exclusive access to its local database.

### 2. Collections — export, package and import

The Collections workflow can export profile/collection information from MO2 or Vortex and import it into supported targets:

- An MO2 profile.
- A new Vortex profile.
- A native Vortex Collection where the selected source/package contains the information needed to create one.

Supported inputs include Vortex `collection.json` (standalone or inside ZIP/7z) and current Toolkit Profile Data JSON. Legacy Toolkit `.mvtb` exports are not accepted as external Collections-import inputs. New Toolkit exports use only Profile Data JSON. It is a Toolkit interchange envelope; it is **not** a native MO2 profile file or a raw Vortex `collection.json`.

Collection packages can preserve mod membership, required/recommended membership, collection phases, mod rules, Vortex relationships, profile status and selected profile data. The importer validates package members and integrity metadata before applying them.

Installed mod contents are optional. When selected, they are stored in one separate `.mods.zip` sidecar instead of being embedded in the readable Profile Data JSON file. The sidecar has a file inventory and integrity metadata. 7-Zip is used where available for multithreaded archive work; a Python ZIP fallback is available. The sidecar must accompany the Profile Data JSON file or be selected separately during import.

### 3. Backup & Restore

Create manager-state backups for MO2 or Vortex using `.mvtbackup` files. The main backup contains the management information needed to restore the saved manager state, including selected profiles, configuration, metadata and related records.

Large file payloads are kept separate from the main backup:

- **Installed mod files** can be included in an optional additional `*_mod-files.zip` archive.
- **Download archives** have a separate option and can be included independently of installed mod files.
- During restore, the main backup can be restored without restoring either large payload category. The sidecar is checked and only the selected payload categories are restored.

Automatic rollback backups created before Profile Transfer or Collections Import are manager-state backups; they are not intended to duplicate tens of gigabytes of installed mods or downloads. The restore path accepts the current main `.mvtbackup` manifest version only; older main backup versions are rejected. Optional sidecar payload versions have their own format checks.

### 4. Cleanup & maintenance

The cleanup workflow provides a preview before destructive operations. Depending on manager and selected game, it can plan removal of:

- Mods that are not installed/used by the relevant profiles.
- Mods disabled in every profile.
- All installed mod records and their mod data for the selected game.
- Download archives that are not associated with installed mods.
- A selected game category and its manager records/data.
- Selected game-folder files according to the Toolkit's protection rules.

MO2 and Vortex cleanup paths are manager-specific. Vortex deployment/staging and shared downloads require special handling; uncertain or protected data is retained rather than guessed. The game-folder cleaner uses an explicit protection file, so review the preview carefully before applying any cleanup.

### 5. Skyrim Special Edition Version Manager

A separate tool for supported **Skyrim Special Edition** installations. It can identify the installed executable version and detectable storefront, show compatible version sources, verify locally stored patch/build files, download supported sources, and apply supported patches/builds with progress and rollback protection.

- **Steam full builds:** uses the external Reliquary tool for catalog identification, download and verification before promoting the selected build.
- **Steam and GOG patches:** supports compatible Skyrim SE Version Swapper Suite (SSEVSS) source-to-target patches when an exact matching patch is available. Steam and GOG patch files are not interchangeable.
- **Manual patch files:** local ZIP/7z/RAR packages can be selected and validated. Unknown or mismatched patches are not automatically executed.
- **Custom HTTPS source:** supported for download-only workflows; HTTP sources are rejected.

The current version manager is for Skyrim Special Edition only. Skyrim Legendary Edition and Skyrim VR are not covered by this version-changing workflow. Epic and Xbox/Microsoft Store installations may be detected, but a verified automatic patch source is not currently integrated for them. GOG coverage is limited to the exact source/target pairs available in SSEVSS; the documented supported source builds include 1.6.659, 1.6.1170 and 1.6.1179.

## Application overview page

The application opens on an Information / Overview page. It briefly explains MMT, summarizes every workflow page, lists the explicit game-identity mappings, and explains storefront and official-DLC support boundaries. The page uses reserved localization placeholders for all explanatory copy; see [the overview-page notes](docs/INFORMATION_OVERVIEW_PAGE.md).

## Supported mod managers and game mappings

| Area | Support |
|---|---|
| Mod Organizer 2 | Source/target profile reading and writing for detected instances and supported game configurations. |
| Vortex | Source/target profiles, Collections, manager state and downloads/staging metadata for detected instances. |
| Other mod managers | Not currently supported as direct source or target managers. |

The current cross-manager game-identity table includes explicit mappings for the following game families:

- **The Elder Scrolls:** Skyrim Legendary Edition, Skyrim Special Edition, Skyrim VR, Oblivion, Morrowind and The Elder Scrolls Online.
- **Fallout:** Fallout 3, Fallout 4, Fallout 4 VR and Fallout: New Vegas.
- **Other mapped games:** Starfield, Cyberpunk 2077, Enderal (including Special Edition), Dragon Age: Origins, Darkest Dungeon, Dark Souls, Divinity: Original Sin 2, Kerbal Space Program, Kingdom Come: Deliverance, Mount & Blade II: Bannerlord, No Man's Sky, Stardew Valley, The Witcher 3: Wild Hunt and Valheim.

This is a list of explicit game-identity mappings, **not a promise that every manager feature is equally supported for every game**. A game must also be detected by the installed manager/game extension, and source/target metadata must be available. Plugin activation, load order, saves, game INIs and Skyrim-specific patching are game-dependent. Skyrim Anniversary Edition is treated as Skyrim Special Edition content/runtime context, not as a separate game identity.

## Formats and external tools

| Format/tool | Purpose |
|---|---|
| `.json` | Toolkit Profile Data JSON interchange envelope, identified by its container marker; this is the only format used for new exports. |
| `.mvtb` | Internal verified Profile Transfer/temporary Bridge container. It is not accepted as an external Collections-import file; new Collections exports use `.json`. |
| `.mods.zip` | Optional installed-mod payload for Collection packages. |
| `.mvtbackup` | Main manager-state backup. |
| `*_mod-files.zip` | Optional backup sidecar for installed mod files and/or download archives. |
| 7-Zip | Optional faster archive creation/extraction; built-in ZIP support is used as a fallback. |
| `plyvel-next` | Optional legacy Vortex LevelDB access, on supported Python versions. |
| Reliquary / `hpatchz` | External tools used by the Skyrim SE version workflow; retain their own licenses. |

## Requirements and limitations

- Windows 10/11 is the supported desktop platform.
- Python 3.10 or later is required for source execution; Python 3.12 is recommended and used by the Windows build workflow.
- Optional direct legacy Vortex LevelDB access requires a compatible `plyvel-next` installation (the package extra is enabled by `.[direct-vortex]`). Current file-backed Vortex databases are handled through Vortex's own CLI where supported.
- MO2 and Vortex should be fully closed before any operation that writes to manager state or accesses a database exclusively.
- The Toolkit reads only data that is present and accessible in the selected manager/profile. It cannot recreate missing mod files, unknown Nexus IDs, saves or metadata.
- Not every mod-manager-specific setting has an equivalent in the other manager; unsupported fields are preserved in interchange metadata where possible or reported as not transferable.
- The automated test suite does not replace a real Windows test against the user's installed MO2/Vortex instances, game files, 7-Zip, Steam/GOG authentication or Nexus account.

## Nexus Mods integration and policy status

Portable bundle packages use Schema 2 as the sole canonical data model for normalized archive identities, profile-scoped install/FOMOD variants, separate mod/plugin ordering and portable rules. Persisted packages contain one nested `interchangeSchema` graph; manager-facing arrays are temporary import/export adapter projections. Schema 1 packages are not supported. See [docs/INTERCHANGE_SCHEMA_V2.md](docs/INTERCHANGE_SCHEMA_V2.md) for the data model and adapter boundary.

MMT has no field for a personal Nexus API key and sends none. The former `MVTB_NEXUS_API_KEY` environment variable and the key-backed file/dependency lookups stay removed.

The selected profile/Collection dependency enrichment still uses the keyless Nexus GraphQL v2 endpoint for mod-page requirements and, where requested, exact mod-file identity metadata. This still counts as Nexus API use. Nexus' public-application registration requirements should therefore be confirmed with Nexus Mods before presenting a generally distributed build as approved. See [the detailed policy review](docs/POLICY_COMPLIANCE.md) and its [German version](docs/POLICY_COMPLIANCE.de.md).

The Skyrim SE Version Manager does **not** request or parse Nexus Files pages, internal widgets, or perform a Nexus HEAD probe. Its SSEVSS file-ID lookup is offline: it reads the bundled `src/mo2_vortex_bridge/data/ssevss-file-id-map.json` plus the user's persistent local `ssevss-file-id-map.json`. A mapping can be entered once by the user after manually selecting the exact patch on the official Nexus Files page; the ID is saved locally and reused on later runs. With no mapping available, the Toolkit opens the official Files page in the normal browser and asks the user to select the matching file. A cached ID opens the official file-specific Manual Download page in the browser; it does not fetch the download payload itself.

The Toolkit does not host a mod catalogue, mirror large Nexus data sets, or intentionally bypass download entitlements. Mod-file transfer, Collection sidecars, and optional backup payloads are intended for local transfer and personal backup between mod managers used on the same PC. The application does not upload those payloads to Nexus or another third-party server. This notice does not grant permission to redistribute mods: users remain responsible for each author's license and permissions. Do not publicly share `.mods.zip` or backup payloads containing third-party mods unless the relevant rights holders allow it.

## Build from source

Requirements: Windows 10/11, Git, and Python 3.12 (64-bit recommended).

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

See [BUILDING.md](BUILDING.md) for build details and the Windows release workflow.

## License, attribution and modified versions

Mod Manager Toolkit is licensed under **GNU GPL-3.0-or-later**, with the additional attribution and modified-version terms in [NOTICE.md](NOTICE.md). You may use, build, share, modify and redistribute the project under those terms.

Anyone distributing a modified version must clearly identify it as modified/unofficial, name the modifier, state the modification/release date, and preserve a working link to the original repository:

**Original project:** https://github.com/Mr-X88/Mod-Manager-Toolkit

See [FORKING.md](FORKING.md). Third-party software, dependencies and external tools retain their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Disclaimer

Mod Manager Toolkit is an independent community project. It is not affiliated with, endorsed by, or an official product of Nexus Mods, Mod Organizer 2, Vortex, Bethesda, Steam, GOG or the authors of external tools. Product names and trademarks belong to their respective owners.
