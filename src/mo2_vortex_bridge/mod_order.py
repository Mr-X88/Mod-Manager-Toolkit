"""Translate manager-specific mod conflict rules into a stable MO2 priority order.

Vortex ``requires`` rules establish a layered base dependency order. Explicit
global ``before``/``after`` rules then correct that order. MO2 stores its
``modlist.txt`` in reverse left-pane display order: the first file entry is
shown at the bottom of the MO2 pane.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from copy import deepcopy
import heapq
import json
import logging
from typing import Any

from .mod_matching import ModMatchingContext
from .order_evidence import log_order_pair_decision, log_order_scan_summary, select_explicit_file_winner_evidence
from .requirement_resolver import (
    record_belongs_to_selected_game, resolve_profile_requirement_edges,
)


def _rule_payload(rule: dict[str, Any]) -> dict[str, Any]:
    """Return Vortex's nested rule payload while retaining outer metadata."""
    nested = rule.get("rule")
    return nested if isinstance(nested, dict) else rule


def _rule_type(rule: dict[str, Any]) -> str:
    payload = _rule_payload(rule)
    return str(payload.get("type") or rule.get("type") or "").strip().casefold().replace("-", "_")


def _rule_reference(rule: dict[str, Any]) -> dict[str, Any]:
    payload = _rule_payload(rule)
    value = payload.get("reference")
    return value if isinstance(value, dict) else {}


def _reference_ids(rule: dict[str, Any]) -> list[str]:
    """Return only Vortex's current native reference pointers, in precedence order."""
    reference = _rule_reference(rule)
    result: list[str] = []
    for key in ("idHint", "id"):
        value = reference.get(key)
        text = str(value).strip() if isinstance(value, (str, int)) else ""
        if text and text not in result:
            result.append(text)
    return result


def _reference_id(rule: dict[str, Any]) -> str | None:
    """Read the strongest direct Vortex pointer, preferring ``idHint``."""
    values = _reference_ids(rule)
    return values[0] if values else None


def _rule_file_scope(rule: dict[str, Any]) -> str | None:
    """Return a file selector if a Vortex rule is scoped to an individual file."""
    payload = _rule_payload(rule)
    reference = _rule_reference(rule)
    attributes = payload.get("attributes") if isinstance(payload.get("attributes"), dict) else {}
    containers: list[dict[str, Any]] = [rule, payload, reference, attributes]
    for container in containers:
        for key in ("file", "fileName", "filePath", "sourceFile", "relativePath"):
            value = container.get(key)
            if value in (None, "", False, [], {}):
                continue
            if isinstance(value, dict):
                value = value.get("path") or value.get("name") or value.get("relativePath")
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()
            return "<file-scoped>"
    return None


def build_source_to_target_mapping(matched: list[dict[str, Any]]) -> dict[str, str]:
    """Carry already-matched source references to their destination mod names."""
    mapping: dict[str, str] = {}
    for item in matched:
        if not isinstance(item, dict):
            continue
        source_ref = str(item.get("modRef") or "").strip()
        target_name = str(item.get("targetName") or "").strip()
        if source_ref and target_name:
            mapping[source_ref] = target_name
    return mapping


def _strongly_connected_components(nodes: list[str], adjacency: dict[str, set[str]]) -> list[list[str]]:
    """Return SCCs with iterative Kosaraju traversal (safe for large mod sets)."""
    all_nodes = sorted(set(nodes) | {target for targets in adjacency.values() for target in targets})
    visited: set[str] = set()
    finish_order: list[str] = []

    for root in all_nodes:
        if root in visited:
            continue
        visited.add(root)
        stack: list[tuple[str, Any]] = [(root, iter(sorted(adjacency.get(root, set()))))]
        while stack:
            node, children = stack[-1]
            try:
                target = next(children)
            except StopIteration:
                finish_order.append(node)
                stack.pop()
                continue
            if target not in visited:
                visited.add(target)
                stack.append((target, iter(sorted(adjacency.get(target, set())))))

    reverse: dict[str, set[str]] = {node: set() for node in all_nodes}
    for source, targets in adjacency.items():
        reverse.setdefault(source, set())
        for target in targets:
            reverse.setdefault(target, set()).add(source)

    visited.clear()
    components: list[list[str]] = []
    for root in reversed(finish_order):
        if root in visited:
            continue
        component: list[str] = []
        pending = [root]
        visited.add(root)
        while pending:
            node = pending.pop()
            component.append(node)
            for target in sorted(reverse.get(node, set()), reverse=True):
                if target not in visited:
                    visited.add(target)
                    pending.append(target)
        components.append(component)
    return components



def _stable_topological_order(
    refs: list[str], adjacency: dict[str, set[str]], levels: dict[str, int] | None = None,
) -> tuple[list[str], list[list[str]]]:
    """Topologically order refs, keeping the supplied order as the stable tie-break.

    Strongly connected components are retained in their original relative order;
    callers can therefore report impossible cycles without dropping any mods.

    A ref in ``levels`` waits for all refs of a lower level, unless they have to
    come after it. Refs without a level may be placed before it in the meantime.
    """
    baseline = [str(ref) for ref in refs]
    order_index = {ref: index for index, ref in enumerate(baseline)}
    components = _strongly_connected_components(baseline, adjacency)
    component_of: dict[str, int] = {}
    for idx, component in enumerate(components):
        for ref in component:
            component_of[ref] = idx

    component_edges: dict[int, set[int]] = {idx: set() for idx in range(len(components))}
    indegree: dict[int, int] = {idx: 0 for idx in range(len(components))}
    component_min_order = {
        idx: min(order_index[ref] for ref in component)
        for idx, component in enumerate(components)
    }
    for source, targets in adjacency.items():
        if source not in component_of:
            continue
        for target in targets:
            if target not in component_of:
                continue
            source_component = component_of[source]
            target_component = component_of[target]
            if (source_component != target_component
                    and target_component not in component_edges[source_component]):
                component_edges[source_component].add(target_component)
                indegree[target_component] += 1

    cycles: list[list[str]] = []
    for component in components:
        cyclic = len(component) > 1 or any(
            ref in adjacency.get(ref, set()) for ref in component
        )
        if cyclic:
            cycles.append(sorted(component, key=lambda ref: order_index[ref]))

    component_level = {
        idx: min(found) for idx, component in enumerate(components)
        if (found := [levels[ref] for ref in component if ref in levels])
    } if levels else {}
    waiting = dict(component_level)
    followers: dict[int, set[int]] = {}

    def comes_too_early(component_idx: int) -> bool:
        level = component_level.get(component_idx)
        lower = {idx for idx, other in waiting.items() if level is not None and other < level}
        if lower and component_idx not in followers:
            reached: set[int] = set()
            pending = [component_idx]
            while pending:
                new = component_edges[pending.pop()] - reached
                reached |= new
                pending.extend(new)
            followers[component_idx] = reached
        return bool(lower) and not lower <= followers[component_idx]

    ready: list[tuple[int, int]] = []
    for component_idx, degree in indegree.items():
        if degree == 0:
            heapq.heappush(ready, (component_min_order[component_idx], component_idx))
    component_sequence: list[int] = []
    while ready:
        entry = heapq.heappop(ready)
        if component_level and comes_too_early(entry[1]):
            better = next((item for item in sorted(ready) if not comes_too_early(item[1])), None)
            if better is not None:
                ready.remove(better)
                ready.append(entry)
                heapq.heapify(ready)
                entry = better
        component_idx = entry[1]
        waiting.pop(component_idx, None)
        component_sequence.append(component_idx)
        for target in sorted(
            component_edges[component_idx], key=lambda item: component_min_order[item],
        ):
            indegree[target] -= 1
            if indegree[target] == 0:
                heapq.heappush(ready, (component_min_order[target], target))

    if len(component_sequence) != len(components):
        # The SCC condensation graph must be acyclic. Retain a safe stable order
        # if an internal invariant is ever violated.
        return baseline, cycles

    result: list[str] = []
    for component_idx in component_sequence:
        result.extend(sorted(components[component_idx], key=lambda ref: order_index[ref]))
    return result, cycles


def _separator_run_graph(
    runs: list[dict[str, Any]], adjacency: dict[str, set[str]],
) -> dict[int, set[int]]:
    """Project mod edges onto separator runs without losing cross-run edges."""
    run_index_by_ref = {
        str(ref): index for index, run in enumerate(runs) for ref in run.get("refs", [])
    }
    run_adjacency: dict[int, set[int]] = {index: set() for index in range(len(runs))}
    for predecessor, successors in adjacency.items():
        pred_run = run_index_by_ref.get(str(predecessor))
        if pred_run is None:
            continue
        for successor in successors:
            succ_run = run_index_by_ref.get(str(successor))
            if succ_run is not None and succ_run != pred_run:
                run_adjacency[pred_run].add(succ_run)
    return run_adjacency


def _order_and_split_separator_runs(
    runs: list[dict[str, Any]], adjacency: dict[str, set[str]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Order separator groups, splitting only groups that create group cycles.

    The mod graph is the source of truth. A separator run is only a visual
    grouping, so it must never turn an acyclic mod graph into an ordering
    conflict. When a strongly connected component appears in the projected
    run graph, its multi-mod runs are split into one-mod runs and projection
    is attempted again. Any remaining SCC then represents a real mod cycle.
    """
    working_runs = [dict(run, refs=list(run.get("refs", []))) for run in runs]
    split_original_groups = 0
    split_mod_runs = 0
    refined_cycle_count = 0

    while working_runs:
        run_adjacency = _separator_run_graph(working_runs, adjacency)
        run_nodes = [str(index) for index in range(len(working_runs))]
        string_adjacency = {
            str(index): {str(target) for target in targets}
            for index, targets in run_adjacency.items()
        }
        components = _strongly_connected_components(run_nodes, string_adjacency)
        cyclic_components = [
            component for component in components
            if len(component) > 1 or any(
                node in string_adjacency.get(node, set()) for node in component
            )
        ]
        groups_to_split = {
            int(node) for component in cyclic_components for node in component
            if len(working_runs[int(node)].get("refs", [])) > 1
        }
        refined_cycle_count += sum(
            1 for component in cyclic_components
            if any(int(node) in groups_to_split for node in component)
        )
        if not groups_to_split:
            break

        next_runs: list[dict[str, Any]] = []
        for index, run in enumerate(working_runs):
            if index not in groups_to_split:
                next_runs.append(run)
                continue
            refs = list(run.get("refs", []))
            split_original_groups += 1
            split_mod_runs += len(refs)
            for member_index, ref in enumerate(refs, start=1):
                member_run = dict(run)
                member_run["refs"] = [ref]
                member_run["split_from_group"] = True
                member_run["split_origin_group"] = run.get("split_origin_group", index)
                member_run["split_member_index"] = member_index
                next_runs.append(member_run)
        working_runs = next_runs

    run_adjacency = _separator_run_graph(working_runs, adjacency)
    run_nodes = [str(index) for index in range(len(working_runs))]
    string_adjacency = {
        str(index): {str(target) for target in targets}
        for index, targets in run_adjacency.items()
    }
    # "Level 4" belongs behind level 1 to 3 even if no rule asks for it. Without this, a level-4
    # mod whose requirement was overruled by a before/after rule could open the whole list.
    ordered_nodes, residual_cycles = _stable_topological_order(run_nodes, string_adjacency, {
        str(index): int(run["level"]) for index, run in enumerate(working_runs) if run.get("level") is not None
    })
    ordered_indices = [int(node) for node in ordered_nodes]

    # Keep a backwards-compatible diagnostic for the groups left blocked by a
    # true cycle after all artificial group cycles have been split.
    indegree = {index: 0 for index in range(len(working_runs))}
    for targets in run_adjacency.values():
        for target in targets:
            indegree[target] += 1
    queue = [index for index, degree in indegree.items() if degree == 0]
    heapq.heapify(queue)
    visited: set[int] = set()
    while queue:
        node = heapq.heappop(queue)
        visited.add(node)
        for target in run_adjacency[node]:
            indegree[target] -= 1
            if indegree[target] == 0:
                heapq.heappush(queue, target)
    blocked_indices = sorted(set(range(len(working_runs))) - visited)
    ordered_runs = [working_runs[index] for index in ordered_indices]
    # Re-join adjacent members that originated in the same group. The
    # topological order has already placed every intervening constraint, so
    # contiguous compatible pieces can share one separator without restoring
    # the artificial cycle.
    coalesced_runs: list[dict[str, Any]] = []
    for run in ordered_runs:
        if (run.get("split_from_group") and coalesced_runs
                and coalesced_runs[-1].get("split_from_group")
                and coalesced_runs[-1].get("split_origin_group") == run.get("split_origin_group")):
            coalesced_runs[-1]["refs"].extend(run.get("refs", []))
        else:
            coalesced_runs.append(run)

    diagnostics = {
        "splitOriginalGroups": split_original_groups,
        "splitModRuns": split_mod_runs,
        "refinedCycleCount": refined_cycle_count,
        "residualCycles": [
            [int(node) for node in component] for component in residual_cycles
        ],
        "residualCycleRuns": [
            [working_runs[int(node)] for node in component]
            for component in residual_cycles
        ],
        "blockedRunIndices": blocked_indices,
        "blockedRuns": [working_runs[index] for index in blocked_indices],
    }
    return coalesced_runs, diagnostics


def vortex_rule_reference_id(rule: dict[str, Any]) -> str | None:
    """Return the referenced Vortex mod key from a normalized or raw rule."""
    return _reference_id(rule)


def vortex_rule_edge(owner_id: str, rule: dict[str, Any]) -> tuple[str, str] | None:
    """Return (winner, loser) for a global before/after rule."""
    rule_type = _rule_type(rule)
    if rule_type not in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter"}:
        return None
    if _rule_file_scope(rule) is not None:
        return None
    reference_id = _reference_id(rule)
    if not reference_id or reference_id == owner_id:
        return None
    if rule_type in {"after", "load_after", "loadafter"}:
        return owner_id, reference_id
    return reference_id, owner_id


def _vortex_rule_direction_edge(owner_id: str, rule: dict[str, Any]) -> tuple[str, str] | None:
    """Return the directed winner-to-loser edge, including file-scoped rules."""
    rule_type = _rule_type(rule)
    if rule_type not in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter"}:
        return None
    reference_id = _reference_id(rule)
    if not reference_id or reference_id == owner_id:
        return None
    if rule_type in {"after", "load_after", "loadafter"}:
        return owner_id, reference_id
    return reference_id, owner_id


def vortex_rule_graph_edge(owner_id: str, rule: dict[str, Any]) -> tuple[str, str] | None:
    """Public graph-edge helper, including file-scoped before/after rules."""
    return _vortex_rule_direction_edge(owner_id, rule)


def vortex_rule_file_scope(rule: dict[str, Any]) -> str | None:
    """Return a canonical file-scope key, or None for a global rule.

    Unknown file selectors are intentionally not grouped together: doing so
    could invent a cycle between unrelated file-level conflicts.
    """
    raw_scope = _rule_file_scope(rule)
    if raw_scope is None or raw_scope == "<file-scoped>":
        return None if raw_scope is None else "<unknown-file-scope>"
    normalized = str(raw_scope).replace("\\", "/").strip().casefold()
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized or "<unknown-file-scope>"


def build_vortex_rule_graphs(
    mod_records: dict[str, Any],
    *,
    active_mod_ids: set[str] | None = None,
) -> tuple[dict[str, set[str]], dict[str, dict[str, set[str]]]]:
    """Build Vortex rule graphs, optionally retaining only active-to-active edges.

    ``active_mod_ids`` is the exact version-aware membership set for the
    profile being transferred. A rule is part of that profile's graph only
    when both its owner and its referenced mod are members. The membership
    identifiers are Vortex record keys; a missing version field does not
    invalidate a record whose key is in the selected profile.
    """
    active_ids = (
        {str(value).strip() for value in active_mod_ids if str(value).strip()}
        if active_mod_ids is not None else None
    )
    global_graph: dict[str, set[str]] = {}
    file_graphs: dict[str, dict[str, set[str]]] = {}
    for raw_owner, record in mod_records.items():
        # The key in persistent.mods and profile.modState is the canonical
        # Vortex mod identity. Do not replace it with a potentially stale or
        # differently-scoped record.id value when building profile graphs.
        owner = str(raw_owner).strip()
        if active_ids is not None and owner not in active_ids:
            continue
        global_graph.setdefault(owner, set())
        if not isinstance(record, dict):
            continue
        rules = record.get("rules") if isinstance(record.get("rules"), list) else []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            reference_id = _reference_id(rule)
            if active_ids is not None and (not reference_id or reference_id not in active_ids):
                continue
            edge = _vortex_rule_direction_edge(owner, rule)
            if edge is None:
                continue
            scope = vortex_rule_file_scope(rule)
            # An unresolved file selector cannot safely be grouped with other
            # unresolved selectors: they may refer to unrelated files. Keep
            # the rule in Vortex, but do not invent a shared validation graph.
            if scope == "<unknown-file-scope>":
                continue
            graph = global_graph if scope is None else file_graphs.setdefault(scope, {})
            winner, loser = edge
            graph.setdefault(winner, set()).add(loser)
            graph.setdefault(loser, set())
    return global_graph, file_graphs


def build_vortex_rule_graph(
    mod_records: dict[str, Any], *, active_mod_ids: set[str] | None = None,
) -> dict[str, set[str]]:
    """Build winner-to-loser adjacency from global Vortex mod rules only."""
    global_graph, _file_graphs = build_vortex_rule_graphs(
        mod_records, active_mod_ids=active_mod_ids,
    )
    return global_graph


def find_graph_cycles(adjacency: dict[str, set[str]]) -> list[list[str]]:
    """Return deterministic strongly connected components that are cycles."""
    nodes = sorted(set(adjacency) | {target for targets in adjacency.values() for target in targets})
    cycles: list[list[str]] = []
    for component in _strongly_connected_components(nodes, adjacency):
        if len(component) > 1 or any(node in adjacency.get(node, set()) for node in component):
            cycles.append(sorted(component, key=str.casefold))
    cycles.sort(key=lambda component: tuple(value.casefold() for value in component))
    return cycles


def find_vortex_rule_cycles(
    mod_records: dict[str, Any], *, active_mod_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Describe cycles without altering rules, optionally for active members only."""
    global_graph, file_graphs = build_vortex_rule_graphs(
        mod_records, active_mod_ids=active_mod_ids,
    )
    file_cycles: dict[str, list[list[str]]] = {}
    for scope, graph in sorted(file_graphs.items()):
        cycles = find_graph_cycles(graph)
        if cycles:
            file_cycles[scope] = cycles
    return {"global": find_graph_cycles(global_graph), "files": file_cycles}


def graph_has_path(graph: dict[str, set[str]], start: str, target: str) -> bool:
    """Return whether target is reachable from start in a directed rule graph."""
    pending = [start]
    visited: set[str] = set()
    while pending:
        node = pending.pop()
        if node == target:
            return True
        if node in visited:
            continue
        visited.add(node)
        pending.extend(graph.get(node, set()) - visited)
    return False


def vortex_rules_to_mo2_order(
    matched: list[dict[str, Any]],
    mods_by_id: dict[str, dict[str, Any]],
    logger: logging.Logger | None = None,
    *,
    enabled: bool = True,
    source_to_target: dict[str, str] | None = None,
    matching_rows: list[list[str]] | None = None,
    active_profile_refs: set[str] | None = None,
    file_conflict_analysis: dict[str, Any] | None = None,
    game_id: str | None = None,
    enabled_plugin_names: set[str] | None = None,
    game_master_names: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build Vortex -> MO2 priority from one active-profile requirement graph.

    The weak requirement graph combines native Vortex ``requires`` rules,
    unique Nexus mod-page and file requirements, and exact plugin-master
    relationships. Every edge must connect two selected-game active profile
    members that are both transferred to MO2. Unresolved and ambiguous source
    declarations remain diagnostic metadata and never become guessed edges.
    Stage 2 applies explicit global Vortex ``before``/``after`` rules and
    unambiguous whole-pair file winners. Native Vortex ``recommends`` rules are
    weaker preferences that reorder only within already-established groups;
    they never override requirements, explicit rules or file-winner evidence.
    The final presentation groups by
    effective requirement level: each before/after successor inherits its
    predecessor's display level and advances one Rule-Block depth, including
    when the mods' native requirement levels differ. Real-file winner edges
    remain preserved independently.

    ``enabled`` gates only the stronger before/after and file-winner correction
    pass; requirement relationships remain the baseline ordering input.
    """
    active_refs = (set(str(value) for value in active_profile_refs)
                   if active_profile_refs is not None else {str(value) for value in mods_by_id})
    if game_id:
        active_refs = {
            ref for ref in active_refs
            if isinstance(mods_by_id.get(ref), dict)
            and record_belongs_to_selected_game(mods_by_id[ref], str(game_id))
        }
    # Do not allow a mixed-game or inactive record to enter either end of the
    # native Vortex graph, even if a malformed companion package lists it.
    base = [item for item in matched
            if str(item.get("modRef") or "") in active_refs]
    raw_mapping = dict(source_to_target or build_source_to_target_mapping(base))
    mapping = {str(ref): str(name) for ref, name in raw_mapping.items()
               if str(ref) in active_refs and str(name).strip()}
    ref_order = [str(item.get("modRef") or "") for item in base]
    ref_order = [ref for ref in ref_order if ref in mapping]
    order_index = {ref: index for index, ref in enumerate(ref_order)}
    matched_refs = set(order_index)
    mapped_refs = set(matched_refs)
    matcher = ModMatchingContext(matching_rows, logger, game_id=game_id)
    matcher.add_vortex_manifest_targets(mods_by_id)
    if logger:
        logger.info(
            "Vortex rule target catalog prepared with the shared Mod Matching engine: source_candidates=%d active_profile_refs=%d mapped_active_refs=%d rows=%s",
            matcher.target_count, len(active_refs), len(mapped_refs), matcher.rows,
        )
        logger.info(
            "Mod Matching portable-five-field target coverage Vortex -> MO2 dependency rules: %s",
            json.dumps(matcher.target_catalog_field_coverage(), ensure_ascii=False, sort_keys=True),
        )

    # Vortex's native relationship pointer can differ from the manifest's
    # profile-record ID. Resolve it only through the exact active source list;
    # duplicate pointers are ambiguous and are not allowed to create an edge.
    active_vortex_key_to_refs: dict[str, set[str]] = {}
    all_vortex_key_to_refs: dict[str, set[str]] = {}
    for raw_ref, source_record in mods_by_id.items():
        source_ref = str(raw_ref).strip()
        if not isinstance(source_record, dict):
            continue
        extensions = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
        identifiers = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
        other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
        metadata = source_record.get("metadata") if isinstance(source_record.get("metadata"), dict) else {}
        vortex_key = (vortex.get("vortexModKey") or provenance.get("vortexModKey")
                      or other.get("vortexModKey") or identifiers.get("vortexModKey")
                      or metadata.get("vortexModKey"))
        vortex_key = str(vortex_key or "").strip()
        if not vortex_key:
            continue
        all_vortex_key_to_refs.setdefault(vortex_key, set()).add(source_ref)
        if source_ref in active_refs:
            active_vortex_key_to_refs.setdefault(vortex_key, set()).add(source_ref)

    all_source_refs = {str(value) for value in mods_by_id}

    def resolve_native_reference(rule_value: dict[str, Any]) -> tuple[str | None, set[str], set[str]]:
        """Resolve the first known native pointer; do not fall through an inactive exact pointer."""
        pointer_ids = _reference_ids(rule_value)
        for pointer in pointer_ids:
            active_matches = (
                {pointer} if pointer in active_refs
                else set(active_vortex_key_to_refs.get(pointer, set()))
            )
            all_matches = (
                {pointer} if pointer in all_source_refs
                else set(all_vortex_key_to_refs.get(pointer, set()))
            )
            if active_matches or all_matches:
                return pointer, active_matches, all_matches
        pointer = pointer_ids[0] if pointer_ids else None
        return pointer, set(), set()

    source_rule_records: dict[str, dict[str, Any]] = {}
    source_rules_seen = source_rules_kept = 0
    for source_ref in sorted(active_refs, key=str.casefold):
        source_record = mods_by_id.get(source_ref)
        if not isinstance(source_record, dict):
            continue
        extensions = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        source_rules = vortex.get("modRules") if isinstance(vortex.get("modRules"), list) else []
        active_source_rules: list[dict[str, Any]] = []
        for raw_rule in source_rules:
            if not isinstance(raw_rule, dict):
                continue
            source_rules_seen += 1
            reference = _rule_reference(raw_rule)
            if reference.get("mvtbTargetProfileMember") is False:
                continue
            relationship_pointer, target_refs, _all_target_refs = resolve_native_reference(raw_rule)
            if not relationship_pointer or len(target_refs) != 1:
                continue
            target_ref = next(iter(target_refs))
            # Normalize only the copied diagnostic graph rule. Source metadata
            # remains unchanged; a missing version is valid when the native
            # relationship pointer resolves to one selected active record.
            normalized_rule = deepcopy(raw_rule)
            normalized_payload = _rule_payload(normalized_rule)
            normalized_reference = normalized_payload.get("reference")
            if isinstance(normalized_reference, dict):
                normalized_reference["id"] = target_ref
            else:
                normalized_payload["reference"] = {"id": target_ref}
            active_source_rules.append(normalized_rule)
            source_rules_kept += 1
        if active_source_rules:
            source_rule_records[source_ref] = {"id": source_ref, "rules": active_source_rules}
    source_cycle_report = find_vortex_rule_cycles(
        source_rule_records, active_mod_ids=active_refs,
    )
    if logger:
        logger.info(
            "Vortex source rule prefilter for cycle analysis: active_profile_mods=%d rules_seen=%d active_to_active_rules=%d excluded_rules=%d; missing version is accepted only when the relationship pointer identifies one active profile member",
            len(active_refs), source_rules_seen, source_rules_kept,
            source_rules_seen - source_rules_kept,
        )

    stats: dict[str, Any] = {
        "rulesAnalyzed": 0,
        "orderingRulesRecognized": 0,
        "orderingEdgesApplied": 0,
        "rulesSkippedUnsupportedType": 0,
        "rulesSkippedFileScoped": 0,
        "rulesSkippedMissingReference": 0,
        "rulesSkippedAmbiguousReference": 0,
        "rulesSkippedUnmappedTarget": 0,
        "rulesSkippedTargetNotInActiveProfile": 0,
        "rulesSkippedTargetNotTransferred": 0,
        "sourceDescriptorsEnriched": 0,
        "sourceDescriptorsUnresolved": 0,
        "ruleSkipReasons": {},
        "sourceTargetMappings": len(mapping),
        "activeProfileReferences": len(active_refs),
        "mappedActiveReferences": len(mapped_refs),
        "activeMappedOwners": len(ref_order),
        "matchingRows": matcher.rows,
        "cycles": [],
        "sourceRuleCycles": source_cycle_report.get("global", []),
        "sourceFileRuleCycles": source_cycle_report.get("files", {}),
        "requirementsAnalyzed": 0,
        "requirementsRecognized": 0,
        "nexusModPageRequirementsAnalyzed": 0,
        "nexusModPageRequirementEdges": 0,
        "nexusFileRequirementsAnalyzed": 0,
        "nexusFileRequirementEdges": 0,
        "pluginMasterRequirementsAnalyzed": 0,
        "pluginMasterRequirementEdges": 0,
        "nativeVortexRequiresEdges": 0,
        "nativeVortexRecommendsRulesAnalyzed": 0,
        "nativeVortexRecommendsRulesRecognized": 0,
        "nativeVortexRecommendsEdgesApplied": 0,
        "nativeVortexRecommendsAlreadySatisfied": 0,
        "nativeVortexRecommendsOverriddenByStrongerConstraints": 0,
        "nativeVortexRecommendsSkippedForCycle": 0,
        "nativeVortexRecommendsSkippedFileScoped": 0,
        "nativeVortexRecommendsSkippedMissingReference": 0,
        "nativeVortexRecommendsSkippedAmbiguousReference": 0,
        "nativeVortexRecommendsSkippedTargetNotInActiveProfile": 0,
        "nativeVortexRecommendsSkippedTargetNotTransferred": 0,
        "nativeVortexRecommendsDiagnostics": [],
        "commonRequirementResolution": {},
        "requirementEdgesApplied": 0,
        "requirementsSkippedFileScoped": 0,
        "requirementsSkippedMissingReference": 0,
        "requirementsSkippedAmbiguousReference": 0,
        "requirementsSkippedTargetNotInActiveProfile": 0,
        "requirementsSkippedTargetNotTransferred": 0,
        "requirementSkipReasons": {},
        "requirementCycles": [],
        "explicitDependencyCorrections": 0,
        "fileConflictAnalysisStatus": str((file_conflict_analysis or {}).get("status") or "not_available"),
        "fileConflictPairsAnalyzed": 0,
        "fileConflictPairsApplied": 0,
        "fileConflictPairsAppliedFromDeployment": 0,
        "fileConflictPairsConfirmedByGlobalRules": 0,
        "fileConflictPairsMixedWinners": 0,
        "fileConflictPairsUnresolved": 0,
        "fileConflictPairsSkippedInactiveOrUnmapped": 0,
        "fileConflictPairsIncompleteInventory": 0,
        "fileConflictEdgesApplied": 0,
        "requirementsRetainedAfterStrongConstraints": 0,
        "requirementsOverriddenByStrongerConstraints": 0,
        "requirementsSkippedForCycle": 0,
        "priorityOrderReasons": [],
        "orderBasis": "stable_vortex_source_order_no_applicable_configured_rules_or_requirements",
    }
    if logger:
        for cycle in stats["sourceRuleCycles"]:
            logger.warning("Vortex source contains a global mod-rule cycle (preserved, not rewritten); affected mods=%s", ", ".join(cycle))
        for scope, cycles in stats["sourceFileRuleCycles"].items():
            for cycle in cycles:
                logger.warning(
                    "Vortex source contains a file-scoped mod-rule cycle (file=%s; preserved, not rewritten); affected mods=%s",
                    scope, ", ".join(cycle),
                )
    # The strong graph contains explicit Vortex before/after rules and
    # unambiguous whole-pair file winners. Requirements are weak edges added
    # only after stronger constraints, and only when they do not form a cycle.
    adjacency: dict[str, set[str]] = {ref: set() for ref in matched_refs}
    edge_reasons: dict[tuple[str, str], set[str]] = {}
    file_scoped_rule_pairs: set[frozenset[str]] = set()

    def record_skip(reason: str) -> None:
        reasons = stats["ruleSkipReasons"]
        reasons[reason] = int(reasons.get(reason, 0)) + 1

    def record_requirement_skip(reason: str) -> None:
        reasons = stats["requirementSkipReasons"]
        reasons[reason] = int(reasons.get(reason, 0)) + 1

    requirement_edge_reasons: dict[tuple[str, str], set[str]] = {}

    # PASS 1: Requirements create a coarse base order. If B requires A, A must
    # appear earlier in modlist.txt so B receives the later/higher MO2 priority.
    # Native Vortex pointers use the configured matching engine; Nexus identities
    # and plugin master filenames use the common strict identity resolver below.
    requirement_adjacency: dict[str, set[str]] = {ref: set() for ref in matched_refs}
    native_requires_diagnostics: list[dict[str, Any]] = []

    def note_native_requires_diagnostic(
        owner_ref: str,
        *,
        status: str,
        reason: str,
        identity: str,
        candidate_refs: Any = None,
    ) -> None:
        """Retain skipped native requires rules for later ambiguity diagnostics."""
        values = candidate_refs if isinstance(candidate_refs, (list, tuple, set)) else []
        native_requires_diagnostics.append({
            "source": "vortex_requires",
            "requiringModRef": str(owner_ref),
            "status": str(status),
            "reason": str(reason),
            "identity": str(identity),
            "candidateModRefs": sorted({str(value) for value in values if value}),
        })

    for owner_ref in ref_order:
        record = mods_by_id.get(owner_ref)
        if not isinstance(record, dict):
            continue
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        rules = vortex.get("modRules") if isinstance(vortex.get("modRules"), list) else []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            rule_type = _rule_type(rule)
            if rule_type not in {"requires", "required"}:
                continue
            stats["requirementsAnalyzed"] += 1
            stats["requirementsRecognized"] += 1
            requirement_file_scope = _rule_file_scope(rule)
            if requirement_file_scope is not None:
                stats["requirementsSkippedFileScoped"] += 1
                record_requirement_skip("file_scoped_requirement")
                note_native_requires_diagnostic(
                    owner_ref, status="ignored", reason="file_scoped_requirement",
                    identity=f"file_scope={requirement_file_scope}",
                )
                if logger:
                    logger.info(
                        "Vortex file-scoped requires rule was not converted to a global MO2 mod priority: owner=%s file=%s",
                        owner_ref, requirement_file_scope,
                    )
                continue
            reference = _rule_reference(rule)
            target_profile_member = reference.get("mvtbTargetProfileMember")
            relationship_pointer, pointer_matches, all_pointer_matches = resolve_native_reference(rule)
            if (target_profile_member is False or len(pointer_matches) > 1
                    or (all_pointer_matches and not pointer_matches)
                    or (all_pointer_matches and all_pointer_matches != pointer_matches)):
                reason = ("ambiguous_target_profile_membership"
                          if len(pointer_matches) > 1 or all_pointer_matches != pointer_matches
                          else "target_not_in_active_profile")
                stats["requirementsSkippedTargetNotInActiveProfile"] += 1
                record_requirement_skip(reason)
                note_native_requires_diagnostic(
                    owner_ref, status="unresolved", reason=reason,
                    identity=(f"relationship_pointer={relationship_pointer or '-'};"
                              f"active_source_matches={len(pointer_matches)};"
                              f"all_source_matches={len(all_pointer_matches)}"),
                    candidate_refs=pointer_matches,
                )
                matcher.log_dependency_rule_trace(
                    logger, direction="Vortex -> MO2 requirements", owner=owner_ref,
                    owner_target=mapping.get(owner_ref), rule_type=rule_type,
                    relationship_pointer=relationship_pointer,
                    descriptor_state="rejected_by_active_source_profile_membership",
                    evaluated=False,
                )
                if logger:
                    logger.info(
                        "Vortex requires diagnostic: status=%s owner=%s owner_target=%s reference_id=%s active_source_matches=%d all_source_matches=%d",
                        reason, owner_ref, mapping.get(owner_ref), relationship_pointer or "<no-reference>",
                        len(pointer_matches), len(all_pointer_matches),
                    )
                continue

            descriptor, descriptor_state = matcher.rule_descriptor(rule)
            if descriptor is None:
                matcher.log_dependency_rule_trace(
                    logger, direction="Vortex -> MO2 requirements", owner=owner_ref,
                    owner_target=mapping.get(owner_ref), rule_type=rule_type,
                    relationship_pointer=relationship_pointer,
                    descriptor_state=descriptor_state, evaluated=False,
                )
                stats["requirementsSkippedMissingReference"] += 1
                record_requirement_skip("source_descriptor_unresolved")
                note_native_requires_diagnostic(
                    owner_ref, status="unresolved", reason="source_descriptor_unresolved",
                    identity=(f"descriptor_state={descriptor_state};"
                              f"relationship_pointer={relationship_pointer or '-'}"),
                )
                if logger:
                    logger.info(
                        "Vortex requires diagnostic: status=source_descriptor_unresolved owner=%s owner_target=%s descriptor_state=%s reference_id=%s",
                        owner_ref, mapping.get(owner_ref), descriptor_state, relationship_pointer or "<no-reference>",
                    )
                continue

            candidates = matcher.find_candidates(
                descriptor, logger=logger, target_label="Vortex requirement target",
                active_profile_keys=active_refs, mapped_target_keys=mapped_refs,
                native_reference=reference,
            )
            matcher.log_dependency_rule_trace(
                logger, direction="Vortex -> MO2 requirements", owner=owner_ref,
                owner_target=mapping.get(owner_ref), rule_type=rule_type,
                relationship_pointer=relationship_pointer, descriptor_state=descriptor_state,
                evaluated=True,
            )
            if len(candidates) != 1:
                if matcher.last_ambiguous or matcher.last_outcome == "ambiguous_matching_result":
                    stats["requirementsSkippedAmbiguousReference"] += 1
                    reason = "ambiguous_matching_result"
                elif matcher.last_outcome == "target_not_in_active_profile":
                    stats["requirementsSkippedTargetNotInActiveProfile"] += 1
                    reason = "target_not_in_active_profile"
                elif matcher.last_outcome == "target_not_transferred":
                    stats["requirementsSkippedTargetNotTransferred"] += 1
                    reason = "target_not_transferred"
                else:
                    stats["requirementsSkippedMissingReference"] += 1
                    reason = "source_descriptor_unresolved"
                record_requirement_skip(reason)
                candidate_refs = [
                    str(candidate[0]) for candidate in candidates
                    if isinstance(candidate, (list, tuple)) and candidate
                ]
                note_native_requires_diagnostic(
                    owner_ref, status="unresolved", reason=reason,
                    identity=(f"source_name={descriptor.get('name') or '-'};"
                              f"source_version={descriptor.get('version') or '-'};"
                              f"match_row={matcher.last_match_row};"
                              f"match_filters={matcher.last_match_filters}"),
                    candidate_refs=candidate_refs,
                )
                if logger:
                    logger.info(
                        "Vortex requires diagnostic: status=%s owner=%s owner_target=%s source_name=%r source_version=%r row=%s filters=%s",
                        reason, owner_ref, mapping.get(owner_ref), descriptor.get("name"),
                        descriptor.get("version"), matcher.last_match_row, matcher.last_match_filters,
                    )
                continue

            required_ref = str(candidates[0][0])
            resolved_pointer_ref = next(iter(pointer_matches)) if pointer_matches else None
            if resolved_pointer_ref is not None and required_ref != resolved_pointer_ref:
                stats["requirementsSkippedAmbiguousReference"] += 1
                record_requirement_skip("relationship_pointer_matching_identity_mismatch")
                note_native_requires_diagnostic(
                    owner_ref, status="unresolved",
                    reason="relationship_pointer_matching_identity_mismatch",
                    identity=(f"pointer_target={resolved_pointer_ref};"
                              f"matched_target={required_ref}"),
                    candidate_refs=[resolved_pointer_ref, required_ref],
                )
                if logger:
                    logger.warning(
                        "Vortex requires relationship was not used because configured matching disagreed with its active native pointer: owner=%s pointer_target=%s matched_target=%s",
                        owner_ref, resolved_pointer_ref, required_ref,
                    )
                continue
            if required_ref not in active_refs or required_ref not in matched_refs:
                reason = "target_not_in_active_profile" if required_ref not in active_refs else "target_not_transferred"
                if reason == "target_not_in_active_profile":
                    stats["requirementsSkippedTargetNotInActiveProfile"] += 1
                else:
                    stats["requirementsSkippedTargetNotTransferred"] += 1
                record_requirement_skip(reason)
                note_native_requires_diagnostic(
                    owner_ref, status="unresolved", reason=reason,
                    identity=f"required_target={required_ref}",
                    candidate_refs=[required_ref],
                )
                continue

            # Requirement target must precede the mod that declares it.
            # Self-requirements are retained as a detectable self-cycle.
            requirement_adjacency.setdefault(required_ref, set()).add(owner_ref)
            requirement_edge_reasons.setdefault((required_ref, owner_ref), set()).add("vortex_requires")
            if logger:
                logger.debug(
                    "Applied native Vortex requires base-order edge: required_source=%s required_target=%s requiring_source=%s requiring_target=%s",
                    required_ref, mapping.get(required_ref), owner_ref, mapping.get(owner_ref),
                )

    # Native Vortex Recommends are intentionally collected only from the
    # Vortex-native modRules array. They are soft ordering preferences, not
    # requirements, and general/Nexus recommendation metadata is not scanned.
    # If A recommends B, B is the preferred predecessor of A.
    native_recommends_edges: list[tuple[str, str]] = []
    for owner_ref in ref_order:
        record = mods_by_id.get(owner_ref)
        if not isinstance(record, dict):
            continue
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        rules = vortex.get("modRules") if isinstance(vortex.get("modRules"), list) else []
        for rule in rules:
            if not isinstance(rule, dict) or _rule_type(rule) != "recommends":
                continue
            stats["nativeVortexRecommendsRulesAnalyzed"] += 1
            reference = _rule_reference(rule)
            if _rule_file_scope(rule) is not None:
                stats["nativeVortexRecommendsSkippedFileScoped"] += 1
                stats["nativeVortexRecommendsDiagnostics"].append({
                    "ownerModRef": owner_ref, "status": "skipped",
                    "reason": "file_scoped_recommendation",
                })
                continue
            relationship_pointer, pointer_matches, all_pointer_matches = resolve_native_reference(rule)
            if reference.get("mvtbTargetProfileMember") is False:
                pointer_matches = set()
            if not relationship_pointer:
                stats["nativeVortexRecommendsSkippedMissingReference"] += 1
                reason = "missing_native_reference"
            elif (len(pointer_matches) > 1 or (all_pointer_matches and not pointer_matches)
                  or (all_pointer_matches and all_pointer_matches != pointer_matches)):
                if len(pointer_matches) > 1 or all_pointer_matches != pointer_matches:
                    stats["nativeVortexRecommendsSkippedAmbiguousReference"] += 1
                    reason = "ambiguous_native_reference"
                else:
                    stats["nativeVortexRecommendsSkippedTargetNotInActiveProfile"] += 1
                    reason = "target_not_in_active_profile"
            elif not pointer_matches:
                stats["nativeVortexRecommendsSkippedMissingReference"] += 1
                reason = "unresolved_native_reference"
            else:
                target_ref = next(iter(pointer_matches))
                if target_ref not in matched_refs:
                    stats["nativeVortexRecommendsSkippedTargetNotTransferred"] += 1
                    reason = "target_not_transferred"
                elif target_ref == owner_ref:
                    stats["nativeVortexRecommendsSkippedForCycle"] += 1
                    reason = "self_recommendation_cycle"
                else:
                    native_recommends_edges.append((target_ref, owner_ref))
                    stats["nativeVortexRecommendsRulesRecognized"] += 1
                    stats["nativeVortexRecommendsDiagnostics"].append({
                        "ownerModRef": owner_ref, "targetModRef": target_ref,
                        "status": "resolved", "reason": "native_vortex_recommends",
                    })
                    continue
            stats["nativeVortexRecommendsDiagnostics"].append({
                "ownerModRef": owner_ref, "referenceId": relationship_pointer,
                "status": "skipped", "reason": reason,
            })

    # Resolve every other supported declaration into the same requirement
    # graph. This resolver never modifies the source records or sidecar payloads.
    native_requires_corroboration = [
        {
            "source": "vortex_requires",
            "requiredModRef": required_ref,
            "requiringModRef": requiring_ref,
            "identity": "resolved_native_vortex_requires",
        }
        for required_ref, requiring_refs in requirement_adjacency.items()
        for requiring_ref in requiring_refs
    ]
    common_edges, common_report = resolve_profile_requirement_edges(
        mods_by_id, active_refs, matched_refs, str(game_id or ""), logger,
        enabled_plugin_names=enabled_plugin_names,
        game_master_names=game_master_names,
        corroborating_dependency_edges=native_requires_corroboration,
        corroborating_dependency_diagnostics=native_requires_diagnostics,
    )
    stats["commonRequirementResolution"] = common_report
    for report_item in common_report.get("records", []):
        if not isinstance(report_item, dict):
            continue
        source = str(report_item.get("source") or "")
        stats["requirementsAnalyzed"] += 1
        stats["requirementsRecognized"] += 1
        if source == "nexus_mod_page":
            stats["nexusModPageRequirementsAnalyzed"] += 1
        elif source == "nexus_file":
            stats["nexusFileRequirementsAnalyzed"] += 1
        elif source == "plugin_master":
            stats["pluginMasterRequirementsAnalyzed"] += 1
        reason = report_item.get("reason")
        if reason:
            record_requirement_skip(str(reason))
    for edge in common_edges:
        required_ref = str(edge.get("requiredModRef") or "")
        requiring_ref = str(edge.get("requiringModRef") or "")
        source = str(edge.get("source") or "common_requirement")
        if required_ref not in matched_refs or requiring_ref not in matched_refs:
            continue
        requirement_adjacency.setdefault(required_ref, set()).add(requiring_ref)
        requirement_edge_reasons.setdefault((required_ref, requiring_ref), set()).add(source)
        if source == "nexus_mod_page":
            stats["nexusModPageRequirementEdges"] += 1
        elif source == "nexus_file":
            stats["nexusFileRequirementEdges"] += 1
        elif source == "plugin_master":
            stats["pluginMasterRequirementEdges"] += 1
        if logger:
            logger.debug(
                "Applied common requirement edge: source=%s required_source=%s required_target=%s requiring_source=%s requiring_target=%s identity=%s",
                source, required_ref, mapping.get(required_ref), requiring_ref,
                mapping.get(requiring_ref), edge.get("identity"),
            )

    stats["nativeVortexRequiresEdges"] = sum(
        1 for reasons in requirement_edge_reasons.values() if "vortex_requires" in reasons
    )
    stats["requirementEdgesApplied"] = sum(len(targets) for targets in requirement_adjacency.values())
    requirement_participants = {
        ref for ref, targets in requirement_adjacency.items() if targets
    } | {
        target for targets in requirement_adjacency.values() for target in targets
    }
    requirement_group = [ref for ref in ref_order if ref in requirement_participants]
    non_requirement_group = [ref for ref in ref_order if ref not in requirement_participants]
    requirement_group_adjacency = {
        ref: set(target for target in requirement_adjacency.get(ref, set())
                 if target in requirement_participants)
        for ref in requirement_group
    }
    requirement_order, requirement_cycles = _stable_topological_order(
        requirement_group, requirement_group_adjacency,
    ) if requirement_group else ([], [])

    # The graph direction is required_mod -> mod_that_requires_it. Assign
    # every requires participant to a dependency depth in the condensed DAG:
    # level 1 has no prerequisites of its own; level 2 requires level 1; level
    # 3 requires level 2 (or an earlier level), and so on. SCCs are collapsed
    # before calculating depth so cycles remain stable and are not dropped.
    components = _strongly_connected_components(requirement_group, requirement_group_adjacency)
    component_of: dict[str, int] = {}
    component_order: dict[int, int] = {}
    requirement_group_order = {ref: index for index, ref in enumerate(requirement_group)}
    for component_idx, component in enumerate(components):
        for ref in component:
            component_of[ref] = component_idx
        component_order[component_idx] = min(requirement_group_order[ref] for ref in component)
    component_edges: dict[int, set[int]] = {idx: set() for idx in range(len(components))}
    component_parents: dict[int, set[int]] = {idx: set() for idx in range(len(components))}
    component_indegree: dict[int, int] = {idx: 0 for idx in range(len(components))}
    for source, targets in requirement_group_adjacency.items():
        source_component = component_of[source]
        for target in targets:
            target_component = component_of[target]
            if source_component == target_component or target_component in component_edges[source_component]:
                continue
            component_edges[source_component].add(target_component)
            component_parents[target_component].add(source_component)
            component_indegree[target_component] += 1

    ready_components: list[tuple[int, int]] = []
    for component_idx, indegree in component_indegree.items():
        if indegree == 0:
            heapq.heappush(ready_components, (component_order[component_idx], component_idx))
    component_levels: dict[int, int] = {idx: 1 for idx in range(len(components))}
    processed_components = 0
    while ready_components:
        _stable_index, component_idx = heapq.heappop(ready_components)
        processed_components += 1
        for target_component in sorted(
            component_edges[component_idx], key=lambda idx: component_order[idx],
        ):
            component_levels[target_component] = max(
                component_levels[target_component], component_levels[component_idx] + 1,
            )
            component_indegree[target_component] -= 1
            if component_indegree[target_component] == 0:
                heapq.heappush(
                    ready_components, (component_order[target_component], target_component),
                )
    if processed_components != len(components):
        # The SCC condensation graph must be acyclic. Keep a safe fallback if
        # an invariant is ever violated rather than losing any mapped mod.
        component_levels = {idx: 1 for idx in range(len(components))}

    requires_level_by_ref = {
        ref: component_levels[component_of[ref]] for ref in requirement_group
    }
    requires_levels: list[dict[str, Any]] = []
    for level in sorted(set(requires_level_by_ref.values())):
        refs_at_level = [ref for ref in requirement_order if requires_level_by_ref.get(ref) == level]
        requires_levels.append({
            "level": level,
            "modRefs": refs_at_level,
            "count": len(refs_at_level),
            "containsCycle": any(
                len(cycle) > 1 or any(ref in requirement_group_adjacency.get(ref, set()) for ref in cycle)
                for cycle in requirement_cycles
                if any(requires_level_by_ref.get(ref) == level for ref in cycle)
            ),
        })
    requirement_order = [
        ref for level in requires_levels for ref in level["modRefs"]
    ]
    dependency_root_order = [
        ref for ref in requirement_order if requires_level_by_ref.get(ref) == 1
    ]
    dependent_requirement_order = [
        ref for ref in requirement_order if requires_level_by_ref.get(ref, 1) > 1
    ]

    stats["requirementCycles"] = requirement_cycles
    stats["requiresParticipantMods"] = len(requirement_participants)
    stats["requiresGroupMods"] = len(requirement_group)
    stats["requiresDependencyRootMods"] = len(dependency_root_order)
    stats["requiresOtherParticipantMods"] = len(dependent_requirement_order)
    stats["requiresLevelByRef"] = requires_level_by_ref
    stats["requiresLevels"] = requires_levels
    stats["requiresLevelCount"] = len(requires_levels)
    stats["nonRequiresModsAppended"] = len(non_requirement_group)
    if requirement_cycles and logger:
        for cycle in requirement_cycles:
            logger.warning(
                "MO2 requirement cycle detected; preserving stable source order inside the cycle: %s",
                " -> ".join(cycle),
            )
    # Stage-one order is explicit: common requirement levels in ascending
    # order, then mods without a successfully resolved requirement relationship.
    # Stage two may subsequently correct this baseline when stronger Vortex
    # constraints require a different placement.
    ref_order = requirement_order + non_requirement_group
    order_index = {ref: index for index, ref in enumerate(ref_order)}
    matched_by_ref = {str(item.get("modRef") or ""): item for item in base}
    base = [matched_by_ref[ref] for ref in ref_order if ref in matched_by_ref]
    stats["orderBasis"] = (
        "common_requirements_hierarchical_levels_then_no_requirement_tail"
        if stats["requirementEdgesApplied"] else "common_requirements_empty_all_mods_stable_tail"
    )
    if logger:
        logger.info(
            "Vortex -> MO2 common requirement sort completed: active_mapped_mods=%d requirement_levels=%s level_1_roots=%d other_requirement_participants=%d requirement_group=%d no_requirement_appended=%d analyzed_declarations=%d unique_edges=%d native_vortex_requires_edges=%d nexus_page_edges=%d nexus_file_edges=%d plugin_master_edges=%d cycles=%d skipped=%s",
            len(ref_order), [(item["level"], item["count"]) for item in requires_levels],
            len(dependency_root_order), len(dependent_requirement_order),
            len(requirement_group), len(non_requirement_group),
            stats["requirementsAnalyzed"], stats["requirementEdgesApplied"],
            stats["nativeVortexRequiresEdges"], stats["nexusModPageRequirementEdges"],
            stats["nexusFileRequirementEdges"], stats["pluginMasterRequirementEdges"],
            len(requirement_cycles), stats["requirementSkipReasons"],
        )

    def apply_native_recommends_within_groups(
        groups: list[list[str]], stronger_graph: dict[str, set[str]],
        reason_map: dict[tuple[str, str], set[str]],
    ) -> list[list[str]]:
        """Apply native recommendations only as stable within-group tie-breaks.

        Requirement levels and explicit Before/After/file-winner Rule-Blocks
        define stronger groups. Recommendations may reorder mods inside one
        group, but may not move a mod across those existing group boundaries.
        """
        normalized_groups = [list(group) for group in groups if group]
        group_index = {
            ref: index for index, group in enumerate(normalized_groups) for ref in group
        }
        stronger_only_graph = {
            ref: set(targets) for ref, targets in stronger_graph.items()
        }
        recommendation_graph: dict[str, set[str]] = {ref: set() for ref in matched_refs}
        for predecessor, successor in native_recommends_edges:
            if predecessor not in group_index or successor not in group_index:
                continue
            predecessor_group = group_index[predecessor]
            successor_group = group_index[successor]
            if predecessor_group < successor_group:
                stats["nativeVortexRecommendsAlreadySatisfied"] += 1
                continue
            if predecessor_group > successor_group:
                stats["nativeVortexRecommendsOverriddenByStrongerConstraints"] += 1
                stats["nativeVortexRecommendsDiagnostics"].append({
                    "ownerModRef": successor, "targetModRef": predecessor,
                    "status": "skipped", "reason": "stronger_group_order",
                })
                continue
            # Existing stronger edges take precedence. Existing accepted
            # recommendations are tracked separately so recommendation cycles
            # are reported as such rather than as stronger-rule conflicts.
            if graph_has_path(stronger_only_graph, successor, predecessor):
                stats["nativeVortexRecommendsOverriddenByStrongerConstraints"] += 1
                stats["nativeVortexRecommendsDiagnostics"].append({
                    "ownerModRef": successor, "targetModRef": predecessor,
                    "status": "skipped", "reason": "opposed_by_stronger_constraint",
                })
                continue
            if graph_has_path(stronger_only_graph, predecessor, successor):
                stats["nativeVortexRecommendsAlreadySatisfied"] += 1
                continue
            if graph_has_path(recommendation_graph, predecessor, successor):
                stats["nativeVortexRecommendsAlreadySatisfied"] += 1
                continue
            if graph_has_path(recommendation_graph, successor, predecessor):
                stats["nativeVortexRecommendsSkippedForCycle"] += 1
                stats["nativeVortexRecommendsDiagnostics"].append({
                    "ownerModRef": successor, "targetModRef": predecessor,
                    "status": "skipped", "reason": "recommendation_cycle",
                })
                continue
            recommendation_graph.setdefault(predecessor, set()).add(successor)
            reason_map.setdefault((predecessor, successor), set()).add("vortex_recommends")
            stats["nativeVortexRecommendsEdgesApplied"] += 1

        # Merge accepted preferences only after all precedence/cycle checks so
        # a prior recommendation is never mistaken for a stronger native rule.
        for predecessor, successors in recommendation_graph.items():
            if successors:
                stronger_graph.setdefault(predecessor, set()).update(successors)

        sorted_groups: list[list[str]] = []
        for group in normalized_groups:
            members = set(group)
            local_graph = {
                ref: set(stronger_graph.get(ref, set())) & members for ref in group
            }
            sorted_group, _cycles = _stable_topological_order(group, local_graph)
            sorted_groups.append(sorted_group)
        if logger and (stats["nativeVortexRecommendsEdgesApplied"] or native_recommends_edges):
            logger.info(
                "Native Vortex Recommends applied as weak within-group preferences: analyzed=%d recognized=%d applied=%d already_satisfied=%d overridden_by_stronger=%d skipped_for_cycle=%d",
                stats["nativeVortexRecommendsRulesAnalyzed"],
                stats["nativeVortexRecommendsRulesRecognized"],
                stats["nativeVortexRecommendsEdgesApplied"],
                stats["nativeVortexRecommendsAlreadySatisfied"],
                stats["nativeVortexRecommendsOverriddenByStrongerConstraints"],
                stats["nativeVortexRecommendsSkippedForCycle"],
            )
        return sorted_groups

    if not enabled:
        # Native requires are the baseline ordering input, not the optional
        # before/after rule pass. Native Recommends are an even weaker tie-break
        # inside those already-established requirement-level groups.
        baseline_groups = [list(item["modRefs"]) for item in requires_levels]
        if non_requirement_group:
            baseline_groups.append(list(non_requirement_group))
        baseline_groups = apply_native_recommends_within_groups(
            baseline_groups, requirement_adjacency, {},
        )
        ordered_base_refs = [ref for group in baseline_groups for ref in group]
        matched_by_ref = {str(item.get("modRef") or ""): item for item in base}
        base = [matched_by_ref[ref] for ref in ordered_base_refs if ref in matched_by_ref]
        stats["orderBasis"] = (
            "common_requirements_hierarchical_levels_then_no_requirement_tail_explicit_rules_not_selected"
            if stats["requirementEdgesApplied"]
            else "common_requirements_empty_all_mods_stable_tail_explicit_rules_not_selected"
        )
        if stats["nativeVortexRecommendsRulesAnalyzed"]:
            stats["orderBasis"] += "_native_vortex_recommends_considered"
        if logger:
            logger.info(
                "Explicit Vortex before/after rules were not selected; common requirement and eligible native recommendation base sorting remain active: requirement_edges=%d recommendation_edges=%d requirement_levels=%d no_requirement_appended=%d",
                stats["requirementEdgesApplied"], stats["nativeVortexRecommendsEdgesApplied"],
                stats["requiresLevelCount"], stats["nonRequiresModsAppended"],
            )
        return base, stats

    def rule_descriptor_status(rule_value: dict[str, Any]) -> str:
        reference = _rule_reference(rule_value)
        return ("source_descriptor_enriched"
                if isinstance(reference.get("mvtbTargetDescriptor"), dict)
                else "rule_fields_extracted")

    def classify_missing_match(descriptor: dict[str, Any]) -> tuple[str, list[str]]:
        if matcher.last_ambiguous or matcher.last_outcome == "ambiguous_matching_result":
            return "ambiguous_matching_result", ["ambiguous_matching_result"]
        if matcher.last_outcome in {"target_not_in_active_profile", "target_not_transferred"}:
            return matcher.last_outcome, [matcher.last_outcome]
        name = str(descriptor.get("name") or "").strip()
        version = str(descriptor.get("version") or "").strip()
        archive = descriptor.get("archive") if isinstance(descriptor.get("archive"), dict) else {}
        archive_name = str(archive.get("fileName") or "").strip()
        archive_format = str(archive.get("format") or "").strip()
        statuses: list[str] = []
        has_name_version_row = any("name" in row and "version" in row for row in matcher.rows)
        has_archive_row = any("archive_filename" in row for row in matcher.rows)
        if has_name_version_row and not (name and version):
            statuses.append("source_descriptor_unresolved")
        elif has_name_version_row and name and version:
            statuses.append("name_version_mismatch")
        if has_archive_row and not (archive_name and archive_format):
            statuses.append("archive_filename_unavailable")
        if not statuses:
            statuses.append("source_descriptor_unresolved")
        primary = statuses[0]
        return primary, statuses

    for owner_ref in ref_order:
        record = mods_by_id.get(owner_ref)
        if not isinstance(record, dict):
            continue
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        rules = vortex.get("modRules") if isinstance(vortex.get("modRules"), list) else []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            stats["rulesAnalyzed"] += 1
            matcher.last_rule_descriptor_diagnostics = {}
            reference = _rule_reference(rule)
            target_profile_member = reference.pop("mvtbTargetProfileMember", None)
            rule_type = _rule_type(rule)
            if rule_type not in {"before", "after", "load_before", "load_after", "loadbefore", "loadafter"}:
                stats["rulesSkippedUnsupportedType"] += 1
                continue
            file_scope = _rule_file_scope(rule)
            if file_scope is not None:
                stats["rulesSkippedFileScoped"] += 1
                scoped_pointer, scoped_targets, _scoped_all_targets = resolve_native_reference(rule)
                if len(scoped_targets) == 1:
                    scoped_target = next(iter(scoped_targets))
                    if scoped_target in matched_refs and owner_ref in matched_refs and scoped_target != owner_ref:
                        file_scoped_rule_pairs.add(frozenset((owner_ref, scoped_target)))
                if logger:
                    logger.info(
                        "Vortex individual-file rule preserved as metadata; not flattened into global MO2 priority: owner=%s target=%s file=%s",
                        owner_ref, scoped_pointer or "<no-reference>", file_scope,
                    )
                continue

            stats["orderingRulesRecognized"] += 1
            relationship_pointer, pointer_matches, all_pointer_matches = resolve_native_reference(rule)
            pointer_is_known_inactive = bool(all_pointer_matches) and not pointer_matches
            pointer_is_ambiguous_across_versions = bool(all_pointer_matches) and all_pointer_matches != pointer_matches
            if (target_profile_member is False or len(pointer_matches) > 1
                    or pointer_is_known_inactive or pointer_is_ambiguous_across_versions):
                membership_state = (
                    "rejected_by_active_source_profile_membership"
                    if target_profile_member is False
                    else "rejected_ambiguous_active_source_profile_membership"
                )
                matcher.log_dependency_rule_trace(
                    logger, direction="Vortex -> MO2", owner=owner_ref,
                    owner_target=mapping.get(owner_ref), rule_type=rule_type,
                    relationship_pointer=relationship_pointer,
                    descriptor_state=membership_state,
                    evaluated=False,
                )
                stats["rulesSkippedTargetNotInActiveProfile"] += 1
                stats["rulesSkippedUnmappedTarget"] += 1
                stats["sourceDescriptorsUnresolved"] += 1
                reason = ("ambiguous_target_profile_membership"
                          if len(pointer_matches) > 1 or pointer_is_ambiguous_across_versions
                          else "target_not_in_active_profile")
                record_skip(reason)
                if logger:
                    logger.info(
                        "Vortex rule diagnostic: status=%s owner=%s owner_target=%s type=%s reference_id=%s active_source_matches=%d all_source_matches=%d; both rule endpoints must resolve to the selected active profile",
                        reason, owner_ref, mapping.get(owner_ref), rule_type,
                        relationship_pointer or "<no-reference>", len(pointer_matches), len(all_pointer_matches),
                    )
                continue
            # A known native relationship pointer must resolve to the same
            # active source record after configured matching. When a legacy or
            # descriptor-only rule has no resolvable pointer, the configured
            # matcher is still allowed to select exactly one active profile
            # member (including a versionless entry).
            resolved_source_target_ref = next(iter(pointer_matches)) if pointer_matches else None

            descriptor, descriptor_state = matcher.rule_descriptor(rule)
            if descriptor is None:
                matcher.log_dependency_rule_trace(
                    logger, direction="Vortex -> MO2", owner=owner_ref,
                    owner_target=mapping.get(owner_ref), rule_type=rule_type,
                    relationship_pointer=_reference_id(rule), descriptor_state=descriptor_state,
                    evaluated=False,
                )
                stats["rulesSkippedMissingReference"] += 1
                stats["sourceDescriptorsUnresolved"] += 1
                record_skip("source_descriptor_unresolved")
                if logger:
                    logger.info(
                        "Vortex rule diagnostic: status=source_descriptor_unresolved owner=%s owner_target=%s type=%s descriptor_state=%s source_reference_fields=%s rows=%s",
                        owner_ref, mapping.get(owner_ref), rule_type, descriptor_state,
                        sorted(_rule_reference(rule).keys()), matcher.rows,
                    )
                continue

            descriptor_status = rule_descriptor_status(rule)
            if descriptor_status == "source_descriptor_enriched":
                stats["sourceDescriptorsEnriched"] += 1
                if logger:
                    logger.debug(
                        "Vortex rule diagnostic: status=source_descriptor_enriched owner=%s type=%s name=%r version=%r archive=%r",
                        owner_ref, rule_type, descriptor.get("name"), descriptor.get("version"),
                        (descriptor.get("archive") or {}).get("fileName"),
                    )

            candidates = matcher.find_candidates(
                descriptor, logger=logger, target_label="Vortex rule source target",
                active_profile_keys=active_refs, mapped_target_keys=mapped_refs,
                native_reference=reference,
            )
            matcher.log_dependency_rule_trace(
                logger, direction="Vortex -> MO2", owner=owner_ref,
                owner_target=mapping.get(owner_ref), rule_type=rule_type,
                relationship_pointer=_reference_id(rule), descriptor_state=descriptor_state,
                evaluated=True,
            )
            if len(candidates) != 1:
                reason, statuses = classify_missing_match(descriptor)
                if reason == "ambiguous_matching_result":
                    stats["rulesSkippedAmbiguousReference"] += 1
                elif reason == "target_not_in_active_profile":
                    stats["rulesSkippedTargetNotInActiveProfile"] += 1
                    stats["rulesSkippedUnmappedTarget"] += 1
                elif reason == "target_not_transferred":
                    stats["rulesSkippedTargetNotTransferred"] += 1
                    stats["rulesSkippedUnmappedTarget"] += 1
                else:
                    stats["rulesSkippedMissingReference"] += 1
                for status in statuses:
                    record_skip(status)
                if "source_descriptor_unresolved" in statuses:
                    stats["sourceDescriptorsUnresolved"] += 1
                if logger:
                    logger.info(
                        "Vortex rule diagnostic: status=%s statuses=%s owner=%s owner_target=%s type=%s descriptor_status=%s descriptor_state=%s source_name=%r source_version=%r source_archive=%r active_profile_refs=%d mapped_active_refs=%d matched_row=%s matched_filters=%s row_diagnostics=%s",
                        reason, statuses, owner_ref, mapping.get(owner_ref), rule_type,
                        descriptor_status, descriptor_state, descriptor.get("name"),
                        descriptor.get("version"),
                        (descriptor.get("archive") or {}).get("fileName"),
                        len(active_refs), len(mapped_refs), matcher.last_match_row,
                        matcher.last_match_filters, matcher.last_row_diagnostics,
                    )
                continue

            reference_ref = str(candidates[0][0])
            if resolved_source_target_ref is not None and reference_ref != resolved_source_target_ref:
                stats["rulesSkippedUnmappedTarget"] += 1
                record_skip("relationship_pointer_matching_identity_mismatch")
                if logger:
                    logger.info(
                        "Vortex rule diagnostic: status=relationship_pointer_matching_identity_mismatch owner=%s relationship_target=%s configured_match=%s; configured rows may not rebind a resolvable active relationship to a different mod",
                        owner_ref, resolved_source_target_ref, reference_ref,
                    )
                continue
            if reference_ref not in matched_refs or reference_ref not in active_refs:
                # Defensive invariant: find_candidates already scopes candidates
                # to active profile members with a successful MO2 mapping.
                stats["rulesSkippedUnmappedTarget"] += 1
                reason = ("target_not_in_active_profile" if reference_ref not in active_refs
                          else "target_not_transferred")
                record_skip(reason)
                if logger:
                    logger.info(
                        "Vortex rule diagnostic: status=%s owner=%s reference_source=%s reference_target_mapped=%s",
                        reason, owner_ref, reference_ref, reference_ref in matched_refs,
                    )
                continue
            if reference_ref == owner_ref:
                adjacency[owner_ref].add(owner_ref)
                edge_reasons.setdefault((owner_ref, owner_ref), set()).add("vortex_before_after")
                continue
            # The MO2 left-pane display order is from lower to higher overwrite
            # priority. Therefore Vortex "A after B" means B appears first and A later;
            # Vortex "A before B" means A appears first and B later.
            if rule_type in {"after", "load_after", "loadafter"}:
                predecessor, successor = reference_ref, owner_ref
            else:
                predecessor, successor = owner_ref, reference_ref
            if logger:
                logger.debug(
                    "Applied Vortex->MO2 rule using shared Mod Matching: owner_source=%s owner_target=%s reference_source=%s reference_target=%s type=%s mo2_predecessor=%s mo2_successor=%s row=%s filters=%s",
                    owner_ref, mapping.get(owner_ref), reference_ref,
                    mapping.get(reference_ref), rule_type, predecessor, successor, matcher.last_match_row,
                    matcher.last_match_filters,
                )
            adjacency[predecessor].add(successor)
            edge_reasons.setdefault((predecessor, successor), set()).add("vortex_before_after")

    stats["orderingEdgesApplied"] = sum(len(targets) for targets in adjacency.values())

    # PASS 3: Translate the actual Vortex file winners (deployment manifest of the
    # active profile, otherwise fileOverrides) into a global MO2 edge only when
    # the two active mods share real staged files and one mod wins every shared
    # file. Mixed winners cannot be represented by one global
    # MO2 priority and are therefore retained as file-scoped metadata only.
    analysis = file_conflict_analysis if isinstance(file_conflict_analysis, dict) else {}
    file_pairs = analysis.get("pairs") if isinstance(analysis.get("pairs"), list) else []
    deployment_evidence_available = analysis.get("deploymentEvidenceAvailable") is True
    stats["fileConflictPairsAnalyzed"] = len(file_pairs)

    def log_file_pair(
        pair: dict[str, Any], result: str, *,
        winner_ref: str | None = None, loser_ref: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        left_name = str(pair.get("leftName") or pair.get("leftModRef") or pair.get("leftVortexModId") or "left")
        right_name = str(pair.get("rightName") or pair.get("rightModRef") or pair.get("rightVortexModId") or "right")
        log_order_pair_decision(
            logger, source="vortex-to-mo2-file-winner",
            left=left_name, right=right_name,
            winner=mapping.get(winner_ref) if winner_ref else None,
            loser=mapping.get(loser_ref) if loser_ref else None,
            shared_path_count=pair.get("sharedFileCount", 0),
            shared_paths=pair.get("sampleFiles", []), result=result,
            evidence=detail or {
                "leftWins": pair.get("leftWinsCount", 0),
                "rightWins": pair.get("rightWinsCount", 0),
                "bothOverride": pair.get("bothOverrideCount", 0),
                "unresolved": pair.get("unresolvedCount", 0),
            },
        )

    for pair in file_pairs:
        if not isinstance(pair, dict):
            continue
        # Transfer packages name package refs; direct state data uses Vortex keys.
        left_key = str(pair.get("leftModRef") or pair.get("leftVortexModId") or "").strip()
        right_key = str(pair.get("rightModRef") or pair.get("rightVortexModId") or "").strip()
        left_refs = ({left_key} & active_refs if pair.get("leftModRef")
                     else active_vortex_key_to_refs.get(left_key, set()))
        right_refs = ({right_key} & active_refs if pair.get("rightModRef")
                      else active_vortex_key_to_refs.get(right_key, set()))
        if not pair.get("inventoryComplete"):
            stats["fileConflictPairsIncompleteInventory"] += 1
            log_file_pair(pair, "skipped_incomplete_inventory", detail={"scanWarnings": pair.get("scanWarnings", [])})
            continue
        if len(left_refs) != 1 or len(right_refs) != 1:
            stats["fileConflictPairsSkippedInactiveOrUnmapped"] += 1
            log_file_pair(pair, "skipped_inactive_or_unmapped_endpoint", detail={
                "activeLeftReferences": len(left_refs), "activeRightReferences": len(right_refs),
            })
            continue
        left_ref, right_ref = next(iter(left_refs)), next(iter(right_refs))
        if (left_ref == right_ref or left_ref not in matched_refs or right_ref not in matched_refs
                or left_ref not in active_refs or right_ref not in active_refs):
            stats["fileConflictPairsSkippedInactiveOrUnmapped"] += 1
            log_file_pair(pair, "skipped_ineligible_or_duplicate_endpoint")
            continue
        if frozenset((left_ref, right_ref)) in file_scoped_rule_pairs:
            stats["fileConflictPairsMixedWinners"] += 1
            log_file_pair(pair, "retained_as_file_scoped_rule")
            continue

        winner_evidence, evidence_source = select_explicit_file_winner_evidence(
            pair, deployment_evidence_available=deployment_evidence_available,
        )
        if winner_evidence.get("status") == "invalid":
            stats["fileConflictPairsUnresolved"] += 1
            log_file_pair(pair, "invalid_or_inconsistent_evidence", detail=winner_evidence)
            if logger:
                logger.warning(
                    "Vortex file conflict evidence is invalid and was not converted: status=%s left=%s right=%s",
                    winner_evidence.get("reason"), pair.get("leftName") or left_key,
                    pair.get("rightName") or right_key,
                )
            continue
        if winner_evidence.get("status") == "mixed":
            stats["fileConflictPairsMixedWinners"] += 1
            log_file_pair(pair, "mixed_or_double_override", detail=winner_evidence)
            if logger:
                logger.warning(
                    "Vortex file conflict cannot become one global MO2 priority: status=mixed_or_double_override left=%s right=%s shared=%d left_wins=%d right_wins=%d both=%d",
                    pair.get("leftName") or left_key, pair.get("rightName") or right_key,
                    winner_evidence.get("sharedFileCount", 0),
                    winner_evidence.get("leftWinsCount", 0),
                    winner_evidence.get("rightWinsCount", 0),
                    winner_evidence.get("bothOverrideCount", 0),
                )
            continue
        if winner_evidence.get("status") == "unresolved":
            stats["fileConflictPairsUnresolved"] += 1
            log_file_pair(pair, "no_explicit_file_winner", detail=winner_evidence)
            continue
        if winner_evidence.get("status") not in {"resolved", "partial"}:
            stats["fileConflictPairsIncompleteInventory"] += 1
            log_file_pair(pair, "unsupported_or_incomplete_winner_evidence", detail=winner_evidence)
            continue

        shared = winner_evidence["sharedFileCount"]
        left_wins = winner_evidence["leftWinsCount"]
        right_wins = winner_evidence["rightWinsCount"]
        unresolved = winner_evidence["unresolvedCount"]
        candidate_winner = left_ref if winner_evidence.get("winnerSide") == "left" else right_ref

        # Existing explicit global rules are stronger than file override data.
        # They may supply the winner for unmarked files, but a disagreement
        # between the global rule and any file-specific winner is non-representable.
        explicit_left_wins = graph_has_path(adjacency, right_ref, left_ref)
        explicit_right_wins = graph_has_path(adjacency, left_ref, right_ref)
        if explicit_left_wins and explicit_right_wins:
            stats["fileConflictPairsMixedWinners"] += 1
            log_file_pair(pair, "skipped_global_rule_cycle", detail={
                **winner_evidence, "explicitLeftWins": True, "explicitRightWins": True,
            })
            if logger:
                logger.warning(
                    "Vortex file conflict not converted: status=global_rule_cycle left=%s right=%s",
                    pair.get("leftName") or left_key, pair.get("rightName") or right_key,
                )
            continue
        global_winner = left_ref if explicit_left_wins else (right_ref if explicit_right_wins else None)
        if unresolved and global_winner is None:
            stats["fileConflictPairsUnresolved"] += 1
            log_file_pair(pair, "unresolved_shared_files", detail={
                **winner_evidence, "explicitGlobalWinner": None,
            })
            continue
        if global_winner is not None and global_winner != candidate_winner:
            stats["fileConflictPairsMixedWinners"] += 1
            log_file_pair(pair, "file_winner_conflicts_with_global_rule",
                          winner_ref=candidate_winner, loser_ref=(right_ref if candidate_winner == left_ref else left_ref),
                          detail={**winner_evidence, "explicitGlobalWinner": mapping.get(global_winner)})
            if logger:
                logger.warning(
                    "Vortex file conflict not flattened: status=file_override_conflicts_with_global_rule file_winner=%s global_winner=%s left=%s right=%s",
                    pair.get("leftName") if candidate_winner == left_ref else pair.get("rightName"),
                    pair.get("leftName") if global_winner == left_ref else pair.get("rightName"),
                    pair.get("leftName") or left_key, pair.get("rightName") or right_key,
                )
            continue
        if global_winner is not None:
            stats["fileConflictPairsConfirmedByGlobalRules"] += 1
            log_file_pair(pair, "confirmed_by_explicit_global_rule",
                          winner_ref=candidate_winner, loser_ref=(right_ref if candidate_winner == left_ref else left_ref),
                          detail=winner_evidence)
            continue

        loser_ref = right_ref if candidate_winner == left_ref else left_ref
        adjacency.setdefault(loser_ref, set()).add(candidate_winner)
        edge_reasons.setdefault((loser_ref, candidate_winner), set()).add(
            "vortex_deployed_file_winner" if evidence_source == "deployment" else "vortex_file_override"
        )
        stats["fileConflictPairsApplied"] += 1
        if evidence_source == "deployment":
            stats["fileConflictPairsAppliedFromDeployment"] += 1
        stats["fileConflictEdgesApplied"] += 1
        log_file_pair(pair, "applied_to_mo2_priority", winner_ref=candidate_winner, loser_ref=loser_ref,
                      detail=winner_evidence)

    # PASS 4: Keep all explicit and file-derived edges as strong constraints.
    # Add each requires edge as a weak preference only if it does not create a
    # cycle with a stronger constraint already accepted.
    stats["orderingEdgesApplied"] = sum(
        1 for reasons in edge_reasons.values() if "vortex_before_after" in reasons
    )
    combined_adjacency: dict[str, set[str]] = {
        ref: set(targets) for ref, targets in adjacency.items()
    }
    requirement_edges = [
        (predecessor, successor)
        for predecessor, successors in requirement_adjacency.items()
        for successor in successors
    ]
    requirement_edges.sort(key=lambda edge: (
        order_index.get(edge[0], 10**9), order_index.get(edge[1], 10**9),
        edge[0].casefold(), edge[1].casefold(),
    ))
    for predecessor, successor in requirement_edges:
        if predecessor == successor or graph_has_path(combined_adjacency, successor, predecessor):
            stats["requirementsOverriddenByStrongerConstraints"] += 1
            stats["requirementsSkippedForCycle"] += 1
            if logger:
                logger.info(
                    "Requirement preference skipped because it conflicts with a stronger dependency or would create a cycle: required=%s dependent=%s",
                    mapping.get(predecessor), mapping.get(successor),
                )
            continue
        combined_adjacency.setdefault(predecessor, set()).add(successor)
        edge_reasons.setdefault((predecessor, successor), set()).update(
            requirement_edge_reasons.get((predecessor, successor), {"vortex_requires"})
        )
        stats["requirementsRetainedAfterStrongConstraints"] += 1

    strong_cycles = _stable_topological_order(ref_order, adjacency)[1]
    stats["cycles"] = strong_cycles
    stats["explicitDependencyCorrections"] = sum(
        1 for predecessor, successors in adjacency.items()
        for successor in successors
        if order_index.get(predecessor, 0) > order_index.get(successor, 0)
    )
    ordered_refs, _combined_cycles = _stable_topological_order(ref_order, combined_adjacency)
    if strong_cycles and logger:
        for cycle in strong_cycles:
            logger.warning(
                "Conflicting strong Vortex before/after or file-override constraints detected; preserving stable baseline order inside the cycle: %s",
                " -> ".join(cycle),
            )

    # Rule-Blocks represent the directed "after" depth along explicit Vortex
    # before/after edges. A successor inherits the effective requirement level
    # of its predecessor, even when its native requirement level differs.
    # This lets a level-2 mod that must follow a level-3 mod join that level-3
    # sequence; if its predecessor is already in Block 1, it becomes Block 2.
    native_requirement_refs = {
        ref for ref, level in requires_level_by_ref.items() if level is not None
    }
    active_rule_refs = set(ordered_refs)
    rule_predecessors: dict[str, set[str]] = {
        ref: set() for ref in active_rule_refs
    }
    same_level_rule_edge_count = 0
    same_level_rule_participants: set[str] = set()
    cross_level_rule_edge_count = 0
    cross_level_rule_participants: set[str] = set()
    no_requirement_rule_edge_count = 0
    no_requirement_rule_participants: set[str] = set()
    for (predecessor, successor), reasons in edge_reasons.items():
        if "vortex_before_after" not in reasons:
            continue
        if predecessor not in active_rule_refs or successor not in active_rule_refs:
            continue
        if predecessor == successor:
            continue
        rule_predecessors.setdefault(successor, set()).add(predecessor)
        if predecessor not in native_requirement_refs or successor not in native_requirement_refs:
            if successor not in native_requirement_refs:
                no_requirement_rule_edge_count += 1
                no_requirement_rule_participants.add(successor)
        elif requires_level_by_ref.get(predecessor) == requires_level_by_ref.get(successor):
            same_level_rule_edge_count += 1
            same_level_rule_participants.add(successor)
        else:
            cross_level_rule_edge_count += 1
            cross_level_rule_participants.add(successor)

    # A strong cycle has no meaningful "after" depth. Ignore the cyclic
    # before/after links for visual block assignment and retain the stable
    # topological fallback already selected above.
    cyclic_rule_edges: set[tuple[str, str]] = set()
    for cycle in strong_cycles:
        cycle_members = set(cycle)
        for predecessor in cycle_members:
            for successor in cycle_members:
                if "vortex_before_after" in edge_reasons.get((predecessor, successor), set()):
                    cyclic_rule_edges.add((predecessor, successor))

    # Requirement edges must propagate an effective level as well: when a mod
    # is promoted by an explicit Vortex ordering rule, its dependants cannot
    # remain at their old native level in front of that promoted predecessor.
    requirement_edge_reasons = {
        "vortex_requires", "nexus_mod_page", "nexus_file", "plugin_master",
    }
    requirement_predecessors: dict[str, set[str]] = {
        ref: set() for ref in active_rule_refs
    }
    for predecessor, successors in combined_adjacency.items():
        for successor in successors:
            reasons = edge_reasons.get((predecessor, successor), set())
            if reasons.intersection(requirement_edge_reasons):
                requirement_predecessors.setdefault(successor, set()).add(predecessor)

    display_level_by_ref: dict[str, int] = {}
    rule_depth_by_ref: dict[str, int] = {}
    cross_level_parent_conflicts = 0
    for ref in ordered_refs:
        if ref not in native_requirement_refs:
            continue
        native_level = int(requires_level_by_ref[ref])

        # The effective dependency floor is the maximum of the native level
        # and one level beyond every retained requirement predecessor's
        # effective level. This propagates explicit promotions downstream.
        effective_requirement_level = native_level
        for predecessor in requirement_predecessors.get(ref, set()):
            predecessor_level = display_level_by_ref.get(predecessor)
            if predecessor_level is not None:
                effective_requirement_level = max(
                    effective_requirement_level, predecessor_level + 1,
                )

        candidates: list[tuple[str, int, int]] = []
        for predecessor in rule_predecessors.get(ref, set()):
            if (predecessor, ref) in cyclic_rule_edges:
                continue
            if predecessor not in display_level_by_ref:
                continue
            candidates.append((
                predecessor, display_level_by_ref[predecessor],
                rule_depth_by_ref[predecessor],
            ))
        if not candidates:
            display_level_by_ref[ref] = effective_requirement_level
            rule_depth_by_ref[ref] = 0
            continue

        candidate_levels = {candidate[1] for candidate in candidates}
        if len(candidate_levels) > 1:
            cross_level_parent_conflicts += 1
            # Conflicting incoming rules from different effective levels
            # cannot be represented by one separator group. Prefer the
            # deepest established chain among the highest effective levels.
        highest_predecessor_level = max(candidate[1] for candidate in candidates)

        # If the requirement floor already places this mod in a later level,
        # that hierarchy satisfies the explicit before/after edge. Otherwise
        # keep it in the latest predecessor's level and advance its Rule-Block.
        if effective_requirement_level > highest_predecessor_level:
            display_level_by_ref[ref] = effective_requirement_level
            rule_depth_by_ref[ref] = 0
            continue

        chosen_level = highest_predecessor_level
        chosen_depth = max(
            depth for _predecessor, level, depth in candidates
            if level == chosen_level
        )
        display_level_by_ref[ref] = chosen_level
        rule_depth_by_ref[ref] = chosen_depth + 1

    # Mods without a resolved requirement level stay in the dedicated tail
    # category, but they still participate in directed before/after chains.
    # Their block depth follows the deepest already-positioned predecessor;
    # this also handles a no-requires mod that follows a numbered requirement
    # block without incorrectly assigning it a numeric requirement level.
    no_requirement_refs = [ref for ref in ordered_refs if ref not in native_requirement_refs]
    no_requirement_rule_depth_by_ref: dict[str, int] = {}
    for ref in no_requirement_refs:
        predecessor_depths: list[int] = []
        for predecessor in rule_predecessors.get(ref, set()):
            if (predecessor, ref) in cyclic_rule_edges:
                continue
            if predecessor in rule_depth_by_ref:
                predecessor_depths.append(rule_depth_by_ref[predecessor])
            elif predecessor in no_requirement_rule_depth_by_ref:
                predecessor_depths.append(no_requirement_rule_depth_by_ref[predecessor])
        no_requirement_rule_depth_by_ref[ref] = (
            max(predecessor_depths) + 1 if predecessor_depths else 0
        )

    level_values = sorted(set(display_level_by_ref.values()))
    runs: list[dict[str, Any]] = []
    for level in level_values:
        level_refs = [
            ref for ref in ordered_refs if display_level_by_ref.get(ref) == level
        ]
        if not level_refs:
            continue
        base_refs = [ref for ref in level_refs if rule_depth_by_ref.get(ref, 0) == 0]
        if base_refs:
            runs.append({
                "level": level, "refs": base_refs, "rule_block": None,
                "is_rule_block": False, "stable_index": 0,
            })
        max_depth = max((rule_depth_by_ref.get(ref, 0) for ref in level_refs), default=0)
        for depth in range(1, max_depth + 1):
            block_refs = [ref for ref in level_refs if rule_depth_by_ref.get(ref) == depth]
            if not block_refs:
                continue
            runs.append({
                "level": level, "refs": block_refs, "rule_block": depth,
                "is_rule_block": True, "stable_index": depth,
            })

    # Mods without a resolved requirement level remain in the tail category.
    # Split that category only when directed before/after rules require it.
    no_requirement_base_refs = [
        ref for ref in no_requirement_refs
        if no_requirement_rule_depth_by_ref.get(ref, 0) == 0
    ]
    if no_requirement_base_refs:
        runs.append({
            "level": None, "refs": no_requirement_base_refs, "rule_block": None,
            "is_rule_block": False,
            "stable_index": 0,
        })
    no_requirement_max_depth = max(
        no_requirement_rule_depth_by_ref.values(), default=0,
    )
    for depth in range(1, no_requirement_max_depth + 1):
        block_refs = [
            ref for ref in no_requirement_refs
            if no_requirement_rule_depth_by_ref.get(ref, 0) == depth
        ]
        if not block_refs:
            continue
        runs.append({
            "level": None, "refs": block_refs, "rule_block": depth,
            "is_rule_block": True, "stable_index": depth,
        })

    # Native Recommends are deliberately weaker than all current grouping
    # constraints. They may sort mods inside an established requirement or
    # Rule-Block run, but cannot move mods across those runs.
    runs = [dict(run, refs=refs) for run, refs in zip(
        runs,
        apply_native_recommends_within_groups(
            [list(run["refs"]) for run in runs], combined_adjacency, edge_reasons,
        ),
    )]

    # Separator groups are a visual layer over the real mod graph. Preserve
    # all retained constraints and split only groups that participate in an
    # artificial cycle created by projecting several mods onto one separator.
    runs, grouping_diagnostics = _order_and_split_separator_runs(
        runs, combined_adjacency,
    )
    grouping_run_blocked_groups = grouping_diagnostics["blockedRuns"]
    stats["requirementLevelGroupingSplitGroups"] = grouping_diagnostics["splitOriginalGroups"]
    stats["requirementLevelGroupingSplitModRuns"] = grouping_diagnostics["splitModRuns"]
    stats["requirementLevelGroupingRefinedCycles"] = grouping_diagnostics["refinedCycleCount"]
    stats["requirementLevelGroupingResidualCycles"] = grouping_diagnostics["residualCycleRuns"]
    stats["requirementLevelGroupingBlockedGroups"] = ([
        [
            {
                "level": run["level"],
                "ruleBlock": run["rule_block"],
                "modRefs": list(run["refs"]),
            }
            for run in grouping_run_blocked_groups
        ]
    ] if grouping_run_blocked_groups else [])

    grouped_refs = [ref for run in runs for ref in run["refs"]]
    grouped_position = {ref: index for index, ref in enumerate(grouped_refs)}
    separator_group_by_ref = {
        ref: index for index, run in enumerate(runs) for ref in run["refs"]
    }
    stats["requiresLevelSeparatorGroupByRef"] = separator_group_by_ref
    stats["requirementLevelGroupingRunOrder"] = [
        {
            "level": run["level"],
            "ruleBlock": run["rule_block"],
            "modRefs": list(run["refs"]),
            "splitFromGroup": bool(run.get("split_from_group")),
        }
        for run in runs
    ]

    # Store block numbers for every before/after successor. Ordinary mods
    # that remain at depth 0 have no Rule-Block ID.
    requirement_block_by_ref: dict[str, int] = {}
    no_requirement_block_by_ref: dict[str, int] = {}
    for run in runs:
        level = run["level"]
        if not run.get("is_rule_block"):
            continue
        block_number = int(run["rule_block"])
        target = no_requirement_block_by_ref if level is None else requirement_block_by_ref
        for ref in run["refs"]:
            target[ref] = block_number

    stats["requiresDisplayLevelByRef"] = dict(display_level_by_ref)
    stats["requiresLevelBlockByRef"] = requirement_block_by_ref
    stats["requiresLevelGroupOrderByRef"] = {
        ref: index for index, run in enumerate(runs) for ref in run["refs"]
    }
    stats["requiresNoRequirementBlockByRef"] = no_requirement_block_by_ref
    stats["noRequirementBeforeAfterRuleEdges"] = no_requirement_rule_edge_count
    stats["noRequirementBeforeAfterRuleParticipantMods"] = len(no_requirement_rule_participants)
    stats["noRequirementBeforeAfterRuleBlocks"] = no_requirement_max_depth
    stats["sameLevelBeforeAfterRuleEdges"] = same_level_rule_edge_count
    stats["sameLevelBeforeAfterRuleParticipantMods"] = len(same_level_rule_participants)
    stats["sameLevelBeforeAfterRuleBlocks"] = max(
        (rule_depth_by_ref.get(ref, 0) for ref in same_level_rule_participants),
        default=0,
    )
    stats["crossLevelBeforeAfterRuleEdges"] = cross_level_rule_edge_count
    stats["crossLevelBeforeAfterRuleParticipantMods"] = len(cross_level_rule_participants)
    stats["crossLevelBeforeAfterRuleBlocks"] = max(
        (rule_depth_by_ref.get(ref, 0) for ref in cross_level_rule_participants),
        default=0,
    )
    stats["crossLevelBeforeAfterRuleMovedMods"] = sum(
        1 for ref, level in display_level_by_ref.items()
        if requires_level_by_ref.get(ref) != level
    )
    stats["crossLevelBeforeAfterRuleGroupingConflicts"] = cross_level_parent_conflicts

    grouping_overrides: list[dict[str, Any]] = []
    for predecessor, successors in combined_adjacency.items():
        for successor in successors:
            if (predecessor in grouped_position and successor in grouped_position
                    and grouped_position[predecessor] > grouped_position[successor]):
                reasons = sorted(edge_reasons.get((predecessor, successor), {"dependency"}))
                grouping_overrides.append({
                    "predecessorModRef": predecessor,
                    "successorModRef": successor,
                    "predecessorLevel": requires_level_by_ref.get(predecessor),
                    "successorLevel": requires_level_by_ref.get(successor),
                    "predecessorDisplayLevel": display_level_by_ref.get(predecessor),
                    "successorDisplayLevel": display_level_by_ref.get(successor),
                    "predecessorRuleBlock": (
                        requirement_block_by_ref.get(predecessor)
                        if requires_level_by_ref.get(predecessor) is not None
                        else no_requirement_block_by_ref.get(predecessor)
                    ),
                    "successorRuleBlock": (
                        requirement_block_by_ref.get(successor)
                        if requires_level_by_ref.get(successor) is not None
                        else no_requirement_block_by_ref.get(successor)
                    ),
                    "reasons": reasons,
                })
    grouping_overrides.sort(key=lambda item: (
        str(item["successorModRef"]).casefold(),
        str(item["predecessorModRef"]).casefold(),
    ))
    stats["requirementLevelGroupingApplied"] = True
    stats["requirementLevelGroupingOverriddenEdges"] = len(grouping_overrides)
    stats["beforeAfterEdgesOverriddenByRequirementLevelGrouping"] = sum(
        "vortex_before_after" in item["reasons"] for item in grouping_overrides
    )
    stats["fileOverrideEdgesOverriddenByRequirementLevelGrouping"] = sum(
        any(reason in {"vortex_file_override", "vortex_deployed_file_winner"} for reason in item["reasons"])
        for item in grouping_overrides
    )
    stats["requirementEdgesOverriddenByRequirementLevelGrouping"] = sum(
        any(reason in {"vortex_requires", "nexus_mod_page", "nexus_file", "plugin_master"}
            for reason in item["reasons"])
        for item in grouping_overrides
    )
    stats["requirementLevelGroupingOverrides"] = grouping_overrides
    if logger:
        logger.info(
            "MO2 Vortex before/after rule-block assignment: requirement_levels=%d same_level_edges=%d same_level_successors=%d same_level_max_block=%d cross_level_edges=%d cross_level_successors=%d cross_level_moved=%d cross_level_parent_conflicts=%d groups=%d",
            len(requires_levels), stats["sameLevelBeforeAfterRuleEdges"],
            stats["sameLevelBeforeAfterRuleParticipantMods"],
            stats["sameLevelBeforeAfterRuleBlocks"],
            stats["crossLevelBeforeAfterRuleEdges"],
            stats["crossLevelBeforeAfterRuleParticipantMods"],
            stats["crossLevelBeforeAfterRuleMovedMods"],
            stats["crossLevelBeforeAfterRuleGroupingConflicts"], len(runs),
        )
    if stats.get("requirementLevelGroupingSplitGroups") and logger:
        logger.info(
            "Refined cyclic MO2 separator groups without discarding mod-level constraints: split_groups=%d split_mod_runs=%d refined_cycles=%d residual_cycles=%d",
            stats["requirementLevelGroupingSplitGroups"],
            stats["requirementLevelGroupingSplitModRuns"],
            stats["requirementLevelGroupingRefinedCycles"],
            len(stats["requirementLevelGroupingResidualCycles"]),
        )
    if grouping_overrides and logger:
        logger.warning(
            "Final MO2 separator grouping could not preserve all graph constraints: overridden_edges=%d before_after=%d file_override=%d requirement=%d blocked_groups=%d; remaining conflicts are listed with native/effective levels and Rule-Block numbers in requirementLevelGroupingOverrides",
            len(grouping_overrides),
            stats["beforeAfterEdgesOverriddenByRequirementLevelGrouping"],
            stats["fileOverrideEdgesOverriddenByRequirementLevelGrouping"],
            stats["requirementEdgesOverriddenByRequirementLevelGrouping"],
            len(grouping_run_blocked_groups),
        )

    ordered_refs = grouped_refs
    matched_by_ref = {str(item.get("modRef") or ""): item for item in base}
    ordered = [matched_by_ref[ref] for ref in ordered_refs if ref in matched_by_ref]
    if stats["fileConflictPairsApplied"]:
        stats["orderBasis"] = "common_requirement_levels_then_before_after_and_file_winner_rules"
    elif stats["orderingEdgesApplied"] and stats["requirementEdgesApplied"]:
        stats["orderBasis"] = (
            "vortex_before_after_corrected_common_requirement_level_baseline_cycle_stable"
            if strong_cycles else "vortex_before_after_corrected_common_requirement_level_baseline"
        )
    elif stats["orderingEdgesApplied"]:
        stats["orderBasis"] = "vortex_before_after_rules_from_common_requirement_level_baseline"
    elif stats["requirementEdgesApplied"]:
        stats["orderBasis"] = "common_requirement_hierarchical_levels_then_no_requirement_tail"
    else:
        stats["orderBasis"] = "common_requirement_empty_all_mods_stable_tail"
    if stats["nativeVortexRecommendsEdgesApplied"]:
        stats["orderBasis"] += "_native_vortex_recommends_soft_preferences"
    if grouping_overrides:
        stats["orderBasisBeforeLevelGrouping"] = stats["orderBasis"]
        stats["orderBasis"] = f"{stats['orderBasis']}_then_strict_requirement_level_grouping"

    # Explain each resulting MO2 placement with the constraints that put its
    # incoming predecessors before it. This is written to the transfer log so a
    # user can audit why each mod received its final priority position.
    ordered_index = {ref: index for index, ref in enumerate(ordered_refs, start=1)}
    reason_records: list[dict[str, Any]] = []
    incoming_by_ref: dict[str, list[tuple[str, str]]] = {ref: [] for ref in ordered_refs}
    for predecessor, successors in combined_adjacency.items():
        for successor in successors:
            reason_label = "+".join(sorted(edge_reasons.get((predecessor, successor), {"dependency"})))
            incoming_by_ref.setdefault(successor, []).append((predecessor, reason_label))
    for ref in ordered_refs:
        source_record = mods_by_id.get(ref) if isinstance(mods_by_id.get(ref), dict) else {}
        source_name = str(source_record.get("name") or ref)
        target_name = mapping.get(ref) or source_name
        incoming = sorted(
            incoming_by_ref.get(ref, []),
            key=lambda item: (ordered_index.get(item[0], 0), item[0].casefold()),
        )
        reason_text = (", ".join(
            f"{mapping.get(predecessor, predecessor)} ({reason})"
            for predecessor, reason in incoming
        ) if incoming else "stable source-order tie-break")
        record = {
            "position": ordered_index[ref], "sourceMod": source_name,
            "targetMod": target_name, "predecessors": [
                {
                    "modRef": predecessor,
                    "reason": reason,
                    "isEarlierInFinalOrder": ordered_index.get(predecessor, 10**9) < ordered_index[ref],
                    "overriddenByRequirementLevelGrouping": ordered_index.get(predecessor, 10**9) > ordered_index[ref],
                }
                for predecessor, reason in incoming
            ],
        }
        reason_records.append(record)
        if logger:
            logger.debug(
                "MO2 priority decision: priority_position=%d source_mod=%s target_mod=%s reason=%s",
                ordered_index[ref], source_name, target_name, reason_text,
            )
    stats["priorityOrderReasons"] = reason_records
    log_order_scan_summary(
        logger, source="vortex-to-mo2-file-winner", status=str(analysis.get("status") or "not_available"),
        inventories_scanned=int(analysis.get("scannedMods") or 0),
        pairs_considered=stats["fileConflictPairsAnalyzed"],
        pairs_applied=stats["fileConflictEdgesApplied"],
        pairs_confirmed=stats["fileConflictPairsConfirmedByGlobalRules"],
        pairs_skipped=stats["fileConflictPairsMixedWinners"] + stats["fileConflictPairsSkippedInactiveOrUnmapped"],
        pairs_unresolved=stats["fileConflictPairsUnresolved"] + stats["fileConflictPairsIncompleteInventory"],
    )

    if logger:
        logger.info(
            "Vortex priority sort completed: mods=%d requirement_edges=%d native_requires_edges=%d native_recommends_edges=%d native_recommends_overridden=%d native_recommends_cycles=%d nexus_page_edges=%d nexus_file_edges=%d plugin_master_edges=%d dependency_roots_at_top=%d other_requirement_participants=%d requirement_group=%d no_requirement_appended=%d retained_requirements=%d overridden_requirements=%d skipped_requirements_for_cycle=%d before_after_edges=%d file_conflict_pairs=%d file_conflict_edges=%d file_pairs_mixed=%d file_pairs_unresolved=%d file_pairs_incomplete=%d file_pairs_unmapped=%d strong_cycles=%d level_grouping_overrides=%d order_basis=%s",
            len(ordered), stats["requirementEdgesApplied"], stats["nativeVortexRequiresEdges"],
            stats["nativeVortexRecommendsEdgesApplied"],
            stats["nativeVortexRecommendsOverriddenByStrongerConstraints"],
            stats["nativeVortexRecommendsSkippedForCycle"],
            stats["nexusModPageRequirementEdges"], stats["nexusFileRequirementEdges"],
            stats["pluginMasterRequirementEdges"], stats["requiresDependencyRootMods"],
            stats["requiresOtherParticipantMods"], stats["requiresGroupMods"], stats["nonRequiresModsAppended"],
            stats["requirementsRetainedAfterStrongConstraints"],
            stats["requirementsOverriddenByStrongerConstraints"],
            stats["requirementsSkippedForCycle"], stats["orderingEdgesApplied"],
            stats["fileConflictPairsAnalyzed"], stats["fileConflictEdgesApplied"],
            stats["fileConflictPairsMixedWinners"], stats["fileConflictPairsUnresolved"],
            stats["fileConflictPairsIncompleteInventory"], stats["fileConflictPairsSkippedInactiveOrUnmapped"],
            len(strong_cycles), stats.get("requirementLevelGroupingOverriddenEdges", 0), stats["orderBasis"],
        )
    return ordered, stats

