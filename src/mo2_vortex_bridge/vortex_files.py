"""Read live Vortex state databases and historical JSON snapshots read-only.

For live transfer scans, the current ``state.v2`` database is preferred by the
transfer workflow (LevelDB directly or file-backed state through Vortex CLI).
The JSON discovery functions in this module remain a fallback for users who
only have a saved Vortex snapshot available.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import zipfile
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .worker_runtime import OperationCancelled
from .companion import EXPORT_FORMAT
from .selection import (VORTEX_NATIVE_RELATION_TYPES,
                        vortex_native_relation_summary_type)
from .privacy import redact_sensitive_text, safe_relative_install_path, sanitize_collection_value
from .source_metadata import has_positive_nexus_id, normalize_source_kind
from .plugin_dependencies import (scan_mod_plugin_masters, resolve_vortex_mod_staging_folder,
                                  annotate_plugin_master_targets)
from .nexus_mod_requirements import fetch_nexus_mod_page_requirements
from .game_identity import identity_from_vortex, vortex_id_for_domain, vortex_mod_nexus_domain
from .mod_matching import strip_mod_name_version_suffix, strip_mod_name_version_suffix_fields
from .order_evidence import log_order_pair_decision, log_order_scan_summary
from .user_notifications import user_note


VORTEX_INSTANCE_DATA_FOLDER_NAME = "Vortex Data"


@dataclass(frozen=True)
class VortexStateFile:
    path: Path
    root: Path
    kind: str
    modified_at: datetime
    age_seconds: float


def _candidate_roots(vortex_dir: Path | None) -> list[Path]:
    if vortex_dir is not None:
        return [vortex_dir.expanduser().resolve()]
    roots: list[Path] = []
    appdata = os.environ.get("APPDATA")
    programdata = os.environ.get("PROGRAMDATA")
    if appdata:
        roots.append(Path(appdata) / "Vortex")
    if programdata:
        roots.append(Path(programdata) / "Vortex")
    # Deduplicate while preserving the user-scoped directory as first choice.
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        marker = str(root.resolve()).casefold()
        if marker not in seen:
            unique.append(root)
            seen.add(marker)
    return unique


def _state_shape(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    candidate = data
    for key in ("state", "applicationState", "reduxState"):
        nested = candidate.get(key)
        if isinstance(nested, dict) and "persistent" in nested:
            candidate = nested
            break
    persistent = candidate.get("persistent")
    return isinstance(persistent, dict) and isinstance(persistent.get("mods"), dict)


def _json_file_is_state(path: Path) -> bool:
    try:
        if path.stat().st_size > 2 * 1024 * 1024 * 1024:
            return False
        with path.open("r", encoding="utf-8-sig") as handle:
            # Read only the JSON document, but do not log or expose its contents.
            data = json.load(handle)
        return _state_shape(data)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        return False


def _has_vortex_user_data_markers(folder: Path) -> bool:
    """Return whether *folder* looks like a Vortex ``--user-data`` root.

    The live state.v2 database is the strongest marker. Depending on the Vortex
    build it may be a LevelDB directory or a file-backed database. Full-state
    backups are also recognized.
    """
    try:
        if not folder.is_dir():
            return False
        state_database = folder / "state.v2"
        if state_database.is_dir() or state_database.is_file():
            return True
        backups = folder / "temp" / "state_backups_full"
        if backups.is_dir():
            try:
                if next(backups.glob("*.json"), None) is not None:
                    return True
            except OSError:
                return False
    except OSError:
        return False
    return False


def is_vortex_user_data_folder(folder: str | Path) -> bool:
    """Return whether *folder* contains recognizable Vortex user-data state."""
    try:
        return _has_vortex_user_data_markers(Path(folder).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _managed_vortex_instance_from_manifest(data_container: Path, instance_number: int) -> Path | None:
    """Return an exact MVTB-managed InstanceN path from its sibling marker."""
    if not 2 <= int(instance_number) <= 10:
        return None
    instance_name = f"Instance{int(instance_number)}"
    marker = data_container / f".mvtb-vortex-instance{int(instance_number)}.json"
    if not marker.is_file():
        return None
    try:
        payload = json.loads(marker.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict) or int(payload.get("schemaVersion", 0) or 0) != 1:
            return None
        if str(payload.get("instanceName") or "").casefold() != instance_name.casefold():
            return None
        recorded = Path(str(payload.get("userData") or "")).expanduser().resolve()
        expected = (data_container / instance_name).resolve()
        if recorded != expected or not recorded.is_dir():
            return None
        return recorded
    except (OSError, UnicodeError, json.JSONDecodeError, RuntimeError, TypeError, ValueError):
        return None


def is_vortex_managed_instance_user_data_folder(folder: str | Path) -> bool:
    """Recognize Instance2..Instance10 using the exact MVTB sidecar marker."""
    try:
        candidate = Path(folder).expanduser().resolve()
        match = re.fullmatch(r"Instance(\d+)", candidate.name, flags=re.IGNORECASE)
        if match:
            return _managed_vortex_instance_from_manifest(candidate.parent, int(match.group(1))) == candidate
        return False
    except (OSError, RuntimeError, ValueError):
        return False


def _managed_vortex_user_data_for_selection(selected: Path) -> Path | None:
    """Resolve app-install/data-container selections to a marked InstanceN."""
    candidates: list[Path] = []
    name = selected.name.casefold()
    lookup_name = name
    if re.fullmatch(r"instance(?:[2-9]|10)", name):
        candidates.append(selected.parent)
    elif name == VORTEX_INSTANCE_DATA_FOLDER_NAME.casefold():
        candidates.append(selected)
    elif name == "state.v2":
        candidates.append(selected.parent.parent)
        lookup_name = selected.parent.name.casefold()
    else:
        # Layout: <VORTEX_INSTALL_DIR>/Vortex.exe and Vortex Data/InstanceN.
        candidates.append(selected.parent / VORTEX_INSTANCE_DATA_FOLDER_NAME)
        candidates.append(selected / VORTEX_INSTANCE_DATA_FOLDER_NAME)
        if selected.is_file():
            candidates.append(selected.parent.parent / VORTEX_INSTANCE_DATA_FOLDER_NAME)

    seen: set[str] = set()
    for container in candidates:
        try:
            container = container.resolve()
            key = os.path.normcase(str(container)).casefold()
            if key in seen:
                continue
            seen.add(key)
            explicit_match = re.fullmatch(r"Instance(10|[2-9])", lookup_name, flags=re.IGNORECASE)
            numbers = [int(explicit_match.group(1))] if explicit_match else list(range(2, 11))
            matches = [
                managed for number in numbers
                if (managed := _managed_vortex_instance_from_manifest(container, number)) is not None
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                paths = ", ".join(str(path) for path in matches)
                raise ValueError(
                    "The selected Vortex installation/data folder contains multiple managed instances. "
                    "Select the exact InstanceN folder to avoid choosing the wrong Vortex database. "
                    f"Candidates: {paths}"
                )
        except ValueError:
            raise
        except (OSError, RuntimeError):
            continue
    return None


def resolve_vortex_user_data_folder(folder: str | Path) -> Path:
    """Resolve any of the common Vortex folder selections to ``--user-data``.

    Accepted selections include:
      * the outer installation/data container, e.g. ``<VORTEX_INSTALL_DIR>``;
      * the actual ``--user-data`` folder, e.g. ``<VORTEX_USER_DATA_DIR>``;
      * the state database itself, whether a LevelDB directory or DuckDB file,
        e.g. ``<VORTEX_USER_DATA_DIR>/state.v2``.
      * the MVTB nested application folder, e.g. ``<VORTEX_INSTALL_DIR>/Vortex``, which
        resolves through its sibling ``Vortex Data/InstanceN`` marker.

    Neither the outer Vortex folder nor the user-data child is hard-coded;
    the child is found from its ``state.v2``/legacy state markers. This also
    supports custom spellings such as ``profil``.
    A selected ``state.v2`` is normalized to its parent because all bridge
    APIs expect the ``--user-data`` root and append ``state.v2`` themselves.
    """
    selected = Path(folder).expanduser().resolve()

    # MVTB's isolated instance stores its data beside (not inside) the Vortex
    # application directory. Resolve this marker before the generic one-level
    # state.v2 child search so selecting the nested application directory does not get
    # mistaken for an MO2 instance root by callers.
    managed_instance = _managed_vortex_user_data_for_selection(selected)
    if managed_instance is not None:
        return managed_instance

    # User selected the database directory directly. Return the folder which
    # contains it, not state.v2 itself (callers append /state.v2).
    if selected.name.casefold() == "state.v2" and (selected.is_dir() or selected.is_file()):
        # Its parent is the --user-data root for both legacy LevelDB directories
        # and current file-backed state databases.
        return selected.parent.resolve()

    # Most specific match wins: an actual --user-data folder already contains
    # state.v2 or a full-state backup.
    if _has_vortex_user_data_markers(selected):
        return selected

    # Vortex data folders are often named "profile"; some installations use
    # a custom/legacy spelling such as "profil". Do not rely on one literal
    # directory name: identify the child by its actual Vortex state markers.
    try:
        if selected.is_dir():
            candidates = sorted(
                (child for child in selected.iterdir()
                 if child.is_dir() and _has_vortex_user_data_markers(child)),
                key=lambda child: (child.name.casefold(), child.name),
            )
            if len(candidates) == 1:
                return candidates[0].resolve()
            if len(candidates) > 1:
                paths = ", ".join(str(child) for child in candidates[:8])
                raise ValueError(
                    "The selected Vortex parent contains more than one possible user-data folder. "
                    "Select the folder that directly contains state.v2 (or select state.v2 itself). "
                    f"Candidates: {paths}"
                )
    except ValueError:
        raise
    except OSError:
        pass

    return selected


def resolve_vortex_live_user_data_folder(folder: str | Path) -> Path:
    """Resolve a selected Vortex folder to the live user-data database root.

    In ordinary per-user mode Vortex stores state below ``%APPDATA%\\Vortex``.
    In Shared mode the authoritative database is below ``%PROGRAMDATA%\\Vortex``.
    When the user selects the default per-user root but it has no live
    ``state.v2`` and the shared root does, use the shared root instead of
    falling back to a potentially stale JSON snapshot. Explicit custom or
    MVTB-isolated instances are never redirected to the machine-wide root.
    """
    selected = resolve_vortex_user_data_folder(folder)
    database = selected / "state.v2"
    if database.is_file() or database.is_dir():
        return selected

    appdata = os.environ.get("APPDATA")
    programdata = os.environ.get("PROGRAMDATA")
    if not appdata or not programdata:
        return selected
    per_user_root = (Path(appdata).expanduser() / "Vortex").resolve()
    shared_root = (Path(programdata).expanduser() / "Vortex").resolve()
    try:
        selected_is_default = selected.resolve() == per_user_root
        # A selected conventional profile child is still associated with the
        # default root, but never redirect a custom directory elsewhere.
        if not selected_is_default:
            selected_is_default = per_user_root in selected.resolve().parents
    except OSError:
        selected_is_default = False
    shared_database = shared_root / "state.v2"
    if (selected_is_default and shared_root != per_user_root
            and (shared_database.is_file() or shared_database.is_dir())):
        return shared_root
    return selected


def discover_vortex_state_file(vortex_dir: Path | None = None,
                               explicit_file: Path | None = None,
                               logger: logging.Logger | None = None) -> VortexStateFile:
    """Find the newest valid JSON snapshot; no Vortex API is used."""
    now = datetime.now().astimezone()
    if explicit_file is not None:
        path = explicit_file.expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Vortex state file does not exist: {path}")
        if not _json_file_is_state(path):
            raise ValueError(f"File is not a recognized Vortex JSON state snapshot: {path}")
        stat = path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime).astimezone()
        # An explicitly selected full-state backup commonly lives under
        # <Vortex user-data>/temp/state_backups_full/. Keep the actual
        # user-data root for resolving staged mod folders referenced by
        # {USERDATA}; do not incorrectly use the backup folder as the root.
        user_data_root = path.parent
        for ancestor in path.parents:
            if (ancestor.name.casefold() == "state_backups_full"
                    and ancestor.parent.name.casefold() == "temp"):
                user_data_root = ancestor.parent.parent
                break
        return VortexStateFile(path, user_data_root.resolve(), "explicit-json", modified,
                               max(0.0, (now - modified).total_seconds()))

    raw_candidates: list[tuple[Path, Path, str, float]] = []
    roots = _candidate_roots(vortex_dir)
    for root in roots:
        backup_dir = root / "temp" / "state_backups_full"
        if backup_dir.is_dir():
            try:
                for path in backup_dir.rglob("*.json"):
                    try:
                        if path.is_file():
                            raw_candidates.append((path, root, "full-json-backup", path.stat().st_mtime))
                    except OSError:
                        continue
            except OSError:
                if logger:
                    logger.exception("Could not scan Vortex backup directory: %s", backup_dir)
    # Validate newest full-state backups first. This avoids loading every
    # historical snapshot into memory when a recent valid backup is available.
    raw_candidates.sort(key=lambda item: item[3], reverse=True)
    candidates: list[tuple[Path, Path, str, float]] = []
    for candidate in raw_candidates:
        if _json_file_is_state(candidate[0]):
            candidates.append(candidate)
            break

    if not candidates:
        state_v2 = [root / "state.v2" for root in roots if (root / "state.v2").exists()]
        if state_v2:
            locations = ", ".join(str(path) for path in state_v2)
            raise RuntimeError(
                "Vortex state.v2 was found, but no readable JSON state backup exists. "
                "state.v2 is a LevelDB database and is not a JSON file. Create a full-state "
                "backup in Vortex (Home > Settings > Workarounds > Create backup), then run the file importer "
                f"again. Detected database: {locations}"
            )
        raise FileNotFoundError(
            "No Vortex full-state JSON backup found. Expected %APPDATA%\\Vortex\\temp\\state_backups_full\\*.json "
            "Use --vortex-dir or --state-file to select a full-state backup explicitly."
        )

    # Prefer the freshest valid full-state backup.
    candidates.sort(key=lambda item: item[3], reverse=True)
    path, root, kind, modified_ts = candidates[0]
    modified = datetime.fromtimestamp(modified_ts).astimezone()
    age = max(0.0, (now - modified).total_seconds())
    if logger:
        logger.info("Selected Vortex file snapshot: %s (kind=%s, modified=%s, age_hours=%.2f)",
                    path, kind, modified.isoformat(), age / 3600.0)
        if age > 48 * 3600:
            logger.info("Selected Vortex snapshot is older than 48 hours; profile/mod metadata may be stale",
                        extra=user_note("user_note_old_state"))
        if len(candidates) > 1:
            logger.info("Found %d valid Vortex JSON state candidates; selected newest by modification time",
                        len(candidates))
    return VortexStateFile(path, root, kind, modified, age)


def load_vortex_state(snapshot: VortexStateFile, logger: logging.Logger) -> dict[str, Any]:
    logger.info("Reading Vortex state JSON read-only: %s", snapshot.path)
    with snapshot.path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("Vortex state root must be a JSON object")
    for key in ("state", "applicationState", "reduxState"):
        nested = data.get(key)
        if isinstance(nested, dict) and "persistent" in nested:
            data = nested
            break
    if not _state_shape(data):
        raise ValueError("Vortex state JSON is missing persistent.mods")
    return data


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _uploader_member_id(*values: Any) -> int | None:
    """Return the public Nexus member ID from an ID or from a ``/users/<id>`` address."""
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            continue
        match = re.fullmatch(r"(?:https?://(?:www\.)?nexusmods\.com/(?:[^/?#]+/)?users/)?(\d{1,12})/?", str(value).strip())
        if match and int(match[1]) > 0:
            return int(match[1])
    return None


def known_uploader_ids(persistent: Any) -> dict[str, int]:
    """Map uploader names to their public Nexus member IDs, from all local mods and downloads.

    A name with more than one ID is left out: a wrong profile is worse than none.
    """
    persistent = _obj(persistent)
    found: dict[str, set[int]] = {}
    attributes = [
        _obj(_obj(mod).get("attributes")) for mods in _obj(persistent.get("mods")).values()
        for mod in _obj(mods).values() if _obj(mod).get("type") != "collection"
    ]
    downloads = list(_obj(_obj(persistent.get("downloads")).get("files")).values())
    for credits in (*(public_mod_credits(item) for item in attributes),
                    *(public_mod_credits({}, item) for item in downloads)):
        if credits.get("uploader") and credits.get("uploaderId"):
            found.setdefault(credits["uploader"], set()).add(credits["uploaderId"])
    return {name: next(iter(ids)) for name, ids in found.items() if len(ids) == 1}


def add_uploader_link(attributes: dict[str, Any]) -> None:
    """Add the profile address that the mods page of Vortex opens."""
    member_id = _uploader_member_id(attributes.get("uploaderId"))
    if member_id and attributes.get("uploader") and not attributes.get("uploaderUrl"):
        attributes["uploaderUrl"] = f"https://www.nexusmods.com/users/{member_id}"


def public_mod_credits(attributes: Any, download: Any = None) -> dict[str, Any]:
    """Return the public author, uploader and uploader ID of a mod, not data about the user of this computer.

    Only local data is used: the mod attributes and what Vortex stored with the download.
    """
    attributes, info = _obj(attributes), _obj(_obj(download).get("modInfo"))
    nexus = _obj(_obj(info.get("nexus")).get("modInfo"))
    details = _obj(_obj(info.get("meta")).get("details"))
    choices = {
        "author": (attributes.get("author"), nexus.get("author"), details.get("author")),
        "uploader": (attributes.get("uploader"), nexus.get("uploaded_by"), _obj(nexus.get("user")).get("name")),
    }
    result: dict[str, Any] = {}
    for key, values in choices.items():
        # "Anonymous" is the placeholder of older MMT exports.
        name = next((value.strip() for value in values
                     if isinstance(value, str) and value.strip() not in {"", "Anonymous"}), "")
        if name:
            result[key] = name
    # An ID belongs to the name next to it; never combine the two from different uploaders.
    uploader, user = result.get("uploader"), _obj(nexus.get("user"))
    member_id = None
    if uploader and str(attributes.get("uploader") or "").strip() == uploader:
        member_id = _uploader_member_id(attributes.get("uploaderId"), attributes.get("uploaderUrl"))
    if uploader and not member_id and uploader in (nexus.get("uploaded_by"), user.get("name")):
        member_id = _uploader_member_id(user.get("member_id"), user.get("id"), nexus.get("uploaded_users_profile_url"))
    if member_id:
        result["uploaderId"] = member_id
    return result


def missing_nexus_credits(download: Any, credits: dict[str, Any], mod_id: Any = None) -> dict[str, Any]:
    """Return the author/uploader fields that the ``modInfo.nexus.modInfo`` of a Nexus download lacks.

    The fields have the names of Vortex. Existing values stay, and Vortex replaces the
    whole block when it queries Nexus itself.
    """
    nexus = _obj(_obj(_obj(download).get("modInfo")).get("nexus"))
    own_id = _obj(nexus.get("ids")).get("modId")
    if own_id in (None, "") or (mod_id not in (None, "") and str(mod_id) != str(own_id)):
        return {}
    current = nexus.get("modInfo", {})
    if not isinstance(current, dict):
        return {}
    result: dict[str, Any] = {}
    if credits.get("author") and not current.get("author"):
        result["author"] = credits["author"]
    if credits.get("uploader"):
        if not current.get("uploaded_by"):
            result["uploaded_by"] = credits["uploader"]
        current_user = _obj(current.get("user"))
        user: dict[str, Any] = {}
        name = current_user.get("name")
        if not name:
            name = user["name"] = current.get("uploaded_by") or credits["uploader"]
        # The Collection page of Vortex builds its link from "id"; an installation reads "member_id".
        member_id = _uploader_member_id(current_user.get("member_id"), current_user.get("id")) or (
            credits.get("uploaderId") if name == credits["uploader"] else None)
        if member_id:
            user.update({key: member_id for key in ("id", "member_id") if not current_user.get(key)})
            if not current.get("uploaded_users_profile_url"):
                result["uploaded_users_profile_url"] = f"https://www.nexusmods.com/users/{member_id}"
        if user:
            result["user"] = user
    return result


def _pick(objects: list[dict[str, Any]], keys: tuple[str, ...]) -> tuple[Any, str | None]:
    for obj in objects:
        for key in keys:
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip(), key
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value, key
    return None, None


def _clean_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    from urllib.parse import urlsplit, urlunsplit
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        # Strip user-info, query and fragment: these may contain credentials or tokens.
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    except ValueError:
        return None


def _safe_vortex_mod_attributes(value: Any) -> dict[str, Any]:
    """Keep stable, user-visible Vortex mod metadata; omit transient/auth fields."""
    attrs = _obj(value)
    allowed = {
        "author", "bugMessage", "category", "customFileName", "description",
        "downloadGame", "enableallplugins", "fileId", "fileMD5", "fileName",
        "fileSize", "homepage", "url", "installTime", "installerChoices",
        "logicalFileName", "modId", "modName", "modSize", "name",
        "newestFileId", "pictureUrl", "source", "updatedTimestamp",
        "uploadedTimestamp", "uploader", "uploaderId", "uploaderUrl", "version", "dependencies", "requirements",
        "modDependencies", "modRequirements", "requiredMods", "required",
        "recommendedMods", "recommended", "suggestedMods", "suggestedDependencies",
        "optionalMods", "optionalDependencies", "optional",
        "incompatibleMods", "conflictingMods", "incompatible", "conflicts",
        "fileDependencies", "fileRequirements", "fileDependencyRequirements",
        "nexusFileRequirements", "versionDependencies", "dlcDependencies",
        "dependencyDefinitions", "dlcDependencyDefinitions",
        "mvtbVortexDependencyMetadata", "mvtbNexusFileRequirements",
        "mvtbNexusModPageRequirements", "mvtbMo2PrioritySnapshots",
        "mvtbFomodPlusData",
    }
    result: dict[str, Any] = {}
    for key in allowed:
        if key not in attrs:
            continue
        value = attrs[key]
        # These fields are structured metadata, not arbitrary objects from the DB.
        try:
            json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            continue
        if key in {"homepage", "url", "pictureUrl", "source"}:
            value = sanitize_collection_value(value, key=key)
            if value is None:
                continue
        elif key in {"bugMessage", "description"} and isinstance(value, str):
            value = redact_sensitive_text(value)
        elif key in {
            "installerChoices", "dependencies", "requirements", "modDependencies",
            "modRequirements", "requiredMods", "required", "recommendedMods",
            "recommended", "suggestedMods", "suggestedDependencies", "optionalMods",
            "optionalDependencies", "optional", "incompatibleMods", "conflictingMods",
            "incompatible", "conflicts", "fileDependencies", "fileRequirements",
            "fileDependencyRequirements", "nexusFileRequirements", "versionDependencies",
            "dlcDependencies", "dependencyDefinitions", "dlcDependencyDefinitions",
            "mvtbVortexDependencyMetadata", "mvtbNexusFileRequirements",
            "mvtbNexusModPageRequirements", "mvtbFomodPlusData",
        }:
            value = sanitize_collection_value(value, key=key)
            if value is None:
                continue
        elif key == "mvtbMo2PrioritySnapshots":
            if not isinstance(value, dict):
                continue
            clean_snapshots: dict[str, dict[str, Any]] = {}
            for snapshot_id, snapshot_value in list(value.items())[-32:]:
                if not isinstance(snapshot_id, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_id):
                    continue
                if not isinstance(snapshot_value, dict):
                    continue
                source_name = snapshot_value.get("sourceFolderName")
                source_order = snapshot_value.get("sourceOrderIndex")
                pane_order = snapshot_value.get("paneOrderIndex")
                if not isinstance(source_name, str) or not source_name.strip() or source_name in {".", ".."}:
                    continue
                if "/" in source_name or "\\" in source_name or "\x00" in source_name:
                    continue
                if not isinstance(source_order, int) or isinstance(source_order, bool) or source_order < 0:
                    continue
                clean_snapshot = {
                    "sourceFolderName": source_name.strip()[:240],
                    "sourceOrderIndex": source_order,
                }
                if isinstance(pane_order, int) and not isinstance(pane_order, bool) and pane_order >= 0:
                    clean_snapshot["paneOrderIndex"] = pane_order
                clean_snapshots[snapshot_id] = clean_snapshot
            if not clean_snapshots:
                continue
            value = clean_snapshots
        result[key] = value
    return result


def _safe_vortex_file_overrides(value: Any) -> list[Any]:
    """Copy bounded JSON-safe Vortex file override records without losing shape."""
    if not isinstance(value, list):
        return []

    def clean(item: Any, depth: int = 0) -> Any:
        if depth > 6:
            return None
        if item is None or isinstance(item, (str, bool, int)):
            return item
        if isinstance(item, float):
            return item if item == item and abs(item) != float("inf") else None
        if isinstance(item, dict):
            result: dict[str, Any] = {}
            for key, child in list(item.items())[:64]:
                if not isinstance(key, str):
                    continue
                child_value = clean(child, depth + 1)
                child_value = sanitize_collection_value(child_value, key=key)
                if child_value is not None:
                    result[key] = child_value
            return result
        if isinstance(item, list):
            return [child for raw in item[:256]
                    if (child := clean(raw, depth + 1)) is not None]
        return None

    return [item for raw in value[:512] if (item := clean(raw)) is not None]


_MAX_VORTEX_FILE_CONFLICT_FILES_PER_MOD = 75_000
_MAX_VORTEX_FILE_CONFLICT_FILES_TOTAL = 600_000
_MAX_VORTEX_FILE_CONFLICT_PAIRS = 20_000


def _normalize_vortex_relative_file(value: Any) -> str | None:
    """Normalize one relative Vortex file path for Windows-style comparisons."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[a-zA-Z]:", raw):
        return None
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts).casefold()


def _scan_vortex_staged_file_inventory(
    folder: Path | None, *, remaining_total: int,
) -> tuple[set[str], bool, int, str | None]:
    """Scan a resolved Vortex staging folder without following reparse points."""
    if folder is None or not folder.is_dir():
        return set(), False, 0, "staging_folder_unavailable"
    found: set[str] = set()
    pending = [folder]
    scanned = 0
    complete = True
    reason: str | None = None
    limit = min(_MAX_VORTEX_FILE_CONFLICT_FILES_PER_MOD, max(0, remaining_total))
    if limit <= 0:
        return set(), False, 0, "transfer_file_scan_limit_reached"
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        relative = Path(entry.path).relative_to(folder).as_posix()
                        normalized = _normalize_vortex_relative_file(relative)
                        if normalized:
                            found.add(normalized)
                            scanned += 1
                        if scanned >= limit:
                            complete = False
                            reason = "file_scan_limit_reached"
                            pending.clear()
                            break
                    except OSError:
                        complete = False
                        reason = "file_entry_unreadable"
        except OSError:
            complete = False
            reason = "directory_unreadable"
    return found, complete, scanned, reason


def _vortex_conflict_mod_type(objects: list[dict[str, Any]]) -> str:
    """Return the Vortex mod type that decides where a mod is deployed.

    ``objects[0]`` is the Vortex mod record. Its ``type`` is authoritative and
    an empty string is a real value: the game's default mod type, which nearly
    every ordinary mod uses. A record without any type is deployed the same way.
    """
    native_type = objects[0].get("type") if objects else None
    if isinstance(native_type, str):
        return native_type.strip()
    mod_type, _ = _pick(objects, ("modTypeId", "type", "modType"))
    return str(mod_type if mod_type is not None else "").strip()


def _build_vortex_file_conflict_analysis(
    scan_sources: dict[str, dict[str, Any]], logger: logging.Logger,
    progress_callback: Any | None = None,
    *, deployment_file_owners: dict[str, str | None] | None = None,
    deployment_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare actual files of active Vortex mods and summarize override winners.

    A global MO2 priority is inferred only from actual shared files and only
    when all shared files of a pair have one consistent explicit Vortex winner.
    Mixed file winners remain file-scoped and are never flattened into one order.
    """
    if not scan_sources:
        return {"status": "not_requested", "scannedMods": 0, "fileEntries": 0, "pairs": [],
                "deploymentEvidenceAvailable": False}

    deployment_file_owners = deployment_file_owners if isinstance(deployment_file_owners, dict) else {}
    deployment_metadata = deployment_metadata if isinstance(deployment_metadata, dict) else {}
    deployment_evidence_available = deployment_metadata.get("usableForSelectedProfile") is True
    # The manifest covers one mod type only; "" is the game's default type.
    deployment_mod_type = str(deployment_metadata.get("modTypeId") or "").strip().casefold()

    inventories: dict[str, set[str]] = {}
    complete_by_mod: dict[str, bool] = {}
    reasons_by_mod: dict[str, str | None] = {}
    total_scanned = 0
    for mod_id in sorted(scan_sources, key=str.casefold):
        source = scan_sources[mod_id]
        folder = source.get("folder") if isinstance(source.get("folder"), Path) else None
        files, complete, scanned, reason = _scan_vortex_staged_file_inventory(
            folder, remaining_total=_MAX_VORTEX_FILE_CONFLICT_FILES_TOTAL - total_scanned,
        )
        inventories[mod_id] = files
        complete_by_mod[mod_id] = complete
        reasons_by_mod[mod_id] = reason
        total_scanned += scanned
        if logger:
            logger.debug(
                "Vortex staged file inventory: mod=%s name=%s type=%s files=%d complete=%s reason=%s",
                mod_id, source.get("name") or mod_id, source.get("modTypeId") or "<default>",
                scanned, complete, reason or "none",
            )
        if progress_callback:
            try:
                progress_callback(
                    len(inventories), len(scan_sources),
                    f"Indexed Vortex files: {source.get('name') or mod_id}", "file-conflicts",
                )
            except Exception:
                logger.debug("Vortex file-conflict progress callback failed for %s", mod_id, exc_info=True)

    path_owners: dict[tuple[str, str], list[str]] = {}
    for mod_id, files in inventories.items():
        # An empty type is the default mod type, not a missing one.
        mod_type = str(scan_sources[mod_id].get("modTypeId") or "").strip().casefold()
        for relative in files:
            path_owners.setdefault((mod_type, relative), []).append(mod_id)

    pair_stats: dict[tuple[str, str], dict[str, Any]] = {}
    pair_limit_hit = False
    # Files shared by few mods first: a readme or fomod file contained in nearly
    # every mod must not use up the pair limit before real conflicts are seen.
    for (mod_type, relative), owners in sorted(
        path_owners.items(), key=lambda item: (len(item[1]), item[0]),
    ):
        unique_owners = sorted(set(owners), key=str.casefold)
        if len(unique_owners) < 2:
            continue
        for index, left in enumerate(unique_owners):
            for right in unique_owners[index + 1:]:
                pair_key = (left, right)
                if pair_key not in pair_stats:
                    if len(pair_stats) >= _MAX_VORTEX_FILE_CONFLICT_PAIRS:
                        pair_limit_hit = True
                        break
                    left_overrides = {
                        normalized for raw in scan_sources[left].get("fileOverrides", [])
                        if (normalized := _normalize_vortex_relative_file(raw))
                    }
                    right_overrides = {
                        normalized for raw in scan_sources[right].get("fileOverrides", [])
                        if (normalized := _normalize_vortex_relative_file(raw))
                    }
                    pair_stats[pair_key] = {
                        "leftVortexModId": left,
                        "rightVortexModId": right,
                        "leftName": str(scan_sources[left].get("name") or left),
                        "rightName": str(scan_sources[right].get("name") or right),
                        "modTypeId": str(scan_sources[left].get("modTypeId") or ""),
                        "sharedFileCount": 0,
                        "leftWinsCount": 0,
                        "rightWinsCount": 0,
                        "bothOverrideCount": 0,
                        "unresolvedCount": 0,
                        "leftDeploymentWinsCount": 0,
                        "rightDeploymentWinsCount": 0,
                        "deploymentUnresolvedCount": 0,
                        "sampleFiles": [],
                        "_sharedPaths": set(),
                        "inventoryComplete": bool(complete_by_mod[left] and complete_by_mod[right]),
                        "scanWarnings": [value for value in (reasons_by_mod[left], reasons_by_mod[right]) if value],
                        "_leftOverrides": left_overrides,
                        "_rightOverrides": right_overrides,
                    }
                pair = pair_stats[pair_key]
                pair["_sharedPaths"].add(relative)
                pair["sharedFileCount"] += 1
                left_has = relative in pair["_leftOverrides"]
                right_has = relative in pair["_rightOverrides"]
                if left_has and right_has:
                    pair["bothOverrideCount"] += 1
                elif left_has:
                    pair["leftWinsCount"] += 1
                elif right_has:
                    pair["rightWinsCount"] += 1
                else:
                    pair["unresolvedCount"] += 1
                if deployment_evidence_available and mod_type == deployment_mod_type:
                    deployed_winner = deployment_file_owners.get(relative)
                    if deployed_winner == left:
                        pair["leftDeploymentWinsCount"] += 1
                    elif deployed_winner == right:
                        pair["rightDeploymentWinsCount"] += 1
                    else:
                        # The manifest can name a third mod, contain a merged
                        # source or omit an undeployed file. None of those facts
                        # establishes an order between this pair.
                        pair["deploymentUnresolvedCount"] += 1
                if len(pair["sampleFiles"]) < 8:
                    pair["sampleFiles"].append(relative)
            if pair_limit_hit:
                break
        if pair_limit_hit:
            break

    pairs: list[dict[str, Any]] = []
    for pair in pair_stats.values():
        exact_shared_paths = sorted(pair.pop("_sharedPaths", set()), key=str.casefold)
        if logger:
            log_order_pair_decision(
                logger, source="vortex-file-conflict-inventory",
                left=pair.get("leftName") or pair.get("leftVortexModId"),
                right=pair.get("rightName") or pair.get("rightVortexModId"),
                winner=None, loser=None, shared_path_count=pair.get("sharedFileCount", 0),
                shared_paths=exact_shared_paths, result="candidate_evidence_pending_mo2_graph_reconciliation",
                evidence={
                    "leftWins": pair.get("leftWinsCount", 0),
                    "rightWins": pair.get("rightWinsCount", 0),
                    "bothOverride": pair.get("bothOverrideCount", 0),
                    "unresolved": pair.get("unresolvedCount", 0),
                    "deploymentLeftWins": pair.get("leftDeploymentWinsCount", 0),
                    "deploymentRightWins": pair.get("rightDeploymentWinsCount", 0),
                    "deploymentUnresolved": pair.get("deploymentUnresolvedCount", 0),
                    "inventoryComplete": pair.get("inventoryComplete") is True,
                },
            )
        pair.pop("_leftOverrides", None)
        pair.pop("_rightOverrides", None)
        pairs.append(pair)
    pairs.sort(key=lambda item: (
        str(item.get("leftName") or "").casefold(),
        str(item.get("rightName") or "").casefold(),
    ))
    all_complete = all(complete_by_mod.values()) and not pair_limit_hit
    status = "complete" if all_complete else "partial"
    result = {
        "status": status,
        "scannedMods": len(scan_sources),
        "fileEntries": total_scanned,
        "pairsAnalyzed": len(pairs),
        "pairLimitReached": pair_limit_hit,
        "deploymentEvidenceAvailable": bool(deployment_evidence_available),
        "deployment": deepcopy(deployment_metadata),
        "pairs": pairs,
    }
    if logger:
        logger.info(
            "Vortex actual file-conflict analysis completed: status=%s active_mods_scanned=%d file_entries=%d pairs=%d pair_limit_reached=%s deployment_evidence=%s deployment_mapped_files=%s; only a consistent deployed winner or explicit consistent fileOverrides can establish a global order",
            status, len(scan_sources), total_scanned, len(pairs), pair_limit_hit,
            deployment_evidence_available, deployment_metadata.get("mappedFiles", 0),
        )
        for pair in pairs:
            logger.debug(
                "Vortex file-conflict pair evidence: left=%s right=%s mod_type=%s shared_files=%d left_wins=%d right_wins=%d both_override=%d unresolved=%d inventory_complete=%s",
                pair["leftName"], pair["rightName"], pair["modTypeId"] or "<default>", pair["sharedFileCount"],
                pair["leftWinsCount"], pair["rightWinsCount"], pair["bothOverrideCount"],
                pair["unresolvedCount"], pair["inventoryComplete"],
            )
    return result


def _read_active_vortex_deployment_file_owners(
    state: dict[str, Any], game_id: str, selected_profile_id: str | None,
    scan_sources: dict[str, dict[str, Any]], logger: logging.Logger,
) -> tuple[dict[str, str | None], dict[str, Any]]:
    """Read Vortex's current deployment manifest as winner evidence.

    The manifest describes the *currently deployed* profile, not an arbitrary
    saved profile. It is therefore used only when the selected profile and
    selected game are the actual active Vortex selection. File paths and
    staging source names are normalized as safe relative paths; ambiguous,
    merged, third-party or unmapped sources never create a winner.
    """
    metadata: dict[str, Any] = {
        "status": "not_available",
        "path": None,
        "selectedProfileId": str(selected_profile_id or ""),
        "activeProfileId": None,
        "activeGameId": None,
        "usableForSelectedProfile": False,
        "fileCount": 0,
        "mappedFiles": 0,
        "unmappedSources": 0,
        "ambiguousFiles": 0,
        "ignoredNonDefaultTargets": 0,
    }
    settings = _obj(state.get("settings"))
    game_mode = _obj(settings.get("gameMode"))
    profile_settings = _obj(settings.get("profiles"))
    active_profile_id = str(profile_settings.get("activeProfileId") or "").strip()
    active_game_id = str(game_mode.get("current") or "").strip()
    metadata["activeProfileId"] = active_profile_id or None
    metadata["activeGameId"] = active_game_id or None
    if not selected_profile_id or active_profile_id.casefold() != str(selected_profile_id).strip().casefold():
        metadata["status"] = "selected_profile_is_not_active"
        logger.info(
            "Vortex deployment manifest winner evidence skipped: selected profile is not the active profile (selected=%s active=%s)",
            selected_profile_id or "<none>", active_profile_id or "<none>",
        )
        return {}, metadata
    if active_game_id.casefold() != str(game_id).strip().casefold():
        metadata["status"] = "selected_game_is_not_active"
        logger.info(
            "Vortex deployment manifest winner evidence skipped: selected game is not the active game (selected=%s active=%s)",
            game_id, active_game_id or "<none>",
        )
        return {}, metadata

    game_mode_discovered = _obj(game_mode.get("discovered"))
    discovered_entry: dict[str, Any] = {}
    for key, value in game_mode_discovered.items():
        if str(key).casefold() == str(game_id).casefold() and isinstance(value, dict):
            discovered_entry = value
            break
    game_path_raw = next((discovered_entry.get(field) for field in ("path", "gamePath", "installPath")
                          if isinstance(discovered_entry.get(field), str) and discovered_entry.get(field).strip()), None)
    if not game_path_raw:
        metadata["status"] = "game_install_path_unavailable"
        logger.info("Vortex deployment manifest winner evidence unavailable: no discovered game path for %s", game_id)
        return {}, metadata
    game_root = Path(os.path.expandvars(str(game_path_raw))).expanduser()
    if not game_root.is_absolute():
        metadata["status"] = "game_install_path_not_absolute"
        logger.warning("Vortex deployment manifest winner evidence rejected: discovered game path is not absolute: %s", game_path_raw)
        return {}, metadata
    game_root = game_root.resolve(strict=False)
    candidates = (game_root / "Data" / "vortex.deployment.json", game_root / "vortex.deployment.json")
    manifest_path = next((path for path in candidates if path.is_file()), None)
    if manifest_path is None:
        metadata["status"] = "manifest_not_found"
        return {}, metadata
    metadata["path"] = str(manifest_path)
    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        metadata["status"] = "manifest_invalid"
        metadata["error"] = str(exc)
        logger.warning("Vortex deployment manifest winner evidence could not be read: %s: %s", manifest_path, exc)
        return {}, metadata
    if not isinstance(raw_manifest, dict):
        metadata["status"] = "manifest_invalid"
        metadata["error"] = "manifest root is not an object"
        return {}, metadata
    raw_files = raw_manifest.get("files", [])
    if isinstance(raw_files, dict):
        entries = list(raw_files.values())
    elif isinstance(raw_files, list):
        entries = raw_files
    else:
        metadata["status"] = "manifest_invalid"
        metadata["error"] = "files field is neither an array nor an object"
        return {}, metadata
    metadata["fileCount"] = len(entries)

    # Vortex writes one manifest per mod type: ``vortex.deployment.json`` for the
    # default type "" and ``vortex.deployment.<type>.json`` for every other one.
    # Only the unsuffixed file is read here, so it describes the default type
    # whenever such mods exist; never project its winner onto another type.
    scanned_types = {str(item.get("modTypeId") or "").strip().casefold()
                     for item in scan_sources.values() if isinstance(item, dict)}
    manifest_type = str(raw_manifest.get("modTypeId") or raw_manifest.get("modType") or "").strip().casefold()
    if not manifest_type and len(scanned_types) == 1:
        manifest_type = next(iter(scanned_types))
    elif not manifest_type and len(scanned_types) > 1 and "" not in scanned_types:
        metadata["status"] = "ambiguous_mod_type"
        metadata["ignoredNonDefaultTargets"] = len(entries)
        logger.info(
            "Vortex deployment manifest winner evidence skipped: active staging inventory spans multiple mod types and the manifest does not declare its mod type (%d types)",
            len(scanned_types),
        )
        return {}, metadata

    source_to_mods: dict[str, list[str]] = {}
    for mod_key, source in scan_sources.items():
        if not isinstance(source, dict):
            continue
        installation_path = _normalize_vortex_relative_file(source.get("installationPath"))
        if installation_path:
            source_to_mods.setdefault(installation_path, []).append(str(mod_key))

    file_owners: dict[str, str | None] = {}
    unmapped_sources: set[str] = set()
    ambiguous_files = 0
    ignored_targets = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        rel_path = _normalize_vortex_relative_file(entry.get("relPath"))
        raw_source = entry.get("source")
        source_path = _normalize_vortex_relative_file(raw_source)
        target = entry.get("target")
        if not rel_path or (target not in (None, "")):
            ignored_targets += 1
            continue
        # A merge may have several contributors; the plain source field does
        # not establish a total ordering for that merged file.
        merged = entry.get("merged")
        matches = source_to_mods.get(source_path or "", [])
        if not source_path or len(matches) != 1 or (isinstance(merged, list) and bool(merged)):
            if source_path and not matches:
                unmapped_sources.add(source_path)
            if rel_path in file_owners:
                file_owners[rel_path] = None
            else:
                file_owners[rel_path] = None
            ambiguous_files += 1
            continue
        mod_key = matches[0]
        if rel_path in file_owners and file_owners[rel_path] != mod_key:
            file_owners[rel_path] = None
            ambiguous_files += 1
        else:
            file_owners[rel_path] = mod_key

    mapped_files = sum(1 for value in file_owners.values() if value is not None)
    metadata.update({
        "status": "valid" if mapped_files else "no_mapped_file_owners",
        "usableForSelectedProfile": bool(mapped_files),
        "mappedFiles": mapped_files,
        "unmappedSources": len(unmapped_sources),
        "ambiguousFiles": ambiguous_files,
        "ignoredNonDefaultTargets": ignored_targets,
        "modTypeId": manifest_type or None,
    })
    logger.info(
        "Vortex active-profile deployment winners loaded (read-only): path=%s selected_profile=%s files=%d mapped=%d unmapped_sources=%d ambiguous=%d ignored_non_default_targets=%d",
        manifest_path, selected_profile_id, len(entries), mapped_files,
        len(unmapped_sources), ambiguous_files, ignored_targets,
    )
    return file_owners, metadata


def _safe_vortex_profile_mod_state(value: Any) -> dict[str, Any]:
    """Preserve the stable per-profile enablement fields observed in state.v2."""
    state = _obj(value)
    result: dict[str, Any] = {}
    if isinstance(state.get("enabled"), bool):
        result["enabled"] = state["enabled"]
    enabled_time = state.get("enabledTime")
    if isinstance(enabled_time, int) and not isinstance(enabled_time, bool) and enabled_time >= 0:
        result["enabledTime"] = enabled_time
    return result


def _safe_vortex_download_metadata(value: Any) -> dict[str, Any]:
    """Preserve stable download linkage metadata, excluding signed URLs and expiry."""
    download = _obj(value)
    result: dict[str, Any] = {}
    for key in ("fileMD5", "fileTime", "game", "installed", "localPath", "size", "state"):
        if key in download:
            candidate = download[key]
            if key == "localPath" and isinstance(candidate, str):
                candidate = Path(candidate.replace("\\", "/")).name
            elif key == "installed" and isinstance(candidate, dict):
                # installed.modId is the local Vortex storage key, not a Nexus
                # identifier. Preserve only the non-identifying game context.
                candidate = dict(candidate)
                candidate.pop("modId", None)
                candidate.pop("mod_id", None)
            try:
                json.dumps(candidate, ensure_ascii=False)
            except (TypeError, ValueError):
                continue
            result[key] = candidate
    info = _obj(download.get("modInfo"))
    if info:
        safe_info: dict[str, Any] = {}
        if isinstance(info.get("source"), str):
            safe_info["source"] = info["source"]
        meta = _obj(info.get("meta"))
        if meta:
            details = _obj(meta.get("details"))
            safe_details = {key: details[key] for key in (
                "author", "category", "description", "fileId", "homepage", "url", "modId",
            ) if key in details}
            safe_meta = {key: meta[key] for key in (
                "archived", "domainName", "fileMD5", "fileName",
                "fileSizeBytes", "fileVersion", "gameId", "logicalFileName",
                "source", "sourceURI", "status",
            ) if key in meta}
            if safe_details:
                safe_meta["details"] = safe_details
            source_uri = safe_meta.get("sourceURI")
            if isinstance(source_uri, str):
                safe_meta["sourceURI"] = source_uri.split("?", 1)[0].split("#", 1)[0]
            # Never retain a transient signed URL, access token, or expiry.
            safe_info["meta"] = safe_meta
        nexus = _obj(info.get("nexus"))
        ids = _obj(nexus.get("ids"))
        if ids:
            safe_info["nexus"] = {"ids": {key: ids[key] for key in ("fileId", "gameId", "modId") if key in ids}}
        if safe_info:
            result["modInfo"] = safe_info
    # Keep only stable fields; sanitize nested metadata and retain the archive
    # basename because Vortex needs it to link a download record after import.
    local_name = result.get("localPath")
    cleaned = sanitize_collection_value(result)
    if not isinstance(cleaned, dict):
        cleaned = {}
    if isinstance(local_name, str) and local_name.strip():
        cleaned["localPath"] = local_name.replace("\\", "/").rsplit("/", 1)[-1]
    # The sanitizer cannot tell a public mod author from the owner of a Collection.
    details = _obj(_obj(_obj(cleaned.get("modInfo")).get("meta")).get("details"))
    if "author" in details:
        details.pop("author")
        author = public_mod_credits({}, result).get("author")
        if author:
            details["author"] = author
    return cleaned


def _safe_rules(value: Any) -> list[dict[str, Any]]:
    """Preserve and merge complete bounded Vortex rules from both Redux locations.

    Some Vortex versions/extensions write mod rules at ``mod.rules`` while
    others expose additional rules at ``mod.attributes.rules``.  Both arrays
    are independent sources; preferring one silently discards rules from the
    other.  Merge them in stable order and de-duplicate identical records.
    """
    if not isinstance(value, dict):
        return []
    attrs = _obj(value.get("attributes"))
    rule_sources = [value.get("rules"), attrs.get("rules")]

    def safe_value(item: Any, depth: int = 0) -> Any:
        if depth > 6:
            return None
        if item is None or isinstance(item, (str, int, float, bool)):
            return item
        if isinstance(item, dict):
            result: dict[str, Any] = {}
            for key, child in list(item.items())[:64]:
                if isinstance(key, str) and child is not None:
                    cleaned = safe_value(child, depth + 1)
                    if cleaned is not None:
                        result[key] = cleaned
            return result
        if isinstance(item, list):
            return [cleaned for child in item[:128]
                    if (cleaned := safe_value(child, depth + 1)) is not None]
        return None

    output: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rules in rule_sources:
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            clean = safe_value(rule)
            if not isinstance(clean, dict) or not clean:
                continue
            marker = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if marker in seen:
                continue
            seen.add(marker)
            output.append(clean)
            if len(output) >= 512:
                return output
    return output


def _find_installer_choices(value: Any) -> tuple[Any | None, str | None]:
    """Find Vortex's persisted installerChoices attribute without assuming its nesting."""
    stack: list[tuple[Any, str]] = [(value, "mod")]
    visited: set[int] = set()
    nodes = 0
    while stack and nodes < 20000:
        current, path = stack.pop()
        nodes += 1
        if isinstance(current, dict):
            marker = id(current)
            if marker in visited:
                continue
            visited.add(marker)
            candidate = current.get("installerChoices")
            if isinstance(candidate, dict) and candidate.get("type") == "fomod":
                return candidate, f"{path}.installerChoices"
            # Also support the original instruction representation emitted by
            # Vortex's installer: { type: "attribute", key: "installerChoices", value: ... }.
            if current.get("type") == "attribute" and current.get("key") == "installerChoices":
                candidate = current.get("value")
                if isinstance(candidate, dict) and candidate.get("type") == "fomod":
                    return candidate, f"{path}.value"
            # Prefer attributes and persisted installation metadata, while allowing
            # nested state shapes used by different Vortex releases.
            for key, child in reversed(list(current.items())):
                if isinstance(child, (dict, list)):
                    stack.append((child, f"{path}.{key}"))
        elif isinstance(current, list):
            for index, child in enumerate(current):
                if isinstance(child, (dict, list)):
                    stack.append((child, f"{path}[{index}]"))
    return None, None


_ARCHIVE_READER_TIMEOUT_SECONDS = 30


def _find_seven_zip_executable() -> str | None:
    r"""Find the 7-Zip command-line executable, including 7zFM installations.

    ``7zFM.exe`` is the graphical File Manager, not the command-line tool. When
    it is found, resolve its sibling ``7z.exe`` and invoke that executable.
    Standard Program Files, per-user installations, PATH and registry paths
    are checked so an installation such as ``C:\Program Files\7-Zip`` is
    recognized even when neither executable is on PATH.
    """
    def cli_from_gui(gui_path: str | Path) -> str | None:
        gui = Path(gui_path).expanduser()
        try:
            if gui.is_file() and gui.name.casefold() == "7zfm.exe":
                cli = gui.with_name("7z.exe")
                if cli.is_file():
                    return str(cli.resolve())
        except OSError:
            return None
        return None

    def cli_from_install_dir(directory: str | Path) -> str | None:
        folder = Path(directory).expanduser()
        try:
            # Explicitly recognize the GUI executable first, then resolve the
            # sibling CLI from that installation. Never pass command-line
            # arguments to 7zFM.exe itself.
            gui = folder / "7zFM.exe"
            if gui.is_file():
                resolved = cli_from_gui(gui)
                if resolved:
                    return resolved
            cli = folder / "7z.exe"
            if cli.is_file():
                return str(cli.resolve())
        except OSError:
            return None

    # Prefer actual CLI binaries already available through PATH.
    for executable in ("7z", "7zz", "7za", "7z.exe"):
        found = shutil.which(executable)
        if found:
            return found

    # Some users add only the File Manager to PATH. Resolve its sibling CLI.
    for executable in ("7zFM", "7zFM.exe"):
        found = shutil.which(executable)
        if found:
            resolved = cli_from_gui(found)
            if resolved:
                return resolved

    program_roots = [
        os.environ.get("ProgramW6432"),
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
    ]
    for raw_root in program_roots:
        if not raw_root:
            continue
        candidate = cli_from_install_dir(Path(raw_root) / "7-Zip")
        if candidate:
            return candidate

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidate = cli_from_install_dir(Path(local_app_data) / "Programs" / "7-Zip")
        if candidate:
            return candidate

    # 7-Zip also registers its install directory. This catches custom paths
    # that are not in PATH or one of the standard Program Files directories.
    if os.name == "nt":
        try:
            import winreg  # type: ignore[import-not-found]

            registry_locations = (
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\7-Zip"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\7-Zip"),
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\7-Zip"),
            )
            for hive, key_name in registry_locations:
                try:
                    with winreg.OpenKey(hive, key_name) as key:
                        install_dir, _ = winreg.QueryValueEx(key, "Path")
                    candidate = cli_from_install_dir(str(install_dir))
                    if candidate:
                        return candidate
                except (OSError, ValueError):
                    continue
        except ImportError:
            pass
    return None


def _find_unrar_executable() -> str | None:
    """Find UnRAR from PATH or a conventional WinRAR installation folder."""
    found = shutil.which("unrar") or shutil.which("UnRAR.exe")
    if found:
        return found
    for root_name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        raw_root = os.environ.get(root_name)
        if not raw_root:
            continue
        candidate = Path(raw_root) / "WinRAR" / "UnRAR.exe"
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


def _external_archive_readers(archive_suffix: str) -> list[tuple[str, str]]:
    """Return available archive readers in preferred order.

    7-Zip supports both RAR (including modern RAR5) and 7z. bsdtar is a useful
    libarchive-backed alternative. UnRAR is a RAR-only fallback.
    """
    readers: list[tuple[str, str]] = []
    seven_zip = _find_seven_zip_executable()
    if seven_zip:
        readers.append(("7zip", seven_zip))

    bsdtar = shutil.which("bsdtar")
    if bsdtar:
        readers.append(("bsdtar", bsdtar))

    if archive_suffix == ".rar":
        unrar = _find_unrar_executable()
        if unrar:
            readers.append(("unrar", unrar))
    return readers


def _parse_seven_zip_listing(output: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines() + [""]:
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        if " = " in line:
            key, value = line.split(" = ", 1)
            current[key.strip()] = value.strip()
    return entries


def _archive_entry_is_fomod_module_config(member_name: str, *, is_directory: bool = False) -> bool:
    """Return whether an archive member is ModuleConfig.xml inside a fomod folder.

    Both the ``fomod`` folder and ``ModuleConfig.xml`` filename are compared
    case-insensitively. Wrapper directories are allowed, e.g.
    ``wrapper/FOMOD/ModuleConfig.xml``. A folder marker, Info.xml, readme, or
    other file inside ``fomod`` is not sufficient.
    """
    if is_directory or not isinstance(member_name, str) or not member_name.strip():
        return False
    normalized = member_name.replace("\\", "/").strip()
    if normalized.endswith("/"):
        return False
    parts = [part for part in normalized.strip("/").split("/") if part]
    if len(parts) < 2 or parts[-1].casefold() != "moduleconfig.xml":
        return False
    # ModuleConfig.xml must be directly inside the fomod folder, not merely
    # somewhere in a nested subdirectory below an unrelated folder.
    return parts[-2].casefold() == "fomod"


def _fomod_folder_path_for_module_config(member_name: str) -> str:
    """Return the archive path through the first fomod path component."""
    parts = [part for part in member_name.replace("\\", "/").strip("/").split("/") if part]
    for index, part in enumerate(parts[:-1]):
        if part.casefold() == "fomod":
            return "/".join(parts[:index + 1])
    return ""


def _archive_subprocess_kwargs(*, background: bool = False) -> dict[str, Any]:
    """Hide console archive utilities on Windows; never flash a CMD window.

    ``background`` leaves the window of MMT the first turn on a busy processor.
    """
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        "startupinfo": startupinfo,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | (getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0) if background else 0),
    }


def _run_archive_reader(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Run an archive-listing utility without displaying a console window."""
    kwargs.update(_archive_subprocess_kwargs(background=True))
    return subprocess.run(args, **kwargs)


def _inspect_with_external_reader(archive_path: Path) -> dict[str, Any]:
    """Check RAR/7z archive member paths only; do not extract or parse files."""
    suffix = archive_path.suffix.casefold()
    readers = _external_archive_readers(suffix)
    if not readers:
        if suffix == ".rar":
            reason = "rar_reader_not_available_install_7zip_unrar_or_bsdtar"
        elif suffix == ".7z":
            reason = "seven_zip_not_available"
        else:
            reason = "external_archive_reader_not_available"
        return {"status": "unverified", "source": "local_archive", "reason": reason,
                "reader": None}

    from .fomod_reconstruction import known_module_config_identity
    known = known_module_config_identity(archive_path) or {}
    if known.get("moduleConfigIdentityState") == "not_present":
        return {
            "status": "absent", "source": "local_archive",
            "checked": "case_insensitive_fomod_moduleconfig_xml", "reader": readers[0][0],
        }
    known_path = str(known.get("moduleConfigPath") or "")
    if _archive_entry_is_fomod_module_config(known_path):
        return {
            "status": "present_module_config", "source": "local_archive",
            "fomodFolderPath": _fomod_folder_path_for_module_config(known_path),
            "moduleConfigPath": known_path,
            "checked": "case_insensitive_fomod_moduleconfig_xml", "reader": readers[0][0],
        }

    last_error: dict[str, Any] | None = None
    for reader_name, executable in readers:
        try:
            if reader_name == "7zip":
                listing = _run_archive_reader(
                    [executable, "l", "-slt", "-sccUTF-8", str(archive_path)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = {"reason": "archive_reader_could_not_list_archive",
                                  "reader": reader_name, "toolExitCode": listing.returncode}
                    continue
                found = next((entry.get("Path", "") for entry in _parse_seven_zip_listing(listing.stdout)
                              if _archive_entry_is_fomod_module_config(
                                  entry.get("Path", ""),
                                  is_directory=entry.get("Folder", "-").strip() == "+",
                              )), None)
            elif reader_name == "bsdtar":
                listing = _run_archive_reader(
                    [executable, "-tf", str(archive_path)],
                    capture_output=True, text=True, errors="replace",
                    timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = {"reason": "archive_reader_could_not_list_archive",
                                  "reader": reader_name, "toolExitCode": listing.returncode}
                    continue
                found = next((line.strip() for line in listing.stdout.splitlines()
                              if _archive_entry_is_fomod_module_config(line.strip())), None)
            else:  # unrar: list names only; archive contents are never extracted
                listing = _run_archive_reader(
                    [executable, "lb", "-idq", "-p-", str(archive_path)],
                    capture_output=True, text=True, errors="replace",
                    timeout=_ARCHIVE_READER_TIMEOUT_SECONDS, check=False,
                )
                if listing.returncode != 0:
                    last_error = {"reason": "archive_reader_could_not_list_archive",
                                  "reader": reader_name, "toolExitCode": listing.returncode}
                    continue
                found = next((line.strip() for line in listing.stdout.splitlines()
                              if _archive_entry_is_fomod_module_config(line.strip())), None)

            if found is not None:
                normalized_found = found.replace("\\", "/")
                return {
                    "status": "present_module_config", "source": "local_archive",
                    "fomodFolderPath": _fomod_folder_path_for_module_config(normalized_found),
                    "moduleConfigPath": normalized_found,
                    "checked": "case_insensitive_fomod_moduleconfig_xml", "reader": reader_name,
                }
            return {
                "status": "absent", "source": "local_archive",
                "checked": "case_insensitive_fomod_moduleconfig_xml", "reader": reader_name,
            }
        except subprocess.TimeoutExpired:
            last_error = {"reason": "archive_reader_timed_out", "reader": reader_name}
        except (OSError, subprocess.SubprocessError) as exc:
            last_error = {"reason": "archive_inspection_failed", "reader": reader_name,
                          "exception": type(exc).__name__}

    return {"status": "unverified", "source": "local_archive",
            **(last_error or {"reason": "archive_inspection_failed"})}


def _inspect_fomod_archive(archive_path: Path) -> dict[str, Any]:
    """Check whether RAR, ZIP, or 7z contains fomod/ModuleConfig.xml.

    The ``fomod`` folder and ``ModuleConfig.xml`` filename are matched
    case-insensitively, including under wrapper directories. ZIP is inspected
    with Python's zipfile module. RAR/7z are listed with 7-Zip, bsdtar, or
    UnRAR. No archive member is extracted, opened, or parsed.
    External tools are launched without a visible Windows console window.
    """
    if not archive_path.is_file():
        return {"status": "unverified", "source": "local_archive", "reason": "archive_not_available"}

    suffix = archive_path.suffix.casefold()
    if suffix not in {".zip", ".zipx", ".rar", ".7z"}:
        return {"status": "unverified", "source": "local_archive",
                "reason": "unsupported_archive_format", "reader": None}

    if suffix in {".zip", ".zipx"} or zipfile.is_zipfile(archive_path):
        try:
            with zipfile.ZipFile(archive_path, "r") as archive:
                found = next((item.filename for item in archive.infolist()
                              if _archive_entry_is_fomod_module_config(
                                  item.filename, is_directory=item.is_dir()
                              )), None)
            if found is None:
                return {"status": "absent", "source": "local_archive",
                        "checked": "case_insensitive_fomod_moduleconfig_xml", "reader": "python_zipfile"}
            normalized_found = found.replace("\\", "/")
            return {"status": "present_module_config", "source": "local_archive",
                    "fomodFolderPath": _fomod_folder_path_for_module_config(normalized_found),
                    "moduleConfigPath": normalized_found,
                    "checked": "case_insensitive_fomod_moduleconfig_xml", "reader": "python_zipfile"}
        except (OSError, zipfile.BadZipFile, RuntimeError, KeyError):
            return {"status": "unverified", "source": "local_archive",
                    "reason": "zip_archive_corrupt_or_member_unreadable", "reader": "python_zipfile"}

    if suffix in {".rar", ".7z"}:
        return _inspect_with_external_reader(archive_path)

    return {"status": "unverified", "source": "local_archive",
            "reason": "unsupported_archive_format", "reader": None}

def _vortex_download_directory_configured(state: dict[str, Any]) -> bool:
    downloads_settings = _obj(_obj(state.get("settings")).get("downloads"))
    raw_root = downloads_settings.get("path") or downloads_settings.get("downloadPath")
    return isinstance(raw_root, str) and bool(raw_root.strip())


def _vortex_download_directories(state: dict[str, Any],
                                 snapshot: VortexStateFile | None,
                                 game_id: str) -> list[Path]:
    """Return configured and conventional Vortex download roots, without scanning recursively."""
    settings = _obj(state.get("settings"))
    downloads_settings = _obj(settings.get("downloads"))
    raw_root = downloads_settings.get("path") or downloads_settings.get("downloadPath")
    roots: list[Path] = []
    if isinstance(raw_root, str) and raw_root.strip():
        resolved = raw_root.strip()
        replacements = {
            "{USERDATA}": str(snapshot.root) if snapshot else "",
            "{USERNAME}": (os.environ.get("USERNAME") or os.environ.get("USER") or Path.home().name),
            "{GAME}": game_id,
        }
        for token, replacement in replacements.items():
            if replacement:
                resolved = re.sub(re.escape(token), lambda _match, value=replacement: value,
                                  resolved, flags=re.IGNORECASE)
        resolved = os.path.expandvars(resolved)
        candidate = Path(resolved).expanduser()
        # On Windows this is handled by Path.is_absolute(). The explicit drive
        # check also prevents a Windows path from being mistaken for a relative
        # directory when a snapshot is inspected on another platform.
        windows_absolute = bool(len(resolved) >= 3 and resolved[1] == ":"
                                and resolved[2] in {"\\", "/"})
        if not candidate.is_absolute() and not windows_absolute and snapshot is not None:
            candidate = snapshot.root / candidate
        roots.append(candidate)

    if snapshot is not None:
        roots.extend((snapshot.root / "downloads", snapshot.root.parent / "downloads"))

    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        try:
            marker = os.path.normcase(str(root.expanduser().resolve(strict=False)))
        except (OSError, RuntimeError, ValueError):
            marker = os.path.normcase(str(root))
        if marker not in seen:
            unique.append(root.expanduser())
            seen.add(marker)
    return unique


def _resolve_vortex_download_archive(state: dict[str, Any], mod: dict[str, Any],
                                     download: dict[str, Any], snapshot: VortexStateFile | None,
                                     game_id: str) -> tuple[Path | None, dict[str, Any]]:
    """Resolve Vortex's archive even when localPath contains only a filename.

    Vortex snapshots can store localPath as an absolute path or merely as a
    basename. In the latter case it must be joined to settings.downloads.path.
    No recursive directory walk is performed. The configured root and its
    immediate child folders are checked to support Vortex folders such as
    ``Downloads/skyrim`` even when the game id is ``skyrimse``.
    """
    download_attrs = _obj(download.get("attributes"))
    download_info = _obj(download.get("modInfo"))
    download_meta = _obj(download_info.get("meta"))
    mod_attrs = _obj(mod.get("attributes"))
    value, source_key = _pick([download, download_attrs], ("localPath", "filePath", "path"))
    if not value:
        value, source_key = _pick([download_meta, download_info, mod_attrs, mod],
                                  ("fileName", "archiveName", "filename"))
        if source_key:
            source_key = f"modInfo.meta.{source_key}" if source_key in download_meta else source_key

    if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
        return None, {"reason": "no_local_archive_path", "pathSource": None,
                      "archiveName": None, "downloadDirectoryConfigured": _vortex_download_directory_configured(state)}

    raw_value = os.path.expandvars(str(value).strip()).strip('"')
    raw_path = Path(raw_value).expanduser()
    archive_name = raw_value.replace("\\", "/").rsplit("/", 1)[-1]
    windows_absolute = bool(len(raw_value) >= 3 and raw_value[1] == ":"
                            and raw_value[2] in {"\\", "/"})
    candidates: list[tuple[Path, str]] = []
    candidate_labels: list[str] = []
    seen_candidates: set[str] = set()

    def add_candidate(candidate: Path, origin: str) -> None:
        try:
            marker = os.path.normcase(str(candidate.expanduser().resolve(strict=False)))
        except (OSError, RuntimeError, ValueError):
            marker = os.path.normcase(str(candidate))
        if marker in seen_candidates:
            return
        seen_candidates.add(marker)
        candidates.append((candidate, origin))
        if origin not in candidate_labels:
            candidate_labels.append(origin)

    source_label = source_key or "localPath"
    if raw_path.is_absolute() or windows_absolute:
        # Prefer the exact path Vortex recorded. If it became stale after a
        # download-folder move, still try the filename in the currently
        # configured Vortex download root and its game-specific subfolder.
        add_candidate(raw_path, f"{source_label}:absolute")
        relative_lookup = Path(raw_path.name)
    else:
        # Vortex keeps one global download root with a separate subfolder for
        # each managed game. Check both layouts: older/hand-imported archives
        # directly in the root and the normal <root>/<gameId>/<archive> layout.
        relative_lookup = raw_path

    for directory in _vortex_download_directories(state, snapshot, game_id):
        add_candidate(directory / relative_lookup,
                      f"{source_label}+downloads_dir_candidate")
        if game_id:
            add_candidate(directory / game_id / relative_lookup,
                          f"{source_label}+game_id_subfolder_candidate")

        # Some existing Vortex installations use a human-readable game folder
        # such as ``skyrim`` rather than the extension's game id (``skyrimse``).
        # Check each immediate child folder for the exact archive name. This is
        # intentionally one level only: never recursively walk a large downloads
        # tree during profile transfer. Prefer the configured game-id folder
        # above, then examine other child folders in a stable order.
        try:
            child_directories = sorted(
                (child for child in directory.iterdir() if child.is_dir()),
                key=lambda child: child.name.casefold(),
            )
        except (OSError, PermissionError, RuntimeError, ValueError):
            child_directories = []
        for child_directory in child_directories:
            if game_id and child_directory.name.casefold() == game_id.casefold():
                continue
            add_candidate(
                child_directory / relative_lookup,
                f"{source_label}+download_child_folder_candidate[{child_directory.name}]",
            )

        # If Vortex stored a relative path with folders, also retry only its
        # basename in the root, game-id folder and immediate child folders.
        if relative_lookup.name != str(relative_lookup):
            add_candidate(directory / relative_lookup.name,
                          f"{source_label}_basename+downloads_dir_candidate")
            if game_id:
                add_candidate(directory / game_id / relative_lookup.name,
                              f"{source_label}_basename+game_id_subfolder_candidate")
            for child_directory in child_directories:
                if game_id and child_directory.name.casefold() == game_id.casefold():
                    continue
                add_candidate(
                    child_directory / relative_lookup.name,
                    f"{source_label}_basename+download_child_folder_candidate[{child_directory.name}]",
                )

    for candidate, origin in candidates:
        try:
            if candidate.is_file():
                return candidate.resolve(), {
                    "reason": None, "pathSource": origin, "archiveName": candidate.name,
                    "downloadDirectoryConfigured": _vortex_download_directory_configured(state),
                    "candidateLocationsTried": candidate_labels,
                }
        except (OSError, RuntimeError, ValueError):
            continue

    return None, {
        "reason": "archive_path_not_found",
        "pathSource": source_label,
        "archiveName": archive_name,
        "downloadDirectoryConfigured": _vortex_download_directory_configured(state),
        "candidateLocationsTried": candidate_labels,
    }


def build_vortex_archive_size_inventory(
    state: dict[str, Any], mods: dict[str, Any], downloads: dict[str, Any] | None,
    game_id: str, user_data_root: str | Path | None, logger: logging.Logger,
) -> dict[str, int]:
    """Read exact local archive byte sizes for Vortex matching targets.

    This is filesystem metadata only: it does not open or hash archive content.
    Results are indexed by persistent mod key and synthetic unlinked-download key.
    """
    if not user_data_root:
        logger.warning("Archive file size matching is enabled, but the Vortex user-data folder is unavailable.")
        return {}
    root = Path(user_data_root).expanduser()
    snapshot = VortexStateFile(
        path=root / "state.v2", root=root, kind="live",
        modified_at=datetime.now(timezone.utc), age_seconds=0.0,
    )
    download_records = downloads if isinstance(downloads, dict) else {}
    mod_records = mods if isinstance(mods, dict) else {}
    result: dict[str, int] = {}
    path_sizes: dict[str, int] = {}

    def size_candidate(mod_record: dict[str, Any], download_record: dict[str, Any], archive_id: str) -> int | None:
        try:
            archive_path, _resolution = _resolve_vortex_download_archive(
                state, mod_record, download_record, snapshot, game_id,
            )
            if archive_path is None or archive_path.is_symlink() or not archive_path.is_file():
                return None
            marker = os.path.normcase(os.path.abspath(os.fspath(archive_path)))
            if marker not in path_sizes:
                path_sizes[marker] = int(archive_path.stat().st_size)
            return path_sizes[marker]
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(
                "Could not read Vortex target archive size: archiveId=%s error=%s",
                archive_id, exc,
            )
            return None

    for mod_key, raw_mod in mod_records.items():
        if not isinstance(raw_mod, dict):
            continue
        attrs = _obj(raw_mod.get("attributes"))
        archive_id = raw_mod.get("archiveId") or raw_mod.get("downloadId") or attrs.get("archiveId") or attrs.get("downloadId")
        if archive_id in (None, ""):
            continue
        archive_id_text = str(archive_id)
        download = download_records.get(archive_id_text)
        if not isinstance(download, dict):
            continue
        size = size_candidate(raw_mod, download, archive_id_text)
        if size is not None:
            result[str(mod_key)] = size

    for archive_id, raw_download in download_records.items():
        if not isinstance(raw_download, dict):
            continue
        installed = _obj(raw_download.get("installed"))
        if str(installed.get("modId") or "").strip():
            continue
        resolver_mod = {
            "archiveId": str(archive_id),
            "attributes": _obj(raw_download.get("attributes")),
        }
        size = size_candidate(resolver_mod, raw_download, str(archive_id))
        if size is not None:
            result[f"mvtb-download:{archive_id}"] = size
    return result


def build_vortex_archive_hash_inventory(
    state: dict[str, Any], mods: dict[str, Any], downloads: dict[str, Any] | None,
    game_id: str, user_data_root: str | Path | None, logger: logging.Logger,
) -> dict[str, str]:
    """Calculate Wabbajack-compatible hashes for Vortex target downloads.

    This is called only when ``Archive file Hash`` is one of the configured
    Mod Matching fields. It indexes hashes by persistent mod key and by the
    synthetic download-only key understood by ``ModMatchingContext``.
    """
    if not user_data_root:
        logger.warning("Archive file Hash matching is enabled, but the Vortex user-data folder is unavailable.")
        return {}
    root = Path(user_data_root).expanduser()
    snapshot = VortexStateFile(
        path=root / "state.v2", root=root, kind="live",
        modified_at=datetime.now(timezone.utc), age_seconds=0.0,
    )
    download_records = downloads if isinstance(downloads, dict) else {}
    mod_records = mods if isinstance(mods, dict) else {}
    result: dict[str, str] = {}
    path_hashes: dict[str, str] = {}

    def hash_candidate(mod_record: dict[str, Any], download_record: dict[str, Any], archive_id: str) -> str | None:
        try:
            archive_path, _resolution = _resolve_vortex_download_archive(
                state, mod_record, download_record, snapshot, game_id,
            )
            if archive_path is None or not archive_path.is_file() or archive_path.is_symlink():
                return None
            marker = os.path.normcase(os.path.abspath(os.fspath(archive_path)))
            if marker not in path_hashes:
                from .wabbajack import xxhash64_file_base64
                path_hashes[marker] = xxhash64_file_base64(archive_path)
            return path_hashes[marker]
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(
                "Could not calculate Vortex target archive hash: archiveId=%s error=%s",
                archive_id, exc,
            )
            return None

    # Installed mods use only their explicitly linked archiveId/downloadId.
    for mod_key, raw_mod in mod_records.items():
        if not isinstance(raw_mod, dict):
            continue
        attrs = _obj(raw_mod.get("attributes"))
        archive_id = raw_mod.get("archiveId") or raw_mod.get("downloadId") or attrs.get("archiveId") or attrs.get("downloadId")
        if archive_id in (None, ""):
            continue
        archive_id_text = str(archive_id)
        download = download_records.get(archive_id_text)
        if not isinstance(download, dict):
            continue
        digest = hash_candidate(raw_mod, download, archive_id_text)
        if digest:
            result[str(mod_key)] = digest

    # Unlinked downloads are first-class matching targets too. The matcher
    # skips these synthetic entries whenever Vortex says they are installed.
    for archive_id, raw_download in download_records.items():
        if not isinstance(raw_download, dict):
            continue
        installed = _obj(raw_download.get("installed"))
        if str(installed.get("modId") or "").strip():
            continue
        resolver_mod = {
            "archiveId": str(archive_id),
            "attributes": _obj(raw_download.get("attributes")),
        }
        digest = hash_candidate(resolver_mod, raw_download, str(archive_id))
        if digest:
            result[f"mvtb-download:{archive_id}"] = digest

    logger.info(
        "Calculated Wabbajack-compatible hashes for Vortex Mod Matching targets: hashed_archives=%d",
        len(path_hashes),
    )
    return result


def _verify_mod_fomod_installer(state: dict[str, Any], mod: dict[str, Any],
                                download: dict[str, Any], mod_id: str,
                                game_id: str, snapshot: VortexStateFile | None,
                                *, has_fomod_marker: bool) -> dict[str, Any]:
    """Check the original archive for a case-insensitive ``fomod`` folder only."""
    del has_fomod_marker  # archive folder verification is independent of Vortex marker presence
    archive_path, resolution = _resolve_vortex_download_archive(
        state, mod, download, snapshot, game_id
    )
    if archive_path is None:
        return {
            "status": "unverified", "source": "local_archive",
            "reason": resolution.get("reason") or "archive_path_not_found",
            "pathSource": resolution.get("pathSource"),
            "archiveName": resolution.get("archiveName"),
            "downloadDirectoryConfigured": resolution.get("downloadDirectoryConfigured", False),
            "candidateLocationsTried": resolution.get("candidateLocationsTried", []),
        }

    result = _inspect_fomod_archive(archive_path)
    result.setdefault("pathSource", resolution.get("pathSource"))
    result.setdefault("archiveName", archive_path.name)
    result.setdefault("downloadDirectoryConfigured", resolution.get("downloadDirectoryConfigured", False))
    return result


def _run_fomod_archive_countercheck(
    state: dict[str, Any], game_id: str, snapshot: VortexStateFile | None,
    candidates: list[dict[str, Any]], logger: logging.Logger,
    progress_callback: Any | None = None,
    fomod_enrichment_callback: Any | None = None,
    selected_profile_id: str | None = None,
    reconstruct_automatically: bool = False,
    convert_to_mo2_plus: bool = False,
) -> dict[str, Any]:
    """Inspect the selected source archives after persisted FOMOD data was read.

    Callers choose a narrow set for Supplement/Reconstruct, or the complete
    selected profile when Verify is enabled or the source FOMOD dataset is
    wholly empty. The function itself never widens that set.
    """
    summary: dict[str, Any] = {
        "enabled": True,
        "checkedModCount": 0,
        "archiveConfigFoundCount": 0,
        "archiveConfigMissingCount": 0,
        "archiveUnverifiedCount": 0,
        "moduleConfigIdentityVerifiedCount": 0,
        "moduleConfigIdentityUnverifiedCount": 0,
        "moduleConfigIdentityAmbiguousCount": 0,
        "moduleConfigIdentityMissingCount": 0,
        "selectionAndArchiveMatchedCount": 0,
        "archiveConfigWithoutSavedSelectionsCount": 0,
        "archivesWithoutConfigAndWithoutSavedSelectionsCount": 0,
        "savedSelectionsWithoutConfigCount": 0,
        "modsWithMissingFomodConfig": [],
        "archivesWithSavedSelectionsButNoConfig": [],
        "archivesWithFomodConfig": [],
        "archivesWithoutFomodConfig": [],
        "archivesWithoutConfigAndWithoutSavedSelections": [],
        "unverifiedArchives": [],
        "matchedSelectionsAndArchives": [],
        "archivesWithConfigButNoSavedSelections": [],
        "reconstructionCandidateCount": 0,
        "reconstructionDecision": "not_required",
        "reconstructedCount": 0,
        "reconstructionUnresolvedCount": 0,
        "reconstructedMods": [],
        "mo2FomodPlusConversionCount": 0,
        "mo2FomodPlusConversionSkippedCount": 0,
        "mo2FomodPlusConversions": [],
        "wrongInstalledFilesMods": [],
    }
    reconstruction_candidates: list[dict[str, Any]] = []
    runtime_context_providers: list[Any] = []

    def runtime_context_provider(root: Any) -> Any:
        if not runtime_context_providers:
            from .fomod_runtime_context import make_vortex_runtime_context_provider
            profile_settings = _obj(_obj(state.get("settings")).get("profiles"))
            runtime_profile_id = str(selected_profile_id or profile_settings.get("activeProfileId") or "").strip() or None
            runtime_context_providers.append(make_vortex_runtime_context_provider(
                state, snapshot.root if snapshot is not None else None,
                str(game_id), logger, profile_id=runtime_profile_id,
            ))
        return runtime_context_providers[0](root)

    def staging_folder_of(item: dict[str, Any]) -> Path | None:
        if snapshot is None:
            return None
        mod_record = _obj(item.get("mod"))
        install_path = mod_record.get("installationPath") or mod_record.get("id") or item.get("modId")
        folder = resolve_vortex_mod_staging_folder(state, snapshot.root, str(game_id), str(install_path))
        return folder if folder is not None and folder.is_dir() else None

    def wrong_installed_files(item: dict[str, Any], payload: Any, archive_path: Path) -> list[dict[str, str]]:
        """Warn about a mod whose installed files contradict its saved choice."""
        from .fomod_install_check import find_wrong_fomod_files
        try:
            folder = staging_folder_of(item)
            wrong = (find_wrong_fomod_files(payload, archive_path, folder, runtime_context_provider)
                     if payload and folder is not None else [])
        except OperationCancelled:
            raise
        except Exception as exc:  # a failed check must not stop the transfer
            logger.warning("Could not compare the installed FOMOD files of %s with its choice: %s", item.get("name"), exc)
            return []
        if wrong:
            summary["wrongInstalledFilesMods"].append({"modName": item.get("name"), "files": wrong})
            logger.info(
                "Installed FOMOD files differ from the saved Vortex choice; FOMOD processing skipped for this mod. "
                "Reinstall it in Vortex: mod=%s files=%d: %s", item.get("name"), len(wrong),
                "; ".join(f"{row['path']} expected={row['expected'] or 'base files'} "
                          f"installed={row['installed'] or 'base files'}" for row in wrong),
                extra=user_note("user_note_fomod_reinstall", [item.get("name")]),
            )
        return wrong

    if progress_callback and candidates:
        try:
            progress_callback(0, len(candidates), "Starting original-archive FOMOD check", "fomod_archive_check")
        except Exception:
            logger.debug("FOMOD archive-check progress callback rejected initial update", exc_info=True)

    def archive_of(item: dict[str, Any]) -> Path | None:
        return _resolve_vortex_download_archive(
            state, _obj(item.get("mod")), _obj(item.get("download")), snapshot, str(game_id))[0]

    from .archive_read_ahead import reading_ahead
    for check_index, item in enumerate(reading_ahead(candidates, archive_of, logger), start=1):
        raw_fomod = item.get("rawFomod")
        has_marker = isinstance(raw_fomod, dict) and raw_fomod.get("type") == "fomod"
        detection = _verify_mod_fomod_installer(
            state, item["mod"], item["download"], item["modId"],
            game_id, snapshot, has_fomod_marker=has_marker,
        )
        normalized = _normalize_installer_choices(
            raw_fomod, item.get("sourcePath"), detection
        )
        archive_path = None
        module_identity: dict[str, Any] | None = None
        conversion_report: dict[str, Any] | None = None
        wrong_files: list[dict[str, str]] = []
        if detection.get("status") == "present_module_config":
            try:
                mod_record = _obj(item.get("mod"))
                archive_path, _resolution = _resolve_vortex_download_archive(
                    state, mod_record, _obj(item.get("download")), snapshot, str(game_id),
                )
                if archive_path is not None:
                    from .fomod_reconstruction import read_fomod_module_config_identity
                    module_identity = read_fomod_module_config_identity(archive_path, logger)
                    identity_state = str(module_identity.get("moduleConfigIdentityState") or "unverified")
                    if isinstance(normalized, dict):
                        normalized = deepcopy(normalized)
                        normalized.update(module_identity)
                    elif module_identity.get("moduleConfigSha256"):
                        normalized = {
                            "installerType": "fomod", "selections": [],
                            "selectionState": "unknown",
                            "selectionSource": "original_archive_identity_check",
                            **module_identity,
                        }
                    if identity_state == "verified":
                        summary["moduleConfigIdentityVerifiedCount"] += 1
                        mod_attributes = _obj(mod_record.get("attributes"))
                        preserved_plus = mod_attributes.get("mvtbFomodPlusData")
                        preserved_payload = preserved_plus.get("payload") if isinstance(preserved_plus, dict) else None
                        preserved_sha = str(preserved_plus.get("moduleConfigSha256") or "").casefold() if isinstance(preserved_plus, dict) else ""
                        actual_sha = str(module_identity.get("moduleConfigSha256") or "").casefold()
                        if (isinstance(preserved_payload, dict) and isinstance(preserved_payload.get("steps"), list)
                                and preserved_sha and actual_sha and preserved_sha == actual_sha):
                            try:
                                from .fomod_reconstruction import fomod_plus_meta_record
                                try:
                                    preserved_record = fomod_plus_meta_record(
                                        preserved_payload, mod_name=str(item.get("name") or ""), logger=logger,
                                    )
                                except TypeError:
                                    try:
                                        preserved_record = fomod_plus_meta_record(
                                            preserved_payload, mod_name=str(item.get("name") or ""),
                                        )
                                    except TypeError:
                                        preserved_record = fomod_plus_meta_record(preserved_payload)
                            except (TypeError, ValueError):
                                preserved_record = None
                            from .fomod_matching import plus_data_is_outdated
                            if isinstance(preserved_record, dict) and plus_data_is_outdated(
                                    preserved_payload, raw_fomod, archive_path):
                                logger.info(
                                    "The FOMOD choice was changed in Vortex; its current choice is used instead of the kept FOMOD Plus data: mod=%s",
                                    item.get("name"),
                                )
                                preserved_record = None
                            if isinstance(preserved_record, dict):
                                preserved_record["rawVortexChoices"] = normalized.get("rawVortexChoices") if isinstance(normalized, dict) else None
                                preserved_record["rawMO2Selection"] = deepcopy(preserved_payload)
                                preserved_record["selectionSource"] = "mmt_vortex_fomod_plus_data"
                                preserved_record["fomodPlusConversion"] = {
                                    "status": "already_present",
                                    "reason": "verified_mmt_fomod_plus_data_reused",
                                    "moduleConfigSha256": actual_sha,
                                }
                                preserved_record.update(module_identity)
                                normalized = preserved_record
                                item["record"]["fomod"] = preserved_record
                                logger.info(
                                    "Reused previously converted MMT FOMOD Plus data after exact ModuleConfig verification: mod=%s archive=%s",
                                    item.get("name"), archive_path.name if archive_path is not None else "unavailable",
                                )
                        elif isinstance(preserved_plus, dict) and preserved_sha and actual_sha and preserved_sha != actual_sha:
                            logger.warning(
                                "Ignored stale MMT FOMOD Plus data because its ModuleConfig identity differs from the current archive: mod=%s",
                                item.get("name"),
                            )
                    elif identity_state == "ambiguous":
                        summary["moduleConfigIdentityAmbiguousCount"] += 1
                    elif identity_state == "not_present":
                        summary["moduleConfigIdentityMissingCount"] += 1
                    else:
                        summary["moduleConfigIdentityUnverifiedCount"] += 1
                else:
                    summary["moduleConfigIdentityUnverifiedCount"] += 1
                has_vortex_selection = bool(item.get("hasVortexSelection")) or _vortex_fomod_has_saved_selection(raw_fomod)
                converted = None
                if reconstruct_automatically and has_vortex_selection and archive_path is not None:
                    from .fomod_conversion import convert_vortex_choices_to_mo2_fomod_plus
                    converted = convert_vortex_choices_to_mo2_fomod_plus(raw_fomod, archive_path, logger)
                    wrong_files = wrong_installed_files(item, converted[0], archive_path)
                    if wrong_files and isinstance(normalized, dict):
                        from .fomod_install_check import WRONG_FILES_REASON
                        normalized = deepcopy(normalized)
                        normalized["fomodPlusConversion"] = {"status": "skipped", "reason": WRONG_FILES_REASON}
                        summary["mo2FomodPlusConversionSkippedCount"] += int(bool(convert_to_mo2_plus))
                if (convert_to_mo2_plus and has_vortex_selection and not wrong_files
                        and archive_path is not None and isinstance(normalized, dict)):
                    existing_plus = normalized.get("rawMO2Selection")
                    existing_conversion = normalized.get("fomodPlusConversion")
                    if (isinstance(existing_plus, dict) and isinstance(existing_plus.get("steps"), list)):
                        conversion_report = {"status": "already_present", "reason": "mo2_fomod_plus_data_already_available"}
                    elif isinstance(existing_conversion, dict) and existing_conversion.get("status") == "converted":
                        conversion_report = {"status": "already_present", "reason": "vortex_fomod_data_already_converted"}
                    else:
                        try:
                            from .fomod_conversion import convert_vortex_choices_to_mo2_fomod_plus
                            payload, conversion_report = converted or convert_vortex_choices_to_mo2_fomod_plus(
                                raw_fomod, archive_path, logger,
                            )
                            normalized = deepcopy(normalized)
                            normalized["fomodPlusConversion"] = deepcopy(conversion_report)
                            if payload is not None:
                                normalized["rawMO2Selection"] = payload
                                normalized["selectionSource"] = "vortex_fomod_plus_conversion"
                                item["record"]["fomod"] = normalized
                                summary["mo2FomodPlusConversionCount"] += 1
                            else:
                                item["record"]["fomod"] = normalized
                                summary["mo2FomodPlusConversionSkippedCount"] += 1
                        except (OSError, RuntimeError, ValueError, TypeError) as conversion_exc:
                            conversion_report = {"status": "skipped", "reason": str(conversion_exc) or type(conversion_exc).__name__}
                            summary["mo2FomodPlusConversionSkippedCount"] += 1
                    summary["mo2FomodPlusConversions"].append({
                        "modName": item.get("name"),
                        "archiveName": archive_path.name if archive_path is not None else item.get("archiveName"),
                        **conversion_report,
                    })
                    logger.info(
                        "Vortex -> MO2 FOMOD Plus conversion: mod=%s archive=%s status=%s reason=%s",
                        item.get("name"), archive_path.name if archive_path is not None else "unavailable",
                        conversion_report.get("status"), conversion_report.get("reason"),
                    )
            except OperationCancelled:
                raise
            except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
                summary["moduleConfigIdentityUnverifiedCount"] += 1
                logger.warning("Could not verify Vortex ModuleConfig.xml identity for %s: %s", item.get("name"), exc)
        needs_reconstruction = (
            not isinstance(normalized, dict)
            or normalized.get("selectionState") not in {"known", "complete"}
            or (
                bool(convert_to_mo2_plus) and bool(reconstruct_automatically)
                and isinstance(normalized.get("fomodPlusConversion"), dict)
                and normalized["fomodPlusConversion"].get("status") == "skipped"
            )
        )
        if (detection.get("status") == "present_module_config"
                and needs_reconstruction and not wrong_files
                and snapshot is not None and archive_path is not None):
            try:
                staging_folder = staging_folder_of(item)
                if staging_folder is not None:
                    reconstruction_candidates.append({
                        "item": item,
                        "archivePath": archive_path,
                        "stagingFolder": staging_folder,
                        "selectionState": (normalized or {}).get("selectionState", "missing")
                            if isinstance(normalized, dict) else "missing",
                        "moduleConfigIdentity": ({
                            key: value for key, value in normalized.items()
                            if str(key).startswith("moduleConfig")
                        } if isinstance(normalized, dict) else {}),
                    })
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning(
                    "Could not resolve Vortex staging folder for FOMOD candidate %s: %s",
                    item.get("name"), exc,
                )
        item["record"]["fomod"] = normalized
        selection_state = (
            normalized.get("selectionState")
            if isinstance(normalized, dict) else "unknown"
        )
        has_saved_selections = selection_state in {"known", "complete"}
        entry = {
            "modName": item["name"],
            "archiveName": detection.get("archiveName") or item.get("archiveName"),
            "archivePathSource": detection.get("pathSource"),
            "moduleConfigPath": detection.get("moduleConfigPath"),
            "moduleConfigSha256": (normalized.get("moduleConfigSha256") if isinstance(normalized, dict) else None),
            "moduleConfigIdentityState": (normalized.get("moduleConfigIdentityState") if isinstance(normalized, dict) else "unverified"),
            "fomodFolderPath": detection.get("fomodFolderPath"),
            "reader": detection.get("reader"),
            "selectionState": selection_state,
            "hasFomodMarker": has_marker,
            "hasSavedSelections": has_saved_selections,
        }
        summary["checkedModCount"] += 1
        if progress_callback:
            try:
                progress_callback(
                    check_index, len(candidates),
                    f"Checked original archive for FOMOD config: {item['name']}",
                    "fomod_archive_check",
                )
            except Exception:
                logger.debug("FOMOD archive-check progress callback failed for %s", item["modId"], exc_info=True)

        if detection.get("status") == "present_module_config":
            summary["archiveConfigFoundCount"] += 1
            summary["archivesWithFomodConfig"].append(entry)
            if has_saved_selections:
                summary["selectionAndArchiveMatchedCount"] += 1
                summary["matchedSelectionsAndArchives"].append(entry)
                logger.info(
                    "FOMOD archive check: config found and saved selections present: mod=%s archive=%s module_config=%s",
                    item["name"], entry["archiveName"] or "unknown",
                    entry["moduleConfigPath"] or "unknown",
                )
            else:
                summary["archiveConfigWithoutSavedSelectionsCount"] += 1
                summary["archivesWithConfigButNoSavedSelections"].append(entry)
                logger.warning(
                    "FOMOD archive check warning: original archive contains fomod/ModuleConfig.xml, but Launcher A has no usable saved installer selections: mod=%s archive=%s module_config=%s selection_state=%s marker=%s",
                    item["name"], entry["archiveName"] or "unknown",
                    entry["moduleConfigPath"] or "unknown", selection_state, has_marker,
                )
        elif detection.get("status") == "absent":
            summary["archiveConfigMissingCount"] += 1
            summary["archivesWithoutFomodConfig"].append(entry)
            if has_saved_selections:
                # The archive/selection disagreement is informational: saved
                # choices can legitimately outlive or differ from the current
                # download archive. Do not classify it as a transfer warning.
                summary["savedSelectionsWithoutConfigCount"] += 1
                summary["archivesWithSavedSelectionsButNoConfig"].append(entry)
                logger.info(
                    "FOMOD archive check informational: Launcher A has usable saved installer selections, but the original archive has no fomod/ModuleConfig.xml: mod=%s archive=%s selection_state=%s marker=%s",
                    item["name"], entry["archiveName"] or "unknown",
                    selection_state, has_marker,
                )
            else:
                summary["archivesWithoutConfigAndWithoutSavedSelectionsCount"] += 1
                summary["archivesWithoutConfigAndWithoutSavedSelections"].append(entry)
                logger.info(
                    "FOMOD archive check: no ModuleConfig.xml in original archive and Launcher A has no usable saved installer selections: mod=%s archive=%s selection_state=%s marker=%s",
                    item["name"], entry["archiveName"] or "unknown",
                    selection_state, has_marker,
                )
        else:
            summary["archiveUnverifiedCount"] += 1
            entry["verificationReason"] = detection.get("reason") or "archive_not_verified"
            summary["unverifiedArchives"].append(entry)
            if has_saved_selections:
                logger.warning(
                    "FOMOD archive check could not verify a mod with usable saved installer selections: mod=%s archive=%s reason=%s",
                    item["name"], entry["archiveName"] or "unknown",
                    entry["verificationReason"],
                )
            else:
                logger.info(
                    "FOMOD archive check could not inspect archive without usable saved installer selections: mod=%s archive=%s reason=%s marker=%s",
                    item["name"], entry["archiveName"] or "unknown",
                    entry["verificationReason"], has_marker,
                )

    summary["reconstructionCandidateCount"] = len(reconstruction_candidates)
    if reconstruction_candidates:
        # The checkbox is the only authorization. Verify may discover more
        # candidates, but it never silently enables reconstruction.
        decision = "yes" if reconstruct_automatically else "no"
        if reconstruct_automatically:
            logger.info(
                "FOMOD reconstruction was automatically authorized by the 'Reconstruct defective or missing FOMOD data' option: candidates=%d",
                len(reconstruction_candidates),
            )
        else:
            logger.info(
                "Vortex FOMOD reconstruction candidates collected, but reconstruction is disabled; the source records remain unchanged"
            )
        summary["reconstructionDecision"] = decision
        if decision == "yes":
            for candidate in reconstruction_candidates:
                item = candidate["item"]
                try:
                    from .fomod_reconstruction import reconstruct_fomod_from_installed_files
                    reconstructed = reconstruct_fomod_from_installed_files(
                        candidate["stagingFolder"], candidate["archivePath"], logger,
                        runtime_context_provider=runtime_context_provider,
                    )
                    if reconstructed.get("selectionState") == "known":
                        reconstructed = deepcopy(reconstructed)
                        identity = candidate.get("moduleConfigIdentity")
                        if isinstance(identity, dict):
                            reconstructed.update(identity)
                        reconstructed["selectionSource"] = "reconstructed_from_installed_files"
                        candidate_archive = candidate["archivePath"]
                        candidate_identity = candidate.get("moduleConfigIdentity")
                        reconstructed["reconstructionEvidence"] = {
                            "archiveFileName": candidate_archive.name,
                            "archiveSizeBytes": candidate_archive.stat().st_size,
                            "moduleConfigSha256": (candidate_identity or {}).get("moduleConfigSha256")
                                if isinstance(candidate_identity, dict) else None,
                        }
                        if convert_to_mo2_plus and (
                            bool(item.get("hasVortexSelection"))
                            or _vortex_fomod_has_saved_selection(item.get("rawFomod"))
                        ):
                            try:
                                from .companion import _native_fomod_plus_payload
                                reconstructed_for_plus = deepcopy(reconstructed)
                                reconstructed_for_plus["selectionSource"] = "reconstructed_fomod_plus"
                                native_plus_payload = _native_fomod_plus_payload(reconstructed_for_plus)
                                if isinstance(native_plus_payload, dict):
                                    reconstructed["rawMO2Selection"] = native_plus_payload
                                    reconstructed["selectionSource"] = "reconstructed_fomod_plus"
                                    reconstructed["fomodPlusConversion"] = {
                                        "status": "converted",
                                        "format": "mo2-fomod-plus",
                                        "source": "reconstructed_installed_files_plus_ModuleConfig.xml",
                                        "moduleConfigSha256": (identity or {}).get("moduleConfigSha256"),
                                    }
                                    summary["mo2FomodPlusConversionCount"] += 1
                                else:
                                    reconstructed["fomodPlusConversion"] = {
                                        "status": "skipped",
                                        "reason": "reconstructed_fomod_plus_payload_unavailable",
                                    }
                                    summary["mo2FomodPlusConversionSkippedCount"] += 1
                            except (OSError, RuntimeError, ValueError, TypeError) as conversion_exc:
                                summary["mo2FomodPlusConversionSkippedCount"] += 1
                                logger.warning(
                                    "Could not convert reconstructed FOMOD selection to MO2 FOMOD Plus: mod=%s error=%s",
                                    item.get("name"), conversion_exc,
                                )
                        item["record"]["fomod"] = reconstructed
                        summary["reconstructedCount"] += 1
                        detail = {
                            "modName": item.get("name"),
                            "archiveName": candidate["archivePath"].name,
                            "selectionState": "known",
                        }
                        summary["reconstructedMods"].append(detail)
                        logger.info(
                            "Vortex FOMOD selection reconstructed after complete archive scan and user approval: mod=%s archive=%s groups=%d",
                            item.get("name"), candidate["archivePath"].name,
                            len(reconstructed.get("selections") or []),
                        )
                    else:
                        summary["reconstructionUnresolvedCount"] += 1
                        reconstruction_details = (
                            reconstructed.get("reconstruction")
                            if isinstance(reconstructed.get("reconstruction"), dict) else {}
                        )
                        unresolved_groups = reconstruction_details.get("unresolvedGroups")
                        unresolved_summary = (
                            "; ".join(str(value) for value in unresolved_groups[:5])
                            if isinstance(unresolved_groups, list) else ""
                        )
                        logger.warning(
                            "Vortex FOMOD reconstruction remained %s after user approval: mod=%s archive=%s reason=%s method=%s unresolved_groups=%s",
                            reconstructed.get("selectionState"), item.get("name"), candidate["archivePath"].name,
                            reconstructed.get("reason") or "not_fully_resolved",
                            reconstruction_details.get("method") or "unknown",
                            unresolved_summary or "none_reported",
                        )
                except OperationCancelled:
                    raise
                except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
                    summary["reconstructionUnresolvedCount"] += 1
                    logger.warning(
                        "Could not reconstruct Vortex FOMOD selection after user approval: mod=%s archive=%s error=%s",
                        item.get("name"), candidate["archivePath"].name, exc,
                    )
        else:
            logger.info(
                "Vortex FOMOD enrichment was not authorized; decision=%s candidates=%d; no selection was reconstructed or written",
                decision, len(reconstruction_candidates),
            )

    logger.info(
        "FOMOD archive comparison summary: checked=%d config_found=%d config_missing=%d missing_without_saved_selections=%d unverified=%d selections_and_config_matched=%d config_without_saved_selections=%d mods_with_missing_config_warnings=%d saved_selections_without_config_informational=%d",
        summary["checkedModCount"], summary["archiveConfigFoundCount"],
        summary["archiveConfigMissingCount"],
        summary["archivesWithoutConfigAndWithoutSavedSelectionsCount"],
        summary["archiveUnverifiedCount"], summary["selectionAndArchiveMatchedCount"],
        summary["archiveConfigWithoutSavedSelectionsCount"],
        len(summary["modsWithMissingFomodConfig"]),
        summary["savedSelectionsWithoutConfigCount"],
    )
    logger.info(
        "FOMOD archive comparison detail: found=%s missing=%s missing_without_saved_selections=%s saved_selections_without_config=%s unverified=%s",
        ", ".join(
            f"{entry['modName']} => {entry.get('moduleConfigPath') or entry.get('archiveName') or 'found'}"
            for entry in summary["archivesWithFomodConfig"]
        ) or "none",
        ", ".join(
            f"{entry['modName']} => {entry.get('archiveName') or 'unknown'}"
            for entry in summary["archivesWithoutFomodConfig"]
        ) or "none",
        ", ".join(
            f"{entry['modName']} => {entry.get('archiveName') or 'unknown'}"
            for entry in summary["archivesWithoutConfigAndWithoutSavedSelections"]
        ) or "none",
        ", ".join(
            f"{entry['modName']} => {entry.get('archiveName') or 'unknown'}"
            for entry in summary["archivesWithSavedSelectionsButNoConfig"]
        ) or "none",
        ", ".join(
            f"{entry['modName']} => {entry.get('verificationReason') or 'unverified'}"
            for entry in summary["unverifiedArchives"]
        ) or "none",
    )
    return summary


def _vortex_fomod_has_saved_selection(raw: Any) -> bool:
    """Return True when Vortex persisted at least one FOMOD group record.

    An empty ``choices`` list is still a real saved group selection. A bare
    ``{type: fomod}`` marker without an options/group structure is not a saved
    selection and must not be sent through the Vortex-to-MO2 converter.
    """
    if not isinstance(raw, dict) or raw.get("type") != "fomod":
        return False
    options = raw.get("options")
    if not isinstance(options, list):
        return False
    for step in options:
        if not isinstance(step, dict):
            continue
        groups = step.get("groups")
        if not isinstance(groups, list):
            continue
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("choices"), list):
                # Each valid group is retained even when its choices list is empty.
                return True
    return False


def _vortex_has_saved_fomod_record(mod: Any, raw: Any) -> bool:
    """Detect any per-mod FOMOD record that can anchor a targeted check."""
    if isinstance(raw, dict) and raw.get("type") == "fomod":
        return True
    mod_obj = _obj(mod)
    attrs = _obj(mod_obj.get("attributes"))
    plus_record = attrs.get("mvtbFomodPlusData")
    return isinstance(plus_record, dict) and isinstance(plus_record.get("payload"), dict)


def _normalize_installer_choices(raw: Any, source_path: str | None,
                                 detection: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Normalize Vortex installerChoices and distinguish absent FOMODs from missing choices."""
    marker = isinstance(raw, dict) and raw.get("type") == "fomod"
    if not marker and not detection:
        return None
    detection = detection or {"status": "unverified", "source": "none"}

    options = raw.get("options") if marker else None
    selections: list[dict[str, Any]] = []
    recognized_groups = 0
    invalid_groups = 0
    if isinstance(options, list):
        for step_index, step in enumerate(options):
            if not isinstance(step, dict):
                invalid_groups += 1
                continue
            step_name = str(step.get("name") or f"Step {step_index + 1}")
            groups = step.get("groups")
            if not isinstance(groups, list):
                invalid_groups += 1
                continue
            for group_index, group in enumerate(groups):
                if not isinstance(group, dict):
                    invalid_groups += 1
                    continue
                group_name = str(group.get("name") or f"Group {group_index + 1}")
                choices = group.get("choices")
                if not isinstance(choices, list):
                    invalid_groups += 1
                    continue
                # Vortex's persisted IChoices payload intentionally omits the
                # FOMOD group type. An empty choices array is still a saved
                # group decision; ModuleConfig.xml supplies the cardinality
                # needed to validate it later. Never discard it here.
                selected_names: list[str] = []
                choice_indices: list[Any] = []
                deselected_names: list[str] = []
                explicit_deselected = False
                for choice in choices:
                    if isinstance(choice, str) and choice.strip():
                        selected_names.append(choice.strip())
                    elif isinstance(choice, dict):
                        name = choice.get("name")
                        state_value = choice.get("selected")
                        if isinstance(name, str) and name.strip():
                            if state_value is False:
                                deselected_names.append(name.strip())
                                explicit_deselected = True
                            else:
                                selected_names.append(name.strip())
                        if choice.get("idx") is not None:
                            choice_indices.append(choice.get("idx"))
                raw_deselected = group.get("deselectedPlugins", group.get("deselected"))
                if isinstance(raw_deselected, list):
                    explicit_deselected = True
                    for entry in raw_deselected:
                        name = entry.get("name") if isinstance(entry, dict) else entry
                        if isinstance(name, str) and name.strip() and name.strip() not in deselected_names:
                            deselected_names.append(name.strip())
                # Preserve empty groups too: an empty selection can be an
                # intentional SelectAtMostOne/SelectAny choice and must not be
                # confused with missing metadata by the comparison engine.
                selection_entry = {
                    "stepName": step_name,
                    "groupName": group_name,
                    "groupType": group.get("type"),
                    "selectedPlugins": selected_names,
                    "visibility": None,
                    "extensions": {"vortex": {"choiceIndices": choice_indices}},
                }
                if explicit_deselected:
                    selection_entry["deselectedPlugins"] = deselected_names
                selections.append(selection_entry)
                recognized_groups += 1

    # A readable original archive without a ModuleConfig.xml under a ``fomod``
    # folder proves that no configurable FOMOD installer is present. A folder
    # marker, Info.xml, or another file alone is not sufficient.
    if recognized_groups == 0 and detection.get("status") == "absent" and not marker:
        return {
            "installerType": "none", "selections": [], "selectionState": "not_applicable",
            "reason": "No ModuleConfig.xml exists inside a case-insensitive fomod folder in the verified original archive.",
            "detection": detection,
            "rawVortexChoices": None,
        }

    if marker and isinstance(options, list) and recognized_groups > 0 and invalid_groups == 0:
        # The complete serialized Vortex selection structure is available,
        # including groups for which the user deliberately selected nothing.
        # Group cardinality is validated later against the exact ModuleConfig.xml.
        state = "known"
        reason = None
    elif recognized_groups > 0 and invalid_groups == 0:
        state = "known"
        reason = None
    elif marker and detection.get("status") == "not_checked":
        state = "partial"
        reason = "Vortex recorded a FOMOD marker without usable persisted installer choices; the optional archive comparison was not requested."
    elif marker and detection.get("status") == "absent":
        state = "partial"
        reason = "Vortex recorded a FOMOD marker, but the verified original archive has no ModuleConfig.xml inside a fomod folder."
    elif detection.get("status") == "present_module_config":
        state = "partial"
        reason = "ModuleConfig.xml exists inside a case-insensitive fomod folder in the original archive, but Vortex has no usable persisted installer choices."
    elif marker:
        state = "partial"
        reason = "Vortex recorded a FOMOD marker without usable options, and the mod payload could not be verified."
    else:
        # No Vortex marker and no readable installed/archive source: this is not
        # evidence of a FOMOD failure, so leave the FOMOD state unknown.
        return None

    result = {
        "installerType": "fomod", "selections": selections,
        "selectionState": state, "rawReference": source_path,
        "rawVortexChoices": raw if marker else None,
        "detection": detection,
    }
    if reason:
        result["reason"] = reason
    return result


_VORTEX_DEPENDENCY_FIELD_TYPES: dict[str, str] = {
    "dependencies": "required",
    "requirements": "required",
    "moddependencies": "required",
    "modrequirements": "required",
    "requiredmods": "required",
    "required": "required",
    "recommendedmods": "recommended",
    "recommended": "recommended",
    "suggestedmods": "recommended",
    "suggesteddependencies": "recommended",
    "optionalmods": "optional",
    "optionaldependencies": "optional",
    "optional": "optional",
    "filedependencies": "required",
    "filerequirements": "required",
    "filedependencyrequirements": "required",
    "nexusfilerequirements": "required",
    "versiondependencies": "required",
    "dlcdependencies": "required",
    "dependencydefinitions": "required",
    "dlcdependencydefinitions": "required",
    "incompatiblemods": "incompatible",
    "conflictingmods": "incompatible",
    "incompatible": "incompatible",
    "conflicts": "incompatible",
}
_VORTEX_DEPENDENCY_NESTED_CONTAINERS = {
    "attributes", "modinfo", "meta", "details", "source", "nexus",
    "download", "dependencyinfo", "dependencymetadata", "dependencygroups",
    "metadata", "mod", "files", "data", "filedependencies", "filerequirements",
}
_VORTEX_DEPENDENCY_METADATA_MAX_BYTES = 512 * 1024


def _vortex_dependency_field_records(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find known Vortex dependency arrays in stable metadata containers.

    This is deliberately not an unrestricted recursive search: it follows only
    known metadata containers, bounds traversal, and preserves the original
    field value plus its source path. Unknown fields are not reinterpreted.
    The Bridge's private sidecar is rehydrated so a Vortex -> MO2 -> Vortex
    round-trip does not discard source-only dependency structures.
    """
    records: list[dict[str, Any]] = []
    record_value_keys: set[str] = set()
    visited: set[int] = set()
    node_count = 0
    for root_index, root in enumerate(objects):
        if not isinstance(root, dict):
            continue
        stack: list[tuple[dict[str, Any], str, int]] = [(root, f"object[{root_index}]", 0)]
        while stack and node_count < 5000 and len(records) < 512:
            current, path, depth = stack.pop()
            node_count += 1
            marker = id(current)
            if marker in visited:
                continue
            visited.add(marker)

            # Rehydrate dependency definitions captured on an earlier bridge round-trip.
            sidecar = current.get("mvtbVortexDependencyMetadata")
            if isinstance(sidecar, dict) and isinstance(sidecar.get("fields"), list):
                for item in sidecar["fields"][:512]:
                    if not isinstance(item, dict):
                        continue
                    field = str(item.get("field") or "").strip()
                    if field.casefold() not in _VORTEX_DEPENDENCY_FIELD_TYPES or "value" not in item:
                        continue
                    safe = sanitize_collection_value(item.get("value"), key=field)
                    if safe is None:
                        continue
                    value_key = json.dumps(
                        {"field": field.casefold(), "value": safe},
                        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                    )
                    if value_key not in record_value_keys:
                        record_value_keys.add(value_key)
                        records.append({
                            "field": field,
                            "type": str(item.get("type") or _VORTEX_DEPENDENCY_FIELD_TYPES[field.casefold()]),
                            "sourceFieldPath": "preserved:" + str(item.get("sourceFieldPath") or item.get("sourcePath") or "vortexDependencyMetadata"),
                            "value": safe,
                        })
                    if len(records) >= 512:
                        break

            # Iterate in source insertion order, while keeping traversal deterministic.
            children: list[tuple[dict[str, Any], str, int]] = []
            for key, child in current.items():
                if not isinstance(key, str):
                    continue
                normalized = key.casefold()
                if normalized in _VORTEX_DEPENDENCY_FIELD_TYPES and isinstance(child, (list, dict, str, int)):
                    safe = sanitize_collection_value(child, key=key)
                    if safe is not None:
                        record = {
                            "field": key,
                            "type": _VORTEX_DEPENDENCY_FIELD_TYPES[normalized],
                            "sourceFieldPath": f"{path}.{key}",
                            "value": safe,
                        }
                        # Avoid duplicate sidecar/raw records if the same value is already present.
                        value_key = json.dumps(
                            {"field": key.casefold(), "value": safe},
                            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                        )
                        if value_key not in record_value_keys:
                            record_value_keys.add(value_key)
                            records.append(record)
                if normalized in _VORTEX_DEPENDENCY_NESTED_CONTAINERS and isinstance(child, dict) and depth < 8:
                    children.append((child, f"{path}.{key}", depth + 1))
                elif normalized in _VORTEX_DEPENDENCY_NESTED_CONTAINERS and isinstance(child, list) and depth < 8:
                    for index, entry in enumerate(child[:64]):
                        if isinstance(entry, dict):
                            children.append((entry, f"{path}.{key}[{index}]", depth + 1))
            # Stack is LIFO; reverse insertion keeps traversal in source order.
            stack.extend(reversed(children))
    return records


def _vortex_dependency_metadata(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Build a portable loss-minimizing sidecar for raw Vortex dependency fields."""
    if not records:
        return None
    result: dict[str, Any] = {
        "schemaVersion": 1,
        "source": "Vortex state metadata",
        "fields": records[:512],
        "semantics": {
            "rawValuesPreserved": True,
            "grouping": "source_defined; do not flatten AND/OR alternatives",
        },
    }
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) <= _VORTEX_DEPENDENCY_METADATA_MAX_BYTES:
        return result
    # Keep complete individual records until the strict per-mod sidecar budget is reached.
    bounded: list[dict[str, Any]] = []
    used = 128
    for record in records:
        entry = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        size = len(entry.encode("utf-8")) + 1
        if used + size > _VORTEX_DEPENDENCY_METADATA_MAX_BYTES:
            break
        bounded.append(record)
        used += size
    result["fields"] = bounded
    result["truncated"] = len(bounded) < len(records)
    return result


def _dependencies(objects: list[dict[str, Any]]) -> tuple[bool, str | None, list[dict[str, Any]]]:
    """Normalize known Vortex dependency fields while raw values remain in a sidecar."""
    field_records = _vortex_dependency_field_records(objects)
    found_fields: list[str] = []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field_record in field_records:
        field = str(field_record.get("field") or "")
        fallback_type = str(field_record.get("type") or "required")
        value = field_record.get("value")
        found_fields.append(field)
        if isinstance(value, list):
            values = value
        elif isinstance(value, dict):
            nested = next((value[key] for key in ("items", "entries", "mods", "values", "dependencies", "requirements")
                           if isinstance(value.get(key), list)), None)
            if isinstance(nested, list):
                values = nested
            elif any(
                isinstance(value.get(key), list)
                for key in ("definitions", "groups", "dependencyGroups", "alternatives", "anyOf", "oneOf", "allOf")
            ):
                # This is a grouped definition (often AND-of-OR file
                # requirements), not one dependency target. The complete raw
                # structure remains in vortexDependencyMetadata; never emit a
                # phantom target or flatten alternatives into hard requires.
                continue
            else:
                values = [value]
        elif isinstance(value, (str, int)):
            values = [value]
        else:
            continue
        for dep in values:
            if isinstance(dep, (str, int)):
                if str(dep).strip():
                    item = {"name": str(dep), "type": fallback_type}
                else:
                    continue
            elif isinstance(dep, dict):
                item: dict[str, Any] = {}
                for target, candidates in {
                    "name": ("name", "modName", "title", "customFileName"),
                    "modRef": ("modRef",),
                    "vortexModKey": ("vortexModKey",),
                    "modId": ("modId", "nexusModId"),
                    "id": ("id",),
                    "fileId": ("fileId", "nexusFileId"),
                    "type": ("type", "dependencyType", "kind"),
                    "versionRange": ("versionRange", "minVersion", "version"),
                }.items():
                    found, _ = _pick([dep], candidates)
                    if found is not None:
                        item[target] = found
                # _pick intentionally handles scalar identity fields only.
                # Conditions and notes can be dictionaries or arrays and must
                # be preserved verbatim so they cannot be silently discarded.
                for target, candidates in {
                    "condition": ("condition", "conditions", "when"),
                    "notes": ("notes", "description", "reason"),
                }.items():
                    for key in candidates:
                        if key in dep and dep[key] is not None:
                            item[target] = sanitize_collection_value(dep[key], key=target)
                            break

                def _flag(value: Any) -> bool | None:
                    if isinstance(value, bool):
                        return value
                    if isinstance(value, (int, float)) and value in (0, 1):
                        return bool(value)
                    if isinstance(value, str):
                        normalized = value.strip().casefold()
                        if normalized in {"true", "yes", "1", "on"}:
                            return True
                        if normalized in {"false", "no", "0", "off"}:
                            return False
                    return None

                explicit_kind = item.get("type")
                optional_flag = next((_flag(dep.get(key)) for key in ("optional", "isOptional")
                                      if _flag(dep.get(key)) is not None), None)
                required_flag = next((_flag(dep.get(key)) for key in ("required", "isRequired")
                                      if _flag(dep.get(key)) is not None), None)
                recommended_flag = next((_flag(dep.get(key)) for key in ("recommended", "isRecommended")
                                         if _flag(dep.get(key)) is not None), None)
                incompatible_flag = next((_flag(dep.get(key)) for key in ("incompatible", "conflicts")
                                          if _flag(dep.get(key)) is not None), None)
                flag_kinds = []
                if optional_flag is True or required_flag is False:
                    flag_kinds.append("optional")
                if recommended_flag is True:
                    flag_kinds.append("recommended")
                if incompatible_flag is True:
                    flag_kinds.append("incompatible")
                if explicit_kind is None:
                    item["type"] = flag_kinds[0] if len(flag_kinds) == 1 else (
                        "ambiguous" if len(flag_kinds) > 1 else fallback_type
                    )
                elif flag_kinds and any(kind != str(explicit_kind).strip().casefold() for kind in flag_kinds):
                    # Contradictory schema signals must not be interpreted as
                    # a hard requirement by the native rules resolver.
                    item["type"] = "ambiguous"
                if not item:
                    continue
                item.setdefault("type", fallback_type)
            else:
                continue
            # Retain field provenance so the native requires resolver can
            # distinguish simple mod requirements from grouped file/version
            # definitions that must never be flattened into hard rules.
            item["sourceField"] = field
            item["sourceFieldPath"] = str(field_record.get("sourceFieldPath") or "")
            dedupe_key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            if dedupe_key not in seen:
                seen.add(dedupe_key)
                result.append(item)
    if found_fields:
        return True, ",".join(dict.fromkeys(found_fields)), result
    return False, None, []


def _vortex_rule_dependencies(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expose Vortex requires/incompatible rules separately from ordering rules."""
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
            "rawRule": raw,
        })
    return result


def _profile_mod_status(profile: dict[str, Any], mod_id: str,
                        raw_mod: Any = None) -> tuple[str, Any]:
    """Classify one mod using the selected profile, preserving Uninstalled separately.

    Global installation metadata is consulted only for an explicit Uninstalled
    marker. It is never used to infer that a mod is enabled in the selected profile.
    """
    def parse(value: Any) -> str | None:
        if isinstance(value, bool):
            return "enabled" if value else "disabled"
        if isinstance(value, str):
            lowered = value.strip().casefold().replace("_", " ").replace("-", " ")
            if lowered in {"enabled", "active", "installed"}:
                return "enabled"
            if lowered in {"disabled", "inactive"}:
                return "disabled"
            if lowered in {"uninstalled", "not installed", "missing", "not present"}:
                return "uninstalled"
        if isinstance(value, dict):
            # An explicit Uninstalled state is more specific than a stale enabled flag.
            state = value.get("state")
            parsed_state = parse(state) if isinstance(state, str) else None
            if parsed_state == "uninstalled":
                return parsed_state
            enabled = value.get("enabled")
            if isinstance(enabled, bool):
                return "enabled" if enabled else "disabled"
            if parsed_state:
                return parsed_state
            for key in ("status", "installationState", "installState"):
                parsed = parse(value.get(key))
                if parsed == "uninstalled":
                    return parsed
        return None

    mod = _obj(raw_mod)
    attrs = _obj(mod.get("attributes"))
    raw_profile_state: Any = None
    found_profile_entry = False

    # An explicit missing-install marker wins over a stale profile enabled flag.
    for container in (mod, attrs):
        for key in ("installationState", "installState", "state", "status"):
            if parse(container.get(key)) == "uninstalled":
                return "uninstalled", container.get(key)

    for key in ("modState", "mods", "modSettings"):
        values = profile.get(key)
        if isinstance(values, dict) and mod_id in values:
            candidate = values[mod_id]
            if not found_profile_entry:
                raw_profile_state = candidate
            found_profile_entry = True
            status = parse(candidate)
            if status:
                return status, candidate

    return "unknown", raw_profile_state


def _is_collection_mod(*raw_records: Any, mod_key: str | None = None) -> bool:
    """Return True only for explicit Vortex collection-type records.

    Some Vortex snapshots persist the collection type on the mod record, while
    others expose it only through the linked download's modInfo object.
    """
    if isinstance(mod_key, str) and mod_key.casefold().startswith("vortex_collection_"):
        return True
    for raw in raw_records:
        mod = _obj(raw)
        containers = [mod, _obj(mod.get("attributes")), _obj(mod.get("modInfo"))]
        for container in containers:
            for key in ("modTypeId", "modTypeName", "modType", "type", "typeName", "modTypeLabel"):
                value = container.get(key)
                if isinstance(value, str) and value.strip().casefold() in {
                    "collection", "vortex collection", "vortexcollection", "collectionmod"
                }:
                    return True
    return False


def _ordered_plugins(profile: dict[str, Any]) -> list[str]:
    for key in ("pluginOrder", "loadOrder", "loadorder", "plugins"):
        value = profile.get(key)
        if isinstance(value, list):
            result = []
            for item in value:
                if isinstance(item, str):
                    result.append(item)
                elif isinstance(item, dict):
                    name = item.get("name") or item.get("fileName") or item.get("id")
                    if name is not None:
                        result.append(str(name))
            if result:
                return result
        if isinstance(value, dict):
            try:
                ordered = sorted(value.items(), key=lambda pair: pair[1].get("order", pair[1])
                                 if isinstance(pair[1], dict) else pair[1])
                return [str(name) for name, _ in ordered]
            except (TypeError, ValueError):
                pass
    return []


def _category_record_id(record: dict[str, Any], fallback: Any = None) -> str | None:
    """Return a stable category id from the Vortex category record shape."""
    for key in ("id", "categoryId", "category_id", "key"):
        value = record.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()
    if fallback not in (None, ""):
        return str(fallback).strip()
    return None


def _category_parent_id(record: dict[str, Any], inherited_parent: Any = None) -> str | None:
    for key in ("parentCategory", "parentCategoryId", "parent_category", "parentId"):
        value = record.get(key)
        if isinstance(value, dict):
            value = _category_record_id(value)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()
    if inherited_parent not in (None, ""):
        return str(inherited_parent).strip()
    return None


def _normalize_vortex_category_catalog(raw_catalog: Any) -> dict[str, Any]:
    """Normalize known Vortex category catalogue layouts to ``id -> record``.

    Vortex has used both an ID-keyed object and wrapped/list-shaped category
    payloads in state exports. Only records that carry a display name/label are
    promoted; arbitrary nested settings are never mistaken for categories.
    """
    normalized: dict[str, Any] = {}
    wrapper_keys = {
        "categories", "categorylist", "categorycatalog", "categorydefinitions",
        "items", "entries", "results", "data", "byid", "children", "subcategories",
    }

    def visit(value: Any, key_hint: Any = None, parent_hint: Any = None, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(value, list):
            for item in value:
                visit(item, None, parent_hint, depth + 1)
            return
        if not isinstance(value, dict):
            # Some older lightweight catalogues are directly id -> name maps.
            if isinstance(value, str) and key_hint not in (None, "") and value.strip():
                normalized.setdefault(str(key_hint), {"name": value.strip(), "order": 0,
                                                       "parentCategory": parent_hint})
            return

        raw_name = value.get("name") or value.get("label") or value.get("displayName") or value.get("title")
        category_id = _category_record_id(value, key_hint)
        has_category_shape = isinstance(raw_name, str) and bool(raw_name.strip()) and (
            any(key in value for key in ("id", "categoryId", "category_id", "parentCategory",
                                         "parentCategoryId", "parent_category", "parentId", "order"))
            or key_hint not in (None, "")
        )
        current_parent = _category_parent_id(value, parent_hint)
        if has_category_shape and category_id:
            record = {
                "name": raw_name.strip(),
                "order": value.get("order", value.get("sortOrder", 0)),
                "parentCategory": current_parent,
            }
            # Preserve an explicitly supplied parent/path description only as
            # supplemental data; the canonical path is rebuilt from IDs.
            if category_id not in normalized:
                normalized[category_id] = record
            elif normalized[category_id] != record:
                # First occurrence wins deterministically; the caller records
                # the source catalogue key for diagnostics.
                pass
            parent_for_children = category_id
        else:
            parent_for_children = parent_hint

        for key, child in value.items():
            key_folded = str(key).casefold()
            if key_folded in wrapper_keys:
                visit(child, None, parent_for_children, depth + 1)
            elif isinstance(child, (dict, list)):
                # Also support ID-keyed dictionaries whose records are nested
                # under a harmless wrapper property not known to older exports.
                visit(child, key if isinstance(child, dict) else None,
                      parent_for_children if key_folded in {"children", "subcategories"} else parent_hint,
                      depth + 1)
            elif isinstance(child, str) and str(key).isdigit():
                visit(child, key, parent_hint, depth + 1)

    visit(raw_catalog)
    return normalized


def _vortex_category_catalog_for_game(
    persistent: dict[str, Any],
    game_id: str,
    nexus_game_domain: str | None,
    logger: logging.Logger,
) -> tuple[dict[str, Any], list[str]]:
    """Load and normalize the selected game's Vortex category definitions.

    Supports ID-keyed dictionaries, wrapped maps, arrays of ``ICategory``
    records, and nested child trees. Only the selected game and its safe
    canonical Nexus-domain alias are considered; game variants are not mixed.
    """
    categories_root = _obj(persistent.get("categories"))
    requested = str(game_id or "").strip()
    candidate_keys: list[str] = [requested] if requested else []
    domain = str(nexus_game_domain or "").strip()
    canonical_vortex_id: str | None = None
    if domain:
        try:
            canonical_vortex_id = vortex_id_for_domain(domain)
        except ValueError:
            canonical_vortex_id = None

    if domain and canonical_vortex_id and requested.casefold() in {
        domain.casefold(), canonical_vortex_id.casefold(),
    }:
        for candidate in (canonical_vortex_id, domain):
            if candidate and candidate.casefold() not in {item.casefold() for item in candidate_keys}:
                candidate_keys.append(candidate)

    merged: dict[str, Any] = {}
    used_keys: list[str] = []
    catalog_shapes: dict[str, str] = {}
    for candidate in candidate_keys:
        actual_key = next((key for key in categories_root
                           if str(key).casefold() == candidate.casefold()), None)
        if actual_key is None:
            continue
        raw_catalog = categories_root.get(actual_key)
        catalog_shapes[str(actual_key)] = type(raw_catalog).__name__
        normalized = _normalize_vortex_category_catalog(raw_catalog)
        if not normalized:
            continue
        used_keys.append(str(actual_key))
        for category_key, category_record in normalized.items():
            if category_key not in merged:
                merged[category_key] = category_record
            elif merged[category_key] != category_record:
                logger.warning(
                    "Conflicting Vortex category definitions for the same id; keeping the selected game's higher-priority catalogue entry: game=%s category_id=%s primary_catalog=%s secondary_catalog=%s",
                    requested, category_key, used_keys[0], actual_key,
                )

    logger.info(
        "Vortex category catalog resolved: requested_game=%s nexus_domain=%s catalog_keys=%s category_definitions=%d available_catalog_keys=%s catalog_shapes=%s",
        requested, domain or "unknown", used_keys or ["none"], len(merged),
        sorted(str(key) for key in categories_root), catalog_shapes,
    )
    if not merged:
        logger.info(
            "No usable Vortex category-name records were found in the selected game's category catalogue; IDs will be retained as unresolved metadata: game=%s catalog_shapes=%s",
            requested, catalog_shapes,
        )
    return merged, used_keys


def vortex_category_name(category: Any, catalog: dict[str, Any]) -> str:
    """Return the name of a Vortex category, or "" if its ID is unknown.

    A Collection holds names, because the IDs of own categories differ between
    computers. Like Vortex, only the first ID of a list such as "51,1704" counts.
    """
    if isinstance(category, bool) or not isinstance(category, (str, int)):
        return ""
    text = str(category).strip()
    is_id = re.fullmatch(r"\d+(\s*[,;]\s*\d+)*", text) is not None
    if is_id:
        text = re.split(r"[,;]", text)[0].strip()
    name = _obj(catalog.get(text)).get("name")
    return str(name) if name else "" if is_id else text


def _vortex_inline_category_records(objects: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Collect category objects embedded directly in Vortex mod/download data."""
    result: dict[str, dict[str, Any]] = {}
    for obj in objects:
        for key in ("categoryRecords", "categories", "category", "categoryInfo", "categoryDetails"):
            value = obj.get(key)
            candidates = value if isinstance(value, list) else [value]
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                category_id = _category_record_id(candidate)
                name = candidate.get("name") or candidate.get("label") or candidate.get("displayName")
                if not category_id or not isinstance(name, str) or not name.strip():
                    continue
                record = {
                    "name": name.strip(),
                    "order": candidate.get("order", candidate.get("sortOrder", 0)),
                    "parentCategory": _category_parent_id(candidate),
                }
                result.setdefault(category_id, record)
                # Parent/child category details embedded as objects can be
                # resolved without fetching the shared catalogue.
                parent = candidate.get("parentCategory")
                if isinstance(parent, dict):
                    parent_id = _category_record_id(parent)
                    parent_name = parent.get("name") or parent.get("label") or parent.get("displayName")
                    if parent_id and isinstance(parent_name, str) and parent_name.strip():
                        result.setdefault(parent_id, {
                            "name": parent_name.strip(), "order": parent.get("order", 0),
                            "parentCategory": _category_parent_id(parent),
                        })
    return result


def _vortex_category_path(
    categories: dict[str, Any],
    category_id: Any,
    logger: logging.Logger,
    *,
    cache: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve a Vortex category id to its root-to-leaf name hierarchy.

    A per-export cache avoids walking the same category ancestry for every
    active mod. Empty results are cached too, so missing IDs and malformed
    hierarchies are logged only once per distinct starting category ID.
    A missing category is not itself a cycle. Keep those cases separate so a
    broken parent reference cannot generate a second, misleading cycle warning.
    """
    if category_id in (None, ""):
        return []
    current_id = str(category_id)
    if cache is not None and current_id in cache:
        return cache[current_id]
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    missing_id: str | None = None
    cycle_id: str | None = None
    while current_id:
        if current_id in seen:
            cycle_id = current_id
            break
        seen.add(current_id)
        raw = categories.get(current_id)
        if not isinstance(raw, dict):
            missing_id = current_id
            break
        name = raw.get("name") or raw.get("label")
        if not isinstance(name, str) or not name.strip():
            logger.warning("Vortex category has no usable display name: id=%s", current_id)
            break
        parent_id = _category_parent_id(raw)
        chain.append({
            "id": current_id,
            "name": name.strip(),
            "order": raw.get("order"),
            "parentId": parent_id,
        })
        current_id = str(parent_id) if parent_id not in (None, "") else ""
    if missing_id is not None:
        # A missing optional category is handled gracefully: the remaining
        # resolvable hierarchy is retained (or no category is assigned when
        # the missing entry is the starting node). This is informational, not
        # a transfer warning. Real hierarchy cycles remain warnings below.
        logger.info(
            "Vortex category reference is missing; continuing with the resolvable hierarchy: id=%s start_id=%s resolved_ancestors=%s",
            missing_id, category_id, len(chain),
        )
    if cycle_id is not None:
        logger.warning("Actual cycle detected in Vortex category hierarchy at id=%s start_id=%s", cycle_id, category_id)
        chain = []
    else:
        chain.reverse()
    if cache is not None:
        cache[str(category_id)] = chain
    return chain


def vortex_state_to_export(state: dict[str, Any], logger: logging.Logger,
                           game_id: str | None = None,
                           profile_id: str | None = None,
                           snapshot: VortexStateFile | None = None, *,
                           include_fomod: bool = True,
                           include_dependencies: bool = True,
                           include_mod_rules: bool = True,
                           include_deactivated_mods: bool = False,
                           calculate_archive_file_hash: bool = False,
                           calculate_archive_file_size: bool = True,
                           verify_fomod_archive: bool = False,
                           reconstruct_incomplete_fomod: bool = False,
                           convert_vortex_fomod_to_mo2_plus: bool = False,
                           progress_callback: Any | None = None,
                           archive_paths_out: dict[str, Path] | None = None,
                           archive_path_conflicts_out: set[str] | None = None,
                           vortex_cli_active: bool = False,
                           include_nexus_mod_page_requirements: bool = False,
                           fomod_enrichment_callback: Any | None = None) -> dict[str, Any]:
    """Convert a Vortex Redux-state snapshot into the companion's narrow export format.

    ``include_fomod`` and ``include_dependencies`` control whether those fields
    are read. Native Vortex ``requires`` records are always read because they
    establish the MO2 base order; ``include_mod_rules`` controls the additional
    before/after records and file-conflict analysis. ``verify_fomod_archive`` controls the optional archive
    folder re-check only.
    When ``archive_paths_out`` is supplied, local archive paths are collected
    during this same active-mod pass, not by a second traversal of Vortex state.
    ``calculate_archive_file_hash`` opts into streaming Wabbajack-compatible
    xxHash64 hashes for locally available original archives. The separate
    ``calculate_archive_file_size`` option reads the exact byte length from
    filesystem metadata without reading archive contents.
    Vortex Profile Transfer is offline-first. Native Vortex relationships,
    locally stored dependency attributes and saved MMT requirement metadata
    are used by default. The public Nexus GraphQL v2 lookup is available only
    when ``include_nexus_mod_page_requirements=True`` is explicitly supplied;
    neither CLI/JSON nor Direct LevelDB mode enables it implicitly. Existing
    local MMT page-requirement metadata remains authoritative and is never
    overwritten by a later API result. The separate Nexus REST v3 file-
    requirements lookup remains independently opt-in and requires the user's
    API-key setting.
    """
    persistent = _obj(state.get("persistent"))
    settings = _obj(state.get("settings"))
    mods_root = _obj(persistent.get("mods"))
    if not game_id:
        game_mode = _obj(settings.get("gameMode"))
        game_id = game_mode.get("current")
    if not game_id or game_id not in mods_root:
        available = sorted(str(key) for key in mods_root)
        if game_id is None and len(available) == 1:
            game_id = available[0]
        elif not game_id and available:
            raise ValueError("No active game ID found in file snapshot. Specify --game-id. Available: " + ", ".join(available))
        else:
            raise ValueError(f"Game '{game_id}' is not present in persistent.mods. Available: {', '.join(available)}")

    session = _obj(state.get("session"))
    game_info_root = _obj(session.get("gameInfo"))
    selected_game_info = _obj(game_info_root.get(game_id))
    try:
        nexus_game_domain = identity_from_vortex(game_id, selected_game_info).domain
    except ValueError:
        nexus_game_domain = str(game_id)
    profiles_root = _obj(persistent.get("profiles"))
    settings_profiles = _obj(settings.get("profiles"))
    selected_profile_id = profile_id or settings_profiles.get("activeProfileId")
    profile: dict[str, Any] = {}
    if selected_profile_id and selected_profile_id in profiles_root:
        profile = _obj(profiles_root[selected_profile_id])
    elif selected_profile_id:
        raise ValueError(f"Profile '{selected_profile_id}' was not found in persistent.profiles")
    else:
        profile_options = [(key, _obj(value)) for key, value in profiles_root.items()
                           if _obj(value).get("gameId") in (None, game_id)]
        if len(profile_options) == 1:
            selected_profile_id, profile = profile_options[0]
        elif len(profile_options) > 1:
            raise ValueError("Multiple Vortex profiles were found. Specify --profile-id. Available: " +
                             ", ".join(str(key) for key, _ in profile_options))

    profile_name = str(profile.get("name") or selected_profile_id or "Vortex Profile")
    categories, category_catalog_keys = _vortex_category_catalog_for_game(
        persistent, str(game_id), nexus_game_domain, logger,
    )
    # Many mods may share a category (or reference the same missing category).
    # Resolve each distinct starting ID once for this export run.
    category_path_cache: dict[str, list[dict[str, Any]]] = {}
    category_resolution_warnings: set[str] = set()
    downloads_root = _obj(persistent.get("downloads"))
    downloads = _obj(downloads_root.get("files"))
    mod_map = _obj(mods_root.get(game_id))
    # Determine whether the source manager has any FOMOD record at all before
    # applying the selected-profile candidate filter. A mod may have saved
    # choices in another profile (or be disabled/unlisted here); that still
    # means the manager's source dataset is not globally empty. In that case,
    # missing choices on an unrelated selected mod must not trigger a full
    # archive discovery scan.
    source_manager_fomod_record_ids: set[str] = set()
    source_manager_fomod_choices: dict[str, tuple[Any | None, str | None]] = {}
    if include_fomod:
        for source_mod_id, source_raw_mod in mod_map.items():
            source_mod_obj = _obj(source_raw_mod)
            source_attrs = _obj(source_mod_obj.get("attributes"))
            source_archive_id, _ = _pick([source_mod_obj, source_attrs], ("archiveId", "downloadId"))
            source_download = _obj(downloads.get(str(source_archive_id))) if source_archive_id is not None else {}
            source_search_obj = {
                **source_mod_obj,
                "attributes": source_attrs,
                "download": source_download,
                "downloadInfo": _obj(source_download.get("modInfo")),
                "downloadAttributes": _obj(source_download.get("attributes")),
            }
            source_raw_fomod, source_raw_fomod_path = _find_installer_choices(source_search_obj)
            source_manager_fomod_choices[str(source_mod_id)] = (
                source_raw_fomod, source_raw_fomod_path,
            )
            if _vortex_has_saved_fomod_record(source_mod_obj, source_raw_fomod):
                source_manager_fomod_record_ids.add(str(source_mod_id))
    # When Mod Rules are selected, inventory every enabled mod in the selected
    # source profile. Vortex's fileOverrides are only explicit per-file choices;
    # they are not a complete list of all overlapping files. The deployed-file
    # manifest is an additional winner source when it belongs to this exact
    # active profile/game, but the inventory must not depend on overrides.
    file_override_declarations_present = bool(
        include_mod_rules and any(
            _safe_vortex_file_overrides(_obj(raw_mod).get("fileOverrides"))
            for raw_mod in mod_map.values()
        )
    )
    file_conflict_scan_requested = bool(include_mod_rules)
    file_conflict_scan_sources: dict[str, dict[str, Any]] = {}
    result_mods: list[dict[str, Any]] = []
    skipped_uninstalled = 0
    skipped_unknown = 0
    enabled_in_profile = 0
    disabled_in_profile = 0
    enabled_collections = 0
    disabled_collections = 0
    # By default, only enabled members are transfer candidates. The explicit
    # opt-in below can include disabled profile members while preserving their
    # activation state; installed-but-unlisted and unknown-status records stay out.
    # A Nexus mod ID identifies a mod page, not a unique Vortex installation;
    # several distinct Vortex records may legitimately reference the same page.
    nexus_record_counts: dict[str, int] = {}
    # The optional archive counter-check is a distinct second phase. Keep the
    # original per-mod objects temporarily so installerChoices can be read for
    # the complete active list before any original archive is inspected.
    fomod_archive_candidates: list[dict[str, Any]] = []
    if not include_fomod:
        logger.info("FOMOD/installer processing disabled by user selection; choices and archives will not be inspected")
    elif not verify_fomod_archive:
        logger.info("FOMOD archive verification disabled by user selection; saved installerChoices will still be read")

    scan_total = len(mod_map)
    if progress_callback:
        try:
            progress_callback(0, scan_total, "Starting Vortex mod scan", "scan")
        except Exception:
            logger.debug("Vortex scan progress callback rejected initial update", exc_info=True)

    def record_archive_path(name: str, path: Path) -> None:
        """Index a local archive path and remember same-name path collisions."""
        if archive_paths_out is None or not name:
            return
        existing = archive_paths_out.get(name)
        if existing is None:
            archive_paths_out[name] = path
            return
        try:
            same_source = existing.resolve() == path.resolve()
        except (OSError, RuntimeError):
            same_source = existing == path
        if not same_source and archive_path_conflicts_out is not None:
            archive_path_conflicts_out.add(name.casefold())

    def report_scan_item(index: int, mod_id: Any, raw_mod: Any) -> None:
        if not progress_callback:
            return
        raw_mod_obj = _obj(raw_mod)
        raw_attrs = _obj(raw_mod_obj.get("attributes"))
        scan_name, _ = _pick(
            [raw_attrs, raw_mod_obj], ("customFileName", "modName", "name", "title")
        )
        try:
            progress_callback(
                index, scan_total,
                f"Scanned Vortex mod: {strip_mod_name_version_suffix(scan_name) or mod_id}", "scan",
            )
        except Exception:
            logger.debug("Vortex scan progress callback failed for %s", mod_id, exc_info=True)

    for scan_index, (mod_id, raw_mod) in enumerate(mod_map.items(), start=1):
        # Count every source record, not only enabled/exported mods, and only
        # after each record has been inspected. This includes disabled,
        # uninstalled, collection and unknown-status entries.
        profile_status, raw_profile_state = _profile_mod_status(profile, str(mod_id), raw_mod)
        if profile_status not in {"enabled", "disabled"}:
            if profile_status == "uninstalled":
                skipped_uninstalled += 1
            else:
                skipped_unknown += 1
            report_scan_item(scan_index, mod_id, raw_mod)
            continue
        mod = _obj(raw_mod)
        attrs = _obj(mod.get("attributes"))
        archive_id, _ = _pick([mod, attrs], ("archiveId", "downloadId"))
        download = _obj(downloads.get(str(archive_id))) if archive_id is not None else {}
        download_info = _obj(download.get("modInfo"))
        download_attrs = _obj(download.get("attributes"))
        objects = [mod, attrs, download, download_info, download_attrs]
        if _is_collection_mod(raw_mod, download, download_info, download_attrs, mod_key=str(mod_id)):
            if profile_status == "enabled":
                enabled_collections += 1
            else:
                disabled_collections += 1
            collection_name, _ = _pick(objects, ("customName", "modName", "name", "title"))
            logger.info("Excluded Vortex collection from normal MO2 mod transfer: name=%s key=%s profile_status=%s",
                        collection_name or mod_id, mod_id, profile_status)
            report_scan_item(scan_index, mod_id, raw_mod)
            continue
        enabled = profile_status == "enabled"
        if not enabled:
            disabled_in_profile += 1
            if not include_deactivated_mods:
                # This happens before metadata/FOMOD processing so an inactive
                # source entry cannot create irrelevant work or warnings.
                report_scan_item(scan_index, mod_id, raw_mod)
                continue
        else:
            enabled_in_profile += 1

        # Local source archives are collected here, from the same confirmed
        # active Vortex record and download object used for the normalized
        # matching metadata. Use the same Vortex path resolver as FOMOD archive
        # inspection: Vortex may store localPath as a basename or relative path
        # rather than an absolute path. Joining that value to the process working
        # directory silently misses archives that are present under the
        # configured downloads root (often Downloads/<gameId>/...).
        local_archive_candidate: Path | None = None
        archive_path_resolution: dict[str, Any] = {}
        if archive_paths_out is not None or calculate_archive_file_hash or calculate_archive_file_size:
            try:
                resolved_archive, archive_path_resolution = _resolve_vortex_download_archive(
                    state, mod, download, snapshot, str(game_id),
                )
                if resolved_archive is not None:
                    local_archive_candidate = resolved_archive.resolve(strict=True)
                    if archive_paths_out is not None:
                        record_archive_path(local_archive_candidate.name, local_archive_candidate)
                else:
                    logger.debug(
                        "No local Vortex archive resolved for active mod %s: archive=%s reason=%s tried=%s",
                        mod_id,
                        archive_path_resolution.get("archiveName"),
                        archive_path_resolution.get("reason"),
                        archive_path_resolution.get("candidateLocationsTried", []),
                    )
            except (OSError, RuntimeError, ValueError):
                logger.debug("Could not resolve active Vortex archive path for %s", mod_id, exc_info=True)

        # Vortex stores a user's custom display name in attributes.customFileName.
        # Prefer it over attributes.modName, which is the original mod name from
        # the source metadata and can omit the user's intentional prefixes.
        name, name_field = _pick([attrs], ("customFileName",))
        name_source = f"attributes.{name_field}" if name_field else None
        if name is None:
            name, name_field = _pick([mod], ("customFileName",))
            name_source = f"{name_field}" if name_field else None
        if name is None:
            name, name_field = _pick(objects, ("customName",))
            name_source = f"{name_field}" if name_field else None
        if name is None:
            name, name_field = _pick([attrs, mod, download_info, download_attrs, download],
                                     ("modName", "name", "title"))
            if name_field:
                name_source = (f"attributes.{name_field}" if attrs.get(name_field) is not None
                               else name_field)
        if name is None:
            name = str(mod_id)
            name_source = "persistent.mods key"
        else:
            name = str(name).strip()
        name = strip_mod_name_version_suffix(name)
        logger.debug("Selected Vortex mod display name via %s: %s", name_source, name)
        metadata_archive_name, _ = _pick(objects, ("archiveName", "modFilename", "fileName", "filename"))
        if metadata_archive_name is None:
            local_path, _ = _pick([download], ("localPath", "filePath", "path"))
            if local_path:
                metadata_archive_name = local_path
        if metadata_archive_name is not None:
            metadata_archive_name = Path(str(metadata_archive_name).replace("\\", "/")).name

        # Capture the filename and exact byte size as one identity pair from
        # the very same resolved archive path. Vortex metadata can retain a
        # stale/canonical fileName while download.localPath points at the
        # actual registered file (for example after a manual rename). Using
        # the metadata name together with the localPath size would associate
        # two different archive identities in the exported JSON and matcher.
        archive_file_metadata: dict[str, Any] = {
            "fileName": local_archive_candidate.name if local_archive_candidate is not None else metadata_archive_name,
            "sizeBytes": None,
            "sourcePath": str(local_archive_candidate) if local_archive_candidate is not None else None,
        }
        if local_archive_candidate is not None:
            try:
                archive_stat = local_archive_candidate.stat()
                if local_archive_candidate.is_file() and not local_archive_candidate.is_symlink():
                    if calculate_archive_file_size:
                        archive_file_metadata["sizeBytes"] = int(archive_stat.st_size)
                    if archive_paths_out is not None and metadata_archive_name:
                        # Keep a metadata-name alias for archive lookup, but
                        # the exported matcher identity remains the physical
                        # filename paired with the physical size.
                        record_archive_path(str(metadata_archive_name), local_archive_candidate)
            except OSError as exc:
                logger.warning("Could not read archive metadata for Vortex mod %s (%s): %s", name, local_archive_candidate, exc)
        archive_name = archive_file_metadata.get("fileName")
        archive_size_bytes = archive_file_metadata.get("sizeBytes")
        nexus_mod_id, _ = _pick(objects, ("nexusModId", "modId", "nexusID"))
        nexus_file_id, _ = _pick(objects, ("nexusFileId", "fileId", "fileID"))
        if not has_positive_nexus_id(nexus_mod_id):
            nexus_mod_id = None
        if not has_positive_nexus_id(nexus_file_id):
            nexus_file_id = None
        version, _ = _pick(objects, ("version", "modVersion"))
        category_id, _ = _pick(objects, ("categoryId", "category"))
        if isinstance(category_id, (list, tuple, set)):
            raw_category_ids = list(category_id)
        elif category_id is not None:
            raw_category_ids = str(category_id).replace(";", ",").split(",")
        else:
            raw_category_ids = []
        category_ids: list[str] = []
        for raw_category_id in raw_category_ids:
            if isinstance(raw_category_id, dict):
                raw_category_id = _category_record_id(raw_category_id)
            if raw_category_id not in (None, ""):
                category_text = str(raw_category_id).strip()
                if category_text and category_text not in category_ids:
                    category_ids.append(category_text)
        inline_category_records = _vortex_inline_category_records(objects)
        for inline_id, inline_record in inline_category_records.items():
            categories.setdefault(inline_id, inline_record)
            if inline_id not in category_ids and not raw_category_ids:
                category_ids.append(inline_id)
        category_records: list[dict[str, Any]] = []
        for one_category_id in category_ids:
            one_category = _obj(categories.get(one_category_id))
            one_path = _vortex_category_path(
                categories, one_category_id, logger, cache=category_path_cache,
            )
            if one_path:
                category_records.append({
                    "id": one_category_id,
                    "name": one_path[-1].get("name"),
                    "path": one_path,
                    "source": "vortex",
                })
            elif one_category and one_category_id not in category_resolution_warnings:
                category_resolution_warnings.add(one_category_id)
                logger.warning("Vortex category metadata could not be fully resolved: id=%s", one_category_id)
        category = _obj(categories.get(category_ids[0])) if category_ids else {}
        category_path = category_records[0].get("path", []) if category_records else []
        inline_category_name, _inline_category_name_field = _pick(
            objects, ("categoryName", "categoryLabel")
        )
        if not category_records and category_ids and isinstance(inline_category_name, str) and inline_category_name.strip():
            # Some Vortex extension/state variants carry the category display
            # name on the mod record even when the shared category catalogue
            # is absent from the exported state. This is still source data,
            # not a guessed mapping from a numeric ID.
            inline_path = [{"id": category_ids[0], "name": inline_category_name.strip()}]
            category_records.append({
                "id": category_ids[0], "name": inline_category_name.strip(),
                "path": inline_path, "source": "vortex-mod-inline",
            })
            category_path = inline_path
            category = {"name": inline_category_name.strip()}
        mod_type_id, _ = _pick(objects, ("modTypeId", "type", "modType"))
        mod_type_name, _ = _pick(objects, ("modTypeName", "typeName"))
        source_obj = next((_obj(obj.get("source")) for obj in objects if isinstance(obj.get("source"), dict)), {})
        source_name, _ = _pick(objects, ("sourceName", "sourceType"))
        if source_name is None:
            source_name, _ = _pick([source_obj], ("name", "type", "kind", "site"))
        # Non-Nexus Vortex mods store their source as a plain string in
        # attributes.source (for example "website"). Do not treat only the
        # nested source-object shape as authoritative.
        if source_name is None:
            source_name, _ = _pick(objects, ("source",))
        source_url, _ = _pick(objects, ("sourceUrl", "url", "website", "modPage", "homepage"))
        if source_url is None:
            source_url, _ = _pick([source_obj], ("url", "website", "modPage"))
        source_url = _clean_url(source_url)
        source_name = normalize_source_kind(source_name, source_url, nexus_mod_id)
        if include_dependencies:
            dependency_field_records = _vortex_dependency_field_records(objects)
            deps_known, deps_source, deps = _dependencies(objects)
            vortex_dependency_metadata = _vortex_dependency_metadata(dependency_field_records)
        else:
            deps_known, deps_source, deps = False, "user_selection", []
            vortex_dependency_metadata = None
        # The selected profile is the only authority for activation. Global mod.enabled
        # values may describe another profile or installation state and must not be used.
        archive_format = str(archive_name).rsplit(".", 1)[-1].lower() if archive_name and "." in str(archive_name) else None
        # Native non-order relationships (requires, recommends, provides,
        # incompatible) must remain available independently from explicit
        # before/after rules. Only hard requires feed the MO2 base-priority
        # graph; the other native relationships are preserved for round-trip.
        # _safe_rules merges mod.rules and attributes.rules without losing either
        # source, and the selection stage below removes only ordering/custom rules
        # when include_mod_rules is false.
        raw_rules = _safe_rules(mod)
        if include_mod_rules:
            rules = raw_rules
        else:
            rules = []
            for raw_rule in raw_rules:
                if not isinstance(raw_rule, dict):
                    continue
                payload = raw_rule.get("rule") if isinstance(raw_rule.get("rule"), dict) else raw_rule
                kind = str(payload.get("type") or raw_rule.get("type") or "").strip().casefold()
                if kind in VORTEX_NATIVE_RELATION_TYPES:
                    rules.append(raw_rule)
        plugin_scan: dict[str, Any] = {"pluginFiles": [], "pluginMasterDependencies": [], "parsedPluginFiles": []}
        source_mod_folder: Path | None = None
        if snapshot is not None and (include_dependencies or file_conflict_scan_requested or include_fomod):
            mod_install_path = mod.get("installationPath") or mod.get("id") or mod_id
            source_mod_folder = resolve_vortex_mod_staging_folder(
                state, snapshot.root, str(game_id), str(mod_install_path)
            )
        if include_dependencies and source_mod_folder is not None:
            plugin_scan = scan_mod_plugin_masters(source_mod_folder, logger)
        elif include_dependencies and snapshot is not None:
            logger.debug("Could not resolve safe Vortex staging folder for plugin-master scan: mod=%s installationPath=%s",
                         mod_id, mod.get("installationPath") or mod.get("id") or mod_id)
        if file_conflict_scan_requested and enabled:
            file_conflict_scan_sources[str(mod_id)] = {
                "name": str(name),
                "modTypeId": _vortex_conflict_mod_type(objects),
                "installationPath": str(mod.get("installationPath") or mod.get("id") or mod_id),
                "folder": source_mod_folder,
                "fileOverrides": _safe_vortex_file_overrides(mod.get("fileOverrides")),
            }
        if include_fomod:
            # Reuse manager-wide preflight results for this mod; do not parse
            # the same installerChoices a second time for active profile rows.
            raw_fomod, fomod_source_path = source_manager_fomod_choices.get(
                str(mod_id), (None, None),
            )
            # Phase one only reads the selections persisted by Launcher A.
            # The optional archive counter-check must not run in this loop.
            fomod_detection = {
                "status": "not_checked", "source": "user_selection",
                "reader": None,
            }
            fomod = _normalize_installer_choices(raw_fomod, fomod_source_path, fomod_detection)
        else:
            # The parent FOMOD switch is off: do not even read installerChoices.
            raw_fomod = None
            fomod_source_path = None
            fomod_detection = {
                "status": "skipped", "source": "user_selection",
                "reason": "fomod_processing_disabled_by_user",
                "reader": None,
            }
            fomod = None
        vortex_attributes = _safe_vortex_mod_attributes(attrs)
        strip_mod_name_version_suffix_fields(vortex_attributes)
        vortex_download_metadata = _safe_vortex_download_metadata(download)
        strip_mod_name_version_suffix_fields(vortex_download_metadata)
        if vortex_dependency_metadata:
            vortex_attributes["mvtbVortexDependencyMetadata"] = vortex_dependency_metadata
        preserved_nexus_requirements = attrs.get("mvtbNexusFileRequirements")
        if include_dependencies and isinstance(preserved_nexus_requirements, dict):
            preserved_nexus_requirements = sanitize_collection_value(
                preserved_nexus_requirements, key="mvtbNexusFileRequirements"
            )
        else:
            preserved_nexus_requirements = None
        preserved_nexus_page_requirements = attrs.get("mvtbNexusModPageRequirements")
        if include_dependencies and isinstance(preserved_nexus_page_requirements, dict):
            preserved_nexus_page_requirements = sanitize_collection_value(
                preserved_nexus_page_requirements, key="mvtbNexusModPageRequirements"
            )
        else:
            preserved_nexus_page_requirements = None
        if not include_dependencies:
            for dependency_field in _VORTEX_DEPENDENCY_FIELD_TYPES:
                vortex_attributes.pop(dependency_field, None)
            vortex_attributes.pop("mvtbVortexDependencyMetadata", None)
            vortex_attributes.pop("mvtbNexusFileRequirements", None)
            vortex_attributes.pop("mvtbNexusModPageRequirements", None)
        if not include_fomod or (fomod and fomod.get("selectionState") == "not_applicable"):
            # Do not carry a stale Vortex type-only marker into the target as if
            # it represented actual saved FOMOD choices, or when FOMOD data was
            # explicitly excluded by the user.
            vortex_attributes.pop("installerChoices", None)
            vortex_attributes.pop("mvtbFomodPlusData", None)

        download_info_for_hash = _obj(download.get("modInfo"))
        download_meta_for_hash = _obj(download_info_for_hash.get("meta"))
        archive_hash, _archive_hash_source = _pick(
            [attrs, mod, download, download_meta_for_hash],
            ("archiveHash",),
        )
        if calculate_archive_file_hash and local_archive_candidate is not None:
            try:
                from .wabbajack import xxhash64_file_base64
                archive_hash = xxhash64_file_base64(local_archive_candidate)
                logger.info("Calculated Wabbajack-compatible archive hash: mod=%s archive=%s", name, local_archive_candidate.name)
            except OSError as exc:
                logger.warning("Could not calculate archive hash for Vortex mod %s (%s): %s", name, local_archive_candidate, exc)
        if archive_size_bytes is not None and local_archive_candidate is not None:
            logger.debug(
                "Captured paired Vortex archive identity: mod=%s archive=%s sizeBytes=%d path=%s",
                name, archive_name, archive_size_bytes, local_archive_candidate,
            )
        record = {
            "id": str(mod_id),
            "name": str(name),
            "archiveName": str(archive_name) if archive_name else None,
            "archiveFormat": archive_format,
            "archiveHash": archive_hash,
            "archiveHashAlgorithm": "xxHash64" if archive_hash else None,
            "archiveSizeBytes": archive_size_bytes,
            "nexusModId": str(nexus_mod_id) if nexus_mod_id is not None else None,
            "nexusFileId": str(nexus_file_id) if nexus_file_id is not None else None,
            "version": str(version) if version is not None else None,
            "categoryId": str(category_id) if category_id is not None else None,
            "categoryIds": category_ids,
            "categoryRecords": category_records,
            "unresolvedCategoryIds": [value for value in category_ids
                                      if value not in {str(item.get("id")) for item in category_records}],
            "categoryCatalogKeys": list(category_catalog_keys),
            "categoryName": category.get("name") or category.get("label"),
            "categoryPath": category_path,
            "modTypeId": str(mod_type_id) if mod_type_id is not None else None,
            "modTypeName": mod_type_name or ("Engine Injector" if mod_type_id == "dinput" else None),
            "source": source_name,
            "sourceUrl": source_url,
            "dependenciesKnown": deps_known,
            "dependenciesSourceField": deps_source,
            "dependencies": deps,
            "vortexDependencyMetadata": vortex_dependency_metadata,
            "pluginFiles": plugin_scan.get("pluginFiles", []),
            "pluginMasterDependencies": plugin_scan.get("pluginMasterDependencies", []),
            "vortexRuleDependencies": _vortex_rule_dependencies(rules),
            "enabled": enabled,
            "profileRawState": raw_profile_state,
            "modRules": rules,
            "fomod": fomod,
            "archiveId": str(archive_id) if archive_id is not None else None,
            "vortexAttributes": vortex_attributes,
            "vortexDownloadMetadata": vortex_download_metadata,
            "vortexFileOverrides": _safe_vortex_file_overrides(mod.get("fileOverrides")),
            "profileModState": _safe_vortex_profile_mod_state(raw_profile_state),
            "provenance": {
                "gameId": game_id,
                "vortexModKey": str(mod_id),
                "sourceInstallationPath": safe_relative_install_path(
                    mod.get("installationPath") or mod.get("id") or mod_id
                ),
                "fields": {
                    "modName": name_source,
                    "profileState": "persistent.profiles.modState" if selected_profile_id else None,
                    "archiveName": "persistent.downloads.files.localPath basename" if archive_name else None,
                },
            },
        }
        if preserved_nexus_requirements is not None:
            # Preserve previously imported file-level requirements without
            # performing any authenticated Nexus REST request.
            record["nexusFileRequirements"] = preserved_nexus_requirements
        if preserved_nexus_page_requirements is not None:
            record["nexusModPageRequirements"] = preserved_nexus_page_requirements
        if nexus_mod_id is not None and str(nexus_mod_id).strip():
            normalized_nexus_id = str(nexus_mod_id).strip()
            nexus_record_counts[normalized_nexus_id] = nexus_record_counts.get(normalized_nexus_id, 0) + 1
        # Enabled source-profile mods are exported by default; explicitly
        # deactivated members are included only through the dedicated opt-in.
        # Target-side ambiguity is handled by the strict MO2 matcher.
        result_mods.append(record)
        if include_fomod:
            source_fomod_record = _vortex_has_saved_fomod_record(mod, raw_fomod)
            normalized_state = (fomod or {}).get("selectionState") if isinstance(fomod, dict) else None
            plus_data = _obj(attrs).get("mvtbFomodPlusData")
            plus_payload = plus_data.get("payload") if isinstance(plus_data, dict) else None
            plus_payload_valid = isinstance(plus_payload, dict) and isinstance(plus_payload.get("steps"), list)
            source_record_state = (
                normalized_state if isinstance(raw_fomod, dict) and raw_fomod.get("type") == "fomod"
                else ("known" if plus_payload_valid else "partial" if source_fomod_record else None)
            )
            fomod_archive_candidates.append({
                "record": record,
                "mod": mod,
                "download": download,
                "modId": str(mod_id),
                "name": str(name),
                "archiveName": str(archive_name) if archive_name else None,
                "rawFomod": raw_fomod,
                "sourcePath": fomod_source_path,
                "hasSavedFomodRecord": source_fomod_record,
                "hasVortexSelection": _vortex_fomod_has_saved_selection(raw_fomod),
                "sourceSelectionState": source_record_state,
            })
        report_scan_item(scan_index, mod_id, raw_mod)

    fomod_archive_summary: dict[str, Any] | None = None
    if include_fomod:
        # Manager-wide source records decide whether the exceptional empty-
        # dataset discovery scan is needed. Per-profile candidate selection
        # remains limited to the currently selected profile.
        source_record_count = len(source_manager_fomod_record_ids)
        if verify_fomod_archive:
            selected_fomod_archive_candidates = list(fomod_archive_candidates)
            archive_scan_scope = "all_selected_mod_archives_verify_enabled"
        elif source_record_count == 0:
            # A completely absent source FOMOD dataset is not evidence that
            # the selected mods do not use FOMOD. Discover them by checking all
            # relevant original archives once.
            selected_fomod_archive_candidates = list(fomod_archive_candidates)
            archive_scan_scope = "all_selected_mod_archives_no_source_fomod_records"
        else:
            selected_fomod_archive_candidates = []
            for item in fomod_archive_candidates:
                if (convert_vortex_fomod_to_mo2_plus and item.get("hasVortexSelection")):
                    selected_fomod_archive_candidates.append(item)
                    continue
                if (reconstruct_incomplete_fomod and item.get("hasSavedFomodRecord")
                        and str(item.get("sourceSelectionState") or "").casefold() not in {"known", "complete"}):
                    selected_fomod_archive_candidates.append(item)
            archive_scan_scope = "source_fomod_records_only"

        if selected_fomod_archive_candidates:
            logger.info(
                "Vortex FOMOD archive-check scope: scope=%s source_records=%d candidates=%d verify=%s supplement=%s reconstruct=%s",
                archive_scan_scope, source_record_count, len(selected_fomod_archive_candidates),
                bool(verify_fomod_archive), bool(convert_vortex_fomod_to_mo2_plus),
                bool(reconstruct_incomplete_fomod),
            )
            # Phase two starts only after the complete source-mod scan has read
            # persisted choices. The selected candidate set is independent of
            # which operation (Verify, Supplement, or Reconstruct) consumes it.
            fomod_archive_summary = _run_fomod_archive_countercheck(
                state, str(game_id), snapshot, selected_fomod_archive_candidates, logger,
                progress_callback=progress_callback,
                fomod_enrichment_callback=fomod_enrichment_callback,
                selected_profile_id=str(selected_profile_id) if selected_profile_id else None,
                reconstruct_automatically=bool(reconstruct_incomplete_fomod),
                convert_to_mo2_plus=bool(convert_vortex_fomod_to_mo2_plus),
            )
            fomod_archive_summary["scanScope"] = archive_scan_scope
            fomod_archive_summary["sourceDatasetRecordCount"] = source_record_count
            fomod_archive_summary["candidateModCount"] = len(selected_fomod_archive_candidates)
            fomod_archive_summary["verifyRequested"] = bool(verify_fomod_archive)
            for record in result_mods:
                fomod = record.get("fomod")
                if isinstance(fomod, dict) and fomod.get("selectionState") == "not_applicable":
                    vortex_attrs = record.get("vortexAttributes")
                    if isinstance(vortex_attrs, dict):
                        vortex_attrs.pop("installerChoices", None)
        else:
            logger.info(
                "Vortex FOMOD archive inspection skipped: source_records=%d scope=%s; no saved choices require supplement and no defective records require reconstruction",
                source_record_count, archive_scan_scope,
            )
    elif include_fomod:
        # The optional second phase is entirely skipped when unchecked. The
        # first-phase saved selection data remains available, but a marker with
        # no usable options is informational only and must not produce an
        # archive-verification warning/error.
        for record in result_mods:
            fomod = record.get("fomod")
            if isinstance(fomod, dict) and fomod.get("selectionState") == "known":
                logger.info(
                    "FOMOD installer selections read from Launcher A: mod=%s groups=%d source=%s; archive counter-check disabled",
                    record.get("name"), len(fomod.get("selections", [])),
                    fomod.get("rawReference") or "unknown",
                )

    # Network enrichment is never inferred from the Vortex read mode. It is
    # available only to callers that explicitly request it; normal Profile
    # Transfer passes False and uses local Vortex/MMT data exclusively.
    nexus_page_lookup_enabled = bool(include_nexus_mod_page_requirements)
    nexus_page_lookup_summary: dict[str, int] = {"eligibleMods": 0, "fetched": 0, "partial": 0, "lookupFailed": 0}
    if include_dependencies and nexus_page_lookup_enabled:
        def page_domain(record: dict[str, Any]) -> str:
            """A mod ID is only valid together with its game."""
            return vortex_mod_nexus_domain(
                nexus_game_domain, record.get("nexusModId"), record.get("vortexAttributes"),
                record.get("vortexDownloadMetadata")) or nexus_game_domain

        page_mod_ids = sorted({
            (page_domain(record), str(record.get("nexusModId")).strip())
            for record in result_mods
            if isinstance(record, dict)
            and str(record.get("source") or "").casefold() == "nexus"
            and record.get("nexusModId") is not None
            and str(record.get("nexusModId")).strip().isdigit()
            and int(str(record.get("nexusModId")).strip()) > 0
        }, key=lambda value: (value[0], int(value[1])))
        nexus_page_lookup_summary["eligibleMods"] = len(page_mod_ids)
        if page_mod_ids:
            # A page-level requirement has a Nexus mod ID but no file ID.
            # Query each selected Nexus page's file metadata, not only pages
            # with duplicate records: fileId -> name -> modId -> modUid is the
            # shared identity precedence, and all four fields must survive the
            # transfer.  The resolver still refuses to guess where the data
            # does not identify one active target uniquely.
            page_requirements_by_mod: dict[tuple[str, str], Any] = {}
            for domain in sorted({domain for domain, _mod_id in page_mod_ids}):
                domain_mod_ids = [mod_id for own_domain, mod_id in page_mod_ids if own_domain == domain]
                for mod_id, page in fetch_nexus_mod_page_requirements(
                    domain, domain_mod_ids, logger, primary_file_lookup_mod_ids=domain_mod_ids,
                ).items():
                    page_requirements_by_mod[(domain, mod_id)] = page
            for record in result_mods:
                if not isinstance(record, dict):
                    continue
                mod_id = str(record.get("nexusModId") or "").strip()
                page_requirements = page_requirements_by_mod.get((page_domain(record), mod_id))
                if not isinstance(page_requirements, dict):
                    continue
                # Saved MMT metadata came from a prior successful acquisition and
                # is part of the local Vortex state. Keep it authoritative: an
                # explicit online enrichment must not replace it (especially with
                # lookup_failed/partial/empty API responses). A deliberate refresh
                # workflow, if added later, must be a separate user action.
                existing_page_requirements = record.get("nexusModPageRequirements")
                if isinstance(existing_page_requirements, dict) and existing_page_requirements:
                    logger.info(
                        "Preserving locally stored MMT Nexus mod-page requirements; "
                        "online result not applied: game=%s mod_id=%s local_status=%s online_status=%s",
                        game_id, mod_id,
                        str(existing_page_requirements.get("status") or "stored"),
                        str(page_requirements.get("status") or "unknown"),
                    )
                    continue
                record["nexusModPageRequirements"] = page_requirements
            for page_requirements in page_requirements_by_mod.values():
                status = str(page_requirements.get("status") or "")
                if status == "fetched":
                    nexus_page_lookup_summary["fetched"] += 1
                elif status == "partial":
                    nexus_page_lookup_summary["partial"] += 1
                elif status == "lookup_failed":
                    nexus_page_lookup_summary["lookupFailed"] += 1
            logger.info(
                "Nexus mod-page requirements lookup completed (independent of Vortex state read method; method=%s): unique_nexus_mods=%d fetched=%d partial=%d failed=%d",
                "CLI/JSON snapshot" if vortex_cli_active else "Direct LevelDB",
                len(page_mod_ids), nexus_page_lookup_summary["fetched"],
                nexus_page_lookup_summary["partial"], nexus_page_lookup_summary["lookupFailed"],
            )

    duplicate_nexus_records_preserved = sum(
        count - 1 for count in nexus_record_counts.values() if count > 1
    )
    if file_conflict_scan_sources:
        deployment_file_owners, deployment_metadata = _read_active_vortex_deployment_file_owners(
            state, str(game_id), str(selected_profile_id) if selected_profile_id else None,
            file_conflict_scan_sources, logger,
        )
        file_conflict_analysis = _build_vortex_file_conflict_analysis(
            file_conflict_scan_sources, logger, progress_callback=progress_callback,
            deployment_file_owners=deployment_file_owners,
            deployment_metadata=deployment_metadata,
        )
        file_conflict_analysis["explicitFileOverridesDeclared"] = file_override_declarations_present
        logger.info(
            "Vortex file-conflict inventory requested by Mod Rules selection: active_mod_types=%d active_mods=%d explicit_fileOverrides_present=%s deployment_evidence=%s",
            len({str(item["modTypeId"]).casefold() for item in file_conflict_scan_sources.values()}),
            len(file_conflict_scan_sources),
            file_override_declarations_present, deployment_metadata.get("usableForSelectedProfile", False),
        )
    elif include_mod_rules:
        file_conflict_analysis = {
            "status": "not_comparable_no_active_mods", "scannedMods": 0,
            "fileEntries": 0, "pairs": [], "deploymentEvidenceAvailable": False,
        }
        logger.info("Vortex file-conflict inventory skipped because the selected profile has no enabled mods")
    else:
        file_conflict_analysis = {
            "status": "not_requested", "scannedMods": 0, "fileEntries": 0, "pairs": [],
            "deploymentEvidenceAvailable": False,
        }
    annotate_plugin_master_targets(result_mods, logger, game_id=game_id)
    result_mods.sort(key=lambda item: (str(item.get("name") or "").casefold(), str(item.get("id") or "").casefold()))
    exported_disabled = disabled_in_profile if include_deactivated_mods else 0
    logger.info(
        "Vortex source-profile export: enabled_source_mods=%d disabled_source_mods_exported=%d "
        "disabled_source_mods_excluded=%d collections_excluded=%d exported_mods=%d "
        "uninstalled_excluded=%d unknown_excluded=%d transfer_deactivated_mods=%s duplicate_nexus_id_records_preserved=%d",
        enabled_in_profile, exported_disabled, 0 if include_deactivated_mods else disabled_in_profile,
        enabled_collections + disabled_collections, len(result_mods), skipped_uninstalled,
        skipped_unknown, include_deactivated_mods, duplicate_nexus_records_preserved,
    )

    game_name = selected_game_info.get("name") or selected_game_info.get("displayName") or game_id
    app_state = _obj(state.get("app"))
    vortex_version = state.get("appVersion") or state.get("version") or app_state.get("appVersion")
    export_data = {
        "format": EXPORT_FORMAT,
        "exportVersion": "0.2.0-file",
        "createdAt": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "vortexVersion": vortex_version,
        "game": {"id": str(game_id), "name": str(game_name)},
        "profile": {"id": str(selected_profile_id) if selected_profile_id else None, "name": profile_name,
                    "features": dict(profile.get("features")) if isinstance(profile.get("features"), dict) else {}},
        "mods": result_mods,
        "profileRules": _safe_rules(profile) if include_mod_rules else [],
        "fileConflictAnalysis": file_conflict_analysis,
        "activeOnly": not include_deactivated_mods,
        "profileMembershipOnly": False,
        "activeOnlyStats": {
            "sourceRecords": len(mod_map),
            "enabledInProfile": enabled_in_profile,
            "disabledInProfile": disabled_in_profile,
            "enabledCollections": enabled_collections,
            "disabledCollections": disabled_collections,
            "enabledProfileEntries": enabled_in_profile + enabled_collections,
            "exportedActive": enabled_in_profile,
            "exportedDisabled": exported_disabled,
            "exportedProfileMembers": len(result_mods),
            "excludedDisabled": 0 if include_deactivated_mods else disabled_in_profile,
            "excludedUninstalled": skipped_uninstalled,
            "excludedUnknown": skipped_unknown,
            "excludedDuplicateVersions": 0,
            "duplicateNexusIdRecordsPreserved": duplicate_nexus_records_preserved,
        },
        "profileMembershipStats": {
            "sourceRecords": len(mod_map),
            "enabledInProfile": enabled_in_profile,
            "disabledInProfile": disabled_in_profile,
            "exportedProfileMembers": len(result_mods),
            "disabledExcluded": 0 if include_deactivated_mods else disabled_in_profile,
            "disabledExported": exported_disabled,
            "collectionsExcluded": enabled_collections + disabled_collections,
            "enabledCollectionsExcluded": enabled_collections,
            "disabledCollectionsExcluded": disabled_collections,
            "uninstalledExcluded": skipped_uninstalled,
            "unknownStatusExcluded": skipped_unknown,
        },
        "pluginOrder": _ordered_plugins(profile),
        "fileSource": {
            "fileName": snapshot.path.name if snapshot else None,
            "kind": snapshot.kind if snapshot else "provided-state-object",
            "modifiedAt": snapshot.modified_at.isoformat() if snapshot else None,
            "ageSeconds": round(snapshot.age_seconds) if snapshot else None,
        },
        "notes": [
            "Read-only Vortex state export; no Vortex Redux extension API used.",
            ("Vortex manager state was read directly from state.v2 LevelDB."
             if snapshot is not None and snapshot.kind == "live-leveldb"
             else "Vortex manager state was read from the selected JSON snapshot."),
            "Dependencies are unknown when no dependency array exists in the selected state records.",
            ("Explicitly deactivated profile members were included by user selection."
             if include_deactivated_mods else "Explicitly deactivated profile members were excluded by default."),
        ],
    }
    if fomod_archive_summary is not None:
        export_data["fomodArchiveCheckSummary"] = fomod_archive_summary
    logger.info("Parsed Vortex profile membership: game=%s profile=%s members=%d enabled=%d disabled=%d",
                game_id, profile_name, len(result_mods), enabled_in_profile, disabled_in_profile)
    logger.info("Vortex dependency metadata coverage: known=%d/%d",
                sum(1 for mod in result_mods if mod["dependenciesKnown"]), len(result_mods))
    if include_dependencies and nexus_page_lookup_enabled:
        export_data["nexusModPageRequirementsLookup"] = nexus_page_lookup_summary
    return export_data



def find_vortex_archive_paths(state: dict[str, Any], game_id: str | None,
                              logger: logging.Logger | None = None,
                              profile_id: str | None = None) -> dict[str, Path]:
    """Return local archive file paths from a Vortex JSON snapshot, keyed by basename.

    Absolute paths are used only for the current local handoff and are never added
    to the portable manifest. Duplicate basenames keep the first existing file.
    """
    persistent = _obj(state.get("persistent"))
    downloads_root = _obj(persistent.get("downloads"))
    downloads = _obj(downloads_root.get("files"))
    mods_root = _obj(persistent.get("mods"))
    if not game_id:
        return {}
    game_mods = _obj(mods_root.get(game_id))
    profiles = _obj(persistent.get("profiles"))
    if profile_id is None:
        profile_id = _obj(_obj(state.get("settings")).get("profiles")).get("activeProfileId")
    profile = _obj(profiles.get(str(profile_id))) if profile_id is not None else {}
    result: dict[str, Path] = {}
    excluded = 0
    for mod_id, raw_mod in game_mods.items():
        profile_status, _raw = _profile_mod_status(profile, str(mod_id), raw_mod)
        if profile_status != "enabled":
            excluded += 1
            continue
        mod = _obj(raw_mod)
        attrs = _obj(mod.get("attributes"))
        archive_id, _ = _pick([mod, attrs], ("archiveId", "downloadId"))
        if archive_id is None:
            if _is_collection_mod(raw_mod, mod_key=str(mod_id)):
                excluded += 1
            continue
        download = _obj(downloads.get(str(archive_id)))
        download_info = _obj(download.get("modInfo"))
        download_attrs = _obj(download.get("attributes"))
        if _is_collection_mod(raw_mod, download, download_info, download_attrs, mod_key=str(mod_id)):
            excluded += 1
            continue
        download_attrs = _obj(download.get("attributes"))
        local_path, source_key = _pick([download, download_attrs], ("localPath", "filePath", "path"))
        if not local_path:
            continue
        candidate = Path(str(local_path)).expanduser()
        try:
            if candidate.is_file():
                basename = candidate.name
                if basename and basename not in result:
                    result[basename] = candidate.resolve()
                    if logger:
                        logger.debug("Found local Vortex archive for mod %s via %s: %s",
                                     mod_id, source_key, candidate)
        except OSError:
            if logger:
                logger.warning("Could not access Vortex archive path for mod %s: %s", mod_id, candidate)
    if logger:
        logger.info("Vortex archive lookup profile-membership: found=%d uninstalled_or_unknown_or_collection_excluded=%d",
                    len(result), excluded)
    return result

def summarize_vortex_state(state: dict[str, Any], snapshot: VortexStateFile | None = None) -> dict[str, Any]:
    """Return discoverable game/profile choices with explicit status buckets."""
    persistent = _obj(state.get("persistent"))
    settings = _obj(state.get("settings"))
    mods_root = _obj(persistent.get("mods"))
    profiles_root = _obj(persistent.get("profiles"))
    downloads_root = _obj(persistent.get("downloads"))
    downloads = _obj(downloads_root.get("files"))
    active_game = _obj(settings.get("gameMode")).get("current")
    active_profile = _obj(settings.get("profiles")).get("activeProfileId")
    games = []
    game_mode = _obj(settings.get("gameMode"))
    discovered_games = _obj(game_mode.get("discovered"))
    for game_id, mods in sorted(mods_root.items(), key=lambda pair: str(pair[0]).casefold()):
        game_metadata = _obj(discovered_games.get(str(game_id)))
        games.append({
            "id": str(game_id),
            "name": (game_metadata.get("name") or game_metadata.get("gameName")
                     or game_metadata.get("displayName") or str(game_id)),
            "domainName": game_metadata.get("domainName"),
            "modCount": len(_obj(mods)),
            "active": game_id == active_game,
        })
    profiles = []
    for profile_id, raw_profile in sorted(profiles_root.items(), key=lambda pair: str(pair[0]).casefold()):
        profile = _obj(raw_profile)
        game_id = str(profile.get("gameId") or active_game or "")
        game_mods = _obj(mods_root.get(game_id))
        enabled_mods = 0
        enabled_collections = 0
        disabled_statuses = 0
        uninstalled_statuses = 0
        unknown_statuses = 0
        for mod_id, raw_mod in game_mods.items():
            status, _raw_state = _profile_mod_status(profile, str(mod_id), raw_mod)
            mod = _obj(raw_mod)
            attrs = _obj(mod.get("attributes"))
            archive_id, _ = _pick([mod, attrs], ("archiveId", "downloadId"))
            download = _obj(downloads.get(str(archive_id))) if archive_id is not None else {}
            download_info = _obj(download.get("modInfo"))
            download_attrs = _obj(download.get("attributes"))
            is_collection = _is_collection_mod(raw_mod, download, download_info, download_attrs, mod_key=str(mod_id))
            if status == "enabled":
                if is_collection:
                    enabled_collections += 1
                else:
                    enabled_mods += 1
            elif status == "disabled":
                disabled_statuses += 1
            elif status == "uninstalled":
                uninstalled_statuses += 1
            else:
                unknown_statuses += 1
        known_statuses = enabled_mods + enabled_collections + disabled_statuses + uninstalled_statuses
        profiles.append({
            "id": str(profile_id),
            "name": str(profile.get("name") or profile_id),
            "gameId": profile.get("gameId"),
            "active": profile_id == active_profile,
            # activeModCount intentionally excludes Collection containers.
            "activeModCount": enabled_mods,
            "enabledModCount": enabled_mods,
            "collectionModCount": enabled_collections,
            "enabledProfileEntryCount": enabled_mods + enabled_collections,
            "disabledModCount": disabled_statuses,
            "uninstalledModCount": uninstalled_statuses,
            "unknownModCount": unknown_statuses,
            "statusKnownCount": known_statuses,
            "totalModCount": len(game_mods),
            "activeCountKnown": known_statuses > 0,
        })
    return {
        "sourceFile": str(snapshot.path) if snapshot is not None else "",
        "sourceKind": snapshot.kind if snapshot is not None else "in-memory",
        "modifiedAt": snapshot.modified_at.isoformat() if snapshot is not None else "",
        "ageHours": round(snapshot.age_seconds / 3600.0, 2) if snapshot is not None else 0.0,
        "activeGameId": active_game,
        "activeProfileId": active_profile,
        "games": games,
        "profiles": profiles,
    }
