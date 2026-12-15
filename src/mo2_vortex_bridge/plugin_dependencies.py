"""Read Bethesda plugin header masters without loading plugin payloads.

The parser is intentionally read-only, bounded, and dependency-free. It reads
only TES4 header records from ESP/ESM/ESL files and never interprets arbitrary
plugin records as mod-manager dependencies.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
import stat
import struct
import zlib
from typing import Any

_PLUGIN_SUFFIXES = {".esp", ".esm", ".esl"}
_MAX_HEADER_DATA = 8 * 1024 * 1024
_MAX_PLUGIN_FILES_PER_MOD = 4096
_MAX_WALK_ENTRIES_PER_MOD = 250_000


def _is_link_or_reparse(path: Path, info: os.stat_result | None = None) -> bool:
    try:
        info = info or path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def parse_tes4_plugin_masters(path: Path) -> list[str] | None:
    """Return TES4 MAST names; None means the file is not a readable TES4 plugin."""
    try:
        with path.open("rb") as handle:
            record_header = handle.read(24)
            if len(record_header) < 24 or record_header[:4] != b"TES4":
                return None
            data_size = struct.unpack_from("<I", record_header, 4)[0]
            flags = struct.unpack_from("<I", record_header, 8)[0]
            if data_size <= 0 or data_size > _MAX_HEADER_DATA:
                return None
            raw = handle.read(data_size)
            if len(raw) != data_size:
                return None
    except (OSError, ValueError, struct.error):
        return None

    if flags & 0x00040000:  # Record is compressed; the first DWORD is the unpacked size.
        if len(raw) < 4:
            return None
        expected_size = struct.unpack_from("<I", raw, 0)[0]
        if expected_size <= 0 or expected_size > _MAX_HEADER_DATA:
            return None
        try:
            decompressor = zlib.decompressobj()
            payload = decompressor.decompress(raw[4:], _MAX_HEADER_DATA + 1)
            if len(payload) > _MAX_HEADER_DATA or not decompressor.eof:
                return None
        except zlib.error:
            return None
        if len(payload) != expected_size:
            return None
    else:
        payload = raw

    masters: list[str] = []
    offset = 0
    extended_size: int | None = None
    while offset + 6 <= len(payload):
        signature = payload[offset:offset + 4]
        sub_size = struct.unpack_from("<H", payload, offset + 4)[0]
        offset += 6
        if signature == b"XXXX":
            if sub_size != 4 or offset + 4 > len(payload):
                return None
            extended_size = struct.unpack_from("<I", payload, offset)[0]
            offset += 4
            continue
        actual_size = extended_size if extended_size is not None else sub_size
        extended_size = None
        if actual_size < 0 or offset + actual_size > len(payload):
            return None
        value = payload[offset:offset + actual_size]
        offset += actual_size
        if signature == b"MAST":
            name = value.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            if name:
                masters.append(name)
    return masters


def scan_mod_plugin_masters(mod_folder: Path, logger: logging.Logger | None = None) -> dict[str, Any]:
    """Collect plugin paths and TES4 master metadata from a single mod folder."""
    plugin_files: list[str] = []
    dependencies: list[dict[str, Any]] = []
    parsed_plugin_files: list[str] = []
    visited = 0
    pending = [mod_folder]
    while pending and visited < _MAX_WALK_ENTRIES_PER_MOD:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited >= _MAX_WALK_ENTRIES_PER_MOD:
                        break
                    try:
                        info = entry.stat(follow_symlinks=False)
                        child = Path(entry.path)
                        if _is_link_or_reparse(child, info):
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(child)
                            continue
                        if not stat.S_ISREG(info.st_mode) or child.suffix.casefold() not in _PLUGIN_SUFFIXES:
                            continue
                        try:
                            relative = child.relative_to(mod_folder).as_posix()
                        except ValueError:
                            continue
                        plugin_files.append(relative)
                        masters = parse_tes4_plugin_masters(child)
                        if masters is not None:
                            parsed_plugin_files.append(relative)
                        if masters:
                            dependencies.append({
                                "pluginFile": relative,
                                "masters": masters,
                                "source": "TES4.MAST",
                            })
                        if len(plugin_files) >= _MAX_PLUGIN_FILES_PER_MOD:
                            pending.clear()
                            break
                    except OSError:
                        continue
        except OSError:
            continue

    plugin_files.sort(key=str.casefold)
    dependencies.sort(key=lambda value: str(value.get("pluginFile") or "").casefold())
    parsed_plugin_files.sort(key=str.casefold)
    if visited >= _MAX_WALK_ENTRIES_PER_MOD and logger:
        logger.warning(
            "Plugin dependency scan reached its bounded directory-entry limit: mod_folder=%s limit=%d",
            mod_folder, _MAX_WALK_ENTRIES_PER_MOD,
        )
    if len(plugin_files) >= _MAX_PLUGIN_FILES_PER_MOD and logger:
        logger.warning(
            "Plugin dependency scan reached its bounded plugin-file limit: mod_folder=%s limit=%d",
            mod_folder, _MAX_PLUGIN_FILES_PER_MOD,
        )
    return {"pluginFiles": plugin_files, "pluginMasterDependencies": dependencies,
            "parsedPluginFiles": parsed_plugin_files}


def resolve_vortex_mod_staging_folder(state: dict[str, Any], user_data_root: Path,
                                      game_id: str, installation_path: Any) -> Path | None:
    """Resolve one Vortex mod payload beneath the configured staging directory."""
    if not isinstance(installation_path, str) or not installation_path.strip():
        return None
    raw_relative = installation_path.replace("\\", "/").strip()
    relative = Path(raw_relative)
    if relative.is_absolute() or not relative.parts or any(part in {"..", ".", ""} for part in relative.parts):
        return None
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    mods_settings = settings.get("mods") if isinstance(settings.get("mods"), dict) else {}
    install_paths = mods_settings.get("installPath")
    raw_root: Any = None
    if isinstance(install_paths, dict):
        raw_root = install_paths.get(game_id)
        if raw_root is None:
            raw_root = next((value for key, value in install_paths.items()
                             if str(key).casefold() == game_id.casefold()), None)
    if isinstance(raw_root, dict):
        raw_root = raw_root.get("path") or raw_root.get("value")
    if not isinstance(raw_root, str) or not raw_root.strip():
        raw_root = "{USERDATA}/{GAME}/mods"
    username = (os.environ.get("USERNAME") or os.environ.get("USER") or Path.home().name).strip()
    resolved_root = raw_root
    for token, value in {
        "{USERDATA}": str(user_data_root), "{USERNAME}": username, "{GAME}": game_id,
    }.items():
        import re
        resolved_root = re.sub(re.escape(token), lambda _match, replacement=value: replacement,
                               resolved_root, flags=re.IGNORECASE)
    candidate_root = Path(os.path.expandvars(resolved_root.replace("\\", os.sep).replace("/", os.sep))).expanduser()
    if not candidate_root.is_absolute():
        candidate_root = user_data_root / candidate_root
    try:
        staging_root = candidate_root.resolve(strict=False)
        candidate = (staging_root / relative).resolve(strict=False)
        if not candidate.is_relative_to(staging_root) or not candidate.is_dir():
            return None
        return candidate
    except (OSError, RuntimeError, ValueError):
        return None


def annotate_plugin_master_targets(
    records: list[dict[str, Any]], logger: logging.Logger | None = None, *, game_id: str | None = None,
) -> None:
    """Attach unambiguous source-mod owners and identify known game masters."""
    base_game_masters: set[str] = set()
    normalized_game_id = ""
    if game_id:
        # Keep the canonical per-game list in the requirement resolver; use a
        # local import here to avoid duplicating its game-specific definitions.
        from .requirement_resolver import _base_game_masters, _game_key
        normalized_game_id = _game_key(str(game_id))
        base_game_masters = {
            Path(str(value).replace("\\", "/")).name.casefold()
            for value in _base_game_masters(str(game_id))
        }
    owners: dict[str, set[str]] = {}
    names: dict[str, str] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        record_id = str(record.get("id") or "").strip()
        record_name = str(record.get("name") or record_id)
        for plugin in record.get("pluginFiles", []) if isinstance(record.get("pluginFiles"), list) else []:
            basename = Path(str(plugin).replace("\\", "/")).name.casefold()
            if basename and record_id:
                owners.setdefault(basename, set()).add(record_id)
                names[record_id] = record_name

    for record in records:
        if not isinstance(record, dict):
            continue
        record_id = str(record.get("id") or "").strip()
        entries = record.get("pluginMasterDependencies")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            resolved_masters: list[dict[str, Any]] = []
            for master in entry.get("masters", []) if isinstance(entry.get("masters"), list) else []:
                basename = Path(str(master).replace("\\", "/")).name.casefold()
                targets = sorted(owners.get(basename, set()))
                target: dict[str, Any] = {"plugin": str(master)}
                is_skyrim_creation_club = (
                    normalized_game_id in {"skyrimse", "skyrimvr"}
                    and bool(re.fullmatch(r"cc[a-z]{4,8}\d{3}-.+\.(?:esm|esl|esp)", basename))
                )
                if basename in base_game_masters or is_skyrim_creation_club:
                    target["targetStatus"] = "game_master"
                elif record_id and record_id in targets:
                    # The master file is packaged in the same mod folder as the
                    # plugin that references it. Keep the fact in metadata, but
                    # do not model it as a cross-mod dependency.
                    target.update({"targetModRef": record_id,
                                   "targetModName": names.get(record_id),
                                   "targetStatus": "provided_within_same_mod"})
                elif len(targets) == 1:
                    target.update({"targetModRef": targets[0], "targetModName": names.get(targets[0]),
                                   "targetStatus": "unique_source_mod"})
                elif len(targets) > 1:
                    target.update({"targetModRefs": targets, "targetStatus": "ambiguous_source_mod"})
                else:
                    target["targetStatus"] = "not_in_selected_source_mods_or_game_master"
                resolved_masters.append(target)
            entry["resolvedMasters"] = resolved_masters
            if logger:
                logger.debug(
                    "Bethesda plugin master dependency: owner=%s plugin=%s master_count=%d mappings=%s",
                    record.get("name") or record.get("id"), entry.get("pluginFile"),
                    len(resolved_masters),
                    "; ".join(
                        f"{item.get('plugin')}->{item.get('targetModName') or item.get('targetStatus')}"
                        for item in resolved_masters
                    ),
                )
    if logger:
        parsed_count = sum(len(record.get("pluginMasterDependencies", []))
                           for record in records if isinstance(record, dict)
                           and isinstance(record.get("pluginMasterDependencies"), list))
        logger.info("Bethesda plugin master scan: mods=%d plugin_header_records=%d unique_master_owners=%d",
                    len(records), parsed_count, len(owners))
