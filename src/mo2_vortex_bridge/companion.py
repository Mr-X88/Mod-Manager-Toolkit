"""Independent metadata and LOOT user-rule adapters.

No external manager source code is imported or modified. The Vortex-side
export is produced by the separate Vortex extension in addons/.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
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
from typing import Any

from . import __version__, FORMAT_ID, SCHEMA_VERSION
from .bundle import BundleError, create_bundle, inspect_bundle, read_bundle_contents
from .profile_data import (capture_mo2_profile_payload, detect_loot_userlist,
                           validate_profile_payload_members, MO2_PRIORITY_MEMBER,
                           read_mo2_priority_snapshot)
from .mo2_categories import Mo2CategoryStore
from .source_metadata import has_positive_nexus_id, normalize_source_kind
from .logging_setup import mod_issue_group_extra
from .plugin_dependencies import scan_mod_plugin_masters, annotate_plugin_master_targets
from .nexus_mod_requirements import fetch_nexus_mod_page_requirements
from .selection import (filter_vortex_metadata_payload, mod_status_selected, normalize_selection,
                        vortex_native_relation_summary_type)
from .mod_matching import (
    ModMatchingContext, normalize_matching_rows,
    strip_mod_name_version_suffix, strip_mod_name_version_suffix_fields,
)

EXPORT_FORMAT = "mvtb-vortex-metadata-export"
_LEGACY_EXPORT_FORMAT = "m" + "mm-vortex-metadata-export"
_LEGACY_METADATA_SECTION = "M" + "MM Metadata Companion"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _slug(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9._-]+", "-", value.strip()).strip("-.")
    return value[:72] or "mod"


def _is_mo2_separator_name(value: Any) -> bool:
    """Return True for MO2's display-only separator rows/folders."""
    return str(value or "").strip().casefold().endswith("_separator")


def _read_ini(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str.lower
    if path.is_file():
        parser.read(path, encoding="utf-8-sig")
    return parser



def _metadata_section(ini: configparser.ConfigParser):
    """Read current metadata and retain compatibility with older mod folders."""
    if ini.has_section("Bridge Metadata"):
        return ini["Bridge Metadata"]
    if ini.has_section(_LEGACY_METADATA_SECTION):
        return ini[_LEGACY_METADATA_SECTION]
    return None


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
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    value = (vortex.get("vortexModKey") or provenance.get("vortexModKey")
             or other.get("vortexModKey") or identifiers.get("vortexModKey")
             or metadata.get("vortexModKey"))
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
    source_vortex_key = _vortex_mod_key_for_manifest_record(record)
    descriptor_identifiers = {
        "nexusModId": nexus_id,
        "nexusFileId": file_id,
    }
    if source_vortex_key:
        # This is source metadata for the optional sixth filter. It is never
        # activated as a criterion unless vortex_mod_id is selected by user.
        descriptor_identifiers["other"] = {"vortexModKey": source_vortex_key}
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
            "vortex_mod_id": "extensions.vortex provenance / identifiers.other.vortexModKey",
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
            # promoted into a user-configured matching row. idHint is tried
            # first, then the legacy exact id fields.
            reference_key = next((str(reference.get(field) or "").strip()
                                  for field in ("idHint", "id", "modId", "modRef", "referenceId")
                                  if str(reference.get(field) or "").strip()), "")
            source_target = source_by_vortex_key.get(reference_key) if reference_key else None
            if source_target is None and reference_key:
                # An unknown idHint may be absent from an older export; only then
                # may the next legacy id field be considered. Known but inactive
                # identities are not replaced with a different version.
                for field in ("id", "modId", "modRef", "referenceId"):
                    candidate_key = str(reference.get(field) or "").strip()
                    if candidate_key and candidate_key in source_by_vortex_key:
                        reference_key = candidate_key
                        source_target = source_by_vortex_key[candidate_key]
                        break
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
                # must be members of this exact source profile.
                if active_refs is not None:
                    reference["mvtbTargetProfileMember"] = False
                    reference.pop("mvtbTargetDescriptor", None)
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
            enriched += 1
    if enriched or unresolved or inactive:
        logger.info(
            "Preserved Vortex rule metadata enrichment from selected source list: owners=%d rules=%d active_targets_enriched=%d inactive_targets=%d unresolved=%d; "
            "reference.id was used only as source relationship pointer, never as destination matching criterion",
            owners, rules_seen, enriched, inactive, unresolved,
        )
    return owners, enriched, unresolved


def vortex_export_to_manifest(export_path: Path | dict[str, Any], loot_userlist: Path | None,
                               logger: logging.Logger) -> tuple[dict[str, Any], dict[str, bytes]]:
    data = (json.loads(export_path.read_text(encoding="utf-8-sig"))
            if isinstance(export_path, Path) else export_path)
    if data.get("format") not in {EXPORT_FORMAT, _LEGACY_EXPORT_FORMAT}:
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
    excluded_non_active = 0
    source_is_active_only = data.get("activeOnly") is True
    source_is_profile_membership = data.get("profileMembershipOnly") is True
    transfer_selection = data.get("transferSelection") if isinstance(data.get("transferSelection"), dict) else {}
    activation_status_selected = mod_status_selected(transfer_selection)
    for index, item in enumerate(mods):
        if not isinstance(item, dict):
            logger.warning("Skipping malformed Vortex mod entry at index %d", index)
            continue
        # Only source mods explicitly enabled in the selected Vortex profile
        # may be transferred. An explicit disabled state is always rejected,
        # even if a legacy export claims activeOnly=True. A missing enabled
        # flag is accepted only for trusted active-only exports where the
        # producer has already filtered membership and status may be omitted.
        if item.get("enabled") is False or (not source_is_active_only and item.get("enabled") is not True):
            excluded_non_active += 1
            continue
        mod_key = str(item.get("id") or item.get("modId") or f"vortex-mod-{index + 1}")
        local_id = f"vortex-{_slug(mod_key)}"
        archive_name = item.get("archiveName")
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
        mod_record = {
            "id": local_id,
            "name": str(item.get("name") or mod_key),
            "archive": {
                "fileName": archive_name,
                "format": archive_format,
                "sha256": item.get("archiveSha256") if item.get("archiveSha256") else None,
                "sizeBytes": item.get("archiveSizeBytes") if isinstance(item.get("archiveSizeBytes"), int) else None,
                "includedInBundle": False,
                "relativePath": None,
            } if archive_name or archive_format else None,
            "identifiers": {
                "nexusModId": nexus_mod_id,
                "nexusFileId": nexus_file_id,
                "other": {"vortexModKey": mod_key, "gameId": game_id},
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
                    "vortexModKey": (item.get("provenance", {}).get("vortexModKey")
                                     if isinstance(item.get("provenance"), dict) else item.get("id")),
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
        # Active-only exports contain only active profile members. If the user
        # omits activation status, preserve membership but leave the target state
        # unspecified so importers can default it to disabled.
        active_state = True if source_is_active_only else (item.get("enabled") if isinstance(item.get("enabled"), bool) else None)
        if not activation_status_selected:
            active_state = None
        profile_entries.append({"modRef": local_id, "enabled": active_state,
                               "priority": item.get("priority") if isinstance(item.get("priority"), int) else None,
                               "installPhase": item.get("installPhase") if isinstance(item.get("installPhase"), int) else None,
                               "separator": None})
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
    logger.info("Vortex source active-only guard: included_enabled_mods=%d excluded_non_active=%d active_only_source=%s legacy_membership_source=%s",
                len(profile_entries), excluded_non_active, source_is_active_only, source_is_profile_membership)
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
    manifest["profiles"] = [{
        "id": f"vortex-profile-{_slug(str(profile.get('id') or profile_name))}",
        "name": profile_name,
        "manager": "vortex",
        "gameDomain": game_id,
        "mods": profile_entries,
        "pluginOrder": data.get("pluginOrder") if isinstance(data.get("pluginOrder"), list) else [],
        "settings": {},
        "extensions": {
            "vortex": {"profileId": profile.get("id"), "rules": data.get("profileRules", []),
                       "features": profile.get("features", {}) if isinstance(profile.get("features"), dict) else {}},
            # When activation status was intentionally unchecked, enabled=None
            # still represents a list pre-filtered from the real selected
            # Vortex profile. Preserve that proof for both target import paths.
            "transferBridge": {"sourceProfileActiveOnly": bool(source_is_active_only)},
        },
    }]
    extra_files: dict[str, bytes] = {}
    if loot_userlist is not None:
        if loot_userlist.is_symlink() or not loot_userlist.is_file():
            raise FileNotFoundError(f"Selected LOOT userlist is missing or unsafe; export aborted: {loot_userlist}")
        try:
            extra_files["loot/userlist.yaml"] = loot_userlist.read_bytes()
        except OSError as exc:
            raise OSError(f"Could not read selected LOOT userlist; export aborted: {loot_userlist}: {exc}") from exc
        profile_features = profile.get("features") if isinstance(profile.get("features"), dict) else {}
        source_scope = "profile" if profile_features.get("local_loot_rules") is True else "game"
        manifest["extensions"]["loot"] = {
            "userlistMember": "loot/userlist.yaml",
            "sha256": hashlib.sha256(extra_files["loot/userlist.yaml"]).hexdigest(),
            "sourcePathName": loot_userlist.name,
            "sourceScope": source_scope,
        }
        logger.info("Included LOOT userlist: %s (%d bytes)", loot_userlist, len(extra_files["loot/userlist.yaml"]))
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
        "fileConflictAnalysis": deepcopy(data.get("fileConflictAnalysis")) if isinstance(data.get("fileConflictAnalysis"), dict) else {"status": "not_available", "pairs": []},
        "note": "Only enabled Vortex profile mods are exported as rule owners and eligible rule targets. A rule is eligible only when both endpoints belong to the selected active source list and both receive a successful Mod Matching result. The active source record supplies the actual custom name, version and archive metadata; when its version is absent, the configured name-and-version row may resolve it only if exactly one active source entry has that name. A concrete reference key outside the active source list is never rebound to another version. The reference key is used only to inspect the rule relationship and retrieve source metadata, never as a destination matching criterion unless the user explicitly selected the Vortex Mod ID filter. Destination selection is performed exclusively by the user's configured shared Mod Matching rows. No separate direct-ID, MD5, filename-prefix, fuzzy, or version-constraint rule matcher is applied. During Vortex-to-MO2 profile import, native global modRules.requires relationships establish weak initial priority preferences; explicit global before/after rules are stronger constraints. Actual fileOverrides are compared against read-only inventories of active Vortex staging folders and can add a global MO2 edge only when all shared files between a mapped mod pair have one consistent explicit winner. Mixed winners, unresolved shared files, incomplete scans and individual-file rules are not flattened into one global priority. The resulting graph is stably topologically sorted and each final position records its incoming reasons. Other dependency declarations remain preserved separately as companion metadata and are not converted into global overwrite priority. Saved Vortex installerChoices are read first for all active source mods. Only when the optional original-archive counter-check is enabled are the original archives inspected afterward for fomod/ModuleConfig.xml; found, absent, and unverified results are compared with the saved selections and included in the transfer report. When the checkbox is disabled, no archive paths are resolved and no archive inspection or comparison is performed.",
    }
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


def _mo2_fomod_from_ini(ini: configparser.ConfigParser, logger: logging.Logger,
                        mod_name: str) -> dict[str, Any] | None:
    """Read preserved companion selections first, then FOMOD Plus' meta.ini value."""
    custom = _metadata_section(ini)
    preserved = _decode_json_setting(_get(custom, "fomodSelectionsJson"))
    if isinstance(preserved, dict) and isinstance(preserved.get("selections"), list):
        preserved.setdefault("installerType", "fomod")
        preserved.setdefault("selectionState", "known" if preserved.get("selections") else "partial")
        preserved.setdefault("rawReference", "meta.ini [Bridge Metadata]")
        return preserved

    plugins = ini["Plugins"] if ini.has_section("Plugins") else None
    raw = _decode_json_setting(_get(plugins, "fomod%20plus\\fomod", "fomod plus\\fomod"))
    if not isinstance(raw, dict):
        return None
    steps = raw.get("steps")
    selections: list[dict[str, Any]] = []
    if isinstance(steps, list):
        for step_index, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            step_name = str(step.get("name") or f"Step {step_index + 1}")
            groups = step.get("groups") if isinstance(step.get("groups"), list) else []
            for group_index, group in enumerate(groups):
                if not isinstance(group, dict):
                    continue
                selected = group.get("selectedPlugins")
                if selected is None:
                    selected = group.get("selected")
                selected_names: list[str] = []
                if isinstance(selected, list):
                    for plugin in selected:
                        if isinstance(plugin, str) and plugin.strip():
                            selected_names.append(plugin.strip())
                        elif isinstance(plugin, dict):
                            name = plugin.get("name") or plugin.get("pluginName")
                            if isinstance(name, str) and name.strip():
                                selected_names.append(name.strip())
                elif isinstance(selected, str) and selected.strip():
                    selected_names.append(selected.strip())
                selections.append({
                    "stepName": step_name,
                    "groupName": str(group.get("name") or f"Group {group_index + 1}"),
                    "groupType": group.get("type"),
                    "selectedPlugins": selected_names,
                    "visibility": None,
                })
    state = "known" if selections else "partial"
    logger.info("MO2 FOMOD Plus data found: mod=%s steps=%d groups=%d state=%s",
                mod_name, len(steps) if isinstance(steps, list) else 0, len(selections), state)
    return {
        "installerType": "fomod",
        "selections": selections,
        "selectionState": state,
        "rawReference": "meta.ini [Plugins] FOMOD%20Plus\\fomod",
        "rawMO2Selection": raw,
    }


def _normalize_mo2_category_id(value: Any) -> str | None:
    """Return a positive MO2 category ID, ignoring empty/None sentinels.

    Some MO2 meta.ini files contain ``category=-1,`` for an unassigned
    category. That is not a broken category reference and must not become a
    warning during an otherwise successful export.
    """
    if value in (None, ""):
        return None
    raw = str(value).strip()
    if raw.endswith(","):
        raw = raw[:-1].strip()
    try:
        category_id = int(raw)
    except (TypeError, ValueError):
        return None
    return str(category_id) if category_id > 0 else None



def _parse_installed_files_section(ini: configparser.ConfigParser) -> list[dict[str, str]]:
    """Parse MO2's indexed [installedFiles] key/value format.

    Current MO2 metadata commonly stores pairs as ``1\\modid`` and
    ``1\\fileid`` plus a ``size`` key. Older Bridge payloads that stored
    JSON objects are accepted for backward compatibility.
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
        # Legacy single JSON object entries are retained but never interpreted
        # as an indexed row unless both identifiers are present.
        try:
            decoded = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(decoded, dict):
            item = {str(k).casefold(): str(v).strip() for k, v in decoded.items()
                    if str(k).casefold() in {"modid", "fileid"} and v not in (None, "")}
            if item:
                result.append(item)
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
               loot_userlist: Path | None, output: Path,
               logger: logging.Logger,
               selection: dict[str, bool] | None = None,
               progress_callback: Any | None = None,
               preserve_matching_identity: bool = False) -> dict[str, Any]:
    if not mods_dir.is_dir():
        raise FileNotFoundError(f"MO2 mods directory not found: {mods_dir}")
    manifest = _manifest_base(game_domain, game_domain, "mo2", profile_name,
                              "Metadata companion export from MO2; mod archives are not embedded.")
    mod_dirs = sorted((p for p in mods_dir.iterdir() if p.is_dir()), key=lambda p: p.name.casefold())
    scan_dirs = [p for p in mod_dirs if p.name.casefold() != "overwrite"
                 and not _is_mo2_separator_name(p.name)]
    scan_total = len(scan_dirs)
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
            active_profile_name_keys = {
                line.strip()[1:].strip().casefold()
                for line in profile_modlist_lines
                if line.strip() and not line.strip().startswith("#")
                and len(line.strip()) >= 2 and line.strip()[0] == "+"
                and not _is_mo2_separator_name(line.strip()[1:])
            }
    chosen_selection = normalize_selection(selection)
    if progress_callback:
        try:
            progress_callback(0, scan_total, "Starting MO2 mod scan", "scan")
        except Exception:
            logger.debug("MO2 scan progress callback rejected initial update", exc_info=True)
    category_store = Mo2CategoryStore.open(mods_dir.parent, mods_dir, logger)
    name_to_id: dict[str, str] = {}
    profile_mods: list[dict[str, Any]] = []
    mod_records: dict[str, dict[str, Any]] = {}
    preserved_profile_rules: list[dict[str, Any]] | None = None
    preserved_profile_features: dict[str, Any] | None = None
    preserved_profile_id: str | None = None
    preserved_profile_ids: set[str] = set()
    for index, mod_dir in enumerate(scan_dirs):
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
        modid, fileid = _derive_nexus_ids_from_installed_files(
            modid, fileid, installed_files, logger, mod_dir.name,
        )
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
        # Read the old Bridge-only customURL string as a migration fallback;
        # new writes always use MO2's native url + hasCustomURL fields.
        legacy_custom_url = _first_safe_url(general, "customurl")
        native_custom_url = (native_general_url if custom_url_enabled else None) or legacy_custom_url
        source_url = (native_custom_url
                      or _first_safe_url(custom, "sourceurl", "modpage", "homepage", "url")
                      or native_general_url
                      or _first_safe_url(general, "homepage", "modpage", "sourceurl", "repository"))
        source_name = _get(custom, "sourcename", "source")
        source_kind = normalize_source_kind(
            source_name, source_url, modid, custom_url=bool(native_custom_url and (custom_url_enabled or legacy_custom_url))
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
        vortex_archive_id = _get(custom, "vortexarchiveid")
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
        candidate_profile_id = _get(custom, "vortexprofileid")
        if candidate_profile_id:
            # Keep source-profile provenance on the individual mod record.
            # A single profile-level ID is valid only when all preserved IDs
            # agree; choosing the first one would mislabel other mods during
            # a later round-trip.
            preserved_profile_ids.add(candidate_profile_id)

        metadata: dict[str, Any] = {}
        for field, keys in {
            "author": ("author",), "description": ("description",),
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
            archive_info = {"fileName": archive_name, "format": Path(archive_name).suffix.lstrip(".").lower() or None,
                            "sha256": None, "sizeBytes": None, "includedInBundle": False, "relativePath": None}
            if downloads_dir:
                archive_path = downloads_dir / archive_name
                try:
                    archive_stat = archive_path.stat()
                    if archive_path.is_file():
                        # File metadata is enough for discovery. Full SHA256/MD5 reads
                        # of multi-GB archives are deferred unless a later operation
                        # explicitly needs cryptographic verification.
                        archive_info["sizeBytes"] = archive_stat.st_size
                        archive_info["fileTime"] = int(archive_stat.st_mtime * 1000)
                        known_md5 = metadata.get("fileMD5")
                        if known_md5:
                            archive_info["fileMD5"] = str(known_md5)
                except OSError:
                    pass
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
        fomod_record = (_mo2_fomod_from_ini(ini, logger, mod_dir.name)
                        if chosen_selection.get("fomod", True) else None)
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
            "identifiers": {"nexusModId": modid, "nexusFileId": fileid, "other": {}},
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
                    "archiveId": vortex_archive_id,
                    "modAttributes": vortex_mod_attributes,
                    "downloadMetadata": vortex_download_metadata,
                    "fileOverrides": deepcopy(vortex_file_overrides),
                    "profileModState": deepcopy(vortex_profile_mod_state),
                    "sourceCategoryIds": deepcopy(vortex_source_category_ids),
                    "unresolvedCategoryIds": deepcopy(vortex_unresolved_category_ids),
                    "provenance": {"preservedFromPreviousManager": "vortex",
                                   **({"vortexModKey": vortex_mod_key} if vortex_mod_key else {}),
                                   **({"sourceProfileId": candidate_profile_id} if candidate_profile_id else {})},
                }} if (preserved_mod_rules or vortex_mod_key or vortex_mod_attributes
                      or vortex_download_metadata or vortex_file_overrides or vortex_profile_mod_state
                      or vortex_source_category_ids or vortex_unresolved_category_ids or candidate_profile_id
                      or _get(custom, "dependenciesknown") is not None or raw_deps is not None
                      or (_get(custom, "sourcemanager") or "").casefold() == "vortex") else {}),
            },
        }
        if isinstance(nexus_mod_page_requirements, dict):
            record["nexusModPageRequirements"] = nexus_mod_page_requirements
        mod_records[mod_ref] = record
        manifest["mods"].append(record)
        logger.debug("Scanned MO2 mod: name=%s modid=%s fileid=%s archive=%s", mod_dir.name, modid, fileid, archive_name)
        if progress_callback:
            try:
                progress_callback(
                    index + 1, scan_total,
                    f"Scanned mod: {strip_mod_name_version_suffix(mod_dir.name)}", "scan",
                )
            except Exception:
                logger.debug("MO2 scan progress callback failed for %s", mod_dir.name, exc_info=True)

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
                if marker == "-":
                    if name_key in installed_name_keys:
                        excluded_disabled_profile_members += 1
                        logger.debug("Excluded disabled MO2 source-profile member from active-only transfer: %s", name)
                    else:
                        logger.warning(
                            "Profile modlist references missing mod folder: %s", name,
                            extra=mod_issue_group_extra(
                                "Missing MO2 mod folder", [name],
                                issue="The source profile references a mod whose installed folder is missing.",
                                details="The disabled profile entry was not exported as an installed mod.",
                            ),
                        )
                    continue
                mod_ref = name_to_id.get(name_key)
                if mod_ref:
                    profile_mods.append({"modRef": mod_ref, "enabled": True, "priority": priority,
                                         "installPhase": None, "separator": None})
                    mod_records[mod_ref]["extensions"]["mo2"]["priorityFromProfile"] = priority
                else:
                    logger.warning(
                        "Profile modlist references missing active mod folder: %s", name,
                        extra=mod_issue_group_extra(
                            "Missing MO2 mod folder", [name],
                            issue="The active source profile references a mod whose installed folder is missing.",
                            details="This enabled profile member could not be resolved to installed mod metadata.",
                        ),
                    )
            enabled_members = len(profile_mods)
            logger.info(
                "Read MO2 modlist for active-only transfer: enabled_members=%d disabled_members_excluded=%d; "
                "priority_interpretation=reverse_modlist_file_order(first_file_row_is_bottom_highest_priority)",
                enabled_members, excluded_disabled_profile_members,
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
        page_ids_to_fetch: set[str] = set()
        for source_record in manifest.get("mods", []):
            if not isinstance(source_record, dict):
                continue
            source_kind_value = str((source_record.get("source") or {}).get("kind") or "").casefold() if isinstance(source_record.get("source"), dict) else ""
            identifiers = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
            nexus_mod_id = identifiers.get("nexusModId")
            if source_kind_value != "nexus" or not has_positive_nexus_id(nexus_mod_id):
                continue
            existing_page = source_record.get("nexusModPageRequirements")
            existing_status = str(existing_page.get("status") or "").casefold() if isinstance(existing_page, dict) else ""
            file_index_present = (isinstance(existing_page, dict)
                                  and str(existing_page.get("primaryFileLookupStatus") or "").casefold() == "fetched"
                                  and isinstance(existing_page.get("nexusModFiles"), list))
            file_id_present = has_positive_nexus_id(identifiers.get("nexusFileId"))
            if existing_status in {"fetched", "partial"} and (file_id_present or file_index_present):
                nexus_page_lookup_summary["preserved"] += 1
                continue
            page_ids_to_fetch.add(str(nexus_mod_id))
            if existing_status in {"fetched", "partial"} and not file_index_present:
                nexus_page_lookup_summary["fileIdentityIndexRefreshed"] += 1
        nexus_page_lookup_summary["eligibleMods"] = len(page_ids_to_fetch)
        if page_ids_to_fetch:
            fetched_pages = fetch_nexus_mod_page_requirements(
                game_domain, sorted(page_ids_to_fetch, key=int), logger,
                primary_file_lookup_mod_ids=sorted(page_ids_to_fetch, key=int),
            )
            for source_record in manifest.get("mods", []):
                if not isinstance(source_record, dict):
                    continue
                identifiers = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
                nexus_mod_id = str(identifiers.get("nexusModId") or "").strip()
                fetched_page = fetched_pages.get(nexus_mod_id)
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
    exported_enabled = len(profile_mods)
    logger.info(
        "MO2 active-only source filter: exported_enabled_members=%d disabled_members_excluded=%d installed_but_unlisted_excluded=%d",
        len(manifest["mods"]), excluded_disabled_profile_members,
        max(0, source_mod_count - len(manifest["mods"]) - excluded_disabled_profile_members),
    )
    if len(preserved_profile_ids) == 1:
        preserved_profile_id = next(iter(preserved_profile_ids))
    elif len(preserved_profile_ids) > 1:
        preserved_profile_id = None
        logger.warning(
            "Vortex source profile IDs differ between MO2 mod metadata files; "
            "omitting the profile-wide ID and preserving each ID on its original mod (%d distinct IDs)",
            len(preserved_profile_ids),
        )

    profile_extensions: dict[str, Any] = {}
    if preserved_profile_rules is not None or preserved_profile_features is not None or preserved_profile_ids:
        profile_extensions["vortex"] = {
            "rules": preserved_profile_rules or [],
            "features": preserved_profile_features or {},
            "profileId": preserved_profile_id,
            "preservedFromPreviousManager": True,
        }
    manifest["profiles"] = [{"id": f"mo2-profile-{_slug(profile_name)}", "name": profile_name,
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
                # Compatibility with Bridge snapshots created before schema 2.
                pane_order = len(priority_snapshot.get("entries", [])) - 1 - source_order
            mo2_ext["prioritySnapshotId"] = snapshot_id
            mo2_ext["sourceOrderIndex"] = source_order
            mo2_ext["paneOrderIndex"] = pane_order
            mo2_ext["priorityFromProfile"] = pane_order
            profile_entry["priority"] = pane_order
            attached += 1
        logger.info("Attached MO2 profile priority snapshot to active Vortex target records: snapshot=%s attached=%d active_profile_members=%d", snapshot_id[:12], attached, len(profile_mods))
    manifest["profiles"][0].setdefault("extensions", {})["transferBridge"] = {
        "profileData": profile_data_meta,
        "sourceProfileActiveOnly": True,
    }
    manifest = apply_manifest_selection(
        manifest, chosen_selection, logger,
        preserve_matching_identity=preserve_matching_identity,
    )
    # Persist the exact UI selection so downstream manager-specific writers
    # can distinguish an intentionally omitted LOOT payload from a missing one.
    manifest.setdefault("extensions", {})["transferSelection"] = dict(chosen_selection)
    manifest["extensions"].setdefault("desktopGui", {})["activeOnly"] = True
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
    effective_loot = loot_userlist if loot_userlist else (
        detect_loot_userlist(game_domain, game_domain) if chosen_selection.get("loot_userlist", True) else None
    )
    if chosen_selection.get("loot_userlist", True) and effective_loot:
        if effective_loot.is_symlink() or not effective_loot.is_file():
            raise FileNotFoundError(f"Selected LOOT userlist is missing or unsafe; export aborted: {effective_loot}")
        try:
            extra_files["loot/userlist.yaml"] = effective_loot.read_bytes()
        except OSError as exc:
            raise OSError(f"Could not read selected LOOT userlist; export aborted: {effective_loot}: {exc}") from exc
        manifest["extensions"]["loot"] = {"userlistMember": "loot/userlist.yaml",
            "sha256": hashlib.sha256(extra_files["loot/userlist.yaml"]).hexdigest(),
            "sourcePathName": "userlist.yaml",
            # A MO2/standalone LOOT userlist is not a MO2 profile file, but when
            # imported into Vortex we keep it isolated to the newly created profile.
            "sourceScope": "game", "preferredVortexScope": "profile"}
        logger.info("Included LOOT user rules/groups: %s (%d bytes)", effective_loot, len(extra_files["loot/userlist.yaml"]))
    elif chosen_selection.get("loot_userlist", True):
        logger.warning("LOOT rules are selected, but no unambiguous userlist.yaml was detected; choose it manually in the transfer workflow")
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
    result["activeOnlyStats"] = {
        "sourceInstalledModRecords": scan_total,
        "exportedActive": result["activeModCount"],
        "exportedDisabled": 0,
        "exportedProfileMembers": result["profileMemberCount"],
        "excludedDisabled": excluded_disabled_profile_members,
        "excludedDisabledOrUnlisted": max(0, scan_total - len(profile_mods)),
        "profileMembershipOmitted": not chosen_selection.get("profile_membership", True),
    }
    return result


def _read_manifest_and_members(bundle: Path, logger: logging.Logger) -> tuple[dict[str, Any], dict[str, bytes]]:
    inspect_bundle(bundle, logger=logger)  # includes full SHA-256 and path validation
    return read_bundle_contents(bundle)


def _validated_loot_member(manifest: dict[str, Any], members: dict[str, bytes]) -> str | None:
    """Return the declared LOOT payload only when the member and its SHA-256 agree."""
    extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    loot = extensions.get("loot") if isinstance(extensions.get("loot"), dict) else {}
    member = loot.get("userlistMember")
    if member is None:
        return None
    if (not isinstance(member, str) or not member or "\\" in member
            or member.startswith("/") or ":" in member.split("/", 1)[0]
            or any(part in {"", ".", ".."} for part in member.split("/"))):
        raise ValueError(f"Bundle declares an unsafe LOOT member path: {member!r}")
    if member not in members:
        raise ValueError(f"Bundle manifest references a missing selected LOOT file: {member}")
    expected = loot.get("sha256")
    if expected:
        actual = hashlib.sha256(members[member]).hexdigest()
        if not isinstance(expected, str) or actual.casefold() != expected.casefold():
            raise ValueError(f"LOOT userlist SHA-256 verification failed: {member}")
    return member


def _patch_ini_sections(original: str, updates: dict[str, dict[str, str]]) -> str:
    """Patch/append INI keys while preserving unrelated lines and sections."""
    lines = original.splitlines()
    if original and not original.endswith(("\n", "\r")):
        lines.append("")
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
        for i in range(start + 1, end):
            line = lines[i]
            if not line.strip() or line.lstrip().startswith((";", "#")) or "=" not in line:
                continue
            key = line.split("=", 1)[0].strip().casefold()
            if key in {k.casefold() for k in pending}:
                actual = next(k for k in pending if k.casefold() == key)
                lines[i] = f"{actual}={pending.pop(actual)}"
        additions = [f"{key}={value}" for key, value in pending.items()]
        if additions:
            lines[end:end] = additions
            # Further sections' indices shift, but we locate each section afresh in next iteration.
    return "\n".join(lines).rstrip() + "\n"


_MO2_MATCH_FILTERS = {"name", "version", "archive_filename", "nexus_mod_id", "file_id", "vortex_mod_id"}


def normalize_mo2_matching_rows(value: Any) -> list[list[str]]:
    """Compatibility wrapper around the shared Mod Matching row normalizer."""
    return normalize_matching_rows(value)


def _find_mo2_target_by_matching_rows(
    record: dict[str, Any],
    target_index: list[tuple[Path, configparser.ConfigParser]],
    matching_rows: list[list[str]],
    *,
    logger: logging.Logger | None = None,
    missing_is_expected: bool = False,
    matching_context: ModMatchingContext | None = None,
    include_diagnostics: bool = True,
    game_id: Any = None,
) -> tuple[Path | None, str]:
    """Use the shared transfer-scoped Mod Matching catalog for MO2 targets."""
    rows = normalize_mo2_matching_rows(matching_rows)
    context = matching_context
    if context is None:
        # Compatibility path for any older integration calling this helper
        # directly. The regular transfer constructs the catalog once upstream.
        context = ModMatchingContext(rows, logger, game_id=game_id)
        for folder, ini in target_index:
            general = ini["General"] if ini.has_section("General") else None
            custom = _metadata_section(ini)
            context.add_target(
                folder.name, (folder, ini), name_aliases=[folder.name],
                version=_get(general, "version") or _get(custom, "version"),
                archive_file_name=(_get(general, "installationfile", "archive", "archivefile", "filename")
                                   or _get(custom, "archivename", "installationfile", "filename")),
                nexus_mod_id=(_get(general, "modid", "nexusmodid")
                              if _get(general, "modid", "nexusmodid") is not None
                              else _get(custom, "nexusmodid", "modid")),
                file_id=_get(custom, "nexusfileid", "fileid") or _get(general, "fileid"),
                vortex_mod_id=_get(custom, "vortexmodkey"),
                field_sources={
                    "name": "MO2 mod folder name",
                    "version": "MO2 [General].version or [Bridge Metadata].version",
                    "archive_filename": "MO2 [General].installationFile/archive or [Bridge Metadata].archiveName",
                    "nexus_mod_id": "MO2 [General].modid or [Bridge Metadata].nexusModId",
                    "file_id": "MO2 [Bridge Metadata].nexusFileId or [General].fileid",
                    "vortex_mod_id": "MO2 [Bridge Metadata].vortexModKey",
                },
            )

    # Keep Vortex -> MO2 identical to the strict MO2 -> Vortex preflight:
    # evaluate every configured OR row, use AND within each row, and do not
    # let a global game+file identity shortcut select an existing MO2 folder
    # outside the user's configured Mod Matching table.
    candidates = context.find_candidates_across_rows(
        record, logger=logger, target_label="MO2",
        allow_automatic_identity=False,
    )
    if len(candidates) == 1:
        folder, _ini = candidates[0][1]
        row_number = context.last_match_row or 1
        filters = "+".join(context.last_match_filters or rows[row_number - 1])
        matched_rows = [
            int(item.get("row")) for item in context.last_row_diagnostics
            if isinstance(item, dict) and folder.name in {
                str(value) for value in (item.get("candidateKeys") or [])
            }
        ]
        return folder, f"matching_rows_{','.join(map(str, matched_rows or [row_number]))}_{filters}"
    if context.last_ambiguous:
        return None, "ambiguous_matching_rows_all_alternatives"

    if logger:
        archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
        logger.info(
            "Mod Matching produced no unique MO2 candidate across all configured OR rows: source=%r rows=%s expected_version=%r expected_archive=%r ambiguous=%s",
            record.get("name"), rows, record.get("version") or None,
            archive.get("fileName") or None, context.last_ambiguous,
        )
    return None, "no_match_after_matching_rows"


def _find_mo2_target(
    record: dict[str, Any],
    target_index: list[tuple[Path, configparser.ConfigParser]],
    logger: logging.Logger | None = None,
    missing_is_expected: bool = False,
    matching_rows: list[list[str]] | None = None,
    matching_context: ModMatchingContext | None = None,
    include_diagnostics: bool = True,
    game_id: Any = None,
) -> tuple[Path | None, str]:
    """Compatibility wrapper; candidate selection always uses ModMatchingContext."""
    return _find_mo2_target_by_matching_rows(
        record, target_index, matching_rows or [["name", "version"], ["archive_filename"]],
        logger=logger, missing_is_expected=missing_is_expected,
        matching_context=matching_context, include_diagnostics=include_diagnostics,
        game_id=game_id,
    )


def _unique_backup_path(path: Path) -> Path:
    """Return a collision-resistant backup path without overwriting an older backup."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    candidate = path.with_name(f"{path.name}.backup-{stamp}-{uuid.uuid4().hex[:8]}")
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.backup-{stamp}-{uuid.uuid4().hex[:8]}")
    return candidate


def apply_to_mo2(bundle: Path, mods_dir: Path, loot_target: Path | None,
                 replace_loot_userlist: bool, overwrite_existing_metadata: bool,
                 apply_changes: bool, logger: logging.Logger,
                 only_mod_refs: set[str] | None = None,
                 matching_rows: list[list[str]] | None = None,
                 defer_loot_handling: bool = False,
                 bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None = None,
                 precomputed_target_by_mod_ref: dict[str, Path | str | None] | None = None) -> dict[str, Any]:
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
    # Validate all selected sidecar data before touching any mod metadata.
    loot_member = _validated_loot_member(manifest, members)
    source_profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    source_profile = source_profiles[0] if source_profiles and isinstance(source_profiles[0], dict) else {}
    source_profile_extensions = source_profile.get("extensions") if isinstance(source_profile.get("extensions"), dict) else {}
    source_profile_vortex = source_profile_extensions.get("vortex") if isinstance(source_profile_extensions.get("vortex"), dict) else {}
    source_profile_rules = source_profile_vortex.get("rules") if isinstance(source_profile_vortex.get("rules"), list) else []
    source_profile_features = source_profile_vortex.get("features") if isinstance(source_profile_vortex.get("features"), dict) else {}
    source_vortex_profile_id = source_profile_vortex.get("profileId")
    category_store = Mo2CategoryStore.open(mods_dir.parent, mods_dir, logger)
    selected_refs_for_categories = only_mod_refs
    category_ids_by_ref: dict[str, int] = {}
    desktop_extensions = manifest.get("extensions", {}) if isinstance(manifest.get("extensions"), dict) else {}
    desktop_gui = desktop_extensions.get("desktopGui", {}) if isinstance(desktop_extensions.get("desktopGui"), dict) else {}
    saved_selection = desktop_gui.get("selection", {}) if isinstance(desktop_gui.get("selection"), dict) else {}
    transfer_selection = desktop_extensions.get("transferSelection", {}) if isinstance(desktop_extensions.get("transferSelection"), dict) else {}
    from .selection import normalize_selection
    effective_selection = normalize_selection(transfer_selection if transfer_selection else saved_selection)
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
            if not category_items or not isinstance(category_items[0], dict):
                continue
            category_info = category_items[0]
            category_path = category_info.get("path")
            if not category_path and category_info.get("name"):
                category_path = [category_info]
            mapped_id = category_store.ensure_path(category_path, logger)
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
            matching_context.add_target(
                folder.name, (folder, ini), name_aliases=name_aliases,
                version=_get(general, "version") or _get(custom, "version"),
                archive_file_name=(_get(general, "installationfile", "archive", "archivefile", "filename")
                                   or _get(custom, "archivename", "installationfile", "filename")),
                nexus_mod_id=(_get(general, "modid", "nexusmodid")
                              if _get(general, "modid", "nexusmodid") is not None
                              else _get(custom, "nexusmodid", "modid")),
                file_id=_get(custom, "nexusfileid", "fileid") or _get(general, "fileid"),
                vortex_mod_id=_get(custom, "vortexmodkey"),
                field_sources={
                    "name": "MO2 mod folder name",
                    "version": "MO2 [General].version or [Bridge Metadata].version",
                    "archive_filename": "MO2 [General].installationFile/archive or [Bridge Metadata].archiveName",
                    "nexus_mod_id": "MO2 [General].modid or [Bridge Metadata].nexusModId",
                    "file_id": "MO2 [Bridge Metadata].nexusFileId or [General].fileid",
                    "vortex_mod_id": "MO2 [Bridge Metadata].vortexModKey",
                },
            )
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
    effective_matching_rows = normalize_mo2_matching_rows(matching_rows)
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
            target, strategy = _find_mo2_target(
                record, target_index, logger=logger,
                matching_rows=matching_rows, matching_context=matching_context,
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
        vortex_provenance = vortex_extension.get("provenance") if isinstance(vortex_extension.get("provenance"), dict) else {}
        vortex_mod_attributes = vortex_extension.get("modAttributes") if isinstance(vortex_extension.get("modAttributes"), dict) else {}
        source_logical_mod_name = (vortex_mod_attributes.get("customFileName")
                                   or vortex_mod_attributes.get("modName")
                                   or record.get("name") or "")
        identifier_other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
        dependencies_selected = effective_selection["dependencies"]
        dependencies_known = dependencies_selected and bool(vortex_extension.get("dependenciesKnown", True))
        fomod_record = record.get("fomod") if isinstance(record.get("fomod"), dict) else None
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
            "vortexModKey": (str(vortex_extension.get("vortexModKey")
                                  or vortex_provenance.get("vortexModKey")
                                  or identifier_other.get("vortexModKey") or "")
                             if effective_selection["identifiers"] else ""),
            "vortexArchiveId": str(vortex_extension.get("archiveId") or "") if effective_selection["archive"] else "",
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
            # A per-mod preserved source profile ID is more precise than the
            # optional profile-wide value when a MO2 profile combines mods
            # originating from multiple Vortex profiles.
            "vortexProfileId": str(
                vortex_provenance.get("sourceProfileId") or source_vortex_profile_id or ""
            ),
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
            chosen_custom = {k: v for k, v in custom_values.items() if v and
                             (not _get(current_custom, k) or overwrite_existing_metadata)}
            if version_metadata_selected and custom_values.get("version"):
                chosen_custom["version"] = custom_values["version"]
            updates["General"] = chosen_general
            updates["Bridge Metadata"] = chosen_custom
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
            patched = _patch_ini_sections(existing_text, updates)
            temp_path = ini_path.with_name(f"{ini_path.name}.tmp")
            temp_path.write_text(patched, encoding="utf-8")
            os.replace(temp_path, ini_path)
            changed += 1
            logger.info("Applied metadata to MO2 mod '%s' via %s; backup=%s", target.name, strategy, backup)
        else:
            logger.info("DRY RUN: would update MO2 mod '%s' via %s", target.name, strategy)
        planned.append({"source": record.get("name"), "target": str(target), "status": "planned" if not apply_changes else "updated",
                        "matchStrategy": strategy})

    loot_status = "not_in_bundle"
    if loot_member:
        if defer_loot_handling:
            loot_status = "deferred_to_profile_import"
            logger.info(
                "LOOT handling deferred to the profile-level importer; "
                "automatic target resolution will run after metadata application."
            )
        elif loot_target is None:
            loot_status = "available_requires_target_path"
            logger.warning("Bundle contains LOOT userlist.yaml but no --loot-target was provided")
        elif loot_target.exists() and not replace_loot_userlist:
            loot_status = "skipped_existing_target"
            logger.warning("LOOT target exists; refusing to overwrite without --replace-loot-userlist: %s", loot_target)
        elif apply_changes:
            loot_target.parent.mkdir(parents=True, exist_ok=True)
            backup = None
            if loot_target.exists():
                backup = _unique_backup_path(loot_target)
                shutil.copy2(loot_target, backup)
            temp_path = loot_target.with_suffix(loot_target.suffix + ".tmp")
            temp_path.write_bytes(members[loot_member])
            os.replace(temp_path, loot_target)
            loot_status = "imported"
            logger.info("Imported LOOT userlist to %s; backup=%s", loot_target, backup)
        else:
            loot_status = "planned"
            logger.info("DRY RUN: would import LOOT userlist to %s", loot_target)
    return {"sourceManager": manifest.get("source", {}).get("manager"), "modsInBundle": len(manifest.get("mods", [])),
            "matchedOrPlanned": sum(1 for item in planned if item.get("target")),
            "updated": changed, "lootUserlist": loot_status,
            "categories": {"created": category_store.created_count, "reused": category_store.reused_count,
                           "targetDataDirectory": str(category_store.data_dir), "saved": bool(apply_changes and category_store.created_count)},
            "items": planned}


def extract_loot_userlist(bundle: Path, target: Path, replace_existing: bool,
                          apply_changes: bool, logger: logging.Logger) -> dict[str, Any]:
    """Preview or extract the original LOOT userlist from a verified bundle."""
    manifest, members = _read_manifest_and_members(bundle, logger)
    loot_member = _validated_loot_member(manifest, members)
    if not loot_member:
        logger.warning("No LOOT userlist is present in bundle: %s", bundle)
        return {"status": "not_in_bundle", "target": str(target), "written": False}
    if target.exists() and not replace_existing:
        logger.warning("Refusing to overwrite existing LOOT userlist without explicit flag: %s", target)
        return {"status": "target_exists", "target": str(target), "written": False}
    if not apply_changes:
        logger.info("DRY RUN: would extract LOOT userlist to %s (%d bytes)", target, len(members[loot_member]))
        return {"status": "planned", "target": str(target), "bytes": len(members[loot_member]), "written": False}

    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if target.exists():
        backup = _unique_backup_path(target)
        shutil.copy2(target, backup)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_bytes(members[loot_member])
    os.replace(temporary, target)
    logger.info("Extracted LOOT userlist to %s; backup=%s", target, backup)
    return {"status": "written", "target": str(target), "bytes": len(members[loot_member]),
            "written": True, "backup": str(backup) if backup else None}
