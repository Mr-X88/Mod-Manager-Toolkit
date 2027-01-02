"""Portable, restorable backups for MO2 instances and Vortex user-data/staging.

Backups are ZIP64 containers with an explicit manifest. Vortex's current state
is read from its live state.v2 database (Vortex CLI for file-backed databases,
read-only LevelDB snapshot for legacy databases). Quick backups exclude mod
payload directories while preserving the metadata and profile files that a
transfer may replace.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import filecmp
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import time
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .app_paths import data_root
from .privacy import expand_restore_path, portable_restore_path
from .selection import normalize_selection
from .mo2_instance import mo2_instance_paths

BACKUP_FORMAT = "mo2-vortex-transfer-backup"
BACKUP_VERSION = 2
BACKUP_SUFFIX = ".mvtbackup"
MAX_VORTEX_METADATA_BACKUP_BYTES = 2 * 1024 * 1024 * 1024


def default_backup_directory() -> Path:
    """Return the portable backups folder beside the extracted application.

    The backups remain next to the program, see ``app_paths.data_root``.
    """
    return data_root() / "backups"


def new_pre_transfer_backup_path(
    manager: str, *, now: datetime | None = None, directory: str | Path | None = None,
) -> Path:
    """Return a clearly named automatic pre-transfer backup path.

    The requested format is ``Backup_MO2_YYYY_MM_DD_HH-MM.mvtbackup`` (or
    ``Backup_Vortex_...``).  A numeric suffix is added if two transfers begin
    within the same minute; an existing backup is never overwritten.
    """
    manager_name = "MO2" if str(manager).strip().casefold() == "mo2" else "Vortex"
    stamp = (now or datetime.now()).strftime("%Y_%m_%d_%H-%M")
    folder = Path(directory).expanduser().resolve() if directory is not None else default_backup_directory()
    folder.mkdir(parents=True, exist_ok=True)
    candidate = folder / f"Backup_{manager_name}_{stamp}{BACKUP_SUFFIX}"
    suffix = 2
    while candidate.exists():
        candidate = folder / f"Backup_{manager_name}_{stamp}_{suffix:02d}{BACKUP_SUFFIX}"
        suffix += 1
    return candidate


def _is_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & flag)


def _is_inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _preserve_unarchived_vortex_paths(root: Path, include_paths: list[str]) -> list[str]:
    """Return compact paths to carry through a metadata-only Vortex restore.

    Only ``state.v2`` (including file-backed WAL/temp sidecars) and selected
    profile/user-rule paths are backed up. All other files/directories
    (including staging, downloads, extensions, caches, and unknown future
    Vortex folders) are preserved in place on restore.
    """
    included = [PurePosixPath(value) for value in include_paths]
    included_dirs = {PurePosixPath("state.v2")}
    preserved: list[str] = []

    def walk(current: Path, relative: PurePosixPath) -> None:
        try:
            children = list(current.iterdir())
        except OSError as exc:
            if relative == PurePosixPath("."):
                raise OSError(f"Could not inspect Vortex user-data folder for safe restore preservation: {root}") from exc
            preserved.append(relative.as_posix())
            return
        for child in children:
            child_relative = relative / child.name
            if child_relative in included_dirs:
                continue  # The complete state.v2 directory is archived.
            if child_relative in included:
                continue  # This selected profile/user-rule path is archived.
            has_included_descendant = any(child_relative in candidate.parents for candidate in included)
            if has_included_descendant and child.is_dir() and not _is_reparse_point(child):
                walk(child, child_relative)
            else:
                preserved.append(child_relative.as_posix())

    walk(root, PurePosixPath())
    return sorted(set(preserved), key=str.casefold)


def _backup_path_selected(path: Path, root: Path, kind: str, selection: dict[str, bool]) -> bool:
    """Return whether a file belongs to a selected profile-data category."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        relative = Path(path.name)
    parts = [part.casefold() for part in relative.parts]
    name = path.name.casefold()
    # MO2 can keep its profile directory outside the instance. Such roots are
    # enumerated independently, so their relative filenames no longer contain
    # the literal "profiles" parent segment. Treat every file in that root as
    # profile-scoped data as well.
    in_profile = "profiles" in parts or kind == "mo2_external_profiles"
    if in_profile and len(parts) >= 2 and parts[-2:] == ["mvtb", "mo2-priority.json"]:
        if not selection.get("profile_membership", True):
            return False
    if in_profile and name == "modlist.txt" and not selection.get("profile_membership", True):
        return False
    if kind == "vortex_profile_saves" or "saves" in parts:
        if not selection.get("save_games", True):
            return False
    if in_profile and name in {"plugins.txt", "loadorder.txt"}:
        if not selection.get("plugin_order", True):
            return False
    if in_profile and path.suffix.casefold() == ".ini" and name != "settings.ini":
        if not selection.get("game_settings", True):
            return False
    # LOOT's userlist.yaml is deliberately outside MMT backup/restore scope.
    # The file is preserved in place when a restore swaps a manager root.
    if name.casefold() == "userlist.yaml":
        return False
    return True


def _selection_preserve_paths(root: Path, manager: str, kind: str,
                              selection: dict[str, bool]) -> list[str]:
    """Find excluded profile files/folders that must survive a restore swap."""
    if not root.is_dir() or kind not in {"mo2_instance", "mo2_external_profiles", "vortex_user_data"}:
        return []
    profile_roots: list[Path] = []
    if manager.casefold() == "mo2":
        profiles = (Path(mo2_instance_paths(root)["profiles"])
                    if kind == "mo2_instance" else root)
        if profiles.is_dir() and not _is_reparse_point(profiles):
            try:
                profile_roots = [item for item in profiles.iterdir()
                                 if item.is_dir() and not _is_reparse_point(item)]
            except OSError:
                profile_roots = []
    else:
        try:
            for game in root.iterdir():
                profiles = game / "profiles"
                if game.is_dir() and not _is_reparse_point(game) and profiles.is_dir() and not _is_reparse_point(profiles):
                    profile_roots.extend(item for item in profiles.iterdir()
                                         if item.is_dir() and not _is_reparse_point(item))
        except OSError:
            return []
    preserved: set[str] = set()
    for profile_root in profile_roots:
        for current, dirs, files in os.walk(profile_root, topdown=True, followlinks=False):
            current_path = Path(current)
            kept_dirs: list[str] = []
            for directory in dirs:
                child = current_path / directory
                if _is_reparse_point(child):
                    continue
                if directory.casefold() == "saves" and not selection.get("save_games", True):
                    preserved.add(child.relative_to(root).as_posix())
                    continue
                kept_dirs.append(directory)
            dirs[:] = kept_dirs
            for filename in files:
                file_path = current_path / filename
                if _is_reparse_point(file_path):
                    continue
                if not _backup_path_selected(file_path, root, kind, selection):
                    preserved.add(file_path.relative_to(root).as_posix())
    if manager.casefold() == "vortex":
        # Game-wide Vortex userlists live beside the profile directory rather
        # than inside a profile; preserve them on a root swap but never archive
        # or restore their contents through MMT.
        try:
            for game in root.iterdir():
                candidate = game / "userlist.yaml"
                if candidate.is_file() and _is_inside(candidate, root) and not _is_reparse_point(candidate):
                    preserved.add(candidate.relative_to(root).as_posix())
        except OSError:
            pass
    return sorted(preserved, key=str.casefold)


def _vortex_roots(
    user_data: Path,
    logger: logging.Logger | None,
    *,
    include_mod_files: bool = False,
    selection: dict[str, bool] | None = None,
    vortex_executable: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Discover Vortex manager state, profile data and external payload roots.

    The default backup remains small: the *live* state.v2 database, Vortex
    profile folders and profile save folders are included. Staging and downloads are recorded but excluded unless the user
    explicitly enables the full mod-file backup option.  JSON snapshots are
    not used to discover live metadata: their scheduled backups can be stale.
    """
    user_data = user_data.resolve()
    chosen = normalize_selection(selection)
    roots: list[dict[str, Any]] = [{
        "id": "vortex_user_data", "label": "Vortex state, profiles and settings",
        "path": str(user_data), "primary": True, "kind": "vortex_user_data",
        "preserve_existing": [], "include_paths": ["state.v2"],
    }]
    include_paths: list[str] = ["state.v2"]
    # DuckDB-backed Vortex stores its write-ahead log beside state.v2. Include
    # existing sidecars in the manager backup as well so rollback restores one
    # consistent database state instead of leaving an unpaired live WAL behind.
    for sidecar_suffix in (".wal", ".tmp"):
        sidecar = Path(str(user_data / "state.v2") + sidecar_suffix)
        if sidecar.is_file() and not _is_reparse_point(sidecar):
            include_paths.append(sidecar.name)
    state = _read_live_vortex_state(user_data, logger, vortex_executable=vortex_executable)

    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    mods_root = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
    profiles_root = persistent.get("profiles") if isinstance(persistent.get("profiles"), dict) else {}
    mods_settings = settings.get("mods") if isinstance(settings.get("mods"), dict) else {}
    install_paths = mods_settings.get("installPath")
    install_paths = install_paths if isinstance(install_paths, dict) else {}
    game_ids = set(str(key) for key in mods_root)
    game_ids.update(str(key) for key in install_paths)

    # Vortex profile folders live inside user-data. Discover them from the live
    # database and by scanning the shallow <game>/profiles/<profile> layout. The filesystem scan
    # also catches profile folders which are present on disk but not represented
    # in the current persistent profile collection.
    save_candidates: list[tuple[str, str, Path]] = []
    profile_records: dict[tuple[str, str], dict[str, Any]] = {}
    for profile_id, raw_profile in profiles_root.items():
        if not isinstance(raw_profile, dict):
            continue
        game_id = str(raw_profile.get("gameId") or "").strip()
        if not game_id and len(game_ids) == 1:
            game_id = next(iter(game_ids))
        profile_id = str(profile_id).strip()
        if game_id and profile_id:
            game_ids.add(game_id)
            profile_records[(game_id, profile_id)] = raw_profile

    try:
        game_folders = list(user_data.iterdir())
    except OSError as exc:
        raise OSError(f"Could not inventory Vortex user-data profile folders: {user_data}: {exc}") from exc
    for game_folder in game_folders:
        if not game_folder.is_dir() or _is_reparse_point(game_folder):
            continue
        profiles_dir = game_folder / "profiles"
        if profiles_dir.is_dir() and not _is_reparse_point(profiles_dir):
            game_ids.add(game_folder.name)
        if not profiles_dir.is_dir() or _is_reparse_point(profiles_dir):
            continue
        try:
            profile_folders = list(profiles_dir.iterdir())
        except OSError as exc:
            raise OSError(f"Could not inventory Vortex profiles for {game_folder.name}: {profiles_dir}: {exc}") from exc
        for profile_folder in profile_folders:
            if not profile_folder.is_dir() or _is_reparse_point(profile_folder):
                continue
            key = (game_folder.name, profile_folder.name)
            profile_records.setdefault(key, {})

    for (game_id, profile_id), raw_profile in sorted(
        profile_records.items(), key=lambda item: (item[0][0].casefold(), item[0][1].casefold())
    ):
        profile_dir = user_data / game_id / "profiles" / profile_id
        if profile_dir.is_dir() and not _is_reparse_point(profile_dir) and _is_inside(profile_dir, user_data):
            include_paths.append(profile_dir.relative_to(user_data).as_posix())
            if logger:
                logger.info("Vortex profile data folder included in backup inventory: game=%s profile=%s path=%s",
                            game_id, profile_id, profile_dir)
        try:
            from .profile_data import resolve_vortex_profile_save_dir
            game_name = str(raw_profile.get("gameName") or raw_profile.get("name") or game_id)
            save_dir = resolve_vortex_profile_save_dir(game_id, game_name, profile_id)
            if save_dir and save_dir.is_dir():
                save_candidates.append((game_id, profile_id, save_dir.resolve()))
        except (OSError, ValueError, RuntimeError) as exc:
            if logger:
                logger.warning("Could not resolve profile saves for Vortex game=%s profile=%s: %s",
                               game_id, profile_id, exc)

    if include_mod_files:
        excluded_top_level = {
            "cache", "caches", "webcache", "code cache", "gpucache", "crashpad",
            "crashdumps", "logs", "dumps", "support_bundles", "temp", "__pycache__", ".git",
        }
        try:
            for child in user_data.iterdir():
                if child.name.casefold() in excluded_top_level:
                    continue
                if _is_reparse_point(child):
                    raise ValueError(
                        f"Vortex full backup found a symlink/reparse item in user-data and cannot safely include it: {child}"
                    )
                include_paths.append(child.name)
        except OSError as exc:
            raise OSError(f"Could not inventory Vortex user-data folder: {user_data}: {exc}") from exc
    include_paths = sorted(set(include_paths), key=str.casefold)
    roots[0]["include_paths"] = include_paths
    roots[0]["preserve_existing"] = _preserve_unarchived_vortex_paths(user_data, include_paths)
    roots[0]["preserve_existing"] = sorted(set(roots[0]["preserve_existing"] + _selection_preserve_paths(
        user_data, "Vortex", "vortex_user_data", chosen,
    )), key=str.casefold)
    if logger:
        logger.info("Vortex metadata backup allowlist: %s", ", ".join(include_paths))
        logger.info("Vortex backup will preserve %d non-selected user-data paths on restore",
                    len(roots[0]["preserve_existing"]))

    # Save games are outside Vortex user-data (usually Documents/My Games).
    for game_id, profile_id, save_dir in save_candidates:
        if _is_inside(save_dir, user_data):
            relative = save_dir.relative_to(user_data).as_posix()
            if chosen.get("save_games", True):
                roots[0]["include_paths"].append(relative)
            else:
                roots[0]["preserve_existing"].append(relative)
            roots[0]["preserve_existing"] = _preserve_unarchived_vortex_paths(
                user_data, roots[0]["include_paths"]
            ) + ([relative] if not chosen.get("save_games", True) else [])
            continue
        # Root IDs are derived from manager identifiers, never from user paths.
        tag = hashlib.sha1(f"{game_id}|{profile_id}".casefold().encode("utf-8")).hexdigest()[:10]
        roots.append({
            "id": f"vortex_saves_{tag}", "label": f"Vortex profile saves ({game_id}/{profile_id})",
            "path": str(save_dir), "primary": False, "kind": "vortex_profile_saves",
        })

    # Staging and downloads are external roots if not located under user-data.
    # They are marked as optional payloads and copied only in full mode.
    for game_id in sorted(game_ids, key=str.casefold):
        try:
            from .vortex_direct import _resolve_staging_folder
            folder = _resolve_staging_folder(state, user_data, game_id)
        except Exception as exc:
            if logger:
                logger.warning("Could not resolve Vortex staging folder for %s: %s", game_id, exc)
            continue
        if folder.is_dir():
            if _is_inside(folder, user_data):
                if include_mod_files:
                    include_paths.append(folder.resolve().relative_to(user_data).as_posix())
            else:
                tag = hashlib.sha1(f"vortex-staging|{game_id}".casefold().encode("utf-8")).hexdigest()[:10]
                roots.append({
                    "id": f"staging_{tag}", "label": f"Vortex staging ({game_id})",
                    "path": str(folder.resolve()), "primary": False, "kind": "vortex_staging",
                })

    download_candidates: list[str] = []
    downloads_settings = settings.get("downloads") if isinstance(settings.get("downloads"), dict) else {}
    for key in ("path", "directory", "installPath", "downloadPath"):
        value = downloads_settings.get(key)
        if isinstance(value, str) and value.strip():
            download_candidates.append(value.strip())
        elif isinstance(value, dict):
            download_candidates.extend(nested.strip() for nested in value.values()
                                       if isinstance(nested, str) and nested.strip())
    for raw in download_candidates:
        expanded = os.path.expandvars(raw.replace("{USERDATA}", str(user_data)))
        candidate = Path(expanded).expanduser()
        if not candidate.is_absolute():
            candidate = user_data / candidate
        if candidate.is_dir():
            if _is_inside(candidate, user_data):
                if include_mod_files:
                    include_paths.append(candidate.resolve().relative_to(user_data).as_posix())
            else:
                roots.append({
                    "id": "vortex_downloads", "label": "Vortex downloads",
                    "path": str(candidate.resolve()), "primary": False, "kind": "vortex_downloads",
                })
            break

    # Deduplicate aliases and reject overlapping external roots.
    result: list[dict[str, Any]] = []
    seen: set[str] = {str(user_data.resolve()).casefold()}
    for item in roots[1:]:
        path = Path(item["path"]).resolve()
        marker = str(path).casefold()
        if marker in seen or any(_is_inside(path, Path(existing["path"])) or _is_inside(Path(existing["path"]), path)
                                 for existing in result):
            continue
        seen.add(marker)
        item["path"] = str(path)
        result.append(item)
    candidates = sorted(set(roots[0]["include_paths"]), key=lambda value: (len(PurePosixPath(value).parts), value.casefold()))
    normalized_include_paths: list[str] = []
    for value in candidates:
        candidate_path = PurePosixPath(value)
        if any(parent == candidate_path or parent in candidate_path.parents
               for parent in (PurePosixPath(item) for item in normalized_include_paths)):
            continue
        normalized_include_paths.append(value)
    roots[0]["include_paths"] = sorted(normalized_include_paths, key=str.casefold)
    roots[0]["preserve_existing"] = _preserve_unarchived_vortex_paths(
        user_data, roots[0]["include_paths"]
    )
    return [roots[0], *result]


def _safe_component(value: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in "-_." else "_" for char in value)
    return cleaned.strip("._")[:60] or "unknown"


def _mo2_metadata_files(mods_root: Path) -> list[str]:
    """List only per-mod MO2 ``meta.ini`` files, never mod payload files."""
    if not mods_root.is_dir() or _is_reparse_point(mods_root):
        return []
    selected: list[str] = []
    try:
        entries = sorted(mods_root.iterdir(), key=lambda item: (item.name.casefold(), item.name))
    except OSError as exc:
        raise OSError(f"Could not inventory MO2 mod metadata in {mods_root}: {exc}") from exc
    for mod_folder in entries:
        if not mod_folder.is_dir() or _is_reparse_point(mod_folder):
            continue
        metadata = mod_folder / "meta.ini"
        if metadata.is_file() and not _is_reparse_point(metadata):
            selected.append(metadata.relative_to(mods_root).as_posix())
    return selected


def _mo2_roots(instance_root: Path, logger: logging.Logger | None, *, include_mod_files: bool = False) -> list[dict[str, Any]]:
    """Include configured MO2 data folders, including global-instance paths."""
    instance_root = Path(instance_root).expanduser().resolve()
    configured = mo2_instance_paths(instance_root)
    roots: list[dict[str, Any]] = [{
        "id": "mo2_instance", "label": "MO2 instance", "path": str(instance_root), "primary": True,
        "kind": "mo2_instance", "preserve_existing": [], "include_files": [],
    }]
    seen: set[str] = {str(instance_root).casefold()}
    for kind in ("mods", "profiles", "downloads", "overwrite"):
        raw_folder = configured.get(kind)
        if not isinstance(raw_folder, Path):
            continue
        folder = Path(os.path.abspath(os.fspath(raw_folder)))
        marker = os.path.normcase(str(folder)).casefold()
        if marker in seen:
            continue
        if not folder.is_dir():
            configured_flags = configured.get("configured") if isinstance(configured.get("configured"), dict) else {}
            is_explicit = bool(configured_flags.get(kind))
            if not is_explicit or (kind in {"mods", "downloads"} and not include_mod_files):
                if logger:
                    logger.info("MO2 backup leaves missing/unavailable %s directory unarchived: %s (explicit=%s)", kind, folder, is_explicit)
                continue
            raise FileNotFoundError(f"MO2 has a configured {kind} directory that cannot be backed up: {folder}")
        if _is_reparse_point(folder):
            raise ValueError(f"MO2 configured {kind} directory is a symlink/reparse point: {folder}")
        if _is_inside(folder, instance_root):
            relative = folder.relative_to(instance_root).as_posix()
            if kind in {"mods", "downloads"} and not include_mod_files:
                if relative not in roots[0]["preserve_existing"]:
                    roots[0]["preserve_existing"].append(relative)
            if kind == "mods" and not include_mod_files:
                roots[0]["include_files"] = sorted(set(
                    list(roots[0].get("include_files") or [])
                    + [f"{relative}/{value}" for value in _mo2_metadata_files(folder)]
                ), key=str.casefold)
            continue
        # Never back up a parent of the selected instance: it could include
        # unrelated instances and files outside the selected MO2 ownership.
        if _is_inside(instance_root, folder):
            continue
        if any(_is_inside(folder, Path(item["path"])) or _is_inside(Path(item["path"]), folder)
               for item in roots[1:]):
            continue
        seen.add(marker)
        path_tag = hashlib.sha1(f"mo2-external|{kind}|{len(roots)}".casefold().encode("utf-8")).hexdigest()[:8]
        external_root: dict[str, Any] = {
            "id": f"mo2_external_{kind}_{path_tag}", "label": f"MO2 external {kind}",
            "path": str(folder), "primary": False, "kind": f"mo2_external_{kind}",
        }
        if kind == "mods" and not include_mod_files:
            external_root["include_files"] = _mo2_metadata_files(folder)
            external_root["preserve_existing"] = ["."]
        elif kind == "downloads" and not include_mod_files:
            external_root["include_files"] = []
            external_root["preserve_existing"] = ["."]
        roots.append(external_root)
        if logger:
            logger.info("MO2 external backup root detected: %s -> %s", kind, folder)
    return roots


def _read_live_vortex_state(
    user_data: Path,
    logger: logging.Logger | None,
    *,
    vortex_executable: str | Path | None = None,
) -> dict[str, Any]:
    """Read Vortex's current state.v2, without consulting an aged JSON backup.

    A LevelDB directory is copied and only the private copy is opened. If the
    copy or the database is not readable here, Vortex exports the state itself.
    Vortex must already be closed by the transfer preflight.
    """
    database = user_data / "state.v2"

    def read_through_vortex() -> dict[str, Any]:
        from .vortex_cli import read_vortex_state_via_cli
        state = read_vortex_state_via_cli(
            user_data, logger or logging.getLogger(__name__), executable=vortex_executable,
        )
        if logger:
            logger.info("Vortex backup discovery read the live state through Vortex CLI: %s", database)
        return state

    if database.is_file():
        return read_through_vortex()
    if database.is_dir():
        from .vortex_leveldb import VortexLevelDB, VortexLevelDBError, copy_leveldb_snapshot
        try:
            with tempfile.TemporaryDirectory(prefix="mvtb-vortex-backup-read-") as temporary:
                snapshot_db = Path(temporary) / "state.v2"
                copied = copy_leveldb_snapshot(database, snapshot_db)
                with VortexLevelDB(snapshot_db, logger=logger, read_only=True) as db:
                    state = db.read_state()
        except VortexLevelDBError as exc:
            if logger:
                logger.warning("Vortex backup discovery could not read a database copy: %s", exc)
            return read_through_vortex()
        if logger:
            logger.info(
                "Vortex backup discovery read live LevelDB state.v2 through a private read-only snapshot: "
                "database=%s copied_files=%d", database, copied.get("copied_files", 0),
            )
        return state
    raise FileNotFoundError(
        f"No live Vortex state.v2 database exists in the selected user-data folder: {database}. "
        "A historical JSON backup is not accepted as a substitute for the current manager state."
    )


def _roots_for_manager(
    manager: str,
    root: str | Path,
    logger: logging.Logger | None,
    *,
    include_mod_files: bool = False,
    selection: dict[str, bool] | None = None,
    require_live_vortex_state: bool = False,
    vortex_executable: str | Path | None = None,
) -> list[dict[str, Any]]:
    manager_key = manager.strip().casefold()
    source = Path(root).expanduser().resolve()
    if manager_key == "mo2":
        from .transfer import resolve_mo2_instance
        source = resolve_mo2_instance(source)
        roots = _mo2_roots(source, logger, include_mod_files=include_mod_files)
        return roots
    if manager_key == "vortex":
        from .vortex_files import resolve_vortex_live_user_data_folder
        source = resolve_vortex_live_user_data_folder(source)
        state_database = source / "state.v2"
        if not source.is_dir() or not (state_database.is_dir() or state_database.is_file()):
            raise FileNotFoundError(
                f"Vortex --user-data folder or state.v2 database was not found after path normalization: {source}"
            )
        if require_live_vortex_state and not (state_database.is_dir() or state_database.is_file()):
            raise FileNotFoundError(
                f"The automatic pre-transfer backup requires the current Vortex state.v2 database: {state_database}. "
                "A historical JSON snapshot will not be used."
            )
        roots = _vortex_roots(
            source, logger, include_mod_files=include_mod_files, selection=selection,
            vortex_executable=vortex_executable,
        )
        return roots
    raise ValueError(f"Unsupported backup manager: {manager!r}")


def _iter_files(
    root: Path,
    manager: str,
    *,
    root_spec: dict[str, Any] | None = None,
    include_mod_files: bool = False,
    selection: dict[str, bool] | None = None,
):
    """Yield manager files selected for this backup, omitting bulky/unselected data.

    Quick backups deliberately keep profiles, settings, Vortex state.v2 and
    manager metadata, but leave installed mod folders, staging and downloads
    in place. This avoids reading/copying gigabytes of immutable game assets.
    """
    root_spec = root_spec or {}
    kind = str(root_spec.get("kind") or "")
    chosen = normalize_selection(selection)
    include_files = [PurePosixPath(str(value)) for value in root_spec.get("include_files", [])]

    def selected_explicit_files():
        for relative in include_files:
            if relative.is_absolute() or ".." in relative.parts or "\\" in str(relative):
                raise ValueError(f"Unsafe explicit backup file path: {relative}")
            candidate = root.joinpath(*relative.parts)
            if not candidate.is_file() or _is_reparse_point(candidate):
                raise FileNotFoundError(
                    f"Selected metadata file disappeared or is not a regular file before backup: {candidate}"
                )
            yield candidate

    if not include_mod_files and kind in {
        "mo2_external_mods", "mo2_external_downloads", "vortex_staging", "vortex_downloads"
    }:
        # A quick MO2 backup includes only each installed mod's meta.ini from
        # an external mods directory. The actual mod payload remains untouched.
        if kind == "mo2_external_mods" and include_files:
            yield from selected_explicit_files()
        return

    if not include_mod_files and kind == "mo2_instance" and include_files:
        # The primary instance walk intentionally skips the mods directory;
        # add only the explicitly inventoried metadata files first.
        yield from selected_explicit_files()

    if manager.casefold() == "vortex" and kind == "vortex_user_data":
        # Vortex user-data is never blindly walked. The root inventory explicitly
        # lists the live manager database and profile folders.
        # In full mode it also lists the non-cache top-level data directories.
        include_paths = [PurePosixPath(str(value)) for value in root_spec.get("include_paths", ["state.v2"])]
        seen_paths: set[str] = set()
        for relative in include_paths:
            if relative.is_absolute() or ".." in relative.parts or "\\" in str(relative):
                raise ValueError(f"Unsafe Vortex backup include path: {relative}")
            candidate = root.joinpath(*relative.parts)
            if not candidate.exists() and not candidate.is_symlink():
                raise FileNotFoundError(f"Selected Vortex backup path disappeared before it could be copied: {candidate}")
            if _is_reparse_point(candidate):
                raise ValueError(f"Selected Vortex backup path is a symlink/reparse point; refusing an incomplete backup: {candidate}")
            marker = str(candidate.resolve()).casefold()
            if marker in seen_paths:
                continue
            seen_paths.add(marker)
            if candidate.is_dir():
                def on_walk_error(exc: OSError) -> None:
                    raise OSError(f"Could not completely scan selected Vortex backup path {candidate}: {exc}") from exc
                for current, dirs, files in os.walk(candidate, topdown=True, followlinks=False, onerror=on_walk_error):
                    current_path = Path(current)
                    for directory in list(dirs):
                        child = current_path / directory
                        if _is_reparse_point(child):
                            raise ValueError(f"Vortex backup contains a symlink/reparse directory; refusing an incomplete backup: {child}")
                    dirs[:] = sorted(dirs, key=str.casefold)
                    for filename in sorted(files, key=str.casefold):
                        path = current_path / filename
                        if filename.casefold() in {"lock", "log", "log.old"}:
                            continue
                        if _is_reparse_point(path):
                            raise ValueError(f"Vortex backup contains a symlink/reparse file; refusing an incomplete backup: {path}")
                        if _backup_path_selected(path, root, kind, chosen):
                            yield path
            elif candidate.is_file():
                if candidate.name.casefold() not in {"lock", "log", "log.old"} and _backup_path_selected(candidate, root, kind, chosen):
                    yield candidate
            else:
                raise ValueError(f"Selected Vortex backup path is not a regular file or directory: {candidate}")
        return

    excluded_dirs = {
        "__pycache__", ".git", "cache", "caches", "webcache", "code cache", "gpuCache".casefold(),
        "gpucache", "dawncache", "crashpad", "crashdumps", "logs",
    }
    if manager.casefold() == "vortex":
        excluded_dirs.update({"dumps", "support_bundles"})
        if not include_mod_files and kind == "vortex_user_data":
            # Conservative fallback when Vortex's live state does not expose
            # a custom staging/download path: these known payload folder names
            # are never needed to restore profile/database metadata.
            excluded_dirs.update({"downloads", "staging"})

    preserve_paths = [Path(str(value)) for value in root_spec.get("preserve_existing", [])]

    def on_walk_error(exc: OSError) -> None:
        raise OSError(f"Could not completely scan selected backup root {root}: {exc}") from exc

    for current, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=on_walk_error):
        current_path = Path(current)
        relative_dir = current_path.relative_to(root)
        retained_dirs: list[str] = []
        for name in dirs:
            child = current_path / name
            if name.casefold() in excluded_dirs:
                continue
            child_relative = relative_dir / name
            if not chosen.get("save_games", True) and name.casefold() == "saves":
                continue
            if (not include_mod_files and kind == "mo2_instance"
                    and relative_dir == Path(".") and name.casefold() == "mods"):
                continue
            if _is_reparse_point(child):
                raise ValueError(f"Backup source contains a symlink/reparse directory; refusing an incomplete backup: {child}")
            retained_dirs.append(name)
        dirs[:] = retained_dirs

        if not include_mod_files:
            if kind == "mo2_instance" and relative_dir == Path("."):
                dirs[:] = [name for name in dirs if name.casefold() != "mods"]
            # An external MO2 mods/downloads folder or Vortex staging/downloads
            # root is represented in the manifest but not copied in quick mode.
            if kind in {"mo2_external_mods", "mo2_external_downloads", "vortex_staging", "vortex_downloads"}:
                dirs[:] = []
                files = []
            # Staging/download paths can also be nested inside Vortex user data.
            if preserve_paths:
                dirs[:] = [name for name in dirs if not any(
                    (relative_dir / name) == omitted or omitted in (relative_dir / name).parents
                    for omitted in preserve_paths
                )]
                files = [name for name in files if not any(
                    (relative_dir / name) == omitted or omitted in (relative_dir / name).parents
                    for omitted in preserve_paths
                )]

        for filename in files:
            path = current_path / filename
            if filename.casefold() in {"lock", "log", "log.old"}:
                continue
            if _is_reparse_point(path):
                raise ValueError(f"Backup source contains a symlink/reparse file; refusing an incomplete backup: {path}")
            if _backup_path_selected(path, root, kind, chosen):
                yield path


def _optional_payload_roots(
    manager: str, root: str | Path, logger: logging.Logger | None, *,
    include_mod_files: bool, include_downloads: bool, vortex_executable: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Resolve only the optional large payload roots for a sidecar archive."""
    manager_key = str(manager).strip().casefold()
    root_path = Path(root).expanduser().resolve()
    candidates: list[dict[str, Any]] = []
    if manager_key == "mo2":
        from .transfer import resolve_mo2_instance
        root_path = resolve_mo2_instance(root_path)
        configured = mo2_instance_paths(root_path)
        for selected, kind, key, label in (
            (include_mod_files, "mod_files", "mods", "MO2 installed mod files"),
            (include_downloads, "downloads", "downloads", "MO2 download archives"),
        ):
            if not selected:
                continue
            folder = configured.get(key)
            if not isinstance(folder, Path) or not folder.is_dir():
                if logger:
                    logger.warning("Optional MO2 backup payload root is unavailable; skipped: %s", key)
                continue
            if _is_reparse_point(folder):
                raise ValueError(f"MO2 optional payload root is a symlink/reparse point: {folder}")
            relative_to = "mo2_instance" if _is_inside(folder, root_path) else None
            relative_path = folder.resolve().relative_to(root_path).as_posix() if relative_to else None
            candidates.append({
                "id": f"mo2_{kind}", "label": label, "kind": kind,
                "path": str(folder.resolve()), "relative_to": relative_to,
                "relative_path": relative_path,
            })
    elif manager_key == "vortex":
        from .vortex_files import resolve_vortex_live_user_data_folder
        root_path = resolve_vortex_live_user_data_folder(root_path)
        state = _read_live_vortex_state(root_path, logger, vortex_executable=vortex_executable)
        persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
        settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
        mods_root = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
        mods_settings = settings.get("mods") if isinstance(settings.get("mods"), dict) else {}
        install_paths = mods_settings.get("installPath")
        install_paths = install_paths if isinstance(install_paths, dict) else {}
        game_ids = sorted(set(str(key) for key in mods_root) | set(str(key) for key in install_paths), key=str.casefold)
        if include_mod_files:
            from .vortex_direct import _resolve_staging_folder
            for game_id in game_ids:
                staging = _resolve_staging_folder(state, root_path, game_id)
                if not staging.is_dir():
                    if logger:
                        logger.info("Vortex staging payload root not present; skipped: game=%s path=%s", game_id, staging)
                    continue
                if _is_reparse_point(staging):
                    raise ValueError(f"Vortex staging payload root is a symlink/reparse point: {staging}")
                internal = _is_inside(staging, root_path)
                tag = hashlib.sha1(game_id.casefold().encode("utf-8")).hexdigest()[:8]
                candidates.append({
                    "id": f"vortex_mod_files_{tag}", "label": f"Vortex installed mod files ({game_id})",
                    "kind": "mod_files", "path": str(staging.resolve()),
                    "relative_to": "vortex_user_data" if internal else None,
                    "relative_path": staging.resolve().relative_to(root_path).as_posix() if internal else None,
                })
        if include_downloads:
            downloads_settings = settings.get("downloads") if isinstance(settings.get("downloads"), dict) else {}
            raw_values: list[str] = []
            for key in ("path", "directory", "installPath", "downloadPath"):
                value = downloads_settings.get(key)
                if isinstance(value, str) and value.strip():
                    raw_values.append(value.strip())
                elif isinstance(value, dict):
                    raw_values.extend(item.strip() for item in value.values() if isinstance(item, str) and item.strip())
            for raw in raw_values:
                expanded = os.path.expandvars(raw.replace("{USERDATA}", str(root_path)))
                candidate = Path(expanded).expanduser()
                if not candidate.is_absolute():
                    candidate = root_path / candidate
                if not candidate.is_dir():
                    continue
                if _is_reparse_point(candidate):
                    raise ValueError(f"Vortex downloads payload root is a symlink/reparse point: {candidate}")
                internal = _is_inside(candidate, root_path)
                candidates.append({
                    "id": "vortex_downloads", "label": "Vortex download archives", "kind": "downloads",
                    "path": str(candidate.resolve()),
                    "relative_to": "vortex_user_data" if internal else None,
                    "relative_path": candidate.resolve().relative_to(root_path).as_posix() if internal else None,
                })
                break
    else:
        raise ValueError(f"Unsupported backup manager: {manager!r}")

    # Refuse ambiguous nested roots to avoid duplicating payload bytes or
    # restoring one root over another.
    result: list[dict[str, Any]] = []
    for item in candidates:
        candidate = Path(item["path"]).resolve()
        if any(_is_inside(candidate, Path(existing["path"])) or _is_inside(Path(existing["path"]), candidate)
               for existing in result):
            if logger:
                logger.warning("Skipping overlapping optional backup payload root: %s", candidate)
            continue
        result.append(item)
    return result


def _write_payload_sidecar(
    manager: str, roots: list[dict[str, Any]], output: Path, logger: logging.Logger | None, *,
    progress_callback: Any = None, cancel_check: Any = None,
) -> dict[str, Any]:
    """Write verified large payloads to a separate ZIP, never into .mvtbackup."""
    estimated_files = estimated_bytes = 0
    # Build one reusable inventory rather than walking large mod/download trees
    # once for sizing and again for packing. This matters for hundreds of
    # thousands of small mod files, where directory enumeration is expensive.
    inventories: list[tuple[dict[str, Any], Path, list[Path]]] = []
    for item in roots:
        base = Path(item["path"]).resolve()
        file_inventory: list[Path] = []
        for file_path in _iter_files(base, manager, root_spec={"kind": "backup_payload"},
                                     include_mod_files=True, selection=None):
            if callable(cancel_check):
                cancel_check()
            file_inventory.append(file_path)
            estimated_files += 1
            estimated_bytes += file_path.stat().st_size
        inventories.append((item, base, file_inventory))
    free = shutil.disk_usage(output.parent).free
    reserve = max(64 * 1024 * 1024, estimated_bytes // 50)
    if free < estimated_bytes + reserve:
        raise OSError(
            f"Not enough free space for the optional payload archive: estimated {estimated_bytes / (1024**3):.2f} GiB, "
            f"free {free / (1024**3):.2f} GiB."
        )
    temp_output = output.with_name(output.name + ".tmp")
    file_count = total_bytes = copied_bytes = 0
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    normalized_roots = []
    for item in roots:
        normalized_roots.append({
            "id": str(item["id"]), "label": str(item["label"]), "kind": str(item["kind"]),
            "path": portable_restore_path(str(item["path"])),
            "relative_to": item.get("relative_to"), "relative_path": item.get("relative_path"),
        })
    sidecar_manifest: dict[str, Any] = {
        "format": "mvtb-backup-payload", "version": 1, "manager": manager,
        "created_at": created, "roots": normalized_roots,
        "file_count": 0, "total_bytes": 0,
    }
    try:
        with zipfile.ZipFile(temp_output, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for item, base, file_inventory in inventories:
                root_id = str(item["id"])
                for file_path in file_inventory:
                    if callable(cancel_check):
                        cancel_check()
                    relative = file_path.relative_to(base).as_posix()
                    arcname = f"payload/{root_id}/{relative}"
                    before = file_path.stat()
                    zip_info = zipfile.ZipInfo.from_file(file_path, arcname)
                    zip_info.compress_type = zipfile.ZIP_STORED
                    with file_path.open("rb") as source, archive.open(zip_info, "w", force_zip64=True) as destination:
                        while True:
                            if callable(cancel_check):
                                cancel_check()
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            destination.write(chunk)
                            copied_bytes += len(chunk)
                            if callable(progress_callback):
                                progress_callback(copied_bytes, max(1, estimated_bytes),
                                                  f"Backing up optional payload: {file_path.name}", "backup")
                    after = file_path.stat()
                    if before.st_size != after.st_size or getattr(before, "st_mtime_ns", None) != getattr(after, "st_mtime_ns", None):
                        raise RuntimeError(f"Backup source changed while copying optional payload: {file_path}")
                    file_count += 1
                    total_bytes += int(after.st_size)
            sidecar_manifest["file_count"] = file_count
            sidecar_manifest["total_bytes"] = total_bytes
            archive.writestr("manifest.json", json.dumps(sidecar_manifest, ensure_ascii=False, indent=2) + "\n")
        if callable(cancel_check):
            cancel_check()
        os.replace(temp_output, output)
        # ZIP member CRCs are generated by zipfile while payload bytes are
        # streamed into the archive and checked again when restored. Here we
        # validate the completed central-directory inventory and hash the
        # archive once; a second 40+ GiB testzip pass would only reread every
        # payload byte immediately after it had just been written.
        with zipfile.ZipFile(output, "r") as archive:
            infos = [info for info in archive.infolist() if info.filename != "manifest.json"]
            if len(infos) != file_count or sum(item.file_size for item in infos) != total_bytes:
                raise ValueError("Optional payload ZIP file count/size verification failed")
        digest = hashlib.sha256()
        with output.open("rb") as stream:
            while True:
                if callable(cancel_check):
                    cancel_check()
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        result = {
            "filename": output.name, "size_bytes": output.stat().st_size,
            "sha256": digest.hexdigest(), "file_count": file_count, "total_bytes": total_bytes,
            "includes_mod_files": any(item["kind"] == "mod_files" for item in roots),
            "includes_downloads": any(item["kind"] == "downloads" for item in roots),
            "roots": normalized_roots,
        }
        if logger:
            logger.info("Separate backup payload archive created: %s (files=%d bytes=%d sha256=%s)",
                        output, file_count, total_bytes, result["sha256"])
        return result
    except Exception:
        temp_output.unlink(missing_ok=True)
        output.unlink(missing_ok=True)
        raise


def _write_backup_archive(
    manager: str,
    roots: list[dict[str, Any]],
    output_path: str | Path | None = None,
    logger: logging.Logger | None = None,
    *,
    include_mod_files: bool = False,
    selection: dict[str, bool] | None = None,
    progress_callback: Any = None,
    cancel_check: Any = None,
    additional_payloads: dict[str, Any] | None = None,
    manifest_selection: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Write a manager-state backup with optional payloads kept in a sidecar ZIP."""
    manager_name = "MO2" if manager.casefold() == "mo2" else "Vortex"
    chosen = normalize_selection(selection)
    chosen["mod_files"] = bool(include_mod_files or chosen.get("mod_files", False))
    include_mod_files = chosen["mod_files"]
    backup_dir = default_backup_directory()
    if output_path is None:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output = backup_dir / f"{manager_name.upper()}_Backup_{stamp}{BACKUP_SUFFIX}"
        suffix = 1
        while output.exists():
            output = backup_dir / f"{manager_name.upper()}_Backup_{stamp}_{suffix:02d}{BACKUP_SUFFIX}"
            suffix += 1
    else:
        output = Path(output_path).expanduser().resolve()
        if output.suffix.casefold() != BACKUP_SUFFIX:
            output = output.with_suffix(BACKUP_SUFFIX)
        output.parent.mkdir(parents=True, exist_ok=True)

    normalized_roots: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    primary_count = 0
    for item in roots:
        root_id = str(item.get("id") or "")
        raw_path = str(item.get("path") or "")
        root_path = Path(raw_path).expanduser().resolve()
        if not root_id or not all(ch.isalnum() or ch in "-_." for ch in root_id) or root_id in seen_ids:
            raise ValueError(f"Backup root has an invalid or duplicate identifier: {root_id!r}")
        seen_ids.add(root_id)
        if item.get("primary"):
            primary_count += 1
        if root_path.exists() and _is_inside(output, root_path):
            raise ValueError("The backup archive cannot be saved inside a folder that is being backed up.")
        normalized_roots.append({
            "id": root_id,
            "label": str(item.get("label") or root_id),
            "path": str(root_path),
            "primary": bool(item.get("primary")),
            "kind": str(item.get("kind") or ""),
            "preserve_existing": sorted(set(
                (list(item.get("preserve_existing") or [])
                 if (not include_mod_files or str(item.get("kind") or "") == "vortex_user_data") else [])
                + _selection_preserve_paths(root_path, manager_name, str(item.get("kind") or ""), chosen)
            ), key=str.casefold),
            "include_paths": list(item.get("include_paths") or []) if manager_name == "Vortex" else [],
            "include_files": list(item.get("include_files") or []) if manager_name == "MO2" else [],
            "payload_included": bool(
                (item.get("primary") or include_mod_files
                 or bool(item.get("include_files"))
                 or str(item.get("kind") or "") not in {
                     "mo2_external_mods", "mo2_external_downloads",
                     "vortex_staging", "vortex_downloads",
                 })
                and not (str(item.get("kind") or "") == "vortex_profile_saves" and not chosen["save_games"])
            ),
        })
    if primary_count != 1:
        raise ValueError("A manager backup must contain exactly one primary restore root.")

    # Preflight every selected root. Vortex quick backups have a hard metadata
    # cap; opt-in full backups are checked against available destination space.
    estimated_bytes = 0
    estimated_files = 0
    for root_spec in normalized_roots:
        if not root_spec.get("payload_included", True):
            continue
        root_path = Path(root_spec["path"])
        if not root_path.is_dir():
            continue
        root_estimated_files = 0
        for file_path in _iter_files(
            root_path, manager_name, root_spec=root_spec, include_mod_files=include_mod_files, selection=chosen
        ):
            if callable(cancel_check):
                cancel_check()
            try:
                estimated_bytes += file_path.stat().st_size
            except OSError as exc:
                raise OSError(f"Could not inspect backup file {file_path}: {exc}") from exc
            estimated_files += 1
            root_estimated_files += 1
            if manager_name == "Vortex" and not include_mod_files and estimated_bytes > MAX_VORTEX_METADATA_BACKUP_BYTES:
                raise ValueError(
                    "Vortex manager-state backup exceeds the 2 GiB safety limit. "
                    "The quick backup includes state.v2, selected profile data and saves; "
                    "staging and download payloads remain excluded."
                )
        if root_spec.get("primary") and root_estimated_files == 0:
            raise ValueError(
                f"The primary {manager_name} backup root contains no readable files; "
                "refusing to create an empty or incomplete manager backup."
            )
    if include_mod_files:
        free_bytes = shutil.disk_usage(output.parent).free
        reserve_bytes = max(64 * 1024 * 1024, estimated_bytes // 20)
        required_bytes = estimated_bytes + reserve_bytes
        if free_bytes < required_bytes:
            raise OSError(
                f"Not enough free space for the selected full backup: estimated payload "
                f"{estimated_bytes / (1024 ** 3):.2f} GiB, free space "
                f"{free_bytes / (1024 ** 3):.2f} GiB, required including safety reserve "
                f"{required_bytes / (1024 ** 3):.2f} GiB."
            )
    if logger:
        logger.info(
            "Backup preflight: files=%d estimated_bytes=%d mode=%s destination_free=%d",
            estimated_files, estimated_bytes, "full" if include_mod_files else "manager_state",
            shutil.disk_usage(output.parent).free,
        )

    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    manifest_roots = [
        {**item, "path": portable_restore_path(item["path"])}
        for item in normalized_roots
    ]
    selection_for_manifest = dict(manifest_selection or chosen)
    manifest_selection_keys = (
        "profile_membership", "save_games", "game_settings", "plugin_order",
        "mod_files", "downloads",
    )
    manifest: dict[str, Any] = {
        "format": BACKUP_FORMAT, "version": BACKUP_VERSION,
        "manager": manager_name,
        "backup_mode": "full" if include_mod_files else "manager_state",
        "payload_description": (
            "Includes the complete manager database/state and the selected separate profile data."
            + (" Installed mod files/staging/downloads are also included." if include_mod_files else
               " Installed mod files/staging/downloads remain at their existing locations.")
        ),
        "backup_selection": {key: bool(selection_for_manifest.get(key, chosen.get(key, False)))
                             for key in manifest_selection_keys},
        "created_at": created, "roots": manifest_roots, "file_count": 0, "total_bytes": 0,
        "additional_payloads": additional_payloads,
        "privacy": {"userDirectoryTokens": True, "pathTokens": ["%APPDATA%", "%LOCALAPPDATA%", "%USERPROFILE%", "%PROGRAMDATA%", "%HOME%"]},
    }
    temp_output = output.with_name(output.name + ".tmp")
    file_count = total_bytes = 0
    if logger:
        logger.info(
            "Starting %s backup for %s (selection=%s)",
            "full" if include_mod_files else "quick manager-state", manager_name,
            {key: chosen[key] for key in ("profile_membership", "save_games", "game_settings", "plugin_order", "mod_files")},
        )
        if not include_mod_files:
            logger.info(
                "Quick backup excludes installed MO2 mods, Vortex staging and downloads; selected profile data is included, "
                "and all unselected folders/files are retained in place during restore."
            )
    def check_cancelled() -> None:
        if callable(cancel_check):
            cancel_check()

    def report_backup(done: int, label: str) -> None:
        if callable(progress_callback):
            progress_callback(max(0, int(done)), max(1, int(estimated_bytes)), label, "backup")

    copied_bytes = 0
    try:
        check_cancelled()
        report_backup(0, f"Creating {manager_name} rollback backup")
        with zipfile.ZipFile(temp_output, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for root_spec in normalized_roots:
                check_cancelled()
                if not root_spec.get("payload_included", True):
                    if logger:
                        logger.info("Quick backup: not copying bulky payload root: %s -> %s", root_spec["label"], root_spec["path"])
                    continue
                root_path = Path(root_spec["path"])
                # Missing roots are represented in the manifest with no payload;
                # this is useful for a safety snapshot taken before repairing a
                # partially missing manager directory during restore.
                if not root_path.is_dir():
                    continue
                for file_path in _iter_files(
                    root_path, manager_name, root_spec=root_spec,
                    include_mod_files=include_mod_files, selection=chosen,
                ):
                    check_cancelled()
                    relative = file_path.relative_to(root_path).as_posix()
                    arcname = f"payload/{root_spec['id']}/{relative}"
                    try:
                        before = file_path.stat()
                        zip_info = zipfile.ZipInfo.from_file(file_path, arcname)
                        zip_info.compress_type = zipfile.ZIP_STORED
                        with file_path.open("rb") as source, archive.open(zip_info, "w", force_zip64=True) as destination:
                            while True:
                                check_cancelled()
                                chunk = source.read(1024 * 1024)
                                if not chunk:
                                    break
                                destination.write(chunk)
                                copied_bytes += len(chunk)
                                report_backup(copied_bytes, f"Backing up {file_path.name}")
                        after = file_path.stat()
                        if (before.st_size != after.st_size
                                or getattr(before, "st_mtime_ns", None) != getattr(after, "st_mtime_ns", None)):
                            raise RuntimeError(
                                f"Backup source changed while it was being copied; refusing an inconsistent snapshot: {file_path}"
                            )
                        size = after.st_size
                        written_info = archive.getinfo(arcname)
                        if written_info.file_size != size:
                            raise RuntimeError(
                                f"Backup size verification failed for {file_path}: "
                                f"source={size} archive={written_info.file_size}"
                            )
                    except OSError as exc:
                        raise OSError(f"Could not include backup file {file_path}: {exc}") from exc
                    file_count += 1
                    total_bytes += size
                    if logger and file_count % 500 == 0:
                        logger.info("Backup progress: files=%d data=%d MiB", file_count, total_bytes // (1024 * 1024))
            manifest["file_count"] = file_count
            manifest["total_bytes"] = total_bytes
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        check_cancelled()
        os.replace(temp_output, output)
        # Verify each ZIP member in bounded chunks so a cancellation can still
        # be honored while validating a large full-content rollback snapshot.
        with zipfile.ZipFile(output, "r") as verification_archive:
            verification_infos = [info for info in verification_archive.infolist() if info.filename != "manifest.json"]
            verified_bytes = 0
            for info in verification_infos:
                check_cancelled()
                with verification_archive.open(info, "r") as stream:
                    while True:
                        check_cancelled()
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        verified_bytes += len(chunk)
                        report_backup(min(verified_bytes, estimated_bytes), f"Verifying backup: {Path(info.filename).name}")
            verification_manifest = json.loads(verification_archive.read("manifest.json").decode("utf-8-sig"))
            if (len(verification_infos) != file_count
                    or sum(info.file_size for info in verification_infos) != total_bytes
                    or int(verification_manifest.get("file_count", -1)) != file_count
                    or int(verification_manifest.get("total_bytes", -1)) != total_bytes):
                raise ValueError("Newly created backup failed manifest/file-count/byte-count verification.")
        report_backup(max(1, estimated_bytes), "Rollback backup completed")
    except Exception:
        temp_output.unlink(missing_ok=True)
        output.unlink(missing_ok=True)
        raise
    if logger:
        logger.info("Created %s %s backup: %s (files=%d, bytes=%d, roots=%d)",
                    manifest["manager"], manifest["backup_mode"], output, file_count, total_bytes, len(normalized_roots))
        for item in normalized_roots:
            logger.info("Backup root: %s -> %s", item["label"], item["path"])
    return {"path": str(output), **manifest}


def create_manager_backup(
    manager: str,
    root: str | Path,
    output_path: str | Path | None = None,
    logger: logging.Logger | None = None,
    *,
    include_mod_files: bool = False,
    include_downloads: bool,
    selection: dict[str, bool] | None = None,
    require_live_vortex_state: bool = False,
    vortex_executable: str | Path | None = None,
    progress_callback: Any = None,
    cancel_check: Any = None,
) -> dict[str, Any]:
    """Create a manager-state .mvtbackup plus optional independent payload ZIP.

    ``include_mod_files`` and ``include_downloads`` select the sidecar payloads.
    The main .mvtbackup always contains only manager state/profile metadata.
    Download archives are selected explicitly and independently from installed
    mod payload files.
    """
    chosen = normalize_selection(selection)
    if str(manager).strip().casefold() == "vortex":
        chosen["profile_membership"] = True
    requested_mod_files = bool(include_mod_files)
    if selection is not None and "mod_files" in selection:
        requested_mod_files = bool(selection.get("mod_files"))
    requested_downloads = bool(include_downloads)

    output = Path(output_path).expanduser().resolve() if output_path is not None else None
    if output is None:
        backup_dir = default_backup_directory()
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        manager_name = "MO2" if str(manager).casefold() == "mo2" else "Vortex"
        output = backup_dir / f"{manager_name.upper()}_Backup_{stamp}{BACKUP_SUFFIX}"
        suffix = 1
        while output.exists():
            output = backup_dir / f"{manager_name.upper()}_Backup_{stamp}_{suffix:02d}{BACKUP_SUFFIX}"
            suffix += 1
    elif output.suffix.casefold() != BACKUP_SUFFIX:
        output = output.with_suffix(BACKUP_SUFFIX)
    output.parent.mkdir(parents=True, exist_ok=True)

    roots = _roots_for_manager(
        manager, root, logger, include_mod_files=False, selection=chosen,
        require_live_vortex_state=require_live_vortex_state,
        vortex_executable=vortex_executable,
    )
    sidecar_result: dict[str, Any] | None = None
    sidecar_path = output.with_name(output.stem + "_mod-files.zip")
    payload_roots = _optional_payload_roots(
        manager, root, logger, include_mod_files=requested_mod_files,
        include_downloads=requested_downloads, vortex_executable=vortex_executable,
    )
    if payload_roots:
        sidecar_result = _write_payload_sidecar(
            "MO2" if str(manager).strip().casefold() == "mo2" else "Vortex",
            payload_roots, sidecar_path, logger,
            progress_callback=progress_callback, cancel_check=cancel_check,
        )
    main_selection = dict(chosen)
    main_selection["mod_files"] = False
    manifest_selection = dict(chosen)
    manifest_selection["mod_files"] = bool(requested_mod_files)
    manifest_selection["downloads"] = bool(requested_downloads)
    try:
        result = _write_backup_archive(
            manager, roots, output, logger, include_mod_files=False, selection=main_selection,
            progress_callback=progress_callback, cancel_check=cancel_check,
            additional_payloads=sidecar_result, manifest_selection=manifest_selection,
        )
    except Exception:
        if sidecar_result is not None:
            sidecar_path.unlink(missing_ok=True)
        raise
    # The manifest records sidecar selection independently of the manager-state
    # payload. The large manager-state ZIP is never rewritten merely to toggle
    # these two descriptive flags.
    if logger:
        logger.info(
            "Created manager-state backup with independent optional payload: %s (mod_files=%s downloads=%s sidecar=%s)",
            output, requested_mod_files, requested_downloads, sidecar_path if sidecar_result else "none",
        )
    return result


def inspect_manager_backup(path: str | Path) -> dict[str, Any]:
    backup = Path(path).expanduser().resolve()
    if not backup.is_file():
        raise FileNotFoundError(f"Backup archive not found: {backup}")
    if not zipfile.is_zipfile(backup):
        raise ValueError("Selected file is not a valid MO2/Vortex backup archive.")
    with zipfile.ZipFile(backup, "r") as archive:
        archive_names = archive.namelist()
        seen_names: set[str] = set()
        duplicate_names: set[str] = set()
        for name in archive_names:
            if name in seen_names:
                duplicate_names.add(name)
            seen_names.add(name)
        if duplicate_names:
            raise ValueError(f"Backup archive contains duplicate member names: {sorted(duplicate_names)[:5]}")
        bad = archive.testzip()
        if bad:
            raise ValueError(f"Backup archive integrity check failed at: {bad}")
        try:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
        except (KeyError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Backup archive does not contain a readable manifest.json.") from exc
        if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT:
            raise ValueError("Backup archive format is not recognized.")
        if manifest.get("backup_mode") not in {"manager_state", "full"}:
            raise ValueError("Backup archive is missing a supported backup mode.")
        if manifest.get("version") != BACKUP_VERSION:
            raise ValueError(f"Unsupported backup format version: {manifest.get('version')}")
        if manifest.get("manager") not in {"MO2", "Vortex"}:
            raise ValueError("Backup archive manager type is invalid.")
        backup_selection = manifest.get("backup_selection")
        allowed_selection = {"profile_membership", "save_games", "game_settings", "plugin_order", "mod_files", "downloads"}
        legacy_selection = allowed_selection | {"loot_userlist"}
        if (not isinstance(backup_selection, dict)
                or frozenset(backup_selection) not in {frozenset(allowed_selection), frozenset(legacy_selection)}
                or any(not isinstance(value, bool) for value in backup_selection.values())):
            raise ValueError("Backup archive contains a missing or invalid data-selection description.")
        # Backups made by older MMT builds may describe LOOT as a selectable
        # payload. The setting is retired and intentionally discarded.
        manifest["backup_selection"] = {key: value for key, value in backup_selection.items()
                                        if key in allowed_selection}
        descriptor = manifest.get("additional_payloads")
        if descriptor is not None:
            if not isinstance(descriptor, dict):
                raise ValueError("Backup archive contains an invalid optional-payload descriptor.")
            filename = descriptor.get("filename")
            if not isinstance(filename, str) or not filename or Path(filename).name != filename or not filename.casefold().endswith(".zip"):
                raise ValueError("Backup archive contains an unsafe optional-payload filename.")
            if (not isinstance(descriptor.get("size_bytes"), int) or descriptor.get("size_bytes", -1) < 0
                    or not isinstance(descriptor.get("file_count"), int) or descriptor.get("file_count", -1) < 0
                    or not isinstance(descriptor.get("total_bytes"), int) or descriptor.get("total_bytes", -1) < 0
                    or not isinstance(descriptor.get("sha256"), str) or len(descriptor.get("sha256", "")) != 64
                    or not isinstance(descriptor.get("roots"), list)):
                raise ValueError("Backup archive contains invalid optional-payload integrity metadata.")
            seen_payload_ids: set[str] = set()
            for payload_root in descriptor["roots"]:
                if not isinstance(payload_root, dict):
                    raise ValueError("Backup archive contains an invalid optional-payload root.")
                payload_id = str(payload_root.get("id") or "")
                payload_path = str(payload_root.get("path") or "")
                if not payload_id or not all(ch.isalnum() or ch in "-_." for ch in payload_id) or payload_id in seen_payload_ids or not payload_path:
                    raise ValueError("Backup archive contains an invalid optional-payload root identity/path.")
                seen_payload_ids.add(payload_id)
                if payload_root.get("kind") not in {"mod_files", "downloads"}:
                    raise ValueError("Backup archive contains an unsupported optional-payload root kind.")
                if payload_root.get("relative_to") is not None:
                    relative = payload_root.get("relative_path")
                    if payload_root.get("relative_to") not in {"mo2_instance", "vortex_user_data"} or not isinstance(relative, str):
                        raise ValueError("Backup archive contains an invalid relative optional-payload target.")
                    rel_path = PurePosixPath(relative)
                    if rel_path.is_absolute() or ".." in rel_path.parts or "\\" in relative:
                        raise ValueError("Backup archive contains an unsafe relative optional-payload target.")
        roots = manifest.get("roots")
        if not isinstance(roots, list) or not roots:
            raise ValueError("Backup archive does not describe any restore locations.")
        manager = manifest.get("manager")
        ids: set[str] = set()
        primary_count = 0
        for item in roots:
            if not isinstance(item, dict) or not item.get("id") or not item.get("path"):
                raise ValueError("Backup archive contains an invalid root description.")
            root_id = str(item["id"])
            raw_path = str(item["path"])
            is_portable_token = bool(__import__("re").match(r"^%[A-Za-z0-9_]+%(?:[\\/].*)?$", raw_path))
            if is_portable_token and any(part == ".." for part in raw_path.replace("\\", "/").split("/")):
                raise ValueError("Backup restore path contains an unsafe parent traversal.")
            try:
                destination = expand_restore_path(raw_path) if is_portable_token else Path(raw_path).expanduser()
            except ValueError:
                # A portable archive may be inspected on a different OS/account
                # where the token is not defined yet. Restore itself will ask for
                # a valid environment mapping and fail closed if unresolved.
                destination = None
            if not is_portable_token and not destination.is_absolute() and not PureWindowsPath(raw_path).is_absolute():
                raise ValueError(f"Backup restore path is not absolute: {raw_path}")
            windows_destination = PureWindowsPath(raw_path)
            is_windows_drive_root = bool(windows_destination.drive and windows_destination.root and len(windows_destination.parts) <= 1)
            is_home_root = False
            try:
                is_home_root = destination is not None and destination.resolve() == Path.home().resolve()
            except OSError:
                pass
            is_filesystem_root = destination is not None and destination == Path(destination.anchor)
            if (is_filesystem_root or raw_path in {"/", "\\"}
                    or is_windows_drive_root or is_home_root):
                raise ValueError("Backup restore path points to a filesystem root or user home; refusing restore.")
            if root_id in ids or not all(ch.isalnum() or ch in "-_." for ch in root_id):
                raise ValueError("Backup archive contains an invalid or duplicate root identifier.")
            ids.add(root_id)
            if not isinstance(item.get("payload_included", True), bool):
                raise ValueError("Backup root contains an invalid payload inclusion flag.")
            include_paths = item.get("include_paths", [])
            if not isinstance(include_paths, list) or any(
                not isinstance(value, str) or not value or PurePosixPath(value).is_absolute()
                or ".." in PurePosixPath(value).parts or "\\" in value
                for value in include_paths
            ):
                raise ValueError("Backup root contains an unsafe metadata include path.")
            include_files = item.get("include_files", [])
            if not isinstance(include_files, list) or any(
                not isinstance(value, str) or not value or PurePosixPath(value).is_absolute()
                or ".." in PurePosixPath(value).parts or "\\" in value
                for value in include_files
            ):
                raise ValueError("Backup root contains an unsafe explicit metadata-file path.")
            preserve_existing = item.get("preserve_existing", [])
            if not isinstance(preserve_existing, list) or any(
                not isinstance(value, str) or not value or Path(value).is_absolute()
                or PureWindowsPath(value).is_absolute()
                or ".." in Path(value).parts or ".." in PureWindowsPath(value).parts
                or "\\" in value
                for value in preserve_existing
            ):
                raise ValueError("Backup root contains an unsafe preserve-existing path.")
            if item.get("primary"):
                primary_count += 1
                expected = "mo2_instance" if manager == "MO2" else "vortex_user_data"
                if root_id != expected:
                    raise ValueError("Backup primary root does not match its manager type.")
            elif manager == "MO2" and not (root_id.startswith("mo2_external_") or root_id.startswith("manager_loot_")):
                raise ValueError("Backup contains an unsupported external MO2 root identifier.")
            elif manager == "Vortex" and not (
                root_id.startswith(("staging_", "vortex_saves_", "vortex_loot_", "manager_loot_"))
                or root_id == "vortex_downloads"
            ):
                raise ValueError("Backup contains an unsupported external Vortex root identifier.")
        if primary_count != 1:
            raise ValueError("Backup archive must contain exactly one primary manager root.")
        names = set(archive_names)
        for name in names:
            if name == "manifest.json":
                continue
            path_part = PurePosixPath(name)
            if (path_part.is_absolute() or ".." in path_part.parts or "\\" in name
                    or ":" in path_part.parts[0] or not name.startswith("payload/")):
                raise ValueError(f"Unsafe path in backup archive: {name}")
            if len(path_part.parts) < 3 or path_part.parts[1] not in ids:
                raise ValueError(f"Backup archive contains an undeclared root payload: {name}")
        payload_infos = [info for info in archive.infolist() if info.filename != "manifest.json"]
        actual_file_count = len(payload_infos)
        actual_total_bytes = sum(info.file_size for info in payload_infos)
        if int(manifest.get("file_count", -1)) != actual_file_count:
            raise ValueError(
                f"Backup file count mismatch: manifest={manifest.get('file_count')} archive={actual_file_count}."
            )
        if int(manifest.get("total_bytes", -1)) != actual_total_bytes:
            raise ValueError(
                f"Backup byte count mismatch: manifest={manifest.get('total_bytes')} archive={actual_total_bytes}."
            )
        return manifest


def _merge_preserved_existing_tree(
    source: Path,
    destination: Path,
    moved: list[tuple[Path, Path]],
) -> None:
    """Merge files omitted from a quick backup without replacing backed-up files.

    This is used for MO2's mods directory when the backup contains only each
    mod's ``meta.ini``. The original mod payload is moved into the staged
    restore tree, but an archived ``meta.ini`` wins over its current version.
    Moves are recorded so a later root failure can roll the operation back.
    Reparse points are moved as opaque filesystem entries and never traversed.
    """
    if not source.exists() and not source.is_symlink():
        return
    if _is_reparse_point(source):
        if not destination.exists() and not destination.is_symlink():
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.rename(destination)
            moved.append((destination, source))
        return
    if source.is_file():
        if destination.exists() or destination.is_symlink():
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        source.rename(destination)
        moved.append((destination, source))
        return
    if not source.is_dir():
        return
    if not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        source.rename(destination)
        moved.append((destination, source))
        return
    if not destination.is_dir() or _is_reparse_point(destination):
        return
    try:
        children = sorted(source.iterdir(), key=lambda item: (item.name.casefold(), item.name))
    except OSError as exc:
        raise OSError(f"Could not preserve existing manager data during restore: {source}: {exc}") from exc
    for child in children:
        _merge_preserved_existing_tree(child, destination / child.name, moved)
    try:
        source.rmdir()
    except OSError:
        # Files which are intentionally not replaced (e.g. backed-up meta.ini)
        # remain in the previous root as an additional manual recovery copy.
        pass


def _validate_optional_payload_sidecar_archive(
    backup_path: str | Path, manifest: dict[str, Any], *,
    payload_archive_path: str | Path | None = None,
    restore_mod_files: bool = False, restore_downloads: bool = False,
) -> Path | None:
    """Validate the selected sidecar before any manager-state restore writes."""
    if not restore_mod_files and not restore_downloads:
        return None
    descriptor = manifest.get("additional_payloads")
    if not isinstance(descriptor, dict):
        raise FileNotFoundError("This manager-state backup has no additional payload ZIP.")
    if restore_mod_files and not descriptor.get("includes_mod_files"):
        raise ValueError("The selected backup does not contain installed mod files in its additional ZIP.")
    if restore_downloads and not descriptor.get("includes_downloads"):
        raise ValueError("The selected backup does not contain download archives in its additional ZIP.")
    backup = Path(backup_path).expanduser().resolve()
    sidecar = (
        Path(payload_archive_path).expanduser().resolve()
        if payload_archive_path is not None and str(payload_archive_path).strip()
        else backup.parent / str(descriptor["filename"])
    )
    if not sidecar.is_file():
        raise FileNotFoundError(
            f"Optional payload archive is missing: {sidecar}. "
            "Select the matching additional ZIP or restore the manager state without optional payloads."
        )
    if sidecar.suffix.casefold() != ".zip" or not zipfile.is_zipfile(sidecar):
        raise ValueError("The selected additional payload file is not a valid ZIP archive.")
    if sidecar.stat().st_size != int(descriptor["size_bytes"]):
        raise ValueError("Optional payload archive size does not match the main backup manifest.")
    digest = hashlib.sha256()
    with sidecar.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest().casefold() != str(descriptor["sha256"]).casefold():
        raise ValueError("Optional payload archive SHA-256 does not match the main backup manifest.")
    # Validate the small sidecar manifest and inventory before changing the
    # manager state. Member CRCs are checked as selected files are extracted.
    with zipfile.ZipFile(sidecar, "r") as archive:
        try:
            payload_manifest = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
        except (KeyError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Optional payload ZIP has no readable manifest.json.") from exc
        if (not isinstance(payload_manifest, dict)
                or payload_manifest.get("format") != "mvtb-backup-payload"
                or payload_manifest.get("version") != 1
                or payload_manifest.get("manager") != manifest.get("manager")):
            raise ValueError("Optional payload ZIP format/manager does not match the main backup.")
        members = [info for info in archive.infolist() if info.filename != "manifest.json"]
        total_bytes = sum(info.file_size for info in members)
        if (len(members) != int(descriptor["file_count"])
                or total_bytes != int(descriptor["total_bytes"])
                or int(payload_manifest.get("file_count", -1)) != len(members)
                or int(payload_manifest.get("total_bytes", -1)) != total_bytes):
            raise ValueError("Optional payload ZIP file count/byte count does not match its manifest.")
        names = [info.filename for info in members]
        if len(set(names)) != len(names):
            raise ValueError("Optional payload ZIP contains duplicate member names.")
    return sidecar


def _restore_optional_payload_sidecar(backup_path: str | Path, manifest: dict[str, Any], logger: logging.Logger | None, *, target_overrides: dict[str, str | Path] | None = None, payload_archive_path: str | Path | None = None, validated_payload_archive_path: str | Path | None = None, restore_mod_files: bool = False, restore_downloads: bool = False, progress_callback: Any = None) -> list[str]:
    """Restore selected installed-mod and/or download roots from the ZIP sidecar."""
    if not restore_mod_files and not restore_downloads:
        return []
    descriptor = manifest.get("additional_payloads")
    if not isinstance(descriptor, dict):
        raise FileNotFoundError("This manager-state backup has no separate mod/download payload ZIP.")
    if restore_mod_files and not descriptor.get("includes_mod_files"):
        raise ValueError("The selected backup does not contain installed mod files in its payload ZIP.")
    if restore_downloads and not descriptor.get("includes_downloads"):
        raise ValueError("The selected backup does not contain download archives in its payload ZIP.")
    sidecar = (
        Path(validated_payload_archive_path).expanduser().resolve()
        if validated_payload_archive_path is not None
        else _validate_optional_payload_sidecar_archive(
            backup_path, manifest, payload_archive_path=payload_archive_path,
            restore_mod_files=restore_mod_files, restore_downloads=restore_downloads,
        )
    )
    if sidecar is None:
        return []

    overrides = target_overrides or {}
    primary_root = next((item for item in manifest.get("roots", []) if item.get("primary")), None)
    primary_id = str(primary_root.get("id")) if isinstance(primary_root, dict) else ""
    primary_target = None
    if primary_root:
        primary_target = (Path(overrides[primary_id]).expanduser().resolve() if primary_id in overrides
                          else expand_restore_path(str(primary_root["path"])).resolve())
    selected_kinds = ({"mod_files"} if restore_mod_files else set()) | ({"downloads"} if restore_downloads else set())
    root_specs = [item for item in descriptor.get("roots", []) if item.get("kind") in selected_kinds]
    if not root_specs:
        raise ValueError("The selected optional payload categories contain no restorable roots.")
    restored: list[str] = []
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    with zipfile.ZipFile(sidecar, "r") as archive:
        # The full archive SHA-256 above verifies every byte before any writes;
        # zipfile also validates each member CRC as selected members are read.
        try:
            payload_manifest = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
        except (KeyError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Optional payload ZIP has no readable manifest.json.") from exc
        if (not isinstance(payload_manifest, dict) or payload_manifest.get("format") != "mvtb-backup-payload"
                or payload_manifest.get("version") != 1 or payload_manifest.get("manager") != manifest.get("manager")):
            raise ValueError("Optional payload ZIP format/manager does not match the main backup.")
        members = [info for info in archive.infolist() if info.filename != "manifest.json"]
        total_bytes = sum(info.file_size for info in members)
        if (len(members) != int(descriptor["file_count"]) or total_bytes != int(descriptor["total_bytes"])
                or int(payload_manifest.get("file_count", -1)) != len(members)
                or int(payload_manifest.get("total_bytes", -1)) != total_bytes):
            raise ValueError("Optional payload ZIP file count/byte count does not match its manifest.")
        names = [info.filename for info in members]
        if len(set(names)) != len(names):
            raise ValueError("Optional payload ZIP contains duplicate member names.")
        raw_roots = payload_manifest.get("roots")
        if not isinstance(raw_roots, list):
            raise ValueError("Optional payload ZIP root manifest is invalid.")
        payload_roots = {str(item.get("id")): item for item in raw_roots if isinstance(item, dict)}
        for item in root_specs:
            root_id = str(item["id"])
            side_root = payload_roots.get(root_id)
            if not isinstance(side_root, dict):
                raise ValueError(f"Optional payload root is missing from sidecar manifest: {root_id}")
            relative_to = side_root.get("relative_to")
            if relative_to:
                if primary_target is None or relative_to != primary_id:
                    raise ValueError("Optional payload root references an unknown primary restore root.")
                relative = PurePosixPath(str(side_root.get("relative_path") or ""))
                if relative.is_absolute() or not relative.parts or ".." in relative.parts or "\\" in str(relative):
                    raise ValueError("Optional payload restore target contains an unsafe relative path.")
                target = primary_target.joinpath(*relative.parts).resolve()
                if not _is_inside(target, primary_target):
                    raise ValueError("Optional payload restore target escapes the selected manager root.")
            else:
                target = expand_restore_path(str(side_root["path"])).resolve()
            if target == Path(target.anchor) or target == Path.home().resolve():
                raise ValueError("Optional payload restore target is a filesystem root or user home.")
            if target.exists() and (not target.is_dir() or _is_reparse_point(target)):
                raise ValueError(f"Optional payload restore target is not a safe directory: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            stage = Path(tempfile.mkdtemp(prefix=f".{target.name}.mvt-payload-restore-", dir=target.parent))
            prefix = f"payload/{root_id}/"
            root_infos = [info for info in members if info.filename.startswith(prefix)]
            try:
                if not root_infos:
                    raise ValueError(f"Optional payload archive contains no files for root: {root_id}")
                root_total = max(1, sum(info.file_size for info in root_infos))
                current = copied_count = copied_bytes = 0
                for info in sorted(root_infos, key=lambda value: value.filename.casefold()):
                    relative_member = PurePosixPath(info.filename[len(prefix):])
                    if relative_member.is_absolute() or not relative_member.parts or ".." in relative_member.parts or "\\" in info.filename:
                        raise ValueError(f"Unsafe optional payload member path: {info.filename}")
                    destination = stage.joinpath(*relative_member.parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info, "r") as source, destination.open("wb") as output:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            output.write(chunk)
                            current += len(chunk)
                            if callable(progress_callback):
                                progress_callback(current, root_total, f"Restoring payload {destination.name}", "restore_payload")
                    if destination.stat().st_size != info.file_size:
                        raise OSError(f"Optional payload file size mismatch after extraction: {destination}")
                    mode = (info.external_attr >> 16) & 0o777
                    if mode:
                        try:
                            destination.chmod(mode)
                        except OSError:
                            if logger:
                                logger.warning("Could not restore optional payload file permissions: %s", destination)
                    try:
                        modified = datetime(*info.date_time).timestamp()
                        os.utime(destination, (modified, modified))
                    except (OSError, OverflowError, ValueError):
                        pass
                    copied_count += 1
                    copied_bytes += info.file_size
                if copied_count != len(root_infos) or copied_bytes != sum(info.file_size for info in root_infos):
                    raise OSError(f"Optional payload root verification failed: {root_id}")
                previous = None
                if target.exists():
                    previous = target.with_name(f"{target.name}.pre_restore_payload_{timestamp}")
                    suffix = 1
                    while previous.exists():
                        previous = target.with_name(f"{target.name}.pre_restore_payload_{timestamp}_{suffix}")
                        suffix += 1
                    target.rename(previous)
                try:
                    stage.rename(target)
                except Exception:
                    if previous is not None and previous.exists() and not target.exists():
                        previous.rename(target)
                    raise
                restored.append(str(target))
                if logger:
                    logger.info("Restored optional %s payload root: %s (files=%d bytes=%d; prior folder=%s)", item.get("kind"), target, copied_count, copied_bytes, previous)
            finally:
                if stage.exists():
                    shutil.rmtree(stage, ignore_errors=True)
    return restored


def _move_path(source: Path, destination: Path) -> None:
    """Rename one file or folder; wait briefly if another program is just using it."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(5):
        try:
            source.rename(destination)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def _same_as_archived(path: Path, archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    """Return whether a file still has the content that the backup has for it."""
    try:
        file_info = path.lstat()
        if not stat.S_ISREG(file_info.st_mode) or file_info.st_size != info.file_size:
            return False
        checksum = 0
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                checksum = zlib.crc32(chunk, checksum)
        return checksum == info.CRC
    except OSError:
        return False


def _restore_root_in_place(
    item: dict[str, Any], target: Path, stage_root: Path, previous: Path,
    manifest: dict[str, Any], archived: list[str], moves: list[tuple[Path, Path]],
) -> None:
    """Put the staged files into an existing root without renaming the root itself.

    Windows does not rename a folder while any program uses it or something in
    it. Here only files that differ are exchanged, and files that the backup
    would contain if they had existed are moved away. The replaced files are
    collected in ``previous``. Everything the backup never covers (mods, logs,
    caches) stays where it is. ``moves`` records (new place, old place).
    """
    def move(source: Path, destination: Path) -> None:
        _move_path(source, destination)
        moves.append((destination, source))

    def key(relative: PurePosixPath) -> str:
        return os.path.normcase(str(relative))

    names = [PurePosixPath(name) for name in archived]
    archived_files = {key(name) for name in names}
    archived_folders = {key(parent) for name in names for parent in name.parents}
    preserved = [PurePosixPath(str(value)) for value in item.get("preserve_existing") or []]
    preserved_keys = {key(value) for value in preserved}

    def is_preserved(relative: PurePosixPath) -> bool:
        return any(key(value) in preserved_keys for value in (relative, *relative.parents))

    # Files that appeared after the backup was made.
    extra: list[PurePosixPath] = []
    manager = str(manifest["manager"])
    if manager == "MO2":
        for path in _iter_files(
            target, manager, root_spec={**item, "include_files": []},
            include_mod_files=str(manifest.get("backup_mode")) == "full",
            selection=manifest.get("backup_selection"),
        ):
            relative = PurePosixPath(path.relative_to(target).as_posix())
            if (key(relative) not in archived_files and not is_preserved(relative)
                    and relative.name.casefold() != "userlist.yaml"):
                extra.append(relative)
    for relative in extra:
        move(target.joinpath(*relative.parts), previous.joinpath(*relative.parts))

    # The files of a LevelDB database belong together and are never mixed.
    units = [stage_root / "state.v2"] if (stage_root / "state.v2").is_dir() else []
    units += sorted(path for path in stage_root.rglob("*")
                    if path.is_file() and not any(unit in path.parents for unit in units))
    for unit in units:
        relative = unit.relative_to(stage_root)
        current = target / relative
        if (unit.is_file() and current.is_file() and not _is_reparse_point(current)
                and filecmp.cmp(unit, current, shallow=False)):
            continue
        if current.exists() or current.is_symlink():
            move(current, previous / relative)
        move(unit, current)

    # Remove the empty folders of a profile that did not exist before.
    for relative in extra:
        top = None
        for folder in relative.parents:
            if folder.parts and key(folder) not in archived_folders:
                top = target.joinpath(*folder.parts)
        if top is None or not top.is_dir():
            continue
        for current, _dirs, _files in os.walk(top, topdown=False, followlinks=False):
            try:
                Path(current).rmdir()
            except OSError:
                pass  # not empty: it contains something the backup does not cover


def restore_manager_backup(
    backup_path: str | Path,
    logger: logging.Logger | None = None,
    *,
    create_safety_backup: bool = True,
    target_overrides: dict[str, str | Path] | None = None,
    vortex_executable: str | Path | None = None,
    progress_callback: Any = None,
    restore_mod_files: bool = False,
    restore_downloads: bool = False,
    payload_archive_path: str | Path | None = None,
) -> dict[str, Any]:
    """Restore all backup roots to their recorded locations.

    The current manager data is backed up first. Each restored directory is
    staged beside its destination and swapped in only after extraction passes.
    The replaced pre-restore directories are retained as an additional fallback.
    Undoing a run in MO2 (``create_safety_backup=False``) and every root whose
    folder is in use exchange only the changed files inside the folder.
    ``target_overrides`` may remap a manifest root id (for example
    ``vortex_user_data``) to the currently selected Vortex --user-data folder.
    """
    manifest = inspect_manager_backup(backup_path)
    # Verify an optional large sidecar before making any manager-state changes.
    # A missing, renamed or altered ZIP must not leave a half-completed restore.
    validated_payload_archive = _validate_optional_payload_sidecar_archive(
        backup_path, manifest, payload_archive_path=payload_archive_path,
        restore_mod_files=restore_mod_files, restore_downloads=restore_downloads,
    )
    manager = str(manifest["manager"])
    roots = [item for item in manifest["roots"]
             if not str(item.get("id") or "").startswith(("manager_loot_", "vortex_loot_"))]
    overrides = target_overrides or {}
    known_root_ids = {str(item.get("id")) for item in roots}
    unknown_overrides = set(str(key) for key in overrides) - known_root_ids
    if unknown_overrides:
        raise ValueError(f"Restore target override references unknown backup roots: {sorted(unknown_overrides)}")
    targets = [
        (item, Path(overrides[str(item["id"])]).expanduser().resolve()
         if str(item.get("id")) in overrides else expand_restore_path(item["path"]).resolve())
        for item in roots if item.get("payload_included", True)
    ]
    for item, target in targets:
        if not target.is_dir() or _is_reparse_point(target):
            continue
        kind = str(item.get("kind") or "")
        preserved = set(str(value) for value in (item.get("preserve_existing") or []))
        try:
            if manager == "Vortex" and item.get("primary"):
                # Current and legacy Vortex builds may have game-wide userlists
                # beside profile directories, or older profile-local copies.
                for game_dir in target.iterdir():
                    if not game_dir.is_dir() or _is_reparse_point(game_dir):
                        continue
                    game_userlist = game_dir / "userlist.yaml"
                    if game_userlist.is_file() and not _is_reparse_point(game_userlist):
                        preserved.add(game_userlist.relative_to(target).as_posix())
                    profiles_dir = game_dir / "profiles"
                    if profiles_dir.is_dir() and not _is_reparse_point(profiles_dir):
                        for profile_dir in profiles_dir.iterdir():
                            if not profile_dir.is_dir() or _is_reparse_point(profile_dir):
                                continue
                            profile_userlist = profile_dir / "userlist.yaml"
                            if profile_userlist.is_file() and not _is_reparse_point(profile_userlist):
                                preserved.add(profile_userlist.relative_to(target).as_posix())
            elif manager == "MO2" and (item.get("primary") or kind == "mo2_external_profiles"):
                # Older MO2 backups may contain profile-local userlists.
                # They are no longer restored, but the currently installed
                # files must survive the directory swap unchanged.
                profiles_dir = Path(mo2_instance_paths(target)["profiles"]) if item.get("primary") else target
                if profiles_dir.is_dir() and not _is_reparse_point(profiles_dir):
                    for profile_dir in profiles_dir.iterdir():
                        if not profile_dir.is_dir() or _is_reparse_point(profile_dir):
                            continue
                        profile_userlist = profile_dir / "userlist.yaml"
                        if profile_userlist.is_file() and not _is_reparse_point(profile_userlist):
                            preserved.add(profile_userlist.relative_to(target).as_posix())
        except OSError as exc:
            raise OSError(f"Could not preserve existing manager userlists during legacy backup restore: {target}: {exc}") from exc
        if preserved:
            item["preserve_existing"] = sorted(preserved, key=str.casefold)
    if not targets:
        raise ValueError("Backup contains no restorable manager-state payload.")
    for index, (_item, target) in enumerate(targets):
        if any(_is_inside(target, other) or _is_inside(other, target)
               for _other_item, other in targets[index + 1:]):
            raise ValueError("Backup contains overlapping restore roots; refusing an ambiguous restore.")

    safety_backup: str | None = None
    existing_primary = next((path for item, path in targets if item.get("primary")), None)
    if create_safety_backup and existing_primary is not None and existing_primary.is_dir():
        # Do not generate an empty safety archive for a brand-new restore target.
        # If a Vortex --user-data root was remapped, rediscover its current layout
        # instead of reusing source-root-relative include_paths from the old backup.
        has_current_data = False
        try:
            has_current_data = next(existing_primary.iterdir(), None) is not None
        except OSError as exc:
            raise OSError(f"Could not inspect current restore target before safety backup: {existing_primary}: {exc}") from exc
        if has_current_data:
            vortex_state_db = existing_primary / "state.v2" if manager == "Vortex" else None
            if manager == "Vortex" and vortex_state_db is not None and not (
                vortex_state_db.is_file() or vortex_state_db.is_dir()
            ):
                if logger:
                    logger.warning(
                        "The current Vortex target has no state.v2 database; the target folder will still be "
                        "retained as a pre-restore directory fallback, but no live-state .mvtbackup can be made."
                    )
            elif manager == "Vortex" and "vortex_user_data" in overrides:
                safety_roots = _roots_for_manager(
                    "Vortex", existing_primary, logger,
                    include_mod_files=str(manifest["backup_mode"]) == "full",
                    vortex_executable=vortex_executable,
                )
            else:
                # Use the exact destinations that this restore is about to overwrite.
                # Do not require the current MO2 tree to be healthy enough for ordinary
                # instance detection: this restore may be intended to repair that tree.
                safety_roots = [
                    {**item, "path": str(target), "primary": bool(item.get("primary"))}
                    for item, target in targets
                ]
            if not (manager == "Vortex" and vortex_state_db is not None
                    and not (vortex_state_db.is_file() or vortex_state_db.is_dir())):
                safety = _write_backup_archive(
                    manager, safety_roots, logger=logger,
                    include_mod_files=str(manifest["backup_mode"]) == "full",
                )
                safety_backup = safety["path"]

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    staged: list[tuple[dict[str, Any], Path, Path]] = []
    replaced: list[tuple[Path, Path | None, list[tuple[Path, Path]]]] = []
    in_place_moves: list[tuple[Path, Path]] = []
    previous_roots: list[Path] = []
    prefer_in_place = manager == "MO2" and not create_safety_backup
    archived_names: dict[Path, list[str]] = {}
    restore_total_bytes = 0
    restore_total_files = 0
    with zipfile.ZipFile(Path(backup_path).expanduser().resolve(), "r") as count_archive:
        for item, _target in targets:
            prefix = f"payload/{item['id']}/"
            for info in count_archive.infolist():
                relative_name = info.filename[len(prefix):] if info.filename.startswith(prefix) else ""
                if (relative_name and not info.filename.endswith("/")
                        and PurePosixPath(relative_name).name.casefold() != "userlist.yaml"):
                    restore_total_bytes += int(info.file_size)
                    restore_total_files += 1
    restore_done_bytes = 0
    restore_progress_total = max(1, restore_total_bytes + len(targets))
    if callable(progress_callback):
        progress_callback(0, restore_progress_total, "Preparing backup restoration", "rollback")
    try:
        with zipfile.ZipFile(Path(backup_path).expanduser().resolve(), "r") as archive:
            archive_names = set(archive.namelist())
            for item, target in targets:
                if target.exists() and not target.is_dir():
                    raise NotADirectoryError(f"Restore target is not a directory: {target}")
                target.parent.mkdir(parents=True, exist_ok=True)
                stage_root = Path(tempfile.mkdtemp(prefix=f".{target.name}.mvt-restore-", dir=target.parent))
                staged.append((item, target, stage_root))
                prefix = f"payload/{item['id']}/"
                expected_root_infos = [info for info in archive.infolist()
                                       if info.filename.startswith(prefix) and not info.filename.endswith("/")
                                       and PurePosixPath(info.filename[len(prefix):]).name.casefold() != "userlist.yaml"]
                archived_names[target] = [info.filename[len(prefix):] for info in expected_root_infos]
                restored_root_files = 0
                restored_root_bytes = 0
                for name in sorted(info.filename for info in expected_root_infos):
                    if not name.startswith(prefix) or name.endswith("/"):
                        continue
                    relative = PurePosixPath(name[len(prefix):])
                    if relative.is_absolute() or ".." in relative.parts:
                        raise ValueError(f"Unsafe restore path in backup: {name}")
                    destination = stage_root.joinpath(*relative.parts)
                    info = archive.getinfo(name)
                    if prefer_in_place and _same_as_archived(target.joinpath(*relative.parts), archive, info):
                        restored_root_files += 1
                        restored_root_bytes += info.file_size
                        restore_done_bytes += info.file_size
                        if callable(progress_callback):
                            progress_callback(
                                restore_done_bytes, restore_progress_total,
                                f"Restoring {destination.name}", "rollback",
                            )
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info, "r") as source, destination.open("wb") as out:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            out.write(chunk)
                            restore_done_bytes += len(chunk)
                            if callable(progress_callback):
                                progress_callback(
                                    restore_done_bytes, restore_progress_total,
                                    f"Restoring {destination.name}", "rollback",
                                )
                    written_size = destination.stat().st_size
                    if written_size != info.file_size:
                        raise OSError(
                            f"Restore verification failed for {destination}: "
                            f"expected={info.file_size} actual={written_size}"
                        )
                    restored_root_files += 1
                    restored_root_bytes += written_size
                    mode = (info.external_attr >> 16) & 0o777
                    if mode:
                        try:
                            destination.chmod(mode)
                        except OSError:
                            if logger:
                                logger.warning("Could not restore file permissions: %s", destination)
                    try:
                        modified = datetime(*info.date_time).timestamp()
                        os.utime(destination, (modified, modified))
                    except (OSError, OverflowError, ValueError):
                        pass
                expected_root_bytes = sum(info.file_size for info in expected_root_infos)
                if (restored_root_files != len(expected_root_infos)
                        or restored_root_bytes != expected_root_bytes):
                    raise OSError(
                        f"Restore root verification failed for {item.get('label', item['id'])}: "
                        f"files={restored_root_files}/{len(expected_root_infos)} "
                        f"bytes={restored_root_bytes}/{expected_root_bytes}"
                    )
        # Swap only after every payload root has been fully extracted.
        for item, target, stage_root in staged:
            previous: Path | None = None
            moved_preserved: list[tuple[Path, Path]] = []
            if target.exists():
                previous = target.with_name(f"{target.name}.pre_restore_{timestamp}")
                suffix = 1
                while previous.exists():
                    previous = target.with_name(f"{target.name}.pre_restore_{timestamp}_{suffix}")
                    suffix += 1
                in_place = prefer_in_place
                if not in_place:
                    try:
                        target.rename(previous)
                    except OSError as exc:
                        in_place = True
                        if logger:
                            logger.info(
                                "The folder is in use and cannot be exchanged as a whole; restoring the changed files inside it: %s (%s)",
                                target, exc,
                            )
                if in_place:
                    _restore_root_in_place(
                        item, target, stage_root, previous, manifest, archived_names[target], in_place_moves,
                    )
                    if previous.exists():
                        previous_roots.append(previous)
                    if logger:
                        logger.info("Restored %s backup root: %s (replaced files: %s)",
                                    item.get("label", item["id"]), target, previous if previous.exists() else "none")
                    restore_done_bytes += 1
                    if callable(progress_callback):
                        progress_callback(
                            min(restore_done_bytes, restore_progress_total), restore_progress_total,
                            f"Restored {item.get('label', item['id'])}", "rollback",
                        )
                    continue
                previous_roots.append(previous)
            try:
                # A manager-state backup does not contain mod payloads. Move
                # those existing folders into the staged tree before swapping,
                # so restoring profiles/state never deletes installed mods.
                if previous is not None:
                    for relative_value in item.get("preserve_existing", []):
                        relative = PurePosixPath(str(relative_value))
                        source = previous.joinpath(*relative.parts)
                        destination = stage_root.joinpath(*relative.parts)
                        if source.exists() or source.is_symlink():
                            _merge_preserved_existing_tree(source, destination, moved_preserved)
                stage_root.rename(target)
            except Exception:
                for preserved_destination, old_source in reversed(moved_preserved):
                    try:
                        preserved_destination.rename(old_source)
                    except OSError:
                        if logger:
                            logger.exception("Could not put preserved payload back during restore rollback: %s", old_source)
                if previous is not None and previous.exists() and not target.exists():
                    previous.rename(target)
                raise
            # The staged root has now moved to target. Remap every recorded
            # preserved-data destination so a later failure can move it back
            # before deleting the newly restored target tree.
            committed_moves = [
                (target.joinpath(*destination.relative_to(stage_root).parts), source)
                for destination, source in moved_preserved
            ]
            replaced.append((target, previous, committed_moves))
            if logger:
                logger.info("Restored %s backup root: %s", item.get("label", item["id"]), target)
            restore_done_bytes += 1
            if callable(progress_callback):
                progress_callback(
                    min(restore_done_bytes, restore_progress_total), restore_progress_total,
                    f"Restored {item.get('label', item['id'])}", "rollback",
                )
    except Exception:
        for new_place, old_place in reversed(in_place_moves):
            try:
                _move_path(new_place, old_place)
            except OSError:
                if logger:
                    logger.exception("Could not put a file back during restore rollback: %s", old_place)
        # Roll back directory swaps that completed before a later root failed.
        for target, previous, moved_preserved in reversed(replaced):
            try:
                for preserved_destination, old_source in reversed(moved_preserved):
                    if preserved_destination.exists() or preserved_destination.is_symlink():
                        old_source.parent.mkdir(parents=True, exist_ok=True)
                        preserved_destination.rename(old_source)
                if target.exists():
                    shutil.rmtree(target)
                if previous is not None and previous.exists():
                    previous.rename(target)
            except OSError:
                if logger:
                    logger.exception("Failed to roll back partially restored directory: %s", target)
        raise
    finally:
        for _item, _target, stage_root in staged:
            if stage_root.exists():
                shutil.rmtree(stage_root, ignore_errors=True)

    restored_payload_roots = _restore_optional_payload_sidecar(
        backup_path, manifest, logger, target_overrides=overrides,
        payload_archive_path=payload_archive_path,
        validated_payload_archive_path=validated_payload_archive,
        restore_mod_files=restore_mod_files, restore_downloads=restore_downloads,
        progress_callback=progress_callback,
    )
    return {
        "status": "restored", "manager": manager,
        "backup": str(Path(backup_path).expanduser().resolve()),
        "restored_roots": [str(target) for _item, target in targets],
        "restored_payload_roots": restored_payload_roots,
        "previous_roots": [str(previous) for previous in previous_roots],
        "safety_backup": safety_backup,
    }
