"""Conservative, preview-first cleanup for MO2, Vortex, and standalone game folders.

No destructive action is performed by ``build_cleanup_plan``. Execution requires
a confirmation and moves payloads to the OS recycle bin. Only removing a whole
game category deletes permanently. On Windows, the Shell supplies the
confirmation and progress UI for the recycle bin.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from .localization import translate_source_text as _tr_source

import configparser
import fnmatch
import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

from .companion import with_general_header
from .game_identity import identity_from_mo2, identity_from_vortex
from .transfer import resolve_mo2_instance
from .mo2_instance import mo2_instance_paths

class CleanupOperationAborted(RuntimeError):
    """The Shell interrupted a cleanup after reporting per-item outcomes."""

    def __init__(
        self, message: str, *, succeeded_paths: list[str] | None = None,
        failed_paths: list[str] | None = None, unknown_paths: list[str] | None = None,
        already_missing_paths: list[str] | None = None,
        shell_aborted: bool = True, metadata_updated: int = 0,
    ) -> None:
        super().__init__(message)
        self.succeeded_paths = list(succeeded_paths or [])
        self.failed_paths = list(failed_paths or [])
        self.unknown_paths = list(unknown_paths or [])
        self.already_missing_paths = list(already_missing_paths or [])
        self.shell_aborted = bool(shell_aborted)
        self.metadata_updated = int(metadata_updated)


class CleanupRecycleOutcome:
    """Explicit result of the recycle-bin phase."""

    def __init__(
        self, recycled_paths: list[str] | None = None,
        already_missing_paths: list[str] | None = None,
    ) -> None:
        self.recycled_paths = list(recycled_paths or [])
        self.already_missing_paths = list(already_missing_paths or [])


class _CleanupProgressCollector:
    """Collect authoritative per-item delete HRESULTs from IFileOperation."""

    def __init__(self, paths: list[Path]) -> None:
        self._keys = {_cleanup_path_key(path): str(path) for path in paths}
        self.results: dict[str, dict[str, Any]] = {}
        self.finish_hresult: int | None = None
        self.progress: tuple[int, int] | None = None

    def record(self, raw_path: str | None, hresult: int) -> None:
        if not raw_path:
            return
        key = _cleanup_path_key(raw_path)
        original = self._keys.get(key)
        if original is None:
            # Keep unexpected callback paths for diagnostics, but never treat
            # them as one of the approved cleanup roots.
            original = str(raw_path)
        previous = self.results.get(key, {})
        history = list(previous.get("history", []))
        history.append(int(hresult))
        unsigned = int(hresult) & 0xFFFFFFFF
        # COPYENGINE_S_DONT_PROCESS_CHILDREN is a successful Shell status, not
        # an error. It means the Shell has completed this item without
        # separately processing its child entries. The caller still verifies
        # that the approved source path is actually gone before accepting the
        # recycle operation. Explicit ignored/pending statuses remain false.
        self.results[key] = {
            "path": original,
            "hresult": int(hresult),
            "history": history,
            "succeeded": unsigned in {0, 0x00270008},
        }

    def set_finish(self, hresult: int) -> None:
        self.finish_hresult = int(hresult)

    def set_progress(self, total: int, completed: int) -> None:
        self.progress = (int(total), int(completed))


def _emit_cleanup_progress(
    callback: Callable[[str, int, int], Any] | None,
    phase: str,
    completed: int = 0,
    total: int = 0,
) -> None:
    """Send best-effort progress without allowing UI/reporting failures to affect cleanup."""
    if callback is None:
        return
    try:
        callback(str(phase), max(0, int(completed)), max(0, int(total)))
    except Exception:
        logging.getLogger("mvtb.cleanup").debug("Cleanup progress callback failed", exc_info=True)


def _cleanup_path_key(value: str | Path) -> str:
    """Normalize shell callback paths for case-insensitive Windows matching."""
    raw = os.path.normpath(os.path.abspath(os.fspath(value)))
    if raw.startswith("\\\\?\\"):
        raw = raw[4:]
    return os.path.normcase(raw)


def _cleanup_source_path_state(path: str | Path) -> str:
    """Return present/missing/unverified without hiding access errors."""
    try:
        Path(path).lstat()
        return "present"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unverified"


_WINDOWS_CLEANUP_ERROR_NAMES = {
    2: "file not found",
    3: "path not found",
    5: "access denied; check permissions or read-only/security software",
    32: "sharing violation; the file may be in use",
    33: "lock violation; the file may be locked",
    80: "file already exists",
    82: "cannot make directory entry",
    112: "disk full",
    123: "invalid path or filename",
    145: "directory is not empty",
    206: "path or filename is too long",
    995: "operation aborted",
    1223: "operation cancelled by the user",
}


def _windows_cleanup_hresult_detail(value: Any) -> str:
    """Describe a Shell HRESULT without guessing when it is not Win32-derived."""
    try:
        unsigned = int(value) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return "PostDeleteItem HRESULT unavailable"
    if unsigned == 0:
        return "S_OK"
    shell_statuses = {
        0x00270003: "COPYENGINE_S_NOT_HANDLED (the Shell operation was not handled; source-path verification is still required)",
        0x00270008: "COPYENGINE_S_DONT_PROCESS_CHILDREN (successful Shell status; child items are not processed)",
        0x80270002: "COPYENGINE_E_REQUIRES_ELEVATION (administrator elevation required)",
        0x00270005: "COPYENGINE_S_USER_IGNORED (item skipped/ignored by Windows Shell)",
        0x0027000B: "COPYENGINE_S_PENDING (operation pending; not a completed delete)",
    }
    if unsigned in shell_statuses:
        return f"0x{unsigned:08X} ({shell_statuses[unsigned]})"
    if unsigned & 0xFFFF0000 == 0x80070000:
        code = unsigned & 0xFFFF
        description = _WINDOWS_CLEANUP_ERROR_NAMES.get(code)
        if description:
            return f"0x{unsigned:08X} ({description})"
        return f"0x{unsigned:08X} (Win32 error {code})"
    return f"0x{unsigned:08X} (HRESULT)"


def _windows_cleanup_item_failure_details(
    failed_paths: list[str], callback_results: dict[str, Any],
) -> list[str]:
    """Return privacy-conscious per-item errors (basename only, no user paths)."""
    details: list[str] = []
    for raw_path in failed_paths:
        path = Path(raw_path)
        callback = callback_results.get(_cleanup_path_key(path))
        name = path.name or "<unnamed item>"
        if isinstance(callback, dict) and callback.get("hresult") is not None:
            history = [int(value) & 0xFFFFFFFF for value in callback.get("history", [])]
            final_hresult = int(callback.get("hresult")) & 0xFFFFFFFF
            if 0x80270002 in history and final_hresult == 0x00270005:
                reason = (
                    "administrator elevation was required; Windows Shell then marked the item as ignored/skipped "
                    "(UAC elevation was not completed)"
                )
            elif final_hresult == 0x00270005:
                reason = "Windows Shell marked the item as ignored/skipped; it was not deleted"
            elif final_hresult == 0x0027000B:
                reason = "Windows Shell reported the operation as pending; deletion was not confirmed"
            else:
                reason = _windows_cleanup_hresult_detail(callback.get("hresult"))
            if callback.get("succeeded"):
                reason += "; PostDeleteItem returned a success status but the source still exists"
            if history:
                reason += " (callback sequence: " + " -> ".join(f"0x{value:08X}" for value in history) + ")"
        else:
            reason = "no usable PostDeleteItem result; check callback and source-path diagnostics"
        details.append(f"{name} [{reason}]")
    return details


def resolve_cleanup_source(manager: str, root: str | Path) -> tuple[str, Path]:
    """Normalize a cleanup source and detect a selected Vortex isolated Vortex instance root.

    The GUI historically defaulted to MO2. If a user browses to the nested
    Vortex application folder instead of the sibling ``Vortex Data\\InstanceN``
    directory, use the matching managed-instance marker to select Vortex automatically.
    A plain folder name is not enough to switch managers.
    """
    requested_manager = str(manager or "").strip() or "MO2"
    selected = Path(root).expanduser().resolve()
    try:
        from .vortex_files import (
            is_vortex_managed_instance_user_data_folder,
            is_vortex_user_data_folder,
            resolve_vortex_user_data_folder,
        )
        vortex_root = resolve_vortex_user_data_folder(selected)
        if (is_vortex_user_data_folder(vortex_root)
                or is_vortex_managed_instance_user_data_folder(vortex_root)):
            return "Vortex", vortex_root
        if requested_manager.casefold() == "vortex":
            return "Vortex", vortex_root
    except (OSError, RuntimeError, ValueError):
        if requested_manager.casefold() == "vortex":
            raise
    return requested_manager, selected


# Keep the operation interactive: no FOF_NOCONFIRMATION, FOF_SILENT, or
# FOF_NOERRORUI. On Windows 8+, FOFX_RECYCLEONDELETE is the explicit
# IFileOperation flag for recycling, and FOFX_ADDUNDORECORD is preferred to
# the older FOF_ALLOWUNDO flag. Older Windows versions keep FOF_ALLOWUNDO.
FOF_ALLOWUNDO = 0x0040
FOFX_RECYCLEONDELETE = 0x00080000
FOFX_ADDUNDORECORD = 0x20000000
WINDOWS_DELETE_FLAGS = FOF_ALLOWUNDO  # Legacy fallback for Windows < 8.


def _windows_delete_operation_flags(version_info: Any = None) -> int:
    """Return the correct Recycle Bin flags for the native IFileOperation API.

    Windows 8 introduced FOFX_RECYCLEONDELETE. Microsoft documents
    FOFX_ADDUNDORECORD as the preferred replacement for FOF_ALLOWUNDO on
    IFileOperation. Keep FOF_ALLOWUNDO only for older supported Windows.
    """
    if version_info is None:
        try:
            version_info = sys.getwindowsversion()
        except (AttributeError, OSError):
            return WINDOWS_DELETE_FLAGS
    try:
        major = int(getattr(version_info, "major", version_info[0]))
        minor = int(getattr(version_info, "minor", version_info[1]))
    except (TypeError, ValueError, IndexError, AttributeError):
        return WINDOWS_DELETE_FLAGS
    if (major, minor) >= (6, 2):
        return FOFX_RECYCLEONDELETE | FOFX_ADDUNDORECORD
    return FOF_ALLOWUNDO


MOD_CLEANUP_MODES = {
    "uninstalled": "Uninstalled mods",
    "disabled": "Mods disabled in every profile",
    "all": "All mods",
    "uninstalled_archives": "Archives of mods that are not installed",
}

MOD_ARCHIVE_SUFFIXES = {".7z", ".zip", ".zipx", ".rar"}


def _is_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _safe_regular_file(path: Path) -> bool:
    try:
        return path.is_file() and not _is_reparse(path)
    except OSError:
        return False


def _contains_reparse_point(folder: Path) -> Path | None:
    """Find a nested symlink/junction before moving a whole mod directory."""
    stack = [folder]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                        is_link = stat.S_ISLNK(info.st_mode) or bool(
                            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                        )
                        if is_link:
                            return Path(entry.path)
                        if stat.S_ISDIR(info.st_mode):
                            stack.append(Path(entry.path))
                    except OSError:
                        return Path(entry.path)
        except OSError:
            return current
    return None


def _read_ini(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str.lower
    if path.is_file() and not _is_reparse(path):
        parser.read_string(with_general_header(path.read_text(encoding="utf-8-sig")), source=str(path))
    return parser


def _mo2_mod_metadata(folder: Path) -> dict[str, str]:
    parser = _read_ini(folder / "meta.ini")
    general = parser["General"] if parser.has_section("General") else {}
    bridge = parser["Bridge Metadata"] if parser.has_section("Bridge Metadata") else {}

    def first(*keys: str) -> str:
        for section in (general, bridge):
            for key in keys:
                value = str(section.get(key, "") or "").strip()
                if value:
                    return value
        return ""

    return {
        "version": first("version", "modversion"),
        "archive": first("installationfile", "archive", "archivefile", "filename", "archivename"),
        "name": folder.name,
    }




def _iter_mod_archive_files(download_root: Path) -> tuple[list[Path], list[str]]:
    """List archive payloads without following junctions, symlinks or reparse points."""
    files: list[Path] = []
    warnings: list[str] = []
    if not download_root.is_dir() or _is_reparse(download_root):
        return files, [f"Download directory is missing or unsafe: {download_root}"]
    stack = [download_root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                rows = sorted(entries, key=lambda entry: (entry.name.casefold(), entry.name))
                for entry in rows:
                    candidate = Path(entry.path)
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        warnings.append(f"Could not inspect download entry {candidate}: {exc}")
                        continue
                    is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    )
                    if is_reparse:
                        warnings.append(f"Skipped reparse point in downloads: {candidate}")
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(candidate)
                    elif stat.S_ISREG(info.st_mode) and candidate.suffix.casefold() in MOD_ARCHIVE_SUFFIXES:
                        if _inside(candidate, download_root):
                            files.append(candidate.resolve())
        except OSError as exc:
            warnings.append(f"Could not scan download directory {current}: {exc}")
    files.sort(key=lambda item: (str(item.relative_to(download_root.resolve())).casefold(), str(item)))
    return files, warnings


def _mo2_uninstalled_archives_plan(root: Path) -> dict[str, Any]:
    """Plan removal of MO2 mod archives that no installed mod's meta.ini references."""
    root = resolve_mo2_instance(root)
    configured_paths = mo2_instance_paths(root)
    mods_root = Path(configured_paths["mods"])
    if not mods_root.is_dir() or _is_reparse(mods_root):
        raise ValueError(f"MO2 mods directory is missing or unsafe: {mods_root}")
    download_root = _mo2_download_dir(root)
    if download_root is None:
        raise ValueError("Could not locate the MO2 downloads directory from ModOrganizer.ini or the instance folder.")

    referenced: dict[str, set[str]] = {}
    for child in sorted(mods_root.iterdir(), key=lambda item: item.name.casefold()):
        if not child.is_dir() or _is_reparse(child) or child.name.casefold() == "overwrite" or child.name.casefold().endswith("_separator"):
            continue
        archive = _mo2_mod_metadata(child).get("archive", "")
        if archive:
            filename = Path(archive.replace("\\", "/")).name.casefold()
            if filename:
                referenced.setdefault(filename, set()).add(child.name)

    archive_files, scan_warnings = _iter_mod_archive_files(download_root)
    keep: list[dict[str, Any]] = []
    delete: list[dict[str, Any]] = []
    paths_to_trash: list[str] = []
    for archive_path in archive_files:
        relative = str(archive_path.relative_to(download_root.resolve())).replace("\\", "/")
        filename_key = archive_path.name.casefold()
        installed_mods = sorted(referenced.get(filename_key, set()), key=str.casefold)
        item = {
            "key": relative, "name": archive_path.name, "version": "", "archive": archive_path.name,
            "profiles": installed_mods, "installed": bool(installed_mods),
            "status": ("archive referenced by installed mod: " + ", ".join(installed_mods))
                      if installed_mods else "archive is not referenced by any installed MO2 mod",
            "path": str(archive_path),
        }
        if installed_mods:
            keep.append(item)
        else:
            delete.append(item)
            paths_to_trash.append(str(archive_path))

    ini_path = configured_paths.get("ini") or (root / "ModOrganizer.ini")
    ini = _read_ini(Path(ini_path))
    game_value = next((str(ini[section].get(key, "") or "").strip()
                       for section in ini.sections() for key in ("gamename", "game", "selectedgame")
                       if str(ini[section].get(key, "") or "").strip()), "")
    identity = identity_from_mo2(game_value) if game_value else None
    if not game_value:
        raise ValueError("Could not identify the game configured in this MO2 instance's ModOrganizer.ini.")
    return {
        "manager": "MO2", "root": str(root), "game_id": identity.vortex_id,
        "game_name": identity.display_name or game_value, "mode": "uninstalled_archives",
        "profiles": [], "keep": keep, "delete": delete,
        "paths_to_trash": sorted(set(paths_to_trash), key=str.casefold),
        "profile_files": [], "vortex_delete_prefixes": [], "vortex_patch": {},
        "download_root": str(download_root), "warnings": scan_warnings,
    }


def _vortex_uninstalled_archives_plan(root: Path, game_id: str, *, forget_game: bool = False) -> dict[str, Any]:
    """Plan removal of Vortex archives that have no installed mod/staging reference."""
    from .vortex_files import resolve_vortex_user_data_folder
    from .vortex_leveldb import load_vortex_cleanup_state
    from .vortex_direct import _resolve_staging_folder

    root = resolve_vortex_user_data_folder(root)
    if forget_game and (not game_id or game_id in {".", ".."} or any(char in game_id for char in ("/", "\\", "\0"))):
        raise ValueError(f"Unsafe Vortex game ID for game removal: {game_id!r}")
    forget_candidate_root = root / str(game_id) if forget_game else None
    state = load_vortex_cleanup_state(root, logging.getLogger("mvtb.cleanup"))
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    mods_root = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
    downloads_root_state = persistent.get("downloads") if isinstance(persistent.get("downloads"), dict) else {}
    downloads = downloads_root_state.get("files") if isinstance(downloads_root_state.get("files"), dict) else {}
    download_root = _vortex_download_root(state, root, game_id)
    if download_root is None or not download_root.is_dir() or _is_reparse(download_root):
        raise ValueError("Could not safely locate the Vortex downloads directory. No archive cleanup plan was created.")

    references_by_archive: dict[str, list[tuple[str, str]]] = {}
    installed_archive_ids: set[str] = set()
    uncertain_archive_ids: set[str] = set()
    warnings: list[str] = []
    try:
        selected_staging = _resolve_staging_folder(state, root, game_id)
    except Exception as exc:
        raise ValueError(f"Could not resolve Vortex staging folder for {game_id}: {exc}") from exc
    # Fail closed: if the selected game's staging root is missing or unsafe,
    # every mod would look uninstalled and its archive could be deleted by mistake.
    selected_staging_missing = False
    if os.path.lexists(selected_staging) and _is_reparse(selected_staging):
        raise ValueError(
            "The selected Vortex staging folder is a symbolic link or reparse point; "
            "no archive cleanup plan was created."
        )
    if not selected_staging.is_dir():
        # If the user explicitly chose to forget the game and its configured
        # staging root is inside the game-specific data folder that is being
        # removed, an absent staging folder proves there are no installed
        # payload folders there. External/custom staging roots remain fail-closed.
        if forget_candidate_root is not None and _path_is_same_or_inside(selected_staging, forget_candidate_root):
            selected_staging_missing = True
            warnings.append(
                f"The selected game's staging folder is already missing; no installed staging payloads can remain under {selected_staging}."
            )
        else:
            raise ValueError(
                "The selected Vortex staging folder is missing or unsafe; installed mods "
                "cannot be identified reliably. No archive cleanup plan was created."
            )

    for other_game, other_records in mods_root.items():
        if not isinstance(other_records, dict):
            continue
        canonical_game = str(other_game)
        if canonical_game.casefold() == str(game_id).casefold():
            staging = selected_staging
        else:
            try:
                staging = _resolve_staging_folder(state, root, canonical_game)
            except Exception as exc:
                warnings.append(f"Could not resolve staging folder for {canonical_game}; its archives are protected: {exc}")
                for record in other_records.values():
                    if isinstance(record, dict) and record.get("archiveId"):
                        uncertain_archive_ids.add(str(record.get("archiveId")))
                continue
        for mod_key, record in other_records.items():
            if not isinstance(record, dict) or not record.get("archiveId"):
                continue
            archive_id = str(record.get("archiveId"))
            references_by_archive.setdefault(archive_id, []).append((canonical_game, str(mod_key)))
            folder = staging / str(mod_key)
            if folder.exists() and _is_reparse(folder):
                uncertain_archive_ids.add(archive_id)
                warnings.append(f"Protected archive {archive_id}: staging folder is a reparse point: {folder}")
                continue
            if folder.is_dir() and _inside(folder, staging):
                installed_archive_ids.add(archive_id)

    delete: list[dict[str, Any]] = []
    keep: list[dict[str, Any]] = []
    paths_to_trash: list[str] = []
    delete_prefixes: list[str] = []
    deleted_download_ids: list[str] = []
    vortex_archive_cleanup: dict[str, dict[str, str]] = {}
    game_id_folded = str(game_id).casefold()

    def _physical_archive_path(download: dict[str, Any], filename: str) -> Path | None:
        raw_path = str(download.get("localPath") or "").strip() or filename.strip()
        if not raw_path:
            return None
        candidate = Path(os.path.expandvars(raw_path)).expanduser()
        if not candidate.is_absolute():
            candidate = download_root / candidate
        return candidate.resolve(strict=False)

    # Protect a physical file if any download record points to it and that
    # record is installed, belongs to another game, or cannot be classified.
    # This prevents duplicate archive IDs from causing an installed archive
    # to be moved just because a second, uninstalled record references it.
    protected_physical_paths: set[str] = set()
    for archive_id, download in downloads.items():
        if not isinstance(download, dict):
            continue
        info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
        meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
        filename = str(meta.get("fileName") or download.get("fileName") or Path(str(download.get("localPath") or "")).name)
        candidate = _physical_archive_path(download, filename)
        if candidate is None or not candidate.exists() or not _safe_regular_file(candidate) or not _inside(candidate, download_root):
            continue
        raw_game_values = download.get("game")
        if isinstance(raw_game_values, list):
            game_values = raw_game_values
        elif isinstance(raw_game_values, str) and raw_game_values.strip():
            game_values = [raw_game_values]
        else:
            game_values = [download.get("gameId")] if download.get("gameId") else []
        game_values_folded = {str(value).casefold() for value in game_values if str(value).strip()}
        refs = references_by_archive.get(str(archive_id), [])
        other_game_refs = any(other_game.casefold() != game_id_folded for other_game, _key in refs)
        protected = (
            str(archive_id) in installed_archive_ids
            or str(archive_id) in uncertain_archive_ids
            or other_game_refs
            or (game_values_folded and game_id_folded not in game_values_folded)
            or (game_id_folded in game_values_folded and len(game_values_folded) > 1)
            or (game_id_folded not in game_values_folded and not refs)
        )
        if protected:
            protected_physical_paths.add(os.path.normcase(str(candidate)))

    for archive_id, download in sorted(downloads.items(), key=lambda item: str(item[0]).casefold()):
        if not isinstance(download, dict):
            continue
        info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
        meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
        filename = str(meta.get("fileName") or download.get("fileName") or Path(str(download.get("localPath") or "")).name)
        version = str(meta.get("fileVersion") or meta.get("version") or "")
        raw_game_values = download.get("game")
        if isinstance(raw_game_values, list):
            game_values = raw_game_values
        elif isinstance(raw_game_values, str) and raw_game_values.strip():
            game_values = [raw_game_values]
        else:
            game_values = [download.get("gameId")] if download.get("gameId") else []
        game_values_folded = {str(value).casefold() for value in game_values if str(value).strip()}
        refs = references_by_archive.get(str(archive_id), [])
        other_game_refs = [(other_game, key) for other_game, key in refs if other_game.casefold() != game_id_folded]
        if (str(archive_id) in installed_archive_ids or str(archive_id) in uncertain_archive_ids
                or other_game_refs
                or (game_values_folded and game_id_folded not in game_values_folded)
                or (game_id_folded in game_values_folded and len(game_values_folded) > 1)):
            reason = (
                "archive is used by an installed mod" if str(archive_id) in installed_archive_ids else
                "archive identity is uncertain because staging data could not be checked" if str(archive_id) in uncertain_archive_ids else
                "archive is referenced by another game" if other_game_refs else
                "download record is shared by multiple games" if len(game_values_folded) > 1 else
                "download record belongs to another game"
            )
            keep.append({"key": str(archive_id), "name": filename or str(archive_id), "version": version,
                         "archive": filename, "profiles": [], "installed": True, "status": reason, "path": ""})
            continue
        # Only clean records which are actually known to belong to the selected
        # game. Unlabelled, unreferenced downloads are not safe to classify.
        if game_id_folded not in game_values_folded and not refs:
            keep.append({"key": str(archive_id), "name": filename or str(archive_id), "version": version,
                         "archive": filename, "profiles": [], "installed": False,
                         "status": "unassigned download record; kept because its game cannot be proven", "path": ""})
            continue
        candidate = _physical_archive_path(download, filename)
        if candidate and candidate.exists() and (not _safe_regular_file(candidate) or not _inside(candidate, download_root)):
            keep.append({"key": str(archive_id), "name": filename or candidate.name, "version": version,
                         "archive": filename, "profiles": [], "installed": False,
                         "status": "kept because the archive path is outside the safe Vortex download directory", "path": str(candidate)})
            warnings.append(f"Kept Vortex download outside the configured download folder: {candidate}")
            continue
        if candidate and os.path.normcase(str(candidate)) in protected_physical_paths:
            keep.append({"key": str(archive_id), "name": filename or candidate.name, "version": version,
                         "archive": filename, "profiles": [], "installed": False,
                         "status": "kept because the same physical archive is referenced by a protected download record", "path": str(candidate)})
            continue
        item = {"key": str(archive_id), "name": filename or str(archive_id), "version": version,
                "archive": filename, "profiles": [], "installed": False,
                "status": "archive belongs to a mod that is not installed", "path": str(candidate) if candidate and candidate.is_file() else ""}
        delete.append(item)
        archive_prefix = f"persistent###downloads###files###{archive_id}"
        delete_prefixes.append(archive_prefix)
        deleted_download_ids.append(str(archive_id))
        archive_path = str(candidate) if candidate and candidate.is_file() else ""
        vortex_archive_cleanup[str(archive_id)] = {
            "prefix": archive_prefix,
            "path": archive_path,
        }
        if archive_path:
            paths_to_trash.append(archive_path)

    forget_game_path = ""
    forget_game_prefixes: list[str] = []
    forget_game_patch: dict[str, Any] = {}
    forget_game_profile_ids: list[str] = []
    forget_game_data_root = ""
    if forget_game:
        if not game_id or game_id in {".", ".."} or any(char in game_id for char in ("/", "\\", "\0")):
            raise ValueError(f"Unsafe Vortex game ID for game removal: {game_id!r}")
        game_data_root = root / game_id
        forget_game_data_root = str(game_data_root.resolve(strict=False))
        # Only the immediate game-id folder directly below this instance's
        # user-data root is eligible. Never follow a junction/symlink.
        if game_data_root.parent.resolve(strict=True) != root.resolve(strict=True):
            raise ValueError(f"Vortex game data folder is outside the selected instance: {game_data_root}")
        if os.path.lexists(game_data_root):
            if _is_reparse(game_data_root):
                raise ValueError(f"Refusing to remove a Vortex game data folder that is a reparse point: {game_data_root}")
            if not game_data_root.is_dir():
                raise ValueError(f"The Vortex game data path is not a directory: {game_data_root}")
        # Global downloads and the actual game installation are never removed
        # as a side effect of forgetting a game. If either lives inside this
        # folder, fail closed instead of deleting shared/user data.
        game_location = _vortex_game_location(state, game_id)
        for label, protected in (("downloads", download_root), ("game installation", game_location)):
            if protected is not None and _path_is_same_or_inside(protected.resolve(strict=False), game_data_root.resolve(strict=False)):
                raise ValueError(
                    f"Cannot forget {game_id}: the configured {label} folder is inside its Vortex data folder ({game_data_root}). "
                    "Move that protected location first; nothing was deleted."
                )
        forget_game_prefixes, forget_game_patch, forget_game_profile_ids = _vortex_forget_game_database_ops(state, game_id)
        if game_data_root.exists():
            forget_game_path = str(game_data_root.resolve(strict=True))
            paths_to_trash.append(forget_game_path)
        if not _inside(selected_staging, game_data_root):
            warnings.append(
                f"The configured mod staging folder is outside {game_data_root}; it will be preserved. "
                "Only the selected game's Vortex user-data folder and database references are removed."
            )

    try:
        game_name = identity_from_vortex(game_id).display_name or game_id
    except Exception:
        game_name = game_id
    return {
        "manager": "Vortex", "root": str(root), "game_id": str(game_id),
        "game_name": game_name, "mode": "uninstalled_archives", "profiles": [],
        "keep": keep, "delete": delete,
        "paths_to_trash": sorted(set(paths_to_trash), key=str.casefold),
        "profile_files": [], "vortex_delete_prefixes": sorted(set(delete_prefixes)),
        "vortex_patch": {}, "staging_root": str(selected_staging),
        "download_root": str(download_root),
        "vortex_deleted_download_ids": sorted(set(deleted_download_ids)),
        "vortex_archive_cleanup": vortex_archive_cleanup,
        "vortex_forget_game": bool(forget_game),
        "vortex_forget_game_staging_missing": bool(selected_staging_missing),
        "vortex_forget_game_path": forget_game_path,
        "vortex_forget_game_delete_prefixes": forget_game_prefixes,
        "vortex_forget_game_patch": forget_game_patch,
        "vortex_forget_game_profile_ids": forget_game_profile_ids,
        "vortex_game_data_roots": [forget_game_data_root] if forget_game_data_root else [],
        "warnings": warnings,
    }




def _scan_vortex_game_category_inventory(game_data_root: Path) -> dict[str, Any]:
    """Count and fingerprint a complete Vortex data tree without following reparse points.

    The inventory is used for preview, no-follow permanent deletion progress,
    and stale-preview detection. The root is never followed if it is a reparse point.
    """
    digest = hashlib.sha256()
    files = 0
    folders = 0
    entries = 0
    total_bytes = 0
    directories_scanned = 0
    if not game_data_root.exists():
        return {
            "files": 0, "folders": 0, "entries": 0, "bytes": 0,
            "directories_scanned": 0, "fingerprint": digest.hexdigest(),
        }
    if _is_reparse(game_data_root):
        raise ValueError(f"Refusing to scan a game-category directory that is a reparse point: {game_data_root}")

    root_resolved = game_data_root.resolve(strict=True)
    stack: list[tuple[Path, str]] = [(root_resolved, "")]
    while stack:
        current, relative_parent = stack.pop()
        try:
            with os.scandir(current) as iterator:
                directories_scanned += 1
                records = sorted(iterator, key=lambda item: (item.name.casefold(), item.name))
        except OSError as exc:
            raise OSError(f"Could not scan game-category folder: {current}: {exc}") from exc
        for entry in records:
            relative = f"{relative_parent}/{entry.name}".lstrip("/")
            child = Path(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise OSError(f"Could not inspect game-category entry: {child}: {exc}") from exc
            is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            )
            if is_reparse:
                raise ValueError(
                    f"Game-category directory contains a symbolic link or junction: {child}. "
                    "Resolve it manually before creating a deletion preview."
                )
            entries += 1
            if stat.S_ISDIR(info.st_mode):
                folders += 1
                kind = "dir"
                stack.append((child, relative))
            elif stat.S_ISREG(info.st_mode):
                files += 1
                total_bytes += int(info.st_size)
                kind = "file"
            else:
                raise ValueError(
                    f"Unsupported special file in game-category directory; refusing cleanup: {child}"
                )
            # For directories, last-write time is not a reliable content
            # identity: Windows/MO2 and background filesystem services may
            # update directory timestamps without changing their entries.
            # The sorted relative-entry stream already detects additions and
            # removals. Keep file mtimes (alongside size/mode) so an actual
            # file replacement or rewrite still invalidates the preview.
            if kind == "file":
                size_component = info.st_size
                mtime_component = info.st_mtime_ns
            else:
                # Directory st_size is filesystem-specific (and can reflect
                # index allocation rather than the visible entry set).
                size_component = "directory-size-ignored"
                mtime_component = "directory-mtime-ignored"
            digest.update(
                f"{relative}\0{kind}\0{size_component}\0{mtime_component}\0{info.st_mode}\0".encode(
                    "utf-8", errors="replace"
                )
            )

    return {
        "files": files, "folders": folders, "entries": entries, "bytes": total_bytes,
        "directories_scanned": directories_scanned, "fingerprint": digest.hexdigest(),
    }


def _vortex_manifest_path(game_location: Path) -> Path | None:
    """Return the known Vortex deployment-manifest location for a game."""
    candidates = (
        game_location / "Data" / "vortex.deployment.json",
        game_location / "vortex.deployment.json",
    )
    return next((candidate for candidate in candidates if os.path.lexists(candidate)), None)


def _vortex_path_reparse_component(path: Path, root: Path, *, allow_final_file_symlink: bool = False) -> Path | None:
    """Find a reparse point below *root* without following it.

    The root itself must be a real directory. A final file symlink is allowed
    only for a deployment destination: Vortex can use symlink deployment, and
    unlinking the link (after verifying its target) does not touch the source.
    Directory junctions and all source-side reparse points are rejected.
    """
    absolute_root = Path(os.path.abspath(root))
    absolute_path = Path(os.path.abspath(path))
    try:
        relative = absolute_path.relative_to(absolute_root)
    except ValueError as exc:
        raise ValueError(f"Vortex manifest path escapes its approved root: {path}") from exc
    try:
        root_info = absolute_root.lstat()
    except OSError as exc:
        raise OSError(f"Could not inspect Vortex manifest root {absolute_root}: {exc}") from exc
    if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode) or bool(
        getattr(root_info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    ):
        raise ValueError(f"Vortex manifest root is not a normal directory: {absolute_root}")

    current = absolute_root
    parts = relative.parts
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        except NotADirectoryError:
            break
        except OSError as exc:
            raise OSError(f"Could not inspect Vortex manifest path component {current}: {exc}") from exc
        is_reparse = stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
        if is_reparse:
            is_final = index == len(parts) - 1
            if allow_final_file_symlink and is_final and stat.S_ISLNK(info.st_mode):
                return current
            return current
    return None


def _index_vortex_manifest_tree(
    root: Path,
    wanted_files: set[tuple[str, ...]],
    wanted_directories: set[tuple[str, ...]],
    *,
    label: str,
) -> dict[str, Any]:
    """Index only manifest-referenced paths with one no-follow directory walk.

    This is deliberately close to Vortex' hardlink purger strategy: enumerate
    the relevant staging/deployment trees once, then compare filesystem file
    identities. It avoids doing an independent lstat of every ancestor for
    every manifest row (which becomes millions of syscalls for large games).
    """
    root = Path(os.path.abspath(root))
    try:
        root_info = root.lstat()
    except OSError as exc:
        raise OSError(f"Could not inspect Vortex {label} root {root}: {exc}") from exc
    root_reparse = stat.S_ISLNK(root_info.st_mode) or bool(
        getattr(root_info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )
    if not stat.S_ISDIR(root_info.st_mode) or root_reparse:
        raise ValueError(f"Vortex {label} root is not a normal directory: {root}")

    def key(parts: tuple[str, ...]) -> str:
        return os.path.normcase(os.path.join(*parts)) if parts else ""

    wanted_file_keys = {key(parts) for parts in wanted_files}
    wanted_dir_keys = {key(parts) for parts in wanted_directories}
    indexed: dict[str, os.stat_result] = {}
    blocked_dirs: dict[str, str] = {}
    directories_scanned = 0
    entries_seen = 0
    stack: list[tuple[Path, tuple[str, ...]]] = [(root, ())]

    while stack:
        current, parent_parts = stack.pop()
        directories_scanned += 1
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    entries_seen += 1
                    parts = parent_parts + (entry.name,)
                    relative_key = key(parts)
                    is_wanted_file = relative_key in wanted_file_keys
                    is_wanted_dir = relative_key in wanted_dir_keys
                    if not is_wanted_file and not is_wanted_dir:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        raise OSError(
                            f"Could not inspect Vortex {label} path {entry.path}: {exc}"
                        ) from exc
                    is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                        getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    )
                    if is_wanted_file:
                        if not info.st_ino:
                            # Windows directory listings contain no file ID. Without it
                            # every pair needs a slower samefile() call, and a changed
                            # timestamp alone would invalidate a reviewed preview.
                            try:
                                info = os.lstat(entry.path)
                            except OSError as exc:
                                raise OSError(
                                    f"Could not inspect Vortex {label} path {entry.path}: {exc}"
                                ) from exc
                        indexed[relative_key] = info
                    if is_wanted_dir:
                        if is_reparse or not stat.S_ISDIR(info.st_mode):
                            blocked_dirs[relative_key] = entry.path
                        else:
                            stack.append((Path(entry.path), parts))
        except OSError as exc:
            raise OSError(f"Could not enumerate Vortex {label} directory {current}: {exc}") from exc

    return {
        "files": indexed,
        "blocked_dirs": blocked_dirs,
        "directories_scanned": directories_scanned,
        "entries_seen": entries_seen,
        "indexed_paths": len(indexed),
        "blocked_directories": len(blocked_dirs),
    }


def _vortex_same_file_identity(source_info: os.stat_result, target_info: os.stat_result) -> bool:
    """Compare file IDs from already gathered stat results; avoid extra I/O."""
    source_ino = int(getattr(source_info, "st_ino", 0) or 0)
    target_ino = int(getattr(target_info, "st_ino", 0) or 0)
    if source_ino and target_ino:
        return int(source_info.st_dev) == int(target_info.st_dev) and source_ino == target_ino
    return False


def _vortex_deployment_stat_identity(info: os.stat_result | None) -> str:
    """Return the stable identity portion of a stat result for purge fingerprints.

    File size, modification time and permission bits are mutable metadata, not
    proof that a deployed path stopped referring to its staged source. Vortex
    may touch deployment-link metadata while leaving the underlying file ID
    unchanged. Including those mutable values made a reviewed cleanup preview
    fail after a harmless target-side metadata update, even though the action
    (unlink this exact Vortex-owned file/link) was still valid.

    On platforms/filesystems that expose a file ID, use its volume/device and
    inode plus birth time when available. Retain the former strict stat tuple
    only as a fallback for filesystems that do not expose file IDs.
    """
    if info is None:
        return "missing"

    device = int(getattr(info, "st_dev", 0) or 0)
    inode = int(getattr(info, "st_ino", 0) or 0)
    if inode:
        birthtime_ns = getattr(info, "st_birthtime_ns", None)
        if birthtime_ns is None:
            birthtime = getattr(info, "st_birthtime", None)
            if birthtime is not None:
                try:
                    birthtime_ns = int(round(float(birthtime) * 1_000_000_000))
                except (TypeError, ValueError, OverflowError):
                    birthtime_ns = None
        birth_component = str(int(birthtime_ns)) if birthtime_ns is not None else "unavailable"
        return f"file-id:{device}:{inode}:birth:{birth_component}"

    return "stat-fallback:" + ":".join(str(value) for value in (
        device,
        inode,
        int(getattr(info, "st_size", 0) or 0),
        int(getattr(info, "st_mtime_ns", 0) or 0),
        int(getattr(info, "st_mode", 0) or 0),
    ))


def _build_vortex_deployment_purge_plan(
    game_location: Path,
    staging_root: Path,
    *,
    include_targets: bool = False,
) -> dict[str, Any]:
    """Inspect Vortex' manifest and identify only links still owned by staging.

    The manifest limits which paths may be considered. Each relevant staging
    and deployed directory tree is indexed once with no-follow scandir calls;
    file IDs (st_dev/st_ino) are then compared in memory. A final symlink is
    permitted only on the deployed side and is unlinked only when its resolved
    target has the same file identity as the staged source. Replaced and
    external files remain untouched.
    """
    from pathlib import PurePosixPath, PureWindowsPath

    total_started = time.perf_counter()
    phase_timings: list[dict[str, Any]] = []
    game_root = Path(game_location).expanduser().resolve(strict=True)
    raw_staging = Path(staging_root).expanduser()
    try:
        raw_staging_info = raw_staging.lstat()
    except OSError as exc:
        raise OSError(f"Could not inspect the Vortex staging root {raw_staging}: {exc}") from exc
    if stat.S_ISLNK(raw_staging_info.st_mode) or bool(
        getattr(raw_staging_info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    ):
        raise ValueError(f"Vortex staging root is a reparse point; deployment purge was refused: {raw_staging}")
    staging = raw_staging.resolve(strict=True)
    if not game_root.is_dir() or not staging.is_dir():
        raise ValueError("The Vortex game installation and mod staging folder must both be existing directories.")
    if _is_reparse(staging) or _is_reparse(game_root):
        raise ValueError("The Vortex game installation or staging root is a reparse point; deployment purge was refused.")

    data_candidate = game_root / "Data"
    if os.path.lexists(data_candidate) and _is_reparse(data_candidate):
        raise ValueError(f"The Vortex deployment target is a reparse point; purge was refused: {data_candidate}")

    manifest_path = _vortex_manifest_path(game_root)
    if manifest_path is None:
        return {
            "status": "not_found", "manifest_path": "", "manifest_sha256": "",
            "file_count": 0, "unlink_count": 0, "external_count": 0, "missing_count": 0,
            "fingerprint": hashlib.sha256(b"vortex-manifest-not-found").hexdigest(),
            "unlink_targets": [] if include_targets else None,
            "phase_timings": phase_timings,
        }
    if _is_reparse(manifest_path) or not manifest_path.is_file():
        raise ValueError(f"Vortex deployment manifest is not a safe regular file: {manifest_path}")

    read_started = time.perf_counter()
    manifest_bytes = manifest_path.read_bytes()
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    try:
        raw = json.loads(manifest_bytes.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Vortex deployment manifest cannot be parsed; no files were changed: {manifest_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Vortex deployment manifest root is not an object: {manifest_path}")
    files = raw.get("files", [])
    if isinstance(files, dict):
        entries = list(files.values())
    elif isinstance(files, list):
        entries = files
    else:
        raise ValueError(f"Vortex deployment manifest 'files' field is invalid: {manifest_path}")
    phase_timings.append({
        "phase": "deployment_manifest_read_parse",
        "elapsed_seconds": round(time.perf_counter() - read_started, 3),
        "counts": {"manifest_bytes": len(manifest_bytes), "manifest_files": len(entries)},
    })

    deployment_root = manifest_path.parent.resolve(strict=True)
    if deployment_root not in (game_root, (game_root / "Data").resolve(strict=False)):
        raise ValueError(f"Vortex deployment manifest is outside the recognized game target: {manifest_path}")

    def safe_relative(raw_value: Any, label: str) -> tuple[str, ...]:
        if not isinstance(raw_value, str) or not raw_value.strip():
            raise ValueError(f"Vortex deployment manifest has an empty or invalid {label} path.")
        text = raw_value.strip().replace("\\", "/")
        posix = PurePosixPath(text)
        windows = PureWindowsPath(text)
        if posix.is_absolute() or windows.is_absolute() or windows.drive or ".." in posix.parts or not posix.parts:
            raise ValueError(f"Vortex deployment manifest contains an unsafe {label} path: {raw_value!r}")
        return tuple(part for part in posix.parts if part not in ("", "."))

    # Parse and deduplicate the manifest before touching the filesystem. The
    # same deployed target must never be allowed to name two different sources.
    parse_started = time.perf_counter()
    target_records: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    wanted_source_files: set[tuple[str, ...]] = set()
    wanted_source_dirs: set[tuple[str, ...]] = set()
    wanted_target_files: set[tuple[str, ...]] = set()
    wanted_target_dirs: set[tuple[str, ...]] = set()

    def add_parent_parts(path_parts: tuple[str, ...], target: set[tuple[str, ...]]) -> None:
        for length in range(1, len(path_parts)):
            target.add(path_parts[:length])

    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"Vortex deployment manifest contains a non-object file entry at index {index}.")
        source_parts = safe_relative(entry.get("source"), "source")
        relative_parts = safe_relative(entry.get("relPath"), "deployed file")
        source_full_parts = source_parts + relative_parts
        target_key = os.path.normcase(os.path.join(*relative_parts))
        existing = target_records.get(target_key)
        if existing is not None:
            if os.path.normcase(os.path.join(*existing[0])) != os.path.normcase(os.path.join(*source_full_parts)):
                raise ValueError(
                    f"Vortex deployment manifest maps one target to multiple staged sources: "
                    f"{deployment_root.joinpath(*relative_parts)}"
                )
            continue
        target_records[target_key] = (source_full_parts, relative_parts)
        wanted_source_files.add(source_full_parts)
        wanted_target_files.add(relative_parts)
        add_parent_parts(source_full_parts, wanted_source_dirs)
        add_parent_parts(relative_parts, wanted_target_dirs)
    phase_timings.append({
        "phase": "deployment_manifest_path_index",
        "elapsed_seconds": round(time.perf_counter() - parse_started, 3),
        "counts": {
            "manifest_entries": len(entries), "unique_targets": len(target_records),
            "source_directories": len(wanted_source_dirs), "target_directories": len(wanted_target_dirs),
        },
    })

    digest = hashlib.sha256()
    digest.update(manifest_hash.encode("ascii"))
    file_count = len(entries)

    source_index_started = time.perf_counter()
    source_index = _index_vortex_manifest_tree(
        staging, wanted_source_files, wanted_source_dirs, label="staging",
    )
    phase_timings.append({
        "phase": "deployment_staging_index",
        "elapsed_seconds": round(time.perf_counter() - source_index_started, 3),
        "counts": {
            "directories_scanned": source_index["directories_scanned"],
            "entries_seen": source_index["entries_seen"],
            "manifest_files": len(wanted_source_files),
            "indexed_files": source_index["indexed_paths"],
            "blocked_directories": source_index["blocked_directories"],
        },
    })

    target_index_started = time.perf_counter()
    target_index = _index_vortex_manifest_tree(
        deployment_root, wanted_target_files, wanted_target_dirs, label="deployment target",
    )
    phase_timings.append({
        "phase": "deployment_target_index",
        "elapsed_seconds": round(time.perf_counter() - target_index_started, 3),
        "counts": {
            "directories_scanned": target_index["directories_scanned"],
            "entries_seen": target_index["entries_seen"],
            "manifest_files": len(wanted_target_files),
            "indexed_files": target_index["indexed_paths"],
            "blocked_directories": target_index["blocked_directories"],
        },
    })

    def key_for(parts: tuple[str, ...]) -> str:
        return os.path.normcase(os.path.join(*parts)) if parts else ""

    def ensure_no_blocked_parent(
        parts: tuple[str, ...], index: dict[str, Any], label: str,
    ) -> None:
        blocked = index["blocked_dirs"]
        for length in range(1, len(parts)):
            path_key = key_for(parts[:length])
            blocked_path = blocked.get(path_key)
            if blocked_path is not None:
                raise ValueError(
                    f"Vortex {label} manifest path contains a symlink, junction, or non-directory parent: {blocked_path}"
                )

    def reparse(info: os.stat_result) -> bool:
        return stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )

    classify_started = time.perf_counter()
    target_actions: dict[str, tuple[Path, Path, str]] = {}
    unlink_count = external_count = missing_count = 0
    for source_full_parts, relative_parts in target_records.values():
        source_key = key_for(source_full_parts)
        target_key = key_for(relative_parts)
        ensure_no_blocked_parent(source_full_parts, source_index, "staging")
        ensure_no_blocked_parent(relative_parts, target_index, "deployment target")
        source_info = source_index["files"].get(source_key)
        deployed_info = target_index["files"].get(target_key)
        source_file = staging.joinpath(*source_full_parts)
        deployed_file = deployment_root.joinpath(*relative_parts)

        if source_info is not None and (reparse(source_info) or not stat.S_ISREG(source_info.st_mode)):
            raise ValueError(f"Vortex staged source is not a normal file: {source_file}")

        action = "missing"
        deployed_identity_info = deployed_info
        if deployed_info is not None:
            if reparse(deployed_info):
                # Only a final file symlink is accepted as a deployment target.
                if not stat.S_ISLNK(deployed_info.st_mode):
                    raise ValueError(f"Vortex deployed target is an unsupported reparse point: {deployed_file}")
                try:
                    deployed_identity_info = os.stat(deployed_file, follow_symlinks=True)
                except OSError:
                    deployed_identity_info = None
            elif not stat.S_ISREG(deployed_info.st_mode):
                raise ValueError(f"Vortex deployed target is not a regular file: {deployed_file}")

            if source_info is None:
                action = "external_preserved_source_missing"
            elif deployed_identity_info is not None and stat.S_ISREG(deployed_identity_info.st_mode):
                same_file = _vortex_same_file_identity(source_info, deployed_identity_info)
                if not same_file and (not int(getattr(source_info, "st_ino", 0) or 0)
                                      or not int(getattr(deployed_identity_info, "st_ino", 0) or 0)):
                    try:
                        same_file = os.path.samefile(deployed_file, source_file)
                    except OSError:
                        same_file = False
                action = "unlink" if same_file else "external_preserved"
            else:
                action = "external_preserved"

        target_actions[target_key] = (deployed_file, source_file, action)
        digest.update(f"{action}\0{source_file}\0{deployed_file}\0".encode("utf-8", errors="replace"))
        # Fingerprint the actual file/link identities, not mutable target-side
        # metadata such as size, mtime or permission bits. Ownership is still
        # recomputed from source/target file IDs above and again immediately
        # before each unlink below. This avoids rejecting an otherwise unchanged
        # Vortex deployment when only a deployed link's own metadata is touched.
        for info in (
            source_info,
            deployed_info,
            deployed_identity_info if deployed_info is not None and reparse(deployed_info) else None,
        ):
            digest.update(_vortex_deployment_stat_identity(info).encode("utf-8", errors="replace"))
            digest.update(b"\0")
        if action == "unlink":
            unlink_count += 1
        elif action.startswith("external_preserved"):
            external_count += 1
        else:
            missing_count += 1

    phase_timings.append({
        "phase": "deployment_identity_match",
        "elapsed_seconds": round(time.perf_counter() - classify_started, 3),
        "counts": {
            "manifest_entries": file_count, "unique_targets": len(target_actions),
            "unlink": unlink_count, "external_preserved": external_count, "missing": missing_count,
        },
    })
    phase_timings.append({
        "phase": "deployment_purge_plan_total",
        "elapsed_seconds": round(time.perf_counter() - total_started, 3),
        "counts": {"manifest_files": file_count, "unique_targets": len(target_actions)},
    })

    targets = [
        {"deployed": str(deployed), "source": str(source)}
        for deployed, source, action in target_actions.values() if action == "unlink"
    ]
    return {
        "status": "ready", "manifest_path": str(manifest_path), "manifest_sha256": manifest_hash,
        "file_count": file_count, "unique_targets": len(target_actions),
        "unlink_count": unlink_count, "external_count": external_count,
        "missing_count": missing_count, "malformed_count": 0,
        "fingerprint": digest.hexdigest(), "unlink_targets": targets if include_targets else None,
        "phase_timings": phase_timings,
    }


def _vortex_game_category_plan(root: Path, game_id: str) -> dict[str, Any]:
    """Plan Vortex Stop-Managing-style removal for one selected game.

    With a valid staging folder and deployment manifest, unlink only deployed
    files that are still the same filesystem object as their staged source.
    If staging is missing or the manifest is unavailable, use the "Stop
    Managing Anyway" recovery: remove the selected Vortex user-data category
    and manager records, but preserve all files in the actual game folder
    because their ownership can no longer be proved. In both paths, remove only the
    selected game's Vortex data and manager references, preserve its discovery
    entry (so Vortex lists it as Unmanaged), and leave downloads and their
    complete records untouched.
    """
    from .vortex_files import resolve_vortex_user_data_folder
    from .vortex_leveldb import load_vortex_cleanup_state

    root = resolve_vortex_user_data_folder(root)
    game_id = str(game_id or "").strip()
    if not game_id or game_id in {".", ".."} or any(char in game_id for char in ("/", "\\", "\0")):
        raise ValueError(f"Unsafe Vortex game ID for game category removal: {game_id!r}")

    state = load_vortex_cleanup_state(root, logging.getLogger("mvtb.cleanup"))
    game_data_root = root / game_id
    resolved_root = root.resolve(strict=True)
    if game_data_root.parent.resolve(strict=True) != resolved_root:
        raise ValueError(f"Vortex game data folder is outside the selected instance: {game_data_root}")
    if os.path.lexists(game_data_root):
        if _is_reparse(game_data_root):
            raise ValueError(f"Refusing to remove a Vortex game data folder that is a reparse point: {game_data_root}")
        if not game_data_root.is_dir():
            raise ValueError(f"The Vortex game data path is not a directory: {game_data_root}")

    download_root = _vortex_download_root(state, root, game_id)
    game_location = _vortex_game_location(state, game_id)
    persistent_state = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    mods_state = persistent_state.get("mods") if isinstance(persistent_state.get("mods"), dict) else {}
    game_mods = next((value for key, value in mods_state.items()
                      if str(key).casefold() == game_id.casefold() and isinstance(value, dict)), {})
    registered_mods = len(game_mods)
    # The configured Downloads root is protected as a whole. Also inspect every
    # recorded archive path because a stale/misconfigured record could point
    # into the game category even when the global Downloads root is elsewhere.
    downloads_state = persistent_state.get("downloads") if isinstance(persistent_state.get("downloads"), dict) else {}
    download_records = downloads_state.get("files") if isinstance(downloads_state.get("files"), dict) else {}
    for download_id, record in download_records.items():
        if not isinstance(record, dict):
            continue
        info = record.get("modInfo") if isinstance(record.get("modInfo"), dict) else {}
        meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
        raw_archive = str(
            record.get("localPath") or meta.get("fileName") or record.get("fileName") or ""
        ).strip()
        if not raw_archive:
            continue
        archive_path = Path(os.path.expandvars(raw_archive)).expanduser()
        if not archive_path.is_absolute():
            if download_root is None:
                continue
            archive_path = download_root / archive_path
        archive_path = archive_path.resolve(strict=False)
        if _path_is_same_or_inside(archive_path, game_data_root.resolve(strict=False)):
            raise ValueError(
                f"Cannot remove Vortex game category {game_id}: download record {download_id!r} "
                f"points inside the category folder ({archive_path}). Move/preserve that archive first; nothing was deleted."
            )
    for label, protected in (("downloads", download_root), ("game installation", game_location)):
        if protected is not None and _path_is_same_or_inside(
            protected.resolve(strict=False), game_data_root.resolve(strict=False),
        ):
            raise ValueError(
                f"Cannot stop managing {game_id}: the configured {label} folder is inside "
                f"its Vortex data folder ({game_data_root}). Move that protected location first; nothing was deleted."
            )

    warnings: list[str] = []
    staging_root = ""
    staging_missing = True
    deployment_purge: dict[str, Any] = {
        "status": "skipped_missing_staging", "manifest_path": "", "manifest_sha256": "",
        "file_count": 0, "unique_targets": 0, "unlink_count": 0,
        "external_count": 0, "missing_count": 0,
        "fingerprint": hashlib.sha256(b"vortex-staging-missing").hexdigest(),
    }
    try:
        from .vortex_direct import _resolve_staging_folder
        staging = _resolve_staging_folder(state, root, game_id)
        staging_root = str(staging)
        staging_missing = not os.path.lexists(staging)
        if staging_missing:
            # The manifest is a Vortex-owned deployment record in the actual
            # game directory. It is safe to remove only after the selected
            # Vortex user-data roots have been removed; deployed game files are
            # deliberately preserved in this recovery mode.
            if game_location is not None:
                manifest_path = _vortex_manifest_path(game_location)
                if manifest_path is not None:
                    if _is_reparse(manifest_path) or not manifest_path.is_file():
                        raise ValueError(f"Vortex deployment manifest is not a safe regular file: {manifest_path}")
                    manifest_bytes = manifest_path.read_bytes()
                    deployment_purge.update(
                        manifest_path=str(manifest_path),
                        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                        status="skipped_missing_staging",
                    )
        else:
            if not _path_is_same_or_inside(
                Path(staging).resolve(strict=True), game_data_root.resolve(strict=False),
            ):
                raise ValueError(
                    f"The configured Vortex staging folder is outside this game's Vortex data category: {staging}. "
                    "Delete a game category only removes the selected instance's per-game category folder. "
                    "The Bridge will not silently leave a separate or potentially shared staging folder behind; "
                    "move staging into this game's category or use Vortex' own Stop Managing action."
                )
            if game_location is None:
                if registered_mods:
                    deployment_purge["status"] = "skipped_no_game_path_stop_managing_anyway"
                    deployment_purge["fingerprint"] = hashlib.sha256(
                        f"vortex-stop-managing-no-game-path:{game_id}:{registered_mods}".encode("utf-8")
                    ).hexdigest()
                else:
                    deployment_purge["status"] = "not_required_no_game_path"
            else:
                deployment_purge = _build_vortex_deployment_purge_plan(game_location, staging)
                if deployment_purge.get("status") == "not_found":
                    deployment = persistent_state.get("deployment") if isinstance(persistent_state.get("deployment"), dict) else {}
                    purged_branch = deployment.get("purged") if isinstance(deployment.get("purged"), dict) else {}
                    purged_value = next((value for key, value in purged_branch.items()
                                         if str(key).casefold() == game_id.casefold()), False)
                    if registered_mods and not bool(purged_value):
                        # This is the explicit Stop Managing Anyway recovery.
                        # A missing manifest means the Bridge cannot prove file
                        # ownership in the real game directory. Do not purge or
                        # unlink any game files; still allow the user-approved
                        # removal of this Vortex instance's category, profiles,
                        # and manager records below.
                        deployment_purge["status"] = "skipped_no_manifest_stop_managing_anyway"
                        deployment_purge["fingerprint"] = hashlib.sha256(
                            f"vortex-stop-managing-no-manifest:{game_id}:{registered_mods}".encode("utf-8")
                        ).hexdigest()
                    else:
                        deployment_purge["status"] = (
                            "not_required_already_purged" if purged_value else "not_required_no_managed_mods"
                        )
    except ValueError:
        raise
    except Exception as exc:
        # Never treat an unresolved/invalid configuration as proof that the
        # staging source is absent. That could remove managed database records
        # while a live staging tree (and deployed hardlinks) still exists.
        raise ValueError(
            f"Could not safely determine whether the Vortex staging folder exists for {game_id}: {exc}. "
            "The Stop Managing Anyway recovery was refused; nothing was deleted. "
            "Repair the staging-path configuration and create a new preview."
        ) from exc

    if staging_missing:
        warnings.append(
            "Vortex staging folder is missing. Continuing as 'Stop Managing Anyway': "
            "Vortex deployment purge is skipped and any already-deployed mod files in the actual game folder are preserved. "
            "The game may need a separate manual cleanup after it is managed again."
        )
    elif deployment_purge.get("status") == "skipped_no_manifest_stop_managing_anyway":
        warnings.append(
            f"Vortex still has {registered_mods} registered mod(s), but no deployment manifest is available. "
            "Continuing as 'Stop Managing Anyway': the selected Vortex game category, staged mod files, profiles, "
            "and game-specific manager records will be removed. No files in the actual game installation will be "
            "purged or unlinked; deployed mod files may remain and can require separate manual cleanup."
        )
    elif deployment_purge.get("status") == "skipped_no_game_path_stop_managing_anyway":
        warnings.append(
            f"Vortex still has {registered_mods} registered mod(s), but the game installation path is unavailable. "
            "Continuing as 'Stop Managing Anyway': the selected Vortex game category, staged mod files, profiles, "
            "and game-specific manager records will be removed. The actual game installation cannot be inspected "
            "and is left untouched."
        )
    elif deployment_purge.get("status") == "ready":
        warnings.append(
            "The Vortex deployment manifest will be used to remove only game files that still link to their staged source. "
            "Files changed or replaced outside Vortex are preserved."
        )

    delete_prefixes, patch, profile_ids = _vortex_forget_game_database_ops(state, game_id)
    try:
        game_name = identity_from_vortex(game_id).display_name or game_id
    except Exception:
        game_name = game_id

    category_path = str(game_data_root.resolve(strict=True)) if game_data_root.exists() else ""
    scan_started = time.perf_counter()
    category_inventory = _scan_vortex_game_category_inventory(game_data_root)

    category_profiles = _vortex_game_profile_entries(state, game_id)
    profile_count = len(category_profiles)
    profiles_for_preview = [
        {
            "id": str(entry.get("id") or ""),
            "name": str((entry.get("profile") or {}).get("name") or entry.get("id") or ""),
        }
        for entry in category_profiles
    ]

    # Vortex may store profile-specific save directories outside its per-game
    # category. Remove only those profile-scoped paths; never shared game saves.
    protected_roots = [value for value in (download_root, game_location) if value is not None]
    if staging_root:
        protected_roots.append(Path(staging_root).expanduser())
    save_delete_rows, save_keep_rows, save_paths = _vortex_profile_save_paths(
        root, game_id, category_profiles, protected_roots,
        [category_path] if category_path else [], validate_nested_safety=True,
    )

    required_paths: list[str] = []
    if category_path:
        required_paths.append(category_path)
    for raw_path in save_paths:
        candidate = Path(raw_path).resolve(strict=True)
        if any(_path_is_same_or_inside(candidate, Path(existing)) for existing in required_paths):
            continue
        required_paths.append(str(candidate))

    payload_inventory: dict[str, dict[str, Any]] = {}
    if category_path:
        payload_inventory[category_path] = category_inventory
    for raw_path in save_paths:
        path = Path(raw_path)
        if not path.exists():
            continue
        payload_inventory[str(path.resolve(strict=True))] = _scan_vortex_game_category_inventory(path)

    scan_elapsed = time.perf_counter() - scan_started
    mb = 1024 * 1024
    def size_label(byte_count: int) -> str:
        if byte_count >= 1024 ** 3:
            return f"{byte_count / (1024 ** 3):.2f} GiB"
        if byte_count >= mb:
            return f"{byte_count / mb:.1f} MiB"
        if byte_count >= 1024:
            return f"{byte_count / 1024:.1f} KiB"
        return f"{byte_count} B"

    category_preview_rows: list[dict[str, Any]] = []
    if category_path:
        category_preview_rows.append({
            "key": category_path,
            "name": f"{game_name} — Vortex game category",
            "version": f"{category_inventory['files']} files · {category_inventory['folders']} folders · {size_label(category_inventory['bytes'])}",
            "archive": category_path,
            "profiles": [],
            "status": (
                f"Game category and all profile data; permanently deleted. "
                f"{registered_mods} registered mods and {profile_count} profiles will be removed from Vortex. "
                + (
                    f"Manifest-based deployment purge: {int(deployment_purge.get('unlink_count') or 0)} linked game files will be removed; "
                    f"{int(deployment_purge.get('external_count') or 0)} external/replaced files will be preserved."
                    if deployment_purge.get("status") == "ready" else
                    "Stop Managing Anyway: all files in the actual game installation will be preserved because no valid deployment manifest is available."
                    if str(deployment_purge.get("status") or "").startswith("skipped_") else
                    "No deployment purge is required; the actual game installation will be preserved."
                )
            ),
        })
    for row in save_delete_rows:
        category_preview_rows.append({
            **row,
            "status": "profile-specific save data; permanently deleted",
        })

    total_files = sum(int(value.get("files", 0)) for value in payload_inventory.values())
    total_folders = sum(int(value.get("folders", 0)) for value in payload_inventory.values())
    total_bytes = sum(int(value.get("bytes", 0)) for value in payload_inventory.values())
    log = logging.getLogger("mvtb.cleanup")
    log.info(
        "Vortex stop-managing preview: game=%s staging_missing=%s registered_mods=%d profiles=%d "
        "payload_roots=%d files=%d folders=%d bytes=%d deployment_status=%s manifest_files=%d "
        "deployment_unlink=%d external_preserved=%d deployment_missing=%d downloads=preserved",
        game_id, staging_missing, registered_mods, profile_count, len(required_paths), total_files,
        total_folders, total_bytes, deployment_purge.get("status"),
        int(deployment_purge.get("file_count") or 0), int(deployment_purge.get("unlink_count") or 0),
        int(deployment_purge.get("external_count") or 0), int(deployment_purge.get("missing_count") or 0),
    )
    return {
        "manager": "Vortex", "root": str(root), "game_id": game_id,
        "game_name": game_name, "mode": "game_category", "profiles": profiles_for_preview,
        "keep": save_keep_rows, "delete": [], "game_data_delete": category_preview_rows,
        "paths_to_trash": sorted(set(required_paths), key=str.casefold),
        "profile_files": [], "vortex_delete_prefixes": [], "vortex_patch": {},
        "staging_root": staging_root,
        "download_root": str(download_root) if download_root is not None else "",
        "game_location": str(game_location) if game_location is not None else "",
        "vortex_deleted_download_ids": [], "vortex_archive_cleanup": {},
        "vortex_forget_game": True, "vortex_game_category": True,
        "vortex_game_category_inventory": category_inventory,
        "vortex_game_category_payload_inventory": payload_inventory,
        "vortex_game_category_required_paths": sorted(set(required_paths), key=str.casefold),
        "vortex_game_category_registered_mods": registered_mods,
        "vortex_game_category_profile_count": profile_count,
        "vortex_game_category_total_files": total_files,
        "vortex_game_category_total_folders": total_folders,
        "vortex_game_category_total_bytes": total_bytes,
        "vortex_game_category_deployment_purge": {
            key: value for key, value in deployment_purge.items() if key != "unlink_targets"
        },
        "vortex_game_category_manifest_path": str(deployment_purge.get("manifest_path") or ""),
        "scan_phase_timings": [
            *(
                list(deployment_purge.get("phase_timings") or [])
                if isinstance(deployment_purge.get("phase_timings"), list) else []
            ),
            {
                "phase": "game_category_inventory",
                "elapsed_seconds": round(scan_elapsed, 3),
                "counts": {
                    "files": total_files, "folders": total_folders,
                    "entries": total_files + total_folders, "bytes": total_bytes,
                    "directories_scanned": sum(int(value.get("directories_scanned", 0)) for value in payload_inventory.values()),
                    "registered_mods": registered_mods, "profiles": profile_count,
                    "profile_save_paths": len(save_paths),
                },
            },
        ],
        "vortex_forget_game_staging_missing": bool(staging_missing),
        "vortex_forget_game_purge_skipped": deployment_purge.get("status") != "ready",
        "vortex_forget_game_deployment_status": str(deployment_purge.get("status") or "unknown"),
        "vortex_forget_game_discovered_present": any(
            str(key).casefold() == game_id.casefold()
            for key in (state.get("settings", {}).get("gameMode", {}).get("discovered", {})
                        if isinstance(state.get("settings"), dict)
                        and isinstance(state.get("settings", {}).get("gameMode"), dict)
                        and isinstance(state.get("settings", {}).get("gameMode", {}).get("discovered"), dict)
                        else {})
        ),
        "vortex_forget_game_hidden_present": any(
            str(key).casefold() == game_id.casefold()
            for key in (state.get("settings", {}).get("gameMode", {}).get("hidden", {})
                        if isinstance(state.get("settings"), dict)
                        and isinstance(state.get("settings", {}).get("gameMode"), dict)
                        and isinstance(state.get("settings", {}).get("gameMode", {}).get("hidden"), dict)
                        else {})
        ),
        "vortex_forget_game_path": category_path,
        "vortex_forget_game_delete_prefixes": delete_prefixes,
        "vortex_forget_game_patch": patch,
        "vortex_forget_game_profile_ids": profile_ids,
        "vortex_game_data_roots": [str(game_data_root.resolve(strict=False))],
        "warnings": warnings,
    }


def _vortex_forget_game_database_ops(state: dict[str, Any], game_id: str) -> tuple[list[str], dict[str, Any], list[str]]:
    """Build LevelDB operations equivalent to Vortex' Stop Managing Anyway.

    Remove the game's managed mods, profiles, deployment/activation state and
    mod history, but retain ``settings.gameMode.discovered`` so Vortex can show
    the game under Unmanaged. Retain the hidden preference and every download
    record unchanged so existing archives remain available for reinstalling.
    """
    folded = str(game_id).casefold()
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    prefixes: list[str] = []
    patch: dict[str, Any] = {}
    profile_ids: list[str] = []

    # The complete per-game mod branch and every profile record belonging to
    # the game are stored below these exact key ranges.
    mods = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
    for key in mods:
        if str(key).casefold() == folded:
            prefixes.append(f"persistent###mods###{key}")
    profile_entries = _vortex_game_profile_entries(state, game_id)
    for entry in profile_entries:
        prefixes.append(str(entry.get("prefix") or ""))
        profile_ids.append(str(entry.get("id") or ""))
        profile = entry.get("profile") if isinstance(entry.get("profile"), dict) else {}
        if profile.get("id"):
            profile_ids.append(str(profile.get("id")))

    # Per-game deployment markers are separate from the mods/profile records.
    deployment = persistent.get("deployment") if isinstance(persistent.get("deployment"), dict) else {}
    for branch_name in ("needToDeploy", "purged"):
        branch = deployment.get(branch_name) if isinstance(deployment.get(branch_name), dict) else {}
        for key in branch:
            if str(key).casefold() == folded:
                prefixes.append(f"persistent###deployment###{branch_name}###{key}")

    # Remove this game's entries from settings branches which Vortex indexes by
    # game id, including the staging/activator selection metadata.
    mods_settings = settings.get("mods") if isinstance(settings.get("mods"), dict) else {}
    for branch_name, branch_value in mods_settings.items():
        if not isinstance(branch_value, dict):
            continue
        for key in branch_value:
            if str(key).casefold() == folded:
                prefixes.append(f"settings###mods###{branch_name}###{key}")

    game_mode = settings.get("gameMode") if isinstance(settings.get("gameMode"), dict) else {}
    # Vortex' Stop Managing action returns an installed game to its Unmanaged
    # list. Keep the discovery catalog and hidden preference; only clear the
    # current/active management selection below.

    # A stopped game must not remain as the active/current game.
    for current_key in ("current", "active", "activeGame"):
        current_value = game_mode.get(current_key)
        if isinstance(current_value, str) and current_value.casefold() == folded:
            prefixes.append(f"settings###gameMode###{current_key}")

    profile_settings = settings.get("profiles") if isinstance(settings.get("profiles"), dict) else {}
    last_active = profile_settings.get("lastActiveProfile") if isinstance(profile_settings.get("lastActiveProfile"), dict) else {}
    for key in last_active:
        if str(key).casefold() == folded:
            prefixes.append(f"settings###profiles###lastActiveProfile###{key}")
    removed_ids = {value.casefold() for value in profile_ids if value}
    # nextProfileId must go too. Vortex otherwise starts with a profile change
    # to a profile that no longer exists.
    for current_key in ("activeProfileId", "nextProfileId"):
        current_id = str(profile_settings.get(current_key) or "").casefold()
        if current_id and current_id in removed_ids:
            prefixes.append(f"settings###profiles###{current_key}")

    # Remove this game's mod-history entries while preserving history for all
    # other games in the same Vortex state database.
    history = persistent.get("history") if isinstance(persistent.get("history"), dict) else {}
    history_stacks = history.get("historyStacks") if isinstance(history.get("historyStacks"), dict) else {}
    mod_history = history_stacks.get("mods")
    if isinstance(mod_history, list):
        retained_history = [
            item for item in mod_history
            if not (isinstance(item, dict) and str(item.get("gameId") or "").casefold() == folded)
        ]
        if len(retained_history) != len(mod_history):
            patch.setdefault("persistent", {}).setdefault("history", {}).setdefault("historyStacks", {})["mods"] = retained_history

    # Deduplicate prefixes case-insensitively while retaining stable casing.
    unique: dict[str, str] = {}
    for value in prefixes:
        value = str(value).strip().rstrip("#")
        if value:
            unique.setdefault(value.casefold(), value)
    return sorted(unique.values(), key=str.casefold), patch, sorted({v for v in profile_ids if v}, key=str.casefold)


def _read_mo2_profiles(root: Path, profiles_dir: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, set[str]], dict[str, set[str]], dict[str, str]]:
    profiles: list[dict[str, Any]] = []
    active_by_name: dict[str, set[str]] = {}
    members_by_name: dict[str, set[str]] = {}
    display_names: dict[str, str] = {}
    profiles_dir = profiles_dir or Path(mo2_instance_paths(root)["profiles"])
    if not profiles_dir.is_dir() or _is_reparse(profiles_dir):
        raise ValueError(f"MO2 profiles directory is missing or unsafe: {profiles_dir}")
    for profile_dir in sorted(profiles_dir.iterdir(), key=lambda p: p.name.casefold()):
        if not profile_dir.is_dir():
            continue
        if _is_reparse(profile_dir):
            raise ValueError(f"MO2 profile directory is a symbolic link or reparse point: {profile_dir}")
        modlist = profile_dir / "modlist.txt"
        profiles.append({"id": profile_dir.name, "name": profile_dir.name, "path": str(profile_dir)})
        if modlist.exists() and not _safe_regular_file(modlist):
            raise ValueError(f"MO2 profile modlist is not a safe regular file: {modlist}")
        if not _safe_regular_file(modlist):
            continue
        try:
            lines = modlist.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError as exc:
            raise OSError(f"Could not read MO2 profile modlist: {modlist}: {exc}") from exc
        for raw in lines:
            item = raw.strip()
            if len(item) < 2 or item.startswith(("#", ";")) or item[0] not in "+-":
                continue
            name = item[1:].strip()
            if not name or name.casefold().endswith("_separator") or name.casefold() == "overwrite":
                continue
            folded = name.casefold()
            display_names.setdefault(folded, name)
            members_by_name.setdefault(folded, set()).add(profile_dir.name)
            if item[0] == "+":
                active_by_name.setdefault(folded, set()).add(profile_dir.name)
    return profiles, active_by_name, members_by_name, display_names


def _mo2_download_dir(root: Path) -> Path | None:
    try:
        configured = Path(mo2_instance_paths(resolve_mo2_instance(root))["downloads"])
    except (OSError, ValueError, RuntimeError):
        return None
    try:
        if configured.is_dir() and not _is_reparse(configured):
            return configured.resolve()
    except OSError:
        return None
    return None


def _archive_reference_counts(mod_folders: list[Path]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for folder in mod_folders:
        archive = _mo2_mod_metadata(folder).get("archive", "")
        if archive:
            counts[Path(archive.replace("\\", "/")).name.casefold()] = counts.get(
                Path(archive.replace("\\", "/")).name.casefold(), 0
            ) + 1
    return counts


def _mo2_plan(root: Path, mode: str) -> dict[str, Any]:
    root = resolve_mo2_instance(root)
    configured_paths = mo2_instance_paths(root)
    mods_root = Path(configured_paths["mods"])
    profiles_root = Path(configured_paths["profiles"])
    ini_path = configured_paths.get("ini") or (root / "ModOrganizer.ini")
    game_value = None
    ini = _read_ini(Path(ini_path))
    for section in ini.sections():
        for key in ("gamename", "game", "selectedgame"):
            value = str(ini[section].get(key, "") or "").strip()
            if value:
                game_value = value
                break
        if game_value:
            break
    if not game_value:
        raise ValueError("Could not identify the game configured in this MO2 instance's ModOrganizer.ini.")
    identity = identity_from_mo2(game_value)
    profiles, active_by_name, members_by_name, display_names = _read_mo2_profiles(root, profiles_root)
    if not mods_root.is_dir() or _is_reparse(mods_root):
        raise ValueError(f"MO2 mods directory is missing or unsafe: {mods_root}")
    folders: list[Path] = []
    for child in sorted(mods_root.iterdir(), key=lambda p: p.name.casefold()):
        if not child.is_dir():
            continue
        if _is_reparse(child):
            raise ValueError(f"MO2 mod directory is a symbolic link or reparse point: {child}")
        if child.name.casefold() == "overwrite" or child.name.casefold().endswith("_separator"):
            continue
        folders.append(child)
    installed_by_name = {folder.name.casefold(): folder for folder in folders}
    installed_items: dict[str, dict[str, Any]] = {}
    metadata_by_folder: dict[str, dict[str, str]] = {}
    for folder in folders:
        metadata = _mo2_mod_metadata(folder)
        metadata_by_folder[folder.name.casefold()] = metadata
        folded = folder.name.casefold()
        installed_items[folded] = {
            "key": folder.name, "name": folder.name, "version": metadata["version"],
            "archive": metadata["archive"], "installed": True,
            "profiles": sorted(members_by_name.get(folded, set()), key=str.casefold),
            "active_profiles": sorted(active_by_name.get(folded, set()), key=str.casefold),
            "path": str(folder), "status": "active in at least one profile" if active_by_name.get(folded) else "disabled in all profiles",
        }

    stale_items: dict[str, dict[str, Any]] = {}
    for folded, member_profiles in members_by_name.items():
        if folded in installed_by_name:
            continue
        # Profile entry exists but the corresponding actual mod folder does not.
        display = display_names.get(folded, folded)
        stale_items[folded] = {
            "key": display, "name": display, "version": "", "archive": "",
            "installed": False, "profiles": sorted(member_profiles, key=str.casefold),
            "active_profiles": sorted(active_by_name.get(folded, set()), key=str.casefold),
            "path": "", "status": "profile reference exists, but mod folder is missing",
        }

    targets: set[str]
    if mode == "uninstalled":
        targets = set(stale_items)
    elif mode == "disabled":
        targets = {key for key, item in installed_items.items() if not item["active_profiles"]}
    elif mode == "all":
        targets = set(installed_items) | set(stale_items)
    else:
        raise ValueError(f"Unknown MO2 cleanup mode: {mode}")

    all_items = {**installed_items, **stale_items}
    delete_items = [all_items[key] for key in sorted(targets) if key in all_items]
    keep_items = [item for key, item in sorted(all_items.items()) if key not in targets]

    # Only remove downloads explicitly linked by selected MO2 meta.ini records,
    # and only when no retained installed mod still references that archive.
    download_paths: list[str] = []
    downloads_root = _mo2_download_dir(root)
    if downloads_root is not None:
        refs: dict[str, int] = {}
        for metadata in metadata_by_folder.values():
            archive_value = metadata.get("archive", "")
            if archive_value:
                archive_key = Path(archive_value.replace("\\", "/")).name.casefold()
                refs[archive_key] = refs.get(archive_key, 0) + 1
        for item in delete_items:
            if not item.get("installed") or not item.get("archive"):
                continue
            archive_name = Path(str(item["archive"]).replace("\\", "/")).name
            folded = archive_name.casefold()
            if not archive_name or refs.get(folded, 0) > sum(
                1 for value in delete_items if Path(str(value.get("archive") or "").replace("\\", "/")).name.casefold() == folded
            ):
                continue
            candidate = downloads_root / archive_name
            if _safe_regular_file(candidate) and _inside(candidate, downloads_root):
                download_paths.append(str(candidate.resolve()))
        # Avoid duplicate physical paths.
        download_paths = sorted(set(download_paths), key=str.casefold)

    profile_files = []
    for profile in profiles:
        modlist = Path(profile["path"]) / "modlist.txt"
        if _safe_regular_file(modlist):
            profile_files.append({"profile": profile["name"], "path": str(modlist)})

    delete_paths = [item["path"] for item in delete_items if item.get("path")]
    delete_paths.extend(download_paths)
    return {
        "manager": "MO2", "root": str(root), "game_id": identity.vortex_id,
        "game_name": identity.display_name or game_value, "mode": mode,
        "profiles": profiles, "keep": keep_items, "delete": delete_items,
        "paths_to_trash": sorted(set(delete_paths), key=str.casefold),
        "profile_files": profile_files, "vortex_delete_prefixes": [],
        "vortex_patch": {}, "warnings": [],
    }


def _mo2_configured_category_roots(root: Path, *, allow_empty: bool = False) -> tuple[dict[str, Path], Path | None]:
    """Resolve MO2's configured data folders while protecting shared downloads.

    MO2 keeps the instance INI separate from its configurable Base/Mods/Profiles
    folders. This uses the shared MO2 resolver so %BASE_DIR%, relative paths and
    global-instance layouts are interpreted consistently across the application.
    Delete-a-game-category remains deliberately limited to payload folders
    inside the selected instance; external/shared directories are not removed.
    """
    root = resolve_mo2_instance(root)
    configured = mo2_instance_paths(root)
    config_path = configured.get("ini")
    if not isinstance(config_path, Path) or _is_reparse(config_path) or not config_path.is_file():
        raise ValueError(f"MO2 instance configuration is missing or unsafe: {config_path or root}")

    root_lexical = Path(os.path.abspath(os.fspath(root)))
    root_resolved = root.resolve(strict=True)

    def reject_reparse_components(candidate: Path, kind: str) -> None:
        """Reject symlink/junction components before resolving configured paths."""
        lexical = Path(os.path.abspath(os.fspath(candidate)))
        try:
            relative = lexical.relative_to(root_lexical)
        except ValueError:
            return
        current = root_lexical
        for component in relative.parts:
            current = current / component
            if os.path.lexists(current) and _is_reparse(current):
                raise ValueError(
                    f"MO2 {kind} directory traverses a symbolic link or junction: {current}. "
                    "Delete a game category refuses reparse-point paths to avoid deleting shared or external data."
                )

    def resolve_setting(kind: str, raw_candidate: Any, *, allow_external: bool = False) -> Path | None:
        if raw_candidate is None:
            return None
        candidate = Path(os.path.abspath(os.fspath(raw_candidate)))
        if not allow_external:
            try:
                candidate.relative_to(root_lexical)
            except ValueError as exc:
                raise ValueError(
                    f"MO2 uses an external {kind} directory ({candidate}). Delete a game category is disabled "
                    "for external/shared MO2 data folders; keep them separate or remove them manually after checking other instances."
                ) from exc
        reject_reparse_components(candidate, kind)
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Could not resolve MO2 {kind} directory: {candidate}: {exc}") from exc
        if not allow_external:
            try:
                resolved.relative_to(root_resolved)
            except ValueError as exc:
                raise ValueError(
                    f"MO2 uses an external {kind} directory ({resolved}). Delete a game category is disabled "
                    "for external/shared MO2 data folders; keep them separate or remove them manually after checking other instances."
                ) from exc
        return resolved

    mods_candidate = configured.get("mods")
    profiles_candidate = configured.get("profiles")
    # Without overwrite_directory MO2 uses <base>/overwrite, beside mods.
    overwrite_candidate = configured.get("overwrite")

    roots = {
        "mods": resolve_setting("mods", mods_candidate),
        "profiles": resolve_setting("profiles", profiles_candidate),
        "overwrite": resolve_setting("overwrite", overwrite_candidate),
    }
    downloads_root = resolve_setting("downloads", configured.get("downloads"), allow_external=True)
    for kind in ("mods", "profiles"):
        path = roots[kind]
        # A missing directory is fine: an earlier removal may have stopped halfway.
        if path is None or (os.path.lexists(path) and (not path.is_dir() or _is_reparse(path))):
            raise ValueError(f"MO2 {kind} directory is missing or unsafe: {path or '(not configured)'}")
    if roots["overwrite"] is not None:
        overwrite = roots["overwrite"]
        if os.path.lexists(overwrite) and (not overwrite.is_dir() or _is_reparse(overwrite)):
            raise ValueError(f"MO2 Overwrite directory is not a safe directory: {overwrite}")
    if downloads_root is not None and os.path.lexists(downloads_root):
        if not downloads_root.is_dir() or _is_reparse(downloads_root):
            raise ValueError(f"MO2 downloads directory is unsafe: {downloads_root}")

    selected_roots: list[Path] = [roots["mods"], roots["profiles"]]
    overwrite = roots["overwrite"]
    if overwrite is not None and overwrite.exists() and not _path_is_same_or_inside(overwrite, roots["mods"]):
        selected_roots.append(overwrite)

    unique: dict[str, Path] = {}
    for target in selected_roots:
        if not target.exists():
            continue
        resolved = target.resolve(strict=True)
        if resolved == root_resolved or resolved == Path(resolved.anchor):
            raise ValueError(f"Refusing to delete an MO2 instance root or drive root: {resolved}")
        if downloads_root is not None:
            download_resolved = downloads_root.resolve(strict=False)
            if _path_is_same_or_inside(download_resolved, resolved) or _path_is_same_or_inside(resolved, download_resolved):
                raise ValueError(
                    f"MO2 {target.name} directory overlaps the configured downloads directory ({downloads_root}); "
                    "the category cannot be deleted without risking downloaded archives."
                )
        unique.setdefault(_cleanup_path_key(resolved), resolved)

    final_roots = sorted(unique.values(), key=lambda value: str(value).casefold())
    for index, first in enumerate(final_roots):
        for second in final_roots[index + 1:]:
            if _path_is_same_or_inside(first, second) or _path_is_same_or_inside(second, first):
                raise ValueError(
                    f"MO2 category directories overlap ({first} and {second}); refusing an ambiguous deletion plan."
                )
    if not final_roots and not allow_empty:
        raise ValueError("No MO2 mods or profiles directories were found for the selected game category.")
    return roots, downloads_root


def _mo2_game_category_plan(root: Path, game_id: str | None = None) -> dict[str, Any]:
    """Build a permanent, preview-first removal plan for one MO2 instance/game.

    MO2 has no central game database to forget: the game binding lives in the
    instance's ModOrganizer.ini. Keep the application and that configuration
    so the user can launch the same instance and create fresh profiles later.
    Installed mods and all profiles are removed; downloaded archives stay put.
    """
    root = resolve_mo2_instance(root)
    ini = _read_ini(root / "ModOrganizer.ini")
    game_value = next((str(ini[section].get(key, "") or "").strip()
                       for section in ini.sections()
                       for key in ("gamename", "game", "selectedgame")
                       if str(ini[section].get(key, "") or "").strip()), "")
    if not game_value:
        raise ValueError("Could not identify the game configured in this MO2 instance's ModOrganizer.ini.")
    identity = identity_from_mo2(game_value)
    canonical_game_id = str(identity.vortex_id or "").strip()
    if game_id and canonical_game_id.casefold() != str(game_id).strip().casefold():
        raise ValueError(
            f"The selected MO2 game changed after loading the game list ({game_id} -> {canonical_game_id}). Reload games and create a new preview."
        )

    roots, downloads_root = _mo2_configured_category_roots(root)
    target_roots: list[Path] = [roots["mods"], roots["profiles"]]
    overwrite = roots.get("overwrite")
    if overwrite is not None and overwrite.exists() and not _path_is_same_or_inside(overwrite, roots["mods"]):
        target_roots.append(overwrite)
    target_roots = sorted(
        {Path(value).resolve(strict=True) for value in target_roots if value.exists()},
        key=lambda value: str(value).casefold(),
    )

    payload_inventory: dict[str, dict[str, Any]] = {}
    for target in target_roots:
        payload_inventory[str(target)] = _scan_vortex_game_category_inventory(target)

    total_files = sum(int(value.get("files", 0)) for value in payload_inventory.values())
    total_folders = sum(int(value.get("folders", 0)) for value in payload_inventory.values())
    total_bytes = sum(int(value.get("bytes", 0)) for value in payload_inventory.values())
    total_entries = sum(int(value.get("entries", 0)) for value in payload_inventory.values())
    directories_scanned = sum(int(value.get("directories_scanned", 0)) for value in payload_inventory.values())

    profile_rows: list[dict[str, Any]] = []
    profiles_root = roots["profiles"]
    with os.scandir(profiles_root) if profiles_root.exists() else nullcontext(()) as entries:
        for entry in sorted(entries, key=lambda item: (item.name.casefold(), item.name)):
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            ):
                raise ValueError(f"MO2 profiles directory contains a reparse point: {entry.path}")
            if stat.S_ISDIR(info.st_mode) and not entry.name.startswith("_"):
                profile_rows.append({"id": entry.name, "name": entry.name, "path": entry.path})

    mods_root = roots["mods"]
    mod_count = 0
    with os.scandir(mods_root) if mods_root.exists() else nullcontext(()) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            ):
                raise ValueError(f"MO2 mods directory contains a reparse point: {entry.path}")
            if stat.S_ISDIR(info.st_mode) and entry.name.casefold() != "overwrite" and not entry.name.casefold().endswith("_separator"):
                mod_count += 1

    game_name = identity.display_name or game_value
    category_rows = [{
        "key": str(target), "name": f"{game_name} — MO2 {kind} directory",
        "version": (
            f"{payload_inventory[str(target)]['files']} files · "
            f"{payload_inventory[str(target)]['folders']} folders · "
            f"{payload_inventory[str(target)]['bytes'] / (1024 ** 3):.2f} GiB"
        ),
        "archive": str(target),
        "profiles": [],
        "status": "permanently deleted; downloaded archives are preserved",
    } for kind, target in (("mods", roots["mods"]), ("profiles", roots["profiles"])) if target in target_roots]
    if overwrite is not None and overwrite.exists() and not _path_is_same_or_inside(overwrite, roots["mods"]):
        category_rows.append({
            "key": str(overwrite), "name": f"{game_name} — MO2 Overwrite directory",
            "version": f"{payload_inventory[str(overwrite)]['files']} files · {payload_inventory[str(overwrite)]['folders']} folders",
            "archive": str(overwrite), "profiles": [],
            "status": "permanently deleted; separate configured Overwrite folder",
        })

    warnings = [
        "MO2 game-category removal permanently deletes this instance's installed mods, Overwrite data and all profiles (including profile-local saves and INI files).",
        "The MO2 application, ModOrganizer.ini, actual game installation, and configured Downloads directory are preserved.",
        "Afterwards MMT creates empty folders and an empty profile named Default, and selects it in ModOrganizer.ini.",
        "External/shared MO2 mod or profile directories are not supported by this operation; the preview refuses to delete them.",
    ]
    log = logging.getLogger("mvtb.cleanup")
    log.info(
        "MO2 game-category preview: game=%s mods=%d profiles=%d roots=%d files=%d folders=%d bytes=%d downloads=preserved",
        canonical_game_id, mod_count, len(profile_rows), len(target_roots), total_files, total_folders, total_bytes,
    )
    return {
        "manager": "MO2", "root": str(root), "game_id": canonical_game_id,
        "game_name": game_name, "mode": "game_category",
        "profiles": profile_rows, "keep": [], "delete": [], "game_data_delete": category_rows,
        "paths_to_trash": [str(value) for value in target_roots], "profile_files": [],
        "vortex_delete_prefixes": [], "vortex_patch": {}, "warnings": warnings,
        "mo2_game_category": True,
        "mo2_game_category_roots": [str(value) for value in target_roots],
        "mo2_game_category_payload_inventory": payload_inventory,
        "mo2_game_category_inventory": {
            "files": total_files, "folders": total_folders, "entries": total_entries,
            "bytes": total_bytes, "directories_scanned": directories_scanned,
        },
        "mo2_game_category_mod_count": mod_count,
        "mo2_game_category_profile_count": len(profile_rows),
        "mo2_download_root": str(downloads_root) if downloads_root is not None else "",
    }


def _prepare_empty_mo2_instance(plan: dict[str, Any], log: logging.Logger) -> bool:
    """Leave an instance that MO2 can start without a missing-profile error.

    ``selected_profile`` would otherwise still name a deleted profile.
    The removal is already complete here, so a failure is only reported.
    """
    try:
        root = resolve_mo2_instance(str(plan.get("root") or ""))
        roots, _downloads = _mo2_configured_category_roots(root, allow_empty=True)
        for path in roots.values():
            if path is not None:
                path.mkdir(parents=True, exist_ok=True)
        profile = roots["profiles"] / "Default"
        profile.mkdir(exist_ok=True)
        modlist = profile / "modlist.txt"
        if not modlist.exists():
            modlist.write_bytes(b"# This file was automatically generated by Mod Organizer.\r\n")
        (profile / "archives.txt").touch()

        ini = mo2_instance_paths(root)["ini"]
        original = ini.read_bytes()
        line = b"selected_profile=@ByteArray(Default)"
        updated, count = re.subn(rb"(?mi)^[ \t]*selected_profile[ \t]*=[^\r\n]*", lambda _match: line, original)
        if not count:
            newline = b"\r\n" if b"\r\n" in original else b"\n"
            updated = re.sub(
                rb"(?mi)^(\xef\xbb\xbf)?[ \t]*\[General\][^\r\n]*",
                lambda match: match.group(0) + newline + line, original, count=1,
            )
        if updated != original:
            temporary = ini.with_name(ini.name + ".mvtb-cleanup.tmp")
            temporary.write_bytes(updated)
            os.replace(temporary, ini)
    except (OSError, ValueError) as exc:
        log.warning("MO2 data was removed, but the empty Default profile could not be prepared: %s", exc)
        return False
    log.info("MO2 instance prepared for the next start: empty data folders and the profile Default were created.")
    return True


def _vortex_game_profile_entries(state: dict[str, Any], game_id: str) -> list[dict[str, Any]]:
    """Return Vortex profiles with their exact flattened LevelDB key path.

    Vortex has used both flat profile records and grouped historical layouts.
    Keeping the physical key path means cleanup removes modState references from
    the correct profile branch instead of assuming every profile is top-level.
    """
    from .vortex_direct import _canonical_game_id

    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    raw = persistent.get("profiles") if isinstance(persistent.get("profiles"), dict) else {}
    wanted = _canonical_game_id(game_id)
    result: list[dict[str, Any]] = []
    for outer_key, value in raw.items():
        if not isinstance(value, dict):
            continue
        profile_game = value.get("gameId") or value.get("game_id")
        if profile_game:
            if _canonical_game_id(profile_game) == wanted:
                result.append({
                    "id": str(value.get("id") or outer_key), "profile": value,
                    "prefix": f"persistent###profiles###{outer_key}",
                })
            continue
        if _canonical_game_id(outer_key) == wanted:
            for nested_key, profile in value.items():
                if isinstance(profile, dict):
                    result.append({
                        "id": str(profile.get("id") or nested_key), "profile": profile,
                        "prefix": f"persistent###profiles###{outer_key}###{nested_key}",
                    })
            continue
        for nested_game_key, nested_profiles in value.items():
            if _canonical_game_id(nested_game_key) != wanted or not isinstance(nested_profiles, dict):
                continue
            for nested_key, profile in nested_profiles.items():
                if isinstance(profile, dict):
                    result.append({
                        "id": str(profile.get("id") or nested_key), "profile": profile,
                        "prefix": f"persistent###profiles###{outer_key}###{nested_game_key}###{nested_key}",
                    })
    return result


def _vortex_game_location(state: dict[str, Any], game_id: str) -> Path | None:
    """Resolve Vortex' registered installation path for the selected game."""
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    game_mode = settings.get("gameMode") if isinstance(settings.get("gameMode"), dict) else {}
    discovered = game_mode.get("discovered") if isinstance(game_mode.get("discovered"), dict) else {}
    entry = next((value for key, value in discovered.items()
                  if str(key).casefold() == str(game_id).casefold() and isinstance(value, dict)), {})
    raw = ""
    if isinstance(entry, dict):
        for field in ("path", "gamePath", "installPath"):
            value = entry.get(field)
            if isinstance(value, str) and value.strip():
                raw = value.strip()
                break
    if not raw:
        return None
    candidate = Path(os.path.expandvars(raw)).expanduser()
    if not candidate.is_absolute():
        # Vortex discovery paths should be absolute. Do not guess a relative
        # game path from the Bridge working directory.
        return None
    return candidate.resolve(strict=False)


def _path_is_same_or_inside(path: Path, parent: Path) -> bool:
    """Case-insensitive path containment suitable for Vortex Windows paths."""
    try:
        child_key = _cleanup_path_key(path)
        parent_key = _cleanup_path_key(parent)
        return child_key == parent_key or child_key.startswith(parent_key.rstrip("\\/") + os.sep)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _collect_vortex_game_data_paths(
    game_data_root: Path, protected_roots: list[Path], *, validate_nested_safety: bool = True,
    stats: dict[str, int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Inventory every selected-game user-data item except protected roots.

    The configured staging root, download root and installed game path are
    preserved even when they are nested below the selected game's Vortex
    user-data directory. Ancestors containing a protected root are traversed
    instead of being moved as a whole. Reparse points and unreadable entries
    stop preview creation rather than being followed or silently skipped.
    """
    root = Path(game_data_root).expanduser().absolute()
    if not root.exists():
        return [], [], []
    if _is_reparse(root):
        raise ValueError(f"Selected Vortex game-data folder is a symbolic link or reparse point: {root}")
    try:
        root = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise OSError(f"Could not resolve selected Vortex game-data folder: {root}: {exc}") from exc

    normalized_protected: list[Path] = []
    for raw in protected_roots:
        candidate = Path(raw).expanduser().absolute()
        try:
            candidate = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Could not safely resolve protected Vortex path: {raw}: {exc}") from exc
        if all(_cleanup_path_key(candidate) != _cleanup_path_key(existing) for existing in normalized_protected):
            normalized_protected.append(candidate)

    # A protected root above the game-data root would protect the entire scan.
    broad_protectors = [item for item in normalized_protected if _path_is_same_or_inside(root, item)]
    if broad_protectors:
        raise ValueError(
            "A protected Vortex folder contains the selected game's user-data root; "
            "the full game-data cleanup cannot be planned safely. Protected path(s): "
            + ", ".join(str(item) for item in broad_protectors)
        )

    delete_entries: list[dict[str, Any]] = []
    keep_entries: list[dict[str, Any]] = []
    delete_paths: list[str] = []
    directories_scanned = 0
    entries_seen = 0
    subtrees_pruned = 0

    def protected_match(path: Path) -> bool:
        return any(_path_is_same_or_inside(path, protected) for protected in normalized_protected)

    def has_protected_descendant(path: Path) -> bool:
        return any(
            _path_is_same_or_inside(protected, path)
            and _cleanup_path_key(protected) != _cleanup_path_key(path)
            for protected in normalized_protected
        )

    if protected_match(root):
        keep_entries.append({
            "key": str(root), "name": str(root), "version": "", "archive": str(root),
            "status": "protected Vortex folder",
        })
        if stats is not None:
            stats.update({"directories_scanned": 0, "entries_seen": 0, "subtrees_pruned": 0})
        return delete_entries, keep_entries, delete_paths

    if has_protected_descendant(root):
        keep_entries.append({
            "key": str(root), "name": root.name or str(root), "version": "",
            "archive": str(root), "status": "container retained because it contains a protected folder",
        })
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as iterator:
                    directories_scanned += 1
                    entries = sorted(list(iterator), key=lambda entry: (entry.name.casefold(), entry.name))
                    entries_seen += len(entries)
            except OSError as exc:
                raise OSError(f"Could not scan Vortex game data: {current}: {exc}") from exc
            for entry in entries:
                child = Path(entry.path)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise OSError(f"Could not inspect Vortex game-data entry: {child}: {exc}") from exc
                is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                    getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                )
                if is_reparse:
                    raise ValueError(
                        f"Vortex game data contains a symbolic link or junction: {child}. "
                        "Resolve it manually before creating a full-game cleanup preview."
                    )
                if protected_match(child):
                    keep_entries.append({
                        "key": str(child), "name": child.name, "version": "",
                        "archive": str(child), "status": "protected folder",
                    })
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if has_protected_descendant(child):
                        keep_entries.append({
                            "key": str(child), "name": child.name, "version": "",
                            "archive": str(child), "status": "container retained to preserve a protected folder",
                        })
                        stack.append(child)
                    else:
                        if validate_nested_safety:
                            nested = _contains_reparse_point(child)
                            if nested is not None:
                                raise ValueError(
                                    f"Vortex game data contains a symbolic link or junction: {nested}. "
                                    "Resolve it manually before creating a full-game cleanup preview."
                                )
                        else:
                            # This directory has no protected descendant. It
                            # remains an opaque atomic Recycle Bin item; do not
                            # enumerate its individual contents.
                            subtrees_pruned += 1
                        delete_entries.append({
                            "key": str(child), "name": child.name, "version": "Game data",
                            "archive": str(child), "profiles": "selected-game user data",
                            "status": "selected-game Vortex data; moved to Recycle Bin",
                        })
                        delete_paths.append(str(child))
                elif stat.S_ISREG(info.st_mode):
                    delete_entries.append({
                        "key": str(child), "name": child.name, "version": "Game data",
                        "archive": str(child), "profiles": "selected-game user data",
                        "status": "selected-game Vortex data; moved to Recycle Bin",
                    })
                    delete_paths.append(str(child))
                else:
                    raise ValueError(f"Unsupported special file in Vortex game data; refusing cleanup: {child}")
    else:
        if validate_nested_safety:
            nested = _contains_reparse_point(root)
            if nested is not None:
                raise ValueError(
                    f"Vortex game data contains a symbolic link or junction: {nested}. "
                    "Resolve it manually before creating a full-game cleanup preview."
                )
        else:
            subtrees_pruned += 1
        delete_entries.append({
            "key": str(root), "name": root.name or str(root), "version": "Game data",
            "archive": str(root), "profiles": "selected-game user data",
            "status": "all selected-game Vortex user data; moved to Recycle Bin",
        })
        delete_paths.append(str(root))

    if stats is not None:
        stats.update({
            "directories_scanned": directories_scanned,
            "entries_seen": entries_seen,
            "subtrees_pruned": subtrees_pruned,
        })
    return delete_entries, keep_entries, delete_paths


def _vortex_profile_save_paths(
    user_data: Path, game_id: str, profile_entries: list[dict[str, Any]],
    protected_roots: list[Path], existing_delete_paths: list[str], *,
    validate_nested_safety: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Find only profile-scoped Vortex save folders, never shared game saves."""
    from .profile_data import resolve_vortex_profile_save_dir

    delete_entries: list[dict[str, Any]] = []
    keep_entries: list[dict[str, Any]] = []
    delete_paths: list[str] = []
    existing_delete = [Path(value) for value in existing_delete_paths]
    for entry in profile_entries:
        profile = entry.get("profile") if isinstance(entry.get("profile"), dict) else {}
        profile_id = str(entry.get("id") or "").strip()
        if not profile_id or profile_id in {".", ".."} or any(ch in profile_id for ch in ("/", "\\", "\0")):
            continue
        profile_dir = user_data / game_id / "profiles" / profile_id
        game_name = str(profile.get("gameName") or profile.get("name") or game_id)
        save_dir = resolve_vortex_profile_save_dir(
            game_id, game_name, profile_id, profile_dir=profile_dir,
        )
        if save_dir is None or not save_dir.exists():
            continue
        if _is_reparse(save_dir):
            raise ValueError(f"Vortex profile save folder is a symbolic link or reparse point: {save_dir}")
        save_dir = save_dir.resolve(strict=True)
        if any(_path_is_same_or_inside(save_dir, protected) for protected in protected_roots):
            keep_entries.append({
                "key": str(save_dir), "name": f"{profile_id} saves", "version": "Protected",
                "archive": str(save_dir), "profiles": str(profile.get("name") or profile_id),
                "status": "inside a protected game/staging/download folder",
            })
            continue
        if any(_path_is_same_or_inside(protected, save_dir) for protected in protected_roots):
            keep_entries.append({
                "key": str(save_dir), "name": f"{profile_id} saves", "version": "Protected",
                "archive": str(save_dir), "profiles": str(profile.get("name") or profile_id),
                "status": "contains a protected folder; not removed",
            })
            continue
        if any(_path_is_same_or_inside(save_dir, planned) for planned in existing_delete):
            continue
        if any(_path_is_same_or_inside(planned, save_dir) for planned in existing_delete):
            # Replace a nested planned path only when the profile save path is
            # its exact intended parent; do not broaden cleanup to a shared root.
            continue
        if validate_nested_safety:
            nested = _contains_reparse_point(save_dir) if save_dir.is_dir() else None
            if nested is not None:
                raise ValueError(f"Vortex profile save folder contains a symbolic link or junction: {nested}")
        delete_entries.append({
            "key": str(save_dir), "name": f"{profile_id} profile saves",
            "version": "Profile data", "archive": str(save_dir),
            "profiles": str(profile.get("name") or profile_id),
            "status": "profile-specific save data; moved to Recycle Bin",
        })
        delete_paths.append(str(save_dir))
    return delete_entries, keep_entries, delete_paths


def _vortex_download_root(state: dict[str, Any], user_data: Path, game_id: str) -> Path | None:
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    downloads = settings.get("downloads") if isinstance(settings.get("downloads"), dict) else {}
    raw = downloads.get("path") or downloads.get("downloadPath")
    if isinstance(raw, str) and raw.strip():
        text = os.path.expandvars(raw.strip().replace("{USERDATA}", str(user_data)).replace("{userData}", str(user_data)))
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = user_data / path
        return path.resolve(strict=False)
    for path in (user_data / "downloads", user_data.parent / "downloads"):
        if path.is_dir() and not _is_reparse(path):
            return path.resolve()
    return None


def _vortex_mod_identity(key: str, record: dict[str, Any], downloads: dict[str, Any]) -> dict[str, str]:
    attributes = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
    archive_id = str(record.get("archiveId") or "")
    download = downloads.get(archive_id) if archive_id and isinstance(downloads.get(archive_id), dict) else {}
    info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
    name = str(record.get("name") or attributes.get("customFileName") or attributes.get("modName") or key)
    version = str(record.get("version") or attributes.get("version") or meta.get("fileVersion") or "")
    archive = str(meta.get("fileName") or download.get("localPath") or record.get("fileName") or "")
    return {"name": name, "version": version, "archive": Path(archive.replace("\\", "/")).name if archive else "", "archive_id": archive_id}



def _vortex_casefold_pop(mapping: dict[str, Any], key: str) -> bool:
    """Remove a dictionary key using Vortex/Windows case-insensitive identity."""
    folded = str(key).casefold()
    removed = False
    for existing in list(mapping):
        if str(existing).casefold() == folded:
            mapping.pop(existing, None)
            removed = True
    return removed


def _scrub_vortex_state_snapshot(state: dict[str, Any], game_id: str) -> tuple[bool, dict[str, int]]:
    """Remove one game's restorable mod/profile state while preserving other games.

    Vortex's full state backups are instance-wide JSON documents. Deleting the
    whole backup directory would also destroy restore points for unrelated
    games, so full-game cleanup selectively scrubs only the requested game.
    Downloads, game discovery, global settings and all other games are retained.
    """
    game_key = str(game_id).casefold()
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    counts = {"mods": 0, "profiles": 0, "deployment": 0, "history": 0, "settings": 0}

    mods = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
    if _vortex_casefold_pop(mods, game_id):
        counts["mods"] += 1

    profiles = persistent.get("profiles") if isinstance(persistent.get("profiles"), dict) else {}
    removed_profile_ids: set[str] = set()
    for profile_key, profile in list(profiles.items()):
        if not isinstance(profile, dict):
            continue
        profile_game = str(profile.get("gameId") or "").casefold()
        if profile_game == game_key:
            removed_profile_ids.add(str(profile_key).casefold())
            profile_id = str(profile.get("id") or "").strip()
            if profile_id:
                removed_profile_ids.add(profile_id.casefold())
            profiles.pop(profile_key, None)
            counts["profiles"] += 1

    deployment = persistent.get("deployment") if isinstance(persistent.get("deployment"), dict) else {}
    for branch_name in ("needToDeploy", "purged"):
        branch = deployment.get(branch_name)
        if isinstance(branch, dict) and _vortex_casefold_pop(branch, game_id):
            counts["deployment"] += 1

    history = persistent.get("history") if isinstance(persistent.get("history"), dict) else {}
    history_stacks = history.get("historyStacks") if isinstance(history.get("historyStacks"), dict) else {}
    mod_history = history_stacks.get("mods")
    if isinstance(mod_history, list):
        retained = [
            item for item in mod_history
            if not (isinstance(item, dict) and str(item.get("gameId") or "").casefold() == game_key)
        ]
        if len(retained) != len(mod_history):
            counts["history"] = len(mod_history) - len(retained)
            history_stacks["mods"] = retained

    profile_settings = settings.get("profiles") if isinstance(settings.get("profiles"), dict) else {}
    last_active = profile_settings.get("lastActiveProfile")
    if isinstance(last_active, dict) and _vortex_casefold_pop(last_active, game_id):
        counts["settings"] += 1
    for current_key in ("activeProfileId", "nextProfileId"):
        current_id = str(profile_settings.get(current_key) or "").casefold()
        if current_id and current_id in removed_profile_ids:
            profile_settings.pop(current_key, None)
            counts["settings"] += 1

    return any(counts.values()), counts


def _scan_vortex_state_backup_snapshots(
    user_data: Path, game_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Find full Vortex state snapshots that contain restorable data for this game."""
    temp_root = Path(user_data) / "temp"
    if not os.path.lexists(temp_root):
        return [], [], []
    if _is_reparse(temp_root):
        raise ValueError(f"Vortex temp folder is a symbolic link or reparse point: {temp_root}")
    if not temp_root.is_dir():
        raise ValueError(f"Vortex temp path is not a directory: {temp_root}")
    backup_dir = temp_root / "state_backups_full"
    if not os.path.lexists(backup_dir):
        return [], [], []
    if _is_reparse(backup_dir):
        raise ValueError(f"Vortex state-backup folder is a symbolic link or reparse point: {backup_dir}")
    if not backup_dir.is_dir():
        raise ValueError(f"Vortex state-backup path is not a directory: {backup_dir}")

    rewrites: list[dict[str, Any]] = []
    keep_entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    try:
        with os.scandir(backup_dir) as iterator:
            entries = sorted(list(iterator), key=lambda entry: (entry.name.casefold(), entry.name))
    except OSError as exc:
        raise OSError(f"Could not scan Vortex state-backup directory {backup_dir}: {exc}") from exc

    for entry in entries:
        if not entry.name.casefold().endswith(".json"):
            continue
        path = Path(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise OSError(f"Could not inspect Vortex state snapshot {path}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise ValueError(f"Vortex state snapshot is a symbolic link or reparse point: {path}")
        if not stat.S_ISREG(info.st_mode):
            continue
        try:
            raw = path.read_bytes()
            payload = json.loads(raw.decode("utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            warnings.append(f"State backup could not be inspected and was left untouched: {path.name} ({exc})")
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("persistent"), dict):
            continue
        changed, counts = _scrub_vortex_state_snapshot(payload, game_id)
        if not changed:
            continue
        digest = hashlib.sha256(raw).hexdigest()
        rewrites.append({
            "path": str(path.resolve()), "sha256": digest,
            "size": int(info.st_size), "mtime_ns": int(info.st_mtime_ns),
            "removed": counts,
        })
        keep_entries.append({
            "key": str(path.resolve()), "name": path.name, "version": "Vortex state backup",
            "archive": str(path.resolve()), "profiles": "other Vortex games preserved",
            "status": "backup retained; selected-game mod/profile/deployment/history state will be removed",
        })
    return rewrites, keep_entries, warnings


def _rewrite_vortex_state_backup_snapshots(
    rewrites: list[dict[str, Any]], game_id: str, logger: logging.Logger,
) -> int:
    """Atomically scrub selected-game data from previously restorable Vortex backups."""
    rewritten = 0
    for item in rewrites:
        path = Path(str(item.get("path") or ""))
        if (not path.name.casefold().endswith(".json")
                or path.parent.name.casefold() != "state_backups_full"
                or path.parent.parent.name.casefold() != "temp"
                or _is_reparse(path.parent.parent)
                or _is_reparse(path.parent)
                or _is_reparse(path)):
            raise ValueError(f"Refusing to rewrite an unsafe Vortex state backup: {path}")
        try:
            raw = path.read_bytes()
            current_hash = hashlib.sha256(raw).hexdigest()
            if current_hash != str(item.get("sha256") or ""):
                raise RuntimeError(f"Vortex state backup changed after preview; create a new cleanup preview: {path}")
            had_bom = raw.startswith(b"\xef\xbb\xbf")
            payload = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(payload, dict) or not isinstance(payload.get("persistent"), dict):
                raise ValueError(f"Vortex state backup no longer has the expected state structure: {path}")
            changed, counts = _scrub_vortex_state_snapshot(payload, game_id)
            if not changed:
                raise RuntimeError(f"Vortex state backup no longer contains the previewed game data: {path}")
            encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            if had_bom:
                encoded = b"\xef\xbb\xbf" + encoded
            temporary_name = ""
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb", delete=False, dir=str(path.parent),
                    prefix=f".{path.name}.mvtb-", suffix=".tmp",
                ) as stream:
                    temporary_name = stream.name
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.chmod(temporary_name, stat.S_IMODE(path.stat().st_mode))
                except OSError:
                    pass
                os.replace(temporary_name, path)
                temporary_name = ""
            finally:
                if temporary_name:
                    try:
                        Path(temporary_name).unlink(missing_ok=True)
                    except OSError:
                        logger.debug("Could not remove temporary Vortex backup rewrite: %s", temporary_name, exc_info=True)
            rewritten += 1
            logger.info(
                "Scrubbed selected-game state from Vortex recovery snapshot while preserving other games: file=%s game=%s removed=%s",
                path, game_id, counts,
            )
        except Exception as exc:
            raise RuntimeError(f"Could not safely scrub selected-game state from Vortex backup {path}: {exc}") from exc
    return rewritten


def _vortex_full_reset_auxiliary_patch(state: dict[str, Any], game_id: str) -> dict[str, Any]:
    """Prepare selected-game deployment/history cleanup without touching other games."""
    patch: dict[str, Any] = {}
    game_key = str(game_id).casefold()
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    deployment = persistent.get("deployment") if isinstance(persistent.get("deployment"), dict) else {}
    deployment_patch: dict[str, Any] = {}
    for branch_name in ("needToDeploy", "purged"):
        branch = deployment.get(branch_name)
        if not isinstance(branch, dict):
            continue
        filtered = {key: value for key, value in branch.items() if str(key).casefold() != game_key}
        if len(filtered) != len(branch):
            deployment_patch[branch_name] = filtered
    if deployment_patch:
        patch.setdefault("persistent", {})["deployment"] = deployment_patch

    history = persistent.get("history") if isinstance(persistent.get("history"), dict) else {}
    history_stacks = history.get("historyStacks") if isinstance(history.get("historyStacks"), dict) else {}
    mod_history = history_stacks.get("mods")
    if isinstance(mod_history, list):
        filtered_history = [
            item for item in mod_history
            if not (isinstance(item, dict) and str(item.get("gameId") or "").casefold() == game_key)
        ]
        if len(filtered_history) != len(mod_history):
            patch.setdefault("persistent", {}).setdefault("history", {}).setdefault("historyStacks", {})["mods"] = filtered_history
    return patch


def _collect_vortex_staging_payload_paths(
    staging_root: Path, known_mod_paths: list[str], *, validate_nested_safety: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Include unregistered/orphaned direct children of the staging root in full reset."""
    root = Path(staging_root).expanduser().absolute()
    if not root.exists():
        return [], [], []
    if _is_reparse(root) or not root.is_dir():
        raise ValueError(f"Vortex staging folder is missing or unsafe: {root}")
    known = {_cleanup_path_key(value) for value in known_mod_paths if value}
    delete_entries: list[dict[str, Any]] = []
    keep_entries: list[dict[str, Any]] = []
    paths: list[str] = []
    try:
        with os.scandir(root) as iterator:
            entries = sorted(list(iterator), key=lambda entry: (entry.name.casefold(), entry.name))
    except OSError as exc:
        raise OSError(f"Could not scan Vortex staging folder {root}: {exc}") from exc
    for entry in entries:
        child = Path(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise OSError(f"Could not inspect Vortex staging payload {child}: {exc}") from exc
        is_reparse = stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
        if is_reparse:
            raise ValueError(f"Vortex staging folder contains a symbolic link or junction: {child}")
        # Keep the root ownership marker so Vortex continues to recognize the
        # configured staging folder after all installed mod payloads are removed.
        if entry.name.casefold() == "__folder_managed_by_vortex":
            keep_entries.append({
                "key": str(child), "name": entry.name, "version": "Protected",
                "archive": str(child), "profiles": "staging root",
                "status": "staging-root ownership marker; preserved",
            })
            continue
        if stat.S_ISDIR(info.st_mode):
            if validate_nested_safety:
                nested = _contains_reparse_point(child)
                if nested is not None:
                    raise ValueError(f"Vortex staging payload contains a symbolic link or junction: {nested}")
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Unsupported special file in Vortex staging folder; refusing cleanup: {child}")
        resolved = str(child.resolve(strict=True))
        paths.append(resolved)
        if _cleanup_path_key(resolved) not in known:
            delete_entries.append({
                "key": resolved, "name": entry.name, "version": "Orphaned staging data",
                "archive": resolved, "profiles": "not represented by a current Vortex mod record",
                "status": "unregistered/orphaned staging payload; moved to Recycle Bin",
            })
    return delete_entries, keep_entries, paths

def _vortex_plan(root: Path, game_id: str, mode: str) -> dict[str, Any]:
    from .vortex_files import resolve_vortex_user_data_folder
    from .vortex_leveldb import load_vortex_cleanup_state
    from .vortex_direct import _resolve_staging_folder
    logger = logging.getLogger("mvtb.cleanup")
    plan_started = time.perf_counter()
    phase_started = plan_started
    phase_timings: list[dict[str, Any]] = []

    def log_phase(phase: str, **counts: Any) -> None:
        nonlocal phase_started
        elapsed = time.perf_counter() - phase_started
        details = " ".join(f"{key}={value}" for key, value in counts.items())
        phase_timings.append({
            "phase": str(phase),
            "elapsed_seconds": round(elapsed, 3),
            "counts": dict(counts),
        })
        logger.info(
            "Vortex cleanup phase timing: phase=%s elapsed=%.3fs%s",
            phase, elapsed, f" {details}" if details else "",
        )
        phase_started = time.perf_counter()

    game_id = str(game_id or "").strip()
    if not game_id or game_id in {".", ".."} or any(char in game_id for char in ("/", "\\", "\0")):
        raise ValueError(f"Unsafe Vortex game ID for cleanup: {game_id!r}")
    root = resolve_vortex_user_data_folder(root)
    if not (root / "state.v2").is_dir():
        raise ValueError(
            "Vortex state.v2 database was not found. Select either the Vortex user-data folder, "
            "the folder containing it, or the state.v2 folder itself. "
            f"Resolved path: {root}"
        )
    state = load_vortex_cleanup_state(root, logger)
    log_phase("leveldb_state_read")
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    mods_root = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
    game_mods = mods_root.get(game_id)
    if not isinstance(game_mods, dict):
        game_mods = next((value for key, value in mods_root.items()
                          if str(key).casefold() == str(game_id).casefold() and isinstance(value, dict)), {})
    downloads_root_state = persistent.get("downloads") if isinstance(persistent.get("downloads"), dict) else {}
    downloads = downloads_root_state.get("files") if isinstance(downloads_root_state.get("files"), dict) else {}
    profile_entries = _vortex_game_profile_entries(state, game_id)
    profiles = {entry["prefix"]: entry["profile"] for entry in profile_entries}
    if not profiles and mode != "all":
        raise ValueError(f"No Vortex profiles were found for game '{game_id}'.")
    try:
        staging_root = _resolve_staging_folder(state, root, game_id)
    except Exception as exc:
        raise ValueError(f"Could not resolve Vortex staging folder for {game_id}: {exc}") from exc
    download_root = _vortex_download_root(state, root, game_id)
    game_location = _vortex_game_location(state, game_id)
    protected_roots = [path for path in (staging_root, download_root, game_location) if path is not None]
    log_phase("profile_and_protected_root_resolution", profiles=len(profile_entries))

    enabled_by_key: dict[str, set[str]] = {}
    member_by_key: dict[str, set[str]] = {}
    for profile_id, profile in profiles.items():
        mod_state = profile.get("modState") if isinstance(profile.get("modState"), dict) else {}
        for key, flag in mod_state.items():
            folded = str(key).casefold()
            member_by_key.setdefault(folded, set()).add(str(profile.get("name") or profile_id))
            enabled = flag is True or (isinstance(flag, dict) and flag.get("enabled") is True)
            if enabled:
                enabled_by_key.setdefault(folded, set()).add(str(profile.get("name") or profile_id))

    all_items: dict[str, dict[str, Any]] = {}
    for key, record in game_mods.items():
        if not isinstance(record, dict):
            continue
        identity = _vortex_mod_identity(str(key), record, downloads)
        folder = staging_root / str(key)
        if folder.exists() and _is_reparse(folder):
            raise ValueError(f"Vortex staging folder is a symbolic link or reparse point: {folder}")
        installed = folder.is_dir() and _inside(folder, staging_root)
        folded = str(key).casefold()
        all_items[folded] = {
            "key": str(key), "name": identity["name"], "version": identity["version"],
            "archive": identity["archive"], "installed": installed,
            "profiles": sorted(member_by_key.get(folded, set()), key=str.casefold),
            "active_profiles": sorted(enabled_by_key.get(folded, set()), key=str.casefold),
            "path": str(folder) if installed else "",
            "archive_id": identity["archive_id"],
            "status": "active in at least one profile" if enabled_by_key.get(folded) else ("installed, disabled in all profiles" if installed else "not installed / staging folder missing"),
        }

    targets: set[str]
    if mode == "uninstalled":
        targets = {key for key, item in all_items.items() if not item["installed"]}
    elif mode == "disabled":
        targets = {key for key, item in all_items.items() if item["installed"] and not item["active_profiles"]}
    elif mode == "all":
        targets = set(all_items)
    else:
        raise ValueError(f"Unknown Vortex cleanup mode: {mode}")
    delete_items = [all_items[key] for key in sorted(targets)]
    keep_items = [item for key, item in sorted(all_items.items()) if key not in targets]
    log_phase("mod_inventory_and_profile_membership", mods=len(all_items), delete=len(delete_items), keep=len(keep_items))

    paths_to_trash: list[str] = [item["path"] for item in delete_items if item.get("path")]
    game_data_delete: list[dict[str, Any]] = []
    game_data_keep: list[dict[str, Any]] = []
    game_data_paths: list[str] = []
    game_data_roots: list[str] = []
    snapshot_rewrites: list[dict[str, Any]] = []
    snapshot_warnings: list[str] = []
    staging_payload_paths: list[str] = []
    full_reset_patch: dict[str, Any] = {}
    if mode == "all":
        game_data_root = (root / str(game_id)).resolve(strict=False)
        game_data_scan_stats: dict[str, int] = {}
        game_data_delete, game_data_keep, game_data_paths = _collect_vortex_game_data_paths(
            game_data_root, protected_roots, validate_nested_safety=False, stats=game_data_scan_stats,
        )
        log_phase(
            "game_data_inventory", delete=len(game_data_delete), keep=len(game_data_keep),
            paths=len(game_data_paths), directories_scanned=game_data_scan_stats.get("directories_scanned", 0),
            entries_seen=game_data_scan_stats.get("entries_seen", 0),
            subtrees_pruned=game_data_scan_stats.get("subtrees_pruned", 0),
        )
        if game_data_root.exists() and not _is_reparse(game_data_root):
            game_data_roots.append(str(game_data_root.resolve()))
        profile_save_delete, profile_save_keep, profile_save_paths = _vortex_profile_save_paths(
            root, game_id, profile_entries, protected_roots,
            [*paths_to_trash, *game_data_paths], validate_nested_safety=False,
        )
        game_data_delete.extend(profile_save_delete)
        game_data_keep.extend(profile_save_keep)
        game_data_paths.extend(profile_save_paths)
        for save_path in profile_save_paths:
            game_data_roots.append(str(Path(save_path).resolve()))
        log_phase("profile_save_inventory", delete=len(profile_save_delete), keep=len(profile_save_keep), paths=len(profile_save_paths))

        staging_delete, staging_keep, staging_payload_paths = _collect_vortex_staging_payload_paths(
            staging_root, [str(item.get("path") or "") for item in delete_items],
            validate_nested_safety=False,
        )
        game_data_delete.extend(staging_delete)
        game_data_keep.extend(staging_keep)
        game_data_paths.extend(staging_payload_paths)
        paths_to_trash.extend(staging_payload_paths)
        log_phase("staging_inventory", delete=len(staging_delete), keep=len(staging_keep), paths=len(staging_payload_paths))

        snapshot_rewrites, snapshot_keep, snapshot_warnings = _scan_vortex_state_backup_snapshots(root, game_id)
        game_data_keep.extend(snapshot_keep)
        log_phase("backup_snapshot_inventory", rewrites=len(snapshot_rewrites), keep=len(snapshot_keep), warnings=len(snapshot_warnings))

        full_reset_patch = _vortex_full_reset_auxiliary_patch(state, game_id)
        paths_to_trash.extend(game_data_paths)
        # Show protected destinations explicitly in the Keep pane. Staging
        # contents are still removed as individual mod payloads; the staging
        # root itself is never queued for deletion.
        for label, path in (("Game installation", game_location),
                            ("Mod staging folder (root preserved)", staging_root),
                            ("Downloads folder (preserved)", download_root)):
            if path is None:
                continue
            game_data_keep.append({
                "key": str(path), "name": label, "version": "Protected",
                "archive": str(path), "profiles": "selected-game cleanup",
                "status": "protected path; never moved to Recycle Bin",
            })

    # Archive files and download state are removed only if the archive is not
    # referenced by another game's mod record and the download row is game-only.
    # The full-game reset (mode=all) deliberately preserves the complete
    # downloads folder and its LevelDB records.
    all_mods_by_game = mods_root if isinstance(mods_root, dict) else {}
    references_by_archive: dict[str, list[str]] = {}
    for other_game, other_records in all_mods_by_game.items():
        if not isinstance(other_records, dict):
            continue
        for other_key, record in other_records.items():
            if isinstance(record, dict) and record.get("archiveId"):
                references_by_archive.setdefault(str(record["archiveId"]), []).append(f"{other_game}/{other_key}")
    delete_prefixes: list[str] = []
    vortex_partial_cleanup: dict[str, dict[str, Any]] = {}
    target_mod_references = {f"{game_id}/{item['key']}".casefold() for item in delete_items}
    for key, item in ((str(item["key"]), item) for item in delete_items):
        archive_id = str(item.get("archive_id") or "")
        mod_prefix = f"persistent###mods###{game_id}###{key}"
        profile_prefixes = [f"{profile_entry['prefix']}###modState###{key}" for profile_entry in profile_entries]
        delete_prefixes.append(mod_prefix)
        delete_prefixes.extend(profile_prefixes)
        vortex_partial_cleanup[key] = {
            "path": str(item.get("path") or ""),
            "mod_prefix": mod_prefix,
            "profile_prefixes": profile_prefixes,
            "archive_id": archive_id,
            "archive_prefix": "",
            "archive_path": "",
        }
        if mode == "all" or not archive_id:
            # Keep original archives, download metadata and the entire configured
            # downloads directory when performing the selected-game reset.
            continue
        references = references_by_archive.get(archive_id, [])
        non_target_references = [reference for reference in references
                                 if reference.casefold() not in target_mod_references]
        if non_target_references:
            continue
        download = downloads.get(archive_id) if isinstance(downloads.get(archive_id), dict) else {}
        game_values = download.get("game") if isinstance(download.get("game"), list) else []
        other_games = [str(value) for value in game_values if str(value).casefold() != str(game_id).casefold()]
        if other_games:
            # Keep multi-game download metadata and archive untouched.
            continue
        archive_prefix = f"persistent###downloads###files###{archive_id}"
        delete_prefixes.append(archive_prefix)
        archive_path = ""
        if download_root is not None:
            local = str(download.get("localPath") or "").strip()
            if local:
                candidate = Path(os.path.expandvars(local)).expanduser()
                if not candidate.is_absolute():
                    candidate = download_root / candidate
                # Another remaining mod can use the same file through its own row.
                used_by_other_mod = any(
                    reference.casefold() not in target_mod_references
                    for other_id, row in downloads.items()
                    if isinstance(row, dict) and str(row.get("localPath") or "").casefold() == local.casefold()
                    for reference in references_by_archive.get(str(other_id), []))
                if not used_by_other_mod and _safe_regular_file(candidate) and _inside(candidate, download_root):
                    archive_path = str(candidate.resolve())
                    paths_to_trash.append(archive_path)
        vortex_partial_cleanup[key]["archive_prefix"] = archive_prefix
        vortex_partial_cleanup[key]["archive_path"] = archive_path

    profile_rules_patch: dict[str, Any] = {}
    profile_rules_source: dict[str, list[Any]] = {}
    # Remove references to deleted mods from the surviving same-game mod rules.
    deleted_keys = {str(all_items[key]["key"]) for key in targets}
    deleted_keys_folded = {key.casefold() for key in deleted_keys}
    for retained_key, record in game_mods.items():
        if str(retained_key) in deleted_keys or not isinstance(record, dict):
            continue
        rules = record.get("rules")
        if not isinstance(rules, list):
            continue
        cleaned: list[Any] = []
        changed = False
        for rule in rules:
            reference = rule.get("reference") if isinstance(rule, dict) else None
            reference_id = reference.get("id") if isinstance(reference, dict) else None
            if reference_id is not None and str(reference_id).casefold() in deleted_keys_folded:
                changed = True
            else:
                cleaned.append(rule)
        if changed:
            profile_rules_source[str(retained_key)] = list(rules)
            profile_rules_patch.setdefault("persistent", {}).setdefault("mods", {}).setdefault(game_id, {}).setdefault(str(retained_key), {})["rules"] = cleaned

    cleanup_warnings = list(snapshot_warnings)
    deployment_manifest = {"status": "not_checked", "path": None, "fileCount": 0}
    if mode == "all" and game_location is not None:
        manifest_started = time.perf_counter()
        try:
            # Delete & Clean never deletes the discovered game installation. For
            # mode=all, the manifest is used only to decide whether to warn the
            # user that Vortex still has deployed files. A per-file existence
            # audit here caused one deployed-file stat plus one staged-file stat
            # for every manifest entry (often hundreds of thousands of slow
            # filesystem operations). The structure inspector validates the
            # manifest shape, relative-path safety and referenced source folders
            # without walking every deployed/staged file.
            from .vortex_direct import inspect_vortex_deployment_manifest_structure
            deployment_manifest = inspect_vortex_deployment_manifest_structure(
                game_location, staging_root, logger,
            )
        except Exception as exc:
            deployment_manifest = {"status": "inspection_failed", "path": None, "fileCount": 0, "error": str(exc)}
            cleanup_warnings.append(
                "The deployed-file manifest could not be inspected. Game installation files are protected; "
                "run Vortex Purge Mods before cleanup if deployed mod files must also be removed."
            )
        manifest_elapsed = time.perf_counter() - manifest_started
        manifest_counts = {
            "verification_level": deployment_manifest.get("verificationLevel", "not_applicable"),
            "manifest_status": deployment_manifest.get("status", "unknown"),
            "manifest_files": int(deployment_manifest.get("fileCount") or 0),
            "sources": int(deployment_manifest.get("sourceCount") or 0),
            "source_folders_checked": int(deployment_manifest.get("sourceFoldersChecked") or 0),
            "per_file_checks": deployment_manifest.get("perFileChecks", "not_applicable"),
        }
        phase_timings.append({
            "phase": "deployment_manifest_inspection",
            "elapsed_seconds": round(manifest_elapsed, 3),
            "counts": manifest_counts,
        })
        logger.info(
            "Vortex cleanup phase timing: phase=deployment_manifest_inspection elapsed=%.3fs "
            "verification_level=%s manifest_status=%s manifest_files=%d sources=%d source_folders_checked=%d "
            "per_file_checks=%s",
            manifest_elapsed,
            manifest_counts["verification_level"], manifest_counts["manifest_status"],
            manifest_counts["manifest_files"], manifest_counts["sources"],
            manifest_counts["source_folders_checked"], manifest_counts["per_file_checks"],
        )
        # Start a fresh interval so the next phase does not double-count the
        # manifest inspection duration in its visible phase breakdown.
        phase_started = time.perf_counter()
        if deployment_manifest.get("status") == "valid" and int(deployment_manifest.get("fileCount") or 0) > 0:
            cleanup_warnings.append(
                f"The game installation contains a Vortex deployment manifest with {int(deployment_manifest.get('fileCount') or 0)} deployed-file entries. "
                "The game folder is protected and those deployed files will remain. Run Vortex Purge Mods before this cleanup if you also want to remove deployed files."
            )
        elif deployment_manifest.get("status") == "invalid":
            cleanup_warnings.append(
                "The Vortex deployment manifest is invalid. The game installation remains protected; "
                "resolve/purge the deployment in Vortex before removing its staging data."
            )
        elif deployment_manifest.get("status") == "not_found":
            cleanup_warnings.append(
                "No Vortex deployment manifest was found. The game installation remains protected; "
                "if this game currently has deployed Vortex mods, run Vortex Purge Mods before cleanup."
            )
    if mode == "all":
        log_phase(
            "deployment_manifest_and_reset_metadata",
            manifest_status=deployment_manifest.get("status", "unknown"),
            manifest_files=deployment_manifest.get("fileCount", 0),
        )

    full_reset_profile_prefixes = [str(entry["prefix"]) for entry in profile_entries]
    full_reset_settings_prefixes: list[str] = []
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    profile_settings = settings.get("profiles") if isinstance(settings.get("profiles"), dict) else {}
    last_active = profile_settings.get("lastActiveProfile") if isinstance(profile_settings.get("lastActiveProfile"), dict) else {}
    for key in last_active:
        if str(key).casefold() == str(game_id).casefold():
            full_reset_settings_prefixes.append(f"settings###profiles###lastActiveProfile###{key}")
    profile_ids = {str(entry.get("id") or "").casefold() for entry in profile_entries}
    for current_key in ("activeProfileId", "nextProfileId"):
        if str(profile_settings.get(current_key) or "").casefold() in profile_ids:
            full_reset_settings_prefixes.append(f"settings###profiles###{current_key}")
    full_reset_aux_prefixes: list[str] = []
    deployment_state = persistent.get("deployment") if isinstance(persistent.get("deployment"), dict) else {}
    for branch_name in ("needToDeploy", "purged"):
        branch = deployment_state.get(branch_name)
        if isinstance(branch, dict):
            for key in branch:
                if str(key).casefold() == str(game_id).casefold():
                    full_reset_aux_prefixes.append(f"persistent###deployment###{branch_name}###{key}")
    full_reset_prefixes = [
        f"persistent###mods###{game_id}", *full_reset_profile_prefixes,
        *full_reset_settings_prefixes, *full_reset_aux_prefixes,
    ]

    from .vortex_direct import _canonical_game_id
    try:
        identity = identity_from_vortex(game_id)
        game_name = identity.display_name or game_id
    except Exception:
        game_name = game_id
    log_phase("plan_metadata_assembly", delete=len(delete_items), keep=len(keep_items))
    plan_total_elapsed = time.perf_counter() - plan_started
    phase_timings.append({"phase": "plan_total", "elapsed_seconds": round(plan_total_elapsed, 3), "counts": {}})
    logger.info("Vortex cleanup phase timing: phase=plan_total elapsed=%.3fs", plan_total_elapsed)
    return {
        "manager": "Vortex", "root": str(root), "game_id": game_id,
        "game_name": game_name, "mode": mode, "scan_phase_timings": phase_timings, "profiles": [
            {"id": entry["id"], "name": str(entry["profile"].get("name") or entry["id"])}
            for entry in profile_entries
        ],
        "keep": keep_items, "delete": delete_items,
        "game_data_delete": game_data_delete, "game_data_keep": game_data_keep,
        "vortex_game_data_paths": sorted(set(game_data_paths), key=str.casefold),
        "vortex_game_data_roots": sorted(set(game_data_roots), key=str.casefold),
        "vortex_protected_paths": [str(path) for path in protected_roots],
        "paths_to_trash": sorted(set(paths_to_trash), key=str.casefold),
        "profile_files": [], "vortex_delete_prefixes": sorted(set(delete_prefixes)),
        "vortex_patch": profile_rules_patch, "staging_root": str(staging_root),
        "download_root": str(download_root) if download_root is not None else "",
        "game_location": str(game_location) if game_location is not None else "",
        "vortex_partial_cleanup": vortex_partial_cleanup,
        "vortex_rules_source": profile_rules_source,
        "vortex_full_reset_patch": full_reset_patch,
        "vortex_snapshot_rewrites": snapshot_rewrites,
        "vortex_staging_payload_paths": sorted(set(staging_payload_paths), key=str.casefold),
        "vortex_deployment_manifest": deployment_manifest,
        "warnings": cleanup_warnings,
        "vortex_full_reset_mod_prefix": f"persistent###mods###{game_id}",
        "vortex_full_reset_profile_prefixes": full_reset_profile_prefixes,
        "vortex_full_reset_settings_prefixes": full_reset_settings_prefixes,
        "vortex_full_reset_profile_ids": sorted(profile_ids),
        "vortex_full_reset_prefixes": sorted(set(full_reset_prefixes)),
        "vortex_full_game_reset": mode == "all",
        "vortex_profiles_reset": mode == "all",
        "vortex_mods_reset_complete": mode == "all",
        "vortex_deleted_download_ids": sorted({
            str(details.get("archive_id")) for details in vortex_partial_cleanup.values()
            if details.get("archive_prefix") and details.get("archive_id")
        }, key=str.casefold),
    }


_DEFAULT_GAMEFOLDER_RULE_TEXT = r"""# MVTB Game-folder cleanup protection list — reviewed vanilla inventory
# IMPORTANT: Only files matching KEEP entries are preserved. Other regular files
# below the selected game folder are cleanup candidates and appear in the preview.
# Built-in entries are limited to known files shipped by the corresponding game depots.
# First-run user settings under Documents\My Games, caches, logs, crash dumps,
# temporary files and mod / script-extender files are intentionally NOT protected.
# Do not add broad *.ini, *.dll, Data/Strings/* or Data/*.bsa protection patterns.
# Some shipped default templates (for example High.ini) are protected because they
# are present in the official depot; user-generated settings are not.
# Format: [game_id|variant], then require= and keep=relative/path or glob entries.
# Every require= file must exist and is automatically protected.
# Paths use forward slashes and are relative to the selected game installation.
# Custom entries are preserved when MVTB upgrades this list; missing built-in keep=
# entries are merged into existing game/store sections without replacing custom rules.

[skyrimse|steam]
require=SkyrimSE.exe
require=steam_api64.dll
keep=SkyrimSE.exe
keep=SkyrimSELauncher.exe
keep=steam_api64.dll
keep=binkw64.dll
keep=bink2w64.dll
keep=High.ini
keep=Low.ini
keep=Medium.ini
keep=Ultra.ini
keep=Skyrim_Default.ini
keep=Skyrim/SkyrimPrefs.ini
keep=Skyrim.ccc
keep=installscript.vdf
keep=Data/Skyrim.esm
keep=Data/Update.esm
keep=Data/Dawnguard.esm
keep=Data/HearthFires.esm
keep=Data/Dragonborn.esm
keep=Data/Skyrim - Animations.bsa
keep=Data/Skyrim - Interface.bsa
keep=Data/Skyrim - Meshes0.bsa
keep=Data/Skyrim - Meshes1.bsa
keep=Data/Skyrim - Misc.bsa
keep=Data/Skyrim - Patch.bsa
keep=Data/Skyrim - Shaders.bsa
keep=Data/Skyrim - Sounds.bsa
keep=Data/Skyrim - Textures0.bsa
keep=Data/Skyrim - Textures1.bsa
keep=Data/Skyrim - Textures2.bsa
keep=Data/Skyrim - Textures3.bsa
keep=Data/Skyrim - Textures4.bsa
keep=Data/Skyrim - Textures5.bsa
keep=Data/Skyrim - Textures6.bsa
keep=Data/Skyrim - Textures7.bsa
keep=Data/Skyrim - Textures8.bsa
keep=Data/Skyrim - Voices_en0.bsa
keep=Data/Skyrim - Voices_de0.bsa
keep=Data/Skyrim - Voices_fr0.bsa
keep=Data/Skyrim - Voices_it0.bsa
keep=Data/Skyrim - Voices_es0.bsa
keep=Data/Skyrim - Voices_ru0.bsa
keep=Data/Skyrim - Voices_pl0.bsa
keep=Data/Skyrim - Voices_jp0.bsa
keep=Data/Dawnguard.bsa
keep=Data/HearthFires.bsa
keep=Data/Dragonborn.bsa
keep=Data/Video/BGS_Logo.bik

[skyrimse|epic]
require=SkyrimSE.exe
require=EOSSDK-Win64-Shipping.dll
keep=SkyrimSE.exe
keep=SkyrimSELauncher.exe
keep=EOSSDK-Win64-Shipping.dll
keep=binkw64.dll
keep=bink2w64.dll
keep=High.ini
keep=Low.ini
keep=Medium.ini
keep=Ultra.ini
keep=Skyrim_Default.ini
keep=Skyrim/SkyrimPrefs.ini
keep=Skyrim.ccc
keep=Data/Skyrim.esm
keep=Data/Update.esm
keep=Data/Dawnguard.esm
keep=Data/HearthFires.esm
keep=Data/Dragonborn.esm
keep=Data/Skyrim - Animations.bsa
keep=Data/Skyrim - Interface.bsa
keep=Data/Skyrim - Meshes0.bsa
keep=Data/Skyrim - Meshes1.bsa
keep=Data/Skyrim - Misc.bsa
keep=Data/Skyrim - Patch.bsa
keep=Data/Skyrim - Shaders.bsa
keep=Data/Skyrim - Sounds.bsa
keep=Data/Skyrim - Textures0.bsa
keep=Data/Skyrim - Textures1.bsa
keep=Data/Skyrim - Textures2.bsa
keep=Data/Skyrim - Textures3.bsa
keep=Data/Skyrim - Textures4.bsa
keep=Data/Skyrim - Textures5.bsa
keep=Data/Skyrim - Textures6.bsa
keep=Data/Skyrim - Textures7.bsa
keep=Data/Skyrim - Textures8.bsa
keep=Data/Skyrim - Voices_en0.bsa
keep=Data/Skyrim - Voices_de0.bsa
keep=Data/Skyrim - Voices_fr0.bsa
keep=Data/Skyrim - Voices_it0.bsa
keep=Data/Skyrim - Voices_es0.bsa
keep=Data/Skyrim - Voices_ru0.bsa
keep=Data/Skyrim - Voices_pl0.bsa
keep=Data/Skyrim - Voices_jp0.bsa
keep=Data/Dawnguard.bsa
keep=Data/HearthFires.bsa
keep=Data/Dragonborn.bsa
keep=Data/Video/BGS_Logo.bik

[skyrimvr|steam]
require=SkyrimVR.exe
require=steam_api64.dll
keep=SkyrimVR.exe
keep=steam_api64.dll
keep=atimgpud.dll
keep=binkw64.dll
# Skyrim.ini is shipped in the official Skyrim VR depot (unlike the user-generated
# Skyrim.ini under Documents\My Games\\Skyrim VR, which is outside this game folder).
keep=Skyrim.ini
keep=Data/Skyrim.esm
keep=Data/Update.esm
keep=Data/Dawnguard.esm
keep=Data/HearthFires.esm
keep=Data/Dragonborn.esm
keep=Data/Skyrim - Animations.bsa
keep=Data/Skyrim - Interface.bsa
keep=Data/Skyrim - Meshes0.bsa
keep=Data/Skyrim - Meshes1.bsa
keep=Data/Skyrim - Misc.bsa
keep=Data/Skyrim - Patch.bsa
keep=Data/Skyrim - Shaders.bsa
keep=Data/Skyrim - Sounds.bsa
keep=Data/Skyrim - Textures0.bsa
keep=Data/Skyrim - Textures1.bsa
keep=Data/Skyrim - Textures2.bsa
keep=Data/Skyrim - Textures3.bsa
keep=Data/Skyrim - Textures4.bsa
keep=Data/Skyrim - Textures5.bsa
keep=Data/Skyrim - Textures6.bsa
keep=Data/Skyrim - Textures7.bsa
keep=Data/Skyrim - Textures8.bsa
keep=Data/Skyrim - Voices_en0.bsa
keep=Data/Dawnguard.bsa
keep=Data/HearthFires.bsa
keep=Data/Dragonborn.bsa
keep=Data/Video/BGS_Logo.bik
keep=Data/Interface/Translate_*.txt
keep=Data/Strings/Skyrim_*.STRINGS
keep=Data/Strings/Skyrim_*.ILSTRINGS
keep=Data/Strings/Skyrim_*.DLSTRINGS
keep=Data/Strings/Dawnguard_*.STRINGS
keep=Data/Strings/Dawnguard_*.ILSTRINGS
keep=Data/Strings/Dawnguard_*.DLSTRINGS
keep=Data/Strings/HearthFires_*.STRINGS
keep=Data/Strings/HearthFires_*.ILSTRINGS
keep=Data/Strings/HearthFires_*.DLSTRINGS
keep=Data/Strings/Dragonborn_*.STRINGS
keep=Data/Strings/Dragonborn_*.ILSTRINGS
keep=Data/Strings/Dragonborn_*.DLSTRINGS
keep=Data/Strings/Update_*.STRINGS
keep=Data/Strings/Update_*.ILSTRINGS
keep=Data/Strings/Update_*.DLSTRINGS
keep=Data/Strings/dragonborn_polish.strings
keep=Data/Strings/dragonborn_polish.ilstrings
keep=Data/Strings/dragonborn_polish.dlstrings

[skyrim|steam]
require=TESV.exe
require=steam_api.dll
keep=TESV.exe
keep=SkyrimLauncher.exe
keep=steam_api.dll
keep=atimgpud.dll
keep=binkw32.dll
keep=high.ini
keep=low.ini
keep=medium.ini
keep=VeryHigh.ini
keep=Skyrim/SkyrimPrefs.ini
keep=installscript.vdf
keep=Data/Skyrim.esm
keep=Data/Update.esm
keep=Data/Update.bsa
keep=Data/Dawnguard.esm
keep=Data/HearthFires.esm
keep=Data/Dragonborn.esm
keep=Data/Skyrim - Animations.bsa
keep=Data/Skyrim - Interface.bsa
keep=Data/Skyrim - Meshes.bsa
keep=Data/Skyrim - Misc.bsa
keep=Data/Skyrim - Shaders.bsa
keep=Data/Skyrim - Sounds.bsa
keep=Data/Skyrim - Textures.bsa
keep=Data/Skyrim - Voices_*.bsa
keep=Data/Dawnguard.bsa
keep=Data/HearthFires.bsa
keep=Data/Dragonborn.bsa
keep=Data/Video/BGS_Logo.bik

[falloutnv|steam]
require=FalloutNV.exe
require=steam_api.dll
keep=FalloutNV.exe
keep=FalloutNVLauncher.exe
keep=steam_api.dll
keep=GDFFalloutNV.dll
keep=atimgpud.dll
keep=binkw32.dll
keep=libvorbis.dll
keep=libvorbisfile.dll
keep=Fallout_default.ini
keep=VeryHigh.ini
keep=high.ini
keep=medium.ini
keep=low.ini
keep=installscript.vdf
keep=Data/FalloutNV.esm
keep=Data/DeadMoney.esm
keep=Data/HonestHearts.esm
keep=Data/OldWorldBlues.esm
keep=Data/LonesomeRoad.esm
keep=Data/GunRunnersArsenal.esm
keep=Data/CaravanPack.esm
keep=Data/ClassicPack.esm
keep=Data/MercenaryPack.esm
keep=Data/TribalPack.esm
keep=Data/Fallout - *.bsa
keep=Data/DeadMoney - *.bsa
keep=Data/HonestHearts - *.bsa
keep=Data/OldWorldBlues - *.bsa
keep=Data/LonesomeRoad - *.bsa

# Add-on protection uses its own category and does not affect game/store detection.
# These are official optional Skyrim SE Anniversary / Creation Club / Marketplace assets.
[addon|skyrimse|anniversary_edition]
name=Skyrim Anniversary Edition / Creation Club / Marketplace
keep=Data/cc*
keep=Data/_ResourcePack.bsa
keep=Data/_ResourcePack.esl
keep=Data/MarketplaceTextures.bsa

# Generated user settings, caches, logs and crash dumps are intentionally not
# protected. Skyrim SE first-run user settings belong under Documents\My Games,
# outside the selected game installation. No wildcard protects arbitrary INI/DLL files.
"""


def _rule_sections_for_upgrade(text: str) -> dict[str, dict[str, Any]]:
    """Parse section metadata used only to add missing built-in keep rules."""
    sections: dict[str, dict[str, Any]] = {}
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().casefold()
            sections.setdefault(current, {"keeps": [], "name": ""})
            continue
        if not current or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().casefold()
        value = value.strip().replace("\\", "/")
        if key == "keep" and value:
            sections[current]["keeps"].append(value)
        elif key == "name" and value:
            sections[current]["name"] = value
    return sections


def _merge_builtin_gamefolder_rules(existing_text: str, default_text: str) -> str:
    """Add current built-in keep patterns while preserving all user-authored rules.

    Existing section identities, require= entries, comments and custom keep rules
    remain unchanged. Only missing keep= patterns from matching built-in sections
    are appended. A missing built-in add-on section is appended as a whole.
    """
    defaults = _rule_sections_for_upgrade(default_text)
    lines = existing_text.splitlines()
    existing_sections = _rule_sections_for_upgrade(existing_text)
    # Add missing patterns in reverse section order so earlier insertion positions
    # cannot invalidate the indices of sections still to process.
    section_headers: dict[str, tuple[int, int]] = {}
    for index, raw in enumerate(lines):
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip().casefold()
            if header in defaults:
                section_headers[header] = (index, len(lines))
    ordered_headers = sorted(section_headers, key=lambda item: section_headers[item][0], reverse=True)
    for header in ordered_headers:
        start_index, _unused = section_headers[header]
        end_index = len(lines)
        for index in range(start_index + 1, len(lines)):
            line = lines[index].strip()
            if line.startswith("[") and line.endswith("]"):
                end_index = index
                break
        existing_keep = {
            value.replace("\\", "/").casefold()
            for value in existing_sections.get(header, {}).get("keeps", [])
        }
        missing = [
            value for value in defaults[header].get("keeps", [])
            if value.replace("\\", "/").casefold() not in existing_keep
        ]
        # For add-on sections also fill in the category label if an older list
        # already had the section but not its display name.
        missing_lines: list[str] = []
        default_name = str(defaults[header].get("name") or "")
        current_name = str(existing_sections.get(header, {}).get("name") or "")
        if header.startswith("addon|") and default_name and not current_name:
            missing_lines.append(f"name={default_name}")
        missing_lines.extend(f"keep={value}" for value in missing)
        if missing_lines:
            insert_at = end_index
            while insert_at > start_index + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines[insert_at:insert_at] = missing_lines
    # Keep custom lists lean: append the add-on section only if it was absent.
    addon_headers = [header for header in defaults if header.startswith("addon|")]
    for header in addon_headers:
        if header not in existing_sections:
            block = [f"[{header}]"]
            name = str(defaults[header].get("name") or "")
            if name:
                block.append(f"name={name}")
            block.extend(f"keep={value}" for value in defaults[header].get("keeps", []))
            if lines and lines[-1].strip():
                lines.append("")
            lines.extend(block)
    result = "\n".join(lines)
    if existing_text.endswith(("\n", "\r")) or not result:
        result += "\n"
    return result


def ensure_gamefolder_rule_file(project_root: str | Path) -> Path:
    """Create or safely upgrade the editable per-game protection list."""
    folder = Path(project_root).expanduser().resolve() / "cleanup_rules"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "gamefolder_protection.txt"
    if not path.exists():
        path.write_text(_DEFAULT_GAMEFOLDER_RULE_TEXT, encoding="utf-8", newline="\n")
    else:
        if not _safe_regular_file(path):
            raise ValueError(f"Game-folder protection list is not a safe regular file: {path}")
        try:
            existing = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Could not read the game-folder protection list: {exc}") from exc
        upgraded = _merge_builtin_gamefolder_rules(existing, _DEFAULT_GAMEFOLDER_RULE_TEXT)
        if upgraded != existing:
            try:
                temporary = path.with_name(path.name + ".tmp")
                temporary.write_text(upgraded, encoding="utf-8", newline="\n")
                os.replace(temporary, path)
            except OSError as exc:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
                raise ValueError(f"Could not update the game-folder protection list: {exc}") from exc
    return path


def _load_gamefolder_rules(path: Path, game_id: str, variant: str) -> tuple[list[str], list[str]]:
    if not _safe_regular_file(path):
        raise ValueError(f"Game-folder protection list is missing or unsafe: {path}")
    wanted = f"{game_id}|{variant}".casefold()
    in_section = False
    found_section = False
    keep: list[str] = []
    required: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Could not read the game-folder protection list: {exc}") from exc
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_section = line[1:-1].strip().casefold() == wanted
            found_section = found_section or in_section
            continue
        if not in_section or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().casefold()
        value = value.strip().replace("\\", "/").lstrip("/")
        if key == "keep" and value:
            keep.append(value)
        elif key == "require" and value:
            required.append(value)
    if not found_section:
        raise ValueError(
            f"No protection-list section [{game_id}|{variant}] exists. No game-folder files will be deleted. "
            f"Add and verify this exact game/store section in {path}."
        )
    if not keep or not required:
        raise ValueError(f"Protection-list section [{game_id}|{variant}] must contain at least one keep= and one require= entry.")
    if any(".." in Path(value).parts or Path(value).is_absolute() for value in keep + required):
        raise ValueError("Protection-list entries may only contain paths relative to the selected game folder.")
    # Required identity files are protected even if a user accidentally omits
    # the corresponding keep= row.
    keep = list(dict.fromkeys([*keep, *required]))
    return keep, required


def _load_gamefolder_addon_rules(path: Path, game_id: str) -> list[dict[str, Any]]:
    """Load named, game-specific add-on protection categories.

    Add-on sections are intentionally independent of store detection and do not
    require every listed file to be present. Each matching keep= pattern protects
    the present file/tree, allowing partial installs and optional DLCs.
    """
    if not _safe_regular_file(path):
        raise ValueError(f"Game-folder protection list is missing or unsafe: {path}")
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Could not read the game-folder protection list: {exc}") from exc

    categories: list[dict[str, Any]] = []
    current_game = ""
    current_id = ""
    current_name = ""
    current_patterns: list[str] = []

    def finish() -> None:
        if current_game.casefold() != str(game_id).casefold() or not current_patterns:
            return
        patterns = list(dict.fromkeys(current_patterns))
        if any(".." in Path(value).parts or Path(value).is_absolute() for value in patterns):
            raise ValueError("Add-on protection entries may only contain paths relative to the selected game folder.")
        label = current_name.strip() or current_id.replace("_", " ").replace("-", " ").title()
        categories.append({"id": current_id, "name": label, "keep_patterns": patterns})

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            finish()
            parts = [part.strip() for part in line[1:-1].split("|")]
            if len(parts) == 3 and parts[0].casefold() == "addon":
                current_game, current_id = parts[1], parts[2]
                current_name = ""
                current_patterns = []
            else:
                current_game = current_id = current_name = ""
                current_patterns = []
            continue
        if not current_game or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().casefold()
        value = value.strip().replace("\\", "/").lstrip("/")
        if key == "name":
            current_name = value
        elif key == "keep" and value:
            current_patterns.append(value)
    finish()
    return categories


def _pattern_matches(relative: str, pattern: str) -> bool:
    candidate = relative.replace("\\", "/").casefold()
    rule = pattern.replace("\\", "/").casefold()
    if fnmatch.fnmatchcase(candidate, rule):
        return True
    if not any(char in rule for char in "*?[") and candidate.startswith(rule.rstrip("/") + "/"):
        return True
    return False


def _pattern_may_match_descendant(relative_directory: str, pattern: str) -> bool:
    """Return whether a protection pattern could match below this directory.

    This is deliberately a conservative prefix test. Literal path rules only
    open the branch leading to the exact protected path. For globs, the static
    prefix before the first wildcard narrows the branch; once that prefix is
    reached, the remaining wildcard may span separators just as the existing
    full-path fnmatch rules do. This avoids opening unrelated mod folders while
    preserving the established matching semantics.
    """
    directory = relative_directory.replace("\\", "/").strip("/").casefold()
    rule = pattern.replace("\\", "/").lstrip("/").casefold()
    if not directory:
        return True
    if not any(char in rule for char in "*?["):
        return rule.startswith(directory.rstrip("/") + "/")

    wildcard_positions = [position for position, char in enumerate(rule) if char in "*?["]
    first_wildcard = min(wildcard_positions) if wildcard_positions else len(rule)
    static_prefix = rule[:first_wildcard]
    slash = static_prefix.rfind("/")
    if slash < 0:
        static_parent = ""
        wildcard_stem = static_prefix
    else:
        static_parent = static_prefix[:slash]
        wildcard_stem = static_prefix[slash + 1:]

    if not static_parent:
        return directory.startswith(wildcard_stem)
    if directory == static_parent or static_parent.startswith(directory + "/"):
        return True
    parent_prefix = static_parent + "/"
    if directory.startswith(parent_prefix):
        remainder = directory[len(parent_prefix):]
        return remainder.startswith(wildcard_stem)
    return False


def _detect_gamefolder_rule_section(
    folder: Path, rules_file: Path,
    *, game_id: str | None = None, variant: str | None = None,
) -> tuple[str, str]:
    """Detect the one protection-list section whose required files match this folder."""
    if not _safe_regular_file(rules_file):
        raise ValueError(f"Game-folder protection list is missing or unsafe: {rules_file}")
    try:
        lines = rules_file.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Could not read the game-folder protection list: {exc}") from exc

    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, [])
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip().casefold() == "require" and value.strip():
            sections[current].append(value.strip().replace("\\", "/").lstrip("/"))

    # Use only the small require= identity set to identify the one game/store
    # section. A recursive inventory is unnecessary for detection; the
    # selected keep rules drive the pruned inventory immediately afterwards.
    matches: list[tuple[str, str]] = []
    for section, required in sections.items():
        parts = [part.strip() for part in section.split("|")]
        if len(parts) != 2 or not required:
            continue
        section_game, section_variant = parts
        if game_id and section_game.casefold() != game_id.casefold():
            continue
        if variant and section_variant.casefold() != variant.casefold():
            continue
        if all(_required_file_exists(folder, pattern) for pattern in required):
            matches.append((section_game, section_variant))

    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(
            "The selected folder could not be matched to exactly one game/store section in the protection list. "
            "Check that the folder is the actual game installation and that its [game_id|variant] section "
            "contains accurate require= entries. Nothing will be deleted."
        )
    choices = ", ".join(f"[{game}|{edition}]" for game, edition in matches)
    raise ValueError(
        "The selected folder matches multiple protection-list sections: " + choices + ". "
        "Make the require= identity files unique for this game/store edition. Nothing will be deleted."
    )



_GAMEFOLDER_DISPLAY_NAMES = {
    "skyrimse": "Skyrim Special Edition",
    "skyrimvr": "Skyrim VR",
    "skyrim": "The Elder Scrolls V: Skyrim",
    "falloutnv": "Fallout: New Vegas",
}


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    unique: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        try:
            path = Path(raw).expanduser()
            key = os.path.normcase(str(path.resolve(strict=False)))
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _windows_registry_values() -> list[tuple[str, Path]]:
    """Return likely install folders from Windows uninstall and App Paths keys.

    This is only a candidate source. Every candidate is validated against the
    exact required-file rules before it can appear in the cleanup UI.
    """
    if os.name != "nt":
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []

    candidates: list[tuple[str, Path]] = []
    hives = [getattr(winreg, "HKEY_CURRENT_USER", None), getattr(winreg, "HKEY_LOCAL_MACHINE", None)]
    hives = [hive for hive in hives if hive is not None]
    access_flags = [getattr(winreg, "KEY_READ", 0x20019)]
    for flag_name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        flag = getattr(winreg, flag_name, 0)
        if flag:
            access_flags.append(getattr(winreg, "KEY_READ", 0x20019) | flag)

    def value(key: Any, name: str = "") -> str:
        try:
            raw, _kind = winreg.QueryValueEx(key, name)
            return str(raw or "").strip()
        except OSError:
            return ""

    def add(raw: str, *, executable_hint: bool = False, source: str = "Windows installed-app registry") -> None:
        text = os.path.expandvars(str(raw or "").strip().strip('"'))
        if not text:
            return
        # DisplayIcon and uninstall commands commonly append arguments or an
        # icon index. Extract a quoted or unquoted executable path first.
        match = re.search(r'(?i)(?:"([^\"]+\.exe)"|([A-Z]:\\[^\"]+?\.exe))', text)
        if match:
            text = match.group(1) or match.group(2) or text
        path = Path(text.rstrip(', ')).expanduser()
        if executable_hint or path.suffix.casefold() == ".exe":
            path = path.parent
        if path.is_dir() and not _is_reparse(path):
            candidates.append((source, path))

    uninstall_key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive in hives:
        for access in access_flags:
            try:
                root_key = winreg.OpenKey(hive, uninstall_key, 0, access)
            except OSError:
                continue
            try:
                index = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(root_key, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        sub_key = winreg.OpenKey(root_key, sub_name, 0, access)
                    except OSError:
                        continue
                    try:
                        add(value(sub_key, "InstallLocation"))
                        add(value(sub_key, "DisplayIcon"), executable_hint=True)
                        add(value(sub_key, "UninstallString"), executable_hint=True)
                    finally:
                        try:
                            winreg.CloseKey(sub_key)
                        except OSError:
                            pass
            finally:
                try:
                    winreg.CloseKey(root_key)
                except OSError:
                    pass

    # App Paths can point directly at a game's executable even when no
    # uninstall InstallLocation has been registered.
    app_paths = r"Software\Microsoft\Windows\CurrentVersion\App Paths"
    executable_names = {
        "SkyrimSE.exe", "SkyrimVR.exe", "TESV.exe", "FalloutNV.exe",
    }
    for hive in hives:
        for access in access_flags:
            for executable in sorted(executable_names):
                try:
                    key = winreg.OpenKey(hive, app_paths + "\\" + executable, 0, access)
                except OSError:
                    continue
                try:
                    add(value(key), executable_hint=True, source="Windows App Paths registry")
                finally:
                    try:
                        winreg.CloseKey(key)
                    except OSError:
                        pass
    return candidates


def _steam_root_candidates() -> list[Path]:
    roots: list[Path] = []
    for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        value = os.environ.get(env_key, "")
        if value:
            roots.append(Path(value) / ("Steam" if env_key != "LOCALAPPDATA" else "Steam"))
    roots.extend((Path("C:/Program Files (x86)/Steam"), Path("C:/Program Files/Steam")))

    if os.name == "nt":
        try:
            import winreg  # type: ignore[import-not-found]
            for hive in (getattr(winreg, "HKEY_CURRENT_USER", None), getattr(winreg, "HKEY_LOCAL_MACHINE", None)):
                if hive is None:
                    continue
                for subkey in (r"Software\Valve\Steam", r"Software\WOW6432Node\Valve\Steam"):
                    try:
                        key = winreg.OpenKey(hive, subkey)
                    except OSError:
                        continue
                    try:
                        for name in ("SteamPath", "InstallPath"):
                            try:
                                raw, _kind = winreg.QueryValueEx(key, name)
                            except OSError:
                                continue
                            if raw:
                                roots.append(Path(os.path.expandvars(str(raw))))
                    finally:
                        try:
                            winreg.CloseKey(key)
                        except OSError:
                            pass
        except ImportError:
            pass
    return _dedupe_paths(roots)


def _steam_library_roots(steam_roots: list[Path]) -> list[Path]:
    libraries: list[Path] = []
    for raw_root in steam_roots:
        root = Path(raw_root)
        libraries.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        try:
            content = vdf.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        # Current Steam VDF format stores a "path" property in each library
        # object. The numeric-value expression covers older libraryfolders.vdf.
        encoded_paths = [m.group(1) for m in re.finditer(r'"path"\s+"((?:[^"\\]|\\.)*)"', content, flags=re.IGNORECASE)]
        encoded_paths.extend(
            m.group(1) for m in re.finditer(r'"\d+"\s+"((?:[A-Za-z]:\\|/)[^"]+)"', content)
        )
        for encoded in encoded_paths:
            decoded = encoded.replace("\\\\", "\\").replace("\\/", "/")
            libraries.append(Path(decoded))
    return _dedupe_paths([path for path in libraries if path.is_dir()])


def _steam_manifest_candidates(steam_roots: list[Path]) -> list[tuple[str, Path]]:
    candidates: list[tuple[str, Path]] = []
    for library in _steam_library_roots(steam_roots):
        steamapps = library / "steamapps"
        try:
            manifests = list(steamapps.glob("appmanifest_*.acf"))
        except OSError:
            continue
        for manifest in manifests:
            try:
                content = manifest.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            match = re.search(r'"installdir"\s+"([^"]+)"', content, flags=re.IGNORECASE)
            if not match:
                continue
            install_dir = match.group(1).strip()
            if not install_dir or ".." in Path(install_dir).parts or Path(install_dir).is_absolute():
                continue
            candidate = steamapps / "common" / install_dir
            if candidate.is_dir() and not _is_reparse(candidate):
                candidates.append((f"Steam-Bibliothek ({library})", candidate))
    return candidates


def _epic_manifest_candidates(manifest_dirs: list[Path]) -> list[tuple[str, Path]]:
    candidates: list[tuple[str, Path]] = []
    for folder in manifest_dirs:
        try:
            manifests = list(folder.glob("*.item"))
        except OSError:
            continue
        for manifest in manifests:
            try:
                data = json.loads(manifest.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            raw = data.get("InstallLocation") or data.get("installLocation")
            if raw:
                candidate = Path(os.path.expandvars(str(raw))).expanduser()
                if candidate.is_dir() and not _is_reparse(candidate):
                    candidates.append(("Epic Games Launcher", candidate))
    return candidates


def _gog_manifest_candidates(manifest_dirs: list[Path]) -> list[tuple[str, Path]]:
    candidates: list[tuple[str, Path]] = []
    path_keys = ("installPath", "install_path", "path", "gamePath", "game_path")
    for folder in manifest_dirs:
        try:
            manifests = list(folder.glob("*.json"))
        except OSError:
            continue
        for manifest in manifests:
            try:
                data = json.loads(manifest.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            for key in path_keys:
                raw = data.get(key)
                if isinstance(raw, str) and raw.strip():
                    candidate = Path(os.path.expandvars(raw.strip())).expanduser()
                    if candidate.is_dir() and not _is_reparse(candidate):
                        candidates.append(("GOG Galaxy", candidate))
                    break
    return candidates


def _xbox_folder_candidates(roots: list[Path]) -> list[tuple[str, Path]]:
    candidates: list[tuple[str, Path]] = []
    for root in roots:
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or _is_reparse(child):
                continue
            candidates.append(("Xbox Games", child))
            content = child / "Content"
            if content.is_dir() and not _is_reparse(content):
                candidates.append(("Xbox Games", content))
    return candidates


def _required_file_exists(folder: Path, pattern: str) -> bool:
    normalized = pattern.replace("\\", "/").lstrip("/")
    if not normalized or ".." in Path(normalized).parts or Path(normalized).is_absolute():
        return False
    try:
        matches = folder.glob(normalized) if any(char in normalized for char in "*?[") else [folder / normalized]
        for candidate in matches:
            if not candidate.is_file() or _is_reparse(candidate) or not _inside(candidate, folder):
                continue
            # Refuse files nested under a junction/symlink, even if resolving
            # the final file would otherwise land back inside the game root.
            parent = candidate.parent
            unsafe_parent = False
            while parent != folder and _inside_lexical(parent, folder):
                if _is_reparse(parent):
                    unsafe_parent = True
                    break
                parent = parent.parent
            if not unsafe_parent:
                return True
    except (OSError, RuntimeError, ValueError):
        return False
    return False


def _match_installed_gamefolder(folder: Path, sections: dict[str, list[str]]) -> tuple[str, str] | None:
    matches: list[tuple[str, str]] = []
    for section, required in sections.items():
        parts = [part.strip() for part in section.split("|")]
        if len(parts) != 2 or not required:
            continue
        if all(_required_file_exists(folder, pattern) for pattern in required):
            matches.append((parts[0], parts[1]))
    return matches[0] if len(matches) == 1 else None


def detect_installed_game_folders(
    rules_file: str | Path,
    *,
    steam_roots: list[Path] | None = None,
    registry_candidates: list[tuple[str, Path]] | None = None,
    epic_manifest_dirs: list[Path] | None = None,
    gog_manifest_dirs: list[Path] | None = None,
    xbox_roots: list[Path] | None = None,
) -> list[dict[str, str]]:
    """Find installed game folders and validate them against the protection list.

    Steam's own library manifests are checked first (including secondary drives).
    Windows installed-app registry entries and launcher manifests are fallbacks.
    The function never guesses a path from a conventional directory alone: a
    candidate must satisfy every ``require=`` file for exactly one rule section.
    Optional candidate-source arguments make discovery deterministic in tests.
    """
    path = Path(rules_file).expanduser()
    if not _safe_regular_file(path):
        return []
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return []
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, [])
            continue
        if current and "=" in line:
            key, value = line.split("=", 1)
            if key.strip().casefold() == "require" and value.strip():
                sections[current].append(value.strip().replace("\\", "/").lstrip("/"))
    sections = {key: values for key, values in sections.items() if values}
    if not sections:
        return []

    if steam_roots is None:
        steam_roots = _steam_root_candidates()
    if registry_candidates is None:
        registry_candidates = _windows_registry_values()
    if epic_manifest_dirs is None:
        program_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
        epic_manifest_dirs = [program_data / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"]
    if gog_manifest_dirs is None:
        program_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
        gog_manifest_dirs = [program_data / "GOG.com" / "Galaxy" / "storage" / "products"]
    if xbox_roots is None:
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        xbox_roots = [program_files / "XboxGames", Path(r"C:\XboxGames")]

    raw_candidates = [
        *_steam_manifest_candidates(list(steam_roots)),
        *(registry_candidates or []),
        *_epic_manifest_candidates(list(epic_manifest_dirs)),
        *_gog_manifest_candidates(list(gog_manifest_dirs)),
        *_xbox_folder_candidates(list(xbox_roots)),
    ]

    merged: dict[str, dict[str, str]] = {}
    for source, raw_folder in raw_candidates:
        try:
            folder = Path(raw_folder).expanduser().resolve(strict=True)
            key = os.path.normcase(str(folder))
            if not folder.is_dir() or _is_reparse(Path(raw_folder)):
                continue
            match = _match_installed_gamefolder(folder, sections)
            if not match:
                continue
            game_id, variant = match
            display = _GAMEFOLDER_DISPLAY_NAMES.get(
                game_id.casefold(), game_id.replace("_", " ").replace("-", " ").title()
            )
            item = merged.setdefault(key, {
                "path": str(folder), "game_id": game_id, "game_name": display,
                "variant": variant, "source": source,
            })
            if source not in item["source"].split("; "):
                item["source"] += "; " + source
        except (OSError, RuntimeError, ValueError):
            continue

    def sort_key(item: dict[str, str]) -> tuple[int, str, str, str]:
        source = item["source"].casefold()
        source_rank = 0 if "steam-bibliothek" in source else 1
        return (source_rank, item["game_name"].casefold(), item["variant"].casefold(), item["path"].casefold())

    return sorted(merged.values(), key=sort_key)

def _mark_blocked_ancestors(path: Path, root: Path, blocked: set[Path]) -> None:
    current = path
    while True:
        blocked.add(current)
        if current == root:
            return
        parent = current.parent
        if parent == current or not _inside_lexical(parent, root):
            return
        current = parent


def _inside_lexical(path: Path, parent: Path) -> bool:
    """Containment check without resolving every file through the filesystem."""
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _scan_gamefolder_protected(
    folder: Path, keep_patterns: list[str], *, stats: dict[str, int] | None = None,
) -> tuple[list[tuple[Path, str]], list[Path], set[Path], str, list[str], set[Path], set[Path], dict[str, str]]:
    """Scan only paths that can contain protected files.

    Every directory entry in an inspected parent is identified with a
    no-follow stat. A child directory that matches a protection rule is kept
    as one protected folder; a child with no possible protected descendant is
    retained as one opaque delete candidate. Only ancestors of protection
    paths are opened recursively. This keeps the preview compact and avoids
    enumerating every file below unprotected mod folders.
    """
    import hashlib

    files: list[tuple[Path, str]] = []
    directories: list[Path] = []
    blocked_dirs: set[Path] = set()
    issues: list[str] = []
    opaque_directories: set[Path] = set()
    protected_directories: set[Path] = set()
    # A compact no-follow inventory is retained for safe stale-preview
    # reconciliation. It lets execution distinguish only-disappeared planned
    # delete roots from unrelated changes elsewhere in the game folder.
    scan_manifest: dict[str, str] = {}
    directories_scanned = 0
    entries_seen = 0
    digest = hashlib.sha256()
    stack = [folder]

    def add(value: str) -> None:
        digest.update(value.encode("utf-8", errors="replace"))
        digest.update(b"\0")

    try:
        root_info = folder.stat(follow_symlinks=False)
        root_is_reparse = stat.S_ISLNK(root_info.st_mode) or bool(
            int(getattr(root_info, "st_file_attributes", 0) or 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
        if root_is_reparse or not stat.S_ISDIR(root_info.st_mode):
            raise ValueError(f"Selected game folder is not a safe directory: {folder}")
        add(f"ROOT:{stat.S_IFMT(root_info.st_mode)}:{int(root_is_reparse)}")
        scan_manifest["."] = f"ROOT:{stat.S_IFMT(root_info.st_mode)}:{int(root_is_reparse)}"
    except OSError as exc:
        raise ValueError(f"Could not inspect selected game folder: {folder}: {exc}") from exc

    normalized_patterns = list(dict.fromkeys(
        pattern.replace("\\", "/").lstrip("/") for pattern in keep_patterns if pattern
    ))

    while stack:
        current = stack.pop()
        current_relative = current.relative_to(folder).as_posix() if current != folder else "."
        add(f"SCAN_DIR:{current_relative}")
        try:
            with os.scandir(current) as iterator:
                directories_scanned += 1
                entries = sorted(list(iterator), key=lambda entry: (entry.name.casefold(), entry.name))
                entries_seen += len(entries)
        except OSError as exc:
            issues.append(f"{current_relative}:directory-unreadable:{type(exc).__name__}")
            _mark_blocked_ancestors(current, folder, blocked_dirs)
            add(f"{current_relative}:directory-unreadable")
            scan_manifest[current_relative.casefold()] = "UNREADABLE_DIRECTORY"
            continue

        for entry in entries:
            entry_path = Path(entry.path)
            relative = entry_path.relative_to(folder).as_posix()
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                issues.append(f"{relative}:unreadable:{type(exc).__name__}")
                _mark_blocked_ancestors(current, folder, blocked_dirs)
                add(f"{relative}:unreadable")
                scan_manifest[relative.casefold()] = "UNREADABLE_ENTRY"
                continue

            attributes = int(getattr(info, "st_file_attributes", 0) or 0)
            is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            )
            if is_reparse:
                issues.append(f"{relative}:reparse")
                _mark_blocked_ancestors(current, folder, blocked_dirs)
                add(f"{relative}:REPARSE:{stat.S_IFMT(info.st_mode)}")
                scan_manifest[relative.casefold()] = f"REPARSE:{stat.S_IFMT(info.st_mode)}"
                continue

            if stat.S_ISDIR(info.st_mode):
                directories.append(entry_path)
                matched_rules = [
                    pattern for pattern in normalized_patterns
                    if _pattern_matches(relative, pattern)
                ]
                if matched_rules:
                    # The directory itself matches a keep rule. Preserve it
                    # without listing its contents as separate keep entries.
                    protected_directories.add(entry_path)
                    _mark_blocked_ancestors(entry_path, folder, blocked_dirs)
                    add(f"{relative}:PROTECTED_DIR")
                    scan_manifest[relative.casefold()] = "DIRECTORY:PROTECTED"
                elif any(
                    _pattern_may_match_descendant(relative, pattern)
                    for pattern in normalized_patterns
                ):
                    # A rule points deeper into this branch; inspect only this
                    # ancestor and continue following the matching path.
                    add(f"{relative}:BRANCH_DIR")
                    scan_manifest[relative.casefold()] = "DIRECTORY:BRANCH"
                    stack.append(entry_path)
                else:
                    # No rule can match anywhere below this branch. The whole
                    # directory is a single delete candidate; its descendants
                    # are intentionally not enumerated or fingerprinted.
                    opaque_directories.add(entry_path)
                    add(f"{relative}:OPAQUE_DIR")
                    scan_manifest[relative.casefold()] = "DIRECTORY:OPAQUE"
            elif stat.S_ISREG(info.st_mode):
                files.append((entry_path, relative))
                add(f"{relative}:FILE:{info.st_size}:{info.st_mtime_ns}")
                scan_manifest[relative.casefold()] = f"FILE:{info.st_size}:{info.st_mtime_ns}"
            else:
                issues.append(f"{relative}:non-regular-entry")
                _mark_blocked_ancestors(current, folder, blocked_dirs)
                add(f"{relative}:OTHER:{stat.S_IFMT(info.st_mode)}:{info.st_size}:{info.st_mtime_ns}")
                scan_manifest[relative.casefold()] = (
                    f"OTHER:{stat.S_IFMT(info.st_mode)}:{info.st_size}:{info.st_mtime_ns}"
                )

    files.sort(key=lambda row: row[1].casefold())
    directories.sort(key=lambda path: (len(path.parts), str(path).casefold()))
    if stats is not None:
        stats.update({
            "directories_scanned": directories_scanned,
            "entries_seen": entries_seen,
            "subtrees_pruned": len(opaque_directories),
            "protected_directories": len(protected_directories),
            "files_seen": len(files),
            "safety_issues": len(issues),
        })
    return (
        files, directories, blocked_dirs, digest.hexdigest(),
        sorted(issues, key=str.casefold), opaque_directories, protected_directories, scan_manifest,
    )


def _group_gamefolder_delete_paths(
    folder: Path,
    file_entries: list[tuple[Path, str]],
    directories: list[Path],
    blocked_dirs: set[Path],
    delete_relatives: set[str],
    *, opaque_directories: set[Path] | None = None,
    protected_directories: set[Path] | None = None,
) -> tuple[list[str], list[str]]:
    """Collapse deletable trees and collect already-empty safe directories.

    Empty directories are included even when they contain no regular files.
    Opaque directories contribute one whole-tree sentinel instead of their
    descendant files. Protected directories contribute a keep sentinel so
    their ancestors cannot be selected. Reparse/unreadable entries block the
    containing tree, so this never follows or removes an inspected unsafe entry.
    """
    totals: dict[Path, int] = {}
    deletable: dict[Path, int] = {}
    for file_path, relative in file_entries:
        is_delete = relative.casefold() in delete_relatives
        parent = file_path.parent
        while parent != folder and _inside_lexical(parent, folder):
            totals[parent] = totals.get(parent, 0) + 1
            if is_delete:
                deletable[parent] = deletable.get(parent, 0) + 1
            parent = parent.parent

    for opaque in opaque_directories or set():
        parent = opaque
        while parent != folder and _inside_lexical(parent, folder):
            totals[parent] = totals.get(parent, 0) + 1
            deletable[parent] = deletable.get(parent, 0) + 1
            parent = parent.parent

    for protected in protected_directories or set():
        parent = protected
        while parent != folder and _inside_lexical(parent, folder):
            totals[parent] = totals.get(parent, 0) + 1
            parent = parent.parent

    candidates = [
        path for path in directories
        if path not in blocked_dirs
        and (
            totals.get(path, 0) == 0
            or totals.get(path, 0) == deletable.get(path, 0)
        )
    ]
    selected: list[Path] = []
    selected_set: set[Path] = set()
    for candidate in candidates:
        ancestor = candidate.parent
        covered = False
        while ancestor != folder and _inside_lexical(ancestor, folder):
            if ancestor in selected_set:
                covered = True
                break
            ancestor = ancestor.parent
        if covered:
            continue
        selected.append(candidate)
        selected_set.add(candidate)

    empty_directories = [path for path in selected if totals.get(path, 0) == 0]
    result: list[str] = [str(path) for path in selected]
    for file_path, relative in file_entries:
        if relative.casefold() not in delete_relatives:
            continue
        ancestor = file_path.parent
        covered = False
        while ancestor != folder and _inside_lexical(ancestor, folder):
            if ancestor in selected_set:
                covered = True
                break
            ancestor = ancestor.parent
        if not covered:
            result.append(str(file_path))
    return (
        sorted(set(result), key=str.casefold),
        sorted((str(path) for path in empty_directories), key=str.casefold),
    )


def _gamefolder_plan(
    game_id: str | None, variant: str | None, game_folder: Path, rules_file: Path,
) -> dict[str, Any]:
    raw_folder = Path(game_folder).expanduser().absolute()
    if _is_reparse(raw_folder):
        raise ValueError(f"Selected game folder is a symbolic link or reparse point: {raw_folder}")
    folder = raw_folder.resolve()
    if not folder.is_dir():
        raise ValueError(f"Selected game folder does not exist or is unsafe: {folder}")

    # Determine the exact protection section using only its require= identity
    # files. Do not recursively inventory the installation just to identify
    # the game/store: the keep= rules below determine which branches are opened.
    if not game_id or not variant:
        detected_game, detected_variant = _detect_gamefolder_rule_section(
            folder, Path(rules_file), game_id=game_id, variant=variant,
        )
        game_id = game_id or detected_game
        variant = variant or detected_variant
    if not game_id or not variant:
        raise ValueError("Could not determine the game and store edition from the selected game folder.")

    keep_patterns, required_patterns = _load_gamefolder_rules(rules_file, game_id, variant)
    addon_categories = _load_gamefolder_addon_rules(rules_file, game_id)
    addon_pattern_rows = [
        (str(category["name"]), pattern)
        for category in addon_categories
        for pattern in category["keep_patterns"]
    ]
    all_keep_patterns = list(dict.fromkeys([
        *keep_patterns, *(pattern for _category, pattern in addon_pattern_rows),
    ]))
    scan_stats: dict[str, int] = {}
    scan_started = time.perf_counter()
    (
        file_entries, directories, blocked_dirs, scan_fingerprint, scan_issues,
        opaque_directories, protected_directories, scan_manifest,
    ) = _scan_gamefolder_protected(folder, all_keep_patterns, stats=scan_stats)
    scan_elapsed = time.perf_counter() - scan_started
    logging.getLogger("mvtb.cleanup").info(
        "Cleanup scan phase timing: phase=gamefolder_protected_inventory elapsed=%.3fs "
        "directories_scanned=%d entries_seen=%d files_seen=%d subtrees_pruned=%d "
        "protected_directories=%d safety_issues=%d protection_patterns=%d",
        scan_elapsed,
        scan_stats.get("directories_scanned", 0),
        scan_stats.get("entries_seen", 0),
        scan_stats.get("files_seen", 0),
        scan_stats.get("subtrees_pruned", 0),
        scan_stats.get("protected_directories", 0),
        scan_stats.get("safety_issues", 0),
        len(all_keep_patterns),
    )
    # Required identity files are separately verified without expanding
    # unrelated subtrees, including when a directory-level keep rule applies.
    missing = [pattern for pattern in required_patterns if not _required_file_exists(folder, pattern)]

    if not game_id or not variant:
        raise ValueError("Could not determine the game and store edition from the selected game folder.")
    if missing:
        raise ValueError(
            "The selected folder does not match the protection list; required game files were not found: "
            + ", ".join(missing) + ". Nothing will be deleted."
        )

    keep_relatives: set[str] = set()
    delete_relatives: set[str] = set()
    for _candidate, relative in file_entries:
        folded = relative.casefold()
        if any(_pattern_matches(relative, pattern) for pattern in all_keep_patterns):
            keep_relatives.add(folded)
        else:
            delete_relatives.add(folded)

    # A folder matching a keep pattern is preserved as a single tree. Its
    # ancestors are retained as containers, and Vortex ownership markers in
    # those containers remain protected just as they did in the old file list.
    kept_payload_directories: set[Path] = set()
    for file_path, relative in file_entries:
        if relative.casefold() not in keep_relatives:
            continue
        parent = file_path.parent
        while parent != folder and _inside_lexical(parent, folder):
            kept_payload_directories.add(parent)
            parent = parent.parent
    for protected_dir in protected_directories:
        parent = protected_dir
        while parent != folder and _inside_lexical(parent, folder):
            kept_payload_directories.add(parent)
            parent = parent.parent

    marker_name = "__folder_managed_by_vortex"
    for file_path, relative in file_entries:
        folded = relative.casefold()
        if file_path.name.casefold() != marker_name or folded in keep_relatives:
            continue
        if file_path.parent in kept_payload_directories:
            keep_relatives.add(folded)
            delete_relatives.discard(folded)

    delete_paths, empty_directory_paths = _group_gamefolder_delete_paths(
        folder, file_entries, directories, blocked_dirs, delete_relatives,
        opaque_directories=opaque_directories,
        protected_directories=protected_directories,
    )

    try:
        display_name = identity_from_vortex(game_id).display_name or game_id
    except Exception:
        display_name = game_id
    try:
        rules_fingerprint = hashlib.sha256(rules_file.read_bytes()).hexdigest()
    except OSError as exc:
        raise ValueError(f"Could not read the selected game-folder protection list: {rules_file}: {exc}") from exc

    keep_entries: list[dict[str, Any]] = []
    keep_entry_names: set[str] = set()
    delete_entries: list[dict[str, Any]] = []
    for file_path, relative in file_entries:
        folded = relative.casefold()
        if folded not in keep_relatives:
            continue
        matching_addons = list(dict.fromkeys(
            category for category, pattern in addon_pattern_rows
            if _pattern_matches(relative, pattern)
        ))
        if file_path.name.casefold() == marker_name:
            status = "required Vortex folder marker"
        elif matching_addons:
            status = "protected add-on: " + ", ".join(matching_addons)
        else:
            status = "protected by rules file"
        keep_entries.append({
            "key": relative, "name": relative, "version": "", "archive": "",
            "status": status,
            "category": matching_addons[0] if matching_addons else "Game files",
        })
        keep_entry_names.add(relative.casefold())

    # Explicitly protected directories and their retained container ancestors
    # appear once in the Keep pane rather than expanding into every child file.
    for protected_dir in sorted(protected_directories, key=lambda path: (len(path.parts), str(path).casefold())):
        relative = protected_dir.relative_to(folder).as_posix()
        matching_addons = list(dict.fromkeys(
            category for category, pattern in addon_pattern_rows
            if _pattern_matches(relative, pattern)
        ))
        keep_entries.append({
            "key": relative, "name": relative, "version": "Protected folder", "archive": "",
            "status": "protected add-on folder: " + ", ".join(matching_addons)
            if matching_addons else "protected folder by rules file",
            "category": matching_addons[0] if matching_addons else "Game files",
        })
        keep_entry_names.add(relative.casefold())

    for retained_dir in sorted(kept_payload_directories - protected_directories,
                               key=lambda path: (len(path.parts), str(path).casefold())):
        relative = retained_dir.relative_to(folder).as_posix()
        if relative.casefold() in keep_entry_names:
            continue
        keep_entries.append({
            "key": relative, "name": relative, "version": "Container", "archive": "",
            "status": "container retained because it contains protected content",
            "category": "Game files",
        })
        keep_entry_names.add(relative.casefold())

    empty_directory_set = {str(Path(raw)) for raw in empty_directory_paths}
    for raw_path in delete_paths:
        path = Path(raw_path)
        relative = path.relative_to(folder).as_posix()
        try:
            info = path.lstat()
        except OSError:
            info = None
        if info is not None and stat.S_ISDIR(info.st_mode):
            status = "empty directory" if str(path) in empty_directory_set else "unprotected directory tree; moved as one item"
        elif path.name.casefold() == marker_name:
            status = "orphaned Vortex marker"
        else:
            status = "not present in protection list"
        delete_entries.append({
            "key": relative, "name": relative, "version": "", "archive": "",
            "status": status,
        })

    return {
        "manager": "GameFolder", "root": str(folder), "game_id": game_id,
        "game_name": display_name, "variant": variant, "mode": "gamefolder",
        "keep": keep_entries, "delete": delete_entries,
        "paths_to_trash": delete_paths, "profile_files": [],
        "vortex_delete_prefixes": [], "vortex_patch": {},
        "rules_file": str(rules_file), "required_patterns": required_patterns,
        "rules_fingerprint": rules_fingerprint,
        "keep_patterns": all_keep_patterns, "base_game_keep_patterns": keep_patterns,
        "addon_categories": addon_categories,
        "scan_fingerprint": scan_fingerprint,
        "scan_stats": scan_stats,
        "scan_safety_issues": scan_issues,
        # Kept outside the stable plan metadata at build time; execution uses
        # it only to prove that a stale preview differs solely because an
        # already-approved delete root disappeared.
        "_scan_manifest": scan_manifest,
        "empty_directory_paths": empty_directory_paths,
        "vortex_marker_paths": [
            relative for _path, relative in file_entries
            if _path.name.casefold() == marker_name and relative.casefold() in delete_relatives
        ],
    }

def _plan_fingerprint(plan: dict[str, Any], stats: dict[str, int] | None = None) -> str:
    """Fingerprint selection metadata and payload once, recording nested unsafe entries."""
    import hashlib

    digest = hashlib.sha256()
    safety_issues: list[str] = []
    scanned_directories = 0
    scanned_entries = 0
    payload_paths = len(plan.get("paths_to_trash", []))

    def add(value: str) -> None:
        digest.update(value.encode("utf-8", errors="replace"))
        digest.update(b"\0")

    stable = {
        key: plan.get(key)
        for key in (
            "manager", "root", "game_id", "mode", "profiles", "keep", "delete",
            "game_data_delete", "game_data_keep", "vortex_game_data_paths",
            "vortex_game_data_roots", "vortex_protected_paths",
            "vortex_snapshot_rewrites", "vortex_staging_payload_paths", "vortex_deployment_manifest",
            "vortex_full_reset_patch", "vortex_delete_prefixes", "vortex_patch", "vortex_partial_cleanup",
            "vortex_rules_source", "vortex_archive_cleanup", "vortex_deleted_download_ids", "warnings", "gamefolder",
            "staging_root", "download_root", "game_location",
            "vortex_full_reset_prefixes", "vortex_full_reset_profile_ids",
            "vortex_full_reset_profile_prefixes", "vortex_full_reset_settings_prefixes",
            "vortex_full_game_reset", "vortex_forget_game", "vortex_forget_game_path",
            "vortex_forget_game_delete_prefixes", "vortex_forget_game_patch",
            "vortex_forget_game_profile_ids", "vortex_forget_game_staging_missing",
            "vortex_game_category_inventory", "vortex_game_category_payload_inventory",
            "vortex_game_category_required_paths", "vortex_game_category_registered_mods",
            "vortex_game_category_profile_count", "vortex_game_category_total_files",
            "vortex_game_category_total_folders", "vortex_game_category_total_bytes",
            "vortex_game_category_deployment_purge", "vortex_game_category_manifest_path",
            "vortex_forget_game_discovered_present", "vortex_forget_game_hidden_present",
            "vortex_forget_game_purge_skipped",
            "mo2_game_category", "mo2_game_category_roots", "mo2_game_category_payload_inventory",
            "mo2_game_category_inventory", "mo2_game_category_mod_count",
            "mo2_game_category_profile_count", "mo2_download_root",
        )
        if key in plan
    }
    # Deployment planning records detailed wall-clock measurements for the UI.
    # Those values are expected to differ when the approved plan is rebuilt
    # immediately before execution, even when the manifest and every relevant
    # source/target file identity are unchanged. Keep all semantic purge data
    # (especially its manifest/content fingerprint) but omit runtime timings
    # from the safety fingerprint so a timing-only difference cannot reject
    # the user's approved game-category deletion.
    deployment_purge = stable.get("vortex_game_category_deployment_purge")
    if isinstance(deployment_purge, dict):
        deployment_purge = dict(deployment_purge)
        deployment_purge.pop("phase_timings", None)
        stable["vortex_game_category_deployment_purge"] = deployment_purge

    add(json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")))

    for entry in plan.get("profile_files", []):
        path = Path(str(entry.get("path") or ""))
        add(f"profile:{path}")
        try:
            raw = path.read_bytes()
            add(hashlib.sha256(raw).hexdigest())
            info = path.stat()
            add(f"{info.st_size}:{info.st_mtime_ns}")
        except OSError:
            add("profile-missing-or-unreadable")

    for snapshot in plan.get("vortex_snapshot_rewrites", []):
        if not isinstance(snapshot, dict):
            continue
        path = Path(str(snapshot.get("path") or ""))
        add(f"vortex-state-snapshot:{path}")
        try:
            raw = path.read_bytes()
            add(hashlib.sha256(raw).hexdigest())
            info = path.stat()
            add(f"{info.st_size}:{info.st_mtime_ns}")
        except OSError:
            add("vortex-state-snapshot-missing-or-unreadable")

    gamefolder = plan.get("gamefolder") if isinstance(plan.get("gamefolder"), dict) else None
    if gamefolder:
        rules_path = Path(str(gamefolder.get("rules_file") or ""))
        add(f"rules:{rules_path}")
        try:
            add(hashlib.sha256(rules_path.read_bytes()).hexdigest())
        except OSError:
            add("rules-missing-or-unreadable")

    gamefolder_root = Path(str(gamefolder.get("root"))) if gamefolder and gamefolder.get("root") else None
    # In a Vortex full-game reset every path in paths_to_trash is an explicitly
    # selected atomic payload root: a mod staging folder, an unprotected
    # game-data subtree, a profile-save folder, or an individual file. The
    # inventory phase has already pruned protected ancestors and selected the
    # smallest safe roots. Walking every descendant here defeats that design:
    # it re-lists potentially millions of files even though the entire root is
    # moved to the Recycle Bin as one filesystem item. For these atomic roots,
    # only lstat the root itself; never resolve or enumerate descendants.
    atomic_vortex_all = (
        str(plan.get("manager") or "").casefold() == "vortex"
        and str(plan.get("mode") or "").casefold() == "all"
        and bool(plan.get("vortex_full_game_reset"))
    )
    atomic_vortex_forget_game_roots = {
        _cleanup_path_key(value)
        for value in plan.get("vortex_game_category_required_paths", []) if value
    } if str(plan.get("manager") or "").casefold() == "vortex" and bool(plan.get("vortex_game_category")) else set()
    atomic_mo2_category_roots = {
        _cleanup_path_key(value)
        for value in plan.get("mo2_game_category_roots", []) if value
    } if str(plan.get("manager") or "").casefold() == "mo2" and bool(plan.get("mo2_game_category")) else set()
    atomic_directories = 0
    for raw_path in sorted((str(p) for p in plan.get("paths_to_trash", [])), key=str.casefold):
        path = Path(raw_path)
        add(f"payload:{path}")
        # Game-folder tree metadata was captured during its single scandir pass.
        if gamefolder_root is not None and _inside_lexical(path, gamefolder_root):
            continue
        try:
            info = path.lstat()
            is_root_reparse = stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            )
            is_mo2_atomic_category_root = (
                _cleanup_path_key(path) in atomic_mo2_category_roots
                and stat.S_ISDIR(info.st_mode)
            )
            if is_mo2_atomic_category_root:
                # MO2 category roots are deliberately treated as atomic
                # delete targets. Ignore directory mtime-only changes here;
                # the recursive inventory above verifies entry paths/types,
                # sizes and regular-file mtimes.
                add(f"{info.st_mode}:mo2-category-directory-root")
            else:
                add(f"{info.st_mode}:{info.st_size}:{info.st_mtime_ns}")
            if is_root_reparse:
                safety_issues.append(f"{path}:reparse")
                add("payload-root-reparse")
                continue
            if stat.S_ISDIR(info.st_mode):
                if (atomic_vortex_all or _cleanup_path_key(path) in atomic_vortex_forget_game_roots
                        or _cleanup_path_key(path) in atomic_mo2_category_roots):
                    # Category roots were inventoried once during preview.
                    # Re-listing huge trees here would add a second expensive pass.
                    atomic_directories += 1
                    add("atomic-directory-root")
                    continue
                stack = [(path, "")]
                while stack:
                    current, relative_parent = stack.pop()
                    try:
                        with os.scandir(current) as entries:
                            scanned_directories += 1
                            records = []
                            for entry in entries:
                                scanned_entries += 1
                                relative = f"{relative_parent}/{entry.name}".lstrip("/")
                                try:
                                    child_info = entry.stat(follow_symlinks=False)
                                    records.append((entry.name.casefold(), entry.name, relative, entry.path, child_info))
                                except OSError:
                                    safety_issues.append(f"{path / relative}:unreadable")
                                    records.append((entry.name.casefold(), entry.name, relative, entry.path, None))
                            for _folded, _name, relative, entry_path, child_info in sorted(records, key=lambda row: (row[0], row[1])):
                                if child_info is None:
                                    add(f"{relative}:missing-or-unreadable")
                                    continue
                                is_reparse = stat.S_ISLNK(child_info.st_mode) or bool(
                                    getattr(child_info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                                )
                                if is_reparse:
                                    safety_issues.append(f"{path / relative}:reparse")
                                    add(f"{relative}:reparse:{child_info.st_mode}:{child_info.st_size}:{child_info.st_mtime_ns}")
                                    continue
                                add(f"{relative}:{child_info.st_mode}:{child_info.st_size}:{child_info.st_mtime_ns}")
                                if stat.S_ISDIR(child_info.st_mode):
                                    stack.append((Path(entry_path), relative))
                    except OSError:
                        safety_issues.append(f"{path / relative_parent}:directory-unreadable")
                        add(f"{relative_parent}:directory-unreadable")
        except OSError:
            safety_issues.append(f"{path}:missing-or-unreadable")
            add("payload-missing-or-unreadable")

    plan["_payload_safety_issues"] = sorted(set(safety_issues), key=str.casefold)
    if stats is not None:
        stats.update({
            "payload_paths": payload_paths,
            "directories": scanned_directories,
            "entries": scanned_entries,
            "safety_issues": len(plan["_payload_safety_issues"]),
            "atomic_directories": atomic_directories,
        })
    return digest.hexdigest()


def build_cleanup_plan(
    manager: str,
    root: str | Path,
    *,
    game_id: str | None = None,
    mode: str | None = None,
    game_folder: str | Path | None = None,
    game_variant: str | None = None,
    rules_file: str | Path | None = None,
    forget_game: bool = False,
) -> dict[str, Any]:
    """Create a read-only cleanup preview for one manager or a standalone game folder."""
    if str(manager or "").casefold() not in {"gamefolder", "game folder"}:
        manager, root = resolve_cleanup_source(manager, root)
    result: dict[str, Any] = {"keep": [], "delete": [], "paths_to_trash": [], "warnings": []}
    manager_key = str(manager or "").casefold()
    standalone_gamefolder = manager_key in {"gamefolder", "game folder"}
    if manager_key == "vortex" and not standalone_gamefolder:
        from .vortex_files import resolve_vortex_user_data_folder
        root = resolve_vortex_user_data_folder(root)

    if standalone_gamefolder:
        selected_folder = Path(game_folder or root).expanduser()
        if rules_file is None:
            raise ValueError("Game-folder protection-list path is missing.")
        game_plan = _gamefolder_plan(
            game_id, game_variant, selected_folder, Path(rules_file),
        )
        result["_gamefolder_scan_manifest"] = game_plan.pop("_scan_manifest", {})
        result.update({
            "manager": "GameFolder", "root": game_plan["root"],
            "game_id": game_plan["game_id"], "game_name": game_plan["game_name"],
            "profiles": [], "gamefolder": game_plan,
        })
        result["keep"].extend(game_plan["keep"])
        result["delete"].extend(game_plan["delete"])
        result["paths_to_trash"].extend(game_plan["paths_to_trash"])
        result["warnings"].append(
            "Standalone game-folder cleanup uses the exact game/store protection section; "
            "unprotected files and whole unprotected folder trees are moved to the recycle bin."
        )
    else:
        if mode:
            if manager_key == "mo2":
                if mode == "game_category":
                    mod_plan = _mo2_game_category_plan(Path(root), game_id)
                elif mode == "uninstalled_archives":
                    mod_plan = _mo2_uninstalled_archives_plan(Path(root))
                else:
                    mod_plan = _mo2_plan(Path(root), mode)
            elif manager_key == "vortex":
                if not game_id:
                    raise ValueError("Select a Vortex game before creating a cleanup preview.")
                if mode == "game_category" or (mode == "uninstalled_archives" and forget_game):
                    mod_plan = _vortex_game_category_plan(Path(root), str(game_id))
                elif mode == "uninstalled_archives":
                    mod_plan = _vortex_uninstalled_archives_plan(Path(root), str(game_id), forget_game=False)
                else:
                    mod_plan = _vortex_plan(Path(root), str(game_id), mode)
            else:
                raise ValueError(f"Unsupported manager: {manager}")
            result.update(mod_plan)
        elif manager_key == "mo2":
            root_path = resolve_mo2_instance(root)
            ini = _read_ini(root_path / "ModOrganizer.ini")
            game_value = next((str(ini[section].get(key, "") or "").strip()
                               for section in ini.sections() for key in ("gamename", "game", "selectedgame")
                               if str(ini[section].get(key, "") or "").strip()), "")
            if not game_value:
                raise ValueError("Could not identify the game configured in ModOrganizer.ini.")
            identity = identity_from_mo2(game_value)
            result.update({"manager": "MO2", "root": str(root_path), "game_id": identity.vortex_id,
                           "game_name": identity.display_name or game_value, "profiles": []})
        elif manager_key == "vortex":
            if not game_id:
                raise ValueError("Select a Vortex game before creating a cleanup preview.")
            result.update({"manager": "Vortex", "root": str(Path(root).expanduser().resolve()),
                           "game_id": str(game_id), "game_name": str(game_id), "profiles": []})
        else:
            raise ValueError(f"Unsupported manager: {manager}")

        # Retain the old combined API for callers outside the current UI. The UI
        # now treats game-folder cleanup as its own exclusive fifth option.
        if game_folder:
            if not game_id:
                game_id = str(result.get("game_id") or "")
            if not game_id or not game_variant:
                raise ValueError("Select a game ID and exact store/version variant for game-folder cleanup.")
            if rules_file is None:
                raise ValueError("Game-folder protection-list path is missing.")
            game_plan = _gamefolder_plan(str(game_id), str(game_variant), Path(game_folder), Path(rules_file))
            result["_gamefolder_scan_manifest"] = game_plan.pop("_scan_manifest", {})
            result.setdefault("gamefolder", game_plan)
            result["keep"].extend(game_plan["keep"])
            result["delete"].extend(game_plan["delete"])
            result["paths_to_trash"].extend(game_plan["paths_to_trash"])
            result["warnings"].append(
                "Game-folder cleanup follows the exact protection-list section; "
                "unprotected files and whole unprotected folder trees are moved to the recycle bin."
            )

    result["paths_to_trash"] = sorted(set(str(p) for p in result.get("paths_to_trash", [])), key=str.casefold)
    fingerprint_stats: dict[str, int] = {}
    fingerprint_started = time.perf_counter()
    result["fingerprint"] = _plan_fingerprint(result, fingerprint_stats)
    fingerprint_elapsed = time.perf_counter() - fingerprint_started
    result["_payload_fingerprint_stats"] = {**fingerprint_stats, "elapsed_seconds": round(fingerprint_elapsed, 3)}
    logging.getLogger("mvtb.cleanup").info(
        "Cleanup scan phase timing: phase=payload_fingerprint elapsed=%.3fs payload_paths=%d directories=%d entries=%d atomic_directories=%d safety_issues=%d",
        fingerprint_elapsed,
        fingerprint_stats.get("payload_paths", len(result["paths_to_trash"])),
        fingerprint_stats.get("directories", 0),
        fingerprint_stats.get("entries", 0),
        fingerprint_stats.get("atomic_directories", 0),
        fingerprint_stats.get("safety_issues", 0),
    )
    if manager_key == "vortex" and str(mode or "").casefold() == "all":
        safety_issues = result.get("_payload_safety_issues") or []
        if safety_issues:
            sample = "; ".join(str(value) for value in safety_issues[:8])
            raise ValueError(
                "Cleanup preview was stopped because a selected Vortex payload contains a symbolic link, "
                "junction, or unreadable path. Nothing was moved. Resolve the issue and scan again. " + sample
            )
    display_keep_count = len(result.get("keep", [])) + len(result.get("game_data_keep", []))
    display_delete_count = len(result.get("delete", [])) + len(result.get("game_data_delete", []))
    result["summary"] = {
        "profile_count": len(result.get("profiles", [])),
        "keep_count": display_keep_count,
        "delete_count": display_delete_count,
        "mod_delete_count": len(result.get("delete", [])),
        "game_data_delete_count": len(result.get("game_data_delete", [])),
        "path_count": len(result.get("paths_to_trash", [])),
    }
    return result


def list_cleanup_games(manager: str, root: str | Path) -> list[dict[str, str]]:
    """Return game choices from MO2 configuration or Vortex state.v2."""
    manager, root = resolve_cleanup_source(manager, root)
    if manager.casefold() == "mo2":
        root_path = resolve_mo2_instance(root)
        ini = _read_ini(root_path / "ModOrganizer.ini")
        value = next((str(ini[section].get(key, "") or "").strip()
                      for section in ini.sections() for key in ("gamename", "game", "selectedgame")
                      if str(ini[section].get(key, "") or "").strip()), "")
        if not value:
            raise ValueError("Could not identify the game configured in ModOrganizer.ini.")
        identity = identity_from_mo2(value)
        return [{"id": identity.vortex_id, "name": identity.display_name or value}]
    if manager.casefold() == "vortex":
        from .vortex_files import resolve_vortex_user_data_folder
        from .vortex_leveldb import load_vortex_leveldb_state
        normalized_root = resolve_vortex_user_data_folder(root)
        state = load_vortex_leveldb_state(normalized_root, logging.getLogger("mvtb.cleanup"))
        persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
        profiles = persistent.get("profiles") if isinstance(persistent.get("profiles"), dict) else {}
        mods = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
        settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
        game_mode = settings.get("gameMode") if isinstance(settings.get("gameMode"), dict) else {}
        settings_mods = settings.get("mods") if isinstance(settings.get("mods"), dict) else {}
        install_paths = settings_mods.get("installPath") if isinstance(settings_mods.get("installPath"), dict) else {}
        profile_settings = settings.get("profiles") if isinstance(settings.get("profiles"), dict) else {}
        last_active = profile_settings.get("lastActiveProfile") if isinstance(profile_settings.get("lastActiveProfile"), dict) else {}

        # ``settings.gameMode.discovered`` is the machine-wide discovery catalog
        # shown on Vortex' Games page. It includes games that Vortex can detect
        # but which have never been added/managed in this particular instance.
        # It must therefore never be used by itself to populate this destructive
        # per-instance cleanup selector.
        ids: set[str] = set()
        for game_key, game_mods in mods.items():
            if str(game_key).strip() and isinstance(game_mods, dict) and game_mods:
                ids.add(str(game_key))

        for key, value in profiles.items():
            if not isinstance(value, dict):
                continue
            game = value.get("gameId") or value.get("game_id")
            if game:
                ids.add(str(game))
                continue

        # Per-instance install paths, per-game last-active profile references,
        # and the currently active game are additional Vortex-managed markers.
        for branch in (install_paths, last_active):
            for game_key, value in branch.items():
                if str(game_key).strip() and value not in (None, ""):
                    ids.add(str(game_key))
        current_game = game_mode.get("current")
        if isinstance(current_game, str) and current_game.strip():
            ids.add(current_game.strip())

        logger = logging.getLogger("mvtb.cleanup")
        discovered = game_mode.get("discovered") if isinstance(game_mode.get("discovered"), dict) else {}
        discovered_only = {str(key) for key in discovered if str(key).strip()} - ids
        logger.info(
            "Vortex cleanup game selector scoped to this instance: user_data=%s managed_games=%d "
            "mod_game_branches=%d profiles=%d install_paths=%d last_active_profiles=%d "
            "current_game=%s discovered_only_excluded=%d",
            normalized_root, len(ids), sum(1 for value in mods.values() if isinstance(value, dict) and value),
            len(profiles), len(install_paths), len(last_active), current_game or "-", len(discovered_only),
        )
        choices: list[dict[str, str]] = []
        for game_id_value in sorted(ids, key=str.casefold):
            if not game_id_value:
                continue
            try:
                identity = identity_from_vortex(game_id_value)
                name = identity.display_name or game_id_value
            except Exception:
                name = game_id_value
            choices.append({"id": game_id_value, "name": name})
        return choices
    raise ValueError(f"Unsupported manager: {manager}")


def _recycle_abort_path_diagnostics(paths: list[Path]) -> str:
    """Describe source-path state after Windows reports an interrupted batch.

    Missing paths are deliberately not described as definitely recycled: the
    Shell may have moved them to the Recycle Bin, but this process cannot prove
    their final destination. Metadata remains untouched until a fresh preview
    is explicitly applied.
    """
    missing = 0
    present = 0
    unverified = 0
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            missing += 1
        except OSError:
            unverified += 1
        else:
            present += 1
    return (
        _tr_source('Quellpfad-Prüfung nach dem Abbruch: {__mvtb_0}/{__mvtb_1} Pfade sind nicht mehr vorhanden, {__mvtb_2} sind noch vorhanden, {__mvtb_3} konnten nicht geprüft werden. Nicht mehr vorhandene Pfade können bereits im Papierkorb liegen; bitte den Papierkorb prüfen. Die MO2-/Vortex-Metadaten wurden bei diesem abgebrochenen Lauf nicht verändert.', __mvtb_0=missing, __mvtb_1=len(paths), __mvtb_2=present, __mvtb_3=unverified)
    )


def _send_to_recycle_bin(
    paths: list[str | Path], *, nested_reparse_checked: bool = False,
    shell_owner_hwnd: int | None = None,
    progress_callback: Callable[[str, int, int], Any] | None = None,
) -> list[str]:
    """Move files/directories to the OS recycle bin; never permanently delete.

    ``nested_reparse_checked`` indicates that the caller has already applied
    the plan's directory-safety policy. Conventional payload plans use a
    no-follow recursive fingerprint check. Vortex full-game reset and
    protection-list-based GameFolder plans may deliberately select opaque
    atomic directory roots: only each root and the relevant protection-path
    ancestors are inspected, and the Shell is asked to move the approved folder
    object as one item. The Bridge never traverses or resolves descendants of
    those opaque roots. Root paths are always checked immediately here.
    """
    unique: list[Path] = []
    seen: set[str] = set()
    missing_before: list[str] = []
    for raw in paths:
        path = Path(raw).expanduser().absolute()
        try:
            key = os.path.normcase(str(path.resolve(strict=False)))
        except (OSError, RuntimeError):
            key = os.path.normcase(str(path))
        if key in seen:
            continue
        path_state = _cleanup_source_path_state(path)
        if path_state == "missing":
            missing_before.append(str(path))
            continue
        if path_state == "unverified":
            raise OSError(f"Could not verify approved cleanup path immediately before recycle-bin queueing: {path}")
        if _is_reparse(path):
            raise ValueError(f"Refusing to delete a symbolic link or reparse point: {path}")
        if path.is_dir() and not nested_reparse_checked:
            nested_reparse = _contains_reparse_point(path)
            if nested_reparse is not None:
                raise ValueError(
                    f"Refusing to move a mod folder that contains a symbolic link or junction: {nested_reparse}. "
                    "Remove or resolve the link manually, then create a new cleanup preview."
                )
        seen.add(key)
        unique.append(path)
    moved: list[str] = []
    # A path that disappeared between preview and queueing is not a Shell
    # failure. It is already absent from the source tree, so keep it separate
    # from paths moved by this invocation while allowing the cleanup plan to
    # complete safely.
    if not unique:
        if missing_before:
            logging.getLogger("mvtb.cleanup").info(
                "Cleanup recycle queue skipped: all %d planned paths were already missing before Shell invocation.",
                len(missing_before),
            )
            return CleanupRecycleOutcome([], missing_before)
        return CleanupRecycleOutcome()
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        # FOF_ALLOWUNDO cannot promise a recycle-bin move on network/removable
        # volumes that do not provide a local Windows Recycle Bin. Fail closed
        # unless every target is on a fixed local drive.
        get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
        get_drive_type.restype = wintypes.UINT
        for path in unique:
            drive = path.anchor
            if not drive or get_drive_type(drive) != 3:  # DRIVE_FIXED
                raise RuntimeError(
                    f"Refusing cleanup outside a fixed local Windows drive because Recycle Bin behavior "
                    f"cannot be guaranteed: {path}"
                )

        if progress_callback is None:
            shell_result = _windows_file_operation_delete(unique, shell_owner_hwnd=shell_owner_hwnd)
        else:
            shell_result = _windows_file_operation_delete(
                unique, shell_owner_hwnd=shell_owner_hwnd, progress_callback=progress_callback,
            )
        callback_results = shell_result.get("items", {}) if isinstance(shell_result, dict) else {}
        succeeded: list[str] = []
        failed: list[str] = []
        unknown: list[str] = []
        for path in unique:
            key = _cleanup_path_key(path)
            callback = callback_results.get(key)
            source_state = _cleanup_source_path_state(path)
            # A positive Shell success status is only a candidate result: the
            # source must also be verifiably absent before metadata is touched.
            if callback and callback.get("succeeded") and source_state == "missing":
                succeeded.append(str(path))
            elif callback and not callback.get("succeeded"):
                failed.append(str(path))
            elif callback and callback.get("succeeded") and source_state == "present":
                failed.append(str(path))
            else:
                # Missing/unreadable sources without a successful callback, or
                # successful callbacks whose sources cannot be checked, remain
                # indeterminate and never authorize metadata deletion.
                unknown.append(str(path))

        was_aborted = bool(shell_result.get("was_aborted"))
        all_confirmed = len(succeeded) == len(unique) and not failed and not unknown
        if all_confirmed:
            if was_aborted:
                logging.getLogger("mvtb.cleanup").warning(
                    "Windows Shell reported an abort after all %d selected items had successful PostDeleteItem results and verified missing source paths; treating the cleanup payload phase as complete.",
                    len(unique),
                )
            return CleanupRecycleOutcome(succeeded, missing_before)

        failure_details = _windows_cleanup_item_failure_details(failed, callback_results)
        unknown_details = [Path(value).name or "<unnamed item>" for value in unknown[:12]]
        perform_detail = _windows_cleanup_hresult_detail(shell_result.get("perform_hresult"))
        finish_detail = _windows_cleanup_hresult_detail(shell_result.get("finish_hresult"))
        detail_parts = [
            _tr_source('Windows Shell Ergebnis: {__mvtb_0}/{__mvtb_1} tatsächlich eingereichten Pfade durch PostDeleteItem bestätigt und am Quellort nicht mehr vorhanden; {__mvtb_2} fehlgeschlagen/noch vorhanden; {__mvtb_3} ohne eindeutigen Erfolgsnachweis.', __mvtb_0=len(succeeded), __mvtb_1=len(unique), __mvtb_2=len(failed), __mvtb_3=len(unknown)),
            f"Shell-Abbruch={was_aborted}; PerformOperations={perform_detail}; FinishOperations={finish_detail}.",
            _tr_source('Erfolgreich verarbeitete Pfade: {__mvtb_0}.', __mvtb_0=len(succeeded)),
        ]
        if failure_details:
            shown = failure_details[:20]
            detail_parts.append(_tr_source('Fehlgeschlagene Einträge: {__mvtb_0}{__mvtb_1}', __mvtb_0="; ".join(shown), __mvtb_1=f"; und {len(failure_details) - len(shown)} weitere" if len(failure_details) > len(shown) else "."))
        if unknown_details:
            detail_parts.append(_tr_source('Einträge ohne eindeutigen Nachweis: {__mvtb_0}{__mvtb_1}', __mvtb_0=", ".join(unknown_details), __mvtb_1=f" und {len(unknown) - len(unknown_details)} weitere." if len(unknown) > len(unknown_details) else "."))
        if missing_before:
            detail_parts.append(
                _tr_source('Bereits vor dem Windows-Shell-Aufruf nicht mehr vorhanden: {__mvtb_0} (nicht erneut in den Papierkorb verschoben).', __mvtb_0=len(missing_before))
            )
        detail_parts.append(_tr_source('Nur für bestätigte oder bereits fehlende Payloads werden zugehörige Manager-Metadaten aktualisiert.'))
        diagnostics = " ".join(detail_parts)
        raise CleanupOperationAborted(
            diagnostics,
            succeeded_paths=[*succeeded, *missing_before], failed_paths=failed, unknown_paths=unknown,
            already_missing_paths=missing_before,
            shell_aborted=was_aborted,
        )
    try:
        from send2trash import send2trash
    except ImportError as exc:
        raise RuntimeError(
            "The OS recycle-bin integration is unavailable on this system. Install send2trash or use Windows; "
            "the Bridge will not permanently delete files as a fallback."
        ) from exc
    for path in unique:
        try:
            send2trash(str(path))
            state_after = _cleanup_source_path_state(path)
            if state_after != "missing":
                raise RuntimeError(
                    "send2trash returned without an error, but the original path is "
                    + ("still present" if state_after == "present" else "not verifiable")
                )
            moved.append(str(path))
            _emit_cleanup_progress(progress_callback, "recycling_paths", len(moved), len(unique))
        except Exception as exc:
            remaining = [str(candidate) for candidate in unique if str(candidate) not in moved and candidate.exists()]
            raise CleanupOperationAborted(
                _tr_source('Der Papierkorb-Vorgang wurde nach {__mvtb_0}/{__mvtb_1} bestätigten Einträgen unterbrochen: {__mvtb_2}. Noch vorhandene Pfade: {__mvtb_3}. Nur bestätigte Einträge werden in den Manager-Metadaten bereinigt.', __mvtb_0=len(moved), __mvtb_1=len(unique), __mvtb_2=exc, __mvtb_3=len(remaining)),
                succeeded_paths=[*moved, *missing_before], failed_paths=remaining,
                already_missing_paths=missing_before,
                shell_aborted=False,
            ) from exc
    return CleanupRecycleOutcome(moved, missing_before)



def _resolve_shell_owner_hwnd(user32: Any, hwnd: int) -> int:
    """Resolve a Tk child/client handle to the actual top-level owner HWND."""
    try:
        root_hwnd = int(user32.GetAncestor(hwnd, 2) or 0)  # GA_ROOT
    except Exception:
        root_hwnd = 0
    return root_hwnd or int(hwnd)


def _activate_shell_progress_owner(user32: Any, hwnd: int) -> bool:
    """Raise and activate the owner immediately before IFileOperation starts.

    IFileOperation uses this HWND as the owner of its progress and error
    dialogs. Activating the true top-level window before PerformOperations
    makes the Shell progress dialog appear in front of the Bridge instead of
    opening behind the Tk window. If Windows refuses foreground activation,
    flash the Bridge's taskbar/title-bar entry as a visible fallback.
    """
    try:
        user32.BringWindowToTop(hwnd)
    except Exception:
        pass
    try:
        activated = bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        activated = False
    if not activated:
        try:
            user32.FlashWindow(hwnd, True)
        except Exception:
            pass
    return activated


def _windows_file_operation_delete(
    paths: list[Path], *, shell_owner_hwnd: int | None = None,
    progress_callback: Callable[[str, int, int], Any] | None = None,
) -> dict[str, Any]:
    """Recycle paths through IFileOperation and collect PostDeleteItem results.

    IFileOperation::Advise registers one IFileOperationProgressSink for the
    batch. PostDeleteItem provides the actual per-item HRESULT; the caller
    combines that result with a source-path existence check before considering
    an item safely recycled.
    """
    import ctypes
    import uuid
    from ctypes import wintypes

    if not paths:
        return {"items": {}, "was_aborted": False, "perform_hresult": 0, "finish_hresult": 0}
    if not hasattr(ctypes, "WINFUNCTYPE"):
        raise OSError("Native Windows COM callbacks are unavailable in this Python runtime.")

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
        ]

    def guid(value: str) -> GUID:
        parsed = uuid.UUID(value)
        return GUID(parsed.time_low, parsed.time_mid, parsed.time_hi_version,
                    (ctypes.c_ubyte * 8)(*parsed.bytes[8:]))

    def method(pointer: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any) -> Any:
        vtable = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])

    ole32 = ctypes.OleDLL("ole32")
    shell32 = ctypes.OleDLL("shell32")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.FlashWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.FlashWindow.restype = wintypes.BOOL
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [ctypes.POINTER(GUID), ctypes.c_void_p, wintypes.DWORD,
                                       ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    shell32.SHCreateItemFromParsingName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p,
                                                    ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_long

    clsid_file_operation = guid("3ad05575-8857-4850-9277-11b85bdb8e09")
    iid_file_operation = guid("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8")
    iid_shell_item = guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")
    iid_unknown = guid("00000000-0000-0000-c000-000000000046")
    iid_progress_sink = guid("04b0f1a7-9490-44bc-96e1-4296a31252e2")
    sink_iids = {
        ctypes.string_at(ctypes.byref(iid_unknown), ctypes.sizeof(GUID)),
        ctypes.string_at(ctypes.byref(iid_progress_sink), ctypes.sizeof(GUID)),
    }

    collector = _CleanupProgressCollector(paths)
    sink_refs = {"count": 1}
    pending_item_paths: dict[int, str] = {}

    class SinkInterface(ctypes.Structure):
        _fields_ = [("lpVtbl", ctypes.POINTER(ctypes.c_void_p))]

    sink_interface = SinkInterface()
    sink_pointer_value = ctypes.cast(ctypes.pointer(sink_interface), ctypes.c_void_p).value
    callback_refs: list[Any] = []

    def callback(restype: Any, argtypes: tuple[Any, ...], function: Callable[..., Any]) -> Any:
        callback_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        wrapped = callback_type(function)
        callback_refs.append(wrapped)
        return wrapped

    def query_interface(_this: Any, requested: Any, output: Any) -> int:
        try:
            if not requested or not output:
                return ctypes.c_long(0x80004003).value  # E_POINTER
            requested_bytes = ctypes.string_at(requested, ctypes.sizeof(GUID))
            if requested_bytes not in sink_iids:
                output[0] = None
                return ctypes.c_long(0x80004002).value  # E_NOINTERFACE
            output[0] = sink_pointer_value
            sink_refs["count"] += 1
            return 0
        except Exception:
            return ctypes.c_long(0x80004005).value  # E_FAIL

    def add_ref(_this: Any) -> int:
        sink_refs["count"] += 1
        return sink_refs["count"]

    def release_ref(_this: Any) -> int:
        sink_refs["count"] = max(0, sink_refs["count"] - 1)
        return sink_refs["count"]

    def item_filesystem_path(item_pointer: Any) -> str | None:
        if not item_pointer:
            return None
        display_name = ctypes.c_void_p()
        try:
            get_display_name = method(ctypes.c_void_p(item_pointer), 5, ctypes.c_long,
                                      wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
            # SIGDN_FILESYSPATH = 0x80058000
            hr_name = get_display_name(ctypes.c_void_p(item_pointer), wintypes.DWORD(0x80058000),
                                       ctypes.byref(display_name))
            if hr_name < 0 or not display_name.value:
                return None
            return ctypes.wstring_at(display_name.value)
        except Exception:
            return None
        finally:
            if display_name.value:
                ole32.CoTaskMemFree(display_name)

    def finish_operations(_this: Any, result_hr: int) -> int:
        collector.set_finish(int(result_hr))
        return 0

    def pre_delete_item(_this: Any, _flags: int, item_pointer: Any) -> int:
        try:
            item_address = int(item_pointer or 0)
            if item_address:
                # Capture the original filesystem name before the Shell moves
                # the item into the Recycle Bin; PostDeleteItem can then rely on
                # this stable identity rather than a post-move display name.
                original_path = item_filesystem_path(item_pointer)
                if original_path:
                    pending_item_paths[item_address] = original_path
        except Exception:
            pass
        return 0

    def post_delete_item(_this: Any, _flags: int, item_pointer: Any,
                         delete_hr: int, _new_item_pointer: Any) -> int:
        try:
            item_address = int(item_pointer or 0)
            original_path = pending_item_paths.pop(item_address, None) if item_address else None
            collector.record(original_path or item_filesystem_path(item_pointer), int(delete_hr))
            if collector.progress is None:
                completed_roots = sum(1 for key in collector.results if key in collector._keys)
                _emit_cleanup_progress(progress_callback, "recycling_paths", completed_roots, len(paths))
        except Exception:
            # A diagnostic callback must never abort the remaining Shell work.
            pass
        return 0

    def update_progress(_this: Any, total: int, completed: int) -> int:
        collector.set_progress(int(total), int(completed))
        _emit_cleanup_progress(progress_callback, "recycling", int(completed), int(total))
        return 0

    # IFileOperationProgressSink vtable: IUnknown (0..2), then the 16
    # documented progress-sink methods (3..18). All callbacks return S_OK so
    # diagnostics never cause the Shell to cancel later delete operations.
    callbacks = [
        callback(ctypes.c_long, (ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)), query_interface),
        callback(wintypes.ULONG, tuple(), add_ref),
        callback(wintypes.ULONG, tuple(), release_ref),
        callback(ctypes.c_long, tuple(), lambda _this: 0),                         # StartOperations
        callback(ctypes.c_long, (ctypes.c_long,), finish_operations),             # FinishOperations
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR), lambda *_a: 0),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                 ctypes.c_long, ctypes.c_void_p), lambda *_a: 0),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
                                 wintypes.LPCWSTR), lambda *_a: 0),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
                                 wintypes.LPCWSTR, ctypes.c_long, ctypes.c_void_p), lambda *_a: 0),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
                                 wintypes.LPCWSTR), lambda *_a: 0),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
                                 wintypes.LPCWSTR, ctypes.c_long, ctypes.c_void_p), lambda *_a: 0),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p), pre_delete_item),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, ctypes.c_long,
                                 ctypes.c_void_p), post_delete_item),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR), lambda *_a: 0),
        callback(ctypes.c_long, (wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                 wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_long,
                                 ctypes.c_void_p), lambda *_a: 0),
        callback(ctypes.c_long, (wintypes.UINT, wintypes.UINT), update_progress),
        callback(ctypes.c_long, tuple(), lambda _this: 0),                         # ResetTimer
        callback(ctypes.c_long, tuple(), lambda _this: 0),                         # PauseTimer
        callback(ctypes.c_long, tuple(), lambda _this: 0),                         # ResumeTimer
    ]
    vtable = (ctypes.c_void_p * len(callbacks))(
        *(ctypes.cast(entry, ctypes.c_void_p).value for entry in callbacks)
    )
    sink_interface.lpVtbl = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))
    sink_pointer = ctypes.cast(ctypes.pointer(sink_interface), ctypes.c_void_p)

    operation = ctypes.c_void_p()
    initialized = False
    shell_items: list[ctypes.c_void_p] = []
    advise_cookie = wintypes.DWORD(0)
    advised = False
    perform_hresult = 0
    was_aborted = False

    hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    if hr == -2147417850:  # RPC_E_CHANGED_MODE
        raise RuntimeError(
            "Windows Shell cleanup could not start because the cleanup thread already uses an incompatible "
            "COM apartment. No files were moved; close other shell operations and create a fresh preview."
        )
    if hr < 0:
        raise OSError(f"Could not initialize Windows Shell COM (HRESULT=0x{hr & 0xffffffff:08X}).")
    initialized = True
    try:
        hr = ole32.CoCreateInstance(ctypes.byref(clsid_file_operation), None, 1,
                                    ctypes.byref(iid_file_operation), ctypes.byref(operation))
        if hr < 0:
            raise OSError(f"Could not create Windows IFileOperation (HRESULT=0x{hr & 0xffffffff:08X}).")

        set_flags = method(operation, 5, ctypes.c_long, wintypes.DWORD)
        # Use the explicit modern recycle-on-delete flag on Windows 8+.
        # Do not suppress confirmation, progress or error UI.
        operation_flags = _windows_delete_operation_flags()
        hr = set_flags(operation, operation_flags)
        if hr < 0:
            raise OSError(f"Could not configure Windows recycle-bin operation (flags=0x{operation_flags:08X}, HRESULT=0x{hr & 0xffffffff:08X}).")
        logging.getLogger("mvtb.cleanup").info(
            "Windows Shell IFileOperation configured for Recycle Bin: flags=0x%08X, mode=%s",
            operation_flags,
            "FOFX_RECYCLEONDELETE|FOFX_ADDUNDORECORD" if operation_flags & FOFX_RECYCLEONDELETE else "FOF_ALLOWUNDO",
        )
        owner_hwnd = 0
        if shell_owner_hwnd:
            owner_hwnd = _resolve_shell_owner_hwnd(user32, int(shell_owner_hwnd))
            set_owner = method(operation, 9, ctypes.c_long, wintypes.HWND)
            hr = set_owner(operation, wintypes.HWND(owner_hwnd))
            if hr < 0:
                raise OSError(f"Could not assign cleanup dialog owner (HRESULT=0x{hr & 0xffffffff:08X}).")

        advise = method(operation, 3, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD))
        hr = advise(operation, sink_pointer, ctypes.byref(advise_cookie))
        if hr < 0:
            raise OSError(f"Could not register Windows per-item cleanup notifications (HRESULT=0x{hr & 0xffffffff:08X}).")
        advised = True

        delete_item = method(operation, 18, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)
        for path in paths:
            item = ctypes.c_void_p()
            hr = shell32.SHCreateItemFromParsingName(str(path), None, ctypes.byref(iid_shell_item), ctypes.byref(item))
            if hr < 0:
                raise OSError(f"Windows could not prepare cleanup item {path} (HRESULT=0x{hr & 0xffffffff:08X}).")
            shell_items.append(item)
            hr = delete_item(operation, item, None)
            if hr < 0:
                raise OSError(f"Windows could not queue cleanup item {path} (HRESULT=0x{hr & 0xffffffff:08X}).")

        if owner_hwnd:
            _activate_shell_progress_owner(user32, owner_hwnd)
        perform = method(operation, 21, ctypes.c_long)
        perform_hresult = int(perform(operation))
        was_aborted_value = wintypes.BOOL()
        get_aborted = method(operation, 22, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))
        hr = get_aborted(operation, ctypes.byref(was_aborted_value))
        if hr < 0:
            raise OSError(f"Could not verify Windows cleanup result (HRESULT=0x{hr & 0xffffffff:08X}).")
        was_aborted = bool(was_aborted_value.value)
    finally:
        if advised and operation:
            try:
                unadvise = method(operation, 4, ctypes.c_long, wintypes.DWORD)
                unadvise(operation, advise_cookie)
            except Exception:
                pass
        for item in shell_items:
            if item:
                release = method(item, 2, wintypes.ULONG)
                release(item)
        if operation:
            release = method(operation, 2, wintypes.ULONG)
            release(operation)
        if initialized:
            ole32.CoUninitialize()

    callback_items = {
        key: dict(value) for key, value in collector.results.items()
        if key in collector._keys
    }
    return {
        "items": callback_items,
        "was_aborted": was_aborted,
        "perform_hresult": perform_hresult,
        "finish_hresult": collector.finish_hresult,
        "progress": collector.progress,
    }

def _write_mo2_profile_modlists(plan: dict[str, Any]) -> int:
    targets = {str(item.get("key") or "").casefold() for item in plan.get("delete", [])}
    changed = 0
    for profile in plan.get("profile_files", []):
        path = Path(profile["path"])
        if not _safe_regular_file(path):
            continue
        original = path.read_bytes()
        text = original.decode("utf-8-sig", errors="replace")
        kept_lines: list[str] = []
        removed = 0
        for line in text.splitlines():
            item = line.strip()
            if len(item) > 1 and item[0] in "+-" and item[1:].strip().casefold() in targets:
                removed += 1
                continue
            kept_lines.append(line)
        if not removed:
            continue
        encoding_prefix = b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b""
        newline = "\r\n" if b"\r\n" in original else "\n"
        content = (newline.join(kept_lines) + newline).encode("utf-8")
        temporary = path.with_name(path.name + ".mvtb-cleanup.tmp")
        temporary.write_bytes(encoding_prefix + content)
        os.replace(temporary, path)
        changed += removed
    return changed



def _merge_cleanup_patches(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge two small Vortex cleanup patches without mutating either input."""
    result: dict[str, Any] = dict(left or {})
    for key, value in (right or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge_cleanup_patches(result[key], value)
        elif isinstance(value, dict):
            result[key] = _merge_cleanup_patches({}, value)
        else:
            result[key] = value
    return result


def _purge_vortex_deployment_links_from_manifest(
    plan: dict[str, Any],
    progress_callback: Callable[[str, int, int], Any] | None = None,
) -> dict[str, int]:
    """Remove only Vortex-deployed links that still resolve to staged files.

    The manifest and file identities are rebuilt immediately before unlinking.
    Any difference from the preview aborts before the first unlink. Each link
    is checked again just before deletion to avoid removing a file replaced by
    another process after the full validation pass.
    """
    purge_info = plan.get("vortex_game_category_deployment_purge")
    if not isinstance(purge_info, dict) or purge_info.get("status") != "ready":
        return {"files_unlinked": 0, "external_preserved": 0, "already_missing": 0}

    game_location = str(plan.get("game_location") or "").strip()
    staging_root = str(plan.get("staging_root") or "").strip()
    if not game_location or not staging_root:
        raise ValueError("The Vortex deployment purge plan is missing its game or staging directory.")
    current = _build_vortex_deployment_purge_plan(Path(game_location), Path(staging_root), include_targets=True)
    for key in ("status", "manifest_path", "manifest_sha256", "file_count", "unique_targets",
                "unlink_count", "external_count", "missing_count", "fingerprint"):
        if current.get(key) != purge_info.get(key):
            raise RuntimeError(
                "The Vortex deployment manifest or deployed-file identities changed after the preview. "
                "No game files were purged; create a new cleanup preview."
            )

    targets = current.get("unlink_targets")
    if not isinstance(targets, list):
        raise ValueError("The Vortex deployment purge did not produce a verified target list.")
    total = len(targets)
    completed = 0
    files_unlinked = 0
    already_missing = 0
    _emit_cleanup_progress(progress_callback, "vortex_deployment_purge_started", 0, total)
    for row in targets:
        if not isinstance(row, dict):
            raise ValueError("The Vortex deployment purge target list is malformed.")
        deployed = Path(str(row.get("deployed") or ""))
        source = Path(str(row.get("source") or ""))
        if not str(deployed) or not str(source):
            raise ValueError("The Vortex deployment purge contains an empty source or destination path.")
        if not os.path.lexists(deployed):
            already_missing += 1
            completed += 1
            _emit_cleanup_progress(progress_callback, "vortex_deployment_purge", completed, total)
            continue

        # Revalidate both sides immediately before deletion. A manifest entry
        # does not authorize removal of a replacement file that no longer
        # shares the staged source's filesystem identity.
        source_info = None
        deployed_info = None
        try:
            source_info = source.lstat()
            deployed_info = deployed.lstat()
        except FileNotFoundError:
            if not os.path.lexists(deployed):
                already_missing += 1
                completed += 1
                _emit_cleanup_progress(progress_callback, "vortex_deployment_purge", completed, total)
                continue
            raise RuntimeError(f"A Vortex deployment source disappeared during purge: {source}")
        if stat.S_ISLNK(source_info.st_mode) or bool(
            getattr(source_info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise RuntimeError(f"A Vortex staging source became a reparse point during purge: {source}")
        deployed_reparse = stat.S_ISLNK(deployed_info.st_mode) or bool(
            getattr(deployed_info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
        if deployed_reparse and not stat.S_ISLNK(deployed_info.st_mode):
            raise RuntimeError(f"A Vortex deployed target became an unsupported reparse point: {deployed}")
        if not stat.S_ISREG(source_info.st_mode):
            raise RuntimeError(f"A Vortex staging source is no longer a regular file: {source}")
        deployed_identity_info = deployed_info
        if stat.S_ISLNK(deployed_info.st_mode):
            try:
                deployed_identity_info = os.stat(deployed, follow_symlinks=True)
            except OSError:
                deployed_identity_info = None
        same_file = (
            deployed_identity_info is not None
            and stat.S_ISREG(deployed_identity_info.st_mode)
            and _vortex_same_file_identity(source_info, deployed_identity_info)
        )
        if (not same_file and deployed_identity_info is not None
                and (not int(getattr(source_info, "st_ino", 0) or 0)
                     or not int(getattr(deployed_identity_info, "st_ino", 0) or 0))):
            try:
                same_file = os.path.samefile(deployed, source)
            except OSError:
                same_file = False
        if not same_file:
            raise RuntimeError(
                f"A Vortex deployed file changed after the preview and was preserved: {deployed}. "
                "Create a new cleanup preview to classify the external change."
            )
        try:
            # unlink() on a file symlink removes the link, never its target.
            _remove_even_if_read_only(deployed, Path.unlink)
        except OSError as exc:
            raise OSError(f"Could not remove Vortex deployment link {deployed}: {exc}") from exc
        if os.path.lexists(deployed):
            raise RuntimeError(f"Vortex deployment link still exists after unlink: {deployed}")
        files_unlinked += 1
        completed += 1
        _emit_cleanup_progress(progress_callback, "vortex_deployment_purge", completed, total)

    log = logging.getLogger("mvtb.cleanup")
    log.info(
        "Vortex manifest deployment purge completed: game=%s manifest=%s entries=%d unlinked=%d "
        "external_preserved=%d already_missing=%d downloads=untouched",
        plan.get("game_id"), purge_info.get("manifest_path"), purge_info.get("file_count"),
        files_unlinked, purge_info.get("external_count", 0), already_missing,
    )
    return {
        "files_unlinked": files_unlinked,
        "external_preserved": int(purge_info.get("external_count") or 0),
        "already_missing": already_missing + int(purge_info.get("missing_count") or 0),
    }


def _remove_vortex_deployment_manifest_after_category_delete(plan: dict[str, Any]) -> bool:
    """Remove the exact manifest inspected by preview after category removal.

    In the missing-staging recovery case, deployed game files are preserved,
    but Vortex's now-obsolete manifest must not continue claiming ownership.
    The file's hash is checked against the preview before it is deleted.
    """
    purge_info = plan.get("vortex_game_category_deployment_purge")
    if not isinstance(purge_info, dict):
        return False
    raw_path = str(purge_info.get("manifest_path") or "").strip()
    expected_hash = str(purge_info.get("manifest_sha256") or "").strip()
    if not raw_path:
        return False
    manifest_path = Path(raw_path)
    if not os.path.lexists(manifest_path):
        return True
    if _is_reparse(manifest_path) or not manifest_path.is_file():
        raise RuntimeError(f"The Vortex deployment manifest is no longer a safe regular file: {manifest_path}")
    actual_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if expected_hash and actual_hash != expected_hash:
        raise RuntimeError(
            f"The Vortex deployment manifest changed after its preview and was not removed: {manifest_path}. "
            "Vortex metadata was not changed; create a new cleanup preview."
        )
    try:
        manifest_path.unlink()
    except OSError as exc:
        raise OSError(f"Could not remove the Vortex deployment manifest {manifest_path}: {exc}") from exc
    if os.path.lexists(manifest_path):
        raise RuntimeError(f"Vortex deployment manifest still exists after removal: {manifest_path}")
    return True

def _remove_even_if_read_only(path: Path, remove: Callable[[Path], None]) -> None:
    """Run ``remove``; on Windows clear a read-only flag once if it was refused.

    Hard links share this flag, so a second link to the same file loses it too.
    Its contents stay untouched.
    """
    try:
        remove(path)
    except PermissionError:
        mode = path.lstat().st_mode
        if mode & stat.S_IWRITE:
            raise
        os.chmod(path, stat.S_IMODE(mode) | stat.S_IWRITE)
        remove(path)


def _permanently_delete_vortex_category_paths(
    paths: list[str], payload_inventory: dict[str, dict[str, Any]],
    progress_callback: Callable[[str, int, int], Any] | None = None,
    *, manager_name: str = "Vortex",
) -> dict[str, int]:
    """Permanently remove approved game/profile roots without following links.

    This is the irreversible counterpart of Vortex' Stop Managing Anyway
    recovery path. It deliberately avoids IFileOperation/Recycle Bin, which
    failed for the user's very large game category. Every file and directory is
    lstat'ed immediately before removal; reparse points and special files stop
    the operation. Database metadata is not touched by this helper.
    """
    unique_paths: dict[str, str] = {}
    for value in paths:
        raw = str(value or "").strip()
        if raw:
            unique_paths.setdefault(_cleanup_path_key(raw), raw)
    ordered = sorted(unique_paths.values(), key=lambda value: (-len(Path(value).parts), value.casefold()))
    total = sum(
        int((payload_inventory.get(value) or {}).get("entries", 0)) + 1
        for value in ordered
    )
    total = max(total, len(ordered))
    completed = 0
    files_removed = 0
    directories_removed = 0
    last_emit = 0.0
    _emit_cleanup_progress(progress_callback, "deleting_game_category_started", 0, total)

    def emit(force: bool = False) -> None:
        nonlocal last_emit
        now = time.monotonic()
        if force or completed >= total or now - last_emit >= 0.08:
            _emit_cleanup_progress(progress_callback, "deleting_game_category", completed, total)
            last_emit = now

    def inspect(path: Path) -> os.stat_result | None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        is_reparse = stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
        if is_reparse:
            raise ValueError(f"Refusing permanent {manager_name} category deletion through a symbolic link or reparse point: {path}")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError(f"Unsupported special file in {manager_name} category deletion target: {path}")
        return info

    for raw_root in ordered:
        root = Path(raw_root)
        info = inspect(root)
        if info is None:
            continue
        stack: list[tuple[Path, bool]] = [(root, False)]
        while stack:
            current, expanded = stack.pop()
            current_info = inspect(current)
            if current_info is None:
                continue
            if stat.S_ISDIR(current_info.st_mode):
                if not expanded:
                    stack.append((current, True))
                    try:
                        with os.scandir(current) as iterator:
                            children = [Path(entry.path) for entry in iterator]
                    except OSError as exc:
                        raise OSError(f"Could not enumerate {manager_name} category directory during removal: {current}: {exc}") from exc
                    # Deterministic order helps reproduce a partial-cleanup log.
                    for child in reversed(sorted(children, key=lambda value: (value.name.casefold(), value.name))):
                        child_info = inspect(child)
                        if child_info is not None:
                            stack.append((child, False))
                else:
                    try:
                        _remove_even_if_read_only(current, Path.rmdir)
                    except OSError as exc:
                        raise OSError(f"Could not remove {manager_name} category directory: {current}: {exc}") from exc
                    directories_removed += 1
                    completed += 1
                    emit()
            else:
                try:
                    _remove_even_if_read_only(current, Path.unlink)
                except OSError as exc:
                    raise OSError(f"Could not remove {manager_name} category file: {current}: {exc}") from exc
                files_removed += 1
                completed += 1
                emit()
        if os.path.lexists(root):
            raise RuntimeError(f"{manager_name} category path still exists after permanent deletion: {root}")

    _emit_cleanup_progress(progress_callback, "deleting_game_category", total, total)
    return {
        "files_removed": files_removed,
        "directories_removed": directories_removed,
        "entries_removed": files_removed + directories_removed,
    }


def _cleanup_plan_for_confirmed_paths(
    plan: dict[str, Any], confirmed_paths: list[str],
) -> dict[str, Any]:
    """Return only metadata rows whose physical payload has a confirmed outcome."""
    partial = dict(plan)
    confirmed = {_cleanup_path_key(value) for value in confirmed_paths}
    manager = str(plan.get("manager") or "").casefold()
    mode = str(plan.get("mode") or "")

    def no_payload_or_confirmed(raw_path: str | None) -> bool:
        return not raw_path or _cleanup_path_key(raw_path) in confirmed

    if manager == "mo2":
        if mode != "uninstalled_archives":
            partial["delete"] = [
                item for item in plan.get("delete", [])
                if no_payload_or_confirmed(str(item.get("path") or ""))
            ]
        return partial

    if manager != "vortex":
        return partial

    if mode == "game_category" or bool(plan.get("vortex_game_category")):
        forget_path = str(plan.get("vortex_forget_game_path") or "")
        required_paths = [
            str(value) for value in plan.get("vortex_game_category_required_paths", []) if str(value)
        ]
        if not required_paths and forget_path:
            required_paths = [forget_path]
        forget_done = bool(plan.get("vortex_forget_game")) and all(
            no_payload_or_confirmed(value) for value in required_paths
        )
        partial["vortex_forget_game_applied"] = forget_done
        partial["delete"] = []
        if forget_done:
            partial["vortex_delete_prefixes"] = sorted(
                {str(value) for value in plan.get("vortex_forget_game_delete_prefixes", []) if value},
                key=str.casefold,
            )
            forget_patch = plan.get("vortex_forget_game_patch")
            partial["vortex_patch"] = forget_patch if isinstance(forget_patch, dict) else {}
            partial["vortex_forget_game_profile_ids"] = list(plan.get("vortex_forget_game_profile_ids", []))
        else:
            partial["vortex_delete_prefixes"] = []
            partial["vortex_patch"] = {}
            partial["vortex_forget_game_profile_ids"] = []
        partial["vortex_deleted_download_ids"] = []
        return partial

    if mode == "uninstalled_archives":
        archive_map = plan.get("vortex_archive_cleanup")
        if not isinstance(archive_map, dict):
            archive_map = {}
        eligible_ids = {
            str(archive_id) for archive_id, details in archive_map.items()
            if isinstance(details, dict) and no_payload_or_confirmed(str(details.get("path") or ""))
        }
        partial["delete"] = [item for item in plan.get("delete", []) if str(item.get("key") or "") in eligible_ids]
        prefixes = [
            str(archive_map[archive_id].get("prefix")) for archive_id in eligible_ids
            if archive_map[archive_id].get("prefix")
        ]
        partial["vortex_delete_prefixes"] = sorted(set(prefixes), key=str.casefold)
        partial["vortex_deleted_download_ids"] = sorted(eligible_ids, key=str.casefold)
        partial["vortex_patch"] = {}
        return partial

    per_mod = plan.get("vortex_partial_cleanup")
    if not isinstance(per_mod, dict):
        # Old/incomplete preview data cannot safely support partial metadata edits.
        partial["delete"] = []
        partial["vortex_delete_prefixes"] = []
        partial["vortex_patch"] = {}
        return partial

    selected_mods: set[str] = set()
    prefixes: list[str] = []
    deleted_download_ids: set[str] = set()
    eligible_items: list[dict[str, Any]] = []
    for key, details in per_mod.items():
        if not isinstance(details, dict):
            continue
        mod_done = no_payload_or_confirmed(str(details.get("path") or ""))
        archive_prefix = str(details.get("archive_prefix") or "")
        archive_path = str(details.get("archive_path") or "")
        archive_done = bool(archive_prefix) and mod_done and no_payload_or_confirmed(archive_path)
        if mod_done:
            selected_mods.add(str(key))
            if details.get("mod_prefix"):
                prefixes.append(str(details["mod_prefix"]))
            prefixes.extend(str(value) for value in details.get("profile_prefixes", []) if value)
        if archive_done:
            prefixes.append(archive_prefix)
            if details.get("archive_id"):
                deleted_download_ids.add(str(details["archive_id"]))
        if mod_done:
            eligible_items.append(next(
                (item for item in plan.get("delete", []) if str(item.get("key") or "").casefold() == str(key).casefold()),
                {"key": str(key)},
            ))

    # Rebuild rule cleanup from the captured pre-cleanup rules, but remove
    # references only to mods whose own staging folders were confirmed moved.
    source_rules = plan.get("vortex_rules_source")
    rules_patch: dict[str, Any] = {}
    selected_folded = {value.casefold() for value in selected_mods}
    if isinstance(source_rules, dict) and selected_folded:
        game_id = str(plan.get("game_id") or "")
        for owner_key, rules in source_rules.items():
            if str(owner_key).casefold() in selected_folded or not isinstance(rules, list):
                continue
            cleaned: list[Any] = []
            changed = False
            for rule in rules:
                reference = rule.get("reference") if isinstance(rule, dict) else None
                reference_id = reference.get("id") if isinstance(reference, dict) else None
                if reference_id is not None and str(reference_id).casefold() in selected_folded:
                    changed = True
                else:
                    cleaned.append(rule)
            if changed:
                rules_patch.setdefault("persistent", {}).setdefault("mods", {}).setdefault(game_id, {}).setdefault(str(owner_key), {})["rules"] = cleaned

    partial["delete"] = eligible_items
    profile_data_paths = [str(value) for value in plan.get("vortex_game_data_paths", [])]
    profile_data_complete = all(_cleanup_path_key(value) in confirmed for value in profile_data_paths)
    all_mod_payloads_complete = all(
        no_payload_or_confirmed(str(item.get("path") or ""))
        for item in plan.get("delete", [])
    )
    if profile_data_complete:
        partial["vortex_profiles_reset"] = True
        prefixes.extend(str(value) for value in plan.get("vortex_full_reset_profile_prefixes", []) if value)
        prefixes.extend(str(value) for value in plan.get("vortex_full_reset_settings_prefixes", []) if value)
    else:
        partial["vortex_profiles_reset"] = False
    if all_mod_payloads_complete:
        partial["vortex_mods_reset_complete"] = True
        full_mod_prefix = str(plan.get("vortex_full_reset_mod_prefix") or "")
        if full_mod_prefix:
            prefixes = [value for value in prefixes if not value.startswith(full_mod_prefix + "###")]
            prefixes.append(full_mod_prefix)
    else:
        partial["vortex_mods_reset_complete"] = False
    partial["vortex_full_game_reset"] = bool(
        partial.get("vortex_profiles_reset") and partial.get("vortex_mods_reset_complete")
    )
    if partial["vortex_full_game_reset"]:
        partial["vortex_snapshot_rewrites"] = list(plan.get("vortex_snapshot_rewrites", []))
        auxiliary_patch = plan.get("vortex_full_reset_patch")
        if isinstance(auxiliary_patch, dict) and auxiliary_patch:
            rules_patch = _merge_cleanup_patches(rules_patch, auxiliary_patch)
    else:
        partial["vortex_snapshot_rewrites"] = []
    partial["vortex_delete_prefixes"] = sorted(set(prefixes), key=str.casefold)
    partial["vortex_patch"] = rules_patch
    partial["vortex_deleted_download_ids"] = sorted(deleted_download_ids, key=str.casefold)
    return partial


def _apply_cleanup_metadata(
    plan: dict[str, Any], *, logger: logging.Logger, db_factory: Callable[..., Any] | None = None,
) -> tuple[int, int]:
    """Apply and verify manager metadata for the exact eligible subset."""
    manager = str(plan.get("manager") or "").casefold()
    mode = str(plan.get("mode") or "")
    root = str(plan.get("root") or "")
    game_id = str(plan.get("game_id") or "")
    profile_entries_removed = 0
    db_rows_deleted = 0
    if manager == "mo2" and mode and mode != "uninstalled_archives":
        profile_entries_removed = _write_mo2_profile_modlists(plan)
    elif manager == "vortex" and mode:
        prefixes = list(plan.get("vortex_delete_prefixes", []))
        if plan.get("vortex_full_game_reset"):
            prefixes = list(plan.get("vortex_full_reset_prefixes", prefixes))
            patch = _merge_cleanup_patches(
                plan.get("vortex_patch", {}) if isinstance(plan.get("vortex_patch"), dict) else {},
                plan.get("vortex_full_reset_patch", {}) if isinstance(plan.get("vortex_full_reset_patch"), dict) else {},
            )
            snapshot_rewrites = plan.get("vortex_snapshot_rewrites", [])
        else:
            snapshot_rewrites = []
            patch = plan.get("vortex_patch", {})
        if prefixes or patch:
            from .vortex_leveldb import write_vortex_leveldb_cleanup
            db_rows_deleted = write_vortex_leveldb_cleanup(
                root, patch, prefixes, logger, db_factory=db_factory,
            )
        if plan.get("vortex_profiles_reset"):
            from .vortex_leveldb import load_vortex_leveldb_prefix
            profile_state = load_vortex_leveldb_prefix(
                root, "persistent###profiles###", logger, db_factory=db_factory,
            )
            persistent_after = profile_state.get("persistent", {}) if isinstance(profile_state.get("persistent"), dict) else {}
            remaining_profiles = _vortex_game_profile_entries(
                {"persistent": {"profiles": persistent_after.get("profiles", {})}}, game_id,
            )
            if remaining_profiles:
                raise RuntimeError(
                    "Vortex full-game cleanup could not be verified; selected-game profile records remain: "
                    + ", ".join(str(item.get("id") or "?") for item in remaining_profiles[:20])
                )
            profile_settings_state = load_vortex_leveldb_prefix(
                root, "settings###profiles###", logger, db_factory=db_factory,
            )
            settings_after = profile_settings_state.get("settings", {}) if isinstance(profile_settings_state.get("settings"), dict) else {}
            profile_settings_after = settings_after.get("profiles", {}) if isinstance(settings_after.get("profiles"), dict) else {}
            last_active_after = profile_settings_after.get("lastActiveProfile", {}) if isinstance(profile_settings_after.get("lastActiveProfile"), dict) else {}
            if any(str(key).casefold() == game_id.casefold() for key in last_active_after):
                raise RuntimeError("Vortex full-game cleanup could not be verified; lastActiveProfile still references the selected game.")
            for current_key in ("activeProfileId", "nextProfileId"):
                current_after = str(profile_settings_after.get(current_key) or "").casefold()
                if current_after and current_after in set(plan.get("vortex_full_reset_profile_ids", [])):
                    raise RuntimeError(f"Vortex full-game cleanup could not be verified; {current_key} still references a deleted profile.")
            profile_entries_removed = len(plan.get("profiles", []))
            deployment_after = load_vortex_leveldb_prefix(
                root, "persistent###deployment###", logger, db_factory=db_factory,
            )
            persistent_deployment = deployment_after.get("persistent", {}).get("deployment", {}) if isinstance(deployment_after.get("persistent"), dict) else {}
            for branch_name in ("needToDeploy", "purged"):
                branch = persistent_deployment.get(branch_name) if isinstance(persistent_deployment, dict) else None
                if isinstance(branch, dict) and any(str(key).casefold() == game_id.casefold() for key in branch):
                    raise RuntimeError(
                        f"Vortex full-game cleanup could not be verified; persistent.deployment.{branch_name} still references {game_id}."
                    )
            history_after = load_vortex_leveldb_prefix(
                root, "persistent###history###", logger, db_factory=db_factory,
            )
            persistent_history = history_after.get("persistent", {}).get("history", {}) if isinstance(history_after.get("persistent"), dict) else {}
            history_stacks_after = persistent_history.get("historyStacks", {}) if isinstance(persistent_history, dict) else {}
            mod_history_after = history_stacks_after.get("mods", []) if isinstance(history_stacks_after, dict) else []
            if isinstance(mod_history_after, list) and any(
                isinstance(item, dict) and str(item.get("gameId") or "").casefold() == game_id.casefold()
                for item in mod_history_after
            ):
                raise RuntimeError(
                    f"Vortex full-game cleanup could not be verified; mod history still references {game_id}."
                )
        from .vortex_leveldb import load_vortex_leveldb_prefix
        deleted_ids = {str(value).casefold() for value in plan.get("vortex_deleted_download_ids", [])}
        if deleted_ids:
            verified = load_vortex_leveldb_prefix(
                root, "persistent###downloads###files###", logger, db_factory=db_factory,
            )
            persistent_after = verified.get("persistent", {}) if isinstance(verified.get("persistent"), dict) else {}
            downloads_after = persistent_after.get("downloads", {}) if isinstance(persistent_after.get("downloads"), dict) else {}
            files_after = downloads_after.get("files", {}) if isinstance(downloads_after.get("files"), dict) else {}
            leftovers = sorted(deleted_ids.intersection(str(key).casefold() for key in files_after))
            if leftovers:
                raise RuntimeError(
                    "Vortex archive cleanup write-back could not be verified; remaining download records: "
                    + ", ".join(leftovers[:20])
                )
        if plan.get("vortex_forget_game_applied"):
            from .vortex_leveldb import load_vortex_leveldb_prefix
            # Verify the full game-specific metadata purge. Global downloads and
            # all unrelated game records must remain available.
            mods_state = load_vortex_leveldb_prefix(root, "persistent###mods###", logger, db_factory=db_factory)
            mods_after = mods_state.get("persistent", {}).get("mods", {}) if isinstance(mods_state.get("persistent"), dict) else {}
            if isinstance(mods_after, dict) and any(str(key).casefold() == game_id.casefold() for key in mods_after):
                raise RuntimeError(f"Vortex forget-game verification failed: persistent.mods still contains {game_id}.")
            profiles_state = load_vortex_leveldb_prefix(root, "persistent###profiles###", logger, db_factory=db_factory)
            if _vortex_game_profile_entries(profiles_state, game_id):
                raise RuntimeError(f"Vortex forget-game verification failed: profile records still reference {game_id}.")
            game_mode_state = load_vortex_leveldb_prefix(root, "settings###gameMode###", logger, db_factory=db_factory)
            settings_after = game_mode_state.get("settings", {}) if isinstance(game_mode_state.get("settings"), dict) else {}
            game_mode_after = settings_after.get("gameMode", {}) if isinstance(settings_after.get("gameMode"), dict) else {}
            discovered_after = game_mode_after.get("discovered", {}) if isinstance(game_mode_after.get("discovered"), dict) else {}
            hidden_after = game_mode_after.get("hidden", {}) if isinstance(game_mode_after.get("hidden"), dict) else {}
            # Stop Managing returns the game to Vortex' Unmanaged list. Keep
            # the discovery record and the user's hidden/unhidden preference.
            if plan.get("vortex_forget_game_discovered_present") and not any(
                str(key).casefold() == game_id.casefold() for key in discovered_after
            ):
                raise RuntimeError(f"Vortex stop-managing verification failed: the discovered game entry for {game_id} was lost.")
            if plan.get("vortex_forget_game_hidden_present") and not any(
                str(key).casefold() == game_id.casefold() for key in hidden_after
            ):
                raise RuntimeError(f"Vortex stop-managing verification failed: the hidden preference for {game_id} was lost.")
            for current_key in ("current", "active", "activeGame"):
                current_value = game_mode_after.get(current_key)
                if isinstance(current_value, str) and current_value.casefold() == game_id.casefold():
                    raise RuntimeError(f"Vortex forget-game verification failed: settings.gameMode.{current_key} still references {game_id}.")
            settings_mods_state = load_vortex_leveldb_prefix(root, "settings###mods###", logger, db_factory=db_factory)
            settings_mods_after = settings_mods_state.get("settings", {}).get("mods", {}) if isinstance(settings_mods_state.get("settings"), dict) else {}
            if isinstance(settings_mods_after, dict):
                for branch_name, branch in settings_mods_after.items():
                    if isinstance(branch, dict) and any(str(key).casefold() == game_id.casefold() for key in branch):
                        raise RuntimeError(f"Vortex forget-game verification failed: settings.mods.{branch_name} still references {game_id}.")
            profile_settings_state = load_vortex_leveldb_prefix(
                root, "settings###profiles###", logger, db_factory=db_factory,
            )
            profiles_settings_after = (
                profile_settings_state.get("settings", {}).get("profiles", {})
                if isinstance(profile_settings_state.get("settings"), dict) else {}
            )
            last_active_after = (
                profiles_settings_after.get("lastActiveProfile", {})
                if isinstance(profiles_settings_after, dict) else {}
            )
            if isinstance(last_active_after, dict) and any(
                str(key).casefold() == game_id.casefold() for key in last_active_after
            ):
                raise RuntimeError(
                    f"Vortex stop-managing verification failed: settings.profiles.lastActiveProfile still references {game_id}."
                )
            removed_profile_ids = {
                str(value).casefold() for value in plan.get("vortex_forget_game_profile_ids", []) if value
            }
            for current_key in ("activeProfileId", "nextProfileId"):
                current_after = str(
                    profiles_settings_after.get(current_key) or ""
                ).casefold() if isinstance(profiles_settings_after, dict) else ""
                if current_after and current_after in removed_profile_ids:
                    raise RuntimeError(
                        f"Vortex stop-managing verification failed: settings.profiles.{current_key} still points to a removed profile."
                    )
            # persistent.downloads is intentionally not read-modified or verified here.
            # Its records, game associations and archive paths must remain intact.
            deployment_state = load_vortex_leveldb_prefix(root, "persistent###deployment###", logger, db_factory=db_factory)
            persistent_deployment = deployment_state.get("persistent", {}).get("deployment", {}) if isinstance(deployment_state.get("persistent"), dict) else {}
            for branch_name in ("needToDeploy", "purged"):
                branch = persistent_deployment.get(branch_name, {}) if isinstance(persistent_deployment, dict) else {}
                if isinstance(branch, dict) and any(str(key).casefold() == game_id.casefold() for key in branch):
                    raise RuntimeError(f"Vortex forget-game verification failed: persistent.deployment.{branch_name} still references {game_id}.")
            history_state = load_vortex_leveldb_prefix(root, "persistent###history###", logger, db_factory=db_factory)
            persistent_history = history_state.get("persistent", {}).get("history", {}) if isinstance(history_state.get("persistent"), dict) else {}
            stacks = persistent_history.get("historyStacks", {}) if isinstance(persistent_history, dict) else {}
            history_mods = stacks.get("mods", []) if isinstance(stacks, dict) else []
            if isinstance(history_mods, list) and any(isinstance(item, dict) and str(item.get("gameId") or "").casefold() == game_id.casefold() for item in history_mods):
                raise RuntimeError(f"Vortex forget-game verification failed: mod history still references {game_id}.")
            profile_entries_removed = len(plan.get("vortex_forget_game_profile_ids", []))
        if mode != "uninstalled_archives":
            deleted_keys = {str(item.get("key") or "").casefold() for item in plan.get("delete", [])}
            if deleted_keys or plan.get("vortex_mods_reset_complete"):
                verified = load_vortex_leveldb_prefix(
                    root, f"persistent###mods###{game_id}###", logger, db_factory=db_factory,
                )
                persistent_after = verified.get("persistent", {}) if isinstance(verified.get("persistent"), dict) else {}
                mods_after = persistent_after.get("mods", {}) if isinstance(persistent_after.get("mods"), dict) else {}
                remaining_mods = next((value for key, value in mods_after.items()
                                       if str(key).casefold() == game_id.casefold() and isinstance(value, dict)), {})
                if plan.get("vortex_mods_reset_complete"):
                    leftovers = sorted(str(key) for key in remaining_mods)
                else:
                    leftovers = sorted(deleted_keys.intersection(str(key).casefold() for key in remaining_mods))
                if leftovers:
                    raise RuntimeError(
                        "Vortex cleanup write-back could not be verified; remaining mod records: "
                        + ", ".join(leftovers[:20])
                    )
        # Only scrub recovery snapshots after the live LevelDB reset has been
        # written and read back successfully. If the DB write fails, the old
        # snapshots remain available as recovery points.
        if plan.get("vortex_full_game_reset") and snapshot_rewrites:
            rewritten = _rewrite_vortex_state_backup_snapshots(
                snapshot_rewrites, game_id, logger,
            )
            logger.info(
                "Vortex state backup cleanup completed after verified LevelDB reset: rewritten_snapshots=%d game=%s",
                rewritten, game_id,
            )
    return profile_entries_removed, db_rows_deleted


def _cleanup_fingerprint_change_details(old: dict[str, Any], new: dict[str, Any]) -> str:
    """Explain which protected cleanup-plan component changed since preview."""
    changed: list[str] = []
    for key, label in (
        ("manager", "manager"), ("root", "selected root"), ("game_id", "game identity"),
        ("mode", "cleanup mode"), ("keep", "protected-item list"),
        ("delete", "delete-item list"), ("paths_to_trash", "delete paths"),
        ("profiles", "profile membership"),
    ):
        if old.get(key) != new.get(key):
            changed.append(label)
    old_game = old.get("gamefolder") if isinstance(old.get("gamefolder"), dict) else {}
    new_game = new.get("gamefolder") if isinstance(new.get("gamefolder"), dict) else {}
    if old_game.get("scan_fingerprint") != new_game.get("scan_fingerprint"):
        changed.append("game-folder entries, file sizes, or last-write times")
    if old_game.get("addon_categories") != new_game.get("addon_categories"):
        changed.append("add-on protection categories")
    if old_game.get("keep_patterns") != new_game.get("keep_patterns"):
        changed.append("game-folder protection rules")

    for key, label in (
        ("vortex_game_category_inventory", "Vortex game-category inventory"),
        ("vortex_game_category_payload_inventory", "Vortex payload inventory"),
        ("vortex_game_category_required_paths", "Vortex category delete paths"),
        ("vortex_game_category_registered_mods", "Vortex registered mod count"),
        ("vortex_game_category_profile_count", "Vortex profile count"),
    ):
        if old.get(key) != new.get(key):
            changed.append(label)

    old_mo2_inventory = old.get("mo2_game_category_payload_inventory")
    new_mo2_inventory = new.get("mo2_game_category_payload_inventory")
    if old_mo2_inventory != new_mo2_inventory:
        old_mo2_inventory = old_mo2_inventory if isinstance(old_mo2_inventory, dict) else {}
        new_mo2_inventory = new_mo2_inventory if isinstance(new_mo2_inventory, dict) else {}
        details: list[str] = []
        for raw_root in sorted(set(old_mo2_inventory) | set(new_mo2_inventory), key=str.casefold):
            before = old_mo2_inventory.get(raw_root) if isinstance(old_mo2_inventory.get(raw_root), dict) else {}
            after = new_mo2_inventory.get(raw_root) if isinstance(new_mo2_inventory.get(raw_root), dict) else {}
            fields = [
                key for key in ("files", "folders", "entries", "bytes", "directories_scanned", "fingerprint")
                if before.get(key) != after.get(key)
            ]
            if fields:
                details.append(f"{Path(str(raw_root)).name}: {', '.join(fields)}")
        changed.append("MO2 payload inventory" + (" (" + "; ".join(details[:6]) + ")" if details else ""))

    for key, label in (
        ("mo2_game_category_inventory", "MO2 game-category inventory"),
        ("mo2_game_category_roots", "MO2 category delete paths"),
        ("mo2_game_category_mod_count", "MO2 mod count"),
        ("mo2_game_category_profile_count", "MO2 profile count"),
    ):
        if old.get(key) != new.get(key):
            changed.append(label)

    old_purge = old.get("vortex_game_category_deployment_purge")
    new_purge = new.get("vortex_game_category_deployment_purge")
    if isinstance(old_purge, dict) or isinstance(new_purge, dict):
        old_purge = old_purge if isinstance(old_purge, dict) else {}
        new_purge = new_purge if isinstance(new_purge, dict) else {}
        purge_fields = sorted(
            key for key in set(old_purge) | set(new_purge)
            if key != "phase_timings" and old_purge.get(key) != new_purge.get(key)
        )
        if purge_fields:
            changed.append("Vortex deployment plan fields: " + ", ".join(purge_fields))
    return ", ".join(changed) if changed else "other cleanup metadata or protection-list contents"


def _gamefolder_only_planned_delete_roots_disappeared(
    old: dict[str, Any], new: dict[str, Any],
) -> list[str] | None:
    """Return stale-preview delete roots that are now absent, or None if unsafe.

    This deliberately applies only to standalone GameFolder plans. It accepts
    no new entries, changed file size/mtime, changed keep/protection rules,
    changed safety findings, or changed protected content. The private scan
    manifests must prove that every inventory difference is confined to a
    delete root that was explicitly approved in the old preview and is now
    absent from disk.
    """
    if str(old.get("manager") or "").casefold() != "gamefolder":
        return None
    if str(new.get("manager") or "").casefold() != "gamefolder":
        return None

    old_game = old.get("gamefolder") if isinstance(old.get("gamefolder"), dict) else {}
    new_game = new.get("gamefolder") if isinstance(new.get("gamefolder"), dict) else {}
    if not old_game or not new_game:
        return None

    # All selection- and protection-relevant values must remain identical.
    if any(old.get(key) != new.get(key) for key in (
        "manager", "root", "game_id", "game_name", "mode", "keep", "profiles", "warnings",
    )):
        return None
    stable_game_keys = (
        "root", "game_id", "game_name", "variant", "mode", "rules_file",
        "rules_fingerprint", "required_patterns", "keep_patterns",
        "base_game_keep_patterns", "addon_categories", "keep",
        "scan_safety_issues",
    )
    if any(old_game.get(key) != new_game.get(key) for key in stable_game_keys):
        return None
    if old_game.get("scan_safety_issues") or new_game.get("scan_safety_issues"):
        return None

    old_paths = { _cleanup_path_key(value): str(value) for value in old.get("paths_to_trash", []) }
    new_paths = { _cleanup_path_key(value): str(value) for value in new.get("paths_to_trash", []) }
    if not old_paths or not set(new_paths).issubset(old_paths):
        return None
    vanished_keys = set(old_paths) - set(new_paths)
    if not vanished_keys:
        return None
    vanished_paths = [old_paths[key] for key in sorted(vanished_keys)]
    if any(_cleanup_source_path_state(value) != "missing" for value in vanished_paths):
        return None

    root = Path(str(old_game.get("root") or ""))
    vanished_relatives: set[str] = set()
    for raw_path in vanished_paths:
        try:
            relative = Path(raw_path).relative_to(root).as_posix().casefold()
        except ValueError:
            return None
        if not relative or relative == ".":
            return None
        vanished_relatives.add(relative)

    def filter_rows(rows: Any) -> list[Any] | None:
        if not isinstance(rows, list):
            return None
        return [
            row for row in rows
            if not isinstance(row, dict)
            or str(row.get("key") or "").replace("\\", "/").casefold() not in vanished_relatives
        ]

    old_delete = filter_rows(old.get("delete"))
    old_game_delete = filter_rows(old_game.get("delete"))
    if old_delete is None or old_game_delete is None:
        return None
    if old_delete != new.get("delete") or old_game_delete != new_game.get("delete"):
        return None
    if set(new_paths) != set(old_paths) - vanished_keys:
        return None
    if sorted(_cleanup_path_key(value) for value in new_game.get("paths_to_trash", [])) != sorted(new_paths):
        return None

    def path_list_after_removal(values: Any) -> list[str] | None:
        if not isinstance(values, list):
            return None
        remaining: list[str] = []
        for raw in values:
            path = Path(str(raw))
            try:
                relative = path.relative_to(root).as_posix().casefold()
            except ValueError:
                return None
            covered = any(
                relative == removed or relative.startswith(removed + "/")
                for removed in vanished_relatives
            )
            if not covered:
                remaining.append(str(raw))
        return remaining

    for key in ("empty_directory_paths", "vortex_marker_paths"):
        expected = path_list_after_removal(old_game.get(key))
        if expected is None or expected != new_game.get(key):
            return None

    old_manifest = old.get("_gamefolder_scan_manifest")
    new_manifest = new.get("_gamefolder_scan_manifest")
    if not isinstance(old_manifest, dict) or not isinstance(new_manifest, dict):
        return None
    old_manifest = {str(key).casefold(): str(value) for key, value in old_manifest.items()}
    new_manifest = {str(key).casefold(): str(value) for key, value in new_manifest.items()}
    old_keys, new_keys = set(old_manifest), set(new_manifest)
    removed_keys = old_keys - new_keys
    added_keys = new_keys - old_keys
    changed_keys = {
        key for key in old_keys & new_keys if old_manifest[key] != new_manifest[key]
    }
    expected_removed = {
        key for key in old_keys
        if any(key == relative or key.startswith(relative + "/") for relative in vanished_relatives)
    }
    if added_keys or changed_keys or removed_keys != expected_removed:
        return None

    return vanished_paths


def execute_cleanup_plan(
    plan: dict[str, Any],
    *,
    logger: logging.Logger | None = None,
    platform_name: str | None = None,
    db_factory: Callable[..., Any] | None = None,
    shell_owner_hwnd: int | None = None,
    progress_callback: Callable[[str, int, int], Any] | None = None,
) -> dict[str, Any]:
    """Apply a preview after revalidation and the platform's delete confirmation."""
    log = logger or logging.getLogger("mvtb.cleanup")
    total_started = time.perf_counter()
    manager = str(plan.get("manager") or "")
    manager_key = manager.casefold()
    _emit_cleanup_progress(progress_callback, "revalidating", 0, 0)
    manager_close_started = time.perf_counter()
    if manager_key != "gamefolder":
        from .vortex_direct import ensure_mod_managers_closed
        ensure_mod_managers_closed(platform_name=platform_name, manager_names=(manager,))
    manager_close_seconds = time.perf_counter() - manager_close_started
    # Rebuild from the exact selected options so the approved preview cannot
    # silently drift while the user is reviewing it.
    mode = str(plan.get("mode") or "")
    root = str(plan.get("root") or "")
    game_id = str(plan.get("game_id") or "")
    gamefolder = plan.get("gamefolder") if isinstance(plan.get("gamefolder"), dict) else None
    # Written first, so that a stopped run also shows which instance it changed.
    log.info(
        "Cleanup started: manager=%s instance=%s game=%s mode=%s",
        manager, root or (gamefolder or {}).get("root"), game_id, mode or "gamefolder",
    )
    revalidation_started = time.perf_counter()
    if manager_key == "gamefolder":
        if not gamefolder:
            raise ValueError("Standalone game-folder cleanup plan is missing its selected folder details.")
        fresh = build_cleanup_plan(
            "GameFolder", root, game_folder=gamefolder.get("root"),
            rules_file=gamefolder.get("rules_file"),
        )
    else:
        fresh = build_cleanup_plan(
            manager, root, game_id=game_id, mode=mode or None,
            game_folder=(gamefolder.get("root") if gamefolder else None),
            game_variant=(gamefolder.get("variant") if gamefolder else None),
            rules_file=(gamefolder.get("rules_file") if gamefolder else None),
            forget_game=bool(plan.get("vortex_forget_game")),
        )
    already_missing_before_execution: list[str] = []
    if fresh.get("fingerprint") != plan.get("fingerprint"):
        vanished = _gamefolder_only_planned_delete_roots_disappeared(plan, fresh)
        if manager_key == "gamefolder" and vanished is not None:
            already_missing_before_execution = vanished
            log.info(
                "Cleanup preview reconciled: already_missing_before_execution=%d remaining_delete_paths=%d; "
                "all inventory differences were confined to previously approved delete roots.",
                len(vanished), len(fresh.get("paths_to_trash", [])),
            )
            # Continue against the fresh plan so the vanished paths are not
            # sent to Windows Shell again and cannot be mistaken for failures.
            plan = fresh
            gamefolder = plan.get("gamefolder") if isinstance(plan.get("gamefolder"), dict) else None
        else:
            details = _cleanup_fingerprint_change_details(plan, fresh)
            raise RuntimeError(
                "The cleanup target changed after the preview (detected difference: " + details + "). "
                "Nothing was deleted; create a new preview."
            )
    revalidation_seconds = time.perf_counter() - revalidation_started
    _emit_cleanup_progress(progress_callback, "validating", 0, 0)
    safety_issues = fresh.get("_payload_safety_issues") or []
    if safety_issues:
        sample = "; ".join(str(value) for value in safety_issues[:8])
        raise ValueError(
            "Cleanup was stopped because a selected payload contains a symbolic link, junction, "
            "or unreadable path. Nothing was moved. Create a new preview after resolving it. " + sample
        )

    path_validation_started = time.perf_counter()
    paths = [Path(value) for value in plan.get("paths_to_trash", [])]
    # Resolve each approved root once, rather than resolving every root for
    # every download/archive path during validation.
    approved_roots: list[Path] = []
    if manager_key == "mo2":
        approved_roots.append(Path(mo2_instance_paths(resolve_mo2_instance(root))["mods"]).resolve())
        if plan.get("mo2_game_category"):
            approved_roots.extend(
                Path(value).resolve(strict=False)
                for value in plan.get("mo2_game_category_roots", []) if value
            )
        downloads_root = _mo2_download_dir(Path(root))
        if downloads_root is not None:
            approved_roots.append(downloads_root.resolve())
        if gamefolder:
            approved_roots.append(Path(gamefolder["root"]).resolve())
    elif manager_key == "vortex":
        approved_roots.append(Path(plan.get("staging_root") or "/__no_staging_root__").resolve(strict=False))
        if plan.get("download_root"):
            approved_roots.append(Path(plan["download_root"]).resolve(strict=False))
        approved_roots.extend(
            Path(value).resolve(strict=False) for value in plan.get("vortex_game_data_roots", []) if value
        )
        if plan.get("vortex_game_category"):
            approved_roots.extend(
                Path(value).resolve(strict=False)
                for value in plan.get("vortex_game_category_required_paths", []) if value
            )
        if gamefolder:
            approved_roots.append(Path(gamefolder["root"]).resolve())
    elif manager_key == "gamefolder":
        if not gamefolder:
            raise ValueError("Standalone game-folder cleanup plan is missing its selected folder details.")
        approved_roots.append(Path(gamefolder["root"]).resolve())
    else:
        raise ValueError(f"Unsupported cleanup manager: {manager}")

    full_vortex_reset = manager_key == "vortex" and mode == "all"
    staging_protected = Path(str(plan.get("staging_root") or "/__no_staging_root__")).resolve(strict=False) if full_vortex_reset else None
    download_protected = Path(str(plan.get("download_root") or "/__no_download_root__")).resolve(strict=False) if full_vortex_reset else None
    game_protected = Path(str(plan.get("game_location") or "/__no_game_location__")).resolve(strict=False) if full_vortex_reset else None
    allowed_mod_payloads = {
        _cleanup_path_key(str(item.get("path") or ""))
        for item in plan.get("delete", []) if item.get("path")
    } if full_vortex_reset else set()
    if full_vortex_reset:
        allowed_mod_payloads.update(
            _cleanup_path_key(str(value)) for value in plan.get("vortex_staging_payload_paths", []) if value
        )
    forget_game_path = str(plan.get("vortex_forget_game_path") or "")
    expected_forget_game_root = (Path(root) / game_id).resolve(strict=False) if (manager_key == "vortex" and plan.get("vortex_forget_game")) else None
    category_required_keys = {
        _cleanup_path_key(value)
        for value in plan.get("vortex_game_category_required_paths", []) if value
    } if manager_key == "vortex" and plan.get("vortex_game_category") else set()
    mo2_category_root_keys = {
        _cleanup_path_key(value) for value in plan.get("mo2_game_category_roots", []) if value
    } if manager_key == "mo2" and bool(plan.get("mo2_game_category")) else set()
    mo2_download_protected = Path(str(plan.get("mo2_download_root") or "")).resolve(strict=False) if (
        manager_key == "mo2" and plan.get("mo2_game_category") and plan.get("mo2_download_root")
    ) else None
    for path in paths:
        if manager_key == "mo2" and plan.get("mo2_game_category"):
            if _cleanup_path_key(path) not in mo2_category_root_keys:
                raise ValueError(f"Refusing an unapproved MO2 game-category payload path: {path}")
            resolved_category_path = path.resolve(strict=False)
            if resolved_category_path == Path(root).resolve(strict=False):
                raise ValueError("Refusing to delete the MO2 instance root itself.")
            if mo2_download_protected is not None and mo2_download_protected.exists():
                if (_path_is_same_or_inside(mo2_download_protected, resolved_category_path)
                        or _path_is_same_or_inside(resolved_category_path, mo2_download_protected)):
                    raise ValueError(
                        f"Refusing to delete an MO2 category directory that overlaps the protected downloads folder: {path}"
                    )
        if manager_key == "vortex" and plan.get("vortex_forget_game"):
            if expected_forget_game_root is None:
                raise ValueError("The selected Vortex game data folder could not be resolved safely.")
            if plan.get("vortex_game_category"):
                if _cleanup_path_key(path) not in category_required_keys:
                    raise ValueError(f"Refusing an unapproved Vortex game-category payload path: {path}")
                if _cleanup_path_key(path) == _cleanup_path_key(expected_forget_game_root):
                    if not forget_game_path or _cleanup_path_key(path) != _cleanup_path_key(forget_game_path):
                        raise ValueError("The Vortex game data folder changed after preview; create a new cleanup preview.")
            else:
                if _cleanup_path_key(path) == _cleanup_path_key(expected_forget_game_root):
                    if not forget_game_path or _cleanup_path_key(path) != _cleanup_path_key(forget_game_path):
                        raise ValueError("The Vortex game data folder changed after preview; create a new cleanup preview.")
                elif _cleanup_path_key(path).startswith(_cleanup_path_key(expected_forget_game_root) + os.sep):
                    raise ValueError(f"Refusing an unapproved nested payload inside the Vortex game data folder: {path}")
        if full_vortex_reset:
            path_resolved = path.resolve(strict=False)
            if download_protected and _path_is_same_or_inside(path_resolved, download_protected):
                raise ValueError(f"Full-game cleanup attempted to include the protected downloads folder: {path}")
            if game_protected and _path_is_same_or_inside(path_resolved, game_protected):
                raise ValueError(f"Full-game cleanup attempted to include the protected game installation: {path}")
            if staging_protected and _path_is_same_or_inside(path_resolved, staging_protected):
                if _cleanup_path_key(path_resolved) not in allowed_mod_payloads:
                    raise ValueError(
                        f"Full-game cleanup attempted to remove the staging root or unapproved staging data: {path}"
                    )
            for protected in (staging_protected, download_protected, game_protected):
                if protected is not None and _path_is_same_or_inside(protected, path_resolved):
                    raise ValueError(
                        f"Full-game cleanup attempted to remove a parent folder containing protected data: {path}"
                    )
        try:
            path_info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise OSError(f"Could not inspect approved cleanup path {path}: {exc}") from exc
        if stat.S_ISLNK(path_info.st_mode) or bool(
            getattr(path_info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise ValueError(f"Refusing to delete a symbolic link or reparse point: {path}")
        try:
            resolved_path = path.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Could not safely resolve cleanup path: {path}: {exc}") from exc
        if not any(_inside_lexical(resolved_path, approved_root) for approved_root in approved_roots):
            if manager_key == "mo2":
                raise ValueError(f"Cleanup path is outside approved MO2/game-folder roots: {path}")
            if manager_key == "vortex":
                raise ValueError(f"Cleanup path is outside approved Vortex/game-folder roots: {path}")
            raise ValueError(f"Cleanup path is outside the selected game folder: {path}")

    path_validation_seconds = time.perf_counter() - path_validation_started
    # Move payloads first. IFileOperation callbacks now provide the actual
    # per-item HRESULTs. A partial batch updates only metadata rows whose own
    # staging/mod payload was positively confirmed as recycled.
    permanently_deleted_paths: list[str] = []
    permanent_delete_stats: dict[str, int] = {}
    deployment_purge_stats: dict[str, int] = {
        "files_unlinked": 0, "external_preserved": 0, "already_missing": 0,
    }
    deployment_manifest_removed = False
    is_vortex_game_category = manager_key == "vortex" and bool(plan.get("vortex_game_category"))
    is_mo2_game_category = manager_key == "mo2" and bool(plan.get("mo2_game_category"))
    mo2_prepared = False
    recycle_started = time.perf_counter()
    if is_mo2_game_category:
        initially_present = [str(path) for path in paths if os.path.lexists(path)]
        already_missing_paths = [str(path) for path in paths if not os.path.lexists(path)]
        inventory = plan.get("mo2_game_category_payload_inventory")
        inventory = inventory if isinstance(inventory, dict) else {}
        try:
            permanent_delete_stats = _permanently_delete_vortex_category_paths(
                [str(path) for path in paths], inventory, progress_callback, manager_name="MO2",
            )
            remaining = [str(path) for path in paths if os.path.lexists(path)]
            if remaining:
                raise RuntimeError("Some approved MO2 game-category paths still exist: " + ", ".join(remaining[:10]))
            permanently_deleted_paths = initially_present
            log.info(
                "MO2 game-category filesystem removal confirmed: game=%s roots=%d mods=%d profiles=%d "
                "files=%d folders=%d entries=%d downloads=preserved",
                game_id, len(permanently_deleted_paths), plan.get("mo2_game_category_mod_count", 0),
                plan.get("mo2_game_category_profile_count", 0), permanent_delete_stats.get("files_removed", 0),
                permanent_delete_stats.get("directories_removed", 0), permanent_delete_stats.get("entries_removed", 0),
            )
        except Exception as exc:
            remaining = [str(path) for path in paths if os.path.lexists(path)]
            log.error(
                "MO2 game-category filesystem removal incomplete: game=%s planned_roots=%d remaining_roots=%d; %s",
                game_id, len(paths), len(remaining), exc,
            )
            raise RuntimeError(
                "MO2 game-category removal was only partially completed. MO2 configuration and downloads were left unchanged. "
                "Some files may already have been deleted; inspect the listed directories and create a fresh preview. "
                f"Remaining paths: {', '.join(remaining[:8]) or 'none'}; error: {exc}"
            ) from exc
        mo2_prepared = _prepare_empty_mo2_instance(plan, log)
        trashed = []
        newly_recycled_paths = []
        recycle_seconds = time.perf_counter() - recycle_started
    elif is_vortex_game_category:
        # Purge exact manifest-tracked hardlinks/symlinks when a trustworthy
        # manifest and staging source are available. Otherwise, this is the
        # explicit Stop-Managing-Anyway fallback: preserve actual game-folder
        # files and remove only the selected Vortex user/profile roots.
        deployment_purge_stats = _purge_vortex_deployment_links_from_manifest(
            plan, progress_callback,
        )
        initially_present = [str(path) for path in paths if os.path.lexists(path)]
        already_missing_paths = [str(path) for path in paths if not os.path.lexists(path)]
        inventory = plan.get("vortex_game_category_payload_inventory")
        inventory = inventory if isinstance(inventory, dict) else {}
        try:
            permanent_delete_stats = _permanently_delete_vortex_category_paths(
                [str(path) for path in paths], inventory, progress_callback,
            )
            remaining = [str(path) for path in paths if os.path.lexists(path)]
            if remaining:
                raise RuntimeError("Some approved Vortex game-category paths still exist: " + ", ".join(remaining[:10]))
            deployment_manifest_removed = _remove_vortex_deployment_manifest_after_category_delete(plan)
            permanently_deleted_paths = initially_present
            log.info(
                "Vortex stop-managing filesystem removal confirmed: game=%s roots=%d "
                "files=%d folders=%d entries=%d staging_missing=%s deployed_links_unlinked=%d "
                "external_deployed_files_preserved=%d manifest_removed=%s downloads=preserved",
                game_id, len(permanently_deleted_paths), permanent_delete_stats.get("files_removed", 0),
                permanent_delete_stats.get("directories_removed", 0), permanent_delete_stats.get("entries_removed", 0),
                bool(plan.get("vortex_forget_game_staging_missing")), deployment_purge_stats.get("files_unlinked", 0),
                deployment_purge_stats.get("external_preserved", 0), deployment_manifest_removed,
            )
        except Exception as exc:
            remaining = [str(path) for path in paths if os.path.lexists(path)]
            log.error(
                "Vortex stop-managing-anyway filesystem removal incomplete: game=%s planned_roots=%d "
                "remaining_roots=%d; LevelDB metadata was NOT changed: %s",
                game_id, len(paths), len(remaining), exc,
            )
            raise RuntimeError(
                "Vortex game-category removal was only partially completed. "
                "Vortex database metadata and all download records were left unchanged. "
                "Some files may already have been deleted; create a fresh preview and retry. "
                f"Remaining paths: {', '.join(remaining[:8]) or 'none'}; error: {exc}"
            ) from exc
        trashed = []
        newly_recycled_paths = []
        recycle_seconds = time.perf_counter() - recycle_started
    else:
        recycle_started = time.perf_counter()
        _emit_cleanup_progress(progress_callback, "recycling_started", 0, len(paths))
        try:
            recycle_kwargs: dict[str, Any] = {
                "nested_reparse_checked": True,
                "shell_owner_hwnd": shell_owner_hwnd,
            }
            if progress_callback is not None:
                recycle_kwargs["progress_callback"] = progress_callback
            recycle_result = _send_to_recycle_bin(paths, **recycle_kwargs)
            trashed = [*recycle_result.recycled_paths, *recycle_result.already_missing_paths]
            newly_recycled_paths = list(recycle_result.recycled_paths)
            already_missing_paths = list(already_missing_before_execution)
            already_missing_paths.extend(recycle_result.already_missing_paths)
        except CleanupOperationAborted as exc:
            trashed = list(exc.succeeded_paths)
            already_missing_paths = list(already_missing_before_execution)
            already_missing_paths.extend(exc.already_missing_paths)
            already_missing_keys = {_cleanup_path_key(value) for value in already_missing_paths}
            newly_recycled_paths = [
                value for value in trashed if _cleanup_path_key(value) not in already_missing_keys
            ]
            partial_plan = _cleanup_plan_for_confirmed_paths(plan, trashed)
            metadata_updated = 0
            metadata_started = time.perf_counter()
            try:
                # Standalone GameFolder cleanup has no MO2/Vortex manager database
                # to update. Avoid presenting the expected zero as a failed update.
                if trashed and manager_key != "gamefolder":
                    _emit_cleanup_progress(progress_callback, "metadata", 0, 0)
                    partial_profiles, partial_db_rows = _apply_cleanup_metadata(
                        partial_plan, logger=log, db_factory=db_factory,
                    )
                    metadata_updated = partial_profiles + partial_db_rows
            except Exception as metadata_exc:
                raise RuntimeError(
                    _tr_source('Windows/Papierkorb-Vorgang wurde nach {__mvtb_0}/{__mvtb_1} bestätigten Pfaden unterbrochen. Die Metadaten-Bereinigung für den bestätigten Teil ist fehlgeschlagen: {__mvtb_2}. Bitte keine erneute Bereinigung starten, bevor der Managerzustand geprüft wurde.', __mvtb_0=len(trashed), __mvtb_1=len(paths), __mvtb_2=metadata_exc)
                ) from metadata_exc
            metadata_elapsed = time.perf_counter() - metadata_started
            recycle_seconds = time.perf_counter() - recycle_started
            remaining_count = len(exc.failed_paths) + len(exc.unknown_paths)
            if manager_key == "gamefolder":
                metadata_message = _tr_source('Bei einer eigenständigen GameFolder-Bereinigung gibt es keine MO2-/Vortex-Metadaten zu aktualisieren.')
                metadata_log_value = "not_applicable"
            else:
                metadata_message = _tr_source('Für den bestätigten Teil wurden {__mvtb_0} Metadaten-Einträge aktualisiert.', __mvtb_0=metadata_updated)
                metadata_log_value = str(metadata_updated)
            detail = (
                _tr_source('{__mvtb_0} Teilbereinigung: {__mvtb_1}/{__mvtb_2} Pfade sicher abgeschlossen; davon {__mvtb_3} neu in den Papierkorb verschoben, {__mvtb_4} bereits vorher nicht mehr vorhanden; {__mvtb_5} Pfade sind fehlgeschlagen oder nicht eindeutig. {__mvtb_6} Nicht bestätigte Einträge und deren Metadaten wurden beibehalten. Bitte Papierkorb prüfen und eine neue Bereinigungsvorschau erstellen.', __mvtb_0=exc, __mvtb_1=len(set(_cleanup_path_key(value) for value in trashed) | set(_cleanup_path_key(value) for value in already_missing_before_execution)), __mvtb_2=len(paths) + len(already_missing_before_execution), __mvtb_3=len(newly_recycled_paths), __mvtb_4=len(already_missing_paths), __mvtb_5=remaining_count, __mvtb_6=metadata_message)
            )
            log.warning(
                "Cleanup interrupted with per-item results: planned_paths=%d confirmed_recycled=%d already_missing=%d failed=%d unknown=%d metadata_updates=%s recycle_seconds=%.3f metadata_seconds=%.3f",
                len(paths) + len(already_missing_before_execution), len(newly_recycled_paths),
                len(already_missing_paths), len(exc.failed_paths), len(exc.unknown_paths),
                metadata_log_value, recycle_seconds, metadata_elapsed,
            )
            raise CleanupOperationAborted(
                detail, succeeded_paths=trashed, failed_paths=exc.failed_paths,
                unknown_paths=exc.unknown_paths, already_missing_paths=already_missing_paths,
                shell_aborted=exc.shell_aborted,
                metadata_updated=metadata_updated,
            ) from exc
        recycle_seconds = time.perf_counter() - recycle_started

    if already_missing_paths:
        log.info(
            "Cleanup completed with pre-existing absent paths: newly_recycled=%d already_missing=%d",
            len(newly_recycled_paths), len(already_missing_paths),
        )

    # No partial state remains: apply and read back the complete approved
    # manager metadata only after every requested payload has been confirmed.
    metadata_started = time.perf_counter()
    _emit_cleanup_progress(progress_callback, "metadata", 0, 0)
    metadata_plan = plan
    if is_vortex_game_category:
        confirmed_category_paths = [
            *permanently_deleted_paths, *already_missing_paths, *already_missing_before_execution,
        ]
        metadata_plan = _cleanup_plan_for_confirmed_paths(plan, confirmed_category_paths)
        if not metadata_plan.get("vortex_forget_game_applied"):
            raise RuntimeError(
                "Vortex Stop Managing was not committed because one or more approved game/profile data paths "
                "could not be confirmed absent. Vortex database metadata and downloads were left unchanged."
            )
    profile_entries_removed, db_rows_deleted = _apply_cleanup_metadata(
        metadata_plan, logger=log, db_factory=db_factory,
    )
    metadata_seconds = time.perf_counter() - metadata_started
    gamefolder_stats = plan.get("gamefolder") if isinstance(plan.get("gamefolder"), dict) else {}
    marker_count = len(gamefolder_stats.get("vortex_marker_paths", []))
    empty_directory_count = len(gamefolder_stats.get("empty_directory_paths", []))
    opaque_directory_count = int((gamefolder_stats.get("scan_stats") or {}).get("subtrees_pruned", 0))
    archive_mode = mode == "uninstalled_archives"
    completed_cleanup_paths = list(dict.fromkeys([
        *trashed, *permanently_deleted_paths, *already_missing_paths, *already_missing_before_execution,
    ]))
    result = {
        "trashed_paths": newly_recycled_paths,
        "permanently_deleted_paths": permanently_deleted_paths,
        "permanently_deleted_files": int(permanent_delete_stats.get("files_removed", 0)),
        "permanently_deleted_directories": int(permanent_delete_stats.get("directories_removed", 0)),
        "already_missing_paths": already_missing_paths,
        "completed_cleanup_paths": completed_cleanup_paths,
        "mod_records": 0 if archive_mode else len(plan.get("delete", [])),
        "archives_removed": len(plan.get("delete", [])) if archive_mode else 0,
        "profile_entries_removed": profile_entries_removed,
        "vortex_rows_deleted": db_rows_deleted,
        "vortex_marker_files_removed": marker_count,
        "empty_directories_removed": empty_directory_count,
        "opaque_directory_trees_recycled": opaque_directory_count,
        "vortex_deployed_game_files_preserved": bool(
            is_vortex_game_category and (
                plan.get("vortex_forget_game_purge_skipped")
                or plan.get("vortex_forget_game_staging_missing")
                or deployment_purge_stats.get("external_preserved", 0)
            )
        ),
        "vortex_deployed_game_files_unlinked": int(deployment_purge_stats.get("files_unlinked", 0)),
        "vortex_deployed_game_files_external_preserved": int(deployment_purge_stats.get("external_preserved", 0)),
        "vortex_deployment_manifest_removed": bool(deployment_manifest_removed),
        "mo2_game_category_removed": bool(is_mo2_game_category),
        "mo2_default_profile_prepared": mo2_prepared,
        "mo2_mod_folders_removed": int(plan.get("mo2_game_category_mod_count", 0)) if is_mo2_game_category else 0,
        "mo2_profiles_removed": int(plan.get("mo2_game_category_profile_count", 0)) if is_mo2_game_category else 0,
        "verified": True,
    }
    log.info("Cleanup finished: manager=%s instance=%s game=%s mode=%s mod_records=%d archives_removed=%d paths_recycled=%d paths_permanently_deleted=%d files_permanently_deleted=%d paths_already_missing=%d profile_entries_removed=%d vortex_rows_deleted=%d vortex_markers_seen=%d empty_directories_seen=%d opaque_directory_trees_recycled=%d",
             manager, root, game_id, mode or "gamefolder", result["mod_records"], result["archives_removed"],
             len(newly_recycled_paths), len(permanently_deleted_paths), result["permanently_deleted_files"], len(already_missing_paths),
             profile_entries_removed, db_rows_deleted, marker_count, empty_directory_count, opaque_directory_count)
    log.info(
        "Cleanup timings: manager_close=%.3fs revalidation_and_fingerprint=%.3fs path_validation=%.3fs "
        "manager_metadata=%.3fs filesystem_delete=%.3fs total=%.3fs",
        manager_close_seconds, revalidation_seconds, path_validation_seconds,
        metadata_seconds, recycle_seconds, time.perf_counter() - total_started,
    )
    _emit_cleanup_progress(progress_callback, "complete", 1, 1)
    return result
