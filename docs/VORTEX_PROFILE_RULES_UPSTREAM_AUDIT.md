# Vortex profile-scoped mod deployment rules – upstream audit

**Audit date:** 2026-12-19  
**MMT source baseline:** v0.152, English-first working copy r029  
**Vortex source audited:** `Nexus-Mods/Vortex`, `master` at `5e89845ceb5b760f1dfa13e69a827647a2cc0884`  
**Existing upstream request:** [Vortex issue #25208 – Profile-specific mod deployment Before/After rules](https://github.com/Nexus-Mods/Vortex/issues/25208)

> **Update 2026-12-24:** MO2 → Vortex Profile Transfer and native Collection import store their Before/After
> rules **globally** in `persistent.mods[gameId][modId].rules`, because stock Vortex applies no other rules.
> This replaces the "must not mirror" policy, the "no global writes" statements and the empty
> `ICollection.modRules` policy below.
>
> - The storage choice (`global` / `profile`) exists in `vortex_order_rules.py`, the transfer window and the Collection import.
>   `ORDER_RULE_STORAGE_CHOICE_VISIBLE = False` keeps it hidden and forces `global`. Set it to `True` only
>   when Vortex can apply profile-owned rules.
> - MMT marks its own rules with `extra.mmtOrigin = "mo2-profile-transfer"`. A later transfer replaces
>   marked rules only for mod pairs it evaluated again.
> - Collection rules carry `extra.mmtOrigin = "collection-import"` and `extra.mmtCollectionId`. Importing the
>   same Collection again replaces all of its earlier rules.
> - A Collection rule whose mods are not all installed yet waits in `ICollection.modRules`. MMT writes it
>   globally in the pass after the installation; otherwise Vortex applies it when it installs the Collection.
> - Collection rules for single files and all other relationship types stay in the profile feature.
> - Rules without the marker are kept. A new rule that contradicts them, directly or through a chain, in
>   the target profile or another profile of the same game is not written and is reported.
> - Rules written by older MMT versions have no marker and are treated like user rules.
> - Two profiles cannot have opposite orders for the same mod pair; the latest transfer wins and names the
>   other affected profiles.

## Executive result

The current public Vortex extension API provides profile-scoped extension persistence and profile features, but it does not expose a supported extension hook for supplying profile-scoped **mod-file deployment** ordering rules to Vortex's stock sorter. MMT therefore cannot honestly claim native enforcement by storing its rule data under `persistent.profiles[profileId].features.mmtProfileRelationships` alone.

MMT must keep the profile-scoped relationships in profile-owned data, must not mirror them into global `persistent.mods[gameId][modId].rules`, and must clearly warn when the target Vortex build cannot consume them. This is a safe storage/reporting state, not a completed native sorting integration.

## Vortex source findings

### Extension API

`src/renderer/src/types/IExtensionContext.ts` (blob `20398849f0ad1f43a39340027976a25cd8c1f721`) exposes:

- `PersistingType = "global" | "game" | "profile"` and profile-persisted extension state.
- `registerProfileFeature`, whose documented data location is `state.persistent.profiles.<profile id>.features.<feature id>`.
- `registerLoadOrder`, which is for game/plugin file-based load order.

The inspected public API does not expose a `registerModSorter`, profile-aware mod-rule provider, or equivalent hook that contributes deployment Before/After rules to the native mod-file sorter. Profile storage is therefore available, but not sorter integration.

### Native mod sorter

`src/renderer/src/extensions/mod_management/util/sort.ts` (blob `dd75302e80f5e11f5f2d27e74d8cc78f0c053923`) shows:

- `doSortMods(api, profile, mods)` uses `profile.modState` to filter the active mod set.
- It then calls `sortMods(profile.gameId, unsorted, api)`; the selected profile and its `features` are not passed into the lower-level sorter.
- The lower-level sorter reads metadata-database rules and `mod.rules` from the active mod records.
- Its cache identity is `gameId` plus the mod list; it does not include `profile.id` or a profile-rule overlay.

Consequently, a profile-aware implementation requires a deliberate core/API change to pass the active profile's effective rule overlay into sorting and to make cache identity/invalidation account for that overlay.

### Native Collection postprocessing

`src/renderer/src/extensions/collections/postprocessCollection.ts` (blob `74cbe3bce619ab883ecdcc341cb9416aeb95d62c`) applies `collection.modRules` by dispatching `addModRule(gameId, sourceMod.id, rule)`. That action writes to the global mod record; the Collection's `associatedProfile` does not scope the rule application.

MMT must therefore continue leaving `ICollection.modRules` empty for its profile-only relationships and retain the relationships in the selected profile's MMT feature. The interim native Collection remains membership/source-only under the already-resolved `ORDER-U02` policy.

## Existing upstream feature request

The exact native feature request is already open as [Nexus-Mods/Vortex#25208](https://github.com/Nexus-Mods/Vortex/issues/25208). It requests profile-specific deployment Before/After rules, profile-over-global precedence for the same pair only, Collection rule ownership/lifecycle, conflict and cycle handling, profile duplication/removal behavior, and profile-aware sorter caching. The issue is a Vortex core feature request, not an extension-only workaround.

No duplicate issue was created, and no comment or change was made to the upstream issue during this audit.

## Required upstream contract

The Vortex core/API implementation must provide all of the following before MMT can mark `ORDER-007` complete:

1. **Typed profile-owned rules:** store stable source/target mod references, rule type, origin, and Collection identity/revision where applicable. Keep rules even while an endpoint is disabled or absent.
2. **Effective per-pair precedence:** global rules remain the default. A contradictory profile rule overrides the global rule for that pair in the active profile only; it does not disable unrelated global rules on either mod.
3. **Collection ownership:** Collection import/update/removal changes only rules owned by that Collection. Multiple Collections and manually created profile rules coexist. Export includes effective profile rules.
4. **Conflict and cycle safety:** contradictory profile rules retain their sources and produce an actionable conflict; unresolved conflicts and cycles block deployment using Vortex's normal invalid-order workflow.
5. **Full profile lifecycle:** profile switch, duplication and removal preserve or remove the correct rule set. Rules become effective when both referenced mods are available and enabled.
6. **Sorter/cache integration:** normal deploy, single-mod deploy and every other caller use the same profile-aware ordering result. Cache identity or invalidation includes profile identity and the effective profile-rule state.
7. **No global mutation:** applying a profile rule must not rewrite or remove global mod rules.

## Acceptance test matrix

- Two profiles contain the same two active mods. Profile A has A-before-B; Profile B has B-before-A. Deploying A and B produces their respective orders without changing global rules.
- A profile-specific rule overrides a contradictory global rule for that pair only; a second profile continues to follow the global rule.
- A rule remains stored while one endpoint is disabled/uninstalled and becomes effective when both are enabled/installed.
- Switching profiles invalidates/rebuilds the effective sorter result immediately; restart preserves the result.
- Duplicating a profile copies its rules; deleting a profile removes only its rule data.
- Collection import/update/removal affects only the importing/updating/removing Collection's owned rules and never erases manual rules or rules from another Collection.
- Opposing profile rules and cycles are visible, retain their source records, and block deployment until resolved.
- Single-mod deployment and full deployment use identical profile-aware ordering semantics.

## MMT changes in revision 030

MMT adds a shared `profile_rule_support.py` reporting contract. When profile-scoped relationship data is stored, Profile Transfer and native Collection import now report:

- the number of profile-scoped order rules and relationship records;
- `nativeProfileSorterSupported = false` and `nativeProfileSorterEnforced = false`;
- an explicit status (`stored_only_stock_sorter_unsupported`, `metadata_only_stock_sorter_unsupported`, or `no_profile_relationships`);
- the existing upstream issue URL and an English warning that the stored order rules are **not enforced** by native Vortex deployment.

The warning appears in Profile Transfer completion details and the Collection result summary. No global `persistent.mods[].rules` writes were added. No Vortex source was modified and no private sorter monkey-patch was introduced.

## Remaining boundary

`ORDER-007` remains open until the upstream Vortex core/API capability is implemented and an MMT companion extension consumes it. MMT-side diagnostics, safe persistence, and user warnings are complete in revision 030; they do not substitute for native enforcement. Real Windows two-profile deployment tests remain part of the live-validation backlog.
