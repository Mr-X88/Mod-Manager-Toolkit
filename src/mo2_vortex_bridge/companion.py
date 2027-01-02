"""Independent metadata companion adapter.

No external manager source code is imported or modified. The Vortex-side
export is produced by the separate Vortex extension in addons/.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import codecs
from copy import deepcopy
import hashlib
import json
import logging
import os
import re
import shutil
import zipfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import __version__, FORMAT_ID, SCHEMA_VERSION
from .worker_runtime import OperationCancelled
from .bundle import BundleError, create_bundle, inspect_bundle, read_bundle_contents
from .profile_data import (capture_mo2_profile_payload,
                           validate_profile_payload_members, MO2_PRIORITY_MEMBER,
                           read_mo2_priority_snapshot)
from .game_identity import (mo2_game_name, mod_nexus_domain, record_nexus_domain,
                            vortex_mod_nexus_domain)
from .mo2_categories import Mo2CategoryStore, nexus_category_id
from .source_metadata import has_positive_nexus_id, normalize_source_kind
from .fomod_reconstruction import (
    fomod_plus_meta_record, fomod_plus_database_record, load_fomod_plus_database,
    reconstruct_fomod_from_installed_files,
)
from .export_sanitization import bind_file_conflict_pairs_to_refs, strip_local_vortex_mod_keys
from .logging_setup import mod_issue_group_extra
from .plugin_dependencies import scan_mod_plugin_masters, annotate_plugin_master_targets
from .nexus_mod_requirements import fetch_nexus_mod_page_requirements
from .selection import (filter_vortex_metadata_payload, mod_status_selected, normalize_selection,
                        vortex_native_relation_summary_type)
from .mod_matching import (
    ModMatchingContext, normalize_matching_rows,
    strip_mod_name_version_suffix, strip_mod_name_version_suffix_fields,
)
from .user_notifications import user_note

EXPORT_FORMAT = "mvtb-vortex-metadata-export"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _slug(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip()).strip("-.")
    return value[:72] or "mod"


def _is_mo2_separator_name(value: Any) -> bool:
    """Return True for MO2's display-only separator rows/folders."""
    return str(value or "").strip().casefold().endswith("_separator")


def with_general_header(text: str) -> str:
    """Put keys before the first section into ``[General]``, as Qt (MO2) reads them."""
    lines = text.splitlines()
    first_section = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines))
    if not any("=" in line and not line.lstrip().startswith((";", "#")) for line in lines[:first_section]):
        return text
    general = next((i for i, line in enumerate(lines) if line.strip().casefold() == "[general]"), None)
    if general is None:
        lines.insert(0, "[General]")
    else:
        rest = lines[first_section:general]
        lines = rest + [lines[general]] + [line for line in lines[:first_section] if line.strip()] + lines[general + 1:]
    return "\n".join(lines) + "\n"


def _read_ini(path: Path) -> configparser.ConfigParser:
    """Read an MO2 meta.ini safely, including legacy Windows code pages.

    FOMOD Plus writes its per-mod JSON through MO2's plugin-settings API.
    Existing user meta.ini files may predate UTF-8 and can be CP1252; use the
    same conservative fallback as the Test Tool reader rather than silently
    treating an unreadable saved selection as absent.
    """
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str.lower
    if not path.is_file():
        return parser
    try:
        raw = path.read_bytes()
    except OSError:
        return parser
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    try:
        parser.read_string(with_general_header(text))
    except configparser.Error as exc:
        # Do not let one damaged meta.ini abort the complete profile scan.
        # ConfigParser retains the successfully parsed prefix. Do not feed
        # individual lines back through read_string(): that resets parser
        # state on every line and can silently lose valid section contents.
        # Preserve the parse error as diagnostic context for the caller.
        setattr(parser, "_mmt_parse_error", str(exc))
    for section in parser.sections():
        for key, value in parser.items(section):
            if value.startswith(('"{', '"[')) and value.endswith('"'):
                try:
                    parser[section][key] = json.loads(value)  # quoted by MO2 or _mo2_ini_value
                except ValueError:
                    continue
    return parser



def _metadata_section(ini: configparser.ConfigParser):
    """Read the current MMT metadata section from an MO2 meta.ini file."""
    return ini["Bridge Metadata"] if ini.has_section("Bridge Metadata") else None


def _get(section: configparser.SectionProxy | dict[str, str] | None, *keys: str) -> str | None:
    if section is None:
        return None
    for key in keys:
        try:
            value = section.get(key)
        except (AttributeError, KeyError):
            value = None
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _first_safe_url(section: configparser.SectionProxy | dict[str, str] | None,
                    *keys: str) -> str | None:
    """Return the first valid URL instead of stopping at a non-URL repository label."""
    for key in keys:
        value = _get(section, key)
        safe = _safe_url(value)
        if safe:
            return safe
    return None


def _sync_vortex_source_metadata(
    mod_attributes: dict[str, Any], download_metadata: dict[str, Any],
    source_kind: str, source_url: str | None, nexus_mod_id: Any,
) -> None:
    """Make preserved Vortex sidecars agree with the canonical MO2 source fields."""
    if not source_kind or source_kind == "unknown":
        return
    if source_kind == "website" and not has_positive_nexus_id(nexus_mod_id):
        mod_attributes.pop("modId", None)
        mod_attributes.pop("fileId", None)
    mod_attributes["source"] = source_kind
    if source_url:
        mod_attributes["url"] = source_url
        mod_attributes["homepage"] = source_url

    info = download_metadata.get("modInfo")
    if not isinstance(info, dict):
        info = {}
        download_metadata["modInfo"] = info
    info["source"] = source_kind
    meta = info.get("meta")
    if not isinstance(meta, dict):
        meta = {}
        info["meta"] = meta
    meta["source"] = source_kind
    if source_kind == "website":
        meta.pop("sourceURI", None)
        info.pop("nexus", None)
    details = meta.get("details")
    if not isinstance(details, dict):
        details = {}
        meta["details"] = details
    if source_url:
        details["url"] = source_url
        details["homepage"] = source_url


def _manifest_base(game_domain: str, game_name: str | None, manager: str,
                   profile_name: str, description: str) -> dict[str, Any]:
    package_id = f"{_slug(game_domain)}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    return {
        "format": FORMAT_ID,
        "schemaVersion": SCHEMA_VERSION,
        "package": {
            "id": package_id,
            "name": f"{game_name or game_domain} - {profile_name}",
            "description": description,
            "createdAt": _now(),
            "toolVersion": __version__,
            "tags": ["metadata-companion", manager],
        },
        "game": {
            "domain": game_domain,
            "displayName": game_name or game_domain,
            "gameVersion": None,
            "platform": "Windows",
        },
        "source": {
            "manager": manager,
            "applicationVersion": None,
            "profileName": profile_name,
            "url": None,
            "externalId": None,
            "revision": None,
        },
        "mods": [],
        "profiles": [],
        "extensions": {},
    }


def _safe_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    from urllib.parse import urlsplit, urlunsplit
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        # Drop credentials, query and fragment to avoid exporting secrets.
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    except ValueError:
        return None


def _vortex_rule_dependency_summaries(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize non-order Vortex relationship rules without changing their native payload."""
    result: list[dict[str, Any]] = []
    for raw in rules:
        if not isinstance(raw, dict):
            continue
        payload = raw.get("rule") if isinstance(raw.get("rule"), dict) else raw
        if not isinstance(payload, dict):
            continue
        kind = str(payload.get("type") or raw.get("type") or "").strip().casefold()
        summary_type = vortex_native_relation_summary_type(kind)
        if summary_type is None:
            continue
        reference = payload.get("reference") if isinstance(payload.get("reference"), dict) else {}
        target_id = reference.get("id") or reference.get("modId") or reference.get("mod_id")
        target_name = (reference.get("customFileName") or reference.get("modName")
                       or reference.get("name") or reference.get("fileName"))
        if not target_id and not target_name:
            continue
        result.append({
            "type": summary_type,
            "targetVortexModId": str(target_id) if target_id is not None else None,
            "targetName": str(target_name) if target_name else None,
            "source": "Vortex modRules",
            "rawRule": deepcopy(raw),
        })
    return result


def _convert_dependency(dep: Any, fallback_type: str = "required") -> dict[str, Any] | None:
    """Normalize dependency metadata while preserving the original target identity field.

    ``modId``, ``fileId``, ``modRef`` and ``name`` are not interchangeable.
    Keeping the field provenance lets the offline resolver use only identities
    that can be checked against the selected active profile without guessing.
    """
    if isinstance(dep, (str, int)):
        target = str(dep).strip()
        if not target:
            return None
        return {
            "modRef": target, "targetReferenceField": "untyped",
            "targetReferenceValue": target, "type": fallback_type,
            "versionRange": None, "condition": None, "sourceUrl": None,
            "notes": None,
        }
    if not isinstance(dep, dict):
        return None

    target_fields = (
        ("modRef", "modRef"),
        ("vortexModKey", "vortexModKey"),
        ("fileId", "fileId"),
        ("nexusFileId", "nexusFileId"),
        ("modId", "modId"),
        ("nexusModId", "nexusModId"),
        ("id", "id"),
        ("name", "name"),
        ("modName", "modName"),
        ("title", "title"),
        ("customFileName", "customFileName"),
    )
    target_field = next(
        ((field, dep.get(key)) for field, key in target_fields
         if dep.get(key) is not None and str(dep.get(key)).strip()),
        None,
    )
    if target_field is None:
        return None
    target_reference_field, raw_target = target_field
    target = str(raw_target).strip()
    kind = str(dep.get("type") or dep.get("dependencyType") or fallback_type).casefold()
    aliases = {
        "required": "required", "requires": "required", "dependency": "required", "required_mod": "required", "mod_requirement": "required",
        "recommended": "recommended", "recommendation": "recommended",
        "recommends": "recommended", "recommend": "recommended",
        "provides": "provides",
        "optional": "optional", "incompatible": "incompatible",
        "conflict": "incompatible", "conflicts": "incompatible",
        "load_after": "load_after", "load-after": "load_after", "after": "load_after",
        "conditional": "conditional",
    }
    kind = aliases.get(kind, "other")
    result = {
        "modRef": target,
        "targetReferenceField": target_reference_field,
        "targetReferenceValue": target,
        "type": kind,
        "versionRange": dep.get("versionRange") or dep.get("minVersion") or dep.get("version"),
        "condition": dep.get("condition"),
        "sourceUrl": _safe_url(dep.get("url") or dep.get("sourceUrl")),
        "notes": dep.get("notes"),
        "sourceField": dep.get("sourceField"),
        "sourceFieldPath": dep.get("sourceFieldPath"),
    }
    # Preserve secondary exact identifiers as corroboration, but never let them
    # silently override the primary field or select a different package.
    for output_key, input_keys in (
        ("targetFileId", ("fileId", "nexusFileId")),
        ("targetModId", ("nexusModId", "modId")),
        ("targetVortexModKey", ("vortexModKey",)),
        ("targetName", ("name", "modName", "title", "customFileName")),
    ):
        for input_key in input_keys:
            value = dep.get(input_key)
            if value is not None and str(value).strip():
                result[output_key] = str(value).strip()
                break
    excluded = {
        "modRef", "vortexModKey", "fileId", "nexusFileId", "modId", "nexusModId",
        "id", "name", "modName", "title", "customFileName", "type",
        "dependencyType", "versionRange", "minVersion", "version", "condition",
        "url", "sourceUrl", "notes", "sourceField", "sourceFieldPath",
    }
    extensions = {key: value for key, value in dep.items() if key not in excluded}
    if extensions:
        result["extensions"] = extensions
    return result


def _vortex_mod_key_for_manifest_record(record: dict[str, Any]) -> str | None:
    """Read the stored Vortex key used only to attach descriptive rule metadata."""
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    value = (vortex.get("vortexModKey") or provenance.get("vortexModKey")
             or other.get("vortexModKey") or other.get("modId"))
    text = str(value or "").strip()
    return text or None


def _manifest_rule_target_descriptor(record: dict[str, Any]) -> dict[str, Any]:
    """Build descriptive matcher fields from a complete source mod record."""
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
    mod_info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    download_meta = mod_info.get("meta") if isinstance(mod_info.get("meta"), dict) else {}
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    details = download_meta.get("details") if isinstance(download_meta.get("details"), dict) else {}
    custom_name = attrs.get("customFileName")
    mod_name = attrs.get("modName") or record.get("name") or attrs.get("name")
    version = (record.get("version") or attrs.get("version")
               or download_meta.get("fileVersion"))
    archive_name = (archive.get("fileName") or attrs.get("fileName")
                    or download.get("fileName") or download_meta.get("fileName"))
    archive_format = (archive.get("format") or attrs.get("fileFormat")
                      or (Path(str(archive_name)).suffix.lstrip(".") if archive_name else None))
    nexus_id = identifiers.get("nexusModId") or attrs.get("modId") or details.get("modId")
    file_id = identifiers.get("nexusFileId") or attrs.get("fileId") or details.get("fileId")
    descriptor_identifiers = {
        "nexusModId": nexus_id,
        "nexusFileId": file_id,
    }
    descriptor: dict[str, Any] = {
        "customFileName": str(custom_name or "").strip(),
        "modName": str(mod_name or "").strip(),
        "version": str(version or "").strip(),
        "archive": {
            "fileName": str(archive_name or "").strip(),
            "format": str(archive_format or "").strip().lstrip("."),
        },
        "identifiers": descriptor_identifiers,
        "metadataSource": "source_mod_record",
        "metadataSources": {
            "name": "extensions.vortex.modAttributes.customFileName/modName or manifest.name",
            "version": "manifest.version or extensions.vortex.modAttributes.version or downloadMetadata.meta.fileVersion",
            "archive_filename": "manifest.archive.fileName or extensions.vortex.modAttributes.fileName or downloadMetadata.fileName",
            "nexus_mod_id": "manifest.identifiers.nexusModId or extensions.vortex.modAttributes.modId or downloadMetadata.meta.details.modId",
            "file_id": "manifest.identifiers.nexusFileId or extensions.vortex.modAttributes.fileId or downloadMetadata.meta.details.fileId",
        },
    }
    return descriptor


def _enrich_preserved_vortex_rule_references(
    records: list[dict[str, Any]], logger: logging.Logger,
    *, active_profile_refs: set[str] | None = None,
) -> tuple[int, int, int]:
    """Attach the selected profile's actual source record to each rule target.

    Native ``idHint``/``id`` pointers are used only to hydrate the original
    Vortex source record. When those pointers are unavailable, an exact archive
    ``fileMD5`` may hydrate a record only when it identifies one unique source
    entry. MD5 is not treated as a hash of deployed mod files or as a conflict
    winner. With ``active_profile_refs``, descriptors are copied only from the
    selected active list; a known inactive endpoint cannot be rebound by name.
    """
    source_by_vortex_key: dict[str, dict[str, Any]] = {}
    source_by_file_md5: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        key = _vortex_mod_key_for_manifest_record(record)
        record_id = str(record.get("id") or "").strip()
        if key:
            source_by_vortex_key[key] = record
        if record_id:
            source_by_vortex_key.setdefault(record_id, record)
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
        download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
        info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
        meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
        details = meta.get("details") if isinstance(meta.get("details"), dict) else {}
        md5 = str(attrs.get("fileMD5") or download.get("fileMD5")
                  or meta.get("fileMD5") or details.get("fileMD5") or "").strip().casefold()
        if re.fullmatch(r"[0-9a-f]{32}", md5):
            source_by_file_md5.setdefault(md5, []).append(record)

    active_refs = (set(str(value) for value in active_profile_refs)
                   if active_profile_refs is not None else None)
    owners = rules_seen = enriched = unresolved = inactive = 0
    for owner in records:
        if not isinstance(owner, dict):
            continue
        extensions = owner.get("extensions") if isinstance(owner.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        rules = vortex.get("modRules") if isinstance(vortex.get("modRules"), list) else []
        if not rules:
            continue
        owners += 1
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            rules_seen += 1
            payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
            reference = payload.get("reference") if isinstance(payload, dict) else None
            if isinstance(reference, str):
                reference = {"id": reference}
                payload["reference"] = reference
            if not isinstance(reference, dict):
                unresolved += 1
                continue
            # Native pointers hydrate only the source descriptor; they are not
            # promoted into a user-configured matching row. idHint has priority
            # over Vortex's native record id.
            reference_key = next((str(reference.get(field) or "").strip()
                                  for field in ("idHint", "id")
                                  if str(reference.get(field) or "").strip()), "")
            source_target = source_by_vortex_key.get(reference_key) if reference_key else None
            if source_target is None:
                md5 = str(reference.get("fileMD5") or reference.get("md5Hint") or "").strip().casefold()
                md5_matches = source_by_file_md5.get(md5, []) if re.fullmatch(r"[0-9a-f]{32}", md5) else []
                if len(md5_matches) == 1:
                    source_target = md5_matches[0]
                    reference_key = _vortex_mod_key_for_manifest_record(source_target) or str(source_target.get("id") or "")
            if source_target is None:
                # Vortex exports contain the selected active mods only. A
                # concrete reference key absent from that list cannot be
                # rebound to a similarly named active mod; both endpoints
                # must be members of this exact source profile. Do not retain
                # an unresolved machine-local id/idHint in the package.
                if active_refs is not None:
                    reference["mvtbTargetProfileMember"] = False
                    reference.pop("mvtbTargetDescriptor", None)
                    reference.pop("idHint", None)
                    reference.pop("id", None)
                    reference.pop("vortexModKey", None)
                    inactive += 1
                unresolved += 1
                continue
            source_target_ref = str(source_target.get("id") or "").strip()
            is_active_target = active_refs is None or source_target_ref in active_refs
            if active_refs is not None:
                # This marker is transfer-scoped. The rule translator consumes
                # and removes it before companion metadata is written.
                reference["mvtbTargetProfileMember"] = bool(is_active_target)
            if not is_active_target:
                reference.pop("mvtbTargetDescriptor", None)
                inactive += 1
                unresolved += 1
                continue
            # Always rebuild from the current active source record. A cached
            # descriptor can describe a different version or a prior profile.
            reference["mvtbTargetDescriptor"] = _manifest_rule_target_descriptor(source_target)
            # Replace native source-instance pointers with this package's
            # neutral manifest reference. The destination must be found using
            # portable metadata, never by carrying the original Vortex key.
            reference.pop("idHint", None)
            reference.pop("vortexModKey", None)
            reference["id"] = source_target_ref
            reference["modRef"] = source_target_ref
            enriched += 1
    if enriched or unresolved or inactive:
        logger.info(
            "Preserved Vortex rule metadata enrichment from selected source list: owners=%d rules=%d active_targets_enriched=%d inactive_targets=%d unresolved=%d; "
            "reference.id was used only as source relationship pointer, never as destination matching criterion",
            owners, rules_seen, enriched, inactive, unresolved,
        )
    return owners, enriched, unresolved


def _portable_vortex_file_expression(value: Any) -> str:
    """Normalize a filename like Vortex makeModReference().sanitizeExpression()."""
    if value in (None, ""):
        return ""
    basename = Path(str(value).replace("\\", "/")).name
    expression = Path(basename).stem
    expression = re.sub(r"\.\d+$", "", expression)
    expression = re.sub(r" \(\d+\)$", "", expression)
    return expression.strip().casefold()


def _portable_vortex_reference_matches_mod(reference: Any, mod: dict[str, Any]) -> bool:
    """Match a saved profile endpoint only by every available portable file identity field."""
    ref = reference if isinstance(reference, dict) else {}
    if not ref:
        return False
    extensions = mod.get("extensions") if isinstance(mod.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
    download_info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    meta = download_info.get("meta") if isinstance(download_info.get("meta"), dict) else {}
    archive = mod.get("archive") if isinstance(mod.get("archive"), dict) else {}

    checks: list[bool] = []
    wanted_md5 = str(ref.get("fileMD5") or ref.get("md5Hint") or "").strip().casefold()
    if wanted_md5:
        actual_md5 = str(
            attrs.get("fileMD5") or meta.get("fileMD5") or download.get("fileMD5") or ""
        ).strip().casefold()
        checks.append(bool(actual_md5 and actual_md5 == wanted_md5))

    wanted_logical = str(
        ref.get("logicalFileName") or ref.get("logicalFilename") or ""
    ).replace("\\", "/").strip().casefold()
    if wanted_logical:
        actual_logical = str(
            attrs.get("logicalFileName") or attrs.get("logicalFilename")
            or meta.get("logicalFileName") or meta.get("logicalFilename") or ""
        ).replace("\\", "/").strip().casefold()
        checks.append(bool(actual_logical and actual_logical == wanted_logical))

    wanted_expression = str(ref.get("fileExpression") or "").strip().casefold()
    if wanted_expression:
        actual_filename = (
            attrs.get("fileName") or meta.get("fileName")
            or download.get("fileName") or archive.get("fileName")
        )
        actual_expression = _portable_vortex_file_expression(actual_filename)
        checks.append(bool(actual_expression and actual_expression == wanted_expression))

    wanted_version = str(ref.get("versionMatch") or "").strip().casefold()
    if wanted_version:
        actual_version = str(
            mod.get("version") or attrs.get("version") or meta.get("fileVersion") or ""
        ).strip().casefold()
        checks.append(bool(actual_version and actual_version == wanted_version))

    return bool(checks) and all(checks)


def _rebind_mmt_profile_relationship_endpoints(
    profile_features: Any,
    manifest_mods: list[dict[str, Any]],
    logger: logging.Logger,
) -> dict[str, Any]:
    """Rebind deferred MMT profile endpoints only on one exact portable identity match.

    Unmatched endpoints remain pending. Multiple matches remain ambiguous. This
    updates portable MMT metadata only; it never creates native/global Vortex rules.
    """
    features = deepcopy(profile_features) if isinstance(profile_features, dict) else {}
    feature = features.get("mmtProfileRelationships")
    if not isinstance(feature, dict):
        return features
    mods = [item for item in manifest_mods if isinstance(item, dict) and str(item.get("id") or "").strip()]
    current_ids = {str(item.get("id")) for item in mods}
    stats = {
        "alreadyCurrent": 0, "rebound": 0,
        "pending": 0, "ambiguous": 0, "withoutPortableReference": 0,
    }
    for section_name in ("collections", "profileTransfers"):
        relationship_sets = feature.get(section_name) if isinstance(feature.get(section_name), dict) else {}
        for relationship_set in relationship_sets.values():
            if not isinstance(relationship_set, dict):
                continue
            rules = relationship_set.get("rules") if isinstance(relationship_set.get("rules"), list) else []
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                for endpoint in ("source", "target"):
                    ref_field = f"{endpoint}ModRef"
                    portable_field = f"portable{endpoint.title()}Reference"
                    state_field = f"{endpoint}Resolution"
                    current_ref = str(rule.get(ref_field) or "").strip()
                    if current_ref and current_ref in current_ids:
                        rule[state_field] = "already_current"
                        stats["alreadyCurrent"] += 1
                        continue
                    portable_reference = rule.get(portable_field)
                    if not isinstance(portable_reference, dict) or not portable_reference:
                        rule[state_field] = "no_portable_reference"
                        stats["withoutPortableReference"] += 1
                        continue
                    matches = [
                        mod for mod in mods
                        if _portable_vortex_reference_matches_mod(portable_reference, mod)
                    ]
                    if len(matches) == 1:
                        rule[ref_field] = str(matches[0]["id"])
                        rule[state_field] = "rebound_by_exact_portable_reference"
                        stats["rebound"] += 1
                    elif len(matches) > 1:
                        rule[state_field] = "ambiguous_portable_reference"
                        stats["ambiguous"] += 1
                    else:
                        rule[state_field] = "pending_mod_not_in_current_profile"
                        stats["pending"] += 1
    logger.info(
        "MMT profile relationship endpoint rebind: already_current=%d rebound=%d pending=%d ambiguous=%d without_portable_reference=%d; no Vortex global rules were written",
        stats["alreadyCurrent"], stats["rebound"], stats["pending"],
        stats["ambiguous"], stats["withoutPortableReference"],
    )
    feature["lastEndpointRebindSummary"] = dict(stats)
    return features


def vortex_export_to_manifest(export_path: Path | dict[str, Any],
                               logger: logging.Logger) -> tuple[dict[str, Any], dict[str, bytes]]:
    data = (json.loads(export_path.read_text(encoding="utf-8-sig"))
            if isinstance(export_path, Path) else export_path)
    if data.get("format") != EXPORT_FORMAT:
        raise ValueError(f"Unsupported Vortex export format: {data.get('format')!r}")
    game = data.get("game") if isinstance(data.get("game"), dict) else {}
    profile = data.get("profile") if isinstance(data.get("profile"), dict) else {}
    game_id = str(game.get("id") or "unknown-game")
    profile_name = str(profile.get("name") or "Vortex Profile")
    manifest = _manifest_base(game_id, game.get("name"), "vortex", profile_name,
                              "Metadata companion export from Vortex; mod archives are not embedded.")
    manifest["source"]["applicationVersion"] = data.get("vortexVersion")
    mods = data.get("mods")
    if not isinstance(mods, list):
        raise ValueError("Vortex export does not contain a mods array")

    profile_entries: list[dict[str, Any]] = []
    source_vortex_key_to_ref: dict[str, str] = {}
    extra_files: dict[str, bytes] = {}
    excluded_non_active = 0
    source_is_active_only = data.get("activeOnly") is True
    source_is_profile_membership = data.get("profileMembershipOnly") is True
    transfer_selection = data.get("transferSelection") if isinstance(data.get("transferSelection"), dict) else {}
    activation_status_selected = mod_status_selected(transfer_selection)
    transfer_deactivated_mods = bool(
        transfer_selection.get("transfer_deactivated_mods", False)
    )
    for index, item in enumerate(mods):
        if not isinstance(item, dict):
            logger.warning("Skipping malformed Vortex mod entry at index %d", index)
            continue
        # Explicitly disabled source-profile mods are excluded by default.
        # The opt-in retains them with enabled=False; uninstalled and unknown
        # profile states remain excluded in every mode. A missing enabled flag
        # is accepted only for trusted active-only exports.
        item_enabled = item.get("enabled")
        if item_enabled is False:
            if not transfer_deactivated_mods:
                excluded_non_active += 1
                continue
        elif item_enabled is not True and not source_is_active_only:
            excluded_non_active += 1
            continue
        # The source Vortex key is transiently used to hydrate native rule
        # endpoints, but must never become a portable manifest ID.
        mod_key = str(item.get("id") or item.get("modId") or f"source-entry-{index + 1}")
        archive_name = item.get("archiveName")
        display_name = str(item.get("name") or Path(str(archive_name or "")).stem or f"Vortex Mod {index + 1}").strip()
        local_id = f"vortex-mod-{index + 1:04d}-{_slug(display_name)}"
        source_vortex_key_to_ref[mod_key] = local_id
        archive_format = item.get("archiveFormat")
        categories = []
        if isinstance(item.get("categoryRecords"), list) and item.get("categoryRecords"):
            categories = [deepcopy(value) for value in item["categoryRecords"]
                          if isinstance(value, dict)
                          and (str(value.get("name") or "").strip()
                               or any(isinstance(part, dict) and str(part.get("name") or "").strip()
                                      for part in (value.get("path") if isinstance(value.get("path"), list) else [])))]
        else:
            # A numeric categoryId without a display name/path is only an
            # external manager ID, not a transferable category identity.
            # Do not create an ID-only category record: it cannot be mapped
            # safely to an MO2-local category and must not trigger warnings.
            raw_category_path = item.get("categoryPath") if isinstance(item.get("categoryPath"), list) else []
            category_name = str(item.get("categoryName") or "").strip()
            path_has_name = any(
                isinstance(part, dict) and str(part.get("name") or "").strip()
                for part in raw_category_path
            )
            if category_name or path_has_name:
                categories.append({
                    "id": item.get("categoryId"),
                    "name": category_name or next(
                        (str(part.get("name")).strip() for part in reversed(raw_category_path)
                         if isinstance(part, dict) and str(part.get("name") or "").strip()),
                        None,
                    ),
                    "path": raw_category_path,
                    "source": "vortex",
                })
        nexus_mod_id = item.get("nexusModId")
        nexus_file_id = item.get("nexusFileId")
        if not has_positive_nexus_id(nexus_mod_id):
            nexus_mod_id = None
        if not has_positive_nexus_id(nexus_file_id):
            nexus_file_id = None
        raw_mod_type_id = item.get("modTypeId")
        mod_type = raw_mod_type_id.strip() if isinstance(raw_mod_type_id, str) and raw_mod_type_id.strip() else None
        raw_vortex_attributes = item.get("vortexAttributes") if isinstance(item.get("vortexAttributes"), dict) else {}
        raw_download = item.get("vortexDownloadMetadata") if isinstance(item.get("vortexDownloadMetadata"), dict) else {}
        raw_download_info = raw_download.get("modInfo") if isinstance(raw_download.get("modInfo"), dict) else {}
        raw_download_meta = raw_download_info.get("meta") if isinstance(raw_download_info.get("meta"), dict) else {}
        raw_details = raw_download_meta.get("details") if isinstance(raw_download_meta.get("details"), dict) else {}
        source_url = (_safe_url(item.get("sourceUrl"))
                      or _safe_url(raw_vortex_attributes.get("url"))
                      or _safe_url(raw_vortex_attributes.get("homepage"))
                      or _safe_url(raw_details.get("url"))
                      or _safe_url(raw_details.get("homepage")))
        source_kind = normalize_source_kind(item.get("source"), source_url, nexus_mod_id)
        source = None
        if source_kind != "unknown" or source_url or nexus_mod_id:
            source = {
                "kind": source_kind,
                "name": source_kind,
                "url": source_url,
                "site": None,
                "externalId": nexus_mod_id,
            }
            if source_url:
                try:
                    from urllib.parse import urlsplit
                    source["site"] = urlsplit(source_url).hostname
                except ValueError:
                    pass
        vortex_attributes = deepcopy(raw_vortex_attributes)
        vortex_dependency_metadata = item.get("vortexDependencyMetadata") if isinstance(item.get("vortexDependencyMetadata"), dict) else vortex_attributes.get("mvtbVortexDependencyMetadata")
        if isinstance(vortex_dependency_metadata, dict):
            # Persist the complete source field arrays in a namespaced Vortex attribute
            # so that MO2 meta.ini can carry them through the reverse transfer.
            vortex_attributes["mvtbVortexDependencyMetadata"] = deepcopy(vortex_dependency_metadata)
        vortex_download_metadata = deepcopy(raw_download)
        if source_kind != "unknown":
            _sync_vortex_source_metadata(
                vortex_attributes, vortex_download_metadata, source_kind, source_url, nexus_mod_id
            )
        dependencies = []
        for dep in item.get("dependencies", []) if isinstance(item.get("dependencies"), list) else []:
            converted = _convert_dependency(dep)
            if converted:
                dependencies.append(converted)
        other_game = vortex_mod_nexus_domain(game_id, nexus_mod_id, raw_vortex_attributes, raw_download)
        mod_record = {
            "id": local_id,
            "name": display_name,
            "archive": {
                "fileName": archive_name,
                "format": archive_format,
                "sha256": item.get("archiveSha256") if item.get("archiveSha256") else None,
                "sizeBytes": item.get("archiveSizeBytes") if isinstance(item.get("archiveSizeBytes"), int) else None,
                **({"hash": item.get("archiveHash"), "hashAlgorithm": item.get("archiveHashAlgorithm") or "xxHash64", "hashEncoding": "base64"}
                   if item.get("archiveHash") else {}),
                "includedInBundle": False,
                "relativePath": None,
            } if archive_name or archive_format else None,
            "identifiers": {
                "nexusModId": nexus_mod_id,
                "nexusFileId": nexus_file_id,
                **({"nexusGameDomain": other_game} if other_game else {}),
                "other": {"gameId": game_id},
            },
            "version": item.get("version"),
            "categories": categories,
            "modType": mod_type,
            "source": source,
            "dependencies": dependencies,
            "fomod": item.get("fomod") if isinstance(item.get("fomod"), dict) else None,
            "pluginFiles": item.get("pluginFiles") if isinstance(item.get("pluginFiles"), list) else [],
            "pluginMasterDependencies": item.get("pluginMasterDependencies") if isinstance(item.get("pluginMasterDependencies"), list) else [],
            "nexusFileRequirements": item.get("nexusFileRequirements") if isinstance(item.get("nexusFileRequirements"), dict) else None,
            "fileOverrides": item.get("vortexFileOverrides") if isinstance(item.get("vortexFileOverrides"), list) else [],
            "notes": [],
            "extensions": {
                "transferBridge": {
                    **({"matchingIdentity": deepcopy(item.get("_mvtbMatchingIdentity"))}
                       if isinstance(item.get("_mvtbMatchingIdentity"), dict) else {}),
                    **({"matchingSelection": deepcopy(item.get("_mvtbMatchingSelection"))}
                       if isinstance(item.get("_mvtbMatchingSelection"), dict) else {}),
                },
                "vortex": {
                    "modTypeId": item.get("modTypeId"),
                    "modTypeName": item.get("modTypeName"),
                    "modRules": item.get("modRules") if isinstance(item.get("modRules"), list) else [],
                    "vortexRuleDependencies": item.get("vortexRuleDependencies") if isinstance(item.get("vortexRuleDependencies"), list) else [],
                    "dependencyMetadata": deepcopy(vortex_dependency_metadata) if isinstance(vortex_dependency_metadata, dict) else None,
                    "dependenciesKnown": bool(item.get("dependenciesKnown", False)),
                    "dependenciesSourceField": item.get("dependenciesSourceField"),
                    "provenance": item.get("provenance", {}),
                    "vortexModKey": mod_key,
                    "archiveId": item.get("archiveId"),
                    "sourceCategoryIds": item.get("categoryIds") if isinstance(item.get("categoryIds"), list) else [],
                    "unresolvedCategoryIds": item.get("unresolvedCategoryIds") if isinstance(item.get("unresolvedCategoryIds"), list) else [],
                    "categoryCatalogKeys": item.get("categoryCatalogKeys") if isinstance(item.get("categoryCatalogKeys"), list) else [],
                    "modAttributes": vortex_attributes,
                    "downloadMetadata": vortex_download_metadata,
                    "fileOverrides": item.get("vortexFileOverrides") if isinstance(item.get("vortexFileOverrides"), list) else [],
                    "profileModState": item.get("profileModState") if isinstance(item.get("profileModState"), dict) else {},
                    "installerChoices": (item.get("fomod") or {}).get("rawVortexChoices") if isinstance(item.get("fomod"), dict) else None,
                }
            },
        }
        page_requirements = item.get("nexusModPageRequirements")
        if isinstance(page_requirements, dict):
            mod_record["nexusModPageRequirements"] = deepcopy(page_requirements)
        manifest["mods"].append(mod_record)
        # An active-only snapshot proves that each included member was active.
        # When deactivated members were included, retain each explicit boolean.
        # If activation was unchecked by the user, preserve membership only.
        active_state = True if source_is_active_only else (item.get("enabled") if isinstance(item.get("enabled"), bool) else None)
        if not activation_status_selected:
            active_state = None
        profile_entry = {
            "modRef": local_id, "enabled": active_state,
            "priority": item.get("priority") if isinstance(item.get("priority"), int) else None,
            "installPhase": item.get("installPhase") if isinstance(item.get("installPhase"), int) else None,
            "separator": None,
        }
        if isinstance(item.get("fomod"), dict):
            # Keep installer choices profile-scoped as well as on the mod
            # metadata record; the same concrete file may be installed with
            # different options in two different profiles.
            profile_entry["fomod"] = deepcopy(item["fomod"])
        profile_entries.append(profile_entry)
        logger.debug("Imported Vortex metadata: mod=%s nexusId=%s archive=%s modType=%s deps=%d known=%s",
                     mod_record["name"], nexus_mod_id, archive_name, mod_type, len(dependencies),
                     item.get("dependenciesKnown", False))

    active_profile_refs = {
        str(entry.get("modRef")) for entry in profile_entries
        if isinstance(entry, dict) and str(entry.get("modRef") or "").strip()
    }
    _rule_owners, enriched_rule_targets, unresolved_rule_targets = _enrich_preserved_vortex_rule_references(
        manifest["mods"], logger, active_profile_refs=active_profile_refs,
    )
    logger.info(
        "Vortex source-profile membership guard: included_profile_members=%d excluded_non_active=%d "
        "active_only_source=%s transfer_deactivated_mods=%s legacy_membership_source=%s",
        len(profile_entries), excluded_non_active, source_is_active_only,
        transfer_deactivated_mods, source_is_profile_membership,
    )
    # Rule semantics and original reference IDs remain preserved. The added
    # descriptor is source metadata only; the destination is selected later by
    # the configured shared Mod Matching rows.
    logger.info(
        "Vortex rule metadata preserved with source descriptors: mod_owners=%d enriched_targets=%d unresolved_targets=%d; destination selection is delegated to shared Mod Matching rows",
        sum(1 for item in manifest["mods"] if isinstance(item, dict)
            and isinstance(item.get("extensions"), dict)
            and isinstance(item["extensions"].get("vortex"), dict)
            and isinstance(item["extensions"]["vortex"].get("modRules"), list)),
        enriched_rule_targets, unresolved_rule_targets,
    )
    active_dependency_declarations = sum(
        len(record.get("dependencies", []))
        for record in manifest["mods"]
        if isinstance(record, dict) and isinstance(record.get("dependencies"), list)
    )
    active_requires_rule_count = sum(
        1
        for record in manifest["mods"] if isinstance(record, dict)
        for extensions in [record.get("extensions") if isinstance(record.get("extensions"), dict) else {}]
        for vortex_ext in [extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}]
        for raw_rule in [vortex_ext.get("modRules") if isinstance(vortex_ext.get("modRules"), list) else []]
        for rule in raw_rule if isinstance(rule, dict)
        if str(((rule.get("rule") if isinstance(rule.get("rule"), dict) else rule).get("type")
                or rule.get("type") or "")).strip().casefold() in {"requires", "required"}
    )
    logger.info(
        "Vortex active-profile dependencies prepared: active_mod_owners=%d native_requires_rules=%d companion_dependency_metadata_entries=%d; native requires rules provide the MO2 base order, while non-rule metadata remains separate",
        len(manifest["mods"]), active_requires_rule_count, active_dependency_declarations,
    )
    portable_profile_features = _rebind_mmt_profile_relationship_endpoints(
        profile.get("features", {}) if isinstance(profile.get("features"), dict) else {},
        manifest["mods"], logger,
    )
    manifest["profiles"] = [{
        # A profile ID inside a portable bundle is only a package-local key.
        # Do not copy the exporting Vortex installation's profile GUID.
        "id": "profile-1",
        "name": profile_name,
        "manager": "vortex",
        "gameDomain": game_id,
        "mods": profile_entries,
        "pluginOrder": data.get("pluginOrder") if isinstance(data.get("pluginOrder"), list) else [],
        "settings": {},
        "extensions": {
            "vortex": {"rules": data.get("profileRules", []),
                       "features": portable_profile_features},
            # When activation status was intentionally unchecked, enabled=None
            # still represents a list pre-filtered from the real selected
            # Vortex profile. Preserve that proof for both target import paths.
            "transferBridge": {"sourceProfileActiveOnly": bool(source_is_active_only)},
        },
    }]
    unknown_deps = sum(1 for item in mods if isinstance(item, dict) and not item.get("dependenciesKnown", False))
    fomod_known = sum(1 for item in mods if isinstance(item, dict) and isinstance(item.get("fomod"), dict) and item["fomod"].get("selectionState") == "known")
    fomod_partial = sum(1 for item in mods if isinstance(item, dict) and isinstance(item.get("fomod"), dict) and item["fomod"].get("selectionState") == "partial")
    fomod_not_applicable = sum(1 for item in mods if isinstance(item, dict) and isinstance(item.get("fomod"), dict) and item["fomod"].get("selectionState") == "not_applicable")
    fomod_unknown = max(0, len(mods) - fomod_known - fomod_partial - fomod_not_applicable)
    manifest["extensions"]["transferSelection"] = dict(transfer_selection)
    preserved_rule_count = sum(
        len(vortex_ext.get("modRules", []))
        for item in manifest["mods"]
        if isinstance(item, dict)
        for extensions in [item.get("extensions") if isinstance(item.get("extensions"), dict) else {}]
        for vortex_ext in [extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}]
        if isinstance(vortex_ext.get("modRules"), list)
    )
    manifest["extensions"]["vortexExport"] = {
        "exportVersion": data.get("exportVersion"),
        "dependenciesUnknownCount": unknown_deps,
        "fomodKnownCount": fomod_known,
        "fomodPartialCount": fomod_partial,
        "fomodNotApplicableCount": fomod_not_applicable,
        "fomodUnknownCount": fomod_unknown,
        "ruleMetadataPreservedUnchanged": enriched_rule_targets == 0 and unresolved_rule_targets == 0,
        "ruleTargetDescriptorsEnriched": enriched_rule_targets,
        "ruleTargetDescriptorsUnresolved": unresolved_rule_targets,
        "preservedRuleCount": preserved_rule_count,
        "ruleTargetMatching": "shared_configured_mod_matching",
        "activeOwnerDependencyDeclarationCount": active_dependency_declarations,
        "activeRequiresRuleCount": active_requires_rule_count,
        "fileConflictAnalysis": bind_file_conflict_pairs_to_refs(
            deepcopy(data.get("fileConflictAnalysis")), source_vortex_key_to_ref,
        ) if isinstance(data.get("fileConflictAnalysis"), dict) else {"status": "not_available", "pairs": []},
        "note": "Only enabled Vortex profile mods are exported as rule owners and eligible rule targets. A rule is eligible only when both endpoints belong to the selected active source list and both receive a successful Mod Matching result. The active source record supplies the actual custom name, version and archive metadata; when its version is absent, the configured name-and-version row may resolve it only if exactly one active source entry has that name. A concrete reference key outside the active source list is never rebound to another version. The reference key is used only to inspect the rule relationship and retrieve source metadata, never as a destination matching criterion Destination selection is performed exclusively by the user's configured shared Mod Matching rows. No separate direct-ID, MD5, filename-prefix, fuzzy, or version-constraint rule matcher is applied. During Vortex-to-MO2 profile import, native global modRules.requires relationships establish weak initial priority preferences; explicit global before/after rules are stronger constraints. Actual fileOverrides are compared against read-only inventories of active Vortex staging folders and can add a global MO2 edge only when all shared files between a mapped mod pair have one consistent explicit winner. Mixed winners, unresolved shared files, incomplete scans and individual-file rules are not flattened into one global priority. The resulting graph is stably topologically sorted and each final position records its incoming reasons. Other dependency declarations remain preserved separately as companion metadata and are not converted into global overwrite priority. Saved Vortex installerChoices are read first for all active source mods. Only when the optional original-archive counter-check is enabled are the original archives inspected afterward for fomod/ModuleConfig.xml; found, absent, and unverified results are compared with the saved selections and included in the transfer report. When the checkbox is disabled, no archive paths are resolved and no archive inspection or comparison is performed.",
    }
    strip_local_vortex_mod_keys(manifest, source_vortex_key_to_ref)
    logger.info(
        "Removed machine-local Vortex mod keys from portable Profile Transfer export: records=%d references_rewritten=%d",
        len(source_vortex_key_to_ref), sum(1 for _key, _ref in source_vortex_key_to_ref.items()),
    )
    logger.info("Converted Vortex export: mods=%d", len(manifest["mods"]))
    logger.info("Vortex dependency metadata coverage: unknown=%d", unknown_deps)
    logger.info("Vortex FOMOD selection coverage: known=%d partial=%d not_applicable=%d unknown=%d",
                fomod_known, fomod_partial, fomod_not_applicable, fomod_unknown)
    return manifest, extra_files


def _get_files(dir_path: Path, suffixes: tuple[str, ...]) -> list[str]:
    """Find plugin files with scandir; avoid Path.rglob's per-entry Path overhead."""
    wanted = {suffix.casefold() for suffix in suffixes}
    result: list[str] = []
    pending: list[tuple[Path, str]] = [(dir_path, "")]
    while pending:
        current, relative_parent = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            relative = f"{relative_parent}/{entry.name}" if relative_parent else entry.name
                            pending.append((Path(entry.path), relative))
                        elif entry.is_file(follow_symlinks=False) and Path(entry.name).suffix.casefold() in wanted:
                            relative = f"{relative_parent}/{entry.name}" if relative_parent else entry.name
                            result.append(relative)
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(result, key=str.casefold)


def _decode_json_setting(raw: str | None) -> Any:
    if not raw:
        return None
    value: Any = raw.strip()
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            break
    return value


def _index_mo2_download_archives(downloads_dir: Path | None, logger: logging.Logger) -> dict[str, list[Path]]:
    """Index archive basenames once for an export instead of rescanning per mod."""
    index: dict[str, list[Path]] = {}
    if downloads_dir is None or not downloads_dir.is_dir():
        return index
    try:
        for path in downloads_dir.rglob("*"):
            try:
                if path.is_file():
                    index.setdefault(path.name.casefold(), []).append(path.resolve())
            except OSError:
                continue
    except OSError as exc:
        logger.warning("Could not completely index MO2 downloads folder %s: %s", downloads_dir, exc)
    for key in list(index):
        index[key] = sorted(set(index[key]), key=lambda item: str(item).casefold())
    logger.info("Indexed MO2 download archives for FOMOD reconstruction: files=%d names=%d",
                sum(len(paths) for paths in index.values()), len(index))
    return index


def _find_mo2_installation_archive(downloads_dir: Path | None, archive_name: str | None,
                                   archive_index: dict[str, list[Path]] | None = None) -> Path | None:
    """Resolve one MO2 installationFile without guessing among duplicate names."""
    if downloads_dir is None or not archive_name or not downloads_dir.is_dir():
        return None
    raw = str(archive_name).replace("\\", "/").strip()
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            pass
    wanted = candidate.name.casefold()
    if not wanted:
        return None
    index = archive_index if archive_index is not None else _index_mo2_download_archives(downloads_dir, logging.getLogger(__name__))
    matches = index.get(wanted, [])
    return matches[0] if len(matches) == 1 else None


def _mo2_fomod_from_ini(
    ini: configparser.ConfigParser, logger: logging.Logger, mod_name: str,
    *, mod_dir: Path | None = None, archive_path: Path | None = None,
    nexus_mod_id: Any = None, fomod_plus_database: list[dict[str, Any]] | None = None,
    runtime_context_provider: Callable[[Any], dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """Use exact per-mod FOMOD Plus data before MMT data and archive inference."""
    plugins = ini["Plugins"] if ini.has_section("Plugins") else None
    # FOMOD Plus writes its effective choices to each installed mod's meta.ini.
    # This is the most specific source (including installations of multiple
    # versions of one Nexus mod), so return immediately without opening its
    # archive or scanning the installed mod directory.
    raw_plus = _decode_json_setting(_get(plugins, "fomod%20plus\\fomod", "fomod plus\\fomod"))
    plus_record = fomod_plus_meta_record(raw_plus, mod_name=mod_name, logger=logger)
    plus_fallback: dict[str, Any] | None = None
    if plus_record is not None and plus_record.get("selectionState") in {"known", "complete"}:
        return plus_record
    if plus_record is not None:
        # A present but incomplete FOMOD Plus block is useful provenance, not
        # a reason to stop.  Reconstruct from the installed folder and exact
        # original archive before falling back to partial saved metadata.
        plus_fallback = plus_record
        logger.info(
            "FOMOD Plus per-mod record is incomplete; checking MMT metadata and installed-file reconstruction: mod=%s groups=%d",
            mod_name, len(plus_record.get("selections") or []),
        )

    custom = _metadata_section(ini)
    preserved = _decode_json_setting(_get(custom, "fomodSelectionsJson"))
    if not isinstance(preserved, dict):
        # The optional MVTB MO2 installer stores the original choice payload
        # through MO2's native per-mod plugin settings API.
        preserved = _decode_json_setting(_get(
            plugins,
            "mvtb%20archive%20installer\\fomodselectionsjson",
            "mvtb archive installer\\fomodselectionsjson",
        ))
    preserved_fallback: dict[str, Any] | None = None
    if isinstance(preserved, dict) and isinstance(preserved.get("selections"), list):
        state = str(preserved.get("selectionState") or "").casefold()
        if preserved.get("selections") and state in {"", "known"}:
            preserved.setdefault("installerType", "fomod")
            preserved.setdefault("selectionState", "known")
            preserved.setdefault("rawReference", "meta.ini [Bridge Metadata]")
            preserved.setdefault("selectionSource", "mmt_saved_metadata")
            return preserved
        if preserved.get("selections"):
            preserved_fallback = preserved
            logger.info("Stored MMT FOMOD record is partial; checking remaining sources: mod=%s state=%s",
                        mod_name, state or "unspecified")

    db_record = fomod_plus_database_record(
        fomod_plus_database or [], nexus_mod_id, mod_name, logger,
    )
    if mod_dir is not None and archive_path is not None:
        reconstructed = reconstruct_fomod_from_installed_files(
            mod_dir, archive_path, logger,
            runtime_context_provider=runtime_context_provider,
        )
        if reconstructed.get("selectionState") in {"known", "not_applicable"}:
            return reconstructed
        logger.info(
            "FOMOD reconstruction did not fully resolve the installed selection; retaining the best saved hint: mod=%s state=%s",
            mod_name, reconstructed.get("selectionState"),
        )

    # Choose the richest partial record only after attempting reconstruction.
    # The global database remains last because it is keyed by Nexus mod ID,
    # not by the installed file/version.
    fallback_records = [plus_fallback, preserved_fallback, db_record]
    fallback_records = [item for item in fallback_records if isinstance(item, dict)]
    if fallback_records:
        return max(
            fallback_records,
            key=lambda item: (
                len(item.get("selections") or []),
                1 if item.get("selectionSource") == "fomod_plus_meta_ini" else 0,
            ),
        )
    if mod_dir is not None and archive_path is not None:
        return reconstructed
    return None


def _normalize_mo2_category_id(value: Any) -> str | None:
    """Return the main MO2 category ID, ignoring empty/None sentinels.

    MO2 writes all categories of a mod in one value, the main one first:
    ``category="5,12"``, with a comma also for a single one. Some MO2 meta.ini files contain ``category=-1,`` for an unassigned
    category. That is not a broken category reference and must not become a
    warning during an otherwise successful export.
    """
    if value in (None, ""):
        return None
    raw = str(value).strip().strip('"').split(",")[0]
    try:
        category_id = int(raw)
    except (TypeError, ValueError):
        return None
    return str(category_id) if category_id > 0 else None



# Entries of a mod that only MO2 knows, in MO2's spelling, and the selection they belong to.
_MO2_NATIVE_ENTRIES = {
    "notes": None, "comments": None, "color": None, "converted": None, "validated": None,
    "endorsed": "identifiers", "tracked": "identifiers", "nexusCategory": "identifiers",
    "ignoredVersion": "version", "newestVersion": "version",
}
_TRANSFER_TAG = re.compile(r"\{transfer:[^{}]*\}")


def _mo2_native_entries(general: Any, chosen: dict[str, Any]) -> dict[str, str]:
    """Read the notes, markers and states that MO2 keeps about a mod."""
    return {key: value for key, group in _MO2_NATIVE_ENTRIES.items()
            if (group is None or chosen.get(group, True)) and (value := _get(general, key.casefold()))}


def _mo2_native_updates(
    record: dict[str, Any], chosen: dict[str, Any], current: configparser.ConfigParser,
    same_mod: bool, overwrite: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return the [General] and [installedFiles] entries an MO2 mod still lacks.

    What the target already says about a mod stays unless the user overwrites it.
    """
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    source = extensions.get("mo2") if isinstance(extensions.get("mo2"), dict) else {}
    native = source.get("nativeGeneral") if isinstance(source.get("nativeGeneral"), dict) else {}
    target = current["General"] if current.has_section("General") else {}
    general: dict[str, str] = {}
    for key, group in _MO2_NATIVE_ENTRIES.items():
        value, existing = native.get(key), _get(target, key.casefold())
        if (not isinstance(value, str) or not value or "\n" in value or "\r" in value
                or not (group is None or (same_mod and chosen.get(group, True)))):
            continue
        if key == "comments" and existing and not _TRANSFER_TAG.sub("", existing).strip():
            # MMT itself wrote this tag when it created the mod.
            value, existing = value if existing in value else f"{value} {existing}", None
        if not existing or overwrite:
            general[key] = value
    files = [item for item in source.get("installedFiles") or [] if isinstance(item, dict)]
    installed: dict[str, str] = {}
    if same_mod and chosen.get("identifiers", True) and files and not _parse_installed_files_section(current):
        for index, item in enumerate(files, start=1):
            installed.update({f"{index}\\{key}": str(item[key]) for key in ("modid", "fileid")
                              if str(item.get(key) or "").lstrip("-").isdigit()})
        installed["size"] = str(len(files))
    return general, installed


def _parse_installed_files_section(ini: configparser.ConfigParser) -> list[dict[str, str]]:
    """Parse MO2's indexed [installedFiles] key/value format.

    Current MO2 metadata stores indexed pairs as ``1\\modid`` and
    ``1\\fileid`` plus a ``size`` key.
    """
    if not ini.has_section("installedFiles"):
        return []
    indexed: dict[str, dict[str, str]] = {}
    result: list[dict[str, str]] = []
    for raw_key, raw_value in ini.items("installedFiles"):
        key = str(raw_key or "").strip().casefold().replace("/", "\\")
        value = str(raw_value or "").strip()
        if not value or key == "size":
            continue
        match = re.fullmatch(r"(\d+)\\(modid|fileid)", key)
        if match:
            indexed.setdefault(match.group(1), {})[match.group(2)] = value
            continue
    for index in sorted(indexed, key=lambda value: int(value)):
        item = indexed[index]
        if item.get("modid") or item.get("fileid"):
            result.append({key: item[key] for key in ("modid", "fileid") if item.get(key)})
    # Keep only meaningful unique pairs while retaining rows with one missing
    # side so diagnostics can show incomplete MO2 metadata.
    unique: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in result:
        marker = (str(item.get("modid") or ""), str(item.get("fileid") or ""))
        if marker not in seen:
            seen.add(marker)
            unique.append(item)
    return unique


def _derive_nexus_ids_from_installed_files(
    modid: str | None, fileid: str | None, installed_files: list[dict[str, str]], logger: logging.Logger,
    mod_name: str,
) -> tuple[str | None, str | None]:
    """Use [installedFiles] as a cautious identity fallback; never choose among alternatives."""
    normalized_modid = modid if has_positive_nexus_id(modid) else None
    normalized_fileid = fileid if has_positive_nexus_id(fileid) else None
    positive_pairs = [
        (str(item.get("modid") or "").strip(), str(item.get("fileid") or "").strip())
        for item in installed_files if isinstance(item, dict)
        and has_positive_nexus_id(item.get("modid")) and has_positive_nexus_id(item.get("fileid"))
    ]
    if normalized_modid is None:
        candidates = sorted({pair[0] for pair in positive_pairs}, key=int)
        if len(candidates) == 1:
            normalized_modid = candidates[0]
        elif len(candidates) > 1:
            logger.warning("MO2 [installedFiles] has multiple Nexus mod IDs; leaving mod ID unresolved: mod=%s ids=%s", mod_name, candidates)
    if normalized_fileid is None:
        compatible = sorted({file_value for pair_mod, file_value in positive_pairs
                             if not normalized_modid or pair_mod == normalized_modid}, key=int)
        if len(compatible) == 1:
            normalized_fileid = compatible[0]
        elif len(compatible) > 1:
            logger.warning("MO2 [installedFiles] has multiple candidate Nexus file IDs; leaving file ID unresolved: mod=%s modid=%s fileids=%s", mod_name, normalized_modid, compatible)
    return normalized_modid, normalized_fileid


def _match_nexus_file_id_from_page_archive(
    archive_name: Any, page_requirements: Any,
) -> tuple[str | None, str, list[dict[str, str]]]:
    """Resolve an exact archive filename against the parent Nexus mod's file list.

    This is deliberately not a filename-number heuristic. The Nexus file ID is
    accepted only when the GraphQL mod-page response returns one unique file
    record whose ``name`` exactly matches the MO2 installationFile basename.
    """
    archive_text = str(archive_name or "").strip().replace("\\", "/")
    archive_basename = archive_text.rsplit("/", 1)[-1].casefold()
    if not archive_basename:
        return None, "archive_name_missing", []
    if not isinstance(page_requirements, dict):
        return None, "mod_page_file_metadata_missing", []
    files = page_requirements.get("nexusModFiles")
    if not isinstance(files, list):
        return None, "mod_page_file_metadata_missing", []
    matches: list[dict[str, str]] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        candidate_name = str(item.get("name") or item.get("fileName") or "").strip().replace("\\", "/")
        candidate_basename = candidate_name.rsplit("/", 1)[-1].casefold()
        file_id = str(item.get("fileId") or item.get("id") or "").strip()
        if candidate_basename == archive_basename and has_positive_nexus_id(file_id):
            matches.append({"fileId": file_id, "name": candidate_name})
    distinct_ids = {item["fileId"] for item in matches}
    if len(distinct_ids) == 1:
        return next(iter(distinct_ids)), "exact_archive_filename_match", matches
    if len(distinct_ids) > 1:
        return None, "ambiguous_exact_archive_filename_match", matches
    return None, "no_exact_archive_filename_match", []

def export_mo2(mods_dir: Path, profile_dir: Path | None, game_domain: str,
               profile_name: str, downloads_dir: Path | None,
               output: Path,
               logger: logging.Logger,
               selection: dict[str, bool] | None = None,
               progress_callback: Any | None = None,
               preserve_matching_identity: bool = False,
               mo2_base_dir: Path | None = None,
               fomod_enrichment_callback: Callable[[dict[str, Any]], str] | None = None,
               mo2_instance_root: Path | None = None) -> dict[str, Any]:
    if not mods_dir.is_dir():
        raise FileNotFoundError(f"MO2 mods directory not found: {mods_dir}")
    from .fomod_runtime_context import make_mo2_runtime_context_provider
    runtime_context_provider = make_mo2_runtime_context_provider(
        profile_dir, mods_dir, logger, mo2_instance_root=mo2_instance_root,
    )
    manifest = _manifest_base(game_domain, game_domain, "mo2", profile_name,
                              "Metadata companion export from MO2; mod archives are not embedded.")
    mod_dirs = sorted((p for p in mods_dir.iterdir() if p.is_dir()), key=lambda p: p.name.casefold())
    scan_dirs = [p for p in mod_dirs if p.name.casefold() != "overwrite"
                 and not _is_mo2_separator_name(p.name)]
    scan_total = len(scan_dirs)
    chosen_selection = normalize_selection(selection)
    transfer_deactivated_mods = bool(chosen_selection.get("transfer_deactivated_mods", False))
    # FOMOD Plus keeps a MO2-wide JSON database (fomod.db) in basePath(). Read
    # it once, then use its saved selections before considering archive scans.
    fomod_plus_database = (
        load_fomod_plus_database(mo2_base_dir or mods_dir.parent, logger)
        if selection is None or selection.get("fomod", True) else []
    )
    # The empty-dataset fallback is based on the MO2 instance, not only the
    # selected profile. A saved FOMOD Plus record on a disabled or currently
    # unlisted mod still proves that this manager has a populated source
    # dataset; it must not trigger an indiscriminate scan of unrelated active
    # archives. Reading meta.ini is a metadata-only preflight (no archive I/O).
    manager_fomod_plus_record_keys: set[str] = set()
    if chosen_selection.get("fomod", True):
        for source_mod_dir in scan_dirs:
            source_meta_ini = _read_ini(source_mod_dir / "meta.ini")
            source_plugins = source_meta_ini["Plugins"] if source_meta_ini.has_section("Plugins") else None
            source_raw_plus = _decode_json_setting(_get(
                source_plugins, "fomod%20plus\\fomod", "fomod plus\\fomod",
            ))
            if fomod_plus_meta_record(source_raw_plus, mod_name=source_mod_dir.name, logger=None):
                manager_fomod_plus_record_keys.add(f"meta:{source_mod_dir.name.casefold()}")
        for db_index, db_entry in enumerate(fomod_plus_database):
            if not isinstance(db_entry, dict):
                continue
            if fomod_plus_database_record(
                [db_entry], db_entry.get("modId"), str(db_entry.get("displayName") or ""), logger=None,
            ):
                db_identity = str(db_entry.get("modId") or db_entry.get("displayName") or db_index).strip().casefold()
                manager_fomod_plus_record_keys.add(f"database:{db_identity}")
    manager_fomod_plus_record_count = len(manager_fomod_plus_record_keys)
    fomod_plus_dataset_stats = {
        "detected": bool(manager_fomod_plus_record_count),
        "managerWideRecordCount": manager_fomod_plus_record_count,
        "knownRecords": 0,
        "partialRecords": 0,
    }
    # Read the active profile membership once, before opening per-mod metadata.
    # This lets the single mod-folder pass skip inactive/unlisted mods entirely,
    # including their dependency JSON, FOMOD choices and plugin file walks.
    profile_modlist_lines: list[str] | None = None
    active_profile_name_keys: set[str] | None = None
    if profile_dir and profile_dir.is_dir():
        profile_modlist_path = profile_dir / "modlist.txt"
        if profile_modlist_path.is_file():
            profile_modlist_lines = profile_modlist_path.read_text(
                encoding="utf-8-sig", errors="replace"
            ).splitlines()
            allowed_markers = {"+", "-"} if transfer_deactivated_mods else {"+"}
            active_profile_name_keys = {
                line.strip()[1:].strip().casefold()
                for line in profile_modlist_lines
                if line.strip() and not line.strip().startswith("#")
                and len(line.strip()) >= 2 and line.strip()[0] in allowed_markers
                and not _is_mo2_separator_name(line.strip()[1:])
            }
    if progress_callback:
        try:
            progress_callback(0, scan_total, "Starting MO2 mod scan", "scan")
        except Exception:
            logger.debug("MO2 scan progress callback rejected initial update", exc_info=True)
    category_store = Mo2CategoryStore.open(mods_dir.parent, mods_dir, logger)
    nexus_category_names = category_store.nexus_names() if chosen_selection["categories"] else {}
    if nexus_category_names:
        manifest.setdefault("extensions", {})["nexusCategories"] = nexus_category_names
    name_to_id: dict[str, str] = {}
    profile_mods: list[dict[str, Any]] = []
    exported_disabled_profile_members = 0
    mod_records: dict[str, dict[str, Any]] = {}
    preserved_profile_rules: list[dict[str, Any]] | None = None
    preserved_profile_features: dict[str, Any] | None = None
    mo2_archive_index: dict[str, list[Path]] | None = None
    pending_fomod_archive_checks: list[dict[str, Any]] = []
    pending_fomod_reconstructions: list[dict[str, Any]] = []
    for index, mod_dir in enumerate(scan_dirs):
        meta_ini_path = mod_dir / "meta.ini"
        meta_ini_exists = meta_ini_path.is_file()
        meta_ini_sha256: str | None = None
        meta_ini_snapshot_error: str | None = None
        if meta_ini_exists:
            try:
                meta_ini_sha256 = hashlib.sha256(meta_ini_path.read_bytes()).hexdigest()
            except OSError as exc:
                meta_ini_snapshot_error = str(exc)
        if (active_profile_name_keys is not None
                and mod_dir.name.casefold() not in active_profile_name_keys):
            if progress_callback:
                try:
                    progress_callback(index + 1, scan_total,
                                      f"Skipped inactive MO2 mod metadata: {strip_mod_name_version_suffix(mod_dir.name)}", "scan")
                except Exception:
                    logger.debug("MO2 scan progress callback failed for inactive %s", mod_dir.name, exc_info=True)
            continue
        ini = _read_ini(mod_dir / "meta.ini")
        general = ini["General"] if ini.has_section("General") else None
        custom = _metadata_section(ini)
        modid = _get(general, "modid", "nexusmodid")
        if modid is None:
            modid = _get(custom, "nexusmodid", "modid")
        # MO2 uses non-positive mod IDs (commonly -1) for non-Nexus mods.
        # Do not let these sentinels masquerade as real Nexus IDs.
        if modid is not None and not has_positive_nexus_id(modid):
            modid = None
        fileid = _get(custom, "nexusfileid", "fileid") or _get(general, "fileid")
        installed_files = _parse_installed_files_section(ini)
        native_general = _mo2_native_entries(general, chosen_selection)
        modid, fileid = _derive_nexus_ids_from_installed_files(
            modid, fileid, installed_files, logger, mod_dir.name,
        )
        other_game = mod_nexus_domain(game_domain, _get(general, "gamename")) if modid else None
        version = _get(general, "version") or _get(custom, "version")
        raw_category_id = _get(general, "category") or _get(custom, "categoryid")
        category_id = _normalize_mo2_category_id(raw_category_id)
        category_path = category_store.path_for_id(category_id, logger) if category_id else []
        category_name = category_path[-1]["name"] if category_path else None
        if category_id and not category_path:
            logger.info("MO2 category id has no resolvable name in categories.dat; category will be omitted: mod=%s category_id=%s",
                        mod_dir.name, category_id)
        # MO2 normally stores the originating download as General.installationFile.
        # Some metadata companion/import tools use alternate keys; retain those
        # as fallbacks so the original archive identity survives conversion.
        archive_name = (_get(general, "installationfile", "archive", "archivefile", "filename")
                        or _get(custom, "archivename", "installationfile", "filename"))
        mod_type = _get(custom, "modtypeid", "modtype")
        # Native MO2 custom website metadata is stored as [General] url plus
        # hasCustomURL=true. repository is usually the literal "Nexus" and is
        # not the website address. Read the enabled custom URL first, then
        # companion/legacy URL fields, validating each candidate independently.
        custom_url_enabled = str(_get(general, "hascustomurl") or "").casefold() in {"1", "true", "yes", "on"}
        native_general_url = _first_safe_url(general, "url")
        native_custom_url = native_general_url if custom_url_enabled else None
        source_url = (native_custom_url
                      or _first_safe_url(custom, "sourceurl", "modpage", "homepage", "url")
                      or native_general_url
                      or _first_safe_url(general, "homepage", "modpage", "sourceurl", "repository"))
        source_name = _get(custom, "sourcename", "source")
        source_kind = normalize_source_kind(
            source_name, source_url, modid, custom_url=bool(native_custom_url and custom_url_enabled)
        )
        # Native MO2 fields take precedence over stale Vortex companion values.
        if native_custom_url:
            source_kind = "website"
        elif has_positive_nexus_id(modid):
            source_kind = "nexus"
        elif source_url:
            source_kind = normalize_source_kind(source_kind, source_url, modid)
        source_name = source_kind if source_kind != "unknown" else (source_name or source_kind)
        # An MO2 custom website record with modid=-1 is not a Nexus record.
        # Also discard any stale companion file ID so it cannot re-create a
        # misleading Nexus download association when the mod moves back to Vortex.
        if source_kind == "website" and not has_positive_nexus_id(modid):
            fileid = None
        vortex_mod_key = _get(custom, "vortexmodkey")
        vortex_mod_attributes: dict[str, Any] = {}
        vortex_download_metadata: dict[str, Any] = {}
        vortex_file_overrides: list[Any] = []
        vortex_profile_mod_state: dict[str, Any] = {}
        vortex_source_category_ids: list[Any] = []
        vortex_unresolved_category_ids: list[Any] = []
        for option, target in (("vortexmodattributesjson", vortex_mod_attributes),
                               ("vortexdownloadmetadatajson", vortex_download_metadata),
                               ("vortexfileoverridesjson", vortex_file_overrides),
                               ("vortexprofilemodstatejson", vortex_profile_mod_state),
                               ("vortexsourcecategoryidsjson", vortex_source_category_ids),
                               ("vortexunresolvedcategoryidsjson", vortex_unresolved_category_ids)):
            raw_json = _get(custom, option)
            if raw_json:
                try:
                    decoded = json.loads(raw_json)
                    if isinstance(decoded, dict) and isinstance(target, dict):
                        target.update(decoded)
                    elif isinstance(decoded, list) and isinstance(target, list):
                        target.extend(decoded)
                except json.JSONDecodeError:
                    logger.warning("Invalid %s in %s", option, mod_dir / "meta.ini")
        # The MO2 [General] source fields are authoritative. Repair older
        # companion sidecars that may still say source=unknown and omit the URL.
        _sync_vortex_source_metadata(
            vortex_mod_attributes, vortex_download_metadata, source_kind, source_url, modid
        )
        raw_profile_rules = (_get(custom, "vortexprofilerulesjson")
                             if chosen_selection.get("mod_rules", True) else None)
        if raw_profile_rules:
            try:
                decoded_rules = json.loads(raw_profile_rules)
                if isinstance(decoded_rules, list):
                    if preserved_profile_rules is None:
                        preserved_profile_rules = [value for value in decoded_rules if isinstance(value, dict)]
                    elif preserved_profile_rules != decoded_rules:
                        logger.warning("Vortex profile rules differ between MO2 mod metadata files; keeping the first copy: %s", mod_dir.name)
            except json.JSONDecodeError:
                logger.warning("Invalid vortexProfileRulesJson in %s", mod_dir / "meta.ini")
        raw_profile_features = _get(custom, "vortexprofilefeaturesjson")
        if raw_profile_features:
            try:
                decoded_features = json.loads(raw_profile_features)
                if isinstance(decoded_features, dict):
                    if preserved_profile_features is None:
                        preserved_profile_features = decoded_features
                    elif preserved_profile_features != decoded_features:
                        logger.warning("Vortex profile features differ between MO2 mod metadata files; keeping the first copy: %s", mod_dir.name)
            except json.JSONDecodeError:
                logger.warning("Invalid vortexProfileFeaturesJson in %s", mod_dir / "meta.ini")
        metadata: dict[str, Any] = {}
        for field, keys in {
            "author": ("author",), "uploader": ("uploader",), "description": ("description",),
            "bugMessage": ("bugmessage",), "pictureUrl": ("pictureurl",),
            "fileMD5": ("filemd5",), "fileSize": ("filesize", "filesizebytes"),
            "newestFileId": ("newestfileid",), "uploadedTimestamp": ("uploadedtimestamp",),
            "updatedTimestamp": ("updatedtimestamp",),
        }.items():
            value = _get(general, *keys) or _get(custom, *keys)
            if value is not None:
                if field in {"fileSize", "newestFileId", "uploadedTimestamp", "updatedTimestamp"}:
                    try:
                        metadata[field] = int(value)
                    except (TypeError, ValueError):
                        metadata[field] = value
                else:
                    metadata[field] = value
        if vortex_mod_attributes:
            # Vortex values are authoritative for fields MO2 does not natively model.
            for key, value in vortex_mod_attributes.items():
                if value not in (None, "") and key not in {"name", "modName", "customFileName", "fileName", "logicalFileName"}:
                    metadata.setdefault(key, value)
        dependency_list: list[dict[str, Any]] = []
        raw_deps = _get(custom, "dependenciesjson") if chosen_selection.get("dependencies", True) else None
        preserved_plugin_master_dependencies: list[dict[str, Any]] = []
        raw_plugin_masters = _get(custom, "pluginmasterdependenciesjson") if chosen_selection.get("dependencies", True) else None
        if raw_plugin_masters:
            try:
                parsed = json.loads(raw_plugin_masters)
                if isinstance(parsed, list):
                    preserved_plugin_master_dependencies = [item for item in parsed if isinstance(item, dict)]
            except json.JSONDecodeError:
                logger.warning("Invalid pluginMasterDependenciesJson in %s", mod_dir / "meta.ini")
        nexus_file_requirements: dict[str, Any] | None = None
        raw_nexus_requirements = _get(custom, "nexusfilerequirementsjson") if chosen_selection.get("dependencies", True) else None
        if raw_nexus_requirements:
            try:
                parsed = json.loads(raw_nexus_requirements)
                if isinstance(parsed, dict):
                    nexus_file_requirements = parsed
            except json.JSONDecodeError:
                logger.warning("Invalid nexusFileRequirementsJson in %s", mod_dir / "meta.ini")
        nexus_mod_page_requirements: dict[str, Any] | None = None
        raw_nexus_mod_page_requirements = _get(custom, "nexusmodpagerequirementsjson") if chosen_selection.get("dependencies", True) else None
        if raw_nexus_mod_page_requirements:
            try:
                parsed = json.loads(raw_nexus_mod_page_requirements)
                if isinstance(parsed, dict):
                    nexus_mod_page_requirements = parsed
            except json.JSONDecodeError:
                logger.warning("Invalid nexusModPageRequirementsJson in %s", mod_dir / "meta.ini")
        if raw_deps:
            try:
                dep_value = json.loads(raw_deps)
                if isinstance(dep_value, list):
                    dependency_list = [d for d in (_convert_dependency(x) for x in dep_value) if d]
            except json.JSONDecodeError:
                logger.warning("Invalid dependenciesJson in %s", mod_dir / "meta.ini")
        raw_mod_rules = _get(custom, "modrulesjson") if (chosen_selection.get("mod_rules", True) or chosen_selection.get("dependencies", True)) else None
        preserved_mod_rules: list[dict[str, Any]] = []
        if raw_mod_rules:
            try:
                rules_value = json.loads(raw_mod_rules)
                if isinstance(rules_value, list):
                    preserved_mod_rules = [rule for rule in rules_value if isinstance(rule, dict)]
            except json.JSONDecodeError:
                logger.warning("Invalid modRulesJson in %s", mod_dir / "meta.ini")
        mod_ref = f"mo2-{_slug(mod_dir.name)}-{modid or index}"
        if mod_ref in mod_records:
            mod_ref += f"-{index}"
        name_to_id[mod_dir.name.casefold()] = mod_ref
        archive_info: dict[str, Any] | None = None
        if archive_name:
            stored_archive_hash = (
                _get(custom, "archivehash") if chosen_selection.get("archive", True) else None
            )
            archive_info = {"fileName": archive_name, "format": Path(archive_name).suffix.lstrip(".").lower() or None,
                            "sha256": None, "sizeBytes": None, "includedInBundle": False, "relativePath": None}
            if stored_archive_hash:
                archive_info.update({"hash": stored_archive_hash, "hashAlgorithm": "xxHash64", "hashEncoding": "base64"})
            if downloads_dir:
                archive_path = downloads_dir / archive_name
                if not archive_path.is_file() or archive_path.is_symlink():
                    # MO2 may store downloads in nested folders. Resolve a
                    # basename only when it is unique; never guess among copies.
                    if mo2_archive_index is None:
                        mo2_archive_index = _index_mo2_download_archives(downloads_dir, logger)
                    archive_path = _find_mo2_installation_archive(
                        downloads_dir, archive_name, mo2_archive_index,
                    ) or archive_path
                try:
                    archive_stat = archive_path.stat()
                    if archive_path.is_file() and not archive_path.is_symlink():
                        if (chosen_selection.get("archive", True)
                                and chosen_selection.get("calculate_archive_file_size", True)):
                            archive_info["sizeBytes"] = int(archive_stat.st_size)
                        archive_info["fileTime"] = int(archive_stat.st_mtime * 1000)
                        known_md5 = metadata.get("fileMD5")
                        if known_md5:
                            archive_info["fileMD5"] = str(known_md5)
                        if chosen_selection.get("archive", True) and chosen_selection.get("calculate_archive_file_hash", False):
                            from .wabbajack import xxhash64_file_base64
                            archive_info.update({
                                "hash": xxhash64_file_base64(archive_path),
                                "hashAlgorithm": "xxHash64",
                                "hashEncoding": "base64",
                            })
                            logger.info("Calculated Wabbajack-compatible archive hash: mod=%s archive=%s", mod_dir.name, archive_path.name)
                except OSError as exc:
                    logger.warning("Could not calculate/read source archive metadata for %s (%s): %s", mod_dir.name, archive_name, exc)
        source = None
        if source_name or source_url or modid:
            source_site = None
            if source_url:
                try:
                    from urllib.parse import urlsplit
                    source_site = urlsplit(source_url).hostname
                except ValueError:
                    source_site = None
            source = {"kind": source_kind, "name": source_kind,
                      "url": source_url, "site": source_site, "externalId": modid}
        fomod_record = None
        needs_reconstruction = False
        plus_detection_record: dict[str, Any] | None = None
        if chosen_selection.get("fomod", True):
            # Phase 1 is read-only: obtain only persisted per-mod FOMOD Plus or
            # MMT metadata. Archive inspection is deferred until the complete
            # source dataset has been examined, so a partially populated Plus
            # dataset does not trigger a scan of unrelated mods.
            fomod_record = _mo2_fomod_from_ini(
                ini, logger, mod_dir.name, nexus_mod_id=modid,
                fomod_plus_database=fomod_plus_database,
                runtime_context_provider=runtime_context_provider,
            )
            needs_reconstruction = (
                fomod_record is None
                or str(fomod_record.get("selectionState") or "").casefold() not in {"known", "complete"}
            )
        # Dataset detection is independent of which source wins for the
        # exported normalized selection. A partial FOMOD Plus record still
        # counts as detected even when richer MMT metadata is selected as the
        # usable fallback for the transfer.
        plugins_ini = ini["Plugins"] if ini.has_section("Plugins") else None
        raw_plus_data = _decode_json_setting(_get(
            plugins_ini, "fomod%20plus\\fomod", "fomod plus\\fomod",
        ))
        plus_detection_record = fomod_plus_meta_record(
            raw_plus_data, mod_name=mod_dir.name, logger=None,
        )
        # Count a matched global fomod.db row as a source FOMOD Plus record
        # too. MO2 FOMOD Plus stores data both in per-mod meta.ini entries and
        # in its MO2-wide JSON database; the latter must stop the empty-dataset
        # fallback for profiles that have a matching entry.
        plus_database_detection_record = (
            fomod_plus_database_record(fomod_plus_database, modid, mod_dir.name, logger=None)
            if fomod_plus_database else None
        )
        if isinstance(plus_detection_record, dict) or isinstance(plus_database_detection_record, dict):
            fomod_plus_dataset_stats["detected"] = True
            plus_detection_record_for_stats = (
                plus_detection_record if isinstance(plus_detection_record, dict)
                else plus_database_detection_record
            )
            plus_state = str(plus_detection_record_for_stats.get("selectionState") or "").casefold()
            if plus_state in {"known", "complete"}:
                fomod_plus_dataset_stats["knownRecords"] += 1
            elif plus_state == "partial":
                fomod_plus_dataset_stats["partialRecords"] += 1
                # The native Plus record itself is defective even if a separate
                # MMT-preserved record currently supplies a complete selection.
                # Reconstructing it is still an explicit Reconstruct operation.
                needs_reconstruction = True
        if chosen_selection.get("dependencies", True):
            plugin_scan = scan_mod_plugin_masters(mod_dir, logger)
            scanned_by_file = {
                str(item.get("pluginFile") or "").casefold(): item
                for item in plugin_scan.get("pluginMasterDependencies", [])
                if isinstance(item, dict)
            }
            parsed_plugin_files = {str(value).casefold() for value in plugin_scan.get("parsedPluginFiles", [])}
            for preserved in preserved_plugin_master_dependencies:
                plugin_key = str(preserved.get("pluginFile") or "").casefold()
                current_plugin_keys = {str(value).casefold() for value in plugin_scan.get("pluginFiles", [])}
                if (plugin_key and plugin_key in current_plugin_keys
                        and plugin_key not in parsed_plugin_files and plugin_key not in scanned_by_file):
                    scanned_by_file[plugin_key] = deepcopy(preserved)
            plugin_master_dependencies = sorted(
                scanned_by_file.values(), key=lambda item: str(item.get("pluginFile") or "").casefold()
            )
            plugin_files = plugin_scan.get("pluginFiles", [])
        else:
            plugin_files = _get_files(mod_dir, (".esp", ".esm", ".esl"))
            plugin_master_dependencies = []
        # A [v...] suffix identifies the physical side-by-side MO2 folder,
        # not the logical mod. Keep the actual folder name separately below
        # so the transfer can still locate/copy the correct files.
        strip_mod_name_version_suffix_fields(vortex_mod_attributes)
        record = {
            "id": mod_ref,
            "name": strip_mod_name_version_suffix(mod_dir.name),
            "archive": archive_info,
            "identifiers": {"nexusModId": modid, "nexusFileId": fileid,
                            **({"nexusGameDomain": other_game} if other_game else {}), "other": {}},
            "version": version,
            "metadata": metadata,
            "categories": ([{"id": str(category_id), "name": category_name,
                              "path": category_path, "source": "mo2"}] if category_id else []),
            "modType": mod_type,
            "source": source,
            "dependencies": dependency_list,
            "fomod": fomod_record,
            "pluginFiles": plugin_files,
            "pluginMasterDependencies": plugin_master_dependencies,
            "nexusFileRequirements": nexus_file_requirements,
            "fileOverrides": deepcopy(vortex_file_overrides),
            "notes": [],
            "extensions": {
                "mo2": {
                    "metaIniPresent": (mod_dir / "meta.ini").is_file(),
                    "hasRootFolder": any(child.is_dir() and child.name.casefold() == "root" for child in mod_dir.iterdir()),
                    "installedFiles": installed_files,
                    **({"nativeGeneral": native_general} if native_general else {}),
                    "priorityFromProfile": None,
                    "modTypeStoredByCompanion": bool(mod_type),
                    "sourceManager": _get(custom, "sourcemanager"),
                    # Internal source-folder reference keeps direct MO2->Vortex
                    # staging functional when the exported display name is omitted.
                    "sourceFolderName": mod_dir.name,
                },
                **({"vortex": {
                    "modRules": preserved_mod_rules,
                    "vortexRuleDependencies": _vortex_rule_dependency_summaries(preserved_mod_rules),
                    "dependenciesKnown": (_get(custom, "dependenciesknown") or "").casefold() == "true",
                    "dependenciesSourceField": "MO2 companion metadata",
                    "vortexModKey": vortex_mod_key,
                    "modAttributes": vortex_mod_attributes,
                    "downloadMetadata": vortex_download_metadata,
                    "fileOverrides": deepcopy(vortex_file_overrides),
                    "profileModState": deepcopy(vortex_profile_mod_state),
                    "sourceCategoryIds": deepcopy(vortex_source_category_ids),
                    "unresolvedCategoryIds": deepcopy(vortex_unresolved_category_ids),
                    "provenance": {"preservedFromPreviousManager": "vortex",
                                   **({"vortexModKey": vortex_mod_key} if vortex_mod_key else {})},
                }} if (preserved_mod_rules or vortex_mod_key or vortex_mod_attributes
                      or vortex_download_metadata or vortex_file_overrides or vortex_profile_mod_state
                      or vortex_source_category_ids or vortex_unresolved_category_ids
                      or _get(custom, "dependenciesknown") is not None or raw_deps is not None
                      or (_get(custom, "sourcemanager") or "").casefold() == "vortex") else {}),
            },
        }
        nexus_category = "" if category_name else nexus_category_id(record) or _get(general, "nexuscategory")
        if nexus_category in nexus_category_names:
            # The mod has only a Nexus category number. MO2 knows the names of the Nexus categories.
            name = nexus_category_names[nexus_category]
            record["categories"] = [{
                "id": nexus_category, "name": name, "source": "vortex",
                "path": [{"id": nexus_category, "name": name, "nexusIds": [int(nexus_category)]}],
            }]
        if isinstance(nexus_mod_page_requirements, dict):
            record["nexusModPageRequirements"] = nexus_mod_page_requirements
        mod_records[mod_ref] = record
        manifest["mods"].append(record)
        if chosen_selection.get("fomod", True):
            pending_fomod_archive_checks.append({
                "modName": mod_dir.name,
                "archiveName": archive_name,
                "modDir": mod_dir,
                "metaIniPath": meta_ini_path,
                "metaIniExists": meta_ini_exists,
                "metaIniSha256": meta_ini_sha256,
                "metaIniSnapshotError": meta_ini_snapshot_error,
                "record": record,
                "hasFomodPlusRecord": (
                    isinstance(plus_detection_record, dict)
                    or isinstance(plus_database_detection_record, dict)
                ),
                "plusSelectionState": (
                    str((plus_detection_record or plus_database_detection_record).get("selectionState") or "").casefold()
                    if isinstance(plus_detection_record or plus_database_detection_record, dict) else None
                ),
                "needsReconstruction": bool(needs_reconstruction),
                "selectionState": (fomod_record or {}).get("selectionState") if isinstance(fomod_record, dict) else "missing",
            })
        logger.debug("Scanned MO2 mod: name=%s modid=%s fileid=%s archive=%s", mod_dir.name, modid, fileid, archive_name)
        if progress_callback:
            try:
                progress_callback(
                    index + 1, scan_total,
                    f"Scanned mod: {strip_mod_name_version_suffix(mod_dir.name)}", "scan",
                )
            except Exception:
                logger.debug("MO2 scan progress callback failed for %s", mod_dir.name, exc_info=True)

    # Phase 2: choose the smallest source-justified archive set. Verify means
    # all selected profile mod archives. With Verify off, an entirely empty
    # MO2 FOMOD Plus dataset also triggers a one-time full discovery scan. If
    # Plus data exists, only records that are structurally defective are
    # inspected for reconstruction; mods without Plus records are not assumed
    # to be FOMOD mods.
    if chosen_selection.get("fomod", True):
        verify_all_fomod_archives = bool(chosen_selection.get("fomod_archive_check", False))
        no_plus_dataset = not bool(fomod_plus_dataset_stats["detected"])
        if verify_all_fomod_archives or no_plus_dataset:
            selected_fomod_checks = list(pending_fomod_archive_checks)
            fomod_archive_scan_scope = (
                "all_selected_mod_archives_verify_enabled" if verify_all_fomod_archives
                else "all_selected_mod_archives_no_mo2_fomod_plus_records"
            )
        elif chosen_selection.get("reconstruct_fomod", True):
            selected_fomod_checks = [
                item for item in pending_fomod_archive_checks
                if item.get("hasFomodPlusRecord") and item.get("needsReconstruction")
            ]
            fomod_archive_scan_scope = "defective_mo2_fomod_plus_records_only"
        else:
            selected_fomod_checks = []
            fomod_archive_scan_scope = "source_mo2_fomod_plus_data_only_no_reconstruction"

        logger.info(
            "MO2 FOMOD archive-check scope: scope=%s plus_records=%d candidates=%d verify=%s reconstruct=%s",
            fomod_archive_scan_scope,
            int(fomod_plus_dataset_stats["knownRecords"]) + int(fomod_plus_dataset_stats["partialRecords"]),
            len(selected_fomod_checks), verify_all_fomod_archives,
            bool(chosen_selection.get("reconstruct_fomod", True)),
        )
        def report_fomod_check(done: int, label: str) -> None:
            if progress_callback and selected_fomod_checks:
                try:
                    progress_callback(done, len(selected_fomod_checks), label, "fomod_archive_check")
                except Exception:
                    logger.debug("MO2 FOMOD archive-check progress callback failed", exc_info=True)

        def archive_of(item: dict[str, Any]) -> Path | None:
            nonlocal mo2_archive_index
            if downloads_dir is None or not item.get("archiveName"):
                return None
            if mo2_archive_index is None:
                mo2_archive_index = _index_mo2_download_archives(downloads_dir, logger)
            return _find_mo2_installation_archive(downloads_dir, str(item["archiveName"]), mo2_archive_index)

        from .archive_read_ahead import reading_ahead
        for check_index, item in enumerate(reading_ahead(selected_fomod_checks, archive_of, logger), start=1):
            report_fomod_check(check_index - 1, f"Checked original archive for FOMOD config: {item['modName']}")
            archive_path_for_fomod = None
            archive_name_for_fomod = item.get("archiveName")
            if downloads_dir is not None and archive_name_for_fomod:
                try:
                    if mo2_archive_index is None:
                        mo2_archive_index = _index_mo2_download_archives(downloads_dir, logger)
                    archive_path_for_fomod = _find_mo2_installation_archive(
                        downloads_dir, str(archive_name_for_fomod), mo2_archive_index,
                    )
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.warning(
                        "Could not resolve MO2 source archive for FOMOD check: mod=%s archive=%s error=%s",
                        item["modName"], archive_name_for_fomod, exc,
                    )
            if archive_path_for_fomod is None:
                logger.info(
                    "MO2 FOMOD archive check could not resolve one unique original archive: mod=%s archive=%s",
                    item["modName"], archive_name_for_fomod or "unknown",
                )
                continue
            try:
                from .fomod_reconstruction import read_fomod_module_config_identity
                fomod_archive_identity = read_fomod_module_config_identity(archive_path_for_fomod, logger)
                current_fomod = item["record"].get("fomod")
                if isinstance(current_fomod, dict):
                    current_fomod = deepcopy(current_fomod)
                    current_fomod.update(fomod_archive_identity)
                elif fomod_archive_identity.get("moduleConfigSha256"):
                    current_fomod = {
                        "installerType": "fomod", "selections": [],
                        "selectionState": "unknown",
                        "selectionSource": "original_archive_identity_check",
                        **fomod_archive_identity,
                    }
                if isinstance(current_fomod, dict):
                    item["record"]["fomod"] = current_fomod
                logger.info(
                    "MO2 FOMOD ModuleConfig identity check: mod=%s archive=%s state=%s",
                    item["modName"], archive_path_for_fomod.name,
                    fomod_archive_identity.get("moduleConfigIdentityState"),
                )
                if (item.get("needsReconstruction")
                        and fomod_archive_identity.get("moduleConfigIdentityState") == "verified"):
                    pending_fomod_reconstructions.append({
                        "modName": item["modName"],
                        "archiveName": archive_path_for_fomod.name,
                        "modDir": item["modDir"],
                        "archivePath": archive_path_for_fomod,
                        "metaIniPath": item["metaIniPath"],
                        "metaIniExists": item["metaIniExists"],
                        "metaIniSha256": item["metaIniSha256"],
                        "metaIniSnapshotError": item["metaIniSnapshotError"],
                        "record": item["record"],
                        "moduleConfigIdentity": fomod_archive_identity,
                        "selectionState": item.get("selectionState") or "missing",
                    })
            except OperationCancelled:
                raise
            except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
                logger.warning(
                    "Could not verify MO2 FOMOD ModuleConfig identity for %s: %s",
                    item["modName"], exc,
                )

        report_fomod_check(len(selected_fomod_checks), "FOMOD archives checked")

    fomod_enrichment_summary: dict[str, Any] = {
        # The all-archive discovery fallback also runs with Verify and
        # Reconstruct unchecked when the selected source profile contains no
        # FOMOD Plus records at all. Report that check as enabled as well.
        "enabled": bool(chosen_selection.get("fomod", True) and selected_fomod_checks),
        "candidateCount": len(pending_fomod_reconstructions),
        "decision": "not_required",
        "reconstructedCount": 0,
        "unresolvedCount": 0,
        "nativeWriteBackCount": 0,
        "nativeWriteBackFailedCount": 0,
        "archiveCheckCandidateCount": len(selected_fomod_checks) if chosen_selection.get("fomod", True) else 0,
        "archiveCheckScope": fomod_archive_scan_scope if chosen_selection.get("fomod", True) else "fomod_disabled",
        "sourceFomodPlusRecordCount": int(fomod_plus_dataset_stats["managerWideRecordCount"]),
        "verifyRequested": bool(chosen_selection.get("fomod_archive_check", False)),
    }
    if pending_fomod_reconstructions:
        # Every eligible archive has now been checked. The single callback is
        # the only point that can authorize reconstruction in this export.
        reconstruct_automatically = bool(chosen_selection.get("reconstruct_fomod", True))
        decision = "yes" if reconstruct_automatically else "no"
        if reconstruct_automatically:
            logger.info(
                "MO2 FOMOD reconstruction was automatically authorized by the 'Reconstruct defective or missing FOMOD data' option: candidates=%d",
                len(pending_fomod_reconstructions),
            )
        else:
            logger.info("MO2 FOMOD reconstruction candidates collected, but reconstruction is disabled; the source records remain unchanged")
        fomod_enrichment_summary["decision"] = decision
        if decision == "yes":
            for item in pending_fomod_reconstructions:
                try:
                    reconstructed = reconstruct_fomod_from_installed_files(
                        item["modDir"], item["archivePath"], logger,
                        runtime_context_provider=runtime_context_provider,
                    )
                    if reconstructed.get("selectionState") == "known":
                        reconstructed = deepcopy(reconstructed)
                        reconstructed.update(item.get("moduleConfigIdentity") or {})
                        item["record"]["fomod"] = reconstructed
                        write_back = _write_native_fomod_plus_meta_ini(
                            item["metaIniPath"], reconstructed, logger,
                            expected_exists=bool(item.get("metaIniExists")),
                            expected_sha256=item.get("metaIniSha256"),
                            snapshot_error=item.get("metaIniSnapshotError"),
                            replace_partial=bool(chosen_selection.get("reconstruct_fomod", True)),
                        )
                        item["record"]["fomodWriteBack"] = write_back
                        if write_back.get("status") in {"written", "already_complete"}:
                            fomod_enrichment_summary["nativeWriteBackCount"] += 1
                        elif write_back.get("status") not in {"not_applicable", "not_required"}:
                            fomod_enrichment_summary["nativeWriteBackFailedCount"] += 1
                        fomod_enrichment_summary["reconstructedCount"] += 1
                        logger.info(
                            "MO2 FOMOD selection reconstructed after complete archive scan and user approval: mod=%s archive=%s groups=%d native_write_back=%s",
                            item["modName"], item["archiveName"], len(reconstructed.get("selections") or []),
                            write_back.get("status"),
                        )
                    else:
                        fomod_enrichment_summary["unresolvedCount"] += 1
                        logger.warning(
                            "MO2 FOMOD reconstruction remained %s after user approval: mod=%s archive=%s",
                            reconstructed.get("selectionState"), item["modName"], item["archiveName"],
                        )
                except OperationCancelled:
                    raise
                except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
                    fomod_enrichment_summary["unresolvedCount"] += 1
                    logger.warning(
                        "Could not reconstruct MO2 FOMOD selection after user approval: mod=%s archive=%s error=%s",
                        item["modName"], item["archiveName"], exc,
                    )
        else:
            logger.info(
                "MO2 FOMOD enrichment was not authorized; decision=%s candidates=%d; no selection was reconstructed or written",
                decision, len(pending_fomod_reconstructions),
            )
    manifest.setdefault("extensions", {})["fomodEnrichment"] = fomod_enrichment_summary

    # Report MO2 FOMOD Plus availability as two independent facts. The DLL
    # check is limited to the selected instance's direct plugins directory.
    try:
        from .mo2_instance import detect_mo2_fomod_plus_plugins
        fomod_plus_plugin = detect_mo2_fomod_plus_plugins(mo2_instance_root or mo2_base_dir or mods_dir.parent)
    except (OSError, RuntimeError, ValueError) as exc:
        fomod_plus_plugin = {"detected": False, "state": "unavailable", "files": []}
        logger.warning("Could not inspect the selected MO2 instance for FOMOD Plus DLLs: %s", exc)
    fomod_plus_diagnostics = {
        "pluginDetected": bool(fomod_plus_plugin.get("detected")),
        "pluginState": str(fomod_plus_plugin.get("state") or "unknown"),
        "pluginFiles": list(fomod_plus_plugin.get("files") or []),
        "dataRecordDetected": bool(fomod_plus_dataset_stats["detected"]),
        "managerWideDataRecordCount": int(fomod_plus_dataset_stats["managerWideRecordCount"]),
        "knownDataRecordCount": int(fomod_plus_dataset_stats["knownRecords"]),
        "partialDataRecordCount": int(fomod_plus_dataset_stats["partialRecords"]),
        "notificationRequired": (not bool(fomod_plus_plugin.get("detected"))
                                  or not bool(fomod_plus_dataset_stats["detected"])),
    }
    manifest.setdefault("extensions", {})["mo2FomodPlusDetection"] = fomod_plus_diagnostics
    if fomod_plus_diagnostics["notificationRequired"]:
        # Complete records are all the transfer needs. The plugin may be missing
        # in the source, as in the temporary installation of a Wabbajack list.
        complete = fomod_plus_diagnostics["knownDataRecordCount"] and not fomod_plus_diagnostics["partialDataRecordCount"]
        logger.log(
            logging.INFO if complete else logging.WARNING,
            "MO2 FOMOD Plus availability: plugin_detected=%s plugin_state=%s data_record_detected=%s known_records=%d partial_records=%d",
            fomod_plus_diagnostics["pluginDetected"], fomod_plus_diagnostics["pluginState"],
            fomod_plus_diagnostics["dataRecordDetected"], fomod_plus_diagnostics["knownDataRecordCount"],
            fomod_plus_diagnostics["partialDataRecordCount"],
        )
    else:
        logger.info(
            "MO2 FOMOD Plus availability: plugin and per-mod data records detected; no notification required; known=%d partial=%d",
            fomod_plus_diagnostics["knownDataRecordCount"], fomod_plus_diagnostics["partialDataRecordCount"],
        )

    profile_settings: dict[str, Any] = {}
    plugin_order: list[str] = []
    excluded_disabled_profile_members = 0
    if profile_dir and profile_dir.is_dir():
        modlist = profile_dir / "modlist.txt"
        if profile_modlist_lines is not None:
            installed_name_keys = {path.name.casefold() for path in scan_dirs}
            modlist_line_count = len(profile_modlist_lines)
            for source_line_index, raw_line in enumerate(profile_modlist_lines):
                # MO2 serializes modlist.txt in reverse left-pane order: the
                # first file row is at the bottom (largest numeric priority),
                # while the last file row is at the top (priority zero).
                # Convert to the actual numeric left-pane priority immediately
                # so every later comparison uses the same direction as MO2.
                priority = modlist_line_count - 1 - source_line_index
                # MO2 uses exactly one leading marker (+/-) for activation.
                # Remove that marker only; the complete remaining mod-folder
                # name (including category prefixes such as "(Body)") is the
                # actual identity and must not be shortened or rewritten.
                line = str(raw_line).rstrip("\r\n")
                left = line.lstrip()
                if not left or left.startswith("#") or len(left) < 2 or left[0] not in "+-":
                    continue
                marker = left[0]
                name = left[1:]
                name_key = name.casefold()
                if _is_mo2_separator_name(name):
                    # Separators are display-only rows, regardless of whether
                    # MO2 marks them enabled or disabled. Exclude them before
                    # checking whether their folder exists, because MO2 does
                    # not create physical mod folders for separator entries.
                    logger.debug("Excluded native MO2 separator from Collection/profile export: %s", name)
                    continue
                if marker == "-" and not transfer_deactivated_mods:
                    if name_key in installed_name_keys:
                        excluded_disabled_profile_members += 1
                        logger.debug(
                            "Excluded disabled MO2 source-profile member because Transfer Deactivated Mods is off: %s",
                            name,
                        )
                    else:
                        logger.info(
                            "Profile modlist references missing mod folder: %s", name,
                            extra={**user_note("user_note_folder_missing", [name]), **mod_issue_group_extra(
                                "Missing MO2 mod folder", [name],
                                issue="The source profile references a mod whose installed folder is missing.",
                                details="The disabled profile entry was not exported as an installed mod.",
                            )}
                        )
                    continue
                mod_ref = name_to_id.get(name_key)
                if mod_ref:
                    enabled_state = marker == "+"
                    profile_mods.append({"modRef": mod_ref, "enabled": enabled_state, "priority": priority,
                                         "installPhase": None, "separator": None})
                    mod_records[mod_ref]["extensions"]["mo2"]["priorityFromProfile"] = priority
                    if not enabled_state:
                        exported_disabled_profile_members += 1
                else:
                    logger.info(
                        "Profile modlist references %s mod folder: %s", "active" if marker == "+" else "deactivated", name,
                        extra={**user_note("user_note_folder_missing", [name]), **mod_issue_group_extra(
                            "Missing MO2 mod folder", [name],
                            issue="The source profile references a mod whose installed folder is missing.",
                            details=("This enabled profile member could not be resolved to installed mod metadata."
                                     if marker == "+" else "This deactivated profile member could not be resolved to installed mod metadata."),
                        )}
                    )
            enabled_members = sum(1 for entry in profile_mods if entry.get("enabled") is True)
            logger.info(
                "Read MO2 modlist for profile transfer: enabled_members=%d deactivated_members_exported=%d "
                "deactivated_members_excluded=%d; priority_interpretation=reverse_modlist_file_order(first_file_row_is_bottom_highest_priority)",
                enabled_members, exported_disabled_profile_members, excluded_disabled_profile_members,
            )
        loadorder = profile_dir / "loadorder.txt"
        if loadorder.is_file():
            plugin_order = [line.strip() for line in loadorder.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                            if line.strip() and not line.lstrip().startswith("#")]
            logger.info("Read MO2 plugin loadorder: %d entries", len(plugin_order))
        plugins = profile_dir / "plugins.txt"
        if plugins.is_file():
            profile_settings["pluginsTxt"] = plugins.read_text(encoding="utf-8-sig", errors="replace")
        archives = profile_dir / "archives.txt"
        if archives.is_file():
            profile_settings["archivesTxt"] = archives.read_text(encoding="utf-8-sig", errors="replace")
        locked = profile_dir / "lockedorder.txt"
        if locked.is_file():
            profile_settings["lockedorderTxt"] = locked.read_text(encoding="utf-8-sig", errors="replace")
    else:
        logger.warning("MO2 profile directory was not provided or does not exist; exporting mod metadata only")

    profile_member_refs = {str(entry["modRef"]) for entry in profile_mods}
    # With a selected profile modlist, only the pre-filtered enabled records
    # should exist in the export. Without a modlist, preserve the previous
    # metadata-only behavior (the later membership list remains empty).
    source_mod_count = scan_total if active_profile_name_keys is not None else len(manifest["mods"])
    if active_profile_name_keys is not None:
        manifest["mods"] = [record for record in manifest["mods"]
                            if str(record.get("id")) in profile_member_refs]
        _enrich_preserved_vortex_rule_references(
            manifest["mods"], logger, active_profile_refs=profile_member_refs
        )
    else:
        _enrich_preserved_vortex_rule_references(manifest["mods"], logger)
        manifest["mods"] = [record for record in manifest["mods"]
                            if str(record.get("id")) in profile_member_refs]
    # Nexus page-level metadata is retrieved through the no-personal-key
    # GraphQL lookup. The returned mod-file records allow an exact installationFile ->
    # Nexus fileId match when MO2's [installedFiles] only contains zero IDs.
    # Re-fetch a previously cached page when its file identity index is missing.
    nexus_page_lookup_summary = {
        "eligibleMods": 0, "fetched": 0, "partial": 0, "lookupFailed": 0,
        "preserved": 0, "fileIdentityIndexRefreshed": 0,
    }
    if chosen_selection.get("dependencies", True):
        page_ids_to_fetch: set[tuple[str, str]] = set()
        for source_record in manifest.get("mods", []):
            if not isinstance(source_record, dict):
                continue
            source_kind_value = str((source_record.get("source") or {}).get("kind") or "").casefold() if isinstance(source_record.get("source"), dict) else ""
            identifiers = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
            nexus_mod_id = identifiers.get("nexusModId")
            if source_kind_value != "nexus" or not has_positive_nexus_id(nexus_mod_id):
                continue
            page_domain = record_nexus_domain(source_record, game_domain) or game_domain
            existing_page = source_record.get("nexusModPageRequirements")
            if (page_domain != game_domain and isinstance(existing_page, dict)
                    and existing_page.get("gameDomain") not in (None, page_domain)):
                # Older versions queried the page with the same number of the profile's game.
                existing_page = None
                source_record.pop("nexusModPageRequirements")
            existing_status = str(existing_page.get("status") or "").casefold() if isinstance(existing_page, dict) else ""
            file_index_present = (isinstance(existing_page, dict)
                                  and str(existing_page.get("primaryFileLookupStatus") or "").casefold() == "fetched"
                                  and isinstance(existing_page.get("nexusModFiles"), list))
            file_id_present = has_positive_nexus_id(identifiers.get("nexusFileId"))
            if existing_status in {"fetched", "partial"} and (file_id_present or file_index_present):
                nexus_page_lookup_summary["preserved"] += 1
                continue
            page_ids_to_fetch.add((page_domain, str(nexus_mod_id)))
            if existing_status in {"fetched", "partial"} and not file_index_present:
                nexus_page_lookup_summary["fileIdentityIndexRefreshed"] += 1
        nexus_page_lookup_summary["eligibleMods"] = len(page_ids_to_fetch)
        if page_ids_to_fetch:
            fetched_pages: dict[tuple[str, str], Any] = {}
            for page_domain in sorted({domain for domain, _mod_id in page_ids_to_fetch}):
                page_ids = sorted((mod_id for domain, mod_id in page_ids_to_fetch if domain == page_domain), key=int)
                for mod_id, page in fetch_nexus_mod_page_requirements(
                    page_domain, page_ids, logger, primary_file_lookup_mod_ids=page_ids,
                ).items():
                    fetched_pages[(page_domain, mod_id)] = page
            for source_record in manifest.get("mods", []):
                if not isinstance(source_record, dict):
                    continue
                identifiers = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
                nexus_mod_id = str(identifiers.get("nexusModId") or "").strip()
                fetched_page = fetched_pages.get(
                    (record_nexus_domain(source_record, game_domain) or game_domain, nexus_mod_id))
                if not isinstance(fetched_page, dict):
                    continue
                status = str(fetched_page.get("status") or "").casefold()
                existing_page = source_record.get("nexusModPageRequirements")
                if status in {"fetched", "partial"}:
                    # If the separate file-metadata query failed, preserve an
                    # older successfully fetched file index rather than erase it.
                    if (str(fetched_page.get("primaryFileLookupStatus") or "").casefold() != "fetched"
                            and isinstance(existing_page, dict)
                            and isinstance(existing_page.get("nexusModFiles"), list)
                            and existing_page.get("nexusModFiles")):
                        fetched_page = deepcopy(fetched_page)
                        fetched_page["nexusModFiles"] = deepcopy(existing_page["nexusModFiles"])
                        fetched_page["primaryFileIds"] = deepcopy(existing_page.get("primaryFileIds", []))
                        fetched_page["primaryFileLookupStatus"] = "fetched"
                        fetched_page["fileMetadataLookupStatus"] = "fetched"
                    source_record["nexusModPageRequirements"] = fetched_page
            for fetched_page in fetched_pages.values():
                status = str(fetched_page.get("status") or "").casefold() if isinstance(fetched_page, dict) else ""
                if status == "fetched":
                    nexus_page_lookup_summary["fetched"] += 1
                elif status == "partial":
                    nexus_page_lookup_summary["partial"] += 1
                elif status in {"lookup_failed", "not_found"}:
                    nexus_page_lookup_summary["lookupFailed"] += 1
            logger.info(
                "Nexus mod-page/file identity lookup for MO2 export: eligible=%d fetched=%d partial=%d failed=%d preserved=%d file_identity_index_refreshed=%d",
                nexus_page_lookup_summary["eligibleMods"], nexus_page_lookup_summary["fetched"],
                nexus_page_lookup_summary["partial"], nexus_page_lookup_summary["lookupFailed"],
                nexus_page_lookup_summary["preserved"], nexus_page_lookup_summary["fileIdentityIndexRefreshed"],
            )

    # Derive a missing Nexus file ID only from a unique exact filename record
    # already returned by the mod-page metadata lookup. Never extract numeric
    # segments from the archive filename.
    nexus_file_lookup_summary = {
        "eligibleMods": 0, "fileIdsDerived": 0, "ambiguousArchiveMatches": 0,
        "unmatchedArchiveNames": 0,
    }
    if chosen_selection.get("dependencies", True):
        for source_record in manifest.get("mods", []):
            if not isinstance(source_record, dict):
                continue
            source_kind_value = str((source_record.get("source") or {}).get("kind") or "").casefold() if isinstance(source_record.get("source"), dict) else ""
            if source_kind_value != "nexus":
                continue
            identifiers = source_record.setdefault("identifiers", {})
            if not isinstance(identifiers, dict):
                identifiers = {}
                source_record["identifiers"] = identifiers
            file_id = identifiers.get("nexusFileId")
            page = source_record.get("nexusModPageRequirements")
            archive = source_record.get("archive") if isinstance(source_record.get("archive"), dict) else {}
            metadata_values = source_record.get("metadata") if isinstance(source_record.get("metadata"), dict) else {}
            archive_name = archive.get("fileName") or metadata_values.get("installationFile")
            if not has_positive_nexus_id(file_id):
                derived_id, match_status, candidates = _match_nexus_file_id_from_page_archive(archive_name, page)
                extension_data = source_record.setdefault("extensions", {}).setdefault("mo2", {})
                if isinstance(extension_data, dict):
                    extension_data["nexusFileIdentityLookup"] = {
                        "status": match_status,
                        "archiveFileName": str(archive_name or ""),
                        "candidateCount": len(candidates),
                        "candidates": candidates[:20],
                        "source": "Nexus GraphQL modFiles exact filename match",
                    }
                if derived_id:
                    identifiers["nexusFileId"] = derived_id
                    metadata = source_record.setdefault("metadata", {})
                    if isinstance(metadata, dict):
                        metadata["fileId"] = derived_id
                    nexus_file_lookup_summary["fileIdsDerived"] += 1
                    logger.info("Derived Nexus fileId from exact mod-file name: mod=%s modid=%s fileid=%s archive=%s",
                                source_record.get("name"), identifiers.get("nexusModId"), derived_id, archive_name)
                elif match_status == "ambiguous_exact_archive_filename_match":
                    nexus_file_lookup_summary["ambiguousArchiveMatches"] += 1
                    logger.warning(
                        "Nexus file identity remains ambiguous for MO2 installationFile: mod=%s archive=%s candidates=%s",
                        source_record.get("name"), archive_name, candidates[:10],
                        extra=mod_issue_group_extra(
                            "Ambiguous Nexus file identity", [source_record.get("name") or "Unknown mod"],
                            issue="More than one Nexus file identity matches the installed archive name.",
                            file=archive_name,
                            details=f"Candidate file identities: {len(candidates)}; automatic file ID assignment was skipped.",
                        ),
                    )
                elif archive_name:
                    nexus_file_lookup_summary["unmatchedArchiveNames"] += 1
    manifest.setdefault("extensions", {})["nexusModPageRequirementsLookup"] = nexus_page_lookup_summary
    annotate_plugin_master_targets(manifest["mods"], logger, game_id=game_domain)
    exported_enabled = sum(1 for entry in profile_mods if entry.get("enabled") is True)
    logger.info(
        "MO2 source-profile filter: exported_enabled_members=%d exported_deactivated_members=%d "
        "deactivated_members_excluded=%d installed_but_unlisted_excluded=%d transfer_deactivated_mods=%s",
        exported_enabled, exported_disabled_profile_members, excluded_disabled_profile_members,
        max(0, source_mod_count - len(manifest["mods"]) - excluded_disabled_profile_members),
        transfer_deactivated_mods,
    )
    profile_extensions: dict[str, Any] = {}
    if preserved_profile_rules is not None or preserved_profile_features is not None:
        profile_extensions["vortex"] = {
            "rules": preserved_profile_rules or [],
            "features": preserved_profile_features or {},
            "preservedFromPreviousManager": True,
        }
    manifest["profiles"] = [{"id": "profile-1", "name": profile_name,
                             "manager": "mo2", "gameDomain": game_domain, "mods": profile_mods,
                             "pluginOrder": plugin_order, "settings": profile_settings, "extensions": profile_extensions}]
    from .selection import apply_manifest_selection
    if not chosen_selection.get("fomod", True):
        chosen_selection["fomod_archive_check"] = False
    profile_data_meta: dict[str, Any] = {"localSaves": False, "localSettings": False,
                                         "saveFiles": [], "gameSettingsFiles": [], "pluginOrderFiles": []}
    profile_data_files: dict[str, bytes] = {}
    if profile_dir and profile_dir.is_dir():
        profile_data_meta, profile_data_files = capture_mo2_profile_payload(
            profile_dir, game_domain, chosen_selection, logger
        )
    # Attach the exact MO2 profile priority snapshot identity to each active
    # source record. This lets Vortex keep separate priority histories when
    # the same installed mod participates in multiple MO2 profiles.
    priority_payload = profile_data_files.get(MO2_PRIORITY_MEMBER)
    priority_snapshot = read_mo2_priority_snapshot(priority_payload) if priority_payload else None
    if priority_snapshot and chosen_selection.get("profile_membership", True):
        snapshot_id = str(priority_snapshot["snapshotId"])
        order_by_name = {
            str(entry["name"]).casefold(): entry
            for entry in priority_snapshot.get("entries", [])
            if isinstance(entry, dict) and entry.get("marker") in {"+", "-"}
            and isinstance(entry.get("sourceOrderIndex"), int)
        }
        attached = 0
        for profile_entry in profile_mods:
            mod_ref = str(profile_entry.get("modRef") or "")
            record = mod_records.get(mod_ref)
            if not isinstance(record, dict):
                continue
            mo2_ext = record.setdefault("extensions", {}).setdefault("mo2", {})
            source_folder = str(mo2_ext.get("sourceFolderName") or "")
            stored_entry = order_by_name.get(source_folder.casefold())
            if stored_entry is None:
                continue
            source_order = int(stored_entry["sourceOrderIndex"])
            pane_order = stored_entry.get("paneOrderIndex")
            if not isinstance(pane_order, int) or isinstance(pane_order, bool):
                continue
            mo2_ext["prioritySnapshotId"] = snapshot_id
            mo2_ext["sourceOrderIndex"] = source_order
            mo2_ext["paneOrderIndex"] = pane_order
            mo2_ext["priorityFromProfile"] = pane_order
            profile_entry["priority"] = pane_order
            attached += 1
        logger.info("Attached MO2 profile priority snapshot to active Vortex target records: snapshot=%s attached=%d active_profile_members=%d", snapshot_id[:12], attached, len(profile_mods))
    manifest["profiles"][0].setdefault("extensions", {})["transferBridge"] = {
        "profileData": profile_data_meta,
        "sourceProfileActiveOnly": not transfer_deactivated_mods,
    }
    manifest = apply_manifest_selection(
        manifest, chosen_selection, logger,
        preserve_matching_identity=preserve_matching_identity,
    )
    # Persist the exact UI selection for downstream manager-specific writers.
    manifest.setdefault("extensions", {})["transferSelection"] = dict(chosen_selection)
    manifest["extensions"].setdefault("desktopGui", {})["activeOnly"] = not transfer_deactivated_mods
    selected_profile_entries = manifest["profiles"][0].get("mods", [])
    selected_profile_entries = selected_profile_entries if isinstance(selected_profile_entries, list) else []
    extra_files: dict[str, bytes] = {}
    if chosen_selection.get("save_games", True):
        extra_files.update({key: value for key, value in profile_data_files.items()
                            if key.startswith("profile-data/saves/")})
    if chosen_selection.get("game_settings", True):
        extra_files.update({key: value for key, value in profile_data_files.items()
                            if key.startswith("profile-data/game-settings/")})
    if chosen_selection.get("plugin_order", True):
        extra_files.update({key: value for key, value in profile_data_files.items()
                            if key.startswith("profile-data/plugin-order/")})
    if chosen_selection.get("profile_membership", True):
        extra_files.update({key: value for key, value in profile_data_files.items()
                            if key.startswith("profile-data/mo2-priority/")})
    # Local Vortex keys may have been read from legacy MO2 [Bridge Metadata]
    # solely to resolve source-side rule relationships. They must not be part
    # of the portable Profile Transfer package.
    source_key_to_ref: dict[str, str] = {}
    for record in manifest.get("mods", []):
        if not isinstance(record, dict):
            continue
        source_key = _vortex_mod_key_for_manifest_record(record)
        if source_key and record.get("id"):
            source_key_to_ref[source_key] = str(record["id"])
    strip_local_vortex_mod_keys(manifest, source_key_to_ref)
    logger.info(
        "Removed machine-local Vortex mod keys from portable MO2 Profile Transfer export: records=%d",
        len(source_key_to_ref),
    )
    selected_profile_for_validation = manifest.get("profiles", [{}])[0]
    validate_profile_payload_members(selected_profile_for_validation, extra_files, chosen_selection)
    create_bundle(output, manifest, extra_files=extra_files, logger=logger)
    result = inspect_bundle(output, logger=logger)
    result["profileMemberCount"] = len(selected_profile_entries)
    result["activeModCount"] = sum(
        1 for entry in selected_profile_entries
        if isinstance(entry, dict) and entry.get("enabled") is True
    )
    result["disabledInProfileCount"] = sum(
        1 for entry in selected_profile_entries
        if isinstance(entry, dict) and entry.get("enabled") is False
    )
    result["enabledInProfileCount"] = result["activeModCount"]
    result["selectedModRecordCount"] = len(manifest.get("mods", []))
    result["mo2FomodPlusDetection"] = deepcopy(fomod_plus_diagnostics)
    result["fomodEnrichment"] = deepcopy(fomod_enrichment_summary)
    result["activeOnlyStats"] = {
        "sourceInstalledModRecords": scan_total,
        "exportedActive": result["activeModCount"],
        "exportedDisabled": result["disabledInProfileCount"],
        "exportedProfileMembers": result["profileMemberCount"],
        "excludedDisabled": excluded_disabled_profile_members,
        "excludedDisabledOrUnlisted": max(0, scan_total - len(profile_mods)),
        "transferDeactivatedMods": transfer_deactivated_mods,
        "profileMembershipOmitted": not chosen_selection.get("profile_membership", True),
    }
    return result


def _place_fomod_plus_groups(layout: list[Any], steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Put named selections into the step/group positions of the installer."""
    from .fomod_matching import group_occurrences

    chosen = {(step["name"].casefold(), group["name"].casefold(), group.pop("occurrence")): group
              for step in steps for group in step["groups"]}
    numbers = iter(group_occurrences([
        {"stepName": step["stepName"], "groupName": group["groupName"]}
        for step in layout for group in step["groups"]]))
    placed: set[tuple[str, str, int]] = set()
    result: list[dict[str, Any]] = []
    for step in layout:
        groups: list[dict[str, Any]] = []
        for group in step["groups"]:
            key = (str(step["stepName"]).casefold(), str(group["groupName"]).casefold(), next(numbers))
            placed.add(key)
            known = chosen.get(key, {})
            groups.append({"name": group["name"], "plugins": known.get("plugins", []),
                           "deselected": known.get("deselected", [])})
        result.append({"name": step["name"], "groups": groups})
    return {"steps": result} if set(chosen) <= placed else None


def _native_fomod_plus_payload(record: Any) -> dict[str, Any] | None:
    """Convert a complete MMT selection to MO2 FOMOD Plus' native JSON.

    FOMOD Plus only stores selected names and *manual* deselections. MMT's
    reconstructed ``deselectedPlugins`` can mean simply "not selected", so
    those names are deliberately not copied into the native ``deselected``
    array unless explicit manual-deselection provenance exists. FOMOD Plus
    restores choices by position. With a known installer layout, every step and
    group is therefore written in its place, hidden ones without a selection.
    """
    if not isinstance(record, dict):
        return None
    if str(record.get("selectionState") or "").casefold() not in {"known", "complete"}:
        return None
    conversion_report = record.get("fomodPlusConversion")
    if isinstance(conversion_report, dict) and conversion_report.get("status") == "skipped":
        return None
    source_kind = str(record.get("selectionSource") or "").casefold()
    if (record.get("rawVortexChoices") is not None
            and source_kind not in {"vortex_fomod_plus_conversion", "reconstructed_fomod_plus", "mmt_vortex_fomod_plus_data", "reconstructed_from_installed_vortex_target"}
            and not (isinstance(record.get("rawMO2Selection"), dict) and isinstance(record.get("rawMO2Selection", {}).get("steps"), list))):
        # Raw Vortex names alone are not sufficient for MO2 FOMOD Plus: the
        # group cardinality and archive option mapping must first be verified.
        return None
    rows = record.get("selections")
    if not isinstance(rows, list) or not rows:
        return None

    # Preserve the exact upstream FOMOD Plus payload when the source already
    # was FOMOD Plus; this retains its explicit manual-deselection semantics.
    raw_native = record.get("rawMO2Selection")
    if str(record.get("selectionSource") or "").casefold() in {
        "fomod_plus_meta_ini", "vortex_fomod_plus_conversion",
        "reconstructed_fomod_plus", "mmt_vortex_fomod_plus_data",
    } and isinstance(raw_native, dict):
        if isinstance(raw_native.get("steps"), list):
            return deepcopy(raw_native)

    steps: list[dict[str, Any]] = []
    step_map: dict[str, dict[str, Any]] = {}
    seen_groups: set[tuple[str, str, int]] = set()
    visible_count = 0
    if any(not isinstance(row, dict) for row in rows):
        return None
    from .fomod_matching import group_occurrences
    layout = record.get("fomodPlusLayout")
    for row, occurrence in zip(rows, group_occurrences(rows)):
        completeness = str(row.get("selectionCompleteness") or row.get("resolutionState") or "").casefold()
        hidden = (row.get("visibility") is False
                  or completeness == "not_applicable_hidden"
                  or str(row.get("resolutionState") or "").casefold() == "not_applicable_hidden")
        if hidden:
            continue
        if row.get("groupIdentityAmbiguous") or row.get("selectionFieldsComplete") is False:
            return None
        if completeness in {"partial", "unknown", "unresolved", "mismatch"}:
            return None
        step_name = str(row.get("stepName") or "").strip()
        group_name = str(row.get("groupName") or "").strip()
        selected = row.get("selectedPlugins")
        if not step_name or not group_name or not isinstance(selected, list):
            return None
        manual_deselected = row.get("explicitlyDeselectedPlugins")
        if manual_deselected is None and row.get("deselectedPluginsAreExplicit") is True:
            manual_deselected = row.get("deselectedPlugins")
        if manual_deselected is None:
            manual_deselected = []
        if not isinstance(manual_deselected, list):
            return None
        if any(not isinstance(value, str) or not value.strip() for value in selected + manual_deselected):
            return None
        step_key = step_name.casefold()
        group_key = (step_key, group_name.casefold(), occurrence)
        # Without the installer layout the position of equal headings is unknown.
        if group_key in seen_groups or (occurrence > 1 and not layout):
            return None
        seen_groups.add(group_key)
        step = step_map.get(step_key)
        if step is None:
            step = {"name": step_name, "groups": []}
            step_map[step_key] = step
            steps.append(step)
        step["groups"].append({
            "name": group_name,
            "plugins": list(dict.fromkeys(value.strip() for value in selected)),
            "deselected": list(dict.fromkeys(value.strip() for value in manual_deselected)),
            **({"occurrence": occurrence} if layout else {}),
        })
        visible_count += 1
    if not visible_count:
        return None
    if layout:
        return _place_fomod_plus_groups(layout, steps)
    return {"steps": steps}


def _read_manifest_and_members(bundle: Path, logger: logging.Logger) -> tuple[dict[str, Any], dict[str, bytes]]:
    inspect_bundle(bundle, logger=logger)  # includes full SHA-256 and path validation
    return read_bundle_contents(bundle)




FOMOD_PLUS_KEY = "FOMOD%20Plus\\fomod"  # MO2 compares the plugin name with upper and lower case


def _mo2_ini_value(value: str) -> str:
    """Quote JSON the way MO2 does.

    MO2 drops the quotation marks of an unquoted value and splits it at its
    commas, so neither MO2 nor FOMOD Plus could read the JSON again.
    """
    text = str(value).strip()
    if not text.startswith(("{", "[")):
        return value
    try:
        if not json.loads(text):
            return value
    except ValueError:
        return value
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _patch_ini_sections(
    original: str,
    updates: dict[str, dict[str, str]],
    *,
    remove_keys: dict[str, set[str]] | None = None,
) -> str:
    """Patch/append INI keys and optionally remove obsolete keys per section."""
    lines = original.splitlines()
    if original and not original.endswith(("\n", "\r")):
        lines.append("")
    removals = {
        str(section).casefold(): {str(key).casefold() for key in keys}
        for section, keys in (remove_keys or {}).items()
    }
    for section_name, values in updates.items():
        start = None
        end = len(lines)
        for i, line in enumerate(lines):
            match = re.match(r"^\s*\[([^\]]+)\]\s*$", line)
            if match:
                if start is not None:
                    end = i
                    break
                if match.group(1).casefold() == section_name.casefold():
                    start = i
        if start is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"[{section_name}]")
            start = len(lines) - 1
            end = len(lines)
        else:
            # Recompute section end if not already found.
            end = len(lines)
            for i in range(start + 1, len(lines)):
                if re.match(r"^\s*\[[^\]]+\]\s*$", lines[i]):
                    end = i
                    break
        pending = dict(values)
        remove_in_section = removals.get(section_name.casefold(), set())
        for i in range(start + 1, end):
            line = lines[i]
            if not line.strip() or line.lstrip().startswith((";", "#")) or "=" not in line:
                continue
            key = line.split("=", 1)[0].strip().casefold()
            if key in remove_in_section:
                lines[i] = None
                continue
            if key in {k.casefold() for k in pending}:
                actual = next(k for k in pending if k.casefold() == key)
                lines[i] = f"{actual}={_mo2_ini_value(pending.pop(actual))}"
        if remove_in_section:
            lines = [line for line in lines if line is not None]
            # Deletion shifts the current section's end; additions are safely
            # inserted at the now-current next section or EOF.
            start = next(
                (i for i, line in enumerate(lines)
                 if re.match(r"^\s*\[([^\]]+)\]\s*$", line)
                 and re.match(r"^\s*\[([^\]]+)\]\s*$", line).group(1).casefold() == section_name.casefold()),
                None,
            )
            if start is None:
                raise ValueError(f"INI section disappeared while removing keys: {section_name}")
            end = len(lines)
            for i in range(start + 1, len(lines)):
                if re.match(r"^\s*\[[^\]]+\]\s*$", lines[i]):
                    end = i
                    break
        additions = [f"{key}={_mo2_ini_value(value)}" for key, value in pending.items()]
        if additions:
            lines[end:end] = additions
            # Further sections' indices shift, but we locate each section afresh in next iteration.
    # Repair JSON which an earlier Toolkit version wrote without quotation marks.
    for i, line in enumerate(lines):
        key, separator, value = line.partition("=")
        quoted = _mo2_ini_value(value) if separator else value
        if quoted != value:
            lines[i] = f"{FOMOD_PLUS_KEY if key.strip().casefold() == FOMOD_PLUS_KEY.casefold() else key}={quoted}"
    return "\n".join(lines).rstrip() + "\n"


def _write_native_fomod_plus_meta_ini(
    meta_ini_path: Path,
    fomod_record: Any,
    logger: logging.Logger,
    *,
    expected_exists: bool,
    expected_sha256: str | None,
    snapshot_error: str | None = None,
    replace_partial: bool = False,
) -> dict[str, Any]:
    """Write a verified native MO2 FOMOD Plus selection without clobbering concurrent edits.

    This is used only after explicit user approval of FOMOD enrichment. It
    patches the per-mod ``[Plugins]`` key used by FOMOD Plus, preserves all
    unrelated INI content, and performs a strict read-back before reporting
    success. A changed or unreadable source file is never overwritten.
    """
    native_payload = _native_fomod_plus_payload(fomod_record)
    if native_payload is None:
        return {"status": "not_applicable", "reason": "selection_not_fully_known"}
    path = Path(meta_ini_path)
    if snapshot_error:
        logger.warning("Skipped native FOMOD Plus write-back because the original meta.ini could not be fingerprinted: %s (%s)", path, snapshot_error)
        return {"status": "failed", "reason": "source_meta_ini_snapshot_failed"}
    try:
        if path.is_symlink() or not path.parent.is_dir():
            return {"status": "failed", "reason": "unsafe_meta_ini_path"}
        exists_now = path.is_file()
        if exists_now != bool(expected_exists):
            return {"status": "conflict", "reason": "meta_ini_existence_changed"}
        original_bytes = path.read_bytes() if exists_now else b""
        current_sha256 = hashlib.sha256(original_bytes).hexdigest() if exists_now else None
        if expected_exists and (not expected_sha256 or current_sha256 != expected_sha256):
            logger.warning("Skipped native FOMOD Plus write-back because meta.ini changed after the read-only scan: %s", path)
            return {"status": "conflict", "reason": "meta_ini_changed_since_scan"}
        if not expected_exists and expected_sha256:
            return {"status": "conflict", "reason": "unexpected_meta_ini_snapshot"}

        try:
            existing_text = original_bytes.decode("utf-8-sig")
            output_encoding = "utf-8-sig" if original_bytes.startswith(codecs.BOM_UTF8) else "utf-8"
        except UnicodeDecodeError:
            existing_text = original_bytes.decode("cp1252")
            output_encoding = "cp1252"
        current_ini = _read_ini(path) if exists_now else configparser.ConfigParser(interpolation=None, strict=False)
        if getattr(current_ini, "_mmt_parse_error", None):
            logger.warning("Skipped native FOMOD Plus write-back because the source meta.ini has a parse error: %s (%s)", path, getattr(current_ini, "_mmt_parse_error"))
            return {"status": "failed", "reason": "source_meta_ini_parse_error"}
        plugins = current_ini["Plugins"] if current_ini.has_section("Plugins") else {}
        current_raw = _decode_json_setting(_get(plugins, "fomod%20plus\\fomod", "fomod plus\\fomod"))
        current_record = fomod_plus_meta_record(current_raw, mod_name=path.parent.name, logger=None)
        current_state = (str(current_record.get("selectionState") or "").casefold()
                         if isinstance(current_record, dict) else "")
        if current_state in {"known", "complete"}:
            logger.info("Kept a native FOMOD Plus selection that appeared after scan; no source write was needed: mod=%s", path.parent.name)
            return {"status": "already_complete", "reason": "complete_record_already_present"}
        if current_state == "partial" and not replace_partial:
            return {"status": "preserved_partial", "reason": "partial_record_overwrite_not_authorized"}
        encoded_payload = json.dumps(native_payload, ensure_ascii=False, separators=(",", ":"))
        patched = _patch_ini_sections(
            existing_text,
            {"Plugins": {FOMOD_PLUS_KEY: encoded_payload}},
        )
        backup: Path | None = None
        if exists_now:
            backup = _unique_backup_path(path)
            shutil.copy2(path, backup)
        temp_path = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex[:10]}")
        try:
            temp_path.write_bytes(patched.encode(output_encoding))
            os.replace(temp_path, path)
            read_back_ini = _read_ini(path)
            if getattr(read_back_ini, "_mmt_parse_error", None):
                raise ValueError(f"Read-back INI parse error: {getattr(read_back_ini, '_mmt_parse_error')}")
            read_back_plugins = read_back_ini["Plugins"] if read_back_ini.has_section("Plugins") else {}
            read_back_raw = _decode_json_setting(_get(
                read_back_plugins, "fomod%20plus\\fomod", "fomod plus\\fomod",
            ))
            read_back_record = fomod_plus_meta_record(
                read_back_raw, mod_name=path.parent.name, logger=None,
            )
            if read_back_raw != native_payload or not isinstance(read_back_record, dict) or str(read_back_record.get("selectionState") or "").casefold() not in {"known", "complete"}:
                raise ValueError("Native FOMOD Plus payload did not survive strict read-back validation")
        except Exception:
            try:
                temp_path.unlink(missing_ok=True)
                if backup is not None and backup.is_file():
                    shutil.copy2(backup, path)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                logger.exception("Could not restore meta.ini after failed native FOMOD Plus write-back: %s", path)
            raise
        logger.info(
            "Wrote and verified native FOMOD Plus source selection: mod=%s groups=%d backup=%s",
            path.parent.name, len(native_payload.get("steps") or []), backup,
        )
        return {
            "status": "written", "format": "mo2_fomod_plus_meta_ini",
            "groups": sum(len(step.get("groups") or []) for step in native_payload.get("steps", []) if isinstance(step, dict)),
            "backupPath": str(backup) if backup else None,
        }
    except (OSError, UnicodeError, ValueError, configparser.Error) as exc:
        logger.warning("Native MO2 FOMOD Plus source write-back failed: mod=%s path=%s error=%s", path.parent.name, path, exc)
        return {"status": "failed", "reason": "write_or_validation_failed", "error": str(exc)}


def _find_mo2_target_by_matching_rows(
    record: dict[str, Any],
    matching_context: ModMatchingContext,
    *,
    logger: logging.Logger | None = None,
    defer_ambiguity_warning: bool = False,
) -> tuple[Path | None, str]:
    """Resolve one MO2 folder through the transfer-scoped matching catalog."""
    if not isinstance(matching_context, ModMatchingContext):
        raise TypeError("matching_context must be the current transfer-scoped ModMatchingContext")
    rows = matching_context.rows
    candidates = matching_context.find_candidates_across_rows(
        record, logger=logger, target_label="MO2", defer_ambiguity_warning=defer_ambiguity_warning,
    )
    if len(candidates) == 1:
        folder, _ini = candidates[0][1]
        row_number = matching_context.last_match_row or 1
        filters = "+".join(matching_context.last_match_filters or rows[row_number - 1])
        matched_rows = [
            int(item.get("row")) for item in matching_context.last_row_diagnostics
            if isinstance(item, dict) and folder.name in {
                str(value) for value in (item.get("candidateKeys") or [])
            }
        ]
        return folder, f"matching_rows_{','.join(map(str, matched_rows or [row_number]))}_{filters}"
    if matching_context.last_ambiguous:
        return None, "ambiguous_matching_rows_all_alternatives"

    if logger:
        archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
        logger.info(
            "Mod Matching produced no unique MO2 candidate across all configured OR rows: source=%r rows=%s expected_version=%r expected_archive=%r ambiguous=%s",
            record.get("name"), rows, record.get("version") or None,
            archive.get("fileName") or None, matching_context.last_ambiguous,
        )
    return None, "no_match_after_matching_rows"

def _unique_backup_path(path: Path) -> Path:
    """Return a collision-resistant backup path without overwriting an older backup."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    candidate = path.with_name(f"{path.name}.backup-{stamp}-{uuid.uuid4().hex[:8]}")
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.backup-{stamp}-{uuid.uuid4().hex[:8]}")
    return candidate


def apply_to_mo2(bundle: Path, mods_dir: Path, overwrite_existing_metadata: bool,
                 apply_changes: bool, logger: logging.Logger,
                 only_mod_refs: set[str] | None = None,
                 matching_rows: list[list[str]] | None = None,
                 bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None = None,
                 precomputed_target_by_mod_ref: dict[str, Path | str | None] | None = None,
                 skip_fomod_refs: set[str] | None = None) -> dict[str, Any]:
    if not mods_dir.is_dir():
        raise FileNotFoundError(f"MO2 mods directory not found: {mods_dir}")
    if bundle_data is None:
        manifest, members = _read_manifest_and_members(bundle, logger)
    else:
        manifest, members = bundle_data
        if not isinstance(manifest, dict) or not isinstance(members, dict):
            raise ValueError("The prevalidated bundle data is malformed.")
    for mod_record in manifest.get("mods", []) if isinstance(manifest.get("mods"), list) else []:
        if isinstance(mod_record, dict):
            strip_mod_name_version_suffix_fields(mod_record)
    # Profile and mod metadata remain validated before any target metadata is written.
    source_profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    source_profile = source_profiles[0] if source_profiles and isinstance(source_profiles[0], dict) else {}
    source_profile_extensions = source_profile.get("extensions") if isinstance(source_profile.get("extensions"), dict) else {}
    source_profile_vortex = source_profile_extensions.get("vortex") if isinstance(source_profile_extensions.get("vortex"), dict) else {}
    source_profile_rules = source_profile_vortex.get("rules") if isinstance(source_profile_vortex.get("rules"), list) else []
    source_profile_features = source_profile_vortex.get("features") if isinstance(source_profile_vortex.get("features"), dict) else {}
    category_store = Mo2CategoryStore.open(mods_dir.parent, mods_dir, logger)
    selected_refs_for_categories = only_mod_refs
    category_ids_by_ref: dict[str, int] = {}
    desktop_extensions = manifest.get("extensions", {}) if isinstance(manifest.get("extensions"), dict) else {}
    desktop_gui = desktop_extensions.get("desktopGui", {}) if isinstance(desktop_extensions.get("desktopGui"), dict) else {}
    saved_selection = desktop_gui.get("selection", {}) if isinstance(desktop_gui.get("selection"), dict) else {}
    transfer_selection = desktop_extensions.get("transferSelection", {}) if isinstance(desktop_extensions.get("transferSelection"), dict) else {}
    from .selection import normalize_selection
    effective_selection = normalize_selection(transfer_selection if transfer_selection else saved_selection)
    source_info = manifest.get("source") if isinstance(manifest.get("source"), dict) else {}
    source_manager = str(source_info.get("manager") or source_profile.get("manager") or "unknown").strip().casefold()
    categories_selected = effective_selection["categories"]
    version_metadata_selected = effective_selection["version"]
    if categories_selected:
        for category_record in manifest.get("mods", []):
            if not isinstance(category_record, dict):
                continue
            mod_ref = str(category_record.get("id") or "")
            if selected_refs_for_categories is not None and mod_ref not in selected_refs_for_categories:
                continue
            category_items = category_record.get("categories") if isinstance(category_record.get("categories"), list) else []
            category_info = category_items[0] if category_items and isinstance(category_items[0], dict) else {}
            category_path = category_info.get("path")
            if not category_path and category_info.get("name"):
                category_path = [category_info]
            mapped_id = category_store.ensure_path(category_path, logger) if category_path else None
            if mapped_id is None:
                # Vortex may know only the Nexus number; MO2 has its own list of the Nexus categories.
                mapped_id = category_store.id_for_nexus(nexus_category_id(category_record))
            if mapped_id is not None:
                category_ids_by_ref[mod_ref] = mapped_id
        if apply_changes and category_store.modified:
            category_store.save(logger)
    else:
        logger.info("Category transfer excluded by the saved transfer selection")
    target_index: list[tuple[Path, configparser.ConfigParser]] = []
    target_ini_by_resolved_path: dict[str, configparser.ConfigParser] = {}
    if precomputed_target_by_mod_ref is None:
        for folder in mods_dir.iterdir():
            if folder.is_dir():
                ini = _read_ini(folder / "meta.ini")
                target_index.append((folder, ini))
                target_ini_by_resolved_path[str(folder.resolve()).casefold()] = ini
        game_metadata = manifest.get("game") if isinstance(manifest.get("game"), dict) else {}
        matching_game_id = source_profile.get("gameDomain") or game_metadata.get("domain")
        matching_context: ModMatchingContext | None = ModMatchingContext(
            matching_rows, logger, game_id=matching_game_id,
        )
        for folder, ini in target_index:
            general = ini["General"] if ini.has_section("General") else None
            custom = _metadata_section(ini)
            name_aliases = [folder.name]
            for alias in (
                _get(custom, "sourcefoldername"), _get(custom, "customfilename"), _get(custom, "modname"),
            ):
                if alias and str(alias).strip() and str(alias).strip().casefold() not in {value.casefold() for value in name_aliases}:
                    name_aliases.append(str(alias).strip())
            matching_context.add_target(folder.name, (folder, ini), name_aliases=name_aliases, version=_get(general, 'version') or _get(custom, 'version'), nexus_mod_id=_get(general, 'modid', 'nexusmodid') if _get(general, 'modid', 'nexusmodid') is not None else _get(custom, 'nexusmodid', 'modid'), file_id=_get(custom, 'nexusfileid', 'fileid') or _get(general, 'fileid'), field_sources={'name': 'MO2 mod folder name', 'version': 'MO2 [General].version or [Bridge Metadata].version', 'archive_filename': 'MO2 [General].installationFile/archive or [Bridge Metadata].archiveName', 'nexus_mod_id': 'MO2 [General].modid or [Bridge Metadata].nexusModId', 'file_id': 'MO2 [Bridge Metadata].nexusFileId or [General].fileid'}, archive_file_metadata={'fileName': _get(general, 'installationfile', 'archive', 'archivefile', 'filename') or _get(custom, 'archivename', 'installationfile', 'filename'), 'format': None, 'sizeBytes': None})
        logger.info("Shared Mod Matching catalog prepared once for Vortex -> MO2: targets=%d rows=%s",
                    matching_context.target_count, matching_context.rows)
    else:
        # The profile importer already completed the one authoritative match
        # against this MO2 inventory. Re-open only those proven target folders
        # for metadata patching; do not rescan every mod or run a second matcher.
        matching_context = None
        wanted_refs = set(only_mod_refs or precomputed_target_by_mod_ref.keys())
        seen_targets: set[str] = set()
        for mod_ref in sorted(wanted_refs):
            raw_target = precomputed_target_by_mod_ref.get(mod_ref)
            if raw_target is None:
                continue
            folder = Path(raw_target).expanduser()
            if not folder.is_absolute():
                folder = mods_dir / folder
            try:
                resolved_key = str(folder.resolve()).casefold()
            except (OSError, RuntimeError):
                continue
            if resolved_key in seen_targets or not folder.is_dir():
                continue
            seen_targets.add(resolved_key)
            ini = _read_ini(folder / "meta.ini")
            target_index.append((folder, ini))
            target_ini_by_resolved_path[resolved_key] = ini
        logger.info(
            "Reused the initial Vortex-to-MO2 mapping for metadata application: selected_source_refs=%d target_folders_reopened=%d; no second target scan or matching pass",
            len(wanted_refs), len(target_index),
        )
    planned: list[dict[str, Any]] = []
    changed = 0
    updated_targets: set[str] = set()
    effective_matching_rows = normalize_matching_rows(matching_rows)
    logger.info(
        "MO2 metadata matching reuses the central configured Mod Matching result when provided; standalone matching evaluates every configured OR row with AND within each row and has no implicit identifier shortcut; rows=%s",
        effective_matching_rows,
    )
    for record in manifest.get("mods", []):
        if only_mod_refs is not None and str(record.get("id") or "") not in only_mod_refs:
            logger.debug("Skipping metadata application for mod outside selected profile: %s", record.get("name"))
            continue
        if precomputed_target_by_mod_ref is not None:
            mod_ref = str(record.get("id") or "")
            raw_target = precomputed_target_by_mod_ref.get(mod_ref)
            target = Path(raw_target).expanduser() if raw_target is not None else None
            if target is not None and not target.is_absolute():
                target = mods_dir / target
            if target is not None and (not target.is_dir() or str(target.resolve()).casefold() not in target_ini_by_resolved_path):
                target = None
            strategy = "precomputed_initial_transfer_match"
            if target is None:
                logger.warning(
                    "Previously matched MO2 target is no longer available for metadata application: source=%r mod_ref=%s",
                    record.get("name"), mod_ref,
                )
        else:
            target, strategy = _find_mo2_target_by_matching_rows(
                record, matching_context, logger=logger,
            )
        if target is None:
            archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
            logger.warning(
                "No unique MO2 match for Vortex mod name '%s': %s (configured rows only; archive=%s)",
                record.get("name"), strategy, archive.get("fileName") or "none",
                extra=mod_issue_group_extra(
                    "No unique destination mod match", [record.get("name") or "Unknown mod"],
                    issue="The Vortex source mod could not be mapped to one unique MO2 destination mod.",
                    file=str(archive.get("fileName") or ""),
                    details=f"Matching result: {strategy}; automatic metadata application was skipped.",
                ),
            )
            planned.append({"source": record.get("name"), "target": None, "status": strategy,
                            "archiveChecked": archive.get("fileName")})
            continue
        target_key = str(target.resolve()).casefold()
        if target_key in updated_targets:
            logger.warning("Skipped duplicate metadata write to MO2 mod '%s' from source record '%s'",
                           target.name, record.get("name"))
            planned.append({"source": record.get("name"), "target": str(target), "status": "duplicate_target_skipped"})
            continue
        updated_targets.add(target_key)
        general_values: dict[str, str] = {}
        identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
        archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
        category = record.get("categories") if isinstance(record.get("categories"), list) else []
        source_category_id = category[0].get("id") if category and isinstance(category[0], dict) else None
        category_id = category_ids_by_ref.get(str(record.get("id") or ""))
        source = record.get("source") if isinstance(record.get("source"), dict) else {}
        if effective_selection["identifiers"] and identifiers.get("nexusModId") is not None:
            general_values["modid"] = str(identifiers["nexusModId"])
        if effective_selection["version"] and record.get("version"):
            general_values["version"] = str(record["version"])
        source_manager = str(manifest.get("source", {}).get("manager", "unknown"))
        # Category ids are manager-local. Resolve every source category by its
        # full name/parent path and write the target MO2 id, never the foreign id.
        if effective_selection["categories"] and category_id is not None:
            general_values["category"] = str(category_id)
        elif (effective_selection["categories"] and source_category_id is not None and category
              and (str(category[0].get("name") or "").strip()
                   or any(isinstance(part, dict) and str(part.get("name") or "").strip()
                          for part in (category[0].get("path") if isinstance(category[0].get("path"), list) else [])))):
            vortex_extension = record.get("extensions", {}).get("vortex", {}) if isinstance(record.get("extensions"), dict) else {}
            category_catalog_keys = (vortex_extension.get("categoryCatalogKeys", [])
                                     if isinstance(vortex_extension, dict) else [])
            unresolved_category_ids = (vortex_extension.get("unresolvedCategoryIds", [])
                                       if isinstance(vortex_extension, dict) else [])
            logger.warning(
                "Could not map source category to target MO2 category; keeping target assignment unchanged: mod=%s source_category_id=%s source_category_name=%r source_manager=%s category_catalog_keys=%s unresolved_category_ids=%s",
                record.get("name"), source_category_id, category[0].get("name") if category and isinstance(category[0], dict) else None,
                source_manager, category_catalog_keys, unresolved_category_ids,
            )
        if effective_selection["archive"] and archive.get("fileName"):
            general_values["installationFile"] = str(archive["fileName"])
        # MO2's native "Use Custom URL" setting is [General] url plus
        # hasCustomURL=true. The repository key remains a repository label (often
        # "Nexus"); it must never be replaced with a website URL.
        source_url = _safe_url(source.get("url")) if effective_selection["source"] else None
        nexus_mod_id = identifiers.get("nexusModId") if effective_selection["identifiers"] else None
        source_kind = (normalize_source_kind(
            source.get("kind") or source.get("name"), source_url, nexus_mod_id
        ) if effective_selection["source"] else "unknown")
        is_non_nexus_website = bool(source_url) and source_kind == "website"
        if is_non_nexus_website:
            general_values["modid"] = str(nexus_mod_id) if has_positive_nexus_id(nexus_mod_id) else "-1"
            general_values["url"] = source_url
            general_values["hasCustomURL"] = "true"
            general_values.setdefault("repository", "Nexus")
        elif source_kind == "nexus":
            if has_positive_nexus_id(nexus_mod_id):
                general_values["modid"] = str(nexus_mod_id)
            general_values["repository"] = "Nexus"
            general_values["hasCustomURL"] = "false"
            general_values["url"] = ""
        vortex_extension = record.get("extensions", {}).get("vortex", {}) if isinstance(record.get("extensions"), dict) else {}
        vortex_mod_attributes = vortex_extension.get("modAttributes") if isinstance(vortex_extension.get("modAttributes"), dict) else {}
        source_logical_mod_name = (vortex_mod_attributes.get("customFileName")
                                   or vortex_mod_attributes.get("modName")
                                   or record.get("name") or "")
        identifier_other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
        dependencies_selected = effective_selection["dependencies"]
        dependencies_known = dependencies_selected and bool(vortex_extension.get("dependenciesKnown", True))
        mod_ref_for_fomod = str(record.get("id") or "")
        fomod_record = (
            record.get("fomod")
            if isinstance(record.get("fomod"), dict)
            and mod_ref_for_fomod not in (skip_fomod_refs or set())
            else None
        )
        safe_vortex_mod_attributes, safe_vortex_download_metadata = filter_vortex_metadata_payload(
            vortex_extension.get("modAttributes"),
            vortex_extension.get("downloadMetadata"),
            effective_selection,
        )
        custom_values = {
            "schemaVersion": SCHEMA_VERSION,
            "sourceManager": source_manager,
            "sourceFolderName": str(source_logical_mod_name) if effective_selection["mod_name"] else "",
            "archiveName": str(archive.get("fileName") or "") if effective_selection["archive"] else "",
            "archiveHash": (str(archive.get("hash") or "") if effective_selection["archive"] else ""),
            "archiveHashAlgorithm": (str(archive.get("hashAlgorithm") or "xxHash64") if effective_selection["archive"] and archive.get("hash") else ""),
            "nexusModId": str(identifiers.get("nexusModId") or "") if effective_selection["identifiers"] else "",
            "nexusFileId": str(identifiers.get("nexusFileId") or "") if effective_selection["identifiers"] else "",
            "version": str(record.get("version") or "") if effective_selection["version"] else "",
            "categoryId": str(category_id or source_category_id or "") if effective_selection["categories"] else "",
            "categoryName": (str(category[0].get("name") or "") if category and isinstance(category[0], dict) else "") if effective_selection["categories"] else "",
            "modTypeId": str(record.get("modType") or "") if effective_selection["mod_type"] else "",
            "sourceName": str(source.get("name") or source.get("kind") or "") if effective_selection["source"] else "",
            "sourceUrl": str(source_url or "") if effective_selection["source"] else "",
            "dependenciesKnown": "true" if dependencies_known else "false",
            "dependenciesJson": json.dumps(record.get("dependencies", []), ensure_ascii=False, separators=(",", ":")) if dependencies_known else "",
            "pluginMasterDependenciesJson": json.dumps(record.get("pluginMasterDependencies", []), ensure_ascii=False, separators=(",", ":")) if effective_selection["dependencies"] and record.get("pluginMasterDependencies") else "",
            "nexusFileRequirementsJson": json.dumps(record.get("nexusFileRequirements"), ensure_ascii=False, separators=(",", ":")) if effective_selection["dependencies"] and isinstance(record.get("nexusFileRequirements"), dict) else "",
            "fomodSelectionsJson": json.dumps(fomod_record, ensure_ascii=False, separators=(",", ":")) if effective_selection["fomod"] and fomod_record else "",
            "modRulesJson": json.dumps(vortex_extension.get("modRules", []), ensure_ascii=False, separators=(",", ":")) if effective_selection["mod_rules"] and vortex_extension.get("modRules") else "",
            "vortexModAttributesJson": json.dumps(safe_vortex_mod_attributes, ensure_ascii=False, separators=(",", ":"))
                                      if safe_vortex_mod_attributes else "",
            "vortexDownloadMetadataJson": json.dumps(safe_vortex_download_metadata, ensure_ascii=False, separators=(",", ":"))
                                          if effective_selection["archive"] and safe_vortex_download_metadata else "",
            "vortexFileOverridesJson": json.dumps(vortex_extension.get("fileOverrides", record.get("fileOverrides", [])), ensure_ascii=False, separators=(",", ":"))
                                      if effective_selection["mod_rules"] and isinstance(vortex_extension.get("fileOverrides", record.get("fileOverrides", [])), list) and vortex_extension.get("fileOverrides", record.get("fileOverrides", [])) else "",
            "vortexProfileModStateJson": json.dumps(vortex_extension.get("profileModState", {}), ensure_ascii=False, separators=(",", ":"))
                                         if effective_selection["mod_status"] and isinstance(vortex_extension.get("profileModState"), dict) and vortex_extension.get("profileModState") else "",
            "vortexProfileRulesJson": json.dumps(source_profile_rules, ensure_ascii=False, separators=(",", ":")) if effective_selection["mod_rules"] and source_profile_rules else "",
            "vortexProfileFeaturesJson": json.dumps(source_profile_features, ensure_ascii=False, separators=(",", ":")) if source_profile_features else "",
            "vortexSourceCategoryIdsJson": json.dumps(vortex_extension.get("sourceCategoryIds", []), ensure_ascii=False, separators=(",", ":"))
                                           if effective_selection["categories"] and isinstance(vortex_extension.get("sourceCategoryIds"), list) and vortex_extension.get("sourceCategoryIds") else "",
            "vortexUnresolvedCategoryIdsJson": json.dumps(vortex_extension.get("unresolvedCategoryIds", []), ensure_ascii=False, separators=(",", ":"))
                                               if effective_selection["categories"] and isinstance(vortex_extension.get("unresolvedCategoryIds"), list) and vortex_extension.get("unresolvedCategoryIds") else "",
        }
        page_requirements = record.get("nexusModPageRequirements")
        if effective_selection["dependencies"] and isinstance(page_requirements, dict):
            custom_values["nexusModPageRequirementsJson"] = json.dumps(
                page_requirements, ensure_ascii=False, separators=(",", ":")
            )
        ini_path = target / "meta.ini"
        existing_text = ini_path.read_text(encoding="utf-8-sig", errors="replace") if ini_path.is_file() else ""
        current = target_ini_by_resolved_path.get(str(target.resolve()).casefold()) or _read_ini(ini_path)
        updates: dict[str, dict[str, str]] = {}
        current_general = current["General"] if current.has_section("General") else {}
        current_custom = (_metadata_section(current) or {})
        reconstructed_target_fomod = False
        if effective_selection.get("reconstruct_fomod", True) and effective_selection["fomod"]:
            current_fomod_state = str(fomod_record.get("selectionState") or "").casefold() if isinstance(fomod_record, dict) else "missing"
            current_conversion = fomod_record.get("fomodPlusConversion") if isinstance(fomod_record, dict) else None
            needs_reconstruction = (
                current_fomod_state not in {"known", "complete"}
                or (isinstance(current_conversion, dict) and current_conversion.get("status") == "skipped")
            )
            from .fomod_install_check import skipped_for_wrong_files
            if needs_reconstruction and not skipped_for_wrong_files(fomod_record):
                source_archive_name = Path(str(archive.get("fileName") or "").replace("\\", "/")).name
                target_archive_name = Path(str(
                    _get(current_general, "installationfile", "archive", "archivefile", "filename")
                    or _get(current_custom, "archivename", "installationfile", "filename") or ""
                ).replace("\\", "/")).name
                source_module_identity = (
                    str(fomod_record.get("moduleConfigSha256") or "").casefold()
                    if isinstance(fomod_record, dict) else ""
                )
                same_archive_metadata = bool(
                    source_archive_name and target_archive_name
                    and source_archive_name.casefold() == target_archive_name.casefold()
                )
                if same_archive_metadata or source_module_identity:
                    try:
                        from .fomod_reconstruction import reconstruct_fomod_from_installed_files
                        candidate_archive_names = [source_archive_name]
                        if source_module_identity and target_archive_name and target_archive_name.casefold() != source_archive_name.casefold():
                            candidate_archive_names.append(target_archive_name)
                        download_candidates = [
                            base / "downloads" / name
                            for base in (mods_dir.parent, mods_dir.parent.parent)
                            for name in candidate_archive_names if name
                        ]
                        archive_path = next((candidate for candidate in download_candidates if candidate.is_file()), None)
                        source_size = archive.get("sizeBytes")
                        size_matches = (
                            archive_path is not None
                            and (archive_path.name.casefold() != source_archive_name.casefold() or not isinstance(source_size, int)
                                 or isinstance(source_size, bool) or archive_path.stat().st_size == source_size)
                        )
                        if archive_path is not None and size_matches:
                            reconstructed = reconstruct_fomod_from_installed_files(target, archive_path, logger)
                            reconstructed_source_sha = (
                                str(fomod_record.get("moduleConfigSha256") or "").casefold()
                                if isinstance(fomod_record, dict) else ""
                            )
                            reconstructed_target_sha = (
                                str(reconstructed.get("moduleConfigSha256") or "").casefold()
                                if isinstance(reconstructed, dict) else ""
                            )
                            if (isinstance(reconstructed, dict) and reconstructed.get("selectionState") == "known"
                                    and (not reconstructed_source_sha or reconstructed_source_sha == reconstructed_target_sha)):
                                if isinstance(fomod_record, dict):
                                    reconstructed["reconstructionEvidence"] = {
                                        "previousSelectionState": fomod_record.get("selectionState"),
                                        "previousSelectionSource": fomod_record.get("selectionSource"),
                                        "archiveFileName": source_archive_name,
                                        "archiveSizeBytes": archive_path.stat().st_size,
                                        "installedModFolder": target.name,
                                    }
                                else:
                                    reconstructed["reconstructionEvidence"] = {
                                        "archiveFileName": source_archive_name,
                                        "archiveSizeBytes": archive_path.stat().st_size,
                                        "installedModFolder": target.name,
                                    }
                                reconstructed["selectionSource"] = "reconstructed_from_installed_mo2_target"
                                fomod_record = reconstructed
                                record["fomod"] = deepcopy(reconstructed)
                                custom_values["fomodSelectionsJson"] = json.dumps(
                                    reconstructed, ensure_ascii=False, separators=(",", ":"),
                                )
                                reconstructed_target_fomod = True
                                logger.info(
                                    "Reconstructed missing/invalid FOMOD data from the installed MO2 target and exact local archive: mod=%s archive=%s groups=%d",
                                    target.name, archive_path.name, len(reconstructed.get("selections") or []),
                                )
                    except (OSError, RuntimeError, ValueError, TypeError) as reconstruction_exc:
                        logger.warning(
                            "Could not reconstruct missing/invalid FOMOD data from the installed MO2 target: mod=%s error=%s",
                            target.name, reconstruction_exc,
                        )
        current_plugins = current["Plugins"] if current.has_section("Plugins") else {}
        # Existing MO2 metadata wins unless the user explicitly requested applying/overwriting.
        if apply_changes:
            if current.has_section("General"):
                chosen_general = {k: v for k, v in general_values.items()
                                  if not _get(current_general, k) or overwrite_existing_metadata}
                if version_metadata_selected and general_values.get("version"):
                    chosen_general["version"] = general_values["version"]
                if is_non_nexus_website and (overwrite_existing_metadata or not _first_safe_url(current_general, "url")):
                    # Don't leave MO2's existing hasCustomURL=false behind when
                    # populating an otherwise empty native custom-URL slot.
                    chosen_general["url"] = source_url
                    chosen_general["hasCustomURL"] = "true"
                    if overwrite_existing_metadata or not has_positive_nexus_id(_get(current_general, "modid")):
                        chosen_general["modid"] = (str(nexus_mod_id) if has_positive_nexus_id(nexus_mod_id) else "-1")
                    if not _get(current_general, "repository"):
                        chosen_general["repository"] = "Nexus"
                    if "customurl" in current_general:
                        chosen_general["customURL"] = ""
            else:
                chosen_general = general_values
            target_mod_id = str(chosen_general.get("modid") or _get(current_general, "modid") or "")
            same_mod = has_positive_nexus_id(nexus_mod_id) and target_mod_id == str(nexus_mod_id)
            game_info = manifest.get("game") if isinstance(manifest.get("game"), dict) else {}
            other_game = mo2_game_name(record_nexus_domain(record, game_info.get("domain"))) if same_mod else None
            if other_game and (overwrite_existing_metadata or not _get(current_general, "gamename")):
                chosen_general["gameName"] = other_game
            if source_manager.casefold() == "mo2":
                native_values, installed_values = _mo2_native_updates(
                    record, effective_selection, current, same_mod, overwrite_existing_metadata)
                chosen_general.update(native_values)
                if installed_values:
                    updates["installedFiles"] = installed_values
            chosen_custom = {k: v for k, v in custom_values.items() if v and
                             (not _get(current_custom, k) or overwrite_existing_metadata)}
            if version_metadata_selected and custom_values.get("version"):
                chosen_custom["version"] = custom_values["version"]
            updates["General"] = chosen_general
            updates["Bridge Metadata"] = chosen_custom
            source_fomod_plus_payload_present = bool(
                isinstance(fomod_record, dict)
                and isinstance(fomod_record.get("rawMO2Selection"), dict)
                and isinstance(fomod_record.get("rawMO2Selection", {}).get("steps"), list)
            )
            allow_vortex_fomod_conversion = bool(
                effective_selection.get("vortex_fomod_to_mo2_plus", True)
            )
            native_fomod_payload = (
                _native_fomod_plus_payload(fomod_record)
                if (effective_selection["fomod"] and isinstance(fomod_record, dict)
                    and (source_manager != "vortex" or allow_vortex_fomod_conversion
                         or source_fomod_plus_payload_present
                         or (reconstructed_target_fomod and effective_selection.get("reconstruct_fomod", True))
                         or (bool(fomod_record.get("reconstructionEvidence"))
                             and effective_selection.get("reconstruct_fomod", True))))
                else None
            )
            if (source_manager == "vortex" and not allow_vortex_fomod_conversion
                    and not source_fomod_plus_payload_present and not reconstructed_target_fomod
                    and not (isinstance(fomod_record, dict) and bool(fomod_record.get("reconstructionEvidence")))
                    and effective_selection["fomod"]):
                logger.info(
                    "Skipped Vortex -> MO2 FOMOD Plus conversion because the dedicated option is OFF: target=%s",
                    target.name,
                )
            native_fomod_write = False
            if native_fomod_payload is not None:
                current_plus_raw = _decode_json_setting(_get(
                    current_plugins, "fomod%20plus\\fomod", "fomod plus\\fomod",
                ))
                current_plus_record = fomod_plus_meta_record(
                    current_plus_raw, mod_name=target.name, logger=logger,
                )
                current_plus_state = (
                    str(current_plus_record.get("selectionState") or "").casefold()
                    if isinstance(current_plus_record, dict) else ""
                )
                current_plus_marker = current_plus_raw == {}
                if overwrite_existing_metadata or current_plus_state not in {"known", "complete", "partial"}:
                    # A bare {} is only FOMOD Plus' archive-detected marker,
                    # not a selection. Replace it with the newly known record.
                    updates.setdefault("Plugins", {})[FOMOD_PLUS_KEY] = json.dumps(
                        native_fomod_payload, ensure_ascii=False, separators=(",", ":"),
                    )
                    native_fomod_write = True
                elif current_plus_state == "partial" and reconstructed_target_fomod:
                    updates.setdefault("Plugins", {})[FOMOD_PLUS_KEY] = json.dumps(
                        native_fomod_payload, ensure_ascii=False, separators=(",", ":"),
                    )
                    native_fomod_write = True
                    logger.info(
                        "Replaced malformed/partial MO2 FOMOD Plus data with a verified reconstruction: target=%s",
                        target.name,
                    )
                elif current_plus_state == "partial":
                    logger.warning(
                        "Preserved existing partial native FOMOD Plus record instead of overwriting it: target=%s",
                        target.name,
                    )
                else:
                    logger.info(
                        "Kept existing complete native FOMOD Plus selection on MO2 target: target=%s",
                        target.name,
                    )
            backup = None
            if ini_path.is_file():
                backup = _unique_backup_path(ini_path)
                shutil.copy2(ini_path, backup)
            if version_metadata_selected and general_values.get("version"):
                old_version = _get(current_custom, "version") or _get(current_general, "version")
                if old_version != general_values["version"]:
                    logger.info(
                        "Updated MO2 version metadata because Profile Transfer > Data > Mod metadata > Version is selected: target=%s old=%r new=%r",
                        target.name, old_version, general_values["version"],
                    )
            patched = _patch_ini_sections(
                existing_text,
                updates,
                # Older Toolkit versions stored source-installation download
                # and profile keys in MO2's Bridge Metadata. Do not retain
                # those local IDs when updating a target mod's metadata.
                remove_keys={"Bridge Metadata": {"vortexArchiveId", "vortexProfileId"}},
            )
            temp_path = ini_path.with_name(f"{ini_path.name}.tmp")
            temp_path.write_text(patched, encoding="utf-8")
            os.replace(temp_path, ini_path)
            if native_fomod_write:
                read_back_ini = _read_ini(ini_path)
                read_back_plugins = read_back_ini["Plugins"] if read_back_ini.has_section("Plugins") else {}
                read_back_raw = _decode_json_setting(_get(
                    read_back_plugins, "fomod%20plus\\fomod", "fomod plus\\fomod",
                ))
                read_back_record = fomod_plus_meta_record(
                    read_back_raw, mod_name=target.name, logger=logger,
                )
                if not isinstance(read_back_record, dict) or str(read_back_record.get("selectionState") or "").casefold() not in {"known", "complete"}:
                    if backup is not None and backup.is_file():
                        shutil.copy2(backup, ini_path)
                    else:
                        ini_path.unlink(missing_ok=True)
                    logger.error(
                        "MO2 FOMOD Plus native write-back failed read-back validation; restored previous meta.ini: target=%s",
                        target.name,
                    )
                    raise ValueError(f"Native FOMOD Plus read-back validation failed for MO2 mod '{target.name}'.")
                logger.info(
                    "Wrote and verified native FOMOD Plus selection in MO2 meta.ini: target=%s groups=%d",
                    target.name, len(read_back_record.get("selections") or []),
                )
            changed += 1
            logger.info("Applied metadata to MO2 mod '%s' via %s; backup=%s", target.name, strategy, backup)
        else:
            logger.info("DRY RUN: would update MO2 mod '%s' via %s", target.name, strategy)
        planned.append({"source": record.get("name"), "target": str(target), "status": "planned" if not apply_changes else "updated",
                        "matchStrategy": strategy})

    return {"sourceManager": manifest.get("source", {}).get("manager"), "modsInBundle": len(manifest.get("mods", [])),
            "matchedOrPlanned": sum(1 for item in planned if item.get("target")),
            "updated": changed,
            "categories": {"created": category_store.created_count, "reused": category_store.reused_count,
                           "targetDataDirectory": str(category_store.data_dir), "saved": bool(apply_changes and category_store.created_count)},
            "items": planned}
