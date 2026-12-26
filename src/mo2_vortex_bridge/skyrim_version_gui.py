"""Tkinter panel for selectable Skyrim build download sources and safe version changes."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from .localization import translate_source_text as _tr_source

import base64
import json
import os
import queue
import re
import subprocess
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any

from .skyrim_patch_sources import (
    BOBW_MOD_ID,
    PATCH_SOURCES,
    SDM_MOD_ID,
    SDT_MOD_ID,
    SSEVSS_MOD_ID,
    SSEVSS_URL,
    apply_ssevss_patch,
    build_nexus_manual_file_url,
    detect_storefront,
    download_custom_https,
    promote_downloaded_build,
    read_windows_file_version,
)
from .progress_steps import SeenSteps
from .progress_style import ProgressDisplay
from .skyrim_version_manager import (
    ReliquaryRuntime,
    compare_build_versions,
    default_manager_root,
    ensure_reliquary_runtime,
)


NEXUS_REFERENCES = (
    ("skyrim_vm_reference_sdt", "https://www.nexusmods.com/skyrimspecialedition/mods/188916"),
    ("skyrim_vm_reference_unofficial_downgrade", "https://www.nexusmods.com/skyrimspecialedition/mods/57618"),
    ("skyrim_vm_reference_bobw", "https://www.nexusmods.com/skyrimspecialedition/mods/169962"),
    ("skyrim_vm_reference_ssevss", "https://www.nexusmods.com/skyrimspecialedition/mods/195088?tab=files"),
    ("skyrim_vm_ref_sdm", "https://www.nexusmods.com/skyrimspecialedition/mods/190192"),
)

SSEVSS_BUILDS = {
    "steam": ("1.7.104", "1.6.1170", "1.6.640", "1.5.97"),
    "gog": ("1.6.1179", "1.6.1170", "1.6.659"),
}
EXTERNAL_NEXUS_IDS = {"nexus_bobw": BOBW_MOD_ID, "nexus_sdt": SDT_MOD_ID, "nexus_sdm": SDM_MOD_ID}

# Fallback patch-size labels for pairs not present in the bundled or user-local
# File-ID map. These are estimates, not live Nexus metadata or the installed game size.
# Keys are (store, source-version, target-version). Unknown pairs stay unknown.
SSEVSS_KNOWN_FILE_SIZES = {
    ("steam", "1.5.97", "1.6.640"): "1.6 GB",
    ("steam", "1.5.97", "1.6.1170"): "2.1 GB",
    ("steam", "1.5.97", "1.7.104"): "3.0 GB",
    ("steam", "1.6.640", "1.5.97"): "675.6 MB",
    ("steam", "1.6.640", "1.6.1170"): "568.0 MB",
    ("steam", "1.6.640", "1.7.104"): "1.5 GB",
    ("steam", "1.6.1170", "1.5.97"): "755.7 MB",
    ("steam", "1.6.1170", "1.6.640"): "125.6 MB",
    ("steam", "1.6.1170", "1.7.104"): "1.01 GB",
    ("steam", "1.7.104", "1.5.97"): "1.7 GB",
    ("steam", "1.7.104", "1.6.640"): "1.1 GB",
    ("steam", "1.7.104", "1.6.1170"): "1.02 GB",
    ("gog", "1.6.659", "1.6.1170"): "551.6 MB",
    ("gog", "1.6.659", "1.6.1179"): "548.3 MB",
    ("gog", "1.6.1170", "1.6.659"): "108.3 MB",
    ("gog", "1.6.1170", "1.6.1179"): "8.8 MB",
    ("gog", "1.6.1179", "1.6.659"): "104.8 MB",
    ("gog", "1.6.1179", "1.6.1170"): "8.8 MB",
}


def _ssevss_file_id_cache_path() -> Path:
    """Return the per-user metadata cache path (contains no Nexus credentials)."""
    return default_manager_root() / "ssevss-file-id-map.json"


def _load_ssevss_file_id_cache() -> dict[tuple[str, str, str], dict[str, Any]]:
    """Load bundled known mappings and the user's previously resolved local mappings.

    No HTTP request is made here. Existing per-user mappings take precedence so
    a user's verified cache remains usable after upgrading the Toolkit.
    """
    bundled_path = Path(__file__).resolve().parent / "data" / "ssevss-file-id-map.json"
    user_path = _ssevss_file_id_cache_path()
    result: dict[tuple[str, str, str], dict[str, Any]] = {}
    for path in (bundled_path, user_path):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        rows = payload.get("files") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            store = str(row.get("store") or "").casefold()
            source = _version_triplet(row.get("source_version") or "")
            target = _version_triplet(row.get("target_version") or "")
            file_id = str(row.get("file_id") or "").strip()
            file_name = str(row.get("file_name") or "").strip()
            parsed_name = _parse_ssevss_catalog_name(file_name)
            if (
                store not in {"steam", "gog"} or not source or not target
                or not file_id.isdigit() or int(file_id) <= 0
                or not parsed_name
                or parsed_name.get("store") != store
                or parsed_name.get("source_version") != source
                or parsed_name.get("target_version") != target
            ):
                continue
            try:
                size_bytes = max(0, int(row.get("size_bytes") or 0))
            except (TypeError, ValueError):
                size_bytes = 0
            result[(store, source, target)] = {
                "file_id": file_id, "file_name": file_name,
                "size_bytes": size_bytes,
                "size_label": _format_file_size(size_bytes) if size_bytes > 0 else str(row.get("size_label") or ""),
            }
    return result


def _save_ssevss_file_id_cache(metadata: dict[tuple[str, str, str], dict[str, Any]]) -> None:
    """Persist user-confirmed exact Nexus version-to-file-ID mappings locally."""
    path = _ssevss_file_id_cache_path()
    rows = []
    for (store, source, target), value in sorted(metadata.items()):
        file_id = str(value.get("file_id") or "").strip()
        file_name = str(value.get("file_name") or "").strip()
        parsed_name = _parse_ssevss_catalog_name(file_name)
        if (
            not file_id.isdigit() or int(file_id) <= 0 or not parsed_name
            or parsed_name.get("store") != str(store).casefold()
            or parsed_name.get("source_version") != _version_triplet(source)
            or parsed_name.get("target_version") != _version_triplet(target)
        ):
            continue
        rows.append({
            "store": store, "source_version": source, "target_version": target,
            "file_id": file_id, "file_name": file_name,
            "size_bytes": int(value.get("size_bytes") or 0),
            "size_label": str(value.get("size_label") or ""),
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    temporary.write_text(json.dumps({"schema": 1, "files": rows}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _format_file_size(size_bytes: int | str | None, *, build: bool = False) -> str:
    """Format the bytes transferred/downloaded using decimal Nexus/Steam units.

    Nexus file listings report decimal MB/GB. Using MiB/GiB here made the same
    archive appear smaller than the size shown on the actual download page.
    """
    try:
        size = int(size_bytes or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return "—"
    if size >= 1_000_000_000:
        label = f"{size / 1_000_000_000:.2f} GB"
    elif size >= 1_000_000:
        label = f"{size / 1_000_000:.1f} MB"
    elif size >= 1_000:
        label = f"{size / 1_000:.1f} KB"
    else:
        label = f"{size} B"
    return f"{label} (Build)" if build else label

def _parse_ssevss_catalog_name(filename: str) -> dict[str, str] | None:
    """Parse Nexus' visible file title, which may omit the archive suffix.

    Nexus displays archive names without ``.zip`` in the Files list. Do not
    use Path.suffix here: a suffix such as ``.640`` is part of the version,
    not an archive extension.
    """
    value = str(filename or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    value = re.sub(r"(?i)\.(?:zip|7z|rar)$", "", value).strip()
    normalized = value.replace("_", "-").replace(" ", "-")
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


def _build_ssevss_metadata(files: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Index exact standard SSEVSS patch rows by store/from/to and preserve Nexus size."""
    result: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in files:
        if not isinstance(row, dict):
            continue
        filename = str(row.get("file_name") or row.get("name") or "")
        parsed = _parse_ssevss_catalog_name(filename)
        if not parsed:
            continue
        # _parse_ssevss_catalog_name matches the complete title, so language,
        # SKSE, BOBW, deployer and hash files are excluded by construction.
        try:
            size_bytes = int(float(row.get("size_kb") or 0) * 1024)
        except (TypeError, ValueError):
            size_bytes = 0
        pair_key = (parsed["store"], parsed["source_version"], parsed["target_version"])
        # Nexus lists current file entries before older duplicate/archived rows.
        # Keep the first exact standard patch for a pair so a later historical
        # duplicate cannot silently replace the currently listed File ID.
        if pair_key in result:
            continue
        result[pair_key] = {
            "file_name": filename, "file_id": str(row.get("file_id") or ""),
            "size_bytes": size_bytes, "size_label": _format_file_size(size_bytes),
        }
    return result


def _expected_ssevss_filename(item: dict[str, Any] | None) -> str:
    """Return the standard SSEVSS archive name implied by a selected catalog row."""
    row = item or {}
    existing = str(row.get("file_name") or "").strip()
    if existing:
        return existing
    store = str(row.get("store") or "").strip().upper()
    source = _version_triplet(row.get("source_version") or "")
    target = _version_triplet(row.get("target_version") or row.get("label") or "")
    if store in {"STEAM", "GOG"} and source and target:
        return f"{store}-{source}-To-{target}.zip"
    return "Nexus-Patchdatei"


def _exact_ssevss_file_row(
    item: dict[str, Any] | None,
    metadata: dict[tuple[str, str, str], dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Return a file row only when its visible title matches the selected pair exactly."""
    selected = item or {}
    key = (
        str(selected.get("store") or "").casefold(),
        _version_triplet(selected.get("source_version") or ""),
        _version_triplet(selected.get("target_version") or selected.get("label") or ""),
    )
    if key[0] not in {"steam", "gog"} or not key[1] or not key[2]:
        return None
    candidate = (metadata or {}).get(key)
    if not isinstance(candidate, dict):
        return None
    file_id = str(candidate.get("file_id") or "").strip()
    parsed_name = _parse_ssevss_catalog_name(
        str(candidate.get("file_name") or candidate.get("name") or "")
    )
    if (
        not file_id.isdigit() or int(file_id) <= 0 or not parsed_name
        or (parsed_name.get("store"), parsed_name.get("source_version"), parsed_name.get("target_version")) != key
    ):
        return None
    return dict(candidate, file_id=file_id)


def _looks_like_steam_auth_error(error: BaseException | str) -> bool:
    """Recognize common Reliquary session failures so the sign-in UI can be opened automatically."""
    message = str(error or "").casefold()
    markers = (
        "login", "log in", "logged in", "sign in", "signed in", "steam guard",
        "authentication", "authenticate", "unauthor", "credential", "no session",
        "session expired", "not logged", "not authenticated", "qr code",
    )
    return any(marker in message for marker in markers)


def _version_sort_key(value: str) -> tuple[int, ...]:
    numbers = tuple(int(part) for part in re.findall(r"\d+", str(value)))
    return numbers or (0,)


def _decode_fields(parts: list[str]) -> list[str]:
    decoded: list[str] = []
    for value in parts:
        try:
            decoded.append(base64.b64decode(value.encode("ascii")).decode("utf-8"))
        except Exception:
            decoded.append(value)
    return decoded


def _version_triplet(value: str) -> str:
    numbers = re.findall(r"\d+", str(value or ""))
    return ".".join(str(int(item)) for item in numbers[:3]) if len(numbers) >= 3 else ""


def _store_matches(installed_store: str, entry_store: str) -> bool:
    installed = str(installed_store or "unknown").casefold()
    entry = str(entry_store or "unknown").casefold()
    return installed in {"steam", "gog"} and entry == installed


def _catalog_from_version_label(item: dict[str, Any]) -> str:
    """Show All for full builds, which can be installed from any source runtime.

    Keep unknown/local archives distinct from universal builds: a missing version
    in an unrecognized filename is shown as ??, not as a universal compatibility claim.
    """
    entry_type = str(item.get("entry_type") or "")
    if entry_type in {"full_build", "local_build"}:
        return "All"
    source_version = str(item.get("source_version") or "").strip()
    return "??" if not source_version or source_version in {"—", "--", "-"} else source_version


def _version_sort_key(value: str) -> tuple[int, ...]:
    """Numeric version tuple used for natural, descending catalog sorting."""
    numbers = re.findall(r"\d+", str(value or ""))
    return tuple(int(part) for part in numbers) if numbers else (0,)


def _catalog_group(item: dict[str, Any], current_store: str, current_version: str) -> int:
    """Order local applicable files, own-version downloads, other direct downloads, then the rest."""
    store = str(item.get("store") or "unknown").casefold()
    source_version = _version_triplet(item.get("source_version") or "")
    entry_type = str(item.get("entry_type") or "")
    target_version = _version_triplet(item.get("target_version") or item.get("label") or "")
    local = entry_type in {"local_patch", "local_build"}
    compatible_store = _store_matches(current_store, store)
    compatible_source = bool(current_version and source_version == current_version)

    if local and compatible_store and (entry_type == "local_build" or compatible_source):
        return 0
    if (not local and compatible_store and not item.get("_incompatible")
            and bool(item.get("download_available"))
            and (entry_type == "full_build" or compatible_source)):
        return 1
    if bool(item.get("download_available")) or (local and target_version):
        return 2
    return 3


def _catalog_sort_key(item: dict[str, Any], current_store: str, current_version: str) -> tuple[Any, ...]:
    return (
        _catalog_group(item, current_store, current_version),
        tuple(-part for part in _version_sort_key(item.get("target_version") or item.get("label") or "")),
        str(item.get("store") or "").casefold(),
        str(item.get("source_version") or ""),
        str(item.get("display") or item.get("label") or "").casefold(),
    )


def _verify_reliquary_build_identity(
    identified: dict[str, Any] | None,
    target_id: str | None,
    target_version: str,
    *,
    verification_mode: str = "catalog_id",
) -> dict[str, Any]:
    """Verify a downloaded Steam folder against its selected catalog target.

    Reliquary catalog IDs are opaque identifiers and are not interchangeable
    with executable version strings. Folders discovered locally only expose
    their PE version at inventory time, so those rows must be verified by the
    hash-identified Reliquary label rather than by comparing that label with
    the synthetic local-row ID. Catalog-origin downloads retain strict ID
    matching.
    """
    current = identified if isinstance(identified, dict) else {}
    actual_id = str(current.get("id") or "").strip()
    actual_label = str(current.get("label") or "").strip()
    expected_label = _version_triplet(target_version)
    actual_triplet = _version_triplet(actual_label)
    confidence = str(current.get("confidence") or "unknown")

    if not actual_label or not actual_triplet:
        raise RuntimeError(
            _tr_source(
                'Reliquary konnte den heruntergeladenen Ordner keiner bekannten Steam-Version zuordnen. ' +
                'Erwartet: {__mvtb_0}; erkannte Version: {__mvtb_1}; ' +
                'Erkennungssicherheit: {__mvtb_2}. Die Installation bleibt unverändert.',
                __mvtb_0=expected_label or target_version or '?',
                __mvtb_1=actual_label or 'nicht erkannt',
                __mvtb_2=confidence,
            )
        )

    mode = str(verification_mode or "catalog_id").casefold()
    if mode not in {"label", "catalog_id"}:
        raise ValueError(f"Unsupported Reliquary verification mode: {mode}")
    if not expected_label:
        raise RuntimeError(
            _tr_source(
                'Die ausgewählte Zielversion ist ungültig oder enthält keine vollständige Versionsnummer: {__mvtb_0}.',
                __mvtb_0=target_version or '?',
            )
        )

    if mode == "label":
        # Locally discovered folders have synthetic UI IDs. Their identity is
        # the executable version hash-identified by Reliquary, not that ID.
        if actual_triplet != expected_label:
            raise RuntimeError(
                _tr_source(
                    'Der ausgewählte Downloadordner enthält laut Reliquary Version {__mvtb_0} ' +
                    '(Katalog-ID {__mvtb_1}); ausgewählt wurde Version {__mvtb_2}. ' +
                    'Die Installation bleibt unverändert.',
                    __mvtb_0=actual_triplet, __mvtb_1=actual_id or '—',
                    __mvtb_2=expected_label,
                )
            )
    else:
        expected_id = str(target_id or "").strip()
        if not expected_id or actual_id != expected_id:
            raise RuntimeError(
                _tr_source(
                    'Der ausgewählte Downloadordner wurde als {__mvtb_0} erkannt ' +
                    '(Katalog-ID {__mvtb_1}); erwartet wurde {__mvtb_2} ' +
                    '(Katalog-ID {__mvtb_3}). Die Installation bleibt unverändert.',
                    __mvtb_0=actual_triplet, __mvtb_1=actual_id or '—',
                    __mvtb_2=expected_label,
                    __mvtb_3=expected_id or '—',
                )
            )
        # A catalog ID and the version label are separate evidence. Both must
        # agree; a stale/malformed catalog row must never bless different bytes.
        if actual_triplet != expected_label:
            raise RuntimeError(
                _tr_source(
                    'Reliquary-Katalog-ID stimmt überein, aber die erkannte Version {__mvtb_0} ' +
                    'entspricht nicht der gewählten Zielversion {__mvtb_1}. ' +
                    'Die Installation bleibt unverändert.',
                    __mvtb_0=actual_triplet, __mvtb_1=expected_label,
                )
            )
    return current


def _is_known_nonfatal_reliquary_warning(line: str) -> bool:
    """Filter only the known protobuf/JDK Unsafe deprecation banner."""
    value = str(line or "").casefold()
    return any(marker in value for marker in (
        "a terminally deprecated method in sun.misc.unsafe has been called",
        "sun.misc.unsafe::arraybaseoffset has been called by com.google.protobuf.unsafeutil",
        "please consider reporting this to the maintainers of class com.google.protobuf.unsafeutil",
        "sun.misc.unsafe::arraybaseoffset will be removed in a future release",
    ))



_PROMOTE_DOWNLOAD_PHASES = (
    "verify_download",
    "compare_files",
    "backup_files",
    "copy_files",
    "verify_install",
)


def _promote_download_phase_index(phase: str) -> int | None:
    """Return the Profile-Transfer-style phase index for full-build promotion progress."""
    value = str(phase or "").strip().casefold().replace("_", "-")
    if any(token in value for token in ("compare", "vergleich")):
        return 2
    if "back up original files" in value or "originaldateien" in value and any(
        token in value for token in ("sicher", "backup", "sichern")
    ):
        return 3
    if any(token in value for token in (
        "copy changed files", "transfer changed files", "übertrage geänderte dateien",
        "geaenderte dateien",
    )):
        return 4
    return None


def _skyrim_phase_progress_percent(
    current: float, total: float, phase_index: int, phase_total: int,
) -> int:
    """Map a real local phase ratio into an equal-width overall progress segment."""
    count = max(1, int(phase_total))
    index = max(1, min(int(phase_index), count))
    segment_start = ((index - 1) * 100) // count
    segment_end = (index * 100) // count - 1
    try:
        denominator = max(0.0, float(total or 0))
        numerator = max(0.0, float(current or 0))
    except (TypeError, ValueError, OverflowError):
        denominator = numerator = 0.0
    ratio = min(1.0, numerator / denominator) if denominator > 0 else 0.0
    width = max(1, segment_end - segment_start + 1)
    percent = segment_start + int(ratio * width)
    return max(segment_start, min(segment_end, percent))


def _is_supported_patch_archive(filename: str | Path) -> bool:
    """Return whether a local SSEVSS patch uses a supported archive container."""
    return Path(str(filename or "")).suffix.casefold() in {".zip", ".7z", ".rar"}


def _parse_ssevss_archive_name(filename: str) -> dict[str, str] | None:
    """Return the source/target pair encoded in a ZIP, 7z, or RAR patch filename."""
    if not _is_supported_patch_archive(filename):
        return None
    stem = Path(str(filename or "")).stem.casefold().replace("_", "-").replace(" ", "-")
    match = re.search(r"(?P<store>steam|gog)[_-](?P<source>\d+(?:\.\d+){2,})[-_]to[-_](?P<target>\d+(?:\.\d+){2,})", stem)
    if not match:
        return None
    return {
        "store": match.group("store"),
        "source_version": _version_triplet(match.group("source")),
        "target_version": _version_triplet(match.group("target")),
    }


class SkyrimVersionManagerPanel(ttk.Frame):
    """Version manager using Reliquary plus an offline Nexus file-ID catalog."""

    def __init__(self, app: Any, master: Any):
        super().__init__(master, padding=10)
        self.app = app
        self.events: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.worker_running = False
        self.switch_running = False
        self.runtime: ReliquaryRuntime | None = None
        self.versions: list[dict[str, str]] = []
        self.version_by_display: dict[str, dict[str, str]] = {}
        self.current: dict[str, str] = {}
        self.source_label_to_id: dict[str, str] = {}
        self.source_id_to_label: dict[str, str] = {}
        self._refresh_source_labels()
        self.folder_var = tk.StringVar(master=self)
        self.reference_folder_var = tk.StringVar(master=self, value="")
        self.source_var = tk.StringVar(master=self, value=self._source_label("steam_reliquary"))
        self.download_folder_var = tk.StringVar(master=self, value=str(Path(__file__).resolve().parents[2] / "patches"))
        self.target_var = tk.StringVar(master=self)
        self.current_var = tk.StringVar(master=self, value=self._t("skyrim_vm_not_detected"))
        self.action_var = tk.StringVar(master=self, value=self._t("skyrim_vm_choose_target"))
        self.status_var = tk.StringVar(master=self, value=self._t("skyrim_vm_ready"))
        self.patch_backup_enabled_var = tk.BooleanVar(master=self, value=True)
        self.custom_url_var = tk.StringVar(master=self, value="")
        self.direct_url_var = tk.StringVar(master=self, value="")
        self.catalog_by_iid: dict[str, dict[str, Any]] = {}
        self.selected_catalog_item: dict[str, Any] | None = None
        self.catalog_row_counter = 0
        self.ssevss_remote_metadata: dict[tuple[str, str, str], dict[str, Any]] = _load_ssevss_file_id_cache()
        # Local cache only: no Nexus Files page/widget requests are made.
        self._active_worker_operation: str | None = None
        self._progress_phase_position: tuple[int, int] | None = None
        self._progress_phase_last_percent: int | None = None
        self._last_logged_phase: str | None = None
        self._last_logged_progress: dict[str, int] = {}
        self.completed_download_dir: Path | None = None
        self.completed_download_target: str = ""
        self.completed_patch_zip: Path | None = None
        self._build()
        self.after(120, self._drain_events)
        self.apply_language()
        self._source_changed()
        self._refresh_catalog_files()

    def _t(self, key: str, **values: Any) -> str:
        return self.app._t(key, **values)

    def _source_label(self, source_id: str) -> str:
        names = {
            "steam_reliquary": self.app._t("skyrim_vm_source_steam"),
            "nexus_ssevss": self.app._t("skyrim_vm_source_ssevss"),
            "nexus_bobw": self.app._t("skyrim_vm_source_bobw"),
            "nexus_sdt": self.app._t("skyrim_vm_source_sdt"),
            "nexus_sdm": self.app._t("skyrim_vm_source_sdm"),
            "custom_https": self.app._t("skyrim_vm_source_custom"),
        }
        return names.get(source_id, source_id)

    def _refresh_source_labels(self) -> None:
        self.source_label_to_id = {self._source_label(key): key for key in PATCH_SOURCES}
        self.source_id_to_label = {source_id: label for label, source_id in self.source_label_to_id.items()}

    def _selected_source(self) -> str:
        return self.source_label_to_id.get(self.source_var.get(), "steam_reliquary")

    def _append_log(self, message: str) -> None:
        """Append one timestamped line to the scrollable Skyrim operation log."""
        widget = getattr(self, "log_text", None)
        if widget is None:
            return
        stamp = time.strftime("%H:%M:%S")
        try:
            widget.configure(state="normal")
            widget.insert("end", f"[{stamp}] {str(message).rstrip()}\n")
            widget.see("end")
            widget.configure(state="disabled")
        except tk.TclError:
            pass

    def _clear_catalog(self) -> None:
        if not hasattr(self, "catalog_tree"):
            return
        for iid in self.catalog_tree.get_children(""):
            self.catalog_tree.delete(iid)
        self.catalog_by_iid.clear()
        self.catalog_row_counter = 0
        self.selected_catalog_item = None
        self._update_selected_action_label()
        self.selected_download_button.configure(state="disabled")
        self.selected_patch_button.configure(state="disabled")

    def _catalog_add(self, item: dict[str, Any], *, incompatible: bool = False, local: bool = False) -> None:
        """Collect one catalog entry; rows are sorted and rendered as one grouped list."""
        item["_incompatible"] = incompatible
        item["_local"] = local
        pending = getattr(self, "_catalog_pending", None)
        if pending is None:
            self._catalog_pending = []
            pending = self._catalog_pending
        pending.append(item)

    def _render_catalog(self, current_store: str, current_version: str) -> None:
        for iid in self.catalog_tree.get_children(""):
            self.catalog_tree.delete(iid)
        self.catalog_by_iid.clear()
        self.catalog_row_counter = 0

        groups = {
            0: self._t("skyrim_vm_group_downloaded_compatible"),
            1: self._t("skyrim_vm_group_downloadable_compatible"),
            2: self._t("skyrim_vm_group_downloadable_other"),
            3: self._t("skyrim_vm_group_remaining"),
        }
        grouped: dict[int, list[dict[str, Any]]] = {key: [] for key in groups}
        for item in self._catalog_pending:
            group = _catalog_group(item, current_store, current_version)
            grouped[group].append(item)
        self._catalog_pending = []

        for group_id, heading in groups.items():
            items = sorted(
                grouped[group_id],
                key=lambda row: _catalog_sort_key(row, current_store, current_version),
            )
            if not items:
                continue
            heading_iid = f"skyrim_group_{group_id}"
            self.catalog_tree.insert(
                "", "end", iid=heading_iid,
                values=(heading, "", "", "", "", ""),
                tags=(f"group_{group_id}",),
            )
            for item in items:
                self.catalog_row_counter += 1
                iid = f"skyrim_catalog_{self.catalog_row_counter}"
                incompatible = bool(item.get("_incompatible"))
                local = bool(item.get("_local"))
                if incompatible:
                    tags = ("local_incompatible",) if local else ("incompatible",)
                elif local:
                    tags = ("local",)
                else:
                    tags = ()
                size_label = str(item.get("size_label") or "")
                if not size_label and item.get("size_bytes") is not None:
                    size_label = _format_file_size(item.get("size_bytes"), build=bool(item.get("size_is_build")))
                values = (
                    _catalog_from_version_label(item),
                    str(item.get("target_version") or item.get("label") or "—"),
                    str(item.get("store") or "—").upper(),
                    size_label or "—",
                    str(item.get("server") or ""),
                    str(item.get("kind_label") or ""),
                )
                self.catalog_tree.insert("", "end", iid=iid, values=values, tags=tags)
                item["_iid"] = iid
                self.catalog_by_iid[iid] = item

        self.selected_catalog_item = None
        self.selected_download_button.configure(state="disabled")
        self.selected_patch_button.configure(state="disabled")

    def _rebuild_catalog(self) -> None:
        current_store = str(self.current.get("store") or "unknown").casefold()
        if current_store not in {"steam", "gog"}:
            current_store = "unknown"
        current_version = _version_triplet(self.current.get("label") or self.current.get("id") or "")
        self._catalog_pending: list[dict[str, Any]] = []

        # First inventory the local download directory. Exact local SSEVSS files
        # are then shown in the first group and are not duplicated as online rows.
        self._refresh_local_catalog_rows(current_store)
        local_patch_keys = {
            (str(row.get("store") or "").casefold(),
             _version_triplet(row.get("source_version") or ""),
             _version_triplet(row.get("target_version") or ""))
            for row in self._catalog_pending
            if row.get("entry_type") == "local_patch"
            and _version_triplet(row.get("source_version") or "")
            and _version_triplet(row.get("target_version") or "")
        }
        local_build_versions = {
            _version_triplet(row.get("target_version") or "")
            for row in self._catalog_pending
            if row.get("entry_type") == "local_build"
            and _version_triplet(row.get("target_version") or "")
        }

        # Reliquary supplies complete Steam builds. These can be downloaded
        # regardless of the installed Steam runtime because they are full builds.
        for version in self.versions:
            label = str(version.get("label") or version.get("id") or "").strip()
            if not label:
                continue
            # Reliquary's catalog `bytes` field is the complete target build
            # footprint, not the bytes that must be fetched from Steam for this
            # particular installation. The true fetch amount depends on the
            # currently installed files and is shown after Reliquary creates
            # the operation plan. Do not present build footprint as download size.
            try:
                build_bytes = int(version.get("bytes") or 0)
            except (TypeError, ValueError):
                build_bytes = 0
            target_version = _version_triplet(label) or label
            if target_version in local_build_versions:
                continue
            item = {
                "entry_type": "full_build", "id": str(version.get("id") or label),
                "label": label, "display": label, "store": "steam",
                "source_version": "—", "target_version": target_version,
                "source_id": "steam_reliquary", "server": "Steam",
                "build_size_bytes": build_bytes,
                "size_label": self._t("skyrim_vm_download_size_calculated_by_steam"),
                "download_available": target_version != current_version or current_store != "steam",
                "kind_label": self._t("skyrim_vm_kind_full_build"), "catalog_version": dict(version),
            }
            self._catalog_add(item, incompatible=not _store_matches(current_store, "steam"), local=False)

        # Show locally known SSEVSS from/to pairs, including bundled and
        # user-verified file-ID mappings. Exact captured size labels take priority;
        # legacy estimates remain a fallback for pairs without a mapping.
        pair_keys = set(SSEVSS_KNOWN_FILE_SIZES) | set(self.ssevss_remote_metadata)
        if current_store in {"steam", "gog"} and current_version:
            pair_keys.update((current_store, current_version, _version_triplet(target))
                             for target in SSEVSS_BUILDS.get(current_store, ()))

        for store, source_version, target_version in sorted(
            pair_keys,
            key=lambda key: (key[0], _version_sort_key(key[2]), _version_sort_key(key[1])),
            reverse=True,
        ):
            source_version = _version_triplet(source_version)
            target_version = _version_triplet(target_version)
            if not source_version or not target_version:
                continue
            if (store, source_version, target_version) in local_patch_keys:
                continue
            pair = (store, source_version, target_version)
            remote = self.ssevss_remote_metadata.get(pair, {})
            fallback_size_label = SSEVSS_KNOWN_FILE_SIZES.get(pair)
            remote_size = int(remote.get("size_bytes") or 0)
            size_label = (
                _format_file_size(remote_size) if remote_size > 0
                else str(remote.get("size_label") or fallback_size_label or "—")
            )
            direct_available = bool(remote.get("file_id") or fallback_size_label)
            if _store_matches(current_store, store) and target_version == current_version:
                direct_available = False
            compatible = _store_matches(current_store, store) and bool(current_version) and source_version == current_version
            item = {
                "entry_type": "version", "id": target_version, "label": target_version,
                "display": f"{source_version} → {target_version}", "store": store,
                "source_id": "nexus_ssevss", "source_version": source_version,
                "target_version": target_version, "server": "nexusmods.com",
                "size_label": size_label, "file_name": remote.get("file_name", ""),
                "file_id": remote.get("file_id", ""), "download_available": direct_available,
                "kind_label": self._t("skyrim_vm_kind_delta_patch"),
            }
            self._catalog_add(item, incompatible=not compatible, local=False)

        self._render_catalog(current_store, current_version)
        if current_store == "unknown":
            self.current_target_label.configure(text=self._t("skyrim_vm_catalog_store_unknown"))
        else:
            self.current_target_label.configure(text=self._t("skyrim_vm_catalog_hint"))

    def _refresh_local_catalog_rows(self, current_store: str | None = None) -> None:
        base = Path(__file__).resolve().parents[2] / "patches"
        base.mkdir(parents=True, exist_ok=True)
        current_store = str(current_store or self.current.get("store") or "unknown").casefold()
        try:
            entries = sorted(base.iterdir(), key=lambda path: path.name.casefold())
        except OSError as exc:
            self._append_log(_tr_source('Lokale Patchliste konnte nicht gelesen werden: {__mvtb_0}', __mvtb_0=exc))
            return
        installed = _version_triplet(self.current.get("label") or self.current.get("id") or "")
        for path in entries:
            if path.name.endswith((".part", ".mvtb.json")) or path.name.casefold().endswith(".mvtb.json"):
                continue
            if path.is_file() and path.suffix.casefold() not in {".zip", ".7z", ".rar", ".exe", ".msi", ".bin", ".7z.001"}:
                continue
            if path.is_dir() and not (path / "SkyrimSE.exe").is_file():
                continue
            parsed = _parse_ssevss_archive_name(path.name) if path.is_file() else None
            if path.is_dir():
                build_version = _version_triplet(read_windows_file_version(path / "SkyrimSE.exe") or "")
                item = {
                    "entry_type": "local_build", "path": path, "label": build_version or path.name,
                    "display": f"{build_version or path.name} · {path.name}", "store": "steam",
                    "source_version": "—", "target_version": build_version or path.name,
                    "source_id": "steam_reliquary", "server": self._t("skyrim_vm_local_folder"),
                    "size_label": self._t("skyrim_vm_folder_size_label"),
                    "download_available": False,
                    "kind_label": self._t("skyrim_vm_kind_local_build"),
                }
                self._catalog_add(item, incompatible=current_store != "steam", local=True)
                continue
            store = parsed.get("store") if parsed else "unknown"
            source_version = parsed.get("source_version", "") if parsed else ""
            target_version = parsed.get("target_version", "") if parsed else ""
            if parsed:
                display = f"{target_version} ← {source_version} · {path.name}"
                kind_label = self._t("skyrim_vm_kind_local_patch")
            else:
                display = path.name
                kind_label = self._t("skyrim_vm_kind_local_file")
            try:
                local_size = path.stat().st_size if path.is_file() else 0
            except OSError:
                local_size = 0
            item = {
                "entry_type": "local_patch", "path": path, "label": target_version,
                "display": display, "store": store, "source_version": source_version or "—",
                "target_version": target_version or "—", "server": self._t("skyrim_vm_local_folder"),
                "size_bytes": local_size, "source_id": "nexus_ssevss", "download_available": False,
                "kind_label": kind_label,
            }
            incompatible = not bool(parsed) or current_store not in {"steam", "gog"} or not _store_matches(current_store, store)
            if parsed and current_store in {"steam", "gog"} and store == current_store:
                if installed and source_version != installed:
                    incompatible = True
            elif parsed and current_store == "unknown":
                incompatible = True
            self._catalog_add(item, incompatible=incompatible, local=True)

    def _refresh_catalog_files(self) -> None:
        """Reload bundled and per-user file-ID mappings without contacting Nexus."""
        self.ssevss_remote_metadata = _load_ssevss_file_id_cache()
        self._rebuild_catalog()
        self._append_log(
            self._t("skyrim_vm_catalog_refreshed")
            + " " + _tr_source("Offline-Nexus-Katalog: {__mvtb_0} geprüfte Dateizuordnungen.", __mvtb_0=len(self.ssevss_remote_metadata))
        )

    def _update_selected_action_label(self, item: dict[str, Any] | None = None) -> None:
        row = item or {}
        entry_type = str(row.get("entry_type") or "")
        if entry_type in {"full_build", "local_build"}:
            key = "skyrim_vm_install_selected_build"
        elif entry_type == "version" and str(row.get("source_id") or "") == "nexus_ssevss":
            key = "skyrim_vm_choose_patch_action"
        else:
            key = "skyrim_vm_download_selected"
        self.selected_download_button.configure(text=self._t(key))

    def _on_catalog_selection(self, _event: Any = None) -> None:
        selected = self.catalog_tree.selection()
        if not selected:
            self.selected_catalog_item = None
            self._update_selected_action_label()
            self.selected_download_button.configure(state="disabled")
            self.selected_patch_button.configure(state="disabled")
            return
        item = self.catalog_by_iid.get(selected[0])
        if not item:
            self.catalog_tree.selection_remove(selected[0])
            self.selected_catalog_item = None
            self._update_selected_action_label()
            self.selected_download_button.configure(state="disabled")
            self.selected_patch_button.configure(state="disabled")
            return
        if item.get("_incompatible"):
            self.catalog_tree.selection_remove(selected[0])
            self.selected_catalog_item = None
            self._update_selected_action_label()
            self.selected_download_button.configure(state="disabled")
            self.selected_patch_button.configure(state="disabled")
            self.status_var.set(self._t("skyrim_vm_store_mismatch"))
            return
        self.selected_catalog_item = item
        entry_type = item.get("entry_type")
        self._update_selected_action_label(item)
        if entry_type in {"version", "full_build"}:
            self.source_var.set(self._source_label(str(item.get("source_id"))))
            self.target_var.set(f"{item.get('label')}  [{item.get('id')}]")
            self.version_by_display[self.target_var.get()] = {
                "id": str(item.get("id") or item.get("label")), "label": str(item.get("label") or ""),
                "store": str(item.get("store") or ""), "source_id": str(item.get("source_id") or ""),
                "server": str(item.get("server") or ""),
                "source_version": str(item.get("source_version") or ""),
                "file_id": str(item.get("file_id") or ""),
                "file_name": str(item.get("file_name") or ""),
                "entry_type": str(item.get("entry_type") or ""),
            }
            self._source_changed(update_status=False)
            same_as_installed = (
                str(item.get("store") or "").casefold() == str(self.current.get("store") or "").casefold()
                and _version_triplet(item.get("target_version") or item.get("label") or "")
                == _version_triplet(self.current.get("label") or self.current.get("id") or "")
            )
            can_download = bool(item.get("download_available")) and not same_as_installed
            self.selected_download_button.configure(state="normal" if can_download else "disabled")
            self.selected_patch_button.configure(state="disabled")
            if same_as_installed:
                self.status_var.set(self._t("skyrim_vm_already_target"))
            self._update_action_hint()
        else:
            patch_info = _parse_ssevss_archive_name(Path(str(item.get("path") or "")).name)
            can_apply = bool(
                entry_type == "local_patch" and patch_info and _is_supported_patch_archive(item.get("path"))
                and patch_info.get("store") == str(self.current.get("store") or "").casefold()
                and patch_info.get("source_version") == _version_triplet(self.current.get("label") or self.current.get("id") or "")
            )
            self.selected_patch_button.configure(state="normal" if can_apply else "disabled")
            if entry_type == "local_build":
                self.completed_download_dir = Path(str(item.get("path")))
                self.completed_download_target = str(item.get("target_version") or item.get("label") or "")
                if self.completed_download_target:
                    display = f"{self.completed_download_target}  [{self.completed_download_target}]"
                    self.version_by_display[display] = {
                        "id": self.completed_download_target, "label": self.completed_download_target,
                        "store": "steam", "source_id": "steam_reliquary", "server": _tr_source('Lokaler Downloadordner'),
                    }
                    self.target_var.set(display)
                    self.source_var.set(self._source_label("steam_reliquary"))
                    self._source_changed(update_status=False)
                same_as_installed = (
                    _version_triplet(self.completed_download_target)
                    == _version_triplet(self.current.get("label") or self.current.get("id") or "")
                )
                self.selected_download_button.configure(
                    state="normal" if self.completed_download_dir.is_dir() and not same_as_installed else "disabled"
                )
                if same_as_installed:
                    self.status_var.set(self._t("skyrim_vm_already_target"))
            elif entry_type == "local_patch":
                self.completed_patch_zip = Path(str(item.get("path")))
                self.selected_download_button.configure(state="disabled")
            else:
                self.selected_download_button.configure(state="disabled")
            self.action_var.set(self._t("skyrim_vm_local_item_selected", name=str(item.get("display") or "")))

    def _download_selected_catalog_item(self) -> None:
        """Run the one contextual action for the currently selected catalog row."""
        item = self.selected_catalog_item
        if not item:
            messagebox.showinfo(self._t("skyrim_vm_title"), self._t("skyrim_vm_choose_target"))
            return
        entry_type = str(item.get("entry_type") or "")
        if entry_type == "local_patch":
            self._apply_selected_local_patch()
            return
        if entry_type == "local_build":
            self._install_downloaded()
            return
        if entry_type == "full_build":
            self._download_and_auto_install()
            return
        if entry_type == "version" and str(item.get("source_id") or "") == "nexus_ssevss":
            self._show_ssevss_patch_actions(item)
            return
        if not item.get("download_available"):
            self.status_var.set(self._t("skyrim_vm_catalog_not_directly_available"))
            return
        self._download_only()

    def _is_compatible_ssevss_item(self, item: dict[str, Any] | None) -> bool:
        row = item or {}
        current_store = str(self.current.get("store") or "unknown").casefold()
        current_version = _version_triplet(self.current.get("label") or self.current.get("id") or "")
        return bool(
            row.get("entry_type") == "version"
            and str(row.get("source_id") or "") == "nexus_ssevss"
            and not row.get("_incompatible")
            and current_store in {"steam", "gog"}
            and str(row.get("store") or "").casefold() == current_store
            and _version_triplet(row.get("source_version") or "") == current_version
            and _version_triplet(row.get("target_version") or row.get("label") or "")
        )

    def _on_catalog_row_click(self, event: Any) -> None:
        """Show actions when the user clicks a compatible online SSEVSS row."""
        try:
            iid = self.catalog_tree.identify_row(event.y)
        except (AttributeError, tk.TclError):
            return
        item = self.catalog_by_iid.get(iid)
        if not self._is_compatible_ssevss_item(item):
            return
        selected = dict(item or {})
        # Treeview selection handlers run during the same mouse event. Defer
        # the modal until Tk has completed that selection update.
        try:
            self.after_idle(lambda: self._show_ssevss_patch_actions(selected))
        except tk.TclError:
            pass

    def _show_selected_ssevss_actions(self) -> None:
        self._show_ssevss_patch_actions(self.selected_catalog_item)

    def _show_ssevss_patch_actions(self, item: dict[str, Any] | None = None) -> None:
        """Offer local archive selection, the official Files page, or cancel."""
        row = dict(item or self.selected_catalog_item or {})
        if self.worker_running or not self._is_compatible_ssevss_item(row):
            return

        store = str(row.get("store") or "steam").upper()
        source_version = _version_triplet(row.get("source_version") or "")
        target_version = _version_triplet(row.get("target_version") or row.get("label") or "")
        expected_name = _expected_ssevss_filename({
            "store": store, "source_version": source_version, "target_version": target_version,
            "file_name": "",
        })

        dialog = tk.Toplevel(self)
        dialog.title(self._t("skyrim_vm_compatible_patch_dialog_title"))
        dialog.transient(self.winfo_toplevel())
        dialog.resizable(False, False)
        ttk.Label(
            dialog,
            text=self._t(
                "skyrim_vm_compatible_patch_dialog_text",
                store=store, source=source_version, target=target_version, filename=expected_name,
            ),
            justify="left", wraplength=500,
        ).pack(fill="both", expand=True, padx=18, pady=(16, 12))
        buttons = ttk.Frame(dialog)
        buttons.pack(fill="x", padx=12, pady=(0, 12))
        choice = {"value": "cancel"}

        def finish(value: str) -> None:
            choice["value"] = value
            try:
                dialog.grab_release()
            except tk.TclError:
                pass
            dialog.destroy()

        ttk.Button(
            buttons, text=self._t("skyrim_vm_pick_ssevss_archive"),
            command=lambda: finish("pick"),
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            buttons, text=self._t("skyrim_vm_open_ssevss_download_page"),
            command=lambda: finish("open"),
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            buttons, text=self._t("skyrim_vm_cancel"),
            command=lambda: finish("cancel"),
        ).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", lambda: finish("cancel"))
        dialog.update_idletasks()
        try:
            dialog.grab_set()
            dialog.wait_window()
        except tk.TclError:
            return

        if choice["value"] == "pick":
            self._choose_and_apply_ssevss_archive(row)
        elif choice["value"] == "open":
            self._open_ssevss_files_page(row)

    def _open_ssevss_files_page(self, item: dict[str, Any]) -> None:
        """Open a locally mapped exact file, or the official Files page manually.

        The Toolkit does not request or parse the Nexus website.
        """
        source_version = _version_triplet(item.get("source_version") or "")
        target_version = _version_triplet(item.get("target_version") or item.get("label") or "")
        expected_name = _expected_ssevss_filename({
            "store": item.get("store"), "source_version": source_version,
            "target_version": target_version, "file_name": "",
        })
        resolved = _exact_ssevss_file_row(item, self.ssevss_remote_metadata)
        if resolved:
            self._open_nexus_manual_file(SSEVSS_MOD_ID, resolved, source_id="nexus_ssevss")
            return
        webbrowser.open(SSEVSS_URL)
        detail = _tr_source(
            "Für {__mvtb_0} wurde keine lokale File-ID-Zuordnung gefunden. Die offizielle Files-Seite wurde im Browser geöffnet; bitte dort die passende Datei manuell auswählen.",
            __mvtb_0=expected_name,
        )
        self.status_var.set(detail)
        self._append_log(detail)
        self._append_log(SSEVSS_URL)
        messagebox.showinfo(
            self._t("skyrim_vm_title"),
            detail + "\n\n" + self._t("skyrim_vm_file_id_manual_instructions").format(filename=expected_name),
        )
        entered_id = simpledialog.askstring(
            self._t("skyrim_vm_title"),
            self._t("skyrim_vm_enter_file_id_prompt").format(filename=expected_name),
            parent=self,
        )
        file_id = str(entered_id or "").strip()
        if not file_id:
            return
        if not file_id.isdigit() or len(file_id) > 20 or int(file_id) <= 0:
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_file_id_invalid"))
            return
        store = str(item.get("store") or "").casefold()
        if store not in {"steam", "gog"} or not source_version or not target_version:
            return
        confirm_text = self._t("skyrim_vm_confirm_save_file_id").format(
            filename=expected_name, file_id=file_id,
        )
        if not messagebox.askyesno(self._t("skyrim_vm_title"), confirm_text, icon="warning"):
            return
        key = (store, source_version, target_version)
        self.ssevss_remote_metadata[key] = {
            "file_id": file_id, "file_name": expected_name,
            "size_bytes": 0, "size_label": "",
        }
        _save_ssevss_file_id_cache(self.ssevss_remote_metadata)
        self._rebuild_catalog()
        saved = self._t("skyrim_vm_file_id_saved").format(filename=expected_name, file_id=file_id)
        self.status_var.set(saved)
        self._append_log(saved)
        messagebox.showinfo(self._t("skyrim_vm_title"), saved)

    def _choose_and_apply_ssevss_archive(self, item: dict[str, Any]) -> None:
        """Select a local archive and apply it against the selected version pair."""
        folder = self._validate_folder()
        if not folder:
            return
        source_version = _version_triplet(item.get("source_version") or "")
        target_version = _version_triplet(item.get("target_version") or item.get("label") or "")
        store = str(item.get("store") or "unknown").casefold()
        if not source_version or not target_version or store not in {"steam", "gog"}:
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_local_patch_not_applicable"))
            return
        if store != str(self.current.get("store") or "unknown").casefold() or source_version != _version_triplet(
            self.current.get("label") or self.current.get("id") or ""
        ):
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_store_mismatch"))
            return

        selected = filedialog.askopenfilename(
            parent=self,
            title=self._t("skyrim_vm_pick_ssevss_archive"),
            initialdir=str(self._download_base()),
            filetypes=[
                ("SSEVSS Patcharchive", ("*.zip", "*.7z", "*.rar")),
                ("ZIP-Archive", "*.zip"), ("7-Zip-Archive", "*.7z"),
                ("RAR-Archive", "*.rar"), (self._t("skyrim_vm_file_category"), "*.*"),
            ],
        )
        if not selected:
            return
        patch_path = Path(selected)
        if not patch_path.is_file() or patch_path.suffix.casefold() not in {".zip", ".7z", ".rar"}:
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_local_patch_not_applicable"))
            return
        if not messagebox.askyesno(
            self._t("skyrim_vm_title"), self._t("skyrim_vm_confirm_patch_auto"), icon="warning",
        ):
            return
        self.completed_patch_zip = patch_path
        self._start_worker("apply_patch", folder, payload={
            "patch_zip": str(patch_path), "source_version": source_version,
            "target_version": target_version, "store": store,
            "backup_enabled": bool(self.patch_backup_enabled_var.get()),
            "reference_folder": self._reference_folder_path(),
        })

    def _apply_selected_local_patch(self) -> None:
        item = self.selected_catalog_item or {}
        path = Path(str(item.get("path") or ""))
        patch_info = _parse_ssevss_archive_name(path.name)
        folder = self._validate_folder()
        if not folder or not patch_info or not path.is_file() or not _is_supported_patch_archive(path):
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_local_patch_not_applicable"))
            return
        current = _version_triplet(self.current.get("label") or self.current.get("id") or "")
        store = str(self.current.get("store") or "unknown").casefold()
        if patch_info["store"] != store or patch_info["source_version"] != current:
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_store_mismatch"))
            return
        if not messagebox.askyesno(self._t("skyrim_vm_title"), self._t("skyrim_vm_confirm_patch_auto"), icon="warning"):
            return
        self.completed_patch_zip = path
        self._start_worker("apply_patch", folder, payload={
            "patch_zip": str(path), "source_version": patch_info["source_version"],
            "target_version": patch_info["target_version"], "store": store,
            "backup_enabled": bool(self.patch_backup_enabled_var.get()),
            "reference_folder": self._reference_folder_path(),
        })

    def _download_direct_url(self) -> None:
        url = self.direct_url_var.get().strip()
        if not url:
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_invalid_custom_url"))
            return
        self._start_worker("custom_download", payload={"url": url, "download_dir": str(self._download_base())})

    def _on_page_mousewheel(self, event: Any) -> str | None:
        # Only the visible Skyrim tab owns the wheel. The catalog and log keep
        # their own native scrolling so the outer page does not steal it.
        try:
            if not self.winfo_ismapped():
                return None
            if event.widget in {self.catalog_tree, self.log_text}:
                return None
        except (tk.TclError, AttributeError):
            return None
        if getattr(event, "num", None) == 4:
            self.page_canvas.yview_scroll(-3, "units")
        elif getattr(event, "num", None) == 5:
            self.page_canvas.yview_scroll(3, "units")
        else:
            delta = int(getattr(event, "delta", 0) or 0)
            if delta:
                steps = max(1, abs(delta) // 120)
                self.page_canvas.yview_scroll(-steps if delta > 0 else steps, "units")
        return "break"

    def _build(self) -> None:
        # The complete Manage Skyrim Version page is scrollable, including the
        # progress/status area and the enlarged operation log at the bottom.
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.page_canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        self.page_canvas.grid(row=0, column=0, sticky="nsew")
        self.page_scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.page_canvas.yview)
        self.page_scrollbar.grid(row=0, column=1, sticky="ns")
        self.page_canvas.configure(yscrollcommand=self.page_scrollbar.set)
        root = ttk.Frame(self.page_canvas, padding=(0, 0, 8, 0))
        self.page_canvas_window = self.page_canvas.create_window((0, 0), window=root, anchor="nw")
        root.bind("<Configure>", lambda _event: self.page_canvas.configure(scrollregion=self.page_canvas.bbox("all")))
        self.page_canvas.bind("<Configure>", lambda event: self.page_canvas.itemconfigure(self.page_canvas_window, width=event.width))
        self.bind_all("<MouseWheel>", self._on_page_mousewheel, add="+")
        self.bind_all("<Button-4>", self._on_page_mousewheel, add="+")
        self.bind_all("<Button-5>", self._on_page_mousewheel, add="+")
        self._page_content = root
        root.columnconfigure(0, weight=1)
        root.rowconfigure(3, weight=1)

        self.header = ttk.Label(root, text="", font=("Segoe UI", 15, "bold"))
        self.header.grid(row=0, column=0, sticky="w", pady=(0, 5))
        self.intro = ttk.Label(root, text="", wraplength=1100, justify="left")
        self.intro.grid(row=1, column=0, sticky="ew", pady=(0, 8))

        folder = ttk.LabelFrame(root, text="", padding=8)
        folder.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        folder.columnconfigure(0, weight=1)
        self.folder_frame = folder
        self.folder_label = ttk.Label(folder, text="")
        self.folder_label.grid(row=0, column=0, columnspan=2, sticky="w")
        self.folder_entry = ttk.Entry(folder, textvariable=self.folder_var)
        self.folder_entry.grid(row=1, column=0, sticky="ew", padx=(0, 7), pady=(4, 0))
        self.browse_button = ttk.Button(folder, text="", command=self._browse_folder)
        self.browse_button.grid(row=1, column=1, sticky="ew", pady=(4, 0))
        self.current_label = ttk.Label(folder, text="")
        self.current_label.grid(row=2, column=0, sticky="w", pady=(7, 0))
        self.current_value = ttk.Label(folder, textvariable=self.current_var, wraplength=900)
        self.current_value.grid(row=3, column=0, sticky="w", pady=(2, 0))
        self.detect_button = ttk.Button(folder, text="", command=self._detect)
        self.detect_button.grid(row=2, column=1, rowspan=2, sticky="e", padx=(8, 0), pady=(7, 0))
        self.reference_folder_label = ttk.Label(folder, text="")
        self.reference_folder_label.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.reference_folder_entry = ttk.Entry(folder, textvariable=self.reference_folder_var)
        self.reference_folder_entry.grid(row=5, column=0, sticky="ew", padx=(0, 7), pady=(4, 0))
        self.reference_folder_button = ttk.Button(folder, text="", command=self._browse_reference_folder)
        self.reference_folder_button.grid(row=5, column=1, sticky="ew", pady=(4, 0))

        workspace = ttk.Frame(root)
        workspace.grid(row=3, column=0, sticky="nsew", pady=(0, 8))
        workspace.columnconfigure(0, weight=1, uniform="skyrim-columns")
        workspace.columnconfigure(1, weight=1, uniform="skyrim-columns")
        workspace.rowconfigure(0, weight=1)

        sources = ttk.LabelFrame(workspace, text="", padding=8)
        sources.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        sources.columnconfigure(1, weight=1)
        self.sources_frame = sources
        self.source_label = ttk.Label(sources, text="")
        self.source_label.grid(row=0, column=0, sticky="w", padx=(0, 6))
        # Retained internally for source routing, but the visible source now comes
        # from the selected version row rather than a separate source dropdown.
        self.source_combo = ttk.Combobox(sources, textvariable=self.source_var, state="readonly",
            values=[self._source_label(key) for key in PATCH_SOURCES])
        self.source_combo.grid(row=0, column=1, sticky="ew", padx=(0, 6))
        self.source_combo.bind("<<ComboboxSelected>>", lambda _event: self._source_changed())
        self.source_combo.grid_remove()
        self.source_description = ttk.Label(sources, text="", wraplength=510, justify="left")
        self.source_description.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 7))

        self.custom_url_label = ttk.Label(sources, text="")
        self.custom_url_entry = ttk.Entry(sources, textvariable=self.custom_url_var)
        self.download_folder_label = ttk.Label(sources, text="")
        self.download_folder_label.grid(row=2, column=0, sticky="w", pady=(7, 0), padx=(0, 6))
        self.download_folder_entry = ttk.Entry(sources, textvariable=self.download_folder_var, state="readonly")
        self.download_folder_entry.grid(row=2, column=1, sticky="ew", pady=(7, 0), padx=(0, 6))
        self.download_folder_button = ttk.Button(sources, text="", command=self._browse_download_folder)
        self.download_folder_button.grid(row=2, column=2, pady=(7, 0))
        self.download_folder_button.configure(state="disabled")
        self.patch_backup_check = ttk.Checkbutton(
            sources, text=self._t("skyrim_vm_patch_backup"), variable=self.patch_backup_enabled_var,
        )
        self.patch_backup_check.grid(row=3, column=0, columnspan=2, sticky="w", pady=(7, 0))

        safety = ttk.LabelFrame(sources, text="", padding=7)
        safety.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.safety_frame = safety
        self.safety_text = ttk.Label(safety, text="", wraplength=520, justify="left")
        self.safety_text.pack(fill="x")

        refs = ttk.LabelFrame(sources, text="", padding=7)
        refs.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(7, 0))
        self.refs_frame = refs
        self.ref_buttons: list[ttk.Button] = []
        for title_key, url in NEXUS_REFERENCES:
            button = ttk.Button(refs, text=self._t(title_key), command=lambda link=url: webbrowser.open(link))
            button.pack(anchor="w", pady=1)
            self.ref_buttons.append(button)

        selection = ttk.LabelFrame(workspace, text="", padding=8)
        selection.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        selection.columnconfigure(0, weight=1)
        selection.rowconfigure(1, weight=1)
        self.selection_frame = selection
        self.current_target_label = ttk.Label(selection, text="")
        self.current_target_label.grid(row=0, column=0, sticky="w", pady=(0, 5))
        columns = ("from_version", "to_version", "store", "size", "server", "kind")
        self.catalog_tree = ttk.Treeview(selection, columns=columns, show="headings", selectmode="browse", height=12)
        for column, key in (("from_version", "skyrim_vm_col_from_version"), ("to_version", "skyrim_vm_col_to_version"),
                            ("store", "skyrim_vm_col_store"), ("size", "skyrim_vm_col_size"),
                            ("server", "skyrim_vm_col_server"), ("kind", "skyrim_vm_col_type")):
            self.catalog_tree.heading(column, text=self._t(key))
        self.catalog_tree.column("from_version", width=94, minwidth=82, anchor="w")
        self.catalog_tree.column("to_version", width=94, minwidth=82, anchor="w")
        self.catalog_tree.column("store", width=66, minwidth=56, anchor="w")
        self.catalog_tree.column("size", width=104, minwidth=88, anchor="e")
        self.catalog_tree.column("server", width=132, minwidth=110, anchor="w")
        self.catalog_tree.column("kind", width=105, minwidth=90, anchor="w")
        self.catalog_tree.grid(row=1, column=0, sticky="nsew")
        catalog_scroll = ttk.Scrollbar(selection, orient="vertical", command=self.catalog_tree.yview)
        catalog_scroll.grid(row=1, column=1, sticky="ns")
        catalog_xscroll = ttk.Scrollbar(selection, orient="horizontal", command=self.catalog_tree.xview)
        catalog_xscroll.grid(row=2, column=0, sticky="ew")
        self.catalog_tree.configure(yscrollcommand=catalog_scroll.set, xscrollcommand=catalog_xscroll.set)
        self.catalog_tree.bind("<<TreeviewSelect>>", self._on_catalog_selection)
        # Single click opens actions for a compatible SSEVSS entry. A verified
        # local File-ID mapping opens its exact official browser Manual Download page.
        self.catalog_tree.bind("<ButtonRelease-1>", self._on_catalog_row_click)
        self._catalog_incompatible_font = tkfont.Font(self, family="Segoe UI", size=9, overstrike=True)
        self.catalog_tree.tag_configure("incompatible", foreground="#888888", font=self._catalog_incompatible_font)
        self.catalog_tree.tag_configure("local", foreground="#225588")
        self.catalog_tree.tag_configure("local_incompatible", foreground="#888888", font=self._catalog_incompatible_font)
        self.catalog_tree.tag_configure("group_0", background="#e8f2e8", foreground="#214d21", font=("Segoe UI", 9, "bold"))
        self.catalog_tree.tag_configure("group_1", background="#eaf1fb", foreground="#24466e", font=("Segoe UI", 9, "bold"))
        self.catalog_tree.tag_configure("group_2", background="#f2eee5", foreground="#72521e", font=("Segoe UI", 9, "bold"))
        self.catalog_tree.tag_configure("group_3", background="#eeeeee", foreground="#444444", font=("Segoe UI", 9, "bold"))

        self.manual_url_label = ttk.Label(selection, text="")
        self.manual_url_label.grid(row=3, column=0, sticky="w", pady=(8, 2))
        direct_row = ttk.Frame(selection)
        direct_row.grid(row=4, column=0, columnspan=2, sticky="ew")
        direct_row.columnconfigure(0, weight=1)
        self.manual_url_entry = ttk.Entry(direct_row, textvariable=self.direct_url_var)
        self.manual_url_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.manual_download_button = ttk.Button(direct_row, text="", command=self._download_direct_url)
        self.manual_download_button.grid(row=0, column=1)
        right_actions = ttk.Frame(selection)
        right_actions.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.selected_download_button = ttk.Button(right_actions, text="", command=self._download_selected_catalog_item)
        self.selected_download_button.pack(side="left", padx=(0, 5))
        self.selected_patch_button = ttk.Button(right_actions, text="", command=self._apply_selected_local_patch)
        self.selected_patch_button.pack(side="left", padx=(0, 5))
        self.refresh_catalog_button = ttk.Button(right_actions, text="", command=self._refresh_catalog_files)
        self.refresh_catalog_button.pack(side="left")
        self.target_label = ttk.Label(selection, text="")
        self.target_combo = ttk.Combobox(selection, textvariable=self.target_var, state="readonly")
        self.target_label.grid_remove()
        self.target_combo.grid_remove()
        self.action_var.set(self._t("skyrim_vm_choose_target"))
        self.action_label = ttk.Label(selection, textvariable=self.action_var, wraplength=520)
        self.action_label.grid(row=6, column=0, columnspan=2, sticky="w", pady=(7, 0))

        progress = ttk.Frame(root)
        progress.grid(row=4, column=0, sticky="ew", pady=(0, 4))
        progress.columnconfigure(0, weight=1)
        # Match Profile Transfer: one shared display with the phase/status on
        # the left, the current/total counter on the right, and the real
        # percentage rendered inside the progress bar.
        self.progress_display = ProgressDisplay(
            progress, textvariable=self.status_var, width=900,
        )
        self.progress_display.grid(row=0, column=0, sticky="ew")
        self.progress_display.set_indeterminate(self.status_var.get())

        logs = ttk.LabelFrame(root, text="", padding=6)
        logs.grid(row=5, column=0, sticky="nsew")
        logs.columnconfigure(0, weight=1)
        logs.rowconfigure(0, weight=1)
        self.logs_frame = logs
        self.log_text = tk.Text(logs, height=28, wrap="none", state="disabled", font=("Consolas", 9))
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_y = ttk.Scrollbar(logs, orient="vertical", command=self.log_text.yview)
        log_y.grid(row=0, column=1, sticky="ns")
        log_x = ttk.Scrollbar(logs, orient="horizontal", command=self.log_text.xview)
        log_x.grid(row=1, column=0, sticky="ew")
        self.log_text.configure(yscrollcommand=log_y.set, xscrollcommand=log_x.set)
        self._append_log(self._t("skyrim_vm_ready"))
        self.after_idle(lambda: self.page_canvas.configure(scrollregion=self.page_canvas.bbox("all")))

    def apply_language(self) -> None:
        selected_source = self._selected_source()
        self._refresh_source_labels()
        self.header.configure(text=self._t("skyrim_vm_title"))
        self.intro.configure(text=self._t("skyrim_vm_intro"))
        self.folder_frame.configure(text=self._t("skyrim_vm_folder_group"))
        self.folder_label.configure(text=self._t("skyrim_vm_folder_label"))
        self.browse_button.configure(text=self._t("browse"))
        self.current_label.configure(text=self._t("skyrim_vm_current"))
        self.detect_button.configure(text=self._t("skyrim_vm_detect"))
        self.sources_frame.configure(text=self._t("skyrim_vm_sources_group"))
        self.source_label.configure(text=self._t("skyrim_vm_source_label"))
        self.custom_url_label.configure(text=self._t("skyrim_vm_custom_url"))
        self.download_folder_label.configure(text=self._t("skyrim_vm_download_folder"))
        self.patch_backup_check.configure(text=self._t("skyrim_vm_patch_backup"))
        self.download_folder_button.configure(text=self._t("browse"))
        self.reference_folder_label.configure(text=self._t("skyrim_vm_reference_folder_label"))
        self.reference_folder_button.configure(text=self._t("browse"))
        self.selection_frame.configure(text=self._t("skyrim_vm_selection_group"))
        self.current_target_label.configure(text=self._t("skyrim_vm_catalog_hint"))
        self.manual_url_label.configure(text=self._t("skyrim_vm_manual_url"))
        self.manual_download_button.configure(text=self._t("skyrim_vm_manual_download"))
        self.selected_download_button.configure(text=self._t("skyrim_vm_download_selected"))
        self.selected_patch_button.configure(text=self._t("skyrim_vm_apply_selected_patch"))
        self.refresh_catalog_button.configure(text=self._t("skyrim_vm_refresh_list"))
        for column, key in (("from_version", "skyrim_vm_col_from_version"), ("to_version", "skyrim_vm_col_to_version"),
                            ("store", "skyrim_vm_col_store"), ("size", "skyrim_vm_col_size"),
                            ("server", "skyrim_vm_col_server"), ("kind", "skyrim_vm_col_type")):
            self.catalog_tree.heading(column, text=self._t(key))
        self.target_label.configure(text=self._t("skyrim_vm_target"))
        self.safety_frame.configure(text=self._t("skyrim_vm_safety_group"))
        self.safety_text.configure(text=self._t("skyrim_vm_safety"))
        self.refs_frame.configure(text=self._t("skyrim_vm_reference_tools"))
        self.logs_frame.configure(text=self._t("skyrim_vm_logs"))
        ref_labels = [
            self._t("skyrim_vm_ref_sdt"), self._t("skyrim_vm_ref_legacy"), self._t("skyrim_vm_ref_bow"),
            self._t("skyrim_vm_ref_ssevss"), self._t("skyrim_vm_ref_sdm"),
        ]
        for button, label in zip(self.ref_buttons, ref_labels):
            button.configure(text=label)
        self.source_combo.configure(values=[self._source_label(key) for key in PATCH_SOURCES])
        self.source_var.set(self._source_label(selected_source))
        self._source_changed(update_status=False)
        if self.current.get("label"):
            self._show_current()
        elif not self.worker_running:
            self.current_var.set(self._t("skyrim_vm_not_detected"))
            self.status_var.set(self._t("skyrim_vm_ready"))
        self._update_action_hint()
        if hasattr(self, "catalog_tree"):
            self._rebuild_catalog()

    def _source_changed(self, *, update_status: bool = True) -> None:
        source_id = self._selected_source()
        meta = PATCH_SOURCES[source_id]
        self.source_description.configure(text=self._t(f"skyrim_vm_source_desc_{source_id}") or meta["description"])
        self.source_label.configure(text=f"{self._t('skyrim_vm_source_label')} {self._source_label(source_id)}")
        self.source_combo.grid_remove()
        self.custom_url_label.grid_remove()
        self.custom_url_entry.grid_remove()
        if update_status and not self.worker_running:
            self.status_var.set(self._t("skyrim_vm_source_selected"))

    def _reference_folder_path(self) -> str:
        variable = getattr(self, "reference_folder_var", None)
        return str(variable.get() if variable is not None else "").strip()

    def _browse_reference_folder(self) -> None:
        """Select an optional clean source install used only for hash-verified repairs."""
        current = self._reference_folder_path()
        selected = filedialog.askdirectory(
            title=self._t("skyrim_vm_reference_folder_dialog"),
            initialdir=current if current and Path(current).is_dir() else None,
            mustexist=True,
        )
        if selected:
            self.reference_folder_var.set(selected)

    def _browse_folder(self) -> None:
        selected = filedialog.askdirectory(title=self._t("skyrim_vm_folder_dialog"), mustexist=True)
        if selected:
            self.folder_var.set(selected)
            self.versions.clear()
            self.version_by_display.clear()
            self.target_combo.configure(values=())
            self.target_var.set("")
            self.current = {}
            self.current_var.set(self._t("skyrim_vm_not_detected"))
            self.action_var.set(self._t("skyrim_vm_choose_target"))
            self.download_folder_var.set(str(Path(__file__).resolve().parents[2] / "patches"))
            self.completed_download_dir = None
            self.completed_download_target = ""
            self.selected_catalog_item = None
            self._clear_catalog()
            self._source_changed()
            self._refresh_catalog_files()

    def _validate_folder(self) -> Path | None:
        raw = self.folder_var.get().strip().strip('"')
        folder = Path(raw).expanduser() if raw else None
        if folder is None or not folder.is_dir():
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_invalid_folder"))
            return None
        if not (folder / "SkyrimSE.exe").is_file():
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_missing_exe"))
            return None
        return folder

    def _download_base(self) -> Path:
        # All downloaded game builds and patch archives are kept in the portable MVTB folder.
        folder = Path(__file__).resolve().parents[2] / "patches"
        folder.mkdir(parents=True, exist_ok=True)
        self.download_folder_var.set(str(folder))
        return folder

    def _browse_download_folder(self) -> None:
        selected = filedialog.askdirectory(title=self._t("skyrim_vm_download_folder"), mustexist=False)
        if selected:
            self.download_folder_var.set(selected)

    def _source_url(self) -> str:
        return str(PATCH_SOURCES[self._selected_source()].get("url") or "")

    def _open_source_page(self) -> None:
        source_id = self._selected_source()
        url = str(PATCH_SOURCES[source_id].get("url") or "")
        if source_id == "custom_https":
            url = self.custom_url_var.get().strip()
        if not url:
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_invalid_custom_url"))
            return
        webbrowser.open(url)
        self.status_var.set(self._t("skyrim_vm_source_opened"))

    def _set_busy(self, busy: bool, *, switching: bool = False) -> None:
        self.worker_running = busy
        self.switch_running = busy and switching
        state = "disabled" if busy else "normal"
        for widget in (self.detect_button, self.selected_download_button,
                       self.selected_patch_button, self.refresh_catalog_button,
                       self.manual_download_button):
            widget.configure(state=state)
        self.browse_button.configure(state="disabled" if busy else "normal")
        self.folder_entry.configure(state="disabled" if busy else "normal")
        self.target_combo.configure(state="disabled" if busy else "readonly")
        self.source_combo.configure(state="disabled" if busy else "readonly")
        if not busy:
            self._source_changed(update_status=False)
            item = self.selected_catalog_item or {}
            selected = bool(item)
            current_version = _version_triplet(self.current.get("label") or self.current.get("id") or "")
            same_as_installed = bool(
                selected and item.get("entry_type") in {"version", "full_build", "local_build"}
                and str(item.get("store") or "steam").casefold() == str(self.current.get("store") or "").casefold()
                and _version_triplet(item.get("target_version") or item.get("label") or "") == current_version
            )
            self.selected_download_button.configure(
                state="normal" if selected and (
                    (item.get("entry_type") in {"version", "full_build"}
                     and item.get("download_available") and not same_as_installed)
                    or (item.get("entry_type") == "local_build"
                        and Path(str(item.get("path") or "")).is_dir()
                        and not same_as_installed)
                ) else "disabled"
            )
            patch_info = _parse_ssevss_archive_name(Path(str(item.get("path") or "")).name) if item.get("entry_type") == "local_patch" else None
            current_version = _version_triplet(self.current.get("label") or self.current.get("id") or "")
            can_apply = bool(patch_info and _is_supported_patch_archive(item.get("path") or "")
                              and patch_info.get("store") == str(self.current.get("store") or "").casefold()
                              and patch_info.get("source_version") == current_version)
            self.selected_patch_button.configure(state="normal" if can_apply else "disabled")

    def _start_worker(self, operation: str, folder: Path | None = None,
                      target_id: str | None = None, payload: dict[str, Any] | None = None) -> None:
        if self.worker_running:
            return
        worker_payload = dict(payload or {})
        worker_payload.setdefault("source", self._selected_source())
        self._active_worker_operation = operation
        self._progress_phase_position = None
        self._progress_phase_last_percent = None
        self._progress_steps = SeenSteps()
        self._set_busy(True, switching=operation in {"switch", "download_auto", "apply_patch", "promote_download"})
        self._set_progress_indeterminate(self._t("skyrim_vm_working"))
        self._last_logged_phase = None
        self._last_logged_progress = {}
        operation_key = {
            "detect": "skyrim_vm_log_op_detect",
            "download": "skyrim_vm_log_op_download",
            "download_auto": "skyrim_vm_log_op_download_auto",
            "switch": "skyrim_vm_log_op_switch",
            "promote_download": "skyrim_vm_log_op_promote",
            "apply_patch": "skyrim_vm_log_op_apply_patch",
            "custom_download": "skyrim_vm_log_op_custom_download",
        }.get(operation, "skyrim_vm_log_op_generic")
        self._append_log(self._t("skyrim_vm_log_operation_start", operation=self._t(operation_key)))
        if folder is not None:
            self._append_log(self._t("skyrim_vm_log_game_folder", path=str(folder)))
        target_label = (worker_payload.get("target_version") or worker_payload.get("target_label")
                        or ((self.selected_catalog_item or {}).get("target_version"))
                        or ((self._selected_target() or {}).get("label")))
        if target_label:
            self._append_log(self._t("skyrim_vm_log_target_version", version=str(target_label)))
        if worker_payload.get("download_dir"):
            self._append_log(self._t("skyrim_vm_log_source_folder", path=str(worker_payload["download_dir"])))
        self.worker_thread = threading.Thread(
            target=self._worker_main,
            args=(operation, folder, target_id, worker_payload),
            name=f"mvtb-skyrim-{operation}",
            daemon=True,
        )
        self.worker_thread.start()

    def _detect(self) -> None:
        folder = self._validate_folder()
        if folder:
            self._start_worker("detect", folder, payload={"source": self._selected_source()})

    def _selected_target(self) -> dict[str, str] | None:
        return self.version_by_display.get(self.target_var.get())

    def _steam_download_destination(self, target: dict[str, str]) -> Path:
        base = self._download_base()
        version = _version_triplet(target.get("label") or target.get("id")) or "build"
        destination = base / f"SkyrimSE_{version}_{time.strftime('%Y%m%d_%H%M%S')}"
        if destination.exists():
            raise FileExistsError(_tr_source('Der Download-Zielordner existiert bereits: {__mvtb_0}', __mvtb_0=destination))
        return destination

    def _download_only(self) -> None:
        source_id = self._selected_source()
        folder = self._validate_folder()
        if source_id == "steam_reliquary":
            target = self._selected_target()
            if not folder or not target:
                messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_choose_target"))
                return
            try:
                destination = self._steam_download_destination(target)
            except Exception as exc:
                messagebox.showerror(self._t("skyrim_vm_title"), str(exc))
                return
            if destination == folder or destination in folder.parents or folder in destination.parents:
                messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_download_inside_game"))
                return
            self._start_worker("download", folder, target.get("id"), {
                "destination": str(destination), "target_label": target.get("label", ""),
                "backup_enabled": bool(self.patch_backup_enabled_var.get()),
            })
            return
        if source_id == "nexus_ssevss":
            if not self._selected_target():
                messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_detect_before_nexus"))
                return
            self._open_manual_nexus_download(self.selected_catalog_item)
            return
        if source_id in EXTERNAL_NEXUS_IDS:
            self._open_manual_nexus_download(self.selected_catalog_item)
            return
        if source_id == "custom_https":
            url = self.custom_url_var.get().strip()
            if not url:
                messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_invalid_custom_url"))
                return
            self._start_worker("custom_download", payload={
                "url": url, "download_dir": str(self._download_base()),
            })

    def _download_and_auto_install(self) -> None:
        source_id = self._selected_source()
        if source_id == "steam_reliquary":
            folder = self._validate_folder()
            target = self._selected_target()
            if not folder or not target:
                messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_choose_target"))
                return
            if target.get("id") == self.current.get("id"):
                messagebox.showinfo(self._t("skyrim_vm_title"), self._t("skyrim_vm_already_target"))
                return
            try:
                destination = self._steam_download_destination(target)
            except Exception as exc:
                messagebox.showerror(self._t("skyrim_vm_title"), str(exc))
                return
            confirm = messagebox.askyesno(
                self._t("skyrim_vm_title"), self._t("skyrim_vm_confirm_steam_auto"), icon="warning",
            )
            if confirm:
                self._start_worker("download_auto", folder, target.get("id"), {
                    "destination": str(destination), "target_label": target.get("label", ""),
                    "backup_enabled": bool(self.patch_backup_enabled_var.get()),
                })
            return
        if source_id == "nexus_ssevss":
            self._open_manual_nexus_download(self.selected_catalog_item)
            self._append_log(self._t("skyrim_vm_nexus_manual_then_install"))
            return
        self._open_manual_nexus_download(self.selected_catalog_item)

    def _open_nexus_manual_file(self, mod_id: int, file_row: dict[str, Any], *, source_id: str | None = None) -> None:
        """Open the exact Nexus file page in browser Manual Download mode."""
        file_id = str(file_row.get("file_id") or "").strip()
        if not file_id.isdigit() or int(file_id) <= 0:
            raise ValueError(_tr_source('Die ausgewählte Nexus-Datei besitzt keine gültige File-ID.'))
        filename = str(file_row.get("file_name") or file_row.get("name") or f"Nexus file {file_id}")
        url = build_nexus_manual_file_url(mod_id, file_id, use_nxm_link=False)
        webbrowser.open(url)
        detail = self._t("skyrim_vm_nexus_manual_file_opened").format(filename=filename)
        self.status_var.set(detail)
        self._append_log(_tr_source('Nexus Manual Download geöffnet: {__mvtb_0} (Mod-ID {__mvtb_1}, File-ID {__mvtb_2}).', __mvtb_0=filename, __mvtb_1=mod_id, __mvtb_2=file_id))
        self._append_log(url)
        messagebox.showinfo(self._t("skyrim_vm_title"), detail)

    def _open_manual_nexus_download(self, item: dict[str, Any] | None = None) -> None:
        """Open the selected Nexus file, not just the general mod Files tab."""
        selected = item or self.selected_catalog_item or {}
        source_id = str(selected.get("source_id") or self._selected_source())
        if source_id == "nexus_ssevss":
            self._open_ssevss_files_page(dict(selected))
            return
        source = PATCH_SOURCES.get(source_id, {})
        mod_id = int(source.get("mod_id") or 0)
        file_id = str(selected.get("file_id") or "").strip()
        filename = str(selected.get("file_name") or "")

        if mod_id and file_id.isdigit() and int(file_id) > 0:
            self._open_nexus_manual_file(mod_id, {"file_id": file_id, "file_name": filename}, source_id=source_id)
            return

        self._open_source_page()
        messagebox.showinfo(self._t("skyrim_vm_title"), self._t("skyrim_vm_nexus_manual_download"))

    def _install_downloaded(self) -> None:
        folder = self._validate_folder()
        selected_target = self._selected_target()
        target = self.completed_download_target or ((selected_target or {}).get("label") or "")
        if not folder:
            return
        if not target or not selected_target:
            messagebox.showwarning(self._t("skyrim_vm_title"), self._t("skyrim_vm_choose_target"))
            return
        if self.completed_download_dir and self.completed_download_dir.is_dir():
            selected = str(self.completed_download_dir)
        else:
            initial = self.download_folder_var.get()
            selected = filedialog.askdirectory(title=self._t("skyrim_vm_pick_downloaded_build"), initialdir=initial or None, mustexist=True)
        if not selected:
            return
        if not messagebox.askyesno(self._t("skyrim_vm_title"), self._t("skyrim_vm_confirm_promote"), icon="warning"):
            return
        selected_item = self.selected_catalog_item or {}
        local_catalog_build = (
            str(selected_item.get("entry_type") or "") == "local_build"
            and str(Path(str(selected_item.get("path") or "")).resolve()) == str(Path(selected).resolve())
        )
        self._start_worker("promote_download", folder, selected_target.get("id"), {
            "download_dir": selected,
            "target_version": target,
            # Local rows have only an EXE version until Reliquary identifies
            # their actual hash-based catalog identity. Verify these by the
            # Reliquary-identified semantic label, not a synthetic local ID.
            "verification_mode": "label" if local_catalog_build else "catalog_id",
        })

    def _choose_nexus_file(self, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
        dialog = tk.Toplevel(self)
        dialog.title(self._t("skyrim_vm_choose_nexus_file"))
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        dialog.geometry("820x420")
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        tree = ttk.Treeview(dialog, columns=("version", "category", "size", "file_id"), show="headings", selectmode="browse")
        tree.heading("version", text=self._t("skyrim_vm_file_version"))
        tree.heading("category", text=self._t("skyrim_vm_file_category"))
        tree.heading("size", text=self._t("skyrim_vm_file_size"))
        tree.heading("file_id", text=self._t("skyrim_vm_file_id"))
        tree.column("version", width=260, anchor="w")
        tree.column("category", width=150, anchor="w")
        tree.column("size", width=100, anchor="e")
        tree.column("file_id", width=90, anchor="e")
        tree.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        scrollbar = ttk.Scrollbar(dialog, orient="vertical", command=tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns", pady=8)
        tree.configure(yscrollcommand=scrollbar.set)
        indexed: dict[str, dict[str, Any]] = {}
        for index, row in enumerate(rows):
            iid = str(index)
            filename = str(row.get("file_name") or row.get("name") or f"Nexus file {row.get('file_id')}")
            version = str(row.get("version") or row.get("version_string") or "")
            category = str(row.get("category_name") or row.get("category_id") or "")
            size = int(float(row.get("size_kb") or 0) * 1024)
            size_label = _format_file_size(size) if size else "?"
            tree.insert("", "end", iid=iid, values=(f"{filename} · {version}".strip(" ·"), category, size_label, str(row.get("file_id", ""))))
            indexed[iid] = row
        result: dict[str, Any] | None = None
        buttons = ttk.Frame(dialog)
        buttons.grid(row=1, column=0, columnspan=2, sticky="e", padx=8, pady=(0, 8))
        def accept() -> None:
            nonlocal result
            selected = tree.selection()
            if selected:
                result = indexed.get(selected[0])
                dialog.destroy()
            else:
                messagebox.showinfo(self._t("skyrim_vm_title"), self._t("skyrim_vm_select_nexus_file"), parent=dialog)
        ttk.Button(buttons, text=self._t("skyrim_vm_download_selected"), command=accept).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text=self._t("skyrim_vm_cancel"), command=dialog.destroy).pack(side="right")
        tree.bind("<Double-1>", lambda _event: accept())
        if rows:
            tree.selection_set("0")
        self.wait_window(dialog)
        return result

    def _show_current(self) -> None:
        store = str(self.current.get("store") or "unknown").upper()
        version = str(self.current.get("label") or "?")
        detail = self._t("skyrim_vm_detected").format(
            version=version, confidence=self.current.get("confidence", "unknown"),
            matched=self.current.get("matched", "?"), mismatched=self.current.get("mismatched", "?"),
        )
        self.current_var.set(f"{store} · {detail}" if store != "UNKNOWN" else detail)

    def _apply_detection(self, versions: list[dict[str, str]], current: dict[str, str] | None) -> None:
        self.versions = sorted(
            versions,
            key=lambda row: _version_sort_key(row.get("label") or row.get("build") or row.get("id", "")),
            reverse=True,
        )
        self.current = current or {}
        detected_store = str(self.current.get("store") or "unknown").casefold()
        if detected_store == "gog":
            self.source_var.set(self._source_label("nexus_ssevss"))
        elif detected_store == "steam":
            self.source_var.set(self._source_label("steam_reliquary"))
        self._source_changed(update_status=False)
        if self.current.get("label"):
            self._show_current()
        else:
            self.current_var.set(self._t("skyrim_vm_unknown"))
        self.version_by_display.clear()
        values: list[str] = []
        for version in self.versions:
            display = f"{version.get('label') or version.get('id')}  [{version.get('id')}]"
            self.version_by_display[display] = version
            values.append(display)
        self.target_combo.configure(values=values)
        self.target_var.set("")
        self.selected_catalog_item = None
        self._rebuild_catalog()
        self._update_action_hint()

    def _update_action_hint(self) -> None:
        target = self._selected_target()
        if not target:
            self.action_var.set(self._t("skyrim_vm_choose_target"))
            return
        current_label = self.current.get("label") or self.current.get("id")
        target_label = target.get("label") or target.get("id")
        comparison = compare_build_versions(current_label, target_label)
        if comparison is None or not current_label:
            action = self._t("skyrim_vm_action_switch")
        elif comparison < 0:
            action = self._t("skyrim_vm_action_upgrade")
        elif comparison > 0:
            action = self._t("skyrim_vm_action_downgrade")
        else:
            action = self._t("skyrim_vm_action_other")
        self.action_var.set(self._t("skyrim_vm_action_hint").format(action=action, version=target_label))

    def _reliquary_identification_log(self, current: dict[str, Any]) -> str:
        """Format the useful identity evidence Reliquary returned for the log."""
        return self._t(
            "skyrim_vm_log_reliquary_identified",
            label=str(current.get("label") or self._t("skyrim_vm_unknown")),
            confidence=str(current.get("confidence") or "unknown"),
            catalog_id=str(current.get("id") or "—"),
            matched=str(current.get("matched") or "—"),
            mismatched=str(current.get("mismatched") or "—"),
        )

    def _progress_phase_label(self, phase: str) -> str:
        """Translate Reliquary's raw internal phase names for status and logs."""
        normalized = str(phase or "").strip().casefold().replace("_", "-")
        keys = {
            "hashing": "skyrim_vm_phase_hashing",
            "applying": "skyrim_vm_phase_applying",
            "fetching": "skyrim_vm_phase_fetching",
            "downloading": "skyrim_vm_phase_fetching",
            "copying": "skyrim_vm_phase_copying",
            "verifying": "skyrim_vm_phase_verifying",
            "planning": "skyrim_vm_phase_planning",
            "installing": "skyrim_vm_phase_applying",
            "verify-download": "skyrim_vm_phase_verify_download",
            "compare-files": "skyrim_vm_phase_compare_files",
            "backup-files": "skyrim_vm_phase_backup_files",
            "copy-files": "skyrim_vm_phase_copy_files",
            "verify-install": "skyrim_vm_phase_verify_install",
        }
        # File-copy helpers currently emit a human-readable phase string.
        # Normalize those labels back to the same localized labels used by the
        # explicit five-step promotion plan.
        if any(token in normalized for token in ("compare", "vergleich")):
            key = "skyrim_vm_phase_compare_files"
        elif "back up original files" in normalized or ("originaldateien" in normalized and any(
            token in normalized for token in ("sicher", "backup", "sichern")
        )):
            key = "skyrim_vm_phase_backup_files"
        elif any(token in normalized for token in (
            "copy changed files", "transfer changed files", "übertrage geänderte dateien",
            "geaenderte dateien",
        )):
            key = "skyrim_vm_phase_copy_files"
        else:
            key = keys.get(normalized)
        return self._t(key) if key else str(phase or self._t("skyrim_vm_working"))

    def _format_progress_amount(self, amount: float) -> str:
        value = max(0.0, float(amount or 0))
        if value >= 1024 ** 3:
            return f"{value / (1024 ** 3):.2f} GiB"
        if value >= 1024 ** 2:
            return f"{value / (1024 ** 2):.1f} MiB"
        return f"{value / 1024:.1f} KiB"

    def _step_counter(self, phase: str, amount: str) -> str:
        """Put the number of the running operation in front of the amount."""
        steps = getattr(self, "_progress_steps", None)
        if steps is None or isinstance(getattr(self, "_progress_phase_position", None), tuple):
            return amount  # a known plan already shows "2/5"
        text = self._t("skyrim_vm_progress_step", step=steps.number(phase))
        return f"{text} · {amount}" if amount else text

    def _progress_counter_text(self, done: float, total: float, phase: str = "") -> str:
        """Format the independent right-side counter shown above the bar."""
        if total <= 0 or "hpatchz" in str(phase).casefold():
            # hpatchz progress is already rendered as a percentage in the bar;
            # repeating it in the counter would show the same value twice.
            return ""
        return f"{self._format_progress_amount(done)} / {self._format_progress_amount(total)}"

    def _set_progress_display(
        self, done: float, total: float, status: str, *, counter_text: str | None = None,
    ) -> None:
        """Update phase, right-side phase counter, byte count and overall percentage.

        For full-build promotion the local progress value is mapped into one of
        five equal-width segments, matching Profile Transfer. The right caption
        always shows e.g. 2/5, with a byte counter appended when available.
        Other Skyrim operations keep their original local progress behavior.
        """
        label = str(status or self._t("skyrim_vm_working"))
        try:
            current_value = max(0, int(round(float(done or 0))))
            total_value = max(0, int(round(float(total or 0))))
        except (TypeError, ValueError, OverflowError):
            current_value = total_value = 0

        phase_position = getattr(self, "_progress_phase_position", None)
        if isinstance(phase_position, tuple) and len(phase_position) == 2:
            phase_index, phase_total = phase_position
            overall_percent = _skyrim_phase_progress_percent(
                current_value, total_value, phase_index, phase_total,
            )
            self._progress_phase_last_percent = overall_percent
            phase_counter = f"{phase_index}/{phase_total}"
            combined_counter = (
                f"{phase_counter} · {counter_text}" if counter_text else phase_counter
            )
            self.status_var.set(label)
            self.progress_display.set_progress(
                overall_percent, 100, label, counter_text=combined_counter,
            )
            return

        self.status_var.set(label)
        if total_value <= 0:
            self.progress_display.set_indeterminate(label)
            return
        self.progress_display.set_progress(
            min(current_value, total_value), total_value, label,
            counter_text=counter_text,
        )

    def _set_progress_indeterminate(self, status: str) -> None:
        """Show a status; retain the active phase marker when a plan is known."""
        label = str(status or self._t("skyrim_vm_working"))
        phase_position = getattr(self, "_progress_phase_position", None)
        if isinstance(phase_position, tuple) and len(phase_position) == 2:
            phase_index, phase_total = phase_position
            current_percent = getattr(self, "_progress_phase_last_percent", None)
            if current_percent is None:
                current_percent = _skyrim_phase_progress_percent(0, 0, phase_index, phase_total)
            self.status_var.set(label)
            self.progress_display.set_progress(
                current_percent, 100, label,
                counter_text=f"{phase_index}/{phase_total}",
            )
            return
        self.status_var.set(label)
        self.progress_display.set_indeterminate(label)

    def _log_progress_milestone(self, key: str, phase: str, done: float, total: float) -> None:
        """Log phase starts and 10% milestones without flooding the operation log."""
        label = self._progress_phase_label(phase)
        percent = min(100.0, max(0.0, done * 100.0 / total)) if total > 0 else None
        bucket = -1 if percent is None else min(10, int(percent // 10))
        previous = self._last_logged_progress.get(key)
        if previous == bucket:
            return
        self._last_logged_progress[key] = bucket
        if percent is None:
            message = self._t("skyrim_vm_log_phase_started", phase=label)
        elif "hpatchz" in str(phase).casefold():
            # hpatchz reports genuine percentage for the current directory-diff
            # file/data item. Do not format its 0..1000 scale as a byte quantity.
            message = f"{label}: {percent:.0f}%"
        else:
            message = self._t(
                "skyrim_vm_log_progress_milestone", phase=label, percent=percent,
                done=self._format_progress_amount(done), total=self._format_progress_amount(total),
            )
        self._append_log(message)

    def _run_reliquary_process(self, runtime: ReliquaryRuntime, operation: str,
                               path: str | None = None, target_id: str | None = None) -> dict[str, Any]:
        args = runtime.command(operation, *([path] if path else []), *([target_id] if target_id else []))
        operation_key = {
            "identify": "skyrim_vm_log_reliquary_identify",
            "download": "skyrim_vm_log_reliquary_download",
            "switch": "skyrim_vm_log_reliquary_switch",
            "status": "skyrim_vm_log_reliquary_status",
        }.get(operation, "skyrim_vm_log_reliquary_generic")
        self.events.put(("log", self._t("skyrim_vm_log_reliquary_action", action=self._t(operation_key))))
        if path:
            self.events.put(("log", self._t("skyrim_vm_log_reliquary_path", path=str(path))))
        if target_id:
            self.events.put(("log", self._t("skyrim_vm_log_reliquary_target_id", catalog_id=str(target_id))))
        kwargs: dict[str, Any] = {
            "cwd": str(runtime.root), "env": runtime.environment(),
            "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT,
            "stdin": subprocess.PIPE if operation in {"switch", "download"} else subprocess.DEVNULL,
            "text": True, "encoding": "utf-8", "errors": "replace", "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        process = subprocess.Popen(args, **kwargs)
        self.events.put(("progress_run",))
        parsed: dict[str, Any] = {"versions": [], "current": None, "done": None, "error": None, "steam": None}
        assert process.stdout is not None
        for raw_line in process.stdout:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            chunks = line.split("\t")
            kind = chunks[0]
            values = _decode_fields(chunks[1:])
            if kind == "VERSION" and len(values) >= 5:
                parsed["versions"].append({"id": values[0], "label": values[1], "build": values[2], "date": values[3], "bytes": values[4]})
            elif kind == "CURRENT" and len(values) >= 3:
                parsed["current"] = {"id": values[0], "label": values[1], "confidence": values[2], "matched": values[3] if len(values) > 3 else "", "mismatched": values[4] if len(values) > 4 else ""}
            elif kind == "PLAN" and len(values) >= 5 and operation in {"switch", "download"}:
                answer_event = threading.Event()
                answer: dict[str, bool] = {}
                self.events.put(("confirm_plan", operation, values, answer_event, answer))
                answer_event.wait()
                assert process.stdin is not None
                process.stdin.write("yes\n" if answer.get("confirmed") else "no\n")
                process.stdin.flush()
            elif kind == "PROGRESS" and len(values) >= 3:
                self.events.put(("progress", values))
            elif kind == "DONE":
                parsed["done"] = values
            elif kind == "ERROR":
                raw_error = values[0] if values else "reliquary-generic-error"
                reliquary_messages = {
                    "reliquary-game-not-in-catalog": _tr_source('Skyrim Special Edition ist im Reliquary-Katalog nicht vorhanden.'),
                    "reliquary-target-version-missing": _tr_source('Die ausgewählte Zielversion ist nicht mehr im aktuellen Katalog vorhanden.'),
                    "reliquary-unknown-command": "Unbekannter MVTB-Reliquary-Befehl.",
                    "reliquary-generic-error": _tr_source('Reliquary-Fehler'),
                    "reliquary-unknown-error": _tr_source('Unbekannter Fehler'),
                }
                parsed["error"] = reliquary_messages.get(raw_error, raw_error)
            elif kind == "CANCELLED":
                parsed["cancelled"] = True
            elif kind == "STEAM":
                parsed["steam"] = values
            else:
                if _is_known_nonfatal_reliquary_warning(line):
                    continue
                raw_phase = line.strip().casefold()
                phase_names = {"hashing", "applying", "fetching", "downloading", "copying", "verifying", "planning", "installing"}
                friendly_line = self._progress_phase_label(raw_phase) if raw_phase in phase_names else line[:500]
                self.events.put(("status", friendly_line))
        return_code = process.wait()
        if return_code != 0 or parsed["error"]:
            raise RuntimeError(parsed["error"] or _tr_source('Reliquary wurde mit Exit-Code {__mvtb_0} beendet.', __mvtb_0=return_code))
        return parsed

    def _worker_main(self, operation: str, folder: Path | None, target_id: str | None,
                     payload: dict[str, Any]) -> None:
        try:
            source_id = str(payload.get("source") or "steam_reliquary")
            if operation == "detect":
                if folder is None:
                    raise RuntimeError(_tr_source('Kein Skyrim-Installationsordner ausgewählt.'))
                file_version = read_windows_file_version(folder / "SkyrimSE.exe")
                store = detect_storefront(folder)
                versions: list[dict[str, str]] = []
                current: dict[str, str] = {
                    "id": _version_triplet(file_version or ""),
                    "label": _version_triplet(file_version or ""),
                    "confidence": _tr_source("Windows file version") if file_version else _tr_source("Store detection"),
                    "matched": _tr_source("PE version") if file_version else "-", "mismatched": "-", "store": store,
                }
                if store in {"steam", "unknown"}:
                    try:
                        runtime = ensure_reliquary_runtime(progress=lambda message: self.events.put(("status", message)))
                        self.runtime = runtime
                        parsed = self._run_reliquary_process(runtime, "identify", str(folder))
                        if parsed.get("current"):
                            current = dict(parsed["current"])
                            current["store"] = "steam"
                            self.events.put(("log", self._reliquary_identification_log(current)))
                        if store == "steam" or current.get("store") == "steam":
                            store = "steam"
                            current["store"] = "steam"
                            versions = list(parsed.get("versions") or [])
                    except Exception as exc:
                        if store == "unknown":
                            self.events.put(("status", _tr_source('Reliquary konnte den Store nicht bestätigen: {__mvtb_0}', __mvtb_0=exc)))
                        else:
                            self.events.put(("status", _tr_source('Reliquary-Katalog nicht verfügbar; EXE-Version wird direkt angezeigt: {__mvtb_0}', __mvtb_0=exc)))
                current["store"] = store if store != "unknown" else str(current.get("store") or "unknown")
                if not current.get("label") and not current.get("id"):
                    raise RuntimeError(_tr_source('Die installierte Skyrim-Version konnte nicht aus SkyrimSE.exe oder Reliquary gelesen werden.'))
                self.events.put(("status", self._t(
                    "skyrim_vm_log_detected_store",
                    store=str(current.get("store") or store).upper(),
                    version=str(current.get("label") or current.get("id") or "?"),
                )))
                self.events.put(("detected", versions, current))
                self.events.put(("done", True, self._t("skyrim_vm_detection_done")))
                return

            if operation in {"download", "download_auto", "switch"}:
                runtime = ensure_reliquary_runtime(progress=lambda message: self.events.put(("status", message)))
                self.runtime = runtime
                if operation in {"download", "download_auto"}:
                    destination = str(payload["destination"])
                    parsed = self._run_reliquary_process(runtime, "download", destination, target_id)
                    if parsed.get("cancelled"):
                        self.events.put(("done", True, self._t("skyrim_vm_cancelled")))
                        return
                    downloaded = Path(destination)
                    # Confirm the complete staged build against Reliquary's catalog before offering installation.
                    self.events.put(("log", self._t("skyrim_vm_log_verify_download", path=str(downloaded))))
                    verify = self._run_reliquary_process(runtime, "identify", str(downloaded))
                    current = _verify_reliquary_build_identity(
                        verify.get("current"), target_id,
                        str(payload.get("target_label") or ""),
                        verification_mode="catalog_id",
                    )
                    self.events.put(("log", self._reliquary_identification_log(current)))
                    completed_target = str(payload.get("target_label") or current.get("label") or "")
                    if operation == "download":
                        self.events.put(("download_ready", str(downloaded), completed_target))
                        self.events.put(("done", True, self._t("skyrim_vm_download_done")))
                        return
                    backup = promote_downloaded_build(
                        downloaded, folder, completed_target,
                        backup_enabled=bool(payload.get("backup_enabled", True)),
                        progress=lambda message: self.events.put(("status", message)),
                        progress_detail=lambda phase, done, total: self.events.put(("file_progress", phase, done, total)),
                    )
                    verify_installed = self._run_reliquary_process(runtime, "identify", str(folder))
                    installed_current = _verify_reliquary_build_identity(
                        verify_installed.get("current"), target_id, completed_target,
                        verification_mode="catalog_id",
                    )
                    self.events.put(("detected", verify_installed.get("versions", []), installed_current))
                    self.events.put(("done", True, f"{self._t('skyrim_vm_promote_done')} Backup: {backup}"))
                    return
                parsed = self._run_reliquary_process(runtime, "switch", str(folder), target_id)
                if parsed.get("cancelled"):
                    self.events.put(("done", True, self._t("skyrim_vm_cancelled")))
                    return
                label = str(payload.get("target_label") or (parsed.get("done") or [""])[0] or "")
                verify = self._run_reliquary_process(runtime, "identify", str(folder))
                installed_current = _verify_reliquary_build_identity(
                    verify.get("current"), target_id, label,
                    verification_mode="catalog_id",
                )
                self.events.put(("status", self._t("skyrim_vm_switch_done", version=label)))
                self.events.put(("detected", verify.get("versions", []), installed_current))
                self.events.put(("done", True, self._t("skyrim_vm_switch_done", version=label)))
                return

            if operation == "custom_download":
                target = download_custom_https(
                    str(payload.get("url") or ""), Path(str(payload["download_dir"])),
                    progress=lambda done, total: self.events.put(("download_progress", done, total)),
                )
                self.events.put(("patch_ready", str(target)))
                self.events.put(("done", True, self._t("skyrim_vm_download_done")))
                return

            if operation == "apply_patch":
                if folder is None:
                    raise RuntimeError(_tr_source('Kein Skyrim-Installationsordner ausgewählt.'))
                backup = apply_ssevss_patch(
                    folder, Path(str(payload["patch_zip"])), str(payload["source_version"]),
                    str(payload["target_version"]), store=str(payload.get("store") or "unknown"),
                    backup_enabled=bool(payload.get("backup_enabled", True)),
                    reference_roots=[Path(str(payload["reference_folder"]))] if str(payload.get("reference_folder") or "").strip() else None,
                    progress=lambda message: self.events.put(("status", message)),
                    progress_detail=lambda phase, done, total: self.events.put(("file_progress", phase, done, total)),
                )
                new_version = read_windows_file_version(folder / "SkyrimSE.exe")
                self.events.put(("detected", self.versions, {
                    "id": _version_triplet(new_version or payload["target_version"]),
                    "label": _version_triplet(new_version or payload["target_version"]),
                    "confidence": "Nach Patch verifiziert", "matched": "EXE-Version", "mismatched": "-",
                    "store": str(payload.get("store") or "unknown"),
                }))
                self.events.put(("done", True, self._t("skyrim_vm_patch_done") + f" Backup: {backup}"))
                return

            if operation == "promote_download":
                if folder is None:
                    raise RuntimeError(_tr_source('Kein Skyrim-Installationsordner ausgewählt.'))
                if not target_id:
                    raise RuntimeError(_tr_source('Die gewünschte Zielversion ist nicht aus dem Reliquary-Katalog ausgewählt.'))
                runtime = ensure_reliquary_runtime(progress=lambda message: self.events.put(("status", message)))
                self.runtime = runtime
                download_dir = Path(str(payload["download_dir"]))
                self.events.put(("log", self._t("skyrim_vm_log_verify_download", path=str(download_dir))))
                # Five equal-width steps mirror Profile Transfer. The local
                # hash/copy byte counters advance within each segment.
                self.events.put(("progress_phase", 1, len(_PROMOTE_DOWNLOAD_PHASES), "verify_download"))
                verify_download = self._run_reliquary_process(runtime, "identify", str(download_dir))
                downloaded_current = _verify_reliquary_build_identity(
                    verify_download.get("current"), target_id,
                    str(payload.get("target_version") or ""),
                    verification_mode=str(payload.get("verification_mode") or "catalog_id"),
                )
                self.events.put(("log", self._reliquary_identification_log(downloaded_current)))
                self.events.put(("progress_phase", 2, len(_PROMOTE_DOWNLOAD_PHASES), "compare_files"))
                last_promote_phase = [2]

                def promote_progress_detail(phase: str, done: int, total: int) -> None:
                    phase_index = _promote_download_phase_index(phase)
                    if phase_index and phase_index != last_promote_phase[0]:
                        phase_key = _PROMOTE_DOWNLOAD_PHASES[phase_index - 1]
                        self.events.put((
                            "progress_phase", phase_index, len(_PROMOTE_DOWNLOAD_PHASES),
                            phase_key,
                        ))
                        last_promote_phase[0] = phase_index
                    self.events.put(("file_progress", phase, done, total))

                backup = promote_downloaded_build(
                    download_dir, folder, str(payload.get("target_version") or ""),
                    backup_enabled=bool(payload.get("backup_enabled", True)),
                    progress=lambda message: self.events.put(("status", message)),
                    progress_detail=promote_progress_detail,
                )
                self.events.put(("progress_phase", 5, len(_PROMOTE_DOWNLOAD_PHASES), "verify_install"))
                verify = self._run_reliquary_process(runtime, "identify", str(folder))
                installed_current = _verify_reliquary_build_identity(
                    verify.get("current"), target_id, str(payload.get("target_version") or ""),
                    verification_mode=str(payload.get("verification_mode") or "catalog_id"),
                )
                self.events.put(("log", self._reliquary_identification_log(installed_current)))
                self.events.put(("detected", verify.get("versions", []), installed_current))
                self.completed_download_dir = None
                self.events.put(("done", True, f"{self._t('skyrim_vm_promote_done')} Backup: {backup}"))
                return

            raise RuntimeError(f"Unbekannte Aktion: {operation}")
        except Exception as exc:
            message = str(exc)
            if (
                operation in {"download", "download_auto", "promote_download"}
                and str(payload.get("source") or "steam_reliquary") == "steam_reliquary"
                and _looks_like_steam_auth_error(exc)
            ):
                try:
                    runtime = self.runtime or ensure_reliquary_runtime(
                        progress=lambda status: self.events.put(("status", status))
                    )
                    self.runtime = runtime
                    subprocess.Popen(
                        [str(runtime.executable)], cwd=str(runtime.root), env=runtime.environment(),
                    )
                    self.events.put(("status", self._t("skyrim_vm_steam_login_auto_opened")))
                    message += "\n\n" + self._t("skyrim_vm_auth_retry_after_login")
                except Exception as launch_error:
                    message += _tr_source('\n\nReliquary konnte zur Steam-Anmeldung nicht automatisch geöffnet werden: {__mvtb_0}', __mvtb_0=launch_error)
            self.events.put(("done", False, message))

    def _drain_events(self) -> None:
        try:
            while True:
                item = self.events.get_nowait()
                kind = item[0]
                if kind == "status":
                    self._set_progress_indeterminate(str(item[1]))
                    self._append_log(str(item[1]))
                elif kind == "log":
                    self._append_log(str(item[1]))
                elif kind == "progress_run":
                    if getattr(self, "_progress_steps", None) is not None:
                        self._progress_steps.start_run()
                elif kind == "progress_phase":
                    _kind, phase_index, phase_total, phase_key = item[:4]
                    try:
                        index = max(1, int(phase_index))
                        count = max(1, int(phase_total))
                        index = min(index, count)
                    except (TypeError, ValueError, OverflowError):
                        index, count = 1, 1
                    self._progress_phase_position = (index, count)
                    self._progress_phase_last_percent = _skyrim_phase_progress_percent(0, 0, index, count)
                    phase_label = self._t(f"skyrim_vm_phase_{phase_key}")
                    self._set_progress_display(0, 0, phase_label)
                    self._last_logged_phase = phase_key
                elif kind == "progress":
                    values = item[1]
                    phase = str(values[0])
                    try:
                        done, total = float(values[1]), float(values[2])
                        phase_label = self._progress_phase_label(phase)
                        self._set_progress_display(
                            done, total, phase_label,
                            counter_text=self._step_counter(phase, self._progress_counter_text(done, total, phase)),
                        )
                        self._log_progress_milestone(f"reliquary:{phase}", phase, done, total)
                    except (TypeError, ValueError, IndexError):
                        phase_label = self._progress_phase_label(phase)
                        self._set_progress_indeterminate(phase_label)
                        if phase and phase != self._last_logged_phase:
                            self._append_log(self._t("skyrim_vm_log_phase_started", phase=phase_label))
                            self._last_logged_phase = phase
                elif kind == "download_progress":
                    try:
                        done, total = float(item[1]), float(item[2] or 0)
                        phase_label = self._progress_phase_label("fetching")
                        self._set_progress_display(
                            done, total, phase_label,
                            counter_text=self._step_counter("fetching", self._progress_counter_text(done, total, "fetching")),
                        )
                        self._log_progress_milestone("download:transfer", "fetching", done, total)
                    except (TypeError, ValueError, IndexError):
                        self._set_progress_indeterminate(self._progress_phase_label("fetching"))
                elif kind == "file_progress":
                    phase = str(item[1] or "")
                    try:
                        done, total = float(item[2] or 0), float(item[3] or 0)
                        phase_label = self._progress_phase_label(phase)
                        self._set_progress_display(
                            done, total, phase_label,
                            counter_text=self._step_counter(phase, self._progress_counter_text(done, total, phase)),
                        )
                        self._log_progress_milestone(f"file:{phase}", phase, done, total)
                    except (TypeError, ValueError, IndexError):
                        self._set_progress_indeterminate(self._progress_phase_label(phase))
                    if phase and phase != self._last_logged_phase:
                        self._last_logged_phase = phase
                elif kind == "detected":
                    self._apply_detection(item[1], item[2])
                    self._append_log(_tr_source('Erkannt: {__mvtb_0} {__mvtb_1}', __mvtb_0=self.current.get('store', 'unknown'), __mvtb_1=self.current.get('label', self.current.get('id', '?'))))
                elif kind == "confirm_plan":
                    plan_operation, values, event, answer = item[1], item[2], item[3], item[4]
                    try:
                        fetch_bytes, copy_bytes = int(values[0] or 0), int(values[1] or 0)
                        in_place, copy_count, fetch_count = (int(value or 0) for value in values[2:5])
                    except (ValueError, TypeError):
                        fetch_bytes = copy_bytes = in_place = copy_count = fetch_count = 0
                    gb = 1_000_000_000
                    plan_key = "skyrim_vm_confirm_plan_download" if plan_operation == "download" else "skyrim_vm_confirm_plan"
                    message = self._t(plan_key).format(
                        fetch_gb=fetch_bytes / gb, copy_gb=copy_bytes / gb,
                        in_place=in_place, copy_count=copy_count, fetch_count=fetch_count,
                    )
                    try:
                        answer["confirmed"] = messagebox.askyesno(self._t("skyrim_vm_title"), message, icon="warning")
                    finally:
                        event.set()
                elif kind == "download_ready":
                    self.completed_download_dir = Path(item[1]) if Path(item[1]).is_dir() else None
                    self.completed_download_target = str(item[2] or "")
                    if self.completed_download_dir:
                        self.status_var.set(self._t("skyrim_vm_download_ready").format(path=self.completed_download_dir))
                    else:
                        self.status_var.set(self._t("skyrim_vm_download_done"))
                    self._append_log(self.status_var.get())
                    self._refresh_catalog_files()
                elif kind == "patch_ready":
                    self.completed_patch_zip = Path(item[1])
                    self.status_var.set(self._t("skyrim_vm_patch_downloaded").format(path=self.completed_patch_zip))
                    self._append_log(self.status_var.get())
                    self._refresh_catalog_files()
                elif kind == "done":
                    success, message = bool(item[1]), str(item[2] or "")
                    self._active_worker_operation = None
                    if not success and self._pending_manual_nexus_item is not None:
                        self._pending_manual_nexus_item = None
                    self._set_busy(False)
                    final_status = message or (self._t("progress_complete") if success else self._t("skyrim_vm_failed"))
                    phase_position = getattr(self, "_progress_phase_position", None)
                    if success:
                        is_cancelled = final_status == self._t("skyrim_vm_cancelled")
                        if phase_position and not is_cancelled:
                            _phase_index, phase_total = phase_position
                            self.status_var.set(final_status)
                            self._progress_phase_last_percent = 100
                            self.progress_display.set_progress(
                                100, 100, final_status,
                                counter_text=f"{phase_total}/{phase_total} · {self._t('progress_complete')}",
                            )
                        elif phase_position and is_cancelled:
                            phase_index, phase_total = phase_position
                            self.progress_display.set_progress(
                                getattr(self, "_progress_phase_last_percent", 0) or 0, 100, final_status,
                                counter_text=f"{phase_index}/{phase_total} · {self._t('skyrim_vm_progress_cancelled')}",
                            )
                        else:
                            self._set_progress_display(
                                100, 100, final_status, counter_text=self._t("progress_complete"),
                            )
                    elif phase_position:
                        phase_index, phase_total = phase_position
                        self.progress_display.set_progress(
                            getattr(self, "_progress_phase_last_percent", 0) or 0, 100, final_status,
                            counter_text=f"{phase_index}/{phase_total} · {self._t('skyrim_vm_progress_failed')}",
                        )
                    else:
                        self._set_progress_display(
                            0, 100, final_status, counter_text=self._t("skyrim_vm_progress_failed"),
                        )
                    self._append_log((_tr_source('Fertig: ') if success else _tr_source('FEHLER: ')) + final_status)
                    if not success and message:
                        messagebox.showerror(self._t("skyrim_vm_title"), message)
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(120, self._drain_events)
