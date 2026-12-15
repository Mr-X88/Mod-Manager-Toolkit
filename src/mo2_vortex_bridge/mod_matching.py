"""Shared, transfer-scoped Mod Matching inventory for both manager directions.

The index normalizes source and target metadata once and is then reused by
regular profile matching and preserved Vortex-rule matching. The Vortex rule
reference.id is ignored unless the user explicitly selects the Vortex Mod ID
filter in the saved Mod Matching rows.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from pathlib import Path
from typing import Any
from copy import deepcopy
import json
import logging
import re

from .versioning import version_key, versions_compatible
from .game_identity import identity_from_mo2
from .logging_setup import mod_issue_group_extra

MATCH_FILTERS = {"name", "version", "archive_filename", "nexus_mod_id", "file_id", "vortex_mod_id"}
MATCH_FIELD_ORDER = ("name", "version", "archive_filename", "nexus_mod_id", "file_id", "vortex_mod_id")
MATCH_FIELD_LABELS = {
    "name": "Name",
    "version": "Version",
    "archive_filename": "Archive Filename",
    "nexus_mod_id": "Nexus Mod ID",
    "file_id": "File ID",
    "vortex_mod_id": "Vortex Mod ID",
}

# MO2's regular-mod identity is its directory name.  When two releases of one
# mod have to coexist, MVTB adds a display-only discriminator such as
# ``SkyUI [v6.11]`` to the later folder.  That discriminator must not become
# part of the logical mod name in either manager's matching catalogue.
_MOD_NAME_VERSION_SUFFIX_RE = re.compile(r"\s+\[v[^\[\]\r\n]+\]\s*$", re.IGNORECASE)
_MOD_NAME_FIELD_KEYS = {
    "name", "modname", "customfilename", "customname", "displayname", "title",
    "sourcename", "targetname", "sourcemodname", "targetmodname",
    "sourcerecordname", "targetrecordname", "sourcecustomfilename",
    "targetcustomfilename", "sourcemo2name", "targetmo2name",
    "mo2sourcename", "mo2sourcefoldername", "foldername", "modfoldername",
    "source_mo2_name", "source_record_name", "source_custom_file_name",
    "source_mod_name", "target_mo2_folder_name", "target_name",
    "target_custom_file_name", "target_mod_name",
}


def strip_mod_name_version_suffix(value: Any) -> str:
    """Remove only MVTB's trailing ``[v...]`` tag from a logical mod name.

    The helper is deliberately name-specific.  Callers must not apply it to
    archive filenames, paths, persistent IDs, or arbitrary metadata strings.
    """
    text = str(value or "").strip()
    previous = None
    # Remove repeated tags left by older round-trips, but never touch an
    # embedded bracket expression or any tag that is not at the very end.
    while text and text != previous:
        previous = text
        text = _MOD_NAME_VERSION_SUFFIX_RE.sub("", text).rstrip()
    return text


def strip_mod_name_version_suffix_fields(value: Any) -> Any:
    """Clean mod-name fields in a mapping/export copy, preserving all IDs.

    In particular, archive/file-name keys (``fileName``,
    ``archiveFileName``, ``installationFile``) and folder-path references
    (``sourceFolderName``, ``folderPath``) are intentionally left untouched.
    The function mutates and returns the passed dict/list so callers can apply
    it to a deep copy immediately before presenting/exporting a Mod Mapping.
    """
    if isinstance(value, dict):
        for key, child in list(value.items()):
            normalized_key = re.sub(r"[^a-z0-9_]", "", str(key).casefold())
            if normalized_key in _MOD_NAME_FIELD_KEYS and isinstance(child, str):
                value[key] = strip_mod_name_version_suffix(child)
            elif normalized_key in _MOD_NAME_FIELD_KEYS and isinstance(child, dict):
                # Mod Matching diagnostics represent a field as
                # {"name": {"value": "SkyUI [v6.12]", ...}}. Clean that
                # actual name value too, without touching unrelated values or
                # archive_filename diagnostics next to it.
                if isinstance(child.get("value"), str):
                    child["value"] = strip_mod_name_version_suffix(child["value"])
                strip_mod_name_version_suffix_fields(child)
            elif isinstance(child, (dict, list)):
                strip_mod_name_version_suffix_fields(child)
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, (dict, list)):
                strip_mod_name_version_suffix_fields(child)
    return value


def normalize_matching_rows(value: Any) -> list[list[str]]:
    """Validate the UI/persisted matching rows and return a safe copy."""
    if not isinstance(value, list):
        return [["name", "version"], ["archive_filename"]]
    rows: list[list[str]] = []
    for raw_row in value:
        if not isinstance(raw_row, list):
            continue
        row: list[str] = []
        for item in raw_row[:len(MATCH_FILTERS)]:
            key = str(item or "").strip().casefold()
            if key == "name_version":
                for expanded in ("name", "version"):
                    if expanded not in row:
                        row.append(expanded)
            elif key in MATCH_FILTERS and key not in row:
                row.append(key)
        if row:
            rows.append(row)
    return rows or [["name", "version"], ["archive_filename"]]


def _normal_text(value: Any) -> str:
    return re.sub(r"\s+", " ", strip_mod_name_version_suffix(value)).casefold()


def _normalized_game_id(value: Any) -> str | None:
    """Normalize MO2 Nexus domains and Vortex IDs to the same game key."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return str(identity_from_mo2(text).vortex_id or "").strip().casefold() or None
    except (TypeError, ValueError):
        return text.casefold()


def _record_game_id(record: Any) -> str | None:
    """Read a mod record's game identity from explicit provenance fields."""
    if not isinstance(record, dict):
        return None
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    for value in (
        record.get("gameId"), identifiers.get("gameId"), other.get("gameId"),
        vortex.get("gameId"), provenance.get("gameId"), metadata.get("gameId"),
    ):
        normalized = _normalized_game_id(value)
        if normalized:
            return normalized
    return None


def _positive_id(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return text if int(text) > 0 else None
    except (TypeError, ValueError):
        return None


def _normalized_md5(value: Any) -> str | None:
    """Return a validated lowercase archive MD5, never an arbitrary token."""
    text = str(value or "").strip().casefold()
    return text if re.fullmatch(r"[0-9a-f]{32}", text) else None


def _archive_identity(file_name: Any, declared_format: Any = None) -> tuple[str, str] | None:
    if not isinstance(file_name, str) or not file_name.strip():
        return None
    basename = Path(file_name.strip().replace("\\", "/")).name
    extension = Path(basename).suffix.lstrip(".").casefold()
    fmt = str(declared_format or extension).strip().lstrip(".").casefold()
    if not basename or not extension or not fmt or fmt != extension:
        return None
    return basename.casefold(), fmt


class ModMatchingContext:
    """A short-lived index shared by every matching interface in one transfer.

    Target metadata is read/normalized once by ``add_target``. Every transfer
    path, including rule translation, calls the same ``find_candidates`` method.
    Rule descriptors are field extraction only and never implement a second
    candidate-resolution strategy. The context is scoped to one transfer.
    """

    def __init__(
        self, matching_rows: Any, logger: logging.Logger | None = None, *, game_id: Any = None,
    ) -> None:
        self.rows = normalize_matching_rows(matching_rows)
        self.logger = logger
        # Every catalog built for a profile transfer is already game-scoped.
        # Keep that scope explicit so Nexus file IDs are compared as gameId+fileId.
        self.game_id = _normalized_game_id(game_id)
        self.last_identity_resolution: str = "configured_matching_rows"
        self.last_identity_disambiguation: dict[str, Any] | None = None
        self._targets: dict[str, dict[str, Any]] = {}
        self._target_order: list[str] = []
        self._target_order_index: dict[str, int] = {}
        self._name_index: dict[str, set[str]] = {}
        self._version_index: dict[tuple[Any, ...], set[str]] = {}
        self._archive_index: dict[tuple[str, str], set[str]] = {}
        self._nexus_index: dict[str, set[str]] = {}
        self._file_index: dict[str, set[str]] = {}
        # Nexus file IDs are only globally unique inside their game.  This
        # composite index supports an automatic identity pass independently
        # of the user's configurable matching rows.
        self._game_file_index: dict[tuple[str, str], set[str]] = {}
        self._vortex_mod_id_index: dict[str, set[str]] = {}
        # The Vortex rule reference ID is opt-in. It is not read at all unless
        # the user explicitly selected the Vortex Mod ID filter in Mod Matching.
        self._vortex_mod_id_selected = any("vortex_mod_id" in row for row in self.rows)
        self.last_match_row: int | None = None
        self.last_match_filters: list[str] | None = None
        self.last_ambiguous: bool = False
        self.last_outcome: str = "not_evaluated"
        self.last_row_diagnostics: list[dict[str, Any]] = []
        self.last_row_filter_candidate_keys: list[dict[str, set[str]]] = []
        self.last_candidate_diagnostics: list[dict[str, Any]] = []
        # Exact public result from the most recent find_candidates() call.
        # Kept separately from diagnostics so callers can log the real return
        # value without rebuilding or repeating the matching decision.
        self.last_candidate_result: list[tuple[str, Any]] = []
        # Full candidate group for an ambiguous result. It is diagnostic-only:
        # callers must not treat it as a successful mapping unless a separate,
        # strict duplicate-identity check explicitly consolidates the group.
        self.last_ambiguous_candidates: list[tuple[str, Any]] = []
        self.last_source_matching_fields: dict[str, Any] = {}
        # Per-call identity-use trace.  Availability of an ID is not the same
        # as actually consulting it during candidate resolution.
        self._last_automatic_identity_fields: set[str] = set()
        self.last_rule_descriptor_diagnostics: dict[str, Any] = {}
        self._last_source_game_id: str | None = None
        self._last_source_file_id: str | None = None

    @property
    def target_count(self) -> int:
        return len(self._targets)

    def _index_add(self, index: dict[Any, set[str]], index_key: Any, target_key: str) -> None:
        if index_key is not None:
            index.setdefault(index_key, set()).add(target_key)

    def _index_remove(self, index: dict[Any, set[str]], index_key: Any, target_key: str) -> None:
        if index_key is None:
            return
        values = index.get(index_key)
        if values is not None:
            values.discard(target_key)
            if not values:
                index.pop(index_key, None)

    def _remove_target_from_indexes(self, target_key: str, entry: dict[str, Any]) -> None:
        for name in entry.get("names", set()):
            self._index_remove(self._name_index, name, target_key)
        target_version_key = version_key(entry.get("version"))
        if target_version_key is not None:
            self._index_remove(self._version_index, target_version_key, target_key)
        self._index_remove(self._archive_index, entry.get("archive"), target_key)
        self._index_remove(self._nexus_index, entry.get("nexus_mod_id"), target_key)
        self._index_remove(self._file_index, entry.get("file_id"), target_key)
        game_file_key = (entry.get("game_id"), entry.get("file_id"))
        if all(game_file_key):
            self._index_remove(self._game_file_index, game_file_key, target_key)
        if self._vortex_mod_id_selected:
            self._index_remove(self._vortex_mod_id_index, entry.get("vortex_mod_id"), target_key)

    def remove_target(self, target_key: Any) -> bool:
        """Remove a target from the live matching indexes without rebuilding the catalog."""
        key = str(target_key or "").strip()
        entry = self._targets.pop(key, None)
        if entry is None:
            return False
        self._remove_target_from_indexes(key, entry)
        # Keep the original order slot as a stable diagnostic index. Removed
        # keys are no longer reachable through any index or candidate result.
        return True

    def _add_target_to_indexes(self, target_key: str, entry: dict[str, Any]) -> None:
        for name in entry["names"]:
            self._index_add(self._name_index, name, target_key)
        target_version_key = version_key(entry.get("version"))
        if target_version_key is not None:
            self._index_add(self._version_index, target_version_key, target_key)
        self._index_add(self._archive_index, entry.get("archive"), target_key)
        self._index_add(self._nexus_index, entry.get("nexus_mod_id"), target_key)
        self._index_add(self._file_index, entry.get("file_id"), target_key)
        game_file_key = (entry.get("game_id"), entry.get("file_id"))
        if all(game_file_key):
            self._index_add(self._game_file_index, game_file_key, target_key)
        if self._vortex_mod_id_selected:
            self._index_add(self._vortex_mod_id_index, entry.get("vortex_mod_id"), target_key)

    def add_target(
        self,
        key: Any,
        payload: Any,
        *,
        name_aliases: Any,
        version: Any = None,
        archive_file_name: Any = None,
        archive_format: Any = None,
        nexus_mod_id: Any = None,
        file_id: Any = None,
        file_md5: Any = None,
        vortex_mod_id: Any = None,
        field_sources: dict[str, Any] | None = None,
        game_id: Any = None,
        file_is_primary: bool | None = None,
        primary_file_source: str | None = None,
    ) -> None:
        """Add/update one already-read target record in the shared catalog."""
        target_key = str(key or "").strip()
        if not target_key:
            return
        names = name_aliases if isinstance(name_aliases, (list, tuple, set, frozenset)) else [name_aliases]
        name_values = [strip_mod_name_version_suffix(value) for value in names
                       if strip_mod_name_version_suffix(value)]
        normalized_names = {_normal_text(value) for value in name_values if _normal_text(value)}
        archive_identity = _archive_identity(archive_file_name, archive_format)
        entry = {
            "key": target_key,
            "payload": payload,
            "names": normalized_names,
            "name_values": name_values,
            "version": str(version or "").strip(),
            "archive": archive_identity,
            "archive_file_name": (Path(str(archive_file_name).replace("\\", "/")).name
                                  if archive_file_name else ""),
            "archive_format": (archive_identity[1] if archive_identity else
                               str(archive_format or "").strip().lstrip(".").casefold() or None),
            "nexus_mod_id": _positive_id(nexus_mod_id),
            "file_id": _positive_id(file_id),
            "file_md5": _normalized_md5(file_md5),
            "file_is_primary": file_is_primary if isinstance(file_is_primary, bool) else None,
            "primary_file_source": str(primary_file_source or "").strip() or None,
            "game_id": _normalized_game_id(game_id) or self.game_id,
            # Keep the raw value for diagnostics even when the optional filter is
            # not selected. The value is indexed/used only when explicitly chosen.
            "vortex_mod_id": str(vortex_mod_id or "").strip() or None,
            "field_sources": dict(field_sources or {}),
        }
        previous = self._targets.get(target_key)
        if previous is not None:
            self._remove_target_from_indexes(target_key, previous)
        else:
            self._target_order_index[target_key] = len(self._target_order)
            self._target_order.append(target_key)
        self._targets[target_key] = entry
        self._add_target_to_indexes(target_key, entry)

    def add_vortex_targets(
        self, mods: dict[str, Any], downloads: dict[str, Any] | None = None,
        *, include_unlinked_downloads: bool = False,
    ) -> None:
        """Index Vortex mods and, when explicitly requested, unlinked downloads.

        Installed mod records always remain the primary target type. Unlinked
        download records can be added as download-only candidates to the same
        ModMatchingContext for MO2 -> Vortex matching; the caller must keep
        those candidates distinct from installed mods when applying a match.
        The opt-in avoids exposing historical downloads as dependency endpoints
        in unrelated matching contexts.

        Field precedence mirrors ``vortex_state_to_export`` and reads nested
        ``modInfo.meta`` fallbacks retained in Vortex manifests so both
        directions expose the same six-field schema.
        """
        mods = mods if isinstance(mods, dict) else {}
        downloads = downloads if isinstance(downloads, dict) else {}
        for key, value in mods.items():
            if not isinstance(value, dict):
                continue
            attrs = value.get("attributes") if isinstance(value.get("attributes"), dict) else {}
            archive_id = value.get("archiveId") or attrs.get("archiveId")
            download = downloads.get(str(archive_id)) if archive_id is not None else None
            download = download if isinstance(download, dict) else {}
            download_info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
            download_attrs = download.get("attributes") if isinstance(download.get("attributes"), dict) else {}
            download_meta = download_info.get("meta") if isinstance(download_info.get("meta"), dict) else {}
            download_details = download_meta.get("details") if isinstance(download_meta.get("details"), dict) else {}
            identifiers = value.get("identifiers") if isinstance(value.get("identifiers"), dict) else {}
            identifier_other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
            objects = [
                ("mod", value), ("attributes", attrs), ("download", download),
                ("download.modInfo", download_info), ("download.attributes", download_attrs),
            ]

            def first_field(fields: tuple[str, ...]) -> tuple[Any, str | None]:
                for path, item in objects:
                    for field in fields:
                        candidate = item.get(field)
                        if candidate not in (None, ""):
                            return candidate, f"Vortex {path}.{field}"
                return None, None

            def append_alias(target: list[str], candidate: Any) -> None:
                text = str(candidate or "").strip()
                if text and text not in target:
                    target.append(text)

            # Same display-name precedence as vortex_state_to_export(), while
            # retaining alternate native names as aliases for the Name filter.
            name_aliases: list[str] = []
            custom_name = attrs.get("customFileName")
            custom_name_source = "Vortex attributes.customFileName" if custom_name not in (None, "") else None
            if custom_name in (None, ""):
                custom_name = value.get("customFileName")
                custom_name_source = "Vortex mod.customFileName" if custom_name not in (None, "") else None
            append_alias(name_aliases, custom_name)
            custom_alias, custom_alias_source = first_field(("customName",))
            append_alias(name_aliases, custom_alias)
            # The export reads modName/name/title from attributes before the
            # root mod object (unlike other Vortex fields). Keep the target
            # index's priority identical, but retain all alternate aliases.
            display_alias = None
            display_alias_source = None
            display_objects = [
                ("attributes", attrs), ("mod", value), ("download.modInfo", download_info),
                ("download.attributes", download_attrs), ("download", download),
            ]
            for path, item in display_objects:
                for field in ("modName", "name", "title"):
                    candidate = item.get(field)
                    if candidate not in (None, ""):
                        append_alias(name_aliases, candidate)
                        if display_alias is None:
                            display_alias = candidate
                            display_alias_source = f"Vortex {path}.{field}"
            logical_name = None
            logical_name_source = None
            for path, item in display_objects:
                candidate = item.get("logicalFileName")
                if candidate not in (None, ""):
                    append_alias(name_aliases, candidate)
                    if logical_name is None:
                        logical_name = candidate
                        logical_name_source = f"Vortex {path}.logicalFileName"
            metadata_name = download_meta.get("modName")
            append_alias(name_aliases, metadata_name)
            primary_name_source = (custom_name_source or
                                   (custom_alias_source if custom_alias not in (None, "") else None) or
                                   (display_alias_source if display_alias not in (None, "") else None) or
                                   (logical_name_source if logical_name not in (None, "") else None) or
                                   ("Vortex download.modInfo.meta.modName" if metadata_name not in (None, "") else None))

            version, version_source = first_field(("version", "modVersion"))
            if version in (None, "") and download_meta.get("fileVersion") not in (None, ""):
                version = download_meta.get("fileVersion")
                version_source = "Vortex download.modInfo.meta.fileVersion"

            # For Archive Filename use the concrete linked download path first.
            # Mod attributes can contain stale/source-side filenames, whereas
            # localPath identifies the archive Vortex actually registered.
            archive_name = None
            archive_source = None
            if download.get("localPath") not in (None, ""):
                archive_name = download.get("localPath")
                archive_source = "Vortex download.localPath"
            elif download_meta.get("fileName") not in (None, ""):
                archive_name = download_meta.get("fileName")
                archive_source = "Vortex download.modInfo.meta.fileName"
            else:
                archive_name, archive_source = first_field(("archiveName", "modFilename", "fileName", "filename"))
            if archive_name not in (None, ""):
                archive_name = Path(str(archive_name).replace("\\", "/")).name

            nexus_id, nexus_source = first_field(("nexusModId", "modId", "nexusID"))
            if nexus_id in (None, ""):
                nested_id = identifiers.get("nexusModId") or identifiers.get("modId")
                if nested_id not in (None, ""):
                    nexus_id, nexus_source = nested_id, "Vortex mod.identifiers.nexusModId"
            if nexus_id in (None, "") and download_details.get("modId") not in (None, ""):
                nexus_id, nexus_source = download_details.get("modId"), "Vortex download.modInfo.meta.details.modId"

            file_id, file_source = first_field(("nexusFileId", "fileId", "fileID"))
            if file_id in (None, ""):
                nested_file_id = identifiers.get("nexusFileId") or identifiers.get("fileId")
                if nested_file_id not in (None, ""):
                    file_id, file_source = nested_file_id, "Vortex mod.identifiers.nexusFileId"
            if file_id in (None, "") and download_details.get("fileId") not in (None, ""):
                file_id, file_source = download_details.get("fileId"), "Vortex download.modInfo.meta.details.fileId"

            file_format = (Path(str(archive_name or "")).suffix.lstrip(".")
                           or attrs.get("fileFormat") or download_attrs.get("fileFormat") or None)
            self.add_target(
                key, value,
                name_aliases=name_aliases,
                version=version,
                archive_file_name=archive_name,
                archive_format=file_format,
                nexus_mod_id=nexus_id,
                file_id=file_id,
                vortex_mod_id=key,
                game_id=(value.get("gameId") or identifiers.get("gameId") or identifier_other.get("gameId")
                         or download_details.get("gameId")),
                field_sources={
                    "name": primary_name_source or "Vortex persistent.mods dictionary key (fallback)",
                    "version": version_source,
                    "archive_filename": archive_source,
                    "nexus_mod_id": nexus_source,
                    "file_id": file_source,
                    "vortex_mod_id": "Vortex persistent.mods dictionary key",
                },
            )

        # Unlinked Vortex downloads are valid Mod Matching targets too. They
        # are represented as download-only candidates in this same catalog;
        # the caller must never treat their synthetic keys as installed mods.
        # Downloads already linked to a mod are represented by that mod target
        # above and must not be added twice.
        if not include_unlinked_downloads:
            return

        for archive_id, download in downloads.items():
            if not isinstance(download, dict):
                continue
            installed = download.get("installed") if isinstance(download.get("installed"), dict) else {}
            installed_mod_id = str(installed.get("modId") or "").strip()
            if installed_mod_id:
                continue
            info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
            meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
            details = meta.get("details") if isinstance(meta.get("details"), dict) else {}
            download_attrs = download.get("attributes") if isinstance(download.get("attributes"), dict) else {}
            raw_local_path = str(download.get("localPath") or "").strip()
            archive_name = Path(raw_local_path.replace("\\", "/")).name if raw_local_path else ""
            if not archive_name:
                archive_name = Path(str(meta.get("fileName") or "").replace("\\", "/")).name
            if not archive_name:
                continue

            raw_games = download.get("game") if isinstance(download.get("game"), list) else []
            candidate_game_ids = {
                _normalized_game_id(candidate)
                for candidate in (meta.get("gameId"), details.get("gameId"), installed.get("gameId"), *raw_games)
                if candidate not in (None, "")
            }
            candidate_game_ids.discard(None)
            if self.game_id and self.game_id not in candidate_game_ids:
                # Avoid cross-game reuse when a historical download has no
                # provenance for this title. A match in a different game is
                # never enough to make it a candidate for this destination.
                continue
            candidate_game_id = self.game_id or (next(iter(candidate_game_ids)) if len(candidate_game_ids) == 1 else None)

            name_aliases: list[str] = []
            for candidate in (
                meta.get("modName"), meta.get("logicalFileName"),
                details.get("name"), download_attrs.get("modName"),
                download_attrs.get("name"),
            ):
                value_text = str(candidate or "").strip()
                if value_text and value_text not in name_aliases:
                    name_aliases.append(value_text)
            version = meta.get("fileVersion") or download_attrs.get("version") or download_attrs.get("modVersion")
            nexus_mod_id = details.get("modId") or meta.get("modId")
            file_id = details.get("fileId") or meta.get("fileId")
            file_format = Path(archive_name).suffix.lstrip(".") or None
            attributes = {
                "customFileName": meta.get("logicalFileName") or meta.get("modName") or archive_name,
                "modName": meta.get("modName") or meta.get("logicalFileName") or archive_name,
                "version": version,
                "fileName": archive_name,
                "fileFormat": file_format,
                "modId": nexus_mod_id,
                "fileId": file_id,
                "fileMD5": download.get("fileMD5") or meta.get("fileMD5"),
                "fileSize": download.get("size") or meta.get("fileSizeBytes"),
            }
            payload = {
                "id": f"mvtb-download:{archive_id}",
                "name": attributes["modName"],
                "version": version,
                "gameId": candidate_game_id,
                "archiveId": str(archive_id),
                "mvtbTargetType": "download_only",
                "mvtbDownloadArchiveId": str(archive_id),
                "attributes": attributes,
                "identifiers": {
                    "gameId": candidate_game_id,
                    "nexusModId": nexus_mod_id,
                    "nexusFileId": file_id,
                },
                "archive": {"fileName": archive_name, "format": file_format},
                "installationPath": None,
                "state": "downloaded",
            }
            self.add_target(
                f"mvtb-download:{archive_id}", payload,
                # Keep the real download metadata indexed so multi-field AND
                # rows can evaluate every field the user selected. The matcher
                # below additionally requires Archive Filename to be present
                # in the specific matching row for every download-only target.
                name_aliases=name_aliases,
                version=version,
                archive_file_name=archive_name,
                archive_format=file_format,
                nexus_mod_id=nexus_mod_id,
                file_id=file_id,
                file_md5=download.get("fileMD5") or meta.get("fileMD5"),
                vortex_mod_id=None,
                game_id=candidate_game_id,
                field_sources={
                    "name": "Vortex persistent.downloads.files.*.modInfo.meta.modName/logicalFileName",
                    "version": "Vortex persistent.downloads.files.*.modInfo.meta.fileVersion",
                    "archive_filename": "Vortex persistent.downloads.files.*.localPath",
                    "nexus_mod_id": "Vortex persistent.downloads.files.*.modInfo.meta.details.modId",
                    "file_id": "Vortex persistent.downloads.files.*.modInfo.meta.details.fileId",
                    "vortex_mod_id": None,
                },
            )

    def _download_only_duplicates_installed_target(
        self, download_key: str, installed_key: str,
    ) -> bool:
        """Whether an unlinked download is only a duplicate representation of an installed mod.

        Vortex can retain an unlinked download row for a file that is already
        represented by an installed mod row (for example after duplicate or
        renamed downloads). Such a row must not become a second destination
        mod candidate when both rows describe the same canonical Nexus file.
        This is candidate de-duplication only: it never creates a match without
        at least one configured row having matched the installed candidate.
        """
        download_entry = self._targets.get(download_key)
        installed_entry = self._targets.get(installed_key)
        if not isinstance(download_entry, dict) or not isinstance(installed_entry, dict):
            return False
        download_payload = download_entry.get("payload")
        installed_payload = installed_entry.get("payload")
        if not isinstance(download_payload, dict) or not isinstance(installed_payload, dict):
            return False
        if download_payload.get("mvtbTargetType") != "download_only":
            return False
        if installed_payload.get("mvtbTargetType") == "download_only":
            return False

        installed_attributes = installed_payload.get("attributes") if isinstance(installed_payload.get("attributes"), dict) else {}
        installed_archive_id = (
            installed_payload.get("archiveId") or installed_attributes.get("archiveId")
        )
        if not str(installed_archive_id or "").strip():
            # Keep the download-only candidate available when the installed row
            # cannot prove it already owns a reusable Vortex archive link.
            return False

        # Nexus file IDs are scoped by game and Nexus Mod ID. Requiring all
        # three prevents a reused file number from collapsing unrelated mods.
        identity_fields = ("game_id", "nexus_mod_id", "file_id")
        for field in identity_fields:
            download_value = str(download_entry.get(field) or "").strip().casefold()
            installed_value = str(installed_entry.get(field) or "").strip().casefold()
            if not download_value or not installed_value or download_value != installed_value:
                return False

        # When both records carry content/name evidence, contradictions keep
        # both candidates visible rather than guessing that they are duplicates.
        download_md5 = str(download_entry.get("file_md5") or "").strip().casefold()
        installed_md5 = str(installed_entry.get("file_md5") or "").strip().casefold()
        if download_md5 and installed_md5 and download_md5 != installed_md5:
            return False
        # Do not require equal local archive filenames here: Vortex may append
        # a collision suffix such as ".1" to the installed copy while the
        # unlinked download keeps the original filename. The full game+mod+file
        # identity above is the canonical file key; a contradictory MD5, when
        # available on both rows, is still treated as a hard conflict.
        return True

    @staticmethod
    def _source_vortex_mod_id(record: dict[str, Any]) -> str | None:
        """Return the Vortex key stored on a source descriptor, when available."""
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
        identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
        other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        trace = record.get("mvtbMatchingTrace") if isinstance(record.get("mvtbMatchingTrace"), dict) else {}
        trace_fields = trace.get("sourceFields") if isinstance(trace.get("sourceFields"), dict) else {}
        trace_vortex = trace_fields.get("vortex_mod_id") if isinstance(trace_fields.get("vortex_mod_id"), dict) else {}
        bridge = extensions.get("transferBridge") if isinstance(extensions.get("transferBridge"), dict) else {}
        matching_identity = bridge.get("matchingIdentity") if isinstance(bridge.get("matchingIdentity"), dict) else {}
        value = (matching_identity.get("vortex_mod_id")
                 or identifiers.get("vortexModKey") or vortex.get("vortexModKey")
                 or provenance.get("vortexModKey") or other.get("vortexModKey")
                 or metadata.get("vortexModKey") or trace_vortex.get("value"))
        text = str(value or "").strip()
        return text or None

    def add_vortex_manifest_targets(self, mods: dict[str, Any]) -> None:
        """Index normalized Vortex export records with their original field paths."""
        if not isinstance(mods, dict):
            return
        for key, record in mods.items():
            if not isinstance(record, dict):
                continue
            extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
            vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
            attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
            download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
            mod_info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
            download_meta = mod_info.get("meta") if isinstance(mod_info.get("meta"), dict) else {}
            details = download_meta.get("details") if isinstance(download_meta.get("details"), dict) else {}
            archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
            identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
            identifier_other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}

            name_aliases: list[str] = []
            name_source = None
            for candidate, source in (
                (attrs.get("customFileName"), "manifest.extensions.vortex.modAttributes.customFileName"),
                (record.get("name"), "manifest.name"),
                (attrs.get("customName"), "manifest.extensions.vortex.modAttributes.customName"),
                (attrs.get("modName"), "manifest.extensions.vortex.modAttributes.modName"),
                (attrs.get("name"), "manifest.extensions.vortex.modAttributes.name"),
                (attrs.get("logicalFileName"), "manifest.extensions.vortex.modAttributes.logicalFileName"),
                (download_meta.get("modName"), "manifest.extensions.vortex.downloadMetadata.modInfo.meta.modName"),
            ):
                text = str(candidate or "").strip()
                if text and text not in name_aliases:
                    name_aliases.append(text)
                if text and name_source is None:
                    name_source = source

            version = record.get("version") or attrs.get("version") or download_meta.get("fileVersion")
            version_source = (
                "manifest.version" if record.get("version") not in (None, "") else
                "manifest.extensions.vortex.modAttributes.version" if attrs.get("version") not in (None, "") else
                "manifest.extensions.vortex.downloadMetadata.modInfo.meta.fileVersion" if download_meta.get("fileVersion") not in (None, "") else None
            )
            archive_name = (archive.get("fileName") or attrs.get("fileName")
                            or download.get("fileName") or download_meta.get("fileName"))
            archive_source = (
                "manifest.archive.fileName" if archive.get("fileName") not in (None, "") else
                "manifest.extensions.vortex.modAttributes.fileName" if attrs.get("fileName") not in (None, "") else
                "manifest.extensions.vortex.downloadMetadata.fileName" if download.get("fileName") not in (None, "") else
                "manifest.extensions.vortex.downloadMetadata.modInfo.meta.fileName" if download_meta.get("fileName") not in (None, "") else None
            )
            archive_format = archive.get("format") or attrs.get("fileFormat")
            nexus_id = identifiers.get("nexusModId") or attrs.get("modId") or details.get("modId")
            nexus_source = (
                "manifest.identifiers.nexusModId" if identifiers.get("nexusModId") not in (None, "") else
                "manifest.extensions.vortex.modAttributes.modId" if attrs.get("modId") not in (None, "") else
                "manifest.extensions.vortex.downloadMetadata.modInfo.meta.details.modId" if details.get("modId") not in (None, "") else None
            )
            file_id = identifiers.get("nexusFileId") or attrs.get("fileId") or details.get("fileId")
            file_source = (
                "manifest.identifiers.nexusFileId" if identifiers.get("nexusFileId") not in (None, "") else
                "manifest.extensions.vortex.modAttributes.fileId" if attrs.get("fileId") not in (None, "") else
                "manifest.extensions.vortex.downloadMetadata.modInfo.meta.details.fileId" if details.get("fileId") not in (None, "") else None
            )
            file_md5 = (attrs.get("fileMD5") or download.get("fileMD5")
                        or download_meta.get("fileMD5") or details.get("fileMD5"))
            file_md5_source = (
                "manifest.extensions.vortex.modAttributes.fileMD5" if attrs.get("fileMD5") not in (None, "") else
                "manifest.extensions.vortex.downloadMetadata.fileMD5" if download.get("fileMD5") not in (None, "") else
                "manifest.extensions.vortex.downloadMetadata.modInfo.meta.fileMD5" if download_meta.get("fileMD5") not in (None, "") else
                "manifest.extensions.vortex.downloadMetadata.modInfo.meta.details.fileMD5" if details.get("fileMD5") not in (None, "") else None
            )
            page_requirements = record.get("nexusModPageRequirements")
            page_requirements = page_requirements if isinstance(page_requirements, dict) else {}
            primary_lookup_done = page_requirements.get("primaryFileLookupStatus") == "fetched"
            primary_file_ids = {
                str(value).strip() for value in page_requirements.get("primaryFileIds", [])
                if str(value or "").strip()
            } if isinstance(page_requirements.get("primaryFileIds"), list) else set()
            file_is_primary = (str(file_id).strip() in primary_file_ids) if primary_lookup_done and file_id not in (None, "") else None
            primary_file_source = (
                "Nexus GraphQL modFiles.primary via nexusModPageRequirements.primaryFileIds"
                if primary_lookup_done else None
            )
            vortex_key = self._source_vortex_mod_id(record) or str(key)
            self.add_target(
                key, record,
                name_aliases=name_aliases,
                version=version,
                archive_file_name=archive_name,
                archive_format=archive_format,
                nexus_mod_id=nexus_id,
                file_id=file_id,
                file_md5=file_md5,
                vortex_mod_id=vortex_key,
                game_id=(record.get("gameId") or identifiers.get("gameId") or identifier_other.get("gameId")
                         or details.get("gameId")),
                field_sources={
                    "name": name_source,
                    "version": version_source,
                    "archive_filename": archive_source,
                    "nexus_mod_id": nexus_source,
                    "file_id": file_source,
                    "file_md5": file_md5_source,
                    "vortex_mod_id": "manifest.extensions.vortex provenance/identifiers.other.vortexModKey or manifest record key",
                },
                file_is_primary=file_is_primary,
                primary_file_source=primary_file_source,
            )

    @staticmethod
    def _rule_reference_named_containers(rule: Any) -> list[tuple[str, dict[str, Any]]]:
        """Return rule metadata containers with their original field paths."""
        if not isinstance(rule, dict):
            return []
        payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
        reference = payload.get("reference") if isinstance(payload, dict) else None
        if isinstance(reference, (str, int)):
            reference = {"id": reference}
        candidates = (
            ("rule.reference.mvtbTargetDescriptor", reference.get("mvtbTargetDescriptor") if isinstance(reference, dict) else None),
            ("rule.reference", reference),
            ("rule.reference.attributes", reference.get("attributes") if isinstance(reference, dict) else None),
            ("rule.reference.modAttributes", reference.get("modAttributes") if isinstance(reference, dict) else None),
            ("rule.reference.metadata", reference.get("metadata") if isinstance(reference, dict) else None),
            ("rule.attributes", payload.get("attributes") if isinstance(payload, dict) else None),
            ("rule.modAttributes", payload.get("modAttributes") if isinstance(payload, dict) else None),
            ("rule.metadata", payload.get("metadata") if isinstance(payload, dict) else None),
            ("rule.rule", payload),
            ("rule", rule),
        )
        result: list[tuple[str, dict[str, Any]]] = []
        seen: set[int] = set()
        for path, candidate in candidates:
            if isinstance(candidate, dict) and id(candidate) not in seen:
                seen.add(id(candidate))
                result.append((path, candidate))
        return result

    @staticmethod
    def _rule_reference_containers(rule: Any) -> list[dict[str, Any]]:
        """Compatibility view of reference metadata containers."""
        return [value for _path, value in ModMatchingContext._rule_reference_named_containers(rule)]

    def _plain_rule_version_with_source(
        self, containers: list[tuple[str, dict[str, Any]]],
    ) -> tuple[str | None, str | None]:
        for path, container in containers:
            for field in ("version", "fileVersion", "versionMatch"):
                value = container.get(field)
                if not isinstance(value, str) or not value.strip():
                    continue
                candidate = value.strip()
                if candidate.casefold() in {"*", "any"} or any(
                    token in candidate for token in (">", "<", "=", "|", ",", "[", "]", "{", "}")
                ):
                    continue
                return candidate, f"{path}.{field}"
        return None, None

    def rule_descriptor(self, rule: Any) -> tuple[dict[str, Any] | None, str]:
        """Extract all six matcher fields and record the exact source paths.

        The Vortex relationship pointer is visible in diagnostics only when it
        is available from an enriched source descriptor. It is used as a
        matching field only when the optional vortex_mod_id row is selected.
        """
        named_containers = self._rule_reference_named_containers(rule)
        containers = [value for _path, value in named_containers]
        descriptor_metadata_sources: dict[str, Any] = {}
        descriptor_container_path: str | None = None
        for container_path, container in named_containers:
            metadata_sources = container.get("metadataSources")
            if isinstance(metadata_sources, dict):
                descriptor_metadata_sources = metadata_sources
                descriptor_container_path = container_path
                break

        def trace_source(field: str, field_path: str | None) -> dict[str, Any]:
            metadata_source = descriptor_metadata_sources.get(field)
            return {
                "source": (str(metadata_source) if metadata_source not in (None, "") else field_path),
                "descriptorFieldPath": field_path,
                "metadataSourceDescription": metadata_source,
                "descriptorContainerPath": descriptor_container_path,
            }

        if not containers:
            self.last_rule_descriptor_diagnostics = {"state": "missing_rule_reference", "sourceFields": {}}
            return None, "missing_rule_reference"

        def first_text(fields: tuple[str, ...]) -> tuple[str | None, str | None]:
            for container_path, container in named_containers:
                for field in fields:
                    value = container.get(field)
                    if isinstance(value, str) and value.strip():
                        return value.strip(), f"{container_path}.{field}"
            return None, None

        name, name_source = first_text(("customFileName", "modName", "displayName", "name", "title"))
        name = strip_mod_name_version_suffix(name) if name else name
        raw_archive, archive_source = first_text(("fileName", "archiveFileName", "localPath"))
        if not raw_archive:
            for container_path, container in named_containers:
                archive_value = container.get("archive")
                if isinstance(archive_value, dict):
                    candidate = archive_value.get("fileName")
                    if isinstance(candidate, str) and candidate.strip():
                        raw_archive = candidate.strip()
                        archive_source = f"{container_path}.archive.fileName"
                        break
        if not raw_archive:
            logical, logical_source = first_text(("logicalFileName",))
            if logical and Path(logical.replace("\\", "/")).suffix:
                raw_archive, archive_source = logical, logical_source
        if not raw_archive:
            expression, expression_source = first_text(("fileExpression",))
            if expression:
                expression_name = Path(expression.replace("\\", "/")).name
                has_pattern_syntax = any(char in expression_name for char in "*?[]{}|^$()+")
                if not has_pattern_syntax and Path(expression_name).suffix:
                    raw_archive, archive_source = expression_name, expression_source

        archive_name = Path(raw_archive.replace("\\", "/")).name if raw_archive else ""
        version, version_source = self._plain_rule_version_with_source(named_containers)
        archive_record: dict[str, Any] = {}
        if archive_name and Path(archive_name).suffix:
            archive_record = {
                "fileName": archive_name,
                "format": Path(archive_name).suffix.lstrip(".").casefold(),
            }
        identifiers: dict[str, Any] = {}
        identifier_sources: dict[str, str | None] = {"nexus_mod_id": None, "file_id": None, "vortex_mod_id": None}

        def first_identifier(direct_fields: tuple[str, ...], nested_fields: tuple[str, ...]) -> tuple[str | None, str | None]:
            for container_path, container in named_containers:
                for field in direct_fields:
                    value = _positive_id(container.get(field))
                    if value:
                        return value, f"{container_path}.{field}"
                nested = container.get("identifiers") if isinstance(container.get("identifiers"), dict) else {}
                for field in nested_fields:
                    value = _positive_id(nested.get(field))
                    if value:
                        return value, f"{container_path}.identifiers.{field}"
                other = nested.get("other") if isinstance(nested.get("other"), dict) else {}
                if "vortexModKey" in nested_fields:
                    value = str(other.get("vortexModKey") or nested.get("vortexModKey") or "").strip()
                    if value:
                        return value, f"{container_path}.identifiers.other.vortexModKey"
                metadata = container.get("metadata") if isinstance(container.get("metadata"), dict) else {}
                for field in nested_fields:
                    value = _positive_id(metadata.get(field))
                    if value:
                        return value, f"{container_path}.metadata.{field}"
            return None, None

        nexus_id, identifier_sources["nexus_mod_id"] = first_identifier(
            ("nexusModId", "modId"), ("nexusModId", "modId"),
        )
        file_id, identifier_sources["file_id"] = first_identifier(
            ("nexusFileId", "fileId"), ("nexusFileId", "fileId"),
        )
        vortex_id, identifier_sources["vortex_mod_id"] = first_identifier(
            ("vortexModKey",), ("vortexModKey",),
        )
        game_id = None
        game_id_source = None
        for container_path, container in named_containers:
            for field in ("gameId", "gameDomain"):
                normalized = _normalized_game_id(container.get(field))
                if normalized:
                    game_id, game_id_source = normalized, f"{container_path}.{field}"
                    break
            if game_id:
                break
            nested = container.get("identifiers") if isinstance(container.get("identifiers"), dict) else {}
            nested_other = nested.get("other") if isinstance(nested.get("other"), dict) else {}
            for value, field_path in (
                (nested.get("gameId"), f"{container_path}.identifiers.gameId"),
                (nested_other.get("gameId"), f"{container_path}.identifiers.other.gameId"),
            ):
                normalized = _normalized_game_id(value)
                if normalized:
                    game_id, game_id_source = normalized, field_path
                    break
            if game_id:
                break
            metadata = container.get("metadata") if isinstance(container.get("metadata"), dict) else {}
            normalized = _normalized_game_id(metadata.get("gameId"))
            if normalized:
                game_id, game_id_source = normalized, f"{container_path}.metadata.gameId"
                break
        if nexus_id:
            identifiers["nexusModId"] = nexus_id
        if file_id:
            identifiers["nexusFileId"] = file_id
        if game_id:
            identifiers.setdefault("other", {})["gameId"] = game_id

        # reference.id remains an opt-in matcher field. If selected and no
        # enriched target key is available, the native pointer may supply it.
        if self._vortex_mod_id_selected and not vortex_id:
            payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
            reference = payload.get("reference") if isinstance(payload, dict) else None
            if isinstance(reference, (str, int)):
                raw_vortex_id = reference
            else:
                raw_vortex_id = reference.get("id") if isinstance(reference, dict) else None
            vortex_id = str(raw_vortex_id or "").strip() or None
            if vortex_id:
                identifier_sources["vortex_mod_id"] = "rule.reference.id (read because vortex_mod_id filter is selected)"
        if self._vortex_mod_id_selected and vortex_id:
            identifiers.setdefault("other", {})["vortexModKey"] = vortex_id

        # logicalFileName / fileExpression are source-provided descriptive fields.
        # They are used as names only when explicit name fields are absent.
        if not name:
            name, name_source = first_text(("logicalFileName", "fileExpression"))
            if name and any(char in name for char in "*?[]{}|^$()+"):
                name, name_source = None, None

        source_fields = {
            "name": {"value": name, **trace_source("name", name_source)},
            "version": {"value": version, **trace_source("version", version_source)},
            "archive_filename": {
                "value": archive_name or None, "format": archive_record.get("format"),
                **trace_source("archive_filename", archive_source),
            },
            "nexus_mod_id": {
                "value": nexus_id, **trace_source("nexus_mod_id", identifier_sources["nexus_mod_id"]),
            },
            "file_id": {
                "value": file_id, **trace_source("file_id", identifier_sources["file_id"]),
            },
            "vortex_mod_id": {
                "value": vortex_id,
                **trace_source("vortex_mod_id", identifier_sources["vortex_mod_id"]),
                "selected": self._vortex_mod_id_selected,
                "usedForMatching": bool(self._vortex_mod_id_selected and vortex_id),
            },
        }
        self.last_rule_descriptor_diagnostics = {
            "state": "rule_fields_extracted",
            "sourceFields": source_fields,
            "matchingRows": deepcopy(self.rows),
        }

        if not (name or archive_record or version or identifiers):
            self.last_rule_descriptor_diagnostics["state"] = "no_fields_available_for_configured_matching"
            return None, "no_fields_available_for_configured_matching"
        return {
            "id": "rule-reference-descriptor",
            "name": name or "",
            "version": version or "",
            "archive": archive_record,
            "identifiers": identifiers,
            "metadata": {},
            # Trace-only information: find_candidates never reads this field
            # when deciding candidates; it records provenance for the log only.
            "mvtbMatchingTrace": {"sourceFields": source_fields},
        }, "rule_fields_extracted"

    def _candidate_keys_for_filter(
        self, filter_key: str, source_name: str, source_version: str,
        source_archive: tuple[str, str] | None, source_mod_id: str | None, source_file_id: str | None,
        source_vortex_mod_id: str | None, source_game_id: str | None = None,
    ) -> set[str]:
        if filter_key == "name":
            return set(self._name_index.get(source_name, set())) if source_name else set()
        if filter_key == "version":
            if not source_version:
                return set()
            source_version_key = version_key(source_version)
            if source_version_key is not None:
                return set(self._version_index.get(source_version_key, set()))
            return {
                key for key, item in self._targets.items()
                if item.get("version") and versions_compatible(source_version, item.get("version"))
            }
        if filter_key == "archive_filename":
            if source_archive is None:
                return set()
            # Archive-name matching is exact and independent. A version is an
            # additional criterion only when the user also selected Version.
            return set(self._archive_index.get(source_archive, set()))
        if filter_key == "nexus_mod_id":
            return set(self._nexus_index.get(source_mod_id, set())) if source_mod_id else set()
        if filter_key == "file_id":
            if not source_file_id:
                return set()
            if source_game_id:
                return set(self._game_file_index.get((source_game_id, source_file_id), set()))
            return set(self._file_index.get(source_file_id, set()))
        if filter_key == "vortex_mod_id":
            return set(self._vortex_mod_id_index.get(source_vortex_mod_id, set())) if source_vortex_mod_id else set()
        return set()

    def _candidate_diagnostic(
        self, target_key: str, *, active_profile_keys: set[str] | None,
        mapped_target_keys: set[str] | None,
    ) -> dict[str, Any]:
        """Describe all six target fields for diagnostics only."""
        entry = self._targets.get(target_key, {})
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        extensions = payload.get("extensions") if isinstance(payload.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        attrs = payload.get("attributes") if isinstance(payload.get("attributes"), dict) else {}
        if not attrs:
            attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
        archive = payload.get("archive") if isinstance(payload.get("archive"), dict) else {}
        identifiers = payload.get("identifiers") if isinstance(payload.get("identifiers"), dict) else {}
        field_sources = entry.get("field_sources") if isinstance(entry.get("field_sources"), dict) else {}
        selected_fields = {field for row in self.rows for field in row}
        matching_fields = {
            "name": {
                "value": list(entry.get("name_values") or []),
                "selectedForMatching": "name" in selected_fields,
                "source": field_sources.get("name"),
            },
            "version": {
                "value": entry.get("version") or None,
                "selectedForMatching": "version" in selected_fields,
                "source": field_sources.get("version"),
            },
            "archive_filename": {
                "value": entry.get("archive_file_name") or None,
                "format": entry.get("archive_format"),
                "usable": entry.get("archive") is not None,
                "selectedForMatching": "archive_filename" in selected_fields,
                "source": field_sources.get("archive_filename"),
            },
            "nexus_mod_id": {
                "value": entry.get("nexus_mod_id"),
                "selectedForMatching": "nexus_mod_id" in selected_fields,
                "automaticallyUsedForIdentity": "nexus_mod_id" in self._last_automatic_identity_fields,
                "source": field_sources.get("nexus_mod_id"),
            },
            "file_id": {
                "value": entry.get("file_id"),
                "selectedForMatching": "file_id" in selected_fields,
                "automaticallyUsedForIdentity": "file_id" in self._last_automatic_identity_fields,
                "source": field_sources.get("file_id"),
            },
            "vortex_mod_id": {
                "value": entry.get("vortex_mod_id"),
                "selectedForMatching": "vortex_mod_id" in selected_fields,
                "automaticallyUsedForIdentity": "vortex_mod_id" in self._last_automatic_identity_fields,
                "source": field_sources.get("vortex_mod_id"),
            },
        }
        return {
            "key": target_key,
            "name": (entry.get("name_values") or [None])[0],
            "nameAliases": list(entry.get("name_values") or []),
            "customFileName": attrs.get("customFileName"),
            "version": entry.get("version") or payload.get("version"),
            "archiveFileName": (archive.get("fileName") or entry.get("archive_file_name")
                                or attrs.get("fileName")),
            "nexusModId": entry.get("nexus_mod_id") or identifiers.get("nexusModId") or attrs.get("modId"),
            "nexusFileId": entry.get("file_id") or identifiers.get("nexusFileId") or attrs.get("fileId"),
            "gameId": entry.get("game_id"),
            "primary": entry.get("file_is_primary"),
            "primaryFileSource": entry.get("primary_file_source"),
            "vortexModId": entry.get("vortex_mod_id"),
            "matchingFields": matching_fields,
            "fieldSources": deepcopy(field_sources),
            "activeProfileMember": (target_key in active_profile_keys
                                    if active_profile_keys is not None else None),
            "mappedToTarget": (target_key in mapped_target_keys
                               if mapped_target_keys is not None else None),
        }

    def _source_matching_values(self, source_record: dict[str, Any]) -> dict[str, Any]:
        """Return original matching values, using transfer-only identity sidecar first.

        Metadata selection may intentionally remove fields from the package that
        is written to the destination. Profile Transfer keeps a private source
        identity snapshot so the configured matching rows can still locate the
        correct target without re-enabling or persisting unchecked metadata.
        """
        archive = source_record.get("archive") if isinstance(source_record.get("archive"), dict) else {}
        identifiers = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
        other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
        extensions = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
        bridge = extensions.get("transferBridge") if isinstance(extensions.get("transferBridge"), dict) else {}
        identity = bridge.get("matchingIdentity") if isinstance(bridge.get("matchingIdentity"), dict) else {}
        direct_vortex = self._source_vortex_mod_id(source_record)
        values = {
            "name": source_record.get("name"),
            "version": source_record.get("version"),
            "archive_filename": archive.get("fileName"),
            "archive_format": archive.get("format"),
            "nexus_mod_id": identifiers.get("nexusModId"),
            "file_id": identifiers.get("nexusFileId"),
            "vortex_mod_id": (identifiers.get("vortexModKey") or other.get("vortexModKey") or direct_vortex),
        }
        for field in tuple(values):
            if identity.get(field) not in (None, ""):
                values[field] = identity[field]
        # Profile Transfer's Mod metadata checkboxes also control which source
        # values may participate in matching. In particular, do not match a
        # generated placeholder name when Mod Name is unchecked, and do not
        # use a preserved Vortex instance key when IDs are unchecked.
        matching_selection = bridge.get("matchingSelection") if isinstance(bridge.get("matchingSelection"), dict) else {}
        field_groups = {
            "name": "mod_name",
            "version": "version",
            "archive_filename": "archive",
            "archive_format": "archive",
            "nexus_mod_id": "identifiers",
            "file_id": "identifiers",
            "vortex_mod_id": "identifiers",
        }
        for field, selection_key in field_groups.items():
            if selection_key in matching_selection and not bool(matching_selection.get(selection_key)):
                values[field] = None
        return values

    def _source_matching_field_diagnostics(self, source_record: dict[str, Any]) -> dict[str, Any]:
        """Expose the exact six values consumed by find_candidates()."""
        source_fields_meta = source_record.get("mvtbMatchingTrace") if isinstance(source_record.get("mvtbMatchingTrace"), dict) else {}
        source_fields_meta = source_fields_meta.get("sourceFields") if isinstance(source_fields_meta.get("sourceFields"), dict) else {}
        values = self._source_matching_values(source_record)
        values["name"] = strip_mod_name_version_suffix(values.get("name"))
        defaults = {
            "name": "record.name",
            "version": "record.version",
            "archive_filename": "record.archive.fileName",
            "nexus_mod_id": "record.identifiers.nexusModId",
            "file_id": "record.identifiers.nexusFileId",
            "vortex_mod_id": "record.identifiers.other.vortexModKey / preserved Vortex provenance",
        }
        selected = {field for row in self.rows for field in row}
        result: dict[str, Any] = {}
        for field in MATCH_FIELD_ORDER:
            metadata = source_fields_meta.get(field) if isinstance(source_fields_meta.get(field), dict) else {}
            actual_value = values[field]
            metadata_value = metadata.get("value")
            if field == "archive_filename":
                fmt = values.get("archive_format") or (Path(str(actual_value)).suffix.lstrip(".") if actual_value else None)
                usable = _archive_identity(actual_value, fmt) is not None
            else:
                fmt = None
                usable = actual_value not in (None, "")
            result[field] = {
                "label": MATCH_FIELD_LABELS[field],
                "value": actual_value,
                "available": actual_value not in (None, ""),
                "usable": usable,
                "format": fmt,
                "selectedForMatching": field in selected,
                # Automatic identity checks set these flags only at the point
                # where the corresponding lookup is really performed.  This
                # prevents mapping exports from claiming that an ID was used
                # merely because it was present on the source record.
                # This is set only when a configured row is actually evaluated
                # (or when an automatic identity check reads the field).
                # Selection and availability are recorded independently.
                "usedForMatching": False,
                "automaticallyUsedForIdentity": False,
                "source": metadata.get("source") or defaults[field],
                # Expose metadata-only fallbacks without presenting them as
                # values that find_candidates() actually compared.
                "metadataValueOnly": (metadata_value if actual_value in (None, "")
                                      and metadata_value not in (None, "") else None),
            }
        return result

    def target_catalog_field_coverage(self) -> dict[str, Any]:
        """Summarize whether the same six fields are populated on destination records."""
        total = len(self._targets)
        fields: dict[str, Any] = {}
        for field in MATCH_FIELD_ORDER:
            available = 0
            sources: dict[str, int] = {}
            for entry in self._targets.values():
                if field == "name":
                    has_value = bool(entry.get("name_values"))
                elif field == "version":
                    has_value = bool(entry.get("version"))
                elif field == "archive_filename":
                    has_value = bool(entry.get("archive_file_name"))
                elif field == "nexus_mod_id":
                    has_value = bool(entry.get("nexus_mod_id"))
                elif field == "file_id":
                    has_value = bool(entry.get("file_id"))
                else:
                    has_value = bool(entry.get("vortex_mod_id"))
                if has_value:
                    available += 1
                    source = str((entry.get("field_sources") or {}).get(field) or "source_not_tagged")
                    sources[source] = sources.get(source, 0) + 1
            fields[field] = {
                "label": MATCH_FIELD_LABELS[field],
                "available": available,
                "missing": max(0, total - available),
                "sourceBreakdown": sources,
                "selectedForMatching": any(field in row for row in self.rows),
                "automaticallyUsedForIdentity": field == "file_id",
            }
        game_file_identity = sum(
            1 for entry in self._targets.values()
            if entry.get("game_id") and entry.get("file_id")
        )
        return {
            "targetCount": total,
            "fields": fields,
            "gameFileIdentity": {
                "available": game_file_identity,
                "missing": max(0, total - game_file_identity),
                "key": "gameId+fileId",
            },
        }

    def existing_target_comparison_snapshot(self, target_key: Any) -> dict[str, Any] | None:
        """Describe the last configured match attempt against one existing MO2 folder.

        Values come from the same normalized source fields and target catalog
        entries consumed by ``find_candidates_across_rows``. This is diagnostic
        output only and never changes candidate selection.
        """
        key = str(target_key or "").strip()
        entry = self._targets.get(key)
        if not key or not isinstance(entry, dict):
            return None

        source_fields = self.last_source_matching_fields if isinstance(self.last_source_matching_fields, dict) else {}
        def source_value(field: str) -> Any:
            item = source_fields.get(field) if isinstance(source_fields.get(field), dict) else {}
            return item.get("value")
        def source_field_source(field: str) -> Any:
            item = source_fields.get(field) if isinstance(source_fields.get(field), dict) else {}
            return item.get("source")

        target_sources = entry.get("field_sources") if isinstance(entry.get("field_sources"), dict) else {}
        target_names = list(entry.get("name_values") or [])
        return {
            "targetFolderKey": key,
            "vortex": {
                "name": source_value("name"),
                "version": source_value("version"),
                "archiveFilename": source_value("archive_filename"),
                "fieldSources": {
                    "name": source_field_source("name"),
                    "version": source_field_source("version"),
                    "archiveFilename": source_field_source("archive_filename"),
                },
            },
            "mo2": {
                "name": target_names[0] if target_names else key,
                "nameAliases": target_names,
                "version": entry.get("version") or None,
                "archiveFilename": entry.get("archive_file_name") or None,
                "fieldSources": {
                    "name": target_sources.get("name"),
                    "version": target_sources.get("version"),
                    "archiveFilename": target_sources.get("archive_filename"),
                },
            },
            "configuredRows": [
                {
                    "row": item.get("row"),
                    "filters": list(item.get("filters") or []),
                    "targetMatchesEachField": {
                        field: key in candidate_keys.get(field, set())
                        for field in (item.get("filters") or [])
                    },
                    "targetMatchesConfiguredRowIntersection": bool(item.get("filters")) and all(
                        key in candidate_keys.get(field, set())
                        for field in (item.get("filters") or [])
                    ),
                    "survivesIdentityConflictExclusion": key in {
                        str(value) for value in (item.get("candidateKeys") or [])
                    },
                    "identityConflictExcluded": key in {
                        str(value) for value in (item.get("fileIdentityConflictingCandidateKeys") or [])
                    },
                }
                for row_index, item in enumerate(self.last_row_diagnostics)
                if isinstance(item, dict)
                for candidate_keys in [
                    self.last_row_filter_candidate_keys[row_index]
                    if row_index < len(self.last_row_filter_candidate_keys) else {}
                ]
            ],
            "matchingOutcome": self.last_outcome,
            "automaticIdentityShortcutUsed": bool(self._last_automatic_identity_fields),
        }

    def diagnostic_snapshot(self) -> dict[str, Any]:
        """Return the exact last matcher inputs, filter candidates and return values."""
        returned = []
        for target_key, _payload in self.last_candidate_result:
            returned.append(self._candidate_diagnostic(
                target_key, active_profile_keys=None, mapped_target_keys=None,
            ))
        return {
            "matchingFunction": "ModMatchingContext.find_candidates(record)",
            "matchingFieldOrder": list(MATCH_FIELD_ORDER),
            "matchingRows": deepcopy(self.rows),
            "sourceFields": deepcopy(self.last_source_matching_fields),
            "sourceGameId": self._last_source_game_id,
            "sourceFileId": self._last_source_file_id,
            "identityResolution": self.last_identity_resolution,
            "identityDisambiguation": deepcopy(self.last_identity_disambiguation),
            "targetCatalogFieldCoverage": self.target_catalog_field_coverage(),
            "rowDiagnostics": deepcopy(self.last_row_diagnostics),
            "matchingReturn": returned,
            "ambiguousCandidateGroup": [
                {"targetKey": str(key), "candidate": self._candidate_diagnostic(
                    key, active_profile_keys=None, mapped_target_keys=None,
                )}
                for key, _payload in self.last_ambiguous_candidates
            ],
            "lastOutcome": self.last_outcome,
            "matchedRow": self.last_match_row,
            "matchedFilters": deepcopy(self.last_match_filters),
            "ambiguous": bool(self.last_ambiguous),
        }

    def log_dependency_rule_trace(
        self, logger: logging.Logger | None, *, direction: str,
        owner: Any, owner_target: Any = None, rule_type: Any = None,
        relationship_pointer: Any = None, descriptor_state: str | None = None,
        evaluated: bool = True,
    ) -> None:
        """Log all six fields and per-filter target values for one rule reference."""
        active_logger = logger or self.logger
        if active_logger is None:
            return
        if evaluated:
            snapshot = self.diagnostic_snapshot()
        else:
            descriptor_fields = self.last_rule_descriptor_diagnostics.get("sourceFields")
            if not isinstance(descriptor_fields, dict):
                descriptor_fields = {
                    field: {
                        "value": None,
                        "available": False,
                        "usable": False,
                        "selectedForMatching": any(field in row for row in self.rows),
                        "usedForMatching": False,
                        "source": "not read: rule target rejected before descriptor enrichment",
                    }
                    for field in MATCH_FIELD_ORDER
                }
            snapshot = {
                "matchingFunction": "ModMatchingContext.find_candidates(record) not called",
                "matchingFieldOrder": list(MATCH_FIELD_ORDER),
                "matchingRows": deepcopy(self.rows),
                "sourceFields": deepcopy(descriptor_fields),
                "descriptorDiagnostics": deepcopy(self.last_rule_descriptor_diagnostics),
                "targetCatalogFieldCoverage": self.target_catalog_field_coverage(),
                "candidateComparisons": "not_performed",
            }
        payload = {
            "direction": direction,
            "ownerSource": owner,
            "ownerDestination": owner_target,
            "ruleType": rule_type,
            # This identifies the original relationship only; it is never an
            # implicit matching field. See sourceFields.vortex_mod_id.selected.
            "relationshipPointer": relationship_pointer,
            "descriptorState": descriptor_state,
            "vortexModIdFilterSelected": self._vortex_mod_id_selected,
            "matcher": snapshot,
        }
        active_logger.debug(
            "DEPENDENCY-RULE SIX-FIELD MATCH TRACE: %s",
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )

    def find_candidates_across_rows(
        self,
        source_record: dict[str, Any],
        *,
        logger: logging.Logger | None = None,
        target_label: str = "manager",
        allow_automatic_identity: bool = False,
    ) -> list[tuple[str, Any]]:
        """Evaluate every configured OR row and return the union of matches.

        This strict variant is used by both transfer directions when choosing
        an existing destination mod. Filters inside one row are AND; every configured row
        is evaluated as an OR alternative. A target found by any row is retained
        in the union. By default no Nexus/file-ID shortcut or saved Vortex-key
        identity pass is applied; MO2 -> Vortex may explicitly enable the
        validated identity-first path with ``allow_automatic_identity``. When
        multiple targets share a game-scoped File ID, an available Nexus Mod ID
        is used to exclude known cross-mod collisions without stripping or
        rewriting any source name.

        More than one distinct target across all rows is an ambiguity, even if an
        earlier row alone would have produced one result. That prevents a
        weaker fallback row (for example Archive Filename) from being ignored.
        """
        self.last_candidate_result = []
        self.last_ambiguous_candidates = []
        self._last_automatic_identity_fields = set()
        self.last_match_row = None
        self.last_match_filters = None
        self.last_ambiguous = False
        self.last_identity_resolution = "configured_matching_rows_all_alternatives"
        self.last_identity_disambiguation = None
        self.last_row_diagnostics = []
        self.last_row_filter_candidate_keys = []
        self.last_candidate_diagnostics = []
        duplicate_download_to_installed: dict[str, str] = {}
        if not isinstance(source_record, dict):
            self.last_outcome = "source_descriptor_unresolved"
            self.last_source_matching_fields = {}
            return []

        active_logger = logger or self.logger
        self.last_source_matching_fields = self._source_matching_field_diagnostics(source_record)
        matching_values = self._source_matching_values(source_record)
        source_name = strip_mod_name_version_suffix(matching_values.get("name"))
        source_name_key = _normal_text(source_name)
        source_version = str(matching_values.get("version") or "").strip()
        source_archive = _archive_identity(
            matching_values.get("archive_filename"), matching_values.get("archive_format")
        )
        source_mod_id = _positive_id(matching_values.get("nexus_mod_id"))
        source_file_id = _positive_id(matching_values.get("file_id"))
        source_game_id = _record_game_id(source_record) or self.game_id
        self._last_source_game_id = source_game_id
        self._last_source_file_id = source_file_id
        source_vortex_mod_id = (str(matching_values.get("vortex_mod_id") or "").strip() or None)

        def mark_identity_field(field: str) -> None:
            """Record that an available identity field was really queried."""
            if field not in MATCH_FIELD_ORDER:
                return
            diagnostic = self.last_source_matching_fields.get(field)
            if isinstance(diagnostic, dict):
                diagnostic["usedForMatching"] = bool(diagnostic.get("selectedForMatching") or diagnostic.get("available"))
                diagnostic["automaticallyUsedForIdentity"] = bool(diagnostic.get("available"))
            if diagnostic and diagnostic.get("available"):
                self._last_automatic_identity_fields.add(field)

        def mark_configured_field(field: str) -> None:
            """Mark a configured field only when its matching row is evaluated."""
            diagnostic = self.last_source_matching_fields.get(field)
            if isinstance(diagnostic, dict) and diagnostic.get("available"):
                diagnostic["usedForMatching"] = True

        automatic_attempts: list[dict[str, Any]] = []
        if allow_automatic_identity:
            # First consult the preserved native Vortex key, when available.
            # It is accepted only if all overlapping identity fields agree.
            # If a game+file identity exists, it must independently identify
            # exactly this same target; duplicated file identities remain
            # ambiguous and are never resolved by choosing the preserved key.
            key_candidates = (
                set(self._vortex_mod_id_index.get(source_vortex_mod_id, set()))
                if source_vortex_mod_id else set()
            )
            # Vortex persistent.mods keys are the canonical native mod keys.
            if source_vortex_mod_id and source_vortex_mod_id in self._targets:
                key_candidates.add(source_vortex_mod_id)
            if source_vortex_mod_id:
                mark_identity_field("vortex_mod_id")
                if key_candidates and source_mod_id:
                    mark_identity_field("nexus_mod_id")
                if key_candidates and source_file_id:
                    # The File ID is also checked as an overlapping identity
                    # field when the preserved Vortex key is present, even if
                    # no complete gameId+fileId lookup can be performed.
                    mark_identity_field("file_id")
                if not key_candidates:
                    automatic_attempts.append({
                        "method": "preservedVortexModKey",
                        "attempted": True,
                        "sourceVortexModKey": source_vortex_mod_id,
                        "candidateKeys": [],
                        "resolved": False,
                        "reason": "preserved_vortex_mod_key_not_found",
                    })
            key_conflicts: dict[str, list[str]] = {}
            for candidate_key in sorted(key_candidates, key=lambda item: self._target_order_index[item]):
                target_entry = self._targets.get(candidate_key, {})
                conflicts: list[str] = []
                target_game_id = target_entry.get("game_id")
                target_mod_id = target_entry.get("nexus_mod_id")
                target_file_id = target_entry.get("file_id")
                if source_game_id and target_game_id and source_game_id != target_game_id:
                    conflicts.append("game_id")
                if source_mod_id and target_mod_id and source_mod_id != target_mod_id:
                    conflicts.append("nexus_mod_id")
                if source_file_id and target_file_id and source_file_id != target_file_id:
                    conflicts.append("nexus_file_id")
                if conflicts:
                    key_conflicts[candidate_key] = conflicts

            game_file_candidates: set[str] = set()
            raw_game_file_candidates: set[str] = set()
            file_identity_nexus_mod_conflicts: dict[str, list[str]] = {}
            file_identity_unknown_mod_id_candidates: set[str] = set()
            file_identity_exact_mod_id_candidates: set[str] = set()
            if source_game_id and source_file_id:
                mark_identity_field("file_id")
                raw_game_file_candidates = set(
                    self._game_file_index.get((source_game_id, source_file_id), set())
                )
                if source_mod_id and raw_game_file_candidates:
                    mark_identity_field("nexus_mod_id")
                    for candidate_key in raw_game_file_candidates:
                        target_mod_id = self._targets.get(candidate_key, {}).get("nexus_mod_id")
                        if not target_mod_id:
                            file_identity_unknown_mod_id_candidates.add(candidate_key)
                        elif target_mod_id == source_mod_id:
                            file_identity_exact_mod_id_candidates.add(candidate_key)
                        else:
                            file_identity_nexus_mod_conflicts[candidate_key] = ["nexus_mod_id"]

                    # Nexus File IDs are scoped by the game and can collide in
                    # imported/legacy catalogs. When the source Mod ID is also
                    # known, use it to disambiguate candidates sharing the same
                    # game+file pair. Known different Mod IDs are excluded;
                    # candidates missing their Mod ID remain possible and keep
                    # the result ambiguous when an exact-ID candidate exists.
                    if file_identity_exact_mod_id_candidates:
                        game_file_candidates = (
                            set(file_identity_exact_mod_id_candidates)
                            | set(file_identity_unknown_mod_id_candidates)
                        )
                    elif file_identity_unknown_mod_id_candidates:
                        game_file_candidates = set(file_identity_unknown_mod_id_candidates)
                    else:
                        game_file_candidates = set()
                else:
                    game_file_candidates = set(raw_game_file_candidates)

            # A preserved key can be stale after a Vortex-side storage-key
            # change. If the key points at a different record but the exact
            # game+file identity has one unique, internally consistent target,
            # prefer that canonical file identity and retain the stale-key
            # discrepancy in the diagnostics. A repeated numeric File ID is
            # acceptable only when Nexus Mod ID disambiguation leaves one
            # verified candidate; duplicates that remain eligible stay ambiguous.
            if (key_candidates and len(game_file_candidates) == 1
                    and next(iter(game_file_candidates)) not in key_candidates):
                exact_file_key = next(iter(game_file_candidates))
                stale_key_conflicts: dict[str, list[str]] = {}
                for stale_key in key_candidates:
                    stale_entry = self._targets.get(stale_key, {})
                    conflict_fields: list[str] = []
                    if source_game_id and stale_entry.get("game_id") and stale_entry.get("game_id") != source_game_id:
                        conflict_fields.append("game_id")
                    if source_mod_id and stale_entry.get("nexus_mod_id") and stale_entry.get("nexus_mod_id") != source_mod_id:
                        conflict_fields.append("nexus_mod_id")
                    if source_file_id and stale_entry.get("file_id") and stale_entry.get("file_id") != source_file_id:
                        conflict_fields.append("nexus_file_id")
                    stale_key_conflicts[stale_key] = conflict_fields or ["key_does_not_match_exact_game_file_target"]
                automatic_attempts.append({
                    "method": "preservedVortexModKey",
                    "attempted": True,
                    "sourceVortexModKey": source_vortex_mod_id,
                    "candidateKeys": sorted(key_candidates, key=lambda item: self._target_order_index[item]),
                    "resolved": False,
                    "reason": "preserved_key_stale_exact_game_file_identity_available",
                    "identityConflicts": stale_key_conflicts,
                    "staleKeyCandidateDetails": [
                        self._candidate_diagnostic(
                            key, active_profile_keys=None, mapped_target_keys=None,
                        ) for key in sorted(key_candidates, key=lambda item: self._target_order_index[item])[:20]
                    ],
                    "supersededBy": exact_file_key,
                })
                key_candidates = set()

            if key_candidates:
                identity_conflicts = deepcopy(key_conflicts)
                # Exact Vortex key and Nexus file identity must converge on
                # the same record whenever both are available in the target.
                if len(game_file_candidates) > 1:
                    automatic_attempts.append({
                        "method": "preservedVortexModKey+gameId+fileId",
                        "attempted": True,
                        "sourceVortexModKey": source_vortex_mod_id,
                        "sourceGameId": source_game_id,
                        "sourceFileId": source_file_id,
                        "candidateKeys": sorted(game_file_candidates, key=lambda item: self._target_order_index[item]),
                        "preservedKeyCandidateKeys": sorted(key_candidates, key=lambda item: self._target_order_index[item]),
                        "resolved": False,
                        "reason": "duplicate_game_file_identity",
                    })
                    self.last_identity_resolution = "identity_not_unique"
                    self.last_identity_disambiguation = {
                        **deepcopy(automatic_attempts[-1]),
                        "automaticIdentityChecks": deepcopy(automatic_attempts),
                    }
                    self.last_match_row = 0
                    self.last_match_filters = ["vortex_mod_id", "gameId", "file_id"]
                    self.last_ambiguous = True
                    self.last_outcome = "ambiguous_matching_result"
                    self.last_ambiguous_candidates = [
                        (key, self._targets[key]["payload"])
                        for key in sorted(game_file_candidates, key=lambda item: self._target_order_index[item])
                        if key in self._targets
                    ]
                    self.last_row_diagnostics = [{
                        "row": 0,
                        "filters": ["vortex_mod_id", "gameId", "file_id"],
                        "automaticIdentityPass": True,
                        "identityResolution": deepcopy(automatic_attempts[-1]),
                        "identityConflicts": identity_conflicts,
                        "candidateKeys": [item[0] for item in self.last_ambiguous_candidates],
                        "intersectionCandidateCount": len(self.last_ambiguous_candidates),
                        "sourceFields": deepcopy(self.last_source_matching_fields),
                    }]
                    self.last_candidate_result = []
                    self.last_candidate_diagnostics = [
                        self._candidate_diagnostic(key, active_profile_keys=None, mapped_target_keys=None)
                        for key, _payload in self.last_ambiguous_candidates[:20]
                    ]
                    return []

                if game_file_candidates:
                    exact_file_key = next(iter(game_file_candidates))
                    if exact_file_key not in key_candidates:
                        identity_conflicts[exact_file_key] = ["preserved_vortex_key_disagrees_with_game_file_identity"]
                    elif key_conflicts.get(exact_file_key):
                        pass
                    else:
                        key_candidates = {exact_file_key}

                if len(key_candidates) == 1 and not identity_conflicts:
                    target_key = next(iter(key_candidates))
                    identity_result = {
                        "method": "preservedVortexModKey",
                        "attempted": True,
                        "sourceVortexModKey": source_vortex_mod_id,
                        "sourceGameId": source_game_id,
                        "sourceNexusModId": source_mod_id,
                        "sourceFileId": source_file_id,
                        "preservedKeyCandidateKeys": [target_key],
                        "gameFileCandidateKeys": sorted(game_file_candidates, key=lambda item: self._target_order_index[item]),
                        "resolved": True,
                        "reason": "unique_verified_preserved_vortex_mod_key",
                    }
                    automatic_attempts.append(identity_result)
                    self.last_identity_resolution = "preservedVortexModKey"
                    self.last_identity_disambiguation = {
                        **deepcopy(identity_result),
                        "automaticIdentityChecks": deepcopy(automatic_attempts),
                    }
                    self.last_match_row = 0
                    self.last_match_filters = ["vortex_mod_id"]
                    self.last_outcome = "matched"
                    self.last_candidate_result = [(target_key, self._targets[target_key]["payload"])]
                    self.last_row_diagnostics = [{
                        "row": 0,
                        "filters": ["vortex_mod_id"],
                        "automaticIdentityPass": True,
                        "identityResolution": deepcopy(identity_result),
                        "filterCandidateCounts": {"vortex_mod_id": len(key_candidates)},
                        "intersectionCandidateCount": 1,
                        "candidateKeys": [target_key],
                        "sourceFields": deepcopy(self.last_source_matching_fields),
                        "candidates": [self._candidate_diagnostic(
                            target_key, active_profile_keys=None, mapped_target_keys=None,
                        )],
                    }]
                    self.last_candidate_diagnostics = list(self.last_row_diagnostics[0]["candidates"])
                    if active_logger:
                        active_logger.info(
                            "Mod Matching FOUND by verified preserved Vortex key for %s: source=%r target=%r",
                            target_label, source_name, target_key,
                        )
                    return list(self.last_candidate_result)

                if identity_conflicts:
                    identity_result = {
                        "method": "preservedVortexModKey",
                        "attempted": True,
                        "sourceVortexModKey": source_vortex_mod_id,
                        "sourceGameId": source_game_id,
                        "sourceNexusModId": source_mod_id,
                        "sourceFileId": source_file_id,
                        "preservedKeyCandidateKeys": sorted(key_candidates, key=lambda item: self._target_order_index[item]),
                        "gameFileCandidateKeys": sorted(game_file_candidates, key=lambda item: self._target_order_index[item]),
                        "identityConflicts": identity_conflicts,
                        "resolved": False,
                        "reason": "preserved_vortex_key_identity_conflict",
                    }
                    automatic_attempts.append(identity_result)
                    self.last_identity_resolution = "preservedVortexModKey"
                    self.last_identity_disambiguation = {
                        **deepcopy(identity_result),
                        "automaticIdentityChecks": deepcopy(automatic_attempts),
                    }
                    self.last_match_row = 0
                    self.last_match_filters = ["vortex_mod_id"]
                    self.last_outcome = "preserved_vortex_key_identity_conflict"
                    self.last_row_diagnostics = [{
                        "row": 0,
                        "filters": ["vortex_mod_id"],
                        "automaticIdentityPass": True,
                        "identityResolution": deepcopy(identity_result),
                        "identityConflicts": identity_conflicts,
                        "candidateKeys": sorted(key_candidates, key=lambda item: self._target_order_index[item]),
                        "intersectionCandidateCount": len(key_candidates),
                        "sourceFields": deepcopy(self.last_source_matching_fields),
                    }]
                    self.last_candidate_diagnostics = [
                        self._candidate_diagnostic(key, active_profile_keys=None, mapped_target_keys=None)
                        for key in sorted(key_candidates, key=lambda item: self._target_order_index[item])[:20]
                    ]
                    self.last_row_diagnostics[0]["candidates"] = deepcopy(self.last_candidate_diagnostics)
                    if active_logger:
                        active_logger.warning(
                            "Preserved Vortex key conflicts with destination identity for %s: source=%r conflicts=%s",
                            target_label, source_name, identity_conflicts,
                            extra=mod_issue_group_extra(
                                "Vortex identity conflict", [source_name],
                                issue="A preserved Vortex mod key conflicts with destination identity.",
                                details=f"Target: {target_label}; conflicting identity records: {len(identity_conflicts)}.",
                            ),
                        )
                    return []

                # A key may resolve to multiple Vortex records if provenance is
                # duplicated. Do not select one arbitrarily.
                identity_result = {
                    "method": "preservedVortexModKey",
                    "attempted": True,
                    "sourceVortexModKey": source_vortex_mod_id,
                    "preservedKeyCandidateKeys": sorted(key_candidates, key=lambda item: self._target_order_index[item]),
                    "resolved": False,
                    "reason": "identity_not_unique",
                }
                automatic_attempts.append(identity_result)
                self.last_identity_resolution = "preservedVortexModKey"
                self.last_identity_disambiguation = {
                    **deepcopy(identity_result),
                    "automaticIdentityChecks": deepcopy(automatic_attempts),
                }
                self.last_match_row = 0
                self.last_match_filters = ["vortex_mod_id"]
                self.last_ambiguous = True
                self.last_outcome = "ambiguous_matching_result"
                self.last_ambiguous_candidates = [
                    (key, self._targets[key]["payload"])
                    for key in sorted(key_candidates, key=lambda item: self._target_order_index[item])
                    if key in self._targets
                ]
                self.last_row_diagnostics = [{
                    "row": 0, "filters": ["vortex_mod_id"],
                    "automaticIdentityPass": True,
                    "identityResolution": deepcopy(identity_result),
                    "candidateKeys": [item[0] for item in self.last_ambiguous_candidates],
                    "intersectionCandidateCount": len(self.last_ambiguous_candidates),
                    "sourceFields": deepcopy(self.last_source_matching_fields),
                }]
                self.last_candidate_result = []
                return []

            if source_game_id and source_file_id:
                # Include known Mod-ID collisions in the diagnostics even
                # though those records are excluded from the eligible set.
                file_conflicts = deepcopy(file_identity_nexus_mod_conflicts)
                candidate_keys = sorted(game_file_candidates, key=lambda item: self._target_order_index[item])
                conflicting_keys = sorted(file_identity_nexus_mod_conflicts, key=lambda item: self._target_order_index[item])
                raw_candidate_keys = sorted(raw_game_file_candidates, key=lambda item: self._target_order_index[item])
                identity_result = {
                    "method": "gameId+fileId",
                    "attempted": True,
                    "sourceGameId": source_game_id,
                    "sourceNexusModId": source_mod_id,
                    "sourceFileId": source_file_id,
                    "rawCandidateKeys": raw_candidate_keys,
                    "candidateKeys": candidate_keys,
                    "exactNexusModIdCandidateKeys": sorted(
                        file_identity_exact_mod_id_candidates,
                        key=lambda item: self._target_order_index[item],
                    ),
                    "unknownNexusModIdCandidateKeys": sorted(
                        file_identity_unknown_mod_id_candidates,
                        key=lambda item: self._target_order_index[item],
                    ),
                    "nexusModIdConflictingCandidateKeys": conflicting_keys,
                    "identityConflicts": file_conflicts,
                    "resolved": len(game_file_candidates) == 1,
                    "reason": (
                        "unique_game_file_identity_disambiguated_by_nexus_mod_id"
                        if len(game_file_candidates) == 1 and file_identity_nexus_mod_conflicts else
                        "unique_game_file_identity" if len(game_file_candidates) == 1 else
                        "identity_not_unique" if len(game_file_candidates) > 1 else
                        "nexus_mod_id_conflict" if raw_game_file_candidates and file_identity_nexus_mod_conflicts else
                        "no_exact_game_file_identity"
                    ),
                }
                automatic_attempts.append(identity_result)
                if game_file_candidates or (raw_game_file_candidates and file_identity_nexus_mod_conflicts):
                    self.last_identity_resolution = "gameId+fileId"
                    self.last_identity_disambiguation = {
                        **deepcopy(identity_result),
                        "automaticIdentityChecks": deepcopy(automatic_attempts),
                    }
                    self.last_match_row = 0
                    self.last_match_filters = ["gameId", "file_id"]
                    self.last_row_diagnostics = [{
                        "row": 0,
                        "filters": ["gameId", "file_id"],
                        "automaticIdentityPass": True,
                        "identityResolution": deepcopy(identity_result),
                        "filterCandidateCounts": {"gameId+file_id": len(raw_game_file_candidates)},
                        "intersectionCandidateCount": len(game_file_candidates),
                        "candidateKeys": candidate_keys,
                        "rawCandidateKeys": raw_candidate_keys,
                        "identityConflicts": file_conflicts,
                        "nexusModIdConflictingCandidateKeys": conflicting_keys,
                        "sourceFields": deepcopy(self.last_source_matching_fields),
                    }]
                    if len(game_file_candidates) == 1:
                        target_key = next(iter(game_file_candidates))
                        self.last_outcome = "matched"
                        self.last_candidate_result = [(target_key, self._targets[target_key]["payload"])]
                        self.last_row_diagnostics[0]["candidates"] = [self._candidate_diagnostic(
                            target_key, active_profile_keys=None, mapped_target_keys=None,
                        )]
                        self.last_candidate_diagnostics = list(self.last_row_diagnostics[0]["candidates"])
                        if active_logger:
                            active_logger.info(
                                "Mod Matching FOUND by automatic gameId+fileId identity for %s: source=%r target=%r game_id=%r file_id=%r nexus_mod_id=%r",
                                target_label, source_name, target_key, source_game_id, source_file_id, source_mod_id,
                            )
                        return list(self.last_candidate_result)
                    if len(game_file_candidates) > 1:
                        self.last_ambiguous = True
                        self.last_outcome = "ambiguous_matching_result"
                        self.last_ambiguous_candidates = [
                            (key, self._targets[key]["payload"])
                            for key in candidate_keys
                        ]
                        self.last_candidate_result = []
                        self.last_candidate_diagnostics = [
                            self._candidate_diagnostic(key, active_profile_keys=None, mapped_target_keys=None)
                            for key, _payload in self.last_ambiguous_candidates[:20]
                        ]
                        # Keep known conflicting candidates visible beside the
                        # eligible ambiguous candidates for forensic mapping.
                        conflict_diagnostics = [
                            self._candidate_diagnostic(key, active_profile_keys=None, mapped_target_keys=None)
                            for key in conflicting_keys[:20]
                        ]
                        self.last_row_diagnostics[0]["candidates"] = deepcopy(
                            self.last_candidate_diagnostics + conflict_diagnostics
                        )
                        self.last_candidate_diagnostics.extend(conflict_diagnostics)
                        return []
                    self.last_outcome = "nexus_mod_id_conflict"
                    self.last_candidate_diagnostics = [
                        self._candidate_diagnostic(key, active_profile_keys=None, mapped_target_keys=None)
                        for key in conflicting_keys[:20]
                    ]
                    self.last_row_diagnostics[0]["candidates"] = deepcopy(self.last_candidate_diagnostics)
                    return []
            else:
                automatic_attempts.append({
                    "method": "gameId+fileId", "attempted": False,
                    "sourceGameId": source_game_id, "sourceFileId": source_file_id,
                    "resolved": False, "reason": "source_identity_incomplete",
                })

        all_matched_keys: set[str] = set()
        row_matches: dict[str, list[int]] = {}
        file_identity_conflicts_seen: dict[str, list[str]] = {}
        self.last_outcome = "no_configured_matching_row"
        for row_number, filters in enumerate(self.rows, start=1):
            for filter_key in filters:
                mark_configured_field(filter_key)
            candidate_sets = [
                self._candidate_keys_for_filter(
                    filter_key, source_name_key, source_version, source_archive,
                    source_mod_id, source_file_id, source_vortex_mod_id, source_game_id,
                )
                for filter_key in filters
            ]
            self.last_row_filter_candidate_keys.append({
                filter_key: set(candidate_set)
                for filter_key, candidate_set in zip(filters, candidate_sets)
            })
            intersection = set(candidate_sets[0]) if candidate_sets else set()
            for candidate_set in candidate_sets[1:]:
                intersection.intersection_update(candidate_set)
            raw_intersection = set(intersection)
            # A download-only record represents an archive, not an installed
            # Vortex mod. It may become a mod-transfer target only through a
            # configured row that explicitly includes Archive Filename. Other
            # fields in that row still participate normally in the AND match.
            download_only_excluded: set[str] = set()
            if "archive_filename" not in filters:
                for candidate_key in tuple(intersection):
                    candidate_payload = self._targets.get(candidate_key, {}).get("payload")
                    if (isinstance(candidate_payload, dict)
                            and candidate_payload.get("mvtbTargetType") == "download_only"):
                        intersection.discard(candidate_key)
                        download_only_excluded.add(candidate_key)
            row_file_conflicts: dict[str, list[str]] = {}
            if allow_automatic_identity and source_game_id and source_file_id:
                for candidate_key in raw_intersection:
                    target_identity = self._targets.get(candidate_key, {})
                    target_game_id = target_identity.get("game_id")
                    target_file_id = target_identity.get("file_id")
                    if (target_game_id and target_file_id
                            and (target_game_id != source_game_id or target_file_id != source_file_id)):
                        target_mod_id = target_identity.get("nexus_mod_id")
                        conflict_fields = ["gameId+fileId"]
                        if source_mod_id and target_mod_id and source_mod_id != target_mod_id:
                            conflict_fields.append("nexusModId")
                        row_file_conflicts[candidate_key] = conflict_fields
                # One complete, conflicting target is definitively not this
                # source file.  With multiple candidates, keep the full set so
                # the global OR-row ambiguity guard cannot pick a convenient
                # but potentially wrong candidate.
                if len(raw_intersection) == 1 and row_file_conflicts:
                    intersection.difference_update(row_file_conflicts)
                for candidate_key, fields in row_file_conflicts.items():
                    file_identity_conflicts_seen[candidate_key] = fields
            ordered_keys = sorted(intersection, key=lambda item: self._target_order_index[item])
            for key in ordered_keys:
                all_matched_keys.add(key)
                row_matches.setdefault(key, []).append(row_number)
            self.last_row_diagnostics.append({
                "row": row_number,
                "filters": list(filters),
                "filterCandidateCounts": {
                    filter_key: len(candidate_set)
                    for filter_key, candidate_set in zip(filters, candidate_sets)
                },
                "intersectionCandidateCount": len(raw_intersection),
                "downloadOnlyExcludedCandidateCount": len(download_only_excluded),
                "downloadOnlyExcludedCandidateKeys": sorted(
                    download_only_excluded, key=lambda item: self._target_order_index[item],
                ),
                "fileIdentityExcludedCandidateCount": (
                    len(row_file_conflicts) if len(raw_intersection) == 1 else 0
                ),
                "fileIdentityConflictCandidateCount": len(row_file_conflicts),
                "fileIdentityConflictingCandidateKeys": sorted(
                    row_file_conflicts, key=lambda item: self._target_order_index[item],
                ),
                "candidateKeys": ordered_keys,
                "sourceFields": deepcopy(self.last_source_matching_fields),
                "evaluation": "all_configured_OR_rows",
                "automaticIdentityChecks": deepcopy(automatic_attempts),
            })

        ordered_union = sorted(all_matched_keys, key=lambda item: self._target_order_index[item])
        installed_keys = [
            key for key in ordered_union
            if isinstance(self._targets.get(key, {}).get("payload"), dict)
            and self._targets[key]["payload"].get("mvtbTargetType") != "download_only"
        ]
        for candidate_key in ordered_union:
            payload = self._targets.get(candidate_key, {}).get("payload")
            if not isinstance(payload, dict) or payload.get("mvtbTargetType") != "download_only":
                continue
            equivalent_installed = next((
                installed_key for installed_key in installed_keys
                if self._download_only_duplicates_installed_target(candidate_key, installed_key)
            ), None)
            if equivalent_installed:
                duplicate_download_to_installed[candidate_key] = equivalent_installed

        if duplicate_download_to_installed:
            # Remove only duplicate download-only representations. The
            # installed Vortex mod remains the candidate selected by the
            # user's configured rows; a standalone download remains eligible
            # when no equivalent installed record is also matched.
            suppressed = set(duplicate_download_to_installed)
            ordered_union = [key for key in ordered_union if key not in suppressed]
            for row_diagnostic in self.last_row_diagnostics:
                row_candidates = [str(key) for key in row_diagnostic.get("candidateKeys", [])]
                suppressed_here = [key for key in row_candidates if key in suppressed]
                if suppressed_here:
                    row_diagnostic["downloadOnlyDuplicateExcludedCount"] = len(suppressed_here)
                    row_diagnostic["downloadOnlyDuplicateExcludedKeys"] = suppressed_here
                    row_diagnostic["downloadOnlyDuplicateInstalledKeys"] = {
                        key: duplicate_download_to_installed[key] for key in suppressed_here
                    }
                    row_diagnostic["candidateKeys"] = [key for key in row_candidates if key not in suppressed]
            for key in suppressed:
                row_matches.pop(key, None)
            self.last_identity_resolution = "duplicate_unlinked_download_collapsed_to_installed_mod"
            self.last_identity_disambiguation = {
                "resolved": True,
                "resolvedBy": "installed_mod_with_same_game_nexus_mod_and_file_identity",
                "duplicateDownloadCandidates": dict(duplicate_download_to_installed),
            }
            if active_logger:
                active_logger.info(
                    "Collapsed unlinked Vortex download rows that duplicate already-installed records by exact game+Nexus Mod ID+File ID; installed mod candidates retained: %s",
                    duplicate_download_to_installed,
                )

        matched = [(key, self._targets[key]["payload"]) for key in ordered_union if key in self._targets]
        if len(matched) > 1:
            self.last_ambiguous = True
            self.last_outcome = "ambiguous_matching_result_across_configured_rows"
            if allow_automatic_identity:
                self.last_identity_resolution = "configured_matching_rows_ambiguous_after_identity_checks"
                self.last_identity_disambiguation = {
                    "automaticIdentityChecks": deepcopy(automatic_attempts),
                    "candidateKeys": [key for key, _payload in matched],
                    "resolved": False,
                    "reason": "multiple_configured_row_targets",
                }
            self.last_ambiguous_candidates = list(matched)
            self.last_candidate_result = []
            if active_logger:
                active_logger.warning(
                    "Mod Matching AMBIGUOUS across all configured OR rows for %s: source=%r candidates=%s row_matches=%s rows=%s",
                    target_label, source_name, ordered_union, row_matches, self.last_row_diagnostics,
                    extra=mod_issue_group_extra(
                        "Ambiguous mod matching", [source_name],
                        issue="More than one destination mod matched the configured OR rows.",
                        details=f"Target type: {target_label}; candidate count: {len(ordered_union)}.",
                    ),
                )
            return []
        if len(matched) == 1:
            key = matched[0][0]
            matching_rows = row_matches.get(key, [])
            selected_row = matching_rows[0] if matching_rows else None
            self.last_match_row = selected_row
            if selected_row is not None:
                self.last_match_filters = list(self.rows[selected_row - 1])
            self.last_outcome = "matched"
            if allow_automatic_identity:
                self.last_identity_resolution = "configured_matching_rows_after_identity_checks"
                self.last_identity_disambiguation = {
                    "automaticIdentityChecks": deepcopy(automatic_attempts),
                    "resolvedBy": "configured_matching_rows",
                    "resolved": True,
                }
            self.last_candidate_result = list(matched)
            if active_logger:
                active_logger.info(
                    "Mod Matching FOUND across all configured OR rows for %s: source=%r target=%s matched_rows=%s",
                    target_label, source_name, key, matching_rows,
                )
            return matched

        if file_identity_conflicts_seen:
            self.last_outcome = "nexus_file_identity_conflict"
            if allow_automatic_identity:
                self.last_identity_resolution = "configured_matching_rows_blocked_by_file_identity_conflict"
                self.last_identity_disambiguation = {
                    "automaticIdentityChecks": deepcopy(automatic_attempts),
                    "conflictingCandidateKeys": sorted(
                        file_identity_conflicts_seen,
                        key=lambda item: self._target_order_index[item],
                    ),
                    "identityConflicts": deepcopy(file_identity_conflicts_seen),
                    "resolved": False,
                    "reason": "configured_candidate_has_different_complete_game_file_identity",
                }
        elif allow_automatic_identity:
            self.last_identity_resolution = "automatic_identity_then_configured_matching_rows"
            self.last_identity_disambiguation = {
                "automaticIdentityChecks": deepcopy(automatic_attempts),
                "resolvedBy": None,
                "resolved": False,
                "reason": "no_matching_target",
            }
        if active_logger:
            active_logger.info(
                "Mod Matching NOT FOUND across all configured OR rows for %s: source=%r rows=%s expected_name=%r expected_version=%r expected_archive=%r",
                target_label, source_name, self.last_row_diagnostics, source_name or None,
                source_version or None, matching_values.get("archive_filename") or None,
            )
        return []

    def find_candidates(
        self,
        source_record: dict[str, Any],
        *,
        logger: logging.Logger | None = None,
        target_label: str = "manager",
        active_profile_keys: set[str] | None = None,
        mapped_target_keys: set[str] | None = None,
        include_diagnostics: bool = True,
        allow_primary_file_disambiguation: bool = False,
        native_reference: dict[str, Any] | None = None,
        configured_rules_only: bool = False,
    ) -> list[tuple[str, Any]]:
        """Find target records using the shared configured Mod Matching rows.

        ``configured_rules_only`` disables positive identity shortcuts and
        unconfigured tie-breakers. It is used by MO2 -> Vortex profile migration
        so the saved Mod Matching rows are the only authority for reusing a
        destination mod. The default retains the shared matcher's historical
        exact-file and native-reference disambiguation behavior for other flows.
        """
        self.last_candidate_result = []
        self.last_ambiguous_candidates = []
        self._last_automatic_identity_fields = set()
        self.last_row_filter_candidate_keys = []
        if not isinstance(source_record, dict):
            self.last_outcome = "source_descriptor_unresolved"
            self.last_source_matching_fields = {}
            return []
        active_logger = logger or self.logger
        self.last_source_matching_fields = self._source_matching_field_diagnostics(source_record)
        matching_values = self._source_matching_values(source_record)
        source_name = strip_mod_name_version_suffix(matching_values.get("name"))
        source_name_key = _normal_text(source_name)
        source_version = str(matching_values.get("version") or "").strip()
        source_archive = _archive_identity(
            matching_values.get("archive_filename"), matching_values.get("archive_format")
        )
        source_mod_id = _positive_id(matching_values.get("nexus_mod_id"))
        source_file_id = _positive_id(matching_values.get("file_id"))
        source_game_id = _record_game_id(source_record) or self.game_id
        self._last_source_game_id = source_game_id
        self._last_source_file_id = source_file_id
        # Preserve the source Vortex key as a provenance identity even when
        # the user did not select Vortex Mod ID as a configured filter. It is
        # only allowed to break a tie among candidates already matched by the
        # configured rows; it never creates a candidate on its own.
        source_vortex_mod_id = (str(matching_values.get("vortex_mod_id") or "").strip() or None)
        if self._vortex_mod_id_selected:
            source_vortex_mod_id = (str(matching_values.get("vortex_mod_id") or source_vortex_mod_id or "").strip() or None)

        # With no scope arguments, preserve the normal shared-matcher behavior.
        if active_profile_keys is None and mapped_target_keys is None:
            active_keys = None
            mapped_keys = None
        else:
            active_keys = set(active_profile_keys or set())
            mapped_keys = set(mapped_target_keys if mapped_target_keys is not None else active_keys)

        self.last_match_row = None
        self.last_match_filters = None
        self.last_ambiguous = False
        self.last_identity_resolution = "configured_matching_rows"
        self.last_identity_disambiguation = None
        self.last_outcome = "no_configured_matching_row"
        self.last_row_diagnostics = []
        self.last_candidate_diagnostics = []
        searched_rows: list[str] = []
        observed_inactive: list[str] = []
        observed_active_unmapped: list[str] = []
        file_identity_conflicts_seen = False
        pending_diagnostics: list[tuple[dict[str, Any], list[str], list[set[str]], list[str]]] = []

        def populate_diagnostics() -> None:
            """Build expensive per-candidate detail only when it is useful.

            Successful bulk transfer matches normally need only their selected
            row and filter names. Full candidate identities remain available for
            an explicitly requested sample trace and for failed/ambiguous rows.
            """
            if self.last_candidate_diagnostics:
                return
            for row_diag, row_filters, row_candidate_sets, row_ordered_keys in pending_diagnostics:
                filter_candidate_details: dict[str, Any] = {}
                filter_candidate_truncated: dict[str, bool] = {}
                for filter_key, candidate_set in zip(row_filters, row_candidate_sets):
                    filter_ordered_keys = sorted(
                        candidate_set, key=lambda item: self._target_order_index[item]
                    )
                    filter_candidate_details[filter_key] = [
                        self._candidate_diagnostic(
                            key, active_profile_keys=active_keys, mapped_target_keys=mapped_keys,
                        ) for key in filter_ordered_keys[:20]
                    ]
                    filter_candidate_truncated[filter_key] = len(filter_ordered_keys) > 20
                row_diag["filterCandidateDetails"] = filter_candidate_details
                row_diag["filterCandidateListTruncated"] = filter_candidate_truncated
                row_diag["candidates"] = [
                    self._candidate_diagnostic(
                        key, active_profile_keys=active_keys, mapped_target_keys=mapped_keys,
                    ) for key in row_ordered_keys[:20]
                ]
                row_diag["candidateListTruncated"] = len(row_ordered_keys) > 20
                if row_ordered_keys:
                    self.last_candidate_diagnostics.extend(row_diag["candidates"])

        if not configured_rules_only:
            # Exact file identity is a global first-choice key, not an optional
            # Mod Matching checkbox.  This is deliberately checked before names,
            # versions or archive names so two files on one Nexus mod page (for
            # example HIMBO Core and its Refits) cannot be mistaken for one another.
            # A missing file ID or game ID does not exclude the mod: it simply falls
            # through to the user's configured matching rows.
            if source_game_id and source_file_id:
                self._last_automatic_identity_fields.add("file_id")
                file_field = self.last_source_matching_fields.get("file_id")
                if isinstance(file_field, dict):
                    file_field["usedForMatching"] = True
                    file_field["automaticallyUsedForIdentity"] = True
                identity_keys = set(self._game_file_index.get((source_game_id, source_file_id), set()))
                if identity_keys:
                    ordered_identity_keys = sorted(identity_keys, key=lambda item: self._target_order_index[item])
                    active_identity_keys = (
                        identity_keys if active_keys is None else identity_keys.intersection(active_keys)
                    )
                    mapped_identity_keys = (
                        active_identity_keys if mapped_keys is None
                        else active_identity_keys.intersection(mapped_keys)
                    )
                    identity_resolution = {
                        "attempted": True,
                        "method": "gameId+fileId",
                        "sourceGameId": source_game_id,
                        "sourceFileId": source_file_id,
                        "candidateCountBefore": len(active_identity_keys),
                        "allGameFileCandidateKeys": ordered_identity_keys,
                        "matchingCandidateKeys": sorted(
                            active_identity_keys, key=lambda item: self._target_order_index[item],
                        ),
                        "mappedCandidateKeys": sorted(
                            mapped_identity_keys, key=lambda item: self._target_order_index[item],
                        ),
                        "resolved": len(active_identity_keys) == 1 and len(mapped_identity_keys) == 1,
                        "reason": (
                            "unique_game_file_identity" if len(active_identity_keys) == 1 and len(mapped_identity_keys) == 1 else
                            "target_not_transferred" if len(active_identity_keys) == 1 and not mapped_identity_keys else
                            "target_not_in_active_profile" if not active_identity_keys and active_keys is not None else
                            "identity_not_unique"
                        ),
                    }
                    self.last_identity_disambiguation = identity_resolution
                    self.last_match_row = 0
                    self.last_match_filters = ["gameId", "file_id"]
                    self.last_row_diagnostics = [{
                        "row": 0,
                        "filters": ["gameId", "file_id"],
                        "filterCandidateCounts": {"gameId+file_id": len(identity_keys)},
                        "intersectionCandidateCount": len(identity_keys),
                        "activeProfileCandidateCount": len(active_identity_keys),
                        "mappedTargetCandidateCount": len(mapped_identity_keys),
                        "resolvedActiveProfileCandidateCount": len(active_identity_keys),
                        "resolvedMappedTargetCandidateCount": len(mapped_identity_keys),
                        "identityDisambiguation": deepcopy(identity_resolution),
                        "automaticIdentityPass": True,
                        "sourceFields": deepcopy(self.last_source_matching_fields),
                        "candidates": [
                            self._candidate_diagnostic(
                                key, active_profile_keys=active_keys, mapped_target_keys=mapped_keys,
                            ) for key in ordered_identity_keys[:20]
                        ],
                        "candidateListTruncated": len(ordered_identity_keys) > 20,
                    }]
                    self.last_candidate_diagnostics = list(self.last_row_diagnostics[0]["candidates"])

                    if len(active_identity_keys) == 1 and len(mapped_identity_keys) == 1:
                        target_key = next(iter(mapped_identity_keys))
                        result = [(target_key, self._targets[target_key]["payload"])]
                        self.last_identity_resolution = "gameId+fileId"
                        self.last_outcome = "matched"
                        self.last_candidate_result = result
                        if active_logger:
                            active_logger.info(
                                "Mod Matching FOUND by automatic exact file identity for %s: source=%r target=%r game_id=%r file_id=%r",
                                target_label, source_name, target_key, source_game_id, source_file_id,
                            )
                        return result

                    # A known exact identity which is inactive, unmapped, or
                    # duplicated must not be replaced by a weaker name/version
                    # guess.  Keep it unresolved with an explicit reason.
                    if len(active_identity_keys) > 1:
                        self.last_ambiguous = True
                        self.last_outcome = "ambiguous_matching_result"
                    else:
                        self.last_outcome = identity_resolution["reason"]
                    if active_logger:
                        active_logger.info(
                            "Mod Matching exact file identity not usable for %s: source=%r game_id=%r file_id=%r reason=%s candidates=%s",
                            target_label, source_name, source_game_id, source_file_id,
                            identity_resolution["reason"], ordered_identity_keys,
                        )
                    return []


        for row_number, filters in enumerate(self.rows, 1):
            searched_rows.append(" AND ".join(filters))
            for filter_key in filters:
                source_field_diagnostic = self.last_source_matching_fields.get(filter_key)
                if (isinstance(source_field_diagnostic, dict)
                        and source_field_diagnostic.get("available")):
                    source_field_diagnostic["usedForMatching"] = True
            candidate_sets: list[set[str]] = []
            for filter_key in filters:
                if (filter_key == "version" and not source_version
                        and "name" in filters and active_keys is not None and source_name_key):
                    # For rule targets taken from the already selected active
                    # source list, an omitted version means that list contains
                    # the sole selected version. Reuse the name candidates and
                    # let the normal active-profile ambiguity guard prove that
                    # exactly one such entry exists. This does not relax normal
                    # mod transfer matching or a version-only user row.
                    candidate_sets.append(set(self._name_index.get(source_name_key, set())))
                else:
                    candidate_sets.append(self._candidate_keys_for_filter(
                        filter_key, source_name_key, source_version, source_archive, source_mod_id, source_file_id,
                        source_vortex_mod_id, source_game_id,
                    ))
            self.last_row_filter_candidate_keys.append({
                filter_key: set(candidate_set)
                for filter_key, candidate_set in zip(filters, candidate_sets)
            })
            if not candidate_sets:
                candidates: set[str] = set()
            else:
                candidates = set(candidate_sets[0])
                for candidate_set in candidate_sets[1:]:
                    candidates.intersection_update(candidate_set)

            # A known file-ID mismatch is a hard identity conflict, not a
            # reason to fall back to a weaker name/version/mod-ID match. Targets
            # without a complete gameId+fileId pair remain eligible for the
            # configured rows because one side's identity metadata is missing.
            raw_intersection_candidates = set(candidates)
            file_identity_conflicts: set[str] = set()
            file_identity_excluded: set[str] = set()
            if not configured_rules_only and source_game_id and source_file_id:
                for candidate_key in raw_intersection_candidates:
                    target_identity = self._targets.get(candidate_key, {})
                    target_game_id = target_identity.get("game_id")
                    target_file_id = target_identity.get("file_id")
                    if (target_game_id and target_file_id
                            and (target_game_id != source_game_id or target_file_id != source_file_id)):
                        file_identity_conflicts.add(candidate_key)
                if file_identity_conflicts:
                    # A single configured candidate with a complete but different
                    # game/file identity is definitively the wrong Nexus file.
                    # When several candidates remain, preserve the whole set for
                    # the ambiguity guard below: identity disagreement must never
                    # make one arbitrary variant look uniquely safe.
                    if len(raw_intersection_candidates) == 1:
                        candidates.difference_update(file_identity_conflicts)
                        file_identity_excluded = set(file_identity_conflicts)
                        file_identity_conflicts_seen = True

            ordered_keys = sorted(candidates, key=lambda item: self._target_order_index[item])
            if active_keys is None:
                active_candidates = set(candidates)
                mapped_candidates = set(candidates)
            else:
                active_candidates = candidates.intersection(active_keys)
                mapped_candidates = active_candidates.intersection(mapped_keys or set())

            # Inactive records are excluded from selected-profile rule target
            # candidates. Active but unmapped records remain part of the active
            # ambiguity check so one mapped mod cannot be chosen over a second
            # indistinguishable active-profile mod that has no MO2 destination.
            active_found = [
                (key, self._targets[key]["payload"])
                for key in sorted(active_candidates, key=lambda item: self._target_order_index[item])
                if key in self._targets
            ]
            mapped_found = [item for item in active_found if mapped_keys is None or item[0] in mapped_keys]
            configured_active_found_count = len(active_found)
            configured_mapped_found_count = len(mapped_found)
            identity_resolution: dict[str, Any] | None = None
            native_resolution: dict[str, Any] | None = None
            if configured_rules_only and len(active_found) > 1 and source_vortex_mod_id:
                # The configured row remains the authority: this check is only
                # allowed to select among records already returned by that row.
                # A preserved Vortex key can therefore never resurrect a target
                # excluded by Name/Version/Archive/Nexus filters or by profile
                # scope. Before accepting it, verify that every overlapping
                # identity field agrees; a stale key with conflicting version,
                # game or Nexus IDs must remain ambiguous.
                source_key_candidates = [
                    item for item in active_found
                    if (item[0] == source_vortex_mod_id
                        or self._targets.get(item[0], {}).get("vortex_mod_id") == source_vortex_mod_id)
                ]
                source_key_matches: list[tuple[str, Any]] = []
                source_identity_conflicts: dict[str, list[str]] = {}
                source_version_identity = version_key(source_version)
                for item in source_key_candidates:
                    target = self._targets.get(item[0], {})
                    conflicts: list[str] = []
                    target_game_id = _normalized_game_id(target.get("game_id"))
                    if source_game_id and target_game_id and _normalized_game_id(source_game_id) != target_game_id:
                        conflicts.append("gameId")
                    target_mod_id = _positive_id(target.get("nexus_mod_id"))
                    if source_mod_id and target_mod_id and source_mod_id != target_mod_id:
                        conflicts.append("nexusModId")
                    target_file_id = _positive_id(target.get("file_id"))
                    if source_file_id and target_file_id and source_file_id != target_file_id:
                        conflicts.append("nexusFileId")
                    target_version_identity = version_key(target.get("version"))
                    if (source_version_identity is not None and target_version_identity is not None
                            and source_version_identity != target_version_identity):
                        conflicts.append("version")
                    if conflicts:
                        source_identity_conflicts[item[0]] = conflicts
                    else:
                        source_key_matches.append(item)
                identity_resolution = {
                    "attempted": True,
                    "method": "configured_row_then_preserved_vortex_mod_key",
                    "sourceVortexModKey": source_vortex_mod_id,
                    "candidateKeysBefore": [item[0] for item in active_found],
                    "matchingCandidateKeys": [item[0] for item in source_key_matches],
                    "keyCandidateConflicts": source_identity_conflicts,
                    "resolved": len(source_key_matches) == 1,
                    "reason": (
                        "unique_preserved_vortex_mod_key_with_identity_agreement" if len(source_key_matches) == 1 else
                        "preserved_vortex_mod_key_identity_conflict" if source_identity_conflicts else
                        "preserved_vortex_mod_key_not_found" if not source_key_candidates else
                        "preserved_vortex_mod_key_not_unique"
                    ),
                    "configuredFiltersRemainAuthoritative": True,
                }
                if len(source_key_matches) == 1:
                    active_found = source_key_matches
                    mapped_found = [item for item in active_found if mapped_keys is None or item[0] in mapped_keys]
                    self.last_identity_resolution = "preserved_vortex_mod_key_after_configured_filters"
                    if active_logger:
                        active_logger.info(
                            "Mod Matching resolved a configured-row ambiguity using the exact preserved Vortex key after all selected filters passed: source=%r row_candidates=%s selected=%s filters=%s",
                            source_name, identity_resolution["candidateKeysBefore"],
                            source_key_matches[0][0], " AND ".join(filters),
                        )
                elif active_logger:
                    active_logger.warning(
                        "Mod Matching preserved Vortex key did not resolve the configured-row ambiguity; selected filters remain authoritative: source=%r key=%r reason=%s candidates=%s conflicts=%s",
                        source_name, source_vortex_mod_id, identity_resolution["reason"],
                        identity_resolution["candidateKeysBefore"], source_identity_conflicts,
                    )
            if not configured_rules_only:
                native_reference = native_reference if isinstance(native_reference, dict) else {}
                if len(active_found) > 1 and native_reference:
                    id_hint = str(native_reference.get("idHint") or native_reference.get("id") or "").strip()
                    if id_hint:
                        id_matches = [
                            item for item in active_found
                            if (self._targets.get(item[0], {}).get("vortex_mod_id") == id_hint
                                or item[0] == id_hint)
                        ]
                        native_resolution = {
                            "attempted": True, "method": "vortex_idHint",
                            "sourceIdHint": id_hint, "candidateCountBefore": len(active_found),
                            "matchingCandidateKeys": [item[0] for item in id_matches],
                            "resolved": len(id_matches) == 1,
                            "reason": ("unique_native_vortex_id_hint" if len(id_matches) == 1 else
                                       "native_id_hint_not_found" if not id_matches else "native_id_hint_not_unique"),
                        }
                        if len(id_matches) == 1:
                            active_found = id_matches
                            mapped_found = [item for item in active_found if mapped_keys is None or item[0] in mapped_keys]
                            self.last_identity_resolution = "vortex_idHint"

                    file_md5 = _normalized_md5(native_reference.get("fileMD5") or native_reference.get("md5Hint"))
                    if len(active_found) > 1 and file_md5:
                        md5_matches = [
                            item for item in active_found
                            if self._targets.get(item[0], {}).get("file_md5") == file_md5
                        ]
                        md5_result = {
                            "attempted": True, "method": "vortex_fileMD5",
                            "sourceFileMD5": file_md5, "candidateCountBefore": len(active_found),
                            "matchingCandidateKeys": [item[0] for item in md5_matches],
                            "resolved": len(md5_matches) == 1,
                            "reason": ("unique_native_archive_md5" if len(md5_matches) == 1 else
                                       "native_archive_md5_not_found" if not md5_matches else "native_archive_md5_not_unique"),
                        }
                        if native_resolution is None:
                            native_resolution = md5_result
                        else:
                            native_resolution["fileMD5Disambiguation"] = md5_result
                        if len(md5_matches) == 1:
                            active_found = md5_matches
                            mapped_found = [item for item in active_found if mapped_keys is None or item[0] in mapped_keys]
                            self.last_identity_resolution = "vortex_fileMD5"

                if len(active_found) > 1:
                    matching_identity = [
                        item for item in active_found
                        if source_game_id and source_file_id
                        and self._targets.get(item[0], {}).get("game_id") == source_game_id
                        and self._targets.get(item[0], {}).get("file_id") == source_file_id
                    ]
                    identity_resolution = {
                        "attempted": bool(source_game_id and source_file_id),
                        "method": "gameId+fileId",
                        "sourceGameId": source_game_id,
                        "sourceFileId": source_file_id,
                        "candidateCountBefore": len(active_found),
                        "matchingCandidateKeys": [item[0] for item in matching_identity],
                        "resolved": len(matching_identity) == 1,
                        "reason": (
                            "unique_game_file_identity" if len(matching_identity) == 1 else
                            "identity_not_available" if not source_game_id or not source_file_id else
                            "identity_not_unique"
                        ),
                    }
                    if len(matching_identity) == 1:
                        active_found = matching_identity
                        mapped_found = [item for item in active_found if mapped_keys is None or item[0] in mapped_keys]
                        self.last_identity_resolution = "gameId+fileId"
                    elif (allow_primary_file_disambiguation and source_game_id and source_mod_id
                          and not source_file_id):
                        # Nexus page requirements carry a mod identity but no fileId.
                        # Resolve only a unique installed target or unique primary file.
                        page_candidates = [
                            item for item in active_found
                            if self._targets.get(item[0], {}).get("game_id") == source_game_id
                            and self._targets.get(item[0], {}).get("nexus_mod_id") == source_mod_id
                        ]
                        primary_candidates = [
                            item for item in page_candidates
                            if self._targets.get(item[0], {}).get("file_is_primary") is True
                        ]
                        page_resolution = {
                            "attempted": True, "method": "gameId+nexusModId+primary",
                            "sourceGameId": source_game_id, "sourceNexusModId": source_mod_id,
                            "pageCandidateKeys": [item[0] for item in page_candidates],
                            "primaryCandidateKeys": [item[0] for item in primary_candidates],
                            "resolved": (len(page_candidates) == 1 or
                                         (len(page_candidates) > 1 and len(primary_candidates) == 1)),
                            "reason": (
                                "unique_game_mod_page_identity" if len(page_candidates) == 1 else
                                "unique_primary_file" if len(page_candidates) > 1 and len(primary_candidates) == 1 else
                                "primary_file_unavailable" if len(page_candidates) > 1 and not primary_candidates else
                                "primary_file_not_unique" if len(primary_candidates) > 1 else
                                "game_mod_page_identity_not_found"
                            ),
                        }
                        identity_resolution["pageRequirementDisambiguation"] = page_resolution
                        if len(page_candidates) == 1:
                            active_found = page_candidates
                            self.last_identity_resolution = "gameId+nexusModId"
                        elif len(page_candidates) > 1 and len(primary_candidates) == 1:
                            active_found = primary_candidates
                            self.last_identity_resolution = "gameId+nexusModId+primary"
                        if len(active_found) == 1:
                            mapped_found = [item for item in active_found if mapped_keys is None or item[0] in mapped_keys]
                            identity_resolution["resolved"] = True
                            identity_resolution["method"] = self.last_identity_resolution
                            identity_resolution["matchingCandidateKeys"] = [active_found[0][0]]
                            identity_resolution["reason"] = page_resolution["reason"]

                if native_resolution is not None:
                    if identity_resolution is None:
                        identity_resolution = native_resolution
                    else:
                        identity_resolution["nativeReferenceDisambiguation"] = native_resolution
                self.last_identity_disambiguation = deepcopy(identity_resolution)
                if len(active_found) > 1 and active_logger:
                    active_logger.debug(
                        "Mod Matching ambiguity could not be resolved by available identity metadata: source=%r game_id=%r file_id=%r mod_id=%r candidate_count=%d identity_matches=%s native_reference=%s page_resolution=%s",
                        source_name, source_game_id, source_file_id, source_mod_id, len(active_found),
                        [item[0] for item in matching_identity] if 'matching_identity' in locals() else [],
                        native_resolution,
                        identity_resolution.get("pageRequirementDisambiguation") if isinstance(identity_resolution, dict) else None,
                    )

            else:
                self.last_identity_disambiguation = deepcopy(identity_resolution)

            row_diag = {
                "row": row_number,
                "filters": list(filters),
                "filterCandidateCounts": {
                    filter_key: len(candidate_set)
                    for filter_key, candidate_set in zip(filters, candidate_sets)
                },
                "intersectionCandidateCount": len(raw_intersection_candidates),
                "fileIdentityExcludedCandidateCount": len(file_identity_excluded),
                "fileIdentityConflictCandidateCount": len(file_identity_conflicts),
                "fileIdentityConflictingCandidateKeys": sorted(
                    file_identity_conflicts, key=lambda item: self._target_order_index[item],
                ),
                "activeProfileCandidateCount": configured_active_found_count,
                "mappedTargetCandidateCount": configured_mapped_found_count,
                "resolvedActiveProfileCandidateCount": len(active_found),
                "resolvedMappedTargetCandidateCount": len(mapped_found),
                "identityDisambiguation": deepcopy(identity_resolution),
                "missingVersionUsesSelectedActiveEntry": bool(
                    not source_version and "version" in filters and "name" in filters
                    and active_keys is not None and source_name_key
                ),
                "sourceFields": deepcopy(self.last_source_matching_fields),
            }
            self.last_row_diagnostics.append(row_diag)
            pending_diagnostics.append((row_diag, list(filters), candidate_sets, ordered_keys))
            if candidates:
                self.last_match_row = row_number
                self.last_match_filters = list(filters)
            if active_keys is not None:
                observed_inactive.extend(key for key in ordered_keys if key not in active_keys)
                observed_active_unmapped.extend(
                    key for key in ordered_keys if key in active_keys and key not in (mapped_keys or set())
                )
            description = " AND ".join(filters)
            if len(active_found) > 1:
                self.last_match_row = row_number
                self.last_match_filters = list(filters)
                self.last_ambiguous = True
                self.last_outcome = "ambiguous_matching_result"
                self.last_candidate_result = []
                # Preserve the complete filtered group for diagnostics and for
                # the transfer layer's strict same-mod/same-version duplicate
                # consolidation check. The public return remains empty so an
                # ambiguous group can never be mistaken for a unique match.
                self.last_ambiguous_candidates = list(active_found)
                populate_diagnostics()
                if active_logger and "rule" not in target_label.casefold():
                    active_logger.warning(
                        "Mod Matching AMBIGUOUS for %s: source=%r row=%d filters=%s active_profile_candidates=%s mapped_active_candidates=%s row_diagnostics=%s; weaker OR rows not attempted",
                        target_label, source_name, row_number, description,
                        [item[0] for item in active_found], [item[0] for item in mapped_found],
                        self.last_row_diagnostics,
                        extra=mod_issue_group_extra(
                            "Ambiguous mod matching", [source_name],
                            issue="Multiple active destination candidates matched the selected filters.",
                            details=f"Target type: {target_label}; row: {row_number}; filters: {description}; candidates: {len(active_found)}.",
                        ),
                    )
                return []
            if (identity_resolution and identity_resolution.get("resolved")
                    and len(active_found) == 1 and len(mapped_found) == 0
                    and mapped_keys is not None):
                self.last_match_row = row_number
                self.last_match_filters = list(filters)
                self.last_outcome = "target_not_transferred"
                self.last_candidate_result = []
                populate_diagnostics()
                return []
            if len(active_found) == 1 and len(mapped_found) == 1:
                self.last_match_row = row_number
                self.last_match_filters = list(filters)
                self.last_outcome = "matched"
                self.last_candidate_result = list(mapped_found)
                if include_diagnostics:
                    populate_diagnostics()
                if active_logger:
                    active_logger.info(
                        "Mod Matching FOUND for %s: source=%r target=%r row=%d filters=%s resolution=%s source_game_id=%r source_file_id=%r",
                        target_label, source_name, mapped_found[0][0], row_number, description,
                        self.last_identity_resolution, source_game_id, source_file_id,
                    )
                return mapped_found
            # A row which only identifies inactive or active-but-unmapped
            # source-profile records cannot create a destination edge. Continue
            # through the configured OR rows in case a later row is eligible.

        if observed_active_unmapped:
            self.last_outcome = "target_not_transferred"
        elif observed_inactive:
            self.last_outcome = "target_not_in_active_profile"
        elif file_identity_conflicts_seen:
            self.last_outcome = "nexus_file_identity_conflict"
        else:
            self.last_outcome = "no_configured_matching_row"
        populate_diagnostics()
        if active_logger and "rule" not in target_label.casefold():
            active_logger.info(
                "Mod Matching NOT FOUND for %s: source=%r outcome=%s rows_checked=%s expected_name=%r expected_version=%r expected_archive=%r expected_nexus_mod_id=%r expected_file_id=%r expected_vortex_mod_id=%r row_diagnostics=%s",
                target_label, source_name, self.last_outcome, searched_rows, source_name or None,
                source_version or None, matching_values.get("archive_filename") or None, source_mod_id, source_file_id,
                source_vortex_mod_id, self.last_row_diagnostics,
            )
        return []
