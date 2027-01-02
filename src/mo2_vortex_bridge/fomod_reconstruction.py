"""Conservative FOMOD Plus reading and installed-file reconstruction.

The module deliberately treats ambiguous or incomplete evidence as unknown.  It
never invents installer choices, and it only reads MO2 folders/archives.
"""
from __future__ import annotations

from collections import OrderedDict
import configparser
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fnmatch
import itertools
from bisect import bisect_left
import hashlib
import json
import logging
import math
import os
from pathlib import Path, PurePosixPath
import subprocess
import stat
import tempfile
import threading
import time
import zipfile
import zlib
import xml.etree.ElementTree as ET

from .fomod_matching import group_occurrences
from .fomod_xml import parse_fomod_xml_bytes
from .worker_runtime import OperationCancelled, check_thread_cancelled
from .user_notifications import user_note
from typing import Any, Callable, Iterable, Iterator


_FOMOD_PLUS_PLUGIN_NAMES = ("fomod plus\\fomod", "fomod%20plus\\fomod")


# Names of the two reconstruction methods, in the order they are used.
FILE_ASSIGNMENT = "File Assignment"
INSTALLATION_SIMULATION = "Installation Simulation"


def _json_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    current: Any = value.strip()
    for _ in range(2):
        if not isinstance(current, str):
            break
        try:
            current = json.loads(current)
        except (json.JSONDecodeError, TypeError):
            break
    return current


def _normal_name(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def fomod_plus_meta_record(raw_value: Any, *, mod_name: str = "", logger: logging.Logger | None = None) -> dict[str, Any] | None:
    """Convert FOMOD Plus' real per-mod meta.ini JSON schema to MMT schema.

    FOMOD Plus writes ``steps[].groups[].plugins`` and ``deselected``.  Older
    MMT builds looked for ``selectedPlugins``/``selected`` and therefore missed
    this native format; this adapter handles the actual plugin schema.
    """
    raw = _json_value(raw_value)
    if not isinstance(raw, dict) or not isinstance(raw.get("steps"), list):
        return None
    selections: list[dict[str, Any]] = []
    selected_total = 0
    incomplete_groups = 0
    for step_index, step in enumerate(raw["steps"]):
        if not isinstance(step, dict):
            continue
        step_name = str(step.get("name") or f"Step {step_index + 1}").strip()
        groups = step.get("groups") if isinstance(step.get("groups"), list) else []
        for group_index, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            group_name = str(group.get("name") or f"Group {group_index + 1}").strip()
            selected_key = next((key for key in ("plugins", "selectedPlugins", "selected") if key in group), None)
            deselected_key = next((key for key in ("deselected", "deselectedPlugins") if key in group), None)
            plugin_names = group.get(selected_key) if selected_key else None
            deselected_names = group.get(deselected_key) if deselected_key else None
            selected: list[str] = []
            deselected: list[str] = []
            for source, target in ((plugin_names, selected), (deselected_names, deselected)):
                if isinstance(source, str):
                    source = [source]
                if isinstance(source, list):
                    for entry in source:
                        if isinstance(entry, dict):
                            entry = entry.get("name") or entry.get("pluginName") or entry.get("value")
                        name = str(entry or "").strip()
                        if name and name not in target:
                            target.append(name)
            if (selected_key is None or deselected_key is None
                    or not isinstance(plugin_names, (list, str))
                    or not isinstance(deselected_names, (list, str))):
                incomplete_groups += 1
            selected_total += len(selected)
            selections.append({
                "stepName": step_name,
                "groupName": group_name,
                "groupType": group.get("type"),
                "selectedPlugins": selected,
                "deselectedPlugins": deselected,
                "visibility": None,
                "groupIdentityAmbiguous": False,
            })
    if not selections:
        return None
    # Equal headings are legal. FOMOD Plus saves every page in order.
    for item, occurrence in zip(selections, group_occurrences(selections)):
        if occurrence > 1:
            item["occurrence"] = occurrence
    # FOMOD Plus emits every step/group and its selected plugin list. Empty
    # plugin arrays are meaningful and therefore still constitute saved data.
    state = "known" if not incomplete_groups and not any(item.get("groupIdentityAmbiguous") for item in selections) else "partial"
    if incomplete_groups:
        for item in selections:
            item["selectionFieldsComplete"] = False
    result = {
        "installerType": "fomod",
        "selections": selections,
        "selectionState": state,
        "selectionSource": "fomod_plus_meta_ini",
        "rawReference": "meta.ini [Plugins] FOMOD Plus\\fomod",
        "rawMO2Selection": raw,
    }
    if logger:
        logger.info("FOMOD Plus per-mod choices found: mod=%s groups=%d selected=%d state=%s",
                    mod_name, len(selections), selected_total, state)
    return result


def load_fomod_plus_database(base_path: str | Path | None, logger: logging.Logger | None = None) -> list[dict[str, Any]]:
    """Read FOMOD Plus' MO2-wide fomod.db once; the file is JSON, not SQLite."""
    if not base_path:
        return []
    path = Path(base_path).expanduser() / "fomod.db"
    if not path.is_file():
        return []
    try:
        if path.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("fomod.db exceeds the 64 MiB safety limit")
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        if logger:
            logger.warning("Could not read FOMOD Plus database %s: %s", path.name, exc)
        return []
    if not isinstance(payload, list):
        if logger:
            logger.warning("FOMOD Plus database has an unexpected root type: %s", path.name)
        return []
    return [entry for entry in payload if isinstance(entry, dict)]


def fomod_plus_database_record(database: list[dict[str, Any]], mod_id: Any, mod_name: str,
                               logger: logging.Logger | None = None) -> dict[str, Any] | None:
    """Return a conservative selection record from FOMOD Plus' global DB."""
    wanted_id = str(mod_id or "").strip()
    wanted_name = _normal_name(mod_name)
    if not database:
        return None
    exact_id = [entry for entry in database if wanted_id and str(entry.get("modId") or "").strip() == wanted_id]
    candidates = exact_id or [entry for entry in database if wanted_name and _normal_name(entry.get("displayName")) == wanted_name]
    if len(candidates) != 1:
        if logger and len(candidates) > 1:
            logger.warning("FOMOD Plus database match is ambiguous: mod=%s matches=%d", mod_name, len(candidates))
        return None
    entry = candidates[0]
    options = entry.get("options")
    if not isinstance(options, list) or not options:
        return None
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    saw_user_state = False
    for option in options:
        if not isinstance(option, dict):
            continue
        step = str(option.get("step") or "").strip()
        group = str(option.get("group") or "").strip()
        name = str(option.get("name") or "").strip()
        if not step or not group or not name:
            continue
        key = (step, group)
        target = groups.setdefault(key, {
            "stepName": step, "groupName": group, "groupType": None,
            "selectedPlugins": [], "deselectedPlugins": [], "visibility": None,
        })
        state = str(option.get("selectionState") or "Unknown").casefold()
        if state == "selected":
            target["selectedPlugins"].append(name)
            saw_user_state = True
        elif state == "deselected":
            target["deselectedPlugins"].append(name)
            saw_user_state = True
    if not groups or not saw_user_state:
        return None
    selections = list(groups.values())
    return {
        "installerType": "fomod",
        "selections": selections,
        # fomod.db is global and keyed by Nexus modId, not by the exact
        # installed fileId/version. Treat it as a hint until the current
        # archive's installed outputs verify it; the per-mod meta.ini payload
        # above remains the only FOMOD Plus source that can short-circuit scans.
        "selectionState": "partial",
        "selectionSource": "fomod_plus_database_hint",
        "rawReference": "MO2 base/fomod.db (version-unbound; requires archive verification)",
        "fomodPlusModId": wanted_id or entry.get("modId"),
    }


def _safe_relative(value: Any) -> str | None:
    text = str(value or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if not text:
        return None
    # Called for every archive member and target; pathlib is too slow for that.
    parts = [part for part in text.split("/") if part and part != "."]
    if ":" in text or ".." in parts:
        return None
    return "/".join(parts)


def _drop_archive_directory_records(values: dict[str, int], ambiguous_members: set[str]) -> dict[str, int]:
    """Remove directory pseudo-members even when 7-Zip omits its folder flag.

    Some 7-Zip listing formats (and a few older archive writers) expose a
    directory as a zero-byte entry without a trailing slash or ``Folder = +``.
    A member that is also a parent path of another member cannot be a regular
    file in a valid extracted filesystem. Remove that pseudo-entry instead of
    feeding it to the installed-file matcher as a zero-byte file.
    """
    folded_names = {name.casefold(): name for name in values}
    directory_keys: set[str] = set()
    for name in values:
        parts = name.replace("\\", "/").split("/")
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index]).casefold()
            if prefix in folded_names:
                directory_keys.add(prefix)
    if not directory_keys:
        return values
    for key in directory_keys:
        original = folded_names.get(key)
        if original is not None:
            values.pop(original, None)
            # A directory record is not an ambiguous file candidate. Keep
            # duplicate/case-collision evidence for every remaining member.
            ambiguous_members.discard(key)
    return values


def _archive_directory_prefixes(values: dict[str, int], explicit: set[str]) -> set[str]:
    """Return normalized archive directories, including parents implied by files.

    Directory entries must not be treated as zero-byte files, but they are not
    disposable metadata either: MO2's FOMOD installer resolves ``<folder>``
    descriptors against directory nodes, including empty directory markers.
    Keep those paths in a separate index so a marker such as ``== Installer ==``
    can be recognized without inventing file output for it.
    """
    result = {value.casefold() for value in explicit if value}
    for name in values:
        parts = name.replace("\\", "/").split("/")
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index]).casefold()
            if prefix:
                result.add(prefix)
    return result


# ModuleConfig.xml is needed by the archive check, the conversion and the
# reconstruction. In a solid 7z it can take many seconds to unpack, so keep it
# for as long as the archive file is unchanged.
_module_config_bytes: OrderedDict[tuple[str, int, int, str], bytes] = OrderedDict()
_module_config_lock = threading.Lock()
_MODULE_CONFIG_CACHE_LIMIT = 32 * 1024 * 1024


def _remember_module_config(key: tuple[str, int, int, str], data: bytes) -> None:
    with _module_config_lock:
        _module_config_bytes[key] = data
        _module_config_bytes.move_to_end(key)
        while sum(map(len, _module_config_bytes.values())) > _MODULE_CONFIG_CACHE_LIMIT:
            _module_config_bytes.popitem(last=False)


class _ArchiveReader:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.module_config_identity: dict[str, Any] | None = None
        self._files: dict[str, int] | None = None
        self._directories: set[str] = set()
        # Archive member names are resolved on Windows filesystems. Keep
        # case-insensitive collisions (including repeated ZIP entries) rather
        # than silently treating the last directory entry as authoritative.
        self._ambiguous_members: set[str] = set()
        self._seen_member_keys: set[str] = set()
        self._reader_name: str | None = None
        self._reader_path: str | None = None
        self._ignored_directory_records = 0
        self._module_config_cache: dict[str, bytes] = {}
        self._member_sha256_cache: dict[str, str] = {}
        # CRC32 from the archive directory. Bytes are compared only where it is missing.
        self._member_crc32_cache: dict[str, int] = {}
        self._file_index_cache: Any = None
        # Open handle while many members are compared, see compare_pending_checks.
        self._shared_zip: zipfile.ZipFile | None = None
        self._is_zip_archive = zipfile.is_zipfile(path)
        if not self._is_zip_archive:
            # Reuse MMT's Windows-aware archive discovery (PATH, Program Files
            # and 7-Zip registry entries) instead of assuming 7z.exe is on PATH.
            from .vortex_files import _external_archive_readers
            readers = _external_archive_readers(path.suffix.casefold())
            if readers:
                self._reader_name, self._reader_path = readers[0]

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Let one thread read; another one waits for its result but can be cancelled."""
        while not self._lock.acquire(timeout=0.1):
            check_thread_cancelled()
        try:
            yield
        finally:
            self._lock.release()

    def forget_listing(self) -> None:
        """Free the member list of an archive that has no installer."""
        self._files = self._file_index_cache = None
        self._directories, self._ambiguous_members, self._seen_member_keys = set(), set(), set()
        self._member_crc32_cache = {}
        self._ignored_directory_records = 0

    def file_index(self):
        """Return one shared name/size/CRC inventory for this archive."""
        if self._file_index_cache is None:
            self._file_index_cache = _ArchiveFileIndex(self.list_files(), self._member_crc32_cache)
        return self._file_index_cache

    def _reader_command(self, member: str) -> list[str]:
        if not self._reader_path or not self._reader_name:
            raise RuntimeError(f"No supported archive reader is available for {self.path.suffix}")
        if self._reader_name == "7zip":
            return [self._reader_path, "e", "-so", "-y", str(self.path), member]
        if self._reader_name == "bsdtar":
            return [self._reader_path, "-xOf", str(self.path), member]
        if self._reader_name == "unrar":
            return [self._reader_path, "p", "-inul", "-p-", str(self.path), member]
        raise RuntimeError(f"Unsupported archive reader: {self._reader_name}")

    def extract_members_batch(self, members: Iterable[str], destination: str | Path, *,
                              timeout: int = 1800) -> dict[str, Path]:
        """Extract a selected set of external-archive members in one reader run.

        The previous comparison path spawned a new 7-Zip process for every
        archive member whose size and CRC32 matched an installed file. On a
        solid 7z archive this repeatedly paid process startup, archive opening
        and solid-block decompression costs. A single list-file extraction
        keeps those costs to one archive pass. The extracted bytes are placed
        only in a private temporary directory; they are never written into the
        installed mod folder.

        The caller must still compare the extracted bytes directly with the
        installed files. Archive CRC32 is only a negative prefilter.
        """
        if self._is_zip_archive:
            raise ValueError("ZIP members should use the native ZipFile streaming path")
        if self._reader_name != "7zip" or not self._reader_path:
            raise NotImplementedError("Batched member extraction is currently supported for 7-Zip archives")

        unique: dict[str, str] = {}
        for raw_member in members:
            member = _safe_relative(raw_member)
            if not member:
                continue
            if "\n" in member or "\r" in member:
                raise ValueError("Archive member names containing line breaks cannot be batch-listed safely")
            unique.setdefault(member.casefold(), member)
        if not unique:
            return {}

        output_root = Path(destination).expanduser().resolve()
        output_root.mkdir(parents=True, exist_ok=True)
        list_file = output_root.parent / f"{output_root.name}_members.txt"
        list_file.write_text("\n".join(unique.values()) + "\n", encoding="utf-8", newline="\n")
        command = [
            self._reader_path, "x", "-y", "-bd", "-bb0", "-spd", "-aoa",
            "-scsUTF-8", f"-o{output_root}", str(self.path), f"@{list_file}",
        ]
        from .vortex_files import _archive_subprocess_kwargs
        started = time.perf_counter()
        try:
            completed = subprocess.run(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                check=False, timeout=timeout, **_archive_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            self._last_batch_extract_stats = {
                "returnCode": None, "requested": len(unique), "extracted": 0,
                "elapsedSeconds": time.perf_counter() - started,
                "error": f"7-Zip batch extraction timed out after {timeout} seconds",
            }
            raise RuntimeError(self._last_batch_extract_stats["error"]) from exc
        except OSError as exc:
            self._last_batch_extract_stats = {
                "returnCode": None, "requested": len(unique), "extracted": 0,
                "elapsedSeconds": time.perf_counter() - started, "error": str(exc),
            }
            raise

        # Build a case-insensitive lookup once. It also tolerates archive
        # readers that normalize path separators or path casing on Windows.
        extracted_by_key: dict[str, Path] = {}
        root_resolved = output_root.resolve()
        for current_root, _directories, filenames in os.walk(output_root):
            for filename in filenames:
                candidate = Path(current_root) / filename
                try:
                    if candidate.is_symlink() or not candidate.is_file():
                        continue
                    resolved = candidate.resolve(strict=True)
                    resolved.relative_to(root_resolved)
                    relative = resolved.relative_to(root_resolved).as_posix().casefold()
                except (OSError, ValueError):
                    continue
                extracted_by_key.setdefault(relative, resolved)

        result: dict[str, Path] = {}
        missing_or_wrong_size: list[str] = []
        for folded, member in unique.items():
            candidate = extracted_by_key.get(folded)
            if candidate is None:
                missing_or_wrong_size.append(member)
                continue
            expected_size = int(self._files.get(member, -1)) if self._files is not None else -1
            try:
                if expected_size >= 0 and candidate.stat().st_size != expected_size:
                    missing_or_wrong_size.append(member)
                    continue
            except OSError:
                missing_or_wrong_size.append(member)
                continue
            result[folded] = candidate

        stderr = completed.stderr or b""
        if isinstance(stderr, str):
            stderr_text = stderr
        else:
            stderr_text = stderr.decode("utf-8", "replace")
        self._last_batch_extract_stats = {
            "returnCode": int(completed.returncode),
            "requested": len(unique), "extracted": len(result),
            "missingOrWrongSize": missing_or_wrong_size[:30],
            "elapsedSeconds": time.perf_counter() - started,
            "stderrTail": stderr_text[-1000:],
        }
        # A non-zero exit can be a warning for one member in an otherwise
        # usable batch. Only individually present, size-correct outputs are
        # returned; the caller falls back to a single-member read for missing
        # candidates and never treats them as a successful comparison.
        return result

    def _add_member(self, values: dict[str, int], name: str, size: int) -> None:
        """Record one archive file and remember Windows path collisions."""
        key = name.casefold()
        if key in self._seen_member_keys:
            self._ambiguous_members.add(key)
        self._seen_member_keys.add(key)
        values[name] = size

    def list_files(self) -> dict[str, int]:
        if self._files is None:
            with self.exclusive():
                try:
                    return self._list_files()
                except BaseException:
                    self.forget_listing()  # nothing half read for the next attempt
                    raise
        return self._files

    def _switch_to_seven_zip(self, members: list[zipfile.ZipInfo]) -> bool:
        """Read a ZIP with 7-Zip if Python cannot unpack its compression, such as Deflate64."""
        known = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
        if all(member.compress_type in known for member in members):
            return False
        from .vortex_files import _find_seven_zip_executable
        program = _find_seven_zip_executable()
        if not program:
            return False
        self._is_zip_archive, self._reader_name, self._reader_path = False, "7zip", str(program)
        return True

    def _list_files(self) -> dict[str, int]:
        if self._files is not None:
            return self._files
        if self._is_zip_archive:
            with zipfile.ZipFile(self.path, "r") as archive:
                values: dict[str, int] = {}
                if self._switch_to_seven_zip(archive.infolist()):
                    return self._list_files()
                for info in archive.infolist():
                    external_mode = (int(info.external_attr) >> 16) & 0xFFFF
                    dos_directory = bool(int(info.external_attr) & 0x10)
                    if info.is_dir() or stat.S_ISDIR(external_mode) or dos_directory:
                        # Some archives encode directory records without a
                        # trailing slash. They are not zero-byte files and must
                        # never become installed-file reconstruction candidates.
                        self._ignored_directory_records += 1
                        directory_name = _safe_relative(info.filename.rstrip("/\\"))
                        if directory_name:
                            self._directories.add(directory_name.casefold())
                        continue
                    normalized = _safe_relative(info.filename)
                    if normalized:
                        self._add_member(values, normalized, int(info.file_size))
                        self._member_crc32_cache[normalized.casefold()] = int(info.CRC) & 0xFFFFFFFF
                original_count = len(values)
                self._files = _drop_archive_directory_records(values, self._ambiguous_members)
                self._ignored_directory_records += original_count - len(self._files)
                self._directories = _archive_directory_prefixes(self._files, self._directories)
                return self._files

        if not self._reader_name or not self._reader_path:
            raise RuntimeError(f"7-Zip, bsdtar or UnRAR is required to inspect {self.path.suffix} FOMOD archives")
        from .vortex_files import _parse_seven_zip_listing, _run_archive_reader
        if self._reader_name == "7zip":
            completed = _run_archive_reader(
                [self._reader_path, "l", "-slt", "-sccUTF-8", str(self.path)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
                text=True, encoding="utf-8", errors="replace", timeout=180,
            )
            if completed.returncode != 0:
                raise RuntimeError(completed.stderr[-2000:] or "7-Zip could not list the archive")
            values: dict[str, int] = {}
            archive_abs = str(self.path.resolve())
            for record in _parse_seven_zip_listing(completed.stdout):
                name = str(record.get("Path") or "")
                if not name or os.path.normcase(name) == os.path.normcase(archive_abs):
                    continue
                folder_marker = str(record.get("Folder") or "-").strip().casefold()
                attributes = str(record.get("Attributes") or "").strip().casefold()
                is_directory = (
                    folder_marker in {"+", "1", "true", "yes"}
                    or str(record.get("IsDir") or "").strip().casefold() in {"+", "1", "true", "yes"}
                    or attributes.startswith("d")
                    or name.rstrip().endswith(("/", "\\"))
                )
                if is_directory:
                    self._ignored_directory_records += 1
                    directory_name = _safe_relative(name.rstrip("/\\"))
                    if directory_name:
                        self._directories.add(directory_name.casefold())
                    continue
                normalized = _safe_relative(name)
                try:
                    size = int(record.get("Size", "-1"))
                except ValueError:
                    continue
                if normalized and size >= 0:
                    self._add_member(values, normalized, size)
                    crc_value = str(record.get("CRC") or "").strip()
                    if crc_value:
                        try:
                            self._member_crc32_cache[normalized.casefold()] = int(crc_value, 16) & 0xFFFFFFFF
                        except ValueError:
                            # Some external-reader versions omit or reformat
                            # CRC metadata. Direct byte comparison remains the fallback.
                            pass
        else:
            if self._reader_name == "bsdtar":
                command = [self._reader_path, "-tf", str(self.path)]
            elif self._reader_name == "unrar":
                command = [self._reader_path, "lb", "-idq", "-p-", str(self.path)]
            else:
                raise RuntimeError(f"Unsupported archive reader: {self._reader_name}")
            completed = _run_archive_reader(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
                text=True, encoding="utf-8", errors="replace", timeout=180,
            )
            if completed.returncode != 0:
                raise RuntimeError(completed.stderr[-2000:] or "Archive reader could not list the archive")
            # These readers do not expose a stable machine-readable unpacked
            # size here. Use path matching in the quick pass and force direct
            # streamed byte comparison before accepting contested outputs.
            values = {}
            for name in completed.stdout.splitlines():
                if name.rstrip().endswith(("/", "\\")):
                    self._ignored_directory_records += 1
                    directory_name = _safe_relative(name.rstrip("/\\"))
                    if directory_name:
                        self._directories.add(directory_name.casefold())
                else:
                    normalized = _safe_relative(name)
                    if normalized:
                        self._add_member(values, normalized, -1)
        original_count = len(values)
        self._files = _drop_archive_directory_records(values, self._ambiguous_members)
        self._ignored_directory_records += original_count - len(self._files)
        self._directories = _archive_directory_prefixes(self._files, self._directories)
        return self._files

    def read_member(self, member: str, max_bytes: int = 8 * 1024 * 1024) -> bytes:
        cache_key = str(member).casefold()
        if cache_key.endswith("fomod/moduleconfig.xml") and cache_key in self._module_config_cache:
            cached = self._module_config_cache[cache_key]
            if len(cached) > max_bytes:
                raise ValueError(f"Archive member exceeds {max_bytes} byte limit: {member}")
            return cached
        shared_key: tuple[str, int, int, str] | None = None
        if cache_key.endswith("fomod/moduleconfig.xml") and not self._is_zip_archive:
            file_stat = self.path.stat()
            shared_key = (str(self.path.resolve()), file_stat.st_size, file_stat.st_mtime_ns, str(member))
            with _module_config_lock:
                shared = _module_config_bytes.get(shared_key)
            if shared is not None and len(shared) <= max_bytes:
                self._module_config_cache[cache_key] = shared
                return shared
        if self._is_zip_archive:
            with zipfile.ZipFile(self.path, "r") as archive:
                info = archive.getinfo(member)
                if info.file_size > max_bytes:
                    raise ValueError(f"Archive member exceeds {max_bytes} byte limit: {member}")
                with archive.open(info, "r") as stream:
                    data = stream.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError(f"Archive member exceeds {max_bytes} byte limit: {member}")
                if cache_key.endswith("fomod/moduleconfig.xml"):
                    self._module_config_cache[cache_key] = data
                return data
        command = self._reader_command(member)
        from .vortex_files import _archive_subprocess_kwargs
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   **_archive_subprocess_kwargs(background=True))
        assert process.stdout is not None
        data = bytearray()
        try:
            for chunk in iter(lambda: process.stdout.read(1024 * 1024), b""):
                check_thread_cancelled()
                data.extend(chunk)
                if len(data) > max_bytes:
                    process.kill()
                    process.wait()
                    raise ValueError(f"Archive member exceeds {max_bytes} byte limit: {member}")
            _stdout, stderr = process.communicate(timeout=180)
        except Exception:
            if process.poll() is None:
                process.kill()
                process.wait()
            raise
        if process.returncode != 0:
            raise RuntimeError((stderr or b"Could not read archive member").decode("utf-8", "replace")[-2000:])
        payload = bytes(data)
        if cache_key.endswith("fomod/moduleconfig.xml"):
            self._module_config_cache[cache_key] = payload
        if shared_key is not None:
            _remember_module_config(shared_key, payload)
        return payload

    def member_sha256(self, member: str) -> str:
        """SHA-256 of a decompressed archive member, streamed and cached."""
        cache_key = str(member).casefold()
        cached = self._member_sha256_cache.get(cache_key)
        if cached is not None:
            return cached
        digest = hashlib.sha256()
        if self._is_zip_archive:
            with zipfile.ZipFile(self.path, "r") as archive, archive.open(member, "r") as source:
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(block)
        else:
            command = self._reader_command(member)
            from .vortex_files import _archive_subprocess_kwargs
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       **_archive_subprocess_kwargs())
            assert process.stdout is not None
            try:
                for block in iter(lambda: process.stdout.read(1024 * 1024), b""):
                    digest.update(block)
                _stdout, stderr = process.communicate(timeout=600)
            except Exception:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                raise
            if process.returncode != 0:
                raise RuntimeError((stderr or b"Could not hash archive member").decode("utf-8", "replace")[-2000:])
        value = digest.hexdigest()
        self._member_sha256_cache[cache_key] = value
        return value



# The archive check, the conversion, the file check and the reconstruction open
# the same archives one after the other. They share one reader per archive, as
# long as the archive file is unchanged.
_shared_readers: OrderedDict[tuple[str, int, int], _ArchiveReader] = OrderedDict()
_shared_readers_lock = threading.Lock()
_SHARED_READER_MEMBER_LIMIT = 200_000


def shared_archive_reader(path: Path) -> _ArchiveReader:
    """Return the common reader of an unchanged archive."""
    info = path.stat()
    key = (str(path), info.st_size, info.st_mtime_ns)
    with _shared_readers_lock:
        reader = _shared_readers.get(key)
        if reader is None:
            for old in [item for item in _shared_readers if item[0] == key[0]]:
                del _shared_readers[old]
            reader = _shared_readers[key] = _ArchiveReader(path)
        _shared_readers.move_to_end(key)
        members = sum(len(item._files or ()) for item in _shared_readers.values())
        for old in list(_shared_readers)[:-1]:
            if members <= _SHARED_READER_MEMBER_LIMIT:
                break
            members -= len(_shared_readers.pop(old)._files or ())
        return reader


def known_module_config_identity(path: Path) -> dict[str, Any] | None:
    """Return the identity if this archive was already checked; never opens it."""
    try:
        path = path.resolve(strict=True)
        info = path.stat()
        reader = _shared_readers.get((str(path), info.st_size, info.st_mtime_ns))
    except OSError:
        return None
    if reader is None:
        return None
    with reader.exclusive():  # a check that is just running
        return None if reader.module_config_identity is None else dict(reader.module_config_identity)


def read_fomod_module_config_identity(archive_path: str | Path,
                                     logger: logging.Logger | None = None, *,
                                     archive_reader: _ArchiveReader | None = None) -> dict[str, Any]:
    """Return the SHA-256 identity of one uniquely identified ModuleConfig.xml.

    This reads only the FOMOD descriptor. Physical archive size and archive
    hashes are deliberately owned by the existing Mod metadata selection
    controls and are never calculated here.
    """
    raw_path = Path(archive_path).expanduser()
    try:
        absolute_path = raw_path if raw_path.is_absolute() else Path.cwd() / raw_path
        # Check the unresolved path components before resolve(); resolving
        # first would erase evidence that the caller supplied a symlink.
        current = Path(absolute_path.anchor)
        for component in absolute_path.parts[1:]:
            current = current / component
            if current.is_symlink():
                return {"moduleConfigIdentityState": "unverified",
                        "moduleConfigIdentityReason": "archive_symlink"}
        path = absolute_path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return {"moduleConfigIdentityState": "unverified",
                "moduleConfigIdentityReason": "archive_unavailable"}
    if not path.is_file():
        return {"moduleConfigIdentityState": "unverified",
                "moduleConfigIdentityReason": "archive_unavailable"}
    try:
        archive = archive_reader or shared_archive_reader(path)
        if Path(archive.path).resolve() != path:
            raise ValueError("The supplied archive reader refers to a different archive.")
        with archive.exclusive():
            if archive.module_config_identity is None:
                archive.module_config_identity = _module_config_identity(archive)
                if archive_reader is None and archive.module_config_identity["moduleConfigIdentityState"] == "not_present":
                    archive.forget_listing()
            return dict(archive.module_config_identity)
    except OperationCancelled:
        raise
    except Exception as exc:
        if logger:
            logger.warning("Could not identify FOMOD ModuleConfig.xml in %s: %s", path.name, exc)
        return {"moduleConfigIdentityState": "unverified",
                "moduleConfigIdentityReason": "module_config_read_failed"}


def read_shared_module_config(archive_path: Path) -> bytes:
    """Return the one ModuleConfig.xml; an archive already checked is not read again."""
    path = archive_path.resolve(strict=True)
    identity = read_fomod_module_config_identity(path)
    if identity["moduleConfigIdentityState"] == "not_present":
        raise ValueError("archive_has_no_unique_fomod_module_config")
    if identity["moduleConfigIdentityState"] != "verified":
        raise RuntimeError(str(identity.get("moduleConfigIdentityReason")))
    return shared_archive_reader(path).read_member(identity["moduleConfigPath"])


def _module_config_identity(archive: _ArchiveReader) -> dict[str, Any]:
    """Find and hash the one ModuleConfig.xml of an archive."""
    members = archive.list_files()
    candidates = [name for name in members
                  if name.casefold().endswith("fomod/moduleconfig.xml")]
    if not candidates:
        return {"moduleConfigIdentityState": "not_present",
                "moduleConfigIdentityReason": "module_config_missing"}
    if len(candidates) != 1:
        return {"moduleConfigIdentityState": "ambiguous",
                "moduleConfigIdentityReason": "multiple_module_config_files"}
    member = candidates[0]
    if member.casefold() in archive._ambiguous_members:
        return {"moduleConfigIdentityState": "ambiguous",
                "moduleConfigIdentityReason": "duplicate_or_case_colliding_member"}
    size = members.get(member, -1)
    if isinstance(size, int) and size > 8 * 1024 * 1024:
        return {"moduleConfigIdentityState": "unverified",
                "moduleConfigIdentityReason": "module_config_exceeds_8_mib"}
    payload = archive.read_member(member, max_bytes=8 * 1024 * 1024)
    digest = hashlib.sha256(payload).hexdigest()
    return {
        "moduleConfigSha256": digest,
        "moduleConfigPath": member,
        "moduleConfigSizeBytes": len(payload),
        "moduleConfigArchiveIndexedSizeBytes": size if isinstance(size, int) and size >= 0 else None,
        "moduleConfigSizeConsistent": (len(payload) == size) if isinstance(size, int) and size >= 0 else None,
        "moduleConfigIdentityState": "verified",
    }


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].casefold()


def _child(element: ET.Element, name: str) -> ET.Element | None:
    if element is None:
        return None
    return next((item for item in list(element) if _local(item.tag) == name.casefold()), None)


def _children(element: ET.Element | None, name: str) -> list[ET.Element]:
    if element is None:
        return []
    return [item for item in list(element) if _local(item.tag) == name.casefold()]


def _combine_condition_results(results: list[bool | None], operator: str = "and") -> bool | None:
    """Combine three-valued dependency results without hiding uncertainty."""
    normalized_operator = str(operator or "and").strip().casefold()
    if normalized_operator == "and":
        if any(value is False for value in results):
            return False
        if any(value is None for value in results):
            return None
        return True
    if normalized_operator == "or":
        if any(value is True for value in results):
            return True
        if any(value is None for value in results):
            return None
        return False
    return None


def _runtime_version_tuple(value: Any) -> tuple[int, ...] | None:
    """Extract numeric version components for conservative minimum-version checks."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    import re
    matches = re.findall(r"\d+", text)
    if not matches:
        return None
    try:
        return tuple(int(part) for part in matches[:8])
    except (TypeError, ValueError):
        return None


def _version_meets_minimum(actual: Any, required: Any) -> bool | None:
    actual_parts = _runtime_version_tuple(actual)
    required_parts = _runtime_version_tuple(required)
    if actual_parts is None or required_parts is None:
        return None
    width = max(len(actual_parts), len(required_parts))
    actual_normalized = actual_parts + (0,) * (width - len(actual_parts))
    required_normalized = required_parts + (0,) * (width - len(required_parts))
    return actual_normalized >= required_normalized


def _runtime_plugin_state(runtime_context: dict[str, Any] | None, filename: str) -> str | None:
    """Resolve ESP/ESM/ESL plugin states and ordinary fileDependency states separately."""
    if not isinstance(runtime_context, dict):
        return None
    normalized = str(filename or "").replace("\\", "/").strip().casefold()
    if not normalized:
        return None
    is_plugin = PurePosixPath(normalized).suffix.casefold() in {".esp", ".esm", ".esl"}
    source_map = runtime_context.get("plugins" if is_plugin else "files")
    if not isinstance(source_map, dict):
        return None
    direct = source_map.get(normalized)
    if direct is None:
        for key, value in source_map.items():
            if str(key).replace("\\", "/").strip().casefold() == normalized:
                direct = value
                break
    if direct is None and is_plugin:
        basename = normalized.rsplit("/", 1)[-1]
        matches = [value for key, value in source_map.items()
                   if str(key).replace("\\", "/").strip().casefold().rsplit("/", 1)[-1] == basename]
        if len(matches) == 1:
            direct = matches[0]
        elif len(matches) > 1:
            return None
    state = str(direct or "").strip().casefold()
    return {"active": "Active", "inactive": "Inactive", "missing": "Missing"}.get(state)

def _evaluate_fomod_condition(node: ET.Element | None, flags: dict[str, str],
                              unknown_flags: set[str],
                              runtime_context: dict[str, Any] | None = None) -> bool | None:
    """Evaluate flag and explicitly supplied runtime dependencies.

    No plugin state, game version, FOMM version or script-extender version is
    inferred from absence. Missing runtime evidence remains unknown.
    """
    if node is None:
        return True
    tag = _local(node.tag)
    if tag == "flagdependency":
        # Native FOMOD compares flag identifiers with ordinal, case-sensitive
        # dictionary keys. Do not case-fold authored flag names.
        flag_name = str(node.attrib.get("flag") or "")
        expected_value = node.attrib.get("value")
        if not flag_name or expected_value is None:
            return None
        if flag_name in unknown_flags:
            return None
        actual_value = flags.get(flag_name)
        if actual_value is None:
            return expected_value == ""
        return actual_value == expected_value
    if tag == "filedependency":
        filename = node.attrib.get("file")
        expected = str(node.attrib.get("state") or "").strip().casefold()
        actual = _runtime_plugin_state(runtime_context, filename or "")
        if actual is None or expected not in {"active", "inactive", "missing"}:
            return None
        return actual.casefold() == expected
    if tag == "gamedependency":
        policy = str((runtime_context or {}).get("gameDependencyPolicy") or "unknown").casefold()
        if policy == "ignore":
            return True
        if policy != "evaluate":
            return None
        return _version_meets_minimum((runtime_context or {}).get("gameVersion"), node.attrib.get("version"))
    if tag == "fommdependency":
        return _version_meets_minimum((runtime_context or {}).get("fommVersion"), node.attrib.get("version"))
    if tag in {"fosedependency", "scriptExtenderDependency".casefold()}:
        return _version_meets_minimum((runtime_context or {}).get("scriptExtenderVersion"), node.attrib.get("version"))
    if tag in {"dependencies", "visible", "moduledependencies"}:
        operator = node.attrib.get("operator", "And")
        child_results = [_evaluate_fomod_condition(child, flags, unknown_flags, runtime_context)
                         for child in list(node)]
        return _combine_condition_results(child_results, operator)
    return None


def _evaluate_element_conditions(element: ET.Element, flags: dict[str, str],
                                 unknown_flags: set[str],
                                 runtime_context: dict[str, Any] | None = None) -> bool | None:
    conditions = [_child(element, "visible"), _child(element, "dependencies")]
    present = [condition for condition in conditions if condition is not None]
    if not present:
        return True
    return _combine_condition_results(
        [_evaluate_fomod_condition(condition, flags, unknown_flags, runtime_context) for condition in present],
        "and",
    )


def _plugin_condition_flags(plugin: ET.Element) -> list[tuple[str, str]]:
    """Read the standard FOMOD flag value from XML text, with legacy fallback."""
    flags_node = _child(plugin, "conditionFlags")
    result: list[tuple[str, str]] = []
    for flag in _children(flags_node, "flag"):
        name = str(flag.attrib.get("name") or "")
        # Standard ModuleConfig.xml stores the flag value as element text.
        # Keep the older value attribute only as a defensive compatibility fallback.
        value = str(flag.text or "").strip()
        if not value:
            value = str(flag.attrib.get("value") or "")
        if name:
            result.append((name, value))
    return result


def step_was_hidden(step: ET.Element, flags: dict[str, str], *, answered: bool = False) -> bool:
    """Whether a wizard page was not shown, so that its choices have no effect.

    Vortex saves hidden pages with empty groups, FOMOD Plus with the default
    options. ``flags`` are those set by the choices on earlier visible pages. If
    the condition cannot be decided, only a page without choices
    (``answered`` is false) counts as hidden. A page which was certainly visible
    never does, so an unanswered mandatory group there stays an error.
    """
    visible = _child(step, "visible")
    if visible is None:
        return False
    shown = _evaluate_fomod_condition(visible, flags, set())
    return shown is False or (shown is None and not answered)


def _plugin_declared_flag_names(plugins: list[ET.Element]) -> set[str]:
    return {name for plugin in plugins for name, _value in _plugin_condition_flags(plugin)}


def _mark_possible_plugin_flags_unknown(plugins: list[ET.Element], flags: dict[str, str],
                                        unknown_flags: set[str]) -> None:
    for plugin in plugins:
        for name, _value in _plugin_condition_flags(plugin):
            flags.pop(name, None)
            unknown_flags.add(name)


def _apply_selected_plugin_flags(plugins: list[ET.Element], selected_names: list[str],
                                 flags: dict[str, str], unknown_flags: set[str]) -> None:
    selected = set(selected_names)
    # Preserve the XML option order: the native FOMOD state manager overwrites
    # a flag when a later selected option sets the same name again.
    for plugin in plugins:
        if str(plugin.attrib.get("name") or "").strip() not in selected:
            continue
        for name, value in _plugin_condition_flags(plugin):
            flags[name] = value
            unknown_flags.discard(name)


def _condition_flag_names(node: ET.Element | None) -> set[str]:
    """Return every flag name referenced by a condition subtree."""
    return {
        str(item.attrib.get("flag") or "")
        for item in (node.iter() if node is not None else [])
        if _local(item.tag) == "flagdependency" and str(item.attrib.get("flag") or "")
    }


def _conditional_files_for_exclusive_option(
    root: ET.Element,
    plugins: list[ET.Element],
    plugin_rows: list[dict[str, Any]],
    group_type: str,
    flags: dict[str, str],
    unknown_flags: set[str],
    future_flag_names: set[str],
    archive_files: dict[str, int],
    archive_prefix: str,
    ambiguous_members: set[str],
    runtime_context: dict[str, Any] | None,
    trace_callback: Callable[[dict[str, Any]], None] | None,
    step_name: str,
    group_name: str,
    archive_index: _ArchiveFileIndex | None = None,
    archive_directories: set[str] | None = None,
    condition_counter: list[int] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Link an exclusive option's flags to conditionalFileInstalls outputs.

    This deliberately supports only SelectExactlyOne/SelectAtMostOne groups,
    patterns whose referenced flags are not overwritten by later wizard groups,
    and patterns whose result is fully known for every option. Multi-select
    combinations and priority-dependent conditional collisions remain unknown.
    """
    normalized_group_type = group_type.casefold()
    if normalized_group_type not in {"selectexactlyone", "selectatmostone"}:
        return {}
    def only_missing_direct_source(row: dict[str, Any]) -> bool:
        failures = [item.get("unsupported") for item in row.get("files", [])
                    if isinstance(item, dict) and item.get("unsupported")]
        return bool(failures) and all(reason in {"folder_source_not_found", "archive_source_not_found"}
                                      for reason in failures)

    usable_rows = [row for row in plugin_rows
                   if row.get("type") != "required"
                   and (not row.get("unsupported") or only_missing_direct_source(row))]
    if len(usable_rows) < 2:
        return {}
    group_flags = _plugin_declared_flag_names(plugins)
    conditional_root = _child(root, "conditionalFileInstalls")
    patterns_node = _child(conditional_root, "patterns")
    if patterns_node is None:
        return {}

    evidence: dict[str, list[dict[str, Any]]] = {}
    for pattern_index, pattern in enumerate(_children(patterns_node, "pattern")):
        dependencies = _child(pattern, "dependencies")
        referenced_flags = _condition_flag_names(dependencies)
        if referenced_flags & future_flag_names:
            _trace_emit(trace_callback, "conditional_pattern_deferred", step=step_name,
                        group=group_name, patternIndex=pattern_index,
                        reason="condition_uses_flags_that_later_groups_may_overwrite",
                        flags=sorted(referenced_flags & future_flag_names))
            continue

        states: dict[str, bool | None] = {}
        for row in usable_rows:
            option_name = str(row.get("name") or "")
            simulated_flags = dict(flags)
            simulated_unknown = set(unknown_flags)
            # The current exclusive group has exactly one selected plugin.
            # Values from sibling alternatives are not active in this scenario.
            for flag_name in group_flags:
                simulated_flags.pop(flag_name, None)
                simulated_unknown.discard(flag_name)
            _apply_selected_plugin_flags(plugins, [option_name], simulated_flags, simulated_unknown)
            if condition_counter is not None:
                condition_counter[0] += 1
            states[option_name] = _evaluate_fomod_condition(
                dependencies, simulated_flags, simulated_unknown, runtime_context,
            )

        true_options = [name for name, state in states.items() if state is True]
        false_options = [name for name, state in states.items() if state is False]
        unknown_options = [name for name, state in states.items() if state is None]
        if len(true_options) != 1 or not false_options or unknown_options:
            _trace_emit(trace_callback, "conditional_pattern_not_discriminating", step=step_name,
                        group=group_name, patternIndex=pattern_index,
                        states=states, reason=("condition_not_fully_known" if unknown_options
                                              else "condition_does_not_select_one_exclusive_option"))
            continue

        files_node = _child(pattern, "files")
        mapped = _map_file_descriptors(files_node, archive_files, archive_prefix, ambiguous_members,
                                       archive_index, archive_directories)
        if not mapped or any(item.get("unsupported") for item in mapped):
            _trace_emit(trace_callback, "conditional_pattern_output_unusable", step=step_name,
                        group=group_name, patternIndex=pattern_index,
                        reason="pattern_has_no_mappable_files_or_unsupported_descriptor")
            continue
        selected_option = true_options[0]
        evidence.setdefault(selected_option, []).extend(mapped)
        _trace_emit(trace_callback, "conditional_pattern_linked_to_option", step=step_name,
                    group=group_name, patternIndex=pattern_index,
                    option=selected_option, fileCount=len(mapped), states=states,
                    evidence="exclusive_option_flag_to_conditional_file_output")
    # Two simultaneously true conditional patterns can write the same final
    # target. Until priority/overwrite replay is available, remove just those
    # targets from the inferred evidence rather than invalidating the option's
    # other unique outputs.
    for option_name, files in list(evidence.items()):
        owners: dict[str, int] = {}
        for item in files:
            target = str(item.get("target") or "").replace("\\", "/").strip("/").casefold()
            if target:
                owners[target] = owners.get(target, 0) + 1
        contested = {target for target, count in owners.items() if count > 1}
        if contested:
            evidence[option_name] = [
                item for item in files
                if str(item.get("target") or "").replace("\\", "/").strip("/").casefold()
                not in contested
            ]
            _trace_emit(trace_callback, "conditional_pattern_output_collision_filtered",
                        step=step_name, group=group_name, option=option_name,
                        targetCount=len(contested), targets=sorted(contested)[:20],
                        reason="multiple_active_conditional_patterns_share_target_priority_replay_not_available")
    return evidence


def _resolve_plugin_type(plugin: ET.Element, flags: dict[str, str],
                         unknown_flags: set[str],
                         condition_counter: list[int] | None = None,
                         runtime_context: dict[str, Any] | None = None) -> tuple[str | None, str | None]:
    """Resolve static or flag-only conditional plugin types in XML order."""
    descriptor = _child(plugin, "typeDescriptor")
    if descriptor is None:
        return "optional", None
    conditional = _child(descriptor, "dependencyType")
    if conditional is None:
        static = _child(descriptor, "type")
        if static is None:
            return None, "unsupported_plugin_type"
        return str(static.attrib.get("name") or "").strip().casefold(), None

    patterns_node = _child(conditional, "patterns")
    for pattern in _children(patterns_node, "pattern"):
        dependencies = _child(pattern, "dependencies")
        if dependencies is None:
            return None, "conditional_plugin_type"
        if condition_counter is not None:
            condition_counter[0] += 1
        state = _evaluate_fomod_condition(dependencies, flags, unknown_flags, runtime_context)
        if state is None:
            # Pattern order is significant; an unknown earlier pattern could
            # win before any later pattern that appears to match.
            return None, "conditional_plugin_type"
        if state:
            resolved_type = _child(pattern, "type")
            if resolved_type is None:
                return None, "unsupported_plugin_type"
            return str(resolved_type.attrib.get("name") or "").strip().casefold(), None

    default_type = _child(conditional, "defaultType")
    if default_type is None:
        return None, "unsupported_plugin_type"
    # Standard ModuleConfig.xml uses <defaultType><type name="..." /></defaultType>.
    # Accept the direct name form as a defensive compatibility variant only.
    nested_default_type = _child(default_type, "type")
    value_node = nested_default_type if nested_default_type is not None else default_type
    return str(value_node.attrib.get("name") or "").strip().casefold(), None


def _map_file_descriptors(files_node: ET.Element | None, archive_files: dict[str, int],
                          archive_prefix: str, ambiguous_members: set[str] | None = None,
                          archive_index: _ArchiveFileIndex | None = None,
                          archive_directories: set[str] | None = None,
                          ) -> list[dict[str, Any]]:
    """Map static FOMOD file/folder descriptors to archive members and targets.

    Preserve MO2 file-descriptor semantics: destination defaulting, explicit
    Data-root destinations, priority, ``alwaysInstall`` and ``installIfUsable``.
    Empty directory markers are valid folder instructions but produce no files.
    """
    result: list[dict[str, Any]] = []
    if ambiguous_members is None:
        ambiguous_members = set()
    if files_node is None:
        return result
    index = archive_index or _ArchiveFileIndex(archive_files)
    directory_keys = {str(value).replace("\\", "/").strip("/").casefold()
                      for value in (archive_directories or set())}
    descriptor_parent = files_node
    descriptor_nodes = [item for item in list(descriptor_parent)
                         if _local(item.tag) in {"file", "folder"}]
    # The FOMOD schema defines requiredInstallFiles as a fileList with direct
    # <file>/<folder> children. Older third-party fixtures nevertheless wrap
    # those descriptors in <files>; retain compatibility without changing the
    # canonical direct-child interpretation.
    if not descriptor_nodes and _local(files_node.tag) == "requiredinstallfiles":
        legacy_wrapper = next((item for item in list(files_node)
                               if _local(item.tag) == "files"), None)
        if legacy_wrapper is not None:
            descriptor_parent = legacy_wrapper
            descriptor_nodes = [item for item in list(descriptor_parent)
                                if _local(item.tag) in {"file", "folder"}]
    for item in descriptor_nodes:
        kind = _local(item.tag)
        if kind not in {"file", "folder"}:
            continue
        raw_source = str(item.attrib.get("source") or "")
        # MO2 ignores empty <file>/<folder> sources instead of treating them as
        # paths. Keep a diagnostic record but don't turn this into a failure.
        if not raw_source.strip():
            result.append({"ignoredEmptySource": True, "kind": kind})
            continue
        source = _safe_relative(raw_source)
        if not source:
            result.append({"unsupported": "invalid_file_descriptor_source"})
            continue
        # MO2's FOMOD parser distinguishes an omitted destination from an
        # explicitly empty destination. Omitted => destination defaults to
        # source; destination="" => copy/move to the Data root. Do not use
        # truthiness here: it collapses those two different installer rules.
        destination_present = "destination" in item.attrib
        raw_destination = item.attrib.get("destination")
        if not destination_present:
            destination = source
            destination_mode = "omitted_defaults_to_source"
        elif raw_destination == "":
            destination = ""
            destination_mode = "explicit_empty_data_root"
        else:
            destination = _safe_relative(raw_destination)
            destination_mode = "explicit_path"
        if destination_present and raw_destination != "" and destination is None:
            result.append({"unsupported": "invalid_file_descriptor_destination", "source": source,
                           "destinationMode": destination_mode})
            continue
        always_install = str(item.attrib.get("alwaysInstall", "false")).strip().casefold() == "true"
        install_if_usable = str(item.attrib.get("installIfUsable", "false")).strip().casefold() == "true"
        raw_priority = str(item.attrib.get("priority", "0")).strip()
        try:
            priority = int(raw_priority or "0")
        except (TypeError, ValueError):
            priority = None
        if priority is None:
            result.append({"unsupported": "invalid_file_descriptor_priority", "source": source})
            continue
        if kind == "file":
            archive_member = f"{archive_prefix}/{source}" if archive_prefix else source
            # The index stores one representative per case-folded member key,
            # so an exact duplicate may no longer appear twice in
            # ``matching_pattern``. Check the original collision inventory
            # directly before trusting any indexed match.
            member_is_ambiguous = archive_member.casefold() in ambiguous_members
            member_matches = index.matching_pattern(archive_member)
            ambiguous_matches = [
                member for member in member_matches if member.casefold() in ambiguous_members
            ]
            if member_is_ambiguous or ambiguous_matches:
                if destination and raw_destination and str(raw_destination).endswith(("/", "\\")):
                    target = f"{destination}/{PurePosixPath(source).name}"
                else:
                    target = destination if destination else PurePosixPath(source).name
                # The archive bytes are ambiguous, but the declared output path
                # is still useful for detecting a collision with another group
                # or with root requiredInstallFiles.
                return [{"unsupported": "ambiguous_archive_member", "source": archive_member,
                         "target": target}]
            if not member_matches and archive_member in archive_files:
                member_matches = [archive_member]
            for member in member_matches:
                if destination and raw_destination and str(raw_destination).endswith(("/", "\\")):
                    target = f"{destination}/{PurePosixPath(source).name}"
                else:
                    target = destination if destination else PurePosixPath(source).name
                mapped = {"member": member, "target": target, "size": archive_files[member],
                          "destinationMode": destination_mode, "priority": priority,
                          "alwaysInstall": always_install, "installIfUsable": install_if_usable}
                result.append(mapped)
            if not member_matches:
                if destination and raw_destination and str(raw_destination).endswith(("/", "\\")):
                    target = f"{destination}/{PurePosixPath(source).name}"
                else:
                    target = destination if destination else PurePosixPath(source).name
                result.append({"unsupported": "archive_source_not_found", "source": archive_member,
                               "target": target, "destinationMode": destination_mode})
        else:
            descriptor_result_start = len(result)
            source_prefix = f"{archive_prefix}/{source}" if archive_prefix else source
            target_prefix = destination
            prefix = source_prefix.rstrip("/") + "/"
            matching_ambiguous = [
                member for member in ambiguous_members
                if member.startswith(prefix.casefold())
            ]
            if matching_ambiguous:
                # Preserve the target mapping even when source members collide;
                # the source cannot prove a selection, but may still collide
                # with another install set's destination.
                ambiguous_targets = []
                for member in matching_ambiguous:
                    relative = member[len(prefix):]
                    target = f"{target_prefix}/{relative}" if target_prefix else relative
                    ambiguous_targets.append({
                        "unsupported": "ambiguous_archive_member",
                        "source": source_prefix,
                        "target": target,
                    })
                return ambiguous_targets
            for member in index.under_prefix(source_prefix):
                size = archive_files[member]
                relative = member[len(prefix):]
                target = f"{target_prefix}/{relative}" if target_prefix else relative
                mapped = {"member": member, "target": target, "size": size,
                          "destinationMode": destination_mode, "priority": priority,
                          "alwaysInstall": always_install, "installIfUsable": install_if_usable}
                result.append(mapped)
            if not any(item.get("member") for item in result[descriptor_result_start:]) and not matching_ambiguous:
                if source_prefix.casefold() in directory_keys:
                    # Empty directory entries are valid folder sources in MO2.
                    # For example, an option can contain only a folder marker
                    # which sets up a flag used by conditionalFileInstalls.
                    result.append({"emptyFolderMarker": True, "source": source_prefix,
                                   "destination": target_prefix, "destinationMode": destination_mode,
                                   "priority": priority, "alwaysInstall": always_install,
                                   "installIfUsable": install_if_usable})
                else:
                    result.append({"unsupported": "folder_source_not_found", "source": source_prefix,
                                   "target": target_prefix, "destinationMode": destination_mode})
    return result


def _plugin_files(plugin: ET.Element, archive_files: dict[str, int], archive_prefix: str,
                  ambiguous_members: set[str] | None = None,
                  archive_index: _ArchiveFileIndex | None = None,
                  archive_directories: set[str] | None = None) -> list[dict[str, Any]]:
    result = _map_file_descriptors(
        _child(plugin, "files"), archive_files, archive_prefix, ambiguous_members, archive_index,
        archive_directories,
    )
    # Conditional files cannot be safely interpreted without the FOMOD flag
    # evaluator. Mark these options for the caller as unsupported.
    if _child(plugin, "conditionalFileInstalls") is not None:
        result.append({"unsupported": "conditionalFileInstalls"})
    return result


def _cross_group_target_collisions(root: ET.Element, archive_files: dict[str, int],
                                   archive_prefix: str, ambiguous_members: set[str],
                                   archive_index: _ArchiveFileIndex | None = None,
                                   archive_directories: set[str] | None = None,
                                   ) -> tuple[dict[tuple[int, int], set[str]],
                                              dict[tuple[int, int], set[str]]]:
    """Return contested output targets per group instead of blocking groups.

    Same-group alternatives are returned as competing package outputs and are
    deliberately left to the four-phase package resolver. This function marks
    only outputs which may be supplied independently by root required files,
    conditional-file patterns, another wizard group, or duplicate descriptors
    within the same plugin. Those paths cannot alone prove an optional choice.
    """
    claims: dict[str, list[tuple[str, tuple[int, int] | None, int | None, str | None]]] = {}
    steps = _children(_child(root, "installSteps"), "installStep")
    for step_index, step in enumerate(steps):
        groups_node = _child(step, "optionalFileGroups")
        for group_index, group in enumerate(_children(groups_node, "group")):
            group_key = (step_index, group_index)
            group_type = str(group.attrib.get("type") or "SelectAny").casefold()
            plugins_node = _child(group, "plugins")
            for plugin_index, plugin in enumerate(_children(plugins_node, "plugin")):
                for mapped in _plugin_files(plugin, archive_files, archive_prefix, ambiguous_members,
                                            archive_index, archive_directories):
                    if mapped.get("unsupported") in {"archive_source_not_found", "folder_source_not_found"}:
                        continue
                    target = str(mapped.get("target") or "").replace("\\", "/").strip("/")
                    if not target:
                        continue
                    claims.setdefault(target.casefold(), []).append(("plugin", group_key, plugin_index, group_type))

    # Root requiredInstallFiles are present independently of each optional
    # group. If one shares a target with an option, installed bytes cannot prove
    # whether the option was selected or the required file supplied the result.
    required_node = _child(root, "requiredInstallFiles")
    for mapped in _map_file_descriptors(required_node, archive_files, archive_prefix,
                                        ambiguous_members, archive_index, archive_directories):
        if mapped.get("unsupported") in {"archive_source_not_found", "folder_source_not_found"}:
            continue
        target = str(mapped.get("target") or "").replace("\\", "/").strip("/")
        if target:
            claims.setdefault(target.casefold(), []).append(("required", None, None, None))

    # conditionalFileInstalls run after all wizard option files. Their pattern
    # conditions may depend on flags from the completed wizard, so this pass
    # conservatively treats every declared target as a possible final writer.
    # Only groups whose output paths intersect those targets are affected; a
    # non-overlapping conditional install must not make every option group
    # unknowable merely because the section exists.
    conditional_node = _child(root, "conditionalFileInstalls")
    patterns_node = _child(conditional_node, "patterns")
    for pattern_index, pattern in enumerate(_children(patterns_node, "pattern")):
        for mapped in _map_file_descriptors(
            _child(pattern, "files"), archive_files, archive_prefix, ambiguous_members,
            archive_index, archive_directories,
        ):
            if mapped.get("unsupported") in {"archive_source_not_found", "folder_source_not_found"}:
                continue
            target = str(mapped.get("target") or "").replace("\\", "/").strip("/")
            if target:
                claims.setdefault(target.casefold(), []).append(("conditional", None, pattern_index, None))

    contested_by_group: dict[tuple[int, int], set[str]] = {}
    conditional_by_group: dict[tuple[int, int], set[str]] = {}
    for target, owners in claims.items():
        plugin_owners = [owner for owner in owners if owner[0] == "plugin"]
        group_keys = {owner[1] for owner in plugin_owners if owner[1] is not None}
        has_required = any(owner[0] == "required" for owner in owners)
        has_conditional = any(owner[0] == "conditional" for owner in owners)
        plugin_keys = {(owner[1], owner[2]) for owner in plugin_owners}
        same_plugin_duplicate = len(plugin_owners) != len(plugin_keys)
        # Multiple options in the same group are exactly the candidates the
        # package resolver must compare. Do not mark those as external writers:
        # their shared destinations must reach Phase 2 (size) and Phase 3 (hash).
        contested = has_required or has_conditional or len(group_keys) > 1 or same_plugin_duplicate
        if not contested:
            continue
        for group_key in group_keys:
            contested_by_group.setdefault(group_key, set()).add(target)
            if has_conditional:
                conditional_by_group.setdefault(group_key, set()).add(target)
    return contested_by_group, conditional_by_group


def _trace_emit(trace_callback: Callable[[dict[str, Any]], None] | None,
                event: str, **details: Any) -> None:
    """Emit a trace row with trustworthy wall-clock timestamps.

    The timestamps are generated at the point the reconstruction event is
    emitted (not when a buffered log is later written).  Keep this helper
    defensive: diagnostics must never change installer reconstruction.
    """
    if trace_callback is None:
        return
    try:
        now_utc = datetime.now(timezone.utc)
        now_local = now_utc.astimezone()
        record = {"event": event, **details}
        record.setdefault("timestampLocal", now_local.isoformat(timespec="milliseconds"))
        record.setdefault("timestampUtc", now_utc.isoformat(timespec="milliseconds"))
        trace_callback(record)
    except Exception:
        # Diagnostic callbacks must never change reconstruction semantics.
        pass


def _plugin_group_unsupported_reason(plugin_data: list[dict[str, Any]]) -> str:
    unsupported = {str(item.get("unsupported") or "") for item in plugin_data}
    if any(file_item.get("unsupported") == "ambiguous_archive_member"
           for item in plugin_data for file_item in item.get("files", [])):
        return "ambiguous_archive_member"
    if "conditional_plugin_type" in unsupported:
        return "conditional_plugin_type"
    if "unsupported_plugin_type" in unsupported:
        return "unsupported_plugin_type"
    if "conditional_plugin" in unsupported:
        return "conditional_plugin"
    return "plugin_output_not_fully_mappable"



class _ArchiveFileIndex:
    """One archive inventory indexed by normalized path, basename, size and CRC32."""
    def __init__(self, files: dict[str, int], crc32: dict[str, int] | None = None):
        self.files = files
        self.crc32 = {str(name).casefold(): int(value) & 0xFFFFFFFF
                      for name, value in (crc32 or {}).items()}
        self._sorted = sorted((name.casefold(), name) for name in files)
        self._exact: dict[str, list[str]] = {}
        self.by_basename: dict[str, list[str]] = {}
        self.by_basename_size: dict[tuple[str, int], list[str]] = {}
        self.by_size: dict[int, list[str]] = {}
        self.by_size_crc32: dict[tuple[int, int], list[str]] = {}
        for name, size in files.items():
            key = name.casefold()
            self._exact.setdefault(key, []).append(name)
            base = key.replace("\\", "/").rsplit("/", 1)[-1]
            self.by_basename.setdefault(base, []).append(name)
            if int(size) >= 0:
                self.by_basename_size.setdefault((base, int(size)), []).append(name)
                self.by_size.setdefault(int(size), []).append(name)
                crc = self.crc32.get(key)
                if crc is not None:
                    self.by_size_crc32.setdefault((int(size), crc), []).append(name)

    def crc_for(self, member: str) -> int | None:
        return self.crc32.get(str(member).casefold())

    def size_candidates(self, size: int) -> list[str]:
        return list(self.by_size.get(int(size), ()))

    def exact(self, path: str) -> list[str]:
        return list(self._exact.get(str(path).replace("\\", "/").casefold(), ()))

    def under_prefix(self, prefix: str) -> list[str]:
        folded = str(prefix or "").replace("\\", "/").strip("/").casefold()
        if not folded:
            return [name for _key, name in self._sorted]
        key = folded + "/"
        index = bisect_left(self._sorted, (key, ""))
        result: list[str] = []
        for current, original in self._sorted[index:]:
            if not current.startswith(key):
                break
            result.append(original)
        return result

    def matching_pattern(self, pattern: str) -> list[str]:
        folded = str(pattern or "").replace("\\", "/").casefold()
        if not any(char in folded for char in "*?["):
            return self.exact(folded)
        wildcard_at = min((folded.find(char) for char in "*?[" if char in folded), default=len(folded))
        prefix = folded[:wildcard_at]
        candidates = self.under_prefix(prefix.rsplit("/", 1)[0]) if "/" in prefix else [name for _key, name in self._sorted]
        return [name for name in candidates if fnmatch.fnmatchcase(name.casefold(), folded)]


class _InstalledFolderPathResolver:
    """One-pass inventory of every regular file in the installed mod folder.

    Paths are indexed case-insensitively to mirror Windows installation
    semantics. Symlinks/reparse points are never followed; unreadable entries
    are counted as unknown rather than silently treated as absent.
    """
    def __init__(self, mod_dir: Path):
        self.root = Path(mod_dir).resolve()
        self.path_cache: dict[str, tuple[str, Path | None]] = {}
        self.prefix_cache: dict[str, tuple[str, Path | None, bool, bool]] = {}
        self.directory_cache: dict[str, dict[str, list[tuple[str, bool, bool | None, bool | None]]]] = {}
        self.ambiguous: set[str] = set()
        self.unknown: set[str] = set()
        self.lookup_count = self.cache_hits = self.directories_enumerated = 0
        self.directory_entries_checked = self.windows_component_checks = self.windows_component_cache_hits = 0
        self.inventory_complete = False
        self.inventory_files: list[dict[str, Any]] = []
        self.inventory_by_path: dict[str, list[dict[str, Any]]] = {}
        self.inventory_by_basename: dict[str, list[dict[str, Any]]] = {}
        self.inventory_by_basename_size: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.inventory_unknown_entries = 0
        self.inventory_unknown_prefixes: list[str] = []
        self.inventory_symlinks_skipped = 0
        self.inventory_reparse_points_skipped = 0
        self.inventory_total_bytes = 0

    def build_inventory(self, progress_callback: Callable[[dict[str, Any]], None] | None = None
                        ) -> dict[str, Any]:
        """Walk the complete installed folder once and record relative names + sizes."""
        if self.inventory_complete:
            return self.metrics()
        stack: list[tuple[Path, str]] = [(self.root, "")]
        last_progress_entry_count = 0
        while stack:
            directory, relative_directory = stack.pop()
            try:
                with os.scandir(directory) as entries:
                    self.directories_enumerated += 1
                    for entry in entries:
                        self.directory_entries_checked += 1
                        relative = f"{relative_directory}/{entry.name}".strip("/")
                        if (progress_callback is not None
                                and self.directory_entries_checked - last_progress_entry_count >= 2000):
                            last_progress_entry_count = self.directory_entries_checked
                            progress_callback({
                                "directoriesEnumerated": self.directories_enumerated,
                                "directoryEntriesChecked": self.directory_entries_checked,
                                "installedFileCount": len(self.inventory_files),
                                "installedFileBytes": self.inventory_total_bytes,
                                "currentRelativeDirectory": relative_directory,
                            })
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            self.inventory_unknown_entries += 1
                            self.inventory_unknown_prefixes.append(relative.replace("\\", "/").casefold())
                            continue
                        attributes = int(getattr(info, "st_file_attributes", 0) or 0)
                        reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400) or 0x400)
                        if stat.S_ISLNK(info.st_mode):
                            self.inventory_symlinks_skipped += 1
                            self.inventory_unknown_prefixes.append(relative.replace("\\", "/").casefold())
                            continue
                        if attributes & reparse_flag:
                            self.inventory_reparse_points_skipped += 1
                            self.inventory_unknown_prefixes.append(relative.replace("\\", "/").casefold())
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            stack.append((Path(entry.path), relative))
                            continue
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        row = {
                            "relativePath": relative.replace("\\", "/"),
                            "size": int(info.st_size),
                            "mtimeNs": int(getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))),
                        }
                        key = row["relativePath"].casefold()
                        self.inventory_files.append(row)
                        self.inventory_by_path.setdefault(key, []).append(row)
                        basename = key.rsplit("/", 1)[-1]
                        self.inventory_by_basename.setdefault(basename, []).append(row)
                        self.inventory_by_basename_size.setdefault((basename, row["size"]), []).append(row)
                        self.inventory_total_bytes += row["size"]
            except OSError:
                self.inventory_unknown_entries += 1
                self.inventory_unknown_prefixes.append(relative_directory.replace("\\", "/").casefold())
        self.inventory_unknown_prefixes = sorted(set(self.inventory_unknown_prefixes))
        sort_inventory_row = lambda row: (row["relativePath"].casefold(), row["relativePath"])
        self.inventory_files.sort(key=sort_inventory_row)
        for indexed_rows in self.inventory_by_path.values():
            indexed_rows.sort(key=sort_inventory_row)
        for indexed_rows in self.inventory_by_basename.values():
            indexed_rows.sort(key=sort_inventory_row)
        for indexed_rows in self.inventory_by_basename_size.values():
            indexed_rows.sort(key=sort_inventory_row)
        self.inventory_complete = True
        for key, rows in self.inventory_by_path.items():
            if len(rows) > 1:
                self.ambiguous.add(key)
                self.path_cache[key] = ("ambiguous", None)
            else:
                row = rows[0]
                self.path_cache[key] = ("found", self.root.joinpath(*row["relativePath"].split("/")))
        return self.metrics()

    def _remember(self, key: str, state: str, path: Path | None = None):
        self.path_cache[key] = (state, path)
        if state == "ambiguous": self.ambiguous.add(key)
        if state == "unknown": self.unknown.add(key)
        return state, path

    def _resolve_windows(self, key: str, parts: list[str]):
        current = self.root
        prefixes: list[str] = []
        for i, component in enumerate(parts):
            prefixes.append(component)
            prefix_key = "/".join(prefixes).casefold()
            last = i == len(parts) - 1
            cached = self.prefix_cache.get(prefix_key)
            if cached is not None:
                self.windows_component_cache_hits += 1
                state, candidate, is_dir, is_file = cached
                if state != "found": return self._remember(key, state)
                if (last and not is_file) or (not last and not is_dir): return self._remember(key, "missing")
                current = candidate
                continue
            candidate = current / component
            self.windows_component_checks += 1
            try: info = candidate.lstat()
            except (FileNotFoundError, NotADirectoryError):
                self.prefix_cache[prefix_key] = ("missing", None, False, False); return self._remember(key, "missing")
            except OSError:
                self.prefix_cache[prefix_key] = ("unknown", None, False, False); return self._remember(key, "unknown")
            if stat.S_ISLNK(info.st_mode):
                self.prefix_cache[prefix_key] = ("unknown", None, False, False); return self._remember(key, "unknown")
            is_dir, is_file = stat.S_ISDIR(info.st_mode), stat.S_ISREG(info.st_mode)
            if (last and not is_file) or (not last and not is_dir):
                self.prefix_cache[prefix_key] = ("missing", None, is_dir, is_file); return self._remember(key, "missing")
            self.prefix_cache[prefix_key] = ("found", candidate, is_dir, is_file)
            current = candidate
        return self._remember(key, "found", current)

    def _directory_entries(self, current: Path, relative_key: str):
        cached = self.directory_cache.get(relative_key)
        if cached is not None:
            self.cache_hits += 1; return cached, None
        values: dict[str, list[tuple[str, bool, bool | None, bool | None]]] = {}
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    self.directory_entries_checked += 1
                    try:
                        symlink = entry.is_symlink()
                        is_dir = entry.is_dir(follow_symlinks=False) if not symlink else False
                        is_file = entry.is_file(follow_symlinks=False) if not symlink else False
                    except OSError: symlink, is_dir, is_file = False, None, None
                    values.setdefault(entry.name.casefold(), []).append((entry.name, symlink, is_dir, is_file))
        except (FileNotFoundError, NotADirectoryError): return {}, "missing"
        except OSError: return {}, "unknown"
        self.directories_enumerated += 1
        self.directory_cache[relative_key] = values
        return values, None

    def _resolve_case_sensitive(self, key: str, parts: list[str]):
        current = self.root; relative_parts: list[str] = []
        for i, component in enumerate(parts):
            entries, error = self._directory_entries(current, "/".join(relative_parts).casefold())
            if error: return self._remember(key, error)
            matches = entries.get(component.casefold(), [])
            if not matches: return self._remember(key, "missing")
            if len(matches) > 1: return self._remember(key, "ambiguous")
            actual, symlink, is_dir, is_file = matches[0]
            if symlink or is_dir is None or is_file is None: return self._remember(key, "unknown")
            last = i == len(parts) - 1
            if (last and not is_file) or (not last and not is_dir): return self._remember(key, "missing")
            current = current / actual; relative_parts.append(actual)
        return self._remember(key, "found", current)

    def _resolve(self, target: str):
        normalized = _safe_relative(str(target or "").replace("\\", "/"))
        if not normalized: return "missing", None
        key = normalized.casefold()
        cached = self.path_cache.get(key)
        if cached is not None:
            self.cache_hits += 1; return cached
        self.lookup_count += 1
        if self.inventory_complete:
            rows = self.inventory_by_path.get(key, [])
            if not rows:
                uncertain_prefix = any(
                    not prefix or key == prefix or key.startswith(prefix.rstrip("/") + "/")
                    for prefix in self.inventory_unknown_prefixes
                )
                return self._remember(key, "unknown" if uncertain_prefix else "missing")
            if len(rows) > 1:
                return self._remember(key, "ambiguous")
            return self._remember(key, "found", self.root.joinpath(*rows[0]["relativePath"].split("/")))
        parts = normalized.split("/")
        return self._resolve_windows(key, parts) if os.name == "nt" else self._resolve_case_sensitive(key, parts)

    def __contains__(self, target: object) -> bool: return self._resolve(str(target or ""))[0] == "found"
    def get(self, target: str, default: Any = None):
        state, path = self._resolve(target); return path if state == "found" else default
    def __len__(self): return len(self.path_cache)
    def metrics(self):
        return {"targetPathLookups": self.lookup_count, "targetPathCacheHits": self.cache_hits,
                "directoriesEnumerated": self.directories_enumerated,
                "directoryEntriesChecked": self.directory_entries_checked,
                "windowsPathComponentsChecked": self.windows_component_checks,
                "windowsComponentCacheHits": self.windows_component_cache_hits,
                "targetPathUnknownCount": len(self.unknown),
                "targetPathAmbiguousCount": len(self.ambiguous),
                "inventoryScanFinished": self.inventory_complete,
                "fullInventoryComplete": bool(
                    self.inventory_complete and not self.inventory_unknown_entries
                    and not self.inventory_unknown_prefixes
                    and not self.inventory_symlinks_skipped
                    and not self.inventory_reparse_points_skipped
                ),
                "installedFileCount": len(self.inventory_files),
                "installedFileBytes": self.inventory_total_bytes,
                "inventoryUnknownEntries": self.inventory_unknown_entries,
                "inventoryUnknownPrefixCount": len(self.inventory_unknown_prefixes),
                "inventoryUnknownPrefixSamples": self.inventory_unknown_prefixes[:30],
                "inventorySymlinksSkipped": self.inventory_symlinks_skipped,
                "inventoryReparsePointsSkipped": self.inventory_reparse_points_skipped}


def _installed_folder_index(mod_dir: Path,
                            progress_callback: Callable[[dict[str, Any]], None] | None = None):
    resolver = _InstalledFolderPathResolver(mod_dir)
    resolver.build_inventory(progress_callback=progress_callback)
    return resolver, resolver.ambiguous


def _file_sha256(path: Path, cache: dict[str, str]) -> str:
    key = str(path.resolve()); cached = cache.get(key)
    if cached is not None: return cached
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""): digest.update(block)
    value = digest.hexdigest(); cache[key] = value; return value


def _read_stream_block(stream: Any, block_size: int) -> bytes:
    """Read up to one full block, tolerating short reads from subprocess pipes."""
    parts: list[bytes] = []
    remaining = block_size
    while remaining:
        part = stream.read(remaining)
        if not part:
            break
        parts.append(part)
        remaining -= len(part)
    return b"".join(parts)


def _installed_file_crc32(path: Path, cache: dict[tuple[Any, ...], int],
                          metrics: dict[str, int] | None = None) -> int:
    """Return a cached CRC32 for an installed file, keyed by its stat identity."""
    stat_result = path.stat()
    cache_key = (str(path), int(stat_result.st_size),
                 int(getattr(stat_result, "st_mtime_ns", int(stat_result.st_mtime * 1_000_000_000))),
                 int(getattr(stat_result, "st_ino", 0)),
                 int(getattr(stat_result, "st_ctime_ns", int(stat_result.st_ctime * 1_000_000_000))))
    cached = cache.get(cache_key)
    if cached is not None:
        if metrics is not None:
            metrics["installedCrc32CacheHits"] = metrics.get("installedCrc32CacheHits", 0) + 1
        return cached
    value = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value = zlib.crc32(block, value)
    value &= 0xFFFFFFFF
    cache[cache_key] = value
    if metrics is not None:
        metrics["installedCrc32Reads"] = metrics.get("installedCrc32Reads", 0) + 1
    return value


def _archive_member_compare_cache_key(member: str, installed_path: Path) -> tuple[Any, ...]:
    """Return the content-comparison cache key for one installed-file identity."""
    path = Path(installed_path).resolve(strict=True)
    stat_result = path.stat()
    return (str(member).casefold(), str(path), int(stat_result.st_size),
            int(getattr(stat_result, "st_mtime_ns", int(stat_result.st_mtime * 1_000_000_000))),
            int(getattr(stat_result, "st_ino", 0)),
            int(getattr(stat_result, "st_ctime_ns", int(stat_result.st_ctime * 1_000_000_000))))


def _archive_member_crc32_prefilter(archive: _ArchiveReader, member: str, installed_path: Path,
                                    cache: dict[tuple[Any, ...], bool],
                                    metrics: dict[str, int] | None = None,
                                    trace_callback: Callable[[dict[str, Any]], None] | None = None,
                                    target: str = "",
                                    installed_crc_cache: dict[tuple[Any, ...], int] | None = None
                                    ) -> bool | None:
    """Return False only when CRC proves a mismatch; True/None remain candidates.

    The caller decides whether phase 3 is needed: byte comparison is allowed
    only when at least two candidates remain after CRC32. A single CRC-unique
    candidate skips phase 3 and is reported as CRC-only evidence, not as a
    byte-confirmed identity.
    """
    archive_crc32 = archive._member_crc32_cache.get(str(member).casefold())
    if archive_crc32 is None:
        return None
    cache_key = _archive_member_compare_cache_key(member, installed_path)
    cached = cache.get(cache_key)
    if cached is not None:
        if metrics is not None:
            metrics["cacheHits"] = metrics.get("cacheHits", 0) + 1
        return bool(cached)
    crc_cache = installed_crc_cache if installed_crc_cache is not None else {}
    installed_crc32 = _installed_file_crc32(Path(installed_path), crc_cache, metrics)
    if metrics is not None:
        metrics["crc32PrefilterChecks"] = metrics.get("crc32PrefilterChecks", 0) + 1
    if installed_crc32 == archive_crc32:
        return True
    cache[cache_key] = False
    if metrics is not None:
        metrics["crc32PrefilterRejects"] = metrics.get("crc32PrefilterRejects", 0) + 1
        metrics["contentMismatches"] = metrics.get("contentMismatches", 0) + 1
        metrics["earlyMismatches"] = metrics.get("earlyMismatches", 0) + 1
    _trace_emit(trace_callback, "fomod_simulation_crc32_prefilter", target=target,
                archiveMember=member, archiveCrc32=f"{archive_crc32:08x}",
                installedCrc32=f"{installed_crc32:08x}",
                sameBytes=False, method="crc32_negative_filter_only")
    return False


def _archive_member_matches_file(archive: _ArchiveReader, member: str, installed_path: Path,
                                 cache: dict[tuple[Any, ...], bool], metrics: dict[str, int] | None = None,
                                 trace_callback: Callable[[dict[str, Any]], None] | None = None,
                                 target: str = "",
                                 installed_crc_cache: dict[tuple[Any, ...], int] | None = None,
                                 preloaded_member_path: Path | None = None,
                                 skip_crc_prefilter: bool = False) -> bool:
    """Compare decompressed archive bytes with an installed file, without hashing.

    Size and path checks are performed by the caller first. Archive CRC32 is
    only a negative prefilter: a mismatch rejects immediately, while a match
    still reaches this direct comparison. Chunk equality uses Python's C-level
    bytes comparison and stops at the first differing block; it has no digest
    collision risk.
    """
    path = Path(installed_path).resolve(strict=True)
    cache_key = _archive_member_compare_cache_key(member, path)
    cached = cache.get(cache_key)
    if cached is not None:
        if metrics is not None:
            metrics["cacheHits"] = metrics.get("cacheHits", 0) + 1
        return cached

    if not skip_crc_prefilter:
        crc_result = _archive_member_crc32_prefilter(
            archive, member, path, cache, metrics, trace_callback, target,
            installed_crc_cache=installed_crc_cache,
        )
        if crc_result is False:
            return False

    block_size = 1024 * 1024
    progress_interval = 64 * 1024 * 1024
    next_progress = progress_interval
    compared = 0
    equal = True
    if preloaded_member_path is not None:
        preloaded_path = Path(preloaded_member_path).resolve(strict=True)
        with preloaded_path.open("rb") as source, path.open("rb") as installed_stream:
            while True:
                source_block = _read_stream_block(source, block_size)
                target_block = _read_stream_block(installed_stream, block_size)
                compared += min(len(source_block), len(target_block))
                if trace_callback is not None and compared >= next_progress:
                    _trace_emit(trace_callback, "fomod_simulation_content_progress", target=target,
                                archiveMember=member, bytesCompared=compared, blockSize=block_size)
                    next_progress = ((compared // progress_interval) + 1) * progress_interval
                if source_block != target_block or len(source_block) != len(target_block):
                    equal = False
                    break
                if not source_block:
                    break
    elif archive._is_zip_archive:
        shared_zip = archive._shared_zip
        zip_context = zipfile.ZipFile(archive.path, "r") if shared_zip is None else nullcontext(shared_zip)
        with zip_context as zip_file, zip_file.open(member, "r") as source, path.open("rb") as installed_stream:
            while True:
                source_block = _read_stream_block(source, block_size)
                target_block = _read_stream_block(installed_stream, block_size)
                compared += min(len(source_block), len(target_block))
                if trace_callback is not None and compared >= next_progress:
                    _trace_emit(trace_callback, "fomod_simulation_content_progress", target=target,
                                archiveMember=member, bytesCompared=compared, blockSize=block_size)
                    next_progress = ((compared // progress_interval) + 1) * progress_interval
                if source_block != target_block:
                    equal = False
                    break
                if not source_block:
                    break
                if len(source_block) != len(target_block):
                    equal = False
                    break
    else:
        command = archive._reader_command(member)
        from .vortex_files import _archive_subprocess_kwargs
        if metrics is not None:
            metrics["archiveMemberProcesses"] = metrics.get("archiveMemberProcesses", 0) + 1
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   **_archive_subprocess_kwargs())
        assert process.stdout is not None
        try:
            with path.open("rb") as installed_stream:
                while True:
                    source_block = _read_stream_block(process.stdout, block_size)
                    target_block = _read_stream_block(installed_stream, block_size)
                    compared += min(len(source_block), len(target_block))
                    if trace_callback is not None and compared >= next_progress:
                        _trace_emit(trace_callback, "fomod_simulation_content_progress", target=target,
                                    archiveMember=member, bytesCompared=compared, blockSize=block_size)
                        next_progress = ((compared // progress_interval) + 1) * progress_interval
                    if source_block != target_block or len(source_block) != len(target_block):
                        equal = False
                        break
                    if not source_block:
                        break
            if not equal and process.poll() is None:
                process.kill()
            _stdout, _stderr = process.communicate(timeout=600)
            if equal and process.returncode != 0:
                raise RuntimeError(f"Archive reader failed while comparing {member}")
        except Exception:
            if process.poll() is None:
                process.kill()
            process.communicate()
            raise

    cache[cache_key] = equal
    if metrics is not None:
        metrics["comparisons"] = metrics.get("comparisons", 0) + 1
        metrics["bytesCompared"] = metrics.get("bytesCompared", 0) + compared
        metrics["exactMatches"] = metrics.get("exactMatches", 0) + int(equal)
        metrics["contentMismatches"] = metrics.get("contentMismatches", 0) + int(not equal)
        metrics["byteContentMismatches"] = metrics.get("byteContentMismatches", 0) + int(not equal)
        if not equal:
            metrics["earlyMismatches"] = metrics.get("earlyMismatches", 0) + 1
    _trace_emit(trace_callback, "fomod_simulation_content_check", target=target,
                archiveMember=member, bytesCompared=compared, sameBytes=equal,
                method="streamed_byte_comparison")
    return equal


def _resolve_fomod_package_candidates(plugin_data, group_type, installed_files, ambiguous_installed_files,
                                      archive, installed_hash_cache, *, trace_callback=None,
                                      step_name="", group_name="", externally_contested_targets=None):
    """Four phases: package path membership; shared-target size; SHA-256; diagnostics."""
    external = {str(x).replace("\\", "/").strip("/").casefold() for x in (externally_contested_targets or set())}
    phase1_candidates, phase1_unknown, unsupported, package_results = [], [], [], {}
    phase1_checked = phase2_targets = phase2_sizes = phase3_targets = phase3_hashes = 0
    phase2_matches = phase2_mismatches = phase3_matches = phase3_mismatches = phase3_errors = 0
    phase4_unresolved_targets = 0
    for row in plugin_data:
        name = str(row.get("name") or "")
        files = [x for x in row.get("files", []) if isinstance(x, dict) and x.get("member") and x.get("target")]
        bad = [x for x in row.get("files", []) if isinstance(x, dict) and x.get("unsupported")]
        result = {"name": name, "files": files, "unsupported": bool(row.get("unsupported") or bad),
                  "outputFileCount": len(files), "outputPathsPresent": 0,
                  "pathMissing": [], "pathAmbiguous": [], "pathUnknown": [], "externallyContestedTargets": [],
                  "uniqueEvidenceTargets": [], "resolvedSharedTargets": [], "unresolvedSharedTargets": [],
                  "mismatchedSharedTargets": [], "phase2SizeMatches": 0,
                  "phase2SizeMismatches": 0, "phase2SizeUnavailable": 0,
                  "phase3HashMatches": 0, "phase3HashMismatches": 0,
                  "phase3HashReadErrors": 0, "phase4Reasons": []}
        package_results[name] = result
        phase1_checked += 1
        if result["unsupported"] or not files:
            unsupported.append(name)
            _trace_emit(trace_callback, "fomod_package_candidate", step=step_name, group=group_name,
                        option=name, phase=1, state="not_evaluable",
                        reason="unsupported_file_mapping" if result["unsupported"] else "no_mapped_output_files")
            continue
        for item in files:
            target = str(item.get("target") or "").replace("\\", "/").strip("/"); key = target.casefold()
            if key in external: result["externallyContestedTargets"].append(target)
            exists = key in installed_files
            if key in ambiguous_installed_files:
                result["pathAmbiguous"].append(target)
                result["phase4Reasons"].append("installed_target_case_ambiguous")
            elif key in installed_files.unknown:
                result["pathUnknown"].append(target)
                result["phase4Reasons"].append("installed_target_unreadable_or_unverified")
            elif not exists:
                result["pathMissing"].append(target)
                result["phase4Reasons"].append("declared_output_path_missing")
            else:
                result["outputPathsPresent"] += 1
        if result["pathMissing"]:
            _trace_emit(trace_callback, "fomod_package_candidate", step=step_name, group=group_name,
                        option=name, phase=1, state="rejected", reason="output_path_missing",
                        missingTargets=result["pathMissing"][:20], ambiguousTargets=result["pathAmbiguous"][:20],
                        unknownTargets=result["pathUnknown"][:20]); continue
        if result["pathAmbiguous"] or result["pathUnknown"]:
            phase1_unknown.append(name)
            _trace_emit(trace_callback, "fomod_package_candidate", step=step_name, group=group_name,
                        option=name, phase=1, state="unknown", reason="installed_output_path_unverified",
                        ambiguousTargets=result["pathAmbiguous"][:20], unknownTargets=result["pathUnknown"][:20]); continue
        phase1_candidates.append(result)
        _trace_emit(trace_callback, "fomod_package_candidate", step=step_name, group=group_name,
                    option=name, phase=1, state="survived", outputFileCount=len(files), reason="all_package_outputs_exist")
    rejected = sum(1 for x in package_results.values() if x["pathMissing"])
    _trace_emit(trace_callback, "fomod_package_phase", step=step_name, group=group_name, phase=1,
                method="complete_package_output_path_membership", candidateCount=len(phase1_candidates),
                rejectedCount=rejected, unverifiedCount=len(phase1_unknown), unsupportedCount=len(unsupported))

    def metrics():
        return {"phase1CheckedPackages": phase1_checked,
                "phase1RejectedPackages": rejected,
                "phase1UnverifiedPackages": len(phase1_unknown),
                "phase1UnsupportedPackages": len(unsupported),
                "phase2SharedTargets": phase2_targets,
                "phase2SizeComparisons": phase2_sizes,
                "phase2SizeMatches": phase2_matches,
                "phase2SizeMismatches": phase2_mismatches,
                "phase3HashTargets": phase3_targets,
                "phase3HashComparisons": phase3_hashes,
                "phase3HashMatches": phase3_matches,
                "phase3HashMismatches": phase3_mismatches,
                "phase3HashReadErrors": phase3_errors,
                "phase4UnresolvedTargets": phase4_unresolved_targets}
    def pack(selected, unresolved, resolved, resolved_by, shared):
        package_summaries = []
        for item in package_results.values():
            # Keep the detailed evidence deterministic and free of duplicate
            # target entries when Phase 3 and the final Phase 4 pass both
            # describe the same unresolved target.
            for field in ("uniqueEvidenceTargets", "resolvedSharedTargets",
                          "unresolvedSharedTargets", "mismatchedSharedTargets",
                          "externallyContestedTargets", "phase4Reasons"):
                item[field] = list(dict.fromkeys(item[field]))
            package_summaries.append({
                "name": item["name"],
                "outputFileCount": item["outputFileCount"],
                "outputPathsPresent": item["outputPathsPresent"],
                "missingPathCount": len(item["pathMissing"]),
                "ambiguousPathCount": len(item["pathAmbiguous"]),
                "unknownPathCount": len(item["pathUnknown"]),
                "externallyContestedTargetCount": len(item["externallyContestedTargets"]),
                "uniqueEvidenceTargetCount": len(item["uniqueEvidenceTargets"]),
                "resolvedSharedTargetCount": len(item["resolvedSharedTargets"]),
                "unresolvedSharedTargetCount": len(item["unresolvedSharedTargets"]),
                "sizeMatches": item["phase2SizeMatches"],
                "sizeMismatches": item["phase2SizeMismatches"],
                "sizeUnavailable": item["phase2SizeUnavailable"],
                "hashMatches": item["phase3HashMatches"],
                "hashMismatches": item["phase3HashMismatches"],
                "hashReadErrors": item["phase3HashReadErrors"],
                "phase4Reasons": list(dict.fromkeys(item["phase4Reasons"])),
            })
        return {"phase1Candidates": [x["name"] for x in phase1_candidates],
                "phase1UnknownOptions": list(phase1_unknown), "candidateOptions": [x["name"] for x in phase1_candidates],
                "selectedOptions": list(selected), "unresolvedOptions": list(unresolved),
                "externalOnlyOptions": [x["name"] for x in phase1_candidates if x["externallyContestedTargets"]
                    and not x["uniqueEvidenceTargets"] and not any(v.get("option")==x["name"] for v in shared.values())],
                "resolved": bool(resolved), "resolvedBy": resolved_by,
                "packageSummaries": package_summaries,
                "packageResults": package_results,
                "sharedTargetResults": shared, "phaseMetrics": metrics()}

    if phase1_unknown or unsupported:
        for phase in (2,3):
            _trace_emit(trace_callback, "fomod_package_phase_skipped", step=step_name, group=group_name,
                        phase=phase, reason="phase_1_contains_unverified_or_unmapped_package")
        unresolved = list(dict.fromkeys(phase1_unknown + unsupported))
        for option in unresolved:
            if option in package_results:
                reasons = package_results[option]["phase4Reasons"]
                if package_results[option]["unsupported"]:
                    reasons.append("package_contains_unmapped_or_unsupported_descriptor")
                elif not package_results[option]["files"]:
                    reasons.append("package_has_no_mapped_output_files")
        phase4_unresolved_targets += sum(
            len(x["pathAmbiguous"]) + len(x["pathUnknown"]) for x in package_results.values()
        )
        _trace_emit(trace_callback, "fomod_package_phase", step=step_name, group=group_name, phase=4,
                    method="diagnostic", state="unresolved", unresolvedOptions=unresolved,
                    reason="phase_1_package_set_incomplete_or_unverified")
        return pack([], unresolved, False, None, {})

    if len(phase1_candidates) == 1:
        package = phase1_candidates[0]
        package["uniqueEvidenceTargets"] = [x["target"] for x in package["files"]
            if str(x["target"]).replace("\\", "/").strip("/").casefold() not in external]
        if package["uniqueEvidenceTargets"]:
            for phase in (2,3):
                _trace_emit(trace_callback, "fomod_package_phase_skipped", step=step_name, group=group_name,
                            phase=phase, reason="one_package_survived_phase_1")
            _trace_emit(trace_callback, "fomod_package_resolution_finished", step=step_name, group=group_name,
                        resolvedBy="phase_1_path_membership", state="resolved", selectedOptions=[package["name"]])
            return pack([package["name"]], [], True, "phase_1_path_membership", {})

    if not phase1_candidates:
        for phase in (2,3):
            _trace_emit(trace_callback, "fomod_package_phase_skipped", step=step_name, group=group_name,
                        phase=phase, reason="no_package_survived_phase_1")
        _trace_emit(trace_callback, "fomod_package_resolution_finished", step=step_name, group=group_name,
                    resolvedBy="phase_1_path_membership", state="resolved", selectedOptions=[])
        return pack([], [], True, "phase_1_path_membership", {})

    owners_by_target: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for package in phase1_candidates:
        for item in package["files"]:
            key = str(item["target"]).replace("\\", "/").strip("/").casefold()
            owners_by_target.setdefault(key, []).append((package, item))
    shared_targets = {k:v for k,v in owners_by_target.items() if len({x[0]["name"] for x in v}) > 1}
    for target, owners in owners_by_target.items():
        if len({x[0]["name"] for x in owners}) == 1 and target not in external:
            owners[0][0]["uniqueEvidenceTargets"].append(owners[0][1]["target"])

    shared_results, resolved_shared = {}, {}
    for target, owners in shared_targets.items():
        option_names = sorted({x[0]["name"] for x in owners})
        for package, _item in owners:
            package["phase4Reasons"].append("shared_output_target_requires_content_comparison")
        if target in external:
            shared_results[target] = {"state":"externally_contested", "options":option_names}
            for package, _item in owners: package["unresolvedSharedTargets"].append(target)
            _trace_emit(trace_callback, "fomod_package_target_unresolved", step=step_name, group=group_name,
                        target=target, phase=4, reason="required_or_other_group_may_write_target", options=option_names)
            continue
        installed = installed_files.get(target)
        if installed is None:
            shared_results[target] = {"state":"installed_path_unverified", "options":option_names}
            for package,_item in owners: package["unresolvedSharedTargets"].append(target)
            continue
        try: actual_size = installed.stat().st_size
        except OSError as exc:
            shared_results[target] = {"state":"installed_stat_error", "options":option_names}
            _trace_emit(trace_callback, "fomod_package_target_unresolved", step=step_name, group=group_name,
                        target=target, phase=4, reason="installed_file_stat_failed", errorType=type(exc).__name__)
            continue
        phase2_targets += 1
        size_matches, size_rows = [], []
        for package, item in owners:
            phase2_sizes += 1
            expected = int(item.get("size", -1))
            if expected < 0 or expected == actual_size:
                size_matches.append((package,item))
                if expected < 0:
                    package["phase2SizeUnavailable"] += 1
                else:
                    package["phase2SizeMatches"] += 1
                    phase2_matches += 1
                size_rows.append({"option":package["name"], "archiveMember":item.get("member"),
                                  "expectedSize":None if expected<0 else expected,
                                  "actualSize":actual_size, "result":"size_unavailable" if expected<0 else "size_match"})
            else:
                package["phase2SizeMismatches"] += 1
                phase2_mismatches += 1
                package["mismatchedSharedTargets"].append(target)
                package["phase4Reasons"].append("shared_target_uncompressed_size_mismatch")
                size_rows.append({"option":package["name"], "archiveMember":item.get("member"),
                                  "expectedSize":expected, "actualSize":actual_size,
                                  "result":"size_mismatch"})
        _trace_emit(trace_callback, "fomod_package_target_phase2", step=step_name, group=group_name,
                    target=target, actualSizeBytes=actual_size, candidateCount=len(size_matches), candidates=size_rows)
        size_option_names = sorted({package["name"] for package, _item in size_matches})
        if len(size_option_names) == 1 and size_matches and all(int(item.get("size", -1)) >= 0
                                                                  for _package, item in size_matches):
            option_name = size_option_names[0]
            package = next(package for package, _item in size_matches if package["name"] == option_name)
            resolved_shared[target]=option_name
            package["resolvedSharedTargets"].append(target)
            shared_results[target]={"state":"resolved_by_size", "option":option_name}
            _trace_emit(trace_callback,"fomod_package_target_resolved",step=step_name,group=group_name,
                        target=target,phase=2,option=option_name,method="uncompressed_size")
            continue
        if not size_matches:
            shared_results[target]={"state":"no_size_match","options":[]}
            _trace_emit(trace_callback,"fomod_package_target_unresolved",step=step_name,group=group_name,
                        target=target,phase=4,reason="no_source_has_installed_uncompressed_size",options=option_names)
            continue
        phase3_targets += 1
        try:
            installed_digest = _file_sha256(installed, installed_hash_cache)
        except OSError as exc:
            shared_results[target] = {"state": "installed_sha256_read_error", "options": option_names,
                                      "errorType": type(exc).__name__}
            for package, _item in owners:
                package["phase4Reasons"].append("installed_file_sha256_read_error")
            _trace_emit(trace_callback, "fomod_package_target_unresolved", step=step_name, group=group_name,
                        target=target, phase=4, reason="installed_file_sha256_read_failed",
                        errorType=type(exc).__name__, options=option_names)
            continue
        hash_matches, hash_rows, hash_read_error_options = [], [], []
        for package,item in size_matches:
            phase3_hashes += 1
            try:
                source_digest = archive.member_sha256(str(item["member"]))
                matches = source_digest == installed_digest
                hash_rows.append({"option":package["name"],"member":item["member"],"sha256":source_digest,
                                  "result":"hash_match" if matches else "hash_mismatch"})
                if matches:
                    hash_matches.append((package,item))
                    package["phase3HashMatches"] += 1
                    phase3_matches += 1
                else:
                    package["phase3HashMismatches"] += 1
                    phase3_mismatches += 1
                    package["mismatchedSharedTargets"].append(target)
                    package["phase4Reasons"].append("shared_target_sha256_mismatch")
            except (OSError,RuntimeError,subprocess.SubprocessError) as exc:
                package["phase3HashReadErrors"] += 1
                phase3_errors += 1
                package["phase4Reasons"].append("archive_member_sha256_read_error")
                hash_read_error_options.append(package["name"])
                hash_rows.append({"option":package["name"],"member":item.get("member"),
                                  "result":"hash_read_error","errorType":type(exc).__name__})
        _trace_emit(trace_callback,"fomod_package_target_phase3",step=step_name,group=group_name,
                    target=target,installedSha256=installed_digest,candidateCount=len(hash_matches),candidates=hash_rows)
        if hash_read_error_options:
            # A unique positive hash match is not conclusive while another
            # same-size package candidate could not be read and compared.
            # Keep that candidate as a possible competitor rather than
            # converting an I/O failure into a false unique selection.
            shared_results[target] = {"state": "hash_read_error",
                                      "options": sorted({p["name"] for p, _item in size_matches}),
                                      "matchingOptions": sorted({p["name"] for p, _item in hash_matches}),
                                      "readErrorOptions": sorted(set(hash_read_error_options))}
            _trace_emit(trace_callback, "fomod_package_target_unresolved", step=step_name, group=group_name,
                        target=target, phase=4, reason="one_or_more_archive_member_hashes_unavailable",
                        matchingOptions=shared_results[target]["matchingOptions"],
                        readErrorOptions=shared_results[target]["readErrorOptions"])
        else:
            hash_option_names = sorted({package["name"] for package, _item in hash_matches})
            if len(hash_option_names) == 1:
                # Multiple descriptors inside one option can legitimately map
                # to the same installed target. Ambiguity is between options,
                # not between source descriptors belonging to one option.
                option_name = hash_option_names[0]
                package = next(package for package, _item in hash_matches if package["name"] == option_name)
                resolved_shared[target] = option_name
                package["resolvedSharedTargets"].append(target)
                shared_results[target] = {"state": "resolved_by_hash", "option": option_name,
                                          "matchingDescriptorCount": len(hash_matches)}
                _trace_emit(trace_callback, "fomod_package_target_resolved", step=step_name, group=group_name,
                            target=target, phase=3, option=option_name, method="sha256")
            elif len(hash_option_names) > 1:
                shared_results[target] = {"state": "identical_content_ambiguous", "options": hash_option_names}
                for package, _item in hash_matches:
                    package["unresolvedSharedTargets"].append(target)
                _trace_emit(trace_callback, "fomod_package_target_unresolved", step=step_name, group=group_name,
                            target=target, phase=4, reason="multiple_packages_have_identical_sha256",
                            options=hash_option_names)
            else:
                shared_results[target] = {"state": "no_hash_match", "options": option_names}
                _trace_emit(trace_callback, "fomod_package_target_unresolved", step=step_name, group=group_name,
                            target=target, phase=4, reason="no_source_hash_matches_installed_file", options=option_names)


    unique_names=[p["name"] for p in phase1_candidates if p["uniqueEvidenceTargets"]]
    shared_winners=sorted(set(resolved_shared.values()))
    unresolved_targets=[target for target,value in shared_results.items()
                        if value.get("state") not in {"resolved_by_size","resolved_by_hash"}]
    phase4_unresolved_targets += len(unresolved_targets)
    for target in unresolved_targets:
        state = str(shared_results[target].get("state") or "unknown")
        for package, _item in owners_by_target.get(target, []):
            package["unresolvedSharedTargets"].append(target)
            package["phase4Reasons"].append(state)
    # Identical bytes across alternatives and externally supplied required /
    # cross-group outputs are neutral evidence. They cannot identify an option,
    # but must not veto a package that is uniquely identified by other files.
    # A missing/stat-failed/unmatched target remains a blocker because the
    # installed package may be incomplete or overwritten.
    neutral_target_states = {"identical_content_ambiguous", "externally_contested"}
    blocking_unresolved_targets = [
        target for target in unresolved_targets
        if str(shared_results[target].get("state") or "unknown") not in neutral_target_states
    ]
    case=str(group_type or "SelectAny").casefold()
    selected, unresolved=[],[]
    if case in {"selectexactlyone","selectatmostone"}:
        evidence=list(dict.fromkeys(unique_names+shared_winners))
        if len(evidence)==1 and not blocking_unresolved_targets:
            selected=evidence
        else:
            # An empty evidence set is not proof of an empty SelectAtMostOne
            # choice while one or more complete option packages remain
            # present. No candidates at all are handled earlier as a proven
            # empty selection; surviving but non-discriminating packages stay
            # Unknown.
            unresolved=[p["name"] for p in phase1_candidates if p["name"] not in evidence] or [p["name"] for p in phase1_candidates]
    else:
        for package in phase1_candidates:
            name=package["name"]
            if package["uniqueEvidenceTargets"] or name in shared_winners: selected.append(name)
            else: unresolved.append(name)
    resolved=not unresolved and not blocking_unresolved_targets
    _trace_emit(trace_callback,"fomod_package_phase",step=step_name,group=group_name,phase=4,
                method="diagnostic",state="resolved" if resolved else "unresolved",
                phase1Candidates=[p["name"] for p in phase1_candidates],selectedOptions=selected,
                unresolvedOptions=unresolved,unresolvedTargets=unresolved_targets,
                blockingUnresolvedTargets=blocking_unresolved_targets,
                neutralUnresolvedTargets=[target for target in unresolved_targets if target not in blocking_unresolved_targets])
    return pack(selected, unresolved, resolved,
                "phase_2_size_and_phase_3_sha256" if shared_targets else "phase_1_path_membership", shared_results)


_FOMOD_PLUGIN_TYPES = ("required", "recommended", "optional", "couldbeusable", "notusable")


def _ordered_fomod_children(parent: ET.Element | None, name: str) -> list[ET.Element]:
    """Return children in the presentation order used by the MO2 XML installer."""
    values = _children(parent, name)
    if parent is None:
        return values
    order = str(parent.attrib.get("order") or "Ascending").strip().casefold()
    if order == "ascending":
        return sorted(values, key=lambda node: str(node.attrib.get("name") or "").casefold())
    if order == "descending":
        return sorted(values, key=lambda node: str(node.attrib.get("name") or "").casefold(), reverse=True)
    # Explicit, and unrecognized values, preserve XML order. Unknown order is
    # later surfaced as a model warning rather than silently re-sorting.
    return values


def groups_in_fomod_plus_order(groups_node: ET.Element | None) -> list[ET.Element]:
    """Return groups the way FOMOD Plus numbers them.

    FOMOD Plus restores choices by position, not by name. It keeps the XML
    order unless the archive explicitly asks for a sorted one.
    """
    groups = _children(groups_node, "group")
    order = "" if groups_node is None else str(groups_node.attrib.get("order") or "")
    if order in {"Ascending", "Descending"}:
        groups.sort(key=lambda node: str(node.attrib.get("name") or "").encode("utf-8"),
                    reverse=order == "Descending")
    return groups


def fomod_plus_wizard_layout(root: ET.Element) -> list[dict[str, Any]]:
    """Describe all steps and groups in the positions FOMOD Plus counts.

    ``selections`` are sorted by name for comparison, so writing a native MO2
    record from them needs this layout. ``stepName``/``groupName`` are the names
    used in ``selections``, where empty headings are numbered.
    """
    steps_node = _child(root, "installSteps")
    step_names = {id(step): str(step.attrib.get("name") or f"Step {index + 1}").strip()
                  for index, step in enumerate(_ordered_fomod_children(steps_node, "installStep"))}
    layout: list[dict[str, Any]] = []
    for step in _children(steps_node, "installStep"):
        groups_node = _child(step, "optionalFileGroups")
        group_names = {id(group): str(group.attrib.get("name") or f"Group {index + 1}").strip()
                       for index, group in enumerate(_ordered_fomod_children(groups_node, "group"))}
        layout.append({
            "name": str(step.attrib.get("name") or "").strip(), "stepName": step_names[id(step)],
            "groups": [{"name": str(group.attrib.get("name") or "").strip(), "groupName": group_names[id(group)]}
                       for group in groups_in_fomod_plus_order(groups_node)],
        })
    return layout


def _plugin_type_domain(plugin: ET.Element, flags: dict[str, str], unknown_flags: set[str],
                        runtime_context: dict[str, Any] | None,
                        condition_counter: list[int] | None = None) -> tuple[list[str], bool]:
    resolved, error = _resolve_plugin_type(plugin, flags, unknown_flags,
                                           condition_counter=condition_counter,
                                           runtime_context=runtime_context)
    if error is None and resolved:
        return [resolved], False
    descriptor = _child(plugin, "typeDescriptor")
    conditional = _child(descriptor, "dependencyType")
    values: list[str] = []
    for pattern in _children(_child(conditional, "patterns"), "pattern"):
        type_node = _child(pattern, "type")
        value = str((type_node.attrib.get("name") if type_node is not None else "") or "").strip().casefold()
        if value in _FOMOD_PLUGIN_TYPES and value not in values:
            values.append(value)
    default_node = _child(conditional, "defaultType")
    if default_node is not None:
        nested = _child(default_node, "type")
        value_node = nested if nested is not None else default_node
        value = str(value_node.attrib.get("name") or "").strip().casefold()
        if value in _FOMOD_PLUGIN_TYPES and value not in values:
            values.append(value)
    if not values:
        values = ["optional", "required", "notusable"]
    return values, True


def _plugin_state_variants(plugin: ET.Element, flags: dict[str, str],
                           runtime_context: dict[str, Any] | None,
                           condition_counter: list[int] | None = None
                           ) -> list[tuple[bool, str, bool]]:
    """Possible (usable, type, uncertain) states at the point MO2 evaluates a plugin.

    Recommended and Optional have the same selection constraints and install
    effects; Recommended changes only the initial UI preselection. Do not fork
    the reconstruction search into duplicate worlds for that presentation-only
    difference. Required, NotUsable and CouldBeUsable remain distinct.
    """
    dependencies = _child(plugin, "dependencies")
    if dependencies is not None and condition_counter is not None:
        condition_counter[0] += 1
    dep_state = _evaluate_fomod_condition(dependencies, flags, set(), runtime_context)
    if dep_state is False:
        return [(False, "notusable", False)]
    types, type_unknown = _plugin_type_domain(plugin, flags, set(), runtime_context,
                                               condition_counter=condition_counter)
    normalized_types = list(dict.fromkeys("optional" if value == "recommended" else value
                                          for value in types))
    # If all unknown possibilities differ only by Recommended/Optional, the
    # selection behaviour is known even though the installer default is not.
    selection_type_unknown = bool(type_unknown and len(normalized_types) > 1)
    if dep_state is None:
        # An unknown dependency may make the option unusable, or may allow the
        # normal type descriptor to decide it. Keep both worlds in the search.
        return [(False, "notusable", True)] + [(True, value, True) for value in normalized_types]
    return [(True, value, selection_type_unknown) for value in normalized_types]


def _was_selectable(plugin: ET.Element, flags: dict[str, str]) -> bool:
    """Whether an option can be chosen in some profile.

    An installer can block an option because a plugin is not active. The profile
    of today can differ from the one at the installation, so installed files that
    only this option has count more than its present state.
    """
    return any(usable and kind != "notusable" for usable, kind, _unknown in _plugin_state_variants(plugin, flags, None))


def _group_selection_sets(
    group_type: str, plugin_names: list[str], variants: list[tuple[bool, str, bool]],
) -> Iterable[tuple[str, ...]]:
    """Lazily generate selections that satisfy the FOMOD group's actual UI rule."""
    normalized = str(group_type or "SelectAny").casefold()
    if len(plugin_names) == 1:
        if normalized in {"selectexactlyone", "selectatleastone"}:
            normalized = "selectall"
        elif normalized == "selectatmostone":
            normalized = "selectany"
    required = [name for name, (usable, kind, _unknown) in zip(plugin_names, variants)
                if usable and kind == "required"]
    optional = [name for name, (usable, kind, _unknown) in zip(plugin_names, variants)
                if usable and kind not in {"required", "notusable"}]
    unavailable = [name for name, (usable, kind, _unknown) in zip(plugin_names, variants)
                    if not usable or kind == "notusable"]
    if normalized == "selectall":
        yield tuple(plugin_names)
        if unavailable and len(unavailable) < len(plugin_names):
            yield tuple(name for name in plugin_names if name not in unavailable)
        return
    if normalized == "selectexactlyone":
        if len(required) > 1:
            return
        if required:
            yield tuple(required)
            return
        for name in optional:
            yield (name,)
        return
    if normalized == "selectatmostone":
        if len(required) > 1:
            return
        if required:
            yield tuple(required)
            return
        yield ()
        for name in optional:
            yield (name,)
        return
    if normalized in {"selectatleastone", "selectany"}:
        minimum = 0 if normalized == "selectany" or required else 1
        for count in range(minimum, len(optional) + 1):
            for combo in itertools.combinations(optional, count):
                yield tuple(required) + tuple(combo)


def _plugin_install_effect_signature(plugin_row: dict[str, Any],
                                     variant: tuple[bool, str, bool]) -> tuple[Any, ...]:
    """Describe the observable install/flag effect of one plugin at runtime.

    The label is deliberately excluded. Options are equivalent only when they
    write the same archive members to the same targets with the same priority
    and establish the same flags. This never merges two different source files
    merely because their names or sizes happen to match.
    """
    # The search asks for the same few variants at every node, while one option
    # can own thousands of files.
    known = plugin_row.setdefault("_effectSignatures", {})
    signature = known.get(variant)
    if signature is None:
        signature = known[variant] = _build_plugin_install_effect_signature(plugin_row, variant)
    return signature


class _EffectSignature(tuple):
    """Tuple which remembers its hash; equal effects still compare equal."""

    def __hash__(self) -> int:
        value = self.__dict__.get("hash")
        if value is None:
            value = self.__dict__["hash"] = tuple.__hash__(self)
        return value


def _build_plugin_install_effect_signature(plugin_row: dict[str, Any],
                                           variant: tuple[bool, str, bool]) -> tuple[Any, ...]:
    usable, plugin_type, uncertain = variant
    selected_effects: list[tuple[Any, ...]] = []
    automatic_effects: list[tuple[Any, ...]] = []
    uncertain_effects: list[tuple[Any, ...]] = []
    for row in plugin_row.get("files", []):
        if row.get("emptyFolderMarker") or row.get("ignoredEmptySource"):
            continue
        if row.get("unsupported"):
            uncertain_effects.append((str(row.get("unsupported")),
                                      str(row.get("source") or ""),
                                      str(row.get("target") or "").casefold()))
            continue
        member = str(row.get("member") or "")
        target = str(row.get("target") or "").replace("\\", "/").strip("/").casefold()
        if not member or not target:
            continue
        effect = (member.casefold(), target, int(row.get("priority", 0) or 0),
                  int(row.get("size", -1) if isinstance(row.get("size", -1), int) else -1),
                  bool(row.get("installIfUsable")), bool(row.get("alwaysInstall")))
        if row.get("alwaysInstall") or (row.get("installIfUsable") and usable):
            automatic_effects.append(effect)
        elif row.get("installIfUsable"):
            # Unusable plugins do not contribute installIfUsable outputs.
            continue
        else:
            selected_effects.append(effect)
    # Preserve descriptor and flag order. Equal-priority overwrites and
    # repeated writes can depend on XML order, so sorting these sequences would
    # create unsafe equivalence classes for some real-world installers.
    flags = tuple((str(name), str(value))
                  for name, value in plugin_row.get("flags", []))
    return _EffectSignature((bool(usable), str(plugin_type), bool(uncertain),
                             tuple(selected_effects), tuple(automatic_effects), flags,
                             tuple(uncertain_effects)))


def _plugin_has_observable_install_effect(
    plugin_row: dict[str, Any], variant: tuple[bool, str, bool],
) -> bool:
    """Whether selecting an option can observably change installed output.

    File writers, automatic file instructions, flags, unsupported descriptors,
    and empty-folder markers are retained. Empty-folder markers are deliberate
    filesystem effects even though the installed-file inventory contains only
    regular files. Only genuinely inert options may be filtered, and only when
    the containing group permits their omission without changing its rules.
    """
    signature = _plugin_install_effect_signature(plugin_row, variant)
    if signature[3] or signature[4] or signature[5] or signature[6]:
        return True
    return any(bool(row.get("emptyFolderMarker")) for row in plugin_row.get("files", []))


def _collapsed_group_selection_sets(
    group_type: str, plugin_rows: list[dict[str, Any]],
    variants: list[tuple[bool, str, bool]],
    option_priority: dict[str, int] | None = None,
    partial_prune: Callable[[tuple[str, ...], tuple[str, ...], tuple[str, ...]], bool] | None = None,
    filtered_no_effect_sink: list[str] | None = None,
) -> tuple[Iterable[tuple[tuple[str, ...], list[dict[str, Any]]]], int, int, int]:
    """Return a lazy, rule-valid selection stream plus equivalence statistics.

    Genuinely effectless optional choices are omitted only when group rules
    allow no selection (SelectAny/SelectAtMostOne), or when a Required option
    has already satisfied a minimum/exclusive-selection rule. SelectExactlyOne
    and an unsatisfied SelectAtLeastOne retain one equivalence class for no-op
    choices, because it may be the only legal way to satisfy their cardinality.
    """
    names = [str(row["name"]) for row in plugin_rows]
    normalized = str(group_type or "SelectAny").casefold()
    if len(names) == 1:
        if normalized in {"selectexactlyone", "selectatleastone"}:
            normalized = "selectall"
        elif normalized == "selectatmostone":
            normalized = "selectany"
    required = [name for name, (usable, kind, _unknown) in zip(names, variants)
                if usable and kind == "required"]
    unavailable = [name for name, (usable, kind, _unknown) in zip(names, variants)
                    if not usable or kind == "notusable"]
    optional_rows = [(row, variant) for row, variant in zip(plugin_rows, variants)
                     if variant[0] and variant[1] not in {"required", "notusable"}]
    original_optional_count = len(optional_rows)
    no_effect_rows = [(row, variant) for row, variant in optional_rows
                      if not _plugin_has_observable_install_effect(row, variant)]
    effectful_optional_rows = [(row, variant) for row, variant in optional_rows
                               if _plugin_has_observable_install_effect(row, variant)]
    can_filter_no_effect = (
        normalized in {"selectany", "selectatmostone"}
        or (bool(required) and normalized in {"selectexactlyone", "selectatleastone"})
    )
    filtered_no_effect_names = [str(row["name"]) for row, _variant in no_effect_rows] if can_filter_no_effect else []
    if filtered_no_effect_sink is not None:
        filtered_no_effect_sink.extend(filtered_no_effect_names)
    if can_filter_no_effect:
        optional_rows = effectful_optional_rows

    # Impossible rule combinations are not silently weakened into a different
    # control type. This is a permanent, reason-coded elimination for this
    # evaluated group state.
    impossible = ((normalized in {"selectexactlyone", "selectatmostone"} and len(required) > 1)
                  or (normalized == "selectexactlyone" and not required and not optional_rows)
                  or (normalized == "selectatleastone" and not required and not optional_rows))
    if impossible:
        def no_choices():
            if False:
                yield (), []
        return no_choices(), 0, 0, 0

    if normalized == "selectall":
        # The installers check every entry of a SelectAll group, even one marked
        # NotUsable (often a pure information page). Only when such an entry
        # would write files or set flags is it uncertain whether it took part;
        # then the installed files have to decide between both possibilities.
        unavailable_names = set(unavailable)
        selections = [tuple(names)]
        if len(unavailable_names) < len(names) and any(
               _plugin_has_observable_install_effect(row, (True, "optional", False))
               for row in plugin_rows if str(row["name"]) in unavailable_names):
            selections.append(tuple(name for name in names if name not in unavailable_names))
        return ((selection, []) for selection in selections), len(selections), len(selections), 0

    classes_by_signature: dict[tuple[Any, ...], list[str]] = {}
    for row, variant in optional_rows:
        signature = _plugin_install_effect_signature(row, variant)
        # A multi-select group must retain separate file-writing options: the
        # count and XML descriptor order can change the final overwrite winner.
        can_collapse = (normalized in {"selectexactlyone", "selectatmostone"}
                        or (not signature[3] and not signature[5] and not signature[6]))
        key = signature if can_collapse else (signature, "keep-distinct", str(row["name"]))
        classes_by_signature.setdefault(key, []).append(str(row["name"]))

    optional_classes: list[list[str]] = []
    seen_signatures: set[tuple[Any, ...]] = set()
    for row, variant in optional_rows:
        signature = _plugin_install_effect_signature(row, variant)
        can_collapse = (normalized in {"selectexactlyone", "selectatmostone"}
                        or (not signature[3] and not signature[5] and not signature[6]))
        key = signature if can_collapse else (signature, "keep-distinct", str(row["name"]))
        if key in seen_signatures:
            continue
        seen_signatures.add(key)
        optional_classes.append(classes_by_signature[key])

    # Stable deterministic priority. Positive means the installed folder
    # contains affirmative evidence for this option's output; zero/negative
    # options are tried deselected first. No priority is treated as proof.
    if option_priority:
        optional_classes.sort(key=lambda cls: int(option_priority.get(cls[0], 0)), reverse=True)

    raw_optional_count = original_optional_count
    reduced_optional_count = len(optional_classes)
    collapsed_count = raw_optional_count - reduced_optional_count
    def equivalences_for(indices: tuple[int, ...]) -> list[dict[str, Any]]:
        values: list[dict[str, Any]] = []
        for index in indices:
            cls = optional_classes[index]
            if len(cls) > 1:
                values.append({"canonicalPlugin": cls[0], "equivalentPlugins": list(cls),
                               "reason": "identical_install_effects_and_condition_flags"})
        return values

    def choices():
        if normalized == "selectexactlyone":
            if required:
                yield tuple(required), []
                return
            for idx, cls in enumerate(optional_classes):
                yield (cls[0],), equivalences_for((idx,))
            return
        if normalized == "selectatmostone":
            if required:
                yield tuple(required), []
                return
            yield (), []
            for idx, cls in enumerate(optional_classes):
                yield (cls[0],), equivalences_for((idx,))
            return
        if normalized in {"selectany", "selectatleastone"}:
            minimum_one = normalized == "selectatleastone" and not required
            n = len(optional_classes)
            if option_priority is None:
                minimum = 1 if minimum_one else 0
                for count in range(minimum, n + 1):
                    for combo in itertools.combinations(range(n), count):
                        selected = list(required) + [optional_classes[idx][0] for idx in combo]
                        yield tuple(selected), equivalences_for(tuple(combo))
                return
            chosen: list[int] = []
            def walk(position: int):
                if partial_prune is not None:
                    assigned_names = tuple(
                        name for cls in optional_classes[:position] for name in cls
                    )
                    remaining_names = tuple(
                        name for cls in optional_classes[position:] for name in cls
                    )
                    selected_names = tuple(required + [optional_classes[idx][0] for idx in chosen])
                    if partial_prune(selected_names, assigned_names, remaining_names):
                        return
                if position >= n:
                    if minimum_one and not chosen:
                        return
                    selected = list(required)
                    for idx in chosen:
                        selected.append(optional_classes[idx][0])
                    yield tuple(selected), equivalences_for(tuple(chosen))
                    return
                # Follow the per-option evidence preference first, then inspect
                # the opposite state. The partial_prune callback can discard a
                # whole subtree before its exponentially many complete subsets
                # are generated. No branch list is pre-materialized.
                name = optional_classes[position][0]
                prefer_selected = int((option_priority or {}).get(name, 0)) > 0
                states = (True, False) if prefer_selected else (False, True)
                for select in states:
                    if select:
                        chosen.append(position)
                    yield from walk(position + 1)
                    if select:
                        chosen.pop()
            yield from walk(0)

    if normalized == "selectexactlyone":
        raw_count = 1 if required else raw_optional_count
        reduced_count = 1 if required else reduced_optional_count
    elif normalized == "selectatmostone":
        raw_count = 1 if required else 1 + raw_optional_count
        reduced_count = 1 if required else 1 + reduced_optional_count
    elif normalized in {"selectany", "selectatleastone"}:
        minimum = 0 if normalized == "selectany" or required else 1
        raw_count = sum(math.comb(raw_optional_count, n) for n in range(minimum, raw_optional_count + 1))
        reduced_count = sum(math.comb(reduced_optional_count, n) for n in range(minimum, reduced_optional_count + 1))
    else:
        raw_count = reduced_count = 0
    return choices(), raw_count, reduced_count, collapsed_count


class _FomodFileBlock:
    """Consecutive file rows with one install rule, priority and XML position."""

    __slots__ = ("order", "always_install", "install_if_usable", "items", "reasons", "mask",
                 "size_mask", "content_mask", "unmapped_mask", "unsupported_mask")

    def __init__(self, order: tuple[int, int], always_install: bool, install_if_usable: bool) -> None:
        self.order = order
        self.always_install = always_install
        self.install_if_usable = install_if_usable
        self.items: dict[str, dict[str, Any]] = {}
        self.reasons: list[tuple[str, str]] = []
        self.mask = self.size_mask = self.content_mask = self.unmapped_mask = self.unsupported_mask = 0

    def add(self, target: str, item: dict[str, Any]) -> None:
        if target:
            self.items[target] = item


def _infer_fomod_by_forward_simulation(root: ET.Element, archive: _ArchiveReader,
                                       archive_files: dict[str, int], archive_prefix: str,
                                       installed_files: _InstalledFolderPathResolver,
                                       ambiguous_installed_files: set[str],
                                       installed_hash_cache: dict[str, str],
                                       content_compare_cache: dict[tuple[Any, ...], bool],
                                       installed_crc_cache: dict[tuple[Any, ...], int],
                                       runtime_context: dict[str, Any] | None,
                                       trace_callback: Callable[[dict[str, Any]], None] | None,
                                       *, node_limit: int = 120_000,
                                       proven: dict[tuple[int, int, int], bool] | None = None,
                                       mapped_descriptors: dict[int, list[dict[str, Any]]] | None = None,
                                       ) -> dict[str, Any]:
    """Infer choices by replaying the complete MO2 FOMOD install graph.

    This is deliberately separate from the legacy option-package resolver:
    package-level path/size/hash matching remains useful diagnostic evidence,
    while this search evaluates the combined required files, ordered wizard
    groups, condition flags, automatic descriptor files and every matching
    conditionalFileInstalls pattern before comparing the final output tree.

    ``proven`` holds options which File Assignment already decided, by their
    position in the wizard; other choices are then not tried.
    ``mapped_descriptors`` are the file lists File Assignment has already built.
    """
    mapped_descriptors = {} if mapped_descriptors is None else mapped_descriptors
    archive_index = archive.file_index()
    archive_directories = set(archive._directories)
    _trace_emit(trace_callback, "fomod_archive_index_built",
                archiveFileCount=len(archive_index.files),
                archiveCrc32Indexed=len(archive_index.crc32),
                archiveSizeBuckets=len(archive_index.by_size),
                archiveBasenameBuckets=len(archive_index.by_basename),
                archiveDirectoryCount=len(archive_directories))
    config_steps = _child(root, "installSteps")
    raw_steps = _ordered_fomod_children(config_steps, "installStep")

    # MO2 assigns each file descriptor a sequence number as the XML is parsed,
    # before UI lists are sorted for display. Reconstruct that document order
    # independently of the order in which the simulator visits sorted steps.
    descriptor_document_order = {
        id(element): index
        for index, element in enumerate(
            element for element in root.iter() if _local(element.tag) in {"file", "folder"}
        )
    }
    sequence = 0
    descriptor_count = 0
    empty_folder_markers: list[dict[str, Any]] = []
    model_warnings: list[str] = []
    target_universe: set[str] = set()
    target_sources: dict[str, set[str]] = {}
    ambiguous_archive_descriptor_targets: set[str] = set()

    def map_descriptors(parent: ET.Element | None, location: str) -> list[dict[str, Any]]:
        nonlocal sequence, descriptor_count
        result: list[dict[str, Any]] = []
        if parent is None:
            return result
        # requiredInstallFiles contains file/folder nodes directly; plugin and
        # conditional pattern entries usually wrap them in <files>. Accept both.
        descriptor_nodes = [item for item in list(parent) if _local(item.tag) in {"file", "folder"}]
        if not descriptor_nodes and _local(parent.tag) != "files":
            # Accept non-canonical legacy wrappers as found in some archives,
            # while preferring the standard direct requiredInstallFiles shape.
            files_wrapper = _child(parent, "files")
            descriptor_nodes = ([] if files_wrapper is None else [
                item for item in list(files_wrapper) if _local(item.tag) in {"file", "folder"}])
        for descriptor in descriptor_nodes:
            mapped = mapped_descriptors.get(id(descriptor))
            if mapped is None:
                wrapper = ET.Element("files")
                wrapper.append(descriptor)
                mapped = _map_file_descriptors(
                    wrapper, archive_files, archive_prefix, archive._ambiguous_members,
                    archive_index, archive_directories,
                )
            for row in mapped:
                current = dict(row)
                current["sequence"] = descriptor_document_order.get(id(descriptor), sequence)
                current["location"] = location
                sequence += 1
                if current.get("member") and current.get("target"):
                    target_key = str(current["target"]).replace("\\", "/").strip("/").casefold()
                    target_universe.add(target_key)
                    target_sources.setdefault(target_key, set()).add(str(current["member"]))
                elif current.get("unsupported") and current.get("target"):
                    target_key = str(current["target"]).replace("\\", "/").strip("/").casefold()
                    target_universe.add(target_key)
                    if current.get("unsupported") == "ambiguous_archive_member":
                        # A colliding archive source makes the whole target
                        # neutral for option inference. Do not select a
                        # different, uniquely indexed writer just because the
                        # ambiguous competitor was omitted from the index.
                        ambiguous_archive_descriptor_targets.add(target_key)
                if current.get("emptyFolderMarker"):
                    empty_folder_markers.append({"location": location, "source": current.get("source")})
                if current.get("unsupported"):
                    model_warnings.append(f"{location}: {current.get('unsupported')}")
                if current.get("member") or current.get("emptyFolderMarker"):
                    descriptor_count += 1
                result.append(current)
        return result

    required_node = _child(root, "requiredInstallFiles")
    # Unlike plugin/pattern <files>, requiredInstallFiles contains <file> and
    # <folder> as direct children. Passing the container itself is intentional.
    required_files = map_descriptors(required_node, "requiredInstallFiles")

    steps: list[dict[str, Any]] = []
    for step_index, step in enumerate(raw_steps):
        step_name = str(step.attrib.get("name") or f"Step {step_index + 1}").strip()
        groups_node = _child(step, "optionalFileGroups")
        group_rows: list[dict[str, Any]] = []
        for group_index, group in enumerate(_ordered_fomod_children(groups_node, "group")):
            group_name = str(group.attrib.get("name") or f"Group {group_index + 1}").strip()
            group_type = str(group.attrib.get("type") or "SelectAny")
            plugins_node = _child(group, "plugins")
            plugin_rows: list[dict[str, Any]] = []
            for plugin_index, plugin in enumerate(_ordered_fomod_children(plugins_node, "plugin")):
                name = str(plugin.attrib.get("name") or f"Option {plugin_index + 1}").strip()
                files = map_descriptors(_child(plugin, "files"),
                                        f"{step_name}/{group_name}/{name}")
                plugin_rows.append({"name": name, "element": plugin, "files": files,
                                    "flags": _plugin_condition_flags(plugin)})
            group_rows.append({"name": group_name, "type": group_type, "element": group,
                               "plugins": plugin_rows})
        steps.append({"name": step_name, "element": step, "groups": group_rows})
    # Usually empty. A repeated page/group heading gets its number, so that the
    # answers of equally named pages stay apart.
    all_group_rows = [group for step in steps for group in step["groups"]]
    for group, number in zip(all_group_rows, group_occurrences([
            {"stepName": step["name"], "groupName": group["name"]} for step in steps for group in step["groups"]])):
        group["occurrence"] = {"occurrence": number} if number > 1 else {}

    conditional_patterns: list[dict[str, Any]] = []
    conditional_root = _child(root, "conditionalFileInstalls")
    patterns_node = _child(conditional_root, "patterns")
    for pattern_index, pattern in enumerate(_children(patterns_node, "pattern")):
        files = map_descriptors(_child(pattern, "files"),
                                f"conditionalFileInstalls/pattern[{pattern_index}]")
        conditional_patterns.append({"index": pattern_index, "element": pattern,
                                     "dependencies": _child(pattern, "dependencies"), "files": files})

    def mapped_targets(rows: list[dict[str, Any]]) -> set[str]:
        return {
            str(row["target"]).replace("\\", "/").strip("/").casefold()
            for row in rows
            if row.get("target") and (row.get("member") or row.get("unsupported"))
        }

    # Resolve each conditional pattern's destination set once. Search nodes may
    # visit the same patterns thousands of times with different selections;
    # rebuilding these sets from descriptor rows in every node is unnecessary.
    conditional_pattern_targets_by_index = {
        int(pattern["index"]): frozenset(mapped_targets(pattern["files"]))
        for pattern in conditional_patterns
    }

    # Keep group outputs and future flag writers separate from conditional
    # targets. A conditional pattern whose flag dependencies are already known
    # false cannot overwrite anything. If a later wizard group may still set
    # one of those flags, retain its targets conservatively until that group is
    # processed.
    future_group_targets_by_position: dict[tuple[int, int], frozenset[str]] = {}
    future_flag_names_by_position: dict[tuple[int, int], frozenset[str]] = {}
    remaining_group_targets: set[str] = set()
    remaining_flag_names: set[str] = set()
    for step_index in range(len(steps) - 1, -1, -1):
        step = steps[step_index]
        future_group_targets_by_position[(step_index, len(step["groups"]))] = frozenset(remaining_group_targets)
        future_flag_names_by_position[(step_index, len(step["groups"]))] = frozenset(remaining_flag_names)
        for group_index in range(len(step["groups"]) - 1, -1, -1):
            group_targets: set[str] = set()
            group_flags: set[str] = set()
            for plugin_row in step["groups"][group_index]["plugins"]:
                group_targets |= mapped_targets(plugin_row["files"])
                group_flags.update(name for name, _value in plugin_row.get("flags", []))
            remaining_group_targets |= group_targets
            remaining_flag_names |= group_flags
            future_group_targets_by_position[(step_index, group_index)] = frozenset(remaining_group_targets)
            future_flag_names_by_position[(step_index, group_index)] = frozenset(remaining_flag_names)

    group_candidate_targets_by_position: dict[tuple[int, int], frozenset[str]] = {}
    for step_index, step in enumerate(steps):
        for group_index, group in enumerate(step["groups"]):
            destinations: set[str] = set()
            for plugin_row in group["plugins"]:
                destinations.update(mapped_targets(plugin_row["files"]))
            group_candidate_targets_by_position[(step_index, group_index)] = frozenset(destinations)

    def _condition_flag_names(node: ET.Element | None) -> set[str]:
        if node is None:
            return set()
        return {
            str(element.attrib.get("flag") or "")
            for element in node.iter()
            if _local(element.tag) == "flagdependency" and element.attrib.get("flag")
        }

    conditional_flag_names_by_index = {
        pattern["index"]: frozenset(_condition_flag_names(pattern.get("dependencies")))
        for pattern in conditional_patterns
    }
    # Give every possible destination and conditional pattern a stable bit.
    # The simulator asks the same "what could still write here?" question at
    # thousands of nodes. Integer masks avoid repeatedly allocating/unioning
    # thousands of path strings in those hot loops.
    target_order = sorted(target_universe)
    target_bit_by_key = {target: 1 << index for index, target in enumerate(target_order)}
    conditional_pattern_target_masks = {
        int(pattern["index"]): sum(target_bit_by_key.get(target, 0)
                                   for target in conditional_pattern_targets_by_index.get(
                                       int(pattern["index"]), frozenset()))
        for pattern in conditional_patterns
    }
    conditional_flag_bit_by_name = {
        name: 1 << index
        for index, name in enumerate(sorted(set().union(*conditional_flag_names_by_index.values())
                                             if conditional_flag_names_by_index else set()))
    }
    conditional_pattern_flag_masks = {
        pattern_index: sum(conditional_flag_bit_by_name.get(name, 0) for name in names)
        for pattern_index, names in conditional_flag_names_by_index.items()
    }
    conditional_condition_cache: dict[tuple[Any, ...], bool | None] = {}
    conditional_condition_cache_hits = 0
    conditional_condition_cache_misses = 0
    conditional_flag_names_by_suffix: dict[int, frozenset[str]] = {}
    remaining_conditional_flags: set[str] = set()
    for pattern in reversed(conditional_patterns):
        remaining_conditional_flags.update(conditional_flag_names_by_index.get(pattern["index"], frozenset()))
        conditional_flag_names_by_suffix[int(pattern["index"])] = frozenset(remaining_conditional_flags)
    conditional_flag_names_by_suffix[len(conditional_patterns)] = frozenset()
    sorted_flag_names_by_pattern = {index: tuple(sorted(names)) for index, names in conditional_flag_names_by_index.items()}
    sorted_flag_names_by_suffix = {index: tuple(sorted(names)) for index, names in conditional_flag_names_by_suffix.items()}
    conditional_suffix_flag_masks: dict[int, int] = {
        suffix_index: sum(conditional_flag_bit_by_name.get(name, 0) for name in names)
        for suffix_index, names in conditional_flag_names_by_suffix.items()
    }
    future_group_target_masks_by_position = {
        position: sum(target_bit_by_key.get(target, 0) for target in targets)
        for position, targets in future_group_targets_by_position.items()
    }
    future_conditional_target_cache: dict[tuple[Any, ...], int] = {}
    future_conditional_target_cache_hits = 0
    future_conditional_target_cache_misses = 0
    future_conditional_mask_builds = 0
    future_conditional_pattern_states_checked = 0

    def _conditional_pattern_state(pattern: dict[str, Any], flags: dict[str, str]) -> bool | None:
        nonlocal conditional_condition_cache_hits, conditional_condition_cache_misses
        pattern_index = int(pattern["index"])
        flag_signature = tuple([flags.get(name) for name in sorted_flag_names_by_pattern[pattern_index]])
        cache_key = (pattern_index, flag_signature)
        if cache_key in conditional_condition_cache:
            conditional_condition_cache_hits += 1
            return conditional_condition_cache[cache_key]
        conditional_condition_cache_misses += 1
        dependencies = pattern.get("dependencies")
        if dependencies is not None:
            condition_counter[0] += 1
        state = _evaluate_fomod_condition(dependencies, flags, set(), runtime_context)
        if len(conditional_condition_cache) >= 8192:
            conditional_condition_cache.clear()
        conditional_condition_cache[cache_key] = state
        return state

    def _possible_future_conditional_target_mask(flags: dict[str, str],
                                                 future_flag_names: set[str] | frozenset[str],
                                                 start_index: int = 0) -> int:
        nonlocal future_conditional_target_cache_hits, future_conditional_target_cache_misses
        nonlocal future_conditional_mask_builds, future_conditional_pattern_states_checked
        mutable_flag_mask = 0
        for name in future_flag_names:
            mutable_flag_mask |= conditional_flag_bit_by_name.get(str(name), 0)
        # Flags that no remaining pattern reads cannot change which future
        # conditional targets are possible, so omit them from the cache key.
        mutable_flag_mask &= conditional_suffix_flag_masks.get(start_index, 0)
        relevant_names = sorted_flag_names_by_suffix.get(start_index, ())
        flag_signature = tuple([flags.get(name) for name in relevant_names])
        cache_key = (start_index, mutable_flag_mask, flag_signature)
        cached = future_conditional_target_cache.get(cache_key)
        if cached is not None:
            future_conditional_target_cache_hits += 1
            return cached

        future_conditional_target_cache_misses += 1
        future_conditional_mask_builds += 1
        possible_pattern_mask = 0
        for pattern in conditional_patterns[start_index:]:
            future_conditional_pattern_states_checked += 1
            pattern_index = int(pattern["index"])
            state = _conditional_pattern_state(pattern, flags)
            # A currently-false dependency can still become true if a later
            # group may overwrite one of the flags it references. Otherwise it
            # is proven inactive and contributes no future writer.
            if state is not False or (conditional_pattern_flag_masks.get(pattern_index, 0) & mutable_flag_mask):
                possible_pattern_mask |= 1 << pattern_index
        target_mask = 0
        remaining_patterns = possible_pattern_mask
        while remaining_patterns:
            lowest_bit = remaining_patterns & -remaining_patterns
            pattern_index = lowest_bit.bit_length() - 1
            target_mask |= conditional_pattern_target_masks.get(pattern_index, 0)
            remaining_patterns ^= lowest_bit
        result = target_mask
        if len(future_conditional_target_cache) >= 8192:
            future_conditional_target_cache.clear()
        future_conditional_target_cache[cache_key] = result
        return result

    # Stage 2: static rule analysis. Identify options with no observable effect
    # and options whose complete file/flag effects are identical. These options
    # remain visible in the report, but they do not multiply search branches.
    rule_analysis_groups: list[dict[str, Any]] = []
    static_effectless_plugins = 0
    static_equivalent_option_pairs = 0
    for step in steps:
        for group in step["groups"]:
            classes: dict[tuple[Any, ...], list[str]] = {}
            effectless: list[str] = []
            for plugin_row in group["plugins"]:
                signature = _plugin_install_effect_signature(plugin_row, (True, "optional", False))
                classes.setdefault(signature, []).append(plugin_row["name"])
                if not signature[3] and not signature[4] and not signature[5] and not signature[6]:
                    effectless.append(plugin_row["name"])
            equivalent_classes = [names for names in classes.values() if len(names) > 1]
            static_effectless_plugins += len(effectless)
            static_equivalent_option_pairs += sum(len(names) - 1 for names in equivalent_classes)
            rule_analysis_groups.append({
                "stepName": step["name"], "groupName": group["name"],
                "pluginCount": len(group["plugins"]),
                "effectlessOptions": effectless,
                "equivalentOptionClasses": [list(names) for names in equivalent_classes],
            })
    condition_counter = [0]
    _trace_emit(trace_callback, "fomod_rule_analysis_completed",
                stepCount=len(steps), groupCount=len(rule_analysis_groups),
                pluginCount=sum(item["pluginCount"] for item in rule_analysis_groups),
                effectlessOptionCount=static_effectless_plugins,
                equivalentOptionCount=static_equivalent_option_pairs,
                conditionalPatternCount=len(conditional_patterns))

    # A module already present in an installed folder necessarily passed the
    # prerequisite gate in a normal installation, but unknown external inputs
    # must remain visible in the confidence record.
    initial_uncertainty: list[str] = []
    module_dependencies = _child(root, "moduleDependencies")
    if module_dependencies is not None:
        condition_counter[0] += 1
    module_state = _evaluate_fomod_condition(module_dependencies, {}, set(), runtime_context)
    if module_state is False:
        return {"status": "no_solution", "reason": "module_dependencies_proven_false",
                "nodesVisited": 0, "solutions": 0}
    if module_state is None:
        # A missing runtime snapshot cannot prove that the FOMOD module-level
        # prerequisite gate was satisfied. Do not infer wizard selections from
        # output files when the module itself may not have been installable.
        model_warnings.append("module_dependencies_runtime_state_unknown")
        return {
            "status": "incomplete",
            "reason": "module_dependencies_unresolved",
            "nodesVisited": 0,
            "candidateCount": 0,
            "modelWarnings": sorted(set(model_warnings)),
        }

    # Potential sources are indexed once per normalized destination. Byte-level
    # comparison is used only where multiple archive members can write the same target.
    shared_targets = {key for key, sources in target_sources.items() if len(sources) > 1}

    # The installed-folder resolver is immutable during one reconstruction.
    # Resolve each target and stat it once, not once for every candidate
    # selection. The old implementation repeated these filesystem operations
    # across potentially thousands of full-tree replays.
    target_order = sorted(target_universe)
    installed_evidence: dict[str, dict[str, Any]] = {}
    installed_present_targets: set[str] = set()
    ambiguous_installed_targets: set[str] = set()
    for target in target_order:
        path = installed_files.get(target)
        ambiguous = target in ambiguous_installed_files
        unverified = target in installed_files.unknown
        size: int | None = None
        stat_error = False
        known_rows = installed_files.inventory_by_path.get(target, ())
        if path is not None and len(known_rows) == 1:
            size = int(known_rows[0]["size"])  # read with the folder
        elif path is not None:
            try:
                size = int(path.stat().st_size)
            except OSError:
                stat_error = True
        installed_evidence[target] = {
            "path": path, "ambiguous": ambiguous, "unverified": unverified,
            "size": size, "statError": stat_error,
        }
        if path is not None:
            installed_present_targets.add(target)
        if ambiguous or unverified:
            ambiguous_installed_targets.add(target)

    visited = 0
    budget_exhausted = False
    candidate_count = 0
    pruned_branches = 0
    content_evidence_pruned_branches = 0
    evidence_priority_decisions = 0
    evidence_prioritized_branches = 0
    evidence_priority_cache_hits = 0
    evidence_priority_cache_misses = 0
    option_evidence_priority_descriptor_checks = 0
    option_evidence_priority_cache: dict[tuple[int, int], dict[str, int]] = {}
    max_evidence_priority_cache_entries = 8192
    condition_state_cache: dict[tuple[Any, ...], bool | None] = {}
    condition_state_cache_hits = 0
    condition_state_cache_misses = 0
    plugin_state_cache: dict[tuple[Any, ...], tuple[tuple[tuple[bool, str, bool], ...], ...]] = {}
    plugin_state_cache_hits = 0
    plugin_state_cache_misses = 0
    best_key: tuple[int, int] | None = None
    best_solutions: list[dict[str, Any]] = []
    best_solutions_overflow = False
    max_retained_solutions = 512
    # Cache only the compact comparison result (not the whole winner tree).
    # Different plugin combinations often produce the same final output tree;
    # scoring those duplicates again would repeat O(targets) work and hashing.
    score_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
    max_score_cache_entries = 4096
    raw_selection_branch_count = 0
    reduced_selection_branch_count = 0
    generated_selection_branch_count = 0
    collapsed_selection_branches = 0
    partial_selection_pruned_branches = 0
    partial_selection_prune_reason_counts: dict[str, int] = {}
    partial_selection_prune_samples: list[dict[str, Any]] = []
    plugin_state_combo_count = 0
    invalid_group_constraints: list[dict[str, Any]] = []
    filtered_effectless_option_records: list[dict[str, Any]] = []
    filtered_effectless_option_keys: set[tuple[str, str, tuple[str, ...]]] = set()
    content_compare_metrics: dict[str, int] = {
        "comparisons": 0, "bytesCompared": 0, "exactMatches": 0,
        "contentMismatches": 0, "byteContentMismatches": 0,
        "earlyMismatches": 0, "cacheHits": 0,
        "crc32PrefilterChecks": 0, "crc32PrefilterRejects": 0,
        "installedCrc32Reads": 0, "installedCrc32CacheHits": 0,
        "archiveBatchProcesses": 0, "archiveBatchMembersRequested": 0,
        "archiveBatchMembersExtracted": 0, "archiveBatchFallbacks": 0,
        "archiveMemberProcesses": 0,
    }

    def trace(event: str, **fields: Any) -> None:
        _trace_emit(trace_callback, event, **fields)

    def _cached_element_condition_state(element: ET.Element, flags: dict[str, str],
                                       cache_identity: tuple[Any, ...]) -> bool | None:
        nonlocal condition_state_cache_hits, condition_state_cache_misses
        conditions = [_child(element, "visible"), _child(element, "dependencies")]
        present = [condition for condition in conditions if condition is not None]
        flag_names: set[str] = set()
        for condition in present:
            flag_names.update(_condition_flag_names(condition))
        signature = tuple((name, flags.get(name)) for name in sorted(flag_names))
        cache_key = (cache_identity, signature)
        if cache_key in condition_state_cache:
            condition_state_cache_hits += 1
            return condition_state_cache[cache_key]
        condition_state_cache_misses += 1
        condition_counter[0] += len(present)
        state = _evaluate_element_conditions(element, flags, set(), runtime_context)
        if len(condition_state_cache) >= 8192:
            condition_state_cache.clear()
        condition_state_cache[cache_key] = state
        return state

    def _cached_plugin_state_domains(step_index: int, group_index: int,
                                     plugins: list[dict[str, Any]],
                                     flags: dict[str, str]) -> tuple[tuple[tuple[bool, str, bool], ...], ...]:
        nonlocal plugin_state_cache_hits, plugin_state_cache_misses
        flag_names: set[str] = set()
        for plugin_row in plugins:
            flag_names.update(_condition_flag_names(_child(plugin_row["element"], "dependencies")))
        signature = tuple((name, flags.get(name)) for name in sorted(flag_names))
        cache_key = (step_index, group_index, signature)
        cached = plugin_state_cache.get(cache_key)
        if cached is not None:
            plugin_state_cache_hits += 1
            return cached
        plugin_state_cache_misses += 1
        domains = tuple(tuple(_plugin_state_variants(
            plugin_row["element"], flags, runtime_context, condition_counter=condition_counter
        )) for plugin_row in plugins)
        if proven:
            domains = tuple(
                ((True, "optional", False),)
                if proven.get((step_index, group_index, number)) and _was_selectable(plugin_row["element"], flags)
                and not any(usable and kind != "notusable" for usable, kind, _unknown in variants) else variants
                for number, (plugin_row, variants) in enumerate(zip(plugins, domains)))
        if len(plugin_state_cache) >= 8192:
            plugin_state_cache.clear()
        plugin_state_cache[cache_key] = domains
        return domains

    # Stage 3: build immutable evidence once per destination before the choice
    # search. Apply filters in strict order: uncompressed size first; when size
    # leaves multiple candidates, CRC32 rejects differing candidates. Bytes are
    # compared only if the CRC32 of a candidate is unknown. For 7z, these
    # candidates are extracted in one batch. Every search branch reuses this
    # cached target-level evidence.
    target_evidence: dict[str, dict[str, Any]] = {}
    target_evidence_source_candidates = 0
    target_evidence_size_discriminated = 0
    target_evidence_crc_discriminated = 0
    target_evidence_crc_unique = 0
    target_evidence_crc_ambiguous = 0
    target_evidence_crc_unavailable = 0
    target_evidence_content_discriminated = 0
    target_evidence_unmatched = 0
    target_evidence_unreadable = 0
    pending_content_checks: list[tuple[str, str, Path]] = []
    trace("fomod_target_evidence_started", targetCount=len(target_universe),
          sharedTargetCount=len(shared_targets))
    bucket_members_by_size: dict[int, set[str]] = {}
    for target_index, target in enumerate(target_order, start=1):
        installed = installed_evidence[target]
        sources = sorted(target_sources.get(target, set()))
        row: dict[str, Any] = {
            "path": installed["path"], "installedSize": installed["size"],
            "sourceMembers": sources, "sizeMatchSources": [],
            "contentMatchSources": [], "contentMismatchSources": [],
            "unreadableSources": [], "state": "not_present",
        }
        if target in ambiguous_archive_descriptor_targets:
            row["state"] = "content_unavailable"
            row["ambiguousArchiveSource"] = True
        elif installed["ambiguous"] or installed["unverified"] or installed["statError"]:
            row["state"] = "unknown_installed_path"
        elif installed["path"] is not None:
            size = installed["size"]
            if size is None:
                row["state"] = "unknown_installed_size"
            else:
                bucket_members = bucket_members_by_size.get(int(size))
                if bucket_members is None:
                    bucket_members = bucket_members_by_size[int(size)] = {
                        member.casefold() for member in archive_index.by_size.get(int(size), ())}
                size_matches = [member for member in sources
                                if (member.casefold() in bucket_members
                                    or int(archive_files.get(member, -1)) < 0)]
                row["sizeMatchSources"] = size_matches
                if not size_matches:
                    row["state"] = "size_unmatched"
                    target_evidence_unmatched += 1
                elif len(size_matches) == 1:
                    # No competitor exists: size is the final stage for this
                    # target. Do not spend time on CRC32 or byte reads.
                    target_evidence_source_candidates += 1
                    row["state"] = "size_unique"
                    row["sizeOnlySources"] = [size_matches[0]]
                    target_evidence_size_discriminated += int(len(sources) > 1)
                else:
                    crc_survivors: list[str] = []
                    crc_rejected: list[str] = []
                    crc_unavailable: list[str] = []
                    unreadable: list[str] = []
                    for member in size_matches:
                        target_evidence_source_candidates += 1
                        try:
                            crc_result = _archive_member_crc32_prefilter(
                                archive, member, installed["path"], content_compare_cache,
                                content_compare_metrics, trace_callback, target,
                                installed_crc_cache=installed_crc_cache,
                            )
                            if crc_result is False:
                                crc_rejected.append(member)
                            else:
                                # True means CRC matches; None means the archive
                                # does not expose a CRC. Neither is exact proof.
                                crc_survivors.append(member)
                                if crc_result is None:
                                    crc_unavailable.append(member)
                        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                            unreadable.append(member)
                            # Keep an unreadable candidate unresolved rather than
                            # incorrectly eliminating it from the domain.
                            crc_survivors.append(member)
                            crc_unavailable.append(member)
                    row["crcMatchSources"] = list(crc_survivors)
                    row["crcMismatchSources"] = list(crc_rejected)
                    row["crcUnavailableSources"] = list(crc_unavailable)
                    row["contentMismatchSources"] = list(crc_rejected)
                    row["unreadableSources"] = unreadable
                    target_evidence_crc_discriminated += len(crc_rejected)
                    if not crc_survivors:
                        # Every same-size candidate has a known, different CRC.
                        row["state"] = "content_unmatched"
                        target_evidence_unmatched += 1
                    elif len(crc_survivors) == 1 and not crc_unavailable:
                        # CRC eliminated every competitor. Per the requested
                        # policy, do not run byte comparison when no ambiguity
                        # remains. The report labels this CRC32-only evidence.
                        row["state"] = "crc_unique"
                        row["crcUniqueSources"] = list(crc_survivors)
                        target_evidence_crc_unique += 1
                    elif len(crc_survivors) == 1:
                        # A single candidate remains, but its CRC was unavailable
                        # or unreadable. There is no CRC-stage ambiguity to
                        # resolve, so phase 3 is deliberately NOT run. Preserve
                        # the evidence as unknown instead of overclaiming.
                        row["state"] = "content_unavailable"
                        target_evidence_crc_unavailable += 1
                    elif not crc_unavailable:
                        # All of them have the size and CRC32 of the installed
                        # file, so they are copies of the same content. Unpacking
                        # them would take seconds and tell nothing new.
                        row["contentMatchSources"] = list(crc_survivors)
                        row["state"] = "content_matches_multiple"
                        target_evidence_crc_ambiguous += 1
                    else:
                        # The archive does not name the CRC32 of a candidate.
                        # Only then the bytes are compared.
                        target_evidence_crc_ambiguous += 1
                        pending_content_checks.extend(
                            (target, member, installed["path"]) for member in crc_survivors
                        )
                        row["state"] = "content_pending"
        target_evidence[target] = row
        if target_index % 250 == 0:
            trace("fomod_target_evidence_progress", targetsChecked=target_index,
                  targetCount=len(target_order),
                  sourceCandidatesChecked=target_evidence_source_candidates,
                  crc32PrefilterChecks=content_compare_metrics["crc32PrefilterChecks"],
                  crc32PrefilterRejects=content_compare_metrics["crc32PrefilterRejects"],
                  byteComparisons=content_compare_metrics["comparisons"])

    # Exact content confirmation. All metadata-only filters above have
    # finished, so we know the complete set of archive members worth opening.
    # 7-Zip handles this as one list-file extraction instead of hundreds of
    # process launches. The temp files are deleted as soon as comparisons end.
    batch_members: dict[str, str] = {}
    for _target, member, _installed_path in pending_content_checks:
        batch_members.setdefault(member.casefold(), member)
    extracted_batch: dict[str, Path] = {}
    use_7zip_batch = bool(pending_content_checks and not archive._is_zip_archive
                          and archive._reader_name == "7zip" and archive._reader_path)
    if use_7zip_batch:
        batch_root_context = tempfile.TemporaryDirectory(prefix="mmt_fomod_archive_batch_")
    else:
        batch_root_context = None

    def compare_pending_checks(extracted_members: dict[str, Path] | None = None) -> None:
        nonlocal target_evidence_unreadable, target_evidence_content_discriminated
        for target, member, installed_path in pending_content_checks:
            check_thread_cancelled()
            row = target_evidence[target]
            extracted_path = (extracted_members or {}).get(member.casefold())
            try:
                if use_7zip_batch and extracted_path is None:
                    # The batch may have reported a warning or skipped a bad
                    # member. Preserve functionality for that member only; it
                    # remains visible as a fallback in the report.
                    content_compare_metrics["archiveBatchFallbacks"] += 1
                    same = _archive_member_matches_file(
                        archive, member, installed_path, content_compare_cache,
                        content_compare_metrics, trace_callback, target,
                        installed_crc_cache=installed_crc_cache,
                        skip_crc_prefilter=True,
                    )
                else:
                    same = _archive_member_matches_file(
                        archive, member, installed_path, content_compare_cache,
                        content_compare_metrics, trace_callback, target,
                        installed_crc_cache=installed_crc_cache,
                        preloaded_member_path=extracted_path,
                        skip_crc_prefilter=True,
                    )
                (row["contentMatchSources"] if same else row["contentMismatchSources"]).append(member)
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                row["unreadableSources"].append(member)

    if batch_root_context is not None:
        with batch_root_context as batch_root:
            extraction_dir = Path(batch_root) / "members"
            requested_members = list(batch_members.values())
            trace("fomod_archive_batch_extract_started",
                  archiveReader=archive._reader_name,
                  membersRequested=len(requested_members),
                  sourceCandidates=len(pending_content_checks))
            content_compare_metrics["archiveBatchProcesses"] += 1
            content_compare_metrics["archiveBatchMembersRequested"] += len(requested_members)
            batch_started = time.perf_counter()
            try:
                extracted_batch = archive.extract_members_batch(
                    requested_members, extraction_dir, timeout=900,
                )
                content_compare_metrics["archiveBatchMembersExtracted"] += len(extracted_batch)
                trace("fomod_archive_batch_extract_completed",
                      archiveReader=archive._reader_name,
                      membersRequested=len(requested_members),
                      membersExtracted=len(extracted_batch),
                      returnCode=getattr(archive, "_last_batch_extract_stats", {}).get("returnCode"),
                      durationSeconds=round(time.perf_counter() - batch_started, 3))
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, NotImplementedError) as exc:
                trace("fomod_archive_batch_extract_failed",
                      archiveReader=archive._reader_name,
                      membersRequested=len(requested_members),
                      reason=str(exc)[:300])
                extracted_batch = {}
            compare_pending_checks(extracted_batch)
    elif pending_content_checks and archive._is_zip_archive:
        # Reading the directory of a large ZIP once per member is expensive.
        with zipfile.ZipFile(archive.path, "r") as shared_zip:
            archive._shared_zip = shared_zip
            try:
                compare_pending_checks(None)
            finally:
                archive._shared_zip = None
    else:
        compare_pending_checks(None)

    # Finalize the target-level evidence after CRC rejects and batched byte
    # confirmations have been merged. No target is considered exact merely
    # because CRCs matched; it must appear in contentMatchSources.
    for row in target_evidence.values():
        if row.get("state") != "content_pending":
            continue
        matches = row["contentMatchSources"]
        unreadable = row["unreadableSources"]
        crc_survivors = row.get("crcMatchSources") or []
        if unreadable:
            target_evidence_unreadable += 1
        if matches:
            if unreadable:
                row["state"] = "content_matches_with_unreadable_sources"
            else:
                row["state"] = "content_discriminates" if len(matches) == 1 else "content_matches_multiple"
            if len(matches) == 1 and len(crc_survivors) > 1 and not unreadable:
                target_evidence_content_discriminated += 1
        elif unreadable:
            row["state"] = "content_unavailable"
        else:
            # Installed bytes differ from every same-sized archive variant.
            # Treat this as a possible post-install edit, not as evidence
            # against every FOMOD option.
            row["state"] = "content_unmatched"
            target_evidence_unmatched += 1

    target_evidence_state_counts: dict[str, int] = {}
    target_evidence_samples: list[dict[str, Any]] = []
    for target, row in sorted(target_evidence.items()):
        evidence_state = str(row.get("state") or "unknown")
        target_evidence_state_counts[evidence_state] = target_evidence_state_counts.get(evidence_state, 0) + 1
        if len(target_evidence_samples) < 100:
            target_evidence_samples.append({
                "target": target, "state": evidence_state,
                "installedSize": row.get("installedSize"),
                "sourceCount": len(row.get("sourceMembers") or []),
                "sizeMatchCount": len(row.get("sizeMatchSources") or []),
                "crcMatchCount": len(row.get("crcMatchSources") or []),
                "contentMatchCount": len(row.get("contentMatchSources") or []),
                "contentMismatchCount": len(row.get("contentMismatchSources") or []),
                "crcUnavailableCount": len(row.get("crcUnavailableSources") or []),
                "unreadableCount": len(row.get("unreadableSources") or []),
            })
    unknown_evidence_target_count = sum(
        1 for row in target_evidence.values()
        if row.get("state") in {"unknown_installed_path", "unknown_installed_size", "content_unavailable"}
        or bool(row.get("unreadableSources"))
    )
    # Freeze evidence membership once. The lower-bound pruner revisits these
    # classifications at thousands of search nodes; building temporary sets
    # from lists inside that loop is avoidable Python allocation.
    for evidence_row in target_evidence.values():
        evidence_row["_sizeMatchSet"] = frozenset(evidence_row.get("sizeMatchSources") or ())
        evidence_row["_crcMatchSet"] = frozenset(evidence_row.get("crcMatchSources") or ())
        evidence_row["_contentMatchSet"] = frozenset(evidence_row.get("contentMatchSources") or ())
        evidence_row["_contentMismatchSet"] = frozenset(evidence_row.get("contentMismatchSources") or ())
        evidence_row["_unreadableSet"] = frozenset(evidence_row.get("unreadableSources") or ())
    informative_installed_targets = frozenset(
        target for target in (installed_present_targets & target_universe)
        if target_evidence.get(target, {}).get("state") in {
            "size_unique", "crc_unique", "byte_identical", "content_discriminates", "content_matches_multiple"
        }
    )
    trace("fomod_target_evidence_completed", targetsChecked=len(target_order),
          sizeDiscriminated=target_evidence_size_discriminated,
          crcDiscriminatedCandidates=target_evidence_crc_discriminated,
          crcUniqueTargets=target_evidence_crc_unique,
          crcAmbiguousTargets=target_evidence_crc_ambiguous,
          crcUnavailableTargets=target_evidence_crc_unavailable,
          contentDiscriminated=target_evidence_content_discriminated,
          byteIdenticalFiles=content_compare_metrics["exactMatches"],
          differentContentFiles=content_compare_metrics["contentMismatches"],
          byteContentMismatches=content_compare_metrics["byteContentMismatches"],
          unmatchedPossiblePostInstallEdits=target_evidence_unmatched,
          contentUnavailable=target_evidence_unreadable,
          sourceCandidatesChecked=target_evidence_source_candidates,
          crc32PrefilterChecks=content_compare_metrics["crc32PrefilterChecks"],
          crc32PrefilterRejects=content_compare_metrics["crc32PrefilterRejects"],
          byteComparisons=content_compare_metrics["comparisons"])

    last_prune_proof: dict[str, Any] = {}
    prune_calls = 0

    _WINNER_NEUTRAL, _WINNER_SIZE_MISMATCH, _WINNER_CONTENT_MISMATCH, _WINNER_UNMAPPED = range(4)
    prune_bit_by_key = dict(target_bit_by_key)

    def prune_bit(target: str) -> int:
        """Bit of one target; targets outside the known universe get their own."""
        bit = prune_bit_by_key.get(target)
        if bit is None:
            bit = prune_bit_by_key[target] = 1 << len(prune_bit_by_key)
        return bit

    def _prune_mask(targets: Iterable[str]) -> int:
        mask = 0
        for target in targets:
            mask |= prune_bit(target)
        return mask

    installed_present_mask = _prune_mask(installed_present_targets)
    ambiguous_installed_mask = _prune_mask(ambiguous_installed_targets)
    informative_installed_mask = _prune_mask(informative_installed_targets)
    # Final writers of the current branch, one bit per target. The integers are
    # immutable, so leaving a branch only restores the previous references.
    winner_mask_all = winner_size_mask = winner_content_mask = winner_unmapped_mask = 0
    active_blocks: list[_FomodFileBlock] = []
    highest_active_order: tuple[int, int] | None = None

    def _classify_winner(target: str, member: str) -> int:
        """Say which mismatch an installed target proves for this final writer."""
        if target not in installed_present_targets:
            return _WINNER_NEUTRAL
        evidence = target_evidence.get(target, {})
        state = str(evidence.get("state") or "not_present")
        size_sources = evidence.get("_sizeMatchSet", frozenset())
        if state == "size_unique":
            return _WINNER_NEUTRAL if member and member in size_sources else _WINNER_SIZE_MISMATCH
        if state == "crc_unique":
            crc_sources = evidence.get("_crcMatchSet", frozenset())
            return _WINNER_NEUTRAL if member and member in crc_sources else _WINNER_CONTENT_MISMATCH
        mismatch_sources = evidence.get("_contentMismatchSet", frozenset())
        if state in {"byte_identical", "content_discriminates", "content_matches_multiple"}:
            if member in evidence.get("_unreadableSet", frozenset()):
                return _WINNER_NEUTRAL
            if member in mismatch_sources:
                return _WINNER_CONTENT_MISMATCH
            if member not in size_sources:
                return _WINNER_SIZE_MISMATCH
            # score_install treats a size-matching, readable source that failed
            # exact comparison as a byte-content mismatch.
            return (_WINNER_NEUTRAL if member in evidence.get("_contentMatchSet", frozenset())
                    else _WINNER_CONTENT_MISMATCH)
        if state == "content_matches_with_unreadable_sources" and member in mismatch_sources:
            return _WINNER_CONTENT_MISMATCH
        # An unreadable or unclassified final source stays neutral; another
        # source may be responsible.
        return _WINNER_NEUTRAL

    def compile_file_blocks(rows: list[dict[str, Any]]) -> list[_FomodFileBlock]:
        """Group descriptor rows which are always installed together.

        One folder descriptor often expands to thousands of files with the same
        priority and sequence. The search handles such a block as a unit.
        """
        blocks: list[_FomodFileBlock] = []
        previous_key: tuple[Any, ...] | None = None
        for row in rows:
            order = (int(row.get("priority", 0) or 0), int(row.get("sequence", 0) or 0))
            key = (order, bool(row.get("alwaysInstall")), bool(row.get("installIfUsable")))
            if key != previous_key:
                blocks.append(_FomodFileBlock(*key))
                previous_key = key
            block = blocks[-1]
            target = str(row.get("target") or "").replace("\\", "/").strip("/").casefold()
            unsupported = str(row.get("unsupported") or "")
            missing_source = unsupported in {"archive_source_not_found", "folder_source_not_found"}
            if unsupported and target and not missing_source:
                block.unsupported_mask |= prune_bit(target)
            if row.get("emptyFolderMarker") or row.get("ignoredEmptySource"):
                continue
            if unsupported == "ambiguous_archive_member" and target:
                # A genuinely absent archive source produces no output when MO2
                # skips the failed descriptor. An ambiguous source member can
                # still write its declared target and must remain an unknown
                # winning instruction until overwritten.
                block.add(target, dict(row, _unmappedSource=True))
            elif missing_source:
                # MO2 reports a missing source and skips that descriptor if the
                # user continues. The option may still set flags used by later
                # conditional installs, so do not bias selection away from it.
                continue
            elif unsupported:
                block.reasons.append((str(row.get("source") or row.get("location") or "file"), unsupported))
            elif row.get("member") and row.get("target"):
                block.add(target, row)
        for block in blocks:
            for target, item in block.items.items():
                bit = prune_bit(target)
                block.mask |= bit
                if item.get("_unmappedSource"):
                    block.unmapped_mask |= bit
                    continue
                winner_class = _classify_winner(target, str(item.get("member") or ""))
                if winner_class == _WINNER_SIZE_MISMATCH:
                    block.size_mask |= bit
                elif winner_class == _WINNER_CONTENT_MISMATCH:
                    block.content_mask |= bit
        return blocks

    def push_block(block: _FomodFileBlock) -> None:
        """Install one block with MO2's stable priority/XML order."""
        nonlocal winner_mask_all, winner_size_mask, winner_content_mask, winner_unmapped_mask
        nonlocal highest_active_order
        mask = block.mask
        if not mask:
            return
        if highest_active_order is None or block.order >= highest_active_order:
            highest_active_order = block.order
        else:
            for other in active_blocks:
                if other.order > block.order:
                    mask &= ~other.mask
        active_blocks.append(block)
        keep = ~mask
        winner_mask_all |= mask
        winner_size_mask = (winner_size_mask & keep) | (block.size_mask & mask)
        winner_content_mask = (winner_content_mask & keep) | (block.content_mask & mask)
        winner_unmapped_mask = (winner_unmapped_mask & keep) | (block.unmapped_mask & mask)

    def winner_state() -> tuple[Any, ...]:
        return (len(active_blocks), highest_active_order, winner_mask_all,
                winner_size_mask, winner_content_mask, winner_unmapped_mask)

    def restore_winners(state: tuple[Any, ...]) -> None:
        nonlocal winner_mask_all, winner_size_mask, winner_content_mask, winner_unmapped_mask
        nonlocal highest_active_order
        (block_count, highest_active_order, winner_mask_all,
         winner_size_mask, winner_content_mask, winner_unmapped_mask) = state
        del active_blocks[block_count:]

    def prune_if_provably_worse(future_target_mask: int, unknown_target_mask: int = 0) -> bool:
        """Prune only when already-fixed final winners force more mismatches than the best.

        Targets that later groups/patterns could still write are excluded. For fixed
        targets, this lower bound uses the same MO2 priority/XML sequence winner as
        final scoring, and includes byte-content mismatches already proven in Stage 3.
        Unknown, unreadable and possible post-install-edited targets remain neutral.
        """
        nonlocal pruned_branches, content_evidence_pruned_branches, prune_calls
        prune_calls += 1
        if prune_calls % 64 == 0:
            check_thread_cancelled()
        if best_key is None:
            return False
        # One bit per target replaces a walk over every output file of the mod
        # at each search node; push_block maintains the masks.
        relevant_mask = ~(future_target_mask | unknown_target_mask
                          | ambiguous_installed_mask | winner_unmapped_mask)
        fixed_mask = winner_mask_all & relevant_mask
        guaranteed_missing = (fixed_mask & ~installed_present_mask).bit_count()
        guaranteed_extra = (informative_installed_mask & relevant_mask & ~winner_mask_all).bit_count()
        guaranteed_size_mismatches = (fixed_mask & winner_size_mask).bit_count()
        guaranteed_content_mismatches = (fixed_mask & winner_content_mask).bit_count()

        lower_bound_without_content = (guaranteed_missing + guaranteed_extra
                                        + guaranteed_size_mismatches)
        lower_bound = lower_bound_without_content + guaranteed_content_mismatches
        if lower_bound > int(best_key[0]):
            pruned_branches += 1
            last_prune_proof.clear()
            last_prune_proof.update({
                "reason": "fixed_output_mismatch_lower_bound_exceeds_best",
                "lowerBound": lower_bound,
                "bestMismatchCount": int(best_key[0]),
                "guaranteedMissingTargets": guaranteed_missing,
                "guaranteedExtraTargets": guaranteed_extra,
                "guaranteedSizeMismatches": guaranteed_size_mismatches,
                "guaranteedContentMismatches": guaranteed_content_mismatches,
                "futureWritableTargetCount": int(future_target_mask.bit_count()),
            })
            if lower_bound_without_content <= int(best_key[0]) and guaranteed_content_mismatches:
                content_evidence_pruned_branches += 1
            if pruned_branches % 5000 == 0:
                trace("fomod_simulation_progress", nodesVisited=visited, nodeLimit=node_limit,
                      completeCandidates=candidate_count, prunedBranches=pruned_branches,
                      contentEvidencePrunedBranches=content_evidence_pruned_branches,
                      stage="branch_pruning")
            return True
        return False

    # Search state is now depth-first and reversible. Instead of copying the
    # complete flags/instructions/records/reason collections for every branch,
    # apply only the branch's changes and restore the old values on return.
    _NO_PREVIOUS_FLAG = object()

    def restore_flags(flags: dict[str, str], undo: list[tuple[str, Any]], mark: int) -> None:
        while len(undo) > mark:
            name, previous = undo.pop()
            if previous is _NO_PREVIOUS_FLAG:
                flags.pop(name, None)
            else:
                flags[name] = previous

    def set_flag_with_undo(flags: dict[str, str], undo: list[tuple[str, Any]],
                           name: str, value: str) -> None:
        undo.append((name, flags.get(name, _NO_PREVIOUS_FLAG)))
        flags[name] = value

    def push_plugin_files(uncertainty_reasons: list[str], plugin_row: dict[str, Any],
                          selected: bool, usable: bool) -> None:
        for block in plugin_blocks[id(plugin_row)]:
            if selected or block.always_install or (block.install_if_usable and usable):
                push_block(block)
                uncertainty_reasons.extend(
                    f"{plugin_row['name']}/{source}:{reason}" for source, reason in block.reasons)

    def score_install(uncertainty_reasons: list[str]) -> dict[str, Any]:
        # MO2's native FOMOD installer uses a stable ascending-priority sort;
        # the descriptor's XML parse sequence breaks equal-priority ties.
        # Rows of one block share both values, so whole blocks can be ordered.
        ordered_blocks = sorted(active_blocks, key=lambda block: block.order)
        output_tree: dict[str, dict[str, Any]] = {}
        for block in ordered_blocks:
            output_tree.update(block.items)

        # The ordered blocks determine every final writer including its source,
        # location and ordering. The archive/folder evidence is constant for
        # this run, so a hit can safely reuse the comparison metrics.
        cache_key = (tuple(id(block) for block in ordered_blocks),
                     tuple(sorted(set(uncertainty_reasons))))
        cached = score_cache.get(cache_key)
        if cached is not None:
            return {**cached, "outputTree": output_tree}

        expected_targets = set(output_tree)
        unmapped_winners = {target for target, item in output_tree.items()
                            if item.get("_unmappedSource")
                            and target not in ambiguous_archive_descriptor_targets}
        # Unknown installed-path evidence is a target-wide uncertainty, not a
        # penalty tied to whichever candidate happens to emit that target.
        # It is added as a constant to every candidate's score below.
        # These sets preserve the old per-target decision order while moving
        # the large membership-only part of the score into C-level set ops.
        unknown_target_set = unmapped_winners & target_universe
        missing_target_set = (expected_targets - installed_present_targets) - unknown_target_set - ambiguous_installed_targets
        informative_states = {"size_unique", "crc_unique", "byte_identical", "content_discriminates", "content_matches_multiple"}
        extra_target_set = {
            target for target in ((installed_present_targets & target_universe) - expected_targets
                                  - ambiguous_installed_targets)
            if target_evidence.get(target, {}).get("state") in informative_states
        }
        neutral_extra_targets = ((installed_present_targets & target_universe) - expected_targets
                                 - ambiguous_installed_targets) - extra_target_set

        missing = len(missing_target_set)
        extra = len(extra_target_set)
        size_mismatches = content_mismatches = 0
        diagnostic_size_mismatches = 0
        size_only_targets = 0
        crc_only_targets = 0
        modified_size_targets = 0
        unmatched_content_targets = 0
        matched = 0
        unknown = len(unknown_target_set) + unknown_evidence_target_count
        mismatch_samples: list[dict[str, Any]] = []
        unknown_samples: list[dict[str, Any]] = []
        for target in sorted(missing_target_set)[:30]:
            mismatch_samples.append({"target": target,
                                     "kind": "simulated_output_missing_from_installed_folder"})
        for target in sorted(extra_target_set)[:max(0, 30 - len(mismatch_samples))]:
            mismatch_samples.append({"target": target,
                                     "kind": "installed_output_not_produced_by_simulation"})

        if len(unknown_samples) < 30:
            for target in sorted(unknown_target_set)[:30]:
                if target in unmapped_winners:
                    reason = "ambiguous_archive_source_is_final_writer"
                elif target in ambiguous_installed_targets:
                    reason = "installed_path_ambiguous_or_unverified"
                else:
                    reason = "installed_file_stat_failed"
                unknown_samples.append({"target": target, "reason": reason})

        # All competing source members were size-filtered and, where needed,
        # compared once in Stage 3. Candidate scoring is now pure in-memory set
        # membership; no repeated archive decompression or installed-file reads.
        for target in sorted(expected_targets & installed_present_targets):
            if target in unknown_target_set:
                continue
            target_row = target_evidence.get(target, {})
            state = str(target_row.get("state") or "not_present")
            expected_member = str(output_tree[target].get("member") or "")
            size_sources = set(target_row.get("sizeMatchSources") or [])
            content_sources = set(target_row.get("contentMatchSources") or [])
            unreadable_sources = set(target_row.get("unreadableSources") or [])
            expected_size = output_tree[target].get("size")
            installed_size = installed_evidence[target]["size"]
            if state == "size_unmatched":
                modified_size_targets += 1
                diagnostic_size_mismatches += int(isinstance(expected_size, int) and expected_size >= 0
                                                  and expected_size != installed_size)
                continue
            if state == "content_unmatched":
                unmatched_content_targets += 1
                continue
            if state in {"content_unavailable", "unknown_installed_path", "unknown_installed_size"}:
                # This uncertainty is already included as a target-wide
                # constant in unknownCount. If any competing source could not
                # be read, even readable sources that differ cannot disprove
                # the unreadable alternative; keep this target neutral for all
                # candidates instead of treating the last unreadable source as
                # a positively identified choice.
                if len(unknown_samples) < 30:
                    unknown_samples.append({"target": target,
                                            "reason": "content_or_installed_metadata_unavailable"})
                continue
            if state == "size_unique":
                # Backward-compatible fallback for any legacy in-memory report.
                if expected_member in size_sources:
                    matched += 1
                    size_only_targets += 1
                else:
                    size_mismatches += 1
                    if len(mismatch_samples) < 30:
                        mismatch_samples.append({"target": target, "kind": "uncompressed_size_source_mismatch"})
                continue
            if state == "crc_unique":
                crc_sources = set(target_row.get("crcUniqueSources") or [])
                if expected_member in crc_sources:
                    matched += 1
                    crc_only_targets += 1
                else:
                    content_mismatches += 1
                    if len(mismatch_samples) < 30:
                        mismatch_samples.append({"target": target, "kind": "crc32_source_mismatch"})
                continue
            if state == "content_matches_with_unreadable_sources":
                if expected_member in content_sources:
                    matched += 1
                elif expected_member in unreadable_sources:
                    # Unknown alternatives remain tied with exact matches; the
                    # target-wide uncertainty count is common to every branch.
                    pass
                elif expected_member in set(target_row.get("contentMismatchSources") or []):
                    content_mismatches += 1
                    if len(mismatch_samples) < 30:
                        mismatch_samples.append({"target": target, "kind": "byte_content_mismatch"})
                continue
            if state in {"byte_identical", "content_discriminates", "content_matches_multiple"}:
                if expected_member in content_sources:
                    matched += 1
                elif expected_member in unreadable_sources:
                    unknown += 1
                    if len(unknown_samples) < 30:
                        unknown_samples.append({"target": target, "reason": "expected_archive_source_unreadable"})
                elif expected_member in size_sources:
                    content_mismatches += 1
                    if len(mismatch_samples) < 30:
                        mismatch_samples.append({"target": target, "kind": "byte_content_mismatch"})
                else:
                    size_mismatches += 1
                    if len(mismatch_samples) < 30:
                        mismatch_samples.append({"target": target, "kind": "uncompressed_size_mismatch",
                                                 "installedSize": installed_size,
                                                 "archiveSize": expected_size})
                continue
            # No mapped archive source is associated with this target (e.g. an
            # unsupported descriptor). Preserve uncertainty rather than bias.
            unknown += 1
            if len(unknown_samples) < 30:
                unknown_samples.append({"target": target, "reason": "target_evidence_unavailable"})

        if uncertainty_reasons:
            unknown += len(set(uncertainty_reasons))
        if candidate_count % 50 == 0:
            trace("fomod_simulation_scoring_progress", completeCandidates=candidate_count,
                  sizeTargetsChecked=len(expected_targets & installed_present_targets),
                  byteContentComparisons=content_compare_metrics["comparisons"],
                  bytesCompared=content_compare_metrics["bytesCompared"])
        mismatch_total = missing + size_mismatches + content_mismatches + extra
        result = {
            "mismatchCount": mismatch_total,
            "unknownCount": unknown,
            "matchedTargetCount": matched,
            "missingTargets": missing,
            "sizeMismatches": size_mismatches + diagnostic_size_mismatches,
            "selectionSizeMismatches": size_mismatches,
            # Keep the legacy field name for report compatibility; the primary
            # simulator now compares bytes directly instead of calculating hashes.
            "hashMismatches": content_mismatches,
            "contentMismatches": content_mismatches,
            "extraTargets": extra,
            "diagnosticSizeMismatches": diagnostic_size_mismatches,
            "sizeOnlyTargets": size_only_targets,
            "crcOnlyTargets": crc_only_targets,
            "modifiedSizeTargets": modified_size_targets,
            "unmatchedContentTargets": unmatched_content_targets,
            "neutralExtraTargets": len(neutral_extra_targets),
            "outputFileCount": len(output_tree),
            "uncertaintyReasons": sorted(set(uncertainty_reasons)),
            "mismatchSamples": mismatch_samples,
            "unknownSamples": unknown_samples,
            "outputTree": output_tree,
        }
        if len(score_cache) >= max_score_cache_entries:
            score_cache.clear()
        score_cache[cache_key] = {key: value for key, value in result.items() if key != "outputTree"}
        return result

    def keep_solution(group_records: list[dict[str, Any]], uncertainty_reasons: list[str]) -> None:
        nonlocal candidate_count, best_key, best_solutions, best_solutions_overflow
        candidate_count += 1
        score = score_install(uncertainty_reasons)
        # Do not reward a candidate merely for emitting more files. Missing
        # outputs and wrong outputs are already mismatches; matched counts are
        # diagnostic only and must not break a genuine tie between choices.
        key = (int(score["mismatchCount"]), int(score["unknownCount"]))
        summary = {"groups": [dict(row) for row in group_records], "score": score}
        if best_key is None or key < best_key:
            best_key = key
            best_solutions = [summary]
            best_solutions_overflow = False
        elif key == best_key:
            if len(best_solutions) < max_retained_solutions:
                best_solutions.append(summary)
            else:
                best_solutions_overflow = True

    def enumerate_conditionals(flags: dict[str, str], group_records: list[dict[str, Any]],
                                uncertainty_reasons: list[str]) -> None:
        # No wizard group is left, so the flags and with them every pattern
        # state and every set of still writable targets are fixed.
        states = [_conditional_pattern_state(pattern, flags) for pattern in conditional_patterns]
        future_masks = [0] * (len(states) + 1)
        for index in range(len(states) - 1, -1, -1):
            future_masks[index] = future_masks[index + 1] | (
                0 if states[index] is False else conditional_pattern_target_masks[index])
        install_conditionals(states, future_masks, group_records, uncertainty_reasons, 0)

    def install_conditionals(states: list[bool | None], future_masks: list[int],
                             group_records: list[dict[str, Any]],
                             uncertainty_reasons: list[str], pattern_index: int) -> None:
        nonlocal visited, budget_exhausted
        if budget_exhausted:
            return
        if prune_if_provably_worse(future_masks[pattern_index]):
            return
        visited += 1
        if visited > node_limit:
            budget_exhausted = True
            return
        if visited % 5000 == 0:
            trace("fomod_simulation_progress", nodesVisited=visited, nodeLimit=node_limit,
                  completeCandidates=candidate_count, prunedBranches=pruned_branches,
                  stage="conditional_patterns")
        if pattern_index >= len(conditional_patterns):
            keep_solution(group_records, uncertainty_reasons)
            return
        state = states[pattern_index]
        for should_install in ([True, False] if state is None else [state]):
            reason_mark = len(uncertainty_reasons)
            winner_mark = winner_state()
            if should_install:
                for block in conditional_blocks[pattern_index]:
                    push_block(block)
                    uncertainty_reasons.extend(
                        f"conditional_pattern_{pattern_index}:{reason}" for _source, reason in block.reasons)
            install_conditionals(states, future_masks, group_records,
                                 uncertainty_reasons, pattern_index + 1)
            del uncertainty_reasons[reason_mark:]
            restore_winners(winner_mark)
            if budget_exhausted:
                return

    def _option_evidence_priority(plugin_row: dict[str, Any]) -> int:
        """Return an ordering hint from one-time path/size/byte evidence.

        This value only controls which legal choice is examined first. It is
        deliberately never used to remove a choice or to declare a selection.
        """
        score = 0
        for descriptor in plugin_row.get("files", []):
            target = str(descriptor.get("target") or "").replace("\\", "/").strip("/").casefold()
            member = str(descriptor.get("member") or "")
            if not target or not member:
                continue
            evidence = target_evidence.get(target, {})
            state = str(evidence.get("state") or "")
            if evidence.get("ambiguousArchiveSource"):
                continue
            if state in {"byte_identical", "content_discriminates", "content_matches_multiple"}:
                if member in set(evidence.get("contentMatchSources") or []):
                    score += 100
            elif state == "crc_unique" and member in set(evidence.get("crcUniqueSources") or []):
                score += 75
            elif state == "size_unique" and member in set(evidence.get("sizeMatchSources") or []):
                score += 25
        return score

    def search_group(step_index: int, group_index: int, flags: dict[str, str],
                     group_records: list[dict[str, Any]], uncertainty_reasons: list[str]) -> None:
        nonlocal visited, budget_exhausted, raw_selection_branch_count
        nonlocal reduced_selection_branch_count, generated_selection_branch_count
        nonlocal collapsed_selection_branches, plugin_state_combo_count
        nonlocal evidence_priority_decisions, evidence_prioritized_branches
        nonlocal evidence_priority_cache_hits, evidence_priority_cache_misses
        nonlocal option_evidence_priority_descriptor_checks
        if budget_exhausted:
            return
        future_group_mask = future_group_target_masks_by_position.get((step_index, group_index), 0)
        future_flag_names = future_flag_names_by_position.get((step_index, group_index), frozenset())
        future_conditional_mask = _possible_future_conditional_target_mask(flags, future_flag_names, 0)
        future_target_mask = future_group_mask | future_conditional_mask
        if prune_if_provably_worse(future_target_mask):
            return
        visited += 1
        if visited > node_limit:
            budget_exhausted = True
            return
        if visited % 5000 == 0:
            trace("fomod_simulation_progress", nodesVisited=visited, nodeLimit=node_limit,
                  completeCandidates=candidate_count, prunedBranches=pruned_branches,
                  stage="wizard_groups")
        if step_index >= len(steps):
            enumerate_conditionals(flags, group_records, uncertainty_reasons)
            return
        step = steps[step_index]
        if group_index == 0:
            step_state = _cached_element_condition_state(
                step["element"], flags, ("step", step_index)
            )
        else:
            step_state = True
        if group_index == 0 and step_state is False:
            trace("fomod_simulation_step_skipped", step=step["name"], reason="visibility_condition_false")
            # Preserve the fact that every group in this step is known to be
            # hidden. These rows are visibility evidence, not user selections;
            # the Vortex comparator can therefore distinguish hidden empty
            # groups from visible groups that were not reconstructed.
            marker_start = len(group_records)
            for hidden_group in step["groups"]:
                group_records.append({
                    "stepName": step["name"], "groupName": hidden_group["name"], **hidden_group["occurrence"],
                    "groupType": hidden_group["type"], "selectedPlugins": [],
                    "deselectedPlugins": [], "availablePlugins": [],
                    "visibility": False, "selectionCompleteness": "not_applicable_hidden",
                })
            search_group(step_index + 1, 0, flags, group_records, uncertainty_reasons)
            del group_records[marker_start:]
            return
        if group_index == 0 and step_state is None:
            # Search the hidden path first, then the visible path below. The
            # final installed output can distinguish these cases. Record a
            # hidden marker on this branch so best-solution comparison can
            # prove whether the group is truly not applicable.
            marker_start = len(group_records)
            for hidden_group in step["groups"]:
                group_records.append({
                    "stepName": step["name"], "groupName": hidden_group["name"], **hidden_group["occurrence"],
                    "groupType": hidden_group["type"], "selectedPlugins": [],
                    "deselectedPlugins": [], "availablePlugins": [],
                    "visibility": False, "selectionCompleteness": "not_applicable_hidden",
                })
            search_group(step_index + 1, 0, flags, group_records, uncertainty_reasons)
            del group_records[marker_start:]
            if budget_exhausted:
                return
        if group_index >= len(step["groups"]):
            search_group(step_index + 1, 0, flags, group_records, uncertainty_reasons)
            return
        group = step["groups"][group_index]
        group_state = _cached_element_condition_state(
            group["element"], flags, ("group", step_index, group_index)
        )
        if group_state is False:
            marker_index = len(group_records)
            group_records.append({
                "stepName": step["name"], "groupName": group["name"], **group["occurrence"],
                "groupType": group["type"], "selectedPlugins": [],
                "deselectedPlugins": [], "availablePlugins": [],
                "visibility": False, "selectionCompleteness": "not_applicable_hidden",
            })
            search_group(step_index, group_index + 1, flags, group_records, uncertainty_reasons)
            del group_records[marker_index:]
            return
        if group_state is None:
            # Explore the hidden case; the visible case is processed below.
            # Keep explicit visibility evidence in each branch so the final
            # best-solution set can prove hidden vs visible instead of dropping
            # the group and later treating it as a missing Vortex selection.
            marker_index = len(group_records)
            group_records.append({
                "stepName": step["name"], "groupName": group["name"], **group["occurrence"],
                "groupType": group["type"], "selectedPlugins": [],
                "deselectedPlugins": [], "availablePlugins": [],
                "visibility": False, "selectionCompleteness": "not_applicable_hidden",
            })
            search_group(step_index, group_index + 1, flags, group_records, uncertainty_reasons)
            del group_records[marker_index:]
            if budget_exhausted:
                return

        plugins = group["plugins"]
        if not plugins:
            uncertainty_reasons.append(f"group_without_plugins:{step['name']}/{group['name']}")
            search_group(step_index, group_index + 1, flags, group_records, uncertainty_reasons)
            uncertainty_reasons.pop()
            return
        names = [plugin["name"] for plugin in plugins]
        decided = {name: proven[step_index, group_index, number] for number, name in enumerate(names)
                   if (step_index, group_index, number) in proven} if proven else {}
        domains = _cached_plugin_state_domains(step_index, group_index, plugins, flags)
        for state_combo in itertools.product(*domains):
            plugin_state_combo_count += 1
            # Count plugin-state products as search work too. Some malformed or
            # highly conditional descriptors can generate many state products
            # that yield no legal selection and therefore never recurse into
            # search_group; those must still be covered by the same hard budget.
            visited += 1
            if visited > node_limit:
                budget_exhausted = True
                trace("fomod_simulation_budget_exhausted", nodesVisited=visited,
                      nodeLimit=node_limit, completeCandidates=candidate_count,
                      stage="plugin_state_products")
                return
            if visited % 5000 == 0:
                trace("fomod_simulation_progress", nodesVisited=visited, nodeLimit=node_limit,
                      completeCandidates=candidate_count, prunedBranches=pruned_branches,
                      stage="plugin_state_products")
            option_priority_key = (step_index, group_index)
            option_priority = option_evidence_priority_cache.get(option_priority_key)
            if option_priority is not None:
                evidence_priority_cache_hits += 1
            else:
                evidence_priority_cache_misses += 1
                option_priority = {str(plugin_row["name"]): _option_evidence_priority(plugin_row)
                                   for plugin_row in plugins}
                if len(option_evidence_priority_cache) >= max_evidence_priority_cache_entries:
                    option_evidence_priority_cache.clear()
                option_evidence_priority_cache[option_priority_key] = option_priority
                option_evidence_priority_descriptor_checks += sum(
                    len(plugin_row.get("files", [])) for plugin_row in plugins
                )
                if len(set(option_priority.values())) > 1 and any(option_priority.values()):
                    evidence_priority_decisions += 1
                    evidence_prioritized_branches += len(plugins)
                    ordered_options = sorted(option_priority.items(), key=lambda item: item[1], reverse=True)
                    trace("fomod_selection_branches_prioritized", step=step["name"],
                          group=group["name"], pluginCount=len(plugins),
                          cacheHit=False, rankingMethod="option_level_installed_evidence",
                          optionPriorities=[{"plugin": name, "evidenceHint": score}
                                            for name, score in ordered_options[:20]],
                          firstBranches=[{"selectedPlugins": [name], "evidenceHint": score}
                                         for name, score in ordered_options[:8]])
            partial_prune_callback = None
            normalized_group_type_for_search = str(group["type"] or "SelectAny").casefold()
            if (normalized_group_type_for_search in {"selectany", "selectatleastone"}
                    and option_priority is not None):
                variant_by_name = {str(plugin_row["name"]): variant
                                   for plugin_row, variant in zip(plugins, state_combo)}
                target_mask_by_plugin_name = {
                    str(plugin_row["name"]): plugin_target_masks[id(plugin_row)] for plugin_row in plugins
                }
                after_current_group_mask = future_group_target_masks_by_position.get(
                    (step_index, group_index + 1), 0
                )
                partial_conditional_mask = _possible_future_conditional_target_mask(
                    flags, future_flag_names, 0
                )

                def partial_prune_callback(selected_partial: tuple[str, ...],
                                           assigned_optional: tuple[str, ...],
                                           remaining_optional: tuple[str, ...]) -> bool:
                    nonlocal visited, budget_exhausted, partial_selection_pruned_branches
                    if budget_exhausted:
                        return True
                    if decided and any(decided.get(name, name in selected_partial) is not (name in selected_partial)
                                       for name in assigned_optional):
                        return True
                    visited += 1
                    if visited > node_limit:
                        budget_exhausted = True
                        trace("fomod_simulation_budget_exhausted", nodesVisited=visited,
                              nodeLimit=node_limit, completeCandidates=candidate_count,
                              stage="partial_group_selection", step=step["name"],
                              group=group["name"],
                              generatedSelectionBranches=generated_selection_branch_count)
                        return True
                    if visited % 1000 == 0:
                        trace("fomod_simulation_progress", nodesVisited=visited, nodeLimit=node_limit,
                              completeCandidates=candidate_count, prunedBranches=pruned_branches,
                              partialSelectionPrunedBranches=partial_selection_pruned_branches,
                              stage="partial_group_selection", step=step["name"],
                              group=group["name"])

                    remaining_names = set(remaining_optional)
                    assigned_names = set(names).difference(remaining_names)
                    selected_names = set(selected_partial)
                    possible_future_mask = after_current_group_mask | partial_conditional_mask
                    for remaining_name in remaining_names:
                        possible_future_mask |= target_mask_by_plugin_name.get(remaining_name, 0)

                    partial_unknown_mask = 0
                    preview_mark = winner_state()
                    try:
                        # Rebuild only this small current-group prefix over the
                        # already committed parent winners. All assigned plugin
                        # rows are replayed in XML order, including automatic
                        # alwaysInstall/installIfUsable descriptors on options
                        # which have been deselected.
                        for preview_row, preview_variant in zip(plugins, state_combo):
                            preview_name = str(preview_row["name"])
                            if preview_name not in assigned_names:
                                continue
                            preview_usable, preview_type, _preview_unknown = preview_variant
                            preview_selected = preview_name in selected_names
                            for block in plugin_blocks[id(preview_row)]:
                                if (preview_selected or block.always_install
                                        or (block.install_if_usable
                                            and preview_usable and preview_type != "notusable")):
                                    push_block(block)
                                    partial_unknown_mask |= block.unsupported_mask
                        should_prune = prune_if_provably_worse(possible_future_mask, partial_unknown_mask)
                    finally:
                        restore_winners(preview_mark)
                    if should_prune:
                        partial_selection_pruned_branches += 1
                        proof_reason = str(last_prune_proof.get("reason") or "proven_lower_bound")
                        partial_selection_prune_reason_counts[proof_reason] = (
                            partial_selection_prune_reason_counts.get(proof_reason, 0) + 1
                        )
                        if len(partial_selection_prune_samples) < 200:
                            partial_selection_prune_samples.append({
                                "stepName": step["name"], "groupName": group["name"],
                                "selectedOptions": list(selected_partial),
                                "assignedOptionalCount": len(assigned_optional),
                                "remainingOptionalCount": len(remaining_optional),
                                **last_prune_proof,
                            })
                        return True
                    return False

            filtered_no_effect_names: list[str] = []
            selections_for_combo, raw_count, reduced_count, collapsed_count = _collapsed_group_selection_sets(
                group["type"], plugins, list(state_combo), option_priority=option_priority,
                partial_prune=partial_prune_callback,
                filtered_no_effect_sink=filtered_no_effect_names,
            )
            filtered_names_key = tuple(sorted(set(filtered_no_effect_names), key=str.casefold))
            if filtered_names_key:
                event_key = (str(step["name"]), str(group["name"]), filtered_names_key)
                if event_key not in filtered_effectless_option_keys:
                    filtered_effectless_option_keys.add(event_key)
                    filter_record = {
                        "stepName": str(step["name"]), "groupName": str(group["name"]),
                        "groupType": str(group["type"]),
                        "filteredOptions": list(filtered_names_key),
                        "reason": "no_file_output_no_automatic_install_no_flags_no_unsupported_or_empty_folder_effect; group_cardinality_allows_omission",
                    }
                    filtered_effectless_option_records.append(filter_record)
                    trace(
                        "fomod_effectless_options_filtered", level="INFO",
                        message=(f"Ignored {len(filtered_names_key)} no-effect option(s) in "
                                 f"{step['name']} / {group['name']}; they write no files, set no flags, "
                                 "and the group rules allow them to be omitted."),
                        **filter_record,
                    )
            raw_selection_branch_count += raw_count
            reduced_selection_branch_count += reduced_count
            collapsed_selection_branches += collapsed_count
            if reduced_count == 0:
                invalid_reason = (
                    "required_options_conflict_with_single_choice_group"
                    if str(group["type"]).casefold() in {"selectexactlyone", "selectatmostone"}
                    and sum(1 for usable, kind, _unknown in state_combo if usable and kind == "required") > 1
                    else "select_exactly_one_has_no_selectable_option"
                    if str(group["type"]).casefold() == "selectexactlyone"
                    else "select_at_least_one_has_no_selectable_option"
                    if str(group["type"]).casefold() == "selectatleastone"
                    else "no_valid_selection_for_group_constraints"
                )
                invalid_group_constraints.append({
                    "stepName": step["name"], "groupName": group["name"],
                    "groupType": group["type"], "reason": invalid_reason,
                    "requiredPlugins": [name for name, state in zip(names, state_combo)
                                        if state[0] and state[1] == "required"],
                    "unusablePlugins": [name for name, state in zip(names, state_combo)
                                        if not state[0] or state[1] == "notusable"],
                })
                trace("fomod_group_constraints_inconsistent", step=step["name"],
                      group=group["name"], groupType=group["type"], reason=invalid_reason)
                continue

            normalized_group_type = str(group["type"] or "SelectAny").casefold()
            required_plugins = [name for name, state in zip(names, state_combo)
                                if state[0] and state[1] == "required"]
            unusable_plugins = [name for name, state in zip(names, state_combo)
                                if not state[0] or state[1] == "notusable"]
            forced_deselected: list[dict[str, str]] = [
                {"plugin": name, "reason": "plugin_type_not_usable"}
                for name in unusable_plugins
            ]
            if len(required_plugins) == 1 and normalized_group_type in {"selectexactlyone", "selectatmostone"}:
                forced_deselected.extend(
                    {"plugin": name, "reason": "required_choice_satisfies_group_cardinality"}
                    for name in names if name not in required_plugins and name not in unusable_plugins
                    and name not in filtered_no_effect_names
                )
            if normalized_group_type == "selectall":
                forced_selected_plugins = [name for name in names if name not in unusable_plugins]
                forced_deselected = []
                constraint_rule = "all_options_mandatorily_selected"
            elif normalized_group_type == "selectexactlyone":
                forced_selected_plugins = list(required_plugins)
                constraint_rule = "exactly_one_selectable_option"
            elif normalized_group_type == "selectatmostone":
                forced_selected_plugins = list(required_plugins)
                constraint_rule = "zero_or_one_selectable_option"
            elif normalized_group_type == "selectatleastone":
                forced_selected_plugins = list(required_plugins)
                if not required_plugins and sum(1 for state in state_combo if state[0] and state[1] != "notusable") == 1:
                    forced_selected_plugins = [name for name, state in zip(names, state_combo)
                                               if state[0] and state[1] != "notusable"]
                constraint_rule = "one_or_more_selectable_options"
            else:
                forced_selected_plugins = list(required_plugins)
                constraint_rule = "zero_or_more_selectable_options"
            original_selectable_option_count = sum(
                1 for state in state_combo if state[0] and state[1] != "notusable"
            )
            filtered_no_effect_selectable_count = sum(
                1 for name, state in zip(names, state_combo)
                if name in filtered_names_key and state[0] and state[1] != "notusable"
            )
            effective_selectable_option_count = max(
                0, original_selectable_option_count - filtered_no_effect_selectable_count
            )
            trace("fomod_group_constraints_propagated", step=step["name"], group=group["name"],
                  groupType=group["type"], rule=constraint_rule,
                  forcedSelected=forced_selected_plugins, forcedDeselected=forced_deselected,
                  originalOptionCount=len(names),
                  effectiveOptionCount=max(0, len(names) - len(filtered_names_key)),
                  originalSelectableOptionCount=original_selectable_option_count,
                  filteredNoEffectSelectableOptionCount=filtered_no_effect_selectable_count,
                  effectiveSelectableOptionCount=effective_selectable_option_count,
                  selectableOptionCount=effective_selectable_option_count,
                  noEffectOptionsFiltered=list(filtered_names_key),
                  searchOrder="installed_file_evidence_hint_only", evidenceUsedAsHardElimination=False)

            for selected, selection_equivalence_classes in selections_for_combo:
                generated_selection_branch_count += 1
                # Count every complete selection as search work. The old code
                # materialized the entire 2**N list before counting it; this
                # makes the budget apply while choices are generated.
                visited += 1
                if visited > node_limit:
                    budget_exhausted = True
                    trace("fomod_simulation_budget_exhausted", nodesVisited=visited,
                          nodeLimit=node_limit, completeCandidates=candidate_count,
                          stage="lazy_group_selection_generation", step=step["name"],
                          group=group["name"], generatedSelectionBranches=generated_selection_branch_count)
                    return
                if visited % 1000 == 0:
                    trace("fomod_simulation_progress", nodesVisited=visited, nodeLimit=node_limit,
                          completeCandidates=candidate_count, prunedBranches=pruned_branches,
                          stage="lazy_group_selection_generation", step=step["name"],
                          group=group["name"], generatedSelectionBranches=generated_selection_branch_count,
                          theoreticalReducedBranches=reduced_selection_branch_count)

                selected_set = set(selected)
                if any((name in selected_set) is not value for name, value in decided.items()):
                    continue
                record = {
                    "stepName": step["name"], "groupName": group["name"], **group["occurrence"],
                    "groupType": group["type"], "selectedPlugins": list(selected),
                    "deselectedPlugins": [name for name in names
                                          if name not in selected_set and name not in filtered_no_effect_names],
                    "availablePlugins": [name for name, state in zip(names, state_combo)
                                         if state[0] and state[1] != "notusable"],
                    "availabilityUncertainPlugins": [name for name, state in zip(names, state_combo)
                                                      if state[2]],
                    "filteredNoEffectPlugins": list(filtered_names_key),
                    "selectionCompleteness": ("excluding_no_effect_options" if filtered_names_key else "complete"),
                    "forcedSelectedPlugins": forced_selected_plugins,
                    "forcedDeselectedPlugins": forced_deselected,
                    "constraintRule": constraint_rule,
                    "selectionEquivalenceClasses": selection_equivalence_classes,
                    "visibility": True,
                }
                reason_mark = len(uncertainty_reasons)
                winner_mark = winner_state()
                flag_undo: list[tuple[str, Any]] = []
                group_records.append(record)
                # Replay in original plugin/XML order. The undo log restores
                # overwritten flags and output winners exactly after recursion.
                for plugin_row, variant in zip(plugins, state_combo):
                    usable, plugin_type, _unknown = variant
                    is_selected = plugin_row["name"] in selected_set
                    push_plugin_files(
                        uncertainty_reasons, plugin_row, is_selected, usable and plugin_type != "notusable",
                    )
                    if is_selected:
                        for flag_name, value in plugin_row["flags"]:
                            set_flag_with_undo(flags, flag_undo, flag_name, value)

                search_group(step_index, group_index + 1, flags, group_records, uncertainty_reasons)

                restore_flags(flags, flag_undo, 0)
                del uncertainty_reasons[reason_mark:]
                restore_winners(winner_mark)
                group_records.pop()
                if budget_exhausted:
                    return

    conditional_blocks = [compile_file_blocks(pattern["files"]) for pattern in conditional_patterns]
    plugin_blocks: dict[int, list[_FomodFileBlock]] = {}
    plugin_target_masks: dict[int, int] = {}
    for step in steps:
        for group in step["groups"]:
            for plugin_row in group["plugins"]:
                plugin_blocks[id(plugin_row)] = compile_file_blocks(plugin_row["files"])
                plugin_target_masks[id(plugin_row)] = sum(
                    target_bit_by_key.get(target, 0) for target in mapped_targets(plugin_row["files"]))
    uncertainty = list(initial_uncertainty)
    for block in compile_file_blocks(required_files):
        push_block(block)
        uncertainty.extend(f"requiredInstallFiles:{reason}" for _source, reason in block.reasons)
    trace("fomod_simulation_started", stepCount=len(steps), groupCount=sum(len(s["groups"]) for s in steps),
          conditionalPatternCount=len(conditional_patterns), targetCount=len(target_universe),
          emptyFolderMarkerCount=len(empty_folder_markers), nodeLimit=node_limit,
          ruleAnalysisGroupCount=len(rule_analysis_groups),
          effectlessOptionsFiltered=len({(row["stepName"], row["groupName"], name)
                                         for row in filtered_effectless_option_records
                                         for name in row.get("filteredOptions", [])}),
          effectlessOptionFilterGroups=len(filtered_effectless_option_records),
          archiveFileCount=len(archive_index.files), archiveCrc32Indexed=len(archive_index.crc32),
          installerSemantics="MO2_stable_priority_then_XML_descriptor_order")
    search_group(0, 0, {}, [], uncertainty)

    if budget_exhausted:
        trace("fomod_simulation_budget_exhausted", nodesVisited=visited, nodeLimit=node_limit,
              completeCandidates=candidate_count, prunedBranches=pruned_branches,
              bestScore=best_key)
    if not best_solutions:
        return {"status": "budget_exhausted" if budget_exhausted else "no_solution",
                "reason": "search_budget_exhausted" if budget_exhausted else "no_valid_installation_solution",
                "nodesVisited": visited, "candidateCount": candidate_count,
                "prunedBranches": pruned_branches,
                "nodeLimit": node_limit, "bestScore": best_key,
                "invalidGroupConstraints": invalid_group_constraints[:100],
                "emptyFolderMarkers": empty_folder_markers,
                "modelWarnings": sorted(set(model_warnings))}

    best_score = best_solutions[0]["score"] if best_solutions else {}
    trace("fomod_selection_certainty_started",
          bestSolutionCount=len(best_solutions),
          bestSolutionsOverflow=best_solutions_overflow,
          searchComplete=not budget_exhausted,
          bestMismatchCount=best_score.get("mismatchCount"),
          bestUnknownCount=best_score.get("unknownCount"))
    exact = bool(best_key and best_key[0] == 0 and best_key[1] == 0
                 and not best_score.get("modifiedSizeTargets")
                 and not best_score.get("unmatchedContentTargets")
                 and not best_score.get("neutralExtraTargets"))
    # Retain only group choices identical across every best-fitting simulation.
    def group_identity(key: tuple[str, str, int]) -> dict[str, Any]:
        return {"stepName": key[0], "groupName": key[1],
                **({"occurrence": key[2]} if key[2] > 1 else {})}

    group_maps: list[dict[tuple[str, str, int], dict[str, Any]]] = []
    for solution in best_solutions:
        group_maps.append({(str(row["stepName"]), str(row["groupName"]), int(row.get("occurrence", 1))): row
                           for row in solution["groups"]})
    common_records: list[dict[str, Any]] = []
    unresolved_groups: list[dict[str, Any]] = []
    all_group_keys = sorted(set().union(*(set(mapping) for mapping in group_maps)))
    for key in all_group_keys:
        rows = [mapping.get(key) for mapping in group_maps]
        if any(row is None for row in rows):
            unresolved_groups.append({**group_identity(key),
                                      "classification": "unresolved",
                                      "reason": "visibility_or_path_differs_between_best_simulations"})
            continue
        visibility_states = {row.get("visibility", True) for row in rows if row is not None}
        if len(visibility_states) > 1:
            unresolved_groups.append({**group_identity(key),
                                      "classification": "unresolved",
                                      "reason": "visibility_differs_between_best_simulations"})
            continue
        selected_sets = {tuple(row.get("selectedPlugins") or []) for row in rows if row is not None}
        equivalence_classes = [item for row in rows if row is not None
                               for item in (row.get("selectionEquivalenceClasses") or [])]
        deduped_equivalence: dict[tuple[str, ...], dict[str, Any]] = {}
        for item in equivalence_classes:
            names = tuple(sorted(str(name) for name in item.get("equivalentPlugins", [])))
            if len(names) > 1:
                deduped_equivalence[names] = dict(item)
        availability_uncertain = sorted({
            str(name)
            for row in rows if row is not None
            for name in (row.get("availabilityUncertainPlugins") or [])
        })
        if len(selected_sets) == 1 and not deduped_equivalence:
            unique_row = dict(rows[0])
            unique_row["availabilityUncertainPlugins"] = availability_uncertain
            if unique_row.get("visibility") is False:
                unique_row["selectedPlugins"] = []
                unique_row["deselectedPlugins"] = []
                unique_row["availablePlugins"] = []
                unique_row["resolutionState"] = "not_applicable_hidden"
            else:
                unique_row["resolutionState"] = "unique"
            common_records.append(unique_row)
        elif len(selected_sets) == 1 and deduped_equivalence:
            unresolved_groups.append({**group_identity(key),
                                      "classification": "ambiguous",
                                      "reason": "multiple_plugins_have_identical_install_effects",
                                      "possibleSelections": [list(value) for value in sorted(selected_sets)],
                                      "equivalentPluginChoices": list(deduped_equivalence.values())})
        else:
            unresolved_record = {**group_identity(key),
                                 "classification": "ambiguous",
                                 "reason": "multiple_selection_sets_reproduce_best_installed_state",
                                 "possibleSelections": [list(value) for value in sorted(selected_sets)],
                                 "availabilityUncertainPlugins": availability_uncertain}
            if deduped_equivalence:
                unresolved_record["equivalentPluginChoices"] = list(deduped_equivalence.values())
                unresolved_record["equivalentChoiceInterpretation"] = (
                    "one_or_more_options_in_each_class_may_have_been_selected; "
                    "installed_files_cannot_distinguish_the_labels"
                )
            unresolved_groups.append(unresolved_record)
    if best_solutions_overflow or budget_exhausted:
        # We cannot prove that omitted tied solutions have the same choices.
        # Do not retain apparently common decisions from only the first 512,
        # or from a search that ended before it saw every combination.
        incomplete_reason = ("best_solution_set_exceeded_retention_limit" if best_solutions_overflow
                             else "search_budget_exhausted")
        common_records = []
        unresolved_groups = [
            {**group_identity(key),
             "classification": "unresolved",
             "reason": incomplete_reason}
            for key in all_group_keys
        ] or [{"classification": "unresolved", "reason": incomplete_reason}]
    # Groups hidden in every best-fitting simulation are not part of the actual
    # wizard path and therefore do not count as unresolved selections.
    complete_group_count = len(all_group_keys)
    hidden_group_count = sum(1 for row in common_records if row.get("visibility") is False)
    active_group_count = sum(1 for row in common_records if row.get("visibility") is not False)
    groups_resolved = len(common_records)
    if not unresolved_groups and groups_resolved == complete_group_count and not budget_exhausted:
        # The selection may still be uniquely inferable when the installed
        # files contain unrelated edits or a reproducible baseline mismatch.
        # Report that separately from exact installation reproduction.
        state = "known"
    elif common_records:
        state = "partial"
    else:
        state = "unknown"
    best_score = best_solutions[0]["score"]
    ambiguous_group_count = sum(1 for item in unresolved_groups
                                if item.get("classification") == "ambiguous")
    unresolved_group_count = len(unresolved_groups) - ambiguous_group_count
    selection_evidence = {
        "uniqueGroupCount": active_group_count,
        "uniqueVisibleGroupCount": active_group_count,
        "uniqueHiddenGroupCount": hidden_group_count,
        "ambiguousGroupCount": ambiguous_group_count,
        "unresolvedGroupCount": unresolved_group_count,
        "searchComplete": not budget_exhausted and not best_solutions_overflow,
        "bestSolutionsConsidered": len(best_solutions),
        "bestSolutionsOverflow": best_solutions_overflow,
    }
    trace("fomod_simulation_finished", state=state, exact=exact,
          nodesVisited=visited, candidateCount=candidate_count, prunedBranches=pruned_branches,
          contentEvidencePrunedBranches=content_evidence_pruned_branches,
          evidencePriorityDecisions=evidence_priority_decisions,
          evidencePrioritizedBranches=evidence_prioritized_branches,
          evidencePriorityCacheHits=evidence_priority_cache_hits,
          evidencePriorityCacheMisses=evidence_priority_cache_misses,
          optionEvidencePriorityDescriptorChecks=option_evidence_priority_descriptor_checks,
          conditionalConditionCacheHits=conditional_condition_cache_hits,
          conditionalConditionCacheMisses=conditional_condition_cache_misses,
          futureConditionalTargetCacheHits=future_conditional_target_cache_hits,
          futureConditionalTargetCacheMisses=future_conditional_target_cache_misses,
          futureConditionalMaskBuilds=future_conditional_mask_builds,
          futureConditionalPatternStatesChecked=future_conditional_pattern_states_checked,
          conditionStateCacheHits=condition_state_cache_hits,
          conditionStateCacheMisses=condition_state_cache_misses,
          pluginStateCacheHits=plugin_state_cache_hits,
          pluginStateCacheMisses=plugin_state_cache_misses,
          bestMismatchCount=best_score["mismatchCount"],
          bestUnknownCount=best_score["unknownCount"],
          bestMatchedTargetCount=best_score["matchedTargetCount"],
          bestSolutionCount=len(best_solutions), bestSolutionsOverflow=best_solutions_overflow,
          groupsResolved=active_group_count, groupsTotal=complete_group_count - hidden_group_count,
          hiddenGroups=hidden_group_count,
          conditionsEvaluated=condition_counter[0],
          rawSelectionBranches=raw_selection_branch_count,
          reducedSelectionBranches=reduced_selection_branch_count,
          generatedSelectionBranches=generated_selection_branch_count,
          partialSelectionPrunedBranches=partial_selection_pruned_branches,
          partialSelectionPruneReasonCounts=partial_selection_prune_reason_counts,
          collapsedSelectionBranches=collapsed_selection_branches,
          effectlessOptionsFiltered=len({(row["stepName"], row["groupName"], name)
                                         for row in filtered_effectless_option_records
                                         for name in row.get("filteredOptions", [])}),
          effectlessOptionFilterGroups=len(filtered_effectless_option_records),
          emptyFolderMarkerCount=len(empty_folder_markers),
          sharedTargetsHashed=len([target for target in shared_targets if target in installed_hash_cache]),
          mismatchSamples=best_score["mismatchSamples"][:20],
          unknownSamples=best_score["unknownSamples"][:20])
    return {
        "status": "completed",
        "selectionState": state,
        "selections": common_records,
        "unresolvedGroups": unresolved_groups,
        "groupsResolved": active_group_count,
        "groupsTotal": complete_group_count - hidden_group_count,
        "hiddenGroups": hidden_group_count,
        "allWizardGroups": complete_group_count,
        "exact": exact,
        "reproductionState": (
            "exact" if exact else
            "mismatch" if (best_score["mismatchCount"] or best_score.get("modifiedSizeTargets")
                            or best_score.get("unmatchedContentTargets") or best_score.get("neutralExtraTargets")) else
            "partial" if best_score["unknownCount"] else "exact"
        ),
        "nodesVisited": visited,
        "candidateCount": candidate_count,
        "generatedSelectionBranches": generated_selection_branch_count,
        "partialSelectionPrunedBranches": partial_selection_pruned_branches,
        "partialSelectionPruneReasonCounts": partial_selection_prune_reason_counts,
        "partialSelectionPruneSamples": partial_selection_prune_samples,
        "invalidGroupConstraints": invalid_group_constraints[:100],
        "prunedBranches": pruned_branches,
        "contentEvidencePrunedBranches": content_evidence_pruned_branches,
        "evidencePriorityDecisions": evidence_priority_decisions,
        "evidencePrioritizedBranches": evidence_prioritized_branches,
        "evidencePriorityCacheHits": evidence_priority_cache_hits,
        "evidencePriorityCacheMisses": evidence_priority_cache_misses,
        "optionEvidencePriorityDescriptorChecks": option_evidence_priority_descriptor_checks,
        "conditionalConditionCacheHits": conditional_condition_cache_hits,
        "conditionalConditionCacheMisses": conditional_condition_cache_misses,
        "futureConditionalTargetCacheHits": future_conditional_target_cache_hits,
        "futureConditionalTargetCacheMisses": future_conditional_target_cache_misses,
        "futureConditionalMaskBuilds": future_conditional_mask_builds,
        "futureConditionalPatternStatesChecked": future_conditional_pattern_states_checked,
        "conditionStateCacheHits": condition_state_cache_hits,
        "conditionStateCacheMisses": condition_state_cache_misses,
        "pluginStateCacheHits": plugin_state_cache_hits,
        "pluginStateCacheMisses": plugin_state_cache_misses,
        "bestSolutionCount": len(best_solutions),
        "selectionCertainty": ("search_incomplete_provisional" if budget_exhausted else
                                "solution_set_overflow" if best_solutions_overflow else
                                "fully_evaluated_best_set"),
        "selectionEvidence": selection_evidence,
        "conditionsEvaluated": condition_counter[0],
        "archiveFileCount": len(archive_index.files),
        "installedFolderInventory": installed_files.metrics(),
        "installedInventorySamples": installed_files.inventory_files[:100],
        "installedInventoryManifest": [
            {"relativePath": row["relativePath"], "size": row["size"]}
            for row in installed_files.inventory_files
        ],
        "archiveCrc32Indexed": len(archive_index.crc32),
        "archiveSizeBucketCount": len(archive_index.by_size),
        "ruleAnalysis": {
            "groups": rule_analysis_groups,
            "pluginStateCombinations": plugin_state_combo_count,
            "effectlessOptionCount": static_effectless_plugins,
            "effectlessOptionsFiltered": len({(row["stepName"], row["groupName"], name)
                                                for row in filtered_effectless_option_records
                                                for name in row.get("filteredOptions", [])}),
            "effectlessOptionFilterDetails": filtered_effectless_option_records,
            "equivalentOptionCount": static_equivalent_option_pairs,
            "rawSelectionBranches": raw_selection_branch_count,
            "reducedSelectionBranches": reduced_selection_branch_count,
            "generatedSelectionBranches": generated_selection_branch_count,
            "partialSelectionPrunedBranches": partial_selection_pruned_branches,
            "partialSelectionPruneReasonCounts": partial_selection_prune_reason_counts,
            "collapsedSelectionBranches": collapsed_selection_branches,
            "invalidGroupConstraints": invalid_group_constraints[:100],
        },
        "targetEvidence": {
            "targetsChecked": len(target_evidence),
            "sizeDiscriminated": target_evidence_size_discriminated,
            "crcDiscriminatedCandidates": target_evidence_crc_discriminated,
            "crcUniqueTargets": target_evidence_crc_unique,
            "crcAmbiguousTargets": target_evidence_crc_ambiguous,
            "crcUnavailableTargets": target_evidence_crc_unavailable,
            "contentDiscriminated": target_evidence_content_discriminated,
            "sizeUniqueTargets": target_evidence_state_counts.get("size_unique", 0),
            "byteIdenticalTargets": target_evidence_state_counts.get("byte_identical", 0),
            "unmatchedPossiblePostInstallEdits": target_evidence_unmatched,
            "contentUnavailable": target_evidence_unreadable,
            "unknownEvidenceTargetCount": unknown_evidence_target_count,
            "sourceCandidatesChecked": target_evidence_source_candidates,
            "crc32PrefilterChecks": content_compare_metrics["crc32PrefilterChecks"],
            "crc32PrefilterRejects": content_compare_metrics["crc32PrefilterRejects"],
            "byteComparisons": content_compare_metrics["comparisons"],
            "byteIdenticalFiles": content_compare_metrics["exactMatches"],
            "differentContentFiles": content_compare_metrics["contentMismatches"],
            "byteContentMismatches": content_compare_metrics["byteContentMismatches"],
            "archiveBatchProcesses": content_compare_metrics["archiveBatchProcesses"],
            "archiveBatchMembersRequested": content_compare_metrics["archiveBatchMembersRequested"],
            "archiveBatchMembersExtracted": content_compare_metrics["archiveBatchMembersExtracted"],
            "archiveBatchFallbacks": content_compare_metrics["archiveBatchFallbacks"],
            "individualArchiveMemberProcesses": content_compare_metrics["archiveMemberProcesses"],
            "stateCounts": target_evidence_state_counts,
            "samples": target_evidence_samples,
        },
        "bestSolutionsOverflow": best_solutions_overflow,
        "bestScore": {key: value for key, value in best_score.items() if key != "outputTree"},
        "outputWinnerSamples": [
            {
                "target": target,
                "archiveMember": item.get("member"),
                "source": item.get("source"),
                "priority": item.get("priority", 0),
                "descriptorSequence": item.get("sequence", 0),
                "location": item.get("location"),
            }
            for target, item in sorted(best_score.get("outputTree", {}).items())[:100]
        ],
        "targetCount": len(target_universe),
        "sharedTargetCount": len(shared_targets),
        "sizeComparisons": sum(1 for target in target_universe
                                if installed_evidence.get(target, {}).get("path") is not None),
        "sizeMismatches": int(best_score.get("sizeMismatches", 0) or 0),
        "sizeOnlyTargets": int(best_score.get("sizeOnlyTargets", 0) or 0),
        "crcOnlyTargets": int(best_score.get("crcOnlyTargets", 0) or 0),
        "modifiedSizeTargets": int(best_score.get("modifiedSizeTargets", 0) or 0),
        "unmatchedContentTargets": int(best_score.get("unmatchedContentTargets", 0) or 0),
        "byteContentComparisons": content_compare_metrics["comparisons"],
        "byteContentCandidateChecks": target_evidence_source_candidates,
        "byteContentCacheHits": content_compare_metrics["cacheHits"],
        "archiveBatchProcesses": content_compare_metrics["archiveBatchProcesses"],
        "archiveBatchMembersRequested": content_compare_metrics["archiveBatchMembersRequested"],
        "archiveBatchMembersExtracted": content_compare_metrics["archiveBatchMembersExtracted"],
        "archiveBatchFallbacks": content_compare_metrics["archiveBatchFallbacks"],
        "individualArchiveMemberProcesses": content_compare_metrics["archiveMemberProcesses"],
        "crc32PrefilterChecks": content_compare_metrics["crc32PrefilterChecks"],
        "crc32PrefilterRejects": content_compare_metrics["crc32PrefilterRejects"],
        "installedCrc32Reads": content_compare_metrics["installedCrc32Reads"],
        "installedCrc32CacheHits": content_compare_metrics["installedCrc32CacheHits"],
        "byteComparedBytes": content_compare_metrics["bytesCompared"],
        "byteIdenticalFiles": content_compare_metrics["exactMatches"],
        "differentContentFiles": content_compare_metrics["contentMismatches"],
        "byteContentMismatches": content_compare_metrics["byteContentMismatches"],
        "earlyContentMismatches": content_compare_metrics["earlyMismatches"],
        "contentComparisonMethod": "one_time_per_target_uncompressed_size_filter; if_multiple_same_size_candidates_remain_apply_crc32_negative_filter; only_if_more_than_one_candidate_still_survives_crc32_run_direct_byte_comparison_on_survivors; size_unique_and_crc32_unique_candidates_skip_byte_comparison; single_7zip_batch_extract_for_crc_ambiguous_members_when_supported",
        "sizeUniqueTargets": target_evidence_state_counts.get("size_unique", 0),
        "crcUniqueTargets": target_evidence_crc_unique,
        "crcAmbiguousTargets": target_evidence_crc_ambiguous,
        "crcUnavailableTargets": target_evidence_crc_unavailable,
        "emptyFolderMarkers": empty_folder_markers,
        "modelWarnings": sorted(set(model_warnings)),
        "nodeLimit": node_limit,
        "contentVerificationState": ("post_install_edits_or_unmatched_content" if
                                      best_score.get("modifiedSizeTargets") or best_score.get("unmatchedContentTargets")
                                      or best_score.get("neutralExtraTargets") else
                                      "unknown_target_evidence_remains" if best_score.get("unknownCount") else
                                      "crc32_unique_evidence_present" if best_score.get("crcOnlyTargets") else
                                      "size_unique_evidence_present" if best_score.get("sizeOnlyTargets") else
                                      "byte_compared_only_where_crc32_remained_ambiguous"),
        "pipeline": [
            "stage_0_full_installed_folder_inventory_relative_paths_and_uncompressed_sizes_once",
            "stage_1_archive_index_paths_sizes_crc32_and_basename_buckets_once",
            "stage_2_rule_analysis_group_cardinality_dependencies_visibility_and_option_constraints",
            "stage_3_one_time_target_evidence_size_crc32_then_batched_archive_read_and_direct_bytes",
            "stage_4_lazy_evidence_ordered_selection_search_with_live_budget_and_proof_based_branch_pruning",
            "stage_5_selection_certainty_unique_ambiguous_or_unresolved",
        ],
        "semantics": {
            "groupCardinality": "MO2_select_group_rules_with_single_option_adjustments",
            "stepVisibility": "evaluated_against_flags_from_preceding_selected_steps",
            "pluginDependencies": "evaluated_at_the_point_each_plugin_is_reached",
            "conditionFlags": "applied_after_each_group_selection_in_plugin_document_order",
            "conditionalFileInstalls": "all_patterns_evaluated_against_final_flag_state",
            "fileOverwrite": "MO2_stable_priority_sort_then_descriptor_XML_sequence",
            "searchOrdering": "lazy_depth_first; per-option exact-byte matches only choose preferred traversal order and never eliminate a legal selection",
            "fileIdentityProof": "uncompressed_size_first; crc32_only_when_multiple_same_size_candidates_remain; byte_comparison_only_when_two_or_more_candidates_still_survive_crc32; unique_size_or_crc_candidate_skips_phase3",
            "branchPruning": "permanent_within_each_state_branch_only_when_fixed_final_winner_lower_bound_proves_it_cannot_equal_or_beat_best; group cardinality and Required/NotUsable constraints are hard eliminations; unknown evidence remains neutral",
            "emptyFolders": "existing_directory_markers_are_valid_no_output_folder_instructions",
        },
    }

def reconstruct_fomod_from_installed_files(mod_dir: str | Path, archive_path: str | Path,
                                           logger: logging.Logger | None = None, *,
                                           trace_callback: Callable[[dict[str, Any]], None] | None = None,
                                           verify_single_candidate_content: bool = False,
                                           runtime_context: dict[str, Any] | None = None,
                                           runtime_context_provider: Callable[[ET.Element], dict[str, Any] | None] | None = None,
                                           archive_reader: _ArchiveReader | None = None,
                                           include_legacy_diagnostics: bool = False) -> dict[str, Any]:
    """Infer FOMOD selections from an installed MO2 mod folder.

    The primary path runs the complete forward simulator first. It indexes all
    archive member paths/sizes and installed target stats once, rejects path/size
    mismatches early, and uses CRC32 when size leaves multiple competing archive
    sources. Bytes are compared only if the archive does not name a CRC32.
    The older four-phase package report is optional (``include_legacy_diagnostics``)
    because it repeats expensive archive reads and is no longer needed to infer
    a completed forward simulation. It remains available for targeted audits.

    The condition evaluator supports nested And/Or expressions over flags
    established by uniquely reconstructed earlier selections. Required options
    are always selected; NotUsable options are never selected. Unsupported
    priority/conditional semantics and unknown runtime state remain Unknown.
    """
    folder = Path(mod_dir).expanduser().resolve()
    archive_path = Path(archive_path).expanduser().resolve()
    if trace_callback is not None:
        raw_trace_callback = trace_callback
        trace_started = time.perf_counter()

        def _timed_reconstruction_trace(record: dict[str, Any]) -> None:
            # Keep per-event elapsed time tied to this reconstruction, while
            # timestampLocal/timestampUtc are set at the source by _trace_emit.
            record.setdefault("elapsedSeconds", round(time.perf_counter() - trace_started, 3))
            raw_trace_callback(record)

        trace_callback = _timed_reconstruction_trace
    _trace_emit(trace_callback, "comparison_started", installedFolder=folder.name,
                archiveName=archive_path.name,
                contentEvidencePolicy=("phase_1_uncompressed_size; phase_2_crc32_only_for_multiple_same_size_candidates; "
                                       "phase_3_byte_comparison_only_for_multiple_crc32_survivors"),
                legacyVerifySingleCandidateContentArgument=bool(verify_single_candidate_content))
    check_thread_cancelled()
    if not archive_path.is_file() or not folder.is_dir():
        return {"installerType": "fomod", "selections": [], "selectionState": "unverified",
                "selectionSource": "archive_reconstruction", "reason": "archive_or_mod_folder_unavailable"}
    try:
        archive = archive_reader or shared_archive_reader(archive_path)
        if Path(archive.path).resolve() != archive_path:
            raise ValueError("The supplied archive reader refers to a different archive.")
        archive_files = archive.list_files()
        archive_directories = set(archive._directories)
        _trace_emit(trace_callback, "archive_inventory_read", archiveName=archive_path.name,
                    archiveFileCount=len(archive_files), ambiguousMemberCount=len(archive._ambiguous_members),
                    archiveDirectoryCount=len(archive_directories),
                    directoryEntriesIgnored=archive._ignored_directory_records,
                    reader="zip" if zipfile.is_zipfile(archive_path) else (archive._reader_name or "external"))
        # Required evidence order: collect every installed relative path/name/size
        # before parsing or interpreting ModuleConfig.xml selection rules.
        _trace_emit(trace_callback, "installed_folder_inventory_started", installedFolder=str(folder))
        installed_files, ambiguous_installed_files = _installed_folder_index(
            folder,
            progress_callback=lambda progress: _trace_emit(
                trace_callback, "installed_folder_inventory_progress", **progress,
            ),
        )
        _trace_emit(trace_callback, "installed_folder_inventory_completed",
                    **installed_files.metrics(),
                    sampleFiles=installed_files.inventory_files[:12])
    except OperationCancelled:
        raise
    except Exception as exc:
        if logger:
            logger.warning("FOMOD reconstruction could not inspect archive %s: %s", archive_path.name, exc)
        _trace_emit(trace_callback, "archive_inventory_failed", errorType=type(exc).__name__, reason=str(exc)[:300])
        return {"installerType": "fomod", "selections": [], "selectionState": "unverified",
                "selectionSource": "archive_reconstruction", "reason": "archive_unreadable"}

    config_candidates = [path for path in archive_files if path.casefold().endswith("fomod/moduleconfig.xml")]
    if not config_candidates:
        _trace_emit(trace_callback, "module_config_missing", candidateCount=0)
        if logger:
            logger.info("No FOMOD ModuleConfig.xml in archive: %s", archive_path.name)
        return {"installerType": "none", "selections": [], "selectionState": "not_applicable",
                "selectionSource": "archive_check", "rawReference": str(archive_path.name)}
    if len(config_candidates) != 1:
        _trace_emit(trace_callback, "module_config_ambiguous", candidateCount=len(config_candidates), candidates=config_candidates[:20])
        if logger:
            logger.warning("FOMOD reconstruction has multiple ModuleConfig.xml files: archive=%s count=%d",
                            archive_path.name, len(config_candidates))
        return {"installerType": "fomod", "selections": [], "selectionState": "unknown",
                "selectionSource": "archive_reconstruction", "reason": "multiple_module_config_files"}

    config_member = config_candidates[0]
    if config_member.casefold() in archive._ambiguous_members:
        _trace_emit(trace_callback, "module_config_ambiguous_member", member=config_member)
        if logger:
            logger.warning("FOMOD ModuleConfig.xml has duplicate/case-colliding archive entries: %s", archive_path.name)
        return {"installerType": "fomod", "selections": [], "selectionState": "unknown",
                "selectionSource": "archive_reconstruction", "reason": "ambiguous_module_config_member"}
    fomod_dir = str(PurePosixPath(config_member).parent)
    archive_prefix = str(PurePosixPath(fomod_dir).parent)
    if archive_prefix == ".":
        archive_prefix = ""
    try:
        if int(archive_files.get(config_member, -1)) > 8 * 1024 * 1024:
            raise ValueError("ModuleConfig.xml exceeds the 8 MiB safety limit")
        xml_bytes = archive.read_member(config_member, max_bytes=8 * 1024 * 1024)
        indexed_module_config_size = archive_files.get(config_member)
        module_config_identity = {
            "moduleConfigSha256": hashlib.sha256(xml_bytes).hexdigest(),
            "moduleConfigPath": config_member,
            "moduleConfigSizeBytes": len(xml_bytes),
            "moduleConfigArchiveIndexedSizeBytes": (indexed_module_config_size
                                                     if isinstance(indexed_module_config_size, int)
                                                     and indexed_module_config_size >= 0 else None),
            "moduleConfigSizeConsistent": (len(xml_bytes) == indexed_module_config_size)
            if isinstance(indexed_module_config_size, int) and indexed_module_config_size >= 0 else None,
            "moduleConfigIdentityState": "verified",
        }
        if len(xml_bytes) > 8 * 1024 * 1024:
            raise ValueError("ModuleConfig.xml exceeds the 8 MiB safety limit")
        root = parse_fomod_xml_bytes(xml_bytes, logger=logger, context=f"{archive_path.name} ModuleConfig.xml")
        indexed_module_config_size = archive_files.get(config_member)
        _trace_emit(
            trace_callback, "module_config_verified", member=config_member,
            sizeBytes=len(xml_bytes), archiveIndexedSizeBytes=indexed_module_config_size,
            sizeConsistent=(len(xml_bytes) == indexed_module_config_size)
            if isinstance(indexed_module_config_size, int) and indexed_module_config_size >= 0 else None,
            sha256=module_config_identity["moduleConfigSha256"],
        )
    except OperationCancelled:
        raise
    except Exception as exc:
        if logger:
            logger.warning("Could not parse FOMOD ModuleConfig.xml in %s: %s", archive_path.name, exc)
        _trace_emit(trace_callback, "module_config_invalid", errorType=type(exc).__name__, reason=str(exc)[:300])
        return {"installerType": "fomod", "selections": [], "selectionState": "unknown",
                "selectionSource": "archive_reconstruction", "reason": "module_config_invalid",
                **(module_config_identity if "module_config_identity" in locals() else {})}

    # The profile is read only if the mod's own files leave a question open, and
    # then only for the dependencies which this ModuleConfig.xml declares.
    context_loaded = runtime_context is not None or runtime_context_provider is None

    def load_context() -> dict[str, Any] | None:
        nonlocal runtime_context, context_loaded
        if context_loaded:
            return runtime_context
        context_loaded = True
        try:
            runtime_context = runtime_context_provider(root)
            coverage = (runtime_context or {}).get("runtimeContextCoverage") if isinstance(runtime_context, dict) else None
            _trace_emit(
                trace_callback, "runtime_context_prepared",
                provided=isinstance(runtime_context, dict),
                source=(runtime_context or {}).get("runtimeContextSource") if isinstance(runtime_context, dict) else None,
                coverage=coverage if isinstance(coverage, dict) else {},
            )
        except Exception as exc:
            # Runtime context is advisory evidence. A failed adapter must not
            # be replaced with guesses or prevent the independent file-based
            # reconstruction path from running.
            if logger:
                logger.warning("Could not prepare FOMOD Runtime Context for %s: %s", archive_path.name, exc)
            runtime_context = None
            _trace_emit(trace_callback, "runtime_context_preparation_failed",
                        errorType=type(exc).__name__, reason=str(exc)[:300])
        return runtime_context

    # Module requirements commonly depend on game/runtime state. Only proceed
    # when the complete module-level dependency expression is proven true.
    flags: dict[str, str] = {}
    unknown_flags: set[str] = set()
    conditions_evaluated = 0
    module_dependencies = _child(root, "moduleDependencies")
    if module_dependencies is not None:
        conditions_evaluated += 1
        module_state = _evaluate_fomod_condition(module_dependencies, flags, unknown_flags, runtime_context)
        if module_state is None and load_context() is not None:
            module_state = _evaluate_fomod_condition(module_dependencies, flags, unknown_flags, runtime_context)
        _trace_emit(trace_callback, "module_dependencies_evaluated", state=("true" if module_state is True else "false" if module_state is False else "unknown"))
        if module_state is False:
            # The mod is installed, so its installer did run; the profile has changed since.
            return {"installerType": "fomod", "selections": [], "selectionState": "unknown",
                    "selectionSource": "archive_reconstruction", "reason": "module_dependencies_proven_false",
                    **module_config_identity}
        if module_state is None:
            _trace_emit(trace_callback, "module_dependencies_evaluated", state="unknown",
                        treatment="fail_closed_without_runtime_dependency_evidence")
            return {"installerType": "fomod", "selections": [], "selectionState": "unknown",
                    "selectionSource": "archive_reconstruction", "reason": "module_dependencies_unresolved",
                    "reconstruction": {"moduleConfig": config_member,
                                       "conditionEvaluator": "tri_state_flag_dependencies_v1",
                                       "moduleDependenciesState": "unknown",
                                       "unresolvedGroups": ["module_dependencies_unresolved"]},
                    **module_config_identity}

    steps_node = _child(root, "installSteps")
    # FOMODs without wizard steps are valid: requiredInstallFiles and
    # conditionalFileInstalls can still define a complete installation.
    archive_index = archive.file_index()
    installed_hash_cache: dict[str, str] = {}
    package_resolutions: list[dict[str, Any]] = []
    selections: list[dict[str, Any]] = []
    unresolved: list[str] = []
    groups_checked = 0
    hidden_condition_seen = False
    hidden_conditions: list[str] = []
    # These collision inventories are consumed only by the optional legacy
    # package resolver. Building them on every fast run duplicated descriptor
    # mapping even when that resolver was deliberately skipped.
    contested_targets_by_group: dict[tuple[int, int], set[str]] = {}
    conditional_targets_by_group: dict[tuple[int, int], set[str]] = {}
    content_compare_cache: dict[tuple[Any, ...], bool] = {}
    installed_crc_cache: dict[tuple[Any, ...], int] = {}
    # Method 1, File Assignment: which archive member is each installed file?
    from .fomod_assignment import assign_files, mark_idle_options, settle_without_effect
    mapped_descriptors: dict[int, list[dict[str, Any]]] = {}
    assignment = assign_files(
        root, archive, archive_prefix, installed_files, ambiguous_installed_files,
        installed_crc_cache, runtime_context, mapped_descriptors, None if context_loaded else load_context,
    )
    method_name = FILE_ASSIGNMENT if assignment.selections is not None else INSTALLATION_SIMULATION
    _trace_emit(trace_callback, "fomod_file_assignment_finished", complete=assignment.selections is not None,
                provenOptions=len(assignment.proven), reason=assignment.reason, exact=assignment.exact)
    if assignment.selections is not None:
        simulation = {
            "status": "completed", "selectionState": "known", "selections": assignment.selections,
            "unresolvedGroups": [], "groupsResolved": assignment.groups, "groupsTotal": assignment.groups,
            "hiddenGroups": assignment.hidden, "allWizardGroups": assignment.groups + assignment.hidden,
            "exact": assignment.exact, "reproductionState": "exact" if assignment.exact else "edited",
            "modelWarnings": [],
        }
    else:
        # Method 2, Installation Simulation: try the choices that are still open.
        load_context()

        def simulate(proven: dict[tuple[int, int, int], bool] | None) -> dict[str, Any]:
            return _infer_fomod_by_forward_simulation(
                root, archive, archive_files, archive_prefix, installed_files,
                ambiguous_installed_files, installed_hash_cache, content_compare_cache,
                installed_crc_cache, runtime_context, trace_callback,
                proven=proven, mapped_descriptors=mapped_descriptors,
            )
        simulation = simulate(assignment.proven or None)
        # Every combination without a mismatch contains the proven options. With
        # a mismatch, files were changed later and all combinations count again.
        if assignment.proven and (simulation.get("status") != "completed"
                                  or (simulation.get("bestScore") or {}).get("mismatchCount")):
            simulation = simulate(None)
        if assignment.installer is not None:
            simulation = settle_without_effect(assignment.installer, simulation, runtime_context)
    if assignment.installer is not None:
        mark_idle_options(assignment.installer, simulation.get("selections") or [])
    if simulation.get("status") == "no_solution":
        # Never let the conservative legacy package resolver turn an invalid
        # native group configuration into a fabricated legal selection.
        _trace_emit(trace_callback, "fomod_no_valid_installation_solution",
                    modelWarnings=simulation.get("modelWarnings") or [],
                    invalidGroupConstraints=simulation.get("invalidGroupConstraints") or [])
        return {
            "installerType": "fomod", "selections": [], "selectionState": "unknown",
            "selectionSource": "archive_reconstruction",
            "reason": simulation.get("reason") or "no_valid_installation_solution",
            "reconstruction": {
                "moduleConfig": config_member,
                "method": "fomod_forward_simulation_with_constraint_search",
                "conditionEvaluator": "tri_state_flag_dependencies_v1",
                "groupsChecked": 0, "groupsResolved": 0, "unresolvedGroups": [],
                "invalidGroupConstraints": simulation.get("invalidGroupConstraints") or [],
                "modelWarnings": simulation.get("modelWarnings") or [],
                "forwardSimulation": simulation,
            },
            **module_config_identity,
        }
    run_legacy_diagnostics = include_legacy_diagnostics or simulation.get("status") != "completed"
    if run_legacy_diagnostics:
        contested_targets_by_group, conditional_targets_by_group = _cross_group_target_collisions(
            root, archive_files, archive_prefix, archive._ambiguous_members, archive_index,
            archive_directories,
        )
        for step_index, step in enumerate(_children(steps_node, "installStep")):
            step_name = str(step.attrib.get("name") or f"Step {step_index + 1}").strip()
            step_condition_nodes = [node for node in (_child(step, "visible"), _child(step, "dependencies"))
                                    if node is not None]
            if step_condition_nodes:
                conditions_evaluated += len(step_condition_nodes)
            step_state = _evaluate_element_conditions(step, flags, unknown_flags, runtime_context)
            _trace_emit(trace_callback, "install_step_visibility", step=step_name,
                        state=("visible" if step_state is True else "hidden" if step_state is False else "unknown"))
            if step_state is False:
                # The step is authoritatively hidden. Keep the final record partial
                # because this isolated folder cannot compare hidden choices with a
                # manager's saved full wizard snapshot.
                hidden_condition_seen = True
                hidden_conditions.append(f"{step_name}:step_not_visible")
                continue
            if step_state is None:
                unresolved.append(f"{step_name}:conditional_step_visibility_unresolved")
                step_groups = _children(_child(step, "optionalFileGroups"), "group")
                groups_checked += len(step_groups)
                for group in step_groups:
                    _mark_possible_plugin_flags_unknown(
                        _children(_child(group, "plugins"), "plugin"), flags, unknown_flags,
                    )
                continue

            groups_node = _child(step, "optionalFileGroups")
            for group_index, group in enumerate(_children(groups_node, "group")):
                group_name = str(group.attrib.get("name") or f"Group {group_index + 1}").strip()
                group_type = str(group.attrib.get("type") or "SelectAny").strip()
                group_condition_nodes = [node for node in (_child(group, "visible"), _child(group, "dependencies"))
                                         if node is not None]
                if group_condition_nodes:
                    conditions_evaluated += len(group_condition_nodes)
                group_state = _evaluate_element_conditions(group, flags, unknown_flags, runtime_context)
                _trace_emit(trace_callback, "group_visibility", step=step_name, group=group_name,
                            groupType=group_type, state=("visible" if group_state is True else "hidden" if group_state is False else "unknown"))
                if group_state is False:
                    hidden_condition_seen = True
                    hidden_conditions.append(f"{step_name}/{group_name}:group_not_visible")
                    continue
                groups_checked += 1
                plugins_node = _child(group, "plugins")
                plugins = _children(plugins_node, "plugin")
                if group_state is None:
                    unresolved.append(f"{step_name}/{group_name}:conditional_group_unresolved")
                    _mark_possible_plugin_flags_unknown(plugins, flags, unknown_flags)
                    continue
                if not plugins:
                    unresolved.append(f"{step_name}/{group_name}:no_plugins")
                    continue
                contested_targets = contested_targets_by_group.get((step_index, group_index), set())
                conditional_targets = conditional_targets_by_group.get((step_index, group_index), set())
                if contested_targets:
                    _trace_emit(
                        trace_callback, "group_collision_evidence_retained",
                        step=step_name, group=group_name,
                        contestedTargetCount=len(contested_targets),
                        conditionalTargetCount=len(conditional_targets),
                        policy="retain_all_package_sources_for_four_phase_resolution",
                        samples=sorted(contested_targets)[:20],
                    )
                plugin_data: list[dict[str, Any]] = []
                plugin_condition_unknown = False
                # A plugin may set a flag when selected. Another option in the same
                # group could therefore change that dependency during the wizard;
                # do not freeze the pre-group flag snapshot into a false result.
                group_unknown_flags = unknown_flags | _plugin_declared_flag_names(plugins)
                for plugin in plugins:
                    name = str(plugin.attrib.get("name") or "").strip()
                    if not name:
                        plugin_data.append({"name": name, "files": [], "unsupported": "conditional_plugin"})
                        plugin_condition_unknown = True
                        continue
                    plugin_dependencies = _child(plugin, "dependencies")
                    plugin_dependency_state = True
                    if plugin_dependencies is not None:
                        conditions_evaluated += 1
                        plugin_dependency_state = _evaluate_fomod_condition(plugin_dependencies, flags, group_unknown_flags, runtime_context)
                    if plugin_dependency_state is False:
                        _trace_emit(trace_callback, "option_excluded", step=step_name, group=group_name,
                                    option=name, reason="plugin_dependency_false")
                        # A flag-only dependency proved this plugin unusable in the
                        # current wizard state, so it cannot be selected here.
                        continue
                    if plugin_dependency_state is None:
                        _trace_emit(trace_callback, "option_unresolved", step=step_name, group=group_name,
                                    option=name, reason="plugin_dependency_unknown")
                        plugin_data.append({"name": name, "files": [], "unsupported": "conditional_plugin"})
                        plugin_condition_unknown = True
                        continue

                    type_condition_count = [0]
                    resolved_type, type_error = _resolve_plugin_type(
                        plugin, flags, group_unknown_flags, type_condition_count, runtime_context,
                    )
                    conditions_evaluated += type_condition_count[0]
                    if type_error:
                        _trace_emit(trace_callback, "option_unresolved", step=step_name, group=group_name,
                                    option=name, reason=type_error)
                        plugin_data.append({"name": name, "files": [], "unsupported": type_error})
                        plugin_condition_unknown = True
                        continue
                    if resolved_type == "notusable":
                        _trace_emit(trace_callback, "option_excluded", step=step_name, group=group_name,
                                    option=name, reason="NotUsable")
                        # The native wizard disables NotUsable options. Their file
                        # descriptors still participate in the global collision
                        # inventory above, but their output is never selection
                        # evidence and their condition flags are never applied.
                        continue
                    if resolved_type and resolved_type not in {"optional", "recommended", "couldbeusable"}:
                        if resolved_type != "required":
                            plugin_data.append({"name": name, "files": [], "unsupported": "unsupported_plugin_type"})
                            plugin_condition_unknown = True
                            continue
                    mapped = _plugin_files(plugin, archive_files, archive_prefix,
                                           archive._ambiguous_members, archive_index,
                                           archive_directories)
                    mapped_before_filter = len(mapped)
                    plugin_row = {
                        "name": name,
                        "files": mapped,
                        "allFiles": mapped,
                        "unsupported": any(item.get("unsupported") for item in mapped),
                        "type": resolved_type or "optional",
                        "contestedOutputCount": sum(
                            1 for item in mapped
                            if str(item.get("target") or "").replace("\\", "/").strip("/").casefold() in contested_targets
                        ),
                        "xmlElement": plugin,
                    }
                    plugin_data.append(plugin_row)
                    mapped_trace_files = [
                        {"archiveMember": item.get("member"), "installedTarget": item.get("target"),
                         "uncompressedSizeBytes": item.get("size"), "unsupported": item.get("unsupported")}
                        for item in mapped[:200]
                    ]
                    _trace_emit(trace_callback, "option_mapped", step=step_name, group=group_name,
                                option=name, optionType=plugin_row["type"], unsupported=plugin_row["unsupported"],
                                fileCount=len(mapped), contestedOutputCount=plugin_row["contestedOutputCount"],
                                filesTruncated=len(mapped) > 200,
                                files=mapped_trace_files)
                later_plugins: list[ET.Element] = []
                for future_step_index, future_step in enumerate(_children(steps_node, "installStep")):
                    future_groups = _children(_child(future_step, "optionalFileGroups"), "group")
                    for future_group_index, future_group in enumerate(future_groups):
                        if (future_step_index, future_group_index) <= (step_index, group_index):
                            continue
                        later_plugins.extend(_children(_child(future_group, "plugins"), "plugin"))
                future_flag_names = _plugin_declared_flag_names(later_plugins)
                conditional_evidence = {}
                conditionally_recoverable_rows = all(
                    not row.get("unsupported")
                    or all(item.get("unsupported") in {"folder_source_not_found", "archive_source_not_found"}
                           for item in row.get("files", []) if item.get("unsupported"))
                    for row in plugin_data
                )
                conditional_condition_counter = [0]
                if not plugin_condition_unknown and conditionally_recoverable_rows:
                    conditional_evidence = _conditional_files_for_exclusive_option(
                        root, plugins, plugin_data, group_type, flags, unknown_flags,
                        future_flag_names, archive_files, archive_prefix, archive._ambiguous_members,
                        runtime_context, trace_callback, step_name, group_name,
                        archive_index=archive_index, archive_directories=archive_directories,
                        condition_counter=conditional_condition_counter,
                    )
                    conditions_evaluated += conditional_condition_counter[0]
                elif _child(root, "conditionalFileInstalls") is not None:
                    _trace_emit(trace_callback, "conditional_option_evidence_skipped", step=step_name,
                                group=group_name, reason="one_or_more_group_options_have_unknown_conditions_or_outputs")
                for plugin_row in plugin_data:
                    option_name = str(plugin_row.get("name") or "")
                    linked_files = conditional_evidence.get(option_name) or []
                    if not linked_files:
                        continue
                    linked_targets = {
                        str(item.get("target") or "").replace("\\", "/").strip("/").casefold()
                        for item in linked_files if item.get("target")
                    }
                    # ConditionalFileInstalls execute after the wizard's option
                    # files. For the same target, retain the conditional writer as
                    # final-output evidence; its bytes are what the installed tree
                    # can actually show. Duplicate active conditional writers are
                    # filtered by the helper and do not reach this point.
                    direct_errors = [item for item in plugin_row["files"] if item.get("unsupported")]
                    direct_sources_only_missing = bool(direct_errors) and all(
                        item.get("unsupported") in {"folder_source_not_found", "archive_source_not_found"}
                        for item in direct_errors
                    )
                    direct_files = [
                        item for item in plugin_row["files"]
                        if not item.get("unsupported")
                        and str(item.get("target") or "").replace("\\", "/").strip("/").casefold()
                        not in linked_targets
                    ]
                    plugin_row["files"] = direct_files + linked_files
                    plugin_row["allFiles"] = plugin_row["files"]
                    plugin_row["unsupported"] = (False if direct_sources_only_missing
                                                   else any(item.get("unsupported") for item in plugin_row["files"]))
                    plugin_row["conditionalEvidenceCount"] = len(linked_files)
                    if direct_sources_only_missing:
                        plugin_row["conditionalFallbackSourceWarnings"] = [
                            str(item.get("source") or "") for item in direct_errors
                        ]
                    _trace_emit(trace_callback, "option_conditional_evidence_added", step=step_name,
                                group=group_name, option=option_name,
                                fileCount=len(linked_files),
                                evidence="flag_dependency_selects_conditional_file_pattern")
                if not plugin_data:
                    # All options were proven NotUsable (or dependency-ineligible).
                    # The native wizard cannot select any of them.
                    selections.append({
                        "stepName": step_name, "groupName": group_name,
                        "groupType": group_type, "selectedPlugins": [], "visibility": True,
                    })
                    continue
                if plugin_condition_unknown and any(item.get("unsupported") for item in plugin_data):
                    reason = _plugin_group_unsupported_reason(plugin_data)
                    unresolved.append(f"{step_name}/{group_name}:{reason}")
                    _mark_possible_plugin_flags_unknown(plugins, flags, unknown_flags)
                    continue

                selected: list[str] = []
                candidates: list[dict[str, Any]] = []
                group_case = group_type.casefold()
                required_items = [item for item in plugin_data if item.get("type") == "required"]
                optional_items = [item for item in plugin_data if item.get("type") != "required"]
                required_names = [item["name"] for item in required_items]
                effective_group_case = group_case
                # The native FOMOD executor repairs impossible group cardinalities
                # when several Required options are present: AtMostOne becomes
                # SelectAny, and ExactlyOne becomes SelectAtLeastOne.
                if len(required_items) > 1 and group_case == "selectatmostone":
                    effective_group_case = "selectany"
                elif len(required_items) > 1 and group_case == "selectexactlyone":
                    effective_group_case = "selectatleastone"
                if group_case == "selectall":
                    # SelectAll selects every usable option. NotUsable options were
                    # excluded above; Required options are included naturally.
                    if all(not item["unsupported"] for item in optional_items):
                        selected = [item["name"] for item in plugin_data]
                    else:
                        reason = _plugin_group_unsupported_reason(optional_items)
                        if reason == "plugin_output_not_fully_mappable":
                            reason = "unsupported_select_all"
                        unresolved.append(f"{step_name}/{group_name}:{reason}")
                        _mark_possible_plugin_flags_unknown(plugins, flags, unknown_flags)
                        continue
                elif len(required_items) == 1 and effective_group_case in {"selectexactlyone", "selectatmostone"}:
                    # The mandatory option occupies the one available selection
                    # slot. Other options in this group cannot be selected, so no
                    # installed-file inference is needed for them.
                    selected = required_names
                else:
                    required_targets = {
                        str(file_item.get("target") or "").replace("\\", "/").strip("/").casefold()
                        for required_item in required_items
                        for file_item in required_item.get("files", [])
                        if file_item.get("target")
                    }
                    linked_conditional_targets = {
                        str(file_item.get("target") or "").replace("\\", "/").strip("/").casefold()
                        for linked_files in conditional_evidence.values()
                        for file_item in linked_files if file_item.get("target")
                    }
                    external_targets = (contested_targets - linked_conditional_targets) | required_targets
                    required_root_node = _child(root, "requiredInstallFiles")
                    for required_file in _map_file_descriptors(
                        required_root_node, archive_files, archive_prefix,
                        archive._ambiguous_members, archive_index, archive_directories,
                    ):
                        if required_file.get("target"):
                            external_targets.add(str(required_file["target"]).replace("\\", "/").strip("/").casefold())

                    package_resolution = _resolve_fomod_package_candidates(
                        optional_items, effective_group_case, installed_files,
                        ambiguous_installed_files, archive, installed_hash_cache,
                        trace_callback=trace_callback, step_name=step_name,
                        group_name=group_name, externally_contested_targets=external_targets,
                    )
                    package_resolutions.append({
                        "stepName": step_name, "groupName": group_name, "groupType": effective_group_case,
                        "phase1Candidates": list(package_resolution.get("phase1Candidates") or []),
                        "phase1UnknownOptions": list(package_resolution.get("phase1UnknownOptions") or []),
                        "selectedOptions": list(package_resolution.get("selectedOptions") or []),
                        "unresolvedOptions": list(package_resolution.get("unresolvedOptions") or []),
                        "externalOnlyOptions": list(package_resolution.get("externalOnlyOptions") or []),
                        "resolved": bool(package_resolution.get("resolved")),
                        "resolvedBy": package_resolution.get("resolvedBy"),
                        "phaseMetrics": dict(package_resolution.get("phaseMetrics") or {}),
                        "packageSummaries": list(package_resolution.get("packageSummaries") or []),
                        # Keep complete relative-path package evidence in the JSON
                        # result. The previous report dropped this resolver output,
                        # so Phase 1 exclusions and per-package mismatches could
                        # not be audited after the run.
                        "packageResults": dict(package_resolution.get("packageResults") or {}),
                        "sharedTargetResults": dict(package_resolution.get("sharedTargetResults") or {}),
                    })
                    candidates = [item for item in optional_items
                                  if item["name"] in package_resolution.get("phase1Candidates", [])]
                    candidate_names = list(package_resolution.get("selectedOptions") or [])
                    resolution_complete = bool(package_resolution.get("resolved"))
                    if effective_group_case == "selectexactlyone":
                        if resolution_complete and len(candidate_names) == 1:
                            selected = required_names + candidate_names
                        else:
                            unresolved.append(f"{step_name}/{group_name}:selection_not_unique")
                            _mark_possible_plugin_flags_unknown(plugins, flags, unknown_flags)
                            continue
                    elif effective_group_case == "selectatmostone":
                        if resolution_complete and len(candidate_names) <= 1:
                            selected = required_names + candidate_names
                        else:
                            unresolved.append(f"{step_name}/{group_name}:selection_not_unique")
                            _mark_possible_plugin_flags_unknown(plugins, flags, unknown_flags)
                            continue
                    elif effective_group_case in {"selectatleastone", "selectany"}:
                        if resolution_complete and (effective_group_case != "selectatleastone" or required_items or candidate_names):
                            selected = required_names + candidate_names
                        else:
                            unresolved.append(f"{step_name}/{group_name}:selection_not_unique")
                            _mark_possible_plugin_flags_unknown(plugins, flags, unknown_flags)
                            continue
                    else:
                        unresolved.append(f"{step_name}/{group_name}:unsupported_group_cardinality")
                        _mark_possible_plugin_flags_unknown(plugins, flags, unknown_flags)
                        continue
                available_plugin_names = [item["name"] for item in plugin_data]
                selections.append({
                    "stepName": step_name, "groupName": group_name,
                    "groupType": group_type, "selectedPlugins": selected,
                    "deselectedPlugins": [name for name in available_plugin_names if name not in selected],
                    "availablePlugins": available_plugin_names,
                    "visibility": True,
                })
                _trace_emit(trace_callback, "group_reconstruction_decision", step=step_name,
                            group=group_name, groupType=group_type,
                            selectedPlugins=selected,
                            deselectedPlugins=[name for name in available_plugin_names if name not in selected],
                            candidateCount=len(candidates) if "candidates" in locals() else None,
                            requiredOptions=[item["name"] for item in required_items],
                            decision="resolved")
                _apply_selected_plugin_flags(plugins, selected, flags, unknown_flags)

    else:
        _trace_emit(
            trace_callback, "legacy_package_diagnostics_skipped",
            reason="primary_forward_simulation_completed",
            detail="The older package-wide matcher would repeat archive reads; enable include_legacy_diagnostics only for a targeted audit.",
        )

    legacy_selections = list(selections)
    legacy_unresolved = list(unresolved)
    if run_legacy_diagnostics:
        legacy_state = ("known" if len(selections) == groups_checked and not unresolved
                        and groups_checked > 0 and not hidden_condition_seen else
                        "partial" if selections else "unknown")
    else:
        legacy_state = "skipped_primary_forward_simulation_completed"
    if simulation.get("status") == "completed":
        selections = list(simulation.get("selections") or [])
        unresolved = [
            f"{item.get('stepName', '')}/{item.get('groupName', '')}:{item.get('reason', 'unresolved')}"
            if item.get("stepName") or item.get("groupName") else str(item.get("reason") or "simulation_unresolved")
            for item in simulation.get("unresolvedGroups") or []
        ]
        groups_checked = int(simulation.get("groupsTotal", 0) or 0)
        state = str(simulation.get("selectionState") or "unknown")
        primary_method = ("fomod_file_assignment" if assignment.selections is not None
                          else "fomod_forward_simulation_with_constraint_search")
    else:
        unresolved = list(legacy_unresolved)
        state = legacy_state
        if simulation.get("status") == "no_solution":
            unresolved.append("forward_simulation:no_matching_installation_replay")
            state = "partial" if selections else "unknown"
            primary_method = "four_phase_package_matching_fallback_no_simulation_solution"
        elif simulation.get("status") == "budget_exhausted":
            unresolved.append("forward_simulation:search_budget_exhausted")
            state = "partial" if selections else "unknown"
            primary_method = "four_phase_package_matching_fallback_budget_exhausted"
        else:
            unresolved.append("forward_simulation:unavailable")
            state = "partial" if selections else "unknown"
            primary_method = "four_phase_package_matching_fallback_unavailable"
    for unresolved_item in unresolved:
        _trace_emit(trace_callback, "group_unresolved", detail=unresolved_item)
    result = {
        "installerType": "fomod",
        "selections": selections,
        "selectionState": state,
        "selectionSource": "reconstructed_from_installed_files",
        "rawReference": f"{archive_path.name}!{config_member}",
        **module_config_identity,
        "reconstruction": {
            "method": primary_method,
            "methodName": method_name,
            "fileAssignment": {"complete": assignment.selections is not None,
                               "provenOptions": len(assignment.proven), "reason": assignment.reason},
            "primaryReconstructionModel": "FOMOD forward simulation + constrained selection search",
            "phaseOrder": [
                "0_inventory_all_installed_file_names_relative_paths_and_sizes_before_module_config_xml_interpretation",
                "1_build_archive_path_size_crc32_and_basename_indexes_once",
                "2_analyze_FOMOD_rules_and_collapse_identical_install_effect_branches",
                "3_filter_by_uncompressed_size_then_crc32_only_for_multiple_size_candidates_then_byte_compare_only_multiple_crc_survivors",
                "4_reconstruct_unique_ambiguous_and_unresolved_selection_states",
            ],
            "legacyPackageResolverRole": ("explicit_optional_diagnostic_only" if include_legacy_diagnostics
                                          else "skipped_when_forward_simulation_completes_to_avoid_duplicate_archive_reads"),
            "uniquePackageOrTargetOptimization": "single_inventory_and_stat_pass; uncompressed_size_filter; CRC32_only_when_multiple_same_size_candidates_remain; byte_comparison_only_when_multiple_CRC32_survivors_remain",
            "singleCandidateContentVerification": "not_performed_when_size_or_CRC32_already_yields_one_candidate",
            "legacyVerifySingleCandidateContentArgument": bool(verify_single_candidate_content),
            "moduleConfig": config_member,
            "groupsChecked": groups_checked,
            "groupsResolved": (int(simulation.get("groupsResolved", 0) or 0)
                               if simulation.get("status") == "completed" else
                               sum(1 for item in selections if item.get("visibility") is not False)),
            "hiddenGroupCount": sum(1 for item in selections if item.get("visibility") is False),
            "allWizardGroups": (int(simulation.get("allWizardGroups", 0) or 0)
                                if simulation.get("status") == "completed" else
                                groups_checked + sum(1 for item in selections if item.get("visibility") is False)),
            "conditionsEvaluated": int(simulation.get("conditionsEvaluated", conditions_evaluated) or 0),
            "conditionEvaluator": "tri_state_flag_dependencies_v1",
            "fixedPluginTypeSemantics": {
                "required": "always_selected",
                "notUsable": "never_selected",
            },
            "legacyCollisionInventoryExecuted": bool(run_legacy_diagnostics),
            "conditionalFileInstallTargetCollisionGroups": (
                len(conditional_targets_by_group) if run_legacy_diagnostics else None
            ),
            "conditionalFileInstallCollisionMode": (
                "all_package_sources_retained_for_optional_legacy_diagnostics"
                if run_legacy_diagnostics else "not_computed_on_fast_forward_simulation_path"
            ),
            "hiddenConditions": hidden_conditions,
            "hiddenGroups": [
                {"stepName": item.get("stepName"), "groupName": item.get("groupName"),
                 "groupType": item.get("groupType"), "state": "hidden",
                 "reason": "visibility_condition_false"}
                for item in selections if item.get("visibility") is False
            ],
            "unresolvedGroups": unresolved,
            "installedTargetPathCount": len(installed_files),
            "installedPathResolverMode": "complete_installed_folder_inventory_then_cached_fomod_target_lookups",
            "installedPathResolverMetrics": installed_files.metrics(),
            "installedFileHashesCalculated": len(installed_hash_cache),
            "archiveMemberHashesCalculated": len(archive._member_sha256_cache),
            "byteContentComparisons": simulation.get("byteContentComparisons", 0),
            "byteContentCacheHits": simulation.get("byteContentCacheHits", 0),
            "crc32PrefilterChecks": simulation.get("crc32PrefilterChecks", 0),
            "crc32PrefilterRejects": simulation.get("crc32PrefilterRejects", 0),
            "installedCrc32Reads": simulation.get("installedCrc32Reads", 0),
            "installedCrc32CacheHits": simulation.get("installedCrc32CacheHits", 0),
            "byteComparedBytes": simulation.get("byteComparedBytes", 0),
            "byteIdenticalFiles": simulation.get("byteIdenticalFiles", 0),
            "differentContentFiles": simulation.get("differentContentFiles", 0),
            "earlyContentMismatches": simulation.get("earlyContentMismatches", 0),
            "legacyDiagnosticsExecuted": bool(run_legacy_diagnostics),
            "packageResolution": package_resolutions,
            "legacyPackageResolver": {
                "selectionState": legacy_state,
                "selections": legacy_selections,
                "unresolvedGroups": legacy_unresolved,
            },
            "forwardSimulation": simulation,
            "archiveDirectoryCount": len(archive_directories),
            "emptyFolderMarkerCount": len(simulation.get("emptyFolderMarkers") or []),
            "packageResolutionMetrics": {
                key: sum(int((item.get("phaseMetrics") or {}).get(key, 0) or 0) for item in package_resolutions)
                for key in ("phase1CheckedPackages", "phase1RejectedPackages", "phase1UnverifiedPackages",
                            "phase1UnsupportedPackages", "phase2SharedTargets", "phase2SizeComparisons",
                            "phase2SizeMatches", "phase2SizeMismatches", "phase3HashTargets",
                            "phase3HashComparisons", "phase3HashMatches", "phase3HashMismatches",
                            "phase3HashReadErrors", "phase4UnresolvedTargets")
            },
        },
    }
    result["fomodPlusLayout"] = fomod_plus_wizard_layout(root)
    hidden_group_count = sum(1 for item in selections if item.get("visibility") is False)
    all_wizard_group_count = (int(simulation.get("allWizardGroups", groups_checked + hidden_group_count) or 0)
                              if simulation.get("status") == "completed" else
                              groups_checked + hidden_group_count)
    resolved_group_count = (int(simulation.get("groupsResolved", 0) or 0)
                            if simulation.get("status") == "completed" else
                            sum(1 for item in selections if item.get("visibility") is not False))
    _trace_emit(trace_callback, "reconstruction_finished", installedFolder=folder.name,
                selectionState=state, primaryMethod=primary_method,
                groupsResolved=resolved_group_count, groupsChecked=groups_checked,
                hiddenGroups=hidden_group_count, allWizardGroups=all_wizard_group_count,
                legacySha256Comparisons=sum(int((item.get("phaseMetrics") or {}).get("phase3HashComparisons", 0) or 0)
                                             for item in package_resolutions),
                byteContentComparisons=simulation.get("byteContentComparisons", 0),
                conditionsEvaluated=simulation.get("conditionsEvaluated", conditions_evaluated),
                unresolvedGroups=unresolved,
                hiddenConditions=hidden_conditions)
    if logger:
        logger.info("FOMOD reconstruction finished: mod=%s state=%s method=%s (%s) groups_resolved=%d hidden_groups=%d sha256_comparisons=%d conditions=%d unresolved=%d",
                    folder.name, state, method_name, primary_method,
                    resolved_group_count, hidden_group_count,
                    sum(int((item.get("phaseMetrics") or {}).get("phase3HashComparisons", 0) or 0)
                        for item in package_resolutions),
                    int(simulation.get("conditionsEvaluated", conditions_evaluated) or 0),
                    len(unresolved),
                    extra={"mvtb_fomod_method": (folder.name, method_name if state == "known" else "not resolved")})
        without_effect = ["{}: {}".format(item["groupName"] or item["stepName"], ", ".join(item["filteredNoEffectPlugins"]))
                          for item in selections if state == "known" and item.get("filteredNoEffectPlugins")]
        if without_effect:
            logger.info("FOMOD options without effect found and not activated: mod=%s | %s",
                        folder.name, " | ".join(without_effect),
                        extra=user_note("fomod_no_effect_notice", [f"{folder.name} => {' | '.join(without_effect)}"]))
    return result
