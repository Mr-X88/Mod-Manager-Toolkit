"""Find the archives a Wabbajack list needs and reuse local copies of them.

Nexus Mods only allows automated downloads for Premium accounts. For everyone
else MMT lists the missing files with their pages and takes over archives that
are already on this PC. wabbajack_fetch downloads what can be downloaded. Existing files are only read and copied, never moved.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote, urlsplit

from .wabbajack import XXHash64, read_wabbajack_modlist_document

_CHUNK_SIZE = 4 * 1024 * 1024
_FAST_HASH_SIZE = 1024 * 1024
_GAME_FILE_KIND = "gamefilesourcedownloader"
# MMT downloads these sources itself, without an account, see wabbajack_fetch.
_AUTOMATIC_KINDS = {"httpdownloader", "wabbajackcdndownloader"}
_CDN_HOSTS = {"authored-files.wabbajack.org", "wabbajack.b-cdn.net"}
_FORUMS = {"loverslabdownloader": ("loverslab.com", "https://www.loverslab.com"),
           "vectorplexusdownloader": ("vectorplexis.com", "https://vectorplexis.com")}
_INCOMPLETE_SUFFIXES = {".crdownload", ".part", ".partial", ".tmp", ".download", ".opdownload", ".meta"}
_NEXUS_DOMAINS = {"moddingtools": "site"}
_LOG_PREFIX = re.compile(r"^\d+:\d+:\d+\.\d+ \[\w+\] (?:\([\w.]+\) )?")
_FILE_WITH_SIZE = re.compile(r"^(?P<name>.+) \([\d.,\s]+[KMGT]?i?B\)(?P<rest>(?: - |: ).*)$")
_LINK = re.compile(r"https://\S+")


class ManualDownloadsRequired(RuntimeError):
    """The official installer stopped because files must be downloaded by hand."""

    def __init__(self, message: str, links: dict[str, str]) -> None:
        super().__init__(message)
        self.links = links


@dataclass
class ManualDownloadPlan:
    """The state of the download list between two import attempts."""

    missing: list[dict[str, Any]]
    downloads_root: str
    reused: int = 0
    links: dict[str, str] = field(default_factory=dict)
    opened: set[str] = field(default_factory=set)
    request: tuple[Any, ...] = ()

    def __repr__(self) -> str:  # keeps the run log short
        return f"<ManualDownloadPlan missing={len(self.missing)} reused={self.reused}>"


def is_web_link(value: Any) -> bool:
    """Only https links from a list may be handed to the browser."""
    try:
        parts = urlsplit(str(value or ""))
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.netloc)


def manual_download_links(lines: Iterable[str]) -> dict[str, str] | None:
    """Read file names and pages from the installer output.

    Returns None when the output does not ask for manual downloads.
    """
    requested = False
    links: dict[str, str] = {}
    current = ""
    for raw in lines:
        line = _LOG_PREFIX.sub("", str(raw)).strip()
        if "must be downloaded by hand" in line or "only allows automated downloads for premium" in line:
            requested = True
        match = _FILE_WITH_SIZE.match(line)
        if match:
            current = match["name"].strip()
        link = _LINK.search(match["rest"] if match else line)
        if link and current:
            links.setdefault(current.casefold(), link.group(0))
            current = ""
    return links if requested else None


def _kind(state: dict[str, Any]) -> str:
    return re.split(r"[,+]", str(state.get("$type") or ""), maxsplit=1)[0].strip().casefold()


def nexus_domain(game: Any) -> str:
    """Return the Nexus Mods domain for a game name of Wabbajack, or an empty text."""
    name = re.sub(r"[^a-z0-9]", "", str(game or "").casefold())
    return _NEXUS_DOMAINS.get(name, name)


def _page(kind: str, state: dict[str, Any]) -> tuple[str, str]:
    """Return the display name of the source and its page."""
    if kind == "nexusdownloader":
        domain = nexus_domain(state.get("GameName"))
        mod_id, file_id = str(state.get("ModID") or ""), str(state.get("FileID") or "")
        if domain and mod_id.isdigit() and file_id.isdigit():
            return "Nexus Mods", f"https://www.nexusmods.com/{domain}/mods/{mod_id}?tab=files&file_id={file_id}"
        return "Nexus Mods", ""
    if kind == "googledrivedownloader" and re.fullmatch(r"[A-Za-z0-9_-]+", str(state.get("Id") or "")):
        return "Google Drive", f"https://drive.google.com/uc?id={state['Id']}&export=download"
    if kind.split("+")[0] in _FORUMS and str(state.get("IPS4Mod") or "").strip():
        name, site = _FORUMS[kind.split("+")[0]]
        number = quote(str(state["IPS4Mod"]).strip(), safe="-")
        attachment = "applications/core/interface/file/attachment.php?id=" + number
        return name, f"{site}/{attachment if state.get('IsAttachment') else f'files/file/{number}/'}"
    link = str(state.get("Url") or state.get("URL") or state.get("Uri") or "")
    if kind == "wabbajackcdndownloader" and is_web_link(link):
        parts = urlsplit(link)
        file_id = parts.path.strip("/").split("/")[0]
        if (parts.hostname or "").casefold() not in _CDN_HOSTS or not file_id:
            return "Wabbajack CDN", ""
        return "Wabbajack CDN", f"https://build.wabbajack.org/authored_files/download/{file_id}"
    if is_web_link(link):
        return urlsplit(link).netloc.removeprefix("www."), link
    return kind.removesuffix("downloader") or "?", ""


def required_archives(wabbajack_file: str | Path) -> list[dict[str, Any]]:
    """Return every archive of the list that has to exist as a download."""
    rows = read_wabbajack_modlist_document(wabbajack_file).get("Archives")
    result: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("State"), dict):
            continue
        kind = _kind(row["State"])
        size, name, digest = row.get("Size"), str(row.get("Name") or "").strip(), str(row.get("Hash") or "")
        if kind == _GAME_FILE_KIND or not name or not digest or isinstance(size, bool) or not isinstance(size, int):
            continue
        source, link = _page(kind, row["State"])
        result.append({
            "name": name, "size": size, "hash": digest, "source": source, "link": link,
            "automatic": kind in _AUTOMATIC_KINDS,
        })
    return result


def windows_downloads_folder() -> Path | None:
    """Return the user's own Downloads folder, also when it was moved."""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            value = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
        folder = Path(os.path.expandvars(str(value)))
        if folder.is_absolute() and folder.is_dir():
            return folder
    except (ImportError, OSError):
        pass
    folder = Path.home() / "Downloads"
    return folder if folder.is_dir() else None


def _files_by_size(folder: Path) -> dict[int, list[Path]]:
    result: dict[int, list[Path]] = {}
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    if entry.is_file() and Path(entry.name).suffix.casefold() not in _INCOMPLETE_SUFFIXES:
                        result.setdefault(entry.stat().st_size, []).append(Path(entry.path))
                except OSError:
                    continue
    except OSError:
        pass
    return result


def _read_hashed(source: Path, check_cancelled: Callable[[], Any], output: Any = None) -> str:
    hasher = XXHash64()
    with source.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            check_cancelled()
            hasher.update(chunk)
            if output is not None:
                output.write(chunk)
    return hasher.wabbajack_base64()


_hash_cache: dict[tuple[str, int, int], str] = {}


def _file_hash(path: Path, check_cancelled: Callable[[], Any]) -> str:
    stat = path.stat()
    key = (os.path.normcase(str(path)), stat.st_size, stat.st_mtime_ns)
    if key not in _hash_cache:
        digest = None
        if stat.st_size > _FAST_HASH_SIZE:  # 7-Zip reads large files many times faster
            from .wabbajack_formats import fast_hashes

            digest = next(iter((fast_hashes(path, check_cancelled) or {}).values()), None)
        _hash_cache[key] = digest or _read_hashed(path, check_cancelled)
    return _hash_cache[key]


def _target_path(root: Path, archive: dict[str, Any]) -> Path:
    """Build a safe file name; the name comes from a downloaded list."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", archive["name"]).strip(" .") or "archive"
    target = root / name
    if target.exists():  # another file has this name: keep it
        tag = re.sub(r"[^A-Za-z0-9]", "", archive["hash"])[:8]
        target = root / f"{Path(name).stem}-{tag}{Path(name).suffix}"
    return target


def _copy_verified(source: Path, target: Path, expected: str, check_cancelled: Callable[[], Any]) -> bool:
    """Copy one archive; the copy only gets its final name if the hash matches."""
    partial = target.with_name(target.name + ".mmt.part")
    try:
        with partial.open("wb") as output:
            digest = _read_hashed(source, check_cancelled, output)
        if digest != expected:
            stat = source.stat()
            _hash_cache[(os.path.normcase(str(source)), stat.st_size, stat.st_mtime_ns)] = digest
            return False
        os.replace(partial, target)
        return True
    finally:
        partial.unlink(missing_ok=True)


def reuse_local_archives(
    archives: list[dict[str, Any]], downloads_root: str | Path, search_folders: Iterable[str | Path],
    logger: logging.Logger, *, verify_existing: bool = False, copy: bool = True,
    progress: Callable[[int, int, str], Any] | None = None,
    check_cancelled: Callable[[], Any] = lambda: None,
) -> tuple[list[dict[str, Any]], int]:
    """Copy matching archives into Wabbajack's download folder.

    Returns the archives that are still missing and the number of copied files.
    Every archive that was found gets its ``path`` in the download folder.
    Files already in the download folder are recognized by name and size, because
    Wabbajack checks them itself; ``verify_existing`` also compares the hash.
    Without ``copy`` nothing is written: ``path`` is then the file where it was found.
    """
    root = Path(downloads_root)
    if copy:
        root.mkdir(parents=True, exist_ok=True)
    present = _files_by_size(root)
    seen = {os.path.normcase(os.path.abspath(root))}
    available: dict[int, list[Path]] = {}
    for raw in search_folders:
        folder = Path(raw)
        key = os.path.normcase(os.path.abspath(folder))
        if key in seen:
            continue
        seen.add(key)
        for size, paths in _files_by_size(folder).items():
            available.setdefault(size, []).extend(paths)
    sizes = Counter(item["size"] for item in archives)
    missing: list[dict[str, Any]] = []
    copied = 0
    for index, archive in enumerate(archives, 1):
        check_cancelled()
        if progress is not None:
            progress(index, len(archives), archive["name"])
        size, expected = archive["size"], archive["hash"]
        needs_hash = verify_existing or sizes[size] > 1
        found = False
        for path in present.get(size, ()):
            try:
                same_name = path.name.casefold() == archive["name"].casefold()
                found = (same_name and not needs_hash) or _file_hash(path, check_cancelled) == expected
            except InterruptedError:  # a cancellation is an OSError, too
                raise
            except OSError as exc:
                logger.warning("Could not check the downloaded archive %s: %s", path, exc)
            if found:
                archive["path"] = str(path)
                break
        if not found:
            for path in available.get(size, ()):
                try:
                    stat = path.stat()
                    known = _hash_cache.get((os.path.normcase(str(path)), stat.st_size, stat.st_mtime_ns))
                    if known is not None and known != expected:
                        continue
                    if not copy:
                        # A size that occurs only once is enough for a preview.
                        found = (known is not None or (sizes[size] == 1 and len(available[size]) == 1)
                                 or _file_hash(path, check_cancelled) == expected)
                        if found:
                            archive["path"] = str(path)
                            break
                        continue
                    target = _target_path(root, archive)
                    found = _copy_verified(path, target, expected, check_cancelled)
                except InterruptedError:  # a cancellation is an OSError, too
                    raise
                except OSError as exc:
                    logger.warning("Could not copy the existing archive %s: %s", path, exc)
                if found:
                    archive["path"] = str(target)
                    copied += 1
                    logger.info("Copied an existing, verified archive for Wabbajack: %s", path)
                    break
        if not found:
            missing.append(archive)
    return missing, copied


def manual_archives(missing: list[dict[str, Any]], links: dict[str, str]) -> list[dict[str, Any]]:
    """Keep what the user must download and use the page the installer named."""
    result: list[dict[str, Any]] = []
    for archive in missing:
        link = links.get(archive["name"].casefold(), "")
        if archive["automatic"] and not link:
            continue
        result.append({**archive, "link": link if is_web_link(link) else archive["link"]})
    return result
