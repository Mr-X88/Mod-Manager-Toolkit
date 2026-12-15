"""Selectable download sources and safe SSEVSS delta-patch application.

Nexus files are opened in the user's normal browser. File-specific links are
constructed only from locally cached, validated file-ID mappings.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from .localization import translate_source_text as _tr_source
from .version import APP_VERSION

import ctypes
import datetime as dt
import ipaddress
import hashlib
import html
import json
from html.parser import HTMLParser
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable


NEXUS_GAME_DOMAIN = "skyrimspecialedition"
SSEVSS_MOD_ID = 195088
SSEVSS_URL = "https://www.nexusmods.com/skyrimspecialedition/mods/195088?tab=files"
BOBW_MOD_ID = 169962
BOBW_URL = "https://www.nexusmods.com/skyrimspecialedition/mods/169962?tab=files"
SDT_MOD_ID = 188916
SDT_URL = "https://www.nexusmods.com/skyrimspecialedition/mods/188916?tab=files"
SDM_MOD_ID = 190192
SDM_URL = "https://www.nexusmods.com/skyrimspecialedition/mods/190192?tab=files"
USER_AGENT = "Mod-Manager-Toolkit"
MAX_PATCH_DOWNLOAD_BYTES = 6 * 1024 * 1024 * 1024
MAX_PATCH_ARCHIVE_ENTRIES = 100_000
MAX_PATCH_UNPACKED_BYTES = 10 * 1024 * 1024 * 1024
SUPPORTED_PATCH_ARCHIVE_SUFFIXES = {".zip", ".7z", ".rar"}

PATCH_SOURCES: dict[str, dict[str, Any]] = {
    "steam_reliquary": {
        "name": "Steam via Reliquary",
        "url": "https://github.com/halgari/reliquary",
        "kind": "steam",
        "description": "Full Steam builds; download to a separate folder or switch the installed version directly.",
    },
    "nexus_ssevss": {
        "name": "Nexus Mods – Skyrim SE Version Swapper Suite",
        "url": SSEVSS_URL,
        "kind": "nexus_patch",
        "mod_id": SSEVSS_MOD_ID,
        "automatic_patch": True,
        "description": "Delta patches for Steam and GOG; the matching source version is required.",
    },
    "nexus_bobw": {
        "name": "Nexus Mods – Best of Both Worlds Patcher",
        "url": BOBW_URL,
        "kind": "nexus_external",
        "mod_id": BOBW_MOD_ID,
        "description": "Specialized patcher for selected Steam builds; requires an external install.",
    },
    "nexus_sdt": {
        "name": "Nexus Mods – Skyrim Downgrade Tool (SDT)",
        "url": SDT_URL,
        "kind": "nexus_external",
        "mod_id": SDT_MOD_ID,
        "description": "Steam-Downgrade auf 1.6.1170; externe Installation.",
    },
    "nexus_sdm": {
        "name": "Nexus Mods – Skyrim Downgrade Manager (SDM)",
        "url": SDM_URL,
        "kind": "nexus_external",
        "mod_id": SDM_MOD_ID,
        "description": "Archive and deployment tool for selected Steam builds; requires matching depot files.",
    },
    "custom_https": {
        "name": "Custom HTTPS source",
        "url": "",
        "kind": "custom",
        "description": "Direct HTTPS link; download only, no automatic patch execution.",
    },
}


def build_nexus_manual_file_url(mod_id: int, file_id: int | str, *, use_nxm_link: bool = False) -> str:
    """Build the official Nexus file-page URL with the browser Manual Download action.

    Nexus' own application uses ``?tab=files&file_id=...&nmm=0`` for a browser
    download page and ``nmm=1`` for an NXM/mod-manager link. Manual mode is
    deliberately the default so a free Nexus account can download in-browser.
    """
    allowed_mod_ids = {SSEVSS_MOD_ID, BOBW_MOD_ID, SDT_MOD_ID, SDM_MOD_ID}
    try:
        numeric_mod_id = int(mod_id)
        numeric_file_id = int(file_id)
    except (TypeError, ValueError) as exc:
        raise ValueError(_tr_source('Ungültige Nexus-Mod- oder File-ID.')) from exc
    if numeric_mod_id not in allowed_mod_ids:
        raise ValueError(_tr_source('Diese Nexus-Mod-ID ist keine freigegebene Patchquelle.'))
    if numeric_file_id <= 0:
        raise ValueError(_tr_source('Die Nexus-File-ID muss eine positive Zahl sein.'))
    nmm = 1 if use_nxm_link else 0
    return (
        f"https://www.nexusmods.com/{NEXUS_GAME_DOMAIN}/mods/{numeric_mod_id}"
        f"?tab=files&file_id={numeric_file_id}&nmm={nmm}"
    )


def find_ssevss_patch(files: list[dict[str, Any]], store: str,
                      source_version: str, target_version: str) -> dict[str, Any] | None:
    store_key = str(store or "").strip().casefold()
    if store_key not in {"steam", "gog"}:
        return None
    src = _version_triplet(source_version)
    dst = _version_triplet(target_version)
    if not src or not dst:
        return None
    expected = f"{store_key}-{src}-to-{dst}"
    for row in files:
        name = str(row.get("file_name") or row.get("name") or "")
        stem = Path(name).stem.casefold().replace("_", "-").replace(" ", "-")
        if stem == expected or stem.endswith("-" + expected):
            return row
    return None


def _version_triplet(value: str) -> str:
    numbers = re.findall(r"\d+", str(value or ""))
    if len(numbers) < 3:
        return ""
    return ".".join(str(int(item)) for item in numbers[:3])


def _parse_ssevss_patch_identity(value: str) -> dict[str, str] | None:
    """Parse an exact Steam/GOG from-to identity from an archive or DIFF name."""
    leaf = str(value or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    leaf = re.sub(r"(?i)\.(?:zip|7z|rar|diff)$", "", leaf).strip()
    normalized = leaf.replace("_", "-").replace(" ", "-")
    match = re.fullmatch(
        r"(?i)(?P<store>steam|gog)-(?P<source>\d+(?:\.\d+){1,2})-to-(?P<target>\d+(?:\.\d+){1,2})",
        normalized,
    )
    if not match:
        return None
    source = _version_triplet(match.group("source"))
    target = _version_triplet(match.group("target"))
    if not source or not target:
        return None
    return {
        "store": match.group("store").casefold(),
        "source_version": source,
        "target_version": target,
    }


def _is_nexus_host(host: str) -> bool:
    normalized = str(host or "").strip(". ").casefold()
    return normalized == "nexusmods.com" or normalized.endswith(".nexusmods.com")


def _is_public_redirect_host(host: str) -> bool:
    normalized = str(host or "").strip(". ").casefold()
    if (
        not normalized or _is_nexus_host(normalized)
        or normalized in {"localhost", "localhost.localdomain"}
        or normalized.endswith((".localhost", ".local", ".internal", ".test"))
    ):
        return False
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return True
    return address.is_global


def _write_download_manifest(path: Path, *, size_bytes: int, sha256: str,
                             source: str, metadata: dict[str, Any] | None = None) -> Path:
    manifest_path = path.with_name(path.name + ".mvtb.json")
    record = {
        "application": "Mod-Manager-Toolkit",
        "application_version": APP_VERSION,
        "downloaded_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "file_name": path.name,
        "size_bytes": int(size_bytes),
        "sha256": str(sha256),
        "source": str(source),
        "metadata": dict(metadata or {}),
    }
    temporary = manifest_path.with_name(manifest_path.name + ".part")
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, manifest_path)
    return manifest_path


def _download_stream(url: str, destination: Path, *, progress: Callable[[int, int | None], None] | None = None,
                     opener: Callable[..., Any] | None = None, limit: int = MAX_PATCH_DOWNLOAD_BYTES,
                     allow_external_https_redirect: bool = False) -> tuple[int, str]:
    """Download over HTTPS to a .part file and atomically publish on success."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(_tr_source('Downloads sind nur über HTTPS erlaubt.'))
    if _is_nexus_host(parsed.hostname):
        raise ValueError(_tr_source('Nexus-Dateien werden ausschließlich über die offizielle Website im normalen Browser geöffnet; automatisierte Downloads sind deaktiviert.'))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"})
    open_url = opener or urllib.request.urlopen
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    if destination.exists():
        raise FileExistsError(_tr_source('Die Zieldatei existiert bereits: {__mvtb_0}', __mvtb_0=destination))
    part.unlink(missing_ok=True)
    total = 0
    expected: int | None = None
    digest = hashlib.sha256()
    try:
        with open_url(request, timeout=60.0) as response:
            final_url = str(response.geturl() or url)
            final_host = (urllib.parse.urlparse(final_url).hostname or "").casefold()
            original_host = (parsed.hostname or "").casefold()
            if urllib.parse.urlparse(final_url).scheme != "https":
                raise ValueError(_tr_source('Der Download wurde auf eine unsichere HTTP-Verbindung umgeleitet.'))
            if _is_nexus_host(final_host):
                raise ValueError(_tr_source('Nexus-Dateien werden ausschließlich über die offizielle Website im normalen Browser geöffnet; automatisierte Downloads sind deaktiviert.'))
            if final_host != original_host:
                if not allow_external_https_redirect or not _is_public_redirect_host(final_host):
                    raise ValueError(_tr_source('Der Download wurde auf einen nicht freigegebenen Server umgeleitet.'))
            headers = getattr(response, "headers", {})
            try:
                expected = int(headers.get("Content-Length")) if headers.get("Content-Length") else None
            except (TypeError, ValueError):
                expected = None
            if expected is not None and (expected < 1 or expected > limit):
                raise ValueError(_tr_source('Die angekündigte Downloadgröße liegt außerhalb des Sicherheitslimits.'))
            with part.open("xb") as handle:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise ValueError(_tr_source('Der Download überschreitet das Sicherheitslimit.'))
                    handle.write(chunk)
                    digest.update(chunk)
                    if progress:
                        progress(total, expected)
        if expected is not None and total != expected:
            raise ValueError(_tr_source('Der Download ist unvollständig ({__mvtb_0} von {__mvtb_1} Bytes).', __mvtb_0=total, __mvtb_1=expected))
        if total < 1:
            raise ValueError(_tr_source('Der Server hat eine leere Datei geliefert.'))
        os.replace(part, destination)
        return total, digest.hexdigest()
    except Exception:
        part.unlink(missing_ok=True)
        raise


def test_https_source(url: str, *, opener: Callable[..., Any] | None = None) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname:
        return False, _tr_source('Nur vollständige HTTPS-URLs sind als eigene Quelle zugelassen.')
    host = parsed.hostname.casefold().rstrip(".")
    if _is_nexus_host(host):
        return False, _tr_source('Nexus-Seiten werden nicht automatisiert angefragt. Öffne die Seite im normalen Browser.')
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="HEAD")
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=12.0) as response:
            code = int(getattr(response, "status", 200))
            return code < 500, f"HTTPS erreichbar (HTTP {code})."
    except urllib.error.HTTPError as exc:
        if 400 <= exc.code < 500:
            return True, _tr_source('Server antwortet (HTTP {__mvtb_0}); Quelle erreichbar, Downloadberechtigung nicht bestätigt.', __mvtb_0=exc.code)
        return False, _tr_source('HTTP-Fehler {__mvtb_0}.', __mvtb_0=exc.code)
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        return False, _tr_source('Verbindung fehlgeschlagen: {__mvtb_0}: {__mvtb_1}', __mvtb_0=type(exc).__name__, __mvtb_1=exc)


def download_custom_https(url: str, destination: Path,
                          progress: Callable[[int, int | None], None] | None = None,
                          *, opener: Callable[..., Any] | None = None) -> Path:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(_tr_source('Die benutzerdefinierte Quelle muss eine HTTPS-URL sein.'))
    if _is_nexus_host(parsed.hostname):
        raise ValueError(_tr_source('Nexus-Dateien werden ausschließlich über die offizielle Website im normalen Browser geöffnet; automatisierte Downloads sind deaktiviert.'))
    filename = Path(urllib.parse.unquote(parsed.path)).name or "download.bin"
    filename = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)[:160].strip(" .") or "download.bin"
    target = destination / filename
    size_bytes, sha256 = _download_stream(
        url, target, progress=progress, opener=opener, allow_external_https_redirect=True,
    )
    parsed_safe = urllib.parse.urlparse(url)
    safe_url = urllib.parse.urlunparse((parsed_safe.scheme, parsed_safe.netloc, parsed_safe.path, "", "", ""))
    _write_download_manifest(
        target, size_bytes=size_bytes, sha256=sha256, source="Custom HTTPS",
        metadata={"url": safe_url},
    )
    return target



def _file_sha256(path: Path, on_chunk: Callable[[int], None] | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
            if on_chunk:
                on_chunk(len(chunk))
    return digest.hexdigest()


def _copy_file_with_progress(source: Path, destination: Path, *,
                             on_chunk: Callable[[int], None] | None = None) -> Path:
    """Copy one regular file in bounded chunks and preserve its file metadata."""
    source = Path(source)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if on_chunk is None:
        shutil.copy2(source, destination)
        return destination
    with source.open("rb") as reader, destination.open("wb") as writer:
        while True:
            chunk = reader.read(8 * 1024 * 1024)
            if not chunk:
                break
            writer.write(chunk)
            on_chunk(len(chunk))
    shutil.copystat(source, destination, follow_symlinks=True)
    return destination


def _report_progress(progress_detail: Callable[[str, int, int], None] | None,
                     phase: str, done: int, total: int) -> None:
    if progress_detail:
        progress_detail(str(phase), max(0, int(done)), max(0, int(total)))


def _copy_tree_with_progress(source: Path, destination: Path, *, total_bytes: int,
                              progress_detail: Callable[[str, int, int], None] | None = None,
                              phase: str = _tr_source('Arbeitskopie')) -> None:
    """Clone a tree while reporting copied bytes; symlinks remain symlinks."""
    copied = 0
    last_emit = 0.0
    _report_progress(progress_detail, phase, 0, total_bytes)

    def copy_function(src: str, dst: str) -> str:
        nonlocal copied, last_emit
        source_file = Path(src)
        def advance(amount: int) -> None:
            nonlocal copied, last_emit
            copied += amount
            now = time.monotonic()
            if copied >= total_bytes or now - last_emit >= 0.25:
                _report_progress(progress_detail, phase, min(copied, total_bytes), total_bytes)
                last_emit = now
        _copy_file_with_progress(source_file, Path(dst), on_chunk=advance if progress_detail else None)
        if not progress_detail:
            copied += source_file.stat().st_size
        return dst

    shutil.copytree(source, destination, copy_function=copy_function, symlinks=True)
    _report_progress(progress_detail, phase, total_bytes, total_bytes)


def _install_changed_files(source: Path, destination: Path, *, backup_enabled: bool,
                           backup_root: Path, progress: Callable[[str], None] | None = None,
                           progress_detail: Callable[[str, int, int], None] | None = None) -> Path | None:
    """Install only changed/new/deleted files with progress and rollback copies.

    Existing changed/deleted files are all backed up before the first destination
    mutation. New/replacement files are then copied beside their destination and
    atomically renamed into place.
    """
    source = source.resolve(); destination = destination.resolve()
    if not source.is_dir() or not destination.is_dir():
        raise ValueError(_tr_source('Quell- und Zielordner müssen existieren.'))
    src_files: dict[str, Path] = {}
    dst_files: dict[str, Path] = {}
    for root, dirs, files in os.walk(source):
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        for name in files:
            item = Path(root) / name
            if item.is_file() and not item.is_symlink(): src_files[item.relative_to(source).as_posix()] = item
    for root, dirs, files in os.walk(destination):
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        for name in files:
            item = Path(root) / name
            if item.is_file() and not item.is_symlink(): dst_files[item.relative_to(destination).as_posix()] = item

    # Hash comparisons can themselves take time on large game archives, so
    # account for both source and destination reads in the visible progress.
    compare_total = sum(
        src.stat().st_size * 2 for rel, src in src_files.items()
        if rel in dst_files and src.stat().st_size == dst_files[rel].stat().st_size
    )
    compare_done = 0
    last_compare_emit = 0.0
    changed: list[str] = []
    # Emit the comparison phase even when every file differs in size and no
    # expensive same-size hash comparison is needed. The GUI can then display
    # the correct logical phase number (2/5) without fabricating a byte count.
    _report_progress(progress_detail, _tr_source("Vergleiche gepatchte Dateien"), 0, compare_total)
    for rel, src in src_files.items():
        dst = dst_files.get(rel)
        if dst is None or src.stat().st_size != dst.stat().st_size:
            changed.append(rel)
            continue
        def hash_advanced(amount: int) -> None:
            nonlocal compare_done, last_compare_emit
            compare_done += amount
            now = time.monotonic()
            if compare_done >= compare_total or now - last_compare_emit >= 0.25:
                _report_progress(progress_detail, _tr_source('Vergleiche gepatchte Dateien'), compare_done, compare_total)
                last_compare_emit = now
        if _file_sha256(src, hash_advanced if progress_detail else None) != _file_sha256(
            dst, hash_advanced if progress_detail else None
        ):
            changed.append(rel)
    if compare_total:
        _report_progress(progress_detail, _tr_source('Vergleiche gepatchte Dateien'), compare_total, compare_total)

    deleted = sorted(set(dst_files) - set(src_files))
    if not changed and not deleted:
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if backup_enabled:
        backup_root.mkdir(parents=True, exist_ok=True)
        backup_dir = backup_root / f"patch_{stamp}_{os.getpid()}_{time.time_ns()}"
        backup_dir.mkdir(parents=True, exist_ok=False)
    else:
        backup_dir = Path(tempfile.mkdtemp(prefix="mvtb_patch_rollback_"))
    if backup_enabled:
        (backup_dir / "manifest.json").write_text(json.dumps({
            "source": str(source), "destination": str(destination),
            "changed_or_added": changed, "deleted": deleted,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    applied: list[str] = []
    removed: list[str] = []
    backup_relations = [rel for rel in changed if rel in dst_files] + deleted
    backup_total = sum(dst_files[rel].stat().st_size for rel in backup_relations)
    backup_done = 0
    transfer_total = sum(src_files[rel].stat().st_size for rel in changed)
    transfer_done = 0
    last_backup_emit = 0.0
    last_transfer_emit = 0.0
    try:
        # Back up every affected original before replacing or deleting anything.
        _report_progress(progress_detail, _tr_source("Back up original files"), 0, backup_total)
        for rel in backup_relations:
            original = dst_files[rel]
            saved = backup_dir / "files" / Path(rel)
            saved.parent.mkdir(parents=True, exist_ok=True)
            def backup_advanced(amount: int) -> None:
                nonlocal backup_done, last_backup_emit
                backup_done += amount
                now = time.monotonic()
                if backup_done >= backup_total or now - last_backup_emit >= 0.25:
                    _report_progress(progress_detail, _tr_source("Back up original files"), backup_done, backup_total)
                    last_backup_emit = now
            _copy_file_with_progress(original, saved, on_chunk=backup_advanced if progress_detail else None)
            if not progress_detail:
                backup_done += original.stat().st_size
        _report_progress(progress_detail, _tr_source("Back up original files"), backup_total, backup_total)

        # Transfer changed/new staged files with atomic per-file replacement.
        _report_progress(progress_detail, _tr_source('Übertrage geänderte Dateien'), 0, transfer_total)
        for rel in changed:
            src = src_files[rel]; dst = destination / Path(rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            temporary = dst.with_name(dst.name + f".mvtb-{os.getpid()}.tmp")
            def transfer_advanced(amount: int) -> None:
                nonlocal transfer_done, last_transfer_emit
                transfer_done += amount
                now = time.monotonic()
                if transfer_done >= transfer_total or now - last_transfer_emit >= 0.25:
                    _report_progress(progress_detail, _tr_source('Übertrage geänderte Dateien'), transfer_done, transfer_total)
                    last_transfer_emit = now
            try:
                _copy_file_with_progress(src, temporary, on_chunk=transfer_advanced if progress_detail else None)
                if not progress_detail:
                    transfer_done += src.stat().st_size
                os.replace(temporary, dst)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
            applied.append(rel)
        _report_progress(progress_detail, _tr_source('Übertrage geänderte Dateien'), transfer_total, transfer_total)

        for rel in deleted:
            dst = dst_files[rel]
            dst.unlink()
            removed.append(rel)
    except Exception:
        # Restore every touched file from its original destination snapshot.
        for rel in reversed(applied):
            dst = destination / Path(rel)
            saved = backup_dir / "files" / Path(rel)
            if saved.is_file(): shutil.copy2(saved, dst)
            elif rel not in dst_files: dst.unlink(missing_ok=True)
        for rel in removed:
            saved = backup_dir / "files" / Path(rel)
            if saved.is_file():
                dst = destination / Path(rel); dst.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(saved, dst)
        raise
    if not backup_enabled:
        shutil.rmtree(backup_dir, ignore_errors=True)
    if progress:
        progress(_tr_source('{__mvtb_0} Datei(en) ersetzt/neu, {__mvtb_1} Datei(en) entfernt; nur betroffene Originaldateien wurden gesichert.', __mvtb_0=len(changed), __mvtb_1=len(deleted)) if backup_enabled else _tr_source('{__mvtb_0} Datei(en) ersetzt/neu, {__mvtb_1} Datei(en) entfernt; kein dauerhaftes Backup erstellt.', __mvtb_0=len(changed), __mvtb_1=len(deleted)))
    return backup_dir if backup_enabled else None


def patch_storage_root() -> Path:
    return Path(__file__).resolve().parents[2]

def _usable_windows_version_string(value: Any) -> str | None:
    """Return a normalized four-part version, ignoring generic resource placeholders."""
    match = re.search(r"(?<!\d)(\d+\.\d+\.\d+(?:\.\d+)?)(?!\d)", str(value or "").strip())
    if not match:
        return None
    parts = [str(int(item)) for item in match.group(1).split(".")]
    triplet = ".".join(parts[:3])
    # Some PE files (and a few repacked Skyrim executables) retain the generic
    # linker resource value 1.0.0.0. It is not a meaningful Skyrim runtime ID.
    if triplet in {"0.0.0", "1.0.0"}:
        return None
    if len(parts) == 3:
        parts.append("0")
    return ".".join(parts[:4])


def _select_windows_file_version(product_versions: list[str], file_versions: list[str],
                                 fixed_version: str | None) -> str | None:
    """Prefer the Explorer ProductVersion, then FileVersion, then PE fixed version."""
    for candidate in (*product_versions, *file_versions, fixed_version or ""):
        usable = _usable_windows_version_string(candidate)
        if usable:
            return usable
    return None


def read_windows_file_version(path: Path) -> str | None:
    """Read a useful Windows executable version, preferring its ProductVersion string.

    Skyrim's meaningful runtime number is exposed in the version resource string
    table. The fixed VS_FIXEDFILEINFO block can contain a generic 1.0.0.0 value,
    so it is only a fallback and never treated as proof of the Skyrim runtime.
    """
    if os.name != "nt" or not path.is_file():
        return None
    try:
        version = ctypes.WinDLL("version", use_last_error=True)
        version.GetFileVersionInfoSizeW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint)]
        version.GetFileVersionInfoSizeW.restype = ctypes.c_uint
        version.GetFileVersionInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
        version.GetFileVersionInfoW.restype = ctypes.c_int
        version.VerQueryValueW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
        version.VerQueryValueW.restype = ctypes.c_int

        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size or size > 16 * 1024 * 1024:
            return None
        buffer = ctypes.create_string_buffer(size)
        buffer_ptr = ctypes.cast(buffer, ctypes.c_void_p)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer_ptr):
            return None

        def query_raw(sub_block: str) -> tuple[int, int]:
            pointer = ctypes.c_void_p()
            length = ctypes.c_uint()
            ok = version.VerQueryValueW(buffer_ptr, sub_block, ctypes.byref(pointer), ctypes.byref(length))
            if not ok or not pointer.value or not length.value:
                return 0, 0
            return int(pointer.value), int(length.value)

        def query_string(sub_block: str) -> str | None:
            pointer, length = query_raw(sub_block)
            if not pointer or not length:
                return None
            return ctypes.wstring_at(pointer).strip().rstrip("\x00") or None

        product_versions: list[str] = []
        file_versions: list[str] = []
        translations_ptr, translations_size = query_raw(r"\VarFileInfo\Translation")
        if translations_ptr and translations_size >= 4:
            translations = ctypes.cast(translations_ptr, ctypes.POINTER(ctypes.c_ushort))
            pair_count = min(translations_size // 4, 256)
            seen: set[tuple[int, int]] = set()
            for index in range(pair_count):
                language, codepage = int(translations[index * 2]), int(translations[index * 2 + 1])
                pair = (language, codepage)
                if pair in seen:
                    continue
                seen.add(pair)
                prefix = f"\\StringFileInfo\\{language:04x}{codepage:04x}\\"
                product_value = query_string(prefix + "ProductVersion")
                file_value = query_string(prefix + "FileVersion")
                if product_value:
                    product_versions.append(product_value)
                if file_value:
                    file_versions.append(file_value)

        fixed_version: str | None = None
        fixed_ptr, fixed_length = query_raw("\\")
        if fixed_ptr and fixed_length >= 52:
            words = ctypes.cast(fixed_ptr, ctypes.POINTER(ctypes.c_uint32))
            ms, ls = int(words[2]), int(words[3])
            parts = (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
            fixed_version = ".".join(str(item) for item in parts)
        return _select_windows_file_version(product_versions, file_versions, fixed_version)
    except Exception:
        return None


def _safe_patch_member_path(raw_name: str, destination: Path) -> tuple[Path, bool]:
    """Validate one archive path and return its contained target and directory flag."""
    name = str(raw_name or "").replace("\\", "/")
    if not name or "\x00" in name or name.startswith("/"):
        raise ValueError(_tr_source('Das Patcharchiv enthält einen unsicheren Dateipfad.'))
    pure = PurePosixPath(name)
    if pure.is_absolute() or any(part in {"..", "."} for part in pure.parts) or ":" in name:
        raise ValueError(_tr_source('Das Patcharchiv enthält einen unsicheren Dateipfad.'))
    if not pure.parts:
        raise ValueError(_tr_source('Das Patcharchiv enthält einen leeren Dateipfad.'))
    base = destination.resolve()
    target = (destination / Path(*pure.parts)).resolve()
    if target != base and base not in target.parents:
        raise ValueError(_tr_source('Das Patcharchiv versucht, außerhalb des Zielordners zu schreiben.'))
    return target, name.endswith("/")


def _seven_zip_executable() -> str:
    """Resolve the same 7-Zip installation used by MVTB's archive inspection."""
    from .vortex_files import _find_seven_zip_executable

    executable = _find_seven_zip_executable()
    if not executable:
        raise RuntimeError(
            _tr_source('Zum Entpacken von RAR- und 7z-Patcharchiven wird 7-Zip benötigt. Installiere 7-Zip oder füge 7z.exe zum PATH hinzu. ZIP-Dateien funktionieren weiterhin ohne 7-Zip.')
        )
    return executable


def _seven_zip_run(args: list[str], *, timeout: int = 1800) -> subprocess.CompletedProcess:
    """Run 7-Zip without opening a console window on Windows."""
    from .vortex_files import _archive_subprocess_kwargs

    return subprocess.run(
        args, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, check=False, **_archive_subprocess_kwargs(),
    )


def _parse_seven_zip_patch_listing(output: str, archive_path: Path) -> list[dict[str, Any]]:
    """Parse 7-Zip technical listing and discard the archive summary record."""
    records: list[dict[str, Any]] = []
    expected_paths = {str(archive_path), str(archive_path.resolve()), archive_path.name}
    for block in re.split(r"\r?\n\s*\r?\n", str(output or "")):
        row: dict[str, str] = {}
        for line in block.splitlines():
            if " = " in line:
                key, value = line.split(" = ", 1)
                row[key.strip()] = value.strip()
        raw_path = row.get("Path")
        if not raw_path or raw_path in expected_paths:
            continue
        # Archive-level metadata has no Folder/Size property; actual directory
        # entries have Folder=+, while empty files still have Size=0.
        if "Folder" not in row and "Size" not in row:
            continue
        if any("link" in key.casefold() for key in row):
            raise ValueError(_tr_source('Das Patcharchiv enthält einen symbolischen oder harten Link.'))
        attributes = row.get("Attributes", "")
        if re.search(r"(?:^|[\s_])L(?:$|[\s_])", attributes, flags=re.IGNORECASE):
            raise ValueError(_tr_source('Das Patcharchiv enthält einen möglichen Link-/Reparse-Point-Eintrag.'))
        if row.get("Encrypted", "-").strip() not in {"", "-", "0"}:
            raise ValueError(_tr_source('Verschlüsselte Patcharchive werden nicht unterstützt.'))
        is_directory = row.get("Folder", "-").strip() == "+"
        target_name = raw_path.replace("\\", "/")
        if is_directory and not target_name.endswith("/"):
            target_name += "/"
        size_text = row.get("Size", "0")
        try:
            size = max(0, int(size_text or 0))
        except (TypeError, ValueError):
            raise ValueError(_tr_source('Die Größenangabe im Patcharchiv ist ungültig.'))
        records.append({"name": target_name, "is_dir": is_directory, "size": size})
    return records


def _inspect_patch_archive(archive_path: Path) -> dict[str, Any]:
    """Inspect ZIP/7z/RAR member paths, links, count and expanded size before extraction."""
    path = Path(archive_path).resolve()
    suffix = path.suffix.casefold()
    if suffix not in SUPPORTED_PATCH_ARCHIVE_SUFFIXES:
        raise ValueError(_tr_source('Unterstützt werden ausschließlich ZIP-, 7z- und RAR-Patcharchive.'))
    entries: list[dict[str, Any]] = []
    if suffix == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                for item in archive.infolist():
                    mode = (item.external_attr >> 16) & 0xFFFF
                    if (mode & 0o170000) == 0o120000:
                        raise ValueError(_tr_source('Das Patch-ZIP enthält einen symbolischen Link.'))
                    if item.flag_bits & 0x1:
                        raise ValueError(_tr_source('Verschlüsselte Patcharchive werden nicht unterstützt.'))
                    entries.append({
                        "name": item.filename,
                        "is_dir": item.is_dir(),
                        "size": int(item.file_size),
                        "zip_info": item,
                    })
        except zipfile.BadZipFile as exc:
            raise ValueError(_tr_source('Das ausgewählte Patcharchiv ist beschädigt oder kein gültiges ZIP.')) from exc
    else:
        executable = _seven_zip_executable()
        listing = _seven_zip_run([executable, "l", "-slt", str(path)], timeout=120)
        if listing.returncode != 0:
            detail = (listing.stderr or listing.stdout or "").strip()[-800:]
            raise ValueError(_tr_source('7-Zip konnte das {__mvtb_0}-Patcharchiv nicht lesen. {__mvtb_1}', __mvtb_0=suffix[1:].upper(), __mvtb_1=detail))
        entries = _parse_seven_zip_patch_listing(listing.stdout, path)
    if not entries or len(entries) > MAX_PATCH_ARCHIVE_ENTRIES:
        raise ValueError(_tr_source('Das Patcharchiv enthält keine oder zu viele Einträge.'))
    total_size = 0
    seen: set[str] = set()
    for item in entries:
        target, path_is_dir = _safe_patch_member_path(str(item.get("name") or ""), path.parent / ".mvtb-validation-root")
        del target
        is_directory = bool(item.get("is_dir") or path_is_dir)
        canonical = str(item.get("name") or "").replace("\\", "/").rstrip("/").casefold()
        if canonical in seen:
            raise ValueError(_tr_source('Das Patcharchiv enthält doppelte Dateipfade.'))
        seen.add(canonical)
        size = int(item.get("size") or 0)
        if size < 0:
            raise ValueError(_tr_source('Das Patcharchiv enthält eine ungültige Dateigröße.'))
        if not is_directory:
            total_size += size
        if total_size > MAX_PATCH_UNPACKED_BYTES:
            raise ValueError(_tr_source('Das entpackte Patcharchiv überschreitet 10 GiB.'))
    return {"suffix": suffix, "entries": entries, "unpacked_bytes": total_size}


def _test_patch_archive_integrity(archive_path: Path, inspection: dict[str, Any]) -> None:
    """Run the format-specific integrity check before expanding a patch archive."""
    if inspection.get("suffix") == ".zip":
        with zipfile.ZipFile(archive_path) as archive:
            bad_member = archive.testzip()
        if bad_member:
            raise ValueError(_tr_source('Das Patch-ZIP ist beschädigt (CRC-Fehler bei {__mvtb_0}).', __mvtb_0=bad_member))
        return
    executable = _seven_zip_executable()
    result = _seven_zip_run([executable, "t", "-y", str(archive_path)], timeout=3600)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise ValueError(_tr_source('Die Integritätsprüfung des RAR-/7z-Patcharchivs ist fehlgeschlagen. {__mvtb_0}', __mvtb_0=detail))


def _safe_extract_patch(archive_path: Path, destination: Path,
                        inspection: dict[str, Any] | None = None) -> tuple[Path, Path]:
    """Safely extract one validated patch archive and locate its diff/tool payload."""
    path = Path(archive_path).resolve()
    details = inspection or _inspect_patch_archive(path)
    base = Path(destination).resolve()
    base.mkdir(parents=True, exist_ok=True)
    if any(base.iterdir()):
        raise ValueError(_tr_source('Der temporäre Patch-Entpackordner ist nicht leer.'))
    _test_patch_archive_integrity(path, details)
    if details["suffix"] == ".zip":
        total_written = 0
        with zipfile.ZipFile(path) as archive:
            for record in details["entries"]:
                info = record["zip_info"]
                target, _ = _safe_patch_member_path(info.filename, base)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info, "r") as source, target.open("xb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        total_written += len(chunk)
                        if total_written > MAX_PATCH_UNPACKED_BYTES or written > int(info.file_size):
                            raise ValueError(_tr_source('Das entpackte Patcharchiv überschreitet die zulässige Größe.'))
                        output.write(chunk)
                if written != int(info.file_size):
                    raise ValueError(_tr_source('Die entpackte Dateigröße stimmt nicht mit dem ZIP-Verzeichnis überein.'))
    else:
        executable = _seven_zip_executable()
        result = _seven_zip_run(
            [executable, "x", str(path), f"-o{base}", "-y", "-bd", "-bb0"], timeout=3600
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[-1000:]
            raise ValueError(_tr_source('Das RAR-/7z-Patcharchiv konnte nicht entpackt werden. {__mvtb_0}', __mvtb_0=detail))
        actual_total = 0
        for current, dirs, files in os.walk(base, followlinks=False):
            current_path = Path(current)
            for dirname in list(dirs):
                candidate = current_path / dirname
                if candidate.is_symlink():
                    raise ValueError(_tr_source('Das entpackte Patcharchiv enthält einen symbolischen Link.'))
                resolved = candidate.resolve()
                if resolved != base and base not in resolved.parents:
                    raise ValueError(_tr_source('Das Patcharchiv hat außerhalb des Arbeitsordners entpackt.'))
            for filename in files:
                candidate = current_path / filename
                if candidate.is_symlink():
                    raise ValueError(_tr_source('Das entpackte Patcharchiv enthält einen symbolischen Link.'))
                resolved = candidate.resolve()
                if resolved != base and base not in resolved.parents:
                    raise ValueError(_tr_source('Das Patcharchiv hat außerhalb des Arbeitsordners entpackt.'))
                actual_total += candidate.stat().st_size
                if actual_total > MAX_PATCH_UNPACKED_BYTES:
                    raise ValueError(_tr_source('Das entpackte Patcharchiv überschreitet 10 GiB.'))
        if actual_total != int(details.get("unpacked_bytes") or 0):
            raise ValueError(_tr_source('Die entpackte Gesamtgröße stimmt nicht mit dem Archivverzeichnis überein.'))
    diff_files = list(base.rglob("*.diff"))
    patchers = list(base.rglob("hpatchz.exe"))
    if len(diff_files) != 1 or not patchers:
        raise ValueError(_tr_source('SSEVSS-Paket muss genau eine .diff-Datei und hpatchz.exe enthalten.'))
    return diff_files[0], patchers[0]


def _parse_sha256_manifest(manifest_path: Path) -> list[tuple[str, str]]:
    """Parse an SSEVSS sha256sum manifest into safe relative paths and digests."""
    manifest_path = Path(manifest_path)
    try:
        raw_text = manifest_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValueError(_tr_source('SSEVSS-Prüfliste kann nicht gelesen werden: {__mvtb_0}: {__mvtb_1}', __mvtb_0=manifest_path.name, __mvtb_1=exc)) from exc

    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line_number, raw_line in enumerate(raw_text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if not match:
            raise ValueError(
                _tr_source('Ungültiger Eintrag in der SSEVSS-Prüfliste {__mvtb_0}, Zeile {__mvtb_1}.', __mvtb_0=manifest_path.name, __mvtb_1=line_number)
            )
        digest, raw_name = match.group(1).lower(), match.group(2).strip()
        normalized = raw_name.replace("\\", "/")
        pure = PurePosixPath(normalized)
        if (not normalized or "\x00" in normalized or normalized.startswith("/")
                or pure.is_absolute() or ":" in normalized
                or any(part in {"", ".", ".."} for part in normalized.split("/"))):
            raise ValueError(
                _tr_source('Unsicherer Dateipfad in der SSEVSS-Prüfliste {__mvtb_0}, Zeile {__mvtb_1}: {__mvtb_2!r}.', __mvtb_0=manifest_path.name, __mvtb_1=line_number, __mvtb_2=raw_name)
            )
        canonical = pure.as_posix().casefold()
        if canonical in seen:
            raise ValueError(_tr_source('Doppelter Dateipfad in der SSEVSS-Prüfliste: {__mvtb_0}.', __mvtb_0=raw_name))
        seen.add(canonical)
        entries.append((pure.as_posix(), digest))
    if not entries:
        raise ValueError(_tr_source('Die SSEVSS-Prüfliste {__mvtb_0} enthält keine Dateieinträge.', __mvtb_0=manifest_path.name))
    if not any(PurePosixPath(name).name.casefold() == "skyrimse.exe" for name, _digest in entries):
        raise ValueError(
            _tr_source('Die SSEVSS-Prüfliste {__mvtb_0} gehört offenbar nicht zu einer vollständigen Skyrim-Installation (SkyrimSE.exe fehlt in der Liste).', __mvtb_0=manifest_path.name)
        )
    return entries


def _find_ssevss_source_manifest(patch_tools_root: Path, store: str, source_version: str) -> Path:
    """Find the exact storefront/source-version checksum list shipped with SSEVSS."""
    expected_display = f"{str(store).strip().upper()}-{_version_triplet(source_version)}.sha256"
    expected_name = expected_display.casefold()
    matches = [
        path for path in Path(patch_tools_root).rglob("*.sha256")
        if path.is_file() and path.name.casefold() == expected_name
    ]
    if not matches:
        raise RuntimeError(
            _tr_source('Das SSEVSS-Paket enthält keine Quell-Prüfliste {__mvtb_0}. Ohne diese vom SSEVSS-Autor bereitgestellte Prüfliste kann MVTB die erwarteten Quelldateien nicht vor dem Backup einzeln benennen. Bitte verwende das vollständige Original-Patcharchiv von Nexus Mods.', __mvtb_0=expected_display)
        )
    if len(matches) > 1:
        raise RuntimeError(_tr_source('Das SSEVSS-Paket enthält die Quell-Prüfliste {__mvtb_0} mehrfach.', __mvtb_0=expected_display))
    return matches[0]


def _inspect_ssevss_source(game_root: Path, manifest_path: Path, *,
                            progress: Callable[[str], None] | None = None,
                            progress_detail: Callable[[str, int, int], None] | None = None
                            ) -> dict[str, Any]:
    """Inspect the listed source files and return all missing/hash-mismatch details."""
    root = Path(game_root).resolve()
    if not root.is_dir():
        raise ValueError(_tr_source('Der Skyrim-Quellordner existiert nicht mehr.'))
    entries = _parse_sha256_manifest(Path(manifest_path))
    resolved_entries: list[tuple[str, Path, str, int]] = []
    missing: list[str] = []
    invalid: list[str] = []
    total_bytes = 0

    for relative_name, expected_digest in entries:
        candidate = root.joinpath(*PurePosixPath(relative_name).parts)
        try:
            resolved = candidate.resolve(strict=False)
            if resolved != root and root not in resolved.parents:
                invalid.append(relative_name)
                continue
            current = root
            is_link = False
            for part in PurePosixPath(relative_name).parts:
                current = current / part
                if current.is_symlink():
                    is_link = True
                    break
            if is_link or not candidate.is_file():
                missing.append(relative_name)
                continue
            size = int(candidate.stat().st_size)
        except OSError:
            missing.append(relative_name)
            continue
        resolved_entries.append((relative_name, candidate, expected_digest, size))
        total_bytes += size

    if invalid:
        sample = ", ".join(invalid[:12])
        raise RuntimeError(
            _tr_source('SSEVSS-Vorprüfung abgebrochen: Die Prüfliste enthält Dateipfade außerhalb des Skyrim-Ordners: {__mvtb_0}. Die Originalinstallation blieb unverändert.', __mvtb_0=sample)
        )

    phase = _tr_source('Prüfe SSEVSS-Quelldateien')
    if progress:
        progress(_tr_source('Prüfe {__mvtb_0} erwartete Quelldateien anhand von {__mvtb_1} …', __mvtb_0=len(entries), __mvtb_1=Path(manifest_path).name))
    _report_progress(progress_detail, phase, 0, total_bytes)
    completed_bytes = 0
    last_emit = 0
    mismatches: list[tuple[str, str, str]] = []

    for relative_name, candidate, expected_digest, file_size in resolved_entries:
        def advance(amount: int) -> None:
            nonlocal completed_bytes, last_emit
            completed_bytes += amount
            now = time.monotonic()
            if completed_bytes >= total_bytes or completed_bytes - last_emit >= 16 * 1024 * 1024:
                _report_progress(progress_detail, phase, min(completed_bytes, total_bytes), total_bytes)
                last_emit = completed_bytes

        actual_digest = _file_sha256(candidate, on_chunk=advance if progress_detail else None)
        if actual_digest != expected_digest:
            mismatches.append((relative_name, expected_digest, actual_digest))
        if not progress_detail:
            completed_bytes += file_size

    _report_progress(progress_detail, phase, total_bytes, total_bytes)
    return {
        "files": len(resolved_entries),
        "bytes": total_bytes,
        "entries": entries,
        "missing": missing,
        "mismatches": mismatches,
        "valid": len(entries) - len(missing) - len(mismatches),
    }


def _preflight_ssevss_source(game_root: Path, manifest_path: Path, *,
                              progress: Callable[[str], None] | None = None,
                              progress_detail: Callable[[str, int, int], None] | None = None
                              ) -> dict[str, int]:
    """Require every SSEVSS source file to exist and match its published SHA-256."""
    report = _inspect_ssevss_source(
        game_root, manifest_path, progress=progress, progress_detail=progress_detail,
    )
    missing = list(report["missing"])
    mismatches = list(report["mismatches"])
    if missing:
        sample = "\n".join(f"  • {name}" for name in missing[:20])
        remainder = f"\n  … und {len(missing) - 20} weitere" if len(missing) > 20 else ""
        raise RuntimeError(
            _tr_source('SSEVSS-Vorprüfung fehlgeschlagen: {__mvtb_0} erwartete Quelldatei(en) fehlen oder sind keine regulären Dateien im ausgewählten Skyrim-Ordner:\n{__mvtb_1}{__mvtb_2}\n\nEs wurde noch keine 20-GiB-Arbeitskopie erstellt und die Originalinstallation blieb unverändert. Wähle eine passende Referenzinstallation oder stelle die Quelldateien wieder her.', __mvtb_0=len(missing), __mvtb_1=sample, __mvtb_2=remainder)
        )
    if mismatches:
        sample = "\n".join(
            _tr_source('  • {__mvtb_0} (erwartet {__mvtb_1}…, gefunden {__mvtb_2}…)', __mvtb_0=name, __mvtb_1=expected[:12], __mvtb_2=actual[:12])
            for name, expected, actual in mismatches[:20]
        )
        remainder = f"\n  … und {len(mismatches) - 20} weitere" if len(mismatches) > 20 else ""
        raise RuntimeError(
            _tr_source('SSEVSS-Vorprüfung fehlgeschlagen: {__mvtb_0} Quelldatei(en) haben nicht die erwartete SHA-256-Prüfsumme der Ausgangsversion:\n{__mvtb_1}{__mvtb_2}\n\nEs wurde noch keine 20-GiB-Arbeitskopie erstellt und die Originalinstallation blieb unverändert. Wähle eine passende Referenzinstallation oder stelle die Quelldateien wieder her.', __mvtb_0=len(mismatches), __mvtb_1=sample, __mvtb_2=remainder)
        )
    return {"files": int(report["files"]), "bytes": int(report["bytes"])}


def _candidate_ssevss_reference_roots(game_root: Path, reference_roots: Iterable[Path] | None = None,
                                       backup_root: Path | None = None) -> list[Path]:
    """Build a small, deterministic set of likely reference roots without scanning whole drives."""
    game_root = Path(game_root).resolve()
    candidates: list[Path] = []

    def add(candidate: Path | str | None) -> None:
        if not candidate:
            return
        try:
            path = Path(candidate).expanduser().resolve()
            if path == game_root or not path.is_dir():
                return
            if path not in candidates:
                candidates.append(path)
        except (OSError, RuntimeError, TypeError, ValueError):
            return

    for candidate in reference_roots or ():
        add(candidate)

    # A second Skyrim installation is commonly kept beside the selected one.
    # Only inspect immediate sibling directories; never recursively crawl a drive.
    for parent in (game_root.parent, game_root.parent.parent):
        try:
            children = sorted(parent.iterdir(), key=lambda item: item.name.casefold())
        except OSError:
            continue
        for child in children[:100]:
            if not child.is_dir() or child.resolve() == game_root:
                continue
            if (child / "SkyrimSE.exe").is_file() or (child / "Data").is_dir():
                add(child)

    # Earlier Bridge backups store affected files below <backup>/files/<relative path>.
    if backup_root:
        base = Path(backup_root)
        def backup_mtime(item: Path) -> float:
            try:
                return float(item.stat().st_mtime)
            except OSError:
                return 0.0
        try:
            backup_dirs = sorted(
                (item for item in base.iterdir() if item.is_dir()),
                key=backup_mtime,
                reverse=True,
            )[:100]
        except OSError:
            backup_dirs = []
        for backup in backup_dirs:
            files_root = backup / "files"
            if files_root.is_dir():
                add(files_root)
            # Some legacy full-folder backups stored the game root directly.
            # Ignore external-only backups (for example ContentCatalog.txt),
            # so many small metadata backups cannot crowd out real game backups.
            if (backup / "SkyrimSE.exe").is_file() or (backup / "Data").is_dir():
                add(backup)
    return candidates


def _find_verified_ssevss_repairs(game_root: Path, manifest_entries: list[tuple[str, str]],
                                   problem_paths: set[str], *,
                                   reference_roots: Iterable[Path] | None = None,
                                   backup_root: Path | None = None,
                                   progress: Callable[[str], None] | None = None,
                                   progress_detail: Callable[[str, int, int], None] | None = None
                                   ) -> tuple[dict[str, Path], list[str]]:
    """Find exact-hash replacements for missing/modified source files in trusted roots."""
    candidates = _candidate_ssevss_reference_roots(game_root, reference_roots, backup_root)
    if progress:
        progress(
            _tr_source('Suche {__mvtb_0} fehlende/abweichende SSEVSS-Quelldatei(en) in {__mvtb_1} Referenzordner(n) …', __mvtb_0=len(problem_paths), __mvtb_1=len(candidates))
        )
    expected_by_path = {name: digest for name, digest in manifest_entries}
    repairs: dict[str, Path] = {}
    unresolved: list[str] = []

    for relative_name in sorted(problem_paths, key=str.casefold):
        expected_digest = expected_by_path[relative_name]
        for candidate_root in candidates:
            candidate = candidate_root.joinpath(*PurePosixPath(relative_name).parts)
            try:
                resolved = candidate.resolve(strict=False)
                if resolved != candidate_root and candidate_root not in resolved.parents:
                    continue
                current = candidate_root
                linked = False
                for part in PurePosixPath(relative_name).parts:
                    current = current / part
                    if current.is_symlink():
                        linked = True
                        break
                if linked or not candidate.is_file():
                    continue
                file_size = int(candidate.stat().st_size)
                phase = _tr_source('Prüfe Referenzdatei {__mvtb_0}', __mvtb_0=relative_name)
                _report_progress(progress_detail, phase, 0, file_size)
                checked = 0
                def advance(amount: int) -> None:
                    nonlocal checked
                    checked += amount
                    _report_progress(progress_detail, phase, min(checked, file_size), file_size)
                actual_digest = _file_sha256(candidate, on_chunk=advance if progress_detail else None)
                if progress_detail and checked < file_size:
                    _report_progress(progress_detail, phase, file_size, file_size)
            except OSError:
                continue
            if actual_digest == expected_digest:
                repairs[relative_name] = candidate
                if progress:
                    progress(_tr_source('Passende Quelldatei gefunden: {__mvtb_0} ({__mvtb_1})', __mvtb_0=relative_name, __mvtb_1=candidate_root))
                break
        if relative_name not in repairs:
            unresolved.append(relative_name)
    return repairs, unresolved


def _folder_size(root: Path) -> int:
    total = 0
    for current, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if not (Path(current) / name).is_symlink()]
        for name in files:
            path = Path(current) / name
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


def _is_windows_host() -> bool:
    """Return whether the integrated Windows SSEVSS executable can be launched."""
    return os.name == "nt"


def _hpatchz_no_console_kwargs(*, platform_name: str | None = None) -> dict[str, Any]:
    """Hide hpatchz's console window while keeping stdout/stderr capturable."""
    if (platform_name or os.name) != "nt":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    startupinfo_factory = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_factory is not None:
        startupinfo = startupinfo_factory()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = startupinfo
    return kwargs


_HPATCHZ_PROGRESS_PHASE = "Apply delta patch (SSEVSS / hpatchz; current file)"
_HPATCHZ_PROGRESS_RE = re.compile(
    r"patch\s+progress\s*:\s*\[[^\]]*\]\s*([0-9]+(?:[.,][0-9]+)?)\s*%",
    re.IGNORECASE,
)
_ANSI_CONTROL_RE = re.compile(r"\x1B(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1B\\))")


def _parse_hpatchz_version(output: str) -> tuple[int, int, int] | None:
    """Extract the HDiffPatch hpatchz version from its -v output."""
    match = re.search(
        r"\bhpatchz(?:\.exe)?\b[^0-9]{0,24}v?(\d+)\.(\d+)(?:\.(\d+))?",
        str(output or ""), re.IGNORECASE,
    )
    if not match:
        match = re.search(r"\bv(\d+)\.(\d+)(?:\.(\d+))?\b", str(output or ""), re.IGNORECASE)
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())  # type: ignore[return-value]


def _get_hpatchz_version(hpatchz: Path, *, runner: Callable[..., Any] = subprocess.run
                         ) -> tuple[int, int, int] | None:
    """Ask the patcher for its version; unknown versions never get guessed."""
    try:
        kwargs: dict[str, Any] = {
            "cwd": str(hpatchz.parent), "capture_output": True, "text": True,
            "encoding": "utf-8", "errors": "replace", "timeout": 15, "check": False,
        }
        if runner is subprocess.run:
            kwargs.update(_hpatchz_no_console_kwargs())
        result = runner([str(hpatchz), "-v"], **kwargs)
    except (OSError, subprocess.SubprocessError, TypeError):
        return None
    if int(getattr(result, "returncode", 1)) != 0:
        return None
    output = str(getattr(result, "stdout", "") or "") + "\n" + str(getattr(result, "stderr", "") or "")
    return _parse_hpatchz_version(output)


class _HpatchzProgressParser:
    """Parse HDiffPatch's documented TTY progress line from streaming output."""

    def __init__(self, callback: Callable[[float], None]) -> None:
        self.callback = callback
        self.buffer = ""
        self.last_match_end = 0
        self.last_percent: float | None = None

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self.buffer += _ANSI_CONTROL_RE.sub("", str(chunk))
        for match in _HPATCHZ_PROGRESS_RE.finditer(self.buffer):
            if match.end() <= self.last_match_end:
                continue
            self.last_match_end = match.end()
            try:
                percent = float(match.group(1).replace(",", "."))
            except (TypeError, ValueError):
                continue
            percent = min(100.0, max(0.0, percent))
            self.last_percent = percent
            self.callback(percent)
        # Progress output is short, but a patch may also print diagnostics. Keep
        # a bounded rolling buffer so long runs cannot accumulate unbounded text.
        if len(self.buffer) > 65536:
            trim = len(self.buffer) - 8192
            self.buffer = self.buffer[trim:]
            self.last_match_end = max(0, self.last_match_end - trim)


def _run_hpatchz_with_progress(command: list[str], hpatchz: Path, *,
                               progress: Callable[[str], None] | None = None,
                               progress_detail: Callable[[str, int, int], None] | None = None,
                               runner: Callable[..., Any] = subprocess.run,
                               timeout: float = 6 * 60 * 60) -> Any:
    """Run hpatchz hidden and read its real percentage through Windows ConPTY.

    HDiffPatch 4.12.0+ prints per-file patch percentage only when stdout is a
    TTY. ConPTY provides that TTY without creating a visible console window.
    Older patchers or unsupported Windows versions keep the hidden-process
    fallback with an indeterminate activity indicator.
    """
    phase = _tr_source(_HPATCHZ_PROGRESS_PHASE)
    patch_kwargs: dict[str, Any] = {
        "cwd": str(hpatchz.parent), "capture_output": True, "text": True,
        "encoding": "utf-8", "errors": "replace", "timeout": timeout,
        "check": False,
    }
    if runner is not subprocess.run:
        _report_progress(progress_detail, phase, 0, 0)
        return runner(command, **patch_kwargs)

    version = _get_hpatchz_version(hpatchz, runner=runner)
    if version is not None and version >= (4, 12, 0):
        if progress:
            progress(_tr_source(
                "hpatchz {__mvtb_0} supports native patch progress; starting in a hidden Windows pseudoconsole.",
                __mvtb_0=".".join(str(part) for part in version),
            ))
        try:
            from .windows_conpty import ConPtyUnavailable, run_pseudoconsole
        except ImportError as exc:
            if progress:
                progress(_tr_source(
                    "Windows pseudoconsole support could not be loaded: {__mvtb_0}",
                    __mvtb_0=str(exc),
                ))
        else:
            parser = _HpatchzProgressParser(
                lambda percent: _report_progress(
                    progress_detail, phase, int(round(percent * 10)), 1000,
                )
            )
            _report_progress(progress_detail, phase, 0, 0)
            try:
                result = run_pseudoconsole(
                    command, cwd=str(hpatchz.parent), timeout=timeout, on_output=parser.feed,
                )
            except ConPtyUnavailable as exc:
                if progress:
                    progress(_tr_source(
                        "Real hpatchz progress output is unavailable on this Windows system; the patch will continue without a visible console window.",
                    ))
            else:
                if int(getattr(result, "returncode", 1)) == 0 and parser.last_percent is None:
                    # Completion is known, but never invent intermediate percentages.
                    _report_progress(progress_detail, phase, 1, 1)
                return result
    elif progress:
        detected = ".".join(str(part) for part in version) if version else _tr_source("unknown")
        progress(_tr_source(
            "hpatchz {__mvtb_0} does not support machine-readable patch progress (version 4.12.0 or newer is required). The patch will still run without a visible console window.",
            __mvtb_0=detected,
        ))

    _report_progress(progress_detail, phase, 0, 0)
    patch_kwargs.update(_hpatchz_no_console_kwargs())
    return runner(command, **patch_kwargs)


def _hpatchz_directory_reference_sizes(hpatchz: Path, diff: Path, *,
                                       runner: Callable[..., Any] = subprocess.run
                                       ) -> tuple[int | None, int | None]:
    """Read old/new directory reference sizes for output and rollback capacity planning."""
    try:
        runner_kwargs: dict[str, Any] = {
            "cwd": str(hpatchz.parent), "capture_output": True, "text": True,
            "encoding": "utf-8", "errors": "replace", "timeout": 180, "check": False,
        }
        if runner is subprocess.run:
            runner_kwargs.update(_hpatchz_no_console_kwargs())
        result = runner([str(hpatchz), "-info", str(diff)], **runner_kwargs)
    except (OSError, subprocess.SubprocessError):
        return None, None
    if int(getattr(result, "returncode", 1)) != 0:
        return None, None
    details = str(getattr(result, "stdout", "") or "") + "\n" + str(getattr(result, "stderr", "") or "")
    sizes: dict[str, int | None] = {"oldRefSize": None, "newRefSize": None}
    for key in sizes:
        match = re.search(rf"(?im)^\s*{key}\s*:\s*([0-9]+)\s*$", details)
        size = int(match.group(1)) if match else 0
        sizes[key] = size if size > 0 else None
    return sizes["oldRefSize"], sizes["newRefSize"]


def _hpatchz_directory_output_size(hpatchz: Path, diff: Path, *,
                                    runner: Callable[..., Any] = subprocess.run) -> int | None:
    """Compatibility helper returning the target byte size from hpatchz -info."""
    return _hpatchz_directory_reference_sizes(hpatchz, diff, runner=runner)[1]


def _same_filesystem(left: Path, right: Path) -> bool:
    """Return whether two existing paths use the same mounted filesystem/volume."""
    try:
        return os.stat(left).st_dev == os.stat(right).st_dev
    except OSError:
        left_drive = str(Path(left).drive).casefold()
        right_drive = str(Path(right).drive).casefold()
        return bool(left_drive) and left_drive == right_drive


def _cleanup_ssevss_downgrade_artifacts(stage: Path, target_version: str,
                                        progress: Callable[[str], None] | None = None) -> None:
    """Apply the in-game cleanup documented by SSEVSS for the 1.5.97 target."""
    target = tuple(int(part) for part in _version_triplet(target_version).split("."))
    if target != (1, 5, 97):
        return
    shader_cache = Path(stage) / "Data" / "ShaderCache"
    is_junction = getattr(shader_cache, "is_junction", lambda: False)
    if shader_cache.is_dir() and not shader_cache.is_symlink() and not is_junction():
        if progress:
            progress(_tr_source('Entferne den für Skyrim 1.5.97 nicht benötigten Data\\ShaderCache-Ordner aus der Arbeitskopie …'))
        shutil.rmtree(shader_cache)


def _prepare_ssevss_external_cleanup(target_version: str, store: str, *,
                                     backup_enabled: bool,
                                     temporary_root: Path | None = None,
                                     progress: Callable[[str], None] | None = None
                                     ) -> tuple[Path, Path, bool] | None:
    """Back up the SSEVSS-documented AppData catalog before Steam 1.5.97 cleanup.

    A persistent backup is kept when enabled. Otherwise the file is still copied
    into the patch work folder so it can be safely removed after the game patch;
    the temporary copy disappears with that work folder.
    """
    target = tuple(int(part) for part in _version_triplet(target_version).split("."))
    if target != (1, 5, 97) or str(store).casefold() != "steam":
        return None
    local_appdata = os.environ.get("LOCALAPPDATA")
    if not local_appdata:
        return None
    catalog = Path(local_appdata) / "Skyrim Special Edition" / "ContentCatalog.txt"
    if not catalog.is_file() or catalog.is_symlink():
        return None
    if backup_enabled:
        backup_root = patch_storage_root() / "backups" / "patches"
        backup_root.mkdir(parents=True, exist_ok=True)
        backup_dir = backup_root / f"ssevss_appdata_{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}_{time.time_ns()}"
    else:
        if temporary_root is None:
            raise RuntimeError(_tr_source('Für die sichere temporäre Sicherung von ContentCatalog.txt fehlt der Patch-Arbeitsordner.'))
        backup_dir = Path(temporary_root) / "external_appdata_backup"
    saved = backup_dir / "external" / "LOCALAPPDATA" / "Skyrim Special Edition" / "ContentCatalog.txt"
    saved.parent.mkdir(parents=True, exist_ok=False)
    shutil.copy2(catalog, saved)
    if backup_enabled:
        (backup_dir / "manifest.json").write_text(json.dumps({
            "kind": "ssevss_external_cleanup_backup",
            "source": "%LOCALAPPDATA%/Skyrim Special Edition/ContentCatalog.txt",
            "saved_as": str(saved.relative_to(backup_dir)),
            "target_version": "1.5.97",
            "sha256": _file_sha256(saved),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if progress:
            progress(_tr_source('ContentCatalog.txt aus AppData wurde vor der SSEVSS-Bereinigung dauerhaft gesichert.'))
    elif progress:
        progress(_tr_source('ContentCatalog.txt aus AppData wurde temporär gesichert; nach erfolgreichem Patch wird die Datei gemäß SSEVSS entfernt (kein dauerhaftes Backup).'))
    return catalog, saved, bool(backup_enabled)


def _apply_ssevss_external_cleanup(cleanup: tuple[Path, Path, bool] | None,
                                   progress: Callable[[str], None] | None = None) -> None:
    """Remove an externally located SSEVSS downgrade artifact only after a verified backup exists."""
    if not cleanup:
        return
    original, saved, _persistent = cleanup
    try:
        if not original.is_file() or original.is_symlink():
            return
        if _file_sha256(original) != _file_sha256(saved):
            if progress:
                progress(_tr_source('ContentCatalog.txt wurde seit dem Backup geändert und deshalb nicht gelöscht.'))
            return
        original.unlink()
        if progress:
            progress(_tr_source('SSEVSS-Bereinigung abgeschlossen: ContentCatalog.txt aus AppData entfernt (Sicherung vorhanden).'))
    except OSError as exc:
        if progress:
            progress(_tr_source('ContentCatalog.txt konnte nicht entfernt werden; die Sicherung bleibt bis zum Ende des Patchlaufs erhalten: {__mvtb_0}', __mvtb_0=exc))


def apply_ssevss_patch(game_root: Path, patch_zip: Path, source_version: str, target_version: str,
                       *, store: str | None = None, backup_enabled: bool = True,
                       reference_roots: Iterable[Path] | None = None,
                       progress: Callable[[str], None] | None = None,
                       progress_detail: Callable[[str, int, int], None] | None = None,
                       runner: Callable[..., Any] = subprocess.run) -> Path | None:
    """Apply an SSEVSS directory diff to a verified clone using the author's in-place invocation.

    The selected installation is never passed to hpatchz. We create one protected
    working copy, repair only manifest-listed source files from exact-hash reference
    files, validate that copy, and run hpatchz with that same working directory as
    oldPath and outNewPath. Only after target validation are changed files installed.
    """
    root = Path(game_root).resolve()
    archive_path = Path(patch_zip).resolve()
    if not root.is_dir() or not (root / "SkyrimSE.exe").is_file():
        raise ValueError(_tr_source('Der Skyrim-Installationsordner ist ungültig.'))
    if not archive_path.is_file() or archive_path.suffix.casefold() not in SUPPORTED_PATCH_ARCHIVE_SUFFIXES:
        raise ValueError(_tr_source('Bitte wähle ein gültiges SSEVSS-Patcharchiv (ZIP, 7z oder RAR).'))
    archive_inspection = _inspect_patch_archive(archive_path)
    expected_src = _version_triplet(source_version)
    expected_dst = _version_triplet(target_version)
    if not expected_src or not expected_dst:
        raise ValueError(_tr_source('Ausgangs- oder Zielversion ist nicht eindeutig.'))
    archive_identity = _parse_ssevss_patch_identity(archive_path.name)
    diff_entries = [
        entry for entry in archive_inspection.get("entries", [])
        if not entry.get("is_dir")
        and PurePosixPath(str(entry.get("name") or "").replace("\\", "/")).suffix.casefold() == ".diff"
    ]
    diff_identity = (
        _parse_ssevss_patch_identity(str(diff_entries[0].get("name") or ""))
        if len(diff_entries) == 1 else None
    )

    # Nexus browser downloads can be renamed by the browser or by the user.
    # The patch's own DIFF member is the authoritative identity when it has a
    # standard SSEVSS name. Keep the outer archive name as a fallback for older
    # manually packed archives whose DIFF member has a generic filename.
    identity = diff_identity or archive_identity
    if not identity:
        diff_names = ", ".join(
            PurePosixPath(str(entry.get("name") or "").replace("\\", "/")).name
            for entry in diff_entries[:3]
        ) or _tr_source('keine eindeutige DIFF-Datei')
        raise ValueError(
            _tr_source('Das Archiv/DIFF enthält keinen eindeutig erkennbaren einzelnen Steam-/GOG-Versionswechsel. Sprachvarianten sowie BOBW-, SKSE-, Deployer- und Multi-Target-Dateien sind keine normalen Store-/Versionspatches und können hier nicht angewendet werden. Archiv={__mvtb_0!r}; interne DIFF={__mvtb_1!r}; erwartet={__mvtb_2} {__mvtb_3} → {__mvtb_4}.', __mvtb_0=archive_path.name, __mvtb_1=diff_names, __mvtb_2=str(store or 'Steam/GOG').upper(), __mvtb_3=expected_src, __mvtb_4=expected_dst)
        )
    if archive_identity and diff_identity and archive_identity != diff_identity:
        raise ValueError(
            _tr_source('Archivname und interne DIFF-Datei beschreiben unterschiedliche Patches: Archiv={__mvtb_0} {__mvtb_1} → {__mvtb_2}; DIFF={__mvtb_3} {__mvtb_4} → {__mvtb_5}.', __mvtb_0=archive_identity['store'].upper(), __mvtb_1=archive_identity['source_version'], __mvtb_2=archive_identity['target_version'], __mvtb_3=diff_identity['store'].upper(), __mvtb_4=diff_identity['source_version'], __mvtb_5=diff_identity['target_version'])
        )
    archive_store = str(identity.get("store") or "unknown").casefold()
    if (archive_store not in {"steam", "gog"}
            or identity.get("source_version") != expected_src
            or identity.get("target_version") != expected_dst):
        raise ValueError(
            _tr_source('Der Patch passt nicht zur erkannten Ausgangs- und Zielversion. Erkannt={__mvtb_0} {__mvtb_1} → {__mvtb_2}; erwartet={__mvtb_3} {__mvtb_4} → {__mvtb_5}; Archiv={__mvtb_6}.', __mvtb_0=archive_store.upper(), __mvtb_1=identity.get('source_version') or '?', __mvtb_2=identity.get('target_version') or '?', __mvtb_3=str(store or 'Steam/GOG').upper(), __mvtb_4=expected_src, __mvtb_5=expected_dst, __mvtb_6=archive_path.name)
        )
    requested_store = str(store or "").strip().casefold()
    if requested_store in {"steam", "gog"} and archive_store != requested_store:
        raise ValueError(_tr_source('Der Patch stammt vom Store {__mvtb_0}, erkannt wurde aber {__mvtb_1}.', __mvtb_0=archive_store.upper(), __mvtb_1=requested_store.upper()))
    actual_version = read_windows_file_version(root / "SkyrimSE.exe")
    actual_triplet = _version_triplet(actual_version or "")
    if actual_triplet in {"0.0.0", "1.0.0"}:
        actual_triplet = ""
    if actual_triplet and actual_triplet != expected_src:
        raise ValueError(_tr_source('Der Patch erwartet Skyrim {__mvtb_0}, erkannt wurde aber {__mvtb_1}.', __mvtb_0=expected_src, __mvtb_1=actual_version))
    if not actual_triplet and progress:
        progress(_tr_source('Die EXE-Versionsmetadaten sind nicht eindeutig; die SSEVSS-Prüfsummenvalidierung kontrolliert die Quellversion vor Änderungen.'))
    if not _is_windows_host():
        raise RuntimeError(_tr_source('Die integrierte SSEVSS-Patchanwendung ist derzeit nur unter Windows verfügbar.'))

    parent = root.parent
    stamp = time.strftime("%Y%m%d_%H%M%S")
    stage = parent / f".MVTB_SSEVSS_{stamp}_{os.getpid()}"
    backup = parent / f"{root.name}.MVTB-Backup-{stamp}"
    work = parent / f".MVTB_PatchTools_{stamp}_{os.getpid()}"
    if stage.exists() or backup.exists() or work.exists():
        raise RuntimeError(_tr_source('Ein temporärer Patch- oder Backupordner mit demselben Namen existiert bereits.'))
    original_size = _folder_size(root)
    patch_unpacked_size = int(archive_inspection["unpacked_bytes"])
    try:
        if progress:
            progress(_tr_source('Prüfe SSEVSS-Paket {__mvtb_0} …', __mvtb_0=archive_path.name))
        diff, hpatchz = _safe_extract_patch(archive_path, work, inspection=archive_inspection)
        source_manifest = _find_ssevss_source_manifest(work, archive_store, expected_src)
        source_report = _inspect_ssevss_source(
            root, source_manifest, progress=progress, progress_detail=progress_detail,
        )
        problems = set(source_report["missing"])
        problems.update(item[0] for item in source_report["mismatches"])
        repairs: dict[str, Path] = {}
        if problems:
            repairs, unresolved = _find_verified_ssevss_repairs(
                root, list(source_report["entries"]), problems,
                reference_roots=reference_roots,
                backup_root=patch_storage_root() / "backups" / "patches",
                progress=progress, progress_detail=progress_detail,
            )
            if unresolved:
                sample = "\n".join(f"  • {name}" for name in unresolved[:20])
                remainder = f"\n  … und {len(unresolved) - 20} weitere" if len(unresolved) > 20 else ""
                raise RuntimeError(
                    _tr_source('SSEVSS kann den Patch-Ausgangsstand nicht herstellen. Für folgende Dateien wurde weder im ausgewählten Skyrim-Ordner noch in automatisch gefundenen Referenzinstallationen oder Bridge-Backups eine Datei mit der exakt erwarteten SHA-256-Prüfsumme gefunden:\n{__mvtb_0}{__mvtb_1}\n\nWähle im Feld „Referenzinstallation für Patch-Reparatur“ einen vollständigen, unveränderten {__mvtb_2}-Installationsordner der Version {__mvtb_3}. Es wurde noch keine Arbeitskopie erstellt und die Originalinstallation blieb unverändert.', __mvtb_0=sample, __mvtb_1=remainder, __mvtb_2=archive_store.upper(), __mvtb_3=expected_src)
                )
        preflight = {
            "files": int(source_report["valid"]) + len(repairs),
            "bytes": int(source_report["bytes"]),
        }
        if progress:
            progress(
                _tr_source('SSEVSS-Quelldateien geprüft: {__mvtb_0} Einträge; {__mvtb_1} Datei(en) werden aus exakt passenden Referenzdateien repariert.', __mvtb_0=preflight['files'], __mvtb_1=len(repairs))
                if repairs else
                _tr_source('SSEVSS-Quellprüfung erfolgreich: {__mvtb_0} Dateien, {__mvtb_1:.2f} GiB geprüft.', __mvtb_0=preflight['files'], __mvtb_1=preflight['bytes'] / (1024**3))
            )

        # hpatchz's in-place directory mode writes its result to a temporary
        # sibling and then overwrites the working tree. Reserve target output
        # space in addition to the one full game clone and extracted tools.
        old_reference_size, new_output_size = _hpatchz_directory_reference_sizes(hpatchz, diff, runner=runner)
        temp_output_reserve = new_output_size if new_output_size is not None else original_size
        backup_reserve = old_reference_size if old_reference_size is not None else original_size
        if progress and new_output_size is None:
            progress(_tr_source('hpatchz-Zielgröße nicht lesbar; für den sicheren temporären Patch-Ausgabeordner wird vorsorglich die Größe der gesamten Installation reserviert.'))
        if progress and old_reference_size is None:
            progress(_tr_source('hpatchz-Quellgröße nicht lesbar; für die Datei-Rückfallsicherung wird vorsorglich die Größe der gesamten Installation reserviert.'))
        work_required = original_size + patch_unpacked_size + temp_output_reserve + 1024 * 1024 * 1024
        backup_anchor = patch_storage_root() if backup_enabled else Path(tempfile.gettempdir())
        backup_free = shutil.disk_usage(backup_anchor).free
        game_free = shutil.disk_usage(parent).free
        backup_required = backup_reserve + 512 * 1024 * 1024
        same_volume = _same_filesystem(parent, backup_anchor)
        if same_volume:
            required = work_required + backup_required
            if game_free < required:
                raise RuntimeError(
                    _tr_source('Zu wenig freier Speicher für den sicheren SSEVSS-Patch. Benötigt werden ungefähr {__mvtb_0:.1f} GiB auf demselben Laufwerk (Arbeitskopie + Patchwerkzeuge + temporäre Patchausgabe + Datei-Rückfallsicherung); frei sind {__mvtb_1:.1f} GiB.', __mvtb_0=required / (1024**3), __mvtb_1=game_free / (1024**3))
                )
        else:
            if game_free < work_required:
                raise RuntimeError(
                    _tr_source('Zu wenig freier Speicher am Skyrim-Laufwerk. Für Arbeitskopie, Patchwerkzeuge und temporäre Patchausgabe werden ungefähr {__mvtb_0:.1f} GiB benötigt; frei sind {__mvtb_1:.1f} GiB.', __mvtb_0=work_required / (1024**3), __mvtb_1=game_free / (1024**3))
                )
            if backup_free < backup_required:
                raise RuntimeError(
                    _tr_source('Zu wenig freier Speicher am Sicherungslaufwerk. Für die Datei-Rückfallsicherung werden ungefähr {__mvtb_0:.1f} GiB benötigt; frei sind {__mvtb_1:.1f} GiB.', __mvtb_0=backup_required / (1024**3), __mvtb_1=backup_free / (1024**3))
                )

        if progress:
            progress(_tr_source('Erstelle geschützte Arbeitskopie ({__mvtb_0:.1f} GiB) …', __mvtb_0=original_size / (1024**3)))
        _copy_tree_with_progress(root, stage, total_bytes=original_size,
                                 progress_detail=progress_detail, phase=_tr_source('Erstelle Arbeitskopie'))
        repair_total = sum(int(source_file.stat().st_size) for source_file in repairs.values())
        repair_done = 0
        _report_progress(progress_detail, _tr_source('Stelle geprüfte SSEVSS-Quelldateien wieder her'), 0, repair_total)
        for relative_name, source_file in repairs.items():
            destination = stage.joinpath(*PurePosixPath(relative_name).parts)
            if progress:
                progress(_tr_source('Stelle geprüfte Quelldatei in der Arbeitskopie wieder her: {__mvtb_0}', __mvtb_0=relative_name))
            def repair_advanced(amount: int) -> None:
                nonlocal repair_done
                repair_done += amount
                _report_progress(progress_detail, _tr_source('Stelle geprüfte SSEVSS-Quelldateien wieder her'), repair_done, repair_total)
            _copy_file_with_progress(source_file, destination, on_chunk=repair_advanced if progress_detail else None)
        if repairs:
            _report_progress(progress_detail, _tr_source('Stelle geprüfte SSEVSS-Quelldateien wieder her'), repair_total, repair_total)
        # Verify the clone, including each repaired file, before hpatchz is allowed to run.
        preflight = _preflight_ssevss_source(
            stage, source_manifest, progress=progress, progress_detail=progress_detail,
        )
        if progress:
            progress(
                _tr_source('Arbeitskopie bestätigt: {__mvtb_0} SSEVSS-Quelldateien, {__mvtb_1:.2f} GiB stimmen exakt.', __mvtb_0=preflight['files'], __mvtb_1=preflight['bytes'] / (1024**3))
            )
        if progress:
            progress(_tr_source('Wende Delta-Patch in der geschützten Arbeitskopie nach SSEVSS-Originalablauf an …'))
        # SSEVSS uses the same folder for oldPath and outNewPath. hpatchz -f
        # supports this for directory patches by patching to an internal temp
        # path and overwriting the working copy only after the patch succeeds.
        # The user's real game folder is never passed to hpatchz.
        command = [
            str(hpatchz), "-C-old-new", "-s-128m", "-p-dec-2", "-f",
            str(stage), str(diff), str(stage),
        ]
        result = _run_hpatchz_with_progress(
            command, hpatchz, progress=progress, progress_detail=progress_detail,
            runner=runner, timeout=6 * 60 * 60,
        )
        if int(getattr(result, "returncode", 1)) != 0:
            detail = str(getattr(result, "stdout", "") or "") + "\n" + str(getattr(result, "stderr", "") or "")
            explanation = ""
            if "open oldfile error" in detail.casefold() or "oldpathtype==kpathtype_file" in detail.casefold():
                explanation = (
                    _tr_source('\n\nSSEVSS konnte mindestens eine erwartete Quelldatei im ausgewählten Skyrim-Ordner nicht als Datei öffnen. Der Ordner kann eine fehlende, umbenannte, nicht lesbare oder durch eine andere Installation ersetzte Spieldatei enthalten. Die Versionsnummer allein reicht für diesen Delta-Patch nicht aus; benötigt wird der exakte, unveränderte {__mvtb_0}-Ausgangsstand. Prüfe insbesondere, ob der gewählte Ordner eine saubere Steam-Installation dieser Version ist.', __mvtb_0=expected_src)
                )
            raise RuntimeError(
                _tr_source('SSEVSS/hpatchz hat den Patch abgelehnt. Die ursprüngliche Installation blieb unverändert. {__mvtb_0}{__mvtb_1}', __mvtb_0=detail[-1200:], __mvtb_1=explanation)
            )
        _report_progress(progress_detail, _tr_source('Delta-Patch erfolgreich; prüfe Zielversion'), 1, 1)
        _cleanup_ssevss_downgrade_artifacts(stage, expected_dst, progress=progress)
        patched_version = read_windows_file_version(stage / "SkyrimSE.exe")
        if patched_version and _version_triplet(patched_version) != expected_dst:
            raise RuntimeError(_tr_source('Die gepatchte EXE meldet {__mvtb_0} statt {__mvtb_1}; Original bleibt unverändert.', __mvtb_0=patched_version, __mvtb_1=expected_dst))
        external_cleanup = _prepare_ssevss_external_cleanup(
            expected_dst, archive_store, backup_enabled=bool(backup_enabled),
            temporary_root=work, progress=progress,
        )
        if progress:
            progress(_tr_source('Prüfung erfolgreich. Übernehme ausschließlich geänderte Spieldateien …'))
        backup_dir = _install_changed_files(
            stage, root, backup_enabled=bool(backup_enabled),
            backup_root=patch_storage_root() / "backups" / "patches", progress=progress,
            progress_detail=progress_detail,
        )
        _apply_ssevss_external_cleanup(external_cleanup, progress=progress)
        if progress:
            backup_status = str(backup_dir) if backup_dir else (_tr_source('nicht erforderlich') if backup_enabled else "deaktiviert")
            if external_cleanup and external_cleanup[2]:
                backup_status += f"; AppData-Backup: {external_cleanup[1]}"
            progress(_tr_source("Patch completed. Game-file backup: {backup_status}", backup_status=backup_status))
        return backup_dir
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


def detect_storefront(game_root: Path) -> str:
    """Detect known Skyrim distribution metadata without relying on folder names alone."""
    root = Path(game_root).resolve()
    if (root / ".egstore").exists():
        return "epic"
    if "windowsapps" in str(root).casefold() or "xboxgames" in str(root).casefold():
        return "xbox"
    for candidate in (root, *list(root.parents)[:6]):
        if any(candidate.glob("goggame-*.info")):
            return "gog"
        if (candidate / "steamapps" / "appmanifest_489830.acf").is_file():
            return "steam"
        if candidate.name.casefold() == "steamapps" and (candidate / "appmanifest_489830.acf").is_file():
            return "steam"
    # Steam installs can be moved out of their library; appmanifest may remain
    # in a sibling steamapps folder. Do not infer the store solely from Steam DLLs.
    return "unknown"


def promote_downloaded_build(download_root: Path, game_root: Path, target_version: str,
                             *, backup_enabled: bool = True,
                             progress: Callable[[str], None] | None = None,
                             progress_detail: Callable[[str, int, int], None] | None = None) -> Path | None:
    """Replace the game folder with a previously downloaded full build.

    The current install is renamed to a timestamped backup first. If promotion
    fails, the original directory is restored. The download folder must be a
    separate directory and contain SkyrimSE.exe.
    """
    source = Path(download_root).resolve()
    destination = Path(game_root).resolve()
    if not source.is_dir() or not (source / "SkyrimSE.exe").is_file():
        raise ValueError(_tr_source('Der heruntergeladene Zielordner enthält keine SkyrimSE.exe.'))
    if source == destination or source in destination.parents or destination in source.parents:
        raise ValueError(_tr_source('Download- und Installationsordner müssen getrennt sein und dürfen sich nicht überlappen.'))
    expected = _version_triplet(target_version)
    actual = read_windows_file_version(source / "SkyrimSE.exe")
    if actual and expected and _version_triplet(actual) != expected:
        raise ValueError(_tr_source('Der Download enthält Skyrim {__mvtb_0}, ausgewählt wurde aber {__mvtb_1}.', __mvtb_0=actual, __mvtb_1=target_version))
    if os.name != "nt":
        raise RuntimeError(_tr_source('Das Übernehmen eines vollständigen Skyrim-Builds wird derzeit nur unter Windows unterstützt.'))

    if progress:
        progress(_tr_source('Prüfe Build und vergleiche nur die zu ersetzenden Dateien …'))
    backup = _install_changed_files(
        source, destination, backup_enabled=bool(backup_enabled),
        backup_root=patch_storage_root() / "backups" / "patches", progress=progress,
        progress_detail=progress_detail,
    )
    if progress:
        progress(_tr_source('Installation übernommen. Datei-Backup: {__mvtb_0}', __mvtb_0=backup if backup else 'deaktiviert'))
    return backup
