# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Storage choice and safe replacement of MMT-owned Vortex Before/After rules.

Stock Vortex sorts mod files only by the global ``persistent.mods[].rules``.
Profile-owned rules can be stored but are not consumed yet, so the storage
choice exists in the code while its control stays hidden and the effective
value is always ``global``.
"""
from __future__ import annotations

from copy import deepcopy
import logging
from typing import Any, Iterable

from .mod_order import find_graph_cycles, graph_has_path, vortex_rule_graph_edge

ORDER_RULE_STORAGE_GLOBAL = "global"
ORDER_RULE_STORAGE_PROFILE = "profile"

# Show the storage choice only once Vortex itself can apply profile-owned rules
# (https://github.com/Nexus-Mods/Vortex/issues/25208). While this is False, every
# transfer stores its order rules globally, whatever the hidden control holds.
ORDER_RULE_STORAGE_CHOICE_VISIBLE = False

# Vortex keeps a free-form ``extra`` bag on each rule and ignores it when sorting
# or comparing rules. The marker separates MMT rules from the user's own rules.
MMT_ORDER_RULE_ORIGIN_KEY = "mmtOrigin"
MMT_ORDER_RULE_ORIGIN = "mo2-profile-transfer"
MMT_COLLECTION_RULE_ORIGIN = "collection-import"
MMT_COLLECTION_ID_KEY = "mmtCollectionId"

Edge = tuple[str, str]


def effective_order_rule_storage(selected: Any) -> str:
    """Return the storage used by a transfer; a hidden choice is always global."""
    if not ORDER_RULE_STORAGE_CHOICE_VISIBLE:
        return ORDER_RULE_STORAGE_GLOBAL
    value = str(selected or "").strip().casefold()
    return ORDER_RULE_STORAGE_PROFILE if value == ORDER_RULE_STORAGE_PROFILE else ORDER_RULE_STORAGE_GLOBAL


def is_mmt_order_rule(rule: Any) -> bool:
    """Return whether MMT itself wrote this global Before/After rule."""
    extra = rule.get("extra") if isinstance(rule, dict) else None
    return isinstance(extra, dict) and extra.get(MMT_ORDER_RULE_ORIGIN_KEY) in {
        MMT_ORDER_RULE_ORIGIN, MMT_COLLECTION_RULE_ORIGIN,
    }


def _enabled_mods(profile: Any) -> set[str]:
    mod_state = profile.get("modState") if isinstance(profile, dict) else None
    if not isinstance(mod_state, dict):
        return set()
    return {
        str(key) for key, value in mod_state.items()
        if isinstance(value, dict) and value.get("enabled") is True
    }


def _rules(record: Any) -> list[Any]:
    rules = record.get("rules") if isinstance(record, dict) else None
    return rules if isinstance(rules, list) else []


def replace_global_order_rules(
    relationships: Iterable[dict[str, Any]],
    patch_mods: dict[str, Any],
    state_mods: dict[str, Any],
    profiles: dict[str, Any],
    profile_id: str,
    game_id: str,
    evaluated_mod_ids: set[str],
    logger: logging.Logger,
    *,
    collection_id: str | None = None,
) -> dict[str, Any]:
    """Replace earlier MMT order rules and add only rules that cause no cycle.

    ``relationships`` holds before/after records with mapped target keys. An
    earlier MMT rule is dropped when this transfer re-evaluated its mod pair.
    With ``collection_id``, new rules belong to that Collection and all rules
    from its previous import are dropped as well.
    Rules without the MMT marker are never changed: when one contradicts a new
    rule, directly or through a chain, the new rule is left out and reported.
    The check covers every profile of the game that enables both mods, because
    global rules apply to all of them.
    """
    marker = {MMT_ORDER_RULE_ORIGIN_KEY: MMT_ORDER_RULE_ORIGIN}
    if collection_id:
        marker = {
            MMT_ORDER_RULE_ORIGIN_KEY: MMT_COLLECTION_RULE_ORIGIN,
            MMT_COLLECTION_ID_KEY: collection_id,
        }
    records: dict[str, Any] = dict(state_mods)
    records.update(patch_mods)
    touched: set[str] = set()

    def editable_rules(owner: str) -> list[Any]:
        record = patch_mods.get(owner)
        if not isinstance(record, dict):
            record = patch_mods[owner] = deepcopy(state_mods[owner])
        if not isinstance(record.get("rules"), list):
            record["rules"] = []
        records[owner] = record
        touched.add(owner)
        return record["rules"]

    candidates: list[tuple[Edge, str, dict[str, Any]]] = []
    seen: set[Edge] = set()
    for relationship in relationships:
        kind = str(relationship.get("type") or "").strip().casefold()
        owner = str(relationship.get("sourceModRef") or "").strip()
        target = str(relationship.get("targetModRef") or "").strip()
        if not isinstance(records.get(owner), dict) or not isinstance(records.get(target), dict):
            logger.warning(
                "Could not create global Vortex order rule because its mapped target endpoint is unavailable: owner=%s target=%s",
                owner or "<missing>", target or "<missing>",
            )
            continue
        rule = {
            "type": "before" if kind in {"before", "load_before", "loadbefore"} else "after",
            "reference": {"id": target},
            "extra": dict(marker),
        }
        edge = vortex_rule_graph_edge(owner, rule)
        if edge is None or edge in seen:
            continue
        seen.add(edge)
        candidates.append((edge, owner, rule))

    candidate_pairs = {frozenset(edge) for edge, _owner, _rule in candidates}
    removed: set[Edge] = set()
    for owner in list(records):
        kept: list[Any] = []
        dropped = False
        for rule in _rules(records[owner]):
            edge = vortex_rule_graph_edge(owner, rule) if is_mmt_order_rule(rule) else None
            if edge is not None and (
                frozenset(edge) in candidate_pairs or set(edge) <= evaluated_mod_ids
                or (collection_id and rule["extra"].get(MMT_COLLECTION_ID_KEY) == collection_id)
            ):
                removed.add(edge)
                dropped = True
                continue
            kept.append(rule)
        if dropped:
            editable_rules(owner)[:] = kept

    existing: set[Edge] = set()
    for owner, record in records.items():
        for rule in _rules(record):
            edge = vortex_rule_graph_edge(owner, rule) if isinstance(rule, dict) else None
            if edge is not None:
                existing.add(edge)

    profile_names: dict[str, str] = {}
    active_by_profile: dict[str, set[str]] = {}
    graphs: dict[str, dict[str, set[str]]] = {}
    for key, profile in profiles.items():
        if not isinstance(profile, dict):
            continue
        if key != profile_id and str(profile.get("gameId") or "") != game_id:
            continue
        active = _enabled_mods(profile)
        profile_names[key] = str(profile.get("name") or key)
        active_by_profile[key] = active
        graph: dict[str, set[str]] = {}
        for winner, loser in existing:
            if winner in active and loser in active:
                graph.setdefault(winner, set()).add(loser)
        graphs[key] = graph

    # Path checks per rule are needed only where the complete set has a cycle.
    guarded: list[str] = []
    for key, graph in graphs.items():
        active = active_by_profile[key]
        combined = {node: set(targets) for node, targets in graph.items()}
        for (winner, loser), _owner, _rule in candidates:
            if winner in active and loser in active:
                combined.setdefault(winner, set()).add(loser)
        if find_graph_cycles(combined):
            guarded.append(key)

    created: set[Edge] = set()
    already_covered = 0
    skipped: list[dict[str, Any]] = []
    for edge, owner, rule in candidates:
        winner, loser = edge
        if edge in existing:
            already_covered += 1
            continue
        blocked = [
            key for key in guarded
            if winner in active_by_profile[key] and loser in active_by_profile[key]
            and graph_has_path(graphs[key], loser, winner)
        ]
        if blocked:
            skipped.append({
                "winner": winner, "loser": loser,
                "profileIds": blocked,
                "directlyOpposed": (loser, winner) in existing,
            })
            logger.warning(
                "Skipped order rule because an existing Vortex rule requires the opposite order: winner=%s loser=%s affected_profiles=%d",
                winner, loser, len(blocked),
            )
            continue
        editable_rules(owner).append(rule)
        created.add(edge)
        for key in guarded:
            if winner in active_by_profile[key] and loser in active_by_profile[key]:
                graphs[key].setdefault(winner, set()).add(loser)

    reversed_edges = {edge for edge in created if (edge[1], edge[0]) in removed}
    changed_profiles = sorted((
        profile_names[key] for key, active in active_by_profile.items()
        if key != profile_id and any(set(edge) <= active for edge in reversed_edges)
    ), key=str.casefold)

    final_graph: dict[str, set[str]] = {}
    target_active = active_by_profile.get(profile_id, set())
    for winner, loser in existing | created:
        if winner in target_active and loser in target_active:
            final_graph.setdefault(winner, set()).add(loser)
    remaining_cycles = find_graph_cycles(final_graph)
    if remaining_cycles:
        logger.error(
            "Existing Vortex rules already form %d cycle(s) in the target profile; Vortex will refuse to deploy until they are resolved: %s",
            len(remaining_cycles), "; ".join(", ".join(cycle) for cycle in remaining_cycles[:5]),
        )
    return {
        "created": len(created),
        "replaced": len(removed),
        "alreadyRepresented": already_covered,
        "skippedConflicts": skipped,
        "orderChangedInProfiles": changed_profiles,
        "remainingCycles": remaining_cycles,
        "touchedModIds": sorted(touched, key=str.casefold),
    }


def global_order_rule_notice(result: dict[str, Any]) -> str:
    """Say where the rules are stored; this is the intended result, not a problem."""
    if not result["created"]:
        return ""
    return (
        "Before/After rules were written to Vortex persistent.mods[].rules and therefore apply globally, not only to this profile."
    )


def global_order_rule_warning(result: dict[str, Any]) -> str:
    """Summarize problems with globally stored rules that the user has to check."""
    parts: list[str] = []
    if result["orderChangedInProfiles"]:
        parts.append(
            "The order of shared mods was reversed in these other profiles: "
            + ", ".join(result["orderChangedInProfiles"]) + "."
        )
    if result["skippedConflicts"]:
        examples = "; ".join(
            f"{item['winner']} after {item['loser']}" for item in result["skippedConflicts"][:5]
        )
        parts.append(
            f"{len(result['skippedConflicts'])} order rule(s) were not written because existing Vortex rules "
            f"require the opposite order (including unmarked rules written by older MMT versions): {examples}. "
            "Check these mods in Vortex and remove the old rule if the new order should apply."
        )
    if result["remainingCycles"]:
        parts.append(
            f"Existing Vortex rules form {len(result['remainingCycles'])} cycle(s) in this profile. "
            "Vortex cannot deploy until they are resolved."
        )
    return " ".join(parts)
