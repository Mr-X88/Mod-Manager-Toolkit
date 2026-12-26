"""Let a Wabbajack installation use the game folder of the target manager.

MMT's own installer takes the folder directly. The Wabbajack program only knows the
game folder of Steam, GOG or Epic and cannot be given another one. It never writes there, but some lists need original files of the
game. Wabbajack accepts these from its download folder as well, so MMT copies
them there from the game folder that is set in MO2 or Vortex.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import zipfile
from pathlib import Path
from typing import Any, Callable

from .wabbajack import read_wabbajack_modlist_document
from .wabbajack_downloads import _GAME_FILE_KIND, _copy_verified, _file_hash, _files_by_size, _kind, _target_path
from .wabbajack_plan import WabbajackPlan, _archive_hash, _needed_directives, _parts

_PROGRAMS = {
    "skyrim": "TESV.exe", "skyrimspecialedition": "SkyrimSE.exe", "skyrimvr": "SkyrimVR.exe",
    "fallout3": "Fallout3.exe", "falloutnewvegas": "FalloutNV.exe", "fallout4": "Fallout4.exe",
    "fallout4vr": "Fallout4VR.exe", "oblivion": "Oblivion.exe", "morrowind": "Morrowind.exe",
    "starfield": "Starfield.exe",
}
_GAME_PATH = "{--||GAME_PATH_MAGIC_%s||--}"
_INSTALL_PATH = "{--||MO2_PATH_MAGIC_%s||--}"
_DOWNLOAD_PATH = "{--||DOWNLOAD_PATH_MAGIC_%s||--}"


def _game_version(game_folder: Path, game: str) -> str:
    from .skyrim_patch_sources import read_windows_file_version

    program = _PROGRAMS.get(game.casefold())
    return (read_windows_file_version(game_folder / program) or "") if program else ""


def version_differs(first: str, second: str) -> bool:
    """Compare two game versions; an unknown version differs from nothing."""
    def key(value: str) -> str:
        while value.endswith(".0"):
            value = value[:-2]
        return value
    return bool(first and second) and key(first.strip()) != key(second.strip())


def provide_game_files(
    plan: WabbajackPlan, game_folder: Path | None, logger: logging.Logger,
    check_cancelled: Callable[[], Any] = lambda: None,
) -> None:
    """Copy the game files that the plan needs from ``game_folder``.

    The game folder is only read. ``plan`` afterwards names the files that do
    not match there; Wabbajack still looks for them in the folder it knows.
    """
    document = read_wabbajack_modlist_document(Path(plan.list_file))
    game = str(document.get("GameType") or "")
    used = {_archive_hash(item) for item in _needed_directives(document, plan)[0]}
    files, versions = [], []
    for row in document.get("Archives") or []:
        state = row.get("State") if isinstance(row, dict) else None
        if not isinstance(state, dict) or _kind(state) != _GAME_FILE_KIND:
            continue
        if str(state.get("Game") or game).casefold() != game.casefold():
            continue  # a file of another game
        versions.append(str(state.get("GameVersion") or ""))
        if row.get("Hash") in used and isinstance(row.get("Size"), int):
            files.append(row)
    plan.list_game_version = max(set(versions), key=versions.count) if versions else ""
    if game_folder is None or not game_folder.is_dir():
        return
    plan.game_folder = str(game_folder)
    plan.game_version = _game_version(game_folder, game)
    downloads = Path(plan.downloads_root)
    downloads.mkdir(parents=True, exist_ok=True)
    present = _files_by_size(downloads)
    copied = 0
    for row in files:
        check_cancelled()
        name, size, digest = str(row.get("Name") or ""), row["Size"], row["Hash"]
        parts = _parts(row["State"].get("GameFile"))
        try:
            if any(_file_hash(path, check_cancelled) == digest for path in present.get(size, ())):
                continue
            safe = bool(parts) and not any(part == ".." or ":" in part for part in parts)
            source = game_folder.joinpath(*parts) if safe else None
            if source is not None and source.is_file() and source.stat().st_size == size and _copy_verified(
                    source, _target_path(downloads, {"name": name, "hash": digest}), digest, check_cancelled):
                copied += 1
                continue
        except InterruptedError:  # a cancellation is an OSError, too
            raise
        except OSError as exc:
            logger.warning("Could not provide the game file %s: %s", "/".join(parts), exc)
        plan.game_files_absent.append(parts[-1] if parts else name)
    logger.info(
        "Game folder for Wabbajack: folder=%s version=%s list_version=%s needed_files=%d copied=%d not_matching=%s",
        game_folder, plan.game_version or "-", plan.list_game_version or "-", len(files), copied,
        plan.game_files_absent)


def set_game_folder(
    list_file: Path, install: Path, downloads: Path, game_folder: Path, logger: logging.Logger,
) -> int:
    """Write the manager's game folder into installed files that name one.

    Wabbajack puts the folder it knows into these files, for example the
    settings of a tool. Only the temporary installation is changed.
    """
    changed = 0
    with zipfile.ZipFile(list_file) as archive:
        for item in read_wabbajack_modlist_document(list_file).get("Directives") or []:
            parts = _parts(item.get("To")) if isinstance(item, dict) else []
            if (_kind(item) != "remappedinlinefile" or len(parts) < 3 or ".." in parts
                    or parts[0].casefold() not in {"mods", "profiles"}):
                continue
            target = install.joinpath(*parts)
            if not target.is_file():
                continue
            text = archive.read(str(item.get("SourceDataID"))).decode("utf-8", errors="replace")
            if _GAME_PATH[:20] not in text:
                continue
            for magic, folder in ((_GAME_PATH, game_folder), (_INSTALL_PATH, install), (_DOWNLOAD_PATH, downloads)):
                path = str(folder)
                for form, value in (("BACK", path), ("DOUBLE_BACK", path.replace("\\", "\\\\")),
                                    ("FORWARD", path.replace("\\", "/"))):
                    text = text.replace(magic % form, value)
            target.write_bytes(text.encode("utf-8"))
            changed += 1
    if changed:
        logger.info("Installed files now name the game folder %s: %d", game_folder, changed)
    return changed
