"""Independent, bounded-parallel copies for mod directory payloads."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable


# Robocopy's default is 8. Keep this modest for local SSD-to-SSD/same-volume
# workloads; higher values are not automatically faster for small-file trees.
ROBOCOPY_COPY_THREADS = 8
FALLBACK_COPY_THREADS = 8

FileInventory = Iterable[tuple[Path, str, int]]


def is_mo2_metadata_file(filename: str) -> bool:
    """True for meta.ini and MMT's backups of it, which are never mod content."""
    name = filename.casefold()
    return name == "meta.ini" or name.startswith("meta.ini.backup-")


def _remove_folder(folder: Path) -> None:
    """Delete a folder, including files that are marked read-only."""
    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists():
        for path in folder.rglob("*"):
            try:
                path.chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            except OSError:
                pass
        shutil.rmtree(folder, ignore_errors=True)


def rename_folder(source: Path, destination: Path) -> None:
    """Rename a folder that was just written; a virus scanner can still have a file open."""
    for attempt in range(10):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.2)


def move_folder(source: Path, destination: Path) -> None:
    """Move a folder, also to another drive, where Windows cannot rename it.

    The source stays complete until the copy is complete.
    """
    try:
        os.replace(source, destination)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
            raise
    copy = destination.with_name(f".mvtb-move-{uuid.uuid4().hex}")
    removed = source.with_name(f".mvtb-moved-{uuid.uuid4().hex}")
    try:
        shutil.copytree(source, copy, symlinks=True)
        os.replace(copy, destination)
    except BaseException:
        _remove_folder(copy)
        raise
    try:
        # One step: a locked file leaves the source untouched, not half deleted.
        os.replace(source, removed)
    except BaseException:
        _remove_folder(destination)
        raise
    _remove_folder(removed)


def _safe_relative_path(raw: str) -> str:
    value = str(raw or "").replace("\\", "/")
    path = PurePosixPath(value)
    if not value or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"Unsafe relative mod-file path: {raw!r}")
    return path.as_posix()


def _terminate_process(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=2.0)
    except (subprocess.TimeoutExpired, OSError):
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError):
            pass


def _robocopy_copy(
    source_root: Path,
    target_root: Path,
    logger: logging.Logger,
    *,
    cancel_check: Callable[[], None] | None,
    platform_name: str,
    robocopy_path: str | None,
) -> tuple[str, float]:
    executable = robocopy_path or shutil.which("robocopy")
    if not executable:
        raise FileNotFoundError("Robocopy executable was not found on PATH.")

    log_fd, log_name = tempfile.mkstemp(prefix="mmt-robocopy-", suffix=".log")
    os.close(log_fd)
    log_path = Path(log_name)
    command = [
        executable,
        str(source_root),
        str(target_root),
        "/S",                         # Include non-empty subdirectories.
        f"/MT:{ROBOCOPY_COPY_THREADS}",
        "/R:0", "/W:0",              # Never stall on repeated retries.
        "/COPY:DAT", "/DCOPY:DA",   # Data, attributes and timestamps.
        "/XJ",                        # Never traverse directory junctions.
        "/XF", "meta.ini", "meta.ini.backup-*", "*.mohidden",
        "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
        f"/LOG:{log_path}",            # Avoid console/logging overhead per file.
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if platform_name == "nt" else 0
    process: subprocess.Popen[Any] | None = None
    started = time.perf_counter()
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        while True:
            try:
                return_code = process.wait(timeout=0.20)
                break
            except subprocess.TimeoutExpired:
                if cancel_check is not None:
                    cancel_check()
        elapsed = max(0.0, time.perf_counter() - started)
        # Robocopy uses a bit-coded exit status. Values 0–7 indicate successful
        # copies and/or non-fatal differences; 8 and above indicate failures.
        if int(return_code) >= 8:
            try:
                log_tail = "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-35:])
            except OSError:
                log_tail = "Robocopy did not leave a readable diagnostic log."
            raise OSError(
                f"Robocopy failed with exit code {return_code}: "
                f"{source_root} -> {target_root}\n{log_tail}"
            )
        logger.info(
            "Robocopy mod-file copy completed: source=%s target=%s threads=%d exit_code=%d elapsed=%.3fs",
            source_root, target_root, ROBOCOPY_COPY_THREADS, return_code, elapsed,
        )
        return "robocopy_mt", elapsed
    except BaseException:
        if process is not None:
            _terminate_process(process)
        raise
    finally:
        try:
            log_path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not remove temporary Robocopy log: %s", log_path, exc_info=True)


def _parallel_file_copy(
    entries: list[tuple[Path, str, int]],
    target_root: Path,
    *,
    cancel_check: Callable[[], None] | None,
    workers: int = FALLBACK_COPY_THREADS,
) -> tuple[float, int]:
    """Copy explicit safe inventory entries without sharing source file data."""
    def copy_one(entry: tuple[Path, str, int]) -> None:
        source_file, relative, _size = entry
        if cancel_check is not None:
            cancel_check()
        destination = target_root.joinpath(*relative.split("/"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Stream files in moderately large chunks so an individual large file
        # remains cancellable while several independent files are copied in
        # parallel. A worker checks the thread-safe cancellation event between
        # chunks; no GUI callback is invoked from worker threads.
        with source_file.open("rb") as source_stream, destination.open("wb") as destination_stream:
            while True:
                if cancel_check is not None:
                    cancel_check()
                chunk = source_stream.read(4 * 1024 * 1024)
                if not chunk:
                    break
                destination_stream.write(chunk)
        shutil.copystat(source_file, destination)

    started = time.perf_counter()
    worker_count = max(1, min(int(workers), len(entries) or 1))
    # Keep only a small multiple of the worker count queued so cancellation
    # does not leave hundreds of file tasks waiting behind active copies.
    batch_size = max(worker_count, worker_count * 2)
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="MMT-ModCopy") as executor:
        for offset in range(0, len(entries), batch_size):
            if cancel_check is not None:
                cancel_check()
            batch = entries[offset:offset + batch_size]
            pending: set[Future[None]] = {executor.submit(copy_one, item) for item in batch}
            while pending:
                done, pending = wait(pending, timeout=0.20, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
                if cancel_check is not None:
                    cancel_check()
    return max(0.0, time.perf_counter() - started), worker_count


def copy_mod_file_inventory(
    source_root: str | Path,
    target_root: str | Path,
    file_inventory: FileInventory,
    logger: logging.Logger,
    *,
    allow_robocopy: bool = True,
    relative_transform: Callable[[str], str | None] | None = None,
    skipped_reparse_points: int = 0,
    cancel_check: Callable[[], None] | None = None,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    platform_name: str | None = None,
    robocopy_path: str | None = None,
) -> dict[str, Any]:
    """Copy the inventoried regular files, never hard-link them to the source.

    On Windows, ordinary untransformed directory trees use Robocopy with a
    bounded multithreaded worker pool. Trees requiring path rewriting, or trees
    containing skipped reparse points, use a bounded thread pool over the exact
    safe inventory instead. Progress is reported once after the complete mod,
    not for every file or byte block.
    """
    source = Path(source_root).resolve()
    target = Path(target_root)
    target.mkdir(parents=True, exist_ok=True)
    entries: list[tuple[Path, str, int]] = []
    total_bytes = 0
    for source_file, raw_relative, raw_size in file_inventory:
        relative = _safe_relative_path(raw_relative)
        if relative_transform is not None:
            transformed = relative_transform(relative)
            if transformed is None or not str(transformed).strip():
                continue
            relative = _safe_relative_path(str(transformed))
        size = max(0, int(raw_size))
        entries.append((Path(source_file), relative, size))
        total_bytes += size

    destination_keys = [relative.casefold() for _source_file, relative, _size in entries]
    has_destination_collisions = len(destination_keys) != len(set(destination_keys))
    if has_destination_collisions:
        logger.warning(
            "Mod-file path transformation produced destination collisions; "
            "using a serial ordered copy to preserve deterministic overwrite behavior."
        )

    if not entries:
        raise ValueError(f"Source mod folder contains no transferable regular files: {source}")
    if cancel_check is not None:
        cancel_check()

    platform = platform_name or os.name
    method = "threadpool_serial_collision" if has_destination_collisions else "threadpool"
    copy_threads = 1 if has_destination_collisions else FALLBACK_COPY_THREADS
    if (allow_robocopy and relative_transform is None and skipped_reparse_points == 0
            and platform == "nt" and not has_destination_collisions):
        try:
            method, elapsed = _robocopy_copy(
                source, target, logger,
                cancel_check=cancel_check,
                platform_name=platform,
                robocopy_path=robocopy_path,
            )
        except FileNotFoundError as exc:
            logger.info("Robocopy is unavailable; using bounded parallel file copy: %s", exc)
            elapsed, copy_threads = _parallel_file_copy(
                entries, target, cancel_check=cancel_check, workers=copy_threads,
            )
        else:
            pass
        if method == "robocopy_mt":
            copy_threads = ROBOCOPY_COPY_THREADS
    else:
        elapsed, copy_threads = _parallel_file_copy(
            entries, target, cancel_check=cancel_check, workers=copy_threads,
        )

    if cancel_check is not None:
        cancel_check()
    throughput_mib_s = (total_bytes / (1024 * 1024) / elapsed) if elapsed > 0 else 0.0
    logger.info(
        "Independent mod-file copy complete: method=%s files=%d bytes=%d elapsed=%.3fs throughput=%.2f MiB/s skipped_reparse=%d",
        method, len(entries), total_bytes, elapsed, throughput_mib_s, skipped_reparse_points,
    )
    if progress_callback is not None:
        progress_callback(
            total_bytes, max(1, total_bytes),
            f"{len(entries)} files copied", "mod_file_copy",
        )
    return {
        "filesCopied": len(entries),
        "filesLinked": 0,
        "bytesCopied": total_bytes,
        "bytes": total_bytes,
        "skippedReparsePoints": int(skipped_reparse_points),
        "copyMethod": method,
        "copyThreads": copy_threads,
        "elapsedSeconds": elapsed,
        "throughputMiBs": throughput_mib_s,
    }
