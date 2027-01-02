"""Read the ModuleConfig.xml of many archives ahead, several at the same time.

The caller goes through its mods in order and asks for one archive after the
other. Meanwhile threads read the archives that come later; the results stay in
the shared readers of ``fomod_reconstruction``, so the caller finds them there.

The number of threads follows the computer: the start depends on processor, free
memory and kind of drive, and then it grows as long as that gets more work done.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, TypeVar

from .worker_runtime import (
    OperationCancelled, set_thread_cancel_event, thread_cancel_event,
)

Item = TypeVar("Item")

MAX_READERS = 32
# A hard disk loses more time by moving its head than parallel reading gains.
MAX_READERS_HARD_DISK = 4
_TICK_SECONDS = 0.5
_STEP = 2
_PAUSE_TICKS = 6  # before trying a higher number again
_WORTHWHILE_GAIN = 0.03
_RESERVED_MEMORY_BYTES = 1024 ** 3
_READER_MEMORY_BYTES = 256 * 1024 ** 2  # dictionary of a solid 7z


def _processor_times() -> tuple[int, int] | None:
    """Return idle and total time of all processors since the start of Windows."""
    if os.name != "nt":
        return None
    idle, kernel, user = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    return idle.value, kernel.value + user.value  # the kernel time contains the idle time


def _free_memory() -> int | None:
    from .collection_transfer import _collection_available_memory_bytes

    return _collection_available_memory_bytes()


def _is_hard_disk(path: Path) -> bool:
    """Whether Windows reports that seeking costs time on the drive of this file."""
    if os.name != "nt" or not path.drive.endswith(":"):
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    # No access rights are needed to ask for a property.
    handle = kernel32.CreateFileW(f"\\\\.\\{path.drive}", 0, 3, None, 3, 0, None)
    if handle in {None, ctypes.c_void_p(-1).value}:
        return False
    try:
        query = (ctypes.c_uint32 * 3)(7, 0, 0)  # StorageDeviceSeekPenaltyProperty
        answer = (ctypes.c_uint32 * 3)()  # version, size, IncursSeekPenalty
        read = ctypes.c_uint32()
        done = kernel32.DeviceIoControl(
            ctypes.c_void_p(handle), 0x2D1400, query, ctypes.sizeof(query), answer, ctypes.sizeof(answer),
            ctypes.byref(read), None)
        return bool(done and answer[2] & 0xFF)
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


class ReaderLimit:
    """How many archives are read at once; learns from the load of this computer.

    The load of the processor shows how much work gets done. More readers are
    added only as long as the last ones have raised it. So a slow drive, a network
    folder or a small processor ends at a small number without a setting. These
    values are only used here; they are neither stored nor written to a log.
    """

    def __init__(self, processors: int, free_memory: int | None, hard_disk: bool) -> None:
        self.highest = MAX_READERS_HARD_DISK if hard_disk else min(MAX_READERS, max(2, processors * 2))
        self.count = min(self.highest, 8, max(2, processors // 2))
        if hard_disk:
            self.count = 2
        if free_memory is not None:
            room = (free_memory - _RESERVED_MEMORY_BYTES) // _READER_MEMORY_BYTES
            self.count = max(1, min(self.count, room))
        self._before_growth: float | None = None
        self._pause = 0

    def update(self, busy: float | None, free_memory: int | None) -> int:
        """Set the number for the next moment from the load of the last one."""
        before, self._before_growth = self._before_growth, None
        self._pause = max(0, self._pause - 1)
        if free_memory is not None and free_memory < _RESERVED_MEMORY_BYTES:
            self.count = max(1, self.count - 1)
            self._pause = _PAUSE_TICKS
        elif busy is None:
            pass
        elif before is not None and busy < before + _WORTHWHILE_GAIN:
            self.count = max(1, self.count - _STEP)  # they only wait for each other
            self._pause = _PAUSE_TICKS
        elif busy > 0.95:
            self.count = max(min(2, self.count), self.count - 1)
        elif busy < 0.80 and not self._pause and self.count < self.highest:
            self.count = min(self.highest, self.count + _STEP)
            self._before_growth = busy
        return self.count


class _ReadAhead:
    def __init__(self, paths: list[Path], read: Callable[[Path], Any], logger: logging.Logger) -> None:
        sizes: dict[Path, int] = {}
        for path in paths:
            try:
                sizes[path] = path.stat().st_size
            except OSError:
                continue
        # The largest ones first, otherwise the last one keeps everybody waiting.
        self._waiting = sorted(sizes, key=sizes.__getitem__)
        self._read, self._logger = read, logger
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._cancel_event = thread_cancel_event()
        self._active = 0
        self.archives = len(sizes)
        self.limit = ReaderLimit(
            os.cpu_count() or 1, _free_memory(), bool(self._waiting) and _is_hard_disk(self._waiting[-1]))

    def start(self) -> None:
        if self.archives > 1:
            threading.Thread(target=self._control, name="mvtb-read-ahead", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _stopped(self) -> bool:
        return self._stop.is_set() or bool(self._cancel_event is not None and self._cancel_event.is_set())

    def _control(self) -> None:
        started = time.perf_counter()
        before = _processor_times()
        while True:
            with self._lock:
                if not self._waiting or self._stopped():
                    break
                new = max(0, min(self.limit.count - self._active, len(self._waiting)))
                self._active += new
            for _ in range(new):
                threading.Thread(target=self._work, name="mvtb-archive-reader", daemon=True).start()
            self._stop.wait(_TICK_SECONDS)
            now = _processor_times()
            busy = None
            if before and now and now[1] > before[1]:
                busy = 1 - (now[0] - before[0]) / (now[1] - before[1])
            before = now
            self.limit.update(busy, _free_memory())
        # Nothing about the computer itself belongs in a log that people share.
        self._logger.info("Read-ahead of FOMOD installers: archives=%d seconds=%.1f",
                          self.archives, time.perf_counter() - started)

    def _work(self) -> None:
        set_thread_cancel_event(self._cancel_event)
        try:
            while True:
                with self._lock:
                    if not self._waiting or self._active > self.limit.count or self._stopped():
                        return
                    path = self._waiting.pop()
                try:
                    self._read(path)
                except OperationCancelled:
                    return
                except Exception as exc:  # the caller reads it again and reports the problem
                    self._logger.debug("Read-ahead failed for %s: %s", path.name, exc)
        finally:
            with self._lock:
                self._active -= 1


def read_ahead(paths: Iterable[Path], logger: logging.Logger) -> _ReadAhead:
    """Read the installers of these archives in the background."""
    from .fomod_reconstruction import read_fomod_module_config_identity

    reader = _ReadAhead(list(dict.fromkeys(map(Path, paths))), read_fomod_module_config_identity, logger)
    reader.start()
    return reader


def reading_ahead(items: Iterable[Item], archive_of: Callable[[Item], Path | None],
                  logger: logging.Logger) -> Iterator[Item]:
    """Yield the items unchanged while the installers of their archives are read ahead."""
    items = list(items)
    paths: list[Path] = []
    for item in items:
        try:
            path = archive_of(item)
        except (OSError, RuntimeError, ValueError):
            continue
        if path is not None:
            paths.append(path)
    reader = read_ahead(paths, logger)
    try:
        yield from items
    finally:
        reader.stop()
