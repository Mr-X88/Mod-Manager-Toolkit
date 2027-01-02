# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Get the installed mod files of a Collection into a temporary folder.

Most mods still have their original archive in the download folder. Their files
come from there, and the .mods.zip gives only what no archive has. Every file is
chosen by its size and checksum, so the mod is the same as in the .mods.zip and
keeps its FOMOD choice.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any

from .archive_read_ahead import _free_memory, _is_hard_disk
from .mod_file_copy import _remove_folder, rename_folder
from .worker_runtime import OperationCancelled, set_thread_cancel_event

# An archive with less than this part of a mod is not worth unpacking.
_WORTHWHILE_PART = 0.5
_MAX_ARCHIVES_AT_ONCE = 6
_MAX_ZIP_PROCESSES = 8
_MIN_ZIP_PART_BYTES = 256 * 1024 ** 2
_MEMORY_PER_PROCESS = 512 * 1024 ** 2

Report = Callable[[int], None]  # gets the number of bytes that are done
ModFiles = dict[str, tuple[int, int]]  # path inside the mod -> size and CRC32


class UnpackError(RuntimeError):
    """7-Zip reported a problem with the .mods.zip."""


@dataclass
class _ModFromArchive:
    folder: str
    archive: Path
    members: dict[str, str]  # file of the mod -> member of the archive
    size: int


def _at_once(highest: int, folder: Path) -> int:
    """Return how many programs may unpack at the same time on this drive."""
    if _is_hard_disk(folder):
        return 2
    memory = _free_memory()
    if memory is not None:
        highest = min(highest, memory // _MEMORY_PER_PROCESS)
    return max(1, min(highest, os.cpu_count() or 1))


def _archives_by_name(folders: Iterable[str | Path]) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = defaultdict(list)
    seen: set[str] = set()
    for folder in folders:
        key = os.path.normcase(os.path.abspath(folder))
        if key in seen:
            continue
        seen.add(key)
        try:
            with os.scandir(key) as entries:
                for entry in entries:
                    if entry.is_file(follow_symlinks=False):
                        found[entry.name.casefold()].append(Path(folder, entry.name))
        except OSError:
            continue  # a download folder does not have to exist
    return found


def _plan_mod(folder: str, files: ModFiles, archives: list[Path], stop: Event) -> _ModFromArchive | None:
    """Find the files of a mod in one of its archives."""
    from .fomod_reconstruction import shared_archive_reader

    set_thread_cancel_event(stop)
    for path in archives:
        reader = shared_archive_reader(path.resolve())
        members: dict[tuple[int, int], list[str]] = defaultdict(list)
        for name, size in reader.list_files().items():
            key = name.casefold()
            checksum = reader._member_crc32_cache.get(key)
            if size > 0 and checksum is not None and key not in reader._ambiguous_members:
                members[size, checksum].append(name)
        chosen: dict[str, str] = {}
        for relative, content in files.items():
            if names := members.get(content):
                ending = "/" + relative.casefold()
                chosen[relative] = next(
                    (name for name in names if f"/{name.casefold()}".endswith(ending)), names[0])
        size = sum(files[relative][0] for relative in chosen)
        if size and size >= _WORTHWHILE_PART * sum(item[0] for item in files.values()):
            return _ModFromArchive(folder, path.resolve(), chosen, size)
    return None


def _common_folder(members: dict[str, str]) -> str | None:
    """Return the archive folder that has exactly the files of the mod, or None."""
    relative, member = next(iter(members.items()))
    start = member[:len(member) - len(relative)]
    if start and not start.endswith("/"):
        return None
    if any(member != start + relative for relative, member in members.items()):
        return None
    return start.rstrip("/")


def _unpack_mod(mod: _ModFromArchive, mods_root: Path, workspace: Path, stop: Event) -> None:
    from .archive_installer import _unpack

    set_thread_cancel_event(stop)
    workspace.mkdir()
    try:
        unpacked = _unpack(mod.archive, mod.members.values(), workspace / "a", stop)
        target = mods_root / mod.folder
        common = _common_folder(mod.members)
        if common is not None:
            rename_folder(workspace.joinpath("a", *PurePosixPath(common).parts), target)
            return
        uses = Counter(mod.members.values())
        folders: set[Path] = set()
        for relative, member in mod.members.items():
            output = target.joinpath(*relative.split("/"))
            if output.parent not in folders:
                output.parent.mkdir(parents=True, exist_ok=True)
                folders.add(output.parent)
            uses[member] -= 1
            (shutil.copy2 if uses[member] else os.replace)(unpacked[member], output)
    finally:
        _remove_folder(workspace)


def unpack_from_archives(
    mods: dict[str, ModFiles], archive_names: dict[str, str], download_folders: Iterable[str | Path],
    mods_root: Path, workspace: Path, logger: logging.Logger, *,
    report: Report, cancel_check: Callable[[], None] | None = None,
) -> set[tuple[str, str]]:
    """Create the mods that an archive in the download folders still has.

    ``mods`` has the files of each mod folder, ``archive_names`` the file name of
    its archive. Returns folder and path of every file that is done; the caller
    gets the others from the .mods.zip.
    """
    found = _archives_by_name(download_folders)
    candidates = {folder: found[name] for folder in mods
                  if (name := archive_names.get(folder, "").casefold()) in found}
    if not candidates:
        return set()
    started = time.perf_counter()
    stop = Event()
    done: set[tuple[str, str]] = set()
    finished_bytes = 0
    reported = 0
    failed = 0

    def watch(running: dict[Any, Any], each: Callable[[Any, Any], None]) -> None:
        nonlocal reported
        try:
            while running:
                finished, _ = wait(running, timeout=0.5, return_when=FIRST_COMPLETED)
                if cancel_check is not None:
                    cancel_check()
                for future in finished:
                    each(future, running.pop(future))
                # The used space shows how far the large archives are.
                reported = max(reported, finished_bytes, min(
                    finished_bytes + sum(getattr(item, "size", 0) for item in running.values()),
                    free_before - shutil.disk_usage(mods_root).free))
                report(reported)
        except BaseException:
            stop.set()
            for future in running:
                future.cancel()
            raise

    plans: list[_ModFromArchive] = []

    def planned(future: Any, folder: str) -> None:
        try:
            if (plan := future.result()) is not None:
                plans.append(plan)
        except OperationCancelled:
            raise
        except Exception as exc:  # an unreadable archive; the .mods.zip has the files too
            logger.info("The archive of a mod cannot be read, its files come from the .mods.zip: mod=%s reason=%s",
                        folder, exc)

    def unpacked(future: Any, mod: _ModFromArchive) -> None:
        nonlocal finished_bytes, failed
        try:
            future.result()
        except OperationCancelled:
            raise
        except Exception as exc:
            failed += 1
            _remove_folder(mods_root / mod.folder)
            logger.info("The archive of a mod cannot be unpacked, its files come from the .mods.zip: mod=%s reason=%s",
                        mod.folder, exc)
            return
        finished_bytes += mod.size
        done.update((mod.folder, relative) for relative in mod.members)

    workspace.mkdir(parents=True, exist_ok=True)
    mods_root.mkdir(parents=True, exist_ok=True)
    try:
        free_before = shutil.disk_usage(mods_root).free
        with ThreadPoolExecutor(_at_once(8, next(iter(candidates.values()))[0])) as pool:
            watch({pool.submit(_plan_mod, folder, mods[folder], archives, stop): folder
                   for folder, archives in candidates.items()}, planned)
        # The largest ones first, otherwise the last one keeps everybody waiting.
        plans.sort(key=lambda mod: mod.size, reverse=True)
        workers = _at_once(_MAX_ARCHIVES_AT_ONCE, mods_root)
        with ThreadPoolExecutor(workers) as pool:
            watch({pool.submit(_unpack_mod, mod, mods_root, workspace / str(number), stop): mod
                   for number, mod in enumerate(plans)}, unpacked)
    finally:
        _remove_folder(workspace)
    logger.info(
        "Mod files from the original archives: mods=%d of %d files=%d bytes=%d at_once=%d failed=%d seconds=%.1f",
        len(plans) - failed, len(mods), len(done), finished_bytes, workers, failed, time.perf_counter() - started)
    return done


def _zip_parts(members: list[zipfile.ZipInfo], processes: int) -> list[list[zipfile.ZipInfo]]:
    """Split the members into parts of similar size, in the order of the archive."""
    size = max(_MIN_ZIP_PART_BYTES, sum(item.file_size for item in members) // (processes * 4))
    parts: list[list[zipfile.ZipInfo]] = [[]]
    filled = 0
    for item in sorted(members, key=lambda item: item.header_offset):
        if parts[-1] and filled + item.file_size > size:
            parts.append([])
            filled = 0
        parts[-1].append(item)
        filled += item.file_size
    return parts


class _ZipPart:
    """One 7-Zip process that unpacks a part of the archive."""

    def __init__(self, number: int, members: list[zipfile.ZipInfo], executable: str, archive: Path,
                 target: Path, workspace: Path) -> None:
        from .vortex_files import _archive_subprocess_kwargs

        self.size = sum(item.file_size for item in members)
        self._output = workspace / f"{number}.log"
        names = workspace / f"{number}.txt"
        names.write_text("".join(f"{item.filename}\n" for item in members), encoding="utf-8", newline="\n")
        with self._output.open("wb") as output:
            self._process = subprocess.Popen(
                # The exact names, without wildcards; 7-Zip checks the CRC32 of every file.
                [executable, "x", "-tzip", "-bso0", "-bse1", "-bsp1", "-scsUTF-8", "-sccUTF-8", "-spd", "-y",
                 f"-o{target}", str(archive), f"@{names}"],
                cwd=str(workspace), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                **_archive_subprocess_kwargs(background=True))

    def _last_output(self) -> bytes:
        with self._output.open("rb") as stream:
            stream.seek(max(0, self._output.stat().st_size - 2000))
            return stream.read()

    def is_running(self) -> bool:
        self._exit_code = self._process.poll()
        return self._exit_code is None

    def bytes_done(self) -> int:
        percent = re.findall(rb"(\d{1,3})%", self._last_output())
        return self.size * min(100, int(percent[-1])) // 100 if percent else 0

    def check(self) -> None:
        if self._exit_code:
            text = self._last_output().decode("utf-8", errors="replace").strip()
            raise UnpackError(f"exit code {self._exit_code}: {text}")

    def kill(self) -> None:
        if self.is_running():
            self._process.kill()
        self._process.wait()


def unpack_mods_zip(
    executable: str, archive: Path, members: list[zipfile.ZipInfo], target: Path, workspace: Path,
    logger: logging.Logger, *, report: Report, cancel_check: Callable[[], None] | None = None,
) -> int:
    """Unpack members of the .mods.zip with several 7-Zip processes; returns their number.

    7-Zip unpacks a ZIP with one thread only, so each process gets its own part.
    """
    processes = _at_once(_MAX_ZIP_PROCESSES, target)
    waiting = list(enumerate(_zip_parts(members, processes)))[::-1]
    processes = min(processes, len(waiting))
    started = time.perf_counter()
    workspace.mkdir(parents=True, exist_ok=True)
    running: list[_ZipPart] = []
    finished_bytes = 0
    reported = 0
    last_report = 0.0
    try:
        while waiting or running:
            while waiting and len(running) < processes:
                number, part = waiting.pop()
                running.append(_ZipPart(number, part, executable, archive, target, workspace))
            time.sleep(0.05)
            if cancel_check is not None:
                cancel_check()
            for item in [item for item in running if not item.is_running()]:
                running.remove(item)
                item.check()
                finished_bytes += item.size
            if time.perf_counter() - last_report >= 0.5:
                reported = max(reported, finished_bytes + sum(item.bytes_done() for item in running))
                report(reported)
                last_report = time.perf_counter()
    finally:
        for item in running:
            item.kill()
        _remove_folder(workspace)
    logger.info("Mod files from the .mods.zip: files=%d bytes=%d at_once=%d seconds=%.1f",
                len(members), finished_bytes, processes, time.perf_counter() - started)
    return processes
