# Wabbajack Directive Compatibility and Evidence Boundaries

## Scope

The metadata export reads the original `.wabbajack` ZIP metadata only. It does not fetch referenced mod archives or treat planned file destinations as proof that a target manager has deployed those files.

This review uses the current upstream Wabbajack DTO definitions as the compatibility reference:

- [`Directive`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directive.cs)
- [`FromArchive`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directives/FromArchive.cs)
- [`PatchedFromArchive`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directives/PatchedFromArchive.cs)
- [`TransformedTexture`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directives/TransformedTexture.cs)
- [`MergedPatch`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directives/MergedPatch.cs)
- [`CreateBSA`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directives/CreateBSA.cs)
- [`InlineFile`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directives/InlineFile.cs)
- [`RemappedInlineFile`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directives/RemappedInlineFile.cs)
- [`PropertyFile`](https://github.com/wabbajack-tools/wabbajack/blob/main/Wabbajack.DTOs/ModList/Directives/PropertyFile.cs)

## Built-in installation

The Wabbajack import installs a list with MMT's own code (`wabbajack_installer.py`, `wabbajack_formats.py`, `wabbajack_fetch.py`):

| Directive | Built in |
|---|---|
| `FromArchive` (whole archive, member, member of a nested archive, BSA or general BA2) | yes |
| `PatchedFromArchive`, `MergedPatch` with Octodiff patches | yes |
| `InlineFile`, `PropertyFile`, `RemappedInlineFile` | yes |
| `CreateBSA` for BSA versions 103, 104 and 105 | yes; Skyrim SE files are stored unpacked instead of LZ4-packed |
| `CreateBSA` for BA2 and Morrowind, textures out of a BA2, `TransformedTexture`, BSDiff patches, unknown types | no; an installed Wabbajack is used, otherwise MMT stops before the downloads and names the steps |

Archives are found by size and xxHash64. Every file from an archive and every merged plugin is hashed after the installation, inline files before they are written; one difference stops the import and removes the temporary installation. Unsafe target paths stop it before anything is written.

## Archive identity and source linking

`FromArchive` and `PatchedFromArchive` carry `ArchiveHashPath`. Current `TransformedTexture` inherits `FromArchive`, so it carries the same archive source identity and must be resolved through the exact archive hash index as well. A missing, malformed, non-canonical or non-unique hash remains unresolved; a destination path alone is not enough to identify a source archive.

## File destination evidence

The Wabbajack directive base type exposes a destination `To` path. The current MMT planned-overlap inventory recognises the known output types `FromArchive`, `PatchedFromArchive`, `TransformedTexture`, `InlineFile`, `RemappedInlineFile`, `PropertyFile`, `CreateBSA` and `MergedPatch` when their `To` path is inside `mods/<profile-folder>/...`.

For this narrow purpose, the destination path is output evidence even when Wabbajack marks a directive non-deterministic: the content may be transformed or generated, but the directive still declares its planned destination. This evidence only produces candidate diagnostics; it never creates active Vortex ordering rules before a post-install staging scan.

If a future or currently unknown directive type has a destination inside a known `mods/<folder>/...` path, that folder's inventory is treated as incomplete. MMT skips overlap candidates involving that folder and records the unknown type. It does not silently infer file precedence from a partial inventory.

## Remapped inline payloads

`RemappedInlineFile` inherits `InlineFile`, but current upstream marks it `IsDeterministic = false` because Wabbajack rewrites its contents during installation. MMT therefore does not consume its raw ZIP payload as final profile state (`plugins.txt`, `loadorder.txt`, `modlist.txt`) or as a per-mod FOMOD Plus `meta.ini` record. The raw directive is still preserved in the analysis metadata, and the target receives an explicit `non_deterministic_remapped_inline_file` diagnostic.

Ordinary `InlineFile` profile and `meta.ini` payloads continue to require all of the existing checks: unique exact `SourceDataID`, matching ZIP member casing, declared size, bounded payload length, canonical xxHash64 Base64 and matching content hash.

## Unknown and unsupported data

Unknown directive data is preserved in the portable Wabbajack extension after sanitization. If an unknown directive has a target within a known profile mod folder, that folder cannot be used as complete file-overlap evidence. If it has no safe target, no archive association is guessed. Unknown types do not become active rules.

## Validation boundary

The automated regression fixtures exercise current DTO-shaped `TransformedTexture`, `MergedPatch`, `PropertyFile`, unknown future output types and `RemappedInlineFile` cases. They are synthetic archive fixtures, not a substitute for downloading and checking original `.wabbajack` containers from multiple Wabbajack releases. A raw original `.wabbajack` test fixture was not available in the inspected Library, and the CDN files were not retrieved in this runtime. Real-list format-version coverage, GUI selection and live Wabbajack/MO2/Vortex validation remain open under `GAP-010`.


## Sample-derived replay audit (Revision 040)

The supplied `T3.zip` archive was re-inspected. It contains a Vortex Collection JSON and `A Dragonborn's Fate_Profile_Data.json`; the latter is an already transformed MMT Profile Data export (schema 1.0.0), not the original `.wabbajack` ZIP. It cannot be treated as an authentic raw-container fixture or imported as a current Schema 2 MMT package.

A compact, explicitly labelled replay fixture is generated from the source export's retained Wabbajack extension. It preserves the 122 archive rows, per-archive `installDirectives`, the four non-archive directives selected for the replay and the six exact embedded MO2 profile text payloads. Each of those six payloads is checked against its declared byte length and Wabbajack xxHash64. The raw ModList container, original list-file hash, mod archive payloads and raw per-mod `meta.ini` InlineFile payloads are not reconstructed. The test therefore exercises the current parser/exporter pipeline against a sample-derived replay, not the original Wabbajack container format or installer.

The sample shows 115 non-game archive source records, seven game-file archive records and 114 Extended-profile members. The selected Extended snapshot has 110 active and four deactivated non-separator members, 17 separator rows, 40 active plugin entries and 50 plugin-order entries. The shorter `A Dragonborn's Fate` snapshot has 26 active and four deactivated non-separator members, 17 separator rows, four plugin entries and 14 plugin-order entries. Both snapshots remain preserved; the current generic profile projection requires explicit selection when both are available.

The legacy export contains two path-only `ArchiveHashPath` records for Simple Dual Sheath whose single array item is not a canonical Base64 xxHash64 value. The archive-specific nested `installDirectives` retain the corresponding full archive hash and unique archive index 102. The replay uses those archive-bound records; it never fills the missing hash by guessing from the target path or mod name. The old summary's `exact=15230, unresolved=0` therefore does not account for the two malformed duplicates in the legacy global directive projection. This legacy inconsistency is retained as an audit finding, not silently normalized into a stronger claim.

The replayed export produces a Schema 2 package with 115 archive-source records plus 114 separate profile-member records, linked through explicit references. It reports 15,230 exact archive-bound directives, preserves all 122 archive rows, projects the explicitly selected Extended snapshot and keeps the seven Cleaned ESMs game-file archive references separate from downloadable mod-archive references. No archive is downloaded. The sample reports 131 verified `meta.ini` records but zero FOMOD Plus selections; the compact fixture does not contain those raw `meta.ini` bytes, so it does not test FOMOD Plus extraction. Absence of saved FOMOD Plus data is not evidence that the underlying mods had no FOMOD installer.

The executable regression is `tests/test_wabbajack_sample_replay.py`, using `tests/fixtures/wabbajack/dragonborns_fate_v0147_replay.json.gz`. It exercises both available profile selections, cancellation/no-output when selection is missing, archive/profile record separation, activation state, plugin order, archive-source associations, game-file-only links, hash integrity and analysis-only/no-download flags. `GAP-010` remains partial until an authentic original `.wabbajack` ZIP fixture from multiple list versions and live Wabbajack/MO2/Vortex validation are available.
