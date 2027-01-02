# Changelog

Changes of Mod Manager Toolkit, newest version first.

## v0.200

- **New packages:** every release now has four files. **Source** is the program for people who have Python, without tests and build files. **Single-File** is the same program in one `.pyw` file, without the folders `src` and `languages`; all program files are in it as readable text and are not unpacked. **Developer** is the project with tests and build files. **Standalone** is one `.exe` file that needs no Python. `build.py` makes all four; `build.cmd` and `build.ps1` start it from the Command Prompt and from PowerShell. They replace `build_windows.ps1` and `tools/build_release_packages.py`.
- **Fewer files:** `FORKING.md` and `THIRD_PARTY_NOTICES.md` are now sections of `NOTICE.md`, and `CONTRIBUTING.md` is a section of `BUILDING.md`. `UPSTREAM_REPOSITORY_URL.txt` is gone; the link is in `README.md` and `NOTICE.md`. `LICENSE` is now `LICENSE.txt`, so that Windows opens it with a double-click. Besides the program, the Source package now contains only `README.md`, `CHANGELOG.md`, `LICENSE.txt` and the list `gamefolder_protection.txt`; the notices are at the end of `LICENSE.txt`. The technical documents are on GitHub and no longer in the Developer package.
- **Vortex to MO2:** a higher requirement level is no longer placed above the lower ones. This happened when a before/after rule of Vortex overruled the only requirement of a mod: its separator, for example `Ebene 4`, was then at the top of the list, even above `Vortex Requires - Mods ohne requires`. All rules are still kept.
- The README has commands to copy that download the project into the Downloads folder and build it, and a revised title picture.
- **Fewer false virus alarms:** the `.exe` is not compressed with UPX, its start program is compiled during the release instead of taken ready-made from PyInstaller, it names its product and version, needs no administrator rights, installs nothing and leaves out the parts of Python that MMT does not use. The Source package contains no `.exe`, no scripts for the Command Prompt or PowerShell and no archive inside the archive, which are common reasons for an automatic quarantine.
- The Standalone App keeps logs, backups and exports beside the `.exe`, or in `%LOCALAPPDATA%\Mod Manager Toolkit` if that folder is write-protected. Each `.exe` tests itself before it is published.
- MMT has its own program icon, and the README shows the program in pictures.
- **Native Vortex Collection from an MO2 profile:** the mods now get before/after rules. MO2 has no such rules, its order is the priority of the mods, and the import did not use it. MMT now compares the files of the installed mods and writes a rule for each file conflict, as Profile Transfer does. This also works with Collection files that were exported earlier. New exports also contain the file conflicts of the MO2 profile, so the rules are kept for mods that Vortex downloads later. Your own Vortex rules stay unchanged.
- New message type **User Notification** next to Info, Warning and Error. It is for messages that the user should know or act on after a run. MMT collects them during the run, puts equal messages together and shows them once at the end: in blue in the log window, in their own section of `summary.log` and, in the language of the program, in the completion window. For a Collection, MMT checks every mod for installed files, an archive file or download information and names only the mods that have none of them; order rules for mods outside the Collection are left out. The messages name the next steps (for example choose the profile and `Deploy Mods` in Vortex, or download archives), mods that are missing in the result, and useful facts such as inactive plugins. A run with only such messages counts as successful unless mods or their files are missing.
- A native Vortex Collection now shows the version of members that are not installed yet. The public author and uploader of each mod are kept when exporting and importing. MMT takes them only from local data, without a Nexus query or an API key. The version is shown as the source profile has it (`13`, not `13.0.0`). The uploader link in Vortex opens the right Nexus profile if a local mod or download knows the public ID of that uploader, and downloads are also recognized by their Nexus file ID.
- **Archive file Installer, Vortex – create native Collection:** MMT no longer asks at the end whether the selected profile is updated or a new one is created. The data goes to the profile that was selected for the import.
- **Script extenders and other Root mods, MO2 → Vortex:** an import with mod files into a native Collection copied MO2's `Root` folder to Vortex as it is, so SKSE64 could not start. MMT now always places these files beside the game's .exe. A folder that an earlier import left wrong is repaired by the next transfer or import, and the note to reinstall the mod is gone.
- Native Vortex Collection: an installed mod without a download page no longer shows "Install this mod manually; no external download source was supplied." under **Instructions**. Mods that are really missing keep the text.
- If two identical variants of a mod are installed, the import of a native Collection now keeps the variant it chose first. Before, the second check called the mod ambiguous and the Collection listed it as missing.
- If managers share a download folder and the same archive is there for several games (for example in `skyrimse` and `skyrimvr`), MMT takes the one of the wanted game. Before, it did not use the archive. Archives with a unique name are no longer read completely for the search, so the check is faster.
- Vortex now recognizes archives from other websites (LoversLab, GitHub, ...) in its downloads when an imported Collection needs them. Archives that the Archive file Installer finds in the Windows Downloads folder are also copied into the download folder of the game in Vortex or MO2; the originals stay where they are.
- The import of a Collection calculates the file hash of downloads that Vortex registered without one. Vortex leaves it empty if it is closed while it still reads a large archive, and could then not find that archive for the Collection.
- Vortex no longer stays at `Checking Dependencies` when an imported Collection contains mods whose archives are already in its download list. The entries of these mods lacked the game, so Vortex repeated its query endlessly.
- The Archive file Installer list now also links mods from other websites (for example LoversLab, GitHub or Patreon) if the page is entered for the mod in MO2 or Vortex.
- While this list is open, MMT recognizes finished downloads in the Windows Downloads folder by the name of the archive file and installs them from there. The files are only read. A download counts as finished when the file no longer changes and can be opened. This also works for mods without a Nexus file ID.
- Fixed the Vortex message "Collection validation mismatch": a Collection now contains the category names, not their IDs.
- Deleting a game category is about four times faster with many deployed files.
- **Archive file Installer, Vortex → MO2:** the installed mods are now entered in the mod list of the new MO2 profile, in the order of the Vortex rules and with their separators. Before, the profile stayed empty, and a Collection export of it failed with "No installed mod files were found".
- Script extenders such as SKSE64 are now placed correctly when the Archive file Installer installs them: in the `Root` folder for MO2 and beside the game's .exe for Vortex. A wrongly placed one in MO2 is repaired by the next transfer.
- The Collection import with mod files is much faster. Mods that are already installed with the same FOMOD choice are left out as before. The files of the other mods now come from their original archive in the download folder, compared by size and checksum, and the `.mods.zip` only gives what no archive has. Several archives are unpacked at the same time, and for Vortex the unpacked files are moved instead of copied, which also halves the free space that is needed.
- A Collection import links mods with archives that Vortex already has in its download folder. Before, it created a waiting download for each of them, even though the file was there. Importing the Collection again corrects these links.
- A native Vortex Collection is now always created like one that Vortex downloaded: it has its own archive in the download list and is not in the Workshop. Before, a Collection without missing mods was created as an own one in the Workshop. To edit it, choose **Edit (Workshop)** in Vortex.
- FOMOD choices are recognized correctly if the installer blocks an option only because a plugin is not active in the present profile, but the files of that option are installed. Before, an import could install such a mod a second time.
- The Collection import now also accepts the `.mods.zip` of an earlier export if it has the same mods as a Profile Data JSON that was exported without mod files. Otherwise it names the missing mods.
- The Collection export no longer pauses for a minute or more without progress before it packs many mod files. The progress now shows the running time.
- The window at the end of a transfer, import or export now also shows the complete `summary.log`.
- MO2 profiles now show the same mod counts as Vortex profiles (enabled, disabled, unknown, total) in Profile Transfer and **Collections > Export**. If no mod of the selected profile is enabled, the Collection export says so before it starts.
- The options of Delete & Clean now do what their names say, and each has a short description in the window:
  - **Uninstall mods … that are disabled in every profile** and **Uninstall all mods … and delete all profiles** keep the archive files and their links in MO2 and Vortex. The second option now deletes the profiles of MO2 as well.
  - After **Delete/Clear a game category** and **Uninstall all mods … and delete all profiles** the game stays in Vortex with an empty profile `Default`, as in MO2. You no longer have to add the game in Vortex again before the next transfer. An instance without any mods and profiles can be scanned without an error.
  - **Delete not installed mods** replaces two former options. MMT checks every MO2 and Vortex instance that uses the same download folder and deletes only archives whose mods are installed in none of them. Disabled mods count as installed. If it is unclear which archive a mod came from, the archive stays. The preview names the checked instances; an instance that MMT does not find can be added by its folder.
- **Archive file Installer** now installs the missing mods itself, in Profile Transfer and Collections. Before, MMT gave the archives to a plugin inside MO2 or Vortex, so the manager had to be started and closed again. The files are placed by the rules of the target manager (folder detection, removal of a `Data` folder, FOMOD priorities), and MO2 or Vortex shows the mods as installed.
  - With **FOMOD Archive file Installer Mode**, MMT uses the saved FOMOD choices. If a choice is missing or does not fit the archive, MMT shows the pages of the installer.
  - Archives are found in the downloads of the target and of the source. MMT does not download missing ones: it lists them, and a double-click opens the Nexus page or the other website that is entered for the mod.
  - Not installed, but reported with the reason: archives with a C# installer script, archives with several variants and no installer (MO2), and installers with a condition that cannot be checked. 7z and RAR archives need 7-Zip.
  - Nothing is overwritten. After a cancel or an error the newly installed mods are removed again. Vortex deploys the mods at the next deployment, as before.
  - The plugin that earlier versions placed in MO2 or Vortex is no longer used and can be deleted. MMT ends an unfinished job list of these versions.
- FOMOD Plus can now read the FOMOD choices that MMT saves in MO2. MMT wrote them without the quotation marks and the exact plugin name that MO2 needs. Mods which a transfer updates again are repaired.
- Plugins that are listed but not active in the source profile stay not active when a profile is transferred to Vortex. MMT activated them before.
- Transferred load order rules no longer contain an extra field that made Vortex check the mod conflicts without end and become very slow.
- **Archive file Installer** can now be selected for a native Vortex Collection as well (**Collections > Import**, with Direct Vortex database). Members whose archive is missing stay open in the Collection.
- Delete & Clean has the new option **Delete a game category and clean the game folder**. It deletes the game category of the selected MO2 or Vortex instance and then cleans the game folder that is set in this instance, by the rules of the protection list. The preview shows both parts.
- Delete & Clean shows the Vortex instance directly below the mod manager.
- When Delete & Clean removes the deployed files of Vortex, it restores the game files that a mod had replaced (`.vortex_backup`), like the purge of Vortex. Cleaning a game folder keeps such a file if the original is protected.
- A new Vortex staging folder gets the marker file that Vortex expects. Vortex no longer reports `Mod Staging Folder invalid` after a transfer into a deleted game category.
- MMT reads the current plugin lists of the Vortex profile in use. Vortex copies them into the profile only at its next start, so MMT could transfer an old plugin state after Vortex was closed.
- The plugins of a transferred profile stay enabled if this profile is the active one in Vortex. Vortex starts it with the plugin list in the folder of the game, so MMT now updates this list, too. A list that another Vortex instance or program used last is not changed; MMT then asks you to check the plugins.
- Older games (Skyrim, Enderal, Fallout 3, Fallout: New Vegas, Oblivion) get a `plugins.txt` that names only the active plugins, without `*`. MO2 and Vortex read the `*` as part of the file name, so transferred plugins were not active.
- Mods keep their Nexus category. If Vortex has no Nexus category list for the game yet, MMT adds the one that MO2 knows, without a Nexus query, and removes its own unused categories. MO2 gets its own category for a mod of which Vortex knows only the Nexus number.
- Before a Profile Transfer or an export under Collections (profile or Vortex Collection), MMT warns if plugins of the enabled mods are not active in the source profile. You can cancel or continue.
- The Archive file Installer knows the plugins of the transferred profile also for Vortex profiles, in Profile Transfer and in Collections. Mods whose FOMOD installer asks for other plugins are no longer left out.
- FOMOD choices that MMT saves in Vortex keep the exact names (also blanks at the end) and the group order of Vortex.
- The changes of all versions are now in this file instead of the README. `tests/run_all_tests.py` runs all tests and shows one result.
- Changing the language now also changes 13 texts that stayed English until the next start, for example the headings of the Overview page and **Data selection** and **Mod files** in Collections.
- Tests that only searched the program text for certain words are replaced by tests that open the real window and run the real steps of a transfer or import. Tests no longer use the internet.

## v0.152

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
- Pages which a FOMOD installer did not show no longer count in FOMOD Version Matching. FOMOD Plus saves their default options, Vortex saves them empty, so the same choice looked different and a second variant was created. MMT reads the ModuleConfig.xml for this only if the saved names differ, and writes such pages empty to Vortex.
- Writing FOMOD choices to Vortex reads every archive only once.
- Added explicit output records for groups proven to be hidden by FOMOD step/group visibility conditions. These records are marked `not_applicable_hidden`, are excluded from active-group completeness counts, and are not represented as an empty user selection.
- Tightened the Vortex saved-selection cross-check: a group omitted from one side is tolerated only when the other side proves that it is hidden and has no selected or deselected options. Missing visible groups remain mismatches.
- Preserved fail-closed behavior for unknown root module dependencies and invalid group-constraint searches; the legacy fallback is not allowed to turn either state into a guessed selection.
- Added focused regression coverage for flag case/text semantics, hidden group rows, Vortex empty hidden groups, visible-group omissions, hidden-group conflicts and unknown visibility.
- FOMOD choices that are missing or incomplete are now worked out in two named steps, in every transfer (MO2 or Vortex as source or target, Collections, Wabbajack). **File Assignment** comes first and works like the Wabbajack compiler: it finds the archive member behind every installed file, by size and CRC-32, and reads the choices from that; a missing file, or one that an option would have replaced, rules the option out. No combinations are tried. **Installation Simulation**, the previous method, follows when a choice is still open and starts with what File Assignment has proven. File Assignment first tries with the files of the mod alone; the plugins, enabled mods and game folder of the profile are read only if a choice is still open, and then every folder just once per run. Files with the size and CRC-32 of the installed file are not unpacked again. The archive check that comes before reads several archives at the same time: MMT starts with a number that fits processor, free memory and kind of drive and raises it (up to 32) only while that gets more work done. What the check has read is kept until the archive file changes, so conversion, file check and reconstruction do not open the archive list and `ModuleConfig.xml` again. The run log names the method for every mod and `summary.log` counts them. If several choices remain, MMT replays each of them with the overwrite order of MO2 and of Vortex. Only when all give the same files with the same content (size and CRC-32), the options that change nothing are left out: they are not activated, and the completion window and `summary.log` name them. FOMOD Version Matching does not count them as a difference. If the files would differ, the choice stays open; MMT does not guess. For MO2 the game folder of the instance, its overwrite folder and the masters the game loads itself now count when a page or option depends on other files. A simulation that ends at its search limit no longer reports a choice as certain.
- New **MMTools list** (`%APPDATA%\MO2VortexTransferBridge\MMTools list\mm_tools.txt`, one line per tool: `Nexus mod ID | name of the .exe | shown name | start from the mod folder`). After every transfer or import into an MO2 or Vortex profile, MMT compares the enabled mods of the target profile with the list. A listed mod that contains the .exe, also in a subfolder, is added as a tool. If a tool with the same .exe name exists, it is not added twice; only its path is corrected when it is not the start location of the list. Start arguments and all other tools stay as they are. Tools belong to all profiles: a Vortex path that works for the profile deployed so far is kept until the new file is deployed. The last value sets the start location: `false` is the place where the manager deploys the file, `true` (preset for Pandora Behaviour Engine) the folder of the mod. MO2 deploys virtually while a program runs. A `Root` program such as SKSE therefore gets its path in the game folder, where Root Builder puts it before the start; for any other program MO2 needs the path in the mod folder and starts it from the virtual `Data` folder itself. The completion window and `summary.log` name every added or corrected tool.
- A native Vortex Collection made by MMT can now fetch missing archives itself: **Vortex > Collections > the Collection > Resume** (Nexus login needed; without Premium Vortex asks for one click per file). Archives of a Wabbajack list that no transferred mod uses are optional there.
- The profile selection for Wabbajack lists shows the **Collection Modification Packs**: active mods that the author of the list made for it. MMT asks whether to include them, also if the list has only one profile. Without them, their downloads, plugins and entries in the mod order are left out.
- File names with special characters in 7z and RAR archives are read correctly (7-Zip is asked for UTF-8).
- FOMOD reconstruction diagnostics now separate the visible-group completion count from proven hidden groups. Reports use `Groups resolved: resolved / visible`, followed by `Hidden groups` and `All wizard groups`; hidden rows no longer inflate the resolved numerator.
- FOMOD archive identity diagnostics now include the decompressed `ModuleConfig.xml` byte count, the archive index's uncompressed size when available, and whether those two sizes agree. The SHA-256 continues to identify the exact raw archive member bytes.

## v0.146

- Removed remaining MMT-only backward-compatibility readers, migrations and aliases where the current schema has a defined replacement. Current Profile Data and Collection JSON fields are authoritative; legacy duplicate hash/identity fields are no longer used as fallback sources.
- Removed automatic discovery of obsolete root-level `state.json` / `vortex-state.json` files. Vortex live `state.v2` databases and full-state JSON backups remain supported; users can still explicitly choose a valid full-state backup.
- Removed dependency endpoint inference from old Bridge metadata that omitted `targetReferenceField`. The current reference schema must identify its target explicitly.
- Removed the older direct-game-root Skyrim patch backup layout. Current structured backup folders remain supported.
- Removed a filename-basename alias used only by older MMT Vortex archive records; archive lookups use the canonical archive filename and still reject ambiguous local matches.
- Removed legacy `.mvtb` files as external Collections-import inputs. The `.mvtb` container remains available internally for Profile Transfer and temporary Bridge operations.

## v0.145

- Wabbajack archive hashes are written to the canonical `archive.hash` field with `xxHash64` / Base64 metadata. Collections and Profile Transfer retrieve this value through the shared Mod Matching pipeline.
- Wabbajack `Archives[].Size` is stored as the exact archive byte count. Missing, negative, Boolean or malformed values remain unknown (`null`) instead of being fabricated as `0` bytes.
- Native Vortex ICollection metadata now prefers the canonical paired `archive.fileName` and `archive.sizeBytes` values over stale Vortex/Nexus fallback metadata. The metadata fallback is used only when the canonical archive size is absent.
- MO2 Profile Transfer now resolves archive filename lookups in nested download folders through one shared unique-basename resolver for both size and xxHash64. If more than one nested archive has the same basename, both fields remain unresolved rather than selecting different copies.

## v0.144

- Swapped the order of the two archive metadata calculation options in Profile Transfer and Collections: `Calculate Archive file size` now appears above `Calculate Archive file Hash`. Their defaults and calculation behavior are unchanged.
- Corrected archive metadata capture so the physical archive filename and exact byte size are read from the same resolved local archive path in one capture step. When Vortex reports a stale metadata filename but its linked download points to a differently named local archive, MMT now exports the actual local filename with that same file's size.
- The Mod Matching catalog now accepts one paired archive metadata record and derives `Archive filename` and `Archive file size` from it in the same insertion function. They remain two separate selectable/indexed matching IDs, but cannot take their values from different archive records.
- Applied paired archive metadata to Vortex installed downloads, unlinked downloads, Collection/profile manifests, MO2 download-folder lookups and Vortex-to-MO2 mapping snapshots. If an actual local archive cannot be resolved, MMT does not invent a size or pair an unrelated file's size with the metadata filename.

## v0.142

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

## v0.139

- Extended metadata-only Wabbajack export with MO2 profile inline data: active/disabled plugins, plugin order, and active/disabled mod entries are read from embedded `plugins.txt`, `loadorder.txt`, and `modlist.txt` files. Inline members are read by `SourceDataID` and verified against their declared size and xxHash64 before parsing.
- Reused MMT's existing FOMOD Plus parser to read `[Plugins] FOMOD Plus\fomod` from the per-mod `mods/<mod>/meta.ini` payload that Wabbajack embeds as an `InlineFile`. When exactly matched to an archive, the parsed selections are attached to the normal Profile Data `fomod` field and native Collection choices. Ambiguous/unmatched metadata is preserved only in the Wabbajack extension; absent data remains unknown. Wabbajack does not embed MO2's global `fomod.db`, so that database is not available in a metadata-only export.
- Kept the archive filename in the normal `archive.fileName` field and the original full Wabbajack name in `extensions.wabbajack.originalArchiveName`. The analysis still downloads no mod archives and never starts the Wabbajack installer.

## v0.138

- Added metadata-only Wabbajack analysis from either a selected online gallery list or a local `.wabbajack` file. The online action downloads only the original list file (reusing a verified cached copy when available), reads the embedded `modlist` description, and exports a normal MMT Profile Data JSON file. It never starts the Wabbajack CLI and never downloads referenced mod archives.
- Captures every Wabbajack archive record, including archive name, size, xxHash64, download-state type, source IDs/URLs, versions, author/name metadata and all linked install directives. Official game-file archives are retained in the Wabbajack extension but excluded from the regular installable mod list.
- Preserves full sanitized archive `Meta` content and additional ModList header fields (including other games and image references) in `extensions.wabbajack`, while redacting credential fields and machine-local paths.
- Adds the metadata-only analysis/export action to the Wabbajack UI and writes the result in the same integrity-checked `mvtb-json` envelope used by Collection Profile Data exports.

## v0.137

- Replaced the incorrect one-shot download of `authored-files.wabbajack.org` URLs with Wabbajack's native CDN protocol. The Toolkit now retrieves the gzip-compressed `definition.json.gz`, validates its declared size/hash and part map, downloads `/parts/{index}` with up to four concurrent requests, verifies every part's xxHash64, assembles each part at its declared offset, and verifies the final file against the gallery's Wabbajack xxHash64 and byte-size metadata.
- Added Wabbajack's legacy Bunny CDN host remaps (`wabbajack.b-cdn.net`, mirror, patches and test files) and the official retry behavior: up to six attempts per definition/part request with exponential delays. A missing definition (HTTP 404) is not retried; transient CDN failures and bad part hashes are retried independently.
- Added offline regression tests for definition/part retrieval, legacy host remapping, transient 503/429 responses, corrupt-part retries, permanent 404 responses, invalid part offsets, output cleanup and full-file verification.

## v0.136

- Improved original `.wabbajack` downloads with bounded retries for transient CDN errors and incomplete/incorrect responses. Short error bodies such as a 989-byte HTML/XML response are detected, described in the log (content type and sanitized preview), and never mistaken for a valid list. The expected byte size and Wabbajack xxHash64 must still match before the destination is replaced.
- Removed automatic network catalogue loading when opening the Wabbajack tab. The tab now displays the last cached snapshot locally; an explicit **Refresh catalogue** click is required to fetch all repositories and global catalogue overlays.
- Added **Refresh selected pack**, which fetches only the repository JSON that contains the chosen modlist, updates only that list in the UI/cache, and leaves all other cached entries untouched. The full refresh remains available separately.
- Added stable translation placeholders for the new refresh and catalogue-empty-state messages in all non-English language catalogs.

## v0.135

- Fixed original Wabbajack-list downloads when the upstream URL contains filenames with spaces, apostrophes or Unicode characters. URL path/query components are safely percent-encoded before the request; existing percent escapes and signed query delimiters are preserved. Gallery JSON fetches use the same URL normalization.

## v0.134

- Added English catalogue entries for all Wabbajack UI, status, local-file, profile-selection, download and import messages. The 141 Wabbajack keys now have stable `UITEXT` placeholders in every non-English locale.
- Added a localized progress label for loading individual Wabbajack repositories. Wabbajack UI strings no longer rely on untranslated key names or the previous deferred-localization exception.
- Preserved the existing translated values for explicitly exempt, fully translated keys while regenerating the UI placeholder worklist.
- Prepared an English-only placeholder matrix. Other locale translations remain pending and are represented by their reserved placeholders.

## v0.133

- Fixed the Wabbajack gallery crash when an auxiliary catalogue entry was already known. Ordered identity keys are now compared member-by-member against the known-identity set, avoiding the tuple/set `&` TypeError.
- Made the upstream Wabbajack JSON reader tolerate trailing commas before `}` or `]`, while keeping normal JSON validation strict and preserving commas inside strings. A malformed optional catalogue can no longer prevent the remaining gallery sources from loading solely because of trailing commas.
- Added regression coverage for repeated/unique auxiliary catalogue identities and JSON files containing trailing commas or otherwise invalid syntax.

## v0.132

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

## v0.130

- Profile Transfer and Collections now run a second configured Mod Matching pass after native Archive file Installer jobs have finished and the target manager state has been re-read.
- The first-pass target mapping is retained and merged with targets from successfully completed archive installations. Failed, cancelled, missing or unresolved installs are not added to the metadata target list.
- The second pass evaluates the user's configured Mod Matching rows against a per-source candidate scope. This prevents a previously FOMOD-mismatched variant from making the newly installed variant falsely ambiguous.
- FOMOD Version Matching is performed only before installation in Phase 2; it is explicitly disabled during the post-install pass. Native FOMOD selections are preserved when Phase 4 applies the remaining metadata.
- MO2's native queue result is treated as an eligible-target boundary only; the reported installed folder must still pass the configured Mod Matching rows before metadata is applied.

## v0.129

- Enabled **FOMOD Archive file Installer Mode** for Vortex profile archive installs in both Profile Transfer and Collections > Import to Vortex Profile. The native Vortex Collection destination remains on Vortex’s own collection installer.
- Vortex archive jobs now register a preserved copy of each selected archive through Vortex's native Downloads manager, then invoke its public `start-install-download` event with the selected target `profileId`.
- When the source FOMOD selection is complete, saved choices are validated against the queued archive's `fomod/ModuleConfig.xml` and translated to Vortex's native `{ type: "fomod", options: [...] }` selection format. MO2 plugin names are resolved to the target archive's exact plugin indices; Vortex-origin choices are revalidated rather than blindly trusting saved indices.
- Vortex runs the native FOMOD installer unattended only when all saved choices map uniquely and satisfy the required group cardinality. Missing, partial, ambiguous or mismatched choices fall back to Vortex's normal interactive FOMOD dialog instead of guessing.
- The completed Vortex install callback is still verified against the actual installed mod record. The queue is tied to the newly created target profile, and the post-install pass preserves the FOMOD selections generated by Vortex.
- The FOMOD archive option is now enabled for both MO2 and Vortex Direct DB destinations in Profile Transfer and Collections > Import, provided the main Archive file Installer and FOMOD metadata selection are enabled.

## v0.128

- Fixed Reliquary post-download and post-install verification: the selected catalog ID and the hash-identified Skyrim version label must both match. A matching catalog ID can no longer hide a different installed build.
- Applied the same strict read-back verification after direct Reliquary switches, automatic download-and-promote operations, and promotion of an already downloaded build. A target that cannot be identified is not reported as successfully installed.
- Unified SSEVSS file comparison progress phases so each phase uses one translation key throughout the operation.
- Added the missing target-version validation message in all 20 language catalogs and completed the remaining active translations for Vortex Engine Injector, Reliquary action messages, import notice labels and the Skyrim version source labels.
- Kept official patch/tool names and established acronyms unchanged as intentional proper names; the localization audit now distinguishes these from untranslated explanatory UI text.
- Made tests that assert German worker messages configure a stable German catalog and restore the previous localization state after each test.
- Added regression tests for Reliquary catalog-ID/label disagreement and missing post-identification labels.

## v0.127

- **Transfer the mod files themselves** and **Archive file Installer** are now mutually exclusive in Profile Transfer. Selecting one turns the other off; both can remain disabled for metadata/profile-only transfers.
- Auto Root Injector is nested directly below **Transfer the mod files themselves** and is available only when direct mod-file transfer is enabled.
- Added a shared Archive file Installer / FOMOD Archive file Installer Mode explanation translated in all 20 language catalogs.
- Collections > Import > Mod files now uses the same mutually exclusive direct-file and archive-install choices. Vortex Profile imports can run the native Vortex archive queue, wait for the real installer result, then re-read the installed mods before applying remaining metadata.
- Added regression tests for the mutually exclusive choices, checkbox placement, language coverage and localization worklist reservation.

## v0.125

- Cleaned the project root: localization QA worklists now live under `localization/worklists/`, while generated translation audits and internal reports are stored under `reports/`.
- Added a deterministic, allowlisted source-package builder and SHA-256 sidecar. Generated reports and temporary build files are excluded from release ZIPs.
- Updated the Windows build to support Python 3.12 and 3.13 (64-bit), and aligned the GitHub build/release workflows with the current project layout.

## v0.123

- Added default-enabled **FOMOD Version Matching** to Profile Transfer and Collection Import. It runs after ordinary Mod Matching for every candidate, including a single candidate, and distinguishes match, mismatch and unknown legacy data.
- FOMOD normalization is comparison-only. Original persisted choice records and transferred mod files are not rewritten.
- Added a Bridge-owned MO2 Python plugin that hands archive installs to MO2's native installation pipeline and manages a multi-archive queue.
- MO2 download-archive discovery is parallelized during read-only preflight. Native MO2 archive installs are deliberately serialized because MO2's installation manager handles one active archive installation at a time.
- Automatic FOMOD choice replay is limited to static XML installers whose saved selection can be validated safely. Scripted and conditional installers remain with MO2's native selection wizard.
- Archive file Installer is available for MO2 targets only in this version. FOMOD Version Matching remains available for Vortex data as well.

## v0.119

- Vortex game-category cleanup fingerprints now track stable file/link identity rather than mutable size, modification-time and permission metadata. This prevents a harmless metadata touch on a deployment target from invalidating a reviewed cleanup preview.
- Replaced files are still detected through their device/file IDs (and creation time when available); each manifest-owned target is revalidated again immediately before it is unlinked. Files that no longer resolve to their staged source remain preserved.

## v0.118

- Vortex-directed imports now validate real download archive files before creating or updating Vortex download records.
- If an archive exists in the source or destination download folder, the Toolkit calculates its actual MD5 and byte size and writes them to the Vortex download record and its nested file metadata. Existing stale or missing values are repaired from the file itself.
- Vortex-to-Vortex transfers resolve the source Vortex download folder separately from the destination folder; they no longer copy a `finished` state without verifying the actual archive.
- The shared archive-integrity reconciliation covers MO2 → Vortex, Vortex → Vortex, Collection package → Vortex profile, Profile Data → Vortex profile, and both native Vortex Collection import paths when **Import mod files** is selected.
- Collection `.mods.zip` sidecars contain installed mod folders, not the original Nexus/download archives. Collection membership remains portable even when those original archive bytes are not part of the package.
- When neither the destination nor the source contains an archive file, the Toolkit creates a destination-local Vortex download placeholder in `queued` state using the available mod, version, Nexus and archive-filename metadata. It is never marked `finished` and receives no invented MD5 or byte size.
- Existing Vortex download rows whose archive files are missing, mismatched or unverifiable are reported in the archive mapping report and are not silently reused. The old row is preserved; the mod is linked to a new verified row or queued placeholder as appropriate.
- If source archive bytes are present, they must be copied/reused and hashed successfully before a new `finished` row is registered. A copy/verification failure is reported instead of being disguised as a missing-file placeholder.
- The report and mapping CSV expose queued placeholder counts, invalid existing download-row counts, the old archive ID, placeholder reason/state and the resolution applied.

## v0.116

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
