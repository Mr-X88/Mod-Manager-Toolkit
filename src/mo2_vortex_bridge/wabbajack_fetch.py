"""Download the archives of a Wabbajack list without the Wabbajack program.

Direct links and Wabbajack's own file server need no account. Everything else, such
as files on Nexus Mods, and every file that could not be downloaded, goes to the
list of files that the user downloads by hand.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .version import APP_VERSION
from .wabbajack import _download_cdn_file, _encode_url_for_request
from .wabbajack_downloads import (
    ManualDownloadsRequired, _file_hash, _files_by_size, _kind, _page, _target_path, is_web_link,
)

_WORKERS = 3
_ATTEMPTS = 3
_HEADER = re.compile(r"[A-Za-z0-9-]{1,64}")
_OWN_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "accept-encoding"}


def _download(url: str, headers: dict[str, str], target: Path, size: int,
              advance: Callable[[int], Any], check_cancelled: Callable[[], Any]) -> None:
    if urlsplit(url).scheme not in {"https", "http"}:
        raise ValueError("The list names an unknown kind of address")
    request = Request(_encode_url_for_request(url), headers={
        "User-Agent": f"ModManagerToolkit/{APP_VERSION}", "Accept-Encoding": "identity", **headers})
    received = 0
    try:
        with urlopen(request, timeout=60) as response, target.open("wb") as output:
            for block in iter(lambda: response.read(256 * 1024), b""):
                check_cancelled()
                received += len(block)
                if received > size:
                    raise ValueError("The server sent another file")
                output.write(block)
                advance(len(block))
        if received != size:
            raise ValueError(f"The download is incomplete: {received} of {size} bytes")
    except BaseException:
        advance(-received)
        raise


def _header_values(state: dict[str, Any]) -> dict[str, str]:
    result = {}
    for line in state.get("Headers") or []:
        name, separator, value = str(line).partition(":")
        if separator and _HEADER.fullmatch(name.strip()) and name.strip().casefold() not in _OWN_HEADERS:
            result[name.strip()] = re.sub(r"[\r\n]", "", value).strip()
    return result


def fetch_archives(
    archives: list[dict[str, Any]], downloads: Path, logger: logging.Logger, *,
    progress: Callable[[int, int, str], Any] = lambda _done, _total, _label: None,
    check_cancelled: Callable[[], Any] = lambda: None, cancel_event: threading.Event | None = None,
) -> int:
    """Download the missing ``archives``; raises ManualDownloadsRequired for the rest."""
    downloads.mkdir(parents=True, exist_ok=True)
    present = _files_by_size(downloads)
    missing = []
    for item in archives:
        check_cancelled()
        if _kind(item["State"]) != "gamefilesourcedownloader" and not any(
                _file_hash(path, check_cancelled) == item["Hash"] for path in present.get(item["Size"], ())):
            missing.append(item)
    if not missing:
        return 0
    total, done, lock, stop = sum(item["Size"] for item in missing), 0, threading.Lock(), threading.Event()
    failed: dict[str, str] = {}

    def check() -> None:
        if stop.is_set():
            raise InterruptedError("The downloads were stopped")
        check_cancelled()

    def fetch(item: dict[str, Any]) -> None:
        name, size, digest, state = str(item["Name"]), item["Size"], str(item["Hash"]), item["State"]
        kind = _kind(state)

        def advance(amount: int) -> None:
            nonlocal done
            with lock:
                done += amount
                progress(done, total, name)
        if kind not in {"wabbajackcdndownloader", "httpdownloader"}:
            with lock:
                failed[name.casefold()] = _page(kind, state)[1]
            return
        with lock:
            target = _target_path(downloads, {"name": name, "hash": digest})
            partial = target.with_name(target.name + ".mmt.part")
            partial.touch()
        try:
            for attempt in range(1, _ATTEMPTS + 1):
                check()
                try:
                    if kind == "wabbajackcdndownloader":
                        _download_cdn_file(str(state.get("Url") or ""), digest, size, partial, None,
                                           cancel_event, logger, 4)
                        advance(size)
                    else:
                        _download(str(state.get("Url") or ""), _header_values(state), partial, size, advance, check)
                    if _file_hash(partial, check) != digest:
                        advance(-size)
                        raise ValueError("The downloaded file has another content")
                    os.replace(partial, target)
                    logger.info("Downloaded and verified: %s", target.name)
                    return
                except InterruptedError:  # a cancellation is an OSError, too
                    raise
                except (OSError, ValueError) as exc:
                    final = getattr(exc, "code", 0) in {401, 403, 404, 410, 429} or attempt == _ATTEMPTS
                    logger.log(logging.WARNING if final else logging.INFO,
                               "Download failed (%d of %d): %s: %s", attempt, _ATTEMPTS, name, exc)
                    if final:
                        with lock:
                            failed[name.casefold()] = _page(kind, state)[1]
                        return
                    time.sleep(attempt)
        finally:
            partial.unlink(missing_ok=True)

    logger.info("Downloading %d archives of the list: %d bytes", len(missing), total)
    with ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="wabbajack-download") as pool:
        jobs = [pool.submit(fetch, item) for item in missing]
        try:
            for job in as_completed(jobs):
                job.result()
        except BaseException:
            stop.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
    if failed:
        raise ManualDownloadsRequired(
            f"{len(failed)} files could not be downloaded: {', '.join(sorted(failed)[:10])}",
            {name: link for name, link in failed.items() if is_web_link(link)})
    return len(missing)
