"""Work out FOMOD choices from a Wabbajack list and the original archive.

A list rarely contains FOMOD Plus data, but it names the archive member behind
every installed file. Together with the ModuleConfig.xml of the archive this
shows which options were chosen, before anything is installed. Results are kept
in MMT's FOMOD store for this exact list; the list itself is never changed.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable

from .fomod_reconstruction import _ArchiveReader, reconstruct_fomod_from_installed_files
from .wabbajack_downloads import _file_hash

_tried: set[tuple[str, int, str, str]] = set()  # without a clear result, for this run of MMT


def _member_key(name: Any) -> str:
    return "/".join(part for part in str(name or "").replace("\\", "/").split("/") if part not in {"", "."}).casefold()


def _unpack(reader: _ArchiveReader, wanted: dict[str, str], folder: Path, check_cancelled: Callable[[], Any]) -> bool:
    """Put archive members (target -> member) where the installer had put them."""
    members = {_member_key(name): name for name in reader.list_files()}
    sources = {target: members.get(_member_key(member)) for target, member in wanted.items()}
    if not all(sources.values()):
        return False
    extracted: dict[str, Path] = {}
    with tempfile.TemporaryDirectory(prefix="mmt-members-", dir=folder.parent) as temporary:
        archive = zipfile.ZipFile(reader.path) if zipfile.is_zipfile(reader.path) else None
        try:
            if archive is None:
                extracted = reader.extract_members_batch(set(sources.values()), temporary)
            infos = {_member_key(info.filename): info for info in archive.infolist()} if archive else {}
            for target, member in sources.items():
                check_cancelled()
                output = folder.joinpath(*target.split("/"))
                output.parent.mkdir(parents=True, exist_ok=True)
                if archive is None:
                    unpacked = extracted.get(_member_key(member))
                    if unpacked is None:
                        return False
                    shutil.copyfile(unpacked, output)
                else:
                    with archive.open(infos[_member_key(member)]) as reading, output.open("wb") as writing:
                        shutil.copyfileobj(reading, writing, 1024 * 1024)
        finally:
            if archive is not None:
                archive.close()
    return True


def choices_from_list(
    files: list[dict[str, Any]], archive: dict[str, Any], logger: logging.Logger,
    check_cancelled: Callable[[], Any] = lambda: None,
) -> tuple[dict[str, Any], bool] | None:
    """Return the complete FOMOD choices and whether they give exactly ``files``.

    None means that the files do not prove a single answer; MMT never guesses.
    Files that Wabbajack patched count with their unchanged original.
    """
    wanted: dict[str, str] = {}
    exact = True
    for item in files:
        source = item.get("ArchiveHashPath")
        target = _member_key(item.get("To")).split("/", 2)
        if len(target) != 3 or ".." in target[2].split("/") or ":" in target[2]:
            return None
        if not isinstance(source, list) or len(source) != 2 or source[0] != archive["hash"]:
            exact = False  # from another archive, or added by the author
            continue
        exact = exact and str(item.get("$type") or "").casefold().startswith("fromarchive")
        wanted[target[2]] = str(source[1])
    if not wanted:
        return None
    try:
        reader = _ArchiveReader(Path(archive["path"]))
        with tempfile.TemporaryDirectory(prefix="mmt-fomod-") as temporary:
            folder = Path(temporary) / "mod"
            folder.mkdir()
            if not _unpack(reader, wanted, folder, check_cancelled):
                logger.warning("The archive does not hold the files of the list: %s", archive["name"])
                return None
            result = reconstruct_fomod_from_installed_files(folder, archive["path"], logger, archive_reader=reader)
    except InterruptedError:  # a cancellation is an OSError, too
        raise
    except (OSError, RuntimeError, ValueError, KeyError, NotImplementedError, zipfile.BadZipFile) as exc:
        logger.warning("Could not work out the FOMOD choices of %s: %s", archive["name"], exc)
        return None
    if result.get("installerType") != "fomod" or result.get("selectionState") != "known" or not result.get("selections"):
        logger.info("FOMOD choices stay unknown: archive=%s state=%s open=%s", archive["name"],
                    result.get("selectionState"),
                    (result.get("reconstruction") or {}).get("unresolvedGroups") or result.get("reason"))
        return None
    simulation = (result.get("reconstruction") or {}).get("forwardSimulation") or {}
    return result, exact and simulation.get("exact") is True


def list_confirms_choice(
    files: list[dict[str, Any]], archives: list[dict[str, Any]], fomod: dict[str, Any], logger: logging.Logger,
) -> bool:
    """True if the file assignments of the list prove the FOMOD Plus choices of the same mod."""
    from .fomod_install_check import members_match_choice

    if len(archives) != 1 or not archives[0].get("path"):
        return False
    members: dict[str, str] = {}
    for item in files:
        source, target = item.get("ArchiveHashPath"), _member_key(item.get("To")).split("/", 2)
        if len(target) != 3 or not isinstance(source, list) or len(source) != 2 or source[0] != archives[0]["hash"]:
            return False
        members[target[2]] = _member_key(source[1])
    try:
        payload = {"steps": [{"groups": [
            {"plugins": [str(name).strip() for name in group["plugins"]]} for group in step["groups"]
        ]} for step in fomod["rawMO2Selection"]["steps"]]}
        return members_match_choice(payload, Path(archives[0]["path"]), members)
    except InterruptedError:  # a cancellation is an OSError, too
        raise
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, NotImplementedError, zipfile.BadZipFile) as exc:
        logger.info("Could not compare the FOMOD Plus data with the list: %s: %s", archives[0]["name"], exc)
        return False


def recover_choices(
    list_file: Path, mods: dict[str, tuple[str, list[dict[str, Any]], list[dict[str, Any]]]],
    has_installer: Callable[[str], bool], logger: logging.Logger,
    progress: Callable[[int, int, str], Any] | None = None, check_cancelled: Callable[[], Any] = lambda: None,
) -> int:
    """Store the choices of mods without FOMOD Plus data; returns the new ones.

    ``mods`` holds folder, files and archives of each mod by lower-case name.
    """
    from .collection_transfer import store_wabbajack_fomod_records

    found = []
    stamp = list_file.stat().st_mtime_ns
    for number, (folder, files, archives) in enumerate(mods.values(), 1):
        check_cancelled()
        installers = [item for item in archives if item.get("path") and has_installer(item["path"])]
        if len(installers) != 1:
            continue  # nothing downloaded, no FOMOD, or two installers in one mod
        archive = installers[0]
        key = (os.path.normcase(str(list_file)), stamp, folder.casefold(), archive["hash"])
        if key in _tried:
            continue
        if progress is not None:
            progress(number, len(mods), folder)
        try:
            if _file_hash(Path(archive["path"]), check_cancelled) != archive["hash"]:
                continue  # stored choices must belong to the exact archive
        except InterruptedError:
            raise
        except OSError as exc:
            logger.warning("Could not check the archive %s: %s", archive["name"], exc)
            continue
        answer = choices_from_list(files, archive, logger, check_cancelled)
        if answer is None:
            _tried.add(key)
            continue
        fomod, exact = answer
        found.append({
            "modFolder": folder, "modName": folder, "archiveName": archive["name"], "archiveHash": archive["hash"],
            "archiveSizeBytes": archive["size"], "moduleConfigSha256": fomod["moduleConfigSha256"],
            "selectionState": "known", "selectionSource": "wabbajack_file_assignment",
            "givesListFiles": exact, "fomod": fomod,
        })
    if found:
        store_wabbajack_fomod_records(list_file, found, logger)
    return len(found)


def write_choices(list_file: Path, mods_root: Path, logger: logging.Logger) -> int:
    """Add stored choices to the meta.ini files of a temporary installation."""
    from .collection_transfer import load_wabbajack_fomod_sidecar
    from .companion import _write_native_fomod_plus_meta_ini

    written = 0
    for item in load_wabbajack_fomod_sidecar(list_file, logger).get("mods", []):
        name = str(item.get("modFolder") or "")
        meta = mods_root / name / "meta.ini"
        if not name or Path(name).name != name or not meta.is_file():
            continue
        result = _write_native_fomod_plus_meta_ini(
            meta, item["fomod"], logger, expected_exists=True,
            expected_sha256=hashlib.sha256(meta.read_bytes()).hexdigest(), replace_partial=True)
        if result.get("backupPath"):  # only a temporary installation
            Path(result["backupPath"]).unlink(missing_ok=True)
        written += result.get("status") == "written"
    if written:
        logger.info("Added recovered FOMOD Plus data to the installed mods: %d", written)
    return written
