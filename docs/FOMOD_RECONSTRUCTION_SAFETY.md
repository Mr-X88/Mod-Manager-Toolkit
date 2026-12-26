# FOMOD installed-file reconstruction: ambiguity safety

MMT reconstructs a FOMOD selection from installed files only when the archive association and the file evidence are sufficiently specific. Unknown, incomplete, or ambiguous evidence must not be converted into a guessed selection.

## Current v0.152 behavior (authoritative update)

The sections below preserve earlier audit history. Where an earlier paragraph describes a narrower or older reconstruction path, this section defines the current v0.152 behavior.

### Group-count reporting and ModuleConfig identity

- `groupsResolved` counts reconstructed visible groups only. `groupsChecked` is the visible-group denominator. Proven-hidden groups are excluded from both values.
- `hiddenGroupCount` reports proven-hidden groups separately; `allWizardGroups` is the full wizard group count, including hidden groups. The human-readable report therefore uses three lines: `Groups resolved: n / m`, `Hidden groups: h`, and `All wizard groups: t`.
- Do not use `len(selections)` as the resolved-group count: the selections array deliberately contains explicit `not_applicable_hidden` records, so this would inflate the numerator.
- `ModuleConfig.xml` identity is computed from the exact decompressed bytes read from the unique archive member. The identity record includes `moduleConfigSizeBytes`, `moduleConfigArchiveIndexedSizeBytes` (when the reader supplies it), `moduleConfigSizeConsistent`, and `moduleConfigSha256`. A size/hash difference from a separately hosted or rendered reference is not by itself a parser or archive error; compare raw byte streams before calling the contents different.

### Native flag semantics

- A standard FOMOD flag is read from the XML text node, for example `<flag name="BodyType">Curvy</flag>`. The legacy `value="..."` attribute form is retained as a fallback only when the text node is empty.
- Flag names are case-sensitive identifiers. The parser does not lowercase or case-fold them; `BodyType` and `bodytype` are distinct names. Values are compared using the native exact flag-value semantics.
- Flags written by an earlier completed step are available to later step visibility and conditional-file evaluation. A flag is not assumed to be set merely because an option with a similar name exists.
- External `fileDependency`, `gameDependency`, `fommDependency` and script-extender dependencies use tri-state evaluation. Missing runtime context remains unknown, not inactive/missing. The same applies to nested `And` / `Or` dependencies and plugin-type conditions when required inputs are absent.
- An unresolved root `moduleDependencies` gate fails closed. It does not fall through to a legacy package heuristic. A search with no valid group-constraint solution also remains unknown/invalid rather than producing a fabricated selection.

### Hidden steps and groups

- A step or group is represented as hidden only when the FOMOD visibility condition is proven false in every equally best reconstruction path. Visibility that differs across tied best paths remains unresolved.
- Proven-hidden groups are emitted as explicit records with `visibility=false`, empty `selectedPlugins`, `deselectedPlugins` and `availablePlugins`, and `selectionCompleteness` / `resolutionState` set to `not_applicable_hidden`.
- Such rows are not active selections and are excluded from active-group completeness counts. A hidden group must not be interpreted as a user having deliberately selected nothing.
- The Vortex cross-check may reconcile a missing group on one side only if the other side proves the group is hidden and empty. A missing visible group, a hidden group with any selected/deselected choice, an uncertain visibility state or duplicate group identity is not silently ignored.
- Vortex frequently does not persist the XML group type. An absent type is therefore treated as unspecified; cardinality is compared when both sides provide it. Step/group identity and option selections remain required.

### File-content evidence stages

The installed-file candidate pipeline follows the agreed staged policy:

1. Compare uncompressed size first. A unique size candidate is recorded as `size_unique`; CRC32 and byte comparison are skipped for that target.
2. If at least two candidates of the same size remain, compare CRC32. A single CRC survivor is recorded as `crc_unique`; CRC32 is a filtering signal and is not described as byte-for-byte proof.
3. Run direct streamed byte comparison only if at least two candidates survive CRC32. Direct comparison is the final discriminator for those remaining candidates.
4. If ambiguity remains or evidence cannot be read, preserve the target/group as ambiguous or unknown and report the reason.

The report keeps selection certainty (`selectionState`) separate from installation reproduction (`reproductionState`). A selection may be common to all best-fitting paths while the installed directory still contains extra/unexplained files; this is not an exact reproduction. Never describe all matched targets as byte-verified when the log contains size-only or CRC-only evidence.

## Evidence boundary

1. A target candidate must be associated with one exact archive before archive reconstruction is attempted. Ambiguous archive basenames or download links remain unresolved.
2. The archive must contain exactly one usable `fomod/ModuleConfig.xml` candidate. Multiple candidates are not selected by archive order.
3. Step, group, plugin and file rules may be reconstructed only when the parser can account for all relevant outputs. The limited flag-condition evaluator described below is used only when every required flag value is known from a uniquely reconstructed earlier selection. Unsupported conditions remain unknown. Root `conditionalFileInstalls` are treated as possible post-step output writers; only option groups with overlapping destination paths are blocked, while non-overlapping groups can still be reconstructed.
4. Candidate files are compared using their uncompressed archive sizes and installed target paths. When size evidence leaves multiple candidates (or the archive reader cannot provide uncompressed sizes), exact file-content checks are used.
5. A `known` result requires every applicable group to be resolved and no hidden/conditional selection to have been omitted from the evidence snapshot. Partial evidence remains `partial` or `unknown`; missing choices are not treated as an explicit empty selection.

## Duplicate archive member paths

Archive listings can contain repeated file entries or different spellings that collide on a Windows filesystem. A dictionary keyed by the raw archive path would otherwise silently keep one entry and conceal the ambiguity.

The archive reader therefore tracks case-insensitive duplicate member keys while it builds the file inventory. The ambiguity is applied narrowly:

- A repeated or case-colliding `ModuleConfig.xml` is rejected. An exact repeated entry is reported as `ambiguous_module_config_member`; distinct case variants are rejected as multiple configuration candidates.
- If a FOMOD `<file source="...">` or `<folder source="...">` references an ambiguous member, that installer group remains unresolved with `ambiguous_archive_member`.
- A duplicate archive member unrelated to the selected FOMOD configuration and its referenced source paths does not block otherwise complete reconstruction.

The check covers archive listings provided by ZIP, 7-Zip, bsdtar, and UnRAR readers. It does not claim to model every filesystem-specific normalization rule; the purpose is to prevent known duplicate/case-insensitive path collisions from being used as conclusive FOMOD evidence.


## FOMOD identity and Mod metadata checkbox boundaries

FOMOD selection identity has two independent parts: the physical archive record
and the installer's own descriptor/choice identity. Do not mix their hashes.

- The physical archive record is built from the existing **Mod metadata →
  Archive** selection. The parent checkbox gates the complete archive record.
  Its `Calculate Archive file size` child controls whether exact filesystem
  `sizeBytes` is captured; its `Calculate Archive file Hash` child controls
  whether the streamed archive hash is captured. These values must be paired
  with the archive filename from the same resolved archive record. The hash
  child remains opt-in by default; the size child remains enabled by default.
- The FOMOD descriptor digest is a different value:
  `moduleConfigSha256` is SHA-256 over the exact bytes of the sole
  `fomod/ModuleConfig.xml` entry. It is read only when original-archive
  verification is selected under Mod metadata → FOMOD, or when the archive is
  already being opened for FOMOD reconstruction. It is not an archive hash and
  cannot populate `archive.hash` or `archive.sha256`.
- A descriptor digest is trusted only with
  `moduleConfigIdentityState="verified"`. The archive must be a regular,
  non-symlink file; the archive must contain exactly one case-insensitively
  identified ModuleConfig member; duplicate/case-colliding members are
  rejected; and the uncompressed descriptor is bounded to 8 MiB. The digest is
  over the raw descriptor bytes, not normalized XML text.
- The normalized choices have a separate full `optionsSignature`, plus
  per-step/group `optionSignatures`. The full options digest does not include
  the ModuleConfig digest, so choice equality can be diagnosed separately from
  FOMOD script identity. The short variant signature includes the verified
  ModuleConfig digest when present so a new script version cannot silently
  reuse the old variant identity.
- Comparison rules are conservative: matching verified ModuleConfig hashes
  allow the options comparison; different verified hashes are a definite
  mismatch; a hash present on only one side, ambiguous descriptor, unavailable
  target archive or unverified digest yields `unknown`. A missing hash must not
  be treated as an empty hash.
- The `archives[]` physical identity is strong only when it joins to filename
  plus a selected content hash, or filename plus selected exact size. An
  `installVariants[]` entry is `bound` only when it has that physical archive
  evidence, a verified ModuleConfig digest and an options signature. Otherwise
  it is `partial` (archive linked but proof incomplete) or `unbound` (no archive
  link).

Profile Transfer and Collections must use the same source identity gates. A
private matching snapshot may preserve archive values for matching only when
the Archive parent and the size child were selected; a stored hash remains a
valid source matching value under the Archive parent even when no new hash
calculation was requested. A private snapshot must not become a hidden way to
use archive metadata when the Archive parent or size child excluded it. Legacy
matching snapshots without child-checkbox fields retain their pre-existing
parent-checkbox interpretation for backwards compatibility.

## Regression coverage

`tests/test_fomod_reconstruction.py` covers repeated exact ZIP entries, case-colliding member names, duplicate `ModuleConfig.xml` entries, ambiguity in referenced source paths, unrelated duplicates, conditional step/group visibility, flag-only plugin dependencies, ordered conditional plugin-type descriptors, module-level file dependencies, and module-level conditional file installs. Existing tests continue to cover nested archive prefixes, selection cardinalities, same-group overlapping targets, cross-step and required-file target collisions, conditional file descriptors, FOMOD Plus records, and exact file checks. Revision 037 adds Required/NotUsable semantics, multiple-Required group cardinality repair, Required flag propagation, conditional-output collision checks and non-overlapping conditional-file target acceptance.

The focused FOMOD/transfer regression command used for this revision is:

```text
PYTHONPATH=src python -m pytest -q \
  tests/test_fomod_matching.py \
  tests/test_fomod_reconstruction.py \
  tests/test_vortex_native_fomod_metadata.py \
  tests/test_fomod_archive_countercheck.py \
  tests/test_collection_fomod_archive_check.py \
  tests/test_collection_import_mod_file_modes.py \
  tests/test_profile_transfer_metadata_selection.py
```

Synthetic tests do not replace validation with real user archives and live MO2/Vortex installations. Conditional installer graphs remain conservative/unknown unless their state can be determined from authoritative saved choices or fully supported evidence.

## Conditional installer graph boundary

The XML reader has a deliberately limited three-valued condition evaluator. It can evaluate a condition as **true**, **false**, or **unknown**. Unknown is not treated as false and is never converted into an empty selection.

### Supported condition subset

The current evaluator supports:

- Nested `<dependencies>` / `<visible>` expressions using `And` and `Or` (defaulting to `And`).
- `<flagDependency>` comparisons when the flag's state is known.
- Step and group visibility/dependency expressions that depend on flags set by uniquely reconstructed earlier groups.
- Plugin `<dependencies>`: a proven-false plugin is excluded from that group's candidate set; an unknown plugin dependency makes the group unresolved.
- Ordered `typeDescriptor/dependencyType` patterns when their conditions use only known flags. If an earlier pattern is unknown, later patterns are not considered because they may never be reached.

Flag behavior follows the upstream FOMOD state model: flag names and values are case-sensitive; an unset flag matches an empty expected value only; a selected plugin can set a flag; and a later selected option that sets the same flag overwrites the previous value. The evaluator preserves XML option order for those updates. Flags declared by options inside the current group are treated as unknown while that group is being evaluated, so an option cannot incorrectly use a peer option's eventual selection to decide its own current usability/type.

Three-valued Boolean composition is conservative but logically sound: `false AND unknown` is false, and `true OR unknown` is true; otherwise an expression containing unresolved evidence remains unknown. This permits a composite expression to resolve only when a known operand is already decisive.

### Fixed plugin types and group cardinality

The reconstruction now follows the upstream FOMOD executor's fixed option behavior:

- `Required` options are always selected and their condition flags are applied for later steps. Their selection is not inferred from installed-file presence.
- `NotUsable` options are never selected and their flags are not applied. Their mapped output paths remain available to the global collision inventory where the descriptor could affect installation.
- One Required option fills the single slot in `SelectExactlyOne` or `SelectAtMostOne` groups.
- Multiple Required options cause the native executor's cardinality repair: `SelectExactlyOne` becomes `SelectAtLeastOne`, and `SelectAtMostOne` becomes `SelectAny`. Required options remain selected, and other optional selections still require unambiguous file evidence.
- When every option is proven NotUsable/dependency-ineligible, the selected option list is known to be empty.

These are selection semantics only; they do not simulate the native install UI or claim the mod's complete file state was verified.

### Unsupported runtime state and installer semantics

The evaluator does **not** claim full parity with the native FOMOD installer. The following remain unresolved unless an authoritative saved selection independently supplies the answer:

- `<fileDependency>` because the relevant virtual install state may differ from the final installed mod folder.
- `<gameDependency>` and `<fommDependency>` because target game/application version and manager context are not consistently available from the isolated archive reconstruction call.
- Root `<moduleDependencies>` that cannot be proven from the initial flag state (including file/game/FOMM conditions).
- The active/inactive state of root `<conditionalFileInstalls>` patterns is not yet fully replayed. Their targets are treated conservatively as possible post-step output writers. An intersecting optional group remains unresolved; a non-overlapping group can still be reconstructed. A pattern known false from flags is not yet pruned in the target-collision prepass, so some overlapping groups may be unnecessarily conservative.
- File/folder `alwaysInstall`, `installIfUsable`, and non-neutral `priority` interactions; these descriptors remain unsupported evidence while their output paths are retained for collision detection.
- Full ordered overwrite semantics across every file/folder descriptor and every installer phase.

If a step/group condition is proven false, it is recorded as hidden and omitted from per-group reconstruction. The overall result is not promoted to `known` because the installed folder cannot establish a full saved wizard snapshot for hidden steps/groups. If a condition is unknown, its possible plugin flags are marked unknown so later steps cannot consume a guessed value. If a group is ambiguous, all flags it could have set are likewise marked unknown.

The `conditionsEvaluated` diagnostic counts top-level condition expressions/patterns inspected (module, step, group, plugin dependency and conditional-type pattern roots), not every nested leaf operand.

This boundary is intentional. The upstream FOMOD implementation models flag state, composite conditions, plugin-type resolution, plugin/game/file dependencies and conditionally installed file sets as separate runtime components. MMT must not infer the virtual game's installed state from the archive or silently approximate unavailable conditions. See the upstream implementation references:

- [Flag conditions and flag state](https://github.com/Nexus-Mods/fomod-installer/blob/master/src/InstallScripting/XmlScript/FlagCondition.cs)
- [Condition state manager](https://github.com/Nexus-Mods/fomod-installer/blob/master/src/InstallScripting/XmlScript/ConditionStateManager.cs)
- [Composite And/Or conditions](https://github.com/Nexus-Mods/fomod-installer/blob/master/src/InstallScripting/XmlScript/CompositeCondition.cs)
- [Ordered conditional plugin type resolver](https://github.com/Nexus-Mods/fomod-installer/blob/master/src/InstallScripting/XmlScript/ConditionalOptionTypeResolver.cs)
- [Conditionally installed file sets](https://github.com/Nexus-Mods/fomod-installer/blob/master/src/InstallScripting/XmlScript/ConditionallyInstalledFileSet.cs)
- [Native wizard selection and Required/NotUsable handling](https://github.com/Nexus-Mods/fomod-installer/blob/master/src/InstallScripting/XmlScript/XmlScriptExecutor.cs)
- [Native option group cardinality](https://github.com/Nexus-Mods/fomod-installer/blob/master/src/InstallScripting/XmlScript/OptionGroup.cs)

Regression fixtures cover prior-step flags, nested And/Or conditions, hidden groups, flags from ambiguous groups, flag-based plugin exclusions, flag-dependent plugin types, same-group flag uncertainty, unsupported file dependencies and ordered pattern uncertainty. These synthetic tests do not replace real user archives and live MO2/Vortex validation.

## Cross-step and required-file output collisions

The installed mod directory contains only the final file at each destination. It
cannot show which installer step produced that file when multiple FOMOD output
sets target the same Windows path. Reconstruction therefore inventories all
statically mapped plugin outputs before resolving any group:

- A target claimed by optional plugins in different install groups makes every
  affected group unresolved. This includes collisions across ordered steps,
  because a later step can overwrite an earlier step's evidence.
- A target shared by a plugin output and root-level `requiredInstallFiles` is
  unresolved. The required file may have produced the observed bytes even when
  the optional plugin was not selected.
- A target shared by a plugin output and any root-level
  `conditionalFileInstalls/pattern/files` descriptor is unresolved because
  conditional file sets run after wizard option files. These patterns are
  currently all treated as possible writers without evaluating their condition;
  a pattern known false can therefore cause a conservative false positive.
  Groups with no path overlap remain eligible for reconstruction.
- Multiple descriptors inside the same plugin that map to one target are
  unresolved; descriptor order or priority may determine the final file.
- Overlap between alternatives inside one group remains handled by that group's
  own selection-cardinality and exact-content checks.

File descriptors carrying `installIfUsable`, `alwaysInstall`, or a non-zero or
invalid `priority` are not treated as ordinary static option evidence. Their
target mappings are retained for collision detection, but they cannot support a
`known` selection. These checks complement the root-level `conditionalFileInstalls` target-overlap
analysis; they do not implement a general FOMOD condition or overwrite
evaluator.

Regression fixtures cover required-file overlap, cross-step overwrites, and
conditional/priority-bearing file descriptors.

The file/folder attribute semantics are documented by the FOMOD Designer
reference: `priority` controls overwrite order, `alwaysInstall` bypasses the
user's plugin choice, and `installIfUsable` installs unless a plugin is
`NotUsable` ([Advanced Usage – File and Folder](https://fomod-designer.readthedocs.io/en/stable/advanced.html)).
