"""Find the archive files of mods in a download folder."""
from __future__ import annotations

import configparser
from concurrent.futures import ThreadPoolExecutor
import filecmp
import hashlib
import logging
import os
from pathlib import Path
from typing import Any, Iterable


def _md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_sidecar(archive: Path) -> dict[str, str]:
    meta = archive.with_name(archive.name + ".meta")
    if not meta.is_file():
        return {}
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(meta, encoding="utf-8-sig")
    except (OSError, configparser.Error, UnicodeError):
        return {}
    if parser.has_section("General"):
        return {key.casefold(): str(value).strip() for key, value in parser.items("General")}
    # MO2 .meta files are normally QSettings INI with unsectioned keys.
    raw: dict[str, str] = {}
    try:
        for line in meta.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if "=" in line and not line.lstrip().startswith(("[", ";", "#")):
                key, value = line.split("=", 1)
                raw[key.strip().casefold()] = value.strip()
    except OSError:
        pass
    return raw


def _choose_same_download(candidates: list[Path], root: Path, game_id: str, size: int, md5: str) -> list[Path]:
    """Reduce files with the same name to one when it does not matter or is known which one is meant.

    Managers that share a download folder keep an archive once per game, e.g. in
    "skyrimse" and "skyrimvr". The folder of the wanted game comes first. Files
    are only read when folder and size do not decide.
    """
    sizes = {path: path.stat().st_size for path in candidates}
    same_size = [path for path in candidates if size and sizes[path] == size] or candidates
    own_folders = {str(root).casefold()} | ({str(root / game_id).casefold()} if game_id else set())
    ordered = sorted(same_size, key=lambda path: (str(path.parent).casefold() not in own_folders, str(path).casefold()))
    own = [path for path in ordered if str(path.parent).casefold() in own_folders]
    if len(ordered) == 1 or len(own) == 1:
        return [(own or ordered)[0]]
    if md5:
        match = next((path for path in ordered if _md5(path) == md5), None)
        if match is not None:
            return [match]
    first = ordered[0]
    if all(sizes[path] == sizes[first] and filecmp.cmp(first, path, shallow=False) for path in ordered[1:]):
        return [first]
    return ordered


def find_mo2_download_archive(downloads_dir: str | Path, record: dict[str, Any],
                              logger: logging.Logger | None = None, game_id: str = "") -> Path | None:
    """Find one archive using source filename plus MO2 .meta IDs where available.

    Search is read-only. Different archives with one name are rejected instead of guessing.
    """
    root = Path(downloads_dir).expanduser()
    if not root.is_dir() or not isinstance(record, dict):
        return None
    archive_data = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    wanted_name = str(archive_data.get("fileName") or "").strip()
    wanted_md5 = str(archive_data.get("fileMD5") or "").strip().casefold()
    wanted_mod = str(identifiers.get("nexusModId") or "").strip()
    wanted_file = str(identifiers.get("nexusFileId") or "").strip()
    wanted_version = str(record.get("version") or "").strip()
    if not wanted_name and not (wanted_mod and wanted_file):
        return None

    candidates: list[Path] = []
    try:
        iterator = root.rglob("*")
        for path in iterator:
            try:
                if path.is_file() and not path.name.casefold().endswith(".meta"):
                    if wanted_name and path.name.casefold() == Path(wanted_name).name.casefold():
                        candidates.append(path)
            except OSError:
                continue
    except OSError:
        return None

    # The .meta identity is a stronger discriminator than a matching name.
    if wanted_mod or wanted_file:
        identity_matches: list[Path] = []
        unidentified: list[Path] = []
        for path in candidates:
            data = _read_sidecar(path)
            mod_id = str(data.get("modid") or data.get("nexusmodid") or "").strip()
            file_id = str(data.get("fileid") or data.get("nexusfileid") or "").strip()
            # MO2 writes 0 when it does not know the ID.
            pairs = [(wanted, found if found != "0" else "") for wanted, found in
                     ((wanted_mod, mod_id), (wanted_file, file_id)) if wanted]
            if any(found and found != wanted for wanted, found in pairs):
                continue  # the sidecar names another mod or file
            # A sidecar without IDs, e.g. one with only the Installed flag,
            # says nothing about the identity. The exact filename counts then.
            (identity_matches if all(found for _wanted, found in pairs) else unidentified).append(path)
        candidates = identity_matches or unidentified

    if len(candidates) > 1:
        size = str(archive_data.get("sizeBytes") or "")
        try:
            candidates = _choose_same_download(
                candidates, root, game_id, int(size) if size.isdecimal() else 0, wanted_md5)
        except OSError as exc:
            if logger:
                logger.info("Archives with the name %s could not be compared: %s", wanted_name, exc)

    # If filename was not available, allow matching by sidecar IDs, but only if unique.
    if not candidates and wanted_mod and wanted_file:
        for path in root.rglob("*"):
            try:
                if path.is_file() and not path.name.casefold().endswith(".meta"):
                    data = _read_sidecar(path)
                    if str(data.get("modid") or "").strip() == wanted_mod and str(data.get("fileid") or "").strip() == wanted_file:
                        candidates.append(path)
            except OSError:
                continue

    unique = sorted({path.resolve() for path in candidates}, key=lambda item: str(item).casefold())
    if len(unique) == 1:
        if logger:
            logger.info("MO2 archive installer found archive: %s (version=%s)", unique[0], wanted_version or "unknown")
        return unique[0]
    if logger and len(unique) > 1:
        logger.warning("MO2 archive installer rejected ambiguous download match for %s: %d candidates", wanted_name or wanted_mod, len(unique))
    return None


def find_archives_for_records(downloads_dir: str | Path, records: Iterable[dict[str, Any]],
                              logger: logging.Logger | None = None) -> dict[str, Path]:
    """Parallelize the read-only archive preflight; MO2 installations remain serial."""
    items = [(str(record.get("id") or ""), record) for record in records if isinstance(record, dict)]
    if not items:
        return {}
    workers = min(8, max(1, (os.cpu_count() or 2)))
    found: dict[str, Path] = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mvtb-archive-scan") as executor:
        futures = {
            executor.submit(find_mo2_download_archive, downloads_dir, record, logger): ref
            for ref, record in items if ref
        }
        for future, ref in [(future, ref) for future, ref in futures.items()]:
            try:
                path = future.result()
            except Exception as exc:  # no archive lookup failure should abort the entire transfer
                if logger:
                    logger.warning("Archive preflight failed for %s: %s", ref, exc)
                continue
            if path is not None:
                found[ref] = path
    return found
