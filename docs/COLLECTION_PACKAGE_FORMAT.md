# Profile Data JSON interchange format

## Profile Data JSON export

New exports from the Collections category are written only as UTF-8 Profile Data JSON files (`.json`). The file contains the same integrity-checked MVTB JSON envelope previously available under both `.mvtb` and `.json` names, identified by `containerFormat: "mvtb-json"`. It is a readable Toolkit interchange file, not a native MO2 profile file or a native Vortex `collection.json`.

The export screen no longer offers a format selector because the former Collection package and Profile Data JSON choices carried the same data and schema. Every new export uses the Profile Data JSON extension.

Legacy Toolkit `.mvtb` exports, including older ZIP-based `.mvtb` files, are not accepted as external Collections-import inputs. The `.mvtb` container remains an internal verified Profile Transfer/temporary Bridge format. The Collections importer accepts current Profile Data JSON and supported native Vortex collection inputs.

The optional installed-mod payload remains a separate `<name>.mods.zip` file. Keep it beside the Profile Data JSON file for automatic discovery; if it is stored elsewhere, select it manually in the Import page.

### Profile Transfer data carried into the interchange manifest

The manifest is built from the same source readers and selection model as Profile Transfer. Depending on the source manager and selected fields, it can preserve:

- **Mod identity and metadata:** display name, original archive filename, version, Nexus identifiers when genuinely available, source/website information, category, mod type, and FOMOD/install-option data.
- **Profile membership and status:** active profile members, enabled/disabled state when selected, source profile identity where safely available, MO2 pane priority/separators, and plugin load order.
- **Rules and relationships:** MO2/Vortex ordering metadata, native Vortex `requires`, `recommends`, `provides`, and `incompatible` relationships, Collection required/recommended membership, phases, and native Collection mod rules where available.
- **Plugin and dependency context:** plugin file names, parsed plugin master relationships, preserved dependency metadata, and the optional FOMOD archive verification results.
- **Profile-owned data:** profile saves, profile game INIs, and plugin-order files/snapshots supported by the source manager. These items are embedded as integrity-checked members when the source reader can find them and their respective selection is enabled.
- **Manager-specific round-trip metadata:** Vortex mod attributes/download metadata and profile data; MO2 source-folder names, archive metadata, profile priority snapshots and profile files. Machine-local Vortex mod keys are not written to Profile Transfer and Profile Data JSON manifests.

The export does not invent missing Nexus identifiers or reconstruct files/settings that are absent from the source manager. The manifest's `transferSelection` extension records the selected categories so later import applies the same deliberate choices.

### Optional installed-mod archive destination

When **Include installed mod files** is enabled, the Bridge creates one combined `.mods.zip` sidecar for all selected mods; it does not create one ZIP per mod. The archive keeps portable `mods/<mod-folder>/<relative-file>` entries and a `collection-mod-files.json` inventory. The metadata manifest stores the sidecar's filename, size, SHA-256, engine and aggregate file counts, but not an absolute machine-specific path. The full file inventory is stored inside the sidecar's `collection-mod-files.json`. Keep the `.mods.zip` beside the Profile Data `.json` file for automatic discovery. If it is stored in another folder, select it manually in the Import page.

The preferred archive engine is 7-Zip. When a compatible 7-Zip executable is found and the source directory can be represented safely with the portable `mods/...` paths, the Bridge creates the same standard ZIP using multithreaded Deflate level 1. Its worker count is bounded by the available CPU cores and an available-memory budget; the Bridge does not load the complete mod payload into RAM or create an intermediate copy of the mod folders. If 7-Zip is unavailable, the source layout cannot be represented safely, or 7-Zip fails before the archive is accepted, the Bridge falls back to Python's built-in `zipfile` writer. A user cancellation is not treated as an engine failure and never starts the fallback operation.

Both engines produce one ZIP sidecar. The finished sidecar always receives a package-level SHA-256 digest, which is verified on import. The Python ZIP fallback also stores a SHA-256 digest for every file. For 7-Zip-created entries, the inventory records the ZIP CRC-32 value instead; the ZIP reader checks each entry's CRC while it is extracted. The importer supports older sidecars that contain per-file SHA-256 entries. The sidecar's archive engine, compression worker count and entry-checksum method are recorded in the package metadata for diagnosis.

## Vortex-native collection input

The Collection import page accepts:

- A standalone Vortex `collection.json`.
- A ZIP archive containing exactly one `collection.json`.
- A Vortex 7z archive containing exactly one `collection.json` (requires 7-Zip).

The native adapter retains the original Vortex collection metadata, including `info`, `mods`, `modRules`, optional flags, phases, source references, and other fields. Required and optional collection members are converted into the Bridge's internal manifest. Native mod-to-mod rules are mapped to installed target Vortex mods when their source and destination can be identified unambiguously; the resulting Vortex rules are checked after the database write. If a target mod is not installed or a reference is ambiguous, the original rule remains preserved in the collection metadata and the import log reports that it could not be applied to an installed mod record.

## Profile Management

Creating a new Vortex profile requires Profile Management. Collection -> Vortex Profile now uses the same explicit-consent flow as Profile Transfer: the Bridge asks before enabling the persisted Vortex `profilesVisible` setting and verifies it before continuing. Creating a native Vortex Collection and attaching it to an already-existing profile does not require that setting.

## MO2 profile to Collection and back

An MO2 profile can be exported as Profile Data JSON. The file contains both
the portable MVTB profile representation and Vortex-native `ICollection`
metadata (`info`, `mods`, `modRules`). Each native member always has the
required name, version, optional, domainName, and source fields. If Nexus mod
and file IDs are both valid, the source can be `nexus`; otherwise the member is
represented as a `browse` source when an external URL is available, or a
`manual` source with instructions when no URL exists. Missing IDs are not
invented and do not prevent saving the Collection.

The saved Profile Data file can be imported in two ways:

- **Vortex Profile:** uses the normal verified Profile Transfer writer. If the
  target already contains an unambiguous matching mod/download, it is reused.
  Otherwise, the actual MO2 mod folder must be present in the optional
  `<name>.mods.zip` sidecar to create a new local Vortex mod record without
  Nexus IDs. If neither a matching target nor file payload exists, the profile
  can still be created but that mod is reported as skipped; the Bridge does not
  invent an archive or install an empty mod folder.
- **Vortex Collection:** creates a native Vortex Collection on the selected
  existing profile and attaches it disabled. If a member already exists in
  the target Vortex `persistent.mods` catalog, its rule links to the real local
  mod key even when it has no Nexus ID or download record. If it is not installed
  but a verified `.mods.zip` sidecar contains its extracted mod folder, the
  folder is staged under `bundled/<generated-name>` and its `collection.json`
  member uses Vortex's native `bundle` source. Otherwise the member remains a
  portable `browse`, `manual`, or Nexus source for later installation.

The two outcomes are intentionally different: a native Collection can describe
a mod that is not installed yet, while a new profile can only contain an
installed mod after its files are available or a matching installed target
exists.

## Vortex profile to Profile Data JSON

An enabled mod in an existing Vortex profile remains part of the exported
Collection even when its original archive/download database entry is missing
(for example, a manual install, imported mod, removed download archive, or a
migrated profile). The Bridge uses the installed Vortex mod record as the
source of metadata. A complete numeric Nexus mod/file ID pair is represented
as a Nexus source; an available HTTP(S) homepage is represented as a `browse`
source; otherwise the member is represented as `manual` with a download hint.
The Bridge never invents Nexus IDs, exports a local Vortex mod key, or treats
a local Vortex mod key as an archive filename. Source-side keys may be read
transiently to locate the installed record and translate native relationship
pointers into neutral manifest references, but they are removed before the
package is written and are not Mod Matching criteria. Destination Vortex IDs
are resolved from the target instance using the configured portable Mod
Matching rows; newly created entries receive a Vortex-compatible key derived
from their archive filename. If the profile points to a mod key for which no
Vortex mod record exists at all, export stops with a separate diagnostic
because there is not enough source metadata to describe that entry reliably.

## Wabbajack metadata-only analysis

The Wabbajack gallery and local `.wabbajack` file picker also offer **Analyze and export metadata JSON**. For an online entry, the Toolkit downloads only the original `.wabbajack` container (or reuses a byte-size/xxHash64-verified cached copy). For a local entry, it reads the selected file in place. It then reads the embedded `modlist` or `modlist.json` member from the ZIP and writes the result in the same integrity-checked `mvtb-json` Profile Data JSON envelope used by Collection exports. The Wabbajack CLI is not started and no referenced mod archive is downloaded.

Each ordinary installable `Archives` entry is represented as a `wabbajack-archive-<index>` source record with its archive filename, exact size, Wabbajack xxHash64, version/name/author metadata, Nexus mod/file IDs only for a `NexusDownloader` state, download-state type and normalized download reference. Other downloader types retain their raw metadata and provider identity without being mislabelled as Nexus IDs. Profile membership is represented separately by `wabbajack-profile-member-<index>` records; the profile list references those members, and each member links to zero, one or several archive source records through its Wabbajack archive references. This separation is intentional: an archive source is not proof that it is installed in the selected profile, one profile folder can refer to multiple sources, and game-file archives must not be turned into downloadable mod sources. The matching `Directives` are linked by the archive hash and retained in the per-mod Wabbajack extension. The global `extensions.wabbajack` block also carries all original archive records and all installation directives, including game-file archives which are intentionally not exposed as installable Collection mods. The ModList header is retained in `metadata.sourceFields`, including additional/future fields, other game variants and image/readme/community references.

Archive references are resolved only when the hash is a canonical Base64 encoding of exactly eight bytes (Wabbajack's 64-bit xxHash value) and occurs exactly once in the `Archives` index. Missing `ArchiveHashPath` values on `FromArchive`, `PatchedFromArchive` or `TransformedTexture`, malformed hashes, absent index entries and duplicate index hashes remain explicit unresolved/ambiguous diagnostics; no archive is guessed from filename, path or list position. The embedded ModList selector also requires one unambiguous preferred `modlist` / `modlist.json` ZIP member. Duplicate preferred entries are rejected by both local inspection and metadata export rather than relying on ZIP library last-entry behavior.

The original `Archive.Meta` INI text is retained in sanitized form alongside the parsed `[General]` metadata. Credential-like values and absolute user-local paths are redacted; URL query parameters whose names clearly denote credentials/signatures are omitted, while ordinary download query parameters are retained. The complete download-state object is preserved with the same credential redaction. `extensions.wabbajack.analysisOnly` is `true` and `modArchivesDownloaded` is `false`, so downstream tools can distinguish this description-only export from a performed installation.

The analyzer also reads only the small Wabbajack `InlineFile` members needed for profile state: `profiles/<profile>/plugins.txt`, `loadorder.txt`, and `modlist.txt`. Each member is addressed by its exact `SourceDataID` ZIP entry and checked against the directive's mandatory declared size and canonical Wabbajack xxHash64 before it is parsed. Case-insensitive collisions, duplicate ZIP members, a case-mismatched member name, missing/invalid size or hash, size/hash mismatch, and payload read errors are retained as diagnostics; no physical ZIP size is invented when the directive omits `Size`. A failed embedded member remains unknown, while other independent inline records may still be processed. The profile stores `activePlugins`, `disabledPlugins`, `pluginOrder`, activation/order confidence, the MO2 `pluginsTxt` payload, and active/disabled mod entries. Missing inline files remain `unknown`; no plugin activation or load order is inferred from archive names.

FOMOD Plus is captured where the source MO2 profile already contains its per-mod metadata. Wabbajack's MO2 compiler has an `IncludeModIniData` compilation step that turns each `mods/<mod>/meta.ini` into an embedded `InlineFile`; if that INI contains `[Plugins] FOMOD Plus\fomod`, the analyzer feeds the saved payload into MMT's existing `fomod_plus_meta_record()` parser and attaches the reconstructed selections to the matching manifest mod. This means Wabbajack can preserve FOMOD Plus data that was present in MO2 when the list was compiled. Standard Wabbajack `ModList` data has no independent FOMOD-selection field. Wabbajack embeds per-mod `meta.ini` files via `IncludeModIniData`, but its MO2 compiler does not use this mechanism for the MO2-wide `fomod.db` (a `.db` file rather than a per-mod `.ini`). If the embedded `meta.ini` does not contain FOMOD Plus metadata, the export leaves FOMOD selections unknown rather than inventing them. It does not download the archive or inspect its `fomod/ModuleConfig.xml`; that would require archive bytes.

### Wabbajack embedded MO2 profile snapshot selection

All verified embedded MO2 profile snapshots are retained in `extensions.wabbajack.profiles`. If a list contains exactly one verified profile snapshot, that snapshot is used as the generic MMT Profile Data profile. If multiple snapshots are present, metadata-only export requires an explicit source-snapshot selection; it does not automatically select the snapshot with the largest mod or plugin count. The selected name is recorded in `extensions.wabbajack.selectedProfileSnapshotName`, while all unselected snapshots remain preserved in the Wabbajack extension. Cancelling the selection writes no Profile Data export. The generic portable profile is therefore a deliberate projection of one chosen snapshot, not an automatic merge of the available source profiles.
