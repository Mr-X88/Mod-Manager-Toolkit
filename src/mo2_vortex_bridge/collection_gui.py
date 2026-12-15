"""Tkinter workflow for exporting and importing reusable Vortex Collections."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from .localization import translate_source_text as _tr_source

import configparser
import logging
import os
import queue
import re
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace
from datetime import datetime
from pathlib import Path, PureWindowsPath
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any

from .selection import DEFAULT_SELECTION, SELECTION_UI_GROUPS
from .logging_setup import (
    create_deferred_scan_logger, finish_deferred_scan_logger, finish_run, start_run,
    gui_log_preview,
)
from .privacy import redact_sensitive_text
from .collection_transfer import (
    CollectionTransferError,
    create_vortex_collection_from_bundle,
    export_vortex_collection_bundle,
    export_mo2_profile_as_collection_bundle,
    export_vortex_profile_as_collection_bundle,
    attach_collection_mod_files_archive,
    collection_mod_archive_for_bundle,
    extract_collection_mod_files_archive,
    attach_collection_root_injector_config,
    prepare_collection_bundle_for_root_injector,
    import_bundle_to_vortex_profile,
    list_vortex_collections,
    find_vortex_collection_by_name,
    load_collection_state,
)
from .bundle import inspect_bundle, is_mvtb_json_container
from .transfer import (import_bundle_to_mo2_profile, resolve_mo2_instance, inspect_mo2_instance,
                       plan_collection_mo2_mod_file_refs)
from .mo2_instance import discover_mo2_instances, mo2_instance_paths, remember_mo2_instance
from .vortex_direct import (
    _find_game_profiles, _resolve_staging_folder, _resolve_vortex_game_id,
    clear_stale_vortex_leveldb_lock, discover_vortex_executable,
    close_running_mod_managers,
    enable_vortex_profile_management, vortex_profile_management_enabled,
)
from .vortex_files import resolve_vortex_user_data_folder, is_vortex_user_data_folder
from .vortex_leveldb import load_vortex_leveldb_state
from .root_injector import ensure_root_mod_list, is_root_builder_installed, load_root_mod_ids, user_root_mod_list_root
from .progress_style import ProgressDisplay
from .worker_runtime import OperationCancelled, check_cancelled as _check_cancelled, lower_current_thread_priority
from .manager_dialogs import (
    confirm_and_close_running_mod_managers, close_manager_from_guard_error,
    request_manager_close, request_manager_close_async,
)


# Vortex' LevelDB permits only one owning process at a time. Serialize the
# Collection tab's background readers and writers without blocking Tk.
_VORTEX_STATE_ACCESS_LOCK = threading.Lock()


def _default_collections_directory(project_root: str | Path) -> Path:
    """Return the project-local Collections folder used by export and import."""
    return Path(project_root).expanduser().resolve() / "Collections"


def _collection_progress_percent(
    current: int, total: int, phase_index: int, phase_total: int, *, completed: bool = False,
) -> int:
    """Map one Collection phase into a stable segment of the overall bar.

    As in Profile Transfer, intermediate phases never claim the final 100%;
    only the worker's terminal ``done`` event does that.
    """
    try:
        number_of_phases = max(1, int(phase_total))
        index = max(0, min(int(phase_index), number_of_phases - 1))
        denominator = max(0, int(total))
        numerator = max(0, int(current))
    except (TypeError, ValueError, OverflowError):
        number_of_phases, index, denominator, numerator = 1, 0, 0, 0
    # Use exact equal-width floating-point segments. Integer floor ranges such
    # as 0-15, 16-32, ... made the boundary drift and left visible gaps between
    # phases. With six phases the boundaries are exactly 0, 16.666..., 33.333...,
    # 50, 66.666..., 83.333..., 100; the UI rounds those shared boundaries once.
    segment_start = (index * 100.0) / number_of_phases
    segment_end = ((index + 1) * 100.0) / number_of_phases
    ratio = 1.0 if completed else (min(1.0, numerator / denominator) if denominator else 0.0)
    percent = int(round(segment_start + (segment_end - segment_start) * ratio))
    # 100% belongs exclusively to the worker's terminal success event.
    upper_bound = min(99, int(round(segment_end)))
    lower_bound = min(99, int(round(segment_start)))
    return max(lower_bound, min(upper_bound, percent))


def _collection_progress_event(
    operation: str, state: dict[str, Any], current: int, total: int, label: str, unit: str,
) -> tuple[int, str]:
    """Normalize worker-local Collection counters into one monotonic 0-99% run.

    Outer ``phase`` events advance the global phase plan. Nested work (mod
    matching, backups, file staging and database writes) fills the current
    phase segment instead of resetting the whole bar to its local counter.
    """
    operation_key = str(operation or "").casefold()
    phase_total = 6 if operation_key in {"collection-export", "collection-import"} else 1
    try:
        total_value = max(0, int(total))
        current_value = max(0, int(current))
    except (TypeError, ValueError, OverflowError):
        total_value = current_value = 0
    if total_value:
        current_value = min(current_value, total_value)
    unit_key = str(unit or "step").strip().casefold()
    label_text = str(label or "")
    label_key = label_text.casefold()
    active_phase = max(0, min(int(state.get("phase_index", 0) or 0), phase_total - 1))
    completed = bool(total_value and current_value >= total_value)

    if unit_key == "phase" and total_value == phase_total:
        # These are outer workflow milestones (0/6). The current
        # number represents completed phases: close the previous segment, then
        # make the next segment active so its nested counters continue smoothly.
        active_phase = min(current_value, phase_total - 1)
        state["phase_index"] = active_phase
        if current_value > 0:
            finished_phase = min(current_value - 1, phase_total - 1)
            percent = _collection_progress_percent(
                1, 1, finished_phase, phase_total, completed=True,
            )
        else:
            percent = _collection_progress_percent(0, 1, active_phase, phase_total)
    else:
        if operation_key == "collection-export":
            # File inventory and ZIP creation are separate progress segments.
            # The ZIP's final SHA-256 verification remains part of its segment.
            if unit_key == "mod_files":
                active_phase = 2
            elif unit_key == "archive_create":
                active_phase = 3
            elif unit_key == "archive_verify":
                active_phase = 4
        elif operation_key == "collection-import":
            if unit_key == "backup" and "pre-import backup" in label_key:
                active_phase = 0
            elif unit_key == "archive_verify":
                active_phase = 2
            elif unit_key == "archive_extract":
                active_phase = 3
            elif unit_key in {"mod_files", "database", "backup"} and (
                "pre-write" in label_key or unit_key in {"mod_files", "database"}
            ):
                # Mod payload installation/database writes run after the
                # dedicated archive verification and extraction segments.
                active_phase = 4
            elif unit_key == "complete":
                # Internal manager helpers report completion after their own
                # read-back. Keep it in the target-import segment; the outer
                # worker still owns the final 100% completion event.
                active_phase = 4
            elif unit_key == "manager":
                active_phase = min(active_phase, phase_total - 1)
        percent = _collection_progress_percent(
            current_value, total_value, active_phase, phase_total, completed=completed,
        )

    # Keep visual progress monotonic even when a nested operation reports its
    # own local 0/N counter after an outer milestone has already advanced.
    last_percent = max(0, min(99, int(state.get("last_percent", 0) or 0)))
    percent = max(last_percent, min(99, percent))
    state["last_percent"] = percent
    state["phase_index"] = active_phase

    unit_labels = {
        "phase": _tr_source("phases"),
        "fomod_archive_check": _tr_source("FOMOD"),
        "mod_files": _tr_source("mod files"),
        "archive_create": _tr_source("ZIP archive creation"),
        "archive_extract": _tr_source("ZIP archive extraction"),
        "database": _tr_source("database"),
        "archive_verify": _tr_source("ZIP archive verification"),
        "bundle_copy": _tr_source("bundled mod files"),
    }
    unit_label = unit_labels.get(unit_key, _tr_source(unit_key.replace("_", " ") or "items"))
    phase_label = f"{active_phase + 1}/{phase_total}"
    counter_text = (
        f"{phase_label} {unit_label}: {current_value}/{total_value}"
        if total_value else phase_label
    )
    return percent, counter_text


def _collection_default_vortex_user_data_root() -> Path:
    """Return Vortex's standard user-data root (Instance 1)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return (Path(appdata).expanduser() / "Vortex").resolve()
    return (Path.home() / "AppData" / "Roaming" / "Vortex").resolve()


def _collection_infer_vortex_instance_number(path: str | Path | None) -> int:
    """Infer the visible Instance 1-10 selector from a Vortex user-data path."""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return 1
    # Inspect the final path component with PureWindowsPath first. This also
    # recognizes a Windows path while unit tests or snapshot tools run on a
    # non-Windows host; production path resolution still uses native Path.
    windows_selected = PureWindowsPath(raw)
    windows_name = windows_selected.name
    if windows_name.casefold() == "state.v2":
        windows_name = windows_selected.parent.name
    match = re.fullmatch(r"Instance(10|[2-9])", windows_name, flags=re.IGNORECASE)
    if match:
        return int(match.group(1))
    if windows_name.casefold() == "profile2":
        return 2
    try:
        selected = Path(raw).expanduser().resolve()
        if selected == _collection_default_vortex_user_data_root():
            return 1
        match = re.fullmatch(r"Instance(10|[2-9])", selected.name, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
        if selected.name.casefold() == "profile2":
            return 2
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    return 1


def _collection_vortex_instance_user_data_path(
    instance_number: int,
    anchor_path: str | Path | None = None,
    vortex_executable: str | Path | None = None,
) -> Path:
    r"""Resolve an instance with the same executable-based rule as Profile Transfer.

    A bare ``%APPDATA%\Vortex`` path is Instance 1, not a Vortex installation
    root. Treating its sibling as ``Vortex Data`` incorrectly creates an
    ``AppData\Roaming\Vortex Data`` path. Profile Transfer instead derives
    isolated instance paths from the detected Vortex executable; Collections
    deliberately uses that same resolver.
    """
    number = int(instance_number)
    if not 1 <= number <= 10:
        raise ValueError(_tr_source("Vortex instance selection must be between 1 and 10."))
    if number == 1:
        return _collection_default_vortex_user_data_root()

    executable = str(vortex_executable or "").strip().strip('"')
    if not executable:
        try:
            executable = str(discover_vortex_executable())
        except (FileNotFoundError, OSError, RuntimeError, ValueError):
            executable = ""

    # Use Profile Transfer's canonical resolver; it discovers the installation
    # or asks the user to select it rather than embedding a machine-specific path.
    from .transfer_gui import vortex_instance_user_data_path
    if executable:
        return vortex_instance_user_data_path(number, executable)

    # Keep a manually selected, non-Roaming Vortex Data container usable when
    # executable discovery is unavailable. Never derive a sibling from the
    # plain Roaming\Vortex default (the original bug reported by the user).
    raw_anchor = str(anchor_path or "").strip().strip('"')
    if raw_anchor:
        windows_anchor = PureWindowsPath(raw_anchor)
        windows_parts = [part.casefold() for part in windows_anchor.parts]
        is_roaming_path = "roaming" in windows_parts and "appdata" in windows_parts
        if not is_roaming_path:
            selected = Path(raw_anchor).expanduser()
            try:
                selected = selected.resolve()
            except (OSError, RuntimeError, ValueError):
                pass
            if selected.name.casefold() == "state.v2":
                selected = selected.parent
            if selected.name.casefold() == "vortex data":
                return (selected / f"Instance{number}").resolve()
            if (re.fullmatch(r"Instance(?:[2-9]|10)", selected.name, flags=re.IGNORECASE)
                    or selected.name.casefold() == "profile2"):
                if selected.parent.name.casefold() == "vortex data":
                    return (selected.parent / f"Instance{number}").resolve()
            for candidate in selected.parents:
                if candidate.name.casefold() == "vortex data":
                    return (candidate / f"Instance{number}").resolve()

    return vortex_instance_user_data_path(number, None)


def _default_collection_export_path(collections_directory: str | Path,
                                    when: datetime | None = None) -> Path:
    """Create a non-overwriting, timestamped default MVTB destination."""
    directory = Path(collections_directory).expanduser()
    moment = when or datetime.now()
    stem = f"Collection_{moment.strftime('%Y%m%d_%H%M%S')}"
    candidate = directory / f"{stem}.mvtb"
    index = 1
    while candidate.exists() or collection_mod_archive_for_bundle(candidate).exists():
        candidate = directory / f"{stem}_{index:02d}.mvtb"
        index += 1
    return candidate


def _configured_mo2_downloads(instance_root: Path) -> Path | None:
    """Return the exact downloads directory configured for this MO2 instance."""
    try:
        return Path(mo2_instance_paths(resolve_mo2_instance(instance_root))["downloads"])
    except (OSError, ValueError, RuntimeError):
        return None


def _configured_vortex_downloads(state: dict[str, Any], root: Path) -> Path | None:
    """Detect Vortex's configured downloads directory without requiring a manual browse."""
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    downloads = settings.get("downloads") if isinstance(settings.get("downloads"), dict) else {}
    raw = downloads.get("path") or downloads.get("downloadPath")
    if isinstance(raw, str) and raw.strip():
        value = raw.strip().replace("{USERDATA}", str(root)).replace("{userData}", str(root))
        candidate = Path(os.path.expandvars(value)).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        return candidate.resolve()
    for candidate in (root / "downloads", root.parent / "downloads"):
        if candidate.is_dir():
            return candidate.resolve()
    return None


def _target_vortex_profile_options(state: dict[str, Any], game_id: str,
                                   current_value: str = "") -> tuple[dict[str, str], str]:
    """Build UI labels and retain the selected display label (not the hidden ID)."""
    profiles = _find_game_profiles(state, game_id) if game_id else {}
    options = {
        f"{str(profile.get('name') or profile_id)} [{profile_id}]": profile_id
        for profile_id, profile in sorted(
            profiles.items(),
            key=lambda item: (str(item[1].get("name") or item[0]).casefold(), item[0].casefold()),
        )
    }
    selected = next((label for label, profile_id in options.items()
                     if current_value == label or current_value == profile_id), "")
    if not selected:
        selected = next(iter(options), "")
    return options, selected


def _terminal_bracket_group(value: str) -> tuple[int, str] | None:
    """Return the start and contents of a balanced terminal ``[...]`` group."""
    raw = str(value or "").rstrip()
    if not raw.endswith("]"):
        return None
    depth = 0
    for index in range(len(raw) - 1, -1, -1):
        char = raw[index]
        if char == "]":
            depth += 1
        elif char == "[":
            depth -= 1
            if depth == 0:
                return index, raw[index + 1:-1]
    return None


def _normalize_collection_game_id(value: Any) -> str:
    """Accept raw game IDs or already formatted ``Name [gameId]`` combo values."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    # Combo values are sometimes passed back instead of the hidden ID. Unwrap
    # nested labels defensively so a formatted value can never become a second
    # synthetic game ID (for example ``skyrimse [skyrimse]``).
    current = raw
    for _ in range(10):
        terminal = _terminal_bracket_group(current)
        if terminal is None:
            break
        _start, inner = terminal
        inner = inner.strip()
        if not inner:
            break
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", inner):
            return inner
        nested = _normalize_collection_game_id(inner)
        if nested and nested != inner:
            return nested
        break
    return raw


def _collection_game_display_name(value: Any, game_id: str) -> str:
    """Remove a previously appended ID suffix before adding the canonical one."""
    display = str(value or game_id).strip()
    for _ in range(10):
        terminal = _terminal_bracket_group(display)
        if terminal is None:
            break
        start, inner = terminal
        if _normalize_collection_game_id(inner).casefold() != game_id.casefold():
            break
        display = display[:start].rstrip()
    return display or game_id


def _target_vortex_game_options(state: dict[str, Any], preferred_game: str = "") -> dict[str, str]:
    """Build unique game choices and never append a game ID to an existing label twice."""
    persistent = state.get("persistent") if isinstance(state, dict) else {}
    persistent = persistent if isinstance(persistent, dict) else {}
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    game_mode = settings.get("gameMode") if isinstance(settings.get("gameMode"), dict) else {}
    discovered = game_mode.get("discovered") if isinstance(game_mode.get("discovered"), dict) else {}
    mods = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
    profiles = persistent.get("profiles") if isinstance(persistent.get("profiles"), dict) else {}

    # Keep one canonical spelling per ID, regardless of whether the source is
    # the mods map, a profile, a Collection, or the currently selected combo.
    game_ids: dict[str, str] = {}

    def add_game_id(value: Any) -> None:
        game_id = _normalize_collection_game_id(value)
        if game_id:
            game_ids.setdefault(game_id.casefold(), game_id)

    for value in mods:
        add_game_id(value)
    for profile in profiles.values():
        if isinstance(profile, dict):
            add_game_id(profile.get("gameId"))
    for collection in list_vortex_collections(state):
        add_game_id(collection.get("gameId"))
    add_game_id(preferred_game)
    if not game_ids:
        add_game_id("skyrimse")

    discovered_by_id: dict[str, dict[str, Any]] = {}
    for raw_id, metadata in discovered.items():
        canonical_id = _normalize_collection_game_id(raw_id)
        if canonical_id and isinstance(metadata, dict):
            discovered_by_id.setdefault(canonical_id.casefold(), metadata)

    options: dict[str, str] = {}
    for game_id in sorted(game_ids.values(), key=str.casefold):
        metadata = discovered_by_id.get(game_id.casefold(), {})
        display_name = _collection_game_display_name(
            metadata.get("name") or metadata.get("gameName")
            or metadata.get("displayName") or game_id,
            game_id,
        )
        options[f"{display_name} [{game_id}]"] = game_id
    return options


class _CollectionQueueHandler(logging.Handler):
    def __init__(self, target_queue: queue.Queue) -> None:
        # Detailed DEBUG entries remain in the per-run log file; the live UI
        # shows INFO and above to avoid flooding Tk during large imports.
        super().__init__(logging.INFO)
        self.target_queue = target_queue
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s  %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = redact_sensitive_text(self.format(record))
            max_chars = 12_000
            if len(line) > max_chars:
                line = _tr_source('{__mvtb_0} … [GUI gekürzt; vollständiger Eintrag im Run-Log]', __mvtb_0=line[:max_chars])
            self.target_queue.put(("log", line, record.levelno))
        except Exception:
            self.handleError(record)


def _collection_export_operation_details(source_type: str, output_format: str) -> dict[str, str]:
    """Return readable summary labels for the exact Collection export choices."""
    source_labels = {
        "mo2_profile": "MO2 profile",
        "vortex_profile": "Vortex profile",
        "vortex_collection": "Vortex Collection",
    }
    format_labels = {
        "collection": "Collection package (.mvtb)",
        "profile_data": "Profile Data (readable JSON)",
    }
    source_token = str(source_type or "").strip().casefold()
    format_token = str(output_format or "").strip().casefold()
    return {
        "Source type": source_labels.get(source_token, source_token or "Unknown"),
        "Export data as": format_labels.get(format_token, format_token or "Unknown"),
    }


class CollectionTransferPanel(ttk.Frame):
    """Two-step Collection workflow: export a package, or import one."""

    _ACCESS_CHOICES = {
        "direct_db": "collection_access_direct",
        "json_snapshot": "collection_access_json",
    }
    _SOURCE_CHOICES = {
        "vortex_profile": "collection_source_vortex_profile",
        "vortex_collection": "collection_source_vortex_collection",
        "mo2_profile": "collection_source_mo2_profile",
    }
    _IMPORT_TARGET_CHOICES = {
        "vortex_collection": "collection_import_target_vortex",
        "vortex_profile": "collection_import_target_vortex_profile",
        "mo2": "collection_import_target_mo2",
    }

    def __init__(self, app: Any, master: Any = None) -> None:
        super().__init__(master or app)
        self.app = app
        self.messages: queue.Queue = queue.Queue()
        self.worker_running = False
        self._manager_preflight_pending = False
        self._cancel_event: threading.Event | None = None
        self._target_profile_refresh_running = False
        self._target_profile_refresh_generation = 0
        self._target_profile_refresh_key: tuple[str, str] | None = None
        self._target_profile_cache_key: tuple[str, str, str] | None = None
        self._target_profile_state_cache_key: tuple[str, str] | None = None
        self._target_vortex_state: dict[str, Any] | None = None
        self._target_vortex_games: dict[str, str] = {}
        self._target_vortex_profiles: dict[str, str] = {}
        self._scanned_collections_by_game: dict[str, list[dict[str, Any]]] = {}
        self._scanned_profiles_by_game: dict[str, dict[str, dict[str, Any]]] = {}
        self._log_line_count = 0
        self._max_log_lines = 2500
        self.source_state: dict[str, Any] | None = None
        self.source_root: Path | None = None
        self.source_kind = ""
        self.game_options: dict[str, str] = {}
        self.profile_options: dict[str, str] = {}
        self.collection_options: dict[str, dict[str, Any]] = {}
        self.mo2_profile_options: dict[str, str] = {}
        self._widgets: dict[str, Any] = {}
        self._translated: list[tuple[Any, str]] = []
        # Collections owns an independent Mod Matching configuration. The
        # first launch migrates the former shared Profile Transfer rules once;
        # afterwards edits in either category remain independent.
        self.matching_rows: list[list[str]] = self._load_collections_matching_rows()
        self.matching_rows_container: ttk.Frame | None = None  # compatibility alias: export editor
        self.matching_rows_containers: dict[str, ttk.Frame] = {}
        self.matching_add_row_buttons: dict[str, ttk.Button] = {}
        self.matching_frames: dict[str, ttk.LabelFrame] = {}
        self._matching_controls: list[Any] = []
        self.selection_checkboxes: dict[str, ttk.Checkbutton] = {}
        self.import_selection_checkboxes: dict[str, ttk.Checkbutton] = {}
        self.selection_groups: dict[str, ttk.LabelFrame] = {}
        self.import_selection_groups: dict[str, ttk.LabelFrame] = {}

        shared_vortex = str(getattr(app, "shared_vortex_user_data_path", "") or "")
        default_mo2 = self._find_existing_mo2_instance()
        self.collections_directory = _default_collections_directory(
            getattr(app, "project_root", Path.cwd()),
        )
        try:
            self.collections_directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Export still retries directory creation in the worker, and users
            # can choose another path with the Browse button.
            pass
        self.source_type_var = tk.StringVar(value="vortex_profile")
        self.source_type_display_var = tk.StringVar(value="")
        self.source_path_var = tk.StringVar(value=shared_vortex)
        self.source_vortex_instance_var = tk.StringVar(
            value=str(_collection_infer_vortex_instance_number(shared_vortex)),
        )
        self.access_method_var = tk.StringVar(value="direct_db")
        self.access_method_display_var = tk.StringVar(value="")
        self.source_status_var = tk.StringVar(value="")
        self.source_game_var = tk.StringVar(value="")
        self.source_profile_var = tk.StringVar(value="")
        self.source_collection_var = tk.StringVar(value="")

        self.mo2_source_instance_var = tk.StringVar(value=default_mo2)
        self.mo2_source_profile_var = tk.StringVar(value="")
        self.mo2_source_game_var = tk.StringVar(value="skyrimspecialedition")
        self.mo2_downloads_var = tk.StringVar(value="")
        self.mo2_loot_var = tk.StringVar(value="")

        self.export_output_path_var = tk.StringVar(
            value=str(_default_collection_export_path(self.collections_directory)),
        )
        self.export_format_var = tk.StringVar(value="collection")
        self.export_format_display_var = tk.StringVar(value="")
        self.export_mod_files_archive_path_var = tk.StringVar(value="")
        self.profile_data_path_var = tk.StringVar(value="")
        self.mod_files_archive_path_var = tk.StringVar(value="")
        self.available_import_bundles: dict[str, str] = {}
        self.import_target_var = tk.StringVar(value="vortex_collection")
        self.import_target_display_var = tk.StringVar(value="")
        self.target_mo2_var = tk.StringVar(value=default_mo2)
        self.target_mo2_profile_var = tk.StringVar(value="Imported_Collection")
        self.target_vortex_user_data_var = tk.StringVar(value=shared_vortex)
        self.target_vortex_instance_var = tk.StringVar(
            value=str(_collection_infer_vortex_instance_number(shared_vortex)),
        )
        self.target_vortex_downloads_var = tk.StringVar(value="")
        self.target_vortex_game_var = tk.StringVar(value="skyrimse")
        self.target_vortex_read_method_var = tk.StringVar(value="direct_db")
        self.target_vortex_profile_var = tk.StringVar(value="")
        self.new_collection_name_var = tk.StringVar(value="")
        self.new_vortex_profile_name_var = tk.StringVar(value="Imported_Profile")
        self.source_staging_var = tk.StringVar(value="")
        self.export_include_mod_files_var = tk.BooleanVar(value=False)
        self.include_mod_files_var = tk.BooleanVar(value=False)
        self.auto_root_injector_var = tk.BooleanVar(value=True)
        self.backup_before_import_var = tk.BooleanVar(value=True)

        self.selection_vars = {
            key: tk.BooleanVar(value=value) for key, value in DEFAULT_SELECTION.items()
            if key not in {"mod_files", "profile_status"}
        }
        self.import_selection_vars = {
            key: tk.BooleanVar(value=value) for key, value in DEFAULT_SELECTION.items()
            if key not in {"mod_files", "profile_status"}
        }
        self.status_var = tk.StringVar(value="Ready")
        # Mirror Profile Transfer's separate overall percentage and secondary
        # phase/counter caption; both captions are drawn above the progress bar.
        self.progress_current = 0
        self.progress_total = 100
        self.progress_label = ""
        self.progress_counter_text: str | None = None
        self._progress_tracking_state: dict[str, Any] = {
            "operation": "", "phase_index": 0, "last_percent": 0,
            "last_emit_time": 0.0,
        }
        self._build()
        self._apply_language()
        self.include_mod_files_var.trace_add("write", self._sync_auto_root_injector_state)
        self.selection_vars["fomod"].trace_add("write", self._sync_fomod_archive_check_option)
        self._on_source_type_changed()
        self._on_import_target_changed()
        self._sync_auto_root_injector_state()
        self._sync_fomod_archive_check_option()
        self.selection_vars["requires_separators"].trace_add(
            "write", self._sync_export_separator_cleaner_option,
        )
        self.import_selection_vars["requires_separators"].trace_add(
            "write", self._sync_import_separator_cleaner_option,
        )
        self._sync_export_separator_cleaner_option()
        self._sync_import_separator_cleaner_option()
        self._refresh_mo2_source(quiet=True)
        self.after(120, self._drain)

    def _find_existing_mo2_instance(self) -> str:
        """Detect the active MO2 instance from environment, registry and global instances."""
        candidates: list[str] = []
        for mapping_name in ("import_target_paths", "backup_manager_paths"):
            mapping = getattr(self.app, mapping_name, {})
            if isinstance(mapping, dict) and mapping.get("MO2"):
                candidates.append(str(mapping["MO2"]))
        for variable_name in ("import_target_path_var", "backup_root_var", "cleanup_root_var"):
            variable = getattr(self.app, variable_name, None)
            if variable is not None:
                try:
                    candidates.append(str(variable.get()))
                except Exception:
                    pass
        transfer = getattr(self.app, "transfer_panel", None)
        if transfer is not None:
            for mapping_name in ("source_manager_paths", "target_manager_paths"):
                mapping = getattr(transfer, mapping_name, {})
                if isinstance(mapping, dict) and mapping.get("MO2"):
                    candidates.append(str(mapping["MO2"]))
        instances = discover_mo2_instances(candidates)
        if not instances:
            return ""
        # resolve/detect uses MO2's recorded last-used instance when available;
        # otherwise it prefers the newest active INI without assuming a fixed path.
        from .mo2_instance import detect_mo2_instance
        detected = detect_mo2_instance(candidates)
        return str(detected or instances[0])

    def _t(self, key: str) -> str:
        return self.app._t(key)

    def _label(self, parent: Any, key: str, **kwargs: Any) -> ttk.Label:
        widget = ttk.Label(parent, text=self._t(key), **kwargs)
        self._translated.append((widget, key))
        return widget

    def _button(self, parent: Any, key: str, command: Any, **kwargs: Any) -> ttk.Button:
        widget = ttk.Button(parent, text=self._t(key), command=command, **kwargs)
        self._translated.append((widget, key))
        return widget

    def _checkbutton(self, parent: Any, key: str, variable: tk.BooleanVar, **kwargs: Any) -> ttk.Checkbutton:
        widget = ttk.Checkbutton(parent, text=self._t(key), variable=variable, **kwargs)
        self._translated.append((widget, key))
        return widget

    def _entry_row(self, parent: Any, label_key: str, variable: tk.StringVar,
                   browse_command: Any | None = None, *, width: int = 48) -> ttk.Entry:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        self._label(row, label_key, width=25).pack(side="left", anchor="w")
        entry = ttk.Entry(row, textvariable=variable, width=width)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        if browse_command:
            self._button(row, "browse", browse_command).pack(side="left")
        return entry

    def _choice_values(self, choices: dict[str, str]) -> tuple[str, ...]:
        return tuple(self._t(key) for key in choices.values())

    def _sync_choice_display(self, token_var: tk.StringVar, display_var: tk.StringVar,
                             choices: dict[str, str], combo: Any) -> None:
        combo.configure(values=self._choice_values(choices))
        key = choices.get(token_var.get(), next(iter(choices.values())))
        display_var.set(self._t(key))

    def _token_from_display(self, display: str, choices: dict[str, str], fallback: str) -> str:
        for token, key in choices.items():
            if display == self._t(key):
                return token
        return fallback

    def _build(self) -> None:
        self.content_canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        content_scroll = ttk.Scrollbar(self, orient="vertical", command=self.content_canvas.yview)
        self.content_canvas.configure(yscrollcommand=content_scroll.set)
        self.content_canvas.pack(side="left", fill="both", expand=True)
        content_scroll.pack(side="right", fill="y")
        shell = ttk.Frame(self.content_canvas, padding=6)
        self._content_window = self.content_canvas.create_window((0, 0), window=shell, anchor="nw")
        shell.bind("<Configure>", lambda _event: self.content_canvas.configure(scrollregion=self.content_canvas.bbox("all")))
        self.content_canvas.bind("<Configure>", lambda event: self.content_canvas.itemconfigure(self._content_window, width=event.width))
        self.content_canvas.bind_all("<MouseWheel>", self._on_content_mousewheel, add="+")
        self.content_canvas.bind_all("<Button-4>", self._on_content_mousewheel, add="+")
        self.content_canvas.bind_all("<Button-5>", self._on_content_mousewheel, add="+")
        intro = self._label(shell, "collection_intro", wraplength=1200, justify="left")
        intro.pack(fill="x", anchor="w", pady=(0, 7))
        self._widgets["intro"] = intro

        self.workflow = ttk.Notebook(shell)
        # Keep the workflow notebook at the active page's requested height.
        # Otherwise the taller Import page leaves an empty block below the
        # Export controls and pushes the shared progress bar far downward.
        self.workflow.pack(fill="x")
        self.export_page = ttk.Frame(self.workflow, padding=8)
        self.import_page = ttk.Frame(self.workflow, padding=8)
        self.workflow.add(self.export_page, text=self._t("collection_export_tab"))
        self.workflow.add(self.import_page, text=self._t("collection_create_tab"))
        self.workflow.bind("<<NotebookTabChanged>>", self._on_workflow_tab_changed)
        self._build_export_page()
        self._build_import_page()
        self._render_collection_matching_rows()

        bottom = ttk.Frame(shell)
        bottom.pack(fill="x", pady=(8, 0))
        self.progress = ProgressDisplay(bottom, textvariable=self.status_var)
        self.progress.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.progress.set_idle()
        self.cancel_button = self._button(bottom, "transfer_cancel", self._request_cancel)
        self.cancel_button.configure(state="disabled")
        self.cancel_button.pack(side="right", padx=(8, 0))
        self.run_button = self._button(bottom, "collection_export_run", self._start_current_workflow)
        self.run_button.pack(side="right")

        logs = ttk.LabelFrame(shell, text=self._t("collection_log_group"), padding=6)
        logs.pack(fill="both", expand=False, pady=(8, 0))
        self.log_frame = logs
        self.log_text = tk.Text(logs, height=28, wrap="word", state="disabled", font=("Consolas", 9))
        self.log_scrollbar = ttk.Scrollbar(logs, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=self.log_scrollbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_scrollbar.pack(side="right", fill="y")
        self.log_text.tag_configure("ERROR", foreground="#b00020")
        self.log_text.tag_configure("WARNING", foreground="#9a6500")
        # A local binding consumes the wheel event before bind_all can scroll
        # the outer Collection page. Keep the same behaviour over the log bar.
        for widget in (self.log_text, self.log_scrollbar, logs):
            widget.bind("<MouseWheel>", self._on_log_mousewheel, add="+")
            widget.bind("<Button-4>", self._on_log_mousewheel, add="+")
            widget.bind("<Button-5>", self._on_log_mousewheel, add="+")

    @staticmethod
    def _mousewheel_units(event: Any) -> int:
        number = getattr(event, "num", None)
        if number == 4:
            return -1
        if number == 5:
            return 1
        delta = int(getattr(event, "delta", 0) or 0)
        if not delta:
            return 0
        # Windows reports multiples of 120; macOS commonly reports smaller
        # deltas, which still need to move at least one text/canvas unit.
        if abs(delta) >= 120:
            return int(-delta / 120)
        return -1 if delta > 0 else 1

    @staticmethod
    def _widget_is_within(widget: Any, ancestor: Any) -> bool:
        current = widget
        while current is not None:
            if current is ancestor:
                return True
            current = getattr(current, "master", None)
        return False

    def _on_log_mousewheel(self, event: Any) -> str:
        try:
            delta = self._mousewheel_units(event)
            if delta:
                self.log_text.yview_scroll(delta, "units")
        except (tk.TclError, AttributeError):
            pass
        return "break"

    def _on_content_mousewheel(self, event: Any) -> str | None:
        try:
            if self.app.main_notebook.select() != str(self.app.collection_page):
                return None
            event_widget = getattr(event, "widget", None)
            if self._widget_is_within(event_widget, getattr(self, "log_frame", None)):
                return self._on_log_mousewheel(event)
            delta = self._mousewheel_units(event)
            if delta:
                self.content_canvas.yview_scroll(delta, "units")
            return "break"
        except (tk.TclError, AttributeError):
            return None

    def _build_export_page(self) -> None:
        source = ttk.LabelFrame(self.export_page, text=self._t("collection_export_source_group"), padding=8)
        source.pack(fill="x", pady=(0, 8))
        row = ttk.Frame(source)
        row.pack(fill="x", pady=3)
        self._label(row, "collection_source_type", width=25).pack(side="left")
        self.source_type_combo = ttk.Combobox(
            row, textvariable=self.source_type_display_var, state="readonly", width=46,
        )
        self.source_type_combo.pack(side="left", fill="x", expand=True)
        self.source_type_combo.bind("<<ComboboxSelected>>", self._on_source_type_changed)

        vortex_group = ttk.LabelFrame(source, text=self._t("collection_vortex_source_group"), padding=7)
        vortex_group.pack(fill="x", pady=(6, 4))
        self._widgets["vortex_source_group"] = vortex_group
        source_path_row = ttk.Frame(vortex_group)
        source_path_row.pack(fill="x", pady=3)
        self._label(source_path_row, "collection_source_path", width=25).pack(side="left", anchor="w")
        self.source_path_entry = ttk.Entry(source_path_row, textvariable=self.source_path_var)
        self.source_path_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._button(source_path_row, "browse", self._browse_source_folder).pack(side="left", padx=(0, 6))
        self._button(source_path_row, "collection_scan", self._scan_source).pack(side="left")
        source_instance_row = ttk.Frame(vortex_group)
        source_instance_row.pack(fill="x", pady=3)
        self._label(source_instance_row, "transfer_vortex_instance", width=25).pack(side="left", anchor="w")
        self.source_vortex_instance_combo = ttk.Combobox(
            source_instance_row, textvariable=self.source_vortex_instance_var,
            values=tuple(str(number) for number in range(1, 11)), state="readonly", width=8,
        )
        self.source_vortex_instance_combo.pack(side="left", anchor="w")
        self.source_vortex_instance_combo.bind("<<ComboboxSelected>>", self._on_source_vortex_instance_selected)
        self.source_path_entry.bind(
            "<FocusOut>", lambda _event: self.source_vortex_instance_var.set(
                str(_collection_infer_vortex_instance_number(self.source_path_var.get()))
            ),
        )

        source_access_group = ttk.LabelFrame(
            vortex_group, text=self._t("collection_access_method"), padding=6,
        )
        source_access_group.pack(fill="x", pady=(4, 4))
        self._translated.append((source_access_group, "collection_access_method"))
        self.source_access_radios: list[ttk.Radiobutton] = []
        for token, label_key in self._ACCESS_CHOICES.items():
            radio = ttk.Radiobutton(
                source_access_group, text=self._t(label_key),
                variable=self.access_method_var, value=token,
                command=self._on_source_read_method_changed,
            )
            radio.pack(anchor="w", pady=2)
            self._translated.append((radio, label_key))
            self.source_access_radios.append(radio)
        self._widgets["source_access_group"] = source_access_group
        self._widgets["source_status"] = ttk.Label(vortex_group, textvariable=self.source_status_var, wraplength=1050)
        self._widgets["source_status"].pack(fill="x", pady=(4, 0))

        game_row = ttk.Frame(vortex_group)
        self._label(game_row, "collection_source_game", width=25).pack(side="left")
        self.source_game_combo = ttk.Combobox(game_row, textvariable=self.source_game_var, state="readonly", width=46)
        self.source_game_combo.pack(side="left", fill="x", expand=True)
        self.source_game_combo.bind("<<ComboboxSelected>>", self._on_source_game_changed)
        profile_row = ttk.Frame(vortex_group)
        self._label(profile_row, "collection_vortex_profile_source", width=25).pack(side="left")
        self.source_profile_combo = ttk.Combobox(profile_row, textvariable=self.source_profile_var, state="readonly", width=58)
        self.source_profile_combo.pack(side="left", fill="x", expand=True)
        collection_row = ttk.Frame(vortex_group)
        self._label(collection_row, "collection_source_collection", width=25).pack(side="left")
        self.source_collection_combo = ttk.Combobox(collection_row, textvariable=self.source_collection_var,
                                                     state="readonly", width=58)
        self.source_collection_combo.pack(side="left", fill="x", expand=True)
        self.source_collection_combo.bind("<<ComboboxSelected>>", self._on_source_collection_changed)

        mo2_group = ttk.LabelFrame(source, text=self._t("collection_mo2_source_group"), padding=7)
        self._widgets["mo2_source_group"] = mo2_group
        self.mo2_source_instance_entry = self._entry_row(
            mo2_group, "collection_mo2_source_instance", self.mo2_source_instance_var, self._browse_mo2_source,
        )
        self.mo2_source_instance_entry.bind("<FocusOut>", lambda _event: self._refresh_mo2_source(quiet=True))
        mo2_profile_row = ttk.Frame(mo2_group)
        mo2_profile_row.pack(fill="x", pady=3)
        self._label(mo2_profile_row, "collection_mo2_source_profile", width=25).pack(side="left")
        self.mo2_source_profile_combo = ttk.Combobox(
            mo2_profile_row, textvariable=self.mo2_source_profile_var, state="readonly", width=46,
        )
        self.mo2_source_profile_combo.pack(side="left", fill="x", expand=True)
        self._button(mo2_profile_row, "collection_refresh_mo2_profiles", self._refresh_mo2_source).pack(side="left", padx=8)
        self._entry_row(mo2_group, "collection_mo2_source_game", self.mo2_source_game_var)
        self._entry_row(mo2_group, "collection_mo2_downloads", self.mo2_downloads_var, self._browse_mo2_downloads)
        self._entry_row(mo2_group, "collection_mo2_loot", self.mo2_loot_var, self._browse_loot_file)

        self._source_mode_rows = {
            "vortex_profile": [game_row, profile_row],
            "vortex_collection": [game_row, collection_row],
            "mo2_profile": [mo2_group],
        }

        self._build_selection_group(self.export_page)
        self._build_collection_matching_editor(self.export_page, "export")

    def _build_import_page(self) -> None:
        bundle_group = ttk.LabelFrame(self.import_page, text=self._t("collection_import_file_group"), padding=8)
        bundle_group.pack(fill="x", pady=(0, 8))
        bundle_row = ttk.Frame(bundle_group)
        bundle_row.pack(fill="x", pady=3)
        self._label(bundle_row, "collection_import_bundle", width=25).pack(side="left", anchor="w")
        self.import_bundle_combo = ttk.Combobox(bundle_row, textvariable=self.profile_data_path_var,
                                                state="readonly", width=62)
        self.import_bundle_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.import_bundle_combo.bind("<<ComboboxSelected>>", self._on_import_bundle_selected)
        self._button(bundle_row, "browse", self._browse_import_bundle).pack(side="left")
        self._refresh_import_bundle_choices()
        self._entry_row(bundle_group, "collection_mod_files_archive", self.mod_files_archive_path_var,
                        self._browse_mod_files_archive)
        note = self._label(bundle_group, "collection_import_note", wraplength=1050, justify="left")
        note.pack(fill="x", pady=(4, 0))

        self._build_import_selection_group(self.import_page)
        self.import_backup_check = self._checkbutton(
            self.import_page, "transfer_backup_before", self.backup_before_import_var,
        )
        self.import_backup_check.pack(anchor="w", pady=(0, 8))

        target_group = ttk.LabelFrame(self.import_page, text=self._t("collection_import_target_group"), padding=8)
        target_group.pack(fill="x", pady=(0, 8))
        row = ttk.Frame(target_group)
        row.pack(fill="x", pady=(0, 6))
        self._label(row, "collection_import_target_label", width=25).pack(side="left")
        self.import_target_combo = ttk.Combobox(row, textvariable=self.import_target_display_var,
                                                state="readonly", width=42)
        self.import_target_combo.pack(side="left")
        self.import_target_combo.bind("<<ComboboxSelected>>", self._on_import_target_changed)

        mo2_frame = ttk.LabelFrame(target_group, text=self._t("collection_mo2_target_group"), padding=7)
        self._widgets["import_mo2_frame"] = mo2_frame
        self._entry_row(mo2_frame, "collection_mo2_instance", self.target_mo2_var, self._browse_target_mo2)
        self._entry_row(mo2_frame, "collection_mo2_profile", self.target_mo2_profile_var)
        vortex_frame = ttk.LabelFrame(target_group, text=self._t("collection_target_vortex_group"), padding=7)
        self._widgets["import_vortex_frame"] = vortex_frame
        target_path_row = ttk.Frame(vortex_frame)
        target_path_row.pack(fill="x", pady=3)
        self._label(target_path_row, "collection_source_path", width=25).pack(side="left", anchor="w")
        self.target_vortex_path_entry = ttk.Entry(target_path_row, textvariable=self.target_vortex_user_data_var)
        self.target_vortex_path_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._button(target_path_row, "browse", self._browse_target_vortex).pack(side="left")
        target_instance_row = ttk.Frame(vortex_frame)
        target_instance_row.pack(fill="x", pady=3)
        self._label(target_instance_row, "transfer_vortex_instance", width=25).pack(side="left", anchor="w")
        self.target_vortex_instance_combo = ttk.Combobox(
            target_instance_row, textvariable=self.target_vortex_instance_var,
            values=tuple(str(number) for number in range(1, 11)), state="readonly", width=8,
        )
        self.target_vortex_instance_combo.pack(side="left", anchor="w")
        self.target_vortex_instance_combo.bind("<<ComboboxSelected>>", self._on_target_vortex_instance_selected)
        self.target_vortex_path_entry.bind(
            "<FocusOut>", lambda _event: self.target_vortex_instance_var.set(
                str(_collection_infer_vortex_instance_number(self.target_vortex_user_data_var.get()))
            ),
        )

        target_access_group = ttk.LabelFrame(
            vortex_frame, text=self._t("collection_access_method"), padding=6,
        )
        target_access_group.pack(fill="x", pady=(4, 4))
        self._translated.append((target_access_group, "collection_access_method"))
        self.target_access_radios: list[ttk.Radiobutton] = []
        for token, label_key in self._ACCESS_CHOICES.items():
            radio = ttk.Radiobutton(
                target_access_group, text=self._t(label_key),
                variable=self.target_vortex_read_method_var, value=token,
                command=self._on_target_read_method_changed,
            )
            radio.pack(anchor="w", pady=2)
            self._translated.append((radio, label_key))
            self.target_access_radios.append(radio)
        self._widgets["target_access_group"] = target_access_group

        target_game_row = ttk.Frame(vortex_frame)
        target_game_row.pack(fill="x", pady=3)
        self._label(target_game_row, "collection_source_game", width=25).pack(side="left", anchor="w")
        self.target_vortex_game_combo = ttk.Combobox(
            target_game_row, textvariable=self.target_vortex_game_var, state="readonly", width=48,
        )
        self.target_vortex_game_combo.pack(side="left", fill="x", expand=True)
        self.target_vortex_game_combo.bind("<<ComboboxSelected>>", self._on_target_vortex_game_changed)
        self.target_profile_refresh_button = self._button(
            target_game_row, "refresh",
            lambda: self._refresh_target_vortex_profiles(show_errors=True, force=True),
        )
        self.target_profile_refresh_button.pack(side="left", padx=(6, 0))

        collection_fields = ttk.LabelFrame(vortex_frame, text=self._t("collection_target_vortex_collection_fields"), padding=6)
        collection_fields.pack(fill="x", pady=(4, 4))
        self._widgets["vortex_collection_fields"] = collection_fields
        profile_row = ttk.Frame(collection_fields)
        profile_row.pack(fill="x", pady=3)
        self._label(profile_row, "collection_vortex_profile_source", width=25).pack(side="left", anchor="w")
        self.target_vortex_profile_combo = ttk.Combobox(
            profile_row, textvariable=self.target_vortex_profile_var, state="readonly", width=48,
        )
        self.target_vortex_profile_combo.pack(side="left", fill="x", expand=True)
        self._entry_row(collection_fields, "collection_new_name", self.new_collection_name_var)

        profile_fields = ttk.LabelFrame(vortex_frame, text=self._t("collection_target_vortex_profile_fields"), padding=6)
        profile_fields.pack(fill="x", pady=(4, 4))
        self._widgets["vortex_profile_fields"] = profile_fields
        self._entry_row(profile_fields, "collection_import_profile_name", self.new_vortex_profile_name_var)
        profile_note = self._label(profile_fields, "collection_vortex_profile_target_note", wraplength=1050, justify="left")
        profile_note.pack(fill="x", pady=(4, 0))
        self._widgets["profile_note"] = profile_note
        self._build_collection_matching_editor(self.import_page, "import")


    def _build_selection_group(self, parent: Any) -> None:
        """Build Export Data Selection like Profile Transfer: two vertical groups."""
        group = ttk.LabelFrame(parent, text=self._t("collection_select_data_group"), padding=8)
        group.pack(fill="x", pady=(0, 8))
        for col, (group_key, keys) in enumerate(SELECTION_UI_GROUPS):
            child = ttk.LabelFrame(
                group,
                text=self._t("metadata_group" if group_key == "metadata" else "profile_rules_group"),
                padding=8,
            )
            child.grid(row=0, column=col, sticky="nsew", padx=(0, 8) if col == 0 else (0, 0))
            self.selection_groups[group_key] = child
            group.columnconfigure(col, weight=1)
            row_index = 0
            for key in keys:
                holder = ttk.Frame(child)
                holder.pack(fill="x", anchor="w", pady=1)
                check = self._checkbutton(holder, f"check_{key}", self.selection_vars[key])
                check.pack(anchor="w")
                self.selection_checkboxes[key] = check
                if key == "fomod":
                    archive_check = self._checkbutton(
                        holder, "check_fomod_archive_verification",
                        self.selection_vars["fomod_archive_check"],
                    )
                    archive_check.pack(anchor="w", padx=(22, 0), pady=(0, 3))
                    self.selection_checkboxes["fomod_archive_check"] = archive_check
                row_index += 1

        mod_files_group = ttk.LabelFrame(group, text=self._t("mod_files_group"), padding=8)
        mod_files_group.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.export_mod_files_check = self._checkbutton(
            mod_files_group, "collection_export_include_mod_files", self.export_include_mod_files_var,
            command=self._on_export_mod_files_toggled,
        )
        self.export_mod_files_check.pack(anchor="w")
        self._label(
            mod_files_group, "local_mod_files_legal_notice",
            wraplength=900, justify="left", foreground="#555555",
        ).pack(anchor="w", padx=(2, 0), pady=(4, 2))

        # Keep the main export destination directly above the optional
        # installed-mod archive destination so both related files are grouped.
        export_output_row = ttk.Frame(mod_files_group)
        export_output_row.pack(fill="x", pady=(6, 2))
        self._label(export_output_row, "collection_export_output_path", width=25).pack(
            side="left", anchor="w",
        )
        self.export_output_entry = ttk.Entry(
            export_output_row, textvariable=self.export_output_path_var, width=48,
        )
        self.export_output_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._button(export_output_row, "browse", self._browse_export_output).pack(side="left")

        archive_row = ttk.Frame(mod_files_group)
        archive_row.pack(fill="x", pady=(2, 4))
        self._label(archive_row, "collection_export_mod_files_archive", width=25).pack(side="left", anchor="w")
        self.export_mod_files_archive_entry = ttk.Entry(
            archive_row, textvariable=self.export_mod_files_archive_path_var, width=48,
        )
        self.export_mod_files_archive_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.export_mod_files_archive_button = self._button(
            archive_row, "browse", self._browse_export_mod_files_archive,
        )
        self.export_mod_files_archive_button.pack(side="left")

        format_group = ttk.LabelFrame(
            group, text=self._t("collection_export_format_group"), padding=8,
        )
        format_group.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        format_row = ttk.Frame(format_group)
        format_row.pack(fill="x", pady=(0, 2))
        self._label(format_row, "collection_export_format", width=25).pack(side="left", anchor="w")
        self.export_format_combo = ttk.Combobox(
            format_row, textvariable=self.export_format_display_var, state="readonly", width=68,
        )
        self.export_format_combo.pack(side="left", fill="x", expand=True)
        self.export_format_combo.bind("<<ComboboxSelected>>", self._on_export_format_changed)
        self._sync_export_format_choices()
        format_note = self._label(
            format_group, "collection_export_format_note", wraplength=1050, justify="left",
        )
        format_note.pack(fill="x", pady=(2, 0))
        self._widgets["export_format_note"] = format_note
        self._sync_export_mod_files_controls()

    def _build_import_selection_group(self, parent: Any) -> None:
        """Build Import Data Selection with the same grouping as Profile Transfer."""
        group = ttk.LabelFrame(parent, text=self._t("collection_import_selection_group"), padding=8)
        group.pack(fill="x", pady=(0, 8))
        for col, (group_key, keys) in enumerate(SELECTION_UI_GROUPS):
            child = ttk.LabelFrame(
                group,
                text=self._t("metadata_group" if group_key == "metadata" else "profile_rules_group"),
                padding=8,
            )
            child.grid(row=0, column=col, sticky="nsew", padx=(0, 8) if col == 0 else (0, 0))
            self.import_selection_groups[group_key] = child
            group.columnconfigure(col, weight=1)
            for key in keys:
                holder = ttk.Frame(child)
                holder.pack(fill="x", anchor="w", pady=1)
                check = self._checkbutton(holder, f"check_{key}", self.import_selection_vars[key])
                check.pack(anchor="w")
                self.import_selection_checkboxes[key] = check
                if key == "mod_rules" and group_key == "profile_rules":
                    dependency_check = self._checkbutton(
                        holder, "check_requires_recommends",
                        self.import_selection_vars["requires_recommends"],
                    )
                    dependency_check.pack(anchor="w", padx=(22, 0), pady=1)
                    self.import_selection_checkboxes["requires_recommends"] = dependency_check

        mod_files_group = ttk.LabelFrame(group, text=self._t("mod_files_group"), padding=8)
        mod_files_group.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.import_mod_files_check = self._checkbutton(
            mod_files_group, "collection_import_include_mod_files", self.include_mod_files_var,
        )
        self.import_mod_files_check.pack(anchor="w")
        self._label(
            mod_files_group, "local_mod_files_legal_notice",
            wraplength=900, justify="left", foreground="#555555",
        ).pack(anchor="w", padx=(2, 0), pady=(4, 2))
        self.import_auto_root_injector_check = self._checkbutton(
            mod_files_group, "check_auto_root_injector", self.auto_root_injector_var,
        )
        self.import_auto_root_injector_check.pack(anchor="w", padx=(22, 0), pady=(2, 0))

    def _build_collection_matching_editor(self, parent: Any, panel_key: str) -> None:
        """Place an independent Collections matching editor above the run/progress row."""
        matching_frame = ttk.LabelFrame(
            parent, text=self._t("collection_matching_group"), padding=8,
        )
        matching_frame.pack(fill="x", pady=(0, 8), anchor="n")
        self.matching_frames[panel_key] = matching_frame
        scope_note = self._label(
            matching_frame, "collection_matching_note", wraplength=1050, justify="left",
        )
        scope_note.pack(anchor="w", padx=4, pady=(0, 4))
        self._widgets[f"collection_matching_scope_note_{panel_key}"] = scope_note
        logic_note = self._label(
            matching_frame, "transfer_matching_note", wraplength=1050, justify="left",
        )
        logic_note.pack(anchor="w", padx=4, pady=(0, 6))
        container = ttk.Frame(matching_frame)
        container.pack(fill="x", expand=True)
        self.matching_rows_containers[panel_key] = container
        add_button = self._button(
            matching_frame, "transfer_matching_add_row", self._add_collection_matching_row,
        )
        add_button.pack(anchor="w", padx=4, pady=(5, 0))
        self.matching_add_row_buttons[panel_key] = add_button
        # Keep the older singular attributes as aliases for any integrations
        # that inspect the original Collections UI structure.
        if panel_key == "export":
            self.matching_rows_container = container
            self.collection_matching_add_row_button = add_button
        self._widgets[f"collection_matching_frame_{panel_key}"] = matching_frame

    def _sync_export_separator_cleaner_option(self, *_args: Any) -> None:
        checkbox = self.selection_checkboxes.get("clean_all_separators")
        if checkbox is None:
            return
        requirement_separators = bool(self.selection_vars["requires_separators"].get())
        if requirement_separators:
            self.selection_vars["clean_all_separators"].set(False)
        checkbox.configure(state="disabled" if requirement_separators else "normal")

    def _sync_import_separator_cleaner_option(self, *_args: Any) -> None:
        checkbox = self.import_selection_checkboxes.get("clean_all_separators")
        if checkbox is None:
            return
        requirement_separators = bool(self.import_selection_vars["requires_separators"].get())
        target_is_mo2 = self.import_target_var.get() == "mo2"
        enabled = target_is_mo2 and not requirement_separators
        if not enabled:
            self.import_selection_vars["clean_all_separators"].set(False)
        checkbox.configure(state="normal" if enabled else "disabled")

    def _sync_fomod_archive_check_option(self, *_args: Any) -> None:
        """Expose archive verification only for a Vortex source with FOMOD metadata."""
        checkbox = self.selection_checkboxes.get("fomod_archive_check")
        if checkbox is None:
            return
        source_is_vortex = self.source_type_var.get() in {"vortex_profile", "vortex_collection"}
        enabled = source_is_vortex and bool(self.selection_vars["fomod"].get())
        if not enabled:
            self.selection_vars["fomod_archive_check"].set(False)
        checkbox.configure(state="normal" if enabled else "disabled")

    def _sync_requires_recommends_option(self) -> None:
        """Native Vortex requirement rules apply only when creating a Vortex profile."""
        checkbox = self.import_selection_checkboxes.get("requires_recommends")
        if checkbox is None:
            return
        enabled = self.import_target_var.get() == "vortex_profile"
        if not enabled:
            self.import_selection_vars["requires_recommends"].set(False)
        checkbox.configure(state="normal" if enabled else "disabled")

    def _update_profile_only_export_options(self) -> None:
        """Disable file categories that a native Collection does not own."""
        profile_source = self.source_type_var.get() in {"vortex_profile", "mo2_profile"}
        for key in ("plugin_order", "loot_userlist", "save_games", "game_settings"):
            checkbox = self.selection_checkboxes.get(key)
            if checkbox is not None:
                checkbox.configure(state="normal" if profile_source else "disabled")
        self._sync_fomod_archive_check_option()

    def _update_profile_only_import_options(self) -> None:
        """Disable profile-only fields when importing a native Vortex Collection."""
        profile_target = self.import_target_var.get() != "vortex_collection"
        self._sync_import_separator_cleaner_option()
        self._sync_requires_recommends_option()
        for key in ("plugin_order", "loot_userlist", "save_games", "game_settings"):
            checkbox = self.import_selection_checkboxes.get(key)
            if checkbox is not None:
                checkbox.configure(state="normal" if profile_target else "disabled")

    def _apply_language(self) -> None:
        for widget, key in self._translated:
            try:
                widget.configure(text=self._t(key))
            except tk.TclError:
                continue
        try:
            self.workflow.tab(self.export_page, text=self._t("collection_export_tab"))
            self.workflow.tab(self.import_page, text=self._t("collection_create_tab"))
        except tk.TclError:
            pass
        for group_key, group in self.selection_groups.items():
            group.configure(text=self._t("metadata_group" if group_key == "metadata" else "profile_rules_group"))
        for group_key, group in self.import_selection_groups.items():
            group.configure(text=self._t("metadata_group" if group_key == "metadata" else "profile_rules_group"))
        for key, check in self.selection_checkboxes.items():
            translation_key = "check_fomod_archive_verification" if key == "fomod_archive_check" else f"check_{key}"
            check.configure(text=self._t(translation_key))
        for key, check in self.import_selection_checkboxes.items():
            check.configure(text=self._t(f"check_{key}"))
        if hasattr(self, "source_type_combo"):
            self._sync_choice_display(self.source_type_var, self.source_type_display_var,
                                      self._SOURCE_CHOICES, self.source_type_combo)
            self._sync_choice_display(self.import_target_var, self.import_target_display_var,
                                      self._IMPORT_TARGET_CHOICES, self.import_target_combo)
        if hasattr(self, "export_format_combo"):
            self._sync_export_format_choices()
        if hasattr(self, "export_mod_files_archive_entry"):
            self._sync_export_mod_files_controls()
        for key, title_key in (("vortex_source_group", "collection_vortex_source_group"),
                               ("mo2_source_group", "collection_mo2_source_group"),
                               ("import_mo2_frame", "collection_mo2_target_group"),
                               ("import_vortex_frame", "collection_target_vortex_group"),
                               ("source_access_group", "collection_access_method"),
                               ("target_access_group", "collection_access_method"),
                               ("vortex_collection_fields", "collection_target_vortex_collection_fields"),
                               ("vortex_profile_fields", "collection_target_vortex_profile_fields")):
            widget = self._widgets.get(key)
            if widget is not None:
                widget.configure(text=self._t(title_key))
        for matching_frame in self.matching_frames.values():
            matching_frame.configure(text=self._t("collection_matching_group"))
        self._render_collection_matching_rows()
        self._on_workflow_tab_changed()

    def apply_language(self) -> None:
        self._apply_language()

    def set_responsive_width(self, width: int) -> None:
        for key in ("intro", "source_status", "profile_note",
                    "collection_matching_scope_note_export", "collection_matching_scope_note_import"):
            widget = self._widgets.get(key)
            if widget is not None:
                try:
                    widget.configure(wraplength=max(340, int(width) - 30))
                except tk.TclError:
                    pass
        self._fit_workflow_to_selected_page()

    def _on_main_tab_changed(self, _event: Any = None) -> None:
        """Reload Collection-specific matching rules when returning to this category."""
        notebook = getattr(self.app, "main_notebook", None)
        collection_page = getattr(self.app, "collection_page", None)
        if notebook is None or collection_page is None:
            return
        try:
            selected_page = notebook.select()
        except tk.TclError:
            return
        if selected_page == str(collection_page):
            self._refresh_collections_matching_rows()
            self._render_collection_matching_rows()

    def _fit_workflow_to_selected_page(self) -> None:
        """Remove unused vertical space by sizing the notebook to its active page."""
        if not hasattr(self, "workflow") or not hasattr(self, "export_page"):
            return
        try:
            selected = self.workflow.select()
            page = self.export_page if selected == str(self.export_page) else self.import_page
            page.update_idletasks()
            requested_height = max(1, int(page.winfo_reqheight()))
            self.workflow.configure(height=requested_height)
            self.workflow.update_idletasks()
            if hasattr(self, "content_canvas"):
                scroll_region = self.content_canvas.bbox("all")
                if scroll_region:
                    self.content_canvas.configure(scrollregion=scroll_region)
        except (tk.TclError, AttributeError, TypeError, ValueError):
            # Layout adjustment must never interfere with a transfer operation
            # or prevent the panel from opening on a partially initialized UI.
            return

    def _on_workflow_tab_changed(self, _event: Any = None) -> None:
        if not hasattr(self, "run_button"):
            return
        try:
            selected = self.workflow.select()
        except tk.TclError:
            selected = str(self.export_page)
        exporting = selected == str(self.export_page)
        if not self.run_button.winfo_manager():
            self.run_button.pack(side="right")
        self.run_button.configure(text=self._t("collection_export_run" if exporting else "collection_import_run"))
        # Both pages display the same Collections-owned rules. Reload when
        # switching pages so changes made by another editor/session are visible.
        self._refresh_collections_matching_rows()
        self._render_collection_matching_rows()
        if not exporting:
            self._refresh_import_bundle_choices()
        self._fit_workflow_to_selected_page()

    def _on_source_type_changed(self, _event: Any = None) -> None:
        self.source_type_var.set(self._token_from_display(
            self.source_type_display_var.get(), self._SOURCE_CHOICES, self.source_type_var.get()))
        mode = self.source_type_var.get()
        for rows in self._source_mode_rows.values():
            for row in rows:
                row.pack_forget()
        vortex_mode = mode in {"vortex_profile", "vortex_collection"}
        self._widgets["vortex_source_group"].pack(fill="x", pady=(6, 4)) if vortex_mode else self._widgets["vortex_source_group"].pack_forget()
        for row in self._source_mode_rows.get(mode, []):
            row.pack(fill="x", pady=3)
        self._update_profile_only_export_options()
        if mode == "mo2_profile":
            self._refresh_mo2_source(quiet=True)
        elif self.source_state is None:
            self.source_status_var.set(self._t("collection_source_status_hint"))
        else:
            self._refresh_vortex_source_choices()
        self._fit_workflow_to_selected_page()

    def _on_import_target_changed(self, _event: Any = None) -> None:
        self.import_target_var.set(self._token_from_display(
            self.import_target_display_var.get(), self._IMPORT_TARGET_CHOICES, self.import_target_var.get()))
        target = self.import_target_var.get()
        if target == "mo2":
            self._widgets["import_vortex_frame"].pack_forget()
            self._widgets["import_mo2_frame"].pack(fill="x", pady=4)
            self.import_mod_files_check.configure(state="normal")
            self._refresh_target_mo2_path()
            self._sync_auto_root_injector_state()
            self._update_profile_only_import_options()
            self._fit_workflow_to_selected_page()
            return

        self._widgets["import_mo2_frame"].pack_forget()
        self._widgets["import_vortex_frame"].pack(fill="x", pady=4)
        if target == "vortex_profile":
            self._widgets["vortex_collection_fields"].pack_forget()
            self._widgets["vortex_profile_fields"].pack(fill="x", pady=(4, 4))
            self.import_mod_files_check.configure(state="normal")
        else:
            self._widgets["vortex_profile_fields"].pack_forget()
            self._widgets["vortex_collection_fields"].pack(fill="x", pady=(4, 4))
            # A sidecar can become Vortex's native `bundled/<name>` collection
            # layout for external mods without Nexus IDs or local download rows.
            self.import_mod_files_check.configure(state="normal")
        shared = str(getattr(self.app, "shared_vortex_user_data_path", "") or "")
        if shared and not self.target_vortex_user_data_var.get().strip():
            self.target_vortex_user_data_var.set(shared)
        self._refresh_target_vortex_profiles()
        self._sync_auto_root_injector_state()
        self._update_profile_only_import_options()
        self._fit_workflow_to_selected_page()

    def _sync_auto_root_injector_state(self, *_args: Any) -> None:
        """Match Profile Transfer: Root Injector is available only with mod files."""
        if not hasattr(self, "import_auto_root_injector_check"):
            return
        target = self.import_target_var.get()
        enabled = bool(self.include_mod_files_var.get()) and target in {"mo2", "vortex_profile"}
        self.import_auto_root_injector_check.configure(state="normal" if enabled else "disabled")

    def _refresh_target_mo2_path(self) -> None:
        current = self.target_mo2_var.get().strip().strip('"')
        try:
            self.target_mo2_var.set(str(resolve_mo2_instance(current)))
        except (OSError, RuntimeError, ValueError):
            detected = self._find_existing_mo2_instance()
            if detected:
                self.target_mo2_var.set(detected)

    def _collection_vortex_executable(self) -> str:
        """Reuse the executable selected/detected by Profile Transfer when possible."""
        transfer_panel = getattr(self.app, "transfer_panel", None)
        if transfer_panel is not None:
            try:
                transfer_panel._auto_detect_vortex_executable()
                variable = getattr(transfer_panel, "vortex_executable_var", None)
                value = str(variable.get() if variable is not None else "").strip().strip('"')
                if value:
                    return value
            except (AttributeError, OSError, RuntimeError, ValueError, tk.TclError):
                pass
        try:
            return str(discover_vortex_executable())
        except (FileNotFoundError, OSError, RuntimeError, ValueError):
            return ""

    def _on_source_vortex_instance_selected(self, _event: Any = None) -> None:
        try:
            number = int(self.source_vortex_instance_var.get())
            selected = _collection_vortex_instance_user_data_path(
                number, self.source_path_var.get(), self._collection_vortex_executable(),
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            messagebox.showwarning(self._t("collection_error_title"), str(exc), parent=self)
            self.source_vortex_instance_var.set(str(_collection_infer_vortex_instance_number(self.source_path_var.get())))
            return
        self.source_path_var.set(str(selected))
        self.source_state = None
        self.source_root = None
        self.source_kind = ""
        self.source_status_var.set(f"Vortex Instance{number} selected: {selected}")
        if selected.is_dir() and self.source_type_var.get() in {"vortex_profile", "vortex_collection"}:
            self._scan_source()

    def _on_target_vortex_instance_selected(self, _event: Any = None) -> None:
        try:
            number = int(self.target_vortex_instance_var.get())
            selected = _collection_vortex_instance_user_data_path(
                number, self.target_vortex_user_data_var.get(), self._collection_vortex_executable(),
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            messagebox.showwarning(self._t("collection_error_title"), str(exc), parent=self)
            self.target_vortex_instance_var.set(
                str(_collection_infer_vortex_instance_number(self.target_vortex_user_data_var.get()))
            )
            return
        self.target_vortex_user_data_var.set(str(selected))
        self._target_vortex_state = None
        self._target_vortex_games = {}
        self._target_vortex_profiles = {}
        self._target_profile_cache_key = None
        self._target_profile_state_cache_key = None
        self.target_vortex_game_combo.configure(values=[])
        self.target_vortex_profile_combo.configure(values=[])
        self.target_vortex_profile_var.set("")
        self.status_var.set(f"Vortex Instance{number} selected: {selected}")
        if selected.is_dir():
            self._refresh_target_vortex_profiles(force=True)

    def _browse_source_folder(self) -> None:
        current = self.source_path_var.get().strip().strip('"') or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("collection_choose_vortex_folder"), initialdir=current)
        if selected:
            resolved = self.app._remember_vortex_user_data(selected, origin="collection_source")
            self.source_path_var.set(str(resolved or selected))
            self.source_vortex_instance_var.set(
                str(_collection_infer_vortex_instance_number(resolved or selected)),
            )
            self.source_state = None
            self.source_root = None
            self.source_kind = ""
            self.source_status_var.set(self._t("collection_source_status_hint"))

    _EXPORT_FORMAT_CHOICES = {
        "collection": "collection_export_format_collection",
        "profile_data": "collection_export_format_profile_data",
    }

    def _sync_export_format_choices(self) -> None:
        """Refresh localized labels while keeping a stable internal format token."""
        values = [self._t(key) for key in self._EXPORT_FORMAT_CHOICES.values()]
        self.export_format_combo.configure(values=values)
        token = self.export_format_var.get()
        if token not in self._EXPORT_FORMAT_CHOICES:
            token = "collection"
            self.export_format_var.set(token)
        self.export_format_display_var.set(self._t(self._EXPORT_FORMAT_CHOICES[token]))

    def _on_export_format_changed(self, _event: Any = None) -> None:
        display = self.export_format_display_var.get()
        token = next(
            (name for name, key in self._EXPORT_FORMAT_CHOICES.items() if display == self._t(key)),
            self.export_format_var.get(),
        )
        if token not in self._EXPORT_FORMAT_CHOICES:
            token = "collection"
        self.export_format_var.set(token)
        current = Path(self.export_output_path_var.get().strip().strip('"') or _default_collection_export_path(self.collections_directory))
        expected_suffix = ".json" if token == "profile_data" else ".mvtb"
        if current.suffix.casefold() != expected_suffix:
            self.export_output_path_var.set(str(current.with_suffix(expected_suffix)))

    def _suggest_export_mod_files_archive_path(self) -> Path:
        output_value = self.export_output_path_var.get().strip().strip('"')
        output = Path(output_value) if output_value else _default_collection_export_path(self.collections_directory)
        return output.with_name(f"{output.stem}.mods.zip")

    def _on_export_mod_files_toggled(self) -> None:
        """Fill the archive path automatically when installed files are enabled."""
        if self.export_include_mod_files_var.get() and not self.export_mod_files_archive_path_var.get().strip():
            # The archive destination is already shown in the export form. Use
            # the matching default name instead of opening a second file dialog
            # just because the user enabled the checkbox.
            self.export_mod_files_archive_path_var.set(str(self._suggest_export_mod_files_archive_path()))
        self._sync_export_mod_files_controls()

    def _sync_export_mod_files_controls(self) -> None:
        state = "normal" if self.export_include_mod_files_var.get() else "disabled"
        for widget_name in ("export_mod_files_archive_entry", "export_mod_files_archive_button"):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                try:
                    widget.configure(state=state)
                except tk.TclError:
                    pass

    def _browse_export_mod_files_archive(self) -> None:
        current = self.export_mod_files_archive_path_var.get().strip().strip('"')
        suggested = Path(current) if current else self._suggest_export_mod_files_archive_path()
        try:
            suggested.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        selected = filedialog.asksaveasfilename(
            title=self._t("collection_choose_mod_files_archive"),
            defaultextension=".zip",
            initialdir=str(suggested.parent if suggested.parent.is_dir() else self.collections_directory),
            initialfile=suggested.name,
            filetypes=[("Compressed mod files", "*.zip"), ("ZIP files", "*.zip"), ("All files", "*.*")],
        )
        if not selected:
            return
        archive_path = Path(selected)
        if archive_path.suffix.casefold() != ".zip":
            archive_path = archive_path.with_suffix(".zip")
        output_value = self.export_output_path_var.get().strip().strip('"')
        if output_value and os.path.normcase(os.path.abspath(str(archive_path))) == os.path.normcase(os.path.abspath(output_value)):
            messagebox.showwarning(
                self._t("collection_error_title"),
                self._t("collection_export_archive_must_be_separate"),
                parent=self,
            )
            return
        self.export_mod_files_archive_path_var.set(str(archive_path))
        self._sync_export_mod_files_controls()

    def _browse_export_output(self) -> None:
        try:
            self.collections_directory.mkdir(parents=True, exist_ok=True)
            initial_dir = self.collections_directory
        except OSError:
            initial_dir = Path.home()
        token = self.export_format_var.get()
        suffix = ".json" if token == "profile_data" else ".mvtb"
        current = Path(self.export_output_path_var.get() or _default_collection_export_path(self.collections_directory))
        if current.suffix.casefold() != suffix:
            current = current.with_suffix(suffix)
        if token == "profile_data":
            filetypes = [("Readable Profile Data JSON", "*.json"), ("All files", "*.*")]
            title_key = "collection_choose_profile_data_json"
        else:
            filetypes = [("MVTB Collection package", "*.mvtb"), ("All files", "*.*")]
            title_key = "collection_choose_collection_bundle"
        selected = filedialog.asksaveasfilename(
            title=self._t(title_key), defaultextension=suffix,
            filetypes=filetypes, initialdir=str(initial_dir),
            initialfile=current.name or f"Collection_Export{suffix}",
        )
        if selected:
            chosen = Path(selected)
            if chosen.suffix.casefold() != suffix:
                chosen = chosen.with_suffix(suffix)
            self.export_output_path_var.set(str(chosen))

    def _refresh_import_bundle_choices(self) -> None:
        """Show packages already stored in the project Collections folder."""
        try:
            self.collections_directory.mkdir(parents=True, exist_ok=True)
            paths = sorted(
                [*self.collections_directory.glob("*.mvtb"),
                 *(path for path in self.collections_directory.glob("*.json") if is_mvtb_json_container(path))],
                key=lambda item: item.stat().st_mtime, reverse=True,
            )
        except OSError:
            paths = []
        self.available_import_bundles = {path.name: str(path.resolve()) for path in paths}
        if hasattr(self, "import_bundle_combo"):
            self.import_bundle_combo.configure(values=list(self.available_import_bundles.values()))
            current = self.profile_data_path_var.get().strip()
            if current not in self.available_import_bundles.values():
                self.profile_data_path_var.set(next(iter(self.available_import_bundles.values()), ""))
            self._on_import_bundle_selected()

    def _on_import_bundle_selected(self, _event: Any = None) -> None:
        value = self.profile_data_path_var.get().strip()
        if value and Path(value).is_file():
            sidecar = collection_mod_archive_for_bundle(value)
            self.mod_files_archive_path_var.set(str(sidecar) if sidecar.is_file() else "")
            suggested = Path(value).stem.replace("_", " ")
            if not self.new_collection_name_var.get().strip():
                self.new_collection_name_var.set(suggested)
            if self.new_vortex_profile_name_var.get() in {"", "Imported_Profile"}:
                self.new_vortex_profile_name_var.set(suggested.replace(" ", "_"))

    def _selected_target_game_id(self) -> str:
        selected = self.target_vortex_game_var.get().strip()
        return self._target_vortex_games.get(selected, selected)

    def _populate_target_profiles_for_game(self, current_profile: str = "") -> bool:
        """Update the profile chooser from the already-read target Vortex state."""
        state = self._target_vortex_state
        if not isinstance(state, dict):
            return False
        raw = self.target_vortex_user_data_var.get().strip().strip('"')
        try:
            root_key = str(resolve_vortex_user_data_folder(Path(raw).expanduser())) if raw else ""
        except (OSError, RuntimeError, ValueError):
            return False
        state_key = (root_key, self.target_vortex_read_method_var.get().strip() or "direct_db")
        if self._target_profile_state_cache_key != state_key:
            return False
        game_id = self._selected_target_game_id()
        options, selected_label = _target_vortex_profile_options(state, game_id, current_profile)
        self._target_vortex_profiles = options
        self.target_vortex_profile_combo.configure(values=list(options))
        self.target_vortex_profile_var.set(selected_label)
        raw = self.target_vortex_user_data_var.get().strip().strip('"')
        try:
            root = str(resolve_vortex_user_data_folder(Path(raw).expanduser()))
        except (OSError, RuntimeError, ValueError):
            root = ""
        method = self.target_vortex_read_method_var.get()
        self._target_profile_cache_key = (root, game_id.casefold(), method)
        return bool(options)

    def _on_source_read_method_changed(self) -> None:
        """Rescan the selected Vortex source after changing its read method."""
        self.source_state = None
        self.source_root = None
        if self.source_type_var.get() in {"vortex_profile", "vortex_collection"}:
            if self.source_path_var.get().strip():
                self._scan_source()

    def _on_target_vortex_game_changed(self, _event: Any = None) -> None:
        current_profile = self.target_vortex_profile_var.get()
        raw = self.target_vortex_user_data_var.get().strip().strip('"')
        try:
            root_key = str(resolve_vortex_user_data_folder(Path(raw).expanduser())) if raw else ""
        except (OSError, RuntimeError, ValueError):
            root_key = ""
        state_key = (root_key, self.target_vortex_read_method_var.get().strip() or "direct_db")
        if self._target_vortex_state is not None and self._target_profile_state_cache_key == state_key:
            found = self._populate_target_profiles_for_game(current_profile)
            if not found and self.import_target_var.get() == "vortex_collection":
                self.status_var.set(self._t("collection_profiles_none_found"))
        else:
            self._refresh_target_vortex_profiles(force=True)

    def _on_target_read_method_changed(self) -> None:
        self._target_profile_state_cache_key = None
        self._target_vortex_state = None
        self._target_profile_cache_key = None
        self._target_vortex_profiles = {}
        self.target_vortex_profile_combo.configure(values=[])
        self.target_vortex_profile_var.set("")
        self._refresh_target_vortex_profiles(force=True)

    def _refresh_target_vortex_profiles(self, *, show_errors: bool = False, force: bool = False) -> bool:
        """Read target game/profile selectors using the chosen Vortex data source."""
        raw = self.target_vortex_user_data_var.get().strip().strip('"')
        if not raw:
            self._target_vortex_profiles = {}
            self._target_vortex_games = {}
            self._target_vortex_state = None
            self._target_profile_cache_key = None
            self._target_profile_state_cache_key = None
            self.target_vortex_game_combo.configure(values=[])
            self.target_vortex_profile_combo.configure(values=[])
            self.target_vortex_profile_var.set("")
            if show_errors:
                messagebox.showwarning(self._t("collection_error_title"),
                                       _tr_source("Enter the Vortex user-data folder first."))
            return False
        try:
            selected_root = resolve_vortex_user_data_folder(Path(raw).expanduser())
            if not is_vortex_user_data_folder(selected_root):
                raise ValueError(
                    _tr_source("The selected folder is not a recognized Vortex user-data folder. Select the folder that contains state.v2.")
                )
        except (OSError, RuntimeError, ValueError) as exc:
            self._target_vortex_profiles = {}
            self._target_vortex_games = {}
            self._target_vortex_state = None
            self._target_profile_cache_key = None
            self._target_profile_state_cache_key = None
            self.target_vortex_game_combo.configure(values=[])
            self.target_vortex_profile_combo.configure(values=[])
            self.target_vortex_profile_var.set("")
            if show_errors:
                messagebox.showwarning(
                    self._t("collection_error_title"),
                    _tr_source("Could not load Vortex profiles from the selected user-data folder:\n\n{error}", error=exc),
                )
            return False

        method = self.target_vortex_read_method_var.get().strip() or "direct_db"
        state_key = (str(selected_root), method)
        if not force and self._target_profile_state_cache_key == state_key and self._target_vortex_state is not None:
            return self._populate_target_profiles_for_game(self.target_vortex_profile_var.get())
        if self._target_profile_refresh_running:
            if show_errors:
                self.status_var.set(self._t("collection_profiles_already_loading"))
            return False

        self._target_profile_refresh_generation += 1
        generation = self._target_profile_refresh_generation
        self._target_profile_refresh_running = True
        self._target_profile_refresh_key = state_key
        current_game = self._selected_target_game_id()
        current_profile = self.target_vortex_profile_var.get().strip()
        self.target_profile_refresh_button.configure(state="disabled")
        self.status_var.set(self._t("collection_profiles_loading"))

        def start_reader(approved_managers: list[str] | None) -> None:
            if approved_managers is None:
                self._target_profile_refresh_running = False
                self.target_profile_refresh_button.configure(state="normal")
                return
            threading.Thread(
                target=self._target_vortex_profiles_worker,
                args=(generation, state_key, str(selected_root), method,
                      current_game, current_profile, show_errors, tuple(approved_managers)),
                daemon=True,
            ).start()

        if method == "direct_db":
            self._request_manager_preflight(("Vortex",), start_reader)
        else:
            start_reader([])
        return True

    def _target_vortex_profiles_worker(
        self, generation: int, state_key: tuple[str, str], selected_root: str,
        access_method: str, current_game: str, current_profile: str, show_errors: bool,
        manager_names_to_close: tuple[str, ...] = (),
    ) -> None:
        """Read state.v2 or a JSON snapshot off the UI thread."""
        lower_current_thread_priority()
        logger = logging.getLogger("mvtb.collection.target")
        try:
            if manager_names_to_close:
                remaining = close_running_mod_managers(
                    manager_names=manager_names_to_close, timeout=25.0, poll_interval=0.5,
                )
                if remaining:
                    raise RuntimeError(
                        _tr_source("Vortex did not close completely. Exit Vortex from its system-tray menu and refresh again.")
                    )
            snapshot_fallback = False
            with _VORTEX_STATE_ACCESS_LOCK:
                try:
                    state, root, kind = load_collection_state(
                        selected_root, access_method, logger, scan_only=True,
                    )
                except Exception as live_error:
                    if _tr_source("Vortex did not close completely. Exit Vortex from its system-tray menu and refresh again.").casefold() in str(live_error).casefold():
                        raise
                    if access_method != "direct_db":
                        raise
                    try:
                        state, root, kind = load_collection_state(
                            selected_root, "json_snapshot", logger, scan_only=True,
                        )
                        snapshot_fallback = True
                        logger.warning(
                            "Live Vortex database could not be read; using the latest saved JSON snapshot: %s",
                            live_error,
                        )
                    except Exception as snapshot_error:
                        raise RuntimeError(
                            _tr_source("Live Vortex data could not be read: {error}\nNo usable saved Vortex snapshot was found: {snapshot_error}", error=live_error, snapshot_error=snapshot_error)
                        ) from snapshot_error
            normalized_root = root or Path(selected_root)
            games = _target_vortex_game_options(state, current_game)
            selected_game = next((label for label, game_id in games.items()
                                  if game_id.casefold() == current_game.casefold()), next(iter(games), ""))
            game_id = games.get(selected_game, current_game)
            options, selected_label = _target_vortex_profile_options(
                state, game_id, current_profile,
            )
            detected = _configured_vortex_downloads(state, Path(normalized_root))
            self.messages.put((
                "target-profiles-done", generation, state_key, str(normalized_root),
                state, kind, games, selected_game, options, selected_label,
                str(detected) if detected else "", snapshot_fallback, show_errors,
            ))
        except Exception as exc:
            self.messages.put((
                "target-profiles-error", generation, state_key, str(exc), show_errors,
            ))

    def _handle_target_profiles_done(self, message: tuple[Any, ...]) -> None:
        (
            _kind, generation, state_key, normalized_root, state, read_kind,
            games, selected_game, options, selected_label, downloads,
            snapshot_fallback, show_errors,
        ) = message
        if generation != self._target_profile_refresh_generation:
            return
        self._target_profile_refresh_running = False
        self.target_profile_refresh_button.configure(state="normal")
        current_raw = self.target_vortex_user_data_var.get().strip().strip('"')
        try:
            current_root = str(resolve_vortex_user_data_folder(Path(current_raw).expanduser()))
        except (OSError, RuntimeError, ValueError):
            current_root = ""
        current_method = self.target_vortex_read_method_var.get().strip() or "direct_db"
        if (current_root, current_method) != state_key:
            self.status_var.set(self._t("collection_profiles_stale"))
            return

        current_game = self._selected_target_game_id()
        current_profile = self.target_vortex_profile_var.get().strip()
        self._target_profile_state_cache_key = state_key
        self._target_vortex_state = state
        self._target_vortex_games = dict(games)
        self.target_vortex_game_combo.configure(values=list(games))
        selected_game = next((label for label, game_id in games.items()
                              if game_id.casefold() == current_game.casefold()), selected_game)
        self.target_vortex_game_var.set(selected_game)
        game_id = games.get(selected_game, "")
        options, selected_label = _target_vortex_profile_options(
            state, game_id, current_profile or selected_label,
        )
        self._target_vortex_profiles = options
        self.target_vortex_profile_combo.configure(values=list(options))
        self.target_vortex_profile_var.set(selected_label)
        self._target_profile_cache_key = (normalized_root, game_id.casefold(), current_method)
        self.target_vortex_user_data_var.set(normalized_root)
        self.target_vortex_instance_var.set(
            str(_collection_infer_vortex_instance_number(normalized_root)),
        )
        if downloads:
            self.target_vortex_downloads_var.set(downloads)
        if not options:
            self.status_var.set(self._t("collection_profiles_none_found"))
            if show_errors and self.import_target_var.get() == "vortex_collection":
                messagebox.showwarning(
                    self._t("collection_error_title"),
                    f"{self._t('collection_profiles_none_found')}\nGame ID: {game_id}",
                )
        else:
            self.status_var.set(self._t("collection_profiles_loaded").format(count=len(options)))
        if snapshot_fallback and show_errors:
            messagebox.showwarning(
                self._t("collection_error_title"),
                _tr_source("The live Vortex database could not be read. The profile list was loaded from the latest saved Vortex snapshot and may not include the newest changes. The actual Collection import still uses the live database."),
            )

    def _handle_target_profiles_error(self, message: tuple[Any, ...]) -> None:
        _kind, generation, cache_key, detail, show_errors = message
        if generation != self._target_profile_refresh_generation:
            return
        self._target_profile_refresh_running = False
        self._target_profile_cache_key = None
        self._target_profile_state_cache_key = None
        self._target_vortex_state = None
        self._target_vortex_games = {}
        self._target_vortex_profiles = {}
        self.target_profile_refresh_button.configure(state="normal")
        self.target_vortex_game_combo.configure(values=[])
        self.target_vortex_profile_combo.configure(values=[])
        self.target_vortex_profile_var.set("")
        close_warning = _tr_source(
            "Vortex did not close completely. Exit Vortex from its system-tray menu and refresh again."
        ).casefold()
        needs_close = (
            close_warning in detail.casefold()
            or ("vortex" in detail.casefold() and "still running" in detail.casefold())
            or "vortex is still open" in detail.casefold()
        )
        self.status_var.set(self._t("collection_profiles_failed"))
        if show_errors:
            messagebox.showwarning(
                self._t("collection_error_title"),
                _tr_source("Could not load profiles from the selected user-data folder:\n\n{detail}", detail=detail)
                + ("\n\n" + _tr_source("Close Vortex completely and press Refresh again.") if needs_close else ""),
            )

    @staticmethod
    def _mod_matching_api() -> Any:
        """Return the validated user-settings helpers used by both matching editors."""
        from . import transfer_gui
        return transfer_gui

    def _load_collections_matching_rows(self) -> list[list[str]]:
        """Load the independent Collections matching configuration."""
        api = self._mod_matching_api()
        return api._load_saved_collection_matching_rows()

    def _save_collections_matching_rows(self) -> None:
        """Persist Collection-only matching rows without mutating Profile Transfer."""
        api = self._mod_matching_api()
        normalized = api._normalize_saved_matching_rows(self.matching_rows)
        self.matching_rows = [list(row) for row in normalized]
        api._save_collection_matching_rows(self.matching_rows)

    def _refresh_collections_matching_rows(self) -> None:
        self.matching_rows = self._load_collections_matching_rows()

    def _on_collection_matching_mousewheel(self, _event: Any) -> str:
        """Require deliberate dropdown selection; wheel scrolling must not alter filters."""
        return "break"

    def _render_collection_matching_rows(self) -> None:
        """Render the same Collections-owned AND/OR rules in both workflow pages."""
        if not self.matching_rows_containers:
            return
        api = self._mod_matching_api()
        self.matching_rows = api._normalize_saved_matching_rows(self.matching_rows)
        filter_labels = [self._t(f"matching_filter_{key}") for key in api.MOD_MATCHING_FILTERS]
        all_controls: list[Any] = []

        for panel_key, container in self.matching_rows_containers.items():
            for child in container.winfo_children():
                child.destroy()
            local_controls: list[Any] = []

            for row_index, row_filters in enumerate(self.matching_rows):
                if row_index:
                    ttk.Label(container, text=self._t("transfer_matching_or"),
                              font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=12, pady=(0, 4))
                row_frame = ttk.LabelFrame(
                    container, text=f"{self._t('transfer_matching_row')} {row_index + 1}", padding=5,
                )
                row_frame.pack(fill="x", expand=True, pady=(0, 6))
                strip = ttk.Frame(row_frame)
                strip.pack(fill="x", expand=True)
                canvas = tk.Canvas(strip, height=112, highlightthickness=0, borderwidth=0)
                horizontal = ttk.Scrollbar(strip, orient="horizontal", command=canvas.xview)
                canvas.configure(xscrollcommand=horizontal.set)
                canvas.pack(fill="x", expand=True)
                horizontal.pack(fill="x")
                inner = ttk.Frame(canvas)
                window_id = canvas.create_window((0, 0), window=inner, anchor="nw")
                inner.bind("<Configure>", lambda _event, c=canvas: c.configure(scrollregion=c.bbox("all")))
                canvas.bind("<Configure>", lambda event, c=canvas, w=window_id: c.itemconfigure(w, height=event.height))

                for box_index, filter_key in enumerate(row_filters):
                    if box_index:
                        ttk.Label(inner, text=self._t("transfer_matching_and"),
                                  font=("Segoe UI", 10, "bold")).pack(side="left", padx=5)
                    box = ttk.LabelFrame(inner, text=self._t(f"matching_filter_{filter_key}"), padding=6)
                    box.pack(side="left", fill="y", padx=(2, 6), pady=2)
                    combo = ttk.Combobox(box, state="readonly", width=21, values=filter_labels)
                    combo.current(api.MOD_MATCHING_FILTERS.index(filter_key))
                    combo.pack(fill="x", pady=(0, 5))

                    def on_filter_changed(
                        _event: Any, r=row_index, b=box_index, c=combo, card=box,
                    ) -> None:
                        selected_key = api._matching_filter_key_from_combo_index(c.current())
                        status, current_key = api._apply_matching_filter_selection(
                            self.matching_rows, r, b, selected_key,
                        )
                        if status in {"invalid", "unchanged", "duplicate"}:
                            if current_key in api.MOD_MATCHING_FILTERS:
                                c.current(api.MOD_MATCHING_FILTERS.index(current_key))
                            if status == "duplicate":
                                messagebox.showinfo(
                                    self._t("collection_matching_group"),
                                    self._t("transfer_matching_duplicate_filter"), parent=self,
                                )
                            return
                        card.configure(text=self._t(f"matching_filter_{current_key}"))
                        self._save_collections_matching_rows()
                        self._render_collection_matching_rows()

                    combo.bind("<<ComboboxSelected>>", on_filter_changed)
                    combo.bind("<MouseWheel>", self._on_collection_matching_mousewheel)
                    combo.bind("<Button-4>", self._on_collection_matching_mousewheel)
                    combo.bind("<Button-5>", self._on_collection_matching_mousewheel)
                    remove_box = ttk.Button(
                        box, text=self._t("transfer_matching_remove_box"),
                        command=lambda r=row_index, b=box_index: self._remove_collection_matching_box(r, b),
                        state="normal" if len(row_filters) > 1 else "disabled",
                    )
                    remove_box.pack(anchor="e")
                    local_controls.extend((combo, remove_box))

                add_box = ttk.Button(
                    inner, text=self._t("transfer_matching_add_box"),
                    command=lambda r=row_index: self._add_collection_matching_box(r),
                )
                add_box.pack(side="left", padx=(2, 6), pady=18, anchor="center")
                local_controls.append(add_box)
                if len(self.matching_rows) > 1:
                    remove_row = ttk.Button(
                        row_frame, text=self._t("transfer_matching_remove_row"),
                        command=lambda r=row_index: self._remove_collection_matching_row(r),
                    )
                    remove_row.pack(anchor="e", pady=(3, 0))
                    local_controls.append(remove_row)

            add_button = self.matching_add_row_buttons.get(panel_key)
            if add_button is not None:
                local_controls.append(add_button)
            all_controls.extend(local_controls)

        self._matching_controls = all_controls
        self._fit_workflow_to_selected_page()

    def _add_collection_matching_box(self, row_index: int) -> None:
        if not 0 <= row_index < len(self.matching_rows):
            return
        api = self._mod_matching_api()
        used = set(self.matching_rows[row_index])
        next_filter = next((key for key in api.MOD_MATCHING_FILTERS if key not in used), None)
        if next_filter is None:
            messagebox.showinfo(
                self._t("collection_matching_group"),
                self._t("transfer_matching_all_filters_used"), parent=self,
            )
            return
        self.matching_rows[row_index].append(next_filter)
        self._save_collections_matching_rows()
        self._render_collection_matching_rows()

    def _remove_collection_matching_box(self, row_index: int, box_index: int) -> None:
        if not 0 <= row_index < len(self.matching_rows):
            return
        row = self.matching_rows[row_index]
        if not 0 <= box_index < len(row) or len(row) <= 1:
            return
        row.pop(box_index)
        self._save_collections_matching_rows()
        self._render_collection_matching_rows()

    def _add_collection_matching_row(self) -> None:
        api = self._mod_matching_api()
        self.matching_rows.append([api._next_matching_row_filter(self.matching_rows)])
        self._save_collections_matching_rows()
        self._render_collection_matching_rows()

    def _remove_collection_matching_row(self, row_index: int) -> None:
        if not 0 <= row_index < len(self.matching_rows) or len(self.matching_rows) <= 1:
            return
        self.matching_rows.pop(row_index)
        self._save_collections_matching_rows()
        self._render_collection_matching_rows()

    def _browse_import_bundle(self) -> None:
        try:
            self.collections_directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        initial_dir = self.collections_directory if self.collections_directory.is_dir() else Path.home()
        current = self.profile_data_path_var.get().strip().strip('"')
        if current and Path(current).is_file():
            initial_dir = Path(current).parent
        selected = filedialog.askopenfilename(
            title=self._t("collection_choose_mvtb"),
            initialdir=str(initial_dir),
            filetypes=[("MVTB Collection / Profile Data JSON", "*.mvtb *.json"),
                       ("Readable Profile Data JSON", "*.json"),
                       ("MVTB Collection package", "*.mvtb"),
                       ("Vortex collection.json", "*.json"),
                       ("Vortex Collection archive", "*.zip *.7z"), ("All files", "*.*")],
        )
        if selected:
            self.profile_data_path_var.set(selected)
            self._refresh_import_bundle_choices()
            self.profile_data_path_var.set(selected)
            sidecar = collection_mod_archive_for_bundle(selected)
            self.mod_files_archive_path_var.set(str(sidecar) if sidecar.is_file() else "")
            suggested = Path(selected).stem.replace("_", " ")
            if not self.new_collection_name_var.get().strip():
                self.new_collection_name_var.set(suggested)
            if not self.new_vortex_profile_name_var.get().strip() or self.new_vortex_profile_name_var.get() == "Imported_Profile":
                self.new_vortex_profile_name_var.set(suggested.replace(" ", "_"))

    def _browse_mod_files_archive(self) -> None:
        current = self.mod_files_archive_path_var.get().strip().strip('"')
        selected = filedialog.askopenfilename(
            title=self._t("collection_choose_mod_files_archive"),
            initialdir=str(Path(current).parent) if current else str(self.collections_directory),
            filetypes=[("Compressed mod files", "*.zip"), ("ZIP files", "*.zip"), ("All files", "*.*")],
        )
        if selected:
            self.mod_files_archive_path_var.set(selected)

    def _browse_mo2_source(self) -> None:
        current = self.mo2_source_instance_var.get().strip().strip('"') or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("collection_choose_mo2_instance"), initialdir=current)
        if selected:
            try:
                resolved = resolve_mo2_instance(selected)
                remember_mo2_instance(resolved)
            except (OSError, RuntimeError, ValueError) as exc:
                messagebox.showwarning(self._t("collection_error_title"), str(exc))
                return
            self.mo2_source_instance_var.set(str(resolved))
            self.target_mo2_var.set(str(resolved))
            self._refresh_mo2_source(quiet=False)

    def _browse_mo2_downloads(self) -> None:
        current = self.mo2_downloads_var.get().strip() or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("collection_choose_downloads"), initialdir=current)
        if selected:
            self.mo2_downloads_var.set(selected)

    def _browse_loot_file(self) -> None:
        current = self.mo2_loot_var.get().strip()
        selected = filedialog.askopenfilename(
            title=self._t("collection_choose_loot"), initialdir=str(Path(current).parent) if current else str(Path.home()),
            filetypes=[("LOOT userlist", "userlist.yaml"), ("YAML", "*.yaml"), ("All files", "*.*")],
        )
        if selected:
            self.mo2_loot_var.set(selected)

    def _browse_target_mo2(self) -> None:
        current = self.target_mo2_var.get().strip().strip('"') or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("collection_choose_mo2_instance"), initialdir=current)
        if selected:
            try:
                resolved = resolve_mo2_instance(selected)
                remember_mo2_instance(resolved)
                self.target_mo2_var.set(str(resolved))
            except (OSError, RuntimeError, ValueError) as exc:
                messagebox.showwarning(self._t("collection_error_title"), str(exc))
                return

    def _browse_staging(self) -> None:
        current = self.source_staging_var.get().strip() or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("collection_choose_staging"), initialdir=current)
        if selected:
            self.source_staging_var.set(selected)

    def _browse_target_vortex(self) -> None:
        current = self.target_vortex_user_data_var.get().strip().strip('"') or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("collection_choose_vortex_folder"), initialdir=current)
        if selected:
            resolved = self.app._remember_vortex_user_data(selected, origin="collection_target")
            self.target_vortex_user_data_var.set(str(resolved or selected))
            self.target_vortex_instance_var.set(
                str(_collection_infer_vortex_instance_number(resolved or selected)),
            )
            self._refresh_target_vortex_profiles(force=True)

    def _browse_target_vortex_downloads(self) -> None:
        current = self.target_vortex_downloads_var.get().strip().strip('"') or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("collection_choose_vortex_downloads"), initialdir=current)
        if selected:
            self.target_vortex_downloads_var.set(str(Path(selected).expanduser()))

    def _refresh_mo2_source(self, quiet: bool = False) -> None:
        raw = self.mo2_source_instance_var.get().strip().strip('"')
        if not raw:
            return
        try:
            root = resolve_mo2_instance(raw)
            remember_mo2_instance(root)
            info = inspect_mo2_instance(root)
        except (OSError, RuntimeError, ValueError) as exc:
            if not quiet:
                self.source_status_var.set(str(exc))
            return
        self.mo2_source_instance_var.set(str(root))
        self.target_mo2_var.set(self.target_mo2_var.get().strip() or str(root))
        self.mo2_profile_options = {str(item["name"]): str(item["name"])
                                   for item in info.get("profiles", []) if item.get("name")}
        current = self.mo2_source_profile_var.get()
        self.mo2_source_profile_combo.configure(values=list(self.mo2_profile_options))
        if current not in self.mo2_profile_options:
            self.mo2_source_profile_var.set(next(iter(self.mo2_profile_options), ""))
        game_domain = str(info.get("gameDomain") or "").strip()
        if game_domain:
            self.mo2_source_game_var.set(game_domain)
        if not self.mo2_downloads_var.get().strip():
            downloads = _configured_mo2_downloads(root)
            if downloads:
                self.mo2_downloads_var.set(str(downloads))
        if not self.mo2_loot_var.get().strip():
            mo2_paths = mo2_instance_paths(root)
            loot_candidates = [
                Path(mo2_paths["profiles"]) / self.mo2_source_profile_var.get() / "userlist.yaml",
                Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "LOOT" / "games" / "skyrimse" / "userlist.yaml",
            ]
            loot = next((path for path in loot_candidates if path.is_file()), None)
            if loot:
                self.mo2_loot_var.set(str(loot.resolve()))
        self.source_status_var.set(self._t("collection_mo2_detected_status").format(
            profiles=len(self.mo2_profile_options), root=root,
        ))

    def _scan_source(self) -> None:
        if self.worker_running or self._manager_preflight_pending:
            return
        raw = self.source_path_var.get().strip().strip('"')
        if not raw:
            messagebox.showwarning(self._t("collection_error_title"), self._t("collection_source_required"))
            return
        path = Path(raw).expanduser()
        if path.is_dir():
            resolved = self.app._remember_vortex_user_data(path, origin="collection_source")
            if resolved is not None:
                path = resolved
                self.source_path_var.set(str(path))
            if self.access_method_var.get() == "direct_db":
                self._request_manager_preflight(
                    ("Vortex",),
                    lambda approved: self._start_collection_scan(path, approved),
                )
                return
        self._start_collection_scan(path, [])

    def _start_collection_scan(self, path: Path, approved_managers: list[str] | None) -> None:
        if approved_managers is None:
            return
        self._run_worker(
            "scan-vortex-collections", self._scan_worker, str(path), self.access_method_var.get(),
            manager_names_to_close=approved_managers,
        )

    def _scan_worker(self, context: Any, path: str, method: str) -> dict[str, Any]:
        with _VORTEX_STATE_ACCESS_LOCK:
            state, root, kind = load_collection_state(path, method, context.logger, scan_only=True)
            collections = list_vortex_collections(state)
            persistent = state.get("persistent", {}) if isinstance(state.get("persistent"), dict) else {}
            profiles = persistent.get("profiles", {}) if isinstance(persistent.get("profiles"), dict) else {}
            game_ids = {
                str(collection.get("gameId") or "") for collection in collections
                if collection.get("gameId")
            }
            game_ids.update(
                str(profile.get("gameId")) for profile in profiles.values()
                if isinstance(profile, dict) and profile.get("gameId")
            )
            profiles_by_game = {
                game_id: _find_game_profiles(state, game_id)
                for game_id in sorted(game_ids, key=str.casefold)
            }
            collections_by_game: dict[str, list[dict[str, Any]]] = {
                game_id: [] for game_id in profiles_by_game
            }
            for collection in collections:
                collections_by_game.setdefault(str(collection.get("gameId") or ""), []).append(collection)
        return {
            "state": state, "root": root, "kind": kind, "collections": collections,
            "profiles": profiles_by_game, "collectionsByGame": collections_by_game,
        }

    def _scan_worker_result(self, result: dict[str, Any]) -> None:
        self.source_state = result["state"]
        self.source_root = result["root"]
        self.source_kind = result["kind"]
        if self.source_root is None:
            scanner = (result["state"].get("_scanner") if isinstance(result["state"], dict) else None) or {}
            raw_root = scanner.get("vortex_user_data") if isinstance(scanner, dict) else None
            if raw_root and Path(str(raw_root)).is_dir():
                self.source_root = Path(str(raw_root)).resolve()
        collections = result["collections"]
        self._scanned_collections_by_game = result.get("collectionsByGame", {})
        self._scanned_profiles_by_game = result.get("profiles", {})
        games = sorted({item["gameId"] for item in collections} | set(result["profiles"]))
        self.game_options = _target_vortex_game_options(result["state"])
        self.source_game_combo.configure(values=list(self.game_options))
        if self.source_game_var.get() not in self.game_options:
            self.source_game_var.set(next(iter(self.game_options), ""))
        self._refresh_vortex_source_choices()
        if self.source_root is not None:
            self.source_path_var.set(str(self.source_root))
            self.source_vortex_instance_var.set(
                str(_collection_infer_vortex_instance_number(self.source_root)),
            )
            self.target_vortex_user_data_var.set(str(self.source_root))
            self.target_vortex_instance_var.set(
                str(_collection_infer_vortex_instance_number(self.source_root)),
            )
            detected_downloads = _configured_vortex_downloads(result["state"], self.source_root)
            if detected_downloads and not self.target_vortex_downloads_var.get().strip():
                self.target_vortex_downloads_var.set(str(detected_downloads))
            game_id = self.game_options.get(self.source_game_var.get(), self.source_game_var.get())
            if game_id:
                try:
                    staging = _resolve_staging_folder(result["state"], self.source_root, game_id)
                    if staging:
                        self.source_staging_var.set(str(staging))
                except (OSError, RuntimeError, ValueError):
                    pass
        self.source_status_var.set(self._t("collection_scan_result").format(
            collections=len(collections), kind=result["kind"], games=len(games),
        ))

    def _refresh_vortex_source_choices(self) -> None:
        if self.source_state is None:
            return
        game_id = self.game_options.get(self.source_game_var.get(), self.source_game_var.get())
        profiles = self._scanned_profiles_by_game.get(game_id) if game_id else {}
        if profiles is None:
            profiles = _find_game_profiles(self.source_state, game_id) if game_id else {}
        self.profile_options = {
            f"{profile.get('name') or profile_id} [{profile_id}]": profile_id
            for profile_id, profile in profiles.items()
        }
        self.source_profile_combo.configure(values=list(self.profile_options))
        if self.source_profile_var.get() not in self.profile_options:
            self.source_profile_var.set(next(iter(self.profile_options), ""))
        game_collections = self._scanned_collections_by_game.get(str(game_id))
        if game_collections is None:
            game_collections = [
                item for item in list_vortex_collections(self.source_state)
                if str(item.get("gameId", "")).casefold() == str(game_id).casefold()
            ]
        self.collection_options = {
            f"{item['name']} [{item['id']}]": item
            for item in game_collections
        }
        self.source_collection_combo.configure(values=list(self.collection_options))
        if self.source_collection_var.get() not in self.collection_options:
            self.source_collection_var.set(next(iter(self.collection_options), ""))

    def _on_source_game_changed(self, _event: Any = None) -> None:
        self._refresh_vortex_source_choices()

    def _on_source_collection_changed(self, _event: Any = None) -> None:
        collection = self.collection_options.get(self.source_collection_var.get())
        if collection and not self.new_collection_name_var.get().strip():
            self.new_collection_name_var.set(str(collection.get("name") or ""))

    def _selection(self) -> dict[str, bool]:
        return {key: bool(value.get()) for key, value in self.selection_vars.items()}

    def _import_selection(self) -> dict[str, bool]:
        selected = {key: bool(value.get()) for key, value in self.import_selection_vars.items()}
        selected["mod_files"] = bool(self.include_mod_files_var.get())
        return selected

    def _request_cancel(self) -> None:
        """Request a cooperative stop; import workers restore the previous backup."""
        event = self._cancel_event
        if not self.worker_running or event is None or event.is_set():
            return
        event.set()
        self.cancel_button.configure(state="disabled")
        status = _tr_source("Cancellation requested; waiting for a safe checkpoint…")
        self.status_var.set(status)
        self.progress.set_status(status)
        self._append_log(status)

    def _start_current_workflow(self) -> None:
        if self.worker_running or self._manager_preflight_pending:
            return
        selected = self.workflow.select()
        if selected == str(self.export_page):
            self._start_export_worker()
        elif selected == str(self.import_page):
            self._start_import_worker()

    def _start_export_worker(self) -> None:
        source_type = self.source_type_var.get()
        output = self.export_output_path_var.get().strip().strip('"')
        output_format = self.export_format_var.get()
        expected_suffix = ".json" if output_format == "profile_data" else ".mvtb"
        if not output:
            output = str(_default_collection_export_path(self.collections_directory))
        output_path = Path(output)
        if output_path.suffix.casefold() != expected_suffix:
            output_path = output_path.with_suffix(expected_suffix)
            output = str(output_path)
            self.export_output_path_var.set(output)
        include_mod_files = bool(self.export_include_mod_files_var.get())
        archive_output = self.export_mod_files_archive_path_var.get().strip().strip('"')
        if include_mod_files:
            if not archive_output:
                # Normally populated as soon as the checkbox is enabled. Keep
                # the run path resilient to a cleared/restored field without
                # introducing a second dialog or an unnecessary retry.
                archive_output = str(self._suggest_export_mod_files_archive_path())
                self.export_mod_files_archive_path_var.set(archive_output)
            if Path(archive_output).suffix.casefold() != ".zip":
                messagebox.showwarning(
                    self._t("collection_error_title"),
                    self._t("collection_export_mod_files_archive_extension"),
                    parent=self,
                )
                return
            if os.path.normcase(os.path.abspath(archive_output)) == os.path.normcase(os.path.abspath(output)):
                messagebox.showwarning(
                    self._t("collection_error_title"),
                    self._t("collection_export_archive_must_be_separate"),
                    parent=self,
                )
                return
        selection = self._selection()
        selection["mod_files"] = include_mod_files
        if not selection.get("profile_membership") or not selection.get("mod_rules"):
            messagebox.showwarning(self._t("collection_error_title"), self._t("collection_required_profile_rules"))
            return
        source_game = self.game_options.get(self.source_game_var.get(), self.source_game_var.get())
        source_profile = self.profile_options.get(self.source_profile_var.get(), "")
        selected_collection = self.collection_options.get(self.source_collection_var.get(), {})
        source_state = self.source_state
        source_root = self.source_root
        if source_type in {"vortex_profile", "vortex_collection"}:
            if source_state is None:
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_scan_first"))
                return
            if self.source_kind == "scanner-json":
                warning_key = ("collection_scanner_profile_unavailable" if source_type == "vortex_profile"
                               else "collection_scanner_collection_unavailable")
                messagebox.showwarning(self._t("collection_error_title"), self._t(warning_key))
                return
            if include_mod_files and source_root is None:
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_mod_files_source_required"))
                return
            if source_type == "vortex_profile" and not source_profile:
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_no_profiles"))
                return
            if source_type == "vortex_collection" and not selected_collection:
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_select_collection"))
                return
        elif source_type == "mo2_profile":
            # Filesystem validation is deliberately deferred to the worker.
            # Resolving/inspecting a large or network-backed MO2 instance in
            # this button callback can stall Tk before the worker even starts.
            if not self.mo2_source_profile_var.get().strip():
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_mo2_source_required"))
                return

        source_manager = "MO2" if source_type == "mo2_profile" else "Vortex" if source_type in {"vortex_profile", "vortex_collection"} else None
        worker_args = (
            source_type, output, selection, source_state, source_root, source_game,
            source_profile, str(selected_collection.get("id") or ""),
            self.mo2_source_instance_var.get(), self.mo2_source_profile_var.get(),
            self.mo2_source_game_var.get(), self.mo2_downloads_var.get(), self.mo2_loot_var.get(),
            include_mod_files, output_format, archive_output,
        )

        def continue_export(approved_managers: list[str] | None) -> None:
            self.run_button.configure(state="normal")
            if approved_managers is None:
                return
            self._run_worker(
                "collection-export", self._export_bundle_worker, *worker_args,
                manager_names_to_close=approved_managers,
            )

        if source_manager:
            self.run_button.configure(state="disabled")
            self._request_manager_preflight((source_manager,), continue_export)
        else:
            continue_export([])

    def _show_centered_confirmation(
        self, title: str, prompt: str, yes_label: str, cancel_label: str,
    ) -> bool:
        """Show the same explicit Yes/Cancel modal used by Profile Transfer."""
        dialog = tk.Toplevel(self)
        dialog.withdraw()
        dialog.title(title)
        dialog.transient(self.winfo_toplevel())
        dialog.resizable(False, False)
        ttk.Label(dialog, text=prompt, justify="left", wraplength=440).pack(
            fill="both", padx=20, pady=(18, 14),
        )
        button_row = ttk.Frame(dialog)
        button_row.pack(fill="x", padx=20, pady=(0, 16))
        decision = {"yes": False}

        def accept() -> None:
            decision["yes"] = True
            dialog.destroy()

        def cancel() -> None:
            dialog.destroy()

        yes_button = ttk.Button(button_row, text=yes_label, command=accept)
        yes_button.pack(side="left")
        ttk.Button(button_row, text=cancel_label, command=cancel).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", cancel)
        dialog.bind("<Escape>", lambda _event: cancel())
        dialog.bind("<Return>", lambda _event: accept())
        dialog.update_idletasks()
        width = max(460, dialog.winfo_reqwidth())
        height = dialog.winfo_reqheight()
        x = max(0, (dialog.winfo_screenwidth() - width) // 2)
        y = max(0, (dialog.winfo_screenheight() - height) // 2)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.deiconify()
        dialog.wait_visibility()
        sounded = False
        if os.name == "nt":
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONHAND)
                sounded = True
            except (ImportError, RuntimeError, OSError):
                pass
        if not sounded:
            try:
                dialog.bell()
            except tk.TclError:
                pass
        dialog.grab_set()
        dialog.lift()
        dialog.focus_force()
        yes_button.focus_set()
        dialog.wait_window()
        return decision["yes"]

    def _request_manager_preflight(
        self, manager_names: tuple[str, ...], on_complete: Any,
    ) -> None:
        """Keep Windows process detection off the Tk thread for every Collection action."""
        if self._manager_preflight_pending:
            return
        self._manager_preflight_pending = True

        def finished(approved: list[str] | None) -> None:
            self._manager_preflight_pending = False
            on_complete(approved)

        request_manager_close_async(
            self, self._t, manager_names=manager_names, status_var=self.status_var,
            on_complete=finished,
        )

    def _export_bundle_worker(self, context: Any, source_type: str, output: str,
                              selection: dict[str, bool], source_state: dict[str, Any] | None,
                              source_root: Path | None, source_game: str, source_profile: str,
                              source_collection_id: str, mo2_instance: str, mo2_profile: str,
                              mo2_game: str, mo2_downloads: str, mo2_loot: str,
                              include_mod_files: bool = False, output_format: str = "collection",
                              archive_output_path: str = "") -> dict[str, Any]:
        context.operation_details.update(
            _collection_export_operation_details(source_type, output_format)
        )
        context.logger.info(
            "Collection export settings: source_type=%s export_data_as=%s",
            source_type, output_format,
        )
        export_started = time.perf_counter()
        output_path = Path(output).expanduser().resolve()
        bundle = output_path
        if output_format not in {"collection", "profile_data"}:
            raise CollectionTransferError(_tr_source("Unsupported Collection export format: {format}", format=output_format))
        expected_suffix = ".json" if output_format == "profile_data" else ".mvtb"
        if output_path.suffix.casefold() != expected_suffix:
            raise CollectionTransferError(_tr_source("The {format} export destination must use the {suffix} extension.", format=output_format, suffix=expected_suffix))
        if bundle.exists():
            raise CollectionTransferError(_tr_source("The selected export destination already exists: {path}", path=output_path))
        archive_path = Path(archive_output_path).expanduser().resolve() if archive_output_path else None
        if include_mod_files:
            if archive_path is None:
                raise CollectionTransferError(_tr_source("Choose a separate output path for the installed mod-files archive."))
            if archive_path.suffix.casefold() != ".zip":
                raise CollectionTransferError(_tr_source("The installed mod-files archive must use the .zip extension."))
            if archive_path == output_path:
                raise CollectionTransferError(_tr_source("The mod-files archive must be a separate file from the profile metadata package."))
            if archive_path.exists():
                raise FileExistsError(_tr_source("The selected mod-files archive already exists: {path}", path=archive_path))
        context.cancel_cleanup_paths = [output_path] + ([archive_path] if archive_path is not None else [])
        bundle.parent.mkdir(parents=True, exist_ok=True)
        context.logger.info(
            "Collection export started on background worker: source=%s include_mod_files=%s format=%s destination=%s",
            source_type, include_mod_files, output_format, output_path,
        )

        def report_progress(current: int, total: int, label: str, unit: str = "step") -> None:
            callback = getattr(context, "progress", None)
            if callable(callback):
                callback(current, total, label, unit)

        report_progress(0, 6, _tr_source("Collecting source profile and Collection data"), "phase")
        if source_type == "mo2_profile":
            mo2_root = resolve_mo2_instance(mo2_instance)
            mo2_profiles_root = Path(mo2_instance_paths(mo2_root)["profiles"])
            if not (mo2_profiles_root / mo2_profile).is_dir():
                raise CollectionTransferError(
                    _tr_source("The selected MO2 profile does not exist: {path}", path=mo2_profiles_root / mo2_profile)
                )
            mo2_instance = str(mo2_root)
            phase_started = time.perf_counter()
            result = export_mo2_profile_as_collection_bundle(
                mo2_instance, mo2_profile, mo2_game, bundle, context.logger,
                downloads_dir=mo2_downloads or None, loot_userlist=mo2_loot or None,
                selection=selection,
                progress_callback=report_progress,
            )
            context.logger.info(
                "MO2 profile-to-Collection metadata export completed in %.3fs",
                time.perf_counter() - phase_started,
            )
        elif source_type == "vortex_profile":
            result = export_vortex_profile_as_collection_bundle(
                source_state or {}, source_game, source_profile, bundle, context.logger, selection,
                source_root=source_root,
                progress_callback=report_progress,
                export_format=output_format,
            )
        elif source_type == "vortex_collection":
            result = export_vortex_collection_bundle(
                source_state or {}, source_collection_id, bundle, context.logger, selection,
                source_root=source_root,
                progress_callback=report_progress,
            )
        else:
            raise CollectionTransferError(_tr_source("Unsupported Collection source type: {source_type}", source_type=source_type))

        report_progress(1, 6, _tr_source("Source profile and Collection metadata prepared"), "phase")

        # Keep the recipient's editable Auto Root Injector Nexus allowlist in
        # the package itself, not just in this installation's AppData folder.
        phase_started = time.perf_counter()
        root_config_dir = user_root_mod_list_root()
        ensure_root_mod_list(root_config_dir)
        root_config_result = attach_collection_root_injector_config(
            bundle, load_root_mod_ids(root_config_dir, context.logger), context.logger,
        )
        result.update(root_config_result)
        context.logger.info("Collection root-injector metadata stage completed in %.3fs", time.perf_counter() - phase_started)

        report_progress(2, 6, _tr_source(
            "Preparing installed mod-file inventory" if include_mod_files else "Finalizing portable package metadata"
        ), "phase")
        mod_archive_result = None
        if include_mod_files:
            source_path = Path(mo2_instance).expanduser().resolve() if source_type == "mo2_profile" else source_root
            if source_path is None:
                bundle.unlink(missing_ok=True)
                raise CollectionTransferError(_tr_source("The selected source folder could not be resolved for mod-file export."))
            try:
                phase_started = time.perf_counter()
                mod_archive_result = attach_collection_mod_files_archive(
                    bundle, source_type, source_path, source_state, source_game if source_type != "mo2_profile" else mo2_game,
                    context.logger, archive_output_path=archive_path,
                    progress_callback=report_progress,
                )
                context.logger.info(
                    "Collection mod-file sidecar stage completed in %.3fs",
                    time.perf_counter() - phase_started,
                )
            except Exception:
                # Do not leave a metadata-only .mvtb behind when the user asked
                # for a complete two-file export. They can retry at the same path.
                bundle.unlink(missing_ok=True)
                if archive_path is not None:
                    archive_path.unlink(missing_ok=True)
                raise
            result.update(mod_archive_result)
        report_progress(5, 6, _tr_source("Verifying exported Collection package"), "phase")
        phase_started = time.perf_counter()
        checked = inspect_bundle(bundle, context.logger)
        report_progress(6, 6, _tr_source("Collection export complete"), "phase")
        context.logger.info("Collection/Profile Data package validation completed in %.3fs", time.perf_counter() - phase_started)
        try:
            is_default_output_folder = output_path.parent.resolve() == self.collections_directory.resolve()
        except OSError:
            is_default_output_folder = False
        next_output_path = (
            str(_default_collection_export_path(self.collections_directory))
            if is_default_output_folder and output_format == "collection" else None
        )
        context.logger.info("Total Collection export worker time: %.3fs", time.perf_counter() - export_started)
        return {"destination": "MVTB Collection package" if output_format == "collection" else "Profile Data JSON",
                "output": str(output_path),
                "mods": checked.get("modCount", result.get("mods", 0)),
                "integrity": checked.get("integrity"),
                "modFilesIncluded": bool(include_mod_files),
                "modFilesArchive": str(archive_path) if include_mod_files and archive_path else None,
                "exportFormat": output_format,
                "defaultOutputFolder": is_default_output_folder,
                "nextOutputPath": next_output_path, **result}


    def _start_import_worker(self) -> None:
        bundle = self.profile_data_path_var.get().strip().strip('"')
        if not bundle or Path(bundle).suffix.casefold() not in {".mvtb", ".json", ".zip", ".7z"} or not Path(bundle).is_file():
            messagebox.showwarning(self._t("collection_error_title"), self._t("collection_mvtb_required"))
            return
        target = self.import_target_var.get()
        selection = self._import_selection()
        include_mod_files = bool(self.include_mod_files_var.get())
        selection["auto_root_injector"] = (
            bool(self.auto_root_injector_var.get())
            and include_mod_files
            and target in {"mo2", "vortex_profile"}
        )
        sidecar_path = self.mod_files_archive_path_var.get().strip().strip('"')
        if (Path(bundle).suffix.casefold() in {".json", ".zip", ".7z"}
                and not is_mvtb_json_container(bundle) and include_mod_files):
            messagebox.showwarning(
                self._t("collection_error_title"),
                _tr_source("A Vortex-native Collection file contains metadata and references, not the mod archives. Disable 'Include mod files' or select an MVTB package with its .mods.zip sidecar."),
                parent=self,
            )
            return
        if include_mod_files:
            if not sidecar_path:
                sidecar_path = str(collection_mod_archive_for_bundle(bundle))
                self.mod_files_archive_path_var.set(sidecar_path)
            if not Path(sidecar_path).is_file():
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_mod_files_archive_missing"))
                return

        if target == "mo2":
            try:
                root = resolve_mo2_instance(self.target_mo2_var.get())
            except (OSError, RuntimeError, ValueError) as exc:
                messagebox.showwarning(self._t("collection_error_title"), str(exc))
                return
            profile_name = self.target_mo2_profile_var.get().strip()
            if not profile_name:
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_mo2_target_required"))
                return
            self.target_mo2_var.set(str(root))
            matching_rows = [list(row) for row in self.matching_rows]
            args = (bundle, target, str(root), profile_name, sidecar_path,
                    include_mod_files, matching_rows, bool(self.backup_before_import_var.get()), selection)
        elif target == "vortex_profile":
            user_data = self.target_vortex_user_data_var.get().strip().strip('"')
            normalized = self.app._remember_vortex_user_data(user_data, origin="collection_target") if user_data else None
            if normalized is not None:
                user_data = str(normalized)
                self.target_vortex_user_data_var.set(user_data)
            profile_name = self.new_vortex_profile_name_var.get().strip() or Path(bundle).stem.replace("_", " ")
            target_game_id = self._selected_target_game_id()
            if not user_data or not target_game_id or not profile_name:
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_vortex_profile_target_required"))
                return
            matching_rows = [list(row) for row in self.matching_rows]
            args = (bundle, target, user_data, target_game_id,
                    profile_name, sidecar_path, include_mod_files, matching_rows,
                    bool(self.backup_before_import_var.get()), selection)
        else:
            user_data = self.target_vortex_user_data_var.get().strip().strip('"')
            normalized = self.app._remember_vortex_user_data(user_data, origin="collection_target") if user_data else None
            if normalized is not None:
                user_data = str(normalized)
                self.target_vortex_user_data_var.set(user_data)
            game_id = self._selected_target_game_id()
            try:
                normalized_user_data = str(resolve_vortex_user_data_folder(Path(user_data).expanduser()))
            except (OSError, RuntimeError, ValueError) as exc:
                messagebox.showwarning(self._t("collection_error_title"), str(exc))
                return
            expected_cache_key = (
                normalized_user_data, game_id.casefold(),
                self.target_vortex_read_method_var.get().strip() or "direct_db",
            )
            if self._target_profile_cache_key != expected_cache_key or not self._target_vortex_profiles:
                if not self._target_profile_refresh_running:
                    self._refresh_target_vortex_profiles(show_errors=True, force=True)
                messagebox.showwarning(
                    self._t("collection_error_title"),
                    self._t("collection_profiles_not_ready"),
                )
                return
            profile_value = self.target_vortex_profile_var.get().strip()
            profile_id = getattr(self, "_target_vortex_profiles", {}).get(profile_value, "")
            user_data = normalized_user_data
            self.target_vortex_user_data_var.set(user_data)
            required = (user_data, game_id, profile_id)
            if not all(required):
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_vortex_target_required"))
                return
            if not selection.get("profile_membership") or not selection.get("mod_rules"):
                messagebox.showwarning(self._t("collection_error_title"), self._t("collection_required_profile_rules"))
                return
            collection_name = self.new_collection_name_var.get().strip() or Path(bundle).stem.replace("_", " ")
            matching_rows = [list(row) for row in self.matching_rows]
            args = (bundle, target, user_data, game_id,
                    profile_id, collection_name, self.target_vortex_downloads_var.get().strip(),
                    sidecar_path, include_mod_files, matching_rows,
                    bool(self.backup_before_import_var.get()), selection, False)
        target_manager = "MO2" if target == "mo2" else "Vortex"

        def continue_import(approved_managers: list[str] | None) -> None:
            if approved_managers is None:
                return
            # The worker closes the approved manager first, then performs the
            # live-state overwrite preflight and asks the user before any backup.
            self._run_worker(
                "collection-import", self._import_bundle_worker, *args,
                manager_names_to_close=approved_managers,
            )

        self._request_manager_preflight((target_manager,), continue_import)

    def _import_bundle_worker(self, context: Any, bundle: str, target: str, *args: Any) -> dict[str, Any]:
        if target == "vortex_collection":
            # The outer Collection worker has already closed Vortex here. Check
            # its live database before bundle conversion, backup or extraction.
            user_data, game_id, _profile_id, collection_name = args[:4]
            preflight_logger = context.logger
            context.check_cancelled()
            clear_stale_vortex_leveldb_lock(user_data, preflight_logger)
            with _VORTEX_STATE_ACCESS_LOCK:
                target_state = load_vortex_leveldb_state(user_data, preflight_logger)
            resolved_game_id = _resolve_vortex_game_id(target_state, game_id, "")
            existing_collection = find_vortex_collection_by_name(
                target_state, resolved_game_id, collection_name,
            )
            overwrite_existing = False
            if existing_collection is not None:
                context.logger.info(
                    "Collection overwrite preflight found existing destination: game=%s name=%s key=%s",
                    resolved_game_id, collection_name, existing_collection[0],
                )
                confirm = getattr(context, "confirm", None)
                if not callable(confirm):
                    raise CollectionTransferError(
                        "An existing Vortex Collection requires explicit overwrite confirmation before import."
                    )
                overwrite_prompt = self._t("collection_exists_overwrite_prompt").format(
                    name=collection_name, game=resolved_game_id,
                )
                overwrite_existing = bool(confirm(self._t("transfer_confirm_title"), overwrite_prompt))
                if not overwrite_existing:
                    raise OperationCancelled("Collection overwrite was cancelled by the user.")
                context.logger.info(
                    "User confirmed replacement of existing Vortex Collection: game=%s name=%s key=%s",
                    resolved_game_id, collection_name, existing_collection[0],
                )
            args = (*args[:-1], overwrite_existing)

        source = Path(bundle).expanduser().resolve()
        if source.suffix.casefold() in {".json", ".zip", ".7z"} and not is_mvtb_json_container(source):
            native_mod_files_selected = (
                bool(args[3]) if target == "mo2" and len(args) > 3 else
                bool(args[4]) if target == "vortex_profile" and len(args) > 4 else
                bool(args[6]) if target == "vortex_collection" and len(args) > 6 else False
            )
            if native_mod_files_selected:
                raise CollectionTransferError(
                    _tr_source("Native Vortex Collection files contain metadata, not mod archives. Disable 'Include mod files' or use an MVTB package with its .mods.zip sidecar.")
                )
            with tempfile.TemporaryDirectory(prefix="mvtb-native-vortex-collection-") as temporary:
                normalized = Path(temporary) / "native-vortex-collection.mvtb"
                from .collection_transfer import convert_vortex_collection_json_to_bundle
                convert_vortex_collection_json_to_bundle(source, normalized, context.logger)
                return self._import_bundle_worker_impl(context, str(normalized), target, *args)
        return self._import_bundle_worker_impl(context, bundle, target, *args)

    def _import_bundle_worker_impl(self, context: Any, bundle: str, target: str, *args: Any) -> dict[str, Any]:
        def progress(current: int, total: int, label: str, unit: str = "step") -> None:
            callback = getattr(context, "progress", None)
            if callable(callback):
                callback(current, total, label, unit)

        progress(0, 6, _tr_source("Validating Collection package"), "phase")
        inspect_bundle(bundle, context.logger)
        overwrite_existing_collection = bool(
            target == "vortex_collection" and len(args) >= 11 and isinstance(args[-1], bool) and args[-1]
        )
        selection_arg = (args[-2] if target == "vortex_collection" and len(args) >= 11 else
                         args[-1] if args else {})
        selection = dict(selection_arg) if isinstance(selection_arg, dict) else {}
        auto_root_injector = bool(selection.pop("auto_root_injector", False))
        import_bundle = Path(bundle).expanduser().resolve()

        # Select the destination snapshot policy once. Every import route gets a
        # rollback snapshot even when the user has disabled retaining a permanent
        # backup; in that case the snapshot lives in a temporary directory.
        backup_enabled = (
            bool(args[5]) if target == "mo2" and len(args) > 5 else
            bool(args[6]) if target == "vortex_profile" and len(args) > 6 else
            bool(args[8]) if target == "vortex_collection" and len(args) > 8 else False
        )

        def create_destination_backup(manager: str, root: str | Path) -> str:
            """Create a metadata/profile rollback snapshot for Collections imports.

            The optional .mods.zip payload belongs to the portable Collection package;
            it must never control the scope of the destination backup. Full installed
            mod-file, staging and downloads backups are reserved for Backup / Restore.
            """
            from .backup_manager import create_manager_backup, new_pre_transfer_backup_path
            backup_selection = dict(selection)
            backup_selection.pop("fomod_archive_check", None)
            # Keep Collection package payload selection separate from backup scope.
            backup_selection["mod_files"] = False
            if backup_enabled:
                output_path = new_pre_transfer_backup_path(manager)
                context.rollback_backup_persistent = True
                context.logger.info(
                    "Pre-import backup enabled; creating a metadata/profile rollback snapshot for %s "
                    "(installed mod files, staging and downloads excluded).", manager,
                )
            else:
                if getattr(context, "rollback_temp_dir", None) is None:
                    context.rollback_temp_dir = Path(tempfile.mkdtemp(prefix="mvtb-collection-rollback-"))
                output_path = context.rollback_temp_dir / f"{manager.casefold()}_rollback.mvtbackup"
                context.rollback_backup_persistent = False
                context.logger.info(
                    "Persistent pre-import backup disabled; creating a temporary cancellation-only "
                    "metadata/profile rollback snapshot for %s (installed mod files, staging and downloads excluded).",
                    manager,
                )

            def report_backup(current: int, total: int, label: str, unit: str = "backup") -> None:
                progress(current, total, label, "backup")

            result = create_manager_backup(
                manager, root, output_path=output_path, logger=context.logger,
                include_mod_files=False, selection=backup_selection,
                require_live_vortex_state=(manager == "Vortex"),
                progress_callback=report_backup, cancel_check=context.check_cancelled,
            )
            backup_path = str(result["path"])
            context.rollback_backup_path = Path(backup_path)
            context.rollback_manager = manager
            context.logger.info(
                "Pre-import rollback snapshot created: %s (files=%s bytes=%s; installed mod files excluded)",
                backup_path, result.get("file_count"), result.get("total_bytes"),
            )
            return backup_path

        # Profile Management is required only when this route creates a new
        # Vortex profile. If the setting has to be enabled, take the snapshot
        # first so cancellation can also undo this preparatory state.v2 change.
        if target == "vortex_profile":
            user_data = str(args[0])
            from .collection_transfer import load_collection_state
            from .vortex_direct import load_vortex_leveldb_state
            with _VORTEX_STATE_ACCESS_LOCK:
                preflight_state, _root, _kind = load_collection_state(
                    user_data, "direct_db", context.logger,
                )
            if not vortex_profile_management_enabled(preflight_state):
                confirm = getattr(context, "confirm", None)
                approved = bool(callable(confirm) and confirm(
                    self._t("transfer_vortex_profile_management_enable_title"),
                    self._t("transfer_vortex_profile_management_enable_prompt"),
                ))
                if not approved:
                    raise CollectionTransferError(
                        _tr_source("Vortex Profile Management was not enabled. The Collection import was cancelled.")
                    )
                backup_path = create_destination_backup("Vortex", user_data)
                # Mark this as a possible mutation before writing the flag: a
                # failed database write may still have partially committed.
                context.mutation_started = True
                with _VORTEX_STATE_ACCESS_LOCK:
                    enable_vortex_profile_management(user_data, context.logger)
                    preflight_state = load_vortex_leveldb_state(user_data, context.logger)
            if not vortex_profile_management_enabled(preflight_state):
                raise CollectionTransferError(
                    _tr_source("Vortex Profile Management could not be enabled and verified. No Collection import was started.")
                )

        def import_progress(current: int, total: int, label: str, unit: str) -> None:
            progress(current, total, label, unit)

        def _prepare_root_injector_copy(temporary: Path) -> tuple[Path, dict[str, Any] | None]:
            local_ids: set[str] = set()
            if auto_root_injector:
                root_config_dir = user_root_mod_list_root()
                ensure_root_mod_list(root_config_dir)
                local_ids = load_root_mod_ids(root_config_dir, context.logger)
            prepared = temporary / "collection-with-root-injector.mvtb"
            details = prepare_collection_bundle_for_root_injector(
                import_bundle, prepared, local_ids, context.logger,
                enabled=auto_root_injector,
            )
            return prepared, details

        if target == "mo2":
            instance, profile_name, sidecar_path, include_mod_files, matching_rows, backup_enabled, selection = args
            context.logger.info("Collections -> MO2 Mod Matching rows: %s", matching_rows)
            context.logger.info(
                "Collections -> MO2 matching logic: AND within each row; ordered OR fallback rows."
            )
            selection = dict(selection)
            selection.pop("auto_root_injector", None)
            from .vortex_direct import ensure_mod_managers_closed
            ensure_mod_managers_closed(manager_names=("MO2",))
            backup_path = create_destination_backup("MO2", instance)
            mo2_root = resolve_mo2_instance(instance)
            mo2_mods_root = Path(mo2_instance_paths(mo2_root)["mods"]).expanduser().resolve()
            mo2_temp_parent = mo2_mods_root.parent
            try:
                mo2_temp_parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise FileNotFoundError(
                    f"MO2 mod-folder parent is unavailable for same-volume Collection staging: {mo2_temp_parent}: {exc}"
                ) from exc
            if not mo2_temp_parent.is_dir():
                raise FileNotFoundError(f"MO2 mod-folder parent is unavailable for same-volume Collection staging: {mo2_temp_parent}")
            context.created_mod_folders = []
            context.rollback_target_instance = str(mo2_root)
            context.logger.info(
                "Collections -> MO2 extraction root placed on destination volume: %s (mods=%s)",
                mo2_temp_parent, mo2_mods_root,
            )
            with tempfile.TemporaryDirectory(
                prefix=".mvtb-collection-mo2-import-", dir=mo2_temp_parent,
            ) as temporary:
                temporary_root = Path(temporary)
                progress(1, 6, _tr_source("Preparing portable Collection package"), "phase")
                import_bundle, root_injector_details = _prepare_root_injector_copy(temporary_root)
                source_mods_root = None
                mod_archive_stats = None
                if include_mod_files:
                    progress(2, 6, _tr_source("Matching existing MO2 mods before extraction"), "phase")
                    needed_mod_refs = plan_collection_mo2_mod_file_refs(
                        import_bundle, instance, context.logger,
                        matching_rows=matching_rows, selection=selection,
                    )
                    context.logger.info(
                        "Collections -> MO2 selective sidecar extraction: selected_mod_refs=%d",
                        len(needed_mod_refs),
                    )
                    extracted = extract_collection_mod_files_archive(
                        bundle, sidecar_path, temporary_root / "mod-file-payload", context.logger,
                        progress_callback=import_progress, cancel_check=context.check_cancelled,
                        include_mod_refs=needed_mod_refs,
                    )
                    source_mods_root = extracted["modsRoot"]
                    mod_archive_stats = {"mods": len(extracted.get("mods", [])),
                                         "files": extracted.get("filesIncluded", 0),
                                         "bytes": extracted.get("bytesExtracted", 0)}
                progress(4, 6, _tr_source("Importing profile data into MO2"), "phase")
                context.check_cancelled()
                context.mutation_started = True
                result = import_bundle_to_mo2_profile(
                    import_bundle, instance, profile_name, context.logger,
                    matching_rows=matching_rows,
                    include_mod_files=include_mod_files,
                    source_mods_root=source_mods_root,
                    progress_callback=import_progress,
                    cancel_check=context.check_cancelled,
                    auto_root_injector=auto_root_injector,
                    root_builder_available=is_root_builder_installed(instance),
                    selection=selection,
                    allow_source_move=True,
                    created_mod_folders=context.created_mod_folders,
                )
            progress(5, 6, _tr_source("Verifying imported MO2 profile"), "phase")
            progress(6, 6, _tr_source("MO2 Collection import complete"), "phase")
            return {"destination": "MO2 Profile", "mo2Result": result,
                    "preTransferBackup": backup_path,
                    "modFilesArchiveStats": mod_archive_stats,
                    "autoRootInjector": root_injector_details}
        if target == "vortex_profile":
            user_data, game_id, profile_name, sidecar_path, include_mod_files, matching_rows, backup_enabled, selection = args
            selection = dict(selection)
            selection.pop("auto_root_injector", None)
            backup_path = str(context.rollback_backup_path) if getattr(context, "rollback_backup_path", None) else create_destination_backup(
                "Vortex", user_data,
            )
            vortex_temp_parent = Path(user_data).expanduser().resolve()
            # Keep the temporary extraction root beside the actual Vortex staging tree
            # whenever possible, so the existing hardlink path can avoid a second copy.
            try:
                with _VORTEX_STATE_ACCESS_LOCK:
                    staging_state, _state_root, _state_kind = load_collection_state(
                        user_data, "direct_db", context.logger,
                    )
                resolved_staging = _resolve_staging_folder(
                    staging_state, Path(user_data).expanduser().resolve(), str(game_id),
                )
                if resolved_staging.parent.is_dir():
                    vortex_temp_parent = resolved_staging.parent
                context.logger.info(
                    "Collections -> Vortex profile extraction volume resolved from actual staging path: staging=%s temp_parent=%s",
                    resolved_staging, vortex_temp_parent,
                )
            except Exception as exc:
                context.logger.warning(
                    "Could not resolve custom Vortex staging folder before profile extraction; using user-data volume fallback: %s",
                    exc,
                )
            with tempfile.TemporaryDirectory(
                prefix=".mvtb-collection-vortex-import-", dir=vortex_temp_parent,
            ) as temporary:
                progress(1, 6, _tr_source("Preparing portable Collection package"), "phase")
                import_bundle, root_injector_details = _prepare_root_injector_copy(Path(temporary))
                if include_mod_files:
                    progress(2, 6, _tr_source("Verifying installed mod-files ZIP archive"), "phase")
                context.check_cancelled()
                context.mutation_started = True
                with _VORTEX_STATE_ACCESS_LOCK:
                    result = import_bundle_to_vortex_profile(
                        import_bundle, user_data, game_id, profile_name, context.logger,
                        include_mod_files=include_mod_files,
                        sidecar_path=sidecar_path or None,
                        selection=selection,
                        matching_rows=matching_rows,
                        progress_callback=import_progress,
                        cancel_check=context.check_cancelled,
                        temporary_parent=vortex_temp_parent,
                    )
            result["preTransferBackup"] = backup_path
            result["autoRootInjector"] = root_injector_details
            progress(5, 6, _tr_source("Verifying imported Vortex profile"), "phase")
            progress(6, 6, _tr_source("Vortex profile import complete"), "phase")
            return {"destination": "Vortex Profile", **result}
        (user_data, game_id, profile_id, collection_name, downloads_directory, sidecar_path,
         include_mod_files, matching_rows, backup_enabled, selection, *overwrite_args) = args
        overwrite_existing_collection = bool(overwrite_args[0]) if overwrite_args else False
        selection = dict(selection)
        selection.pop("auto_root_injector", None)
        backup_path = create_destination_backup("Vortex", user_data)
        # Keep the temporary extraction on the selected Vortex instance's
        # volume. The Profile Transfer staging helper can then hard-link the
        # extracted payload into Vortex instead of copying tens of gigabytes.
        # If a custom staging folder is on another volume, the transfer helper
        # detects that and transparently uses ordinary copies.
        vortex_user_data_root = Path(user_data).expanduser().resolve()
        vortex_temp_parent = vortex_user_data_root
        if not vortex_temp_parent.is_dir():
            raise FileNotFoundError(f"The selected Vortex user-data folder is missing: {vortex_temp_parent}")
        try:
            with _VORTEX_STATE_ACCESS_LOCK:
                staging_state, _state_root, _state_kind = load_collection_state(
                    user_data, "direct_db", context.logger,
                )
            resolved_staging = _resolve_staging_folder(staging_state, vortex_user_data_root, str(game_id))
            if resolved_staging.parent.is_dir():
                vortex_temp_parent = resolved_staging.parent
            context.logger.info(
                "Collections -> Vortex native import uses actual staging volume: staging=%s temp_parent=%s",
                resolved_staging, vortex_temp_parent,
            )
        except Exception as exc:
            context.logger.warning(
                "Could not resolve Vortex staging path before extraction; using user-data volume fallback: %s", exc,
            )
        with tempfile.TemporaryDirectory(
            prefix="mvtb-collection-vortex-native-", dir=vortex_temp_parent,
        ) as temporary:
            extracted = None
            mod_transfer_result = None
            progress(1, 6, _tr_source("Preparing native Vortex Collection package"), "phase")
            if include_mod_files:
                progress(2, 6, _tr_source("Matching existing Vortex mods before extraction"), "phase")
                from .bundle import read_bundle_contents
                from .collection_transfer import _extract_profile_members
                from .vortex_direct import (
                    import_collection_mod_files_to_vortex,
                    plan_collection_vortex_mod_file_refs,
                    rollback_collection_mod_files_from_vortex,
                )
                collection_manifest, _bundle_extras = read_bundle_contents(bundle)
                collection_members, _collection_records = _extract_profile_members(collection_manifest)
                needed_mod_refs = plan_collection_vortex_mod_file_refs(
                    collection_manifest, collection_members, user_data, game_id, context.logger,
                    matching_rows=matching_rows,
                )
                extracted = extract_collection_mod_files_archive(
                    bundle, sidecar_path, Path(temporary) / "mod-file-payload", context.logger,
                    progress_callback=import_progress, cancel_check=context.check_cancelled,
                    include_mod_refs=needed_mod_refs,
                )
                context.check_cancelled()
                progress(3, 6, _tr_source("Transferring and registering Collection mods in Vortex"), "phase")
                context.check_cancelled()
                # The sidecar is extracted on the Vortex instance volume when
                # possible. Profile Transfer can hard-link its verified files
                # into staging; removing this temporary source tree leaves the
                # final staging links intact. Cross-volume paths copy instead.
                context.mutation_started = True
                with _VORTEX_STATE_ACCESS_LOCK:
                    try:
                        mod_transfer_result = import_collection_mod_files_to_vortex(
                            collection_manifest, collection_members, user_data, game_id,
                            extracted["modsRoot"], extracted.get("mods", []), context.logger,
                            matching_rows=matching_rows, selection=selection,
                            rollback_backup_path=backup_path,
                            progress_callback=import_progress,
                            cancel_check=context.check_cancelled,
                        )
                        context.check_cancelled()
                        progress(4, 6, _tr_source("Creating native Vortex Collection in Vortex"), "phase")
                        result = create_vortex_collection_from_bundle(
                            bundle, user_data, game_id, profile_id, collection_name,
                            context.logger, require_local_archives=False,
                            downloads_directory=downloads_directory or None, selection=selection,
                            matching_rows=matching_rows,
                            create_backup=backup_enabled, progress_callback=import_progress,
                            # Every member has already been resolved to an ordinary
                            # Vortex persistent.mods record. The Collection must
                            # link those exact keys instead of creating bundled/ files.
                            mod_files_root=None, mod_files_index=None,
                            rollback_backup_path=backup_path, cancel_check=context.check_cancelled,
                            overwrite_existing_collection=overwrite_existing_collection,
                            pre_resolved_mod_ids=mod_transfer_result.get("modIdBySourceRef", {}),
                        )
                    except Exception:
                        if mod_transfer_result is not None:
                            rollback_collection_mod_files_from_vortex(mod_transfer_result, context.logger)
                        raise
            else:
                progress(2, 6, _tr_source("Preparing native Vortex Collection references"), "phase")
                progress(4, 6, _tr_source("Creating native Vortex Collection in Vortex"), "phase")
                context.check_cancelled()
                context.mutation_started = True
                with _VORTEX_STATE_ACCESS_LOCK:
                    result = create_vortex_collection_from_bundle(
                        bundle, user_data, game_id, profile_id, collection_name,
                        context.logger, require_local_archives=False,
                        downloads_directory=downloads_directory or None, selection=selection,
                        matching_rows=matching_rows,
                        create_backup=backup_enabled, progress_callback=import_progress,
                        mod_files_root=None, mod_files_index=None,
                        rollback_backup_path=backup_path, cancel_check=context.check_cancelled,
                        overwrite_existing_collection=overwrite_existing_collection,
                    )
            progress(5, 6, _tr_source("Verifying created Vortex Collection"), "phase")
            result["modFilesArchiveStats"] = (
                {"mods": len(extracted.get("mods", [])), "files": extracted.get("filesIncluded", 0),
                 "bytes": extracted.get("bytesExtracted", 0), "integrity": extracted.get("integrity")}
                if extracted else None
            )
            if mod_transfer_result is not None:
                result["modFilesTransfer"] = {
                    key: value for key, value in mod_transfer_result.items()
                    if key not in {"createdStagingFolders", "replacedStagingFolders", "stagingBackupRoot"}
                }
        progress(6, 6, _tr_source("Native Vortex Collection import complete"), "phase")
        result["preTransferBackup"] = backup_path
        return {"destination": "Vortex Collection", **result}

    def _set_collection_matching_controls_state(self, state: str) -> None:
        for widget in getattr(self, "_matching_controls", []):
            try:
                widget.configure(state=state)
            except tk.TclError:
                continue

    def _draw_collection_progress(self) -> None:
        """Redraw the overall percentage while keeping the two captions separate."""
        progress = getattr(self, "progress", None)
        if progress is None:
            return
        total = max(0, int(self.progress_total))
        current = max(0, min(int(self.progress_current), total)) if total else 0
        if total:
            progress.set_progress(
                current, total, counter_text=self.progress_counter_text,
            )
        else:
            progress.set_indeterminate()

    def _set_collection_progress(
        self, current: int, total: int, label: str = "",
        counter_text: str | None = None,
    ) -> None:
        self.progress_current = max(0, int(current or 0))
        self.progress_total = max(0, int(total or 0))
        self.progress_label = str(label or "")
        self.progress_counter_text = None if counter_text is None else str(counter_text)
        if self.progress_label:
            self.status_var.set(self.progress_label)
        self._draw_collection_progress()

    def _run_worker(
        self, operation: str, worker: Any, *args: Any,
        manager_names_to_close: list[str] | tuple[str, ...] = (),
    ) -> None:
        if self.worker_running:
            return
        app_busy = getattr(self.app, "_operation_in_progress", None)
        if callable(app_busy) and app_busy():
            messagebox.showwarning(self._t("collection_error_title"), self._t("collection_other_operation_running"))
            return
        self.worker_running = True
        self._cancel_event = threading.Event()
        phase_total = 6 if operation in {"collection-export", "collection-import"} else 1
        self._progress_tracking_state = {
            "operation": operation, "phase_index": 0, "last_percent": 0,
            "phase_total": phase_total, "last_emit_time": 0.0,
        }
        self.progress_current = 0
        self.progress_total = 100
        self.progress_label = ""
        self.progress_counter_text = None
        self.run_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self._set_collection_matching_controls_state("disabled")
        self.progress.set_indeterminate()
        self.status_var.set(self._t("collection_working"))
        threading.Thread(
            target=self._worker,
            args=(operation, worker, args, tuple(manager_names_to_close)),
            daemon=True,
        ).start()

    def _worker(
        self, operation: str, worker: Any, args: tuple[Any, ...],
        manager_names_to_close: tuple[str, ...] = (),
    ) -> None:
        lower_current_thread_priority()
        is_source_scan = operation == "scan-vortex-collections"
        if is_source_scan:
            logger, collector = create_deferred_scan_logger(operation)
            logger.addHandler(_CollectionQueueHandler(self.messages))
            cancel_event = self._cancel_event

            def check_cancelled() -> None:
                _check_cancelled(cancel_event)

            def report_progress(current: int, total: int, label: str, unit: str = "step") -> None:
                check_cancelled()
                self._queue_progress_message(current, total, label, unit)
            context = SimpleNamespace(
                logger=logger, progress=report_progress, cancel_event=cancel_event,
                check_cancelled=check_cancelled, mutation_started=False,
            )
            result = None
            error: Exception | None = None
            cancelled = False
            try:
                if manager_names_to_close:
                    remaining = close_running_mod_managers(
                        manager_names=manager_names_to_close, timeout=25.0, poll_interval=0.5,
                    )
                    check_cancelled()
                    if remaining:
                        raise CollectionTransferError(
                            _tr_source("The Collection scan was stopped because the requested manager did not exit: {manager}. Close it completely, including its system-tray process, and scan again.", manager=" and ".join(remaining))
                        )
                result = worker(context, *args)
                check_cancelled()
            except OperationCancelled:
                cancelled = True
                logger.info("Collection scan cancelled by user.")
            except Exception as exc:
                error = exc
                logger.exception("Collection source scan failed: %s", exc)
            finally:
                # Buffer and close before publishing completion. This prevents
                # the next user action from racing ahead of the scan preamble.
                self.app._store_deferred_scan_logs(operation, collector.entries)
                finish_deferred_scan_logger(logger)
            if cancelled:
                self.messages.put(("cancelled", operation, None, False, ""))
            elif error is None:
                self.messages.put(("done", operation, result, None))
            else:
                self.messages.put(("error", str(error), None))
            return

        context = start_run(
            self.app.project_root / "logs", operation=operation,
            deferred_scan_logs=self.app._take_deferred_scan_logs(),
        )
        context.logger.addHandler(_CollectionQueueHandler(self.messages))
        cancel_event = self._cancel_event

        def check_cancelled() -> None:
            _check_cancelled(cancel_event)

        def report_rollback_progress(current: int, total: int, label: str, unit: str = "rollback") -> None:
            try:
                denominator = max(1, int(total or 0))
                numerator = max(0, min(int(current or 0), denominator))
            except (TypeError, ValueError, OverflowError):
                numerator, denominator = 0, 1
            percent = min(100, int(numerator * 100 / denominator))
            counter = f"Rollback {numerator}/{denominator}"
            self.messages.put(("rollback-progress", percent, 100, str(label), counter))

        def report_progress(current: int, total: int, label: str, unit: str = "step") -> None:
            if str(unit or "step").casefold() == "rollback":
                report_rollback_progress(current, total, label, unit)
                return
            check_cancelled()
            self._queue_progress_message(current, total, label, unit)

        context.cancel_event = cancel_event
        context.check_cancelled = check_cancelled
        context.created_mod_folders = []
        context.rollback_target_instance = None
        context.progress = report_progress
        context.progress_raw = self._queue_progress_message
        context.confirm = self._request_worker_confirmation
        context.mutation_started = False
        context.rollback_backup_path = None
        context.rollback_manager = None
        context.rollback_temp_dir = None
        context.rollback_backup_persistent = False
        status = "success"
        result: dict[str, Any] | None = None
        error: Exception | None = None
        cancelled = False
        rollback_restored = False
        rollback_failed = False
        rollback_error = ""
        try:
            context.logger.info("Collection operation started: %s", operation)
            if manager_names_to_close:
                manager_label = " and ".join(manager_names_to_close)
                report_progress(0, 1, _tr_source("Waiting for {manager} to close", manager=manager_label), "manager")
                context.logger.info(
                    "Closing approved source manager(s) on the background worker: %s", manager_label,
                )
                remaining = close_running_mod_managers(
                    manager_names=manager_names_to_close, timeout=25.0, poll_interval=0.5,
                )
                check_cancelled()
                if remaining:
                    remaining_label = " and ".join(remaining)
                    raise CollectionTransferError(
                        _tr_source("The Collection export was stopped because the requested manager did not exit: {manager}. Close it completely, including its system-tray process, and retry the export.", manager=remaining_label)
                    )
                context.logger.info("All approved source manager(s) closed successfully: %s", manager_label)
            result = worker(context, *args)
            check_cancelled()
            context.logger.info("Collection operation result: %s", result)
        except OperationCancelled as exc:
            cancelled = True
            status = "cancelled"
            context.logger.warning("Collection operation cancelled by user: %s", exc)
            if operation == "collection-export":
                for output_path in getattr(context, "cancel_cleanup_paths", []):
                    try:
                        candidate = Path(output_path)
                        if candidate.is_file():
                            candidate.unlink()
                            context.logger.info("Removed incomplete export output after cancellation: %s", candidate)
                    except OSError:
                        context.logger.exception("Could not remove incomplete Collection export after cancellation: %s", output_path)
            backup_path = getattr(context, "rollback_backup_path", None)
            if getattr(exc, "rollback_restored", False):
                rollback_restored = True
                context.logger.info("The native Collection worker already restored the pre-import snapshot.")
            elif getattr(context, "mutation_started", False) and backup_path is not None and Path(backup_path).is_file():
                context.logger.warning("Destination changes had started; restoring the verified pre-import snapshot.")
                try:
                    from .backup_manager import restore_manager_backup
                    restored = restore_manager_backup(
                        backup_path, context.logger, create_safety_backup=False,
                        progress_callback=report_rollback_progress,
                    )
                    rollback_restored = True
                    context.logger.warning("Collection cancellation rollback completed: %s", restored.get("restored_roots", []))
                    if getattr(context, "rollback_manager", None) == "MO2" and getattr(context, "created_mod_folders", None):
                        from .transfer import rollback_created_mo2_mod_folders
                        rollback_stats = rollback_created_mo2_mod_folders(
                            context.created_mod_folders, context.rollback_target_instance, context.logger,
                        )
                        context.logger.info("Collections MO2 transaction rollback removed new mod folders: %s", rollback_stats)
                except Exception as restore_exc:
                    rollback_failed = True
                    rollback_error = str(restore_exc)
                    context.logger.exception(
                        "Collection cancellation rollback failed; preserve this backup for manual recovery: %s",
                        backup_path,
                    )
            elif getattr(context, "mutation_started", False):
                rollback_failed = True
                rollback_error = "No verified rollback snapshot was available."
                context.logger.error(rollback_error)
            else:
                context.logger.info("Collection cancellation was honored before destination writes; no rollback was needed.")
        except Exception as exc:
            status = "failed"
            error = exc
            context.logger.exception("Collection operation failed: %s", exc)
            backup_path = getattr(context, "rollback_backup_path", None)
            if getattr(context, "mutation_started", False) and backup_path is not None and Path(backup_path).is_file():
                context.logger.warning("Collection import failed after destination writes began; attempting automatic rollback.")
                try:
                    from .backup_manager import restore_manager_backup
                    restored = restore_manager_backup(
                        backup_path, context.logger, create_safety_backup=False,
                        progress_callback=report_rollback_progress,
                    )
                    rollback_restored = True
                    context.logger.warning("Collection failure rollback completed: %s", restored.get("restored_roots", []))
                    if getattr(context, "rollback_manager", None) == "MO2" and getattr(context, "created_mod_folders", None):
                        from .transfer import rollback_created_mo2_mod_folders
                        rollback_stats = rollback_created_mo2_mod_folders(
                            context.created_mod_folders, context.rollback_target_instance, context.logger,
                        )
                        context.logger.info("Collections MO2 failure rollback removed new mod folders: %s", rollback_stats)
                except Exception as restore_exc:
                    rollback_failed = True
                    rollback_error = str(restore_exc)
                    context.logger.exception(
                        "Collection failure rollback failed; preserve this backup for manual recovery: %s",
                        backup_path,
                    )
            elif getattr(context, "mutation_started", False):
                rollback_failed = True
                rollback_error = "No verified rollback snapshot was available."
                context.logger.error(rollback_error)
        finally:
            temp_dir = getattr(context, "rollback_temp_dir", None)
            preserve_recovery_snapshot = bool(
                status == "failed" and getattr(context, "mutation_started", False) and not rollback_restored
            )
            if temp_dir is not None and Path(temp_dir).exists() and not rollback_failed and not preserve_recovery_snapshot:
                shutil.rmtree(temp_dir, ignore_errors=True)
            elif preserve_recovery_snapshot:
                context.logger.error(
                    "A failure occurred after Collection destination writes may have started; temporary recovery backup preserved: %s",
                    getattr(context, "rollback_backup_path", None),
                )
            # Flush/close every run handler before queuing the terminal event.
            # The UI must not display 100% while late log bursts are still pending.
            finish_run(context, status)
        if cancelled:
            backup_path = str(getattr(context, "rollback_backup_path", None) or "")
            rollback_detail = (
                f"{backup_path or '(unknown backup path)'} — {rollback_error}"
                if rollback_failed else (backup_path if rollback_restored else "")
            )
            self.messages.put((
                "cancelled", operation, context.run_dir, rollback_restored, rollback_detail,
            ))
        elif error is None:
            self.messages.put(("done", operation, result or {}, context.run_dir))
        else:
            self.messages.put(("error", str(error), context.run_dir))

    def _request_worker_confirmation(self, title: str, prompt: str) -> bool:
        """Ask a user question from a worker without touching Tk off-thread."""
        event = threading.Event()
        response: dict[str, Any] = {"accepted": False}
        self.messages.put(("confirmation-request", str(title), str(prompt), event, response))
        event.wait()
        return bool(response.get("accepted", False))

    def _queue_progress_message(self, current: int, total: int, label: str, unit: str = "step") -> None:
        """Queue a phase-scaled update; the terminal event alone owns 100%."""
        tracking_state = getattr(self, "_progress_tracking_state", None)
        if not isinstance(tracking_state, dict):
            tracking_state = {
                "operation": "", "phase_index": 0, "last_percent": 0,
                "last_emit_time": 0.0,
            }
            self._progress_tracking_state = tracking_state
        operation = str(tracking_state.get("operation") or "")
        percent, counter_text = _collection_progress_event(
            operation, tracking_state, current, total, label, unit,
        )
        try:
            total_value = max(0, int(total or 0))
            current_value = max(0, int(current or 0))
            has_count = total_value > 0
        except (TypeError, ValueError, OverflowError):
            total_value = current_value = 0
            has_count = False
        now = time.monotonic()
        last_emit = float(tracking_state.get("last_emit_time", 0.0) or 0.0)
        unit_key = str(unit or "step").strip().casefold()
        # File-level staging may generate thousands of tiny updates. Keep the
        # UI queue bounded like Profile Transfer while never delaying phase
        # boundaries or the last item of a work unit.
        force_emit = (
            last_emit <= 0.0
            or unit_key == "phase"
            or (has_count and current_value >= total_value)
        )
        if not force_emit and now - last_emit < 0.08:
            return
        tracking_state["last_emit_time"] = now
        self.messages.put(("progress", percent, 100 if has_count else 0,
                           str(label), counter_text))

    def _drain(self) -> None:
        """Process a bounded queue slice so large Collection logs cannot stall Tk."""
        max_messages = 60
        max_log_characters = 12 * 1024
        time_budget = 0.006
        started = time.monotonic()
        processed = 0
        pending_log_characters = 0
        pending_logs: list[tuple[str, int | None]] = []

        def flush_logs() -> None:
            nonlocal pending_log_characters
            if pending_logs:
                self._append_logs(pending_logs)
                pending_logs.clear()
                pending_log_characters = 0

        while (
            processed < max_messages
            and pending_log_characters < max_log_characters
            and (processed == 0 or time.monotonic() - started < time_budget)
        ):
            try:
                message = self.messages.get_nowait()
            except queue.Empty:
                break
            processed += 1
            kind = message[0]
            if kind == "log":
                preview = gui_log_preview(message[1])
                pending_logs.append((preview, message[2]))
                pending_log_characters += len(preview) + 1
                continue
            flush_logs()
            if kind == "confirmation-request":
                _kind, title, prompt, event, response = message
                try:
                    response["accepted"] = bool(self._show_centered_confirmation(
                        title, prompt, self._t("profile_overwrite_yes"),
                        self._t("profile_overwrite_cancel"),
                    ))
                except Exception:
                    response["accepted"] = False
                finally:
                    event.set()
            elif kind == "progress":
                _, percent, total, label, counter_text = message
                self._set_collection_progress(
                    percent if total else 0, total, label,
                    counter_text=counter_text if total else None,
                )
            elif kind == "rollback-progress":
                _, percent, total, label, counter_text = message
                self._set_collection_progress(
                    percent if total else 0, total, label, counter_text=counter_text,
                )
            elif kind == "target-profiles-done":
                self._handle_target_profiles_done(message)
            elif kind == "target-profiles-error":
                self._handle_target_profiles_error(message)
            elif kind == "done":
                self.worker_running = False
                self.run_button.configure(state="normal")
                self.cancel_button.configure(state="disabled")
                self._cancel_event = None
                self._set_collection_matching_controls_state("normal")
                operation, result, log_dir = message[1], message[2], message[3]
                self._set_collection_progress(100, 100, self._t("progress_complete"), counter_text="100%")
                if operation == "scan-vortex-collections":
                    self._scan_worker_result(result)
                    self.status_var.set(self._t("collection_scan_finished"))
                else:
                    self.status_var.set(self._t("collection_done_status").format(log=log_dir))
                    if operation == "collection-export" and result.get("defaultOutputFolder"):
                        next_output = result.get("nextOutputPath")
                        if next_output:
                            self.export_output_path_var.set(str(next_output))
                    messagebox.showinfo(self._t("collection_done_title"), self._format_result(result))
                    if result.get("collectionName"):
                        self.new_collection_name_var.set(str(result["collectionName"]))
            elif kind == "cancelled":
                self.worker_running = False
                self.run_button.configure(state="normal")
                self.cancel_button.configure(state="disabled")
                self._cancel_event = None
                self._set_collection_matching_controls_state("normal")
                _operation, log_dir, rollback_restored, rollback_detail = message[1:]
                if rollback_detail and not rollback_restored:
                    status_text = _tr_source("Cancelled, but restoring the previous backup failed. Keep this backup for recovery: {detail}").format(detail=rollback_detail)
                    self.status_var.set(status_text)
                    self.progress.set_status(status_text)
                    self._append_log(status_text, logging.ERROR)
                elif rollback_restored:
                    status_text = _tr_source("Cancelled — previous destination backup restored successfully.")
                    self._set_collection_progress(100, 100, status_text, counter_text=_tr_source("Rollback complete"))
                    self._append_log(status_text, logging.WARNING)
                else:
                    status_text = _tr_source("Cancelled before destination changes; no rollback was needed.")
                    self.status_var.set(status_text)
                    self.progress.set_idle(status_text)
                    self._append_log(status_text, logging.WARNING)
            elif kind == "error":
                self.worker_running = False
                self.progress_counter_text = None
                self.run_button.configure(state="normal")
                self.cancel_button.configure(state="disabled")
                self._cancel_event = None
                self._set_collection_matching_controls_state("normal")
                if message[2] is None:
                    failure_status = self._t("collection_scan_failed_deferred")
                else:
                    failure_status = self._t("collection_failed_status").format(log=message[2])
                self.status_var.set(failure_status)
                # Keep the left status caption visible on failure, as in
                # Profile Transfer, instead of blanking the whole display.
                self.progress.set_indeterminate(failure_status)
                handled, _closed = close_manager_from_guard_error(
                    self, self._t, message[1], status_var=self.status_var,
                )
                if not handled:
                    messagebox.showerror(self._t("collection_error_title"), message[1])
        flush_logs()
        # Yield back to Tk frequently while draining; retain message order and
        # never drop queued log lines. Idle polling can remain comparatively slow.
        self.after(10 if not self.messages.empty() else 120, self._drain)

    def _append_logs(self, entries: list[tuple[str, int | None]]) -> None:
        """Insert many log lines in a few Tk calls and keep the widget bounded."""
        if not entries:
            return
        try:
            follow_tail = float(self.log_text.yview()[1]) >= 0.98
        except (tk.TclError, ValueError, TypeError):
            follow_tail = True
        segments: list[tuple[str | None, list[str]]] = []
        for line, level in entries:
            tag = "ERROR" if level and level >= logging.ERROR else "WARNING" if level and level >= logging.WARNING else None
            if not segments or segments[-1][0] != tag:
                segments.append((tag, [line]))
            else:
                segments[-1][1].append(line)
        self.log_text.configure(state="normal")
        for tag, lines in segments:
            payload = "\n".join(lines) + "\n"
            if tag:
                self.log_text.insert("end", payload, tag)
            else:
                self.log_text.insert("end", payload)
        self._log_line_count += len(entries)
        overflow = self._log_line_count - self._max_log_lines
        if overflow > 0:
            self.log_text.delete("1.0", f"{overflow + 1}.0")
            self._log_line_count -= overflow
        self.log_text.configure(state="disabled")
        if follow_tail:
            self.log_text.see("end")

    def _append_log(self, line: str, level: int | None = None) -> None:
        self._append_logs([(line, level)])

    @staticmethod
    def _format_result(result: dict[str, Any]) -> str:
        lines = [f"Destination: {result.get('destination', 'Collection package')}"]
        for key in ("collectionName", "collectionId", "rules", "requiredRules", "recommendedRules",
                    "mods", "matchedDownloads", "profileId", "repaired", "alreadyPresent", "skipped",
                    "output", "backupPath", "preTransferBackup", "integrity"):
            if result.get(key) is not None:
                lines.append(f"{key}: {result[key]}")
        if result.get("mo2Result"):
            lines.append(f"MO2 result: {result['mo2Result']}")
        return "\n".join(lines)
