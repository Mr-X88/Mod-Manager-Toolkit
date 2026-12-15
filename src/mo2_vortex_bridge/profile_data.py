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

_LOOT_GAME_NAMES: dict[str, tuple[str, ...]] = {
    "skyrimse": ("skyrim special edition", "skyrimspecialedition", "skyrimse"),
    "skyrimspecialedition": ("skyrim special edition", "skyrimspecialedition", "skyrimse"),
    "skyrimvr": ("skyrim vr", "skyrimvr"),
    "skyrim": ("skyrim",),
    "fallout4": ("fallout 4", "fallout4"),
    "falloutnv": ("fallout new vegas", "falloutnv", "new vegas"),
    "fallout3": ("fallout 3", "fallout3"),
    "oblivion": ("oblivion",),
    "starfield": ("starfield",),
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



def selected_loot_userlist_member(
    manifest: dict[str, Any], members: dict[str, bytes],
) -> str | None:
    """Return the selected, integrity-checked LOOT userlist bundle member.

    LOOT rules are an independent profile-data category. They are not used to
    reconstruct ``plugins.txt`` or ``loadorder.txt``; those files carry the
    source profile's computed plugin activation and order directly.
    """
    extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    selection = extensions.get("transferSelection") if isinstance(extensions.get("transferSelection"), dict) else {}
    if not selection.get("loot_userlist", True):
        return None
    loot = extensions.get("loot") if isinstance(extensions.get("loot"), dict) else {}
    member = loot.get("userlistMember")
    if member is None:
        return None
    if (not isinstance(member, str) or not member or "\\" in member
            or member.startswith("/") or ":" in member.split("/", 1)[0]
            or any(part in {"", ".", ".."} for part in member.split("/"))):
        raise ValueError(f"Bundle declares an unsafe LOOT member path: {member!r}")
    if member != "loot/userlist.yaml":
        raise ValueError(f"Bundle declares an unsupported LOOT payload location: {member!r}")
    if member not in members:
        raise ValueError(f"Bundle manifest references a missing selected LOOT file: {member}")
    payload = members[member]
    if not isinstance(payload, (bytes, bytearray)):
        raise ValueError(f"Selected LOOT payload has an invalid type: {member}")
    expected = loot.get("sha256")
    if expected:
        actual = hashlib.sha256(bytes(payload)).hexdigest()
        if not isinstance(expected, str) or actual.casefold() != expected.casefold():
            raise ValueError(f"LOOT userlist SHA-256 verification failed: {member}")
    return member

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
            if len(relative.parts) != 1 or relative.name.casefold() not in {"plugins.txt", "loadorder.txt"}:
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
    extra_plugin_files = [
        name for name in members
        if isinstance(name, str) and name.startswith(plugin_prefix + "/") and name not in declared_plugin_files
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
    extra_priority_files = [name for name in members if isinstance(name, str)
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
    if (not isinstance(value, dict) or value.get("schemaVersion") not in {1, 2}
            or value.get("manager") != "mo2"):
        return None
    if (value.get("schemaVersion") == 2
            and value.get("orderSemantics") != "mo2_modlist_file_order_reversed_from_left_pane"):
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
        if value.get("schemaVersion") == 2:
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
        # Read legacy Bridge snapshots produced before the native MO2 marker
        # distinction was corrected. New snapshots always use "foreign" for *.
        if entry.get("kind") != expected_kind and not (
            marker == "*" and entry.get("kind") == "separator"
        ):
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
                                logger: logging.Logger) -> tuple[dict[str, Any], dict[str, bytes]]:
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

    # MO2 stores plugin activation and order in the selected profile folder.
    # Capture the native files byte-for-byte so every cross-manager direction
    # transfers profile state directly rather than reconstructing it from LOOT.
    if selection.get("plugin_order", True):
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
                logger.warning(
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
        if game_files and not local_settings:
            # Presence of profile-local game INIs proves that this profile has
            # its own settings, even if settings.ini has an outdated flag.
            local_settings = True
            logger.warning(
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
        "sourceManager": "mo2",
        "sourceProfile": profile_dir.name,
        "gameId": str(game_id or ""),
    }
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
    profile files to transfer to MO2; a global LOOT userlist is not a
    substitute for the computed profile load order.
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

    if selection.get("plugin_order", True):
        for filename in ("plugins.txt", "loadorder.txt"):
            file_path = profile_dir / filename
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
                logger.warning(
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
            logger.warning(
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
        "sourceManager": "vortex",
        "sourceProfile": str(profile_id),
        "gameId": str(game_id),
        "gameName": str(game_name or game_id),
        "implicitPluginNames": implicit_plugin_names,
        "implicitPluginSource": implicit_plugin_source,
    }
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

def _parse_bethesda_plugins_text(payload: bytes | str, label: str) -> tuple[list[str], dict[str, bool]]:
    """Read Bethesda plugins.txt: leading '*' means enabled, no marker means disabled."""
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
        enabled = marker == "*"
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
) -> tuple[bytes, dict[str, Any]]:
    """Convert MO2's profile plugins.txt into Vortex's '*' activation format.

    For Gamebryo games (including Skyrim SE), MO2's profile plugins.txt is a
    list of active plugins; the entries are not individually marked. Vortex
    requires a leading '*' to activate each entry. Starfield is the exception:
    MO2 uses explicit '*' activation markers there, so disabled entries must
    remain unmarked rather than being activated by assumption.
    """
    original_bytes = bytes(payload) if isinstance(payload, (bytes, bytearray)) else None
    had_utf8_bom = bool(original_bytes and original_bytes.startswith(b"\xef\xbb\xbf"))
    text = _decode_plugin_text(payload, "MO2 plugins.txt")
    newline = "\r\n" if "\r\n" in text else ("\r" if "\r" in text and "\n" not in text else "\n")
    had_trailing_newline = text.endswith(("\n", "\r"))
    is_starfield = str(game_id or "").strip().casefold().startswith("starfield")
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
        # All listed Gamebryo plugins in MO2's profile file are active.
        # Starfield records explicit activation per line, so preserve it.
        enabled = (marker == "*") if is_starfield else True
        if enabled:
            enabled_entries += 1
            if marker != "*":
                newly_marked_active += 1
            output_lines.append(f"*{name}")
        else:
            disabled_entries += 1
            output_lines.append(name)

    normalized = newline.join(output_lines)
    if had_trailing_newline and output_lines:
        normalized += newline
    if had_utf8_bom:
        normalized = "\ufeff" + normalized
    result = normalized.encode("utf-8")
    diagnostics = {
        "format": "starfield_explicit_markers" if is_starfield else "gamebryo_all_listed_plugins_active",
        "pluginEntries": plugin_entries,
        "enabledPlugins": enabled_entries,
        "disabledPlugins": disabled_entries,
        "newlyMarkedActive": newly_marked_active,
    }
    return result, diagnostics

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
                expected, f"source {target_label} plugins.txt"
            )
            target_names, target_states = _parse_bethesda_plugins_text(
                actual, f"written {target_label} plugins.txt"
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
) -> tuple[bytes, bytes, dict[str, Any]]:
    """Normalize Vortex's Bethesda plugin list into MO2's explicit activation form.

    Vortex and MO2 both use Bethesda's leading '*' activation marker. This
    function does not invent enabled states: it parses that marker, merges the
    source order with the complete plugin-name list, and emits canonical MO2
    files with an explicit '*' only for source-enabled plugins.
    """
    activation_names, activation_states = _parse_bethesda_plugins_text(
        plugins_payload, "Vortex plugins.txt"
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

    plugins_lines = ["# Created by Mod Manager Toolkit. '*' marks enabled plugins."]
    for name in plugin_file_names:
        plugins_lines.append(("*" if _plugin_name_key(name) in enabled_keys else "") + name)
    loadorder_lines = list(ordered_names)
    plugins_text = ("\r\n".join(plugins_lines) + "\r\n").encode("utf-8")
    loadorder_text = (("\r\n".join(loadorder_lines) + "\r\n") if loadorder_lines else "").encode("utf-8")

    # Read the generated bytes back before they are accepted as a complete import.
    readback_names, readback_states = _parse_bethesda_plugins_text(plugins_text, "generated MO2 plugins.txt")
    readback_order = _parse_bethesda_loadorder(loadorder_text, "generated MO2 loadorder.txt")
    expected_states = {
        _plugin_name_key(name): _plugin_name_key(name) in enabled_keys
        for name in plugin_file_names
    }
    if (readback_names != plugin_file_names or readback_order != ordered_names
            or readback_states != expected_states):
        raise RuntimeError("Generated MO2 plugin activation/order files failed read-back verification.")

    diagnostics = {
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
                                  logger: logging.Logger, source_manager: str | None = None) -> dict[str, Any]:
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
    raw_plugin_payloads: dict[str, bytes] = {}
    if selection.get("plugin_order", True):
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

    if source_manager_key == "vortex" and "plugins.txt" in raw_plugin_payloads:
        fallback_order = profile.get("pluginOrder") if isinstance(profile.get("pluginOrder"), list) else None
        implicit_plugin_names = meta.get("implicitPluginNames") if isinstance(meta.get("implicitPluginNames"), list) else []
        converted_plugins, converted_order, plugin_diagnostics = _build_mo2_plugin_payloads(
            raw_plugin_payloads["plugins.txt"],
            raw_plugin_payloads.get("loadorder.txt"),
            fallback_order,
            implicit_active_names=implicit_plugin_names,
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
            plugins_target.read_bytes(), "written MO2 plugins.txt"
        )
        persisted_order = _parse_bethesda_loadorder(
            loadorder_target.read_bytes(), "written MO2 loadorder.txt"
        )
        _source_activation_names, source_activation_states = _parse_bethesda_plugins_text(
            raw_plugin_payloads["plugins.txt"], "source Vortex plugins.txt"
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
            logger.warning(
                "%d Vortex plugin activation entries were absent from loadorder.txt; they were retained at the end in source plugins.txt order: %s",
                len(plugin_diagnostics["activationEntriesMissingFromLoadOrder"]),
                ", ".join(plugin_diagnostics["activationEntriesMissingFromLoadOrder"][:20]),
            )
        if plugin_diagnostics["loadOrderEntriesMissingFromActivationFile"]:
            logger.warning(
                "%d non-engine-managed loadorder.txt plugin entries had no explicit activation status in Vortex plugins.txt; they were retained as disabled instead of being activated by assumption: %s",
                len(plugin_diagnostics["loadOrderEntriesMissingFromActivationFile"]),
                ", ".join(plugin_diagnostics["loadOrderEntriesMissingFromActivationFile"][:20]),
            )
    else:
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
            profile_dir, raw_written_payloads, "MO2 profile"
        )
        stats["pluginActivationVerified"] = bool(raw_readback.get("pluginActivationVerified"))
        stats["pluginOrderVerified"] = bool(raw_readback.get("pluginOrderVerified"))
        stats["pluginActivationDiagnostics"] = raw_readback

    enabled_saves = bool(selection.get("save_games", True) and meta.get("localSaves"))
    enabled_settings = bool(selection.get("game_settings", True) and meta.get("localSettings"))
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


def write_profile_payload_to_vortex(user_data: Path, game_id: str, game_name: str,
                                    profile_id: str, profile_dir: Path,
                                    profile: dict[str, Any], members: dict[str, bytes],
                                    selection: dict[str, bool], logger: logging.Logger,
                                    loot_member: str | None = None) -> dict[str, Any]:
    """Write profile-local files, including native plugin activation and order, into Vortex.

    The selected MO2 ``plugins.txt`` is normalized to Vortex's leading-``*``
    activation format. For Gamebryo games each listed source entry is active;
    Starfield's explicit per-entry activation states remain intact. Source
    ``loadorder.txt`` order is retained. Older bundles fall back to equivalent
    fields in the profile manifest. Selected LOOT custom rules/groups are a
    separate profile feature, written to this profile's ``userlist.yaml`` with
    the target profile's ``features.local_loot_rules`` flag enabled by the adapter.
    """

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
        "pluginActivationDiagnostics": {},
        "pluginActivationFormat": None,
        "pluginEntriesWritten": 0,
        "pluginEntriesMarkedActive": 0,
        "pluginEntriesNewlyMarkedActive": 0,
        "pluginEntriesLeftDisabled": 0,
        "pluginOrderSource": None,
        "lootRulesFileWritten": 0,
        "lootRulesPlugins": 0,
        "lootRulesSource": None,
        "lootImport": {"status": "not_selected_or_not_in_bundle", "written": False},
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
    plugin_files = validated["plugin_order"] if selection.get("plugin_order", True) else []
    for member, relative in plugin_files:
        target = profile_dir / relative.name
        payload = bytes(members[member])
        if relative.name.casefold() == "plugins.txt":
            payload, plugin_activation_conversion = _normalize_mo2_plugins_for_vortex(payload, game_id)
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
    if selection.get("plugin_order", True):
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
                payload, plugin_activation_conversion = _normalize_mo2_plugins_for_vortex(plugins_text, game_id)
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
            "MO2 -> Vortex plugins.txt activation markers normalized: profile=%s format=%s entries=%d enabled=%d newly_marked_active=%d left_disabled=%d",
            profile_id, plugin_activation_conversion["format"],
            plugin_activation_conversion["pluginEntries"],
            plugin_activation_conversion["enabledPlugins"],
            plugin_activation_conversion["newlyMarkedActive"],
            plugin_activation_conversion["disabledPlugins"],
        )

    if selection.get("plugin_order", True):
        plugin_readback = _verify_plugin_payload_readback(
            profile_dir, expected_plugin_payloads, "Vortex profile"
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

    # LOOT custom rules/groups are separate from the native plugin order.
    # If selected, put them beside this profile's plugin files and let Vortex's
    # local_loot_rules feature keep them isolated from other profiles.
    if loot_member:
        payload = bytes(members[loot_member])
        loot_manifest = {"extensions": {
            "transferSelection": {"loot_userlist": True},
            "loot": {
                "userlistMember": loot_member,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "sourceScope": "profile",
            },
        }}
        loot_import = apply_loot_member(
            members, loot_manifest, game_id, game_name, profile_dir / "userlist.yaml", logger,
        )
        stats["lootImport"] = loot_import
        stats["lootRulesFileWritten"] = int(bool(loot_import.get("written")))
        stats["lootRulesSource"] = "selected_bundle_profile_userlist.yaml"
        try:
            yaml_module = _load_yaml_module(logger)
            parsed_loot = _parse_loot_yaml_document(yaml_module, payload, "bundle userlist.yaml")
            plugins = parsed_loot.get("plugins", []) if isinstance(parsed_loot, dict) else []
            stats["lootRulesPlugins"] = len(plugins) if isinstance(plugins, list) else 0
        except Exception:
            # apply_loot_member already logged/returned a safe failure result.
            stats["lootRulesPlugins"] = 0

    prepared_inis: list[tuple[Path, bytes]] = []
    for member, relative in ini_files:
        target = profile_dir / Path(*relative.parts)
        payload = bytes(members[member])
        if (game_id.casefold() in {"skyrimse", "skyrimspecialedition", "skyrimvr", "skyrim"}
                and relative.name.casefold() == "skyrim.ini" and meta.get("localSaves")):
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

    if stats["saveFilesWritten"] != len(save_files) or stats["gameSettingsWritten"] != len(ini_files):
        raise RuntimeError("Vortex profile-data restore count mismatch; refusing to report a complete import.")
    logger.info(
        "Vortex profile data restored and verified: save_files=%d game_setting_files=%d "
        "plugin_order_files=%d loadorder_entries=%d plugin_activation=%s source=%s profile_id=%s",
        stats["saveFilesWritten"], stats["gameSettingsWritten"],
        stats["pluginOrderFilesWritten"], stats["pluginOrderWritten"],
        stats["pluginActivationImported"], stats["pluginOrderSource"], profile_id,
    )
    return stats

def _loot_default_folder_name(game_id: str, game_name: str | None = None) -> str | None:
    """Return LOOT's normal per-game folder name when no settings entry exists."""
    key = str(game_id or "").strip().casefold()
    defaults = {
        "skyrimse": "Skyrim Special Edition",
        "skyrimspecialedition": "Skyrim Special Edition",
        "skyrimvr": "Skyrim VR",
        "skyrim": "Skyrim",
        "fallout4": "Fallout 4",
        "falloutnv": "Fallout New Vegas",
        "fallout3": "Fallout 3",
        "oblivion": "Oblivion",
        "starfield": "Starfield",
    }
    if key in defaults:
        return defaults[key]
    cleaned = str(game_name or "").strip()
    return cleaned or None


def _normalise_loot_game_token(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _read_loot_settings_games(settings_path: Path) -> dict[str, Any]:
    """Read LOOT's settings.toml without requiring a TOML dependency on Python 3.10."""
    if not settings_path.exists():
        return {"status": "settings_missing", "games": [], "error": None}
    try:
        if not _is_safe_file(settings_path):
            return {"status": "settings_unsafe", "games": [], "error": "settings.toml is not a regular safe file"}
        raw = settings_path.read_text(encoding="utf-8-sig")
        if len(raw) > 2 * 1024 * 1024:
            return {"status": "settings_too_large", "games": [], "error": "settings.toml exceeds 2 MiB"}
    except (OSError, UnicodeError) as exc:
        return {"status": "settings_read_error", "games": [], "error": f"{type(exc).__name__}: {exc}"}

    try:
        try:
            import tomllib  # Python 3.11+
        except ImportError:
            try:
                import tomli as tomllib  # type: ignore[no-redef]
            except ImportError:
                tomllib = None  # type: ignore[assignment]
        if tomllib is not None:
            parsed = tomllib.loads(raw)
            games = parsed.get("games", []) if isinstance(parsed, dict) else []
            if not isinstance(games, list):
                raise ValueError("settings.toml [[games]] entries are not an array")
            return {"status": "settings_read", "games": [g for g in games if isinstance(g, dict)], "error": None}

        # Python 3.10 fallback: the relevant LOOT fields are simple quoted
        # strings inside [[games]] blocks.
        games: list[dict[str, str]] = []
        current: dict[str, str] | None = None
        for line in raw.splitlines():
            if re.match(r"^\s*\[\[games\]\]\s*(?:#.*)?$", line):
                current = {}
                games.append(current)
                continue
            if current is None:
                continue
            match = re.match(r"^\s*(type|name|folder)\s*=\s*(.+?)\s*(?:#.*)?$", line)
            if not match:
                continue
            key, literal = match.groups()
            try:
                value = ast.literal_eval(literal)
            except (SyntaxError, ValueError):
                continue
            if isinstance(value, str):
                current[key] = value
        return {"status": "settings_read_fallback", "games": games, "error": None}
    except Exception as exc:
        return {"status": "settings_parse_error", "games": [], "error": f"{type(exc).__name__}: {exc}"}


def _safe_loot_folder_name(value: Any) -> str | None:
    """Accept only a single safe folder component from LOOT settings."""
    folder = str(value or "").strip()
    if not folder or folder in {".", ".."} or Path(folder).name != folder:
        return None
    if any(char in folder for char in ("/", "\\", "\x00")):
        return None
    return folder


def loot_userlist_search_diagnostics(game_id: str, game_name: str | None = None) -> dict[str, Any]:
    """Resolve the per-game LOOT userlist path from settings.toml or safe defaults.

    An absent userlist is not a lookup failure: LOOT allows creating it in the
    configured game folder. Unrelated game userlists are never used as fallback.
    """
    local_appdata = os.environ.get("LOCALAPPDATA")
    aliases = set(_LOOT_GAME_NAMES.get(str(game_id or "").casefold(), ()))
    if game_name and str(game_name).strip():
        aliases.add(str(game_name).strip().casefold())
    aliases = {value for value in aliases if value}
    if not local_appdata:
        return {
            "status": "localappdata_not_set", "searchRoot": None, "lootDataRoot": None,
            "settingsPath": None, "settingsStatus": "not_checked", "settingsError": None,
            "gameId": str(game_id or ""), "gameName": str(game_name or ""),
            "expectedPaths": [], "checkedPaths": [], "candidateFiles": [],
            "matchingFiles": [], "configuredGameFolders": [], "destinationPath": None,
            "resolvedPath": None, "scanError": "The LOCALAPPDATA environment variable is not set.",
        }

    # Official Windows default. LOOT's --loot-data-path is a launch argument,
    # not stored in settings.toml; honour a process environment override if set.
    loot_data_root = Path(os.environ.get("LOOT_DATA_PATH") or (Path(local_appdata) / "LOOT")).expanduser()
    search_root = loot_data_root / "games"
    settings_path = loot_data_root / "settings.toml"
    settings = _read_loot_settings_games(settings_path)
    tokens = {_normalise_loot_game_token(game_id)}
    tokens.update(_normalise_loot_game_token(alias) for alias in aliases)
    if game_name:
        tokens.add(_normalise_loot_game_token(game_name))
    tokens.discard("")

    invalid_settings = {"settings_unsafe", "settings_too_large", "settings_read_error", "settings_parse_error"}
    matching_entries: list[dict[str, Any]] = []
    if settings.get("status") not in invalid_settings | {"settings_missing"}:
        for entry in settings.get("games", []):
            entry_tokens = {_normalise_loot_game_token(entry.get(k)) for k in ("type", "name") if entry.get(k)}
            if entry_tokens & tokens:
                matching_entries.append(entry)
    configured_folders: list[str] = []
    for entry in matching_entries:
        folder = _safe_loot_folder_name(entry.get("folder"))
        if folder and folder not in configured_folders:
            configured_folders.append(folder)

    diagnostics: dict[str, Any] = {
        "status": "default_target_missing", "searchRoot": str(search_root),
        "lootDataRoot": str(loot_data_root), "settingsPath": str(settings_path),
        "settingsStatus": settings.get("status", "unknown"), "settingsError": settings.get("error"),
        "gameId": str(game_id or ""), "gameName": str(game_name or ""),
        "expectedPaths": [], "checkedPaths": [], "candidateFiles": [], "matchingFiles": [],
        "configuredGameFolders": configured_folders,
        "configuredGameEntries": [
            {"type": str(e.get("type") or ""), "name": str(e.get("name") or ""), "folder": str(e.get("folder") or "")}
            for e in matching_entries
        ],
        "destinationPath": None, "resolvedPath": None, "scanError": None,
    }
    if settings.get("status") in invalid_settings:
        diagnostics.update({"status": settings["status"], "scanError": settings.get("error")})
        return diagnostics
    if len(configured_folders) > 1:
        diagnostics.update({"status": "ambiguous_configured_games"})
        diagnostics["expectedPaths"] = [str(search_root / folder / "userlist.yaml") for folder in configured_folders]
        diagnostics["checkedPaths"] = list(diagnostics["expectedPaths"])
        return diagnostics

    candidate_files: list[Path] = []
    child_dirs: list[Path] = []
    if search_root.is_dir():
        try:
            child_dirs = sorted(
                (p for p in search_root.iterdir() if p.is_dir() and not p.is_symlink()),
                key=lambda p: p.name.casefold(),
            )
            candidate_files = [p / "userlist.yaml" for p in child_dirs
                               if (p / "userlist.yaml").is_file() and not (p / "userlist.yaml").is_symlink()]
        except OSError as exc:
            diagnostics.update({"status": "scan_error", "scanError": f"{type(exc).__name__}: {exc}"})
            diagnostics["candidateFiles"] = [str(p) for p in candidate_files]
            return diagnostics

    matching_names = set(tokens)
    configured_folder = configured_folders[0] if configured_folders else None
    if configured_folder:
        matching_names.add(_normalise_loot_game_token(configured_folder))
    matching_files = [p for p in candidate_files if _normalise_loot_game_token(p.parent.name) in matching_names]

    expected_folders = [configured_folder] if configured_folder else []
    if not expected_folders:
        matching_dirs = [p for p in child_dirs if _normalise_loot_game_token(p.name) in matching_names]
        if len(matching_dirs) == 1:
            expected_folders = [matching_dirs[0].name]
        elif len(matching_dirs) > 1:
            diagnostics.update({"status": "ambiguous_game_folders"})
            diagnostics["expectedPaths"] = [str(search_root / p.name / "userlist.yaml") for p in matching_dirs]
            diagnostics["checkedPaths"] = diagnostics["expectedPaths"]
            diagnostics["candidateFiles"] = [str(p) for p in candidate_files]
            diagnostics["matchingFiles"] = [str(p) for p in matching_files]
            return diagnostics
    if not expected_folders:
        default_folder = _safe_loot_folder_name(_loot_default_folder_name(game_id, game_name))
        if default_folder:
            expected_folders = [default_folder]
    if not expected_folders:
        diagnostics.update({"status": "no_safe_game_folder"})
        return diagnostics

    expected_paths = [str(search_root / folder / "userlist.yaml") for folder in expected_folders]
    checked = [str(p / "userlist.yaml") for p in child_dirs]
    diagnostics.update({
        "expectedPaths": expected_paths,
        "checkedPaths": list(dict.fromkeys(checked + expected_paths)),
        "candidateFiles": [str(p) for p in candidate_files],
        "matchingFiles": [str(p) for p in matching_files],
    })
    if len(matching_files) > 1:
        diagnostics.update({"status": "ambiguous_candidates"})
        return diagnostics
    if len(matching_files) == 1:
        destination = matching_files[0]
        status = "matched_existing_target"
    else:
        destination = search_root / expected_folders[0] / "userlist.yaml"
        status = "configured_target_missing" if configured_folder else "default_target_missing"
        if destination.is_file():
            status = "matched_existing_target"
    diagnostics.update({"status": status, "destinationPath": str(destination), "resolvedPath": str(destination)})
    return diagnostics


def detect_loot_userlist(game_id: str, game_name: str | None = None) -> Path | None:
    """Find an existing LOOT per-game userlist, not a future destination."""
    diagnostics = loot_userlist_search_diagnostics(game_id, game_name)
    resolved = diagnostics.get("resolvedPath")
    if diagnostics.get("status") == "matched_existing_target" and isinstance(resolved, str):
        return Path(resolved)
    return None


def vortex_userlist_path(user_data: str | Path, game_id: str) -> Path:
    r"""Return Vortex's game-wide LOOT rules/groups path.

    This is the fallback used when a Vortex profile does not have its own
    ``local_loot_rules`` feature enabled.
    """
    game = str(game_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", game):
        raise ValueError(f"Invalid Vortex game ID for userlist path: {game!r}")
    root = Path(user_data).expanduser()
    exact = root / game / "userlist.yaml"
    if exact.is_file():
        return exact
    aliases = _LOOT_GAME_NAMES.get(game.casefold(), ())
    existing = [root / alias / "userlist.yaml" for alias in aliases
                if re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", alias)
                and (root / alias / "userlist.yaml").is_file()]
    if len(existing) == 1:
        return existing[0]
    return exact


def vortex_profile_userlist_path(user_data: str | Path, game_id: str, profile_id: str) -> Path:
    """Return the selected Vortex profile's local LOOT rules/groups file.

    Vortex supports profile-local LOOT rules through the profile feature flag
    ``local_loot_rules``. The file lives beside that profile's plugins.txt and
    loadorder.txt, under ``<user-data>/<game>/profiles/<profile-id>``.
    """
    game = str(game_id or "").strip()
    profile = str(profile_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", game):
        raise ValueError(f"Invalid Vortex game ID for profile userlist path: {game!r}")
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", profile):
        raise ValueError(f"Invalid Vortex profile ID for profile userlist path: {profile!r}")
    return Path(user_data).expanduser() / game / "profiles" / profile / "userlist.yaml"


def _load_yaml_module(logger: logging.Logger):
    """Load PyYAML; install it into the per-user dependency cache only if needed."""
    try:
        return importlib.import_module("yaml")
    except ImportError:
        from .dependency_setup import ensure_pyyaml_available
        available, diagnostic = ensure_pyyaml_available()
        if not available:
            raise RuntimeError(f"PyYAML is required to safely merge LOOT userlists: {diagnostic}")
        logger.info("LOOT YAML support dependency ready: %s", diagnostic)
        return importlib.import_module("yaml")


def _loot_list_identity(item: Any) -> tuple[str, str] | None:
    if isinstance(item, dict):
        name = item.get("name")
        if isinstance(name, str) and name.strip():
            return ("name", name.strip().casefold())
    if isinstance(item, str):
        return ("value", item.casefold())
    return None


def _merge_loot_yaml_values(existing: Any, incoming: Any) -> Any:
    """Merge LOOT YAML, preserving old entries while applying incoming source values."""
    if isinstance(existing, dict) and isinstance(incoming, dict):
        merged = copy.deepcopy(existing)
        for key, value in incoming.items():
            merged[key] = (_merge_loot_yaml_values(merged[key], value)
                           if key in merged else copy.deepcopy(value))
        return merged
    if isinstance(existing, list) and isinstance(incoming, list):
        merged = copy.deepcopy(existing)
        positions: dict[tuple[str, str], int] = {}
        for index, item in enumerate(merged):
            identity = _loot_list_identity(item)
            if identity is not None and identity not in positions:
                positions[identity] = index
        for item in incoming:
            identity = _loot_list_identity(item)
            if identity is not None and identity in positions:
                index = positions[identity]
                merged[index] = _merge_loot_yaml_values(merged[index], item)
            elif item not in merged:
                if identity is not None:
                    positions[identity] = len(merged)
                merged.append(copy.deepcopy(item))
        return merged
    return copy.deepcopy(incoming)


def _parse_loot_yaml_document(yaml_module: Any, payload: bytes, label: str) -> Any:
    try:
        value = yaml_module.safe_load(payload.decode("utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"Could not parse {label} as safe LOOT YAML: {type(exc).__name__}: {exc}") from exc
    if value is None:
        return {}
    if not isinstance(value, (dict, list)):
        raise ValueError(f"{label} has an unsupported LOOT YAML root type: {type(value).__name__}")
    return value


def load_selected_loot_userlist_document(
    manifest: dict[str, Any], members: dict[str, bytes], logger: logging.Logger,
) -> dict[str, Any] | None:
    """Load the selected, hash-verified LOOT userlist for offline requirement analysis.

    A malformed optional userlist must not prevent the mod/profile transfer; its
    existing import path reports the userlist failure separately. The dependency
    resolver simply omits this extra evidence source in that case.
    """
    member = selected_loot_userlist_member(manifest, members)
    if member is None:
        return None
    try:
        document = _parse_loot_yaml_document(_load_yaml_module(logger), bytes(members[member]), member)
    except Exception as exc:
        logger.warning("LOOT userlist could not be parsed for offline dependency analysis; continuing without LOOT req edges: %s", exc)
        return None
    if not isinstance(document, dict):
        logger.warning("LOOT userlist root is not a mapping; continuing without offline LOOT req analysis")
        return None
    plugins = document.get("plugins")
    if plugins is not None and not isinstance(plugins, list):
        logger.warning("LOOT userlist plugins field is not a list; continuing without offline LOOT req analysis")
        return None
    return document


def _loot_exact_rule_name(value: Any) -> str | None:
    """Return an exact LOOT plugin filename; regex patterns are not guessed."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or any(char in name for char in r":\*?|\\"):
        return None
    return name


def _loot_group_name(value: Any) -> str | None:
    """Return a literal LOOT group name (group labels are not plugin regexes)."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    return name or None


def _loot_file_rule_name(value: Any) -> str | None:
    """Read a LOOT file-set item, excluding conditional and regex entries."""
    if isinstance(value, str):
        return _loot_exact_rule_name(value)
    if isinstance(value, dict):
        # Conditions are evaluated against installed files / plugin state. A
        # static validator cannot safely decide whether such a rule applies.
        if value.get("condition"):
            return None
        return _loot_exact_rule_name(value.get("name"))
    return None


def _loot_rule_values(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _loot_graph_cycles(adjacency: dict[str, set[str]]) -> list[list[str]]:
    """Return deterministic cyclic SCCs using iterative Kosaraju traversal."""
    nodes = sorted(set(adjacency) | {target for edges in adjacency.values() for target in edges},
                   key=str.casefold)
    visited: set[str] = set()
    finish_order: list[str] = []
    for root in nodes:
        if root in visited:
            continue
        visited.add(root)
        pending: list[tuple[str, Any]] = [(root, iter(sorted(adjacency.get(root, set()), key=str.casefold)))]
        while pending:
            node, children = pending[-1]
            try:
                target = next(children)
            except StopIteration:
                finish_order.append(node)
                pending.pop()
                continue
            if target not in visited:
                visited.add(target)
                pending.append((target, iter(sorted(adjacency.get(target, set()), key=str.casefold))))

    reverse: dict[str, set[str]] = {node: set() for node in nodes}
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
        todo = [root]
        visited.add(root)
        while todo:
            node = todo.pop()
            component.append(node)
            for target in sorted(reverse.get(node, set()), key=str.casefold, reverse=True):
                if target not in visited:
                    visited.add(target)
                    todo.append(target)
        if len(component) > 1 or root in adjacency.get(root, set()):
            components.append(sorted(component, key=str.casefold))
    components.sort(key=lambda component: tuple(item.casefold() for item in component))
    return components


def _analyze_loot_rule_cycles(document: Any) -> dict[str, Any]:
    """Detect cycles in explicit userlist group, after and req rules.

    LOOT plugin master dependencies live in plugin headers, not userlist.yaml;
    this check intentionally covers only the portable userlist constraints.
    Conditional and regex rules are skipped because their applicability cannot
    be determined safely without LOOT's runtime context.
    """
    if not isinstance(document, dict):
        return {"groupCycles": [], "pluginCycles": [], "groupCount": 0, "pluginCount": 0,
                "groupEdges": 0, "pluginEdges": 0}

    groups_raw = document.get("groups", [])
    plugins_raw = document.get("plugins", [])
    groups_raw = groups_raw if isinstance(groups_raw, list) else []
    plugins_raw = plugins_raw if isinstance(plugins_raw, list) else []

    group_names: dict[str, str] = {}
    group_graph: dict[str, set[str]] = {}
    for entry in groups_raw:
        if not isinstance(entry, dict) or entry.get("condition"):
            continue
        name = _loot_group_name(entry.get("name"))
        if name is None:
            continue
        key = name.casefold()
        group_names.setdefault(key, name)
        group_graph.setdefault(key, set())
        for dependency in _loot_rule_values(entry.get("after")):
            earlier = _loot_group_name(dependency)
            if earlier is None:
                continue
            earlier_key = earlier.casefold()
            group_names.setdefault(earlier_key, earlier)
            group_graph.setdefault(earlier_key, set()).add(key)
            group_graph.setdefault(key, set())

    plugin_names: dict[str, str] = {}
    plugin_groups: dict[str, set[str]] = {}
    plugin_graph: dict[str, set[str]] = {}
    plugin_entries: list[tuple[str, dict[str, Any]]] = []
    for entry in plugins_raw:
        if not isinstance(entry, dict) or entry.get("condition"):
            continue
        name = _loot_exact_rule_name(entry.get("name"))
        if name is None:
            continue
        plugin_key = name.casefold()
        plugin_names.setdefault(plugin_key, name)
        plugin_graph.setdefault(plugin_key, set())
        plugin_entries.append((plugin_key, entry))
        group_name = _loot_group_name(entry.get("group")) or "default"
        group_key = group_name.casefold()
        group_names.setdefault(group_key, group_name)
        plugin_groups.setdefault(group_key, set()).add(plugin_key)
        group_graph.setdefault(group_key, set())

    for plugin_key, entry in plugin_entries:
        for rule_key in ("after", "req"):
            for raw_reference in _loot_rule_values(entry.get(rule_key)):
                reference_name = _loot_file_rule_name(raw_reference)
                if reference_name is None:
                    continue
                reference_key = reference_name.casefold()
                # Only installed/explicitly represented plugin pairs can be
                # checked. Missing files are left to LOOT's native diagnostics.
                if reference_key not in plugin_names:
                    continue
                plugin_graph.setdefault(reference_key, set()).add(plugin_key)
                plugin_graph.setdefault(plugin_key, set())

    # Expand group ordering to plugin edges. LOOT group relationships are
    # transitive, including through groups with no installed plugins.
    group_nodes = sorted(group_graph, key=str.casefold)
    for earlier_group in group_nodes:
        reachable: set[str] = set()
        pending = list(group_graph.get(earlier_group, set()))
        while pending:
            current = pending.pop()
            if current in reachable:
                continue
            reachable.add(current)
            pending.extend(group_graph.get(current, set()) - reachable)
        for later_group in reachable:
            for earlier_plugin in plugin_groups.get(earlier_group, set()):
                for later_plugin in plugin_groups.get(later_group, set()):
                    if earlier_plugin != later_plugin:
                        plugin_graph.setdefault(earlier_plugin, set()).add(later_plugin)

    group_cycles = [
        [group_names.get(key, key) for key in component]
        for component in _loot_graph_cycles(group_graph)
    ]
    plugin_cycles = [
        [plugin_names.get(key, key) for key in component]
        for component in _loot_graph_cycles(plugin_graph)
    ]
    return {
        "groupCycles": group_cycles,
        "pluginCycles": plugin_cycles,
        "groupCount": len(group_names),
        "pluginCount": len(plugin_names),
        "groupEdges": sum(len(edges) for edges in group_graph.values()),
        "pluginEdges": sum(len(edges) for edges in plugin_graph.values()),
    }


def loot_import_issue_message(result: dict[str, Any]) -> str:
    """Build a concise, actionable description for incomplete LOOT imports."""
    status = str(result.get("status") or "unknown")
    if status == "cycle_detected":
        diagnostics = result.get("ruleCycleDiagnostics") if isinstance(result.get("ruleCycleDiagnostics"), dict) else {}
        details: list[str] = []
        for cycle in diagnostics.get("groupCycles", []) if isinstance(diagnostics.get("groupCycles"), list) else []:
            if isinstance(cycle, list):
                details.append("group cycle component: " + ", ".join(str(item) for item in cycle))
        for cycle in diagnostics.get("pluginCycles", []) if isinstance(diagnostics.get("pluginCycles"), list) else []:
            if isinstance(cycle, list):
                details.append("plugin cycle component: " + ", ".join(str(item) for item in cycle))
        suffix = "; ".join(details) if details else "cycle details are in Dependencies.log"
        return "Cyclic LOOT rules detected; userlist.yaml was left unchanged (" + suffix + ")."
    return str(result.get("error") or status)


def apply_loot_member(members: dict[str, bytes], manifest: dict[str, Any],
                      game_id: str, game_name: str | None,
                      explicit_target: Path | None, logger: logging.Logger) -> dict[str, Any]:
    """Restore/merge a bundle LOOT userlist into the explicitly chosen LOOT target."""
    extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    loot = extensions.get("loot") if isinstance(extensions.get("loot"), dict) else {}
    member = loot.get("userlistMember")
    if not member or member not in members:
        return {"status": "not_in_bundle", "written": False}
    search_diagnostics = None
    if explicit_target is not None:
        target = explicit_target
        logger.info("LOOT target path was explicitly supplied: %s", target)
    else:
        search_diagnostics = loot_userlist_search_diagnostics(game_id, game_name)
        target_value = search_diagnostics.get("destinationPath") or search_diagnostics.get("resolvedPath")
        target = Path(target_value) if isinstance(target_value, str) and target_value else None
        logger.info(
            "LOOT target resolution: game_id=%r game_name=%r status=%s data_root=%s settings=%s",
            game_id, game_name, search_diagnostics.get("status"),
            search_diagnostics.get("lootDataRoot"), search_diagnostics.get("settingsPath"),
        )
        logger.info("LOOT settings status: %s; configured game entries: %s",
                    search_diagnostics.get("settingsStatus"), search_diagnostics.get("configuredGameEntries", []))
        logger.info("LOOT target lookup expected paths: %s", search_diagnostics.get("expectedPaths", []))
        logger.info("LOOT target lookup checked paths: %s", search_diagnostics.get("checkedPaths", []))
        logger.info("LOOT target lookup existing userlist.yaml files: %s", search_diagnostics.get("candidateFiles", []))
        if search_diagnostics.get("scanError"):
            logger.warning("LOOT target lookup encountered an error: %s", search_diagnostics["scanError"])
    if target is None:
        logger.warning(
            "Bundle contains LOOT rules but a safe destination could not be resolved; status=%s settings=%s error=%s expected=%s candidates=%s",
            (search_diagnostics or {}).get("status"), (search_diagnostics or {}).get("settingsPath"),
            (search_diagnostics or {}).get("scanError"), (search_diagnostics or {}).get("expectedPaths", []),
            (search_diagnostics or {}).get("candidateFiles", []),
        )
        return {"status": "target_not_found", "written": False, "searchDiagnostics": search_diagnostics or {}}

    target = target.expanduser()
    if target.is_symlink() or (target.exists() and not target.is_file()):
        message = f"LOOT destination is not a regular file path: {target}"
        logger.warning("LOOT userlist was not changed: %s", message)
        return {"status": "merge_failed", "written": False, "target": str(target),
                "error": message, "searchDiagnostics": search_diagnostics or {}}
    target = target.resolve()
    payload = bytes(members[member])
    existing_document = None
    merge_stats = {"existingPlugins": 0, "incomingPlugins": 0, "mergedPlugins": 0, "newPlugins": 0}
    try:
        yaml_module = _load_yaml_module(logger)
        incoming_document = _parse_loot_yaml_document(yaml_module, payload, "source userlist.yaml")
        merged_document = incoming_document
        if target.is_file():
            existing_bytes = target.read_bytes()
            if hashlib.sha256(existing_bytes).digest() == hashlib.sha256(payload).digest():
                existing_document = _parse_loot_yaml_document(
                    yaml_module, existing_bytes, "existing target userlist.yaml"
                )
                merged_document = existing_document
                existing_plugins = existing_document.get("plugins", []) if isinstance(existing_document, dict) else []
                incoming_plugins = incoming_document.get("plugins", []) if isinstance(incoming_document, dict) else []
                merge_stats["existingPlugins"] = len(existing_plugins) if isinstance(existing_plugins, list) else 0
                merge_stats["incomingPlugins"] = len(incoming_plugins) if isinstance(incoming_plugins, list) else 0
                merge_stats["mergedPlugins"] = len(existing_plugins) if isinstance(existing_plugins, list) else 0
                merge_stats["newPlugins"] = 0
            else:
                existing_document = _parse_loot_yaml_document(yaml_module, existing_bytes, "existing target userlist.yaml")
                existing_plugins = existing_document.get("plugins", []) if isinstance(existing_document, dict) else []
                incoming_plugins = incoming_document.get("plugins", []) if isinstance(incoming_document, dict) else []
                merge_stats["existingPlugins"] = len(existing_plugins) if isinstance(existing_plugins, list) else 0
                merge_stats["incomingPlugins"] = len(incoming_plugins) if isinstance(incoming_plugins, list) else 0
                merged_document = _merge_loot_yaml_values(existing_document, incoming_document)
                merged_plugins = merged_document.get("plugins", []) if isinstance(merged_document, dict) else []
                merge_stats["mergedPlugins"] = len(merged_plugins) if isinstance(merged_plugins, list) else 0
                merge_stats["newPlugins"] = max(0, merge_stats["mergedPlugins"] - merge_stats["existingPlugins"])

        cycle_diagnostics = _analyze_loot_rule_cycles(merged_document)
        if cycle_diagnostics["groupCycles"] or cycle_diagnostics["pluginCycles"]:
            for cycle in cycle_diagnostics["groupCycles"]:
                logger.error("LOOT group-rule cycle component detected; target userlist.yaml was left unchanged; involved groups=%s",
                             ", ".join(cycle))
            for cycle in cycle_diagnostics["pluginCycles"]:
                logger.error("LOOT plugin-rule cycle component detected; target userlist.yaml was left unchanged; involved plugins=%s",
                             ", ".join(cycle))
            return {
                "status": "cycle_detected", "written": False, "target": str(target),
                "ruleCycleDiagnostics": cycle_diagnostics, "mergeStats": merge_stats,
                "searchDiagnostics": search_diagnostics or {},
            }
        logger.debug(
            "LOOT userlist rule graph checked: groups=%d group_edges=%d plugins=%d plugin_edges=%d; "
            "binary plugin master headers are outside userlist.yaml and remain subject to LOOT native validation",
            cycle_diagnostics["groupCount"], cycle_diagnostics["groupEdges"],
            cycle_diagnostics["pluginCount"], cycle_diagnostics["pluginEdges"],
        )
        if target.is_file() and merged_document == existing_document:
            logger.info("Existing LOOT userlist already contains all incoming rules; no write required: %s", target)
            return {"status": "already_identical", "written": False, "target": str(target),
                    "mergeStats": merge_stats, "ruleCycleDiagnostics": cycle_diagnostics,
                    "searchDiagnostics": search_diagnostics or {}}
    except Exception as exc:
        logger.warning("LOOT userlist was not changed because safe YAML validation/merge failed: %s", exc)
        return {"status": "merge_failed", "written": False, "target": str(target),
                "error": f"{type(exc).__name__}: {exc}", "searchDiagnostics": search_diagnostics or {}}

    from .companion import _unique_backup_path
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    output_payload = payload
    if existing_document is not None:
        backup = _unique_backup_path(target)
        shutil.copy2(target, backup)
        output_payload = yaml_module.safe_dump(
            merged_document, allow_unicode=True, sort_keys=False, default_flow_style=False, width=120,
        ).encode("utf-8")
    temp = target.with_name(target.name + ".mvtb.tmp")
    try:
        temp.write_bytes(output_payload)
        os.replace(temp, target)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    known_game_folders = {str(game_id).casefold()}
    known_game_folders.update(
        alias.casefold() for alias in _LOOT_GAME_NAMES.get(str(game_id or "").casefold(), ())
        if re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", alias)
    )
    is_vortex_game_userlist = target.name.casefold() == "userlist.yaml" and target.parent.name.casefold() in known_game_folders
    is_vortex_profile_userlist = (
        target.name.casefold() == "userlist.yaml"
        and target.parent.parent.name.casefold() == "profiles"
        and bool(re.fullmatch(r"[A-Za-z0-9_-]{3,80}", target.parent.name))
    )
    if is_vortex_profile_userlist:
        scope = "vortex_profile_local"
    elif is_vortex_game_userlist:
        scope = "vortex_game_global"
    else:
        scope = "loot_game_global"
    operation = "merged" if existing_document is not None else "created"
    logger.info("Imported LOOT userlist (%s) to %s; scope=%s backup=%s merge_stats=%s",
                operation, target, scope, backup, merge_stats)
    return {"status": "merged" if existing_document is not None else "imported",
            "written": True, "target": str(target), "scope": scope, "operation": operation,
            "backup": str(backup) if backup else None, "mergeStats": merge_stats,
            "searchDiagnostics": search_diagnostics or {}}

