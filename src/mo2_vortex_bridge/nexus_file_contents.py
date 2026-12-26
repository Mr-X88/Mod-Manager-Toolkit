"""Look into archives on Nexus Mods without downloading them.

Nexus publishes the file list of an uploaded archive through its public GraphQL
API. That shows whether an archive has a FOMOD installer. Only public mod and
file numbers are sent, no account data. Without an answer the archive simply
stays unchecked until it was downloaded.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .nexus_mod_requirements import _post_graphql

NexusFile = tuple[str, int, int]  # game domain, mod ID, file ID

_BATCH = 8
_WORKERS = 4
_MAX_PATHS = 300
_TIMEOUT = 30.0
_PAGE = re.compile(r"https://(?:www\.)?nexusmods\.com/([a-z0-9]+)/mods/(\d+)\?(?:.*&)?file_id=(\d+)", re.IGNORECASE)

_cache: dict[NexusFile, "ArchiveContents"] = {}
_game_ids: dict[str, int] = {}


@dataclass(frozen=True)
class ArchiveContents:
    fomod: bool
    files: tuple[str, ...] | None  # None: too many files to compare them


def nexus_file(link: Any) -> NexusFile | None:
    """Return the numbers from the page of one Nexus file."""
    match = _PAGE.match(str(link or ""))
    return (match[1].casefold(), int(match[2]), int(match[3])) if match else None


def _game_id(domain: str, mod_id: int) -> int:
    if domain not in _game_ids:
        answer = _post_graphql(
            f'{{ legacyModsByDomain(ids: [{{ gameDomain: "{domain}", modId: {mod_id} }}], count: 1)'
            " { nodes { gameId } } }", timeout=_TIMEOUT)
        nodes = ((answer.get("data") or {}).get("legacyModsByDomain") or {}).get("nodes") or []
        if nodes:
            _game_ids[domain] = int(nodes[0]["gameId"])
    return _game_ids.get(domain, 0)


def _query(files: list[NexusFile]) -> str:
    fields = []
    for index, (domain, mod_id, file_id) in enumerate(files):
        chosen = ",".join(
            f"{name}:[{{value:{value},op:EQUALS}}]"
            for name, value in (("gameId", _game_ids[domain]), ("modId", mod_id), ("fileId", file_id)))
        fields.append(
            f"all{index}: modFileContents(count:{_MAX_PATHS},filter:{{{chosen}}}) {{ totalCount nodes {{ filePath }} }} "
            f"fomod{index}: modFileContents(count:5,filter:{{{chosen},"
            'fileNameWildcard:[{value:"moduleconfig.xml",op:WILDCARD}]}) { nodes { filePath } }')
    return "{ " + " ".join(fields) + " }"


def _paths(value: Any) -> list[str]:
    nodes = value.get("nodes") if isinstance(value, dict) else None
    return [str(node["filePath"]).replace("\\", "/") for node in nodes or [] if isinstance(node, dict) and node.get("filePath")]


def _read_batch(files: list[NexusFile]) -> dict[NexusFile, ArchiveContents]:
    answer = _post_graphql(_query(files), timeout=_TIMEOUT)
    data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
    if not data:
        raise ValueError(str(answer.get("errors") or "empty answer")[:300])
    result = {}
    for index, item in enumerate(files):
        whole = data.get(f"all{index}")
        total = whole.get("totalCount") if isinstance(whole, dict) else 0
        if not total or data.get(f"fomod{index}") is None:
            continue  # Nexus has no file list for this archive
        paths = _paths(whole)
        result[item] = ArchiveContents(
            any(path.casefold().split("/")[-2:] == ["fomod", "moduleconfig.xml"]
                for path in _paths(data[f"fomod{index}"])),
            tuple(paths) if len(paths) == total else None)
    return result


def fetch_archive_contents(
    files: Iterable[NexusFile], logger: logging.Logger, *,
    progress: Callable[[int, int], Any] | None = None, check_cancelled: Callable[[], Any] = lambda: None,
) -> dict[NexusFile, ArchiveContents]:
    """Return what Nexus knows about the archives; unknown ones are left out."""
    wanted = list(dict.fromkeys(files))
    open_files = [item for item in wanted if item not in _cache]
    try:
        for domain in dict.fromkeys(item[0] for item in open_files):
            check_cancelled()
            _game_id(domain, next(item[1] for item in open_files if item[0] == domain))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.info("Nexus archive contents are not available; archives are checked after the download: %s", exc)
        open_files = []
    open_files = [item for item in open_files if _game_ids.get(item[0])]
    batches = [open_files[start:start + _BATCH] for start in range(0, len(open_files), _BATCH)]
    if batches:
        with ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="nexus-contents") as pool:
            jobs = {pool.submit(_read_batch, batch): batch for batch in batches}
            try:
                for done, job in enumerate(as_completed(jobs), 1):
                    check_cancelled()
                    try:
                        _cache.update(job.result())
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        logger.info("Nexus did not list %d archives: %s", len(jobs[job]), exc)
                    if progress is not None:
                        progress(min(done * _BATCH, len(open_files)), len(open_files))
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
    found = {item: _cache[item] for item in wanted if item in _cache}
    logger.info(
        "Archive contents read from Nexus: requested=%d known=%d with_fomod=%d",
        len(wanted), len(found), sum(item.fomod for item in found.values()))
    return found
