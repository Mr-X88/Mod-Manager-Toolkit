"""Profile transfer dialog for MO2 and Vortex (file-based, no MO2 plugin)."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from .localization import translate_source_text as _tr_source

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import webbrowser
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any

from .desktop_export import export_vortex_profile
from .logging_setup import (
    attach_mod_matching_log_handler, create_deferred_scan_logger,
    finish_deferred_scan_logger, finish_run, start_run, write_summary,
    gui_log_preview, mod_tools_notice, no_effect_notice,
)
from .selection import DEFAULT_SELECTION, SELECTION_UI_GROUPS
from .privacy import redact_sensitive_text
from .profile_data import profile_data_metadata
from .bundle import inspect_bundle
from .transfer import (
    _manifest_and_members,
    export_mo2_bundle,
    import_bundle_to_mo2_profile,
    inspect_mo2_instance,
    prepare_vortex_handoff,
    resolve_mo2_instance, detect_mo2_instance, discover_mo2_executable, mo2_instance_paths,
)
from .vortex_files import (
    VortexStateFile, discover_vortex_state_file,
    load_vortex_state, summarize_vortex_state, resolve_vortex_user_data_folder,
    resolve_vortex_live_user_data_folder,
)
from .vortex_leveldb import (
    VortexLevelDBError, load_vortex_leveldb_state,
    load_vortex_leveldb_discovery_state,
)
from .mo2_instance import remember_mo2_instance
from .game_identity import GameIdentity, identity_from_mo2, identity_from_vortex
from .vortex_cli import (
    create_bridge_vortex_cli_merge_preflight,
    migrate_mo2_profile_to_vortex,
    read_vortex_state_via_cli,
)
from .vortex_database import migrate_mo2_profile_to_vortex_direct_db
from .vortex_direct import (
    DirectVortexMigrationError,
    inspect_vortex_deployment_manifest_structure,
    ensure_mod_managers_closed,
    find_running_mod_managers,
    close_running_mod_managers,
    clear_stale_vortex_leveldb_lock,
    create_vortex_database_snapshot,
    persist_vortex_state_backups,
    discover_vortex_executable,
    ensure_vortex_profile_management_enabled,
    enable_vortex_profile_management,
    vortex_profile_management_enabled,
    find_vortex_profile_by_name,
    _resolve_vortex_game_id,
)
from .gui import QueueLogHandler, format_source_profile_counts
from .manager_dialogs import (
    confirm_and_close_running_mod_managers, close_manager_from_guard_error,
    required_managers_for_transfer, request_manager_close_async,
)
from .progress_steps import FINISH_STEPS, StepNumbers
from .progress_style import ProgressDisplay
from .vortex_order_rules import (
    ORDER_RULE_STORAGE_CHOICE_VISIBLE, ORDER_RULE_STORAGE_GLOBAL,
    ORDER_RULE_STORAGE_PROFILE, effective_order_rule_storage,
)
from .worker_runtime import OperationCancelled, check_cancelled as _check_cancelled, lower_current_thread_priority, set_thread_cancel_event
from .mod_tools import ensure_tool_list
from .root_injector import (
    annotate_manifest_for_root_mods,
    ensure_root_mod_list,
    is_root_builder_installed,
    load_root_mod_ids,
    resolve_vortex_game_root,
    user_root_mod_list_root,
)
from .vortex_instance import (
    find_vortex_instance_shortcut,
    launch_vortex_instance_shortcut,
    _create_windows_shortcut,
    prepare_vortex_instance,
    vortex_instance_requires_first_launch,
)





def default_vortex_user_data_root() -> Path:
    """Return the standard user-scoped Vortex data folder (instance 1)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return (Path(appdata).expanduser() / "Vortex").resolve()
    return (Path.home() / "AppData" / "Roaming" / "Vortex").resolve()


def _vortex_source_state_read_mode(source_path: str | Path) -> str:
    """Choose source access from its actual state.v2 layout, not target settings.

    Directory-backed databases are read directly as LevelDB. File-backed
    databases are read through Vortex CLI. JSON backups are fallback-only when
    no live state.v2 database is available.
    """
    live_root = resolve_vortex_live_user_data_folder(source_path)
    database = live_root / "state.v2"
    try:
        if database.is_file():
            return "cli_merge"
        if database.is_dir():
            return "direct_db"
    except OSError:
        pass
    return "json_snapshot"


def _vortex_source_scan_matches_current_source(
    source_scan: Any, source_snapshot: Any, source_path: str | Path,
) -> bool:
    """Check whether a completed Vortex source scan still matches its source.

    The source read mode is determined by the selected source's actual
    ``state.v2`` layout. It is intentionally independent from
    ``vortex_write_method_var``, which controls only how a Vortex destination
    is written. Changing the destination write method must not invalidate an
    otherwise valid Vortex source scan.
    """
    if not isinstance(source_scan, dict) or source_scan.get("manager") != "vortex":
        return False
    scanned_root = getattr(source_snapshot, "root", None)
    if scanned_root is None:
        return False
    try:
        selected_root = Path(source_path).expanduser().resolve()
        scanned_root_path = Path(scanned_root).expanduser().resolve()
        if scanned_root_path != selected_root:
            return False
        current_read_mode = _vortex_source_state_read_mode(selected_root)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    return str(source_scan.get("read_method") or "") == current_read_mode


def vortex_instance_data_container(executable: str | Path | None = None) -> Path:
    """Resolve the sibling Vortex Data folder used for isolated instances."""
    raw = str(executable or "").strip().strip('"')
    if raw:
        path = Path(raw).expanduser()
        if path.is_file() or path.suffix.casefold() == ".exe":
            return (path.resolve().parent.parent / "Vortex Data").resolve()
    # No machine-specific installation path is embedded in the application.
    # Resolve from the detected installation or require the user to select it.
    try:
        detected = discover_vortex_executable()
    except (FileNotFoundError, OSError, RuntimeError, ValueError):
        raise FileNotFoundError(
            "Vortex could not be detected automatically. Select the Vortex.exe "
            "or an existing Vortex Data folder to resolve isolated instances."
        ) from None
    return (detected.resolve().parent.parent / "Vortex Data").resolve()


def vortex_instance_user_data_path(instance_number: int, executable: str | Path | None = None) -> Path:
    number = int(instance_number)
    if number == 1:
        return default_vortex_user_data_root()
    if not 2 <= number <= 10:
        raise ValueError("Vortex instance selection must be between 1 and 10.")
    return (vortex_instance_data_container(executable) / f"Instance{number}").resolve()


def infer_vortex_instance_number(path: str | Path | None) -> int:
    """Infer the selector value from a known default/isolated Vortex path."""
    if not str(path or "").strip():
        return 1
    try:
        selected = Path(str(path).strip().strip('"')).expanduser().resolve()
        if os.path.normcase(str(selected)).casefold() == os.path.normcase(
            str(default_vortex_user_data_root())
        ).casefold():
            return 1
        match = re.fullmatch(r"Instance(10|[2-9])", selected.name, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    except (OSError, RuntimeError, ValueError):
        pass
    return 1


def _load_vortex_target_state_for_profile_preflight(
    target_user_data: str | Path,
    write_method: str,
    logger: logging.Logger,
    vortex_executable: str | Path | None = None,
) -> dict[str, Any]:
    """Read the target state for the checks before a transfer.

    The database is the exact and fast source for both methods. When it cannot be
    read, only the CLI method may ask Vortex itself through ``--get``; the direct
    method stops, because it could not write either. An old JSON backup is never
    used, since it may not contain a profile which exists today.
    """
    target_root = resolve_vortex_user_data_folder(target_user_data)
    cli_allowed = str(write_method or "").casefold() == "cli_merge"
    if (target_root / "state.v2").is_dir():
        clear_stale_vortex_leveldb_lock(target_root, logger)
        try:
            return load_vortex_leveldb_state(target_root, logger)
        except VortexLevelDBError as exc:
            if not cli_allowed:
                raise
            logger.warning("Could not read state.v2 for the profile-name check; asking Vortex through --get: %s", exc)
    elif not cli_allowed:
        raise DirectVortexMigrationError(
            f"The direct method needs a Vortex state.v2 folder (LevelDB), which {target_root} does not contain.")
    return read_vortex_state_via_cli(target_root, logger, executable=vortex_executable)


def _save_fresh_vortex_state(
    target: Path, write_method: str, logger: logging.Logger, vortex_executable: str | Path | None,
) -> Any | None:
    """Export the current Vortex state before a transfer with the selected method only."""
    from .backup_manager import default_backup_directory
    if write_method == "direct_db":
        return create_vortex_database_snapshot(target, default_backup_directory(), logger)
    return create_bridge_vortex_cli_merge_preflight(
        target, default_backup_directory(), logger, vortex_executable=vortex_executable,
    )


def _inspect_vortex_target_profile_for_overwrite(
    target_user_data: str | Path,
    game_identity: GameIdentity,
    target_profile_name: str,
    write_method: str,
    logger: logging.Logger,
    vortex_executable: str | Path | None = None,
) -> tuple[dict[str, Any], tuple[str, dict[str, Any]] | None]:
    """Return the target state and a same-name profile, if there is one."""
    state = _load_vortex_target_state_for_profile_preflight(
        target_user_data, write_method, logger, vortex_executable,
    )
    game_id = _resolve_vortex_game_id(
        state, game_identity.vortex_id, game_identity.domain,
    )
    existing = find_vortex_profile_by_name(state, game_id, target_profile_name)
    return state, existing


def _vortex_source_fingerprint(source_path: Path, read_method: str, snapshot: Any = None) -> tuple[Any, ...] | None:
    """Return a cheap change detector for the exact Vortex source scanned.

    LevelDB uses its data-file inventory rather than hashing the full database;
    JSON snapshots use file identity, size and nanosecond modification time.
    A missing/unreadable fingerprint disables reuse and falls back to a fresh read.
    """
    try:
        database = (Path(source_path).expanduser().resolve() / "state.v2")
        use_database_fingerprint = (
            str(read_method or "").casefold() == "direct_db"
            or (getattr(snapshot, "kind", None) == "bridge-generated-vortex-cli-json" and database.is_file())
        )
        if use_database_fingerprint:
            if database.is_file():
                entries = []
                for path in (database, Path(str(database) + ".wal"), Path(str(database) + ".tmp")):
                    try:
                        if path.is_file():
                            stat_result = path.stat()
                            entries.append((path.name, stat_result.st_size, stat_result.st_mtime_ns,
                                            getattr(stat_result, "st_ino", 0)))
                    except OSError:
                        continue
                return ("vortex-state-file", str(database), tuple(sorted(entries))) if entries else None
            if not database.is_dir():
                return None
            entries: list[tuple[Any, ...]] = []
            with os.scandir(database) as iterator:
                for entry in iterator:
                    name = str(entry.name)
                    # LOCK and LevelDB diagnostic logs are not persisted Redux
                    # state. Ignoring them avoids false cache misses after a
                    # clean database open/close; CURRENT/MANIFEST/table files
                    # still detect logical database changes.
                    if name.casefold() == "lock" or name.casefold() == "log" or name.casefold().startswith("log."):
                        continue
                    stat_result = entry.stat(follow_symlinks=False)
                    entries.append((
                        name, stat_result.st_mode, stat_result.st_size,
                        stat_result.st_mtime_ns, getattr(stat_result, "st_ino", 0),
                    ))
            return ("leveldb", str(database), tuple(sorted(entries)))

        snapshot_path = getattr(snapshot, "path", None)
        if snapshot_path is None:
            return None
        path = Path(snapshot_path).expanduser().resolve()
        stat_result = path.stat()
        if not path.is_file():
            return None
        return (
            "json", str(path), stat_result.st_size, stat_result.st_mtime_ns,
            getattr(stat_result, "st_ino", 0),
        )
    except (OSError, RuntimeError, ValueError):
        return None


def _user_settings_path() -> Path | None:
    """Return the per-user settings path, independent of the extracted app folder."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata) / "MO2VortexTransferBridge" / "settings.json"


DEFAULT_MOD_MATCHING_ROWS = [["file_id", "nexus_mod_id"], ["archive_filename", "archive_file_size"], ["name", "version"]]
MOD_MATCHING_FILTERS = ("file_id", "nexus_mod_id", "archive_filename", "archive_file_size", "archive_hash", "name", "version")


def _read_user_settings() -> dict[str, Any]:
    settings_path = _user_settings_path()
    if settings_path is None or not settings_path.is_file():
        return {}
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


def _write_user_settings(updates: dict[str, Any]) -> None:
    """Persist only approved non-path preferences; never retain manager paths."""
    settings_path = _user_settings_path()
    if settings_path is None:
        return
    existing = _read_user_settings()
    data: dict[str, Any] = {}
    rows = existing.get("mo2_matching_rows")
    if isinstance(rows, list):
        data["mo2_matching_rows"] = rows
    collection_rows = existing.get("collections_matching_rows")
    if isinstance(collection_rows, list):
        data["collections_matching_rows"] = collection_rows
    for key, value in updates.items():
        if key == "mo2_matching_rows" and isinstance(value, list):
            data[key] = value
        elif key == "collections_matching_rows" and isinstance(value, list):
            data[key] = value
    try:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = settings_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, settings_path)
    except OSError:
        return


def _default_vortex_write_method() -> str:
    """Every start selects the direct database; only a missing package selects the CLI.

    A changed selection is valid until the program closes and is not saved.
    """
    return "cli_merge" if os.environ.get("MVTB_PLYVEL_NEXT_AVAILABLE") == "0" else "direct_db"


def _separator_option_states(target_manager: str, requires_separators: bool) -> tuple[bool, bool]:
    """Return enabled states for the two MO2-only separator options.

    Creating MO2 requirement-level separators and cleaning native MO2
    separator folders only make sense when MO2 is the transfer destination.
    The cleanup option is additionally unavailable while requirement-level
    separators are being created because those choices are mutually exclusive.
    """
    target_is_mo2 = str(target_manager or "").strip().casefold() == "mo2"
    return target_is_mo2, target_is_mo2 and not bool(requires_separators)


def _selection_for_transfer_target(
    selection: dict[str, Any], target_manager: str,
) -> dict[str, Any]:
    """Prevent MO2-only separator actions from leaking into Vortex-target jobs."""
    result = dict(selection)
    if str(target_manager or "").strip().casefold() != "mo2":
        result["requires_separators"] = False
        result["clean_all_separators"] = False
    elif bool(result.get("requires_separators", False)):
        result["clean_all_separators"] = False
    return result


def _resolve_exclusive_mod_file_modes(
    transfer_mod_files: bool, archive_file_installer: bool, *, activated: str,
) -> tuple[bool, bool]:
    """Keep direct mod-folder copying and native archive installation exclusive.

    Both modes may be disabled. When a user enables one mode while the other
    is active, the newly selected mode wins.
    """
    direct = bool(transfer_mod_files)
    archive = bool(archive_file_installer)
    if direct and archive:
        if activated == "archive_file_installer":
            direct = False
        elif activated == "mod_files":
            archive = False
        else:
            raise ValueError(f"Unknown mod-file transfer mode: {activated!r}")
    return direct, archive


def _should_offer_target_manager_launch(
    source_manager: str, target_manager: str, result: dict[str, Any] | None = None,
) -> bool:
    """Offer an explicit launch prompt after a successful cross-manager transfer.

    Both MO2 and Vortex destinations require user confirmation. Prepared
    handoff packages are not completed imports and must never trigger the prompt.
    """
    source = str(source_manager or "").strip().casefold()
    target = str(target_manager or "").strip().casefold()
    if source not in {"mo2", "vortex"} or target not in {"mo2", "vortex"} or source == target:
        return False
    if result is None:
        return True
    if not isinstance(result, dict):
        return False

    operation = str(result.get("operation") or "").strip().casefold()
    status = str(result.get("status") or "").strip().casefold()
    transfer_status = str(result.get("transferStatus") or "").strip().casefold()
    if operation in {"handoff_prepared", "vortex_handoff", "prepare_vortex_handoff"} or status in {
        "handoff_prepared", "handoff_prepared_with_missing_archives",
    }:
        return False
    unsuccessful = {"failed", "error", "cancelled", "canceled", "rolled_back"}
    if status in unsuccessful or transfer_status in unsuccessful:
        return False

    successful_statuses = {
        "created", "created_with_warnings", "success", "completed", "completed_with_warnings",
    }
    return status in successful_statuses or transfer_status in successful_statuses


def _target_manager_launch_label(target_manager: str) -> str:
    """Return the user-facing manager name used by the launch confirmation."""
    return "Vortex" if str(target_manager or "").strip().casefold() == "vortex" else "Mod Organizer 2 (MO2)"


def _normalize_saved_matching_rows(value: Any) -> list[list[str]]:
    if not isinstance(value, list):
        return [row[:] for row in DEFAULT_MOD_MATCHING_ROWS]
    rows: list[list[str]] = []
    for raw_row in value:
        if not isinstance(raw_row, list):
            continue
        row = []
        for raw_filter in raw_row:
            key = str(raw_filter or "").strip().casefold()
            if key in MOD_MATCHING_FILTERS and key not in row:
                row.append(key)
        if row:
            rows.append(row)
    return rows or [row[:] for row in DEFAULT_MOD_MATCHING_ROWS]


def _matching_filter_key_from_combo_index(index: int) -> str | None:
    """Resolve a filter from its stable Combobox position, never its translated label."""
    if not isinstance(index, int) or index < 0 or index >= len(MOD_MATCHING_FILTERS):
        return None
    return MOD_MATCHING_FILTERS[index]


def _matching_filter_is_duplicate(
    row_filters: list[str], box_index: int, selected_key: str, current_key: str
) -> bool:
    """Return true only for a user change that duplicates another box in the row."""
    if selected_key == current_key:
        return False
    if not 0 <= box_index < len(row_filters):
        return False
    return selected_key in row_filters[:box_index] + row_filters[box_index + 1:]



def _apply_matching_filter_selection(
    rows: list[list[str]], row_index: int, box_index: int, selected_key: str | None
) -> tuple[str, str | None]:
    """Apply a real Combobox choice against the CURRENT model value.

    Return (status, current_key), where status is changed, unchanged, duplicate,
    or invalid. The current value is deliberately read from ``rows`` at event
    time; it must not be captured when the widget is first rendered because the
    same widget remains alive after a successful selection change.
    """
    if not (0 <= row_index < len(rows)):
        return "invalid", None
    if not (0 <= box_index < len(rows[row_index])):
        return "invalid", None
    current_key = rows[row_index][box_index]
    if selected_key not in MOD_MATCHING_FILTERS:
        return "invalid", current_key
    if selected_key == current_key:
        return "unchanged", current_key
    if _matching_filter_is_duplicate(rows[row_index], box_index, selected_key, current_key):
        return "duplicate", current_key
    rows[row_index][box_index] = selected_key
    return "changed", selected_key


def _next_matching_row_filter(rows: list[list[str]]) -> str:
    """Choose a useful filter for a newly added fallback row."""
    used_filters = {key for row in rows for key in row}
    return next(
        (key for key in ("archive_filename", "archive_hash", "nexus_mod_id", "file_id", "name", "version")
         if key not in used_filters),
        "nexus_mod_id",
    )


def _load_saved_matching_rows() -> list[list[str]]:
    """Load Profile Transfer's current saved Mod Matching rows."""
    settings = _read_user_settings()
    return _normalize_saved_matching_rows(settings.get("mo2_matching_rows"))


def _save_matching_rows(rows: list[list[str]]) -> None:
    _write_user_settings({
        "mo2_matching_rows": _normalize_saved_matching_rows(rows),
    })


def _load_saved_collection_matching_rows() -> list[list[str]]:
    """Load Collections' independent current Mod Matching rows."""
    settings = _read_user_settings()
    return _normalize_saved_matching_rows(settings.get("collections_matching_rows"))


def _save_collection_matching_rows(rows: list[list[str]]) -> None:
    """Persist Collection-only matching rows without mutating Profile Transfer."""
    _write_user_settings({
        "collections_matching_rows": _normalize_saved_matching_rows(rows),
    })


def _profile_transfer_phase_order(
    backup_enabled: bool,
    manifest_enabled: bool = False,
) -> tuple[str, ...]:
    """Return the visible phases for the options and actual target operation."""
    phases = ["scan", "transfer", "profile_data"]
    if manifest_enabled:
        phases.append("manifest")
    if backup_enabled:
        phases.insert(0, "backup")
    return tuple(phases)


def _profile_transfer_steps(
    *, source_manager: str, selection: dict[str, Any], archive_file_installer: bool,
    manifest_enabled: bool, target_manager: str = "", direct_vortex: bool = True,
) -> tuple[str, ...]:
    """Return every operation of this transfer, each with a number of its own."""
    from_mo2 = source_manager.casefold() == "mo2"
    rules = bool(selection.get("mod_rules", True))
    steps = ["backup", "scan"]
    if selection.get("fomod", True):
        steps.append("scan_fomod")
    if source_manager.casefold() == "vortex" and selection.get("mod_rules", True):
        steps.append("scan_conflicts")
    steps.append("transfer")
    if archive_file_installer:
        steps.extend(("archive_install", "metadata_apply"))
    if target_manager.casefold() == "vortex" and direct_vortex:
        needed = {
            "archive_check": selection.get("archive", True),
            "fomod_write": selection.get("fomod", True),
            "overwrite_check": from_mo2 and rules,
            "file_commit": selection.get("mod_files", False),
            "staging_rules": from_mo2 and rules,
        }
        steps.extend(step for step in FINISH_STEPS if needed.get(step, True))
    steps.append("profile_data")
    if manifest_enabled:
        steps.append("manifest")
    return tuple(steps)


# The unit behind the label of the bar; these texts exist in every language.
_STAGE_UNITS = {"scan_fomod": "fomod_archive_check", "scan_conflicts": "scan", **dict.fromkeys(FINISH_STEPS, "transfer")}
_SCAN_STEPS = {"file-conflicts": "scan_conflicts", "fomod_archive_check": "scan_fomod"}


def _profile_transfer_phase_position(
    phase: str,
    backup_enabled: bool,
    manifest_enabled: bool = False,
) -> tuple[int, int] | None:
    """Return the one-based phase index and total for the selected plan."""
    phases = _profile_transfer_phase_order(backup_enabled, manifest_enabled)
    phase_key = str(phase).casefold()
    if phase_key == "complete":
        phase_key = phases[-1]
    try:
        return phases.index(phase_key) + 1, len(phases)
    except ValueError:
        return None


def _profile_transfer_progress_percent(
    current: int,
    total: int,
    phase: str,
    *,
    backup_enabled: bool = False,
    manifest_enabled: bool = False,
    completed: bool = False,
    steps: tuple[str, ...] | None = None,
) -> int:
    """Map each logical phase into its own equal-width 0-100% segment.

    For five phases the segments are 0-19, 20-39, 40-59, 60-79 and 80-99.
    The explicit completion event alone sets the bar to 100%.
    """
    phase_key = str(phase).casefold()
    if phase_key == "complete":
        return 100
    if steps is not None:
        position = (steps.index(phase_key) + 1, len(steps)) if phase_key in steps else None
    else:
        position = _profile_transfer_phase_position(
            phase_key, backup_enabled, manifest_enabled,
        )
    if position is None:
        return 0
    phase_index, phase_total = position
    segment_start = ((phase_index - 1) * 100) // phase_total
    segment_end = (phase_index * 100) // phase_total - 1
    try:
        denominator = max(0, int(total))
        numerator = max(0, int(current))
    except (TypeError, ValueError, OverflowError):
        denominator = numerator = 0
    ratio = 1.0 if completed else (min(1.0, numerator / denominator) if denominator else 0.0)
    segment_width = max(1, segment_end - segment_start + 1)
    percent = segment_start + int(ratio * segment_width)
    return max(segment_start, min(segment_end, percent))


def _format_profile_transfer_progress_counter(
    progress_info: dict[str, Any] | None,
    translate: Any,
) -> str:
    """Format the independent phase/counter caption above the progress bar."""
    if not isinstance(progress_info, dict):
        return ""
    phase = str(progress_info.get("phase") or "").casefold()
    kind = str(progress_info.get("kind") or "mods").casefold()
    backup_enabled = bool(progress_info.get("backup_enabled", False))
    manifest_enabled = bool(progress_info.get("manifest_enabled", False))
    try:
        current = max(0, int(progress_info.get("current", 0) or 0))
        total = max(0, int(progress_info.get("total", 0) or 0))
    except (TypeError, ValueError, OverflowError):
        current = total = 0
    current = min(current, total) if total else 0

    if phase == "backup":
        if not backup_enabled:
            return ""
        key = "transfer_progress_create_backup"
        manager = str(progress_info.get("manager") or "").strip()
    elif phase == "rollback":
        key = "transfer_progress_rollback"
        manager = ""
    elif phase == "scan":
        scan_keys = {
            "file-conflicts": "transfer_progress_scan_conflicts",
            "fomod_archive_check": "transfer_progress_scan_fomod",
            "scan": "transfer_progress_scan_mods",
            "mods": "transfer_progress_scan_mods",
        }
        key = scan_keys.get(kind, "transfer_progress_scan_items")
        manager = ""
    elif phase in {"scan_fomod", "scan_conflicts", "archive_install", "metadata_apply", *FINISH_STEPS}:
        key = f"transfer_progress_{phase}"
        manager = ""
    elif phase == "transfer":
        key = "transfer_progress_transfer_mods"
        manager = ""
    elif phase == "profile_data":
        key = "transfer_progress_transfer_data"
        manager = ""
    elif phase == "manifest":
        if not manifest_enabled:
            return ""
        key = "transfer_progress_manifest_check"
        manager = ""
    elif phase == "complete":
        key = "transfer_progress_complete"
        manager = ""
    else:
        return ""

    if phase == "rollback":
        template = str(translate("transfer_progress_rollback"))
        if template == "transfer_progress_rollback":
            template = "Rollback {current}/{total}"
        try:
            return template.format(current=current, total=total)
        except (KeyError, ValueError):
            return f"Rollback {current}/{total}"

    phase_position = progress_info.get("position") or _profile_transfer_phase_position(
        phase, backup_enabled, manifest_enabled,
    )
    if phase_position is None:
        return ""
    phase_number, phase_total = phase_position
    template = str(translate(key))
    try:
        return template.format(
            phase=phase_number, phase_total=phase_total,
            current=current, total=total, manager=manager,
        )
    except (KeyError, ValueError):
        if key == "transfer_progress_create_backup":
            return f"{phase_number}/{phase_total} Create {manager} Backup".strip()
        if key == "transfer_progress_complete":
            return f"{phase_number}/{phase_total} Transfer complete"
        if key == "transfer_progress_rollback":
            return f"Rollback {current}/{total}"
        if key == "transfer_progress_manifest_check":
            return f"{phase_number}/{phase_total} Quick manifest structure check: {current}/{total}"
        return f"{phase_number}/{phase_total} {current}/{total}"


def _build_transfer_progress_plan(
    manifest: dict[str, Any],
    members: dict[str, bytes],
    target_manager: str,
    *,
    handoff: bool = False,
) -> dict[str, Any]:
    """Calculate the visible progress denominator from the actual bundle.

    One unit is one profile mod successfully matched/staged. Selected profile
    data is counted once per available category (saves, game INIs and plugin
    order).
    """
    extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    selection = extensions.get("transferSelection") if isinstance(extensions.get("transferSelection"), dict) else {}
    profile = next((item for item in manifest.get("profiles", []) if isinstance(item, dict)), {})
    raw_entries = profile.get("mods") if isinstance(profile.get("mods"), list) else []
    membership_selected = bool(selection.get("profile_membership", True))
    if handoff:
        # The handoff builder processes every manifest mod when looking for
        # source archives, including records not present in active membership.
        mod_entries = [item for item in manifest.get("mods", []) if isinstance(item, dict)]
    elif not membership_selected:
        mod_entries = []
    else:
        # Count profile members independently of whether their active/disabled
        # state is selected for transfer. Omitted status still keeps membership.
        mod_entries = [item for item in raw_entries if isinstance(item, dict)]

    data_units: list[str] = []
    profile_data = profile_data_metadata(profile)
    save_members = profile_data.get("saveFiles") if isinstance(profile_data.get("saveFiles"), list) else []
    ini_members = profile_data.get("gameSettingsFiles") if isinstance(profile_data.get("gameSettingsFiles"), list) else []
    if selection.get("save_games", True) and profile_data.get("localSaves") and any(name in members for name in save_members):
        data_units.append("save_games")
    if selection.get("game_settings", True) and profile_data.get("localSettings") and any(name in members for name in ini_members):
        data_units.append("game_settings")
    profile_settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
    plugin_order_files = profile_data.get("pluginOrderFiles") if isinstance(profile_data.get("pluginOrderFiles"), list) else []
    if selection.get("plugin_order", True) and (
        any(name in members for name in plugin_order_files)
        or bool(profile.get("pluginOrder")) or (
            isinstance(profile_settings.get("pluginsTxt"), str)
            and profile_settings.get("pluginsTxt").strip()
        )
    ):
        data_units.append("plugin_order")

    mod_total = len(mod_entries)
    total = mod_total + len(data_units)
    return {
        "modTotal": mod_total,
        "dataUnits": tuple(data_units),
        "dataTotal": len(data_units),
        "total": total,
    }


def _build_transfer_progress_breakdown(progress_state: dict[str, Any]) -> list[dict[str, Any]]:
    """Build user-facing per-category results; collections are deliberately not a transfer unit."""
    plan = progress_state.get("plan") if isinstance(progress_state.get("plan"), dict) else {}
    if not plan:
        return []
    mod_total = max(0, int(plan.get("modTotal", 0) or 0))
    mod_completed = max(0, min(mod_total, int(progress_state.get("mods_completed", 0) or 0)))
    rows: list[dict[str, Any]] = []
    if mod_total:
        rows.append({"key": "mods", "completed": mod_completed, "total": mod_total})

    data_units = set(plan.get("dataUnits", ()))
    completed_units = set(progress_state.get("data_completed", set()))
    for unit_key in ("plugin_order", "save_games", "game_settings"):
        if unit_key in data_units:
            rows.append({
                "key": unit_key,
                "completed": 1 if unit_key in completed_units else 0,
                "total": 1,
            })
    return rows




def _collect_transfer_issue_rows(
    result: dict[str, Any], manifest: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Collect every mod-level issue without dropping secondary missing lists."""
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    archive_to_mods: dict[str, list[str]] = {}
    if isinstance(manifest, dict):
        records = manifest.get("mods") if isinstance(manifest.get("mods"), list) else []
        for record in records:
            if not isinstance(record, dict):
                continue
            archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
            filename = str(archive.get("fileName") or "").replace("\\", "/").rsplit("/", 1)[-1]
            name = str(record.get("name") or record.get("id") or "").strip()
            if filename and name:
                archive_to_mods.setdefault(filename.casefold(), []).append(name)

    def add(name: Any, status: Any, details: Any = "") -> None:
        mod_name = str(name or "").strip() or "(unknown mod)"
        issue = str(status or "unspecified_issue").strip()
        detail_text = str(details or "").strip()
        key = (mod_name.casefold(), issue.casefold(), detail_text.casefold())
        if key in seen:
            return
        seen.add(key)
        row = {"name": mod_name, "status": issue}
        if detail_text:
            row["details"] = detail_text
        rows.append(row)

    unmatched = result.get("unmatchedMods")
    if isinstance(unmatched, list):
        for item in unmatched:
            if isinstance(item, dict):
                add(item.get("name") or item.get("modName") or item.get("modRef"),
                    item.get("status") or item.get("reason"),
                    item.get("details") or item.get("message") or item.get("reasonDetail"))
            elif item:
                add(item, "unmatched")

    missing_targets = result.get("missingTargetMods")
    if isinstance(missing_targets, list):
        for item in missing_targets:
            if isinstance(item, dict):
                add(item.get("name") or item.get("modName") or item.get("modRef"),
                    item.get("status") or "target_mod_missing", item.get("details") or item.get("message"))
            elif item:
                add(item, "target_mod_missing")

    missing_archives = result.get("missingArchives")
    if isinstance(missing_archives, list):
        for archive_name in missing_archives:
            basename = str(archive_name or "").replace("\\", "/").rsplit("/", 1)[-1]
            linked_mods = archive_to_mods.get(basename.casefold(), [])
            if linked_mods:
                for mod_name in linked_mods:
                    add(mod_name, "missing_import_data", f"Archive: {basename}")
            elif basename:
                add(basename, "missing_import_data")

    archive_verification = result.get("mo2DownloadArchiveVerification")
    if isinstance(archive_verification, dict):
        unresolved_items = archive_verification.get("unresolved")
        if isinstance(unresolved_items, list):
            for item in unresolved_items:
                if not isinstance(item, dict):
                    continue
                detail_parts = []
                if item.get("expectedArchive"):
                    detail_parts.append(f"Archive: {item['expectedArchive']}")
                if item.get("detail"):
                    detail_parts.append(str(item["detail"]))
                add(
                    item.get("targetMod") or item.get("sourceMod") or item.get("modRef"),
                    item.get("status") or "archive_state_unverified",
                    "; ".join(detail_parts),
                )
    return rows



def _read_logged_transfer_issues(log_dir: str | Path) -> tuple[list[str], list[str]]:
    """Read finalized WARNING and ERROR/CRITICAL records from summary.log.

    The transfer result object does not necessarily contain warnings emitted by
    source readers (for example Vortex CLI/GraphQL lookups). The per-run summary
    log is the authoritative issue stream for the completion UI.
    """
    summary_path = Path(log_dir) / "summary.log"
    warnings: list[str] = []
    errors: list[str] = []
    seen_warnings: set[str] = set()
    seen_errors: set[str] = set()
    try:
        lines = summary_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return warnings, errors

    pattern = re.compile(
        r"^\S+\s+(WARNING|ERROR|CRITICAL)\s+\[[^]]+\]\s+\[part=[^]]+\]\s+(.*)$"
    )
    for line in lines:
        match = pattern.match(line.strip())
        if not match:
            continue
        severity, message = match.group(1), match.group(2).strip()
        if not message:
            continue
        if severity == "WARNING":
            if message.casefold() not in seen_warnings:
                seen_warnings.add(message.casefold())
                warnings.append(message)
        else:
            if message.casefold() not in seen_errors:
                seen_errors.add(message.casefold())
                errors.append(message)
    return warnings, errors


def _format_profile_transfer_report(
    result: dict[str, Any], log_dir: str | Path, operation_label: str,
    *, direction: str | None = None, information: str = "",
) -> str:
    """Build the consistent, copyable completion report shown after a transfer."""
    destination = str(
        result.get("targetProfile") or result.get("output") or result.get("targetUserData") or "(see logs)"
    )

    matched_value = result.get("matchedMods")
    if isinstance(matched_value, int) and not isinstance(matched_value, bool):
        matched_count = max(0, matched_value)
    elif isinstance(matched_value, (list, tuple, set, dict)):
        matched_count = len(matched_value)
    else:
        fallback_matched = result.get("modsInProfile", result.get("sourceActiveMods", 0))
        try:
            matched_count = max(0, int(fallback_matched or 0))
        except (TypeError, ValueError):
            matched_count = 0

    unmatched_value = result.get("unmatchedMods", [])
    if isinstance(unmatched_value, int) and not isinstance(unmatched_value, bool):
        unmatched_count = max(0, unmatched_value)
    elif isinstance(unmatched_value, (list, tuple, set, dict)):
        unmatched_count = len(unmatched_value)
    else:
        unmatched_count = 1 if unmatched_value else 0

    def clean_messages(value: Any) -> list[str]:
        if isinstance(value, str):
            values = [value]
        elif isinstance(value, (list, tuple, set)):
            values = list(value)
        else:
            values = []
        return list(dict.fromkeys(str(item).strip() for item in values if str(item).strip()))

    warnings = clean_messages(result.get("transferWarningMessages"))
    if not warnings:
        warnings = clean_messages(result.get("warnings"))
    errors = clean_messages(result.get("errors"))
    for key in ("errorMessages", "transferErrors"):
        errors.extend(item for item in clean_messages(result.get(key)) if item not in errors)
    # summary.log is the authoritative WARNING/ERROR/CRITICAL stream. Source
    # readers can emit warnings directly through logging without adding them
    # to result["warnings"], so merge the finalized log into both report lists.
    logged_warnings, logged_errors = _read_logged_transfer_issues(log_dir)
    warnings.extend(item for item in logged_warnings if item not in warnings)
    errors.extend(item for item in logged_errors if item not in errors)

    notice = str(result.get("profileOrderEnforcementNotice") or "").strip()
    notices = [text for text in (f"- {notice}" if notice else "", information) if text]
    notice_text = "Information:\n" + "\n".join(notices) + "\n\n" if notices else ""
    warning_text = "\n".join(f"- {item}" for item in warnings) if warnings else "none"
    error_text = "\n".join(f"- {item}" for item in errors) if errors else "none"

    archive_check = result.get("mo2DownloadArchiveVerification")
    archive_lines: list[str] = []
    if isinstance(archive_check, dict):
        if not archive_check.get("enabled"):
            archive_lines.append("Not performed (archive metadata was excluded by the transfer selection).")
        else:
            archive_lines.extend([
                f"Status: {archive_check.get('status') or 'not available'}",
                f"Download directory: {archive_check.get('downloadDirectory') or '(not resolved)'}",
                f"Mods checked: {int(archive_check.get('checkedMods', 0) or 0)}",
                f"With archive reference: {int(archive_check.get('modsWithArchiveReference', 0) or 0)}",
                f"Without archive reference (not applicable): {int(archive_check.get('noArchiveReference', 0) or 0)}",
                f"Verified Installed + linked: {int(archive_check.get('linkedModsVerified', 0) or 0)}",
                f"Archive contents additionally verified: {int(archive_check.get('archiveContentVerifiedCount', 0) or 0)}",
                f"Filename-only links (source bytes unavailable): {int(archive_check.get('filenameOnlyVerifiedCount', 0) or 0)}",
                f"Links repaired: {int(archive_check.get('linksRepaired', 0) or 0)}",
                f"Vortex archives copied: {int(archive_check.get('archivesCopied', 0) or 0)}",
                f"Download .meta files created/repaired: {int(archive_check.get('downloadSidecarsCreated', 0) or 0)}/{int(archive_check.get('downloadSidecarsRepaired', 0) or 0)}",
                f"Already Installed: {int(archive_check.get('alreadyInstalled', 0) or 0)}",
                f"Unresolved: {len(archive_check.get('unresolved') or [])}",
            ])
            for item in (archive_check.get("unresolved") or []):
                if isinstance(item, dict):
                    label = item.get("targetMod") or item.get("sourceMod") or item.get("modRef") or "(unknown mod)"
                    detail = item.get("detail") or item.get("expectedArchive") or ""
                    archive_lines.append(f"  - {label}: {item.get('status') or 'unresolved'}{f' ({detail})' if detail else ''}")
    else:
        archive_lines.append("No MO2 download/archive verification data in this result.")
    archive_text = "\n".join(archive_lines)

    direction_line = f"Direction: {direction}\n" if direction else ""
    report = (
        "Profile transfer prepared\n\n"
        f"Operation: {operation_label}\n"
        f"{direction_line}\n"
        f"Destination: {destination}\n"
        f"Matched mods: {matched_count}\n"
        f"Unmatched mods: {unmatched_count}\n\n"
        f"MO2 download status / archive links:\n{archive_text}\n\n"
        f"{notice_text}"
        f"Warnings:\n{warning_text}\n\n"
        f"Errors:\n{error_text}\n\n"
        f"Logs:\n{log_dir}"
    )
    return redact_sensitive_text(report)


def _collect_transfer_warning_messages(result: dict[str, Any]) -> list[str]:
    """Return non-mod-specific warnings for the completion details window."""
    messages: list[str] = []
    enforcement_warning = str(result.get("profileOrderEnforcementWarning") or "").strip()
    if enforcement_warning:
        messages.append(enforcement_warning)
    raw = result.get("warnings")
    if isinstance(raw, list):
        messages.extend(str(item).strip() for item in raw if str(item).strip())
    elif isinstance(raw, str) and raw.strip():
        messages.append(raw.strip())
    count_messages = (
        ("hiddenMO2FilesExcluded", "MO2 hidden files excluded"),
        ("skippedReparsePoints", "Reparse points skipped"),
        ("unrepresentedConflictPairs", "Existing-mod conflict pairs not represented"),
        ("modsSkippedNoFileTransfer", "Mod/profile entries skipped (see detailed log entries for the reason)"),
        ("archiveFilesMissingOrUnverified", "Missing-import-data"),
        ("archiveDownloadRowsQueued", "Queued Vortex archive placeholders created (archive bytes unavailable)"),
        ("archiveDownloadRowsInvalid", "Existing Vortex download rows found incomplete/invalid and handled"),
    )
    for key, label in count_messages:
        try:
            count = int(result.get(key, 0) or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            messages.append(f"{label}: {count}")
    return list(dict.fromkeys(messages))


def _resolve_source_active_count(source_export_result: dict[str, Any],
                                result: dict[str, Any]) -> int:
    """Resolve the source denominator without eagerly evaluating fallbacks.

    dict.get(key, fallback) evaluates ``fallback`` immediately. The old nested
    expression therefore called len(result["matchedMods"]) even though
    source_export_result["activeModCount"] was already present. In MO2 import
    results matchedMods is an integer, which caused the reported TypeError.
    """
    for key in ("profileMemberCount", "activeModCount", "modCount"):
        value = source_export_result.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return max(0, value)

    for key in ("sourceActiveMods", "activeMods"):
        value = result.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return max(0, value)

    matched = result.get("matchedMods")
    if isinstance(matched, int) and not isinstance(matched, bool):
        return max(0, matched)
    if isinstance(matched, (list, tuple, set, dict)):
        return len(matched)
    return 0


def _build_target_manager_launch_spec(
    target_manager: str,
    target_path: str | Path,
    target_profile: str,
    *,
    vortex_executable: str | Path | None = None,
    game_id: str | None = None,
    result: dict[str, Any] | None = None,
) -> tuple[list[str], Path]:
    """Build a safe launch command for the target manager and transferred profile."""
    transfer_result = result if isinstance(result, dict) else {}
    target_root = Path(target_path).expanduser().resolve()

    if target_manager == "Vortex":
        executable = discover_vortex_executable(vortex_executable)
        # Never pass --profile (or --game) here. The documented CLI switch
        # changes Vortex's selection but does not itself guarantee deployment.
        # The user must choose the imported profile in Vortex and run Deploy Mods.
        command = [str(executable), "--user-data", str(target_root)]
        return command, executable.parent

    if target_manager == "MO2":
        instance_root = resolve_mo2_instance(target_root)
        executable = discover_mo2_executable(instance_root)
        command = [str(executable), "--profile", str(target_profile)]
        return command, executable.parent

    raise ValueError(f"Unsupported target mod manager: {target_manager}")


class ProfileTransferDialog(ttk.Frame):
    DIRECTION_KEYS = {
        "vortex_to_mo2": ("Vortex", "MO2", "transfer_direction_vortex_to_mo2"),
        "mo2_to_vortex": ("MO2", "Vortex", "transfer_direction_mo2_to_vortex"),
        "vortex_to_vortex": ("Vortex", "Vortex", "transfer_direction_vortex_to_vortex"),
        "mo2_to_mo2": ("MO2", "MO2", "transfer_direction_mo2_to_mo2"),
    }

    @classmethod
    def resolve_initial_paths(
        cls,
        direction_code: str,
        source_manager_paths: dict[str, str],
        target_manager_paths: dict[str, str],
    ) -> tuple[str, str]:
        """Return independent endpoint defaults for the selected direction.

        Source and target maps must stay separate: for MO2 -> MO2 and
        Vortex -> Vortex they intentionally contain different installations
        even though both endpoints have the same manager type.
        """
        if direction_code not in cls.DIRECTION_KEYS:
            direction_code = "vortex_to_mo2"
        source_manager, target_manager, _label = cls.DIRECTION_KEYS[direction_code]
        return (
            source_manager_paths.get(source_manager, ""),
            target_manager_paths.get(target_manager, ""),
        )

    def __init__(self, parent: Any, initial_direction: str = "vortex_to_mo2") -> None:
        # This used to be a Toplevel dialog. It is now embedded into the
        # Profile Transfer tab so the app never opens a second window.
        super().__init__(parent.transfer_page, padding=0)
        self.parent_app = parent
        self.project_root = parent.project_root

        self.messages: queue.Queue = queue.Queue()
        self.worker_running = False
        self._manager_preflight_pending = False
        self._cancel_event: threading.Event | None = None
        self.progress_current = 0
        self.progress_total = 0
        self.progress_label = ""
        self.progress_counter_text: str | None = None
        self.last_log_dir: Path | None = None
        self.source_scan: dict[str, Any] | None = None
        self.source_state: dict[str, Any] | None = None
        self.source_snapshot: Any = None
        self.source_profiles: dict[str, str] = {}
        self.source_games: dict[str, str] = {}
        self.mo2_info: dict[str, Any] | None = None
        self.mo2_game_identity: GameIdentity | None = None
        self._target_folder_resolution: tuple[str, str] | None = None

        self.direction_labels = {
            self._t(label_key): code for code, (_source, _target, label_key) in self.DIRECTION_KEYS.items()
        }
        if initial_direction not in self.DIRECTION_KEYS:
            initial_direction = "vortex_to_mo2"
        self.direction_var = tk.StringVar(value=self._t(self.DIRECTION_KEYS[initial_direction][2]))
        # Keep the previous direction unset until the first direction has been
        # applied. Otherwise the first _on_direction_changed call would save
        # hard-coded Vortex/MO2 values under the reversed manager keys.
        self.current_direction_code: str | None = None
        detected_mo2 = detect_mo2_instance()
        default_mo2 = str(detected_mo2) if detected_mo2 else ""
        # Keep one path cache per endpoint. Do not merge these dictionaries by
        # manager name: same-manager transfers can cross separate installations.
        self.source_manager_paths = {
            "Vortex": parent.user_data_var.get(),
            "MO2": default_mo2,
        }
        self.target_manager_paths = {
            "Vortex": parent.user_data_var.get(),
            "MO2": default_mo2,
        }
        initial_source_path, initial_target_path = self.resolve_initial_paths(
            initial_direction, self.source_manager_paths, self.target_manager_paths
        )
        self.source_path_var = tk.StringVar(value=initial_source_path)
        self.source_game_var = tk.StringVar()
        self.source_profile_var = tk.StringVar()
        self.target_path_var = tk.StringVar(value=initial_target_path)
        self.vortex_instance_var = tk.StringVar(value=str(infer_vortex_instance_number(initial_target_path)))
        self.source_vortex_instance_var = tk.StringVar(value="")
        self.source_path_var.trace_add("write", self._show_source_vortex_instance)
        self._show_source_vortex_instance()
        self.target_profile_var = tk.StringVar(value="TP_")
        self.vortex_executable_var = tk.StringVar(value="")
        self.vortex_write_method_var = tk.StringVar(value=_default_vortex_write_method())
        self.downloads_var = tk.StringVar(value="")
        self.direct_vortex_var = tk.BooleanVar(value=True)
        self.backup_before_transfer_var = tk.BooleanVar(value=True)
        self.auto_root_injector_var = tk.BooleanVar(value=True)
        self.fomod_version_matching_var = tk.BooleanVar(value=True)
        self.order_rule_storage_var = tk.StringVar(value=ORDER_RULE_STORAGE_GLOBAL)
        self.archive_file_installer_var = tk.BooleanVar(value=False)
        self.fomod_archive_file_installer_mode_var = tk.BooleanVar(value=True)
        self.transfer_selection_vars: dict[str, tk.BooleanVar] = {
            key: tk.BooleanVar(value=enabled) for key, enabled in DEFAULT_SELECTION.items()
        }
        # Matching rows are persisted as a lightweight, path-free preference.
        # Boxes within one row are AND conditions; rows below are ordered fallbacks.
        self.matching_rows = _load_saved_matching_rows()
        self._matching_controls: list[Any] = []
        self.matching_rows_container: ttk.Frame | None = None
        self.status_var = tk.StringVar(value=self._t("transfer_status_scan_source"))
        self._translated_widgets: list[tuple[Any, str]] = []
        # Keep the optional editable root-mod allowlist in the per-user config
        # directory instead of creating extra text files beside the launcher.
        ensure_root_mod_list(user_root_mod_list_root())
        ensure_tool_list()

        self._build()
        self.transfer_selection_vars["mod_files"].trace_add("write", self._on_mod_files_transfer_toggle)
        self.transfer_selection_vars["fomod"].trace_add("write", self._on_fomod_transfer_toggle)
        self.archive_file_installer_var.trace_add("write", self._on_archive_file_installer_toggle)
        self.transfer_selection_vars["requires_separators"].trace_add(
            "write", self._sync_separator_options,
        )
        self._on_mod_files_transfer_toggle()
        self._on_fomod_transfer_toggle()
        self._sync_archive_installer_options()
        self._sync_separator_options()
        self._on_direction_changed()
        self.after(120, self._drain)

    def _sync_requires_recommends_option(self) -> None:
        """Keep native requires/recommends opt-in and specific to Vortex targets."""
        checkbox = getattr(self, "transfer_selection_checkboxes", {}).get("requires_recommends")
        if checkbox is None:
            return
        direction = getattr(self, "current_direction_code", "")
        enabled = direction in {"mo2_to_vortex", "vortex_to_vortex"}
        if not enabled and self.transfer_selection_vars["requires_recommends"].get():
            self.transfer_selection_vars["requires_recommends"].set(False)
        checkbox.configure(state="normal" if enabled else "disabled")

    def _sync_order_rule_storage_option(self) -> None:
        """Order rules are derived, and thus stored, only for MO2 -> Vortex."""
        enabled = getattr(self, "current_direction_code", "") == "mo2_to_vortex"
        for radio in getattr(self, "order_rule_storage_radios", ()):
            radio.configure(state="normal" if enabled else "disabled")

    def _sync_separator_options(self, *_args: Any) -> None:
        """Grey out both MO2-only separator controls for Vortex destinations."""
        checkboxes = getattr(self, "transfer_selection_checkboxes", {})
        requires_checkbox = checkboxes.get("requires_separators")
        cleanup_checkbox = checkboxes.get("clean_all_separators")
        if requires_checkbox is None or cleanup_checkbox is None:
            return

        target_manager = self.DIRECTION_KEYS.get(
            self.current_direction_code or "vortex_to_mo2", (None, "MO2", None),
        )[1]
        requires_enabled, cleanup_enabled = _separator_option_states(
            target_manager,
            bool(self.transfer_selection_vars["requires_separators"].get()),
        )

        # When a direction makes an option irrelevant, clear its stale checkmark
        # as well as disabling it. This prevents a hidden selection from leaking
        # into the transfer manifest if the direction changes again mid-session.
        if not requires_enabled and self.transfer_selection_vars["requires_separators"].get():
            self.transfer_selection_vars["requires_separators"].set(False)
        requires_checkbox.configure(state="normal" if requires_enabled else "disabled")

        requires_selected = bool(self.transfer_selection_vars["requires_separators"].get())
        _requires_still_enabled, cleanup_enabled = _separator_option_states(
            target_manager, requires_selected,
        )
        if not cleanup_enabled and self.transfer_selection_vars["clean_all_separators"].get():
            self.transfer_selection_vars["clean_all_separators"].set(False)
        cleanup_checkbox.configure(state="normal" if cleanup_enabled else "disabled")

    def _on_mod_files_transfer_toggle(self, *_args: Any) -> None:
        """Make direct file transfer exclusive with Archive file Installer."""
        direct, archive = _resolve_exclusive_mod_file_modes(
            self.transfer_selection_vars["mod_files"].get(),
            self.archive_file_installer_var.get(),
            activated="mod_files",
        )
        if bool(self.archive_file_installer_var.get()) != archive:
            self.archive_file_installer_var.set(archive)
        self.auto_root_injector_check.configure(state="normal" if direct else "disabled")

    def _on_archive_file_installer_toggle(self, *_args: Any) -> None:
        """Make archive installation exclusive with direct mod-folder copying."""
        direct, archive = _resolve_exclusive_mod_file_modes(
            self.transfer_selection_vars["mod_files"].get(),
            self.archive_file_installer_var.get(),
            activated="archive_file_installer",
        )
        if bool(self.transfer_selection_vars["mod_files"].get()) != direct:
            self.transfer_selection_vars["mod_files"].set(direct)
        self._sync_archive_installer_options()

    def _on_fomod_transfer_toggle(self, *_args: Any) -> None:
        """Gate FOMOD sub-options only by the FOMOD parent selection.

        Original-archive identity verification is unrelated to Archive file
        Installer. It must remain selectable whenever FOMOD metadata itself is
        included, regardless of whether files will be installed from archives.
        """
        self._sync_archive_installer_options()
        self._sync_fomod_option_states()

    def _sync_archive_installer_options(self, *_args: Any) -> None:
        """Enable archive installation only where a native queue adapter exists."""
        direction = getattr(self, "current_direction_code", "vortex_to_mo2")
        target_manager = self.DIRECTION_KEYS.get(direction, (None, "MO2", None))[1]
        vortex_native_available = (
            target_manager == "Vortex"
            and bool(getattr(self, "direct_vortex_var", tk.BooleanVar(value=False)).get())
            and str(getattr(self, "vortex_write_method_var", tk.StringVar(value="direct_db")).get()) == "direct_db"
        )
        available = target_manager == "MO2" or vortex_native_available
        if not available and bool(self.archive_file_installer_var.get()):
            self.archive_file_installer_var.set(False)
        main_checkbox = getattr(self, "archive_file_installer_check", None)
        if main_checkbox is not None:
            main_checkbox.configure(state="normal" if available else "disabled")
        enabled = available and bool(self.archive_file_installer_var.get())
        checkbox = getattr(self, "fomod_archive_file_installer_mode_check", None)
        if checkbox is not None:
            # Both managers use their native installer. When enabled, saved
            # selections are supplied to Vortex's native install API or the
            # MO2 plugin; otherwise the manager presents its normal FOMOD UI.
            fomod_selected = bool(self.transfer_selection_vars["fomod"].get())
            checkbox.configure(state="normal" if enabled and fomod_selected else "disabled")

    def _sync_fomod_option_states(self) -> None:
        """Apply direction and parent-FOMOD restrictions to the two new controls."""
        checkboxes = getattr(self, "transfer_selection_checkboxes", {})
        verify = checkboxes.get("fomod_archive_check")
        first = checkboxes.get("vortex_fomod_to_mo2_plus")
        second = checkboxes.get("reconstruct_fomod")
        if verify is None or first is None or second is None:
            return
        direction = getattr(self, "current_direction_code", "vortex_to_mo2")
        source_manager, target_manager, _label = self.DIRECTION_KEYS.get(
            direction, ("Vortex", "MO2", "Vortex -> MO2"),
        )
        fomod_enabled = bool(self.transfer_selection_vars["fomod"].get())
        verify.configure(state="normal" if fomod_enabled else "disabled")
        first_enabled = fomod_enabled and source_manager == "Vortex" and target_manager == "MO2"
        first.configure(state="normal" if first_enabled else "disabled")
        if not fomod_enabled:
            self.transfer_selection_vars["reconstruct_fomod"].set(False)
        second.configure(state="normal" if fomod_enabled else "disabled")

    def set_responsive_width(self, width: int) -> None:
        """Adapt wrapped help text to the currently available window width."""
        wrap = max(340, int(width) - 20)
        for widget, key in self._translated_widgets:
            if key == "transfer_matching_note":
                try:
                    widget.configure(wraplength=wrap)
                except tk.TclError:
                    continue

    def _resize_workflow_canvas(self, event: Any) -> None:
        try:
            requested_height = self.workflow_content.winfo_reqheight()
            self.workflow_canvas.itemconfigure(
                self._workflow_canvas_window, width=event.width,
                height=max(event.height, requested_height),
            )
        except (tk.TclError, AttributeError):
            return

    @staticmethod
    def _is_child_widget(widget: Any, ancestor: Any) -> bool:
        current = widget
        while current is not None:
            if current is ancestor:
                return True
            current = getattr(current, "master", None)
        return False

    @staticmethod
    def _mousewheel_units(event: Any) -> int:
        number = getattr(event, "num", None)
        if number == 4:
            return -3
        if number == 5:
            return 3
        delta = int(getattr(event, "delta", 0) or 0)
        if delta == 0:
            return 0
        return -max(1, int(abs(delta) / 120)) if delta > 0 else max(1, int(abs(delta) / 120))

    def _on_workflow_mousewheel(self, event: Any) -> str | None:
        try:
            if self.parent_app.main_notebook.select() != str(self.parent_app.transfer_page):
                return None
            target = self.winfo_containing(event.x_root, event.y_root)
            log_frame = getattr(self, "log_frame", None)
            log_text = getattr(self, "log_text", None)
            if log_text is not None and self._is_child_widget(target, log_text):
                # The Text widget's native class binding already scrolls it.
                # Stop the global handler from also moving the outer workflow.
                return "break"
            if log_frame is not None and self._is_child_widget(target, log_frame):
                # For the log heading/frame, explicitly scroll the log itself.
                units = self._mousewheel_units(event)
                if units:
                    self.log_text.yview_scroll(units, "units")
                return "break"
            units = self._mousewheel_units(event)
            if units:
                self.workflow_canvas.yview_scroll(units, "units")
            return "break"
        except (tk.TclError, AttributeError):
            return None

    def _t(self, key: str) -> str:
        code = self.parent_app.language_code
        lang = self.parent_app.languages.get(code, {}).get("translations", {})
        en = self.parent_app.languages.get("en", {}).get("translations", {})
        return str(lang.get(key, en.get(key, key)))

    def _track_text(self, widget: Any, key: str) -> Any:
        """Register a widget so its text follows the active UI language."""
        self._translated_widgets.append((widget, key))
        return widget

    def apply_language(self) -> None:
        """Refresh visible labels when the main window language changes."""
        for widget, key in self._translated_widgets:
            try:
                widget.configure(text=self._t(key))
            except tk.TclError:
                continue
        self.direction_labels = {
            self._t(label_key): code
            for code, (_source, _target, label_key) in self.DIRECTION_KEYS.items()
        }
        self.direction_combo.configure(values=list(self.direction_labels))
        current = self.current_direction_code or "vortex_to_mo2"
        self.direction_var.set(self._t(self.DIRECTION_KEYS[current][2]))
        source, target, _label_key = self.DIRECTION_KEYS[current]
        translated_hint = _tr_source(
            "{source} → {target}: scan the source profile before transferring.",
            source=source, target=target,
        )
        if self.status_var.get() == getattr(self, "_direction_scan_hint_text", ""):
            self.status_var.set(translated_hint)
        self._direction_scan_hint_text = translated_hint
        self._render_matching_rows()

    def _direction(self) -> tuple[str, str]:
        code = self.direction_labels.get(self.direction_var.get())
        if code is None:
            code = "vortex_to_mo2"
        source, target, _label = self.DIRECTION_KEYS[code]
        return source, target

    def _build(self) -> None:
        self.workflow_canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        workflow_scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.workflow_canvas.yview)
        self.workflow_canvas.configure(yscrollcommand=workflow_scrollbar.set)
        self.workflow_canvas.pack(side="left", fill="both", expand=True)
        workflow_scrollbar.pack(side="right", fill="y")
        outer = ttk.Frame(self.workflow_canvas, padding=8)
        self.workflow_content = outer
        self._workflow_canvas_window = self.workflow_canvas.create_window((0, 0), window=outer, anchor="nw")
        outer.bind("<Configure>", lambda _event: self.workflow_canvas.configure(scrollregion=self.workflow_canvas.bbox("all")))
        self.workflow_canvas.bind("<Configure>", self._resize_workflow_canvas)
        self.workflow_canvas.bind_all("<MouseWheel>", self._on_workflow_mousewheel, add="+")
        self.workflow_canvas.bind_all("<Button-4>", self._on_workflow_mousewheel, add="+")
        self.workflow_canvas.bind_all("<Button-5>", self._on_workflow_mousewheel, add="+")

        navigation = ttk.Frame(outer)
        navigation.pack(fill="x", pady=(0, 8))
        self.workflow_title_label = self._track_text(
            ttk.Label(navigation, text=self._t("transfer_group"), font=("Segoe UI", 15, "bold")),
            "transfer_group",
        )
        self.workflow_title_label.pack(side="left")
        # The workflow heading above is the only page heading; do not repeat it
        # as a second group title around the source controls.
        header = ttk.LabelFrame(outer, text="", padding=8)
        header.pack(fill="x", pady=(0, 8))
        self._track_text(ttk.Label(header, text=self._t("transfer_direction")), "transfer_direction").grid(row=0, column=0, sticky="w")
        self.direction_combo = ttk.Combobox(header, textvariable=self.direction_var, state="readonly",
                                            values=list(self.direction_labels), width=24)
        self.direction_combo.grid(row=0, column=1, sticky="w", padx=8, pady=3)
        self.direction_combo.bind("<<ComboboxSelected>>", self._on_direction_changed)
        self.source_vortex_instance_label = self._track_text(
            ttk.Label(header, text=self._t("transfer_vortex_instance")), "transfer_vortex_instance",
        )
        self.source_vortex_instance_label.grid(row=1, column=0, sticky="w")
        self.source_vortex_instance_combo = ttk.Combobox(
            header, textvariable=self.source_vortex_instance_var,
            values=[str(number) for number in range(1, 11)], state="readonly", width=8,
        )
        self.source_vortex_instance_combo.grid(row=1, column=1, sticky="w", padx=8, pady=3)
        self.source_vortex_instance_combo.bind("<<ComboboxSelected>>", self._on_source_vortex_instance_selected)
        self._track_text(ttk.Label(header, text=self._t("transfer_source_path")), "transfer_source_path").grid(row=2, column=0, sticky="w")
        ttk.Entry(header, textvariable=self.source_path_var).grid(row=2, column=1, sticky="ew", padx=8, pady=3)
        self.source_browse = self._track_text(ttk.Button(header, text=self._t("browse"), command=self._browse_source), "browse")
        self.source_browse.grid(row=2, column=2, sticky="ew", pady=3)
        self.source_scan_button = self._track_text(ttk.Button(header, text=self._t("transfer_scan_source"), command=self._scan_source), "transfer_scan_source")
        self.source_scan_button.grid(row=2, column=3, sticky="ew", padx=(8, 0), pady=3)

        self._track_text(ttk.Label(header, text=self._t("transfer_game")), "transfer_game").grid(row=3, column=0, sticky="w")
        self.game_combo = ttk.Combobox(header, textvariable=self.source_game_var, state="readonly", width=35)
        self.game_combo.grid(row=3, column=1, sticky="w", padx=8, pady=3)
        self.game_combo.bind("<<ComboboxSelected>>", self._on_game_changed)
        self._track_text(ttk.Label(header, text=self._t("transfer_source_profile")), "transfer_source_profile").grid(row=4, column=0, sticky="w")
        self.profile_combo = ttk.Combobox(header, textvariable=self.source_profile_var, state="readonly", width=95)
        self.profile_combo.grid(row=4, column=1, columnspan=3, sticky="ew", padx=8, pady=3)
        header.columnconfigure(1, weight=1)

        self.vortex_method_group = self._track_text(
            ttk.LabelFrame(outer, text=self._t("vortex_access_method_group"), padding=8),
            "vortex_access_method_group",
        )
        self.vortex_method_group.pack(fill="x", pady=(0, 8))
        self._track_text(
            ttk.Label(self.vortex_method_group, text=self._t("vortex_access_method_note"),
                      wraplength=900, justify="left"),
            "vortex_access_method_note",
        ).pack(anchor="w", pady=(0, 5))
        self.vortex_method_direct_radio = self._track_text(
            ttk.Radiobutton(
                self.vortex_method_group, text=self._t("vortex_access_method_direct"),
                variable=self.vortex_write_method_var, value="direct_db",
                command=self._on_vortex_write_method_changed,
            ),
            "vortex_access_method_direct",
        )
        self.vortex_method_direct_radio.pack(anchor="w", pady=2)
        self.vortex_method_cli_radio = self._track_text(
            ttk.Radiobutton(
                self.vortex_method_group, text=self._t("vortex_access_method_cli"),
                variable=self.vortex_write_method_var, value="cli_merge",
                command=self._on_vortex_write_method_changed,
            ),
            "vortex_access_method_cli",
        )
        self.vortex_method_cli_radio.pack(anchor="w", pady=2)
        target = self._track_text(ttk.LabelFrame(outer, text=self._t("transfer_target_group"), padding=8), "transfer_target_group")
        self.target_group = target
        target.pack(fill="x", pady=(0, 8))
        self.vortex_instance_label = self._track_text(
            ttk.Label(target, text=self._t("transfer_vortex_instance")), "transfer_vortex_instance",
        )
        self.vortex_instance_label.grid(row=0, column=0, sticky="w")
        self.vortex_instance_combo = ttk.Combobox(
            target, textvariable=self.vortex_instance_var,
            values=[str(number) for number in range(1, 11)], state="readonly", width=8,
        )
        self.vortex_instance_combo.grid(row=0, column=1, sticky="w", padx=8, pady=3)
        self.vortex_instance_combo.bind("<<ComboboxSelected>>", self._on_vortex_instance_selected)
        self._track_text(ttk.Label(target, text=self._t("transfer_target_path")), "transfer_target_path").grid(row=1, column=0, sticky="w")
        ttk.Entry(target, textvariable=self.target_path_var).grid(row=1, column=1, sticky="ew", padx=8, pady=3)
        self.target_browse = self._track_text(ttk.Button(target, text=self._t("browse"), command=self._browse_target), "browse")
        self.target_browse.grid(row=1, column=2, sticky="ew", pady=3)
        self._track_text(ttk.Label(target, text=self._t("transfer_target_profile")), "transfer_target_profile").grid(row=2, column=0, sticky="w")
        ttk.Entry(target, textvariable=self.target_profile_var).grid(row=2, column=1, sticky="ew", padx=8, pady=3)
        self._track_text(ttk.Label(target, text=self._t("transfer_archive_folder")), "transfer_archive_folder").grid(row=3, column=0, sticky="w")
        ttk.Entry(target, textvariable=self.downloads_var).grid(row=3, column=1, sticky="ew", padx=8, pady=3)
        self._track_text(ttk.Button(target, text=self._t("browse"), command=self._browse_downloads), "browse").grid(row=3, column=2, sticky="ew", pady=3)
        self._track_text(ttk.Label(target, text=self._t("transfer_vortex_executable")), "transfer_vortex_executable").grid(row=4, column=0, sticky="w")
        self.vortex_executable_entry = ttk.Entry(target, textvariable=self.vortex_executable_var)
        self.vortex_executable_entry.grid(row=4, column=1, sticky="ew", padx=8, pady=3)
        self.vortex_exe_browse = self._track_text(ttk.Button(target, text=self._t("browse_file"), command=self._browse_vortex_executable), "browse_file")
        self.vortex_exe_browse.grid(row=4, column=2, sticky="ew", pady=3)
        self.direct_vortex_check = self._track_text(ttk.Checkbutton(
            target, text=self._t("transfer_direct_vortex"), variable=self.direct_vortex_var,
            command=self._on_direct_toggle,
        ), "transfer_direct_vortex")
        self.direct_vortex_check.grid(row=5, column=1, sticky="w", padx=8, pady=3)
        self.backup_before_transfer_check = self._track_text(ttk.Checkbutton(
            target, text=self._t("transfer_backup_before"), variable=self.backup_before_transfer_var
        ), "transfer_backup_before")
        self.backup_before_transfer_check.grid(row=6, column=1, sticky="w", padx=8, pady=3)
        target.columnconfigure(1, weight=1)

        # Keep activation-state transfer separate and prominent. It is easy to
        # overlook when buried among the many Profile / Rules data fields, and
        # it applies in both transfer directions. The control is backed by the
        # same independent transfer-selection variable used by the worker.
        activation_group = self._track_text(
            ttk.LabelFrame(outer, text=self._t("mod_activation_group"), padding=8),
            "mod_activation_group",
        )
        activation_group.pack(fill="x", pady=(0, 8))
        self._track_text(
            ttk.Label(
                activation_group,
                text=self._t("mod_activation_note"),
                foreground="#555555",
                wraplength=920,
                justify="left",
            ),
            "mod_activation_note",
        ).pack(anchor="w", pady=(0, 5))
        self.mod_activation_check = self._track_text(
            ttk.Checkbutton(
                activation_group,
                text=self._t("check_mod_status"),
                variable=self.transfer_selection_vars["mod_status"],
            ),
            "check_mod_status",
        )
        self.mod_activation_check.pack(anchor="w")

        # The transfer workflow exposes the same selectable data fields as the
        # Profile / Data Import / Export tab. The checkboxes have independent
        # state so configuring an import/export does not silently change a
        # later profile transfer.
        data_selection = self._track_text(
            ttk.LabelFrame(outer, text=self._t("data_group"), padding=8), "data_group"
        )
        data_selection.pack(fill="x", pady=(0, 8))
        data_note = self._track_text(
            ttk.Label(data_selection, text=self._t("transfer_data_note"), foreground="#555555"), "transfer_data_note"
        )
        data_note.pack(anchor="w", pady=(0, 6))
        data_grid = ttk.Frame(data_selection)
        data_grid.pack(fill="x")
        metadata_group = self._track_text(
            ttk.LabelFrame(data_grid, text=self._t("metadata_group"), padding=8), "metadata_group"
        )
        metadata_group.grid(row=0, column=0, sticky="nsew")
        profile_group = self._track_text(
            ttk.LabelFrame(data_grid, text=self._t("profile_rules_group"), padding=8), "profile_rules_group"
        )
        profile_group.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        data_grid.columnconfigure(0, weight=1)
        data_grid.columnconfigure(1, weight=1)
        selection_groups = {
            metadata_group if group_key == "metadata" else profile_group: keys
            for group_key, keys in SELECTION_UI_GROUPS
        }
        self.transfer_selection_checkboxes: dict[str, ttk.Checkbutton] = {
            "mod_status": self.mod_activation_check,
        }
        for group_frame, keys in selection_groups.items():
            row = 0
            for key in keys:
                check = self._track_text(
                    ttk.Checkbutton(group_frame, text=self._t(f"check_{key}"),
                                    variable=self.transfer_selection_vars[key]),
                    f"check_{key}",
                )
                check.grid(
                    row=row, column=0, sticky="w", pady=2,
                    padx=(20, 0) if key == "clean_all_separators" else 0,
                )
                self.transfer_selection_checkboxes[key] = check
                row += 1
                if key == "archive":
                    archive_size_check = self._track_text(
                        ttk.Checkbutton(
                            group_frame,
                            text=self._t("check_calculate_archive_file_size"),
                            variable=self.transfer_selection_vars["calculate_archive_file_size"],
                        ),
                        "check_calculate_archive_file_size",
                    )
                    archive_size_check.grid(row=row, column=0, sticky="w", padx=(22, 0), pady=(0, 3))
                    self.transfer_selection_checkboxes["calculate_archive_file_size"] = archive_size_check
                    row += 1
                    archive_hash_check = self._track_text(
                        ttk.Checkbutton(
                            group_frame,
                            text=self._t("check_calculate_archive_file_hash"),
                            variable=self.transfer_selection_vars["calculate_archive_file_hash"],
                        ),
                        "check_calculate_archive_file_hash",
                    )
                    archive_hash_check.grid(row=row, column=0, sticky="w", padx=(22, 0), pady=(0, 3))
                    self.transfer_selection_checkboxes["calculate_archive_file_hash"] = archive_hash_check
                    row += 1
                if key == "mod_rules" and group_frame is profile_group:
                    self._build_order_rule_storage_choice(group_frame, row)
                    row += 1
                    native_dependencies_check = self._track_text(
                        ttk.Checkbutton(
                            group_frame,
                            text=self._t("check_requires_recommends"),
                            variable=self.transfer_selection_vars["requires_recommends"],
                        ),
                        "check_requires_recommends",
                    )
                    native_dependencies_check.grid(row=row, column=0, sticky="w", pady=2)
                    self.transfer_selection_checkboxes["requires_recommends"] = native_dependencies_check
                    row += 1
                if key == "fomod":
                    self.fomod_version_matching_check = self._track_text(
                        ttk.Checkbutton(
                            group_frame,
                            text=self._t("check_fomod_version_matching"),
                            variable=self.fomod_version_matching_var,
                        ),
                        "check_fomod_version_matching",
                    )
                    self.fomod_version_matching_check.grid(row=row, column=0, sticky="w", padx=(22, 0), pady=(0, 3))
                    row += 1
        mod_files_group = self._track_text(
            ttk.LabelFrame(data_selection, text=self._t("mod_files_group"), padding=8), "mod_files_group"
        )
        mod_files_group.pack(fill="x", pady=(7, 0))
        self.transfer_mod_files_check = self._track_text(ttk.Checkbutton(
            mod_files_group, text=self._t("check_mod_files"),
            variable=self.transfer_selection_vars["mod_files"],
        ), "check_mod_files")
        self.transfer_mod_files_check.pack(anchor="w")
        # Root Injector belongs to direct mod-file transfer and sits directly
        # below its checkbox, indented slightly before the legal/help text.
        self.auto_root_injector_check = self._track_text(ttk.Checkbutton(
            mod_files_group,
            text=self._t("check_auto_root_injector"),
            variable=self.auto_root_injector_var,
        ), "check_auto_root_injector")
        self.auto_root_injector_check.pack(anchor="w", padx=(22, 0), pady=(2, 0))
        self._track_text(
            ttk.Label(mod_files_group, text=self._t("local_mod_files_legal_notice"),
                      wraplength=900, justify="left", foreground="#555555"),
            "local_mod_files_legal_notice",
        ).pack(anchor="w", padx=(22, 0), pady=(3, 5))
        self.fomod_archive_check = self._track_text(ttk.Checkbutton(
            mod_files_group, text=self._t("check_fomod_archive_verification"),
            variable=self.transfer_selection_vars["fomod_archive_check"],
        ), "check_fomod_archive_verification")
        self.fomod_archive_check.pack(anchor="w", pady=(6, 0))
        self.transfer_selection_checkboxes["fomod_archive_check"] = self.fomod_archive_check
        self.vortex_fomod_to_mo2_plus_check = self._track_text(ttk.Checkbutton(
            mod_files_group, text=self._t("check_vortex_fomod_to_mo2_plus"),
            variable=self.transfer_selection_vars["vortex_fomod_to_mo2_plus"],
        ), "check_vortex_fomod_to_mo2_plus")
        self.vortex_fomod_to_mo2_plus_check.pack(anchor="w", pady=(6, 0))
        self.vortex_fomod_to_mo2_plus_description = self._track_text(
            ttk.Label(mod_files_group, text=self._t("desc_vortex_fomod_to_mo2_plus"),
                      wraplength=900, justify="left", foreground="#555555"),
            "desc_vortex_fomod_to_mo2_plus",
        )
        self.vortex_fomod_to_mo2_plus_description.pack(anchor="w", padx=(22, 0), pady=(0, 3))
        self.reconstruct_fomod_check = self._track_text(ttk.Checkbutton(
            mod_files_group, text=self._t("check_reconstruct_fomod"),
            variable=self.transfer_selection_vars["reconstruct_fomod"],
        ), "check_reconstruct_fomod")
        self.reconstruct_fomod_check.pack(anchor="w", pady=(3, 0))
        self.reconstruct_fomod_description = self._track_text(
            ttk.Label(mod_files_group, text=self._t("desc_reconstruct_fomod"),
                      wraplength=900, justify="left", foreground="#555555"),
            "desc_reconstruct_fomod",
        )
        self.reconstruct_fomod_description.pack(anchor="w", padx=(22, 0), pady=(0, 3))
        self.transfer_selection_checkboxes["vortex_fomod_to_mo2_plus"] = self.vortex_fomod_to_mo2_plus_check
        self.transfer_selection_checkboxes["reconstruct_fomod"] = self.reconstruct_fomod_check
        self.archive_file_installer_check = self._track_text(ttk.Checkbutton(
            mod_files_group,
            text=self._t("check_archive_file_installer"),
            variable=self.archive_file_installer_var,
        ), "check_archive_file_installer")
        self.archive_file_installer_check.pack(anchor="w", padx=(10, 0), pady=(3, 0))
        self.fomod_archive_file_installer_mode_check = self._track_text(ttk.Checkbutton(
            mod_files_group,
            text=self._t("check_fomod_archive_file_installer_mode"),
            variable=self.fomod_archive_file_installer_mode_var,
        ), "check_fomod_archive_file_installer_mode")
        self.fomod_archive_file_installer_mode_check.pack(anchor="w", padx=(32, 0), pady=(1, 0))
        self._track_text(
            ttk.Label(mod_files_group, text=self._t("archive_file_installer_description"),
                      wraplength=900, justify="left", foreground="#555555"),
            "archive_file_installer_description",
        ).pack(anchor="w", padx=(2, 0), pady=(4, 0))


        mod_matching = self._track_text(
            ttk.LabelFrame(outer, text=self._t("transfer_matching_group"), padding=8),
            "transfer_matching_group",
        )
        mod_matching.pack(fill="x", pady=(0, 8))
        self._track_text(ttk.Label(
            mod_matching, text=self._t("transfer_matching_note"), wraplength=900,
            justify="left",
        ), "transfer_matching_note").pack(anchor="w", padx=4, pady=(0, 7))
        self.matching_rows_container = ttk.Frame(mod_matching)
        self.matching_rows_container.pack(fill="x", expand=True)
        self.matching_add_row_button = self._track_text(ttk.Button(
            mod_matching, text=self._t("transfer_matching_add_row"),
            command=self._add_matching_row,
        ), "transfer_matching_add_row")
        self.matching_add_row_button.pack(anchor="w", padx=4, pady=(7, 0))
        self._render_matching_rows()

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x", pady=(0, 8))
        self.run_button = self._track_text(ttk.Button(buttons, text=self._t("transfer_run"), command=self._run), "transfer_run")
        self.run_button.pack(side="left")
        self.progress_bar = ProgressDisplay(buttons, textvariable=self.status_var)
        self.progress_bar.pack(side="left", padx=(10, 0), fill="x", expand=True)
        self.cancel_button = self._track_text(ttk.Button(
            buttons, text=self._t("transfer_cancel"), command=self._request_cancel, state="disabled",
        ), "transfer_cancel")
        self.cancel_button.pack(side="left", padx=(8, 0))
        self._draw_transfer_progress()

        logs = self._track_text(ttk.LabelFrame(outer, text=self._t("transfer_logs"), padding=8), "transfer_logs")
        self.log_frame = logs
        logs.pack(fill="both", expand=True)
        self.log_text = tk.Text(logs, height=28, wrap="word", state="disabled", font=("Consolas", 9))
        scroll = ttk.Scrollbar(logs, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.log_text.tag_configure("ERROR", foreground="#b00020")
        self.log_text.tag_configure("WARNING", foreground="#9a6500")

    def _build_order_rule_storage_choice(self, parent: Any, row: int) -> None:
        """Create the global/profile choice; it is placed only when Vortex supports both."""
        self.order_rule_storage_frame = ttk.Frame(parent)
        self._track_text(
            ttk.Label(self.order_rule_storage_frame, text=self._t("order_rule_storage_label")),
            "order_rule_storage_label",
        ).pack(anchor="w")
        self.order_rule_storage_radios = []
        for value, key in (
            (ORDER_RULE_STORAGE_GLOBAL, "order_rule_storage_global"),
            (ORDER_RULE_STORAGE_PROFILE, "order_rule_storage_profile"),
        ):
            radio = self._track_text(
                ttk.Radiobutton(
                    self.order_rule_storage_frame, text=self._t(key),
                    value=value, variable=self.order_rule_storage_var,
                ),
                key,
            )
            radio.pack(anchor="w")
            self.order_rule_storage_radios.append(radio)
        if ORDER_RULE_STORAGE_CHOICE_VISIBLE:
            self.order_rule_storage_frame.grid(row=row, column=0, sticky="w", padx=(22, 0), pady=(0, 3))

    def _matching_filter_label(self, filter_key: str) -> str:
        return self._t(f"matching_filter_{filter_key}")

    def _save_matching_configuration(self) -> None:
        self.matching_rows = _normalize_saved_matching_rows(self.matching_rows)
        _save_matching_rows(self.matching_rows)

    def _set_matching_controls_state(self, state: str) -> None:
        for widget in getattr(self, "_matching_controls", []):
            try:
                widget.configure(state=state)
            except tk.TclError:
                continue

    def _on_matching_filter_mousewheel(self, event: Any) -> str:
        """Prevent a wheel gesture from changing a Mod Matching filter."""
        return "break"

    def _render_matching_rows(self) -> None:
        """Draw filter boxes as horizontal AND groups and rows as fallback tiers."""
        container = getattr(self, "matching_rows_container", None)
        if container is None:
            return
        for child in container.winfo_children():
            child.destroy()
        self._matching_controls = []
        self.matching_rows = _normalize_saved_matching_rows(self.matching_rows)
        filter_labels = [self._matching_filter_label(key) for key in MOD_MATCHING_FILTERS]

        for row_index, row_filters in enumerate(self.matching_rows):
            row_frame = ttk.LabelFrame(
                container,
                text=f"{self._t('transfer_matching_row')} {row_index + 1}",
                padding=5,
            )
            if row_index:
                ttk.Label(container, text=self._t("transfer_matching_or"), font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=12, pady=(0, 4))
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
                    ttk.Label(inner, text=self._t("transfer_matching_and"), font=("Segoe UI", 10, "bold")).pack(side="left", padx=5)
                box = ttk.LabelFrame(
                    inner,
                    text=self._matching_filter_label(filter_key),
                    padding=6,
                )
                box.pack(side="left", fill="y", padx=(2, 6), pady=2)
                combo = ttk.Combobox(
                    box, state="readonly", width=29,
                    values=filter_labels,
                )
                # Set the stable item index rather than translated text. This
                # avoids collisions when a language uses identical labels and
                # prevents startup/render-generated selection events from
                # being mistaken for a user's filter change.
                combo.current(MOD_MATCHING_FILTERS.index(filter_key))
                combo.pack(fill="x", pady=(0, 5))

                def on_filter_changed(
                    _event: Any, r=row_index, b=box_index, c=combo, card=box,
                ) -> None:
                    selected_key = _matching_filter_key_from_combo_index(c.current())
                    status, current_key = _apply_matching_filter_selection(
                        self.matching_rows, r, b, selected_key
                    )
                    if status in {"invalid", "unchanged", "duplicate"}:
                        # Always restore the CURRENT model value. Do not use the
                        # filter value captured during rendering: this widget can
                        # receive multiple changes before it is re-rendered.
                        if current_key in MOD_MATCHING_FILTERS:
                            c.current(MOD_MATCHING_FILTERS.index(current_key))
                        if status == "duplicate":
                            messagebox.showinfo(
                                self._t("transfer_matching_group"),
                                self._t("transfer_matching_duplicate_filter"), parent=self,
                            )
                        return
                    card.configure(text=self._matching_filter_label(current_key))
                    self._save_matching_configuration()

                # Bind after the widget has completed its initial selection.
                # On some Tk/ttk builds, rotating the mouse wheel over a
                # readonly Combobox cycles its current value and emits
                # <<ComboboxSelected>>. In a row with AND filters, that can
                # accidentally select a duplicate and show a misleading
                # duplicate-filter dialog. Matching filters are changed via
                # the dropdown selection itself, so ignore wheel events over
                # these small selector fields (Windows/macOS and Linux).
                def bind_matching_event(
                    c=combo, callback=on_filter_changed
                ) -> None:
                    try:
                        if c.winfo_exists():
                            c.bind("<<ComboboxSelected>>", callback)
                            # Put a dedicated bindtag before ttk's class binding.
                            # This prevents wheel rotation from selecting the next
                            # or previous filter, while forwarding the wheel to the
                            # page canvas so normal scrolling still works. The user
                            # must open the arrow and click an actual list entry.
                            tag = f"MatchingFilterWheel_{id(c)}"
                            tags = list(c.bindtags())
                            if tag not in tags:
                                class_pos = tags.index("TCombobox") if "TCombobox" in tags else 1
                                tags.insert(class_pos, tag)
                                c.bindtags(tuple(tags))
                            c.bind_class(tag, "<MouseWheel>", self._on_matching_filter_mousewheel)
                            c.bind_class(tag, "<Button-4>", self._on_matching_filter_mousewheel)
                            c.bind_class(tag, "<Button-5>", self._on_matching_filter_mousewheel)
                    except (tk.TclError, ValueError):
                        # A language refresh may have replaced this widget
                        # before the scheduled idle callback runs.
                        return

                self.after_idle(bind_matching_event)
                remove_box = ttk.Button(
                    box, text=self._t("transfer_matching_remove_box"),
                    command=lambda r=row_index, b=box_index: self._remove_matching_box(r, b),
                    state="normal" if len(row_filters) > 1 else "disabled",
                )
                remove_box.pack(anchor="e")
                self._matching_controls.extend((combo, remove_box))

            add_box = ttk.Button(
                inner, text=self._t("transfer_matching_add_box"),
                command=lambda r=row_index: self._add_matching_box(r),
            )
            add_box.pack(side="left", padx=(2, 6), pady=18, anchor="center")
            self._matching_controls.append(add_box)

            row_actions = ttk.Frame(row_frame)
            row_actions.pack(fill="x", pady=(3, 0))
            if len(self.matching_rows) > 1:
                remove_row = ttk.Button(
                    row_actions, text=self._t("transfer_matching_remove_row"),
                    command=lambda r=row_index: self._remove_matching_row(r),
                )
                remove_row.pack(side="right")
                self._matching_controls.append(remove_row)
        self._matching_controls.append(self.matching_add_row_button)
        self._set_matching_controls_state("normal")

    def _add_matching_box(self, row_index: int) -> None:
        if not 0 <= row_index < len(self.matching_rows):
            return
        used = set(self.matching_rows[row_index])
        next_filter = next((key for key in MOD_MATCHING_FILTERS if key not in used), None)
        if next_filter is None:
            messagebox.showinfo(
                self._t("transfer_matching_group"),
                self._t("transfer_matching_all_filters_used"), parent=self,
            )
            return
        self.matching_rows[row_index].append(next_filter)
        self._save_matching_configuration()
        self._render_matching_rows()

    def _remove_matching_box(self, row_index: int, box_index: int) -> None:
        if not 0 <= row_index < len(self.matching_rows):
            return
        row = self.matching_rows[row_index]
        if not 0 <= box_index < len(row) or len(row) <= 1:
            return
        row.pop(box_index)
        self._save_matching_configuration()
        self._render_matching_rows()

    def _add_matching_row(self) -> None:
        # Prefer an archive-name fallback, then either Nexus ID, then names.
        self.matching_rows.append([_next_matching_row_filter(self.matching_rows)])
        self._save_matching_configuration()
        self._render_matching_rows()

    def _remove_matching_row(self, row_index: int) -> None:
        if not 0 <= row_index < len(self.matching_rows) or len(self.matching_rows) <= 1:
            return
        self.matching_rows.pop(row_index)
        self._save_matching_configuration()
        self._render_matching_rows()

    def _auto_detect_vortex_executable(self) -> None:
        if self.vortex_executable_var.get().strip():
            return
        try:
            detected_executable = discover_vortex_executable()
        except (FileNotFoundError, OSError):
            return
        self.vortex_executable_var.set(str(detected_executable))

    def _on_direct_toggle(self) -> None:
        source, target = self._direction()
        # The target-side direct Vortex import can be used from either source
        # manager. For a Vortex source the same selector also chooses live DB
        # versus saved JSON when reading the source profile.
        direct_write_enabled = target == "Vortex" and bool(self.direct_vortex_var.get())
        selector_visible = source == "Vortex" or direct_write_enabled
        method_state = "normal" if selector_visible else "disabled"
        direct_db_available = os.environ.get("MVTB_PLYVEL_NEXT_AVAILABLE", "1") != "0"
        self.vortex_method_direct_radio.configure(
            state=method_state if direct_db_available else "disabled"
        )
        self.vortex_method_cli_radio.configure(state=method_state)
        if selector_visible:
            self.vortex_method_group.pack(fill="x", pady=(0, 8), before=self.target_group)
        else:
            self.vortex_method_group.pack_forget()
        self._on_vortex_write_method_changed()
        if target == "Vortex":
            self._auto_detect_vortex_executable()

    def _on_vortex_write_method_changed(self) -> None:
        method = self.vortex_write_method_var.get()
        if method not in {"direct_db", "cli_merge"}:
            method = "direct_db"
            self.vortex_write_method_var.set(method)
        if method == "direct_db" and os.environ.get("MVTB_PLYVEL_NEXT_AVAILABLE") == "0":
            method = "cli_merge"
            self.vortex_write_method_var.set(method)
        source, target = self._direction()
        active_write = target == "Vortex" and bool(self.direct_vortex_var.get())
        cli_selected = active_write and method == "cli_merge"
        executable_state = "normal" if target == "Vortex" else "disabled"
        self.vortex_executable_entry.configure(state=executable_state)
        self.vortex_exe_browse.configure(state=executable_state)
        if target == "Vortex" or cli_selected:
            self._auto_detect_vortex_executable()
        self._sync_archive_installer_options()

    def _on_direction_changed(self, _event: Any = None) -> None:
        # Persist manually typed paths for the previous source and destination
        # independently, even when both ends use the same manager type.
        previous = getattr(self, "current_direction_code", None)
        if previous in self.DIRECTION_KEYS:
            old_source, old_target, _old_label = self.DIRECTION_KEYS[previous]
            # Persist the two endpoint values independently, including when
            # old_source == old_target (MO2 -> MO2 / Vortex -> Vortex).
            self.source_manager_paths[old_source] = self.source_path_var.get().strip().strip('"')
            self.target_manager_paths[old_target] = self.target_path_var.get().strip().strip('"')
        self.current_direction_code = self.direction_labels.get(
            self.direction_var.get(), "vortex_to_mo2"
        )
        source, target, _label = self.DIRECTION_KEYS[self.current_direction_code]
        self._sync_separator_options()
        self._sync_requires_recommends_option()
        self._sync_order_rule_storage_option()
        self._sync_archive_installer_options()
        self._sync_fomod_option_states()
        self.game_combo.configure(state="readonly" if source == "Vortex" else "disabled")
        for widget in (self.source_vortex_instance_label, self.source_vortex_instance_combo):
            widget.grid() if source == "Vortex" else widget.grid_remove()
        direct_state = "normal" if target == "Vortex" else "disabled"
        self.direct_vortex_check.configure(state=direct_state)
        self._on_direct_toggle()
        self._set_matching_controls_state("normal")
        self.source_path_var.set(self.source_manager_paths.get(source, ""))
        self.target_path_var.set(self.target_manager_paths.get(target, ""))
        if target == "Vortex":
            self.vortex_instance_var.set(str(infer_vortex_instance_number(self.target_path_var.get())))
        self.vortex_instance_combo.configure(state="readonly" if target == "Vortex" else "disabled")
        self._target_folder_resolution = None
        self._direction_scan_hint_text = _tr_source(
            "{source} → {target}: scan the source profile before transferring.",
            source=source, target=target,
        )
        self.status_var.set(self._direction_scan_hint_text)
        self._forget_source_scan()

    def _forget_source_scan(self) -> None:
        """Drop everything read from the previous source."""
        self.source_scan = None
        self.source_state = None
        self.source_snapshot = None
        self.mo2_info = None
        self.mo2_game_identity = None
        self.source_profiles.clear()
        self.source_games.clear()
        self.profile_combo["values"] = []
        self.game_combo["values"] = []
        self.source_game_var.set("")
        self.source_profile_var.set("")

    def _show_source_vortex_instance(self, *_args: Any) -> None:
        """Show the instance of the source folder; any other folder shows none."""
        raw = self.source_path_var.get().strip().strip('"')
        number = infer_vortex_instance_number(raw)
        try:
            known = number > 1 or bool(raw) and Path(raw).expanduser().resolve() == default_vortex_user_data_root()
        except (OSError, RuntimeError, ValueError):
            known = False
        self.source_vortex_instance_var.set(str(number) if known else "")

    def _on_source_vortex_instance_selected(self, _event: Any = None) -> None:
        """Use an existing Vortex instance as source; nothing is created or changed there."""
        if self.worker_running or self._manager_preflight_pending:
            self._show_source_vortex_instance()
            return
        from .collection_gui import _collection_vortex_instance_user_data_path
        number = self.source_vortex_instance_var.get()
        self._auto_detect_vortex_executable()
        try:
            selected = _collection_vortex_instance_user_data_path(
                int(number), self.source_path_var.get(), self.vortex_executable_var.get().strip().strip('"'))
        except (OSError, RuntimeError, ValueError) as exc:
            messagebox.showwarning(self._t("transfer_error"), str(exc), parent=self)
            self._show_source_vortex_instance()
            return
        if not selected.is_dir():
            messagebox.showwarning(
                self._t("transfer_error"), f"{self._t('transfer_source_missing')}\n{selected}", parent=self)
            self._show_source_vortex_instance()
            return
        self.source_path_var.set(str(selected))
        self.source_manager_paths["Vortex"] = str(selected)
        self.parent_app._remember_vortex_user_data(selected, origin="transfer_source")
        self._forget_source_scan()
        self.status_var.set(self._direction_scan_hint_text)

    def _browse_source(self) -> None:
        chosen = filedialog.askdirectory(title=self._t("transfer_choose_source"),
                                         initialdir=self.source_path_var.get() or str(Path.home()))
        if chosen:
            source_manager, _target_manager = self._direction()
            selected_path = Path(chosen).expanduser().resolve()
            if source_manager == "Vortex":
                resolved_path = resolve_vortex_live_user_data_folder(selected_path)
            else:
                try:
                    resolved_path = resolve_mo2_instance(selected_path)
                    remember_mo2_instance(resolved_path)
                except FileNotFoundError:
                    # Preserve the browse behavior for not-yet-configured or
                    # placeholder directories. The explicit Scan action runs
                    # the strict resolver and reports the missing instance.
                    resolved_path = selected_path
            self.source_path_var.set(str(resolved_path))
            self.source_manager_paths[source_manager] = str(resolved_path)
            if source_manager == "Vortex":
                self.parent_app._remember_vortex_user_data(resolved_path, origin="transfer_source")
            if resolved_path != selected_path:
                self.status_var.set(
                    f"Detected Vortex --user-data root: {resolved_path} "
                    f"(database: {resolved_path / 'state.v2'})"
                )
            self.source_scan = None
            self.source_state = None
            self.source_snapshot = None
            self.mo2_info = None
            self.mo2_game_identity = None
            self.source_profiles.clear()
            self.profile_combo["values"] = []

    def _vortex_instance_game_id_hint(self) -> str:
        """Best available Vortex game ID for a new isolated user-data instance."""
        if self.mo2_game_identity is not None:
            return str(self.mo2_game_identity.vortex_id or "skyrimse")
        if isinstance(self.mo2_info, dict):
            raw_game = self.mo2_info.get("gameDomain") or self.mo2_info.get("gameName")
            if raw_game:
                try:
                    return str(identity_from_mo2(raw_game).vortex_id or "skyrimse")
                except (TypeError, ValueError):
                    pass
        return "skyrimse"

    def _selected_vortex_instance_number(self) -> int:
        try:
            number = int(self.vortex_instance_var.get())
        except (TypeError, ValueError):
            number = 1
        return number if 1 <= number <= 10 else 1

    def _on_vortex_instance_selected(self, _event: Any = None) -> None:
        """Apply the selected preconfigured Vortex user-data instance."""
        _source_manager, target_manager = self._direction()
        if target_manager != "Vortex":
            return
        number = self._selected_vortex_instance_number()
        if number == 1:
            resolved = default_vortex_user_data_root()
            self.target_path_var.set(str(resolved))
            self.target_manager_paths["Vortex"] = str(resolved)
            self.parent_app._remember_vortex_user_data(resolved, origin="transfer_target")
            self.status_var.set(f"Vortex Instance1 selected: {resolved}")
            return

        self._auto_detect_vortex_executable()
        executable = self.vortex_executable_var.get().strip().strip('"')
        if not executable or not Path(executable).is_file():
            try:
                target = vortex_instance_user_data_path(number, executable or None)
            except FileNotFoundError:
                self.status_var.set(
                    f"Vortex Instance{number}: Vortex was not detected. Select Vortex.exe or browse to its Vortex Data folder."
                )
                return
            self.target_path_var.set(str(target))
            self.target_manager_paths["Vortex"] = str(target)
            self.status_var.set(
                f"Vortex Instance{number} path selected. Choose the Vortex.exe below to prepare its shortcut."
            )
            return
        if not confirm_and_close_running_mod_managers(
            self, self._t, manager_names=("Vortex",), status_var=self.status_var,
        ):
            return
        try:
            setup = prepare_vortex_instance(
                executable, instance_number=number,
                game_id=self._vortex_instance_game_id_hint(),
                create_shortcut=False, logger=logging.getLogger(__name__),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            handled, _closed = close_manager_from_guard_error(
                self, self._t, exc, status_var=self.status_var,
            )
            if not handled:
                messagebox.showerror(self._t("transfer_error"), str(exc), parent=self)
            return
        if setup is None:
            target = vortex_instance_user_data_path(number, executable)
            self.target_path_var.set(str(target))
            self.target_manager_paths["Vortex"] = str(target)
            self.status_var.set(f"Could not prepare Vortex Instance{number}; target selected: {target}")
            return
        self.vortex_executable_var.set(str(setup.executable))
        self.target_path_var.set(str(setup.user_data_root))
        self.target_manager_paths["Vortex"] = str(setup.user_data_root)
        self._target_folder_resolution = None
        if setup.initialized:
            self._vortex_instance_shortcut_first_launch_flow(setup, [setup.executable.parent])
            self.parent_app._remember_vortex_user_data(setup.user_data_root, origin="transfer_target")
        elif setup.created_user_data_root:
            if not self._vortex_instance_shortcut_first_launch_flow(setup, [setup.executable.parent]):
                self.status_var.set(self._t("transfer_vortex_instance_first_launch_required").format(
                    instance_name=setup.instance_name,
                ))
                return
        self.status_var.set(
            f"Vortex {setup.instance_name} selected: user-data={setup.user_data_root}; "
            f"staging={setup.staging_root}; shortcut={setup.shortcut_path}"
        )

    def _browse_target(self) -> None:
        chosen = filedialog.askdirectory(title=self._t("transfer_choose_target"),
                                         initialdir=self.target_path_var.get() or str(Path.home()))
        if not chosen:
            return
        _source_manager, target_manager = self._direction()
        selected_path = Path(chosen).expanduser().resolve()
        setup = None
        instance_number = self._selected_vortex_instance_number()
        if target_manager == "Vortex" and instance_number >= 2:
            if not confirm_and_close_running_mod_managers(
                self, self._t, manager_names=("Vortex",), status_var=self.status_var,
            ):
                return
            try:
                setup = prepare_vortex_instance(
                    selected_path, instance_number=instance_number,
                    game_id=self._vortex_instance_game_id_hint(),
                    create_shortcut=False, logger=logging.getLogger(__name__),
                )
                # Selecting the installation or Vortex Data container can be
                # used as a shortcut to prepare the currently selected instance.
                if setup is None and selected_path.name.casefold() in {"vortex", "vortex data"}:
                    executable = self.vortex_executable_var.get().strip().strip('"')
                    if executable:
                        setup = prepare_vortex_instance(
                            executable, instance_number=instance_number,
                            game_id=self._vortex_instance_game_id_hint(),
                            create_shortcut=False, logger=logging.getLogger(__name__),
                        )
            except (OSError, RuntimeError, ValueError) as exc:
                handled, _closed = close_manager_from_guard_error(
                    self, self._t, exc, status_var=self.status_var,
                )
                if not handled:
                    messagebox.showerror(self._t("transfer_error"), str(exc), parent=self)
                return
        if setup is not None:
            resolved_path = setup.user_data_root
            self.vortex_executable_var.set(str(setup.executable))
            self._target_folder_resolution = (
                (str(selected_path), str(resolved_path)) if selected_path != resolved_path else None
            )
            self.status_var.set(
                f"Vortex {setup.instance_name} prepared: user-data={setup.user_data_root}; "
                f"staging={setup.staging_root}; shortcut={setup.shortcut_path}"
            )
            if setup.initialized:
                self._vortex_instance_shortcut_first_launch_flow(
                    setup, [selected_path, setup.executable.parent],
                )
                self.parent_app._remember_vortex_user_data(resolved_path, origin="transfer_target")
            elif setup.created_user_data_root:
                if not self._vortex_instance_shortcut_first_launch_flow(setup, [selected_path, setup.executable.parent]):
                    self.status_var.set(self._t("transfer_vortex_instance_first_launch_required").format(
                        instance_name=setup.instance_name,
                    ))
        else:
            if target_manager == "Vortex":
                resolved_path = resolve_vortex_live_user_data_folder(selected_path)
            else:
                try:
                    resolved_path = resolve_mo2_instance(selected_path)
                except (OSError, ValueError, RuntimeError) as exc:
                    # A MO2 target may be a new destination directory that has
                    # not been initialized yet. Keep that browse selection as
                    # the endpoint; the transfer worker performs the strict
                    # instance/configuration validation before writing anything.
                    # Existing application/instance folders (including a
                    # selected ModOrganizer.exe directory) are normalized by
                    # resolve_mo2_instance and remembered normally.
                    if selected_path.is_dir():
                        resolved_path = selected_path
                    else:
                        messagebox.showerror(self._t("transfer_error"), str(exc), parent=self)
                        return
                else:
                    remember_mo2_instance(resolved_path)
            self._target_folder_resolution = (
                (str(selected_path), str(resolved_path)) if resolved_path != selected_path else None
            )
            if target_manager == "Vortex":
                self.parent_app._remember_vortex_user_data(resolved_path, origin="transfer_target")
                if resolved_path != selected_path:
                    self.status_var.set(
                        f"Detected Vortex --user-data profile folder: {resolved_path}"
                    )
        self.target_path_var.set(str(resolved_path))
        self.target_manager_paths[target_manager] = str(resolved_path)
        if target_manager == "Vortex":
            self.vortex_instance_var.set(str(infer_vortex_instance_number(resolved_path)))

    def _browse_downloads(self) -> None:
        chosen = filedialog.askdirectory(title=self._t("transfer_choose_downloads"),
                                         initialdir=self.downloads_var.get() or str(Path.home()))
        if chosen:
            self.downloads_var.set(chosen)

    def _browse_vortex_executable(self) -> None:
        chosen = filedialog.askopenfilename(
            title=self._t("transfer_choose_vortex_executable"),
            filetypes=[("Vortex executable", "Vortex.exe"), ("Executable files", "*.exe"), ("All files", "*.*")],
        )
        if chosen:
            self.vortex_executable_var.set(chosen)
            _source_manager, target_manager = self._direction()
            if target_manager == "Vortex" and self._selected_vortex_instance_number() >= 2:
                self._on_vortex_instance_selected()

    def _scan_source(self) -> None:
        if self.worker_running or self._manager_preflight_pending:
            return
        source_manager, _ = self._direction()
        raw = self.source_path_var.get().strip().strip('"')
        if raw and source_manager == "Vortex":
            normalized = resolve_vortex_live_user_data_folder(raw)
            self.parent_app._remember_vortex_user_data(normalized, origin="transfer_source")
            if normalized != Path(raw).expanduser().resolve():
                self.status_var.set(
                    f"Detected Vortex --user-data root: {normalized} "
                    f"(database: {normalized / 'state.v2'})"
                )
                self.source_path_var.set(str(normalized))
                raw = str(normalized)
        if not raw or not Path(raw).is_dir():
            messagebox.showerror(self._t("transfer_error"), self._t("transfer_source_missing"))
            return
        if source_manager == "MO2":
            try:
                normalized_mo2 = resolve_mo2_instance(Path(raw).expanduser())
                remember_mo2_instance(normalized_mo2)
                self.source_path_var.set(str(normalized_mo2))
                self.source_manager_paths["MO2"] = str(normalized_mo2)
                raw = str(normalized_mo2)
            except (OSError, ValueError) as exc:
                messagebox.showerror(self._t("transfer_error"), str(exc))
                return
        source_read_mode = _vortex_source_state_read_mode(raw) if source_manager == "Vortex" else "mo2_files"
        if source_manager == "Vortex" and source_read_mode in {"direct_db", "cli_merge"}:
            self._request_manager_preflight(
                ("Vortex",),
                lambda approved: self._start_source_scan(
                    source_manager, raw, source_read_mode, approved,
                ),
            )
            return
        self._start_source_scan(source_manager, raw, source_read_mode, [])

    def _request_manager_preflight(
        self, manager_names: tuple[str, ...], on_complete: Any,
    ) -> None:
        """Detect manager processes away from Tk and resume through a UI callback."""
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

    def _start_source_scan(
        self, source_manager: str, raw: str, source_read_mode: str,
        approved_managers: list[str] | None,
    ) -> None:
        if approved_managers is None:
            return
        self.source_manager_paths[source_manager] = raw
        self.worker_running = True
        self.source_scan_button.configure(state="disabled")
        self.run_button.configure(state="disabled")
        threading.Thread(
            target=self._scan_worker,
            args=(source_manager, Path(raw), source_read_mode, tuple(approved_managers)),
            daemon=True,
        ).start()

    def _scan_worker(
        self, source_manager: str, source_path: Path,
        source_read_mode: str = "json_snapshot",
        manager_names_to_close: tuple[str, ...] = (),
    ) -> None:
        lower_current_thread_priority()
        operation = f"scan-{source_manager.lower()}-source"
        logger, collector = create_deferred_scan_logger(operation)
        logger.addHandler(QueueLogHandler(self.messages))
        try:
            if manager_names_to_close:
                remaining = close_running_mod_managers(
                    manager_names=manager_names_to_close, timeout=25.0, poll_interval=0.5,
                )
                if remaining:
                    raise DirectVortexMigrationError(
                        "The source scan was stopped because the requested manager did not exit: "
                        + " and ".join(remaining)
                        + ". Close it completely, including its system-tray process, and scan again."
                    )
            if source_manager == "MO2":
                info = inspect_mo2_instance(source_path, logger)
                self.messages.put(("scan_mo2_done", info))
            else:
                db_path = source_path / "state.v2"
                # Prefer the live source state.v2 based on its real on-disk
                # layout. The selected destination write method must not make
                # source scanning fall back to a potentially stale JSON backup.
                if source_read_mode == "cli_merge":
                    from .backup_manager import default_backup_directory
                    read_preflight = create_bridge_vortex_cli_merge_preflight(
                        source_path, default_backup_directory() / "source_scan", logger,
                        vortex_executable=self.vortex_executable_var.get().strip().strip('"') or None,
                    )
                    if read_preflight is None:
                        raise DirectVortexMigrationError(
                            f"Could not read the file-backed Vortex database through its native CLI: {db_path}"
                        )
                    state = read_preflight.state
                    snapshot = read_preflight.snapshot
                    logger.info("Vortex source read using its CLI because state.v2 is file-backed: %s", db_path)
                elif source_read_mode == "direct_db":
                    clear_stale_vortex_leveldb_lock(source_path, logger)
                    state = load_vortex_leveldb_discovery_state(source_path, logger)
                    stamp = db_path.stat().st_mtime
                    from datetime import datetime
                    snapshot = VortexStateFile(
                        path=db_path, root=source_path, kind="live-leveldb",
                        modified_at=datetime.fromtimestamp(stamp).astimezone(), age_seconds=0.0,
                    )
                    logger.info("Vortex source read directly from current state.v2 (LevelDB), independent of destination write method")
                else:
                    snapshot = discover_vortex_state_file(source_path, logger=logger)
                    state = load_vortex_state(snapshot, logger)
                    logger.warning(
                        "No live state.v2 database was available in the selected Vortex source folder; "
                        "the newest available JSON state snapshot is being used instead."
                    )
                summary = summarize_vortex_state(state, snapshot)
                fingerprint = _vortex_source_fingerprint(source_path, source_read_mode, snapshot)
                logger.info("Vortex source ready: method=%s games=%d profiles=%d",
                            source_read_mode, len(summary.get("games", [])), len(summary.get("profiles", [])))
                self.messages.put((
                    "scan_vortex_done", state, snapshot, summary, source_read_mode,
                    fingerprint, str(source_path.expanduser().resolve()),
                ))
        except Exception as exc:
            logger.exception("Source scan failed: %s", exc)
            self.messages.put(("transfer_error", str(exc)))
        finally:
            self.parent_app._store_deferred_scan_logs(operation, collector.entries)
            finish_deferred_scan_logger(logger)
            self.messages.put(("scan_done",))


    def _populate_vortex_profiles(self, summary: dict[str, Any]) -> None:
        games = summary.get("games", [])
        self.source_games = {}
        game_labels = []
        for game in games:
            label = f"{game.get('name') or game.get('id')} [{game.get('id')}]"
            self.source_games[label] = str(game.get("id"))
            game_labels.append(label)
        self.game_combo["values"] = game_labels
        active_game = summary.get("activeGameId")
        chosen_game = next((x for x in game_labels if self.source_games[x] == active_game),
                           game_labels[0] if game_labels else "")
        self.source_game_var.set(chosen_game)
        self._refresh_vortex_profiles(summary)

    def _refresh_vortex_profiles(self, summary: dict[str, Any]) -> None:
        game_id = self.source_games.get(self.source_game_var.get())
        self.source_profiles = {}
        options = []
        for profile in summary.get("profiles", []):
            if profile.get("gameId") not in (None, "", game_id):
                continue
            count = format_source_profile_counts(profile, self._t)
            label = f"{profile.get('name') or profile.get('id')} [{profile.get('id')}] — {count}"
            self.source_profiles[label] = str(profile.get("id"))
            options.append(label)
        self.profile_combo["values"] = options
        active_id = summary.get("activeProfileId")
        chosen = next((x for x in options if self.source_profiles[x] == active_id), options[0] if options else "")
        self.source_profile_var.set(chosen)

    def _on_game_changed(self, _event: Any = None) -> None:
        if self.source_scan and self.source_scan.get("manager") == "vortex":
            self._refresh_vortex_profiles(self.source_scan["summary"])

    def _profile_id(self) -> str | None:
        return self.source_profiles.get(self.source_profile_var.get())

    def _selected_game_identity(self, source_manager: str) -> GameIdentity:
        """Resolve manager-specific game identifiers from the selected source."""
        if source_manager == "MO2":
            if self.mo2_game_identity is not None:
                return self.mo2_game_identity
            raw_game = self.mo2_info.get("gameDomain") if isinstance(self.mo2_info, dict) else None
            return identity_from_mo2(raw_game)

        game_id = self.source_games.get(self.source_game_var.get())
        if not game_id:
            raise ValueError("Select a game in the source section and scan the Vortex source again.")
        summary = self.source_scan.get("summary", {}) if isinstance(self.source_scan, dict) else {}
        metadata = next((
            item for item in summary.get("games", [])
            if isinstance(item, dict) and str(item.get("id")) == str(game_id)
        ), {})
        return identity_from_vortex(game_id, metadata)

    def _draw_transfer_progress(self) -> None:
        """Update the progress percentage without deriving the status caption from it."""
        progress = getattr(self, "progress_bar", None)
        if progress is None:
            return
        total = max(0, int(self.progress_total))
        current = max(0, min(int(self.progress_current), total)) if total else 0
        if total:
            progress.set_progress(
                current, total,
                counter_text=getattr(self, "progress_counter_text", None),
            )
        else:
            progress.set_indeterminate()

    def _set_transfer_progress(
        self, current: int, total: int, label: str = "",
        counter_text: str | None = None,
    ) -> None:
        self.progress_current = max(0, int(current or 0))
        self.progress_total = max(0, int(total or 0))
        self.progress_label = str(label or "")
        self.progress_counter_text = None if counter_text is None else str(counter_text)
        if self.progress_label:
            self.status_var.set(self.progress_label)
        self._draw_transfer_progress()

    def _show_centered_confirmation(
        self, title: str, prompt: str, yes_label: str, cancel_label: str,
    ) -> bool:
        """Show a centered, audible modal confirmation dialog.

        The window is centered on the primary screen like the application's
        error dialogs, and uses the Windows warning sound where available.
        """
        dialog = tk.Toplevel(self)
        dialog.withdraw()
        dialog.title(title)
        dialog.transient(self.winfo_toplevel())
        dialog.resizable(False, False)

        ttk.Label(
            dialog, text=prompt, justify="left", wraplength=440,
        ).pack(fill="both", padx=20, pady=(18, 14))

        button_row = ttk.Frame(dialog)
        button_row.pack(fill="x", padx=20, pady=(0, 16))
        decision = {"yes": False}

        def _accept() -> None:
            decision["yes"] = True
            dialog.destroy()

        def _cancel() -> None:
            dialog.destroy()

        yes_button = ttk.Button(button_row, text=yes_label, command=_accept)
        yes_button.pack(side="left")
        ttk.Button(button_row, text=cancel_label, command=_cancel).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", _cancel)
        dialog.bind("<Escape>", lambda _event: _cancel())
        dialog.bind("<Return>", lambda _event: _accept())

        dialog.update_idletasks()
        width = max(460, dialog.winfo_reqwidth())
        height = dialog.winfo_reqheight()
        screen_width = dialog.winfo_screenwidth()
        screen_height = dialog.winfo_screenheight()
        x = max(0, (screen_width - width) // 2)
        y = max(0, (screen_height - height) // 2)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.deiconify()
        dialog.wait_visibility()

        # Use the native error sound category used by Windows error popups.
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

    def _vortex_instance_shortcut_first_launch_flow(self, setup, selected_folders: list[Path]) -> bool:
        """Find/create the selected InstanceN link with consent, then launch if needed."""
        search_roots = [*selected_folders, setup.data_container]
        link = find_vortex_instance_shortcut(search_roots, setup.user_data_root)
        created = False
        needs_first_launch = vortex_instance_requires_first_launch(
            setup.user_data_root, setup.instance_number,
        )
        if link is None:
            if needs_first_launch:
                prompt = self._t("transfer_vortex_instance_link_missing_prompt").format(
                    user_data=setup.user_data_root,
                    expected_link=setup.shortcut_path,
                    instance_name=setup.instance_name,
                )
                yes_label = self._t("transfer_yes_create_and_launch")
            else:
                prompt = self._t("transfer_vortex_instance_shortcut_create_prompt").format(
                    instance_name=setup.instance_name,
                    user_data=setup.user_data_root,
                    expected_link=setup.shortcut_path,
                )
                yes_label = self._t("transfer_create_shortcut")
            if not self._show_centered_confirmation(
                self._t("transfer_vortex_instance_link_missing_title"), prompt,
                yes_label, self._t("transfer_cancel"),
            ):
                # An initialized instance can still receive a profile transfer
                # without a desktop shortcut. A clean instance cannot, because
                # Vortex itself must first create state.v2 through its shortcut.
                return not needs_first_launch
            # Keep every generated shortcut beside its matching InstanceN data
            # folder, never in the selected Vortex application directory.
            link = setup.shortcut_path
            try:
                _create_windows_shortcut(link, setup.executable, setup.user_data_root)
            except (OSError, RuntimeError, ValueError) as exc:
                handled, _closed = close_manager_from_guard_error(
                    self, self._t, exc, status_var=self.status_var,
                )
                if not handled:
                    messagebox.showerror(self._t("transfer_error"), str(exc), parent=self)
                return not needs_first_launch
            created = True
        if needs_first_launch:
            if created:
                # Explicit approval to create the missing link also authorizes its first launch.
                launch_vortex_instance_shortcut(link)
                self.status_var.set(f"Started Vortex {setup.instance_name}: {link}")
                return False
            prompt = self._t("transfer_vortex_instance_first_launch_prompt").format(
                shortcut=link, instance_name=setup.instance_name,
            )
            if not self._show_centered_confirmation(
                self._t("transfer_vortex_instance_first_launch_title"), prompt,
                self._t("transfer_now_start"), self._t("transfer_cancel"),
            ):
                return False
            launch_vortex_instance_shortcut(link)
            self.status_var.set(f"Started Vortex {setup.instance_name}: {link}")
            return False
        return True

    def _confirm_enable_vortex_profile_management(self) -> bool:
        """Ask permission before changing the Vortex setting in state.v2."""
        return self._show_centered_confirmation(
            self._t("transfer_vortex_profile_management_enable_title"),
            self._t("transfer_vortex_profile_management_enable_prompt"),
            self._t("transfer_vortex_profile_management_enable_yes"),
            self._t("transfer_vortex_profile_management_enable_cancel"),
        )

    def _request_cancel(self) -> None:
        """Request a cooperative stop; the worker performs rollback if needed."""
        event = self._cancel_event
        if not self.worker_running or event is None or event.is_set():
            return
        event.set()
        self.cancel_button.configure(state="disabled")
        status = _tr_source("Cancellation requested; waiting for a safe checkpoint…")
        self.status_var.set(status)
        self.progress_bar.set_status(status)
        self._append_log(status)

    def _run(self) -> None:
        if self.worker_running or self.parent_app.worker_running:
            return
        source_manager, target_manager = self._direction()
        # Check both manager processes before any export/staging work starts.
        # Scanning may be done beforehand, but a transfer is only allowed while
        # both applications are fully closed.
        required_managers = required_managers_for_transfer(
            source_manager, target_manager, direct_vortex=bool(self.direct_vortex_var.get()),
        )
        if not confirm_and_close_running_mod_managers(
            self, self._t, manager_names=required_managers, status_var=self.status_var,
        ):
            return

        selected_source = Path(self.source_path_var.get().strip().strip('"')).expanduser()
        source = (resolve_vortex_live_user_data_folder(selected_source)
                  if source_manager == "Vortex" else selected_source.resolve())
        if source_manager == "Vortex":
            self.parent_app._remember_vortex_user_data(source, origin="transfer_source")
        if source_manager == "Vortex" and source != selected_source.resolve():
            self.source_path_var.set(str(source))
            self.status_var.set(
                f"Detected Vortex --user-data root: {source} (database: {source / 'state.v2'})"
            )
        selected_target = Path(self.target_path_var.get().strip().strip('"')).expanduser()
        target_folder_resolution = None
        instance_setup = None
        if target_manager == "Vortex":
            instance_number = self._selected_vortex_instance_number()
            try:
                # Instance1 is the ordinary %APPDATA%\Vortex data folder.
                # Isolated Instance2..10 are managed via exact MVTB markers and
                # their own --user-data shortcuts.
                if instance_number >= 2:
                    instance_setup = prepare_vortex_instance(
                        selected_target, instance_number=instance_number,
                        game_id=self._vortex_instance_game_id_hint(),
                        create_shortcut=False, logger=logging.getLogger(__name__),
                    )
                    if (instance_setup is None and not selected_target.exists()
                            and self.vortex_executable_var.get().strip()):
                        instance_setup = prepare_vortex_instance(
                            self.vortex_executable_var.get().strip().strip('"'),
                            instance_number=instance_number,
                            game_id=self._vortex_instance_game_id_hint(),
                            create_shortcut=False, logger=logging.getLogger(__name__),
                        )
                else:
                    instance_setup = None
            except (OSError, RuntimeError, ValueError) as exc:
                handled, _closed = close_manager_from_guard_error(
                    self, self._t, exc, status_var=self.status_var,
                )
                if not handled:
                    messagebox.showerror(self._t("transfer_error"), str(exc), parent=self)
                return
            if instance_setup is not None:
                target = instance_setup.user_data_root
                self.vortex_executable_var.set(str(instance_setup.executable))
                if selected_target.resolve() != target.resolve():
                    target_folder_resolution = (str(selected_target.resolve()), str(target))
                self.target_path_var.set(str(target))
                if instance_setup.initialized:
                    if not self._vortex_instance_shortcut_first_launch_flow(
                        instance_setup, [selected_target, instance_setup.executable.parent],
                    ):
                        return
                    self.parent_app._remember_vortex_user_data(target, origin="transfer_target")
                elif instance_setup.created_user_data_root:
                    if not self._vortex_instance_shortcut_first_launch_flow(instance_setup, [selected_target]):
                        self.status_var.set(self._t("transfer_vortex_instance_first_launch_required").format(
                            instance_name=instance_setup.instance_name,
                        ))
                        return
            else:
                if instance_number >= 2:
                    messagebox.showerror(
                        self._t("transfer_error"),
                        (
                            f"Vortex Instance{instance_number} could not be verified or prepared. "
                            "Select the correct Vortex.exe in the executable field first. "
                            "The Bridge will not treat an unverified InstanceN folder as a managed instance."
                        ),
                        parent=self,
                    )
                    return
                target = resolve_vortex_live_user_data_folder(selected_target)
                if target != selected_target.resolve():
                    target_folder_resolution = (str(selected_target.resolve()), str(target))
                    self.target_path_var.set(str(target))
                    self.status_var.set(f"Detected Vortex --user-data profile folder: {target}")
                self.parent_app._remember_vortex_user_data(target, origin="transfer_target")
        else:
            target = selected_target.resolve()
        if (target_manager == "Vortex" and self._selected_vortex_instance_number() >= 2
                and vortex_instance_requires_first_launch(target, self._selected_vortex_instance_number())):
            setup = instance_setup
            if setup is not None:
                if not self._vortex_instance_shortcut_first_launch_flow(setup, [selected_target]):
                    self.status_var.set(self._t("transfer_vortex_instance_first_launch_required").format(
                        instance_name=setup.instance_name,
                    ))
                    return
            else:
                self.status_var.set(self._t("transfer_vortex_instance_first_launch_required").format(
                    instance_name=f"Instance{self._selected_vortex_instance_number()}",
                ))
                return
        if target_manager == "Vortex" and instance_setup is not None:
            self.vortex_executable_var.set(str(instance_setup.executable))
        if target_manager == "Vortex":
            self.target_manager_paths[target_manager] = str(target)
        # Remember manager-specific paths even when the user typed them instead of browsing.
        self.source_manager_paths[source_manager] = str(source)
        self.target_manager_paths[target_manager] = str(target)
        profile_label = self.source_profile_var.get()
        if not source.is_dir() or not target.is_dir():
            messagebox.showerror(self._t("transfer_error"), self._t("transfer_source_missing"))
            return
        if source_manager == "MO2":
            try:
                source = resolve_mo2_instance(source)
                remember_mo2_instance(source)
            except (OSError, ValueError) as exc:
                messagebox.showerror(self._t("transfer_error"), str(exc))
                return
        if target_manager == "MO2":
            try:
                target = resolve_mo2_instance(target)
                remember_mo2_instance(target)
            except (OSError, ValueError) as exc:
                messagebox.showerror(self._t("transfer_error"), str(exc))
                return
        if not profile_label:
            messagebox.showwarning(self._t("transfer_error"), self._t("transfer_scan_first"))
            return
        target_name = self.target_profile_var.get().strip()
        if not target_name:
            messagebox.showwarning(self._t("transfer_error"), self._t("transfer_target_name_missing"))
            return
        overwrite_existing_profile = False
        if target_manager == "MO2":
            try:
                target_instance = resolve_mo2_instance(target)
                target_profiles_dir = Path(mo2_instance_paths(target_instance)["profiles"])
                existing_profile = target_profiles_dir / target_name
                if existing_profile.exists():
                    overwrite_existing_profile = self._show_centered_confirmation(
                        self._t("transfer_confirm_title"),
                        self._t("profile_exists_overwrite_prompt").format(name=target_name),
                        self._t("profile_overwrite_yes"),
                        self._t("profile_overwrite_cancel"),
                    )
                    if not overwrite_existing_profile:
                        return
            except (OSError, ValueError) as exc:
                handled, _closed = close_manager_from_guard_error(
                    self, self._t, exc, status_var=self.status_var,
                )
                if not handled:
                    messagebox.showerror(self._t("transfer_error"), str(exc), parent=self)
                return
        if source_manager == "Vortex":
            # Validate against the current source database layout, not the
            # destination's selected Vortex write method. A direct_db source
            # scan remains valid when the target is configured for CLI merge,
            # and vice versa, because these are independent endpoints.
            if not _vortex_source_scan_matches_current_source(
                self.source_scan, self.source_snapshot, source,
            ):
                messagebox.showwarning(self._t("transfer_error"), self._t("transfer_scan_first_method"))
                return
        if source_manager == "MO2":
            scanned_root = Path(self.mo2_info["root"]) if self.mo2_info and self.mo2_info.get("root") else None
            if (self.source_scan is None or self.source_scan.get("manager") != "mo2"
                    or scanned_root is None or scanned_root.resolve() != source.resolve()):
                messagebox.showwarning(self._t("transfer_error"), self._t("transfer_scan_first"))
                return

        try:
            game_identity = self._selected_game_identity(source_manager)
        except ValueError as exc:
            handled, _closed = close_manager_from_guard_error(
                self, self._t, exc, status_var=self.status_var,
            )
            if not handled:
                messagebox.showerror(self._t("transfer_error"), str(exc), parent=self)
            return

        vortex_write_method = self.vortex_write_method_var.get()
        enable_profile_management = False
        if target_manager == "Vortex":
            target_state_path = target / "state.v2"
            if target_state_path.is_file() and vortex_write_method == "direct_db":
                vortex_write_method = "cli_merge"
                self.vortex_write_method_var.set("cli_merge")
                logging.getLogger(__name__).warning(
                    "Vortex state database is file-backed; switching the target write method to Vortex CLI --merge: %s",
                    target_state_path,
                )
            elif target_state_path.is_dir():
                logging.getLogger(__name__).info(
                    "Vortex state database selected: %s (format=LevelDB directory)", target_state_path,
                )
            elif target_state_path.is_file():
                logging.getLogger(__name__).info(
                    "Vortex state database selected: %s (format=file-backed; Vortex CLI required)", target_state_path,
                )
        if target_manager == "Vortex" and bool(self.direct_vortex_var.get()):
            # Check the destination before any export or backup work starts.
            # The worker later exports the state again for its backup.
            try:
                preflight_logger = logging.getLogger(__name__)
                preflight_state, existing_vortex_profile = (
                    _inspect_vortex_target_profile_for_overwrite(
                        target, game_identity, target_name, vortex_write_method, preflight_logger,
                        self.vortex_executable_var.get().strip().strip('"') or None,
                    )
                )
                if not vortex_profile_management_enabled(preflight_state):
                    if not self._confirm_enable_vortex_profile_management():
                        return
                    # The CLI method writes this setting itself, together with the profile.
                    enable_profile_management = vortex_write_method != "direct_db"
                    if not enable_profile_management:
                        enable_vortex_profile_management(target, preflight_logger)
                        ensure_vortex_profile_management_enabled(
                            load_vortex_leveldb_state(target, preflight_logger))
                if existing_vortex_profile:
                    overwrite_existing_profile = self._show_centered_confirmation(
                        self._t("transfer_confirm_title"),
                        self._t("profile_exists_overwrite_prompt").format(name=target_name),
                        self._t("profile_overwrite_yes"),
                        self._t("profile_overwrite_cancel"),
                    )
                    if not overwrite_existing_profile:
                        return
                    context_profile = existing_vortex_profile[0]
                    self.status_var.set(
                        f"Existing Vortex profile will be overwritten: {target_name} ({context_profile})"
                    )
            except (VortexLevelDBError, OSError, DirectVortexMigrationError) as exc:
                handled, _closed = close_manager_from_guard_error(
                    self, self._t, exc, status_var=self.status_var,
                )
                if not handled:
                    messagebox.showerror(self._t("transfer_error"), str(exc), parent=self)
                return

        if target_manager == "MO2":
            warning = self._t("transfer_confirm_mo2")
        elif target_manager == "Vortex" and bool(self.direct_vortex_var.get()):
            warning_key = "transfer_confirm_vortex_direct_db" if vortex_write_method == "direct_db" else "transfer_confirm_vortex_direct"
            warning = self._t(warning_key)
        else:
            warning = self._t("transfer_confirm_vortex")
        if not messagebox.askyesno(self._t("transfer_confirm_title"), warning):
            return

        transfer_selection = _selection_for_transfer_target(
            {key: variable.get() for key, variable in self.transfer_selection_vars.items()},
            target_manager,
        )
        transfer_selection["vortex_fomod_to_mo2_plus"] = bool(
            transfer_selection.get("vortex_fomod_to_mo2_plus")
            and source_manager == "Vortex" and target_manager == "MO2"
        )
        archive_installer_selected = bool(self.archive_file_installer_var.get())
        # The checkbox callbacks make these modes mutually exclusive. Retain
        # a final safe guard for any external/programmatic variable changes.
        if bool(transfer_selection.get("mod_files", False)) and archive_installer_selected:
            archive_installer_selected = False
            self.archive_file_installer_var.set(False)
        if not transfer_selection.get("fomod", True):
            # Match the greyed-out child option's effective state without
            # changing its visible checkmark; re-enabling FOMOD restores it.
            transfer_selection["fomod_archive_check"] = False

        self.worker_running = True
        self._cancel_event = threading.Event()
        self._set_transfer_progress(0, 0, "Starting")
        self.run_button.configure(state="disabled")
        self.source_scan_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.status_var.set(self._t("transfer_running"))
        options = {
            "cancel_event": self._cancel_event,
            "source_manager": source_manager,
            "target_manager": target_manager,
            "source_path": source,
            "target_path": target,
            "target_path_auto_resolution": target_folder_resolution,
            "source_profile": self.source_profiles[profile_label],
            "source_profile_label": profile_label,
            "source_game": game_identity.vortex_id if source_manager == "Vortex" else None,
            "target_profile": target_name,
            "overwrite_existing_profile": overwrite_existing_profile,
            "enable_profile_management": enable_profile_management,
            "game_domain": game_identity.domain,
            "vortex_game_id": game_identity.vortex_id,
            "vortex_executable": self.vortex_executable_var.get().strip().strip('"') or None,
            "direct_vortex": bool(self.direct_vortex_var.get()),
            "vortex_write_method": vortex_write_method,
            "downloads_dir": Path(self.downloads_var.get().strip().strip('"')).expanduser() if self.downloads_var.get().strip() else None,
            "transfer_selection": transfer_selection,
            "fomod_version_matching": bool(self.fomod_version_matching_var.get()),
            "order_rule_storage": effective_order_rule_storage(self.order_rule_storage_var.get()),
            "archive_file_installer": bool(self.archive_file_installer_var.get()),
            "fomod_archive_file_installer_mode": bool(self.fomod_archive_file_installer_mode_var.get()),
            "mo2_matching_rows": [row[:] for row in self.matching_rows],
            "backup_before_transfer": bool(self.backup_before_transfer_var.get()),
            "auto_root_injector": bool(self.auto_root_injector_var.get()) and bool(self.transfer_selection_vars["mod_files"].get()),
        }
        if (source_manager == "Vortex" and isinstance(self.source_scan, dict)
                and self.source_scan.get("manager") == "vortex"
                and self.source_state is not None and self.source_snapshot is not None):
            options.update({
                "scanned_source_state": self.source_state,
                "scanned_source_snapshot": self.source_snapshot,
                "scanned_source_read_method": self.source_scan.get("read_method"),
                "scanned_source_fingerprint": self.source_scan.get("fingerprint"),
                "scanned_source_path": self.source_scan.get("source_path"),
            })
        self._last_transfer_options = options
        threading.Thread(target=self._transfer_worker, args=(options,), daemon=True).start()

    def _transfer_worker(self, options: dict[str, Any]) -> None:
        lower_current_thread_priority()
        cancel_event = options.get("cancel_event")
        set_thread_cancel_event(cancel_event)

        def check_cancelled() -> None:
            _check_cancelled(cancel_event)

        def report_rollback_progress(current: int, total: int, label: str, unit: str = "rollback") -> None:
            try:
                denominator = max(1, int(total or 0))
                numerator = max(0, min(int(current or 0), denominator))
            except (TypeError, ValueError, OverflowError):
                numerator, denominator = 0, 1
            percent = min(100, int(numerator * 100 / denominator))
            self.messages.put((
                "transfer_progress", percent, 100, str(label), "rollback",
                {"phase": "rollback", "kind": "rollback", "current": numerator, "total": denominator},
            ))

        deferred_scan_logs = self.parent_app._take_deferred_scan_logs()
        ignored_deferred_scan_count = 0
        if (options.get("source_manager") == "MO2"
                and options.get("target_manager") == "Vortex"
                and bool(options.get("direct_vortex", True))):
            # A previous Scan Source snapshot is not the destination backup for
            # MO2 -> Vortex. This direction creates a fresh backup directly from
            # the closed target state.v2 below; attaching an old Vortex source-scan
            # warning here incorrectly suggests that the selected backup is used.
            retained_logs = []
            for entry in deferred_scan_logs:
                operation = str(entry.get("operation") or "").casefold() if isinstance(entry, dict) else ""
                if operation.startswith("scan-vortex-source"):
                    ignored_deferred_scan_count += 1
                else:
                    retained_logs.append(entry)
            deferred_scan_logs = retained_logs
        context = start_run(
            self.project_root / "logs", operation="profile-transfer",
            deferred_scan_logs=deferred_scan_logs,
        )
        context.logger.addHandler(QueueLogHandler(self.messages))
        attach_mod_matching_log_handler(context)
        if ignored_deferred_scan_count:
            context.logger.info(
                "Ignored %d deferred Vortex Scan Source log entry/entries for MO2 -> Vortex: "
                "the target backup and merge base are generated fresh from the current state.v2 database.",
                ignored_deferred_scan_count,
            )
        configured_rows = options.get("mo2_matching_rows") or DEFAULT_MOD_MATCHING_ROWS
        readable_rows = [[self._t(f"matching_filter_{key}") for key in row] for row in configured_rows]
        context.logger.info("Mod Matching settings: %s", readable_rows)
        context.logger.info("Logic: AND between boxes in one horizontal row; OR between vertical rows, evaluated top-to-bottom.")
        resolved_target = options.get("target_path_auto_resolution")
        if resolved_target:
            context.logger.info(
                "Detected an existing Vortex --user-data profile inside the selected destination; "
                "using %s instead of %s", resolved_target[1], resolved_target[0],
            )

        progress_state: dict[str, Any] = {
            # Logical counters remain separate from the single 0-100% UI bar.
            "current": 0, "total": 0, "plan": None,
            "mods_completed": 0, "data_completed": set(),
            "scan_current": 0, "scan_total": 0,
            # The running operation; scanning and mod transfer consist of several.
            "scan_step": "scan", "mods_step": "transfer",
        }

        last_progress_emit = 0.0
        last_progress_stage: str | None = None
        last_progress_percent = -1

        def emit_profile_progress(
            percent: int, label: str, phase: str, *,
            counter: dict[str, Any] | None = None, force: bool = False,
        ) -> None:
            check_cancelled()
            nonlocal last_progress_emit, last_progress_stage, last_progress_percent
            percent_value = max(0, min(100, int(percent)))
            now = time.monotonic()
            stage_signature = str(phase)
            force_update = (
                force or stage_signature != last_progress_stage
                or percent_value in {0, 50, 100}
                or percent_value < last_progress_percent
            )
            # Coalesce only intermediate visual refreshes. The scan/transfer
            # boundary and the final 100% event are always sent to Tk.
            if not force_update and now - last_progress_emit < 0.075:
                return
            last_progress_stage = stage_signature
            last_progress_percent = percent_value
            last_progress_emit = now
            counter_payload = dict(counter) if isinstance(counter, dict) else None
            if counter_payload is not None:
                step = str(counter_payload.get("phase") or "")
                counter_payload["position"] = (
                    (max(1, step_numbers.number), max(1, step_numbers.number)) if step == "complete"
                    else step_numbers.position(step))
                counter_payload.setdefault("backup_enabled", quick_backup_enabled)
                counter_payload.setdefault("manifest_enabled", manifest_check_enabled)
            self.messages.put((
                "transfer_progress", percent_value, 100, str(label),
                _STAGE_UNITS.get(stage_signature, stage_signature),
                counter_payload,
            ))

        persistent_backup_enabled = bool(options.get("backup_before_transfer", True))
        # A rollback snapshot is always created. The checkbox controls whether it
        # remains as a reusable backup after success, not whether cancellation is safe.
        quick_backup_enabled = True
        manifest_check_enabled = (
            str(options.get("target_manager") or "").casefold() == "vortex"
            and bool(options.get("direct_vortex", True))
        )

        transfer_steps = _profile_transfer_steps(
            source_manager=str(options.get("source_manager") or ""),
            selection=options.get("transfer_selection") if isinstance(options.get("transfer_selection"), dict) else {},
            archive_file_installer=bool(options.get("archive_file_installer", False)),
            manifest_enabled=manifest_check_enabled,
            target_manager=str(options.get("target_manager") or ""),
            direct_vortex=bool(options.get("direct_vortex", True)),
        )
        step_numbers = StepNumbers(transfer_steps)

        def phase_percent(current: int, total: int, phase: str, *, completed: bool = False) -> int:
            return _profile_transfer_progress_percent(
                current, total, phase,
                backup_enabled=quick_backup_enabled,
                manifest_enabled=manifest_check_enabled,
                completed=completed, steps=transfer_steps,
            )

        if quick_backup_enabled:
            emit_profile_progress(
                0, "Creating pre-transfer backup", "backup",
                counter={
                    "phase": "backup", "kind": "backup", "manager": str(options.get("target_manager") or ""),
                    "current": 0, "total": 0,
                },
                force=True,
            )
        else:
            emit_profile_progress(
                0, "Preparing source scan", "scan",
                counter={"phase": "scan", "kind": "mods", "current": 0, "total": 0},
                force=True,
            )

        def report_scan_progress(current: int, total: int, label: str, unit: str) -> None:
            progress_state["scan_current"] = max(0, int(current or 0))
            progress_state["scan_total"] = max(0, int(total or 0))
            step = _SCAN_STEPS.get(str(unit or "scan"), "scan")
            progress_state["scan_step"] = step
            percent = phase_percent(current, total, step)
            emit_profile_progress(
                percent, label or "Scanning source profile", step,
                counter={"phase": step, "kind": str(unit or "scan"), "current": current, "total": total},
            )

        def report_transfer_progress(current: int, total: int, label: str, unit: str) -> None:
            percent = phase_percent(current, total, "transfer")
            emit_profile_progress(
                percent, label or "Transferring profile", "transfer",
                counter={"phase": "transfer", "kind": "mods", "current": current, "total": total},
            )

        def report_mod_progress(current: int, _total: int, label: str, unit: str) -> None:
            if unit in FINISH_STEPS:
                if unit in transfer_steps:
                    progress_state["finish_step"] = unit
                    emit_profile_progress(
                        phase_percent(current, _total, unit), label or _tr_source("Transferring profile"), unit,
                        counter={"phase": unit, "kind": unit, "current": current, "total": _total},
                    )
                return
            plan = progress_state.get("plan")
            if not isinstance(plan, dict):
                report_transfer_progress(current, _total, label, unit)
                return
            mod_total = int(plan.get("modTotal", 0))
            progress_state["mods_completed"] = max(
                int(progress_state.get("mods_completed", 0)),
                min(mod_total, max(0, int(current))),
            )
            combined = int(progress_state["mods_completed"]) + len(progress_state["data_completed"])
            total_units = int(plan.get("total", 0))
            progress_state["current"] = min(total_units, combined)
            progress_state["total"] = total_units
            step = str(progress_state["mods_step"])
            percent = phase_percent(
                int(progress_state["mods_completed"]), mod_total, step,
            )
            emit_profile_progress(
                percent, label, step,
                counter={
                    "phase": step, "kind": "mods",
                    "current": int(progress_state["mods_completed"]), "total": mod_total,
                },
            )

        def complete_data_unit(unit_key: str, label: str) -> None:
            plan = progress_state.get("plan")
            if not isinstance(plan, dict) or unit_key not in plan.get("dataUnits", ()):
                return
            completed: set[str] = progress_state["data_completed"]
            if unit_key in completed:
                return
            completed.add(unit_key)
            combined = int(progress_state.get("mods_completed", 0)) + len(completed)
            total_units = int(plan.get("total", 0))
            progress_state["current"] = min(total_units, combined)
            progress_state["total"] = total_units
            data_total = len(plan.get("dataUnits", ()))
            percent = phase_percent(len(completed), data_total, "profile_data")
            emit_profile_progress(
                percent, label, "profile_data",
                counter={
                    "phase": "profile_data", "kind": "data",
                    "current": len(completed), "total": data_total,
                },
            )

        def complete_data_from_result(result: dict[str, Any]) -> None:
            stats = result.get("profileDataRestore") if isinstance(result.get("profileDataRestore"), dict) else {}
            if int(stats.get("saveFilesWritten", 0) or 0) > 0:
                complete_data_unit("save_games", "Save games")
            if int(stats.get("gameSettingsWritten", 0) or 0) > 0:
                complete_data_unit("game_settings", "Game settings")
            if (result.get("operation") == "bundle_to_mo2"
                    or int(result.get("pluginOrderWritten", 0) or 0) > 0
                    or bool(result.get("pluginActivationImported"))):
                complete_data_unit("plugin_order", "Plugin order")
            plan = progress_state.get("plan")
            if isinstance(plan, dict):
                for unit_key in plan.get("dataUnits", ()):
                    complete_data_unit(unit_key, str(unit_key).replace("_", " ").title())
                data_total = len(plan.get("dataUnits", ()))

        def request_root_mod_choice(info: dict[str, Any]) -> dict[str, Any]:
            event = threading.Event()
            response: dict[str, Any] = {}
            self.messages.put(("root_mod_choice_request", dict(info), event, response))
            # The main-thread dialog supplies the decision; no Tk calls happen in this worker.
            event.wait()
            return response

        def request_archive_preflight(plan: dict[str, Any]) -> bool:
            event = threading.Event()
            response: dict[str, Any] = {"accepted": False}
            self.messages.put(("archive_preflight_request", deepcopy(plan), event, response))
            # The main-thread dialog supplies the decision; no Tk calls happen in this worker.
            event.wait()
            return bool(response.get("accepted", False))

        def request_fomod_enrichment(plan: dict[str, Any]) -> str:
            event = threading.Event()
            response: dict[str, Any] = {"decision": "cancel"}
            self.messages.put(("fomod_enrichment_request", deepcopy(plan), event, response))
            # The main-thread dialog supplies the decision; no Tk calls happen in this worker.
            event.wait()
            return str(response.get("decision") or "cancel")

        def request_mo2_fomod_plus_notice(diagnostics: dict[str, Any]) -> None:
            if not isinstance(diagnostics, dict) or not diagnostics.get("notificationRequired"):
                return
            event = threading.Event()
            self.messages.put(("mo2_fomod_plus_notice", deepcopy(diagnostics), event))
            event.wait()

        status = "success"
        completion_message: tuple[Any, ...] | None = None
        stage = "initialization"
        source_export_result: dict[str, Any] = {}
        transfer_manifest: dict[str, Any] | None = None
        pre_transfer_backup: str | None = None
        rollback_backup_path: Path | None = None
        rollback_temp_dir: Path | None = None
        rollback_restored = False
        rollback_failed = False
        mutation_started = False
        created_mo2_mod_folders: list[str] = []
        source_game_root: Path | None = None
        try:
            stage = "early manager process preflight"
            source_manager = options["source_manager"]
            target_manager = options["target_manager"]
            ensure_mod_managers_closed(manager_names=required_managers_for_transfer(
                source_manager, target_manager, direct_vortex=bool(options.get("direct_vortex", True)),
            ))
            stage = "validate transfer options"
            source_path: Path = options["source_path"]
            target_path: Path = options["target_path"]
            source_profile = options["source_profile"]
            target_profile = options["target_profile"]
            context.logger.info("Starting transfer: %s -> %s", source_manager, target_manager)
            context.logger.info("Vortex data access method: %s", options.get("vortex_write_method") or "direct_db")
            context.logger.info("Source=%s profile=%s", source_path, source_profile)
            context.logger.info("Target=%s profile=%s", target_path, target_profile)
            transfer_selection = options.get("transfer_selection") or dict(DEFAULT_SELECTION)
            transfer_selection = dict(transfer_selection)
            context.logger.info("Transfer data selection: %s", ", ".join(
                f"{key}={'on' if value else 'off'}" for key, value in transfer_selection.items()
            ))
            context.logger.info(
                "Mod content transfer: %s (default is metadata/profile/rules only; existing destination mods are reused)",
                "enabled" if transfer_selection.get("mod_files", False) else "disabled",
            )
            vortex_write_method = str(options.get("vortex_write_method") or "direct_db")
            if (target_manager == "Vortex" and bool(options.get("direct_vortex", True))
                    and vortex_write_method == "direct_db"):
                stage = "preflight Vortex Profile Management before backup"
                clear_stale_vortex_leveldb_lock(target_path, context.logger)
                vortex_preflight_state = load_vortex_leveldb_state(target_path, context.logger)
                ensure_vortex_profile_management_enabled(vortex_preflight_state)
            auto_root_injector = bool(options.get("auto_root_injector", True))
            root_mod_config_dir = user_root_mod_list_root()
            root_mod_ids = load_root_mod_ids(root_mod_config_dir, context.logger) if auto_root_injector else set()
            context.logger.info("Auto Root Injector: %s; Nexus allowlist=%s",
                                "enabled" if auto_root_injector else "disabled",
                                sorted(root_mod_ids) if auto_root_injector else "not loaded")
            if auto_root_injector:
                context.logger.info("Editable root mod Nexus-ID list: %s", ensure_root_mod_list(root_mod_config_dir))
            stage = "create automatic cancellation rollback backup"
            from .backup_manager import create_manager_backup, new_pre_transfer_backup_path
            backup_selection = dict(options.get("transfer_selection") or {})
            # Automatic rollback snapshots are manager-state only. The
            # transfer's Include mod files option must never enlarge the
            # destination backup with tens of gigabytes of immutable payload.
            backup_includes_mod_files = False
            backup_selection["mod_files"] = False
            if persistent_backup_enabled:
                rollback_output_path = new_pre_transfer_backup_path(target_manager)
                pre_transfer_backup = str(rollback_output_path)
                context.logger.info(
                    "Pre-transfer backup enabled; creating a rollback snapshot of destination %s "
                    "(installed mod payloads included=%s; independent of transfer selection).",
                    target_manager, backup_includes_mod_files,
                )
            else:
                rollback_temp_dir = Path(tempfile.mkdtemp(prefix="mvtb-profile-rollback-"))
                rollback_output_path = rollback_temp_dir / "pre_transfer_rollback.mvtbackup"
                context.logger.info(
                    "Persistent pre-transfer backup disabled; creating a temporary cancellation-only rollback "
                    "snapshot of destination %s (installed mod payloads included=%s; independent of transfer selection).",
                    target_manager, backup_includes_mod_files,
                )

            def report_backup_progress(current: int, total: int, label: str, unit: str = "backup") -> None:
                percent = phase_percent(current, total, "backup")
                emit_profile_progress(
                    percent, label, "backup",
                    counter={
                        "phase": "backup", "kind": "backup", "manager": str(target_manager),
                        "current": current, "total": total,
                    },
                )

            backup_result = create_manager_backup(
                target_manager, target_path, output_path=rollback_output_path,
                logger=context.logger, include_mod_files=backup_includes_mod_files,
                include_downloads=bool(backup_selection.get("downloads", False)),
                selection=backup_selection,
                require_live_vortex_state=(target_manager == "Vortex"),
                vortex_executable=options.get("vortex_executable"),
                progress_callback=report_backup_progress, cancel_check=check_cancelled,
            )
            rollback_backup_path = Path(str(backup_result["path"]))
            context.logger.info(
                "Cancellation rollback snapshot completed: %s (files=%s bytes=%s full_mod_payload=%s)",
                rollback_backup_path, backup_result.get("file_count"), backup_result.get("total_bytes"),
                backup_includes_mod_files,
            )
            if target_manager == "Vortex" and bool(options.get("direct_vortex", True)):
                # Always create a new Vortex-native full-state JSON backup from
                # the just-closed state.v2 database. The user's optional
                # .mvtbackup checkbox does not disable this safety snapshot.
                stage = "create fresh Vortex-native full-state backups"
                from .backup_manager import default_backup_directory
                checked_backup = _save_fresh_vortex_state(
                    target_path, vortex_write_method, context.logger, options.get("vortex_executable"),
                )
                if checked_backup is None:
                    raise DirectVortexMigrationError(
                        "A fresh full-state Vortex backup could not be exported from state.v2. "
                        "The transfer was stopped before changing Vortex. Check that Vortex is completely closed "
                        "and that its native CLI can read this database format. An older JSON snapshot was not used."
                    )
                vortex_backup_paths = persist_vortex_state_backups(
                    checked_backup, context.logger,
                    bridge_backup_directory=default_backup_directory(),
                )
                options["direct_vortex_preflight"] = checked_backup
                options["vortex_json_backup_paths"] = vortex_backup_paths
                context.logger.info(
                    "Fresh pre-transfer Vortex JSON backup completed: Bridge=%s; Vortex=%s; manual.json=%s",
                    vortex_backup_paths["bridge"], vortex_backup_paths["vortex_timestamped"],
                    vortex_backup_paths["vortex_manual"],
                )
                context.logger.info(
                    "Validated current Vortex state.v2 snapshot for transfer: %s (kind=%s)",
                    checked_backup.snapshot.path, checked_backup.snapshot.kind,
                )
                if vortex_write_method == "direct_db":
                    context.logger.info("Vortex target write method selected: direct LevelDB access; a fresh Vortex-native backup is already stored")
                else:
                    context.logger.info("Vortex target write method selected: Vortex CLI --merge; the transfer is planned from the fresh state export")
            if quick_backup_enabled:
                emit_profile_progress(
                    phase_percent(1, 1, "backup", completed=True),
                    "Pre-transfer backup complete", "backup",
                    counter={
                        "phase": "backup", "kind": "backup",
                        "manager": str(target_manager), "current": 1, "total": 1,
                    },
                    force=True,
                )

            if target_manager == "MO2":
                context.logger.info(
                    "Selected Mod Matching rows (filters within a row are AND; rows are ordered fallbacks): %s",
                    options.get("mo2_matching_rows") or DEFAULT_MOD_MATCHING_ROWS,
                )

            same_mo2_instance = (
                source_manager == "MO2" and target_manager == "MO2"
                and source_path.resolve() == target_path.resolve()
            )
            if same_mo2_instance:
                context.logger.info(
                    "Same-instance MO2 transfer uses the filtered export -> configured Mod Matching -> target import workflow; "
                    "native 1:1 profile cloning is disabled so metadata selections and mapping apply consistently"
                )
            with tempfile.TemporaryDirectory(prefix="mvtb-profile-transfer-") as temp_dir:
                bundle_path = Path(temp_dir) / "source-profile.mvtb"
                archive_paths = None
                # Archive filename collisions are discovered by the Vortex
                # source exporter only. Keep an empty collection available for
                # every source-manager path so MO2 -> MO2 and MO2 -> Vortex
                # can safely pass it through the shared import call sites.
                archive_path_conflicts: set[str] = set()
                source_mods_root: Path | None = None
                if source_manager == "MO2":
                    source_mods_root = Path(mo2_instance_paths(source_path)["mods"])
                    source_export_result = export_mo2_bundle(
                        source_path, source_profile, options["game_domain"], bundle_path,
                        context.logger, options["downloads_dir"],
                        selection=transfer_selection,
                        progress_callback=report_scan_progress,
                        preserve_matching_identity=True,
                        fomod_enrichment_callback=request_fomod_enrichment,
                    )
                    request_mo2_fomod_plus_notice(
                        source_export_result.get("mo2FomodPlusDetection", {})
                    )
                else:
                    stage = "read Vortex source data"
                    # Source reading is determined by the selected source
                    # instance's actual state.v2 layout. The destination's
                    # write method is independent and must never force a stale
                    # JSON snapshot for Vortex -> Vortex transfers.
                    vortex_source_read_mode = _vortex_source_state_read_mode(source_path)
                    cached_state = options.get("scanned_source_state")
                    cached_snapshot = options.get("scanned_source_snapshot")
                    cached_read_method = str(options.get("scanned_source_read_method") or "")
                    cached_source_path = str(options.get("scanned_source_path") or "")
                    cached_fingerprint = options.get("scanned_source_fingerprint")
                    try:
                        cached_path_matches = bool(
                            cached_source_path
                            and Path(cached_source_path).expanduser().resolve() == source_path.resolve()
                        )
                    except (OSError, RuntimeError, ValueError):
                        cached_path_matches = False
                    can_reuse_scan = (
                        isinstance(cached_state, dict)
                        and cached_snapshot is not None
                        and cached_path_matches
                        and cached_read_method == vortex_source_read_mode
                        and cached_fingerprint is not None
                    )

                    def _reuse_or_check_scanned_source() -> bool:
                        if not can_reuse_scan:
                            return False
                        current = _vortex_source_fingerprint(
                            source_path, vortex_source_read_mode, cached_snapshot,
                        )
                        return current is not None and current == cached_fingerprint

                    if vortex_source_read_mode == "direct_db":
                        ensure_mod_managers_closed(manager_names=("Vortex",))
                        clear_stale_vortex_leveldb_lock(source_path, context.logger)
                        if _reuse_or_check_scanned_source():
                            state = cached_state
                            snapshot = cached_snapshot
                            context.logger.info(
                                "Reusing the completed live Vortex source scan: state.v2 inventory unchanged; no second LevelDB read required."
                            )
                        else:
                            if can_reuse_scan:
                                context.logger.info(
                                    "The live Vortex source state.v2 changed after scanning; reading the current LevelDB database again."
                                )
                            state = load_vortex_leveldb_state(source_path, context.logger)
                            db_path = source_path / "state.v2"
                            snapshot = VortexStateFile(
                                path=db_path, root=source_path, kind="live-leveldb",
                                modified_at=datetime.fromtimestamp(db_path.stat().st_mtime).astimezone(),
                                age_seconds=0.0,
                            )
                        context.logger.info("Vortex source read directly from its current state.v2 LevelDB database")
                    elif vortex_source_read_mode == "cli_merge":
                        ensure_mod_managers_closed(manager_names=("Vortex",))
                        if _reuse_or_check_scanned_source():
                            state = cached_state
                            snapshot = cached_snapshot
                            context.logger.info(
                                "Reusing the completed Vortex file-backed state.v2 source scan; database fingerprint unchanged."
                            )
                        else:
                            if can_reuse_scan:
                                context.logger.info(
                                    "The file-backed Vortex source state.v2 changed after scanning; exporting its current state through Vortex CLI."
                                )
                            from .backup_manager import default_backup_directory
                            read_preflight = create_bridge_vortex_cli_merge_preflight(
                                source_path,
                                default_backup_directory() / "source_scan",
                                context.logger,
                                vortex_executable=options.get("vortex_executable"),
                            )
                            if read_preflight is None:
                                raise DirectVortexMigrationError(
                                    "Could not read the file-backed Vortex source state.v2 through its native CLI."
                                )
                            state = read_preflight.state
                            snapshot = read_preflight.snapshot
                        context.logger.info(
                            "Vortex source read through its native CLI because state.v2 is file-backed: %s",
                            source_path / "state.v2",
                        )
                    else:
                        if _reuse_or_check_scanned_source():
                            state = cached_state
                            snapshot = cached_snapshot
                            context.logger.info(
                                "Reusing the selected Vortex JSON source snapshot; no live state.v2 database is available."
                            )
                        else:
                            if can_reuse_scan:
                                context.logger.info(
                                    "The scanned Vortex JSON snapshot changed or disappeared; discovering the current available snapshot again."
                                )
                            snapshot = discover_vortex_state_file(source_path, logger=context.logger)
                            state = load_vortex_state(snapshot, context.logger)
                        context.logger.warning(
                            "No live state.v2 database was available in the selected Vortex source folder; "
                            "the available JSON state snapshot is being used and may be older than the live profile."
                        )
                    source_game_root = resolve_vortex_game_root(state, str(options.get("source_game") or ""))
                    if source_game_root:
                        context.logger.info("Resolved source Vortex game root for optional direct Root Injector placement: %s", source_game_root)
                    from .vortex_direct import _resolve_staging_folder
                    source_mods_root = _resolve_staging_folder(
                        state, source_path, str(options.get("source_game") or options.get("vortex_game_id") or "skyrimse")
                    )
                    context.logger.info("Resolved Vortex source mod staging directory: %s", source_mods_root)
                    stage = "export active Vortex profile"
                    # The exporter gathers matching metadata, dependency and
                    # FOMOD data, and optional local archive paths in one pass
                    # over the selected profile's Vortex mod map.
                    archive_paths = {} if transfer_selection.get("archive", True) else None
                    if archive_paths is None:
                        context.logger.info("Source archives were excluded by the transfer data selection")
                    vortex_export_selection = dict(transfer_selection)
                    source_export_result = export_vortex_profile(
                        state, snapshot, options["source_game"], source_profile,
                        bundle_path,
                        vortex_export_selection, context.logger, readable_json=False,
                        progress_callback=report_scan_progress,
                        archive_paths_out=archive_paths,
                        archive_path_conflicts_out=archive_path_conflicts,
                        vortex_cli_active=(
                            str(vortex_source_read_mode or "").strip().casefold() == "cli_merge"
                        ),
                        # Normal Profile Transfer is offline-first: native Vortex
                        # rules/attributes and already stored MMT requirement data
                        # are read from the local snapshot. Do not query Nexus merely
                        # because the Dependencies selection is enabled.
                        include_nexus_mod_page_requirements=False,
                        preserve_matching_identity=True,
                        fomod_enrichment_callback=request_fomod_enrichment,
                    )
                manifest_for_progress, members_for_progress = _manifest_and_members(bundle_path)
                bundle_data = (manifest_for_progress, members_for_progress)
                transfer_manifest = manifest_for_progress
                is_handoff = target_manager == "Vortex" and not bool(options.get("direct_vortex", True))
                progress_plan = _build_transfer_progress_plan(
                    manifest_for_progress, members_for_progress, target_manager,
                    handoff=is_handoff,
                )
                progress_state["plan"] = progress_plan
                progress_state["mods_completed"] = 0
                progress_state["data_completed"] = set()
                progress_state["current"] = 0
                progress_state["total"] = int(progress_plan["total"])
                scan_total = int(progress_state.get("scan_total", 0))
                emit_profile_progress(
                    phase_percent(scan_total, scan_total, str(progress_state["scan_step"]), completed=True),
                    "Source scan complete", str(progress_state["scan_step"]),
                    counter={
                        "phase": str(progress_state["scan_step"]), "kind": "mods",
                        "current": scan_total, "total": scan_total,
                    },
                    force=True,
                )
                emit_profile_progress(
                    phase_percent(0, int(progress_plan.get("modTotal", 0)), "transfer"),
                    "Transferring target mods", "transfer",
                    counter={
                        "phase": "transfer", "kind": "mods",
                        "current": 0, "total": int(progress_plan.get("modTotal", 0)),
                    },
                    force=True,
                )
                context.logger.info(
                    "Transfer progress plan: mods=%d individual_data_items=%d total=%d",
                    progress_plan["modTotal"], progress_plan["dataTotal"], progress_plan["total"],
                )

                root_mod_count = 0
                if auto_root_injector:
                    stage = "annotate detected root-injector mods"
                    manifest_for_root, members_for_root = bundle_data
                    root_mod_count = annotate_manifest_for_root_mods(manifest_for_root, root_mod_ids, context.logger)
                    if root_mod_count:
                        from .bundle import create_bundle
                        create_bundle(bundle_path, manifest_for_root, extra_files=members_for_root, logger=context.logger)
                        # This is a newly rewritten package, so verify its final
                        # bytes once; subsequent stages reuse the already-read
                        # in-memory manifest and sidecars.
                        inspect_bundle(bundle_path, logger=context.logger)
                    context.logger.info("Auto Root Injector scan: %d root mod(s) detected", root_mod_count)
                if target_manager == "MO2":
                    stage = f"import {source_manager} profile into MO2"
                    check_cancelled()
                    mutation_started = True
                    result = import_bundle_to_mo2_profile(bundle_path, target_path,
                                                         target_profile, context.logger,
                                                         matching_rows=options.get("mo2_matching_rows") or DEFAULT_MOD_MATCHING_ROWS,
                                                         include_mod_files=bool(transfer_selection.get("mod_files", False)),
                                                         source_mods_root=source_mods_root,
                                                         progress_callback=report_mod_progress,
                                                         auto_root_injector=auto_root_injector,
                                                         root_builder_available=is_root_builder_installed(target_path),
                                                         root_mod_choice_callback=request_root_mod_choice,
                                                         source_game_root=source_game_root,
                                                         overwrite_existing_profile=bool(options.get("overwrite_existing_profile", False)),
                                                         bundle_data=bundle_data,
                                                         source_archive_paths=archive_paths,
                                                         source_archive_conflicts=archive_path_conflicts,
                                                         cancel_check=check_cancelled,
                                                         created_mod_folders=created_mo2_mod_folders,
                                                         fomod_version_matching=bool(options.get("fomod_version_matching", True)),
                                                         archive_file_installer=bool(options.get("archive_file_installer", False)),
                                                         fomod_archive_file_installer_mode=bool(options.get("fomod_archive_file_installer_mode", True)))
                    archive_plan = result.get("archivePreflightPlan")
                    if isinstance(archive_plan, dict) and archive_plan.get("enabled"):
                        if not request_archive_preflight(archive_plan):
                            queue_path = result.get("archiveInstallQueuePath")
                            if queue_path:
                                try:
                                    Path(queue_path).unlink(missing_ok=True)
                                except OSError:
                                    context.logger.warning("Could not remove the unstarted MO2 archive queue after preflight cancellation: %s", queue_path)
                            raise OperationCancelled("Archive file Installer preflight was cancelled by the user.")
                    if int(result.get("archiveInstallQueue", 0) or 0) > 0:
                        from .mo2_archive_installer import (
                            launch_mo2_archive_queue, wait_for_mo2_archive_queue,
                            wait_for_mo2_to_close,
                        )
                        from .transfer import finalize_mo2_archive_install_metadata

                        def report_mo2_archive_progress(current: int, total: int, current_mod: str) -> None:
                            percent = phase_percent(current, total, "archive_install")
                            emit_profile_progress(
                                percent,
                                f"MO2 native archive installation: {current}/{total} {current_mod}".strip(),
                                "archive_install",
                                counter={"phase": "archive_install", "kind": "archives", "current": current, "total": total},
                                force=True,
                            )

                        queue_path = result.get("archiveInstallQueuePath")
                        if not queue_path:
                            raise RuntimeError("MO2 reported queued archive jobs without a queue file path.")
                        process = launch_mo2_archive_queue(target_path, target_profile, context.logger)
                        queue_result = wait_for_mo2_archive_queue(
                            queue_path, process, context.logger,
                            cancel_check=check_cancelled,
                            progress_callback=report_mo2_archive_progress,
                        )
                        wait_for_mo2_to_close(
                            process, context.logger,
                            progress_callback=lambda text: emit_profile_progress(
                                phase_percent(1, 1, "archive_install"), text, "archive_install_close",
                                counter={"phase": "archive_install", "kind": "archives", "current": len([j for j in queue_result.get("jobs", []) if j.get("status") == "completed"]), "total": len(queue_result.get("jobs", []))},
                                force=True,
                            ),
                        )
                        # If the user cancelled while an installer dialog was
                        # active, queued jobs are stopped by the MO2 plugin. Do
                        # not write source metadata after that cancellation.
                        check_cancelled()
                        progress_state["mods_step"] = "metadata_apply"
                        emit_profile_progress(
                            phase_percent(0, 0, "metadata_apply"),
                            _tr_source("Importing profile data into MO2"), "metadata_apply",
                            counter={"phase": "metadata_apply", "kind": "mods", "current": 0, "total": 0},
                            force=True,
                        )
                        result = finalize_mo2_archive_install_metadata(
                            result, queue_result, bundle_path, context.logger,
                            bundle_data=bundle_data,
                            matching_rows=options.get("mo2_matching_rows") or DEFAULT_MOD_MATCHING_ROWS,
                        )
                else:
                    if bool(options.get("direct_vortex", True)):
                        method = str(options.get("vortex_write_method") or "direct_db")
                        source_vortex_mods_root = source_mods_root if source_manager == "Vortex" else None
                        if method == "direct_db":
                            stage = "directly read and write Vortex state.v2 using LevelDB access"
                            check_cancelled()
                            mutation_started = True
                            result = migrate_mo2_profile_to_vortex_direct_db(
                                bundle_path=bundle_path,
                                source_instance=source_path,
                                target_user_data=target_path,
                                target_profile_name=target_profile,
                                game_id=options.get("vortex_game_id") or options.get("game_domain"),
                                logger=context.logger,
                                vortex_executable=options.get("vortex_executable"),
                                launch_after=False,
                                selection=transfer_selection,
                                include_mod_rules=bool(transfer_selection.get("mod_rules", True)),
                                include_mo2_file_conflict_rules=bool(transfer_selection.get("mod_rules", True)),
                                order_rule_storage=options.get("order_rule_storage"),
                                include_mod_files=bool(transfer_selection.get("mod_files", False)),
                                progress_callback=report_mod_progress,
                                cancel_check=check_cancelled,
                                overwrite_existing_profile=bool(options.get("overwrite_existing_profile", False)),
                                source_mods_root=source_vortex_mods_root,
                                matching_rows=options.get("mo2_matching_rows") or DEFAULT_MOD_MATCHING_ROWS,
                                bundle_data=bundle_data,
                                source_download_directory=options.get("downloads_dir"),
                                fomod_version_matching=bool(options.get("fomod_version_matching", True)),
                                archive_file_installer=bool(options.get("archive_file_installer", False)),
                                fomod_archive_file_installer_mode=(
                                    bool(options.get("fomod_archive_file_installer_mode", True))
                                    and bool(transfer_selection.get("fomod", True))
                                ),
                                required_managers=required_managers_for_transfer(source_manager, target_manager, direct_vortex=True),
                            )
                            if result.get("operation") == "vortex_archive_installation_pending":
                                archive_plan = result.get("archivePreflightPlan")
                                if isinstance(archive_plan, dict) and archive_plan.get("enabled"):
                                    if not request_archive_preflight(archive_plan):
                                        queue_path = result.get("archiveInstallQueuePath")
                                        if queue_path:
                                            try:
                                                Path(queue_path).unlink(missing_ok=True)
                                            except OSError:
                                                context.logger.warning("Could not remove the unstarted Vortex archive queue after preflight cancellation: %s", queue_path)
                                        raise OperationCancelled("Archive file Installer preflight was cancelled by the user.")
                                from .vortex_archive_installer import (
                                    launch_vortex_archive_queue, wait_for_vortex_archive_queue,
                                    wait_for_vortex_to_close,
                                )
                                vortex_executable = discover_vortex_executable(options.get("vortex_executable"))
                                queue_process = launch_vortex_archive_queue(target_path, vortex_executable, context.logger)

                                def report_vortex_archive_progress(current: int, total: int, current_mod: str) -> None:
                                    emit_profile_progress(
                                        phase_percent(current, total, "archive_install"),
                                        _tr_source("Transferring profile"), "archive_install",
                                        counter={"phase": "archive_install", "kind": "archives", "current": current, "total": total},
                                        force=True,
                                    )

                                queue_result = wait_for_vortex_archive_queue(
                                    result["archiveInstallQueuePath"], queue_process, context.logger,
                                    cancel_check=check_cancelled,
                                    progress_callback=report_vortex_archive_progress,
                                )
                                wait_for_vortex_to_close(
                                    context.logger,
                                    progress_callback=lambda text: emit_profile_progress(
                                        phase_percent(1, 1, "archive_install"), _tr_source("Transferring profile"), "archive_install_close",
                                        counter={"phase": "archive_install", "kind": "archives", "current": len([j for j in queue_result.get("jobs", []) if j.get("status") == "completed"]), "total": len(queue_result.get("jobs", []))},
                                        force=True,
                                    ),
                                )
                                # Installation was completed in Vortex. Re-read
                                # state.v2 and run a SECOND configured Mod Matching
                                # pass before writing any ordinary mod metadata.
                                # Merge the original matches with only successfully
                                # installed archive targets. FOMOD Version Matching
                                # already ran before installation and is not repeated.
                                # Mod-file copying is disabled so a failed archive
                                # install cannot become a fake installed mod record.
                                check_cancelled()
                                progress_state["mods_step"] = "metadata_apply"
                                emit_profile_progress(
                                    phase_percent(0, 0, "metadata_apply"),
                                    _tr_source("Transferring profile"), "metadata_apply",
                                    counter={"phase": "metadata_apply", "kind": "mods", "current": 0, "total": 0},
                                    force=True,
                                )
                                # Preserve Vortex's native FOMOD selections only
                                # for queue jobs whose installed mod record was
                                # confirmed. The original FOMOD assessment remains
                                # the Phase 2 result; it is not recomputed here.
                                preserve_native_fomod_refs = [
                                    str(job.get("sourceModRef"))
                                    for job in queue_result.get("jobs", [])
                                    if isinstance(job, dict)
                                    and job.get("status") == "completed"
                                    and job.get("installedModId")
                                    and job.get("sourceModRef")
                                ]
                                initial_pending_result = result
                                initial_report = initial_pending_result.get("report") if isinstance(initial_pending_result.get("report"), dict) else {}
                                initial_fomod_matching = deepcopy(initial_report.get("fomodVersionMatching"))
                                from .vortex_direct import build_post_install_mod_matching_scope
                                post_install_matching_scope = build_post_install_mod_matching_scope(
                                    initial_pending_result, queue_result,
                                )
                                result = migrate_mo2_profile_to_vortex_direct_db(
                                    bundle_path=bundle_path,
                                    source_instance=source_path,
                                    target_user_data=target_path,
                                    target_profile_name=target_profile,
                                    game_id=options.get("vortex_game_id") or options.get("game_domain"),
                                    logger=context.logger,
                                    vortex_executable=options.get("vortex_executable"),
                                    launch_after=False,
                                    selection=transfer_selection,
                                    preserve_native_fomod_refs=preserve_native_fomod_refs,
                                    include_mod_rules=bool(transfer_selection.get("mod_rules", True)),
                                    include_mo2_file_conflict_rules=bool(transfer_selection.get("mod_rules", True)),
                                    order_rule_storage=options.get("order_rule_storage"),
                                    include_mod_files=False,
                                    progress_callback=report_mod_progress,
                                    cancel_check=check_cancelled,
                                    overwrite_existing_profile=bool(options.get("overwrite_existing_profile", False)),
                                    source_mods_root=source_vortex_mods_root,
                                    matching_rows=options.get("mo2_matching_rows") or DEFAULT_MOD_MATCHING_ROWS,
                                    bundle_data=bundle_data,
                                    source_download_directory=options.get("downloads_dir"),
                                    # FOMOD Version Matching already ran before archive installation.
                                    # This fresh pass only re-runs configured Mod Matching and
                                    # merges newly installed targets into the first-pass mapping.
                                    fomod_version_matching=False,
                                    archive_file_installer=False,
                                    fomod_archive_file_installer_mode=False,
                                    post_install_matching_scope_by_ref=post_install_matching_scope,
                                    required_managers=required_managers_for_transfer(source_manager, target_manager, direct_vortex=True),
                                )
                                final_report = result.setdefault("report", {})
                                if initial_fomod_matching is not None:
                                    final_report["fomodVersionMatching"] = initial_fomod_matching
                                queue_jobs = [job for job in queue_result.get("jobs", []) if isinstance(job, dict)]
                                successful_queue_refs = {
                                    str(job.get("sourceModRef")) for job in queue_jobs
                                    if job.get("status") == "completed" and job.get("installedModId") and job.get("sourceModRef")
                                }
                                initial_mapping_table = initial_report.get("modMappingTable") if isinstance(initial_report.get("modMappingTable"), list) else []
                                final_mapping_table = final_report.get("modMappingTable") if isinstance(final_report.get("modMappingTable"), list) else []
                                initial_matched_refs = sorted({
                                    str(item.get("sourceRef")) for item in initial_mapping_table
                                    if isinstance(item, dict) and isinstance(item.get("target"), dict)
                                    and item.get("target", {}).get("storageKey")
                                })
                                final_entries_by_ref = {
                                    str(item.get("sourceRef")): item for item in final_mapping_table if isinstance(item, dict)
                                }
                                newly_matched_refs = sorted(
                                    ref for ref in successful_queue_refs
                                    if isinstance(final_entries_by_ref.get(ref, {}).get("target"), dict)
                                    and final_entries_by_ref[ref]["target"].get("storageKey")
                                )
                                final_report["postInstallModMatching"] = {
                                    "status": "completed",
                                    "matchingRows": deepcopy(options.get("mo2_matching_rows") or DEFAULT_MOD_MATCHING_ROWS),
                                    "initialMatchedRefsRetained": initial_matched_refs,
                                    "newlyInstalledRefs": sorted(successful_queue_refs),
                                    "newlyMatchedRefs": newly_matched_refs,
                                    "finalMatchedRefs": sorted({
                                        str(item.get("sourceRef")) for item in final_mapping_table
                                        if isinstance(item, dict) and isinstance(item.get("target"), dict)
                                        and item.get("target", {}).get("storageKey")
                                    }),
                                    "fomodVersionMatchingRerun": False,
                                }
                                result["archiveInstallation"] = {
                                    "status": str(queue_result.get("bridgeWaitStatus") or ("completed" if queue_result.get("finished") else "incomplete")),
                                    "finished": bool(queue_result.get("finished")),
                                    "jobs": queue_jobs,
                                    "confirmedInstalled": sum(1 for job in queue_jobs if job.get("status") == "completed" and job.get("installedModId")),
                                    "failed": sum(1 for job in queue_jobs if job.get("status") == "failed"),
                                    "cancelled": sum(1 for job in queue_jobs if job.get("status") == "cancelled"),
                                }
                                if (not queue_result.get("finished")
                                        or any(job.get("status") != "completed" for job in queue_jobs)):
                                    result.setdefault("warnings", []).append(
                                        "One or more native Vortex archive installs did not complete successfully. Only mods found installed during the post-install Mod Matching pass received profile metadata."
                                    )
                                    result["status"] = "created_with_warnings"
                                context.logger.info(
                                    "Vortex Phase 4 post-installation pass completed: confirmed archive installs=%d failed=%d cancelled=%d final profile mods=%d",
                                    result["archiveInstallation"]["confirmedInstalled"],
                                    result["archiveInstallation"]["failed"],
                                    result["archiveInstallation"]["cancelled"],
                                    int(result.get("modsInProfile", 0) or 0),
                                )
                        else:
                            stage = "migrate profile through Vortex CLI --merge"
                            check_cancelled()
                            mutation_started = True
                            result = migrate_mo2_profile_to_vortex(
                                bundle_path=bundle_path,
                                source_instance=source_path,
                                target_user_data=target_path,
                                target_profile_name=target_profile,
                                game_id=options.get("vortex_game_id") or options.get("game_domain"),
                                logger=context.logger,
                                vortex_executable=options.get("vortex_executable"),
                                launch_after=False,
                                preflight=options.get("direct_vortex_preflight"),
                                include_mod_rules=bool(transfer_selection.get("mod_rules", True)),
                                include_mo2_file_conflict_rules=bool(transfer_selection.get("mod_rules", True)),
                                order_rule_storage=options.get("order_rule_storage"),
                                include_mod_files=bool(transfer_selection.get("mod_files", False)),
                                overwrite_existing_profile=bool(options.get("overwrite_existing_profile", False)),
                                enable_profile_management=bool(options.get("enable_profile_management", False)),
                                progress_callback=report_mod_progress,
                                cancel_check=check_cancelled,
                                source_mods_root=source_vortex_mods_root,
                                matching_rows=options.get("mo2_matching_rows") or DEFAULT_MOD_MATCHING_ROWS,
                                bundle_data=bundle_data,
                                source_download_directory=options.get("downloads_dir"),
                                fomod_version_matching=bool(options.get("fomod_version_matching", True)),
                                required_managers=required_managers_for_transfer(source_manager, target_manager, direct_vortex=True),
                            )
                    else:
                        stage = "prepare Vortex handoff package"
                        if options["downloads_dir"]:
                            context.logger.info("Using optional source archive lookup folder: %s", options["downloads_dir"])
                        output = (target_path / "Vortex_Profile_Transfer_Tool" / "incoming" /
                                  f"{_safe_folder(target_profile)}_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
                        result = prepare_vortex_handoff(
                            bundle_path, target_path, output,
                            options["downloads_dir"],
                            context.logger, target_profile_name=target_profile,
                            archive_paths=archive_paths, progress_callback=report_mod_progress,
                            source_mods_root=source_mods_root,
                            auto_root_injector=auto_root_injector,
                            bundle_data=bundle_data,
                            cancel_check=check_cancelled,
                        )
                mod_total = int(progress_plan.get("modTotal", 0)) if isinstance(progress_plan, dict) else 0
                mods_processed = min(
                    mod_total, max(0, int(progress_state.get("mods_completed", 0) or 0)),
                )
                if progress_state.get("finish_step"):
                    pass  # the operations after the last mod were already shown
                elif mod_total == 0:
                    emit_profile_progress(
                        phase_percent(0, 0, str(progress_state["mods_step"]), completed=True),
                        "Mod transfer phase complete", str(progress_state["mods_step"]),
                        counter={"phase": str(progress_state["mods_step"]), "kind": "mods", "current": 0, "total": 0},
                        force=True,
                    )
                else:
                    emit_profile_progress(
                        phase_percent(mod_total, mod_total, str(progress_state["mods_step"]), completed=True),
                        "Mod transfer phase complete", str(progress_state["mods_step"]),
                        counter={"phase": str(progress_state["mods_step"]), "kind": "mods", "current": mods_processed, "total": mod_total},
                        force=True,
                    )
                data_total = len(progress_plan.get("dataUnits", ())) if isinstance(progress_plan, dict) else 0
                emit_profile_progress(
                    phase_percent(0, data_total, "profile_data"),
                    "Transferring profile data", "profile_data",
                    counter={"phase": "profile_data", "kind": "data", "current": 0, "total": data_total},
                    force=True,
                )
                if result.get("operation") == "handoff_prepared":
                    # The handoff contains the complete source bundle, so its
                    # selected profile-data payloads have been packaged.
                    for data_key in (progress_plan.get("dataUnits", ()) if isinstance(progress_plan, dict) else ()):
                        complete_data_unit(data_key, data_key.replace("_", " ").title())
                else:
                    complete_data_from_result(result)
                data_completed = len(progress_state.get("data_completed", set()))
                emit_profile_progress(
                    phase_percent(data_total, data_total, "profile_data", completed=True),
                    "Profile data phase complete", "profile_data",
                    counter={
                        "phase": "profile_data", "kind": "data",
                        "current": data_completed, "total": data_total,
                    },
                    force=True,
                )

                if manifest_check_enabled and result.get("operation") != "handoff_prepared":
                    manifest_game_directory = result.get("gameDirectory")
                    manifest_staging_directory = result.get("stagingFolder")
                    context.logger.info(
                        "Starting fast Vortex deployment manifest structure check after profile data transfer; "
                        "per-file staged/deployed existence checks are reserved for Delete & Clean."
                    )

                    def report_manifest_progress(current: int, total: int) -> None:
                        percent = phase_percent(current, total, "manifest")
                        emit_profile_progress(
                            percent, "Quick manifest structure check", "manifest",
                            counter={
                                "phase": "manifest", "kind": "manifest",
                                "current": current, "total": total,
                            },
                        )

                    emit_profile_progress(
                        phase_percent(0, 0, "manifest"),
                        "Quick manifest structure check", "manifest",
                        counter={"phase": "manifest", "kind": "manifest", "current": 0, "total": 0},
                        force=True,
                    )
                    manifest_info = inspect_vortex_deployment_manifest_structure(
                        manifest_game_directory, manifest_staging_directory, context.logger,
                        progress_callback=report_manifest_progress,
                    )
                    result["deploymentManifest"] = manifest_info
                    manifest_sources = int(manifest_info.get("sourceCount", 0) or 0)
                    emit_profile_progress(
                        phase_percent(manifest_sources, manifest_sources, "manifest", completed=True),
                        "Manifest structure check complete", "manifest",
                        counter={
                            "phase": "manifest", "kind": "manifest",
                            "current": manifest_sources, "total": manifest_sources,
                        },
                        force=True,
                    )

                context.logger.info(
                    "Profile plugin activation/order is handled through the manager's native profile data: %s -> %s.",
                    source_manager, target_manager,
                )
            if pre_transfer_backup:
                result["preTransferBackup"] = pre_transfer_backup
            check_cancelled()
            emit_profile_progress(
                100, "Transfer complete", "complete",
                counter={
                    "phase": "complete", "kind": "mods", "current": 0, "total": 0,
                    "backup_enabled": quick_backup_enabled,
                    "manifest_enabled": manifest_check_enabled,
                },
                force=True,
            )
            result["progressCompletedUnits"] = int(progress_state.get("current", 0))
            result["progressTotalUnits"] = int(progress_state.get("total", 0))
            result["progressBreakdown"] = _build_transfer_progress_breakdown(progress_state)
            if result["progressBreakdown"]:
                context.logger.info("Transfer progress category results: %s", "; ".join(
                    f"{item['key']}={item['completed']}/{item['total']}"
                    for item in result["progressBreakdown"]
                ))
            result_status = str(result.get("status", "completed"))
            direct_warnings = bool(
                result.get("hiddenMO2FilesExcluded")
                or result.get("skippedReparsePoints")
                or result.get("warnings")
                or result.get("unrepresentedConflictPairs")
                or int(result.get("modsSkippedNoFileTransfer", 0) or 0) > 0
                or int(result.get("archiveFilesMissingOrUnverified", 0) or 0) > 0
                or int(result.get("archiveDownloadRowsQueued", 0) or 0) > 0
                or int(result.get("archiveDownloadRowsInvalid", 0) or 0) > 0
            )
            if (result_status not in {"created", "handoff_prepared", "success"}
                    or result.get("unmatchedMods") or result.get("missingTargetMods")
                    or result.get("missingArchives") or direct_warnings):
                status = "completed_with_warnings"
                if result_status == "created":
                    result["status"] = "created_with_warnings"
            result["transferStatus"] = status
            result["transferIssues"] = _collect_transfer_issue_rows(result, transfer_manifest)
            result["transferWarningMessages"] = _collect_transfer_warning_messages(result)
            for warning in result["transferWarningMessages"]:
                context.logger.warning("Transfer warning: %s", warning)
            stage = "build transfer summary"
            source_stats = source_export_result.get("activeOnlyStats", {})
            source_active = _resolve_source_active_count(source_export_result, result)
            source_enabled = None
            if source_manager == "Vortex":
                raw_enabled = source_stats.get("enabledInProfile", source_export_result.get("enabledInProfileCount"))
                if isinstance(raw_enabled, int) and not isinstance(raw_enabled, bool):
                    source_enabled = max(0, raw_enabled)
            matched_count = result.get("matchedMods")
            if target_manager == "Vortex" and result.get("operation") in {
                    "direct_mo2_to_vortex", "direct_mo2_to_vortex_leveldb"}:
                matched_count = int(result.get("modsInProfile", 0))
            elif matched_count is None or target_manager == "Vortex":
                # For a handoff package, the source active count is the number of
                # profile records included; archive availability is tracked separately.
                matched_count = source_active
            excluded_count = (int(source_stats.get("enabledCollections", 0))
                              + int(source_stats.get("disabledCollections", 0))
                              + int(source_stats.get("excludedDisabled", 0))
                              + int(source_stats.get("excludedUninstalled", 0))
                              + int(source_stats.get("excludedUnknown", 0))
                              + int(source_stats.get("excludedDuplicateVersions", 0))
                              + int(source_stats.get("excludedDisabledOrUnlisted", 0)))
            failure_items = result.get("transferIssues", [])
            details = []
            if source_stats:
                details.append("Source counts: " + ", ".join(
                    f"{key}={value}" for key, value in source_stats.items()
                ))
            fomod_archive_check = source_export_result.get("fomodArchiveCheckSummary")
            if isinstance(fomod_archive_check, dict) and fomod_archive_check.get("enabled") is True:
                details.extend(
                    f"FOMOD processing skipped, installed files differ from the saved Vortex choice: {item['modName']} => "
                    + ", ".join(entry["path"] for entry in item["files"])
                    for item in fomod_archive_check.get("wrongInstalledFilesMods", [])
                )
                details.append(
                    "FOMOD archive counter-check: "
                    f"checked={fomod_archive_check.get('checkedModCount', 0)}; "
                    f"ModuleConfig.xml found={fomod_archive_check.get('archiveConfigFoundCount', 0)}; "
                    f"missing={fomod_archive_check.get('archiveConfigMissingCount', 0)}; "
                    f"missing without saved selections={fomod_archive_check.get('archivesWithoutConfigAndWithoutSavedSelectionsCount', 0)}; "
                    f"unverified={fomod_archive_check.get('archiveUnverifiedCount', 0)}; "
                    f"FOMOD config-without-selections warnings={len(fomod_archive_check.get('archivesWithConfigButNoSavedSelections', []))}; "
                    f"saved selections without archive config (informational)={fomod_archive_check.get('savedSelectionsWithoutConfigCount', 0)}"
                )
                found_fomod_config = [
                    f"{entry.get('modName') or 'unknown'} => {entry.get('moduleConfigPath') or entry.get('archiveName') or 'found'}"
                    for entry in fomod_archive_check.get("archivesWithFomodConfig", [])
                    if isinstance(entry, dict)
                ]
                if found_fomod_config:
                    details.append("Original archives with fomod/ModuleConfig.xml: " + "; ".join(found_fomod_config))
                archives_without_fomod_config = [
                    f"{entry.get('modName') or 'unknown'} => {entry.get('archiveName') or 'unknown archive'}"
                    for entry in fomod_archive_check.get("archivesWithoutFomodConfig", [])
                    if isinstance(entry, dict)
                ]
                if archives_without_fomod_config:
                    details.append("Original archives without fomod/ModuleConfig.xml: " + "; ".join(archives_without_fomod_config))
                missing_without_selections = [
                    f"{entry.get('modName') or 'unknown'} => {entry.get('archiveName') or 'unknown archive'}"
                    for entry in fomod_archive_check.get("archivesWithoutConfigAndWithoutSavedSelections", [])
                    if isinstance(entry, dict)
                ]
                if missing_without_selections:
                    details.append(
                        "Archives without ModuleConfig.xml and without usable saved installer selections (informational, not a mismatch): "
                        + "; ".join(missing_without_selections)
                    )
                unverified_fomod_archives = [
                    f"{entry.get('modName') or 'unknown'} => {entry.get('verificationReason') or 'unverified'}"
                    for entry in fomod_archive_check.get("unverifiedArchives", [])
                    if isinstance(entry, dict)
                ]
                if unverified_fomod_archives:
                    details.append("Original archives where FOMOD config could not be checked: " + "; ".join(unverified_fomod_archives))
                missing_fomod_names = [
                    str(entry.get("modName") or "unknown")
                    for entry in fomod_archive_check.get("modsWithMissingFomodConfig", [])
                    if isinstance(entry, dict)
                ]
                if missing_fomod_names:
                    details.append("FOMOD config missing for (warnings): " + ", ".join(missing_fomod_names))
                saved_selections_without_config = [
                    str(entry.get("modName") or "unknown")
                    for entry in fomod_archive_check.get("archivesWithSavedSelectionsButNoConfig", [])
                    if isinstance(entry, dict)
                ]
                if saved_selections_without_config:
                    details.append(
                        "Saved FOMOD selections but no ModuleConfig.xml in original archive (informational, not a warning): "
                        + ", ".join(saved_selections_without_config)
                    )
                config_without_selections = [
                    str(entry.get("modName") or "unknown")
                    for entry in fomod_archive_check.get("archivesWithConfigButNoSavedSelections", [])
                    if isinstance(entry, dict)
                ]
                if config_without_selections:
                    details.append(
                        "WARNING: Original archive has FOMOD config but Launcher A has no usable saved selections for: "
                        + ", ".join(config_without_selections)
                    )
            if result.get("metadataUpdated") is not None:
                details.append(f"MO2 metadata records updated={result.get('metadataUpdated')}")
            root_report = result.get("rootInjector") if isinstance(result.get("rootInjector"), dict) else None
            if root_report:
                details.append(
                    "Auto Root Injector: "
                    f"detected={root_report.get('detected', 0)} "
                    f"Root Builder packages={root_report.get('rootBuilderPackages', 0)} "
                    f"existing folders converted={root_report.get('existingTargetsConverted', 0)} "
                    f"direct game-root installs={len(root_report.get('directGameRootInstalls', []))} "
                    f"skipped={len(root_report.get('skippedByUser', []))}"
                )
            if result.get("rootInjectorArchivesCreated"):
                details.append("Vortex Engine Injector archives created=" + ", ".join(result["rootInjectorArchivesCreated"]))
            if result.get("archiveCountExpected") is not None:
                details.append(f"Archives copied={result.get('archiveCountCopied', 0)}/{result.get('archiveCountExpected', 0)}")
            if target_manager == "Vortex" and result.get("operation") == "direct_mo2_to_vortex":
                details.append(
                    "Direct Vortex profile created: "
                    f"mods_in_profile={result.get('modsInProfile', 0)} created={result.get('modsCreated', 0)} "
                    f"reused={result.get('modsReused', 0)} skipped_missing_without_file_transfer={result.get('modsSkippedNoFileTransfer', 0)} "
                    f"mod_files={'enabled' if result.get('modFilesIncluded') else 'disabled'} "
                    f"independent_file_copies={result.get('filesCopied', 0)} "
                    f"rules={result.get('conflictRulesCreated', 0)}"
                )
                details.append(
                    f"File conflicts detected={result.get('conflictingFilePaths', 0)}; "
                    f"MO2 hidden files excluded={result.get('hiddenMO2FilesExcluded', 0)}; "
                    f"reparse points skipped={result.get('skippedReparsePoints', 0)}; "
                    f"unrepresented existing-mod conflict pairs={result.get('unrepresentedConflictPairs', 0)}"
                )
                details.append(f"Vortex rollback backup={result.get('backupFolder')}")
            elif target_manager == "Vortex":
                details.append("Vortex live profile was not modified; this is a handoff package for in-app installation/import.")
            if pre_transfer_backup:
                details.append(f"Automatic pre-transfer backup={pre_transfer_backup}")
            if result.get("dependenciesSelected") is not None:
                if result.get("dependenciesSelected"):
                    details.append(
                        "Companion dependency metadata verified (Vortex attributes, not native requires rules): "
                        f"{result.get('dependenciesVerified', 0)}/{result.get('dependenciesKnownMods', 0)} known source records; "
                        f"entries={result.get('dependenciesKnownEntries', 0)}; "
                        f"unknown/unverified source records={result.get('dependenciesUnverifiedMods', 0)}; "
                        f"mismatches={len(result.get('dependencyMismatches', []))}"
                    )
                    dependency_resolution = result.get("dependencyResolution") if isinstance(result.get("dependencyResolution"), dict) else {}
                    native_application = dependency_resolution.get("nativeRuleApplication") if isinstance(dependency_resolution.get("nativeRuleApplication"), dict) else {}
                    if dependency_resolution:
                        details.append(
                            "Native Vortex requires rules: "
                            f"created={native_application.get('rulesCreated', 0)}; "
                            f"already present={native_application.get('rulesAlreadyPresent', 0)}; "
                            f"skipped={native_application.get('rulesSkippedUnmapped', 0) + native_application.get('rulesSkippedMissingRecord', 0) + native_application.get('rulesSkippedCycle', 0)}; "
                            f"evidence={dependency_resolution.get('counts', {})}"
                        )
                    reconciliation_files = result.get("dependencyReconciliationFiles") if isinstance(result.get("dependencyReconciliationFiles"), dict) else {}
                    if reconciliation_files:
                        details.append(
                            "Dependency reconciliation report: "
                            + "; ".join(f"{kind}={path}" for kind, path in sorted(reconciliation_files.items()))
                        )
                else:
                    details.append("Dependencies were not selected for transfer or verification.")
            if result.get("pluginOrderWritten") is not None:
                details.append(f"Plugin order entries written={result.get('pluginOrderWritten')}")
            unsupported_plugin_order = str(result.get("pluginOrderUnsupportedReason") or "").strip()
            if unsupported_plugin_order:
                details.append(f"Plugin activation/order was not transferred: {unsupported_plugin_order}")
            profile_restore = result.get("profileDataRestore") if isinstance(result.get("profileDataRestore"), dict) else {}
            plugin_readback = profile_restore.get("pluginActivationDiagnostics") if isinstance(profile_restore.get("pluginActivationDiagnostics"), dict) else {}
            if plugin_readback:
                details.append(
                    "Target profile plugin files verified: "
                    f"activation={'yes' if result.get('pluginActivationVerified') else 'no'}, "
                    f"loadorder={'yes' if result.get('pluginOrderVerified') else 'no'}, "
                    f"enabled={plugin_readback.get('targetEnabledPlugins', 0)}/"
                    f"{plugin_readback.get('targetPluginEntries', 0)}"
                )
            plugin_state = result.get("pluginState") if isinstance(result.get("pluginState"), dict) else {}
            if plugin_state and plugin_state.get("status") != "not_applicable_vortex_source":
                details.append(
                    "MO2 plugin state imported: "
                    f"plugins.txt entries={plugin_state.get('pluginsTxtPluginEntries', 0)}; "
                    f"enabled={plugin_state.get('pluginsTxtEnabledPlugins', 0)}; "
                    f"loadorder.txt entries={plugin_state.get('loadOrderEntries', 0)}; "
                    f"missing from loadorder={len(plugin_state.get('enabledPluginsMissingFromLoadOrder', []))}"
                )
            if result.get("profileActivationDeferredToVortex") or result.get("profileActivationDeferredToUser"):
                details.append(
                    "Vortex profile activation: not performed automatically; select the imported profile manually "
                    "in Vortex, then run Deploy Mods and review plugin sorting."
                )
            write_summary(context, status=status, source_manager=source_manager, target_manager=target_manager,
                          source_active=source_active, source_enabled=source_enabled,
                          transferred=int(matched_count or 0), excluded=excluded_count,
                          failed=failure_items, details=details)
            context.logger.info("Transfer result: %s", result.get("status", "completed"))
            completion_message = ("transfer_complete", result, str(context.run_dir))
        except OperationCancelled as exc:
            status = "cancelled"
            source_active = _resolve_source_active_count(source_export_result, {})
            rollback_error: str | None = None
            if bool(getattr(exc, "rollback_blocked", False)):
                rollback_failed = True
                rollback_error = str(getattr(exc, "rollback_error", "The destination manager is still running; the backup was preserved."))
                context.logger.critical(
                    "Automatic cancellation rollback was blocked for safety. Preserve the pre-transfer backup: %s; %s",
                    rollback_backup_path, rollback_error,
                )
            elif mutation_started and rollback_backup_path is not None and rollback_backup_path.is_file():
                context.logger.info("Cancellation arrived after destination changes began; restoring the pre-transfer snapshot.")
                self.messages.put((
                    "transfer_progress", 0, 100,
                    _tr_source("Cancellation requested — restoring the previous backup"), "rollback",
                    {"phase": "rollback", "kind": "rollback", "current": 0, "total": 1},
                ))
                try:
                    from .backup_manager import restore_manager_backup
                    restored = restore_manager_backup(
                        rollback_backup_path, context.logger, create_safety_backup=False,
                        progress_callback=report_rollback_progress,
                    )
                    rollback_restored = True
                    context.logger.info(
                        "Cancellation rollback completed; previous destination state restored: %s",
                        restored.get("restored_roots", []),
                    )
                    if target_manager == "MO2" and created_mo2_mod_folders:
                        from .transfer import rollback_created_mo2_mod_folders
                        rollback_stats = rollback_created_mo2_mod_folders(
                            created_mo2_mod_folders, target_path, context.logger,
                        )
                        context.logger.info("MO2 transaction rollback removed new mod folders: %s", rollback_stats)
                except Exception as restore_exc:
                    rollback_failed = True
                    rollback_error = str(restore_exc)
                    context.logger.exception(
                        "Cancellation rollback failed; preserve this backup for manual recovery: %s",
                        rollback_backup_path,
                    )
            elif mutation_started:
                rollback_failed = True
                rollback_error = "No verified rollback snapshot was available."
                context.logger.error(rollback_error)
            else:
                context.logger.info("Cancellation was honored before destination changes began; no rollback was necessary.")
            details = [f"Cancellation stage: {stage}"]
            if rollback_restored:
                details.append(f"Rollback restored from={rollback_backup_path}")
            if rollback_failed:
                details.append(f"Rollback failed; preserve backup={rollback_backup_path}; error={rollback_error}")
            write_summary(
                context, status="cancelled_rollback_failed" if rollback_failed else "cancelled",
                source_manager=options.get("source_manager"), target_manager=options.get("target_manager"),
                source_active=source_active, transferred=0, failed=([rollback_error] if rollback_error else []),
                details=details + ([f"Persistent pre-transfer backup={pre_transfer_backup}"] if pre_transfer_backup else []),
            )
            if rollback_failed:
                completion_message = ("transfer_cancelled", False, str(rollback_backup_path or ""), rollback_error or str(exc))
            elif rollback_restored:
                completion_message = ("transfer_cancelled", True, str(rollback_backup_path or ""), "")
            else:
                completion_message = ("transfer_cancelled", False, "", "")
        except Exception as exc:
            status = "failed"
            source_active = _resolve_source_active_count(source_export_result, {})
            context.logger.exception("Profile transfer failed during stage '%s': %s", stage, exc)
            if mutation_started and rollback_backup_path is not None and rollback_backup_path.is_file():
                context.logger.warning("Transfer failed after destination changes began; attempting automatic rollback.")
                try:
                    from .backup_manager import restore_manager_backup
                    restored = restore_manager_backup(
                        rollback_backup_path, context.logger, create_safety_backup=False,
                        progress_callback=report_rollback_progress,
                    )
                    rollback_restored = True
                    context.logger.warning("Failure rollback restored manager state: %s", restored.get("restored_roots", []))
                    if options.get("target_manager") == "MO2" and created_mo2_mod_folders:
                        from .transfer import rollback_created_mo2_mod_folders
                        rollback_stats = rollback_created_mo2_mod_folders(
                            created_mo2_mod_folders, options["target_path"], context.logger,
                        )
                        context.logger.info("MO2 transaction rollback removed new mod folders: %s", rollback_stats)
                except Exception as restore_exc:
                    rollback_failed = True
                    context.logger.exception(
                        "Automatic failure rollback failed; preserve this backup for manual recovery: %s (%s)",
                        rollback_backup_path, restore_exc,
                    )
            elif mutation_started:
                rollback_failed = True
                context.logger.error("No verified rollback snapshot was available after destination changes began.")
            write_summary(context, status="failed_rollback_failed" if rollback_failed else status,
                          source_manager=options.get("source_manager"), target_manager=options.get("target_manager"),
                          source_active=source_active, transferred=0,
                          failed=[f"{type(exc).__name__} during {stage}: {exc}"],
                          details=[f"Failure stage: {stage}"]
                                  + ([f"Automatic pre-transfer backup={pre_transfer_backup or rollback_backup_path}"]
                                     if (pre_transfer_backup or rollback_backup_path) else [])
                                  + (["Automatic rollback completed."] if rollback_restored else []))
            if rollback_failed and (pre_transfer_backup or rollback_backup_path):
                context.logger.error("Preserve the pre-transfer backup for manual recovery: %s", pre_transfer_backup or rollback_backup_path)
            completion_message = ("transfer_error", str(exc))
        finally:
            preserve_recovery_snapshot = bool(status == "failed" and mutation_started and not rollback_restored)
            if rollback_temp_dir is not None and rollback_temp_dir.exists() and not rollback_failed and not preserve_recovery_snapshot:
                shutil.rmtree(rollback_temp_dir, ignore_errors=True)
            elif preserve_recovery_snapshot:
                context.logger.error(
                    "A failure occurred after destination writes may have started; temporary recovery backup preserved: %s",
                    rollback_backup_path,
                )
            # Finalize summary.log before the GUI receives the completion event.
            # This prevents the UI from reading the initial "running" summary or
            # omitting warnings/errors emitted late by Vortex CLI/API lookups.
            finish_run(context, status)
            if completion_message is not None:
                self.messages.put(completion_message)
            self.messages.put(("transfer_worker_done",))

    def _launch_target_manager(self, options: dict[str, Any], result: dict[str, Any]) -> None:
        """Open the destination manager after completion without changing Vortex profile selection."""
        target_manager = str(options.get("target_manager") or "")
        if target_manager.strip().casefold() == "vortex":
            try:
                running = find_running_mod_managers()
            except DirectVortexMigrationError as exc:
                self._append_log(
                    _tr_source("Vortex was not started because its process state could not be verified: {error}", error=exc),
                    logging.WARNING,
                )
                return
            if "Vortex" in running:
                self._append_log(
                    _tr_source("Vortex is already running. A second launch was skipped to avoid a single-instance/LOCK error. The imported profile was not selected automatically."),
                    logging.WARNING,
                )
                return
        command, working_directory = _build_target_manager_launch_spec(
            target_manager,
            options.get("target_path") or "",
            str(options.get("target_profile") or ""),
            vortex_executable=options.get("vortex_executable"),
            game_id=(
                str(options.get("source_game") or options.get("vortex_game_id") or options.get("game_domain") or "")
                if options.get("source_manager") == "Vortex"
                else str(options.get("vortex_game_id") or options.get("game_domain") or "")
            ) or None,
            result=result,
        )
        subprocess.Popen(
            command,
            cwd=str(working_directory),
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._append_log(
            _tr_source("Started destination manager {manager}: {command}", manager=target_manager, command=" ".join(command))
        )

    def _show_root_mod_choice_dialog(self, info: dict[str, Any]) -> dict[str, Any]:
        """Ask on the Tk main thread how to handle one root mod when Root Builder is absent."""
        name = str(info.get("name") or _tr_source("Unknown mod"))
        nexus_id = str(info.get("nexus_mod_id") or "—")
        reason_labels = []
        for reason in info.get("reasons", []):
            value = str(reason)
            if value == "mo2_root_builder_root_folder":
                reason_labels.append(_tr_source("MO2 Root Builder (root folder)"))
            elif value == "vortex_engine_injector":
                reason_labels.append(_tr_source("Vortex Engine Injector"))
            elif value.startswith("nexus_allowlist:"):
                reason_labels.append(_tr_source("Nexus allowlist (ID {id})", id=value.split(':', 1)[1]))
            else:
                reason_labels.append(value.replace("_", " "))
        reasons = ", ".join(reason_labels) or _tr_source("Root mod detected")
        known_root = str(info.get("game_root") or "").strip()
        dialog = tk.Toplevel(self)
        dialog.title(self._t("root_mod_choice_title"))
        dialog.transient(self.winfo_toplevel())
        dialog.resizable(False, False)
        result: dict[str, Any] = {"action": "skip"}
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)
        message = self._t("root_mod_choice_message").format(
            name=name, nexus_id=nexus_id, reasons=reasons,
        )
        ttk.Label(body, text=message, wraplength=520, justify="left").pack(anchor="w", pady=(0, 8))
        if known_root:
            ttk.Label(body, text=f"{known_root}", wraplength=520, justify="left").pack(anchor="w", pady=(0, 8))

        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(8, 0))

        def choose(action: str) -> None:
            result["action"] = action
            dialog.destroy()

        ttk.Button(
            buttons, text=self._t("root_mod_choice_builder"),
            command=lambda: choose("rootbuilder"),
        ).pack(fill="x", pady=3)

        def choose_direct() -> None:
            game_root = Path(known_root) if known_root and Path(known_root).is_dir() else None
            if game_root is None:
                selected = filedialog.askdirectory(
                    parent=dialog, title=self._t("root_mod_choose_game_root_title"), mustexist=True,
                )
                if not selected:
                    return
                game_root = Path(selected)
            result["action"] = "direct"
            result["game_root"] = str(game_root)
            dialog.destroy()

        ttk.Button(
            buttons, text=self._t("root_mod_choice_direct"), command=choose_direct,
        ).pack(fill="x", pady=3)
        ttk.Button(
            buttons, text=self._t("root_mod_choice_skip"),
            command=lambda: choose("skip"),
        ).pack(fill="x", pady=3)
        dialog.protocol("WM_DELETE_WINDOW", lambda: choose("skip"))
        dialog.grab_set()
        dialog.update_idletasks()
        x = self.winfo_rootx() + max(20, (self.winfo_width() - dialog.winfo_width()) // 2)
        y = self.winfo_rooty() + max(20, (self.winfo_height() - dialog.winfo_height()) // 2)
        dialog.geometry(f"+{x}+{y}")
        self.wait_window(dialog)
        return result

    def _describe_transfer_issue(self, issue: dict[str, Any]) -> str:
        """Render stable internal issue codes as readable labels in the current language."""
        code = str(issue.get("status") or "unspecified_issue").strip()
        descriptions = {
            "missing_manifest_record": _tr_source("No manifest entry was found for this mod."),
            "target_mod_missing": _tr_source("No matching mod is installed in the destination manager."),
            "missing_import_data": _tr_source("Missing import data: the source archive is unavailable."),
            "source_archive_missing": _tr_source("The source archive was not found in the downloads folder."),
            "root_mod_source_folder_unavailable": _tr_source("The source folder for this root mod is unavailable."),
            "root_mod_direct_install_failed": _tr_source("Direct installation into the game folder failed."),
            "root_mod_skipped_by_user": _tr_source("Skipped by the user."),
            "source_mod_folder_unavailable": _tr_source("The source files for this mod are unavailable."),
            "target_folder_exists_identity_not_matched": _tr_source("The target folder exists, but its identity could not be verified."),
            "duplicate_source_mod_folder_name": _tr_source("Multiple source mods use the same folder name."),
            "mod_folder_copy_failed": _tr_source("The mod folder could not be copied."),
            "copied_folder_not_uniquely_matched": _tr_source("The copied mod folder could not be matched unambiguously."),
            "duplicate_target_mapping": _tr_source("Multiple source mods were mapped to the same destination mod."),
            "ambiguous_nexus_mod_and_file_id": _tr_source("The Nexus mod ID and file ID match multiple destination mods."),
            "ambiguous_file_id": _tr_source("The file ID matches multiple destination mods."),
            "ambiguous_nexus_mod_id_no_exact_name": _tr_source("The Nexus mod ID matches multiple mods, and no unique exact name was found."),
            "ambiguous_exact_mod_name": _tr_source("The mod name matches multiple destination mods."),
            "exact_mod_name_identifier_conflict": _tr_source("The mod name matches, but the identifiers conflict."),
            "ambiguous_archive_filename_and_format": _tr_source("The archive filename and format match multiple destination mods."),
            "archive_version_mismatch": _tr_source("An archive was found, but the mod versions do not match."),
            "no_exact_mod_name_or_nexus_match": _tr_source("No unique match was found using the exact mod name or Nexus ID."),
            "no_match_after_matching_rows": _tr_source("None of the configured Mod Matching rows found a destination folder. Check Mod Matching.log for details about which field did not match."),
            "target_folder_exists_no_configured_match": _tr_source("The MO2 target folder already exists, but none of the configured Mod Matching rules selected it. It was not overwritten for safety."),
            "versioned_target_folder_exists_no_configured_match": _tr_source("A side-by-side MO2 folder for this version already exists, but none of your configured Mod Matching rules selected it. The existing folder was not overwritten."),
        }
        description = descriptions.get(
            code, _tr_source("Unrecognized transfer issue ({code})", code=code),
        )
        detail = str(issue.get("details") or "").strip()
        return f"{description} — {detail}" if detail else description

    def _show_transfer_warning_details(
        self, result: dict[str, Any], log_dir: str, *, completion_report: str | None = None,
    ) -> None:
        """Show transfer issues in a scrollable window with a permanently visible OK button."""
        dialog = tk.Toplevel(self)
        dialog.title(self._t("transfer_warning_details_title"))
        dialog.transient(self.winfo_toplevel())
        dialog.geometry("860x620")
        dialog.minsize(680, 440)

        outer = ttk.Frame(dialog)
        outer.pack(fill="both", expand=True)

        # Keep the action row outside the scrollable content. The previous
        # implementation packed the footer after potentially very long warning
        # widgets; on high-DPI Windows the footer could end up below the visible
        # Toplevel area, making the confirmation button appear to be missing.
        footer = ttk.Frame(outer, padding=(14, 8, 14, 12))
        footer.pack(side="bottom", fill="x")
        ttk.Separator(outer, orient="horizontal").pack(side="bottom", fill="x")

        def close_dialog(_event: Any = None) -> None:
            try:
                dialog.grab_release()
            except tk.TclError:
                pass
            dialog.destroy()

        ttk.Label(
            footer,
            text=self._t("transfer_warning_log_path").format(path=log_dir),
            wraplength=620,
        ).pack(side="left", fill="x", expand=True)
        ok_button = ttk.Button(
            footer, text=self._t("transfer_warning_close"), command=close_dialog,
        )
        ok_button.pack(side="right", padx=(10, 0))
        dialog.protocol("WM_DELETE_WINDOW", close_dialog)
        dialog.bind("<Escape>", close_dialog)
        dialog.bind("<Return>", close_dialog)

        content_host = ttk.Frame(outer)
        content_host.pack(side="top", fill="both", expand=True)
        content_canvas = tk.Canvas(content_host, highlightthickness=0, borderwidth=0)
        content_scrollbar = ttk.Scrollbar(
            content_host, orient="vertical", command=content_canvas.yview,
        )
        content_canvas.configure(yscrollcommand=content_scrollbar.set)
        content_canvas.pack(side="left", fill="both", expand=True)
        content_scrollbar.pack(side="right", fill="y")
        body = ttk.Frame(content_canvas, padding=14)
        body_window = content_canvas.create_window((0, 0), window=body, anchor="nw")

        def update_scroll_region(_event: Any = None) -> None:
            content_canvas.configure(scrollregion=content_canvas.bbox("all"))

        def resize_body(event: Any) -> None:
            content_canvas.itemconfigure(body_window, width=max(1, event.width))

        body.bind("<Configure>", update_scroll_region)
        content_canvas.bind("<Configure>", resize_body)

        def scroll_content(event: Any) -> str:
            delta = getattr(event, "delta", 0)
            if delta:
                units = int(-delta / 120) if abs(delta) >= 120 else (-1 if delta > 0 else 1)
                content_canvas.yview_scroll(units, "units")
            return "break"

        content_canvas.bind("<MouseWheel>", scroll_content)
        body.bind("<MouseWheel>", scroll_content)

        if completion_report:
            report_box = ttk.LabelFrame(body, text=self._t("transfer_complete_title"), padding=8)
            report_box.pack(fill="x", pady=(0, 10))
            report_text = tk.Text(report_box, height=9, wrap="word", borderwidth=0)
            report_text.pack(fill="x", expand=True)
            report_text.insert("1.0", completion_report)
            report_text.configure(state="disabled")

        status_value = str(result.get("transferStatus") or "completed_with_warnings")
        ttk.Label(
            body,
            text=self._t("transfer_warning_status_line").format(status=status_value),
            font=("TkDefaultFont", 10, "bold"),
        ).pack(anchor="w", pady=(0, 10))

        progress = ttk.LabelFrame(body, text=self._t("transfer_warning_progress_group"), padding=10)
        progress.pack(fill="x", pady=(0, 10))
        breakdown = result.get("progressBreakdown") if isinstance(result.get("progressBreakdown"), list) else []
        breakdown_labels = {
            "mods": "transfer_warning_breakdown_mods",
            "plugin_order": "transfer_warning_breakdown_plugin_order",
            "save_games": "transfer_warning_breakdown_saves",
            "game_settings": "transfer_warning_breakdown_settings",
        }
        breakdown_lines: list[str] = []
        for item in breakdown:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "")
            label = self._t(breakdown_labels.get(key, key))
            try:
                done = max(0, int(item.get("completed", 0)))
                expected = max(0, int(item.get("total", 0)))
            except (TypeError, ValueError):
                continue
            if key == "mods":
                state_label = self._t("transfer_warning_breakdown_successful")
            else:
                state_label = (self._t("transfer_warning_breakdown_successful") if done >= expected
                               else self._t("transfer_warning_breakdown_not_transferred"))
            breakdown_lines.append(f"{label}: {done}/{expected} — {state_label}")
        if not breakdown_lines:
            completed = result.get("progressCompletedUnits", 0)
            total = result.get("progressTotalUnits", 0)
            breakdown_lines = [f"progressCompletedUnits: {completed}", f"progressTotalUnits: {total}"]
        progress_text = tk.Text(progress, height=max(2, min(7, len(breakdown_lines))), wrap="word", borderwidth=0)
        progress_text.pack(fill="x", expand=True)
        progress_text.insert("1.0", "\n".join(breakdown_lines))
        progress_text.configure(state="disabled")

        issues = result.get("transferIssues") if isinstance(result.get("transferIssues"), list) else []
        mod_frame = ttk.LabelFrame(body, text=self._t("transfer_warning_mods_group"), padding=8)
        mod_frame.pack(fill="x", pady=(0, 10))
        mod_text = tk.Text(
            mod_frame,
            height=min(14, max(5, len(issues) * 3)) if issues else 3,
            wrap="word",
            borderwidth=0,
        )
        mod_scrollbar = ttk.Scrollbar(mod_frame, orient="vertical", command=mod_text.yview)
        mod_text.configure(yscrollcommand=mod_scrollbar.set)
        mod_text.pack(side="left", fill="both", expand=True)
        mod_scrollbar.pack(side="right", fill="y")
        if issues:
            issue_lines: list[str] = []
            for issue in issues:
                if not isinstance(issue, dict):
                    continue
                issue_lines.append(f"Mod: {str(issue.get('name') or '(unknown mod)')}\n")
                issue_lines.append(f"Problem: {self._describe_transfer_issue(issue)}\n")
            mod_text.insert("1.0", "\n".join(issue_lines).rstrip())
        else:
            mod_text.insert("1.0", self._t("transfer_warning_no_mods"))
        mod_text.configure(state="disabled")

        other_warnings = result.get("transferWarningMessages")
        if isinstance(other_warnings, list) and other_warnings:
            warning_frame = ttk.LabelFrame(body, text=self._t("transfer_warning_other_group"), padding=8)
            warning_frame.pack(fill="x", pady=(0, 8))
            warning_content = "\n\n".join(f"• {item}" for item in other_warnings)
            warning_height = min(14, max(4, warning_content.count("\n") + 1))
            warning_text = tk.Text(warning_frame, height=warning_height, wrap="word", borderwidth=0)
            warning_scrollbar = ttk.Scrollbar(warning_frame, orient="vertical", command=warning_text.yview)
            warning_text.configure(yscrollcommand=warning_scrollbar.set)
            warning_text.pack(side="left", fill="both", expand=True)
            warning_scrollbar.pack(side="right", fill="y")
            warning_text.insert("1.0", warning_content)
            warning_text.configure(state="disabled")

        dialog.update_idletasks()
        parent = self.winfo_toplevel()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - dialog.winfo_width()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - dialog.winfo_height()) // 2)
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()
        dialog.focus_set()
        ok_button.focus_set()
        self.wait_window(dialog)

    def _drain(self) -> None:
        """Process a bounded queue slice so log bursts cannot monopolize Tk."""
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
                msg = self.messages.get_nowait()
            except queue.Empty:
                break
            processed += 1
            kind = msg[0]
            if kind == "log":
                preview = gui_log_preview(msg[1])
                pending_logs.append((preview, msg[2]))
                pending_log_characters += len(preview) + 1
                continue
            flush_logs()
            if kind == "transfer_progress":
                _kind, current, total, label, unit = msg[:5]
                counter_info = msg[5] if len(msg) > 5 and isinstance(msg[5], dict) else None
                if counter_info and counter_info.get("position"):
                    self._last_step_position = counter_info["position"]
                counter_text = _format_profile_transfer_progress_counter(counter_info, self._t)
                self._set_transfer_progress(
                    current, total, f"{label} ({unit})", counter_text=counter_text,
                )
            elif kind == "root_mod_choice_request":
                _kind, info, event, response = msg
                try:
                    response.update(self._show_root_mod_choice_dialog(info))
                except Exception:
                    self._append_log(_tr_source("Root Injector choice dialog failed; the mod will be skipped."), "ERROR")
                    response.update({"action": "skip"})
                finally:
                    event.set()
            elif kind == "archive_preflight_request":
                _kind, plan, event, response = msg
                try:
                    from .archive_preflight_ui import show_archive_preflight_dialog
                    response["accepted"] = bool(show_archive_preflight_dialog(self, plan, self._t))
                except Exception as exc:
                    self._append_log(f"Archive file Installer preflight dialog failed: {exc}", logging.ERROR)
                    response["accepted"] = False
                finally:
                    event.set()
            elif kind == "fomod_enrichment_request":
                _kind, plan, event, response = msg
                try:
                    from .archive_preflight_ui import show_fomod_enrichment_dialog
                    response["decision"] = show_fomod_enrichment_dialog(self, plan, self._t)
                except Exception as exc:
                    self._append_log(f"FOMOD selection recovery dialog failed: {exc}", logging.ERROR)
                    response["decision"] = "cancel"
                finally:
                    event.set()
            elif kind == "mo2_fomod_plus_notice":
                _kind, diagnostics, event = msg
                try:
                    from .archive_preflight_ui import show_mo2_fomod_plus_notice
                    show_mo2_fomod_plus_notice(self, diagnostics, self._t)
                except Exception as exc:
                    self._append_log(f"MO2 FOMOD Plus notification failed: {exc}", logging.ERROR)
                finally:
                    event.set()
            elif kind == "scan_mo2_done":
                _kind, self.mo2_info = msg
                self.source_scan = {"manager": "mo2", "info": self.mo2_info}
                labels = []
                self.source_profiles = {}
                for profile in self.mo2_info["profiles"]:
                    label = f"{profile['name']} — {profile['activeModCount']} active / {profile['totalModCount']} listed"
                    labels.append(label)
                    self.source_profiles[label] = profile["name"]
                self.profile_combo["values"] = labels
                self.source_profile_var.set(labels[0] if labels else "")
                self.mo2_game_identity = None
                raw_game_name = str(self.mo2_info.get("gameDomain") or "").strip()
                if raw_game_name:
                    try:
                        self.mo2_game_identity = identity_from_mo2(raw_game_name)
                    except ValueError as game_error:
                        logging.getLogger(__name__).info(
                            "MO2 game identity will be validated again before transfer: %s", game_error
                        )
                # MO2 exposes one configured game per instance. Show the
                # detected game in the same top-level Game field, but keep it
                # read-only just like the MO2 source selection itself.
                game_label = (
                    self.mo2_game_identity.display_name
                    if self.mo2_game_identity is not None else raw_game_name
                )
                self.game_combo["values"] = [game_label] if game_label else []
                self.source_game_var.set(game_label)
                self.status_var.set(f"MO2 detected: {len(labels)} profiles, {self.mo2_info['modCount']} installed mods")
            elif kind == "scan_vortex_done":
                (_kind, self.source_state, self.source_snapshot, summary, read_method,
                 fingerprint, scanned_source_path) = msg
                self.source_scan = {
                    "manager": "vortex", "summary": summary, "read_method": read_method,
                    "fingerprint": fingerprint, "source_path": scanned_source_path,
                }
                self._populate_vortex_profiles(summary)
                self.status_var.set(f"Vortex detected: {len(summary['games'])} games, {len(summary['profiles'])} profiles")
            elif kind == "scan_done":
                self.worker_running = False
                self.source_scan_button.configure(state="normal")
                self.run_button.configure(state="normal")
            elif kind == "transfer_complete":
                _, result, log_dir = msg
                self.last_log_dir = Path(log_dir)
                raw_status = str(result.get("status", "completed"))
                status_key = {
                    "handoff_prepared": "transfer_status_handoff_prepared",
                    "created": "transfer_status_created",
                    "created_with_warnings": "transfer_status_created_with_warnings",
                }.get(raw_status)
                status_display = self._t(status_key) if status_key else raw_status.replace("_", " ").title()
                logged_warnings, logged_errors = _read_logged_transfer_issues(log_dir)
                has_logged_problems = bool(logged_warnings or logged_errors)
                if has_logged_problems:
                    if raw_status in {"created", "created_with_warnings"}:
                        status_display = self._t("transfer_status_created_with_warnings")
                    else:
                        status_display = self._t("transfer_status_completed_with_issues")
                self.status_var.set(status_display)
                # The worker already reports scan=0-50% and transfer=50-100%.
                # Do not replace that unified percentage with its separate
                # logical mod/data counters when the result reaches the UI.
                self._set_transfer_progress(
                    100, 100, self._t("progress_complete"),
                    counter_text=_format_profile_transfer_progress_counter(
                        {
                            "phase": "complete", "kind": "mods", "current": 0, "total": 0,
                            "backup_enabled": bool(result.get("preTransferBackup")),
                            "position": getattr(self, "_last_step_position", None),
                        },
                        self._t,
                    ),
                )
                self._append_log(_tr_source("TRANSFER COMPLETED"))
                self._append_log(json_pretty(result))
                self._append_vortex_cli_mod_download_pages(result)
                details: list[str] = []
                if "matchedMods" in result:
                    details.append(_tr_source("Matched mods: {count}", count=result.get("matchedMods", 0)))
                    details.append(_tr_source("Unmatched mods: {count}", count=len(result.get("unmatchedMods", []))))
                if "missingTargetMods" in result:
                    details.append(_tr_source("Missing target mods: {count}", count=len(result.get("missingTargetMods", []))))
                if "archiveCountExpected" in result:
                    details.append(_tr_source(
                        "Archives copied: {copied}/{expected}",
                        copied=result.get("archiveCountCopied", 0),
                        expected=result.get("archiveCountExpected", 0),
                    ))
                if result.get("manualVortexStepsRequired"):
                    if result.get("operation") == "direct_mo2_to_vortex":
                        details.append(self._t("transfer_direct_vortex_review_steps"))
                    else:
                        details.append(self._t("transfer_manual_vortex_steps"))
                if result.get("operation") in {"direct_mo2_to_vortex", "direct_mo2_to_vortex_leveldb"}:
                    details.extend([
                        _tr_source("Mods: {created} created / {reused} reused", created=result.get("modsCreated", 0), reused=result.get("modsReused", 0)),
                        _tr_source("Files: {copied} independent copies", copied=result.get("filesCopied", 0)),
                        _tr_source("File conflicts detected: {conflicts}; rules created: {rules}", conflicts=result.get("conflictingFilePaths", 0), rules=result.get("conflictRulesCreated", 0)),
                        _tr_source("Rollback backup: {path}", path=result.get("backupFolder", "")),
                    ])
                warning_status = (
                    str(result.get("transferStatus") or "").casefold() == "completed_with_warnings"
                    or raw_status.casefold() in {
                        "completed_with_warnings", "created_with_warnings",
                        "created_with_missing_mods", "handoff_prepared_with_missing_archives",
                    }
                    or has_logged_problems
                )
                launch_options = getattr(self, "_last_transfer_options", {})
                source_manager = str(launch_options.get("source_manager") or "").strip()
                target_manager = str(launch_options.get("target_manager") or "").strip()
                direction_label = (
                    f"{source_manager} → {target_manager}"
                    if source_manager and target_manager else None
                )
                completion_report = _format_profile_transfer_report(
                    result, log_dir, status_display, direction=direction_label,
                    information="\n\n".join(filter(None, (
                        no_effect_notice(log_dir, self._t("fomod_no_effect_notice")),
                        mod_tools_notice(log_dir, self._t("mm_tools_notice"))))),
                )
                if warning_status:
                    # Include warnings and errors that only exist in summary.log
                    # (e.g. Nexus GraphQL lookup warnings) in the detailed dialog.
                    details_result = dict(result)
                    details_result["transferStatus"] = "completed_with_warnings"
                    existing_detail_messages = details_result.get("transferWarningMessages") or []
                    if isinstance(existing_detail_messages, str):
                        detail_messages = [existing_detail_messages]
                    elif isinstance(existing_detail_messages, (list, tuple, set)):
                        detail_messages = [str(item) for item in existing_detail_messages]
                    else:
                        detail_messages = []
                    detail_messages.extend(f"WARNING: {item}" for item in logged_warnings)
                    detail_messages.extend(f"ERROR: {item}" for item in logged_errors)
                    details_result["transferWarningMessages"] = list(dict.fromkeys(
                        str(item).strip() for item in detail_messages if str(item).strip()
                    ))
                    self._show_transfer_warning_details(
                        details_result, log_dir, completion_report=completion_report,
                    )
                else:
                    messagebox.showinfo(
                        self._t("transfer_complete_title"), completion_report, parent=self,
                    )
                cross_platform_transfer = (
                    source_manager in {"MO2", "Vortex"}
                    and target_manager in {"MO2", "Vortex"}
                    and source_manager != target_manager
                )
                if _should_offer_target_manager_launch(source_manager, target_manager, result):
                    manager_label = _target_manager_launch_label(target_manager)
                    if self._show_centered_confirmation(
                        self._t("launch_manager_title"),
                        self._t("launch_manager_prompt").format(manager=manager_label),
                        self._t("launch_manager_yes"),
                        self._t("launch_manager_no"),
                    ):
                        try:
                            self._launch_target_manager(launch_options, result)
                        except (OSError, FileNotFoundError, ValueError, DirectVortexMigrationError) as exc:
                            self._append_log(_tr_source("Could not start target manager: {error}", error=exc), logging.ERROR)
                            messagebox.showerror(self._t("transfer_launch_error_title"), str(exc), parent=self)
                elif cross_platform_transfer and target_manager == "Vortex":
                    self._append_log(_tr_source("Vortex launch confirmation was skipped because this was not a completed profile transfer (for example, only a handoff package was prepared)."))
            elif kind == "transfer_cancelled":
                _, restored, backup_path, rollback_error = msg
                if rollback_error:
                    status_text = _tr_source("Cancelled, but the previous destination backup could not be restored safely. Keep this backup for recovery: {path} — {error}").format(
                        path=backup_path or "(unknown)", error=rollback_error,
                    )
                    self._set_transfer_progress(0, 100, status_text, counter_text=_tr_source("Rollback failed"))
                    self._append_log(status_text, logging.ERROR)
                elif restored:
                    status_text = _tr_source("Cancelled — previous destination backup restored successfully.")
                    self._set_transfer_progress(100, 100, status_text, counter_text=_tr_source("Rollback complete"))
                    self._append_log(status_text, logging.WARNING)
                else:
                    status_text = _tr_source("Cancelled before destination changes; no rollback was needed.")
                    self.progress_bar.set_idle(status_text)
                    self.status_var.set(status_text)
                    self._append_log(status_text, logging.WARNING)
            elif kind == "transfer_error":
                self.status_var.set(self._t("transfer_failed"))
                self.progress_bar.set_idle(self.status_var.get())
                self._append_log("ERROR: " + msg[1], logging.ERROR)
                handled, _closed = close_manager_from_guard_error(
                    self, self._t, msg[1], status_var=self.status_var,
                )
                if not handled:
                    messagebox.showerror(self._t("transfer_error"), msg[1])
            elif kind == "transfer_worker_done":
                self.worker_running = False
                self.run_button.configure(state="normal")
                self.source_scan_button.configure(state="normal")
                self.cancel_button.configure(state="disabled")
                self._cancel_event = None
        flush_logs()
        # Return to Tk between slices; drain backlogs promptly, poll normally
        # when idle. No queued messages are discarded or reordered.
        self.after(10 if not self.messages.empty() else 120, self._drain)

    def _append_logs(self, entries: list[tuple[str, int | str | None]]) -> None:
        """Append consecutive lines in severity groups with one scroll update."""
        if not entries:
            return
        try:
            follow_tail = float(self.log_text.yview()[1]) >= 0.98
        except (tk.TclError, ValueError, TypeError, AttributeError):
            follow_tail = True
        self.log_text.configure(state="normal")
        current_tag: str | None = None
        current_lines: list[str] = []

        def flush_group() -> None:
            if current_lines:
                self.log_text.insert("end", "\n".join(current_lines) + "\n", current_tag or ())
                current_lines.clear()

        for line, level in entries:
            if isinstance(level, str):
                tag = level if level in {"ERROR", "WARNING"} else None
            else:
                tag = "ERROR" if level and level >= logging.ERROR else "WARNING" if level and level >= logging.WARNING else None
            if current_lines and tag != current_tag:
                flush_group()
            current_tag = tag
            current_lines.append(line)
        flush_group()
        if follow_tail:
            self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _append_log(self, line: str, level: int | str | None = None) -> None:
        self._append_logs([(line, level)])

    def _append_vortex_cli_mod_download_pages(self, result: dict[str, Any]) -> None:
        """Show Vortex CLI-imported mod names as clickable download-page links."""
        if result.get("operation") != "direct_mo2_to_vortex":
            return
        report = result.get("report") if isinstance(result.get("report"), dict) else {}
        pages = report.get("modDownloadPages") if isinstance(report.get("modDownloadPages"), list) else []
        if not pages:
            return

        self.log_text.configure(state="normal")
        self.log_text.insert("end", "\n" + _tr_source("VORTEX CLI – Mods in the destination profile / download pages:") + "\n")
        link_counter = int(getattr(self, "_mod_download_link_counter", 0))
        for item in pages:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("modKey") or _tr_source("Unknown mod")).strip()
            url = item.get("url")
            self.log_text.insert("end", "  • ")
            if isinstance(url, str) and url.startswith(("https://", "http://")):
                link_counter += 1
                tag = f"MVTB_MOD_DOWNLOAD_LINK_{link_counter}"
                self.log_text.tag_configure(tag, foreground="#2563eb", underline=True)
                self.log_text.tag_bind(
                    tag, "<Button-1>",
                    lambda _event, target=url: self._open_mod_download_page(target),
                )
                self.log_text.tag_bind(
                    tag, "<Enter>", lambda _event: self.log_text.configure(cursor="hand2"),
                )
                self.log_text.tag_bind(
                    tag, "<Leave>", lambda _event: self.log_text.configure(cursor="xterm"),
                )
                self.log_text.insert("end", name, (tag,))
            else:
                self.log_text.insert("end", _tr_source('{__mvtb_0} — kein verifizierter Download-Link in den Quelldaten vorhanden', __mvtb_0=name))
            self.log_text.insert("end", "\n")
        self._mod_download_link_counter = link_counter
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _open_mod_download_page(self, url: str) -> None:
        try:
            opened = webbrowser.open_new_tab(url)
            if not opened:
                self._append_log(_tr_source('Downloadseite konnte nicht im Browser geöffnet werden: {__mvtb_0}', __mvtb_0=url), logging.WARNING)
        except Exception as exc:
            self._append_log(_tr_source('Downloadseite konnte nicht geöffnet werden: {__mvtb_0}', __mvtb_0=exc), logging.WARNING)

def _safe_folder(value: str) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._") or "Transferred_Profile"


def json_pretty(value: Any) -> str:
    import json
    return json.dumps(value, ensure_ascii=False, indent=2)
