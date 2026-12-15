"""Resolve Vortex/Nexus/plugin requirements against the selected active profile.

Only requirements with one unambiguous active source-profile target that is also
transferred to MO2 become sorting edges. Original source records are never
modified; this module returns a separate diagnostic/edge representation.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any
import logging
import re

from .game_identity import normalize_game_domain, vortex_id_for_domain


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip()


def _id(value: Any) -> str:
    text = _text(value)
    return text if text.isdigit() and int(text) > 0 else ""


def _notes_require_manual_review(value: Any) -> bool:
    """Detect clear optional/conditional wording that cannot become a hard rule.

    This is intentionally a small, conservative phrase set. Free-text notes are
    not parsed into dependencies; clear conditional wording only suppresses an
    unconditional ``requires`` edge and is retained in the reconciliation log.
    """
    text = _text(value).casefold()
    if not text:
        return False
    patterns = (
        r"\boptional(?:ly)?\b",
        r"\brecommended\b",
        r"\bonly\s+(?:required|needed|necessary)\s+(?:if|when)\b",
        r"\b(?:if|when)\s+(?:you\s+)?(?:use|using|install|installed|run|running)\b",
        r"\b(?:alternative\s+to|instead\s+of)\b",
        r"\beither\b.{0,100}\bor\b",
        r"\bfor\s+(?:the\s+)?(?:patch|plugin|addon|add[- ]on)\s+only\b",
    )
    return any(re.search(pattern, text) for pattern in patterns)


def _game_key(value: Any) -> str:
    text = _text(value).casefold()
    if not text:
        return ""
    try:
        # Preserve variant-specific Vortex IDs (e.g. skyrimse vs skyrimvr).
        return vortex_id_for_domain(text).casefold()
    except ValueError:
        return text


def _record_game_id(record: dict[str, Any]) -> str:
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    return _text(
        provenance.get("gameId") or other.get("gameId") or identifiers.get("gameId")
        or record.get("gameId")
    )


def record_belongs_to_selected_game(record: dict[str, Any], selected_game_id: str) -> bool:
    """Return whether a source record belongs to the selected Vortex game.

    A missing game ID inherits the scope of the selected active-only profile;
    an explicit different game variant is never accepted.
    """
    if not selected_game_id:
        return True
    actual = _record_game_id(record)
    # Manifest records in this export are already sourced from the selected
    # Vortex game's mod map. Missing provenance therefore inherits that scope;
    # an explicit, conflicting game ID is rejected.
    return not actual or _game_key(actual) == _game_key(selected_game_id)


def _record_nexus_mod_id(record: dict[str, Any]) -> str:
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    return _id(identifiers.get("nexusModId") or attrs.get("modId"))


def _record_nexus_file_id(record: dict[str, Any]) -> str:
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    return _id(identifiers.get("nexusFileId") or attrs.get("fileId"))


def _record_vortex_mod_keys(record: dict[str, Any], record_ref: str) -> set[str]:
    """Return exact Vortex storage/provenance aliases preserved with a source record."""
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    values = (
        record_ref, vortex.get("vortexModKey"), provenance.get("vortexModKey"),
        other.get("vortexModKey"), identifiers.get("vortexModKey"),
        record.get("vortexModKey"),
    )
    return {str(value).strip() for value in values if value is not None and str(value).strip()}


def _identity_name_key(value: Any) -> str:
    """Normalize a Nexus/Vortex identity name without fuzzy matching."""
    text = _text(value).replace("\\", "/").rsplit("/", 1)[-1].casefold().strip()
    text = re.sub(r"\.(?:7z|zip|rar|gz|bz2|xz|tar)$", "", text)
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _record_nexus_mod_uid(record: dict[str, Any]) -> str:
    """Return the global Nexus mod UID supplied by Nexus ModFile.modUid."""
    page = _page_requirements(record)
    value = _text(page.get("modUid"))
    if value:
        return value
    file_id = _record_nexus_file_id(record)
    files = page.get("nexusModFiles") if isinstance(page.get("nexusModFiles"), list) else []
    matching = [
        _text(item.get("modUid")) for item in files
        if isinstance(item, dict) and _id(item.get("fileId")) == file_id
        and _text(item.get("modUid"))
    ]
    unique = set(matching)
    return next(iter(unique)) if len(unique) == 1 else ""


def _record_nexus_identity_names(record: dict[str, Any]) -> set[str]:
    """Return exact page/file names actually supplied by Nexus metadata."""
    page = _page_requirements(record)
    mod = page.get("mod") if isinstance(page.get("mod"), dict) else {}
    names: set[str] = set()
    for value in (mod.get("name"), page.get("name")):
        key = _identity_name_key(value)
        if key:
            names.add(key)
    # Vortex's active-profile record name is also retained as a name fallback.
    # Keep this exact after normalization; do not use fuzzy token overlap.
    for value in (record.get("name"),):
        key = _identity_name_key(value)
        if key:
            names.add(key)
    archive = record.get("archive")
    if isinstance(archive, dict):
        archive_name = archive.get("fileName") or archive.get("filename") or archive.get("name")
    else:
        archive_name = archive
    archive_key = _identity_name_key(archive_name)
    if archive_key:
        names.add(archive_key)
    file_id = _record_nexus_file_id(record)
    files = page.get("nexusModFiles") if isinstance(page.get("nexusModFiles"), list) else []
    for item in files:
        if not isinstance(item, dict):
            continue
        # File names are candidate-specific; only attach the file name that
        # corresponds to this Vortex record's exact Nexus file ID.
        if file_id and _id(item.get("fileId")) == file_id:
            key = _identity_name_key(item.get("name"))
            if key:
                names.add(key)
    return names


def _record_nexus_file_category(record: dict[str, Any]) -> str:
    """Return the Nexus category for this record's exact downloaded file."""
    file_id = _record_nexus_file_id(record)
    if not file_id:
        return ""
    page = _page_requirements(record)
    files = page.get("nexusModFiles") if isinstance(page.get("nexusModFiles"), list) else []
    categories = {
        _text(item.get("category")).upper()
        for item in files
        if isinstance(item, dict) and _id(item.get("fileId")) == file_id
        and _text(item.get("category"))
    }
    return next(iter(categories)) if len(categories) == 1 else ""


def _vortex_rule_payload(rule: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(rule, dict):
        return "", {}
    payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
    kind = _text(payload.get("type") or rule.get("type")).casefold()
    reference = payload.get("reference") if isinstance(payload.get("reference"), dict) else {}
    return kind, reference


def _record_vortex_mod_rules(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Read native Vortex rules from the manifest's actual extension location.

    Current transfer manifests store them under ``extensions.vortex.modRules``.
    The top-level spelling remains accepted for older/internal test records.
    """
    top_level = record.get("modRules")
    if isinstance(top_level, list) and top_level:
        return [item for item in top_level if isinstance(item, dict)]
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    nested = vortex.get("modRules")
    if isinstance(nested, list):
        return [item for item in nested if isinstance(item, dict)]
    return [item for item in top_level if isinstance(item, dict)] if isinstance(top_level, list) else []


def _active_vortex_order_rule_matches(
    rule: Any, candidate_ref: str, candidate: dict[str, Any],
) -> tuple[bool, str]:
    """Match an order-rule pointer only to the exact currently active candidate.

    Deliberately do not match by Nexus mod ID or parent modUid: those identify a
    page, not a particular current download. Old idHints, logical names, hashes
    and archive pointers therefore remain filtered unless they exactly identify
    the active candidate record.
    """
    _kind, reference = _vortex_rule_payload(rule)
    if not reference:
        return False, "missing_reference"
    vortex_key = _text(candidate_ref)
    ref_id = _text(reference.get("id") or reference.get("modId") or reference.get("mod_id"))

    attrs = candidate.get("vortexAttributes") if isinstance(candidate.get("vortexAttributes"), dict) else {}
    extensions = candidate.get("extensions") if isinstance(candidate.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    identifiers = candidate.get("identifiers") if isinstance(candidate.get("identifiers"), dict) else {}
    other_identifiers = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    mod_attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    active_vortex_ids = {
        str(value).strip() for value in (
            vortex_key, candidate.get("vortexModKey"), candidate.get("id"),
            vortex.get("vortexModKey"), provenance.get("vortexModKey"),
            identifiers.get("vortexModKey"), other_identifiers.get("vortexModKey"),
        ) if value not in (None, "")
    }
    if ref_id and ref_id in active_vortex_ids:
        return True, "exact_active_vortex_id"
    download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
    download_meta = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    download_meta = download_meta.get("meta") if isinstance(download_meta.get("meta"), dict) else {}

    def values(*items: Any) -> set[str]:
        return {str(item).strip().casefold() for item in items if item not in (None, "")}

    id_hint = _text(reference.get("idHint"))
    candidate_hints = values(
        candidate.get("vortexModKey"), candidate.get("id"), vortex.get("vortexModKey"),
        provenance.get("vortexModKey"), identifiers.get("vortexModKey"),
        other_identifiers.get("vortexModKey"), candidate.get("archiveName"),
        candidate.get("archive"), attrs.get("idHint"), attrs.get("logicalFileName"),
        mod_attrs.get("idHint"), mod_attrs.get("logicalFileName"),
        download_meta.get("idHint"), download_meta.get("logicalFileName"),
    )
    if id_hint and id_hint.casefold() in candidate_hints:
        return True, "exact_active_id_hint"

    logical = _text(reference.get("logicalFileName"))
    archive = candidate.get("archive") if isinstance(candidate.get("archive"), dict) else {}
    candidate_names = values(
        candidate.get("name"), candidate.get("archiveName"), candidate.get("archive"),
        archive.get("fileName"), archive.get("filename"), archive.get("name"),
        attrs.get("logicalFileName"), mod_attrs.get("logicalFileName"),
        download_meta.get("logicalFileName"),
    )
    if logical and logical.casefold() in candidate_names:
        return True, "exact_active_logical_file_name"

    md5 = _text(reference.get("fileMD5") or reference.get("fileMd5")).casefold()
    candidate_md5 = values(
        attrs.get("fileMD5"), mod_attrs.get("fileMD5"),
        download.get("fileMD5"), download_meta.get("fileMD5"),
    )
    if md5 and md5 in candidate_md5:
        return True, "exact_active_file_md5"

    file_id = _id(reference.get("fileId") or reference.get("nexusFileId"))
    if file_id and file_id == _record_nexus_file_id(candidate):
        return True, "exact_active_nexus_file_id"
    return False, "stale_or_non_active_reference"


def _vortex_order_rule_evidence(
    owner_ref: str, owner_record: dict[str, Any], records: dict[str, dict[str, Any]],
    mapped: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return exact active before/after corroboration and filtered diagnostics."""
    evidence: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []

    def inspect(source_ref: str, source_record: dict[str, Any], wanted: set[str], direction: str) -> None:
        rules = _record_vortex_mod_rules(source_record)
        for raw in rules:
            kind, _reference = _vortex_rule_payload(raw)
            if kind not in {"before", "after"}:
                continue
            matched: list[tuple[str, str]] = []
            for candidate_ref in sorted(wanted):
                candidate = records.get(candidate_ref)
                if not candidate:
                    continue
                ok, reason = _active_vortex_order_rule_matches(raw, candidate_ref, candidate)
                if ok:
                    matched.append((candidate_ref, reason))
            if matched:
                for target_ref, reason in matched:
                    evidence.append({
                        "source": "vortex_order_rule",
                        "requiringModRef": owner_ref,
                        "requiredModRef": target_ref,
                        "identity": f"{direction}:{kind}:{reason}",
                    })
                diagnostics.append({
                    "source": "vortex_order_rule", "status": "resolved",
                    "reason": f"{direction}_{kind}_exact_active_match",
                    "identity": ";".join(reason for _ref, reason in matched),
                    "candidateModRefs": [ref for ref, _reason in matched],
                })
            else:
                # A stale pointer or a reference to a mod outside the current
                # active transfer set is intentionally not corroborating evidence.
                diagnostics.append({
                    "source": "vortex_order_rule", "status": "ignored",
                    "reason": "stale_or_not_current_active_candidate",
                    "identity": f"{direction}:{kind}", "candidateModRefs": [],
                })

    # Owner's before/after pointers can identify a target candidate directly.
    inspect(owner_ref, owner_record, mapped - {owner_ref}, "owner_rule")
    # Reciprocal candidate rules may point back to the same owner. A candidate
    # after/before owner reference corroborates only that candidate, and only
    # when its pointer exactly identifies the active owner record.
    owner_record_for_match = records.get(owner_ref, {})
    for candidate_ref in sorted(mapped - {owner_ref}):
        candidate = records.get(candidate_ref)
        if not candidate:
            continue
        rules = _record_vortex_mod_rules(candidate)
        for raw in rules:
            kind, _reference = _vortex_rule_payload(raw)
            if kind not in {"before", "after"}:
                continue
            ok, reason = _active_vortex_order_rule_matches(raw, owner_ref, owner_record_for_match)
            if ok:
                evidence.append({
                    "source": "vortex_order_rule",
                    "requiringModRef": owner_ref,
                    "requiredModRef": candidate_ref,
                    "identity": f"candidate_rule:{kind}:{reason}",
                })
                diagnostics.append({
                    "source": "vortex_order_rule", "status": "resolved",
                    "reason": f"candidate_rule_{kind}_exact_active_owner_match",
                    "identity": reason, "candidateModRefs": [candidate_ref],
                })
            else:
                diagnostics.append({
                    "source": "vortex_order_rule", "status": "ignored",
                    "reason": "stale_or_not_current_active_owner_reference",
                    "identity": f"candidate_rule:{kind}", "candidateModRefs": [],
                })
    # Keep only evidence that actually targets one of the ambiguity's active
    # candidate refs; the caller performs that final intersection.
    return evidence, diagnostics


def _record_nexus_file_metadata(record: dict[str, Any]) -> dict[str, str]:
    """Return candidate-specific Nexus file metadata for diagnostics.

    The file ``uid`` is intentionally kept distinct from the parent ``modUid``.
    It is not currently used as an automatic resolver key because requirement
    payloads do not consistently carry it, but showing it in the trace makes
    missing or mismatched file identity data visible.
    """
    file_id = _record_nexus_file_id(record)
    page = _page_requirements(record)
    files = page.get("nexusModFiles") if isinstance(page.get("nexusModFiles"), list) else []
    matches = [
        item for item in files
        if isinstance(item, dict) and file_id and _id(item.get("fileId")) == file_id
    ]
    # A file ID should identify one entry. If the sidecar is malformed and
    # duplicates it, do not silently pick one for the diagnostic either.
    file_item = matches[0] if len(matches) == 1 else {}
    page_mod = page.get("mod") if isinstance(page.get("mod"), dict) else {}
    archive_value = record.get("archive")
    if isinstance(archive_value, dict):
        archive = _text(
            archive_value.get("fileName") or archive_value.get("filename")
            or archive_value.get("name")
        )
    else:
        archive = _text(archive_value)
    identifiers = record.get("identifiers")
    identifiers = identifiers if isinstance(identifiers, dict) else {}
    identifier_other = identifiers.get("other")
    identifier_other = identifier_other if isinstance(identifier_other, dict) else {}
    primary_status = _text(page.get("primaryFileLookupStatus")) or "not_requested"
    primary_ids = page.get("primaryFileIds") if isinstance(page.get("primaryFileIds"), list) else []
    primary_ids = sorted({_id(value) for value in primary_ids if _id(value)}, key=int)
    primary = "unknown" if primary_status != "fetched" else (
        "yes" if file_id and file_id in primary_ids else "no"
    )
    return {
        "fileId": file_id,
        "fileUid": _text(file_item.get("uid")),
        "modUid": _record_nexus_mod_uid(record),
        "modName": _text(page_mod.get("name") or page.get("name")),
        "fileName": _text(file_item.get("name")),
        "category": _text(file_item.get("category")).upper(),
        "categoryId": _text(file_item.get("categoryId")),
        "version": _text(file_item.get("version")),
        "primary": primary,
        "archive": archive,
        "vortexKey": _text(identifier_other.get("vortexModKey") or record.get("id")),
        "gameId": _text(page.get("gameId") or _record_game_id(record)),
    }


def _record_nexus_file_version_id(record: dict[str, Any], selected_game_id: str) -> str:
    """Return the verified Nexus REST file-version ID for this active file.

    `nexusFileId` is the game-scoped Vortex/Nexus file-version identity. The
    REST materialized dependency row's `version_id` is a different ID space;
    this sidecar bridges them. Never use a stale or unverified sidecar.
    """
    requirements = record.get("nexusFileRequirements")
    if not isinstance(requirements, dict) or _text(requirements.get("status")) != "fetched":
        return ""
    active_file_id = _record_nexus_file_id(record)
    sidecar_file_id = _id(requirements.get("nexusFileId"))
    if not active_file_id or active_file_id != sidecar_file_id:
        return ""
    try:
        sidecar_domain = normalize_game_domain(_text(requirements.get("gameDomain")))
        selected_domain = normalize_game_domain(selected_game_id)
    except Exception:
        return ""
    if not sidecar_domain or not selected_domain or sidecar_domain != selected_domain:
        return ""
    version_id = _id(requirements.get("fileVersionId"))
    if not version_id:
        file_version = requirements.get("fileVersion")
        if isinstance(file_version, dict):
            version_id = _id(file_version.get("id") or file_version.get("file_version_id"))
    return version_id


def _page_requirements(record: dict[str, Any]) -> dict[str, Any]:
    value = record.get("nexusModPageRequirements")
    return value if isinstance(value, dict) else {}


def _append_unique(index: dict[str, set[str]], key: str, ref: str) -> None:
    if key:
        index[key].add(ref)


def _base_game_masters(game_id: str) -> set[str]:
    game = _game_key(game_id)
    known: dict[str, set[str]] = {
        "skyrimse": {"skyrim.esm", "update.esm", "dawnguard.esm", "hearthfires.esm", "dragonborn.esm", "skyrimvr.esm", "_resourcepack.esl"},
        "skyrimvr": {"skyrim.esm", "update.esm", "dawnguard.esm", "hearthfires.esm", "dragonborn.esm", "skyrimvr.esm", "_resourcepack.esl"},
        "skyrim": {"skyrim.esm", "update.esm", "dawnguard.esm", "hearthfires.esm", "dragonborn.esm"},
        "fallout4": {"fallout4.esm", "dlcrobot.esm", "dlcworkshop01.esm", "dlcworkshop02.esm", "dlcworkshop03.esm", "dlccoast.esm", "dlcnukaworld.esm"},
        "fallout4vr": {"fallout4.esm", "dlcrobot.esm", "dlcworkshop01.esm", "dlcworkshop02.esm", "dlcworkshop03.esm", "dlccoast.esm", "dlcnukaworld.esm"},
        "falloutnv": {"falloutnv.esm", "deadmoney.esm", "honesthearts.esm", "oldworldblues.esm", "lonesomeroad.esm", "gunrunnersarsenal.esm"},
        "fallout3": {"fallout3.esm", "anchorage.esm", "thepitt.esm", "brokensteel.esm", "pointlookout.esm", "zeta.esm"},
        "oblivion": {"oblivion.esm"},
        "morrowind": {"morrowind.esm", "tribunal.esm", "bloodmoon.esm"},
    }
    return known.get(game, set())


def _candidate_ids(record: Any) -> tuple[str, str]:
    """Extract (Nexus mod ID, exact Nexus file-version ID) from a row.

    `mod_file_id` identifies a file/download group and is deliberately not
    used as an installed-version identity. Materialized REST rows expose the
    concrete version as `version_id`.
    """
    if not isinstance(record, dict):
        return "", ""
    mod_id = _id(record.get("mod_id") or record.get("modId"))
    version_id = _id(record.get("version_id") or record.get("versionId")
                     or record.get("file_version_id") or record.get("fileVersionId"))
    target = record.get("target_mod_file") or record.get("targetModFile")
    if isinstance(target, dict):
        version_id = version_id or _id(
            target.get("version_id") or target.get("versionId")
            or target.get("file_version_id") or target.get("fileVersionId")
        )
        target_version = target.get("version") if isinstance(target.get("version"), dict) else {}
        version_id = version_id or _id(target_version.get("id") or target_version.get("version_id"))
        target_mod = target.get("mod") if isinstance(target.get("mod"), dict) else {}
        mod_id = mod_id or _id(
            target.get("mod_id") or target.get("modId") or target_mod.get("id") or target_mod.get("mod_id")
        )
    # Some responses place the target file details one level below `range`.
    nested_range = record.get("range") if isinstance(record.get("range"), dict) else {}
    if nested_range:
        nested_mod_id, nested_version_id = _candidate_ids(nested_range)
        mod_id = mod_id or nested_mod_id
        version_id = version_id or nested_version_id
    return mod_id, version_id


def _materialized_groups(requirements: dict[str, Any]) -> tuple[list[tuple[str, list[tuple[str, str]]]], str]:
    """Return Nexus materialized dependency groups; rows sharing definition_id are OR."""
    materialized = requirements.get("materializedRanges")
    if not isinstance(materialized, dict):
        materialized = requirements.get("materialized")
    materialized = materialized if isinstance(materialized, dict) else {}
    rows = materialized.get("dependencies") if isinstance(materialized.get("dependencies"), list) else []
    source = "materializedRanges.dependencies"
    grouped: dict[str, list[tuple[str, str]]] = {}
    ungrouped: list[tuple[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        mod_id, file_id = _candidate_ids(row)
        if not mod_id and not file_id:
            continue
        definition_id = _text(row.get("definition_id") or row.get("definitionId"))
        if definition_id:
            grouped.setdefault(definition_id, []).append((mod_id, file_id))
        else:
            ungrouped.append((mod_id, file_id))
    if grouped:
        # Without a definition ID we cannot safely infer whether rows are AND
        # or OR. Keep these separately unresolved rather than flattening them.
        result = [(key, values) for key, values in grouped.items()]
        if ungrouped:
            result.append(("__ungrouped__", ungrouped))
        return result, source

    # Some API versions include target_mod_file on the structured ranges API.
    ranges = requirements.get("ranges") if isinstance(requirements.get("ranges"), dict) else {}
    definitions = ranges.get("dependency_definitions") if isinstance(ranges.get("dependency_definitions"), list) else []
    if definitions:
        source = "ranges.dependency_definitions"
        result = []
        for index, definition in enumerate(definitions):
            if not isinstance(definition, dict):
                continue
            definition_id = _text(definition.get("id") or definition.get("definition_id")) or f"definition-{index + 1}"
            range_rows = definition.get("ranges") if isinstance(definition.get("ranges"), list) else definition.get("version_ranges")
            candidates: list[tuple[str, str]] = []
            for range_row in range_rows if isinstance(range_rows, list) else []:
                mod_id, file_id = _candidate_ids(range_row)
                if mod_id or file_id:
                    candidates.append((mod_id, file_id))
            result.append((definition_id, candidates))
        return result, source
    return [], source


def resolve_profile_requirement_edges(
    mods_by_id: dict[str, dict[str, Any]],
    active_profile_refs: set[str],
    mapped_refs: set[str],
    game_id: str,
    logger: logging.Logger | None = None,
    *,
    enabled_plugin_names: set[str] | None = None,
    game_master_names: set[str] | None = None,
    corroborating_dependency_edges: list[dict[str, Any]] | None = None,
    corroborating_dependency_diagnostics: list[dict[str, Any]] | None = None,
    loot_userlist: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Resolve Nexus page/file and plugin-master requirements for the active game.

    Edges are returned as ``required_mod_ref -> requiring_mod_ref``. A target
    must be a unique selected-game active profile member and be transferred.
    Mod version metadata is optional; exact Nexus or plugin identities are used.

    When a Nexus mod-page requirement remains ambiguous, an independently
    resolved dependency declared by the *same owner* can corroborate one of its
    candidate files. Exact Nexus file-to-file requirements, active plugin
    masters, already-resolved native Vortex ``requires`` pointers, and exact
    active Vortex ``before``/``after`` references qualify. Conflicting evidence
    never selects a candidate.
    """
    active_refs = {str(value) for value in active_profile_refs}
    mapped = {str(value) for value in mapped_refs}
    records: dict[str, dict[str, Any]] = {}
    by_nexus_mod: dict[str, set[str]] = defaultdict(set)
    by_nexus_file: dict[str, set[str]] = defaultdict(set)
    by_nexus_mod_uid: dict[str, set[str]] = defaultdict(set)
    by_nexus_name: dict[str, set[str]] = defaultdict(set)
    by_nexus_file_version: dict[str, set[str]] = defaultdict(set)
    by_vortex_key: dict[str, set[str]] = defaultdict(set)
    # Plugin payload folders can contain optional patches that are not enabled
    # in the selected Vortex profile. Only explicit plugins.txt activation
    # records may turn a plugin file into an active owner or dependency target.
    active_plugins = (
        {Path(_text(value).replace("\\", "/")).name.casefold()
         for value in enabled_plugin_names if _text(value)}
        if enabled_plugin_names is not None else None
    )
    plugin_owners: dict[str, set[str]] = defaultdict(set)
    all_plugin_owners: dict[str, set[str]] = defaultdict(set)
    for raw_ref, record in mods_by_id.items():
        ref = str(raw_ref)
        if ref not in active_refs or not isinstance(record, dict):
            continue
        if not record_belongs_to_selected_game(record, game_id):
            continue
        records[ref] = record
        _append_unique(by_nexus_mod, _record_nexus_mod_id(record), ref)
        _append_unique(by_nexus_file, _record_nexus_file_id(record), ref)
        _append_unique(by_nexus_mod_uid, _record_nexus_mod_uid(record), ref)
        for name_key in _record_nexus_identity_names(record):
            _append_unique(by_nexus_name, name_key, ref)
        _append_unique(by_nexus_file_version, _record_nexus_file_version_id(record, game_id), ref)
        for vortex_key in _record_vortex_mod_keys(record, ref):
            _append_unique(by_vortex_key, vortex_key, ref)
        for plugin in record.get("pluginFiles", []) if isinstance(record.get("pluginFiles"), list) else []:
            basename = Path(_text(plugin).replace("\\", "/")).name.casefold()
            if not basename:
                continue
            all_plugin_owners[basename].add(ref)
            if active_plugins is not None and basename in active_plugins:
                plugin_owners[basename].add(ref)

    # LOOT userlist req entries are an offline, explicit source of implicit
    # plugin dependencies. Do not treat LOOT after (ordering only), inc, msg,
    # regex plugin names or conditional req entries as hard dependencies.
    loot_req_entries_by_plugin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    loot_plugins = loot_userlist.get("plugins") if isinstance(loot_userlist, dict) else None
    if isinstance(loot_plugins, list):
        for loot_index, loot_entry in enumerate(loot_plugins):
            if not isinstance(loot_entry, dict):
                continue
            raw_plugin_name = loot_entry.get("name")
            if not isinstance(raw_plugin_name, str):
                continue
            plugin_name = raw_plugin_name.strip()
            # LOOT treats : \ * ? | as regex indicators. A static offline
            # resolver must not guess which installed plugin a pattern denotes.
            if (not plugin_name or any(char in plugin_name for char in r":\*?|\\/")):
                continue
            loot_req_entries_by_plugin[plugin_name.casefold()].append(loot_entry)

    edges: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    counts: dict[str, int] = defaultdict(int)
    edge_seen: set[tuple[str, str, str, str]] = set()
    pending_page_ambiguities: list[dict[str, Any]] = []

    def report(source: str, owner: str, identity: str, status: str,
               reason: str | None = None, target_refs: set[str] | None = None,
               group_id: str | None = None) -> None:
        item = {
            "source": source, "ownerModRef": owner, "identity": identity,
            "status": status, "reason": reason,
            "candidateModRefs": sorted(target_refs or set()),
        }
        if group_id:
            item["groupId"] = group_id
        reports.append(item)
        counts[f"{source}.{status}"] += 1
        if reason:
            counts[f"skip.{reason}"] += 1

    def add(source: str, owner: str, identity: str, candidates: set[str],
            group_id: str | None = None, relationship_type: str = "requires") -> None:
        # Uniqueness is evaluated in the actual MO2 transfer set. An active
        # Vortex candidate that is not transferred cannot create an MO2 edge.
        mapped_candidates = candidates & mapped
        if len(mapped_candidates) == 1:
            candidates = mapped_candidates
        elif len(mapped_candidates) > 1:
            report(source, owner, identity, "unresolved", "ambiguous_active_target",
                   mapped_candidates, group_id)
            return
        elif candidates:
            report(source, owner, identity, "unresolved", "target_not_transferred", candidates, group_id)
            return
        else:
            report(source, owner, identity, "unresolved", "target_not_active_or_not_found", set(), group_id)
            return
        target = next(iter(candidates))
        if target == owner:
            report(source, owner, identity, "unresolved", "self_dependency", candidates, group_id)
            return
        normalized_relationship = ("recommends" if str(relationship_type).casefold() in {
            "recommend", "recommended", "recommendation", "recommends",
        } else "requires")
        marker = (normalized_relationship, source, target, owner)
        if marker not in edge_seen:
            edge_seen.add(marker)
            edges.append({
                "source": source, "requiredModRef": target,
                "requiringModRef": owner, "identity": identity,
                "groupId": group_id, "relationshipType": normalized_relationship,
            })
        report(source, owner, identity, "resolved", None, candidates, group_id)

    for owner_ref, owner_record in records.items():
        # Only transferred active mods can own a MO2 dependency relationship.
        # All active mods remain in the target catalog so missing mappings can
        # be reported accurately instead of being mislabelled as not installed.
        if owner_ref not in mapped:
            continue
        # Nexus mod-page requirements: each independent internal node is AND.
        page = _page_requirements(owner_record)
        page_nodes = page.get("nexusRequirements") if isinstance(page.get("nexusRequirements"), list) else []
        owner_page_game_id = _id(page.get("gameId"))
        page_mode = _text(page.get("requirementsMode"))
        if page_mode != "file_to_file":
            for index, node in enumerate(page_nodes):
                if not isinstance(node, dict):
                    continue
                required_id = _id(node.get("modId"))
                name = _text(node.get("modName")) or required_id or "unknown"
                external_value = node.get("externalRequirement")
                is_external = (external_value is True or
                               str(external_value).strip().casefold() in {"true", "1", "yes"})
                if is_external:
                    report("nexus_mod_page", owner_ref, name, "unresolved", "external_requirement")
                    continue
                requirement_notes = node.get("notes") or node.get("note") or node.get("description")
                if _notes_require_manual_review(requirement_notes):
                    report(
                        "nexus_mod_page", owner_ref, name, "ignored",
                        "optional_or_conditional_notes_require_review",
                    )
                    continue
                node_game_id = _id(node.get("gameId"))
                if not owner_page_game_id or (node_game_id and node_game_id != owner_page_game_id):
                    report("nexus_mod_page", owner_ref, name, "unresolved", "game_id_unverified_or_mismatched")
                    continue
                # Use the requested identity order exactly: Nexus file ID -> exact
                # file/page name -> Nexus mod ID -> global modUid.  The mod ID is
                # optional when another identity is present; modUid is deliberately
                # the final fallback because it identifies the parent mod, not a
                # particular download file.
                required_file_id = _id(
                    node.get("fileId") or node.get("nexusFileId") or node.get("targetFileId")
                )
                required_mod_uid = _text(
                    node.get("modUid") or node.get("targetModUid") or node.get("nexusModUid")
                )
                required_name = _text(node.get("name") or node.get("targetName") or node.get("modName"))
                identity_candidates: set[str] | None = None
                identity_sources: list[str] = []
                identity_order = (
                    (required_file_id, by_nexus_file, "nexus_file_id"),
                    (_identity_name_key(required_name), by_nexus_name, "name"),
                    (required_id, by_nexus_mod, "nexus_mod_id"),
                    (required_mod_uid, by_nexus_mod_uid, "mod_uid"),
                )
                identity_order = tuple(item for item in identity_order if item[0])
                if not identity_order:
                    report("nexus_mod_page", owner_ref, name, "unresolved", "missing_requirement_identity")
                    continue
                for identity_value, identity_index, identity_source in identity_order:
                    if not identity_value:
                        continue
                    matches = set(identity_index.get(identity_value, set()))
                    if not matches:
                        continue
                    if identity_candidates is None:
                        identity_candidates = matches
                    else:
                        narrowed = identity_candidates & matches
                        if narrowed:
                            identity_candidates = narrowed
                    identity_sources.append(identity_source)
                    if len(identity_candidates) <= 1:
                        break
                candidates = identity_candidates if identity_candidates is not None else set()
                # If a candidate has page metadata, it must belong to the same
                # Nexus game ID. Otherwise the selected Vortex game provenance
                # remains authoritative for this active-only export.
                scoped_candidates: set[str] = set()
                for candidate_ref in candidates:
                    target_game = _id(_page_requirements(records[candidate_ref]).get("gameId"))
                    if target_game and target_game != owner_page_game_id:
                        continue
                    scoped_candidates.add(candidate_ref)
                # A Nexus page can correspond to several installed files. If
                # exactly one active profile member is marked as the page's
                # primary file, use that identity; without unique primary-file
                # evidence the candidates remain ambiguous.
                primary_resolution_trace = ""
                if len(scoped_candidates) > 1:
                    primary_candidates: set[str] = set()
                    main_file_candidates: set[str] = set()
                    primary_trace: list[str] = []
                    for candidate_ref in sorted(scoped_candidates):
                        candidate_record = records[candidate_ref]
                        candidate_page = _page_requirements(candidate_record)
                        lookup_status = _text(candidate_page.get("primaryFileLookupStatus")) or "not_requested"
                        primary_ids = {
                            _id(value) for value in candidate_page.get("primaryFileIds", [])
                            if _id(value)
                        } if (lookup_status == "fetched"
                              and isinstance(candidate_page.get("primaryFileIds"), list)) else set()
                        file_id = _record_nexus_file_id(candidate_record)
                        mod_uid = _record_nexus_mod_uid(candidate_record)
                        file_category = _record_nexus_file_category(candidate_record)
                        page_mod = candidate_page.get("mod") if isinstance(candidate_page.get("mod"), dict) else {}
                        nexus_name = _text(page_mod.get("name"))
                        matching_file_names = [
                            _text(item.get("name"))
                            for item in candidate_page.get("nexusModFiles", [])
                            if isinstance(item, dict) and _id(item.get("fileId")) == file_id
                            and _text(item.get("name"))
                        ] if isinstance(candidate_page.get("nexusModFiles"), list) else []
                        archive_value = candidate_record.get("archive")
                        if isinstance(archive_value, dict):
                            archive = _text(
                                archive_value.get("fileName") or archive_value.get("filename")
                                or archive_value.get("name")
                            )
                        else:
                            archive = _text(archive_value)
                        identifiers = candidate_record.get("identifiers")
                        identifiers = identifiers if isinstance(identifiers, dict) else {}
                        identifier_other = identifiers.get("other")
                        identifier_other = identifier_other if isinstance(identifier_other, dict) else {}
                        vortex_key = _text(identifier_other.get("vortexModKey") or candidate_ref)
                        primary_trace.append(
                            f"{candidate_ref}[file_id={file_id or '?'};mod_uid={mod_uid or '?'};"
                            f"name={nexus_name or '-'};file_name={','.join(matching_file_names) or '-'};"
                            f"category={file_category or '-'};primary={','.join(sorted(primary_ids, key=int)) or '-'};"
                            f"lookup={lookup_status};archive={archive or '-'};vortex_key={vortex_key or '-'}]"
                        )
                        if file_id and file_id in primary_ids:
                            primary_candidates.add(candidate_ref)
                        if file_category == "MAIN":
                            main_file_candidates.add(candidate_ref)
                    if len(primary_candidates) == 1:
                        scoped_candidates = primary_candidates
                    elif len(main_file_candidates) == 1:
                        # Nexus' explicit MAIN category is independent evidence
                        # when no unique primary marker is set. It is safe to
                        # use only when exactly one active candidate has it.
                        scoped_candidates = main_file_candidates
                    else:
                        primary_resolution_trace = ";active_file_candidates=" + "|".join(primary_trace)
                page_identity = (
                    f"file_id={required_file_id or '-'};mod_uid={required_mod_uid or '-'};"
                    f"name={required_name or '-'};nexus_mod_id={required_id};"
                    f"identity_priority={','.join(identity_sources) or 'nexus_mod_id'}{primary_resolution_trace}"
                )
                previous_report_count = len(reports)
                page_group_id = f"page-{index + 1}"
                add(
                    "nexus_mod_page", owner_ref, page_identity,
                    scoped_candidates, page_group_id,
                )
                # A page-level requirement may identify only the parent Nexus
                # mod while several files of that mod are active. Defer that
                # ambiguity until the owner's other precise dependency sources
                # (processed later in this function) have also been resolved.
                if len(reports) > previous_report_count:
                    page_report = reports[-1]
                    if (page_report.get("source") == "nexus_mod_page"
                            and page_report.get("status") == "unresolved"
                            and page_report.get("reason") == "ambiguous_active_target"):
                        pending_page_ambiguities.append({
                            "reportIndex": len(reports) - 1,
                            "ownerModRef": owner_ref,
                            "groupId": page_group_id,
                            "identity": page_identity,
                            "candidateModRefs": set(page_report.get("candidateModRefs", [])),
                        })
            dlc_nodes = page.get("dlcRequirements") if isinstance(page.get("dlcRequirements"), list) else []
            for dlc_index, dlc_node in enumerate(dlc_nodes):
                if isinstance(dlc_node, dict):
                    dlc_name = _text(dlc_node.get("name") or dlc_node.get("title") or dlc_node.get("id"))
                else:
                    dlc_name = _text(dlc_node)
                report("nexus_mod_page_dlc", owner_ref, dlc_name or f"dlc-{dlc_index + 1}",
                       "ignored", "game_dlc_not_a_mod_dependency")

        # Nexus file-to-file dependencies are bound to the owner's currently
        # installed Nexus file ID. A stale sidecar is not allowed to create edges.
        file_requirements = owner_record.get("nexusFileRequirements")
        file_requirements = file_requirements if isinstance(file_requirements, dict) else {}
        if file_requirements:
            materialized_payload = file_requirements.get("materializedRanges")
            if not isinstance(materialized_payload, dict):
                materialized_payload = file_requirements.get("materialized")
            materialized_rows = (
                materialized_payload.get("dependencies")
                if isinstance(materialized_payload, dict) else None
            )
            ranges_payload = file_requirements.get("ranges")
            range_definitions = (
                ranges_payload.get("dependency_definitions")
                if isinstance(ranges_payload, dict) else None
            )
            # A successful empty materialization means no file requirement; it
            # must not short-circuit plugin-master processing for this mod.
            no_file_dependencies = (
                file_requirements.get("materializedStatus") == "fetched"
                and isinstance(materialized_rows, list) and not materialized_rows
                and file_requirements.get("rangesStatus") == "fetched"
                and isinstance(range_definitions, list) and not range_definitions
            )
            if not no_file_dependencies:
                requirements_game = _text(file_requirements.get("gameDomain"))
                requirements_file_id = _id(file_requirements.get("nexusFileId"))
                owner_file_id = _record_nexus_file_id(owner_record)
                try:
                    requirements_domain = normalize_game_domain(requirements_game) if requirements_game else None
                    selected_domain = normalize_game_domain(game_id) if game_id else None
                except Exception:
                    requirements_domain = selected_domain = None
                if not requirements_domain or not selected_domain or requirements_domain != selected_domain:
                    report("nexus_file", owner_ref, requirements_game or "unknown", "unresolved", "game_domain_unverified_or_mismatched")
                elif not requirements_file_id or not owner_file_id:
                    report("nexus_file", owner_ref, f"owner_file_id={owner_file_id or 'unknown'}", "unresolved", "current_file_identity_unavailable")
                elif requirements_file_id != owner_file_id:
                    report("nexus_file", owner_ref, requirements_file_id, "unresolved", "stale_owner_file_version")
                else:
                    groups, group_source = _materialized_groups(file_requirements)
                    if not groups:
                        status = _text(file_requirements.get("status")) or "unknown"
                        report("nexus_file", owner_ref, f"owner_file_id={owner_file_id or 'unknown'}",
                               "unresolved", f"materialized_candidates_unavailable:{status}")
                    else:
                        for group_id, alternatives in groups:
                            if group_id == "__ungrouped__":
                                report("nexus_file", owner_ref, "ungrouped_candidates", "unresolved",
                                       "definition_group_missing", group_id=group_id)
                                continue
                            active_targets: set[str] = set()
                            candidate_labels: list[str] = []
                            missing_exact_version: list[tuple[str, str]] = []
                            for required_mod_id, required_version_id in alternatives:
                                candidate_labels.append(
                                    f"mod={required_mod_id or '?'};version_id={required_version_id or '?'}"
                                )
                                if required_version_id:
                                    exact_targets = set(by_nexus_file_version.get(required_version_id, set()))
                                    active_targets.update(exact_targets)
                                    if not exact_targets and required_mod_id and by_nexus_mod.get(required_mod_id):
                                        missing_exact_version.append((required_mod_id, required_version_id))
                                elif required_mod_id:
                                    # File-to-file requirements cannot safely be
                                    # resolved by mod page alone: that could pick an
                                    # obsolete/different file version.
                                    if by_nexus_mod.get(required_mod_id):
                                        missing_exact_version.append((required_mod_id, "missing"))
                            identity = f"{group_source};alternatives={','.join(candidate_labels)}"
                            if not active_targets and missing_exact_version:
                                report(
                                    "nexus_file", owner_ref, identity, "unresolved",
                                    "target_active_but_exact_file_version_unverified_or_not_installed",
                                    set().union(*(by_nexus_mod.get(mod_id, set()) for mod_id, _ in missing_exact_version)),
                                    group_id,
                                )
                            else:
                                add("nexus_file", owner_ref, identity, active_targets, group_id)

        # Plugin masters are resolved by exact plugin basename, never by mod name.
        master_entries = owner_record.get("pluginMasterDependencies")
        master_entries = master_entries if isinstance(master_entries, list) else []
        base_masters = _base_game_masters(game_id)
        base_masters.update(
            Path(_text(value).replace("\\", "/")).name.casefold()
            for value in (game_master_names or set()) if _text(value)
        )
        for entry_index, entry in enumerate(master_entries):
            if not isinstance(entry, dict):
                continue
            plugin_name = _text(entry.get("pluginFile")) or f"plugin-{entry_index + 1}"
            plugin_basename = Path(plugin_name.replace("\\", "/")).name.casefold()
            if active_plugins is None:
                report(
                    "plugin_master", owner_ref, f"plugin={plugin_name}",
                    "ignored", "plugin_activation_unavailable",
                    group_id=f"plugin-{entry_index + 1}",
                )
                continue
            if plugin_basename not in active_plugins:
                report(
                    "plugin_master", owner_ref, f"plugin={plugin_name}",
                    "ignored", "plugin_not_active",
                    group_id=f"plugin-{entry_index + 1}",
                )
                continue
            masters = entry.get("masters") if isinstance(entry.get("masters"), list) else []
            for master_value in masters:
                master = Path(_text(master_value).replace("\\", "/")).name
                if not master:
                    continue
                master_key = master.casefold()
                # Skyrim Special Edition/VR Creation Club plugins are shipped
                # as part of the game content, not as MO2 mod-to-mod targets.
                # Their exact presence in profile data can vary with game
                # version/CC installation, so recognize Bethesda's stable CC
                # filename convention and avoid false unresolved-mod warnings.
                is_skyrim_creation_club = (
                    _game_key(game_id) in {"skyrimse", "skyrimvr"}
                    and bool(re.fullmatch(r"cc[a-z]{4,8}\d{3}-.+\.(?:esm|esl|esp)", master_key))
                )
                if master_key in base_masters or is_skyrim_creation_club:
                    report("plugin_master", owner_ref, master, "ignored", "game_master")
                    continue
                candidates = set(plugin_owners.get(master.casefold(), set()))
                identity = f"plugin={plugin_name};master={master}"
                # A Bethesda plugin can require another plugin that is shipped
                # inside the very same MO2 mod folder. This is an intra-mod
                # plugin dependency, not a mod-to-mod priority relationship.
                # Do not let a second active package containing the same master
                # filename turn that local dependency into a false ambiguity.
                if owner_ref in candidates:
                    report(
                        "plugin_master", owner_ref, identity, "ignored",
                        "master_provided_within_same_mod", {owner_ref},
                        f"plugin-{entry_index + 1}",
                    )
                    continue
                add("plugin_master", owner_ref, identity, candidates,
                    f"plugin-{entry_index + 1}")

        # LOOT userlist "req" is an explicit requirement that a plugin file be
        # present. Unlike "after", it is dependency evidence. It is converted
        # only when both plugin names are literal, unconditional, active, and
        # each maps to exactly one active source mod. Conditional rules are
        # deliberately left unresolved because MVTB does not evaluate LOOT's
        # condition language.
        if loot_req_entries_by_plugin:
            owner_plugin_files = (
                owner_record.get("pluginFiles")
                if isinstance(owner_record.get("pluginFiles"), list) else []
            )
            seen_owner_plugin_names: set[str] = set()
            for owner_plugin_value in owner_plugin_files:
                owner_plugin_name = Path(_text(owner_plugin_value).replace("\\", "/")).name
                owner_plugin_key = owner_plugin_name.casefold()
                if not owner_plugin_key or owner_plugin_key in seen_owner_plugin_names:
                    continue
                seen_owner_plugin_names.add(owner_plugin_key)
                owner_loot_entries = loot_req_entries_by_plugin.get(owner_plugin_key, [])
                if not owner_loot_entries:
                    continue
                if active_plugins is None:
                    for loot_entry_index, _loot_entry in enumerate(owner_loot_entries, start=1):
                        report(
                            "loot_userlist_req", owner_ref,
                            f"plugin={owner_plugin_name};entry={loot_entry_index}",
                            "ignored", "plugin_activation_unavailable",
                        )
                    continue
                if owner_plugin_key not in active_plugins:
                    for loot_entry_index, _loot_entry in enumerate(owner_loot_entries, start=1):
                        report(
                            "loot_userlist_req", owner_ref,
                            f"plugin={owner_plugin_name};entry={loot_entry_index}",
                            "ignored", "owner_plugin_not_active",
                            all_plugin_owners.get(owner_plugin_key, set()),
                        )
                    continue
                for loot_entry_index, loot_entry in enumerate(owner_loot_entries, start=1):
                    if loot_entry.get("enabled") is False:
                        report(
                            "loot_userlist_req", owner_ref,
                            f"plugin={owner_plugin_name};entry={loot_entry_index}",
                            "ignored", "loot_userlist_entry_disabled",
                        )
                        continue
                    if loot_entry.get("condition"):
                        report(
                            "loot_userlist_req", owner_ref,
                            f"plugin={owner_plugin_name};entry={loot_entry_index}",
                            "ignored", "conditional_owner_metadata_not_evaluated",
                        )
                        continue
                    raw_req = loot_entry.get("req")
                    req_values = raw_req if isinstance(raw_req, list) else ([raw_req] if raw_req is not None else [])
                    for req_index, req_value in enumerate(req_values, start=1):
                        if isinstance(req_value, dict):
                            if req_value.get("condition"):
                                report(
                                    "loot_userlist_req", owner_ref,
                                    f"plugin={owner_plugin_name};req={req_index};name={_text(req_value.get('name')) or 'unknown'}",
                                    "ignored", "conditional_req_not_evaluated",
                                    group_id=f"loot-{owner_plugin_key}-{loot_entry_index}-{req_index}",
                                )
                                continue
                            required_name_value = req_value.get("name")
                        else:
                            required_name_value = req_value
                        if not isinstance(required_name_value, str):
                            report(
                                "loot_userlist_req", owner_ref,
                                f"plugin={owner_plugin_name};req={req_index}",
                                "ignored", "non_literal_req_entry",
                                group_id=f"loot-{owner_plugin_key}-{loot_entry_index}-{req_index}",
                            )
                            continue
                        required_name = required_name_value.strip()
                        if (not required_name or any(
                            char in required_name for char in r":\*?|\\/"
                        )):
                            report(
                                "loot_userlist_req", owner_ref,
                                f"plugin={owner_plugin_name};req={req_index};name={required_name or 'unknown'}",
                                "ignored", "regex_or_invalid_req_name_not_resolved",
                                group_id=f"loot-{owner_plugin_key}-{loot_entry_index}-{req_index}",
                            )
                            continue
                        required_key = Path(required_name.replace("\\", "/")).name.casefold()
                        identity = f"plugin={owner_plugin_name};requires_file={required_name}"
                        base_masters = _base_game_masters(game_id)
                        base_masters.update(
                            Path(_text(value).replace("\\", "/")).name.casefold()
                            for value in (game_master_names or set()) if _text(value)
                        )
                        is_skyrim_creation_club = (
                            _game_key(game_id) in {"skyrimse", "skyrimvr"}
                            and bool(re.fullmatch(r"cc[a-z]{4,8}\d{3}-.+\.(?:esm|esl|esp)", required_key))
                        )
                        group_id = f"loot-{owner_plugin_key}-{loot_entry_index}-{req_index}"
                        if required_key in base_masters or is_skyrim_creation_club:
                            report("loot_userlist_req", owner_ref, identity, "ignored", "game_master", group_id=group_id)
                            continue
                        active_candidates = set(plugin_owners.get(required_key, set()))
                        all_candidates = set(all_plugin_owners.get(required_key, set()))
                        if not active_candidates:
                            reason = (
                                "required_plugin_not_active" if all_candidates
                                else "required_plugin_not_found_in_active_mods"
                            )
                            report(
                                "loot_userlist_req", owner_ref, identity, "unresolved",
                                reason, all_candidates, group_id,
                            )
                            continue
                        add("loot_userlist_req", owner_ref, identity, active_candidates, group_id)

        # Explicit dependency metadata preserved by the Bridge from Vortex or
        # another manager is another offline source. It is intentionally more
        # conservative than Nexus page metadata: only entries explicitly marked
        # required, unconditional, and without unrepresentable version ranges
        # can become native Vortex ``requires`` rules.
        owner_extensions = owner_record.get("extensions") if isinstance(owner_record.get("extensions"), dict) else {}
        owner_vortex_extension = owner_extensions.get("vortex") if isinstance(owner_extensions.get("vortex"), dict) else {}
        companion_dependencies = owner_record.get("dependencies")
        dependencies_known = owner_vortex_extension.get("dependenciesKnown") is True
        if dependencies_known and isinstance(companion_dependencies, list):
            for dependency_index, dependency in enumerate(companion_dependencies, start=1):
                if not isinstance(dependency, dict):
                    report(
                        "companion_dependency_metadata", owner_ref,
                        f"dependency={dependency_index}", "ignored", "non_object_dependency_entry",
                    )
                    continue
                source_field = _text(dependency.get("sourceField")).casefold()
                if source_field in {
                    "filedependencies", "filerequirements", "filedependencyrequirements",
                    "nexusfilerequirements", "dependencydefinitions", "dlcdependencydefinitions",
                }:
                    report(
                        "companion_dependency_metadata", owner_ref,
                        f"sourceField={source_field};dependency={dependency_index}",
                        "ignored", "grouped_file_dependency_metadata_requires_group_aware_resolution",
                        group_id=f"companion-dependency-{dependency_index}",
                    )
                    continue
                dependency_type = _text(dependency.get("type") or "required").casefold()
                identity = _text(
                    dependency.get("targetReferenceValue") or dependency.get("modRef")
                    or dependency.get("targetName") or dependency.get("targetModId")
                    or dependency.get("targetFileId") or f"dependency-{dependency_index}"
                )
                group_id = f"companion-dependency-{dependency_index}"
                required_types = {"required", "requires", "dependency", "required_mod", "mod_requirement"}
                recommended_types = {"recommended", "recommend", "recommends", "recommendation"}
                if dependency_type not in required_types | recommended_types:
                    report(
                        "companion_dependency_metadata", owner_ref, identity,
                        "ignored", f"dependency_type_{dependency_type or 'unknown'}_is_not_required_or_recommended",
                        group_id=group_id,
                    )
                    continue
                relationship_type = "recommends" if dependency_type in recommended_types else "requires"
                if _notes_require_manual_review(dependency.get("notes")):
                    report(
                        "companion_dependency_metadata", owner_ref, identity,
                        "ignored", "optional_or_conditional_notes_require_review", group_id=group_id,
                    )
                    continue
                condition_value = dependency.get("condition")
                if condition_value not in (None, "", False, {}, []):
                    report(
                        "companion_dependency_metadata", owner_ref, identity,
                        "ignored", "conditional_dependency_not_evaluated", group_id=group_id,
                    )
                    continue
                version_range = dependency.get("versionRange")
                if version_range not in (None, "", False, {}, []):
                    report(
                        "companion_dependency_metadata", owner_ref, identity,
                        "ignored", "version_range_not_representable_in_native_vortex_rule",
                        group_id=group_id,
                    )
                    continue

                reference_field = _text(dependency.get("targetReferenceField")).casefold()
                reference_value = _text(dependency.get("targetReferenceValue") or dependency.get("modRef"))
                target_file_id = _id(dependency.get("targetFileId"))
                target_mod_id = _id(dependency.get("targetModId"))
                target_vortex_key = _text(dependency.get("targetVortexModKey"))
                target_name = _text(dependency.get("targetName"))
                candidates: set[str] = set()
                used_identity: list[str] = []
                has_identity = False

                # Exact source record references and preserved Vortex keys are
                # valid regardless of whether they happen to look numeric.
                if reference_field in {"modref", "vortexmodkey", "id"}:
                    has_identity = bool(reference_value)
                    exact = set(by_vortex_key.get(reference_value, set()))
                    if reference_field == "modref":
                        exact.update({reference_value} if reference_value in records else set())
                    if reference_field == "id" and not exact and reference_value in records:
                        exact.add(reference_value)
                    candidates = exact
                    used_identity.append(f"{reference_field or 'id'}={reference_value or '?'}")
                elif reference_field in {"fileid", "nexusfileid"} or target_file_id:
                    file_value = target_file_id or _id(reference_value)
                    has_identity = bool(file_value)
                    candidates = set(by_nexus_file.get(file_value, set())) if file_value else set()
                    used_identity.append(f"file_id={file_value or '?'}")
                elif reference_field in {"modid", "nexusmodid"} or target_mod_id:
                    mod_value = target_mod_id or _id(reference_value)
                    has_identity = bool(mod_value)
                    # A Nexus Mod ID identifies a Nexus mod page, not an
                    # installed Vortex package. Resolve it only through the
                    # Nexus-Mod-ID index; do not union it with a coincidentally
                    # equal Vortex storage key. If the source supplied an exact
                    # Vortex key too, it is retained as a secondary identity
                    # below and must corroborate this result.
                    candidates = set(by_nexus_mod.get(mod_value, set())) if mod_value else set()
                    used_identity.append(f"mod_id={mod_value or reference_value or '?'}")
                elif target_name or reference_field in {"name", "modname", "title", "customfilename"}:
                    name_value = target_name or reference_value
                    name_key = _identity_name_key(name_value)
                    has_identity = bool(name_key)
                    candidates = set(by_nexus_name.get(name_key, set())) if name_key else set()
                    used_identity.append(f"exact_name={name_value or '?'}")
                elif reference_value:
                    # Legacy Bridge metadata without targetReferenceField is
                    # deliberately restricted to exact refs/keys. Numeric text
                    # is not silently reinterpreted as a Nexus Mod ID.
                    has_identity = True
                    candidates = set(by_vortex_key.get(reference_value, set()))
                    if reference_value in records:
                        candidates.add(reference_value)
                    used_identity.append(f"legacy_exact_ref_or_vortex_key={reference_value}")

                # Secondary exact IDs corroborate a primary identity. If the
                # supplied fields disagree, keep the entry unresolved rather
                # than choosing whichever lookup happened to return a result.
                secondary_sets: list[tuple[str, set[str]]] = []
                if target_file_id and reference_field not in {"fileid", "nexusfileid"}:
                    secondary_sets.append((f"file_id={target_file_id}", set(by_nexus_file.get(target_file_id, set()))))
                if target_mod_id and reference_field not in {"modid", "nexusmodid"}:
                    secondary_sets.append((f"mod_id={target_mod_id}", set(by_nexus_mod.get(target_mod_id, set()))))
                if target_vortex_key and reference_field not in {"vortexmodkey"}:
                    secondary_sets.append((f"vortex_key={target_vortex_key}", set(by_vortex_key.get(target_vortex_key, set()))))
                for label, secondary in secondary_sets:
                    if not secondary:
                        candidates = set()
                        used_identity.append(f"{label}:no_match")
                        break
                    if candidates:
                        narrowed = candidates & secondary
                        if not narrowed:
                            candidates = set()
                            used_identity.append(f"{label}:identity_mismatch")
                            break
                        candidates = narrowed
                    elif reference_field not in {"modref", "vortexmodkey", "id", "fileid", "nexusfileid", "modid", "nexusmodid", "name", "modname", "title", "customfilename"}:
                        candidates = secondary
                    used_identity.append(label)
                    has_identity = True

                if not has_identity:
                    report(
                        "companion_dependency_metadata", owner_ref, identity,
                        "unresolved", "missing_supported_target_identity", group_id=group_id,
                    )
                    continue
                if not candidates and target_name and reference_field not in {"name", "modname", "title", "customfilename"}:
                    # The exact ID is authoritative. A name is diagnostic only
                    # and cannot replace a failed/contradictory ID lookup.
                    pass
                add(
                    "companion_dependency_metadata", owner_ref,
                    ";".join(used_identity) or identity, candidates, group_id,
                    relationship_type=relationship_type,
                )
        elif dependencies_known:
            report(
                "companion_dependency_metadata", owner_ref,
                "known_dependency_list", "ignored", "known_dependency_payload_is_not_a_list",
            )

    # Cross-check still-ambiguous page requirements against independent,
    # already-resolved dependency rules declared by the same requiring mod.
    # Do not use another owner's edge, a second unresolved page requirement,
    # file conflicts, or a weak name/mod-ID guess as corroboration.
    corroboration_sources = {"nexus_file", "plugin_master", "loot_userlist_req", "companion_dependency_metadata", "vortex_requires", "vortex_order_rule"}
    evidence_edges: list[dict[str, Any]] = [
        edge for edge in edges
        if edge.get("source") in corroboration_sources
        and str(edge.get("relationshipType") or "requires").casefold() != "recommends"
    ]
    for edge in corroborating_dependency_edges or []:
        if not isinstance(edge, dict):
            continue
        source = _text(edge.get("source"))
        owner = _text(edge.get("requiringModRef"))
        target = _text(edge.get("requiredModRef"))
        if source == "vortex_requires" and owner in records and target in mapped:
            evidence_edges.append({
                "source": source,
                "requiringModRef": owner,
                "requiredModRef": target,
                "identity": _text(edge.get("identity")) or "resolved_native_vortex_requires",
            })

    for pending in pending_page_ambiguities:
        owner = pending["ownerModRef"]
        candidates = pending["candidateModRefs"]
        owner_record = records.get(owner, {})
        order_evidence, order_diagnostics = _vortex_order_rule_evidence(
            owner, owner_record, records, mapped,
        )
        evidence_edges.extend(
            edge for edge in order_evidence
            if edge.get("requiredModRef") in candidates
        )
        owner_evidence = [
            edge for edge in evidence_edges
            if edge.get("requiringModRef") == owner
        ]
        matching_evidence = [
            edge for edge in owner_evidence
            if edge.get("requiredModRef") in candidates
        ]
        corroborated_targets = {
            _text(edge.get("requiredModRef")) for edge in matching_evidence
            if _text(edge.get("requiredModRef"))
        }
        owner_rule_diagnostics = [
            {
                "source": item.get("source"),
                "status": item.get("status"),
                "reason": item.get("reason"),
                "identity": item.get("identity"),
                "candidateModRefs": list(item.get("candidateModRefs", [])),
            }
            for item in reports
            if item.get("ownerModRef") == owner
            and item.get("source") in {"nexus_file", "plugin_master", "loot_userlist_req"}
            and item.get("status") in {"unresolved", "ignored"}
        ]
        owner_rule_diagnostics.extend(order_diagnostics)
        for item in corroborating_dependency_diagnostics or []:
            if not isinstance(item, dict) or _text(item.get("requiringModRef")) != owner:
                continue
            owner_rule_diagnostics.append({
                "source": _text(item.get("source")) or "vortex_requires",
                "status": _text(item.get("status")) or "unresolved",
                "reason": _text(item.get("reason")) or "unknown",
                "identity": _text(item.get("identity")),
                "candidateModRefs": sorted({
                    _text(value) for value in item.get("candidateModRefs", [])
                    if _text(value)
                }) if isinstance(item.get("candidateModRefs"), (list, tuple, set)) else [],
            })
        evidence_by_source: dict[str, int] = defaultdict(int)
        for edge in owner_evidence:
            evidence_by_source[_text(edge.get("source")) or "unknown"] += 1
        evidence_targets = []
        for edge in owner_evidence:
            target_ref = _text(edge.get("requiredModRef"))
            target_record = records.get(target_ref, {})
            target_file = _record_nexus_file_metadata(target_record) if target_record else {}
            evidence_targets.append({
                "source": _text(edge.get("source")),
                "requiredModRef": target_ref,
                "identity": _text(edge.get("identity")),
                "fileId": target_file.get("fileId", ""),
                "fileName": target_file.get("fileName", ""),
                "vortexKey": target_file.get("vortexKey", ""),
            })
        candidate_diagnostics = []
        for candidate_ref in sorted(candidates):
            candidate_record = records.get(candidate_ref, {})
            metadata = _record_nexus_file_metadata(candidate_record) if candidate_record else {}
            matched = [
                edge for edge in matching_evidence
                if _text(edge.get("requiredModRef")) == candidate_ref
            ]
            candidate_diagnostics.append({
                "candidateModRef": candidate_ref,
                **metadata,
                "matchedSources": sorted({
                    _text(edge.get("source")) for edge in matched if _text(edge.get("source"))
                }),
                "evidenceCount": len(matched),
                "evidence": [
                    {
                        "source": _text(edge.get("source")),
                        "identity": _text(edge.get("identity")),
                    }
                    for edge in matched
                ],
            })

        unresolved_owner_rule_count = sum(
            1 for item in owner_rule_diagnostics if item.get("status") == "unresolved"
        )
        if len(corroborated_targets) == 1:
            corroboration_status = "unique_candidate_supported"
        elif len(corroborated_targets) > 1:
            corroboration_status = "conflicting_candidate_evidence"
        elif owner_evidence:
            corroboration_status = "resolved_evidence_targets_outside_candidates"
        elif unresolved_owner_rule_count:
            corroboration_status = "owner_rules_present_but_unresolved"
        elif owner_rule_diagnostics:
            corroboration_status = "owner_rules_present_but_inapplicable"
        else:
            corroboration_status = "no_resolved_same_owner_dependency_evidence"
        corroboration_diagnostics = {
            "status": corroboration_status,
            "candidateCount": len(candidates),
            "ownerResolvedEvidenceCount": len(owner_evidence),
            "ownerResolvedEvidenceBySource": dict(sorted(evidence_by_source.items())),
            "ownerResolvedEvidenceTargets": evidence_targets,
            "candidateChecks": candidate_diagnostics,
            "ownerUnresolvedRuleCount": unresolved_owner_rule_count,
            "ownerRuleDiagnostics": owner_rule_diagnostics,
        }
        page_report = reports[pending["reportIndex"]]
        page_report["corroborationDiagnostics"] = corroboration_diagnostics
        # Exactly one of the page candidates must be supported. If evidence
        # points to different candidates, the original ambiguity is preserved.
        if len(corroborated_targets) != 1:
            continue
        target = next(iter(corroborated_targets))
        evidence_summary = [
            {
                "source": edge.get("source"),
                "requiredModRef": edge.get("requiredModRef"),
                "identity": edge.get("identity"),
            }
            for edge in matching_evidence
            if edge.get("requiredModRef") == target
        ]
        page_report["status"] = "resolved"
        page_report["reason"] = None
        page_report["candidateModRefs"] = [target]
        page_report["resolutionMethod"] = "same_owner_dependency_corroboration"
        page_report["corroboratingEvidence"] = evidence_summary
        old_identity = _text(page_report.get("identity"))
        page_report["identity"] = (
            f"{old_identity};resolved_by_same_owner_dependency="
            f"{','.join(sorted({str(item.get('source')) for item in evidence_summary}))}"
        )
        counts["nexus_mod_page.unresolved"] = max(0, counts["nexus_mod_page.unresolved"] - 1)
        counts["nexus_mod_page.resolved"] += 1
        counts["skip.ambiguous_active_target"] = max(0, counts["skip.ambiguous_active_target"] - 1)
        counts["nexus_mod_page.resolved_by_same_owner_dependency"] += 1
        marker = ("nexus_mod_page", target, owner)
        if marker not in edge_seen:
            edge_seen.add(marker)
            edges.append({
                "source": "nexus_mod_page",
                "requiredModRef": target,
                "requiringModRef": owner,
                "identity": page_report["identity"],
                "groupId": pending["groupId"],
                "resolutionMethod": "same_owner_dependency_corroboration",
                "corroboratingEvidence": evidence_summary,
            })

    # Keep all source records and original sidecars untouched; the diagnostics
    # below are a new, compact explanation of graph resolution only.
    if logger:
        logger.info(
            "Common requirement resolver completed: selected_game=%s active_game_candidates=%d mapped_targets=%d edges=%d counts=%s",
            game_id, len(records), len(mapped), len(edges), dict(sorted(counts.items())),
        )
        for report_item in reports:
            source = report_item.get("source")
            reason = report_item.get("reason")
            status = report_item.get("status")
            informational_unresolved = (
                source in {"nexus_mod_page", "nexus_file"}
                and reason == "target_not_active_or_not_found"
            ) or (
                source == "nexus_mod_page"
                and reason == "external_requirement"
            )
            level = (
                logger.info
                if status in {"resolved", "ignored"} or informational_unresolved
                else logger.warning
            )
            level(
                    "Requirement resolver: source=%s status=%s owner=%s identity=%s targets=%s reason=%s%s",
                report_item.get("source"), report_item.get("status"),
                report_item.get("ownerModRef"), report_item.get("identity"),
                    report_item.get("candidateModRefs", []), report_item.get("reason"),
                    (
                        f";corroboration={report_item['corroborationDiagnostics'].get('status')}"
                        f";resolved_owner_evidence={report_item['corroborationDiagnostics'].get('ownerResolvedEvidenceCount', 0)}"
                        f";unresolved_owner_rules={report_item['corroborationDiagnostics'].get('ownerUnresolvedRuleCount', 0)}"
                    ) if isinstance(report_item.get("corroborationDiagnostics"), dict) else "",
            )
            corroboration = report_item.get("corroborationDiagnostics")
            if isinstance(corroboration, dict):
                logger.info(
                    "Requirement resolver corroboration: owner=%s status=%s candidate_count=%d resolved_owner_evidence=%d evidence_by_source=%s evidence_targets=%s unresolved_owner_rules=%d other_owner_rule_diagnostics=%d",
                    report_item.get("ownerModRef"), corroboration.get("status"),
                    corroboration.get("candidateCount", 0),
                    corroboration.get("ownerResolvedEvidenceCount", 0),
                    corroboration.get("ownerResolvedEvidenceBySource", {}),
                    corroboration.get("ownerResolvedEvidenceTargets", []),
                    corroboration.get("ownerUnresolvedRuleCount", 0),
                    len(corroboration.get("ownerRuleDiagnostics", [])),
                )
                for candidate in corroboration.get("candidateChecks", []):
                    logger.info(
                        "Requirement resolver corroboration candidate: owner=%s candidate=%s file_id=%s file_uid=%s mod_uid=%s mod_name=%r file_name=%r category=%s category_id=%s version=%s primary=%s game_id=%s matched_sources=%s evidence_count=%d archive=%r vortex_key=%s",
                        report_item.get("ownerModRef"), candidate.get("candidateModRef"),
                        candidate.get("fileId") or "-", candidate.get("fileUid") or "-",
                        candidate.get("modUid") or "-", candidate.get("modName") or "-",
                        candidate.get("fileName") or "-", candidate.get("category") or "-",
                        candidate.get("categoryId") or "-", candidate.get("version") or "-",
                        candidate.get("primary") or "unknown", candidate.get("gameId") or "-",
                        candidate.get("matchedSources", []), candidate.get("evidenceCount", 0),
                        candidate.get("archive") or "-", candidate.get("vortexKey") or "-",
                    )
                for rule in corroboration.get("ownerRuleDiagnostics", []):
                    logger.info(
                        "Requirement resolver corroboration rule: owner=%s source=%s status=%s reason=%s identity=%s candidate_targets=%s",
                        report_item.get("ownerModRef"), rule.get("source"),
                        rule.get("status"), rule.get("reason"),
                        rule.get("identity"), rule.get("candidateModRefs", []),
                    )
    return edges, {
        "selectedGameId": game_id,
        "activeGameCandidates": len(records),
        "mappedTargets": len(mapped),
        "resolvedEdges": len(edges),
        "counts": dict(sorted(counts.items())),
        "records": reports,
    }
