# Shared Order Evidence Contract

## Purpose and boundaries

`mo2_vortex_bridge.order_evidence` contains manager-neutral evidence evaluation. It does not read MO2/Vortex state, decide which UI options are selected, create native manager rules, or write profile/collection metadata. Workflow adapters supply verified source identities, activation, numeric priority, complete file inventories and alias identities. Destination adapters remain responsible for their native/profile-scoped persistence format.

The shared contract currently exposes two evidence strategies:

- `priority-overlap-v1`: normalized destination-staging overlap plus a numeric MO2 source priority. It is used by Wabbajack/native Vortex Collection post-install staging analysis and generic MO2 → Vortex Profile Transfer post-install staging analysis.
- `explicit-file-winner-v1`: complete pairwise file-conflict summaries containing per-file winner, double-override and unresolved counts. It is used by Vortex → MO2 sorting and the corresponding Vortex-origin source-pair adapter. It does not infer a direction from folder order or overlap alone.

Each adapter still owns its own source-to-target mapping, staging scan, installation-path validation, archive/member ownership, portable-reference resolution, diagnostics and relationship writer. The Profile Transfer and Collections UI options/state are intentionally independent.

## Record contract

Each inventory record supplied to `build_priority_overlap_evidence()` has:

| Field | Meaning |
|---|---|
| `ref` | Unique identity for this inventory entry in the source adapter. |
| `ownerRef` | Identity of the source mod/member which owns the inventory. Entries with the same owner are never compared against one another. |
| `aliases` | Optional additional stable identities used when matching explicit order pairs (for example an archive reference and its Collection member reference). |
| `enabled` | Explicit activation Boolean. `True` is eligible; `False` is eligible only when the caller opts into deactivated members; missing/unknown is never eligible. |
| `priority` | Unambiguous integer source priority. Booleans, null and non-integer values are rejected. |
| `complete` | Must be exactly `True`; a partial or failed scan cannot create an edge. |
| `files` | Relative paths from the verified inventory. |

## Evidence rules

1. Normalize relative paths to forward slashes and case-folded segments. Reject absolute paths, Windows drive paths and traversal paths containing `..`.
2. Compare only exact normalized relative paths. Basename-only and fuzzy matches are not evidence.
3. For each shared path, consider every distinct pair of owning mods. Three mods sharing one path produce three pairwise candidates, not an arbitrary chain.
4. Multiple archive entries owned by the same source member are not compared to each other.
5. The higher numeric MO2 priority is the winner and is represented as loading `after` the lower-priority mod. Equal priorities do not establish direction.
6. An explicit Variant-1 Before/After pair suppresses a Variant-2 candidate regardless of endpoint alias representation. Conflict/Incompatible metadata is not an order edge and does not suppress the candidate.
7. Candidate generation is deterministic. Duplicate inventory references, unknown activation, missing priorities, incomplete scans and malformed paths fail closed.
8. The evidence builder returns candidates, accepted pairs, suppressed pairs and diagnostics. It performs no manager writes.

## Explicit file-winner evidence (`explicit-file-winner-v1`)

The source adapter supplies `inventoryComplete`, `sharedFileCount`, `leftWinsCount`, `rightWinsCount`, `bothOverrideCount` and `unresolvedCount`. Counts must be non-negative integers (Booleans are not integers for this contract), and the four categories must sum exactly to the shared-file count. Incomplete inventories fail closed. A winner direction is accepted only when all resolved files agree on one side and no file has two overrides. A consistent winner with unresolved files is marked `partial`; the MO2 graph consumer may use that direction only when an independent explicit global Before/After path confirms the same direction. Mixed winners, double overrides, inconsistent counts and unconfirmed unresolved files never create one global priority edge.

The deployment-manifest adapter may prefer per-file deployed ownership when the selected active profile matches the actual deployment. If that manifest contains no pair ownership data, the adapter may fall back to complete explicit `fileOverrides`; partial/mixed deployment evidence is never bypassed by that fallback. Both evidence sources use this same classifier.

## Destination responsibilities

- The Collection adapter writes whole-mod Before/After rules to global `persistent.mods[gameId][modId].rules`, rules of missing members to `ICollection.modRules`, and all other relationships to the MMT profile payload.
- The Profile Transfer adapter also writes its Before/After rules globally. The profile payload is used only when the hidden storage choice is `profile`.
- Both workflows mark their global rules and leave unmarked rules unchanged (see `VORTEX_PROFILE_RULES_UPSTREAM_AUDIT.md`, update 2026-12-24).
- Existing native MO2 and Vortex writers, the independent workflow selectors and the Vortex→MO2 multi-stage sorter remain outside this shared evidence helper.

## Current coverage and known boundary

Both target-staging priority evidence and Vortex explicit file-winner evidence now pass through the same manager-neutral module using distinct, named strategies. The source adapters remain responsible for validating manager identity, selected profile, active membership and mappings. The Vortex→MO2 multi-stage graph remains the destination-specific consumer: it reconciles file-winner evidence against stronger global Before/After paths and requirements, rejects cycles/conflicts and writes MO2 order through its native adapter. This is a shared evidence contract, not a claim that both managers use the same priority semantics or that the native Vortex sorter consumes MMT profile feature data (see `ORDER-007`).
