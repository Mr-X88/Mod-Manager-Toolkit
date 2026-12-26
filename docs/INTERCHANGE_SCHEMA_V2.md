# MMT Portable Mod Interchange Schema 2

Schema 2 is the sole canonical data model for persisted `.mvtb` packages.
Every portable entity and normalized relationship table is stored inside the
`interchangeSchema` object. The package root retains only envelope/header
metadata such as `format`, `schemaVersion`, `package`, `game`, `source` and
namespaced `extensions`; it does not duplicate mod, profile or normalized
relationship tables.

The canonical graph contains `mods`, `profiles`, `archives`, `installVariants`,
`installations`, `relationships`, `plugins`, `profileRules`, `collections` and
`sourceMetadata`. Manager-specific readers and writers act as adapters around
this graph. During import, current manager adapters may receive a detached,
temporary top-level projection of these tables because some existing MO2 and
Vortex execution paths still use that shape internally. The projection is not
stored in the package and is never a second canonical source. When data is
written again, `create_bundle` rebuilds and validates the canonical Schema 2
graph from the adapter result.

Schema 1 packages are not supported. The importer validates package integrity
before rejecting a Schema 1 version; it does not convert or migrate Schema 1
records. Earlier transitional packages that already declare Schema 2 but put
`mods` and `profiles` at the package root are normalized to the canonical
Schema 2 graph at the import boundary. This is a Schema 2 layout normalization,
not Schema 1 compatibility.

## Identity model

- A `mods[]` entry describes one concrete downloadable mod file/version. For
  Nexus content, preserve the Nexus Mod ID and Nexus File ID together; do not
  collapse distinct file IDs into one version record.
- `archives[]` describes the physical archive identity associated with a mod
  record. The physical `fileName` is associated with `sizeBytes` and available
  hashes in the same archive record. Their inclusion is controlled by the
  existing **Mod metadata → Archive** checkboxes: the Archive parent must be
  enabled; `Calculate Archive file size` gates `sizeBytes`; and
  `Calculate Archive file Hash` gates `hash`/`sha256`. Neither physical value
  may be calculated, copied from Vortex metadata, or retained in the private
  matching snapshot when its own child checkbox is disabled. A filename by
  itself is a weak identity. When the enabled content hash is available it is
  preferred; otherwise an enabled exact byte size paired with the filename is
  the fallback identity. No FOMOD-specific option overrides these controls.
- A `installations[]` entry describes a mod's presence in one profile. It
  references `profileRef`, `modRef`, and (when known) `archiveRef`, and stores
  enablement, mod order, install phase and source membership data.
- `installVariants[]` describes installer outcomes. A variant links to the
  physical archive with `archiveRef` and carries separate proof for the FOMOD
  descriptor and the recorded choices: `moduleConfigSha256` is the SHA-256 of
  the exact bytes of one uniquely resolved `fomod/ModuleConfig.xml`;
  `optionsSignature` hashes the complete normalized choice set; and
  `optionSignatures[]` contains deterministic per-step/group choice digests.
  `archiveIdentityStrength` and `identityState` describe how strong the joined
  identity is. `moduleConfigIdentityState` records whether the descriptor hash
  was verified, absent, ambiguous, unverified or not checked. `bound` requires
  an archive reference with either a content hash or filename+size, a verified
  ModuleConfig digest, and an options signature. `partial` means an archive reference exists but one or more proof
  components are absent; `unbound` means no physical archive reference exists.
  Different ModuleConfig versions and different FOMOD choices therefore do
  not silently reuse the same install variant or become fictitious Nexus file
  versions. The actual choice record is also kept on the profile-scoped
  installation so separate profiles can retain different choices for the
  same mod.

## Independent order and relationship domains

- `installations[].modOrder` is the profile's mod order.
- `plugins[]` is plugin-file order and activation, keyed by profile. Each
  plugin can reference one or more owning `modRefs`.
- `relationships[]` holds per-mod relationships such as before/after/conflict
  and other portable source rules. Unresolved target descriptors remain in
  `targetReference`; `targetModRef` is set only when the target can be resolved
  to a package mod.
- `profileRules[]` contains profile-scoped settings such as load-order rules,
  conflict rules, INI tweaks and tools. These are not merged with mod-level
  relationships.
- `collections[]` preserves Collection membership and native `modRules`
  independently. Collection membership is not treated as a load-order rule.

## FOMOD provenance and certainty

FOMOD extraction is performed by manager adapters, before Schema 2 is built.
The schema projection itself never scans directories or opens archives.

The supported evidence flow is:

1. Prefer exact per-installation records (MO2 FOMOD Plus `meta.ini`, Vortex
   `installerChoices`, or an embedded Wabbajack FOMOD Plus record).
2. If exact metadata is missing or partial, attempt conservative reconstruction
   from the installed mod folder and the original archive's
   `fomod/ModuleConfig.xml`.
3. When the existing **Mod metadata → FOMOD → Verify original archive** check
   is selected (or archive reconstruction already needs the original archive),
   hash the exact `ModuleConfig.xml` bytes only after proving there is exactly
   one safe, non-ambiguous member. The separate physical archive hash and size
   remain controlled exclusively by the existing **Mod metadata → Archive**
   parent and its `Calculate Archive file Hash` / `Calculate Archive file size`
   child switches. The size child controls whether physical size is included;
   the hash child controls whether a new hash pass is requested, while an
   already known hash remains portable under the Archive parent. The
   ModuleConfig digest must never be substituted for an archive hash or archive
   size.
4. Retain the source/provenance and classify unresolved evidence as `partial`,
   `unknown` or `unverified`; do not turn absent fields into explicit empty
   selections.
5. Normalize for comparison only after extraction/reconstruction. Raw source
   records remain preserved for later transfers.

The comparison signature includes the verified ModuleConfig digest when
available, step/group identity, group type, selected options, explicitly
recorded deselected options and resulting files when both sides expose them.
The full options signature is independent of the ModuleConfig digest, while
per-group signatures make differences diagnosable. A matching verified digest
allows the saved-choice comparison to proceed; two different verified digests
are a definite FOMOD-version mismatch; a digest present on only one side makes
the comparison `unknown`, not a match or mismatch. An unverified digest is not
trusted. An omitted deselected list is not silently rewritten as an explicit
empty list. Ambiguous duplicate step/group identities are not used to create a
confident variant.

## Wabbajack

The Wabbajack adapter continues to parse only the original `.wabbajack` file
for analysis/export; it does not download referenced mod archives. Its parsed
archive directives, original-list provenance, embedded FOMOD Plus records,
MO2 profile membership, mod priority, plugin activation/order and native
Collection rules are represented in the same Schema 2 graph. Archive hash
references that cannot be resolved remain explicitly unresolved rather than
being assigned to a guessed archive.

## Validation and manager adapters

`interchangeSchema` declares model `mmt-portable-mod-interchange` and version
`2`. The validator checks required tables, unique IDs, record types, and local
cross-references. External rule targets may remain unresolved and are
preserved as descriptors. Every new package is written with only the nested
canonical graph. Manager-facing top-level tables are generated on import as
detached adapter projections; callers must write through `create_bundle` so
those projections are folded back into the single canonical graph.
