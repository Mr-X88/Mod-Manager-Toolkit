"""Capture and restore profile-scoped saves and game INI settings.

MO2 keeps profile-specific data under ``profiles/<name>``. Vortex keeps profile
INI fragments under ``<user-data>/<game>/profiles/<profile-id>`` and, for games
that support profile saves, a profile-ID subfolder under the game's save root.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import ast
import copy
import importlib
from pathlib import Path, PurePosixPath
from typing import Any

from .plugin_order_adapters import (
    MORROWIND_BACKEND, MORROWIND_ORDER_MEMBER,
    apply_mo2_morrowind_filetime_order, build_morrowind_entries, decode_morrowind_order_payload,
    encode_morrowind_order_payload, normalize_morrowind_entries,
    parse_morrowind_ini_game_files, parse_morrowind_loadorder_text,
    plugin_backend_for_game, replace_morrowind_ini_game_files,
    vortex_loadorder_for_morrowind, vortex_profile_loadorder,
    read_safe_morrowind_ini,
)

PROFILE_DATA_EXTENSION = "transferBridge"
MO2_PRIORITY_MEMBER = "profile-data/mo2-priority/snapshot.json"
MO2_PRIORITY_RELATIVE_PATH = PurePosixPath("mvtb/mo2-priority.json")

_GAME_DOCUMENTS_NAMES: dict[str, tuple[str, ...]] = {
    "skyrimse": ("Skyrim Special Edition", "SkyrimSE"),
    "skyrimspecialedition": ("Skyrim Special Edition", "SkyrimSE"),
    "skyrimvr": ("Skyrim VR", "SkyrimVR"),
    "skyrim": ("Skyrim",),
    "fallout4": ("Fallout4", "Fallout 4"),
    "fallout4vr": ("Fallout4", "Fallout 4 VR"),
    "falloutnv": ("FalloutNV", "Fallout New Vegas"),
    "fallout3": ("Fallout3", "Fallout 3"),
    "oblivion": ("Oblivion",),
    "starfield": ("Starfield",),
}

def _truth(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in {"1", "true", "yes", "on"}


def _read_profile_ini(profile_dir: Path) -> configparser.ConfigParser:
    """Read profile settings without silently replacing unreadable settings by defaults."""
    parser = configparser.ConfigParser(interpolation=None)
    settings_path = profile_dir / "settings.ini"
    if settings_path.exists():
        if not _is_safe_file(settings_path):
            raise ValueError(f"MO2 profile settings file is not a regular, safe file: {settings_path}")
        try:
            with settings_path.open("r", encoding="utf-8-sig") as handle:
                parser.read_file(handle)
        except (OSError, UnicodeError, configparser.Error) as exc:
            raise ValueError(f"Could not read profile settings file completely: {settings_path}: {exc}") from exc
    return parser


def _is_safe_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISREG(info.st_mode) and not path.is_symlink() and not (
        getattr(info, "st_file_attributes", 0) & reparse_flag
    )


def _is_reparse_path(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return path.is_symlink() or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _collect_files(
    root: Path, member_prefix: str, logger: logging.Logger,
    include_filter: Any | None = None,
) -> tuple[dict[str, bytes], list[str]]:
    """Collect every selected regular file or abort rather than silently omit it."""
    collected: dict[str, bytes] = {}
    names: list[str] = []
    if not root.exists():
        return collected, names
    if not root.is_dir() or _is_reparse_path(root):
        raise ValueError(f"Selected profile data root is not a safe directory: {root}")

    def on_walk_error(exc: OSError) -> None:
        raise OSError(f"Could not fully scan selected profile data under {root}: {exc}") from exc

    for current, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=on_walk_error):
        current_path = Path(current)
        for directory in list(dirs):
            child = current_path / directory
            if _is_reparse_path(child):
                raise ValueError(f"Selected profile data contains a symlink/reparse directory; export aborted to avoid missing files: {child}")
        dirs[:] = sorted(dirs, key=str.casefold)
        for filename in sorted(files, key=str.casefold):
            file_path = current_path / filename
            if include_filter is not None and not include_filter(file_path):
                continue
            if not _is_safe_file(file_path):
                raise ValueError(f"Selected profile data contains a non-regular or inaccessible file: {file_path}")
            relative = file_path.relative_to(root).as_posix()
            pure = PurePosixPath(relative)
            if pure.is_absolute() or ".." in pure.parts or "\\" in relative or ":" in pure.parts[0]:
                raise ValueError(f"Selected profile data contains an unsafe relative path: {file_path}")
            member = f"{member_prefix.rstrip('/')}/{relative}"
            if member in collected:
                raise ValueError(f"Duplicate profile data package member: {member}")
            try:
                payload = file_path.read_bytes()
            except OSError as exc:
                logger.exception("Could not read selected profile data file: %s", file_path)
                raise OSError(f"Could not read selected profile data file; export aborted: {file_path}: {exc}") from exc
            collected[member] = payload
            names.append(member)
    return collected, sorted(names, key=str.casefold)


def _collect_top_level_game_inis(profile_dir: Path, logger: logging.Logger) -> dict[str, bytes]:
    """Collect MO2 profile-root game INIs; a failed read must fail the export."""
    result: dict[str, bytes] = {}
    if not profile_dir.exists():
        return result
    if not profile_dir.is_dir() or _is_reparse_path(profile_dir):
        raise ValueError(f"MO2 profile folder is not a safe directory: {profile_dir}")
    for path in sorted(profile_dir.iterdir(), key=lambda item: item.name.casefold()):
        if path.name.casefold() == "settings.ini" or path.suffix.casefold() != ".ini":
            continue
        if not _is_safe_file(path):
            raise ValueError(f"Selected MO2 game INI is not a regular, safe file: {path}")
        member = f"profile-data/game-settings/{path.name}"
        try:
            result[member] = path.read_bytes()
        except OSError as exc:
            logger.exception("Could not read selected MO2 game settings file: %s", path)
            raise OSError(f"Could not read selected MO2 game settings file; export aborted: {path}: {exc}") from exc
    return result




def _member_relative(member: Any, prefix: str) -> PurePosixPath:
    if not isinstance(member, str) or not member.startswith(prefix + "/"):
        raise ValueError(f"Invalid profile-data member path (expected {prefix}/...): {member!r}")
    if "\\" in member:
        raise ValueError(f"Invalid profile-data member path: {member!r}")
    pure = PurePosixPath(member)
    if pure.is_absolute() or ".." in pure.parts or not pure.parts or ":" in pure.parts[0]:
        raise ValueError(f"Unsafe profile-data member path: {member!r}")
    prefix_parts = PurePosixPath(prefix).parts
    if pure.parts[:len(prefix_parts)] != prefix_parts:
        raise ValueError(f"Invalid profile-data member prefix: {member!r}")
    relative = PurePosixPath(*pure.parts[len(prefix_parts):])
    if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
        raise ValueError(f"Unsafe profile-data member path: {member!r}")
    return relative


def validate_profile_payload_members(
    profile: dict[str, Any], members: dict[str, bytes], selection: dict[str, bool],
) -> dict[str, list[tuple[str, PurePosixPath]]]:
    """Validate every selected save/INI entry before an importer writes anything."""
    meta = profile_data_metadata(profile)
    specs = (
        ("save_games", "localSaves", "saveFiles", "profile-data/saves", False),
        ("game_settings", "localSettings", "gameSettingsFiles", "profile-data/game-settings", True),
    )
    validated: dict[str, list[tuple[str, PurePosixPath]]] = {
        "save_games": [], "game_settings": [], "plugin_order": [], "mo2_priority": [],
    }
    for selection_key, enabled_key, list_key, prefix, require_ini in specs:
        if not selection.get(selection_key, True):
            continue
        enabled = _truth(meta.get(enabled_key))
        raw_list = meta.get(list_key, [])
        if not isinstance(raw_list, list):
            raise ValueError(f"Profile bundle field {list_key} is not a list.")
        if enabled and list_key not in meta:
            raise ValueError(f"Profile bundle is missing {list_key}; refusing an incomplete import.")
        seen_members: set[str] = set()
        seen_targets: set[str] = set()
        for member in raw_list:
            relative = _member_relative(member, prefix)
            marker = str(relative).casefold()
            if member in seen_members or marker in seen_targets:
                raise ValueError(f"Duplicate profile-data destination in {list_key}: {member}")
            seen_members.add(member)
            seen_targets.add(marker)
            if require_ini and (relative.suffix.casefold() != ".ini" or relative.name.casefold() == "settings.ini"):
                raise ValueError(f"Profile game-settings member is not a permitted game INI: {member}")
            if member not in members:
                raise ValueError(f"Selected profile data is missing from the bundle: {member}")
            if not isinstance(members[member], (bytes, bytearray)):
                raise ValueError(f"Selected profile data has an invalid payload type: {member}")
            validated[selection_key].append((member, relative))
        if raw_list and not enabled:
            raise ValueError(f"Profile bundle lists {list_key} but {enabled_key} is disabled.")
        # Do not silently ignore extra package members with the selected prefix.
        declared = set(raw_list)
        extras = [name for name in members if isinstance(name, str) and name.startswith(prefix + "/") and name not in declared]
        if extras:
            raise ValueError(f"Profile bundle contains unlisted {selection_key} payload files: {', '.join(sorted(extras)[:5])}")

    plugin_prefix = "profile-data/plugin-order"
    raw_plugin_files = meta.get("pluginOrderFiles", [])
    if not isinstance(raw_plugin_files, list):
        raise ValueError("Profile bundle field pluginOrderFiles is not a list.")
    if selection.get("plugin_order", True):
        seen_members: set[str] = set()
        seen_names: set[str] = set()
        for member in raw_plugin_files:
            relative = _member_relative(member, plugin_prefix)
            if len(relative.parts) != 1 or relative.name.casefold() not in {"plugins.txt", "loadorder.txt", "morrowind-loadorder.json"}:
                raise ValueError(f"Unsupported Vortex profile plugin-order file: {member}")
            name_key = relative.name.casefold()
            if member in seen_members or name_key in seen_names:
                raise ValueError(f"Duplicate profile plugin-order destination: {member}")
            seen_members.add(member)
            seen_names.add(name_key)
            if member not in members:
                raise ValueError(f"Selected profile plugin-order file is missing from the bundle: {member}")
            if not isinstance(members[member], (bytes, bytearray)):
                raise ValueError(f"Selected profile plugin-order payload has an invalid type: {member}")
            validated["plugin_order"].append((member, relative))
    elif raw_plugin_files:
        raise ValueError("Profile bundle lists pluginOrderFiles but plugin_order is disabled.")
    declared_plugin_files = set(raw_plugin_files)
    # A Collection package still contains the files of an option that was
    # switched off for the import; they are simply not used.
    extra_plugin_files = [
        name for name in members
        if selection.get("plugin_order", True) and isinstance(name, str) and name.startswith(plugin_prefix + "/") and name not in declared_plugin_files
    ]
    if extra_plugin_files:
        raise ValueError(
            "Profile bundle contains unlisted plugin-order payload files: "
            + ", ".join(sorted(extra_plugin_files)[:5])
        )

    raw_priority_files = meta.get("mo2PriorityFiles", [])
    if not isinstance(raw_priority_files, list):
        raise ValueError("Profile bundle field mo2PriorityFiles is not a list.")
    priority_prefix = "profile-data/mo2-priority"
    if selection.get("profile_membership", True):
        if len(raw_priority_files) > 1:
            raise ValueError("Profile bundle declares more than one MO2 priority snapshot.")
        for member in raw_priority_files:
            relative = _member_relative(member, priority_prefix)
            if relative.as_posix() != "snapshot.json":
                raise ValueError(f"Unsupported MO2 priority snapshot location: {member}")
            if member not in members or not isinstance(members[member], (bytes, bytearray)):
                raise ValueError(f"Selected MO2 priority snapshot is missing or invalid: {member}")
            if read_mo2_priority_snapshot(bytes(members[member])) is None:
                raise ValueError(f"Selected MO2 priority snapshot failed schema validation: {member}")
            validated["mo2_priority"].append((member, relative))
    elif raw_priority_files:
        raise ValueError("Profile bundle lists MO2 priority data but profile_membership is disabled.")
    declared_priority_files = set(raw_priority_files)
    extra_priority_files = [name for name in members
                            if selection.get("profile_membership", True) and isinstance(name, str)
                            and name.startswith(priority_prefix + "/") and name not in declared_priority_files]
    if extra_priority_files:
        raise ValueError("Profile bundle contains unlisted MO2 priority data: " + ", ".join(sorted(extra_priority_files)[:5]))
    return validated


def _write_new_file(target: Path, payload: bytes, boundary: Path) -> None:
    """Write a profile payload without overwriting files or traversing reparse points."""
    boundary = boundary.resolve()
    parent = target.parent
    chain: list[Path] = []
    while True:
        chain.append(parent)
        if parent == boundary:
            break
        if parent.parent == parent:
            raise ValueError(f"Profile-data destination escaped its root: {target}")
        parent = parent.parent
    for directory in reversed(chain):
        if directory.exists() and _is_reparse_path(directory):
            raise ValueError(f"Profile-data destination contains a symlink/reparse directory: {directory}")
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Refusing to overwrite existing profile data file: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("xb") as handle:
            handle.write(payload)
    except FileExistsError:
        raise FileExistsError(f"Refusing to overwrite existing profile data file: {target}")


def _build_mo2_priority_snapshot(profile_dir: Path, game_id: str, logger: logging.Logger,
                                 profile_name: str | None = None) -> tuple[bytes, dict[str, Any]]:
    """Capture the complete native MO2 modlist order and activation flags.

    MO2 stores modlist.txt in reverse visible left-pane order. ``sourceOrderIndex``
    is the raw file order; ``paneOrderIndex`` is the normalized numeric priority
    (zero at the top, increasing toward the bottom/winner). Disabled and foreign
    entries are retained so the relative positions remain verifiable.
    """
    modlist = profile_dir / "modlist.txt"
    if not _is_safe_file(modlist):
        raise ValueError(f"MO2 profile modlist.txt is not a regular, safe file: {modlist}")
    raw = modlist.read_bytes()
    decoded = raw.decode("utf-8-sig", errors="replace")
    entries: list[dict[str, Any]] = []
    for line_index, raw_line in enumerate(decoded.splitlines()):
        # Only the single leading MO2 activation marker is metadata. Preserve
        # every character of the actual mod/separator name after that marker.
        line = raw_line.rstrip("\r\n")
        left = line.lstrip()
        if not left or left.startswith("#"):
            continue
        marker = left[0] if left[0] in "+-*" else "+"
        name = left[1:] if left[0] in "+-*" else left
        if not name:
            continue
        entries.append({
            "name": name,
            "marker": marker,
            "enabled": marker == "+",
            "sourceOrderIndex": len(entries),
            "sourceLineIndex": line_index,
            "kind": (
                "foreign" if marker == "*"
                else ("separator" if name.casefold().endswith("_separator") else "mod")
            ),
        })
    entry_count = len(entries)
    for entry in entries:
        entry["paneOrderIndex"] = entry_count - 1 - int(entry["sourceOrderIndex"])
    file_hash = hashlib.sha256(raw).hexdigest()
    snapshot_profile_name = str(profile_name or profile_dir.name)
    identity = f"{str(game_id or '').casefold()}\0{snapshot_profile_name.casefold()}\0{file_hash}"
    snapshot_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    snapshot = {
        "schemaVersion": 2,
        "manager": "mo2",
        "gameId": str(game_id or ""),
        "sourceProfile": snapshot_profile_name,
        "snapshotId": snapshot_id,
        "sourceFile": "modlist.txt",
        "sourceFileSha256": file_hash,
        "orderSemantics": "mo2_modlist_file_order_reversed_from_left_pane",
        "entryCount": len(entries),
        "entries": entries,
    }
    payload = (json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    logger.info("Captured MO2 profile mod priority snapshot: profile=%s entries=%d active=%d disabled=%d foreign=%d snapshot=%s",
                snapshot_profile_name, len(entries),
                sum(1 for entry in entries if entry["marker"] == "+"),
                sum(1 for entry in entries if entry["marker"] == "-"),
                sum(1 for entry in entries if entry["marker"] == "*"), snapshot_id[:12])
    return payload, snapshot


def _persist_mo2_priority_snapshot(profile_dir: Path, payload: bytes, logger: logging.Logger) -> bool:
    """Atomically persist the Bridge's verified copy of a profile's native MO2 order.

    ``modlist.txt`` remains MO2's authoritative priority store. This sidecar is a
    profile-scoped historical snapshot used when the profile is later moved to
    Vortex and back, and is therefore included in profile-data backups.
    """
    profile_dir = Path(profile_dir)
    if not profile_dir.is_dir() or _is_reparse_path(profile_dir):
        raise ValueError(f"MO2 profile directory is not a safe directory: {profile_dir}")
    sidecar_dir = profile_dir / "mvtb"
    if sidecar_dir.exists() or sidecar_dir.is_symlink():
        if not sidecar_dir.is_dir() or _is_reparse_path(sidecar_dir):
            raise ValueError(f"MO2 priority sidecar directory is not a safe directory: {sidecar_dir}")
    else:
        sidecar_dir.mkdir(parents=False, exist_ok=False)
    target = sidecar_dir / "mo2-priority.json"
    if target.exists() or target.is_symlink():
        if not _is_safe_file(target):
            raise ValueError(f"MO2 priority sidecar is not a regular, safe file: {target}")
        try:
            if target.read_bytes() == payload:
                return False
        except OSError as exc:
            raise OSError(f"Could not read existing MO2 priority sidecar: {target}: {exc}") from exc
    fd, temporary_name = tempfile.mkstemp(prefix=".mo2-priority-", suffix=".tmp", dir=sidecar_dir)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    logger.info("Persisted MO2 profile priority snapshot beside the native modlist: %s", target)
    return True


def read_mo2_priority_snapshot(payload: bytes) -> dict[str, Any] | None:
    """Validate a stored MO2 priority snapshot without trusting its contents."""
    try:
        if not isinstance(payload, (bytes, bytearray)) or len(payload) > 8 * 1024 * 1024:
            return None
        value = json.loads(bytes(payload).decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if (not isinstance(value, dict) or value.get("schemaVersion") != 2
            or value.get("manager") != "mo2"
            or value.get("orderSemantics") != "mo2_modlist_file_order_reversed_from_left_pane"):
        return None
    if not isinstance(value.get("snapshotId"), str) or not re.fullmatch(r"[0-9a-f]{64}", value["snapshotId"]):
        return None
    source_profile = value.get("sourceProfile")
    game_id = value.get("gameId")
    source_hash = value.get("sourceFileSha256")
    if (not isinstance(source_profile, str) or not source_profile.strip()
            or not isinstance(game_id, str)
            or not isinstance(source_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", source_hash)):
        return None
    expected_id = hashlib.sha256(
        f"{game_id.casefold()}\0{source_profile.casefold()}\0{source_hash}".encode("utf-8")
    ).hexdigest()
    if expected_id != value["snapshotId"]:
        return None
    entries = value.get("entries")
    if not isinstance(entries, list) or len(entries) > 200000:
        return None
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return None
        name = entry.get("name")
        marker = entry.get("marker")
        if not isinstance(name, str) or not name.strip() or marker not in {"+", "-", "*"}:
            return None
        if entry.get("sourceOrderIndex") != index:
            return None
        expected_pane_order = len(entries) - 1 - index
        pane_order = entry.get("paneOrderIndex")
        if (not isinstance(pane_order, int) or isinstance(pane_order, bool)
                or pane_order != expected_pane_order):
            return None
        if not isinstance(entry.get("sourceLineIndex"), int) or isinstance(entry.get("sourceLineIndex"), bool) or entry["sourceLineIndex"] < 0:
            return None
        if entry.get("enabled") is not (marker == "+"):
            return None
        expected_kind = (
            "foreign" if marker == "*"
            else ("separator" if name.casefold().endswith("_separator") else "mod")
        )
        if entry.get("kind") != expected_kind:
            return None
        key = name.casefold()
        if key in seen:
            return None
        seen.add(key)
    if value.get("entryCount") != len(entries):
        return None
    return value


def capture_mo2_profile_payload(profile_dir: Path, game_id: str,
                                selection: dict[str, bool],
                                logger: logging.Logger, *,
                                game_root: Path | None = None) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Capture only profile-local MO2 saves/INIs selected by the user."""
    parser = _read_profile_ini(profile_dir)
    general = parser["General"] if parser.has_section("General") else {}
    source_local_saves = _truth(general.get("LocalSaves", "false"))
    source_local_settings = _truth(general.get("LocalSettings", "false"))
    local_saves = source_local_saves
    local_settings = source_local_settings
    save_files: dict[str, bytes] = {}
    game_files: dict[str, bytes] = {}
    plugin_files: dict[str, bytes] = {}
    priority_files: dict[str, bytes] = {}
    priority_snapshot: dict[str, Any] | None = None
    if selection.get("profile_membership", True):
        priority_payload, priority_snapshot = _build_mo2_priority_snapshot(profile_dir, game_id, logger)
        priority_files[MO2_PRIORITY_MEMBER] = priority_payload
        try:
            _persist_mo2_priority_snapshot(profile_dir, priority_payload, logger)
        except (OSError, ValueError) as exc:
            # The complete snapshot still travels inside the verified bundle;
            # failure to maintain the local cache must not corrupt or block it.
            logger.warning("Could not persist MO2 profile priority sidecar locally; it remains included in the transfer package: %s", exc)
    else:
        logger.info("MO2 profile priority snapshot excluded because profile membership was not selected: %s", profile_dir.name)

    # Standard Bethesda titles use profile-local plugins.txt/loadorder.txt.
    # Morrowind has its own model: the complete order is MO2's profile
    # loadorder.txt; activation is the [Game Files] section of the effective
    # Morrowind.ini (profile-local when LocalSettings is enabled, otherwise
    # from the explicitly resolved game root). Never infer activation when
    # neither source is available.
    is_morrowind = str(game_id or "").strip().casefold() == "morrowind"
    plugin_order_unsupported_reason = None
    if selection.get("plugin_order", True) and is_morrowind:
        loadorder_path = profile_dir / "loadorder.txt"
        order_names: list[str] = []
        if loadorder_path.exists():
            if not _is_safe_file(loadorder_path):
                raise ValueError(f"MO2 Morrowind loadorder.txt is not a regular, safe file: {loadorder_path}")
            try:
                order_names = parse_morrowind_loadorder_text(loadorder_path.read_bytes())
            except (OSError, ValueError) as exc:
                raise ValueError(f"Could not read the selected MO2 Morrowind loadorder completely: {exc}") from exc
        else:
            logger.warning("MO2 Morrowind profile has no loadorder.txt; full plugin order is unavailable: %s", profile_dir)

        ini_path = profile_dir / "Morrowind.ini" if local_settings else None
        if ini_path is None and game_root is not None:
            ini_path = Path(game_root).expanduser() / "Morrowind.ini"
        elif ini_path is None:
            # A profile may contain a private INI even if an old settings.ini
            # flag is stale. Treat the actual profile-owned file as stronger
            # evidence, just as the generic game-settings capture does.
            candidate = profile_dir / "Morrowind.ini"
            if candidate.exists():
                ini_path = candidate
        ini_payload = read_safe_morrowind_ini(ini_path) if ini_path is not None else None
        active_names: list[str] | None = None
        if ini_payload is not None:
            active_names = parse_morrowind_ini_game_files(ini_payload)
            if not local_settings:
                # The source INI was global, but the portable target profile
                # will receive its own copy so its activation remains isolated.
                local_settings = True
                logger.info("Captured MO2 Morrowind game-root Morrowind.ini and will restore it as profile-local settings.")
        if order_names:
            entries = build_morrowind_entries(order_names, active_names)
            plugin_files[MORROWIND_ORDER_MEMBER] = encode_morrowind_order_payload(
                entries, source=("mo2_profile_loadorder+profile_ini" if active_names is not None
                                 else "mo2_profile_loadorder_activation_unknown"),
                game_ini_payload=(ini_payload if selection.get("game_settings", True) else None),
            )
            logger.info(
                "Captured MO2 Morrowind plugin order: entries=%d activation=%s order_source=profile/loadorder.txt ini=%s",
                len(entries), "known" if active_names is not None else "unknown", str(ini_path) if ini_path else "unavailable",
            )
        if not order_names:
            plugin_order_unsupported_reason = (
                "Morrowind plugin order could not be captured because the selected MO2 profile has no readable "
                "loadorder.txt. MMT will not infer the virtual plugin order from physical mod folders."
            )
        elif active_names is None:
            plugin_order_unsupported_reason = (
                "Morrowind plugin order was captured, but activation remains unknown because the effective "
                "Morrowind.ini [Game Files] could not be resolved. Enable MO2 LocalSettings or provide the "
                "selected game's installation directory to the source export."
            )
    elif selection.get("plugin_order", True):
        for filename in ("plugins.txt", "loadorder.txt"):
            file_path = profile_dir / filename
            if not file_path.exists():
                continue
            if not _is_safe_file(file_path):
                raise ValueError(
                    f"MO2 profile plugin-order file is not a regular, safe file: {file_path}"
                )
            try:
                payload = file_path.read_bytes()
            except OSError as exc:
                raise OSError(f"Could not read MO2 profile plugin-order file: {file_path}: {exc}") from exc
            member = f"profile-data/plugin-order/{filename}"
            plugin_files[member] = payload
            logger.info(
                "Captured MO2 profile-specific plugin file: %s (%d bytes)",
                file_path, len(payload),
            )
        if not plugin_files:
            logger.warning(
                "No profile-specific plugins.txt/loadorder.txt files were found for MO2 profile %s; "
                "the profile manifest fallback will be used where available.",
                profile_dir.name,
            )
    else:
        logger.info("MO2 profile plugin order intentionally excluded by selection: %s", profile_dir.name)

    if selection.get("save_games", True):
        saves_dir = profile_dir / "saves"
        if saves_dir.is_dir():
            save_files, _ = _collect_files(saves_dir, "profile-data/saves", logger)
            # Some MO2 profiles contain their private saves directory even when
            # the legacy LocalSaves setting is missing or stale. Actual files in
            # profiles/<profile>/saves are stronger evidence than that stale flag.
            if save_files and not local_saves:
                local_saves = True
                logger.info(
                    "Detected profile-owned MO2 save files although LocalSaves was disabled/missing; "
                    "enabling the target profile's own-save feature (files=%d profile=%s)",
                    len(save_files), profile_dir.name,
                )
            else:
                logger.info("Captured MO2 profile save games: files=%d profile=%s local_flag=%s",
                            len(save_files), profile_dir.name, source_local_saves)
        else:
            logger.info("No profile-specific MO2 save directory to export: %s", profile_dir)

    if selection.get("game_settings", True):
        game_files = _collect_top_level_game_inis(profile_dir, logger)
        if is_morrowind:
            # The native Morrowind.ini is embedded in the dedicated adapter
            # sidecar so plugin activation travels with plugin_order selection,
            # independently of the general game-settings checkbox.
            game_files = {member: payload for member, payload in game_files.items()
                          if PurePosixPath(member).name.casefold() != "morrowind.ini"}
        if game_files and not local_settings:
            # Presence of profile-local game INIs proves that this profile has
            # its own settings, even if settings.ini has an outdated flag.
            local_settings = True
            logger.info(
                "Detected profile-owned game INIs although LocalSettings was disabled/missing; "
                "enabling the target profile's own-settings feature (files=%d profile=%s)",
                len(game_files), profile_dir.name,
            )
        else:
            logger.info("Captured MO2 profile-specific game INIs: files=%d profile=%s local_flag=%s",
                        len(game_files), profile_dir.name, source_local_settings)

    metadata = {
        "localSaves": bool(selection.get("save_games", True) and local_saves),
        "localSettings": bool(selection.get("game_settings", True) and local_settings),
        "saveFiles": sorted(save_files, key=str.casefold),
        "gameSettingsFiles": sorted(game_files, key=str.casefold),
        "pluginOrderFiles": sorted(plugin_files, key=str.casefold),
        "mo2PriorityFiles": sorted(priority_files, key=str.casefold),
        "mo2PrioritySnapshotId": priority_snapshot.get("snapshotId") if priority_snapshot else None,
        "pluginOrderBackend": plugin_backend_for_game(game_id),
    }
    if plugin_order_unsupported_reason:
        metadata["pluginOrderUnsupportedReason"] = plugin_order_unsupported_reason
    return metadata, {**plugin_files, **priority_files, **save_files, **game_files}


def _windows_documents_folder() -> Path | None:
    r"""Ask Windows for the actual Documents known-folder location.

    Documents is frequently redirected to OneDrive or another drive. Guessing
    ``%USERPROFILE%\Documents`` first can therefore miss Vortex's save tree.
    SHGetFolderPath(CSIDL_PERSONAL) returns the shell-resolved location.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        result = ctypes.windll.shell32.SHGetFolderPathW(None, 0x0005, None, 0, buffer)
        if result == 0 and buffer.value.strip():
            return Path(buffer.value.strip())
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    return None


def _registry_documents_folder() -> Path | None:
    """Read the user's redirected Documents path from Windows User Shell Folders."""
    if os.name != "nt":
        return None
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            raw, _value_type = winreg.QueryValueEx(key, "Personal")
        value = str(raw or "").strip().strip('"')
        if value:
            expanded = os.path.expandvars(value)
            return Path(expanded)
    except (OSError, ImportError, AttributeError, TypeError, ValueError):
        pass
    return None


def _documents_candidates() -> list[Path]:
    candidates: list[Path] = []
    # Prefer the actual Windows known-folder locations before conventional guesses.
    for resolver in (_windows_documents_folder, _registry_documents_folder):
        try:
            resolved = resolver()
        except Exception:
            resolved = None
        if resolved is not None:
            candidates.append(resolved)
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        candidates.append(Path(user_profile) / "Documents")
    home = Path.home()
    candidates.append(home / "Documents")
    for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = os.environ.get(key)
        if value:
            candidates.append(Path(os.path.expandvars(value)) / "Documents")
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        marker = os.path.normcase(os.path.abspath(str(candidate)))
        if marker not in seen:
            unique.append(candidate)
            seen.add(marker)
    return unique


def resolve_game_documents_dir(game_id: str, game_name: str | None = None) -> Path | None:
    """Find the known Windows ``Documents/My Games/<game>`` directory."""
    canonical = str(game_id or "").strip().casefold()
    names = list(_GAME_DOCUMENTS_NAMES.get(canonical, ()))
    if game_name:
        cleaned = str(game_name).strip()
        if cleaned and cleaned.casefold() not in {item.casefold() for item in names}:
            names.insert(0, cleaned)
    if not names:
        return None
    candidates: list[Path] = []
    for documents in _documents_candidates():
        for name in names:
            candidates.append(documents / "My Games" / name)
    # Prefer an existing game folder with a Saves directory, then any existing
    # folder. Returning a non-existing well-known path is safe for creating it.
    existing = [candidate for candidate in candidates if candidate.is_dir()]
    for candidate in existing:
        if (candidate / "Saves").is_dir():
            return candidate
    if existing:
        return existing[0]
    return candidates[0] if candidates else None


def _ini_local_save_paths(ini_path: Path) -> list[str]:
    """Extract SLocalSavePath from [General] without requiring a perfect INI."""
    try:
        if not ini_path.is_file() or _is_reparse_path(ini_path):
            return []
        lines = ini_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []
    section = ""
    values: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith((";", "#")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip().casefold()
            continue
        if section != "general" or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key.strip().casefold() == "slocalsavepath":
            value = value.split(";", 1)[0].split("#", 1)[0].strip().strip('"').strip("'")
            if value:
                values.append(value)
    return values


def _safe_relative_save_path(value: str) -> tuple[str, ...] | None:
    """Normalize an INI save path while rejecting absolute/traversal paths."""
    raw = str(value or "").strip()
    if not raw or raw.startswith(("\\", "//", "/")) or re.match(r"^[A-Za-z]:", raw):
        return None
    parts = tuple(part for part in raw.replace("\\", "/").split("/") if part not in ("", "."))
    if not parts or any(part == ".." or ":" in part for part in parts):
        return None
    return parts


def resolve_vortex_profile_save_dir(game_id: str, game_name: str | None,
                                    profile_id: str, *,
                                    profile_dir: Path | None = None,
                                    logger: logging.Logger | None = None) -> Path | None:
    """Resolve the profile-specific save folder using shell, profile and INI paths.

    The profile-id directory is the normal Vortex layout. Profile/global INI
    files can provide SLocalSavePath when a profile uses a customized folder.
    Windows redirected Documents locations are resolved through the shell API
    and registry before conventional path guesses are considered.
    """
    canonical = str(game_id or "").strip().casefold()
    names = list(_GAME_DOCUMENTS_NAMES.get(canonical, ()))
    if game_name:
        cleaned = str(game_name).strip()
        if cleaned and cleaned.casefold() not in {item.casefold() for item in names}:
            names.insert(0, cleaned)
    if not names:
        return None

    game_dirs: list[Path] = []
    for documents in _documents_candidates():
        for name in names:
            candidate = documents / "My Games" / name
            marker = os.path.normcase(os.path.abspath(str(candidate)))
            if all(os.path.normcase(os.path.abspath(str(existing))) != marker for existing in game_dirs):
                game_dirs.append(candidate)

    # Look for a profile-specific folder first, even if it lives under a
    # redirected Documents path that differs from USERPROFILE/Documents.
    candidates: list[Path] = [game_dir / "Saves" / profile_id for game_dir in game_dirs]

    # Only profile-local INIs can identify a profile-specific save location.
    # The currently deployed game-wide INI is shared by all profiles and often
    # contains the generic "Saves\" path; treating it as a target would write
    # imported saves into the user's shared save directory. Require the final
    # path component to be this Vortex profile ID before accepting an override.
    ini_sources: list[Path] = []
    if profile_dir is not None:
        try:
            if profile_dir.is_dir():
                ini_sources.extend(sorted(profile_dir.glob("*.ini"), key=lambda item: item.name.casefold()))
        except OSError as exc:
            if logger:
                logger.warning("Could not inspect Vortex profile INI files for SLocalSavePath: profile=%s error=%s", profile_dir, exc)
    seen_ini: set[str] = set()
    profile_id_key = str(profile_id or "").strip().casefold()
    for ini_path in ini_sources:
        ini_marker = os.path.normcase(os.path.abspath(str(ini_path)))
        if ini_marker in seen_ini:
            continue
        seen_ini.add(ini_marker)
        for value in _ini_local_save_paths(ini_path):
            parts = _safe_relative_save_path(value)
            if parts is None:
                if logger:
                    logger.warning("Ignored unsafe SLocalSavePath in Vortex profile INI: file=%s value=%r", ini_path, value)
                continue
            if not profile_id_key or parts[-1].casefold() != profile_id_key:
                if logger:
                    logger.info(
                        "Ignored non-profile-scoped SLocalSavePath in Vortex profile INI: file=%s value=%r profile_id=%s",
                        ini_path, value, profile_id,
                    )
                continue
            for game_dir in game_dirs:
                candidates.insert(0, game_dir.joinpath(*parts))

    # Prefer an actually existing directory, in candidate order. If none
    # exists, return the canonical profile-id path for a precise diagnostic.
    unique_candidates: list[Path] = []
    seen_paths: set[str] = set()
    for candidate in candidates:
        marker = os.path.normcase(os.path.abspath(str(candidate)))
        if marker not in seen_paths:
            seen_paths.add(marker)
            unique_candidates.append(candidate)
    for candidate in unique_candidates:
        if candidate.is_dir():
            if logger:
                logger.info("Resolved Vortex profile save directory: %s", candidate)
            return candidate
    if logger:
        logger.info(
            "No existing Vortex profile save folder found; candidate_paths=%s documents_candidates=%s",
            [str(path) for path in unique_candidates],
            [str(path) for path in _documents_candidates()],
        )
    return unique_candidates[0] if unique_candidates else None


def capture_vortex_profile_payload(user_data: Path, game_id: str, game_name: str,
                                   profile_id: str, features: dict[str, Any],
                                   selection: dict[str, bool],
                                   logger: logging.Logger,
                                   *, state: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Capture the selected Vortex profile's own plugin order, INIs and saves.

    For Bethesda games Vortex keeps profile-specific ``plugins.txt`` and
    ``loadorder.txt`` beside the profile's INI files. These are the actual
    profile files to transfer to MO2. The captured files remain the
    authoritative profile-specific plugin activation and load order.
    """
    profile_dir = user_data / game_id / "profiles" / profile_id
    source_local_saves = _truth(features.get("local_saves"))
    source_local_settings = _truth(features.get("local_game_settings"))
    local_saves = source_local_saves
    local_settings = source_local_settings
    save_files: dict[str, bytes] = {}
    game_files: dict[str, bytes] = {}
    plugin_files: dict[str, bytes] = {}
    priority_files: dict[str, bytes] = {}
    priority_snapshot_id: str | None = None
    if selection.get("profile_membership", True):
        priority_path = profile_dir / Path(*MO2_PRIORITY_RELATIVE_PATH.parts)
        if priority_path.exists():
            if not _is_safe_file(priority_path):
                raise ValueError(f"Vortex profile MO2-priority snapshot is not a regular, safe file: {priority_path}")
            payload = priority_path.read_bytes()
            parsed_snapshot = read_mo2_priority_snapshot(payload)
            if parsed_snapshot is None:
                logger.warning("Ignoring invalid MO2 priority snapshot in Vortex profile: %s", priority_path)
            else:
                priority_files[MO2_PRIORITY_MEMBER] = payload
                priority_snapshot_id = str(parsed_snapshot["snapshotId"])
                logger.info("Captured preserved MO2 priority snapshot from Vortex profile: profile=%s entries=%d snapshot=%s",
                            profile_id, len(parsed_snapshot.get("entries", [])), priority_snapshot_id[:12])
    if selection.get("plugin_order", True):
        implicit_plugin_names, implicit_plugin_source = _vortex_implicit_plugin_names(
            state, game_id, logger,
        )
    else:
        implicit_plugin_names, implicit_plugin_source = [], "not_selected"

    is_morrowind = str(game_id or "").strip().casefold() == "morrowind"
    plugin_order_unsupported_reason = None
    morrowind_game_settings_unsupported_reason = None
    if selection.get("plugin_order", True) and is_morrowind:
        profile_loadorder = vortex_profile_loadorder(state, profile_id)
        if profile_loadorder is None:
            plugin_order_unsupported_reason = (
                "The selected Vortex Morrowind profile has no readable persistent.loadOrder[profileId] "
                "record. MMT will not substitute the active profile's Morrowind.ini or generic profile files."
            )
            logger.warning("Vortex Morrowind profile order is unavailable for profileId=%s", profile_id)
        else:
            entries = normalize_morrowind_entries(profile_loadorder)
            activation_known = all(isinstance(item.get("enabled"), bool) for item in entries)
            base_ini: bytes | None = None
            game_root: Path | None = None
            try:
                from .root_injector import resolve_vortex_game_root
                game_root = resolve_vortex_game_root(state or {}, game_id)
                if game_root is not None:
                    base_ini = read_safe_morrowind_ini(game_root / "Morrowind.ini")
            except (OSError, ValueError) as exc:
                logger.warning("Could not read the Vortex Morrowind game INI; a Game Files-only profile INI will be generated: %s", exc)
            # Keep the actual source INI as the optional game-settings payload.
            # Do not synthesize a Game-Files-only INI when the Vortex game root
            # cannot be read; the target needs a complete INI base to preserve
            # unrelated settings when it materializes activation.
            plugin_files[MORROWIND_ORDER_MEMBER] = encode_morrowind_order_payload(
                entries, source="vortex_persistent.loadOrder[profileId]",
                game_ini_payload=(base_ini if selection.get("game_settings", True) else None),
            )
            logger.info(
                "Captured Vortex Morrowind profile load order from Redux state: profileId=%s entries=%d activation=%s game_ini_base=%s",
                profile_id, len(entries), "known" if activation_known else "unknown",
                "game_root/Morrowind.ini" if base_ini is not None else "unavailable",
            )
            if not activation_known:
                plugin_order_unsupported_reason = (
                    "The selected Vortex Morrowind profile order was captured, but at least one entry has no "
                    "boolean enabled state. Activation was not inferred."
                )
            elif base_ini is None and selection.get("game_settings", True):
                morrowind_game_settings_unsupported_reason = (
                    "The selected Vortex profile's Redux load order contains activation states, but the game-root "
                    "Morrowind.ini could not be read for the optional game-settings payload. The plugin activation "
                    "states remain available in the adapter sidecar; no partial INI was generated."
                )
                logger.warning("Vortex Morrowind game settings were not captured because the game-root Morrowind.ini was unavailable; plugin activation remains in the selected profile Redux array.")
    elif selection.get("plugin_order", True):
        from .vortex_plugin_lists import current_plugin_folder

        plugin_folder = current_plugin_folder(user_data, profile_dir, logger)
        for filename in ("plugins.txt", "loadorder.txt"):
            file_path = plugin_folder / filename
            if not file_path.exists():
                continue
            if not _is_safe_file(file_path):
                raise ValueError(
                    f"Vortex profile plugin-order file is not a regular, safe file: {file_path}"
                )
            try:
                payload = file_path.read_bytes()
            except OSError as exc:
                raise OSError(f"Could not read Vortex profile plugin-order file: {file_path}: {exc}") from exc
            member = f"profile-data/plugin-order/{filename}"
            plugin_files[member] = payload
            logger.info(
                "Captured Vortex profile-specific plugin file: %s (%d bytes)",
                file_path, len(payload),
            )
        if not plugin_files:
            logger.warning(
                "No profile-specific plugins.txt/loadorder.txt files were found for Vortex profile %s at %s; "
                "the importer may use plugin order embedded in the selected state snapshot if available.",
                profile_id, profile_dir,
            )
    else:
        logger.info("Vortex profile plugin order intentionally excluded by selection: %s", profile_id)

    if selection.get("save_games", True):
        save_dir = resolve_vortex_profile_save_dir(
            game_id, game_name, profile_id, profile_dir=profile_dir, logger=logger,
        )
        if save_dir and save_dir.is_dir():
            save_files, _ = _collect_files(save_dir, "profile-data/saves", logger)
            if save_files and not local_saves:
                local_saves = True
                logger.info(
                    "Detected Vortex profile save files although local_saves was disabled/missing; "
                    "enabling the target profile's own-save feature (files=%d profile=%s)",
                    len(save_files), profile_id,
                )
            else:
                logger.info("Captured Vortex profile-specific save games: files=%d folder=%s local_flag=%s",
                            len(save_files), save_dir, source_local_saves)
        elif local_saves:
            # A profile may have local saves enabled before its first save is
            # created. The absence of the profile-specific folder is therefore
            # informational and must not turn an otherwise successful transfer
            # into completed_with_warnings. Never substitute the shared/global
            # Saves folder, because that could mix saves from another profile.
            logger.info(
                "Vortex profile has local_saves enabled, but no existing profile-specific save directory was found; "
                "no profile save files were captured and the shared/global Saves folder was not substituted "
                "(game=%s profile=%s expected_path=%s)",
                game_id, profile_id, save_dir,
            )

    if selection.get("game_settings", True):
        game_files, _ = _collect_files(
            profile_dir, "profile-data/game-settings", logger,
            include_filter=lambda path: path.suffix.casefold() == ".ini" and path.name.casefold() != "settings.ini",
        )
        if game_files and not local_settings:
            local_settings = True
            logger.info(
                "Detected Vortex profile game INIs although local_game_settings was disabled/missing; "
                "enabling the target profile's own-settings feature (files=%d profile=%s)",
                len(game_files), profile_id,
            )
        else:
            logger.info("Captured Vortex profile-specific game INIs: files=%d folder=%s local_flag=%s",
                        len(game_files), profile_dir, source_local_settings)

    metadata = {
        "localSaves": bool(selection.get("save_games", True) and local_saves),
        "localSettings": bool(selection.get("game_settings", True) and local_settings),
        "saveFiles": sorted(save_files, key=str.casefold),
        "gameSettingsFiles": sorted(game_files, key=str.casefold),
        "pluginOrderFiles": sorted(plugin_files, key=str.casefold),
        "mo2PriorityFiles": sorted(priority_files, key=str.casefold),
        "mo2PrioritySnapshotId": priority_snapshot_id,
        "implicitPluginNames": implicit_plugin_names,
        "pluginOrderBackend": plugin_backend_for_game(game_id),
    }
    if plugin_order_unsupported_reason:
        metadata["pluginOrderUnsupportedReason"] = plugin_order_unsupported_reason
    if morrowind_game_settings_unsupported_reason:
        metadata["gameSettingsUnsupportedReason"] = morrowind_game_settings_unsupported_reason
    return metadata, {**plugin_files, **priority_files, **save_files, **game_files}


def profile_data_metadata(profile: dict[str, Any]) -> dict[str, Any]:
    extensions = profile.get("extensions") if isinstance(profile.get("extensions"), dict) else {}
    bridge = extensions.get(PROFILE_DATA_EXTENSION) if isinstance(extensions.get(PROFILE_DATA_EXTENSION), dict) else {}
    data = bridge.get("profileData") if isinstance(bridge.get("profileData"), dict) else {}
    return data


def apply_profile_data_selection(profile: dict[str, Any], selection: dict[str, bool]) -> None:
    data = profile_data_metadata(profile)
    if not selection.get("save_games", True):
        data["localSaves"] = False
        data["saveFiles"] = []
    if not selection.get("game_settings", True):
        data["localSettings"] = False
        data["gameSettingsFiles"] = []
    if not selection.get("profile_membership", True):
        data["mo2PriorityFiles"] = []
        data["mo2PrioritySnapshotId"] = None


_BETHESDA_PLUGIN_SUFFIXES = (".esm", ".esp", ".esl")

# Plugins that the Skyrim engine loads as fixed primary masters. Vortex
# intentionally omits these from plugins.txt; their absence is not a disabled
# state. Creation Club entries are discovered from the selected game's .ccc.
_VORTEX_IMPLICIT_PRIMARY_PLUGINS: dict[str, tuple[str, ...]] = {
    "skyrim": ("Skyrim.esm", "Update.esm", "Dawnguard.esm", "HearthFires.esm", "Dragonborn.esm"),
    "skyrimse": ("Skyrim.esm", "Update.esm", "Dawnguard.esm", "HearthFires.esm", "Dragonborn.esm"),
    "skyrimspecialedition": ("Skyrim.esm", "Update.esm", "Dawnguard.esm", "HearthFires.esm", "Dragonborn.esm"),
    "skyrimvr": ("Skyrim.esm", "SkyrimVR.esm", "Update.esm", "Dawnguard.esm", "HearthFires.esm", "Dragonborn.esm"),
}
_VORTEX_CCC_FILENAMES: dict[str, str] = {
    "skyrimse": "Skyrim.ccc",
    "skyrimspecialedition": "Skyrim.ccc",
}


def _vortex_implicit_plugin_names(
    state: dict[str, Any] | None,
    game_id: str,
    logger: logging.Logger | None = None,
) -> tuple[list[str], str]:
    """Return engine-managed Skyrim masters/CC plugins omitted by Vortex plugins.txt.

    The .ccc file is read from Vortex's registered game installation, not guessed
    from filenames or a broad ``cc*`` prefix. Only names later present in the
    selected profile's loadorder participate in the actual transfer.
    """
    key = str(game_id or "").strip().casefold()
    names = list(_VORTEX_IMPLICIT_PRIMARY_PLUGINS.get(key, ()))
    sources = ["game_primary_plugins"] if names else []
    ccc_name = _VORTEX_CCC_FILENAMES.get(key)
    if not ccc_name:
        return names, "+".join(sources) if sources else "none"

    root = state if isinstance(state, dict) else {}
    settings = root.get("settings") if isinstance(root.get("settings"), dict) else {}
    game_mode = settings.get("gameMode") if isinstance(settings.get("gameMode"), dict) else {}
    discovered = game_mode.get("discovered") if isinstance(game_mode.get("discovered"), dict) else {}
    entry = discovered.get(game_id) if isinstance(discovered.get(game_id), dict) else {}
    if not entry:
        for discovered_id, candidate in discovered.items():
            if not isinstance(candidate, dict):
                continue
            domain = str(candidate.get("domainName") or candidate.get("domain") or "").strip().casefold()
            if str(discovered_id).casefold() == key or domain == key:
                entry = candidate
                break
    raw_path = None
    if isinstance(entry, dict):
        for field in ("path", "gamePath", "installPath"):
            candidate_path = entry.get(field)
            if isinstance(candidate_path, str) and candidate_path.strip():
                candidate = Path(os.path.expandvars(candidate_path)).expanduser()
                if candidate.is_dir():
                    raw_path = candidate
                    break
    game_path = raw_path if isinstance(raw_path, Path) else None
    if game_path is None:
        if logger:
            logger.info(
                "Could not resolve the selected Vortex game install path for %s; only fixed primary plugins will be treated as engine-managed",
                game_id,
            )
        return names, "+".join(sources) if sources else "none"

    ccc_path = game_path / ccc_name
    if not ccc_path.exists():
        if logger:
            logger.info("No %s found in the selected game directory; no Creation Club plugins were inferred", ccc_name)
        return names, "+".join(sources) if sources else "none"
    if not _is_safe_file(ccc_path):
        if logger:
            logger.warning("Ignoring unsafe Vortex Creation Club list (not a regular file): %s", ccc_path)
        return names, "+".join(sources) if sources else "none"
    try:
        ccc_text = ccc_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        if logger:
            logger.warning("Could not read Vortex Creation Club list %s: %s", ccc_path, exc)
        return names, "+".join(sources) if sources else "none"

    seen = {_plugin_name_key(name) for name in names}
    for raw_line in ccc_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line[:1] in {"*", "-"}:
            line = line[1:].strip()
        if not line.casefold().endswith(_BETHESDA_PLUGIN_SUFFIXES):
            continue
        plugin_key = _plugin_name_key(line)
        if plugin_key not in seen:
            seen.add(plugin_key)
            names.append(line)
    if len(names) > len(_VORTEX_IMPLICIT_PRIMARY_PLUGINS.get(key, ())):
        sources.append(f"{ccc_name}")
    return names, "+".join(sources) if sources else "none"

def _plugin_name_key(value: str) -> str:
    return str(value).strip().casefold()

def _decode_plugin_text(payload: bytes | str, label: str) -> str:
    if isinstance(payload, str):
        return payload.lstrip("\ufeff")
    try:
        return bytes(payload).decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} is not valid UTF-8: {exc}") from exc

def _vortex_plugins_txt_format(game_id: str | None) -> str:
    """Resolve Vortex's native plugin format through the shared game registry.

    ``None`` retains the historical explicit-marker compatibility default for
    old manifests that predate a stored game identity. A present but unknown
    game ID is never guessed. Morrowind is intentionally routed to its own
    INI/File-Time backend, not through this text-file parser.
    """
    key = str(game_id or "").strip().casefold()
    if not key:
        return "fallout4"
    backend = plugin_backend_for_game(key)
    if backend == MORROWIND_BACKEND:
        return "morrowind_game_files"
    if backend == "classic_plugins_txt_filetime":
        return "original"
    if backend == "bethesda_explicit_marker":
        return "fallout4"
    return "unknown"


def _parse_bethesda_plugins_text(
    payload: bytes | str,
    label: str,
    *,
    format: str = "fallout4",
) -> tuple[list[str], dict[str, bool]]:
    """Parse Bethesda ``plugins.txt`` using its manager/game-specific format.

    In the Fallout 4 format, ``*`` marks enabled and an unmarked entry is
    disabled. In the original Vortex format, bare entries are enabled and
    disabled plugins are absent. An explicit ``-`` marker is always treated
    as disabled. The default remains the explicit-marker convention for MO2
    files and generated/read-back files.
    """
    text = _decode_plugin_text(payload, label)
    names: list[str] = []
    states: dict[str, bool] = {}
    display_names: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        marker = line[0] if line[0] in {"*", "-"} else ""
        name = line[1:].strip() if marker else line
        if not name.casefold().endswith(_BETHESDA_PLUGIN_SUFFIXES):
            continue
        key = _plugin_name_key(name)
        enabled = marker == "*" or (not marker and str(format or "").casefold() == "original")
        if key in states:
            if states[key] != enabled:
                raise ValueError(
                    f"{label} contains contradictory activation entries for {name!r} (line {line_number})."
                )
            continue
        states[key] = enabled
        display_names[key] = name
        names.append(name)
    return names, states

def _normalize_mo2_plugins_for_vortex(
    payload: bytes | str,
    game_id: str,
    source_manager: Any = None,
) -> tuple[bytes, dict[str, Any]]:
    """Convert a profile's plugins.txt into the format which Vortex uses for the game.

    Newer games need a leading '*' to activate an entry. A list from MO2 without
    any '*' names only active plugins, so every entry gets one. As soon as the
    list has a '*', and always for Starfield and for a Vortex source with this
    format, an entry without it is a disabled plugin and stays disabled.

    The list of an older game names only the active plugins. Vortex and MO2 would
    take a '*' there as part of the file name.
    """
    target_format = _vortex_plugins_txt_format(game_id)
    if target_format == "morrowind_game_files":
        raise ValueError(
            "Morrowind plugin order is stored in Morrowind.ini [Game Files] and Data Files timestamps, "
            "not in a profile-local plugins.txt file."
        )
    if target_format == "unknown":
        raise ValueError(
            f"No verified Vortex plugins.txt target format is registered for game {game_id!r}; "
            "plugin activation must not be guessed."
        )
    original_bytes = bytes(payload) if isinstance(payload, (bytes, bytearray)) else None
    had_utf8_bom = bool(original_bytes and original_bytes.startswith(b"\xef\xbb\xbf"))
    text = _decode_plugin_text(payload, "MO2 plugins.txt")
    newline = "\r\n" if "\r\n" in text else ("\r" if "\r" in text and "\n" not in text else "\n")
    had_trailing_newline = text.endswith(("\n", "\r"))
    is_starfield = str(game_id or "").strip().casefold().startswith("starfield")
    active_only = target_format == "original"
    explicit_markers = (
        is_starfield or any(line.lstrip().startswith("*") for line in text.splitlines())
        or (not active_only and str(source_manager or "").strip().casefold() == "vortex"))
    output_lines: list[str] = []
    plugin_entries = 0
    enabled_entries = 0
    newly_marked_active = 0
    disabled_entries = 0

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            output_lines.append(raw_line)
            continue

        name = stripped
        marker = ""
        while name[:1] in {"*", "-"}:
            if not marker:
                marker = name[0]
            name = name[1:].strip()
        if not name.casefold().endswith(_BETHESDA_PLUGIN_SUFFIXES):
            output_lines.append(raw_line)
            continue

        plugin_entries += 1
        enabled = marker == "*" if explicit_markers else True
        if enabled:
            enabled_entries += 1
            if marker != "*" and not active_only:
                newly_marked_active += 1
            output_lines.append(name if active_only else f"*{name}")
        else:
            disabled_entries += 1
            if not active_only:
                output_lines.append(name)

    normalized = newline.join(output_lines)
    if had_trailing_newline and output_lines:
        normalized += newline
    if had_utf8_bom:
        normalized = "\ufeff" + normalized
    result = normalized.encode("utf-8")
    diagnostics = {
        "format": ("starfield_explicit_markers" if is_starfield
                   else "active_plugins_only" if active_only
                   else "explicit_markers" if explicit_markers else "gamebryo_all_listed_plugins_active"),
        "pluginEntries": plugin_entries,
        "enabledPlugins": enabled_entries,
        "disabledPlugins": disabled_entries,
        "newlyMarkedActive": newly_marked_active,
    }
    return result, diagnostics


def _vortex_plugin_file(payload: bytes) -> bytes:
    """Write the first line of Vortex. Without it Vortex sees the list as changed by another program."""
    lines = [line for line in payload.removeprefix(b"\xef\xbb\xbf").splitlines()
             if line.strip() and not line.lstrip().startswith((b"#", b";"))]
    return b"\r\n".join([b"# Automatically generated by Vortex", *lines]) + b"\r\n"


def _parse_bethesda_loadorder(payload: bytes | str | list[Any] | None, label: str) -> list[str]:
    if payload is None:
        return []
    if isinstance(payload, list):
        raw_items = payload
        lines: list[str] = []
        for item in raw_items:
            if isinstance(item, dict):
                value = item.get("name") or item.get("fileName") or item.get("id")
            else:
                value = item
            if value is not None:
                lines.append(str(value))
    else:
        lines = _decode_plugin_text(payload, label).splitlines()
    result: list[str] = []
    seen: set[str] = set()
    for raw_line in lines:
        line = str(raw_line).strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line[:1] in {"*", "-"}:
            line = line[1:].strip()
        if not line.casefold().endswith(_BETHESDA_PLUGIN_SUFFIXES):
            continue
        key = _plugin_name_key(line)
        if key not in seen:
            seen.add(key)
            result.append(line)
    return result

def _verify_plugin_payload_readback(
    profile_dir: Path,
    expected_payloads: dict[str, bytes],
    target_label: str,
    game_id: str | None = None,
) -> dict[str, Any]:
    """Verify the actual on-disk Bethesda plugin files in a destination profile.

    ``expected_payloads`` contains only files that the selected transfer intended
    to write. Missing source files therefore remain unverified rather than being
    guessed or synthesized by this check.
    """
    diagnostics: dict[str, Any] = {
        "target": target_label,
        "pluginActivationExpected": "plugins.txt" in expected_payloads,
        "pluginActivationVerified": False,
        "pluginOrderExpected": "loadorder.txt" in expected_payloads,
        "pluginOrderVerified": False,
        "sourcePluginEntries": 0,
        "sourceEnabledPlugins": 0,
        "targetPluginEntries": 0,
        "targetEnabledPlugins": 0,
        "sourceLoadOrderEntries": 0,
        "targetLoadOrderEntries": 0,
        "diskReadbackVerified": False,
    }
    verified_files = 0
    plugin_format = _vortex_plugins_txt_format(game_id)
    for filename in ("plugins.txt", "loadorder.txt"):
        expected = expected_payloads.get(filename)
        if expected is None:
            continue
        target = profile_dir / filename
        if target.is_symlink() or not target.is_file():
            raise RuntimeError(
                f"The destination profile {target_label} is missing the written {filename}; "
                "plugin activation/order could not be verified."
            )
        try:
            actual = target.read_bytes()
        except OSError as exc:
            raise RuntimeError(
                f"Could not read back {target_label} {filename}: {exc}"
            ) from exc
        if actual != bytes(expected):
            raise RuntimeError(
                f"The destination profile {target_label} {filename} differs from the selected "
                "source payload after writing; refusing to report plugin data as transferred."
            )
        verified_files += 1

        if filename == "plugins.txt":
            source_names, source_states = _parse_bethesda_plugins_text(
                expected, f"source {target_label} plugins.txt", format=plugin_format,
            )
            target_names, target_states = _parse_bethesda_plugins_text(
                actual, f"written {target_label} plugins.txt", format=plugin_format,
            )
            missing = sorted(set(source_states) - set(target_states))
            extra = sorted(set(target_states) - set(source_states))
            state_mismatches = sorted(
                key for key in set(source_states) & set(target_states)
                if source_states[key] != target_states[key]
            )
            if missing or extra or state_mismatches:
                raise RuntimeError(
                    f"The destination profile {target_label} plugins.txt activation states do not "
                    f"match the source (missing={missing[:10]}, extra={extra[:10]}, "
                    f"state_mismatches={state_mismatches[:10]})."
                )
            diagnostics.update({
                "sourcePluginEntries": len(source_names),
                "sourceEnabledPlugins": sum(source_states.values()),
                "targetPluginEntries": len(target_names),
                "targetEnabledPlugins": sum(target_states.values()),
                "pluginActivationVerified": True,
                "activationStateMismatches": [],
            })
        else:
            source_order = _parse_bethesda_loadorder(expected, f"source {target_label} loadorder.txt")
            target_order = _parse_bethesda_loadorder(actual, f"written {target_label} loadorder.txt")
            if source_order != target_order:
                raise RuntimeError(
                    f"The destination profile {target_label} loadorder.txt does not match the "
                    "selected source order; refusing to report plugin order as transferred."
                )
            diagnostics.update({
                "sourceLoadOrderEntries": len(source_order),
                "targetLoadOrderEntries": len(target_order),
                "pluginOrderVerified": True,
                "loadOrderMismatch": False,
            })
    diagnostics["diskReadbackVerified"] = bool(verified_files) and verified_files == len(expected_payloads)
    return diagnostics

def _build_mo2_plugin_payloads(
    plugins_payload: bytes | str,
    loadorder_payload: bytes | str | list[Any] | None,
    fallback_order: list[Any] | None = None,
    implicit_active_names: list[str] | tuple[str, ...] | set[str] | None = None,
    game_id: str | None = None,
) -> tuple[bytes, bytes, dict[str, Any]]:
    """Convert Vortex's Bethesda plugin list into MO2's list for the same game.

    Both managers use the same two formats: older games list only the active
    plugins, newer ones mark them with a '*'. Plugins that are only in
    loadorder.txt are disabled.
    """
    source_plugin_format = _vortex_plugins_txt_format(game_id)
    if source_plugin_format != "original" and source_plugin_format != "fallout4":
        if source_plugin_format == "morrowind_game_files":
            raise ValueError(
                "Morrowind plugin order is stored in Morrowind.ini [Game Files] and file timestamps, "
                "not in the Bethesda plugins.txt/loadorder.txt format. It must not be interpreted as a standard plugins.txt transfer."
            )
        raise ValueError(
            f"No verified Vortex plugins.txt activation format is registered for game {game_id!r}; "
            "plugin activation remains unknown rather than being guessed."
        )
    activation_names, activation_states = _parse_bethesda_plugins_text(
        plugins_payload, "Vortex plugins.txt", format=source_plugin_format,
    )
    source_order = _parse_bethesda_loadorder(loadorder_payload, "Vortex loadorder.txt")
    order_source = "selected_vortex_profile/loadorder.txt" if source_order else None
    if not source_order and fallback_order:
        source_order = _parse_bethesda_loadorder(fallback_order, "Vortex profile pluginOrder fallback")
        if source_order:
            order_source = "state_snapshot/pluginOrder_fallback"
    if not source_order:
        source_order = list(activation_names)
        order_source = "plugins_txt_fallback" if source_order else None

    ordered_names: list[str] = []
    seen: set[str] = set()
    for name in [*source_order, *activation_names]:
        key = _plugin_name_key(name)
        if key not in seen:
            seen.add(key)
            ordered_names.append(name)

    source_order_keys = {_plugin_name_key(name) for name in source_order}
    activation_keys = set(activation_states)
    missing_from_order = [name for name in activation_names if _plugin_name_key(name) not in source_order_keys]
    implicit_keys = {
        _plugin_name_key(str(name)) for name in (implicit_active_names or ())
        if str(name).strip()
    } - activation_keys
    implicit_in_order = [name for name in ordered_names if _plugin_name_key(name) in implicit_keys]
    order_without_activation = [
        name for name in source_order
        if _plugin_name_key(name) not in activation_keys and _plugin_name_key(name) not in implicit_keys
    ]
    enabled_keys = {key for key, enabled in activation_states.items() if enabled}
    # Vortex omits engine-managed primary/DLC/Creation Club plugins from
    # plugins.txt. Keep them in loadorder.txt, but do not serialize them as
    # unmarked (disabled) entries in MO2's plugins.txt. MO2/the game handles
    # these entries through its primary/official-content metadata.
    plugin_file_names = [name for name in ordered_names if _plugin_name_key(name) not in implicit_keys]
    if source_plugin_format == "original":
        # MO2 activates every listed plugin of these games and takes a '*' as part of the file name.
        plugin_file_names = [name for name in plugin_file_names if _plugin_name_key(name) in enabled_keys]
        plugins_lines = ["# Created by Mod Manager Toolkit.", *plugin_file_names]
    else:
        plugins_lines = ["# Created by Mod Manager Toolkit. '*' marks enabled plugins."]
        for name in plugin_file_names:
            plugins_lines.append(("*" if _plugin_name_key(name) in enabled_keys else "") + name)
    loadorder_lines = list(ordered_names)
    plugins_text = ("\r\n".join(plugins_lines) + "\r\n").encode("utf-8")
    loadorder_text = (("\r\n".join(loadorder_lines) + "\r\n") if loadorder_lines else "").encode("utf-8")

    # Read the generated bytes back before they are accepted as a complete import.
    readback_names, readback_states = _parse_bethesda_plugins_text(
        plugins_text, "generated MO2 plugins.txt", format=source_plugin_format)
    readback_order = _parse_bethesda_loadorder(loadorder_text, "generated MO2 loadorder.txt")
    expected_states = {
        _plugin_name_key(name): _plugin_name_key(name) in enabled_keys
        for name in plugin_file_names
    }
    if (readback_names != plugin_file_names or readback_order != ordered_names
            or readback_states != expected_states):
        raise RuntimeError("Generated MO2 plugin activation/order files failed read-back verification.")

    diagnostics = {
        "sourcePluginFormat": source_plugin_format,
        "sourcePluginEntries": len(activation_names),
        "sourceEnabledPlugins": len(enabled_keys),
        "sourceLoadOrderEntries": len(source_order),
        "outputPluginEntries": len(plugin_file_names),
        "outputEnabledPlugins": sum(readback_states.values()),
        "outputLoadOrderEntries": len(readback_order),
        "implicitAutoLoadedPlugins": list(implicit_in_order),
        "implicitAutoLoadedPluginCount": len(implicit_in_order),
        "activationEntriesMissingFromLoadOrder": missing_from_order,
        "loadOrderEntriesMissingFromActivationFile": order_without_activation,
        "pluginOrderSource": order_source,
        "orderedPluginNames": list(ordered_names),
        "pluginFileNames": list(plugin_file_names),
        "enabledPluginNames": sorted((activation_states[key_name] and next(
            (name for name in activation_names if _plugin_name_key(name) == key_name), key_name
        ) for key_name in enabled_keys), key=str.casefold),
        "sourceExplicitDisabledPluginCount": sum(not enabled for enabled in activation_states.values()),
        "activationStateVerified": True,
        "readbackVerified": True,
    }
    return plugins_text, loadorder_text, diagnostics


def write_profile_payload_to_mo2(profile_dir: Path, profile: dict[str, Any],
                                  members: dict[str, bytes], selection: dict[str, bool],
                                  logger: logging.Logger, source_manager: str | None = None,
                                  game_id: str | None = None, *,
                                  mo2_mods_root: Path | None = None,
                                  mo2_overwrite_root: Path | None = None,
                                  mo2_game_data_root: Path | None = None) -> dict[str, Any]:
    """Write all selected profile payloads, including exact per-profile plugin files."""
    meta = profile_data_metadata(profile)
    validated = validate_profile_payload_members(profile, members, selection)
    stats: dict[str, Any] = {
        "saveFilesWritten": 0,
        "gameSettingsWritten": 0,
        "pluginOrderFilesWritten": 0,
        "pluginOrderWritten": 0,
        "pluginActivationImported": False,
        "pluginActivationVerified": False,
        "pluginOrderVerified": False,
        "pluginOrderSource": None,
        "pluginFileTimeOrderVerified": None,
        "pluginFileTimeDiagnostics": None,
    }
    save_files = validated["save_games"] if _truth(meta.get("localSaves")) else []
    ini_files = validated["game_settings"] if _truth(meta.get("localSettings")) else []

    priority_written = 0
    for member, _relative in validated["mo2_priority"]:
        target = profile_dir / Path(*MO2_PRIORITY_RELATIVE_PATH.parts)
        _write_new_file(target, bytes(members[member]), profile_dir)
        priority_written += 1
    stats["mo2PrioritySnapshotWritten"] = priority_written

    for member, relative in save_files:
        target = profile_dir / "saves" / Path(*relative.parts)
        _write_new_file(target, bytes(members[member]), profile_dir)
        stats["saveFilesWritten"] += 1
    for member, relative in ini_files:
        target = profile_dir / Path(*relative.parts)
        _write_new_file(target, bytes(members[member]), profile_dir)
        stats["gameSettingsWritten"] += 1

    # Prefer exact files from the selected source profile. Vortex's Bethesda
    # plugins.txt is parsed and re-emitted in MO2's explicit activation format;
    # MO2-to-MO2 data remains byte-for-byte as before. The state snapshot fields
    # are compatibility fallbacks when profile-local files are absent.
    profile_settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
    source_manager_key = str(source_manager or profile.get("manager") or "").strip().casefold()
    effective_game_id = str(game_id or profile.get("gameDomain") or "").strip().casefold()
    raw_plugin_payloads: dict[str, bytes] = {}
    morrowind_ini_written = False
    if effective_game_id == "morrowind" and selection.get("plugin_order", True):
        sidecar = next((members[member] for member, relative in validated["plugin_order"]
                        if relative.name.casefold() == "morrowind-loadorder.json"), None)
        if sidecar is None:
            stats["pluginOrderUnsupportedReason"] = (
                "Morrowind plugin order was not imported because the selected profile package has no "
                "validated Morrowind INI/File-Time adapter payload."
            )
            logger.warning("Morrowind plugin state has no adapter payload; generic plugins.txt/loadorder.txt data was not used.")
        else:
            morrowind_state = decode_morrowind_order_payload(sidecar)
            entries = morrowind_state["entries"]
            ordered_names = [item["name"] for item in entries]
            loadorder_payload = ("\r\n".join(ordered_names) + "\r\n").encode("utf-8") if ordered_names else b""
            loadorder_target = profile_dir / "loadorder.txt"
            _write_new_file(loadorder_target, loadorder_payload, profile_dir)
            stats["pluginOrderFilesWritten"] += 1
            stats["pluginOrderWritten"] = len(ordered_names)
            stats["pluginOrderSource"] = "morrowind_adapter_payload"
            stats["pluginOrderVerified"] = (
                parse_morrowind_loadorder_text(loadorder_target.read_bytes()) == ordered_names
            )
            if not stats["pluginOrderVerified"]:
                raise RuntimeError("Written Morrowind loadorder.txt failed read-back verification.")

            if entries and all(isinstance(item.get("enabled"), bool) for item in entries):
                # Preserve the selected source INI only when game settings were
                # included. Otherwise use the target installation's existing
                # INI as a base so only [Game Files] changes; never synthesize a
                # partial Morrowind.ini that silently drops unrelated settings.
                base_ini = morrowind_state.get("gameIniPayload")
                ini_base_source = "selected_source_game_ini" if base_ini is not None else None
                if base_ini is None and mo2_game_data_root is not None:
                    target_ini_path = Path(mo2_game_data_root).expanduser() / "Morrowind.ini"
                    base_ini = read_safe_morrowind_ini(target_ini_path)
                    if base_ini is not None:
                        ini_base_source = "target_game_root_ini"
                if base_ini is None:
                    stats["pluginActivationImported"] = False
                    stats["pluginActivationVerified"] = False
                    stats["pluginActivationUnsupportedReason"] = (
                        "Morrowind activation was known in the source, but no complete source INI payload "
                        "or safe target game-root Morrowind.ini was available as a base. MMT restored the "
                        "full profile load order but did not synthesize a partial INI or discard unrelated settings."
                    )
                    logger.warning(
                        "MO2 Morrowind activation not written: no complete source/target Morrowind.ini base is available; full order remains restored."
                    )
                else:
                    ini_payload = replace_morrowind_ini_game_files(base_ini, entries)
                    ini_target = profile_dir / "Morrowind.ini"
                    _write_new_file(ini_target, ini_payload, profile_dir)
                    morrowind_ini_written = True
                    stats["morrowindIniWritten"] = True
                    stats["morrowindIniBaseSource"] = ini_base_source
                    stats["pluginActivationImported"] = True
                    expected_active = [item["name"] for item in entries if item["enabled"] is True]
                    actual_active = parse_morrowind_ini_game_files(ini_target.read_bytes())
                    if actual_active != expected_active:
                        raise RuntimeError("Written Morrowind.ini [Game Files] failed activation read-back verification.")
                    stats["pluginActivationVerified"] = True
            else:
                stats["pluginActivationImported"] = False
                stats["pluginActivationVerified"] = False
                stats["pluginActivationUnsupportedReason"] = (
                    "Morrowind full plugin order was restored, but activation remains unknown in the source "
                    "profile. MMT did not create Morrowind.ini [Game Files] or guess enabled states."
                )
                logger.warning("MO2 Morrowind load order restored without activation: one or more enabled states are unknown.")

            # The order belongs to the entire inventory, regardless of activation.
            # Stamp every resolved MO2 virtual winner even when the source INI is
            # unavailable; activation uncertainty must not suppress order transfer.
            if mo2_mods_root is not None:
                filetime_diagnostics = apply_mo2_morrowind_filetime_order(
                    Path(mo2_mods_root), profile_dir, ordered_names,
                    overwrite_root=Path(mo2_overwrite_root) if mo2_overwrite_root is not None else None,
                    game_data_root=Path(mo2_game_data_root) if mo2_game_data_root is not None else None,
                )
                stats["pluginFileTimeDiagnostics"] = filetime_diagnostics
                stats["pluginFileTimeOrderVerified"] = bool(filetime_diagnostics.get("fileTimeOrderVerified"))
                if filetime_diagnostics.get("fileTimeIncomplete"):
                    logger.warning(
                        "MO2 Morrowind plugin origin timestamping is incomplete: resolved=%d/%d unresolved=%d ambiguous=%d failures=%d. Manager profile order/activation files were verified, but unresolved native/virtual origins were not stamped.",
                        len(filetime_diagnostics.get("timestampsWritten", [])), len(ordered_names),
                        len(filetime_diagnostics.get("unresolved", [])),
                        len(filetime_diagnostics.get("ambiguous", [])),
                        len(filetime_diagnostics.get("timestampFailures", [])),
                    )
            else:
                stats["pluginFileTimeOrderVerified"] = False
                stats["pluginFileTimeDiagnostics"] = {
                    "backend": MORROWIND_BACKEND, "fileTimeOrderVerified": False,
                    "reason": "MO2 mods root was not supplied; no plugin-origin timestamps were changed.",
                }
            logger.info(
                "MO2 Morrowind adapter restored: ordered=%d activation=%s filetime_verified=%s",
                len(entries), stats["pluginActivationVerified"], stats["pluginFileTimeOrderVerified"],
            )
    elif selection.get("plugin_order", True):
        for member, relative in validated["plugin_order"]:
            raw_plugin_payloads[relative.name.casefold()] = bytes(members[member])

        if "plugins.txt" not in raw_plugin_payloads:
            fallback_plugins = profile_settings.get("pluginsTxt")
            if isinstance(fallback_plugins, str) and fallback_plugins.strip():
                raw_plugin_payloads["plugins.txt"] = fallback_plugins.encode("utf-8")
        if "loadorder.txt" not in raw_plugin_payloads:
            fallback_order = profile.get("pluginOrder") if isinstance(profile.get("pluginOrder"), list) else []
            if fallback_order:
                raw_plugin_payloads["loadorder.txt"] = ("\r\n".join(str(item) for item in fallback_order) + "\r\n").encode("utf-8")

    if effective_game_id == "morrowind":
        # The Morrowind adapter above wrote and verified loadorder.txt plus
        # Morrowind.ini [Game Files]. Generic plugins.txt/loadorder.txt handling
        # would overwrite those diagnostics with an intentionally empty payload.
        pass
    elif source_manager_key == "vortex" and "plugins.txt" in raw_plugin_payloads:
        fallback_order = profile.get("pluginOrder") if isinstance(profile.get("pluginOrder"), list) else None
        implicit_plugin_names = meta.get("implicitPluginNames") if isinstance(meta.get("implicitPluginNames"), list) else []
        converted_plugins, converted_order, plugin_diagnostics = _build_mo2_plugin_payloads(
            raw_plugin_payloads["plugins.txt"],
            raw_plugin_payloads.get("loadorder.txt"),
            fallback_order,
            implicit_active_names=implicit_plugin_names,
            game_id=game_id or profile.get("gameDomain"),
        )
        plugins_target = profile_dir / "plugins.txt"
        loadorder_target = profile_dir / "loadorder.txt"
        _write_new_file(plugins_target, converted_plugins, profile_dir)
        stats["pluginOrderFilesWritten"] += 1
        _write_new_file(loadorder_target, converted_order, profile_dir)
        stats["pluginOrderFilesWritten"] += 1

        # Verify the actual files on disk (not just the in-memory payload)
        # before reporting the activation state as imported successfully.
        persisted_names, persisted_states = _parse_bethesda_plugins_text(
            plugins_target.read_bytes(), "written MO2 plugins.txt",
            format=plugin_diagnostics.get("sourcePluginFormat", "fallout4"),
        )
        persisted_order = _parse_bethesda_loadorder(
            loadorder_target.read_bytes(), "written MO2 loadorder.txt"
        )
        _source_activation_names, source_activation_states = _parse_bethesda_plugins_text(
            raw_plugin_payloads["plugins.txt"], "source Vortex plugins.txt",
            format=plugin_diagnostics.get("sourcePluginFormat", "fallout4"),
        )
        expected_disk_states = {
            _plugin_name_key(name): source_activation_states.get(_plugin_name_key(name), False)
            for name in plugin_diagnostics["pluginFileNames"]
        }
        if (persisted_names != plugin_diagnostics["pluginFileNames"]
                or persisted_order != plugin_diagnostics["orderedPluginNames"]
                or persisted_states != expected_disk_states):
            raise RuntimeError("Written MO2 plugins.txt/loadorder.txt failed on-disk read-back verification.")
        plugin_diagnostics["diskReadbackVerified"] = True
        plugin_diagnostics["diskEnabledPlugins"] = sum(persisted_states.values())
        plugin_diagnostics["diskLoadOrderEntries"] = len(persisted_order)
        plugin_diagnostics["sourceExplicitDisabledPluginCount"] = sum(
            not enabled for enabled in source_activation_states.values()
        )
        plugin_diagnostics["pluginActivationVerified"] = True
        plugin_diagnostics["pluginOrderVerified"] = True
        stats["pluginActivationImported"] = True
        stats["pluginActivationVerified"] = True
        stats["pluginOrderVerified"] = True
        stats["pluginOrderWritten"] = len(persisted_order)
        stats["pluginOrderSource"] = plugin_diagnostics.get("pluginOrderSource")
        stats["pluginActivationDiagnostics"] = plugin_diagnostics
        logger.info(
            "Vortex plugin activation/order normalized for MO2 and read-back verified: source_entries=%d enabled=%d source_loadorder=%d output_entries=%d output_enabled=%d implicit_auto_loaded=%d missing_from_loadorder=%d unknown_without_activation_entry=%d order_source=%s",
            plugin_diagnostics["sourcePluginEntries"], plugin_diagnostics["sourceEnabledPlugins"],
            plugin_diagnostics["sourceLoadOrderEntries"], plugin_diagnostics["outputPluginEntries"],
            plugin_diagnostics["outputEnabledPlugins"], plugin_diagnostics["implicitAutoLoadedPluginCount"],
            len(plugin_diagnostics["activationEntriesMissingFromLoadOrder"]),
            len(plugin_diagnostics["loadOrderEntriesMissingFromActivationFile"]),
            plugin_diagnostics["pluginOrderSource"],
        )
        if plugin_diagnostics["activationEntriesMissingFromLoadOrder"]:
            logger.info(
                "%d Vortex plugin activation entries were absent from loadorder.txt; they were retained at the end in source plugins.txt order: %s",
                len(plugin_diagnostics["activationEntriesMissingFromLoadOrder"]),
                ", ".join(plugin_diagnostics["activationEntriesMissingFromLoadOrder"][:20]),
            )
        if plugin_diagnostics["loadOrderEntriesMissingFromActivationFile"]:
            logger.info(
                "%d non-engine-managed loadorder.txt plugin entries had no explicit activation status in Vortex plugins.txt; they were retained as disabled instead of being activated by assumption: %s",
                len(plugin_diagnostics["loadOrderEntriesMissingFromActivationFile"]),
                ", ".join(plugin_diagnostics["loadOrderEntriesMissingFromActivationFile"][:20]),
            )
    elif effective_game_id != "morrowind":
        raw_written_payloads: dict[str, bytes] = {}
        for filename in ("loadorder.txt", "plugins.txt"):
            payload = raw_plugin_payloads.get(filename)
            if payload is None:
                continue
            _write_new_file(profile_dir / filename, payload, profile_dir)
            raw_written_payloads[filename] = payload
            stats["pluginOrderFilesWritten"] += 1
            if filename == "loadorder.txt":
                stats["pluginOrderWritten"] = len(_parse_bethesda_loadorder(payload, "source loadorder.txt"))
                stats["pluginOrderSource"] = (
                    "selected_source_profile/loadorder.txt" if any(
                        relative.name.casefold() == "loadorder.txt" for _member, relative in validated["plugin_order"]
                    ) else "state_snapshot/pluginOrder_fallback"
                )
            elif filename == "plugins.txt":
                stats["pluginActivationImported"] = True
        raw_readback = _verify_plugin_payload_readback(
            profile_dir, raw_written_payloads, "MO2 profile", game_id or profile.get("gameDomain"),
        )
        stats["pluginActivationVerified"] = bool(raw_readback.get("pluginActivationVerified"))
        stats["pluginOrderVerified"] = bool(raw_readback.get("pluginOrderVerified"))
        stats["pluginActivationDiagnostics"] = raw_readback

    enabled_saves = own_profile_features(game_id or "", selection, meta)["local_saves"]
    enabled_settings = bool(
        (selection.get("game_settings", True) and meta.get("localSettings"))
        or morrowind_ini_written
    )
    if enabled_saves:
        (profile_dir / "saves").mkdir(parents=True, exist_ok=True)
    parser = _read_profile_ini(profile_dir)
    if not parser.has_section("General"):
        parser.add_section("General")
    parser.set("General", "LocalSaves", "true" if enabled_saves else "false")
    parser.set("General", "LocalSettings", "true" if enabled_settings else "false")
    settings_path = profile_dir / "settings.ini"
    with settings_path.open("w", encoding="utf-8", newline="") as handle:
        parser.write(handle)

    expected_saves = len(save_files)
    expected_inis = len(ini_files)
    if stats["saveFilesWritten"] != expected_saves or stats["gameSettingsWritten"] != expected_inis:
        raise RuntimeError("MO2 profile-data restore count mismatch; refusing to report a complete import.")
    logger.info(
        "MO2 profile data restored and verified: save_files=%d game_setting_files=%d plugin_order_files=%d "
        "loadorder_entries=%d plugin_activation=%s source=%s",
        stats["saveFilesWritten"], stats["gameSettingsWritten"],
        stats["pluginOrderFilesWritten"], stats["pluginOrderWritten"],
        stats["pluginActivationImported"], stats["pluginOrderSource"],
    )
    return stats


def _patch_skyrim_save_path(data: bytes, profile_id: str) -> bytes:
    """Point a profile-local Skyrim INI at Vortex's profile-specific save folder."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data
    replacement = f"SLocalSavePath=Saves\\{profile_id}\\"
    section_pattern = re.compile(r"(?ims)^\s*\[General\]\s*$(.*?)(?=^\s*\[|\Z)")
    match = section_pattern.search(text)
    if match:
        section = match.group(1)
        if re.search(r"(?im)^\s*SLocalSavePath\s*=", section):
            section = re.sub(
                r"(?im)^\s*SLocalSavePath\s*=.*$",
                lambda _match: replacement,
                section,
            )
        else:
            section = section.rstrip("\r\n") + "\n" + replacement + "\n"
        text = text[:match.start(1)] + section + text[match.end(1):]
    else:
        text = text.rstrip("\r\n") + "\n\n[General]\n" + replacement + "\n"
    return text.encode("utf-8")


def own_profile_features(
    game_id: str, selection: dict[str, Any], meta: dict[str, Any], existing: dict[str, Any] | None = None,
) -> dict[str, bool]:
    """Return the Vortex profile switches for the selected profile-owned data.

    A selected option makes the target profile own that data, even when the
    source profile has none yet: Vortex then starts with an empty save folder,
    a copy of the current game INIs and a copy of the current LOOT rules. An
    option that is switched off leaves an existing profile as it is.
    """
    bethesda = plugin_backend_for_game(game_id) not in {"unknown", "morrowind_ini_filetime"}
    kept = existing if isinstance(existing, dict) else {}
    features = {
        name: bool(bethesda or meta.get(flag)) if selection.get(key, True) else kept.get(name) is True
        for name, key, flag in (
            ("local_saves", "save_games", "localSaves"),
            ("local_game_settings", "game_settings", "localSettings"),
        )
    }
    if bethesda and selection.get("plugin_order", True):
        features["local_loot_rules"] = True
    return features


def write_profile_payload_to_vortex(user_data: Path, game_id: str, game_name: str,
                                    profile_id: str, profile_dir: Path,
                                    profile: dict[str, Any], members: dict[str, bytes],
                                    selection: dict[str, bool], logger: logging.Logger) -> dict[str, Any]:
    """Write profile-local files, including native plugin activation and order, into Vortex.

    The selected ``plugins.txt`` is converted to the format Vortex uses for the
    game (see ``_normalize_mo2_plugins_for_vortex``). Source
    ``loadorder.txt`` order is retained. Older bundles fall back to equivalent
    fields in the profile manifest.
    """

    meta = profile_data_metadata(profile)
    validated = validate_profile_payload_members(profile, members, selection)
    stats: dict[str, Any] = {
        "saveFilesWritten": 0,
        "gameSettingsWritten": 0,
        "gameSettingsSkippedManagerNative": 0,
        "pluginOrderFilesWritten": 0,
        "pluginOrderWritten": 0,
        "pluginActivationImported": False,
        "pluginActivationVerified": False,
        "pluginOrderVerified": False,
        "pluginActivationDiagnostics": {},
        "pluginActivationFormat": None,
        "pluginEntriesWritten": 0,
        "pluginEntriesMarkedActive": 0,
        "pluginEntriesNewlyMarkedActive": 0,
        "pluginEntriesLeftDisabled": 0,
        "pluginOrderSource": None,
        "vortexPersistentLoadOrder": None,
        "mo2PrioritySnapshotWritten": 0,
    }
    ini_files = validated["game_settings"] if _truth(meta.get("localSettings")) else []
    save_files = validated["save_games"] if _truth(meta.get("localSaves")) else []

    for member, _relative in validated["mo2_priority"]:
        target = profile_dir / Path(*MO2_PRIORITY_RELATIVE_PATH.parts)
        _write_new_file(target, bytes(members[member]), profile_dir)
        stats["mo2PrioritySnapshotWritten"] += 1
        logger.info("Restored preserved MO2 profile-priority snapshot into Vortex profile: %s", target)

    # Write source-profile plugin files into the selected Vortex profile.
    # plugins.txt is converted to Vortex's activation-marker convention below;
    # loadorder.txt remains in the source profile's exact plugin order.
    written_plugin_names: set[str] = set()
    expected_plugin_payloads: dict[str, bytes] = {}
    plugin_activation_conversion: dict[str, Any] | None = None
    is_morrowind = str(game_id or "").strip().casefold() == "morrowind"
    if selection.get("plugin_order", True) and is_morrowind:
        sidecar_member = next((member for member, relative in validated["plugin_order"]
                               if relative.name.casefold() == "morrowind-loadorder.json"), None)
        if sidecar_member is None:
            stats["pluginOrderUnsupportedReason"] = (
                "Vortex Morrowind import has no validated profile-scoped load-order payload. "
                "MMT will not create generic plugins.txt/loadorder.txt files for this game."
            )
        else:
            morrowind_state = decode_morrowind_order_payload(
                members[sidecar_member], require_activation=True,
            )
            vortex_order = vortex_loadorder_for_morrowind(morrowind_state["entries"])
            stats["vortexPersistentLoadOrder"] = vortex_order
            stats["pluginOrderFilesWritten"] = 1  # one manager-state payload, not a profile text file
            stats["pluginOrderWritten"] = len(vortex_order)
            stats["pluginOrderSource"] = "morrowind_profile_scoped_loadOrder"
            stats["pluginActivationImported"] = True
            stats["pluginOrderVerified"] = False  # direct Vortex caller must read state.v2 back
            stats["pluginActivationVerified"] = False
            stats["morrowindVortexLoadOrderPrepared"] = True
            logger.info(
                "Prepared Vortex Morrowind profile load order for persistent.loadOrder[profileId]: entries=%d enabled=%d; Vortex will synchronize Morrowind.ini [Game Files] and Data Files timestamps when this profile is activated",
                len(vortex_order), sum(1 for item in vortex_order if item.get("enabled") is True),
            )
    plugin_files = (
        validated["plugin_order"]
        if selection.get("plugin_order", True) and not is_morrowind else []
    )
    for member, relative in plugin_files:
        target = profile_dir / relative.name
        payload = bytes(members[member])
        if relative.name.casefold() == "plugins.txt":
            payload, plugin_activation_conversion = _normalize_mo2_plugins_for_vortex(
                payload, game_id, profile.get("manager"))
            payload = _vortex_plugin_file(payload)
            stats["pluginActivationFormat"] = plugin_activation_conversion["format"]
            stats["pluginEntriesWritten"] = int(plugin_activation_conversion["pluginEntries"])
            stats["pluginEntriesMarkedActive"] = int(plugin_activation_conversion["enabledPlugins"])
            stats["pluginEntriesNewlyMarkedActive"] = int(plugin_activation_conversion["newlyMarkedActive"])
            stats["pluginEntriesLeftDisabled"] = int(plugin_activation_conversion["disabledPlugins"])
        _write_new_file(target, payload, profile_dir)
        expected_plugin_payloads[relative.name.casefold()] = payload
        name = relative.name.casefold()
        written_plugin_names.add(name)
        stats["pluginOrderFilesWritten"] += 1
        if name == "loadorder.txt":
            try:
                decoded = payload.decode("utf-8-sig")
            except UnicodeDecodeError:
                decoded = payload.decode("utf-8", errors="replace")
            stats["pluginOrderWritten"] = sum(
                1 for line in decoded.splitlines()
                if line.strip() and not line.lstrip().startswith(("#", ";"))
            )
            stats["pluginOrderSource"] = "selected_source_profile/loadorder.txt"
        elif name == "plugins.txt":
            stats["pluginActivationImported"] = True

    # Compatibility path for MO2 exports and older Vortex snapshots that do not
    # carry profile-data/plugin-order files as separate bundle members.
    profile_settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
    fallback_plugin_files = 0
    if selection.get("plugin_order", True) and not is_morrowind:
        if "loadorder.txt" not in written_plugin_names:
            plugin_order = profile.get("pluginOrder") if isinstance(profile.get("pluginOrder"), list) else []
            if plugin_order:
                payload = ("\r\n".join(str(item) for item in plugin_order) + "\r\n").encode("utf-8")
                _write_new_file(profile_dir / "loadorder.txt", payload, profile_dir)
                expected_plugin_payloads["loadorder.txt"] = payload
                stats["pluginOrderWritten"] = len(plugin_order)
                stats["pluginOrderSource"] = "profile_manifest/pluginOrder_fallback"
                fallback_plugin_files += 1
        if "plugins.txt" not in written_plugin_names:
            plugins_text = profile_settings.get("pluginsTxt")
            if isinstance(plugins_text, str) and plugins_text.strip():
                payload, plugin_activation_conversion = _normalize_mo2_plugins_for_vortex(
                    plugins_text, game_id, profile.get("manager"))
                payload = _vortex_plugin_file(payload)
                stats["pluginActivationFormat"] = plugin_activation_conversion["format"]
                stats["pluginEntriesWritten"] = int(plugin_activation_conversion["pluginEntries"])
                stats["pluginEntriesMarkedActive"] = int(plugin_activation_conversion["enabledPlugins"])
                stats["pluginEntriesNewlyMarkedActive"] = int(plugin_activation_conversion["newlyMarkedActive"])
                stats["pluginEntriesLeftDisabled"] = int(plugin_activation_conversion["disabledPlugins"])
                _write_new_file(profile_dir / "plugins.txt", payload, profile_dir)
                expected_plugin_payloads["plugins.txt"] = payload
                stats["pluginActivationImported"] = True
                fallback_plugin_files += 1
    stats["pluginOrderFilesWritten"] += fallback_plugin_files
    if plugin_activation_conversion is not None:
        logger.info(
            "Vortex plugins.txt activation markers written: profile=%s format=%s entries=%d enabled=%d newly_marked_active=%d left_disabled=%d",
            profile_id, plugin_activation_conversion["format"],
            plugin_activation_conversion["pluginEntries"],
            plugin_activation_conversion["enabledPlugins"],
            plugin_activation_conversion["newlyMarkedActive"],
            plugin_activation_conversion["disabledPlugins"],
        )

    if selection.get("plugin_order", True) and not is_morrowind:
        plugin_readback = _verify_plugin_payload_readback(
            profile_dir, expected_plugin_payloads, "Vortex profile", game_id,
        )
        stats["pluginActivationVerified"] = bool(plugin_readback.get("pluginActivationVerified"))
        stats["pluginOrderVerified"] = bool(plugin_readback.get("pluginOrderVerified"))
        stats["pluginActivationDiagnostics"] = plugin_readback
        if expected_plugin_payloads.get("loadorder.txt") is not None:
            stats["pluginOrderWritten"] = int(plugin_readback.get("targetLoadOrderEntries", 0) or 0)
        logger.info(
            "Vortex profile plugin files read-back verified: activation_expected=%s activation_verified=%s "
            "source_enabled=%d target_enabled=%d order_expected=%s order_verified=%s loadorder_entries=%d",
            plugin_readback["pluginActivationExpected"], plugin_readback["pluginActivationVerified"],
            plugin_readback["sourceEnabledPlugins"], plugin_readback["targetEnabledPlugins"],
            plugin_readback["pluginOrderExpected"], plugin_readback["pluginOrderVerified"],
            plugin_readback["targetLoadOrderEntries"],
        )

    prepared_inis: list[tuple[Path, bytes]] = []
    for member, relative in ini_files:
        if is_morrowind and relative.name.casefold() == "morrowind.ini":
            stats["gameSettingsSkippedManagerNative"] += 1
            logger.info("Morrowind.ini is not written as a Vortex profile file; the selected profile's persistent.loadOrder is authoritative and Vortex synchronizes the game-root INI on activation.")
            continue
        target = profile_dir / Path(*relative.parts)
        payload = bytes(members[member])
        if (game_id.casefold() in {"skyrimse", "skyrimspecialedition", "skyrimvr", "skyrim"}
                and relative.name.casefold() == "skyrim.ini" and selection.get("save_games", True)):
            payload = _patch_skyrim_save_path(payload, profile_id)
        prepared_inis.append((target, payload))

    save_dir: Path | None = None
    prepared_saves: list[tuple[Path, bytes]] = []
    if selection.get("save_games", True) and meta.get("localSaves") and save_files:
        save_dir = resolve_vortex_profile_save_dir(
            game_id, game_name, profile_id, profile_dir=profile_dir, logger=logger,
        )
        if save_dir is None:
            raise RuntimeError(f"Could not determine the Windows game save directory for {game_id}; refusing an incomplete import")
        for member, relative in save_files:
            prepared_saves.append((save_dir / Path(*relative.parts), bytes(members[member])))

    all_targets = [target for target, _payload in prepared_inis + prepared_saves]
    target_markers: set[str] = set()
    for target in all_targets:
        marker = os.path.normcase(str(target.resolve(strict=False))).casefold()
        if marker in target_markers:
            raise ValueError(f"Two profile-data entries resolve to the same destination: {target}")
        target_markers.add(marker)
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"Refusing to overwrite existing Vortex profile data: {target}")

    if save_dir is not None and save_dir.exists() and any(save_dir.iterdir()):
        raise FileExistsError(f"Vortex profile save destination already contains data; refusing to overwrite: {save_dir}")

    for target, payload in prepared_inis:
        _write_new_file(target, payload, profile_dir)
        stats["gameSettingsWritten"] += 1
    if save_dir is not None:
        save_dir.mkdir(parents=True, exist_ok=True)
    for target, payload in prepared_saves:
        _write_new_file(target, payload, save_dir)
        stats["saveFilesWritten"] += 1

    if (stats["saveFilesWritten"] != len(save_files)
            or stats["gameSettingsWritten"] + stats["gameSettingsSkippedManagerNative"] != len(ini_files)):
        raise RuntimeError("Vortex profile-data restore count mismatch; refusing to report a complete import.")
    logger.info(
        "Vortex profile data restored and verified: save_files=%d game_setting_files=%d "
        "plugin_order_files=%d loadorder_entries=%d plugin_activation=%s source=%s profile_id=%s",
        stats["saveFilesWritten"], stats["gameSettingsWritten"],
        stats["pluginOrderFilesWritten"], stats["pluginOrderWritten"],
        stats["pluginActivationImported"], stats["pluginOrderSource"], profile_id,
    )
    return stats










































