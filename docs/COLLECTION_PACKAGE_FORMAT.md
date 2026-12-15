# Collection package formats (0.6.213)

## Bridge `.mvtb` exports

New exports from the Collection category are UTF-8 JSON documents, even though the extension remains `.mvtb`. Open them in a text editor to inspect the manifest, mod identities, profile membership, Vortex collection metadata, phases, and dependency rules. Text payloads embedded in the container are stored as UTF-8 text. Binary payloads are Base64-encoded. The `integrity` object contains SHA-256 hashes for the manifest and every embedded file.

The optional mod-file payload remains a separate `<name>.mods.zip` file. This keeps large installed mod folders out of the readable metadata document.

Older ZIP-based `.mvtb` files remain readable and importable. When an existing package is modified by the Bridge, its current container encoding is preserved.

## Profile Data JSON export

The Collections export screen offers two output labels:

- **Collection package (`.mvtb`)** — the standard Bridge package, with the normalized profile manifest and Vortex-native Collection metadata where available.
- **Profile Data JSON (`.json`)** — the same integrity-checked MVTB JSON envelope saved with a `.json` extension. This is a readable Bridge interchange file, not a native MO2 profile file or a native Vortex `collection.json`. The importer identifies it by its `containerFormat: "mvtb-json"` marker rather than by extension, so it remains distinguishable from a native Vortex Collection JSON file.

Both options preserve the same data chosen in the Profile Transfer-style selection controls and can be imported into any of the three supported targets: an MO2 profile, a new Vortex profile, or a native Vortex Collection. The format selector changes the intended package label/extension, not the content schema or available import targets.

### Profile Transfer data carried into the interchange manifest

The manifest is built from the same source readers and selection model as Profile Transfer. Depending on the source manager and selected fields, it can preserve:

- **Mod identity and metadata:** display name, original archive filename, version, Nexus identifiers when genuinely available, source/website information, category, mod type, and FOMOD/install-option data.
- **Profile membership and status:** active profile members, enabled/disabled state when selected, source profile identity where safely available, MO2 pane priority/separators, and plugin load order.
- **Rules and relationships:** MO2/Vortex ordering metadata, native Vortex `requires`, `recommends`, `provides`, and `incompatible` relationships, Collection required/recommended membership, phases, and native Collection mod rules where available.
- **Plugin and dependency context:** plugin file names, parsed plugin master relationships, preserved dependency metadata, and the optional FOMOD archive verification results.
- **Profile-owned data:** selected LOOT `userlist.yaml`, profile saves, profile game INIs, and plugin-order files/snapshots supported by the source manager. These items are embedded as integrity-checked members when the source reader can find them and their respective selection is enabled.
- **Manager-specific round-trip metadata:** Vortex mod attributes/download metadata, local Vortex mod keys and profile data needed to map back to installed entries; MO2 source-folder names, archive metadata, profile priority snapshots and profile files.

The export does not invent missing Nexus identifiers or reconstruct files/settings that are absent from the source manager. The manifest's `transferSelection` extension records the selected categories so later import applies the same deliberate choices.

### Optional installed-mod archive destination

When **Include installed mod files** is enabled, the Bridge creates one combined `.mods.zip` sidecar for all selected mods; it does not create one ZIP per mod. The archive keeps portable `mods/<mod-folder>/<relative-file>` entries and a `collection-mod-files.json` inventory. The metadata manifest stores the sidecar's filename, size, SHA-256, engine and aggregate file counts, but not an absolute machine-specific path. The full file inventory is stored inside the sidecar's `collection-mod-files.json`. Keep the `.mods.zip` beside the `.mvtb` or Profile Data `.json` file for automatic discovery. If it is stored in another folder, select it manually in the Import page.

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

An MO2 profile can be saved as a Collection package. The package contains both
the portable MVTB profile representation and Vortex-native `ICollection`
metadata (`info`, `mods`, `modRules`). Each native member always has the
required name, version, optional, domainName, and source fields. If Nexus mod
and file IDs are both valid, the source can be `nexus`; otherwise the member is
represented as a `browse` source when an external URL is available, or a
`manual` source with instructions when no URL exists. Missing IDs are not
invented and do not prevent saving the Collection.

The saved package can be imported in two ways:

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

## Vortex profile to Collection

An enabled mod in an existing Vortex profile remains part of the exported
Collection even when its original archive/download database entry is missing
(for example, a manual install, imported mod, removed download archive, or a
migrated profile). The Bridge uses the installed Vortex mod record as the
source of metadata. A complete numeric Nexus mod/file ID pair is represented
as a Nexus source; an available HTTP(S) homepage is represented as a `browse`
source; otherwise the member is represented as `manual` with a download hint.
The Bridge never invents Nexus IDs or treats a local Vortex mod key as an
archive filename. If the profile points to a mod key for which no Vortex mod
record exists at all, export stops with a separate diagnostic because there is
not enough source metadata to describe that entry reliably.
