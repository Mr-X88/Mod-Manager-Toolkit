"""Non-destructive, portable enrichment of exported Profile Data datasets.

Only stable portable mod identities are used to map endpoints between packages.
Vortex-local storage keys and machine-local paths are never used as identities.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import re
from typing import Any


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _norm_name(value: Any) -> str:
    return re.sub(r"\s+", " ", _clean(value)).casefold()


def _domain(manifest: dict[str, Any]) -> str:
    game = _mapping(manifest.get("game"))
    raw = _clean(game.get("domain") or game.get("id"))
    try:
        from .game_identity import normalize_game_domain
        return (normalize_game_domain(raw) or raw).casefold()
    except (ImportError, ValueError, TypeError):
        return raw.casefold()


def _vortex_attributes(record: dict[str, Any]) -> dict[str, Any]:
    vortex = _mapping(_mapping(record.get("extensions")).get("vortex"))
    return _mapping(vortex.get("modAttributes"))


def _portable_ref_for_record(record: dict[str, Any]) -> dict[str, Any]:
    attrs = _vortex_attributes(record)
    archive = _mapping(record.get("archive"))
    result: dict[str, Any] = {}
    file_md5 = archive.get("fileMD5") or attrs.get("fileMD5")
    logical_name = attrs.get("logicalFileName") or attrs.get("logicalFilename")
    filename = archive.get("fileName") or attrs.get("fileName")
    version = record.get("version") or attrs.get("version")
    if file_md5 not in (None, ""):
        result["fileMD5"] = _clean(file_md5).casefold()
    if logical_name not in (None, ""):
        result["logicalFileName"] = _norm_name(logical_name)
    if filename not in (None, ""):
        result["fileExpression"] = _clean(filename).replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if version not in (None, ""):
        result["versionMatch"] = _norm_name(version)
    return result


def _nexus_pair(record: dict[str, Any]) -> tuple[str, str] | None:
    identifiers = _mapping(record.get("identifiers"))
    mod_id = _clean(identifiers.get("nexusModId"))
    file_id = _clean(identifiers.get("nexusFileId"))
    return (mod_id, file_id) if mod_id and file_id else None


def _archive_signature(record: dict[str, Any], include_hash: bool) -> tuple[Any, ...] | None:
    archive = _mapping(record.get("archive"))
    filename = _clean(archive.get("fileName")).replace("\\", "/").rsplit("/", 1)[-1].casefold()
    size = archive.get("sizeBytes")
    if not filename or not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return None
    if include_hash:
        digest = _clean(archive.get("sha256")).casefold()
        if digest:
            return ("sha256", digest, filename, size)
        hash_value = _clean(archive.get("hash") or archive.get("fileMD5") or _vortex_attributes(record).get("fileMD5")).casefold()
        algorithm = _clean(archive.get("hashAlgorithm") or ("md5" if hash_value else "")).casefold()
        if hash_value and algorithm:
            return (algorithm, hash_value, filename, size)
        return None
    return (filename, size)


def _name_version(record: dict[str, Any]) -> tuple[str, str] | None:
    name = _norm_name(record.get("name"))
    version = _norm_name(record.get("version"))
    return (name, version) if name and version else None


def _portable_signature(reference: dict[str, Any]) -> tuple[tuple[str, str], ...] | None:
    ref = _mapping(reference)
    values: list[tuple[str, str]] = []
    for key in ("fileMD5", "logicalFileName", "fileExpression", "versionMatch"):
        value = _clean(ref.get(key))
        if value:
            if key == "fileExpression":
                value = value.replace("\\", "/").rsplit("/", 1)[-1].casefold()
            else:
                value = value.casefold()
            values.append((key, value))
    identity = {key for key, _value in values}
    if not identity.intersection({"fileMD5", "logicalFileName", "fileExpression"}):
        return None
    return tuple(values)


def _index_records(records: list[dict[str, Any]], signature_fn: Any) -> dict[Any, list[str]]:
    result: dict[Any, list[str]] = {}
    for record in records:
        mod_id = _clean(record.get("id"))
        if not mod_id:
            continue
        signature = signature_fn(record)
        if signature is not None:
            result.setdefault(signature, []).append(mod_id)
    return result


def _match_record_id(
    incoming: dict[str, Any], base_indexes: list[dict[Any, list[str]]],
    base_by_id: dict[str, dict[str, Any]],
) -> tuple[str | None, str]:
    signatures = (
        (_nexus_pair, "nexus_mod_file"),
        (lambda item: _archive_signature(item, True), "archive_hash_filename_size"),
        (lambda item: _archive_signature(item, False), "archive_filename_size"),
        (lambda item: _portable_signature(_portable_ref_for_record(item)), "vortex_portable_reference"),
        (_name_version, "name_version"),
    )
    for index, (signature_fn, label) in zip(base_indexes, signatures):
        signature = signature_fn(incoming)
        if signature is None:
            continue
        matches = index.get(signature, [])
        if len(matches) == 1:
            return matches[0], label
        if len(matches) > 1:
            return None, f"ambiguous_{label}"
    return None, "unmatched"


def _reference_matches_record(reference: dict[str, Any], record: dict[str, Any]) -> bool:
    wanted = _portable_signature(reference)
    actual = _portable_signature(_portable_ref_for_record(record))
    return bool(wanted and actual and all(dict(actual).get(key) == value for key, value in wanted))


def _resolve_supplement_ref(
    value: Any, reference: Any, supplement_by_id: dict[str, dict[str, Any]],
    supplement_id_map: dict[str, str], base_records: dict[str, dict[str, Any]],
) -> str | None:
    token = _clean(value)
    if token and token in supplement_id_map:
        return supplement_id_map[token]
    ref = _mapping(reference)
    # `modRef`/`id` is accepted only when it is a record ID in this package;
    # Vortex-local storage keys are never promoted to cross-package identity.
    for key in ("modRef", "id", "idHint"):
        candidate = _clean(ref.get(key))
        if candidate and candidate in supplement_id_map:
            return supplement_id_map[candidate]
    matches = [
        target_id for source_id, record in supplement_by_id.items()
        if _reference_matches_record(ref, record)
        for target_id in [supplement_id_map.get(source_id)] if target_id
    ]
    return matches[0] if len(set(matches)) == 1 else None


def _edge_direction(rule: dict[str, Any]) -> tuple[str, str] | None:
    kind = _clean(rule.get("type")).casefold()
    source = _clean(rule.get("sourceModRef"))
    target = _clean(rule.get("targetModRef"))
    if not source or not target or source == target or kind not in {"before", "after"}:
        return None
    return (source, target) if kind == "before" else (target, source)


def _edge_pair(direction: tuple[str, str]) -> tuple[str, str]:
    return tuple(sorted(direction, key=str.casefold))  # type: ignore[return-value]


def _rule_signature(rule: dict[str, Any]) -> tuple[str, str, str] | None:
    direction = _edge_direction(rule)
    if direction is None:
        return None
    return (_clean(rule.get("type")).casefold(), _clean(rule.get("sourceModRef")), _clean(rule.get("targetModRef")))


def _all_relationships(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    graph = _mapping(manifest.get("interchangeSchema"))
    return [deepcopy(item) for item in _list(graph.get("relationships")) if isinstance(item, dict)]


def _layer_records(manifest: dict[str, Any], name: str) -> list[dict[str, Any]]:
    mmt = _mapping(_mapping(manifest.get("extensions")).get("mmt"))
    layers = _mapping(mmt.get("orderLayers"))
    return [deepcopy(item) for item in _list(layers.get(name)) if isinstance(item, dict)]


def _resolve_incoming_relationship(
    raw: dict[str, Any], source_id_map: dict[str, str], supplement_by_id: dict[str, dict[str, Any]],
    base_records: dict[str, dict[str, Any]], *, default_variant: int = 1,
) -> dict[str, Any] | None:
    kind = _clean(raw.get("type") or _mapping(raw.get("sourceRecord")).get("type")).casefold()
    if kind not in {"before", "after", "conflicts", "incompatible"}:
        return None
    source_ref = raw.get("portableSourceReference") or raw.get("sourceReference")
    target_ref = raw.get("portableTargetReference") or raw.get("targetReference")
    source = _resolve_supplement_ref(
        raw.get("sourceModRef"), source_ref, supplement_by_id, source_id_map, base_records,
    )
    target = _resolve_supplement_ref(
        raw.get("targetModRef"), target_ref, supplement_by_id, source_id_map, base_records,
    )
    if not source or not target or source == target:
        return None
    result = {
        "type": "conflicts" if kind == "incompatible" else kind,
        "sourceModRef": source,
        "targetModRef": target,
        "variant": 1 if kind in {"before", "after"} else None,
        "origin": _clean(raw.get("origin") or raw.get("source")) or "supplemental_dataset",
        "confidence": _clean(raw.get("confidence")) or "preserved_source_relationship",
    }
    variant = raw.get("variant", default_variant)
    if kind in {"before", "after"}:
        result["variant"] = variant if variant in (1, 2) else default_variant
    for field in ("provenance", "sourcePriority", "targetPriority", "evidence"):
        if raw.get(field) not in (None, "", {}):
            result[field] = deepcopy(raw[field])
    # Store only portable endpoint descriptors, never source-manager local IDs.
    if isinstance(source_ref, dict) and _portable_signature(source_ref):
        result["portableSourceReference"] = deepcopy(source_ref)
    if isinstance(target_ref, dict) and _portable_signature(target_ref):
        result["portableTargetReference"] = deepcopy(target_ref)
    source_record = raw.get("sourceRecord")
    if isinstance(source_record, dict):
        result["sourceRecord"] = deepcopy(source_record)
    return result


def _extract_supplemental_relationships(manifest: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    variant1: list[dict[str, Any]] = []
    variant2: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for raw in _all_relationships(manifest):
        kind = _clean(raw.get("type")).casefold()
        if kind in {"before", "after"}:
            variant = raw.get("variant", 1)
            (variant2 if variant == 2 else variant1).append(raw)
        elif kind in {"conflicts", "incompatible"}:
            conflicts.append(raw)
    variant1.extend(_layer_records(manifest, "variant1"))
    variant2.extend(_layer_records(manifest, "variant2"))
    conflicts.extend(_layer_records(manifest, "conflicts"))
    return variant1, variant2, conflicts


def enrich_profile_data_dataset(
    base_manifest: dict[str, Any], supplemental_manifest: dict[str, Any], *,
    base_sha256: str, supplemental_sha256: str, supplemental_source_type: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a new enriched manager-view manifest and merge diagnostics.

    Neither input mapping is mutated. Ambiguous identities, unresolvable rule
    endpoints and contradictory Variant-1 edges are reported and skipped.
    """
    base_domain = _domain(base_manifest)
    incoming_domain = _domain(supplemental_manifest)
    if not base_domain or not incoming_domain or base_domain != incoming_domain:
        raise ValueError(
            f"Dataset enrichment requires the same known game domain (base={base_domain or 'unknown'}, supplemental={incoming_domain or 'unknown'})."
        )
    base = deepcopy(base_manifest)
    base_mods = [item for item in _list(base.get("mods")) if isinstance(item, dict) and _clean(item.get("id"))]
    incoming_mods = [item for item in _list(supplemental_manifest.get("mods")) if isinstance(item, dict) and _clean(item.get("id"))]
    base_by_id = {_clean(item.get("id")): item for item in base_mods}
    incoming_by_id = {_clean(item.get("id")): item for item in incoming_mods}
    signature_functions = (
        _nexus_pair,
        lambda item: _archive_signature(item, True),
        lambda item: _archive_signature(item, False),
        lambda item: _portable_signature(_portable_ref_for_record(item)),
        _name_version,
    )
    base_indexes = [_index_records(base_mods, fn) for fn in signature_functions]
    source_id_map: dict[str, str] = {}
    match_methods: dict[str, int] = {}
    unmatched: list[str] = []
    ambiguous: list[str] = []
    target_owners: dict[str, list[str]] = {}
    for incoming in incoming_mods:
        source_id = _clean(incoming.get("id"))
        target_id, method = _match_record_id(incoming, base_indexes, base_by_id)
        if not target_id:
            (ambiguous if method.startswith("ambiguous_") else unmatched).append(source_id)
            continue
        target_owners.setdefault(target_id, []).append(source_id)
        match_methods[method] = match_methods.get(method, 0) + 1
    for target_id, source_ids in target_owners.items():
        if len(source_ids) == 1:
            source_id_map[source_ids[0]] = target_id
        else:
            ambiguous.extend(source_ids)
    # Add aliases by stable record ID only after identity mapping; local Vortex
    # keys are deliberately absent from the source_id_map.
    variant1_raw, variant2_raw, conflicts_raw = _extract_supplemental_relationships(supplemental_manifest)
    existing_variant1 = _layer_records(base, "variant1")
    existing_variant2 = _layer_records(base, "variant2")
    existing_conflicts = _layer_records(base, "conflicts")
    # Include existing native graph edges as the baseline if a previous export
    # predates explicit MMT layer arrays.
    for rel in _all_relationships(base):
        kind = _clean(rel.get("type")).casefold()
        if kind in {"before", "after"} and rel.get("variant", 1) != 2:
            existing_variant1.append({**rel, "variant": 1})
        elif kind in {"conflicts", "incompatible"}:
            existing_conflicts.append(rel)
        elif kind in {"before", "after"} and rel.get("variant") == 2:
            existing_variant2.append(rel)
    diagnostics: dict[str, Any] = {
        "matchedMods": len(source_id_map), "unmatchedMods": len(unmatched),
        "ambiguousMods": len(set(ambiguous)), "matchMethods": dict(sorted(match_methods.items())),
        "unmatchedModRefs": sorted(set(unmatched))[:100],
        "ambiguousModRefs": sorted(set(ambiguous))[:100],
        "variant1Added": 0, "variant1Deduplicated": 0,
        "variant1DirectionConflicts": [], "variant1Unresolved": 0,
        "variant2Added": 0, "variant2SuppressedByVariant1": 0,
        "variant2Unresolved": 0, "conflictsAdded": 0, "conflictsUnresolved": 0,
    }
    variant1_layer: list[dict[str, Any]] = []
    seen_v1: dict[tuple[str, str], tuple[str, str]] = {}
    existing_v1_signatures: set[tuple[str, str, str]] = set()
    for raw in existing_variant1:
        src = _clean(raw.get("sourceModRef")); dst = _clean(raw.get("targetModRef"))
        normalized = {**raw, "sourceModRef": src, "targetModRef": dst, "type": _clean(raw.get("type")).casefold(), "variant": 1}
        direction = _edge_direction(normalized)
        signature = _rule_signature(normalized)
        if direction and signature and signature not in existing_v1_signatures:
            existing_v1_signatures.add(signature)
            seen_v1.setdefault(_edge_pair(direction), direction)
            variant1_layer.append(normalized)
    added_signatures: set[tuple[str, str, str]] = set()
    for raw in variant1_raw:
        resolved = _resolve_incoming_relationship(raw, source_id_map, incoming_by_id, base_by_id, default_variant=1)
        if resolved is None:
            diagnostics["variant1Unresolved"] += 1
            continue
        resolved["variant"] = 1
        direction = _edge_direction(resolved)
        if direction is None:
            diagnostics["variant1Unresolved"] += 1
            continue
        pair = _edge_pair(direction)
        prior = seen_v1.get(pair)
        if prior:
            if prior == direction:
                diagnostics["variant1Deduplicated"] += 1
            else:
                diagnostics["variant1DirectionConflicts"].append({
                    "pair": list(pair), "existingDirection": list(prior),
                    "incomingDirection": list(direction),
                })
            continue
        signature = _rule_signature(resolved)
        if signature and signature not in added_signatures:
            added_signatures.add(signature)
            seen_v1[pair] = direction
            variant1_layer.append(resolved)
            diagnostics["variant1Added"] += 1

    variant2_layer: list[dict[str, Any]] = []
    seen_v2: set[tuple[str, str, str]] = set()
    unique_existing_v2: list[dict[str, Any]] = []
    for item in existing_variant2:
        signature = _rule_signature(item)
        if signature and signature not in seen_v2:
            seen_v2.add(signature)
            unique_existing_v2.append(item)
    existing_v1_pairs = set(seen_v1)
    for raw in variant2_raw:
        resolved = _resolve_incoming_relationship(raw, source_id_map, incoming_by_id, base_by_id, default_variant=2)
        if resolved is None:
            diagnostics["variant2Unresolved"] += 1
            continue
        resolved["variant"] = 2
        direction = _edge_direction(resolved)
        if direction is None:
            diagnostics["variant2Unresolved"] += 1
            continue
        if _edge_pair(direction) in existing_v1_pairs:
            diagnostics["variant2SuppressedByVariant1"] += 1
            continue
        signature = _rule_signature(resolved)
        if signature and signature not in seen_v2:
            seen_v2.add(signature)
            variant2_layer.append(resolved)
            diagnostics["variant2Added"] += 1

    conflicts_layer: list[dict[str, Any]] = []
    seen_conflicts: set[tuple[str, str]] = set()
    for raw in existing_conflicts:
        src = _clean(raw.get("sourceModRef")); dst = _clean(raw.get("targetModRef"))
        if src and dst and src != dst:
            seen_conflicts.add(tuple(sorted((src, dst), key=str.casefold)))
            conflicts_layer.append({**raw, "type": "conflicts"})
    for raw in conflicts_raw:
        resolved = _resolve_incoming_relationship(raw, source_id_map, incoming_by_id, base_by_id)
        if resolved is None:
            diagnostics["conflictsUnresolved"] += 1
            continue
        pair = tuple(sorted((resolved["sourceModRef"], resolved["targetModRef"]), key=str.casefold))
        if pair not in seen_conflicts:
            seen_conflicts.add(pair)
            conflicts_layer.append({**resolved, "type": "conflicts", "variant": None})
            diagnostics["conflictsAdded"] += 1

    extensions = base.setdefault("extensions", {})
    if not isinstance(extensions, dict):
        extensions = {}; base["extensions"] = extensions
    mmt = extensions.setdefault("mmt", {})
    if not isinstance(mmt, dict):
        mmt = {}; extensions["mmt"] = mmt
    layers = mmt.setdefault("orderLayers", {})
    if not isinstance(layers, dict):
        layers = {}; mmt["orderLayers"] = layers
    layers["variant1"] = variant1_layer
    layers["variant2"] = unique_existing_v2 + variant2_layer
    layers["conflicts"] = conflicts_layer
    layers["schemaVersion"] = 1
    package = _mapping(base.get("package"))
    source = _mapping(supplemental_manifest.get("source"))
    game = _mapping(supplemental_manifest.get("game"))
    mmt["datasetEnrichment"] = {
        "schemaVersion": 1,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "baseDataset": {
            "packageId": _clean(package.get("id")) or None,
            "sha256": base_sha256,
            "sourceManager": _clean(_mapping(base.get("source")).get("manager")) or None,
            "gameDomain": base_domain,
        },
        "supplementalSource": {
            "packageId": _clean(_mapping(supplemental_manifest.get("package")).get("id")) or None,
            "sha256": supplemental_sha256,
            "sourceManager": _clean(source.get("manager")) or None,
            "sourceType": supplemental_source_type,
            "gameDomain": _clean(game.get("domain")) or incoming_domain,
        },
        "diagnostics": deepcopy(diagnostics),
    }
    return base, diagnostics


def capture_profile_order_layers(profile_features: Any) -> dict[str, list[dict[str, Any]]]:
    """Extract portable MMT profile rules without retaining manager-local IDs."""
    features = _mapping(profile_features)
    feature = _mapping(features.get("mmtProfileRelationships"))
    captured = {"variant1": [], "variant2": [], "conflicts": []}
    for section_name in ("collections", "profileTransfers"):
        section = _mapping(feature.get(section_name))
        for container in section.values():
            if not isinstance(container, dict):
                continue
            for raw in _list(container.get("rules")):
                if not isinstance(raw, dict):
                    continue
                kind = _clean(raw.get("type")).casefold()
                if kind in {"conflicts", "incompatible"}:
                    layer_name = "conflicts"
                    variant = None
                elif kind in {"before", "after"}:
                    variant = raw.get("variant", 1)
                    layer_name = "variant2" if variant == 2 else "variant1"
                else:
                    continue
                source_ref = _mapping(raw.get("portableSourceReference"))
                target_ref = _mapping(raw.get("portableTargetReference"))
                if not _portable_signature(source_ref) or not _portable_signature(target_ref):
                    continue
                evidence = _mapping(raw.get("evidence"))
                confidence = _clean(raw.get("confidence"))
                if layer_name == "variant2":
                    if (confidence != "verified_target_staging_overlap"
                            or _clean(evidence.get("kind")) != "shared_relative_file_paths_in_vortex_staging"
                            or not isinstance(evidence.get("sharedPathCount"), int)
                            or isinstance(evidence.get("sharedPathCount"), bool)
                            or evidence.get("sharedPathCount", 0) <= 0
                            or _clean(evidence.get("inventoryStage")) != "post_install_vortex_staging"):
                        continue
                item = {
                    "type": "conflicts" if kind == "incompatible" else kind,
                    "variant": variant,
                    "origin": _clean(raw.get("origin")) or "mmt_profile_relationship",
                    "confidence": confidence or "preserved_portable_profile_rule",
                    "portableSourceReference": deepcopy(source_ref),
                    "portableTargetReference": deepcopy(target_ref),
                }
                for field in ("sourcePriority", "targetPriority", "evidence", "provenance"):
                    if raw.get(field) not in (None, "", {}):
                        item[field] = deepcopy(raw[field])
                captured[layer_name].append(item)
    return captured
