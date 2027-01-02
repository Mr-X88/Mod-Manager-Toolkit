# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Recognize archives that the user downloads while the Archive file Installer waits.

Only the top level of the Windows Downloads folder is read. Files are never moved,
renamed or changed; the installer reads them where they are and puts a copy into the
download folder of the mod manager.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Iterable

from .wabbajack_downloads import _INCOMPLETE_SUFFIXES, windows_downloads_folder

__all__ = ["DownloadWatcher", "archive_name", "with_downloaded_archives", "windows_downloads_folder"]

_ARCHIVE_SUFFIXES = {".7z", ".zip", ".rar"}
# Browsers save "Mod.7z" as "Mod (1).7z" if the name is already in use.
_COPY_NUMBER = re.compile(r" ?\(\d+\)(?=\.[^.]+$)")


def archive_name(value: Any) -> str | None:
    """Return the plain file name if it names an archive that can be recognized."""
    name = str(value or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name if Path(name).suffix.casefold() in _ARCHIVE_SUFFIXES else None


def _size(value: Any) -> int | None:
    try:
        return int(value) or None
    except (TypeError, ValueError):
        return None


def _is_readable(path: Path) -> bool:
    """A file that is cut off has no complete list of its contents."""
    from .fomod_reconstruction import shared_archive_reader

    try:
        return bool(shared_archive_reader(path).list_files())
    except Exception:  # any reader error means: not usable (yet)
        return False


class DownloadWatcher:
    """Finds the archives of ``items`` by their file name.

    A file counts as complete if a second scan sees it unchanged, no partial file
    of a browser belongs to it, and the archive can be read.
    """

    def __init__(self, items: Iterable[dict[str, Any]], folder: str | Path):
        self.folder = Path(folder)
        self.missing: dict[str, tuple[str, int | None]] = {}
        for item in items:
            name = archive_name(item.get("archiveFileName"))
            if name and item.get("modRef"):
                self.missing[str(item["modRef"])] = (name.casefold(), _size(item.get("expectedFileSize")))
        self._seen: dict[str, tuple[int, int]] = {}
        self._unreadable: dict[str, tuple[int, int]] = {}

    def _complete_files(self) -> dict[str, list[tuple[Path, int, int]]]:
        """Return the unchanged files of this scan by the archive name they stand for."""
        wanted = {name for name, _expected in self.missing.values()}
        files: list[tuple[str, Path, int, int]] = []
        partial: set[str] = set()
        with os.scandir(self.folder) as entries:
            for entry in entries:
                name = entry.name.casefold()
                stem, suffix = os.path.splitext(name)
                if suffix in _INCOMPLETE_SUFFIXES - {".meta"}:
                    partial.add(stem)
                    continue
                key = name if name in wanted else _COPY_NUMBER.sub("", name)
                if key not in wanted:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    info = os.stat(entry.path)  # the folder listing can show an old size
                except OSError:
                    continue
                files.append((key, Path(entry.path), info.st_size, info.st_mtime_ns))
        result: dict[str, list[tuple[Path, int, int]]] = {}
        seen: dict[str, tuple[int, int]] = {}
        for key, path, size, changed in files:
            state = seen[path.name] = (size, changed)
            if size and path.name.casefold() not in partial and self._seen.get(path.name) == state:
                result.setdefault(key, []).append((path, size, changed))
        self._seen = seen
        return result

    def scan(self) -> list[dict[str, Any]]:
        """Return the archives that became available since the last call."""
        if not self.missing:
            return []
        try:
            files = self._complete_files()
        except OSError:  # the folder is not reachable at the moment
            return []
        found: list[dict[str, Any]] = []
        for ref, (name, expected) in list(self.missing.items()):
            # The right size counts most, then the exact name, then the newest file.
            choices = sorted(files.get(name, []), reverse=True, key=lambda item: (
                item[1] == expected, item[0].name.casefold() == name, item[2]))
            for path, size, changed in choices:
                if self._unreadable.get(path.name) == (size, changed):
                    continue
                if not _is_readable(path):
                    self._unreadable[path.name] = (size, changed)
                    continue
                del self.missing[ref]
                found.append({"modRef": ref, "path": str(path),
                              "sizeDiffers": expected is not None and size != expected})
                break
        return found


def with_downloaded_archives(result: dict[str, Any], logger: logging.Logger) -> list[dict[str, Any]]:
    """Return the jobs of ``result`` with the archives found while the list was open."""
    plan = result.get("archivePreflightPlan")
    found = plan.get("downloadedArchives") if isinstance(plan, dict) else None
    jobs = [dict(job) for job in result.get("archiveInstallQueueJobs") or []]
    for job in jobs:
        path = (found or {}).get(str(job.get("sourceModRef")))
        if path and not job.get("archivePath"):
            job.update(archivePath=str(path), downloadRequired=False, foundInDownloadsFolder=True)
            logger.info("The archive was found in the Downloads folder: mod=%s file=%s",
                        job.get("sourceModName"), Path(path).name)
    return jobs
