"""Install a Wabbajack list without the Wabbajack program.

The steps follow AInstaller and StandardInstaller of Wabbajack (GPL-3.0,
https://github.com/wabbajack-tools/wabbajack). Every archive and every installed
file is checked against the hash in the list. Nothing outside the installation
folder is written; the downloads and the game folder are only read.

MMT does not convert textures and does not build BA2 archives. ``unsupported_steps``
names such steps before anything is downloaded or installed.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from .wabbajack import installation_result, read_wabbajack_modlist_document, xxhash64_base64
from .wabbajack_downloads import _file_hash, _files_by_size, _kind
from .wabbajack_formats import (
    BA2_MAGIC, BSA_MAGIC, FALLOUT, OBLIVION, PATCH_MAGIC, SKYRIM_SE, _run_seven_zip, apply_patch, fast_hashes,
    list_game_archive, long_path, read_game_archive_member, replace_file, write_bsa,
)

_BSA_FOLDER = "TEMP_BSA_FILES"
_UNPACK_FOLDER = "__mmt_unpack__"
# The list author's tools change these after their hash was taken.
_CHANGED_FILES = {"modlist.txt", "skyrimprefs.ini"}
_WORKERS = 4
_FROM_ARCHIVE = {"fromarchive", "patchedfromarchive"}
_INLINE = {"inlinefile", "propertyfile", "remappedinlinefile"}
_NO_OUTPUT = {"archivemeta", "ignoreddirectly", "nomatch"}
_GAME_FILE = "gamefilesourcedownloader"
_FORBIDDEN = re.compile(r'[<>:"|?*\x00-\x1f]')

Progress = Callable[[int, int, str], Any]


class UnsupportedListError(RuntimeError):
    """The list needs a step that only the Wabbajack program can do."""

    def __init__(self, steps: list[str]) -> None:
        super().__init__("This list needs steps that MMT cannot do itself: " + ", ".join(steps))
        self.steps = steps


def _split(value: Any) -> list[str]:
    return [part for part in str(value or "").replace("\\", "/").split("/") if part not in {"", "."}]


def _target(root: Path, value: Any) -> Path:
    """Return a path below ``root``; the name comes from a downloaded list."""
    parts = _split(value)
    if not parts or any(part == ".." or _FORBIDDEN.search(part) for part in parts):
        raise ValueError(f"The list contains an unsafe path: {value!r}")
    return root.joinpath(*parts)


def _hash_path(item: dict[str, Any]) -> list[str]:
    value = item.get("ArchiveHashPath")
    return [str(part) for part in value] if isinstance(value, list) else []


def _state_kind(item: dict[str, Any]) -> str:
    return _kind(item.get("State") if isinstance(item.get("State"), dict) else {})


def unsupported_steps(list_file: Path, document: dict[str, Any] | None = None) -> list[str]:
    """Name the steps of a list that MMT cannot do; empty for most lists."""
    document = document or read_wabbajack_modlist_document(list_file)
    names = {str(item.get("Hash")): str(item.get("Name") or "") for item in document.get("Archives") or []}
    game = str(document.get("GameType") or "").casefold()
    found: Counter[str] = Counter()
    with zipfile.ZipFile(list_file) as source:
        members = set(source.namelist())
        for item in document.get("Directives") or []:
            kind = _kind(item)
            if kind in {"patchedfromarchive", "mergedpatch"} and str(item.get("PatchID")) in members:
                with source.open(str(item["PatchID"])) as stream:
                    if stream.read(len(PATCH_MAGIC)) != PATCH_MAGIC:
                        found["old patch format"] += 1
            if kind == "createbsa":
                state = item.get("State") if isinstance(item.get("State"), dict) else {}
                if _kind(state) != "bsastate" or state.get("Version") not in {OBLIVION, FALLOUT, SKYRIM_SE}:
                    found[f"CreateBSA {str(state.get('$type') or '?').split(',')[0]}"] += 1
            elif kind == "transformedtexture":
                found["TransformedTexture"] += 1
            elif kind not in _FROM_ARCHIVE | _INLINE | _NO_OUTPUT | {"mergedpatch"}:
                found[str(item.get("$type") or "?").split(",")[0]] += 1
            path = _hash_path(item)
            containers = [names.get(path[0], ""), *path[1:-1]] if len(path) > 1 else []
            if any(name.casefold().endswith(".ba2") for name in containers) and path[-1].casefold().endswith(".dds"):
                found["BA2 textures"] += 1
            elif game == "morrowind" and any(name.casefold().endswith(".bsa") for name in containers):
                found["Morrowind BSA"] += 1
    return [f"{name} ({count})" for name, count in sorted(found.items())]


def archive_downloads(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the archives that the files of this list are taken from."""
    used = {_hash_path(item)[0] for item in document.get("Directives") or [] if _hash_path(item)}
    return [item for item in document.get("Archives") or [] if isinstance(item, dict) and item.get("Hash") in used]


def _find_archive(
    archive: dict[str, Any], present: dict[int, list[Path]], game_folder: Path | None, game: str,
    check_cancelled: Callable[[], Any],
) -> Path | None:
    size, digest = archive.get("Size"), str(archive.get("Hash"))
    candidates = list(present.get(size, ())) if isinstance(size, int) else []
    name = str(archive.get("Name") or "").casefold()
    candidates.sort(key=lambda path: path.name.casefold() != name)
    state = archive.get("State") or {}
    if (_state_kind(archive) == _GAME_FILE and game_folder is not None
            and str(state.get("Game") or game).casefold() == game.casefold()):
        source = _target(game_folder, state.get("GameFile"))
        if source.is_file() and source.stat().st_size == size:
            candidates.append(source)
    return next((path for path in candidates if _file_hash(path, check_cancelled) == digest), None)


class _Installation:
    def __init__(self, list_file: Path, install: Path, logger: logging.Logger, progress: Progress,
                 check_cancelled: Callable[[], Any]) -> None:
        self.install, self.logger, self.check = install, logger, check_cancelled
        self.temporary = install / _UNPACK_FOLDER
        self.source = zipfile.ZipFile(list_file)
        self._source_lock = threading.Lock()
        self._counter_lock = threading.Lock()
        self._folders = 0
        self._report = progress
        self._done = 0
        self.total = 1

    def payload(self, name: Any) -> bytes:
        try:
            with self._source_lock:
                return self.source.read(str(name))
        except KeyError as exc:
            raise ValueError(f"The list is incomplete: {name}") from exc

    def advance(self, amount: int, label: str) -> None:
        with self._counter_lock:
            self._done += amount
            self._report(self._done, self.total, label)

    def _folder(self) -> Path:
        with self._counter_lock:
            self._folders += 1
            folder = self.temporary / str(self._folders)
        long_path(folder).mkdir(parents=True)
        return folder

    def _write(self, stream: Any, target: Path) -> None:
        long_path(target.parent).mkdir(parents=True, exist_ok=True)
        with long_path(target).open("wb") as writer:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                self.check()
                writer.write(chunk)

    # -- unpacking --
    def _unpack_game_archive(self, container: Path, wanted: dict[str, str], folder: Path) -> dict[str, Path]:
        result = {}
        with long_path(container).open("rb") as stream:
            for member in list_game_archive(container):
                key = "/".join(_split(member.name)).casefold()
                if key in wanted and key not in result:
                    self.check()
                    result[key] = folder / str(len(result))
                    long_path(result[key]).write_bytes(read_game_archive_member(stream, member))
        return result

    def _unpack_zip(self, container: Path, names: dict[str, str], folder: Path) -> dict[str, Path]:
        result = {}
        with zipfile.ZipFile(long_path(container)) as archive:
            for index, (key, name) in enumerate(names.items()):
                result[key] = folder / str(index)
                with archive.open(name) as stream:
                    self._write(stream, result[key])
        return result

    def _unpack_external(self, container: Path, names: dict[str, str], folder: Path) -> dict[str, Path]:
        """Unpack with 7-Zip in one run, which matters for solid archives."""
        listing = folder.with_suffix(".txt")
        long_path(listing).write_text("\n".join(names.values()) + "\n", encoding="utf-8", newline="\n")
        code, text = _run_seven_zip([
            "x", "-y", "-bd", "-bb0", "-spd", "-aoa", "-scsUTF-8", "-sccUTF-8", f"-o{folder}", str(container),
            f"@{listing}"], self.check)
        long_path(listing).unlink(missing_ok=True)
        if code not in {0, 1}:
            raise RuntimeError(f"7-Zip could not unpack {container.name}: {text.strip()[-600:]}")
        found: dict[str, Path] = {}
        root = str(long_path(folder))
        for current, _folders, files in os.walk(root):
            for name in files:
                path = Path(current) / name
                if path.is_symlink():
                    raise ValueError(f"The archive contains a link: {container.name}")
                found[os.path.relpath(path, root).replace("\\", "/").casefold()] = path
        return {key: found[key] for key in names if key in found}

    def _unpack(self, container: Path, wanted: dict[str, str]) -> dict[str, Path]:
        """Unpack members; ``wanted`` holds the hash of the member, if the list names it."""
        folder = self._folder()
        with long_path(container).open("rb") as stream:
            magic = stream.read(4)
        if magic in {BSA_MAGIC, BA2_MAGIC}:
            return self._unpack_game_archive(container, wanted, folder)
        names: dict[str, str] = {}
        is_zip = zipfile.is_zipfile(long_path(container)) and magic[:2] == b"PK"
        if is_zip:
            with zipfile.ZipFile(long_path(container)) as archive:
                for info in archive.infolist():
                    if not info.is_dir():
                        names.setdefault("/".join(_split(info.filename)).casefold(), info.filename)
                # Methods such as Deflate64 are left to 7-Zip.
                is_zip = all(info.compress_type in {0, 8, 12, 14} and not info.flag_bits & 1
                             for info in archive.infolist())
        if not is_zip:
            from .fomod_reconstruction import _ArchiveReader

            names = {name.casefold(): name for name in _ArchiveReader(container).list_files()}
        unpack = self._unpack_zip if is_zip else self._unpack_external
        result = unpack(container, {key: names[key] for key in wanted if key in names}, folder)
        lost = {key: digest for key, digest in wanted.items() if key not in result}
        if lost:
            result.update(self._find_by_content(container, lost, names, unpack))
        return result

    def _find_by_content(self, container: Path, lost: dict[str, str], names: dict[str, str],
                         unpack: Callable[..., dict[str, Path]]) -> dict[str, Path]:
        """Find members whose names use another character set than the list."""
        candidates = {key: name for key, name in names.items() if not name.isascii()}
        if not candidates or not all(lost.values()):
            return {}
        by_hash = {_file_hash(path, self.check): path
                   for path in unpack(container, candidates, self._folder()).values()}
        return {key: by_hash[digest] for key, digest in lost.items() if digest in by_hash}

    # -- archives --
    def from_archive(self, container: Path, items: list[tuple[list[str], dict[str, Any]]], label: str, *,
                     original: bool = True) -> None:
        """Create all files that come from ``container`` or from archives in it."""
        here = [item for rest, item in items if not rest]
        inside: dict[str, list[tuple[list[str], dict[str, Any]]]] = defaultdict(list)
        for rest, item in items:
            if rest:
                inside["/".join(_split(rest[0])).casefold()].append((rest[1:], item))
        if inside:
            wanted = {}
            for key, uses in inside.items():
                rest, item = uses[0]
                wanted[key] = "" if rest else str(item.get("FromHash") or item.get("Hash") or "")
            members = self._unpack(container, wanted)
            missing = sorted(set(inside) - set(members))
            if missing:
                raise FileNotFoundError(f"{label} does not contain {len(missing)} needed files, e.g. {missing[0]}")
            for key, uses in inside.items():
                self.from_archive(members[key], uses, label, original=False)
        for index, item in enumerate(here):
            self.check()
            target = _target(self.install, item.get("To"))
            long_path(target.parent).mkdir(parents=True, exist_ok=True)
            if _kind(item) == "patchedfromarchive":
                try:
                    apply_patch(container, self.payload(item.get("PatchID")), target, self.check)
                except ValueError as exc:
                    raise ValueError(f"{item.get('To')}: {exc}") from exc
            elif original or index < len(here) - 1:
                with long_path(container).open("rb") as stream:
                    self._write(stream, target)
            else:
                replace_file(container, target)
            self.advance(max(1, int(item.get("Size") or 0)), label)

    # -- other steps --
    def inline(self, item: dict[str, Any], folders: dict[str, Path | None]) -> None:
        target = _target(self.install, item.get("To"))
        data = self.payload(item.get("SourceDataID"))
        if _kind(item) == "remappedinlinefile":
            text = data.decode("utf-8", errors="surrogateescape")
            for name, folder in folders.items():
                if folder is None:
                    continue
                path = str(folder)
                for form, value in (("BACK", path), ("DOUBLE_BACK", path.replace("\\", "\\\\")),
                                    ("FORWARD", path.replace("\\", "/"))):
                    text = text.replace("{--||%s_PATH_MAGIC_%s||--}" % (name, form), value)
            data = text.encode("utf-8", errors="surrogateescape")
        elif target.name.casefold() not in _CHANGED_FILES and xxhash64_base64(data) != item.get("Hash"):
            raise ValueError(f"A file inside the list is damaged: {item.get('To')}")
        long_path(target.parent).mkdir(parents=True, exist_ok=True)
        long_path(target).write_bytes(data)

    def verify(self, items: list[dict[str, Any]]) -> None:
        """Compare every installed file with the hash in the list."""
        known: dict[str, str] | None = {}
        if len(items) > 1:
            known = fast_hashes(self.install, self.check)
        wrong = []
        for item in items:
            self.check()
            key = "/".join(_split(item.get("To"))).casefold()
            digest = (known or {}).get(key)
            if digest is None:
                digest = _file_hash(long_path(_target(self.install, item.get("To"))), self.check)
            if digest != item.get("Hash"):
                wrong.append(str(item.get("To")))
        if wrong:
            raise ValueError(f"{len(wrong)} installed files do not match the list, e.g. {wrong[0]}")
        self.logger.info("Installed files checked against the list: %d", len(items))

    def build_bsa(self, item: dict[str, Any]) -> None:
        state = item["State"]
        source = _target(self.install / _BSA_FOLDER, item.get("TempID"))
        target = _target(self.install, item.get("To"))
        long_path(target.parent).mkdir(parents=True, exist_ok=True)
        files = [(str(row["Path"]), _target(source, row["Path"]), bool(row.get("FlipCompression")))
                 for row in item.get("FileStates") or []]
        write_bsa(target, int(state["Version"]), int(state["ArchiveFlags"]), int(state["FileFlags"]), files, self.check)
        if len(list_game_archive(target)) != len(files):
            raise ValueError(f"The game archive is incomplete: {item.get('To')}")

    def merge(self, item: dict[str, Any]) -> None:
        """Build a merged plugin from plugins that are installed already."""
        joined = self._folder() / "sources"
        with long_path(joined).open("wb") as writer:
            for row in item.get("Sources") or []:
                with long_path(_target(self.install, row.get("RelativePath"))).open("rb") as reader:
                    shutil.copyfileobj(reader, writer, 1024 * 1024)
        target = _target(self.install, item.get("To"))
        long_path(target.parent).mkdir(parents=True, exist_ok=True)
        apply_patch(joined, self.payload(item.get("PatchID")), target, self.check)

    def finish(self, downloads: Path) -> None:
        """Make the installation a portable MO2 instance, as Wabbajack does."""
        portable = self.install / "portable.txt"
        if not portable.exists():
            portable.write_text("Created by Mod Manager Toolkit", encoding="utf-8")
        settings = self.install / "ModOrganizer.ini"
        if settings.is_file():
            text = settings.read_bytes().decode("utf-8-sig", errors="surrogateescape")
            line = "download_directory=" + str(downloads).replace("\\", "/")
            text, count = re.subn(r"(?mi)^download_directory[ \t]*=.*?(?=\r?$)", lambda _match: line, text)
            if not count:
                text, count = re.subn(
                    r"(?mi)^\[Settings\][ \t]*(?=\r?$)", lambda match: f"{match[0]}\n{line}", text, count=1)
            if not count:
                text = text.rstrip("\r\n") + f"\n[Settings]\n{line}\n"
            settings.write_bytes(text.encode("utf-8", errors="surrogateescape"))


def install_list(
    list_file: Path, install: Path, downloads: Path, logger: logging.Logger, *,
    game_folder: Path | None = None, preferred_profile_name: str | None = None,
    progress: Progress = lambda _done, _total, _label: None,
    check_cancelled: Callable[[], Any] = lambda: None,
) -> dict[str, Any]:
    """Install ``list_file`` into the empty folder ``install``."""
    if install.exists() and any(install.iterdir()):
        raise FileExistsError(f"Temporary Wabbajack installation folder is not empty: {install}")
    document = read_wabbajack_modlist_document(list_file)
    steps = unsupported_steps(list_file, document)
    if steps:
        raise UnsupportedListError(steps)
    directives = [item for item in document.get("Directives") or [] if isinstance(item, dict)]
    by_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in directives:
        by_kind[_kind(item)].append(item)
        if _kind(item) not in _NO_OUTPUT:
            _target(install, item.get("To"))  # an unsafe path stops before anything is written

    present = _files_by_size(downloads)
    game = str(document.get("GameType") or "")
    archives: dict[str, tuple[Path, str]] = {}
    absent = []
    needed = archive_downloads(document)
    for index, archive in enumerate(needed, 1):
        check_cancelled()
        progress(index, len(needed), str(archive.get("Name") or ""))
        path = _find_archive(archive, present, game_folder, game, check_cancelled)
        if path is None:
            absent.append(str(archive.get("Name") or archive.get("Hash")))
        else:
            archives[str(archive["Hash"])] = (path, str(archive.get("Name") or path.name))
    if absent:
        raise FileNotFoundError(
            f"{len(absent)} files of the list are missing or have another content: {', '.join(absent[:10])}")

    files = [item for kind in _FROM_ARCHIVE for item in by_kind[kind]]
    grouped: dict[str, list[tuple[list[str], dict[str, Any]]]] = defaultdict(list)
    for item in files:
        path = _hash_path(item)
        if not path or path[0] not in archives:
            raise ValueError(f"The list names no archive for {item.get('To')}")
        grouped[path[0]].append((path[1:], item))
    install.mkdir(parents=True, exist_ok=True)
    work = _Installation(list_file, install, logger, progress, check_cancelled)
    try:
        work.total = max(1, sum(max(1, int(item.get("Size") or 0)) for item in files))
        stop = threading.Event()

        def check_worker() -> None:
            if stop.is_set():
                raise InterruptedError("Another archive failed")
            check_cancelled()
        work.check = check_worker
        with ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="wabbajack-install") as pool:
            jobs = [pool.submit(work.from_archive, archives[digest][0], items, archives[digest][1])
                    for digest, items in grouped.items()]
            try:
                for job in as_completed(jobs):
                    job.result()
            except BaseException:
                stop.set()
                pool.shutdown(wait=True, cancel_futures=True)
                raise
        work.check = check_cancelled
        work.verify(files)
        folders = {"GAME": game_folder, "MO2": install, "DOWNLOAD": downloads}
        for kind in _INLINE:
            for item in by_kind[kind]:
                check_cancelled()
                work.inline(item, folders)
        for item in by_kind["createbsa"]:
            progress(work.total, work.total, _split(item.get("To"))[-1])
            work.build_bsa(item)
        for item in by_kind["mergedpatch"]:
            work.merge(item)
        work.verify(by_kind["mergedpatch"])
        for name in (_BSA_FOLDER, _UNPACK_FOLDER):
            shutil.rmtree(long_path(install / name), ignore_errors=True)
        work.finish(downloads)
    except BaseException:
        # The folder was empty before, so everything in it comes from this run.
        shutil.rmtree(long_path(install), ignore_errors=True)
        raise
    finally:
        work.source.close()
        shutil.rmtree(long_path(work.temporary), ignore_errors=True)
    logger.info(
        "Wabbajack list installed by MMT: files=%d patched=%d included=%d game_archives=%d merged=%d archives=%d",
        len(files), len(by_kind["patchedfromarchive"]), sum(len(by_kind[kind]) for kind in _INLINE),
        len(by_kind["createbsa"]), len(by_kind["mergedpatch"]), len(archives))
    return installation_result(install, downloads, preferred_profile_name)
