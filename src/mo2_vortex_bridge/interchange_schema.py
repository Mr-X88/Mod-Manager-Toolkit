"""Canonical Schema 2 graph for portable mod/profile metadata.

Persisted bundles store mod/profile records and normalized relationship tables
only inside ``interchangeSchema``. Manager-facing top-level arrays are created
as temporary adapter projections when a bundle is read; they are not written
back as a competing canonical representation.

This module is deliberately pure: it never reads manager state, inspects an
archive, or mutates a source record. Extraction belongs to manager adapters;
this module derives and projects a portable graph from captured data.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re
from typing import Any


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _stable_id(prefix: str, *parts: Any) -> str:
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return f"{prefix}-{hashlib.sha256(payload.encode('utf-8', errors='replace')).hexdigest()[:24]}"


def _archive_identity(mod_ref: str, archive: dict[str, Any]) -> str:
    digest = str(archive.get("sha256") or "").strip().casefold()
    hash_value = str(archive.get("hash") or "").strip()
    hash_algorithm = str(archive.get("hashAlgorithm") or "").strip().casefold()
    filename = str(archive.get("fileName") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
    size = archive.get("sizeBytes")
    # A content hash alone can collapse two distinct Nexus file records whose
    # downloadable archives have different names or recorded byte lengths.
    # Keep the archive's filename/size/hash tuple together as its identity.
    # This avoids silently borrowing the first record's filename or size for
    # a different Nexus file/version with identical bytes.
    if digest:
        return _stable_id("archive", "sha256", digest, filename, size)
    if hash_value and hash_algorithm:
        return _stable_id("archive", hash_algorithm, hash_value, filename, size)
    # With no content hash, filename+exact byte size is the strongest paired
    # physical identity currently available. Never use filename by itself.
    if filename and isinstance(size, int) and not isinstance(size, bool) and size >= 0:
        return _stable_id("archive", filename, size)
    return _stable_id("archive", "mod-record", mod_ref, filename, size)


def _archive_record(mod: dict[str, Any], archive_id: str) -> dict[str, Any] | None:
    source = _mapping(mod.get("archive"))
    filename = str(source.get("fileName") or "").strip()
    size = source.get("sizeBytes")
    has_archive_evidence = bool(filename or source.get("sha256") or source.get("hash"))
    if not has_archive_evidence:
        return None
    hash_record = None
    if source.get("hash") not in (None, ""):
        hash_record = {
            "value": str(source.get("hash")),
            "algorithm": str(source.get("hashAlgorithm") or "unknown"),
            "encoding": str(source.get("hashEncoding") or "unknown"),
        }
    return {
        "id": archive_id,
        "fileName": filename or None,
        "format": source.get("format") or (filename.rsplit(".", 1)[-1].casefold() if "." in filename else None),
        "sizeBytes": size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None,
        "sha256": str(source.get("sha256")).casefold() if source.get("sha256") else None,
        "hash": hash_record,
        "includedInBundle": bool(source.get("includedInBundle", False)),
        "relativePath": source.get("relativePath"),
        "sourceMetadata": {
            key: deepcopy(source[key]) for key in (
                "originalArchiveName", "logicalFileName", "fileMD5", "sourcePath"
            ) if source.get(key) not in (None, "")
        },
    }


def _fomod_identity(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        return {}
    try:
        from .fomod_matching import (
            fomod_option_signatures, fomod_options_signature, fomod_signature,
        )
        return {
            "signature": fomod_signature(record),
            "optionsSignature": fomod_options_signature(record),
            "optionSignatures": fomod_option_signatures(record),
        }
    except (ImportError, TypeError, ValueError):
        return {}


def _archive_identity_strength(archive: dict[str, Any] | None) -> str:
    source = _mapping(archive)
    filename = str(source.get("fileName") or "").strip()
    has_hash = bool(str(source.get("sha256") or "").strip() or
                    (str(source.get("hash") or "").strip() and
                     str(source.get("hashAlgorithm") or "").strip()))
    size = source.get("sizeBytes")
    has_size = isinstance(size, int) and not isinstance(size, bool) and size >= 0
    if has_hash and filename:
        return "content_hash"
    if filename and has_size:
        return "filename_size"
    if filename:
        return "filename_only"
    return "none"


_ORIGINAL_PLUGIN_FORMAT_GAMES = {"skyrim", "fallout3", "falloutnv", "newvegas", "oblivion"}


def _plugin_activation(profile: dict[str, Any], game_id: str | None = None) -> dict[str, bool]:
    settings = _mapping(profile.get("settings"))
    raw = settings.get("pluginsTxt")
    if not isinstance(raw, str):
        return {}
    result: dict[str, bool] = {}
    original_format = str(game_id or "").strip().casefold() in _ORIGINAL_PLUGIN_FORMAT_GAMES
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        marker = line[:1] if line[:1] in {"*", "-"} else ""
        name = line[1:].strip() if marker else line
        if marker == "*":
            enabled = True
        elif marker == "-":
            enabled = False
        else:
            enabled = original_format
        if name:
            # Keep the first occurrence of a case-insensitive plugin name.
            # Duplicate lines are malformed input; letting a later duplicate
            # overwrite the first would make an enabled entry silently disabled
            # merely because its casing differs.
            result.setdefault(name.casefold(), enabled)
    return result


def _plugin_activation_names(profile: dict[str, Any]) -> list[str]:
    """Return every plugin explicitly represented in the source plugins.txt."""
    settings = _mapping(profile.get("settings"))
    raw = settings.get("pluginsTxt")
    if not isinstance(raw, str):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        name = line[1:].strip() if line[:1] in {"*", "-"} else line
        if not name:
            continue
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            result.append(name)
    return result


def _plugin_order(profile: dict[str, Any]) -> list[str]:
    raw = profile.get("pluginOrder")
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]
    settings = _mapping(profile.get("settings"))
    loadorder = settings.get("loadorderTxt")
    if isinstance(loadorder, str):
        return [line.strip() for line in loadorder.splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
    return []


def build_interchange_schema_v2(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return a detached canonical Schema 2 manifest.

    Source-manager collectors and the current manager adapters may still pass
    their temporary ``mods``/``profiles`` projection. Newly persisted bundles
    never retain those top-level arrays: the records are moved into the
    canonical graph under ``interchangeSchema``. A manifest that already has
    a complete canonical graph is returned unchanged (apart from deep copy).
    """
    result = deepcopy(manifest)
    graph = _mapping(result.get("interchangeSchema"))
    has_projection = isinstance(result.get("mods"), list) and isinstance(result.get("profiles"), list)
    if not has_projection:
        if (graph.get("version") == 2
                and isinstance(graph.get("mods"), list)
                and isinstance(graph.get("profiles"), list)):
            return result
        raise ValueError("Schema 2 manifest requires canonical interchangeSchema.mods and interchangeSchema.profiles")
    mods = [item for item in _list(result.get("mods")) if isinstance(item, dict)]
    profiles = [item for item in _list(result.get("profiles")) if isinstance(item, dict)]
    mod_by_id = {str(item.get("id")): item for item in mods if str(item.get("id") or "").strip()}
    profile_by_id = {str(item.get("id")): item for item in profiles if str(item.get("id") or "").strip()}

    archives: list[dict[str, Any]] = []
    archive_id_by_mod: dict[str, str] = {}
    archive_by_id: dict[str, dict[str, Any]] = {}
    for mod_ref, mod in mod_by_id.items():
        raw_archive = _mapping(mod.get("archive"))
        if not raw_archive:
            continue
        archive_id = _archive_identity(mod_ref, raw_archive)
        archive = _archive_record(mod, archive_id)
        if archive is None:
            continue
        existing = archive_by_id.get(archive_id)
        if existing is None:
            archive_by_id[archive_id] = archive
            archives.append(archive)
        else:
            # Same hash-based archive can be shared by multiple mod records;
            # retain all owners without manufacturing multiple file identities.
            owners = existing.setdefault("modRefs", [])
            if mod_ref not in owners:
                owners.append(mod_ref)
        archive_id_by_mod[mod_ref] = archive_id
    for archive in archives:
        archive.setdefault("modRefs", [mod_ref for mod_ref, archive_id in archive_id_by_mod.items()
                                       if archive_id == archive["id"]])

    # A Mod record denotes one concrete downloadable file/version.  FOMOD
    # choices belong to an installation of that file, so collect variants
    # from profile membership records rather than treating choices as a new
    # Nexus version.
    installations: list[dict[str, Any]] = []
    variant_sources: dict[str, dict[str, Any]] = {}
    installation_variant_signatures: list[tuple[int, str | None]] = []
    for profile_ref, profile in profile_by_id.items():
        for index, entry in enumerate(_list(profile.get("mods"))):
            if not isinstance(entry, dict):
                continue
            mod_ref = str(entry.get("modRef") or "")
            if mod_ref not in mod_by_id:
                continue
            mod = mod_by_id[mod_ref]
            entry_fomod = entry.get("fomod") if isinstance(entry.get("fomod"), dict) else None
            fomod = entry_fomod if entry_fomod is not None else (mod.get("fomod") if isinstance(mod.get("fomod"), dict) else None)
            fomod_identity = _fomod_identity(fomod)
            signature = fomod_identity.get("signature")
            archive_ref = archive_id_by_mod.get(mod_ref)
            archive_source = _mapping(mod.get("archive"))
            archive_strength = _archive_identity_strength(archive_source)
            module_config_hash = str(_mapping(fomod).get("moduleConfigSha256") or "").strip().casefold()
            module_config_verified = (
                str(_mapping(fomod).get("moduleConfigIdentityState") or "").casefold() == "verified"
                and bool(re.fullmatch(r"[0-9a-f]{64}", module_config_hash))
            )
            options_signature = fomod_identity.get("optionsSignature")
            if archive_ref is None:
                identity_state = "unbound"
            elif (archive_strength in {"content_hash", "filename_size"}
                  and module_config_verified and options_signature):
                identity_state = "bound"
            else:
                identity_state = "partial"
            variant_ref = None
            if signature:
                variant_ref = _stable_id("variant", archive_ref or mod_ref, signature)
                existing = variant_sources.get(variant_ref)
                if existing is None:
                    variant_sources[variant_ref] = {
                        "id": variant_ref,
                        "modRef": mod_ref,
                        "modRefs": [mod_ref],
                        "archiveRef": archive_ref,
                        "archiveIdentityStrength": archive_strength,
                        "identityState": identity_state,
                        "moduleConfigSha256": module_config_hash if module_config_verified else None,
                        "moduleConfigIdentityState": (
                            "verified" if module_config_verified else
                            str(_mapping(fomod).get("moduleConfigIdentityState") or "not_checked").casefold()
                        ),
                        "moduleConfigIdentityReason": _mapping(fomod).get("moduleConfigIdentityReason"),
                        "optionsSignature": options_signature,
                        "optionSignatures": deepcopy(fomod_identity.get("optionSignatures") or []),
                        "signature": signature,
                        "selectionState": str(_mapping(fomod).get("selectionState") or "known"),
                        "installerType": str(_mapping(fomod).get("installerType") or "fomod"),
                        "selectionSource": _mapping(fomod).get("selectionSource"),
                        "selections": deepcopy(_list(_mapping(fomod).get("selections"))),
                        "resolvedFiles": deepcopy(_list(_mapping(fomod).get("resolvedFiles"))),
                    }
                elif mod_ref not in existing["modRefs"]:
                    existing["modRefs"].append(mod_ref)
            installation = {
                "id": _stable_id("installation", profile_ref, index, mod_ref),
                "profileRef": profile_ref,
                "modRef": mod_ref,
                "archiveRef": archive_ref,
                "installVariantRef": variant_ref,
                "enabled": entry.get("enabled") if isinstance(entry.get("enabled"), bool) else None,
                "modOrder": entry.get("priority") if isinstance(entry.get("priority"), (int, float)) and not isinstance(entry.get("priority"), bool) else index,
                "installPhase": entry.get("installPhase"),
                "separator": entry.get("separator"),
                "fomod": deepcopy(fomod) if fomod is not None else None,
                "sourceMembership": {
                    key: deepcopy(entry[key]) for key in (
                        "collectionRuleIndex", "collectionRuleType", "collectionRulePhase",
                        "collectionRuleIgnored", "sourceMarker", "sourceEnabled"
                    ) if key in entry
                },
            }
            installations.append(installation)
    variants = list(variant_sources.values())

    relationships: list[dict[str, Any]] = []
    for mod_ref, mod in mod_by_id.items():
        vortex = _mapping(_mapping(mod.get("extensions")).get("vortex"))
        rules = _list(vortex.get("modRules"))
        for index, raw_rule in enumerate(rules):
            if not isinstance(raw_rule, dict):
                continue
            rule = _mapping(raw_rule.get("rule")) or raw_rule
            kind = str(rule.get("type") or raw_rule.get("type") or "unknown").strip().casefold()
            reference = rule.get("reference", raw_rule.get("reference"))
            if isinstance(reference, str):
                target_reference: Any = {"id": reference}
            elif isinstance(reference, dict):
                target_reference = deepcopy(reference)
            else:
                target_reference = {}
            target_mod_ref = None
            for key in (target_reference.get("modRef"), target_reference.get("id"), target_reference.get("idHint")):
                if key is not None and str(key) in mod_by_id:
                    target_mod_ref = str(key)
                    break
            relationships.append({
                "id": _stable_id("relationship", mod_ref, index, kind, target_reference),
                "sourceModRef": mod_ref,
                "type": kind,
                "targetModRef": target_mod_ref,
                "targetReference": target_reference,
                "sourceRecord": deepcopy(raw_rule),
                **({"variant": 1} if kind in {"before", "after"} else {}),
            })

    # MMT order layers are portable interchange data, not Vortex-global
    # modRules. Project them into the canonical graph while preserving their
    # independent Variant-1 / Variant-2 / Conflict identities. This keeps
    # profile-scoped Variant-2 evidence available without writing global rules.
    mmt_extensions = _mapping(_mapping(result.get("extensions")).get("mmt"))
    order_layers = _mapping(mmt_extensions.get("orderLayers"))
    known_layer_signatures = {
        (str(item.get("sourceModRef") or ""), str(item.get("type") or "").casefold(),
         str(item.get("targetModRef") or ""), item.get("variant"))
        for item in relationships if isinstance(item, dict)
    }
    for layer_name, variant in (("variant1", 1), ("variant2", 2), ("conflicts", None)):
        for index, raw_layer in enumerate(_list(order_layers.get(layer_name))):
            if not isinstance(raw_layer, dict):
                continue
            source_ref = str(raw_layer.get("sourceModRef") or "").strip()
            target_ref = str(raw_layer.get("targetModRef") or "").strip()
            kind = str(raw_layer.get("type") or ("conflicts" if layer_name == "conflicts" else "")).casefold()
            if source_ref not in mod_by_id or target_ref not in mod_by_id or source_ref == target_ref:
                continue
            if kind not in ({"before", "after"} if variant else {"conflicts", "incompatible"}):
                continue
            layer_variant = variant if variant is not None else None
            signature = (source_ref, kind, target_ref, layer_variant)
            if signature in known_layer_signatures:
                continue
            known_layer_signatures.add(signature)
            target_reference = deepcopy(_mapping(raw_layer.get("portableTargetReference")))
            relationships.append({
                "id": _stable_id("relationship", "mmt-order-layer", layer_name, source_ref, kind, target_ref),
                "sourceModRef": source_ref,
                "type": "conflicts" if kind == "incompatible" else kind,
                "targetModRef": target_ref,
                "targetReference": target_reference,
                "variant": layer_variant,
                "origin": raw_layer.get("origin"),
                "confidence": raw_layer.get("confidence"),
                "provenance": deepcopy(raw_layer.get("provenance")),
                "sourcePriority": raw_layer.get("sourcePriority"),
                "targetPriority": raw_layer.get("targetPriority"),
                "evidence": deepcopy(raw_layer.get("evidence")),
                "sourceRecord": deepcopy(raw_layer),
            })

    plugins: list[dict[str, Any]] = []
    plugin_owners: dict[str, list[str]] = {}
    for mod_ref, mod in mod_by_id.items():
        for plugin in _list(mod.get("pluginFiles")):
            if not isinstance(plugin, str) or not plugin.strip():
                continue
            key = plugin.replace("\\", "/").rsplit("/", 1)[-1].casefold()
            if key:
                plugin_owners.setdefault(key, []).append(mod_ref)
    game_domain = str(_mapping(result.get("game")).get("domain") or "")
    for profile_ref, profile in profile_by_id.items():
        activation = _plugin_activation(profile, game_domain)
        order_names = _plugin_order(profile)
        activation_names = _plugin_activation_names(profile)
        ordered_names: list[str] = []
        seen_names: set[str] = set()
        for plugin_name in [*order_names, *activation_names]:
            basename = plugin_name.replace("\\", "/").rsplit("/", 1)[-1]
            key = basename.casefold()
            if key and key not in seen_names:
                seen_names.add(key)
                ordered_names.append(basename)
        explicit_order = {
            name.replace("\\", "/").rsplit("/", 1)[-1].casefold(): index
            for index, name in enumerate(order_names)
        }
        for plugin_name in ordered_names:
            key = plugin_name.casefold()
            plugins.append({
                "id": _stable_id("plugin", profile_ref, key),
                "profileRef": profile_ref,
                "fileName": plugin_name,
                # Activation-only records are retained with a null order rather
                # than being dropped or assigned a fabricated position.
                "order": explicit_order.get(key),
                "enabled": activation.get(key),
                "ownerModRefs": sorted(set(plugin_owners.get(key, []))),
            })

    profile_rules: list[dict[str, Any]] = []
    for profile_ref, profile in profile_by_id.items():
        settings = _mapping(profile.get("settings"))
        for field in ("loadOrderRules", "conflictRules", "iniTweaks", "tools"):
            for index, rule in enumerate(_list(settings.get(field))):
                profile_rules.append({
                    "id": _stable_id("profile-rule", profile_ref, field, index, rule),
                    "profileRef": profile_ref,
                    "type": field,
                    "record": deepcopy(rule),
                })

    extensions = _mapping(result.get("extensions"))
    collection_ext = _mapping(extensions.get("vortexCollection"))
    collections: list[dict[str, Any]] = []
    if collection_ext:
        rule_map = _list(collection_ext.get("ruleMap"))
        members = []
        for item in rule_map:
            if isinstance(item, dict) and item.get("modRef"):
                members.append({
                    "modRef": str(item.get("modRef")),
                    "ruleIndex": item.get("ruleIndex"),
                })
        collections.append({
            "id": _stable_id("collection", collection_ext.get("origin"), collection_ext.get("name"), result.get("package", {}).get("id")),
            "name": collection_ext.get("name") or _mapping(result.get("package")).get("name"),
            "version": collection_ext.get("version"),
            "origin": collection_ext.get("origin"),
            "members": members,
            "nativeModRules": deepcopy(_list(collection_ext.get("nativeModRules"))),
            "nativeCollection": deepcopy(_mapping(collection_ext.get("nativeCollection"))),
            "sourceMetadata": {
                key: deepcopy(collection_ext[key]) for key in ("author", "uploader", "recommendNewProfile", "privacy")
                if key in collection_ext
            },
        })

    source = _mapping(result.get("source"))
    package = _mapping(result.get("package"))
    game = _mapping(result.get("game"))
    wabbajack = _mapping(extensions.get("wabbajack"))
    source_metadata = {
        "package": deepcopy(package),
        "game": deepcopy(game),
        "source": deepcopy(source),
    }
    if wabbajack:
        source_metadata["wabbajack"] = {
            key: deepcopy(wabbajack[key]) for key in (
                "format", "schemaVersion", "analysisOnly", "modArchivesDownloaded",
                "originalList", "metadata", "archiveHashResolution", "profileSnapshotSummary",
                "directiveSummary", "fomodPlus"
            ) if key in wabbajack
        }

    schema = {
        "version": 2,
        "model": "mmt-portable-mod-interchange",
        "sections": ["mods", "archives", "installVariants", "installations", "profiles",
                     "relationships", "plugins", "profileRules", "collections", "sourceMetadata"],
        "mods": mods,
        "archives": archives,
        "installVariants": variants,
        "installations": installations,
        "profiles": profiles,
        "relationships": relationships,
        "plugins": plugins,
        "profileRules": profile_rules,
        "collections": collections,
        "sourceMetadata": source_metadata,
    }
    # Remove every manager-facing/flat table before persistence. These fields
    # are rebuilt only by project_interchange_schema_v2() at an adapter edge.
    for key in ("mods", "profiles", "archives", "installVariants", "installations",
                "relationships", "plugins", "profileRules", "collections", "sourceMetadata"):
        result.pop(key, None)
    result["interchangeSchema"] = schema
    return result


def project_interchange_schema_v2(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build a temporary manager adapter view from a canonical Schema 2 graph.

    The returned top-level tables are detached projections. Callers must
    persist changes through ``create_bundle`` so the canonical graph is rebuilt
    and no duplicate table set is stored in the package.
    """
    result = deepcopy(manifest)
    graph = _mapping(result.get("interchangeSchema"))
    if graph.get("version") != 2 or graph.get("model") != "mmt-portable-mod-interchange":
        raise ValueError("Cannot project a manifest without the canonical Schema 2 graph")
    for key in ("mods", "archives", "installVariants", "installations", "profiles",
                "relationships", "plugins", "profileRules", "collections", "sourceMetadata"):
        value = graph.get(key)
        result[key] = deepcopy(value) if isinstance(value, (list, dict)) else ([] if key != "sourceMetadata" else {})
    return result


def ensure_interchange_schema_v2(manifest: dict[str, Any]) -> dict[str, Any]:
    """Convert a manager adapter manifest to canonical Schema 2 in-place."""
    projected = build_interchange_schema_v2(manifest)
    manifest.clear()
    manifest.update(projected)
    return manifest


def validate_interchange_schema_v2(manifest: dict[str, Any]) -> list[str]:
    """Return structural/cross-reference errors for the canonical Schema 2 graph."""
    schema = _mapping(manifest.get("interchangeSchema"))
    if not schema:
        return ["interchangeSchema must contain the canonical Schema 2 graph"]
    errors: list[str] = []
    if schema.get("version") != 2 or schema.get("model") != "mmt-portable-mod-interchange":
        errors.append("interchangeSchema must declare model mmt-portable-mod-interchange version 2")
    projection_fields = (
        "mods", "archives", "installVariants", "installations", "profiles",
        "relationships", "plugins", "profileRules", "collections", "sourceMetadata",
    )
    duplicated = [field for field in projection_fields if field in manifest]
    if duplicated:
        errors.append(
            "Top-level manager projections must not be stored alongside the canonical Schema 2 graph: "
            + ", ".join(duplicated)
        )
    required_sections = [
        "mods", "archives", "installVariants", "installations", "profiles",
        "relationships", "plugins", "profileRules", "collections", "sourceMetadata",
    ]
    if schema.get("sections") != required_sections:
        errors.append("interchangeSchema.sections must declare the complete ordered Schema 2 table set")
    if not isinstance(schema.get("mods"), list) or not isinstance(schema.get("profiles"), list):
        errors.append("interchangeSchema.mods and interchangeSchema.profiles must be arrays")
    mod_ids = {str(item.get("id")) for item in _list(schema.get("mods")) if isinstance(item, dict) and item.get("id")}
    profile_ids = {str(item.get("id")) for item in _list(schema.get("profiles")) if isinstance(item, dict) and item.get("id")}
    archive_ids = [str(item.get("id")) for item in _list(schema.get("archives")) if isinstance(item, dict) and item.get("id")]
    variant_ids = [str(item.get("id")) for item in _list(schema.get("installVariants")) if isinstance(item, dict) and item.get("id")]
    if len(archive_ids) != len(set(archive_ids)):
        errors.append("archives contains duplicate IDs")
    if len(variant_ids) != len(set(variant_ids)):
        errors.append("installVariants contains duplicate IDs")
    archive_set = set(archive_ids)
    variant_set = set(variant_ids)
    installation_ids = [str(item.get("id")) for item in _list(schema.get("installations"))
                        if isinstance(item, dict) and item.get("id")]
    if len(installation_ids) != len(set(installation_ids)):
        errors.append("installations contains duplicate IDs")
    for index, archive in enumerate(_list(schema.get("archives"))):
        if not isinstance(archive, dict):
            errors.append(f"archives[{index}] must be an object")
            continue
        if not isinstance(archive.get("fileName"), (str, type(None))):
            errors.append(f"archives[{index}].fileName must be a string or null")
        size = archive.get("sizeBytes")
        if size is not None and (not isinstance(size, int) or isinstance(size, bool) or size < 0):
            errors.append(f"archives[{index}].sizeBytes must be a non-negative integer or null")
        for mod_ref in _list(archive.get("modRefs")):
            if str(mod_ref) not in mod_ids:
                errors.append(f"archives[{index}] references unknown mod {mod_ref!r}")
    for index, variant in enumerate(_list(schema.get("installVariants"))):
        if not isinstance(variant, dict):
            errors.append(f"installVariants[{index}] must be an object")
            continue
        if str(variant.get("archiveRef") or "") not in archive_set and variant.get("archiveRef") is not None:
            errors.append(f"installVariants[{index}] references unknown archive")
        if variant.get("modRef") is not None and str(variant.get("modRef")) not in mod_ids:
            errors.append(f"installVariants[{index}] references unknown mod {variant.get('modRef')!r}")
        for mod_ref in _list(variant.get("modRefs")):
            if str(mod_ref) not in mod_ids:
                errors.append(f"installVariants[{index}] references unknown mod {mod_ref!r}")
        module_hash = variant.get("moduleConfigSha256")
        if module_hash is not None and (not isinstance(module_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", module_hash)):
            errors.append(f"installVariants[{index}].moduleConfigSha256 must be a lowercase SHA-256 digest or null")
        module_identity_state = variant.get("moduleConfigIdentityState")
        if module_identity_state not in {"verified", "unverified", "ambiguous", "not_present", "not_checked", None}:
            errors.append(f"installVariants[{index}].moduleConfigIdentityState has an unsupported value")
        if module_identity_state == "verified" and not module_hash:
            errors.append(f"installVariants[{index}] marks ModuleConfig identity verified without a digest")
        if module_hash and module_identity_state != "verified":
            errors.append(f"installVariants[{index}] includes an unverified ModuleConfig digest")
        options_signature = variant.get("optionsSignature")
        if options_signature is not None and (not isinstance(options_signature, str) or not re.fullmatch(r"[0-9a-f]{64}", options_signature)):
            errors.append(f"installVariants[{index}].optionsSignature must be a lowercase SHA-256 digest or null")
        if variant.get("identityState") not in {"bound", "partial", "unbound", None}:
            errors.append(f"installVariants[{index}].identityState has an unsupported value")
        if variant.get("archiveIdentityStrength") not in {"content_hash", "filename_size", "filename_only", "none", None}:
            errors.append(f"installVariants[{index}].archiveIdentityStrength has an unsupported value")
        if variant.get("identityState") == "bound" and (
            not variant.get("archiveRef") or not module_hash or module_identity_state != "verified"
            or not options_signature
            or variant.get("archiveIdentityStrength") not in {"content_hash", "filename_size"}
        ):
            errors.append(f"installVariants[{index}] claims a bound identity without archive, ModuleConfig and options proof")
        option_signatures = variant.get("optionSignatures")
        if option_signatures is not None:
            if not isinstance(option_signatures, list):
                errors.append(f"installVariants[{index}].optionSignatures must be an array")
            else:
                for option_index, option_signature in enumerate(option_signatures):
                    if not isinstance(option_signature, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(option_signature.get("signature") or "")):
                        errors.append(f"installVariants[{index}].optionSignatures[{option_index}] has an invalid signature")
    for index, installation in enumerate(_list(schema.get("installations"))):
        if not isinstance(installation, dict):
            errors.append(f"installations[{index}] must be an object")
            continue
        if str(installation.get("modRef") or "") not in mod_ids:
            errors.append(f"installations[{index}] references unknown mod")
        if str(installation.get("profileRef") or "") not in profile_ids:
            errors.append(f"installations[{index}] references unknown profile")
        if installation.get("archiveRef") is not None and str(installation.get("archiveRef")) not in archive_set:
            errors.append(f"installations[{index}] references unknown archive")
        if installation.get("installVariantRef") is not None and str(installation.get("installVariantRef")) not in variant_set:
            errors.append(f"installations[{index}] references unknown FOMOD variant")
        if installation.get("installVariantRef") is not None:
            variant = next((item for item in _list(schema.get("installVariants"))
                            if isinstance(item, dict) and str(item.get("id")) == str(installation.get("installVariantRef"))), None)
            if isinstance(variant, dict):
                if variant.get("archiveRef") != installation.get("archiveRef"):
                    errors.append(f"installations[{index}] FOMOD variant archive does not match installation archive")
                if (variant.get("modRefs") and str(installation.get("modRef")) not in
                        {str(value) for value in _list(variant.get("modRefs"))}):
                    errors.append(f"installations[{index}] FOMOD variant does not reference its installation mod")
    for field in ("archives", "installVariants", "installations", "relationships", "plugins",
                  "profileRules", "collections"):
        if not isinstance(schema.get(field), list):
            errors.append(f"interchangeSchema.{field} must be an array in Schema 2")
    if not isinstance(schema.get("sourceMetadata"), dict):
        errors.append("interchangeSchema.sourceMetadata must be an object")
    for index, relationship in enumerate(_list(schema.get("relationships"))):
        if not isinstance(relationship, dict):
            errors.append(f"relationships[{index}] must be an object")
            continue
        if str(relationship.get("sourceModRef") or "") not in mod_ids:
            errors.append(f"relationships[{index}] references unknown source mod")
        if relationship.get("targetModRef") is not None and str(relationship.get("targetModRef")) not in mod_ids:
            errors.append(f"relationships[{index}] references unknown target mod")
    for index, plugin in enumerate(_list(schema.get("plugins"))):
        if not isinstance(plugin, dict):
            errors.append(f"plugins[{index}] must be an object")
            continue
        if str(plugin.get("profileRef") or "") not in profile_ids:
            errors.append(f"plugins[{index}] references unknown profile")
        for mod_ref in _list(plugin.get("ownerModRefs")):
            if str(mod_ref) not in mod_ids:
                errors.append(f"plugins[{index}] references unknown owner mod {mod_ref!r}")
    for index, rule in enumerate(_list(schema.get("profileRules"))):
        if not isinstance(rule, dict) or str(rule.get("profileRef") or "") not in profile_ids:
            errors.append(f"profileRules[{index}] references unknown profile")
    for index, collection in enumerate(_list(schema.get("collections"))):
        if not isinstance(collection, dict):
            errors.append(f"collections[{index}] must be an object")
            continue
        for member in _list(collection.get("members")):
            if isinstance(member, dict) and member.get("modRef") is not None and str(member.get("modRef")) not in mod_ids:
                errors.append(f"collections[{index}] references unknown member mod {member.get('modRef')!r}")
    return errors
