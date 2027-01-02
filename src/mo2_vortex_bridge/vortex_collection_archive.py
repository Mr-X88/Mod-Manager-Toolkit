"""Create a Collection like one that Vortex downloaded itself.

Vortex only offers "Resume", which downloads missing mods, for a Collection that is not in the Workshop
(``attributes.editable``) and that belongs to a download (``archiveId``). MMT
therefore packs the Collection into the archive that Vortex would have
downloaded, and registers it in the download list.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import re
import zipfile
from pathlib import Path
from typing import Any, Callable

from .game_identity import record_nexus_domain
from .wabbajack_downloads import nexus_domain

_MARKER = "mmtCollectionId"  # in modInfo of the downloads that MMT created


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def member_domain(record: dict[str, Any], default: str) -> str:
    """Return the Nexus domain of a member; tools and mods of another game have their own."""
    own = record_nexus_domain(record, default)
    if own:
        return own
    wabbajack = _mapping(_mapping(record.get("extensions")).get("wabbajack"))
    reference = _mapping(wabbajack.get("downloadReference"))
    if str(reference.get("kind") or "").casefold() != "nexus":
        return default
    return nexus_domain(reference.get("game")) or default


def mark_unused_archives_optional(
    collection_info: dict[str, Any], profile_entries: list[dict[str, Any]],
    mods_by_id: dict[str, dict[str, Any]], include_deactivated: bool, logger: logging.Logger,
) -> int:
    """Make archives optional that no mod of the chosen Wabbajack profile needs.

    A list also names the archives of its other profiles and of tools such as MO2.
    As required members Vortex would download all of them.
    """
    used: set[str] = set()
    members = 0
    for entry in profile_entries:
        record = _mapping(mods_by_id.get(str(entry.get("modRef") or "")))
        info = _mapping(_mapping(record.get("extensions")).get("wabbajack"))
        if not info.get("profileMember"):
            continue
        members += 1
        if entry.get("enabled") is not False or include_deactivated:
            used.update(str(ref) for ref in info.get("archiveRefs") or [])
    if not members:
        return 0  # the profile is not known, so nothing is known to be unused
    rules = collection_info.get("rules") or []
    count = 0
    for item in collection_info.get("ruleMap") or []:
        ref, index = str(_mapping(item).get("modRef") or ""), _mapping(item).get("ruleIndex")
        if ref in used or not isinstance(index, int) or not 0 <= index < len(rules):
            continue
        info = _mapping(_mapping(_mapping(mods_by_id.get(ref)).get("extensions")).get("wabbajack"))
        targets = [str(_mapping(step).get("To") or "").replace("\\", "/") for step in info.get("installDirectives") or []]
        if any(target.casefold().startswith("temp_bsa_files/") for target in targets):
            continue  # part of an archive that is built for some mod
        if isinstance(rules[index], dict) and str(rules[index].get("type") or "requires").casefold() == "requires":
            rules[index]["type"] = "recommends"
            count += 1
    if count:
        logger.info("Collection archives that no transferred mod of the profile needs are optional: %d of %d", count, len(rules))
    return count


def members_for_vortex(rules: list[dict[str, Any]]) -> int:
    """Count the members that are not installed and that Vortex can get by itself."""
    count = 0
    for rule in rules:
        reference = _mapping(rule.get("reference"))
        if (reference.get("id") or rule.get("ignored")
                or str(rule.get("type") or "").casefold() not in {"requires", "recommends"}):
            continue
        if (reference.get("archiveId") or reference.get("repo") or _mapping(rule.get("extra")).get("localPath")
                or _mapping(rule.get("downloadHint")).get("url")):
            count += 1
    return count


def own_archives(downloads: dict[str, Any], collection_id: str | None) -> dict[str, str]:
    """Return the download IDs and file names that MMT created for this Collection."""
    result = {}
    for archive_id, row in downloads.items() if collection_id else ():
        if _mapping(_mapping(row).get("modInfo")).get(_MARKER) == collection_id:
            name = str(row.get("localPath") or "")
            result[str(archive_id)] = name if name and Path(name).name == name else ""
    return result


def write_collection_archive(
    staging_folder: Path, download_folder: Path, archive_id: str, collection_id: str, name: str, game_id: str,
    logger: logging.Logger, cancel_check: Callable[[], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Pack the staged Collection; return the file and its row for the download list."""
    from .vortex_direct import _hash_archive_file

    label = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" ._")[:80] or "Collection"
    target = download_folder / f"{label}-{archive_id}.zip"
    partial = target.with_name(target.name + ".mmt-partial")
    download_folder.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for folder, _names, files in os.walk(staging_folder):
                for file_name in sorted(files):
                    if cancel_check is not None:
                        cancel_check()
                    path = Path(folder) / file_name
                    archive.write(path, path.relative_to(staging_folder).as_posix())
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    details = _hash_archive_file(target)
    logger.info("Created the Collection archive for Vortex: %s size=%d", target, details["sizeBytes"])
    return target, {
        "fileMD5": details["fileMD5"], "fileTime": details["fileTime"], "game": [game_id],
        "installed": {"gameId": game_id, "modId": collection_id}, "localPath": target.name,
        "modInfo": {"name": name, _MARKER: collection_id},
        "received": details["sizeBytes"], "size": details["sizeBytes"], "state": "finished", "urls": [],
    }


def remove_archives(download_folder: Path | None, names: list[str], logger: logging.Logger) -> None:
    """Delete replaced Collection archives; a file that stays is only unused."""
    for name in names if download_folder is not None else ():
        try:
            if name:
                (download_folder / name).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove the replaced Collection archive %s: %s", name, exc)
