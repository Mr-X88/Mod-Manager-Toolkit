"""MO2 -> Vortex migration through two selectable storage methods.

The CLI route stages mod files and asks Vortex.exe to apply a JSON state merge.
The route reads and writes the Vortex state.v2 LevelDB directly using
plyvel-next, with a separate rollback backup and a read-after-write check.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import csv
import hashlib
from copy import deepcopy
import io
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .version import APP_VERSION, app_display_name
from .worker_runtime import OperationCancelled
from .game_identity import normalize_game_domain
from .bundle import inspect_bundle, read_bundle_contents
from .vortex_files import (
    VortexStateFile, discover_vortex_state_file, load_vortex_state,
    resolve_vortex_user_data_folder, _safe_vortex_file_overrides,
)
from .vortex_leveldb import (
    VortexLevelDB, VortexLevelDBError, copy_leveldb_snapshot,
    load_vortex_leveldb_state, write_vortex_leveldb_patch, write_vortex_leveldb_cleanup,
)
from .transfer import resolve_mo2_instance, _safe_profile_name, _resolve_mo2_download_directory
from .mo2_instance import mo2_instance_paths
from .profile_data import (profile_data_metadata, write_profile_payload_to_vortex,
                           selected_loot_userlist_member, load_selected_loot_userlist_document,
                           loot_import_issue_message)
from .requirement_resolver import resolve_profile_requirement_edges
from .mod_order import (
    build_vortex_rule_graph, build_vortex_rule_graphs, find_vortex_rule_cycles,
    graph_has_path, vortex_rule_file_scope, vortex_rule_graph_edge,
    vortex_rule_reference_id,
)
from .privacy import sanitize_collection_value, sanitize_diagnostic_value
from .root_injector import is_root_mod, mo2_relative_to_vortex
from .source_metadata import has_positive_nexus_id, is_nexus_url, normalize_source_kind
from .selection import apply_manifest_selection, mod_status_selected, normalize_selection, source_manifest_is_trusted_active_only
from .mod_matching import ModMatchingContext, strip_mod_name_version_suffix_fields
from .versioning import version_key


class DirectVortexMigrationError(RuntimeError):
    """Raised when the direct Vortex migration cannot be performed safely."""


def ensure_vortex_profile_management_enabled(state: dict[str, Any]) -> None:
    """Reject direct profile creation when Vortex profile management is disabled.

    This check is deliberately separate from the database writer so the GUI can
    run it before creating a backup or exporting/staging any source data.
    """
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    interface = settings.get("interface") if isinstance(settings.get("interface"), dict) else {}
    if interface.get("profilesVisible") is not True:
        raise DirectVortexMigrationError(
            "Vortex Profile Management is disabled. Open Vortex > Settings > Interface, "
            "enable 'Enable Profile Management' under Advanced, close Vortex completely, "
            "and retry the transfer. No profile can be created while this option is disabled."
        )


def vortex_profile_management_enabled(state: dict[str, Any]) -> bool:
    """Return the persisted Vortex Profile Management setting."""
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    interface = settings.get("interface") if isinstance(settings.get("interface"), dict) else {}
    return interface.get("profilesVisible") is True


def enable_vortex_profile_management(
    target_user_data: str | Path,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> bool:
    """Enable Vortex Profile Management directly in state.v2 and verify it.

    Only the single ``settings###interface###profilesVisible`` value is changed.
    Vortex must be fully closed before calling this function. The caller is
    responsible for obtaining explicit user approval before invoking it.

    Returns True when the setting changed, or False when it was already enabled.
    """
    state = load_vortex_leveldb_state(target_user_data, logger, db_factory=db_factory)
    if vortex_profile_management_enabled(state):
        logger.info("Vortex Profile Management is already enabled; no setting change needed")
        return False

    logger.info("Enabling Vortex Profile Management after explicit user approval")
    written = write_vortex_leveldb_patch(
        target_user_data,
        {"settings": {"interface": {"profilesVisible": True}}},
        logger,
        db_factory=db_factory,
    )
    if written != 1:
        raise DirectVortexMigrationError(
            "Could not enable Vortex Profile Management: the expected single setting was not written."
        )

    verified_state = load_vortex_leveldb_state(target_user_data, logger, db_factory=db_factory)
    if not vortex_profile_management_enabled(verified_state):
        raise DirectVortexMigrationError(
            "Vortex Profile Management was written to state.v2, but the setting could not be verified. "
            "No profile transfer was started."
        )
    ensure_vortex_profile_management_enabled(verified_state)
    logger.info("Vortex Profile Management successfully enabled and verified in state.v2")
    return True


_GAME_ALIASES = {
    "skyrimspecialedition": "skyrimse",
    "skyrimse": "skyrimse",
    "skyrim special edition": "skyrimse",
    "skyrimvr": "skyrimvr",
    "skyrim vr": "skyrimvr",
    "skyrim": "skyrim",
    "skyrim le": "skyrim",
    "skyrimle": "skyrim",
    "skyrim legendary edition": "skyrim",
    "the elder scrolls v: skyrim": "skyrim",
    "the elder scrolls v skyrim": "skyrim",
    "skyrim special edition": "skyrimse",
    "the elder scrolls v: skyrim special edition": "skyrimse",
    "the elder scrolls v skyrim special edition": "skyrimse",
    "the elder scrolls v: skyrim vr": "skyrimvr",
    "fallout4": "fallout4",
    "fallout 4": "fallout4",
    "fallout4vr": "fallout4vr",
    "falloutvr": "fallout4vr",
    "fallout 4 vr": "fallout4vr",
    "fallout 4 virtual reality": "fallout4vr",
    "falloutnv": "falloutnv",
    "fallout nv": "falloutnv",
    "new vegas": "falloutnv",
    "newvegas_ru": "falloutnv",
    "tale of two wastelands": "falloutnv",
    "taleoftwowastelands": "falloutnv",
    "ttw": "falloutnv",
    "newvegas": "falloutnv",
    "fallout new vegas": "falloutnv",
    "fallout3": "fallout3",
    "fallout 3": "fallout3",
    "oblivion": "oblivion",
    "the elder scrolls iv: oblivion": "oblivion",
    "morrowind": "morrowind",
    "the elder scrolls iii: morrowind": "morrowind",
    "starfield": "starfield",
    "cyberpunk2077": "cyberpunk2077",
    "cyberpunk 2077": "cyberpunk2077",
    "enderal": "enderal",
    "enderal special edition": "enderal",
    "enderal_se": "enderal",
    "dragonage": "dragonage",
    "dragon age: origins": "dragonage",
    "dragon age origins": "dragonage",
    "darkestdungeon": "darkestdungeon",
    "darkest dungeon": "darkestdungeon",
    "darksouls": "darksouls",
    "dark souls": "darksouls",
    "divinityoriginalsin2": "divinityoriginalsin2",
    "divinity: original sin 2": "divinityoriginalsin2",
    "kerbalspaceprogram": "kerbalspaceprogram",
    "kerbal space program": "kerbalspaceprogram",
    "kingdomcomedeliverance": "kingdomcomedeliverance",
    "kingdom come: deliverance": "kingdomcomedeliverance",
    "kingdom come deliverance": "kingdomcomedeliverance",
    "mountandblade2bannerlord": "mountandblade2bannerlord",
    "mount & blade ii: bannerlord": "mountandblade2bannerlord",
    "mount and blade ii bannerlord": "mountandblade2bannerlord",
    "nomanssky": "nomanssky",
    "no man's sky": "nomanssky",
    "no mans sky": "nomanssky",
    "stardewvalley": "stardewvalley",
    "stardew valley": "stardewvalley",
    "witcher3": "witcher3",
    "the witcher 3: wild hunt": "witcher3",
    "the witcher 3": "witcher3",
    "valheim": "valheim",
    "teso": "teso",
    "the elder scrolls online": "teso",
}

def _canonical_game_id(value: Any) -> str:
    text = str(value or "").strip().casefold()
    return _GAME_ALIASES.get(text, text)

def _resolve_vortex_game_id(state: dict[str, Any], requested: str, manifest_game: str) -> str:
    requested_canonical = _canonical_game_id(requested)
    manifest_canonical = _canonical_game_id(manifest_game)
    if manifest_game and requested_canonical != manifest_canonical:
        raise DirectVortexMigrationError(
            f"The selected Vortex game '{requested}' does not match the MO2 profile game '{manifest_game}'."
        )
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    candidates: set[str] = set()
    mods = persistent.get("mods")
    if isinstance(mods, dict):
        candidates.update(str(key) for key in mods)
    profiles = persistent.get("profiles")
    if isinstance(profiles, dict):
        for key, value in profiles.items():
            if isinstance(value, dict) and value.get("gameId"):
                candidates.add(str(value["gameId"]))
            elif isinstance(value, dict) and str(key).casefold() == requested_canonical:
                candidates.add(str(key))
    mod_settings = settings.get("mods") if isinstance(settings.get("mods"), dict) else {}
    install_paths = mod_settings.get("installPath")
    if isinstance(install_paths, dict):
        candidates.update(str(key) for key in install_paths)
    game_mode = settings.get("gameMode") if isinstance(settings.get("gameMode"), dict) else {}
    current = game_mode.get("current")
    if current:
        candidates.add(str(current))
    matching = sorted((item for item in candidates if _canonical_game_id(item) == requested_canonical),
                      key=lambda item: (item.casefold() != str(current or "").casefold(), item.casefold()))
    if len(matching) == 1:
        return matching[0]
    if len(matching) > 1:
        # Prefer the active game if it belongs to this alias group.
        if current and str(current) in matching:
            return str(current)
        raise DirectVortexMigrationError(
            f"Vortex has multiple internal game IDs for '{requested}': {', '.join(matching)}. "
            "Select the exact Vortex game ID in the target field."
        )
    # No existing state entry yet: use a known internal id for well-known game aliases.
    if requested_canonical == "skyrimse":
        return "skyrimse"
    if requested_canonical == "falloutnv":
        return "falloutnv"
    return requested.strip()


def _extract_executable_path(value: Any) -> Path | None:
    """Extract an executable path from Windows registry strings.

    Uninstall entries commonly append command-line switches or a display-icon
    index, e.g. ``"C:\\Program Files\\...\\Uninstall Vortex.exe" /S`` or
    ``C:\\Program Files\\...\\Vortex.exe,0``.
    """
    text = str(value or "").strip()
    if not text:
        return None
    quoted = re.search(r'(?i)"([^"\r\n]+?\.exe)"', text)
    unquoted = re.search(r'(?i)([^"\r\n]*?\.exe)(?=,\d|\s|$)', text) if not quoted else None
    raw = (quoted.group(1) if quoted else unquoted.group(1)).strip() if (quoted or unquoted) else ""
    if not raw:
        return None
    return Path(os.path.expandvars(raw))


def _registry_vortex_executable_candidates(registry_module: Any = None) -> list[Path]:
    """Read Vortex install locations from Windows App Paths and uninstall keys.

    The optional module argument keeps the registry reader unit-testable on
    non-Windows development hosts.
    """
    if registry_module is None:
        if os.name != "nt":
            return []
        try:
            import winreg as registry_module  # type: ignore[no-redef]
        except ImportError:
            return []

    candidates: list[Path] = []
    hives = [
        getattr(registry_module, "HKEY_CURRENT_USER", None),
        getattr(registry_module, "HKEY_LOCAL_MACHINE", None),
    ]
    hives = [hive for hive in hives if hive is not None]
    key_read = getattr(registry_module, "KEY_READ", 0x20019)
    views = [0]
    for view_name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        view = getattr(registry_module, view_name, 0)
        if view and view not in views:
            views.append(view)

    def add_registry_value(value: Any, *, directory_allowed: bool = False) -> None:
        path = _extract_executable_path(value)
        if path is None:
            raw = str(value or "").strip().strip('"')
            if directory_allowed and raw:
                path = Path(os.path.expandvars(raw)) / "Vortex.exe"
        if path is None:
            return
        candidates.append(path)
        if path.name.casefold() in {"uninstall vortex.exe", "unins000.exe"}:
            candidates.append(path.parent / "Vortex.exe")

    # App Paths provides an explicit executable path when Vortex registered it.
    for hive in hives:
        for view in views:
            access = key_read | view
            try:
                key = registry_module.OpenKey(
                    hive, r"Software\Microsoft\Windows\CurrentVersion\App Paths\Vortex.exe", 0, access
                )
                try:
                    value, _kind = registry_module.QueryValueEx(key, "")
                    add_registry_value(value)
                finally:
                    registry_module.CloseKey(key)
            except OSError:
                pass

    # The uninstall registration also exposes custom install locations that
    # are not covered by the usual Program Files defaults.
    uninstall_root = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive in hives:
        for view in views:
            access = key_read | view
            try:
                root_key = registry_module.OpenKey(hive, uninstall_root, 0, access)
            except OSError:
                continue
            try:
                index = 0
                while True:
                    try:
                        subkey_name = registry_module.EnumKey(root_key, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        subkey = registry_module.OpenKey(root_key, subkey_name, 0, access)
                    except OSError:
                        continue
                    try:
                        try:
                            display_name, _kind = registry_module.QueryValueEx(subkey, "DisplayName")
                        except OSError:
                            continue
                        if "vortex" not in str(display_name).casefold():
                            continue
                        for field_name in ("InstallLocation", "DisplayIcon", "UninstallString"):
                            try:
                                value, _kind = registry_module.QueryValueEx(subkey, field_name)
                            except OSError:
                                continue
                            add_registry_value(value, directory_allowed=(field_name == "InstallLocation"))
                    finally:
                        registry_module.CloseKey(subkey)
            finally:
                registry_module.CloseKey(root_key)

    return candidates


def _looks_like_vortex_executable(candidate: Path) -> bool:
    """Accept canonical Vortex.exe paths and manually renamed Electron executables.

    Vortex installations can have a renamed executable (for example ``Vortex2 OG.exe``).
    The GUI file picker already allows selecting any .exe, so validate a renamed file by
    the adjacent Electron application resources instead of rejecting its basename.
    Keep the canonical Vortex.exe behavior for portable/test installations.
    """
    try:
        if not candidate.is_file():
            return False
        if candidate.name.casefold() == "vortex.exe":
            return True
        if candidate.suffix.casefold() != ".exe":
            return False
        resources = candidate.parent / "resources"
        return (resources / "app.asar").is_file() or (resources / "app.asar.unpacked").is_dir()
    except (OSError, RuntimeError):
        return False


def discover_vortex_executable(
    explicit_path: str | Path | None = None,
    *,
    registry_module: Any = None,
) -> Path:
    """Find Vortex from an explicit executable, Windows install records or common locations."""
    if explicit_path:
        candidate = Path(explicit_path).expanduser().resolve()
        if _looks_like_vortex_executable(candidate):
            return candidate
        raise FileNotFoundError(
            f"The selected file does not look like a Vortex executable: {candidate}. "
            "A renamed executable is accepted when its Vortex installation contains resources\\app.asar."
        )

    candidates: list[Path] = []
    for env_name in ("VORTEX_EXE", "VORTEX_EXECUTABLE"):
        value = os.environ.get(env_name)
        if value:
            candidates.append(Path(value).expanduser())

    for env_name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if not base:
            continue
        root = Path(base)
        candidates.extend([
            root / "Black Tree Gaming Ltd" / "Vortex" / "Vortex.exe",
            root / "Programs" / "Black Tree Gaming Ltd" / "Vortex" / "Vortex.exe",
            root / "Programs" / "Vortex" / "Vortex.exe",
            root / "Vortex" / "Vortex.exe",
        ])

    # Prefer registered custom paths over broad fallback globs.
    candidates.extend(_registry_vortex_executable_candidates(registry_module))

    local = os.environ.get("LOCALAPPDATA")
    if local:
        for pattern in ("Programs/*/Vortex.exe", "Programs/*/Vortex/Vortex.exe",
                        "Programs/Black Tree Gaming Ltd/*/Vortex.exe"):
            try:
                candidates.extend(Path(local).glob(pattern))
            except OSError:
                continue

    seen: set[str] = set()
    for candidate in candidates:
        try:
            normalized = candidate.expanduser().resolve()
            key = os.path.normcase(str(normalized))
            if key in seen:
                continue
            seen.add(key)
            if _looks_like_vortex_executable(normalized):
                return normalized
        except (OSError, RuntimeError):
            continue

    checked = [str(path) for path in candidates[:8]]
    details = " Checked standard install locations and Windows App Paths/uninstall records."
    if checked:
        details += " First checked paths: " + "; ".join(checked)
    raise FileNotFoundError(
        "Vortex.exe could not be located automatically. For direct MO2 → Vortex migration, "
        "Vortex.exe is required even when 'Launch Vortex after transfer' is disabled, because "
        "the migration uses Vortex's own --help, --merge and --get commands. "
        "Use the Browse button next to the Vortex.exe field and select the actual Vortex.exe file."
        + details
    )


_MANAGER_PROCESS_NAMES = {
    "vortex.exe": "Vortex",
    "modorganizer.exe": "MO2",
    "modorganizer2.exe": "MO2",
    "modorganizerportable.exe": "MO2",
    "modorganizer2portable.exe": "MO2",
}


@dataclass(frozen=True)
class DirectVortexPreflight:
    """Validated Vortex backup and state, gathered before transfer work begins."""

    target_root: Path
    snapshot: VortexStateFile
    state: dict[str, Any]
    backup_mtime_ns: int


def find_running_mod_manager_processes(
    runner: Callable[..., Any] = subprocess.run,
    *,
    platform_name: str | None = None,
) -> list[tuple[str, int]]:
    """Return manager process labels and PIDs; fail closed when Windows cannot be queried."""
    if (platform_name or os.name) != "nt":
        return []
    try:
        result = runner(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if getattr(result, "returncode", 1) != 0:
            raise DirectVortexMigrationError(
                "Windows could not query running mod-manager processes. Retry the check."
            )
        processes: list[tuple[str, int]] = []
        for row in csv.reader(io.StringIO(str(getattr(result, "stdout", "") or ""))):
            if not row:
                continue
            label = _MANAGER_PROCESS_NAMES.get(row[0].strip().strip('"').casefold())
            if label:
                try:
                    pid = int(row[1].replace(",", "").strip())
                except (IndexError, ValueError):
                    pid = 0
                item = (label, pid)
                if item not in processes:
                    processes.append(item)

        # tasklist can omit processes from another elevation/session on some
        # Windows configurations. Cross-check with CIM before declaring closed.
        if not processes:
            powershell = (
                "$names = @('Vortex.exe','ModOrganizer.exe','ModOrganizer2.exe',"
                "'ModOrganizerPortable.exe','ModOrganizer2Portable.exe'); "
                "Get-CimInstance Win32_Process | Where-Object { $names -contains $_.Name } "
                "| ForEach-Object { Write-Output ($_.Name + '|' + $_.ProcessId) }"
            )
            ps_result = runner(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", powershell],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
                check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if getattr(ps_result, "returncode", 1) == 0:
                for raw_line in str(getattr(ps_result, "stdout", "") or "").splitlines():
                    parts = raw_line.strip().split("|", 1)
                    label = _MANAGER_PROCESS_NAMES.get(parts[0].strip().casefold()) if parts else None
                    if not label:
                        continue
                    try:
                        pid = int(parts[1].strip()) if len(parts) > 1 else 0
                    except ValueError:
                        pid = 0
                    item = (label, pid)
                    if item not in processes:
                        processes.append(item)
        return processes
    except DirectVortexMigrationError:
        raise
    except (OSError, UnicodeError, csv.Error, subprocess.SubprocessError) as exc:
        raise DirectVortexMigrationError(
            "Could not query running mod-manager processes. Retry the check."
        ) from exc


def find_running_mod_managers(
    runner: Callable[..., Any] = subprocess.run,
    *,
    platform_name: str | None = None,
) -> list[str]:
    """Return unique Vortex/MO2 process labels."""
    found: list[str] = []
    for label, _pid in find_running_mod_manager_processes(runner, platform_name=platform_name):
        if label not in found:
            found.append(label)
    return found


def _post_windows_close_to_pids(pids: set[int], logger: logging.Logger | None = None) -> int:
    """Send WM_CLOSE to all top-level windows owned by the selected process IDs."""
    if os.name != "nt" or not pids:
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_windows = user32.EnumWindows
        enum_windows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
        enum_windows.restype = wintypes.BOOL
        get_window_pid = user32.GetWindowThreadProcessId
        get_window_pid.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        get_window_pid.restype = wintypes.DWORD
        post_message = user32.PostMessageW
        post_message.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        post_message.restype = wintypes.BOOL

        posted: list[int] = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def visit(hwnd: int, _lparam: int) -> bool:
            owner = wintypes.DWORD()
            get_window_pid(hwnd, ctypes.byref(owner))
            if int(owner.value) in pids and post_message(hwnd, 0x0010, 0, 0):  # WM_CLOSE
                posted.append(int(hwnd))
            return True

        callback = callback_type(visit)
        enum_windows(callback, 0)
        if logger:
            logger.info("Sent graceful WM_CLOSE to %d top-level window(s) across %d manager process(es)",
                        len(posted), len(pids))
        return len(posted)
    except Exception:
        if logger:
            logger.exception("Could not send graceful WM_CLOSE to running mod managers")
        return 0


def close_running_mod_managers(
    *,
    runner: Callable[..., Any] = subprocess.run,
    platform_name: str | None = None,
    manager_names: Iterable[str] | None = None,
    timeout: float = 25.0,
    poll_interval: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    pump: Callable[[], None] | None = None,
) -> list[str]:
    """Request a graceful close and return manager names that remain running.

    This deliberately never terminates or kills a process. Apps such as Vortex
    may intercept WM_CLOSE and remain in the system tray; those are reported to
    the user so they can choose Exit/Quit from the tray menu.
    """
    if (platform_name or os.name) != "nt":
        return []
    allowed = {str(name).strip().casefold() for name in manager_names or () if str(name).strip()}

    def selected(items: list[tuple[str, int]]) -> list[tuple[str, int]]:
        return [item for item in items if not allowed or item[0].casefold() in allowed]

    initial = selected(find_running_mod_manager_processes(runner, platform_name=platform_name))
    if not initial:
        return []
    pids = {pid for _label, pid in initial if pid > 0}
    labels_without_pid = {label for label, pid in initial if pid <= 0}
    if pids:
        _post_windows_close_to_pids(pids)
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        remaining = selected(find_running_mod_manager_processes(runner, platform_name=platform_name))
        if not remaining:
            return []
        if pump is not None:
            try:
                pump()
            except Exception:
                pass
        if time.monotonic() >= deadline:
            break
        sleep(max(0.05, min(float(poll_interval), deadline - time.monotonic())))
    return sorted({label for label, _pid in remaining} | labels_without_pid)


def ensure_mod_managers_closed(
    runner: Callable[..., Any] = subprocess.run,
    *,
    platform_name: str | None = None,
    manager_names: Iterable[str] | None = None,
) -> None:
    """Stop the workflow with a manager-specific message when a required app is open."""
    running = find_running_mod_managers(runner, platform_name=platform_name)
    if manager_names is not None:
        allowed = {str(name).strip().casefold() for name in manager_names if str(name).strip()}
        running = [name for name in running if name.casefold() in allowed]
    if len(running) == 1:
        name = running[0]
        raise DirectVortexMigrationError(
            f"{name} is still open. Close {name} completely, including background processes, and retry."
        )
    if running:
        raise DirectVortexMigrationError(
            ", ".join(running) + " are still open. Close the listed mod managers completely, "
            "including background processes, and retry."
        )


def clear_stale_vortex_leveldb_lock(
    target_user_data: str | Path,
    logger: logging.Logger | None = None,
    *,
    runner: Callable[..., Any] = subprocess.run,
    platform_name: str | None = None,
) -> bool:
    """Remove Vortex's stale LevelDB LOCK file only after proving Vortex is closed.

    Vortex documents a startup failure saying that Vortex is already running
    when ``%APPDATA%\\Vortex\\state.v2\\LOCK`` has been left behind after an
    abnormal shutdown. The file is a runtime lock, not persistent profile
    content. Never remove it while any Vortex process is present.
    """
    if (platform_name or os.name) != "nt":
        return False

    db_dir = Path(target_user_data).expanduser().resolve() / "state.v2"
    if not db_dir.is_dir():
        return False

    # Be case-insensitive because Vortex/LevelDB builds may vary in filename
    # casing, while Windows itself is normally case-insensitive.
    lock_candidates = [
        item for item in db_dir.iterdir()
        if item.name.casefold() == "lock" and item.is_file() and not item.is_symlink()
    ]

    # One full tasklist/CIM process enumeration is sufficient here. The old
    # implementation queried once before looking for LOCK and again for every
    # candidate; on a normal scan this needlessly launched PowerShell multiple
    # times. Check immediately before lock handling. If Vortex starts after
    # this check, Windows' open-file sharing lock prevents unlink and the
    # sharing-violation handler below fails closed.
    running = find_running_mod_managers(runner, platform_name=platform_name or os.name)
    if "Vortex" in running:
        raise DirectVortexMigrationError(
            "Vortex is still running. Its state.v2\\LOCK file was left untouched. "
            "Close Vortex completely (including background processes) and retry."
        )

    if not lock_candidates:
        return False

    removed = False
    for lock_path in lock_candidates:
        try:
            lock_path.unlink()
            removed = True
            if logger:
                logger.info(
                    "Removed stale Vortex LevelDB lock file after confirming no Vortex process is running: %s",
                    lock_path,
                )
        except FileNotFoundError:
            continue
        except OSError as exc:
            # Windows reports ERROR_SHARING_VIOLATION (WinError 32) when a
            # process still has the LevelDB lock open.  Process-name detection
            # can miss background/helper processes, so make the required user
            # action explicit instead of presenting this as a generic unlink error.
            if getattr(exc, "winerror", None) == 32 or getattr(exc, "errno", None) in {13, 16, 26, 32}:
                raise DirectVortexMigrationError(
                    "Vortex is still open or another process is using its database. "
                    "Close Vortex completely (including background processes) before refreshing the profile list. "
                    f"The state.v2\\LOCK file ({lock_path}) is still in use and was not deleted. "
                    "No database data was modified."
                ) from exc
            raise DirectVortexMigrationError(
                f"Could not remove Vortex's stale state.v2\\LOCK file ({lock_path}): {exc}. "
                "Close Vortex completely and retry. The LOCK file and database were left untouched."
            ) from exc
    return removed


def create_bridge_vortex_cli_merge_preflight(
    target_user_data: str | Path,
    snapshot_directory: str | Path,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
    vortex_executable: str | Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> DirectVortexPreflight | None:
    """Create a fresh, complete JSON merge base from closed Vortex state.v2.

    The user-facing .mvtbackup and this JSON merge base serve different
    purposes. The former is the restorable manager backup; this file is the
    complete, read-only LevelDB export required by Vortex ``--merge`` and by
    the fresh pre-transfer Vortex JSON backup. A stale/manual JSON snapshot is
    never accepted as a substitute for this current database export.
    """
    target_root = resolve_vortex_user_data_folder(target_user_data)
    db_dir = target_root / "state.v2"
    if db_dir.is_file():
        try:
            state = read_vortex_state_via_cli(
                target_root, logger, executable=vortex_executable, runner=runner,
            )
        except (DirectVortexMigrationError, OSError) as exc:
            logger.error(
                "Could not export current DuckDB-backed Vortex state through the native CLI; "
                "no older JSON backup will be substituted: %s", exc,
            )
            return None
        read_stats = {"source": "Vortex --get persistent/settings", "format": "duckdb-file"}
        output_root = Path(snapshot_directory).expanduser().resolve()
        output_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        snapshot_path = output_root / f"Vortex_CLI_Merge_Base_{stamp}.json"
        temporary_path = snapshot_path.with_suffix(".json.tmp")
        try:
            with temporary_path.open("w", encoding="utf-8", newline="") as handle:
                json.dump(state, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, snapshot_path)
            stat_result = snapshot_path.stat()
            snapshot = VortexStateFile(
                path=snapshot_path, root=target_root, kind="bridge-generated-vortex-cli-json",
                modified_at=datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc), age_seconds=0.0,
            )
            verified_state = load_vortex_state(snapshot, logger)
            if not isinstance(verified_state.get("persistent"), dict) or not isinstance(verified_state.get("settings"), dict):
                raise DirectVortexMigrationError("The Vortex CLI export failed full-state JSON verification.")
        except Exception:
            temporary_path.unlink(missing_ok=True)
            snapshot_path.unlink(missing_ok=True)
            raise
        logger.info(
            "Created read-only Vortex state.v2 snapshot using Vortex CLI: database=%s format=duckdb-file snapshot=%s",
            db_dir, snapshot_path,
        )
        return DirectVortexPreflight(
            target_root=target_root, snapshot=snapshot, state=verified_state,
            backup_mtime_ns=stat_result.st_mtime_ns,
        )
    if not db_dir.is_dir():
        logger.error("No Vortex state.v2 database is available for a fresh pre-transfer backup; no older JSON snapshot will be substituted")
        return None
    logger.info("Vortex state.v2 selected for read/write: path=%s format=leveldb-directory", db_dir)
    if db_factory is None and os.environ.get("MVTB_PLYVEL_NEXT_AVAILABLE") == "0":
        logger.error(
            "Fresh Vortex LevelDB export is unavailable because plyvel-next is not installed; "
            "the transfer will stop before modifying Vortex rather than use an older JSON snapshot"
        )
        return None

    # state.v2 must be opened only after a fresh process check has confirmed
    # that Vortex is closed. The helper removes only an orphaned LOCK marker.
    clear_stale_vortex_leveldb_lock(target_root, logger)
    read_stats: dict[str, Any] = {}
    try:
        # Do not open Vortex's live LevelDB in place for this export. A private
        # snapshot is copied table-first and CURRENT-last, then opened read-only.
        # This avoids observing a partially published manifest and avoids
        # creating a second writer/LOCK on the live Vortex database.
        with tempfile.TemporaryDirectory(prefix="mvtb-vortex-state-") as temporary_root:
            snapshot_db_dir = Path(temporary_root) / "state.v2"
            copy_info = copy_leveldb_snapshot(db_dir, snapshot_db_dir)
            with VortexLevelDB(
                snapshot_db_dir, db_factory=db_factory, logger=logger, read_only=True,
            ) as database:
                # Preserve all root hives for --merge, then explicitly re-read
                # the two state branches required for Bridge verification.
                state = database.read_full_state()
                full_stats = dict(database.last_read_stats)
                persistent_prefix_state = database.read_prefix("persistent###")
                persistent_stats = dict(database.last_read_stats)
                settings_prefix_state = database.read_prefix("settings###")
                settings_stats = dict(database.last_read_stats)
            read_stats = {
                "copy": copy_info,
                "full": full_stats,
                "persistent_prefix": persistent_stats,
                "settings_prefix": settings_stats,
            }
            persistent_prefix = persistent_prefix_state.get("persistent")
            settings_prefix = settings_prefix_state.get("settings")
    except (VortexLevelDBError, OSError, UnicodeError) as exc:
        logger.error(
            "Could not export a complete fresh Vortex state.v2 snapshot for backup/merge; "
            "the transfer must stop before any destination changes: %s", exc,
        )
        return None

    if not isinstance(state, dict):
        state = {}
    if isinstance(persistent_prefix, dict):
        state["persistent"] = persistent_prefix
    if isinstance(settings_prefix, dict):
        state["settings"] = settings_prefix

    persistent = state.get("persistent")
    settings = state.get("settings")
    # Vortex does not necessarily persist a persistent.mods subtree until it
    # has at least one manager-owned mod record. A clean/empty Vortex install
    # can therefore legitimately have profiles and settings but no mods keys
    # in LevelDB. The JSON merge base still needs the branch to exist so the
    # subsequent merge can add the MO2-imported records. Synthesize only this
    # missing empty container; never replace a present non-dictionary value.
    synthesized_empty_mods = False
    if isinstance(persistent, dict) and "mods" not in persistent:
        persistent["mods"] = {}
        synthesized_empty_mods = True
    if (not isinstance(persistent, dict)
            or not isinstance(persistent.get("mods"), dict)
            or not isinstance(persistent.get("profiles"), dict)
            or not isinstance(settings, dict)):
        read_stats["state_shape"] = {
            "persistent_keys": sorted(persistent.keys()) if isinstance(persistent, dict) else [],
            "mods_is_dict": isinstance(persistent.get("mods"), dict) if isinstance(persistent, dict) else False,
            "profiles_is_dict": isinstance(persistent.get("profiles"), dict) if isinstance(persistent, dict) else False,
            "settings_is_dict": isinstance(settings, dict),
            "synthesized_empty_mods": synthesized_empty_mods,
        }
        logger.warning(
            "Automatic Vortex CLI merge-base export was rejected: state.v2 snapshot diagnostics="
            "%s; persistent.profiles and settings must be readable dictionaries, and a present "
            "persistent.mods value must be a dictionary. Missing persistent.mods is valid for an "
            "empty Vortex mod catalog and is synthesized as {}. No state was written.",
            json.dumps(read_stats, ensure_ascii=False, default=str, separators=(",", ":"))[:3000],
        )
        return None
    read_stats["state_shape"] = {
        "persistent_keys": sorted(persistent.keys()),
        "mods_count": len(persistent["mods"]),
        "profiles_count": len(persistent["profiles"]),
        "settings_keys_count": len(settings),
        "synthesized_empty_mods": synthesized_empty_mods,
    }
    state["persistent"] = persistent
    logger.info(
        "Created a read-only Vortex state.v2 export source: rows=%s root_hives=%s "
        "persistent_prefix_rows=%s settings_prefix_rows=%s copied_files=%s",
        (read_stats.get("full") or {}).get("row_count"),
        (read_stats.get("full") or {}).get("key_roots"),
        (read_stats.get("persistent_prefix") or {}).get("row_count"),
        (read_stats.get("settings_prefix") or {}).get("row_count"),
        (read_stats.get("copy") or {}).get("copied_files"),
    )

    output_root = Path(snapshot_directory).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    snapshot_path = output_root / f"Vortex_CLI_Merge_Base_{stamp}.json"
    temporary_path = snapshot_path.with_suffix(".json.tmp")
    try:
        with temporary_path.open("w", encoding="utf-8", newline="") as handle:
            json.dump(state, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, snapshot_path)
        # Re-open the completed file through the same state parser used by the
        # merge path; never pass an unverified or truncated export to Vortex.
        stat_result = snapshot_path.stat()
        snapshot = VortexStateFile(
            path=snapshot_path,
            root=target_root,
            kind="bridge-generated-leveldb-json",
            modified_at=datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc),
            age_seconds=0.0,
        )
        verified_state = load_vortex_state(snapshot, logger)
        if (not isinstance(verified_state.get("persistent", {}).get("profiles"), dict)
                or not isinstance(verified_state.get("settings"), dict)):
            raise DirectVortexMigrationError(
                "The automatically exported Vortex merge base failed its full-state verification."
            )
    except Exception:
        temporary_path.unlink(missing_ok=True)
        snapshot_path.unlink(missing_ok=True)
        raise

    logger.info(
        "Created and verified a complete Bridge JSON merge base from closed Vortex state.v2: %s "
        "(games=%d profiles=%d)",
        snapshot_path,
        len(verified_state.get("persistent", {}).get("mods", {})),
        len(verified_state.get("persistent", {}).get("profiles", {})),
    )
    return DirectVortexPreflight(
        target_root=target_root,
        snapshot=snapshot,
        state=verified_state,
        backup_mtime_ns=stat_result.st_mtime_ns,
    )


def persist_vortex_state_backups(
    preflight: DirectVortexPreflight,
    logger: logging.Logger,
    *,
    bridge_backup_directory: str | Path | None = None,
) -> dict[str, str]:
    """Save one freshly-read full Vortex state JSON in both expected backup locations.

    ``manual.json`` is the filename used by Vortex's full state-backup area.
    Existing manual backups are preserved under a timestamped name before the
    new, verified pre-transfer snapshot replaces that pointer.
    """
    if not isinstance(preflight, DirectVortexPreflight):
        raise DirectVortexMigrationError("A fresh Bridge-generated Vortex state snapshot is required for backup.")
    if preflight.snapshot.kind not in {"bridge-generated-leveldb-json", "bridge-generated-vortex-cli-json"}:
        raise DirectVortexMigrationError(
            "The Vortex-native backup must be generated from the current state.v2 database; "
            "a previously selected JSON backup is not sufficient."
        )
    source = Path(preflight.snapshot.path).expanduser().resolve()
    if not source.is_file() or source.stat().st_mtime_ns != preflight.backup_mtime_ns:
        raise DirectVortexMigrationError("The fresh Vortex state snapshot changed or disappeared before backup creation.")
    state = load_vortex_state(preflight.snapshot, logger)
    if (not isinstance(state.get("persistent"), dict)
            or not isinstance(state.get("persistent", {}).get("mods"), dict)
            or not isinstance(state.get("persistent", {}).get("profiles"), dict)
            or not isinstance(state.get("settings"), dict)):
        raise DirectVortexMigrationError(
            "The fresh Vortex state snapshot is incomplete; no transfer was started and no backup was replaced."
        )

    from .backup_manager import default_backup_directory
    bridge_root = Path(bridge_backup_directory or default_backup_directory()).expanduser().resolve()
    vortex_root = preflight.target_root.expanduser().resolve() / "temp" / "state_backups_full"
    bridge_root.mkdir(parents=True, exist_ok=True)
    vortex_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    bridge_path = bridge_root / f"Vortex_Backup_{stamp}.json"
    vortex_timestamped_path = vortex_root / f"Mod_Manager_Toolkit_{stamp}.json"
    manual_path = vortex_root / "manual.json"

    def atomic_copy(src: Path, destination: Path) -> None:
        temporary = destination.with_name(destination.name + ".mvtb-tmp")
        try:
            with src.open("rb") as source_handle, temporary.open("wb") as target_handle:
                shutil.copyfileobj(source_handle, target_handle, length=1024 * 1024)
                target_handle.flush()
                os.fsync(target_handle.fileno())
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

    def verify_json(path: Path) -> None:
        with path.open("r", encoding="utf-8-sig") as handle:
            value = json.load(handle)
        if (not isinstance(value, dict)
                or not isinstance(value.get("persistent"), dict)
                or not isinstance(value.get("persistent", {}).get("profiles"), dict)
                or not isinstance(value.get("persistent", {}).get("mods"), dict)
                or not isinstance(value.get("settings"), dict)):
            raise DirectVortexMigrationError(f"Vortex backup JSON failed full-state validation: {path}")

    def file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    atomic_copy(source, bridge_path)
    verify_json(bridge_path)
    atomic_copy(bridge_path, vortex_timestamped_path)
    verify_json(vortex_timestamped_path)

    preserved_manual: Path | None = None
    if manual_path.is_file():
        preserved_manual = vortex_root / f"manual_previous_{stamp}.json"
        # Preserve the previous file byte-for-byte, even if it is already
        # malformed. A backup routine must never delete or silently discard a
        # user's existing recovery file just because it cannot parse it.
        atomic_copy(manual_path, preserved_manual)
        if (manual_path.stat().st_size != preserved_manual.stat().st_size
                or file_sha256(manual_path) != file_sha256(preserved_manual)):
            raise DirectVortexMigrationError(
                "The previous Vortex manual backup could not be preserved byte-for-byte; "
                "the existing manual.json was left untouched."
            )
        logger.info("Preserved the previous Vortex manual full-state backup: %s", preserved_manual)

    try:
        atomic_copy(bridge_path, manual_path)
        verify_json(manual_path)
    except Exception:
        # If validation of the replacement fails, restore the previous file
        # instead of deleting a user backup. Atomic replacement ensures readers
        # never see a partially written manual.json.
        if preserved_manual is not None and preserved_manual.is_file():
            atomic_copy(preserved_manual, manual_path)
        else:
            manual_path.unlink(missing_ok=True)
        raise

    logger.info(
        "Created and verified fresh Vortex full-state backups in both locations: "
        "Bridge=%s; Vortex backup folder=%s; Vortex manual.json=%s",
        bridge_path, vortex_timestamped_path, manual_path,
    )
    return {
        "bridge": str(bridge_path),
        "vortex_timestamped": str(vortex_timestamped_path),
        "vortex_manual": str(manual_path),
    }


def validate_manual_vortex_backup(
    target_user_data: str | Path,
    logger: logging.Logger | None = None,
    *,
    max_snapshot_age_hours: float = 24.0,
    vortex_executable: str | Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> DirectVortexPreflight:
    """Validate a recent full-state Vortex JSON snapshot before any transfer work.

    The bridge's own .mvtbackup archive protects the live Vortex database and
    staging/download roots. The direct --merge operation additionally needs a
    readable full-state JSON snapshot as its merge base; the newest valid
    manual/startup/hourly full snapshot is accepted.
    """
    target_root = resolve_vortex_user_data_folder(target_user_data)
    if not target_root.is_dir():
        raise DirectVortexMigrationError(f"Vortex user-data folder does not exist: {target_root}")
    db_dir = target_root / "state.v2"
    if db_dir.is_file():
        # File-backed Vortex builds (DuckDB) cannot be opened through Plyvel.
        # Export the current state via Vortex itself and use that complete fresh
        # JSON as the CLI merge base. Never substitute an older manual snapshot.
        from .backup_manager import default_backup_directory
        preflight = create_bridge_vortex_cli_merge_preflight(
            target_root, default_backup_directory(), logger or logging.getLogger(__name__),
            vortex_executable=vortex_executable, runner=runner,
        )
        if preflight is None:
            raise DirectVortexMigrationError(
                f"The file-backed Vortex database could not be exported through the native CLI: {db_dir}. "
                "No older JSON backup will be substituted and no database was changed."
            )
        return preflight
    if not db_dir.is_dir():
        raise DirectVortexMigrationError(f"Vortex state.v2 database was not found: {db_dir}")

    try:
        snapshot = discover_vortex_state_file(vortex_dir=target_root, logger=logger)
    except (OSError, RuntimeError, ValueError) as exc:
        raise DirectVortexMigrationError(
            "A readable full-state Vortex JSON snapshot is required as the --merge base. "
            "The automatic .mvtbackup is a separate restorable manager backup and cannot be used as the JSON merge base. "
            "This installation could not create a complete JSON snapshot from state.v2 automatically. "
            "Create a full backup in Vortex via Home > Settings > Workarounds > Create backup and retry. "
            f"Details: {exc}"
        ) from exc
    if snapshot.kind != "full-json-backup":
        raise DirectVortexMigrationError(
            "The selected Vortex JSON file is not a full-state backup. Create one in Vortex via "
            "Home > Settings > Workarounds > Create backup."
        )
    if snapshot.age_seconds > max_snapshot_age_hours * 3600:
        raise DirectVortexMigrationError(
            f"The newest Vortex full-state JSON snapshot is {snapshot.age_seconds / 3600:.1f} hours old. "
            "Create a fresh backup via Home > Settings > Workarounds > Create backup, "
            "close Vortex again, and retry the transfer."
        )
    state = load_vortex_state(snapshot, logger or logging.getLogger(__name__))
    if not isinstance(state.get("persistent"), dict) or not isinstance(state.get("settings"), dict):
        raise DirectVortexMigrationError(
            "The selected Vortex full backup is missing persistent/settings state sections. "
            "Create a new backup using Home > Settings > Workarounds > Create backup."
        )
    if logger:
        logger.info("Early Vortex full-state snapshot check passed: %s (kind=%s age_hours=%.2f)",
                    snapshot.path, snapshot.kind, snapshot.age_seconds / 3600.0)
    return DirectVortexPreflight(
        target_root=target_root,
        snapshot=snapshot,
        state=state,
        backup_mtime_ns=snapshot.path.stat().st_mtime_ns,
    )


def _is_vortex_running(runner: Callable[..., Any]) -> bool:
    """Backward-compatible Vortex-only running check used by callers/tests."""
    return "Vortex" in find_running_mod_managers(runner, platform_name="nt")


def _extract_bundle_members(bundle_path: Path) -> dict[str, bytes]:
    """Read verified non-manifest bundle members for profile-local payload restore."""
    _manifest, members = read_bundle_contents(bundle_path)
    return members


def _extract_manifest(bundle_path: Path, logger: logging.Logger) -> dict[str, Any]:
    inspect_bundle(bundle_path, logger=logger)
    manifest, _members = read_bundle_contents(bundle_path)
    if not isinstance(manifest, dict):
        raise ValueError("The MO2 export bundle does not contain a valid manifest object.")
    return manifest


def _profile_feature_values(profile: dict[str, Any]) -> dict[str, Any]:
    """Return the canonical Vortex IProfile.features mapping.

    Current Vortex stores profile features at the root of IProfile. Historical
    Bridge payloads may contain values.features; it is accepted only as a
    read-only compatibility fallback and is never emitted in new records.
    """
    if not isinstance(profile, dict):
        return {}
    features = profile.get("features")
    if isinstance(features, dict):
        return features
    values = profile.get("values")
    legacy = values.get("features") if isinstance(values, dict) else None
    return legacy if isinstance(legacy, dict) else {}


def _set_profile_feature(profile: dict[str, Any], feature_name: str, enabled: bool) -> None:
    """Set a profile feature at the current Vortex IProfile root path."""
    features = profile.get("features")
    if not isinstance(features, dict):
        features = {}
        profile["features"] = features
    features[feature_name] = bool(enabled)
    # Remove the obsolete Bridge-only shape so it cannot survive a rewrite.
    values = profile.get("values")
    if isinstance(values, dict):
        values.pop("features", None)
        if not values:
            profile.pop("values", None)


def _find_game_profiles(state: dict[str, Any], game_id: str) -> dict[str, dict[str, Any]]:
    """Return profiles for a game, accepting Vortex's common ID aliases/layouts."""
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    raw = persistent.get("profiles")
    result: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return result

    wanted_game = _canonical_game_id(game_id)
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        profile_game = value.get("gameId") or value.get("game_id")
        if profile_game:
            if _canonical_game_id(profile_game) == wanted_game:
                result[str(value.get("id") or key)] = value
            continue

        # Some historical / grouped state layouts put the game ID one level
        # above the profile records instead of repeating it in each record.
        if _canonical_game_id(key) == wanted_game:
            for nested_key, profile in value.items():
                if isinstance(profile, dict):
                    result[str(profile.get("id") or nested_key)] = profile
            continue

        # Also accept an extra wrapper level used by some scanner snapshots.
        nested = next((nested_value for nested_key, nested_value in value.items()
                       if _canonical_game_id(nested_key) == wanted_game
                       and isinstance(nested_value, dict)), None)
        if isinstance(nested, dict):
            for nested_key, profile in nested.items():
                if isinstance(profile, dict):
                    result[str(profile.get("id") or nested_key)] = profile
    return result


def find_vortex_profile_by_name(state: dict[str, Any], game_id: str, profile_name: str) -> tuple[str, dict[str, Any]] | None:
    """Return the existing profile ID and record for a case-insensitive name match."""
    wanted = str(profile_name or "").strip().casefold()
    if not wanted:
        return None
    for profile_id, profile in _find_game_profiles(state, game_id).items():
        if str(profile.get("name") or "").strip().casefold() == wanted:
            return profile_id, profile
    return None


def _enabled_mod_state_keys(mod_state: Any) -> set[str]:
    """Return only explicitly enabled Vortex mod keys from a modState mapping."""
    if not isinstance(mod_state, dict):
        return set()
    enabled: set[str] = set()
    for raw_key, raw_state in mod_state.items():
        key = str(raw_key or "").strip()
        if not key:
            continue
        if raw_state is True:
            enabled.add(key)
        elif isinstance(raw_state, dict) and raw_state.get("enabled") is True:
            enabled.add(key)
    return enabled


def _profile_member_mod_state_keys(mod_state: Any) -> set[str]:
    """Return every mod key in the prepared profile, regardless of activation.

    Dependency relationships describe the profile's membership graph. They must
    remain present even when the user chose not to import the source activation
    flags and the target profile's modState entries are therefore disabled.
    """
    if not isinstance(mod_state, dict):
        return set()
    return {str(key).strip() for key in mod_state if str(key or "").strip()}


def _parse_mo2_enabled_plugin_names(payload: bytes | str, game_domain: str) -> set[str]:
    """Read the selected MO2 profile's enabled plugin list in its game format.

    Gamebryo games (including Skyrim SE) write one active plugin name per line;
    Starfield uses Creation-style ``*`` markers where unmarked entries are
    inactive. MO2's format is not interchangeable with Vortex's plugins.txt.
    """
    if isinstance(payload, bytes):
        text = payload.decode("utf-8-sig", errors="replace")
    else:
        text = str(payload or "").lstrip("\ufeff")
    domain = str(game_domain or "").strip().casefold()
    marker_format = domain in {"starfield", "starfieldsteam", "starfieldepic"}
    enabled: set[str] = set()
    seen: dict[str, bool] = {}
    for line_number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        marker = line[0] if line[0] in {"*", "-"} else ""
        name = line[1:].strip() if marker else line
        if not name.casefold().endswith((".esp", ".esm", ".esl")):
            continue
        is_enabled = (marker == "*") if marker_format else marker != "-"
        key = name.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        previous = seen.get(key)
        if previous is not None and previous != is_enabled:
            raise ValueError(f"MO2 plugins.txt contains contradictory entries for {name!r} (line {line_number})")
        seen[key] = is_enabled
        if is_enabled:
            enabled.add(name)
    return enabled


def _path_relation(staging_path: Path, protected_root: Path) -> str | None:
    """Return whether staging is inside or contains a protected path."""
    try:
        staging_path.relative_to(protected_root)
        return "inside"
    except ValueError:
        pass
    try:
        protected_root.relative_to(staging_path)
        return "contains"
    except ValueError:
        return None


def _recent_vortex_roots_for_staging(
    staging_path: Path, user_data_root: str | Path | None, logger: logging.Logger | None = None,
) -> list[Path]:
    """Read this --user-data instance's recent logs for other app roots checking this staging path.

    Vortex writes per-instance logs under its ``--user-data`` root. The global
    ``%APPDATA%\\Vortex`` bootstrap log is deliberately not consulted because it
    can contain starts from multiple independent user-data instances.
    """
    if user_data_root in (None, ""):
        return []
    user_root = Path(user_data_root).expanduser()
    log_paths = [user_root / "vortex.log"] + [user_root / f"vortex{i}.log" for i in range(1, 5)]
    now_utc = datetime.now(tz=timezone.utc)
    cutoff = now_utc.timestamp() - (30 * 24 * 60 * 60)
    staging_key = os.path.normcase(str(staging_path.resolve())).casefold()
    found: dict[str, Path] = {}
    marker = "[checking staging folder] "
    for log_path in log_paths:
        try:
            if not log_path.is_file():
                continue
            # Stream line by line: a previous invalid-type warning loop generated
            # a >200 MB log. Do not load an entire Vortex log into memory and do not
            # truncate the beginning, because the staging-root check is usually near
            # process startup while the log may grow much later.
            with log_path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    marker_index = line.find(marker)
                    if marker_index < 0:
                        continue
                    timestamp_text = line[:line.find(" ")] if " " in line else ""
                    try:
                        timestamp = datetime.fromisoformat(timestamp_text.replace("Z", "+00:00")).timestamp()
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if timestamp < cutoff:
                        continue
                    payload_text = line[marker_index + len(marker):].strip()
                    try:
                        payload = json.loads(payload_text)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    logged_staging = payload.get("stagingPath")
                    logged_vortex_root = payload.get("vortexPath")
                    if not isinstance(logged_staging, str) or not logged_staging.strip():
                        continue
                    if not isinstance(logged_vortex_root, str) or not logged_vortex_root.strip():
                        continue
                    try:
                        logged_staging_key = os.path.normcase(str(Path(logged_staging).expanduser().resolve())).casefold()
                        logged_root = Path(logged_vortex_root).expanduser().resolve()
                    except (OSError, RuntimeError, ValueError):
                        continue
                    if logged_staging_key != staging_key or not logged_root.is_dir():
                        continue
                    found[os.path.normcase(str(logged_root)).casefold()] = logged_root
        except OSError as exc:
            if logger is not None:
                logger.warning("Could not inspect per-instance Vortex log %s for previous staging roots: %s", log_path, exc)
            continue
    return list(found.values())


def _validate_staging_folder_outside_vortex_installation(
    staging_root: str | Path, vortex_executable: str | Path, logger: logging.Logger | None = None,
    *, game_directory: str | Path | None = None, vortex_user_data: str | Path | None = None,
) -> Path:
    """Reject staging paths that overlap any known Vortex app or managed game folder.

    In addition to the selected executable's parent folder, inspect the logs inside
    the selected --user-data instance. The same user-data can be opened by a second
    Vortex installation, and that other installation may consider this staging path
    invalid even when it is outside the currently selected executable's directory.
    The global AppData bootstrap log is intentionally not used.
    """
    staging_path = Path(staging_root).expanduser().resolve()
    executable_path = Path(vortex_executable).expanduser().resolve()
    install_root = executable_path.parent

    unsafe_location: tuple[str, Path, str] | None = None
    app_relation = _path_relation(staging_path, install_root)
    if app_relation:
        unsafe_location = ("Vortex application", install_root, app_relation)

    for recent_root in _recent_vortex_roots_for_staging(staging_path, vortex_user_data, logger):
        same_as_selected = os.path.normcase(str(recent_root)).casefold() == os.path.normcase(str(install_root)).casefold()
        other_relation = _path_relation(staging_path, recent_root)
        if not same_as_selected and other_relation and unsafe_location is None:
            unsafe_location = ("another Vortex application recently used with this --user-data profile", recent_root, other_relation)
            break

    if game_directory not in (None, ""):
        try:
            game_root = Path(game_directory).expanduser().resolve()
            game_relation = _path_relation(staging_path, game_root)
        except (OSError, RuntimeError, ValueError):
            game_root = None
            game_relation = None
        if game_root is not None and game_relation and unsafe_location is None:
            unsafe_location = ("managed game", game_root, game_relation)

    if unsafe_location is not None:
        label, protected_root, direction = unsafe_location
        relationship = "inside" if direction == "inside" else "an ancestor containing"
        raise DirectVortexMigrationError(
            f"The configured Vortex staging folder is {relationship} the {label} directory: {staging_path}. "
            "Vortex requires staging to be separate from both its application and game directories. "
            "The selected --user-data profile's recent vortex.log history shows this installation relationship. "
            "Use one Vortex installation for this user-data profile, or move staging outside every Vortex "
            "application and the managed game directory before transferring. "
            f"Protected directory: {protected_root}. A sibling path such as "
            r"Vortex Data\InstanceN\<game-id>\mods is suitable. Keep the staging folder on the same "
            "drive as the game; it should also share a drive with the MO2 source when hardlinks are used. "
            "No mod files or Vortex database records have been changed."
        )
    if logger is not None:
        logger.info(
            "Validated Vortex staging folder against the selected and recent per-instance Vortex application roots: staging=%s application=%s game=%s user_data=%s",
            staging_path, install_root, str(game_directory or "not supplied"), str(vortex_user_data or "not supplied"),
        )
    return staging_path


def _resolve_staging_folder(state: dict[str, Any], target_root: Path, game_id: str) -> Path:
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    mods_settings = settings.get("mods") if isinstance(settings.get("mods"), dict) else {}
    install_paths = mods_settings.get("installPath")
    raw_path: Any = None
    if isinstance(install_paths, dict):
        raw_path = install_paths.get(game_id)
        if raw_path is None:
            raw_path = next((v for k, v in install_paths.items()
                             if str(k).casefold() == game_id.casefold()), None)
    if isinstance(raw_path, dict):
        raw_path = raw_path.get("path") or raw_path.get("value")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raw_path = "{USERDATA}/{GAME}/mods"

    username = (os.environ.get("USERNAME") or os.environ.get("USER") or Path.home().name).strip()
    replacements = {
        "{USERDATA}": str(target_root),
        "{USERNAME}": username,
        "{GAME}": game_id,
    }
    resolved = raw_path
    for token, value in replacements.items():
        resolved = re.sub(re.escape(token), lambda _match, replacement=value: replacement,
                          resolved, flags=re.IGNORECASE)
    resolved = resolved.replace("\\", os.sep).replace("/", os.sep)
    candidate = Path(os.path.expandvars(resolved)).expanduser()
    if not candidate.is_absolute():
        candidate = target_root / candidate
    return candidate.resolve()


def _filesystem_device_for_path(path: str | Path) -> int | None:
    """Return the device id of a path or its nearest existing directory.

    Vortex staging folders may not exist yet during preflight. Looking upward
    lets us compare the destination volume without creating the staging tree.
    On Windows, st_dev distinguishes volumes for hard-link eligibility.
    """
    candidate = Path(path).expanduser()
    while True:
        try:
            info = candidate.stat()
            if stat.S_ISDIR(info.st_mode):
                return int(info.st_dev)
        except OSError:
            pass
        parent = candidate.parent
        if parent == candidate:
            return None
        candidate = parent


def _paths_share_filesystem(source: str | Path, destination: str | Path) -> bool:
    """Whether files below source can be hard-linked into destination."""
    source_device = _filesystem_device_for_path(source)
    destination_device = _filesystem_device_for_path(destination)
    return source_device is not None and destination_device is not None and source_device == destination_device


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    # Windows junctions/reparse points must not be traversed during a link/copy pass.
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def _stat_is_reparse_or_symlink(info: os.stat_result) -> bool:
    """Detect symlinks and Windows junction/reparse points from one lstat result."""
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def _iter_mod_files(source_mod: Path, logger: logging.Logger) -> tuple[list[tuple[Path, str, int]], int, int]:
    """Inventory regular mod files with scandir and one metadata read per entry.

    DirEntry avoids the extra path/stat round trips made by os.walk + Path.lstat
    and lets the copy stage reuse each file's size without stat'ing it again.
    Reparse points are excluded before their contents can be traversed.
    """
    root = Path(source_mod)
    files: list[tuple[Path, str, int]] = []
    skipped_links = 0
    skipped_hidden = 0
    pending = [root]
    while pending:
        current_path = pending.pop()
        try:
            with os.scandir(current_path) as iterator:
                entries = list(iterator)
        except OSError as exc:
            logger.warning("Could not scan mod directory; leaving its contents unstaged: %s (%s)", current_path, exc)
            continue
        for entry in entries:
            candidate = current_path / entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                skipped_links += 1
                logger.warning("Skipping unreadable mod entry during Vortex staging: %s (%s)", candidate, exc)
                continue
            if _stat_is_reparse_or_symlink(info):
                skipped_links += 1
                kind = "directory" if stat.S_ISDIR(info.st_mode) else "file"
                logger.warning("Skipping MO2 symbolic-link/junction %s during Vortex staging: %s", kind, candidate)
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append(candidate)
                continue
            if not stat.S_ISREG(info.st_mode):
                logger.warning("Skipping non-regular mod entry during Vortex staging: %s", candidate)
                continue
            filename = entry.name
            if filename.casefold() == "meta.ini":
                continue  # MO2-only metadata must never be deployed into the game.
            if filename.casefold().endswith(".mohidden"):
                skipped_hidden += 1
                logger.info("Excluding MO2 hidden file from Vortex staging: %s", candidate)
                continue
            relative = candidate.relative_to(root).as_posix()
            files.append((candidate, relative, int(info.st_size)))
    files.sort(key=lambda item: item[1].casefold())
    return files, skipped_links, skipped_hidden


def _copy_or_link_mod(source_mod: Path, target_temp: Path, use_hardlinks: bool,
                      logger: logging.Logger, root_injector: bool = False,
                      has_root_folder: bool = False,
                      file_inventory: tuple[list[tuple[Path, str, int]], int, int] | None = None,
                      progress_callback: Callable[[int, int, str, str], None] | None = None,
                      cancel_check: Callable[[], None] | None = None) -> dict[str, int]:
    files, skipped_links, skipped_hidden = file_inventory or _iter_mod_files(source_mod, logger)
    copied = linked = bytes_total = 0
    total_payload_bytes = max(1, sum(size for _path, _relative, size in files))
    copied_payload_bytes = 0
    for source_file, relative, size in files:
        if cancel_check is not None:
            cancel_check()
        if root_injector:
            relative = mo2_relative_to_vortex(relative, has_root_folder)
            if not relative:
                continue
        destination = target_temp.joinpath(*relative.split("/"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        made_link = False
        if use_hardlinks:
            try:
                os.link(source_file, destination)
                linked += 1
                made_link = True
            except OSError as exc:
                logger.debug("Hardlink unavailable; copy fallback for %s: %s", source_file, exc)
        if not made_link:
            with source_file.open("rb") as source_stream, destination.open("wb") as destination_stream:
                while True:
                    if cancel_check is not None:
                        cancel_check()
                    chunk = source_stream.read(1024 * 1024)
                    if not chunk:
                        break
                    destination_stream.write(chunk)
                    copied_payload_bytes += len(chunk)
                    if progress_callback is not None:
                        progress_callback(
                            min(copied_payload_bytes, total_payload_bytes), total_payload_bytes,
                            f"Staging Vortex mod file: {source_file.name}", "mod_file_copy",
                        )
            shutil.copystat(source_file, destination)
            copied += 1
        else:
            copied_payload_bytes += int(size)
            if progress_callback is not None:
                progress_callback(
                    min(copied_payload_bytes, total_payload_bytes), total_payload_bytes,
                    f"Linking Vortex mod file: {source_file.name}", "mod_file_copy",
                )
        bytes_total += size
    return {
        "filesLinked": linked,
        "filesCopied": copied,
        "bytes": bytes_total,
        "skippedLinks": skipped_links,
        "skippedMoHidden": skipped_hidden,
    }


def _ensure_vortex_category_path(
    raw_category: Any,
    category_catalog: dict[str, Any],
    created_categories: dict[str, Any],
    logger: logging.Logger,
    reused_categories: set[str] | None = None,
) -> str | None:
    """Find or create native Vortex category entries for a source hierarchy.

    Vortex category records use ``{name, order, parentCategory}`` and are
    stored under ``persistent.categories[gameId]``. Source-manager category
    ids are never copied into the target game.
    """
    if not isinstance(raw_category, dict):
        return None
    raw_path = raw_category.get("path")
    if isinstance(raw_path, list) and raw_path:
        path = [item for item in raw_path if isinstance(item, dict) and str(item.get("name") or "").strip()]
    elif str(raw_category.get("name") or "").strip():
        parent_name = raw_category.get("parentName")
        path = ([{"name": str(parent_name)}] if parent_name else []) + [raw_category]
    else:
        return None
    if not path:
        return None

    parent_id: str | None = None
    for category_item in path:
        name = str(category_item.get("name") or "").strip()
        if not name or "###" in name:
            logger.warning("Skipping unsupported Vortex category name: %r", name)
            return None
        existing_id = next((str(key) for key, value in category_catalog.items()
                            if isinstance(value, dict)
                            and str(value.get("name") or value.get("label") or "").strip().casefold() == name.casefold()
                            and (str(value.get("parentCategory")) if value.get("parentCategory") not in (None, "") else None) == parent_id), None)
        if existing_id is None:
            index = 1
            while f"mvtb_{index}" in category_catalog:
                index += 1
            new_id = f"mvtb_{index}"
            sibling_orders = [
                value.get("order", 0) for value in category_catalog.values()
                if isinstance(value, dict)
                and (str(value.get("parentCategory")) if value.get("parentCategory") not in (None, "") else None) == parent_id
                and isinstance(value.get("order", 0), (int, float))
            ]
            order = (max(sibling_orders) + 1) if sibling_orders else 0
            new_record: dict[str, Any] = {"name": name, "order": order}
            if parent_id is not None:
                new_record["parentCategory"] = parent_id
            category_catalog[new_id] = new_record
            created_categories[new_id] = deepcopy(new_record)
            existing_id = new_id
            logger.info("Created native Vortex category: id=%s name=%s parent=%s", new_id, name, parent_id or "<root>")
        else:
            if reused_categories is not None:
                reused_categories.add(existing_id)
            logger.debug("Reusing native Vortex category: id=%s name=%s parent=%s", existing_id, name, parent_id or "<root>")
        parent_id = existing_id
    return parent_id


def _record_with_target_categories(record: dict[str, Any], mapped_categories: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a record whose category records carry target-manager IDs."""
    if not mapped_categories:
        return record
    updated = deepcopy(record)
    updated["categories"] = deepcopy(mapped_categories)
    return updated


def _record_with_target_category(record: dict[str, Any], target_category_id: str | None) -> dict[str, Any]:
    """Compatibility wrapper for one category."""
    if not target_category_id:
        return record
    categories = record.get("categories") if isinstance(record.get("categories"), list) else []
    original = deepcopy(categories[0]) if categories and isinstance(categories[0], dict) else {}
    original["id"] = target_category_id
    return _record_with_target_categories(record, [original])


def _vortex_source_metadata(record: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return preserved Vortex attributes/download metadata from a neutral record."""
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    raw_attributes = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    raw_download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
    return {**metadata, **raw_attributes}, raw_download


def _mod_download_page_url(
    record: dict[str, Any], game_domain: str,
    transfer_selection: dict[str, Any] | None = None,
) -> str | None:
    """Resolve a source page using only selected source/identifier metadata."""
    selection = normalize_selection(transfer_selection)
    identifiers_selected = bool(selection.get("identifiers", True))
    source_selected = bool(selection.get("source", True))
    if not identifiers_selected and not source_selected:
        return None
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    source = record.get("source") if isinstance(record.get("source"), dict) else {}
    metadata, download = _vortex_source_metadata(record)
    mod_id = None
    if identifiers_selected:
        mod_id = (identifiers.get("nexusModId") or metadata.get("modId"))
    download_info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    download_meta = download_info.get("meta") if isinstance(download_info.get("meta"), dict) else {}
    download_details = download_meta.get("details") if isinstance(download_meta.get("details"), dict) else {}
    if identifiers_selected:
        mod_id = mod_id or download_details.get("modId") or download_meta.get("modId")

    raw_url = None
    if source_selected:
        raw_url = (source.get("url") or metadata.get("url") or metadata.get("homepage")
                   or download_meta.get("url") or download_meta.get("homepage"))
    safe_url = sanitize_collection_value(raw_url, key="url") if isinstance(raw_url, str) else None
    if source_selected:
        source_kind = normalize_source_kind(
            source.get("kind") or source.get("name") or metadata.get("source"),
            safe_url, mod_id,
            custom_url=bool(source.get("hasCustomURL") or metadata.get("hasCustomURL")),
        )
    else:
        # When only IDs are selected, the page can be formed from a real Nexus
        # mod ID and canonical game domain, but no unselected source metadata is
        # consulted to decide the provider.
        source_kind = "nexus" if has_positive_nexus_id(mod_id) else "unknown"
    if isinstance(safe_url, str) and safe_url.strip():
        try:
            parsed = urlsplit(safe_url.strip())
            if parsed.scheme.casefold() in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
                if is_nexus_url(safe_url):
                    path = parsed.path.rstrip("/")
                    if not re.search(r"/mods/\d+(?:/|$)", path, flags=re.IGNORECASE):
                        path = ""
                    if not path and has_positive_nexus_id(mod_id):
                        slug = str(game_domain or "").strip()
                        if re.fullmatch(r"[A-Za-z0-9_-]+", slug):
                            path = f"/{slug}/mods/{int(mod_id)}"
                    if path:
                        query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                                 if key.casefold() != "tab"]
                        query.append(("tab", "files"))
                        return urlunsplit(("https", parsed.netloc, path, urlencode(query), ""))
                else:
                    # Non-Nexus sources are linked only when an actual HTTP(S) URL
                    # was present in the source record; no guessed site is created.
                    return urlunsplit((parsed.scheme.casefold(), parsed.netloc, parsed.path, parsed.query, ""))
        except (TypeError, ValueError):
            pass

    if source_kind != "website" and has_positive_nexus_id(mod_id):
        slug = str(game_domain or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]+", slug):
            return f"https://www.nexusmods.com/{slug}/mods/{int(mod_id)}?tab=files"
    return None


def _build_mod_download_page_entries(
    ordered_entries: list[dict[str, Any]], records_by_ref: dict[str, dict[str, Any]],
    mod_id_by_ref: dict[str, str], manifest: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build display names and source URLs from only selected metadata groups."""
    raw_selection = manifest.get("extensions", {}).get("transferSelection", {})
    transfer_selection = normalize_selection(raw_selection if isinstance(raw_selection, dict) else {})
    game = manifest.get("game") if isinstance(manifest.get("game"), dict) else {}
    # Use a canonical domain supplied by the source manifest. Vortex's internal
    # game IDs are not always identical to Nexus URL slugs and must not be guessed.
    game_domain = str(game.get("domain") or game.get("gameDomain") or "")
    results: list[dict[str, Any]] = []
    seen_target_keys: set[str] = set()
    for entry in ordered_entries:
        if not isinstance(entry, dict):
            continue
        source_ref = str(entry.get("modRef") or "")
        target_key = str(mod_id_by_ref.get(source_ref) or "")
        record = records_by_ref.get(source_ref)
        if not target_key or target_key in seen_target_keys or not isinstance(record, dict):
            continue
        seen_target_keys.add(target_key)
        metadata, _download = _vortex_source_metadata(record)
        record_attributes = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
        if transfer_selection["mod_name"]:
            display_name = str(
                metadata.get("customFileName") or record_attributes.get("customFileName")
                or metadata.get("modName") or record_attributes.get("modName")
                or record.get("name") or record.get("id") or target_key
            ).strip() or target_key
        else:
            display_name = target_key
        results.append({
            "modKey": target_key,
            "name": display_name,
            "url": _mod_download_page_url(record, game_domain, transfer_selection),
        })
    return results


def _known_dependencies_for_transfer(
    record: dict[str, Any], transfer_selection: dict[str, Any] | None = None,
) -> list[Any] | None:
    """Return source dependencies when they are selected and explicitly known.

    ``None`` means that the dependency data was not selected or the source did
    not know it. An empty list is different: it is a known-empty dependency set
    and must be written/verified as such.
    """
    selection = transfer_selection if isinstance(transfer_selection, dict) else {}
    if not selection.get("dependencies", True):
        return None
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    known_flag = vortex.get("dependenciesKnown")
    dependencies = record.get("dependencies")
    if known_flag is False:
        return None
    if known_flag is not True and not (isinstance(dependencies, list) and dependencies):
        return None
    safe = sanitize_collection_value(dependencies if isinstance(dependencies, list) else [], key="dependencies")
    return safe if isinstance(safe, list) else []


def _dependency_comparison_items(value: Any) -> list[str] | None:
    """Canonicalize dependency arrays without depending on object/list order."""
    if isinstance(value, dict) and value and all(str(key).isdigit() for key in value):
        value = [value[key] for key in sorted(value, key=lambda item: int(str(item)))]
    if not isinstance(value, list):
        return None
    def remove_empty_objects(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: cleaned for key, raw in item.items()
                    if (cleaned := remove_empty_objects(raw)) != {}}
        if isinstance(item, list):
            return [remove_empty_objects(child) for child in item]
        return item

    try:
        return sorted(json.dumps(remove_empty_objects(item), ensure_ascii=False,
                                 sort_keys=True, separators=(",", ":"))
                      for item in value)
    except (TypeError, ValueError):
        return None


def _dependencies_match(expected: Any, actual: Any) -> bool:
    """Compare transferred dependency records; missing and [] are equivalent only for known-empty data."""
    expected_items = _dependency_comparison_items(expected)
    if expected_items is None:
        return False
    if actual is None and not expected_items:
        return True
    actual_items = _dependency_comparison_items(actual)
    return actual_items is not None and expected_items == actual_items



_VORTEX_DEPENDENCY_ATTRIBUTE_FIELDS = frozenset({
    "dependencies", "requirements", "moddependencies", "modrequirements",
    "requiredmods", "required", "recommendedmods", "recommended",
    "suggestedmods", "suggesteddependencies", "optionalmods",
    "optionaldependencies", "optional", "filedependencies", "filerequirements",
    "filedependencyrequirements", "nexusfilerequirements", "versiondependencies",
    "dlcdependencies", "dependencydefinitions", "dlcdependencydefinitions",
    "incompatiblemods", "conflictingmods", "incompatible", "conflicts",
})

def _vortex_rule_type(rule: Any) -> str:
    if not isinstance(rule, dict):
        return ""
    payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
    return str(payload.get("type") or rule.get("type") or "").strip().casefold()

def _is_dependency_rule_type(value: Any) -> bool:
    return str(value or "").strip().casefold() in {
        "requires", "required", "recommends", "provides",
        "incompatible", "conflicts", "conflict",
    }

def _mod_attributes(record: dict[str, Any], game_id: str, install_time: int,
                    mod_size: int, storage_key: str | None = None,
                    transfer_selection: dict[str, Any] | None = None) -> dict[str, Any]:
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    source = record.get("source") if isinstance(record.get("source"), dict) else {}
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    display_name = str(record.get("name") or record.get("id") or "MO2 Mod")
    raw_archive_name = str(archive.get("fileName") or "").replace("\\", "/")
    archive_name = Path(raw_archive_name).name if raw_archive_name else str(storage_key or display_name)
    mod_id_value = identifiers.get("nexusModId")
    metadata, _download = _vortex_source_metadata(record)
    logical_file_name = str(metadata.get("logicalFileName") or Path(archive_name).stem)
    source_url = source.get("url") or metadata.get("url") or metadata.get("homepage")
    source_kind = normalize_source_kind(
        source.get("kind") or source.get("name") or metadata.get("source"),
        source_url, mod_id_value,
    )
    if mod_id_value not in (None, "") and not metadata.get("logicalFileName"):
        logical_file_name = logical_file_name.rsplit(f"-{mod_id_value}-", 1)[0]
    install_time_iso = datetime.fromtimestamp(
        install_time / 1000.0, tz=timezone.utc
    ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    # Start from stable, source-preserved Vortex values. Never copy arbitrary
    # extension state, transient tokens, or an old installation's storage ID.
    allowed_metadata = {
        "author", "bugMessage", "description", "enableallplugins", "fileMD5",
        "fileSize", "newestFileId", "pictureUrl", "uploadedTimestamp",
        "updatedTimestamp", "installerChoices", "mvtbVortexDependencyMetadata",
        "mvtbNexusFileRequirements", "mvtbNexusModPageRequirements",
    }
    attributes: dict[str, Any] = {key: metadata[key] for key in allowed_metadata if key in metadata}
    # Preserve existing MO2 priority snapshots even during Vortex -> Vortex.
    raw_priority_snapshots = metadata.get("mvtbMo2PrioritySnapshots")
    priority_snapshots: dict[str, dict[str, Any]] = {}
    if isinstance(raw_priority_snapshots, dict):
        for snapshot_id, snapshot_value in list(raw_priority_snapshots.items())[-32:]:
            if (isinstance(snapshot_id, str) and re.fullmatch(r"[0-9a-f]{64}", snapshot_id)
                    and isinstance(snapshot_value, dict)):
                source_name = snapshot_value.get("sourceFolderName")
                source_order = snapshot_value.get("sourceOrderIndex")
                pane_order = snapshot_value.get("paneOrderIndex")
                if (isinstance(source_name, str) and source_name.strip()
                        and source_name not in {".", ".."} and "/" not in source_name and "\\" not in source_name
                        and isinstance(source_order, int) and not isinstance(source_order, bool) and source_order >= 0):
                    clean_snapshot = {
                        "sourceFolderName": source_name.strip()[:240],
                        "sourceOrderIndex": source_order,
                    }
                    if isinstance(pane_order, int) and not isinstance(pane_order, bool) and pane_order >= 0:
                        clean_snapshot["paneOrderIndex"] = pane_order
                    priority_snapshots[snapshot_id] = clean_snapshot
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    mo2_extension = extensions.get("mo2") if isinstance(extensions.get("mo2"), dict) else {}
    snapshot_id = mo2_extension.get("prioritySnapshotId")
    source_folder_name = mo2_extension.get("sourceFolderName")
    source_order_index = mo2_extension.get("sourceOrderIndex")
    pane_order_index = mo2_extension.get("paneOrderIndex")
    # Old exported bundles stored the raw file index only in priorityFromProfile.
    if (source_order_index is None and isinstance(mo2_extension.get("priorityFromProfile"), int)
            and not isinstance(mo2_extension.get("priorityFromProfile"), bool)):
        source_order_index = mo2_extension.get("priorityFromProfile")
    if (isinstance(transfer_selection, dict) and transfer_selection.get("profile_membership", True)
            and isinstance(snapshot_id, str) and re.fullmatch(r"[0-9a-f]{64}", snapshot_id)
            and isinstance(source_folder_name, str) and source_folder_name.strip()
            and source_folder_name not in {".", ".."} and "/" not in source_folder_name and "\\" not in source_folder_name
            and isinstance(source_order_index, int) and not isinstance(source_order_index, bool) and source_order_index >= 0):
        snapshot_entry = {
            "sourceFolderName": source_folder_name.strip()[:240],
            "sourceOrderIndex": source_order_index,
        }
        if (isinstance(pane_order_index, int) and not isinstance(pane_order_index, bool)
                and pane_order_index >= 0):
            snapshot_entry["paneOrderIndex"] = pane_order_index
        priority_snapshots[snapshot_id] = snapshot_entry
    if priority_snapshots:
        # Retain the newest 32 snapshot mappings in deterministic insertion order.
        priority_snapshots = dict(list(priority_snapshots.items())[-32:])
        attributes["mvtbMo2PrioritySnapshots"] = priority_snapshots
    vortex_extension = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    dependency_metadata = vortex_extension.get("dependencyMetadata")
    if not isinstance(dependency_metadata, dict):
        dependency_metadata = metadata.get("mvtbVortexDependencyMetadata")
    dependencies_selected = not isinstance(transfer_selection, dict) or transfer_selection.get("dependencies", True)
    if dependencies_selected:
        # Preserve directly exposed Vortex dependency fields without coercing
        # their source-defined list/dictionary/scalar shape.
        for field, raw_value in metadata.items():
            if str(field).casefold() not in _VORTEX_DEPENDENCY_ATTRIBUTE_FIELDS:
                continue
            safe_value = sanitize_collection_value(raw_value, key=str(field))
            if safe_value is not None:
                attributes[str(field)] = safe_value
        if isinstance(dependency_metadata, dict):
            attributes["mvtbVortexDependencyMetadata"] = sanitize_collection_value(
                dependency_metadata, key="mvtbVortexDependencyMetadata"
            )
            # Rehydrate every recognized field from the bounded bridge sidecar.
            # Keep grouped dictionaries and scalars intact; never flatten AND/OR.
            fields = dependency_metadata.get("fields") if isinstance(dependency_metadata.get("fields"), list) else []
            for item in fields[:512]:
                if not isinstance(item, dict):
                    continue
                field = str(item.get("field") or "").strip()
                if field.casefold() not in _VORTEX_DEPENDENCY_ATTRIBUTE_FIELDS or "value" not in item:
                    continue
                if field in attributes:
                    continue
                safe_value = sanitize_collection_value(item.get("value"), key=field)
                if safe_value is not None:
                    attributes[field] = safe_value
        page_requirements = record.get("nexusModPageRequirements")
        if not isinstance(page_requirements, dict):
            page_requirements = vortex_extension.get("nexusModPageRequirements")
        if isinstance(page_requirements, dict):
            attributes["mvtbNexusModPageRequirements"] = sanitize_collection_value(
                page_requirements, key="mvtbNexusModPageRequirements"
            )

    nexus_requirements = record.get("nexusFileRequirements")
    if not isinstance(nexus_requirements, dict):
        nexus_requirements = vortex_extension.get("nexusFileRequirements")
    if (isinstance(nexus_requirements, dict)
            and (not isinstance(transfer_selection, dict) or transfer_selection.get("dependencies", True))):
        attributes["mvtbNexusFileRequirements"] = sanitize_collection_value(
            nexus_requirements, key="mvtbNexusFileRequirements"
        )

    dependency_payload = _known_dependencies_for_transfer(record, transfer_selection)
    if dependency_payload is not None and "dependencies" not in attributes:
        # Canonical Bridge dependency metadata is a compatibility fallback only;
        # complete source-native arrays above take precedence when available.
        attributes["dependencies"] = dependency_payload
    attributes.update({
        "name": str(storage_key or display_name),
        "modName": display_name,
        "customFileName": display_name,
        "fileName": archive_name,
        "logicalFileName": logical_file_name,
        "source": source_kind,
        "downloadGame": game_id,
        "installTime": str(metadata.get("installTime") or install_time_iso),
        "modSize": int(metadata.get("modSize") or mod_size),
    })
    if record.get("version") not in (None, ""):
        attributes["version"] = str(record["version"])
    elif metadata.get("version") not in (None, ""):
        attributes["version"] = str(metadata["version"])
    if mod_id_value not in (None, ""):
        try:
            attributes["modId"] = int(mod_id_value)
        except (TypeError, ValueError):
            attributes["modId"] = str(mod_id_value)
    elif metadata.get("modId") is not None and source_kind != "website":
        attributes["modId"] = metadata["modId"]
    else:
        attributes.pop("modId", None)
    file_id_value = identifiers.get("nexusFileId") or (metadata.get("fileId") if source_kind != "website" else None)
    if file_id_value not in (None, ""):
        try:
            attributes["fileId"] = int(file_id_value)
        except (TypeError, ValueError):
            attributes["fileId"] = str(file_id_value)
    url = source_url
    if isinstance(url, str) and url.startswith(("https://", "http://")):
        safe_url = sanitize_collection_value(url, key="url")
        if isinstance(safe_url, str):
            # Vortex mod records expose the source link as `attributes.url`;
            # homepage is also retained for compatibility with Nexus-style metadata.
            attributes["url"] = safe_url
            attributes["homepage"] = safe_url
    categories = record.get("categories")
    if isinstance(categories, list) and categories:
        category_ids = [str(category.get("id")) for category in categories
                        if isinstance(category, dict) and category.get("id") not in (None, "")]
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        vortex_extension = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        unresolved_ids = vortex_extension.get("unresolvedCategoryIds") if isinstance(vortex_extension.get("unresolvedCategoryIds"), list) else []
        for unresolved_id in unresolved_ids:
            unresolved_text = str(unresolved_id).strip()
            if unresolved_text and unresolved_text not in category_ids:
                category_ids.append(unresolved_text)
        if category_ids:
            attributes["category"] = ",".join(category_ids)
    elif metadata.get("category") not in (None, ""):
        attributes["category"] = str(metadata["category"])

    # New records must obey the same field-selection switches as updates to
    # already installed records. Previously these switches were only enforced
    # by _merge_selected_vortex_metadata, so a newly created mod could quietly
    # receive metadata the user had unchecked.
    if isinstance(transfer_selection, dict):
        if not transfer_selection.get("mod_name", True):
            attributes.pop("modName", None)
            attributes.pop("customFileName", None)
        if not transfer_selection.get("archive", True):
            for field in ("fileName", "fileMD5", "fileSize"):
                attributes.pop(field, None)
        if not (transfer_selection.get("mod_name", True) or transfer_selection.get("archive", True)):
            attributes.pop("logicalFileName", None)
        if not transfer_selection.get("identifiers", True):
            for field in ("modId", "fileId", "newestFileId"):
                attributes.pop(field, None)
        if not transfer_selection.get("version", True):
            attributes.pop("version", None)
        if not transfer_selection.get("source", True):
            attributes.pop("source", None)
            attributes.pop("homepage", None)
            attributes.pop("url", None)
        if not transfer_selection.get("categories", True):
            attributes.pop("category", None)
        if not transfer_selection.get("fomod", True):
            attributes.pop("installerChoices", None)
    # MO2 archives are not necessarily present in the downloads folder, but their
    # hash/size metadata can still be preserved when it was recorded in meta.ini.
    archive_selected = not isinstance(transfer_selection, dict) or transfer_selection.get("archive", True)
    if archive_selected and archive.get("fileMD5") and not attributes.get("fileMD5"):
        attributes["fileMD5"] = str(archive["fileMD5"])
    if archive_selected and archive.get("sizeBytes") and not attributes.get("fileSize"):
        attributes["fileSize"] = int(archive["sizeBytes"])
    return attributes


def _vortex_safe_install_name(value: Any) -> str:
    """Apply Vortex' filesystem-name escaping for mod install IDs.

    Windows-reserved filename characters are encoded as ``_<decimal-code>_``
    rather than silently removed. This keeps the derived key aligned with
    Vortex' deriveModInstallName/clean-fs naming convention and avoids collisions
    between otherwise different archive names.
    """
    text = str(value or "")
    illegal = set('<>\\/|*?":')
    escaped = []
    for char in text:
        code = ord(char)
        if char in illegal or code < 32:
            escaped.append(f"_{code}_")
        else:
            escaped.append(char)
    return "".join(escaped).strip().rstrip(" .")


def _vortex_mod_storage_key(record: dict[str, Any]) -> str:
    """Derive a Vortex-compatible mod ID from the source archive filename.

    Vortex references the extensionless install name in both
    ``persistent.mods.<game>`` and ``profile.modState``. If the archive name is
    unavailable, use the same descriptive fallback fields as before.
    """
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    archive_name = str(archive.get("fileName") or "").replace("\\", "/").rsplit("/", 1)[-1]
    if archive_name:
        candidate = Path(archive_name).stem
    else:
        identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
        pieces = [str(record.get("name") or record.get("id") or "MO2 Mod")]
        for value in (identifiers.get("nexusModId"), identifiers.get("nexusFileId"), record.get("version")):
            if value not in (None, ""):
                pieces.append(str(value))
        candidate = "-".join(pieces)

    # Retain descriptive prefixes (for example (Body), (Mods), and
    # (Ostim Animations)) while applying Vortex' actual reserved-character
    # encoding instead of dropping those characters.
    candidate = _vortex_safe_install_name(candidate)
    # The LevelDB path separator is ###; never allow it inside a mod key.
    candidate = re.sub(r"#{3,}", "--", candidate)
    if not candidate or candidate in {".", ".."}:
        raise DirectVortexMigrationError(
            f"Could not build a valid Vortex storage key for mod {record.get('name')!r}."
        )
    if len(candidate) > 200:
        raise DirectVortexMigrationError(
            f"The Vortex storage key for mod {record.get('name')!r} is longer than 200 characters. "
            "Shorten its archive filename or mod name in MO2 before migrating; the Bridge will not silently "
            "truncate the key because Vortex requires the same name in its database and staging folder."
        )
    return candidate


def _vortex_mod_storage_fingerprint(record: dict[str, Any]) -> str:
    """Return a stable digest used only to generate a collision-safe storage key.

    This digest is not used to match, identify, or reuse any Vortex mod record.
    The source folder name helps produce distinct keys for separately managed MO2
    folders that happen to carry identical archive metadata.
    """
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    mo2 = extensions.get("mo2") if isinstance(extensions.get("mo2"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    source_folder = (mo2.get("sourceFolderName") or provenance.get("sourceInstallationPath")
                     or provenance.get("vortexModKey") or "")
    identity = {
        "name": str(record.get("name") or "").strip().casefold(),
        "version": str(record.get("version") or "").strip().casefold(),
        "archiveFileName": str(archive.get("fileName") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold(),
        "archiveMd5": str(archive.get("fileMD5") or "").strip().casefold(),
        "archiveSize": str(archive.get("sizeBytes") or "").strip(),
        "nexusModId": str(identifiers.get("nexusModId") or "").strip(),
        "nexusFileId": str(identifiers.get("nexusFileId") or "").strip(),
        "sourceFolder": str(source_folder).replace("\\", "/").strip().casefold(),
    }
    payload = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _allocate_vortex_mod_storage_key(
    record: dict[str, Any],
    base_key: str,
    existing_mods: dict[str, Any],
    new_mods: dict[str, Any],
    reserved_keys: set[str] | None = None,
) -> tuple[str, str | None, None]:
    """Allocate a free Vortex storage key without identifying/reusing a mod.

    The configured Mod Matching rules are the only authority for reusing an
    existing Vortex record.  This helper only prevents key/folder collisions.
    A deterministic fingerprint may be included in a newly allocated key, but
    is never compared with an existing record and never grants reuse permission.

    Returns ``(key, collision_fingerprint, None)``.  The third tuple member is
    retained as ``None`` for compatibility with the earlier private helper API.
    """
    occupied = {
        str(key).casefold()
        for key in (*existing_mods.keys(), *new_mods.keys(), *(reserved_keys or set()))
    }
    if base_key.casefold() not in occupied:
        return base_key, None, None

    fingerprint = _vortex_mod_storage_fingerprint(record)
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    fallback_parts = [str(record.get("name") or base_key)]
    for value in (identifiers.get("nexusModId"), identifiers.get("nexusFileId"), record.get("version")):
        if value not in (None, ""):
            fallback_parts.append(str(value))
    fallback = "-".join(fallback_parts)
    fallback = _vortex_safe_install_name(fallback)
    fallback = re.sub(r"#{3,}", "--", fallback)

    candidates: list[str] = []
    if fallback and fallback.casefold() != base_key.casefold() and len(fallback) <= 200:
        candidates.append(fallback)
    # The digest makes a second collision distinct even when archive name, mod
    # name, Nexus IDs and version are identical. Its only purpose is key safety.
    prefix = fallback or base_key
    for attempt in range(1, 1001):
        suffix = f"--mvtb-{fingerprint[:12]}" + (f"-{attempt}" if attempt > 1 else "")
        stem = prefix[:200 - len(suffix)].rstrip(" .")
        candidate = f"{stem}{suffix}"
        if candidate and candidate.casefold() not in {item.casefold() for item in candidates}:
            candidates.append(candidate)

    for candidate in candidates:
        if candidate.casefold() not in occupied:
            return candidate, fingerprint, None

    raise DirectVortexMigrationError(
        f"Could not allocate a unique Vortex storage key for {record.get('name')!r} "
        "after 1000 deterministic collision variants."
    )


def _directory_file_stats(root: Path, logger: logging.Logger) -> tuple[int, int]:
    """Count regular files/bytes with scandir and without duplicate Path.stat calls."""
    file_count = byte_count = 0
    pending = [Path(root)]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
        except OSError as exc:
            logger.warning("Could not scan existing Vortex staging directory: %s (%s)", current, exc)
            continue
        for entry in entries:
            candidate = current / entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                logger.warning("Could not inspect existing Vortex staging entry: %s", candidate)
                continue
            if _stat_is_reparse_or_symlink(info):
                logger.warning("Skipping reparse point inside existing Vortex staging folder: %s", candidate)
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append(candidate)
            elif stat.S_ISREG(info.st_mode):
                file_count += 1
                byte_count += int(info.st_size)
    return file_count, byte_count


def _merge_selected_vortex_metadata(
    existing_record: dict[str, Any], record: dict[str, Any], game_id: str,
    install_time: int, storage_key: str,
    transfer_selection: dict[str, Any],
) -> dict[str, Any]:
    """Update only Vortex attributes selected by the user; retain unrelated state."""
    transfer_selection = normalize_selection(transfer_selection)
    updated = deepcopy(existing_record)
    attributes = updated.get("attributes") if isinstance(updated.get("attributes"), dict) else {}
    incoming = _mod_attributes(record, game_id, install_time, int(attributes.get("modSize") or 0),
                               storage_key=storage_key, transfer_selection=transfer_selection)
    field_groups = {
        "mod_name": ("modName", "customFileName", "logicalFileName"),
        "archive": ("fileName", "logicalFileName"),
        "identifiers": ("modId", "fileId", "newestFileId"),
        "version": ("version",),
        "source": ("source", "homepage", "url"),
        "categories": ("category",),
    }
    # Metadata without a dedicated UI toggle is preserved whenever present.
    metadata_fields = ["author", "bugMessage", "description", "enableallplugins",
                       "pictureUrl", "uploadedTimestamp", "updatedTimestamp"]
    if transfer_selection.get("dependencies", True):
        for dependency_field in (
            "dependencies", "requirements", "modDependencies", "modRequirements",
            "requiredMods", "required", "recommendedMods", "recommended",
            "suggestedMods", "suggestedDependencies", "optionalMods",
            "optionalDependencies", "optional", "incompatibleMods", "conflictingMods",
            "incompatible", "conflicts", "fileDependencies", "fileRequirements",
            "fileDependencyRequirements", "nexusFileRequirements", "versionDependencies",
            "dlcDependencies", "dependencyDefinitions", "dlcDependencyDefinitions",
            "mvtbVortexDependencyMetadata", "mvtbNexusFileRequirements",
            "mvtbNexusModPageRequirements",
        ):
            if dependency_field in incoming:
                metadata_fields.append(dependency_field)
    if "mvtbMo2PrioritySnapshots" in incoming and transfer_selection.get("profile_membership", True):
        metadata_fields.append("mvtbMo2PrioritySnapshots")
    if transfer_selection.get("archive", True):
        metadata_fields.extend(("fileMD5", "fileSize"))
    if transfer_selection.get("fomod", True):
        metadata_fields.append("installerChoices")
    for field in metadata_fields:
        if field in incoming and incoming[field] not in (None, ""):
            if field == "mvtbMo2PrioritySnapshots":
                merged_snapshots = deepcopy(attributes.get(field)) if isinstance(attributes.get(field), dict) else {}
                if isinstance(incoming[field], dict):
                    merged_snapshots.update(deepcopy(incoming[field]))
                attributes[field] = dict(list(merged_snapshots.items())[-32:])
            else:
                attributes[field] = deepcopy(incoming[field])
    attributes["name"] = storage_key
    for selection_key, fields in field_groups.items():
        if transfer_selection.get(selection_key, True):
            for field in fields:
                if field in incoming:
                    attributes[field] = incoming[field]
                elif field in attributes and selection_key != "mod_name":
                    # An explicitly selected but absent source value should not
                    # erase the target's existing value.
                    pass
    updated["attributes"] = attributes
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex_extension = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    incoming_overrides = vortex_extension.get("fileOverrides", record.get("fileOverrides"))
    if transfer_selection.get("mod_rules", True) and isinstance(incoming_overrides, list):
        updated["fileOverrides"] = _safe_vortex_file_overrides(incoming_overrides)
    elif not isinstance(updated.get("fileOverrides"), list):
        updated["fileOverrides"] = []
    if not isinstance(updated.get("rules"), list):
        updated["rules"] = []
    incoming_mod_type_id = _vortex_mod_type_id(record)
    if is_root_mod(record):
        # Root Injector placement is structural, not an optional descriptive field.
        updated["type"] = "dinput"
    elif transfer_selection.get("mod_type", True):
        # The empty string is a meaningful Vortex type ID: it explicitly selects
        # the game's default resolver. Apply it too, so importing a default-type
        # MO2 mod cannot leave a stale custom type on a reused Vortex record.
        updated["type"] = incoming_mod_type_id
    elif not isinstance(updated.get("type"), str):
        # Repair legacy Bridge-created records with JSON null or any other
        # non-string value. Vortex's native default type is the empty-string ID;
        # leave all valid existing string IDs alone.
        updated["type"] = ""
    return updated


def _vortex_archive_id(existing_ids: set[str]) -> str:
    """Generate a Vortex-like short archive identifier without collisions."""
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_-"
    for _ in range(256):
        candidate = "".join(secrets.choice(alphabet) for _ in range(11))
        if candidate not in existing_ids:
            existing_ids.add(candidate)
            return candidate
    raise DirectVortexMigrationError("Could not generate a unique Vortex archive ID.")


def _vortex_game_domain(game_id: str, metadata: dict[str, Any]) -> str:
    """Resolve the Nexus domain, including VR variants sharing a base game."""
    raw_domain = metadata.get("domainName")
    domain = normalize_game_domain(raw_domain) if isinstance(raw_domain, str) and raw_domain.strip() else None
    if domain:
        return domain
    return normalize_game_domain(game_id) or game_id.strip()


def _vortex_indexed_object_as_list(value: Any) -> list[Any] | None:
    """Convert a CLI-flattened array object (``{"0": ..., "1": ...}``) to a list.

    Vortex ``--get`` can emit nested arrays as dotted numeric paths. The current
    Bridge CLI decoder reconstructs those paths as dictionaries because it does
    not know the schema at parse time. Only contiguous zero-based indices are
    accepted, so ordinary numeric-key dictionaries are not silently reinterpreted.
    """
    if not isinstance(value, dict) or not value:
        return None
    keys = list(value)
    if any(not isinstance(key, str) or not key.isdigit() for key in keys):
        return None
    indexed = sorted((int(key), key) for key in keys)
    if [index for index, _key in indexed] != list(range(len(indexed))):
        return None
    return [value[key] for _index, key in indexed]


def _vortex_expected_value_matches(expected: Any, actual: Any) -> bool:
    """Compare state writes with read-back across Vortex CLI's flattened arrays.

    Vortex stores flattened LevelDB leaves. Empty dictionaries and empty lists
    have no leaf rows, so they may be omitted by ``parse_flat_dict``. In addition,
    Vortex ``--get`` may expose nested array elements as numeric path components; the CLI decoder
    reconstructs those as dictionaries. Normalize only contiguous zero-based
    numeric dictionaries where the expected source value is a list. All values,
    array lengths and array order remain strict.
    """
    if isinstance(expected, list):
        if not expected and actual is None:
            # The field itself may also have no LevelDB leaf when the array is empty.
            return True
        if isinstance(actual, dict):
            actual_list = _vortex_indexed_object_as_list(actual)
            if actual_list is None:
                return False
            actual = actual_list
        if not isinstance(actual, list) or len(expected) != len(actual):
            return False
        return all(_vortex_expected_value_matches(left, right)
                   for left, right in zip(expected, actual))
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        for key, value in expected.items():
            # Vortex's --merge/state.v2 representation omits empty containers:
            # there are no flattened leaf rows for either {} or []. Treat an
            # absent empty container as equivalent, but keep comparing any
            # container that is actually present and keep non-empty values
            # strict. This matters for Nexus page metadata, which intentionally
            # carries empty requirements/file-ID arrays after a successful
            # zero-requirement lookup (and after a lookup-failed placeholder).
            if key not in actual and (
                (isinstance(value, dict) and not value)
                or (isinstance(value, list) and not value)
            ):
                continue
            if key not in actual or not _vortex_expected_value_matches(value, actual[key]):
                return False
        return True
    return expected == actual


def _resolve_vortex_download_root(
    target_state: dict[str, Any], target_user_data_root: str | Path | None,
    logger: logging.Logger,
) -> Path | None:
    """Resolve Vortex' configured download root without guessing custom paths."""
    settings = target_state.get("settings") if isinstance(target_state.get("settings"), dict) else {}
    downloads = settings.get("downloads") if isinstance(settings.get("downloads"), dict) else {}
    user_data = Path(target_user_data_root).expanduser() if target_user_data_root is not None else None
    raw_values: list[str] = []
    for key in ("path", "directory", "installPath", "downloadPath"):
        value = downloads.get(key)
        if isinstance(value, str) and value.strip():
            raw_values.append(value.strip())
        elif isinstance(value, dict):
            nested = value.get("path") or value.get("directory")
            if isinstance(nested, str) and nested.strip():
                raw_values.append(nested.strip())
    if raw_values:
        raw = os.path.expandvars(raw_values[0])
        if user_data is not None:
            for token in ("{USERDATA}", "${USERDATA}", "%USERDATA%"):
                raw = raw.replace(token, str(user_data))
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            if user_data is None:
                logger.warning("Vortex download path is relative but the Vortex user-data root is unavailable: %r", raw)
                return None
            candidate = user_data / candidate
        return Path(os.path.abspath(os.fspath(candidate)))
    if user_data is None:
        logger.warning("Vortex download directory could not be resolved: no settings.downloads path and no user-data root")
        return None
    # Vortex' documented default is {USERDATA}/downloads.
    return user_data / "downloads"


def _hash_archive_file(path: Path) -> dict[str, Any]:
    """Compute Vortex' MD5 and a copy-integrity SHA-256 in one streaming pass."""
    before = path.stat()
    if not path.is_file():
        raise OSError(f"Not a regular archive file: {path}")
    try:
        md5 = hashlib.md5(usedforsecurity=False)
    except TypeError:  # Python/OpenSSL builds without the usedforsecurity keyword.
        md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            size += len(chunk)
            md5.update(chunk)
            sha256.update(chunk)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or size != after.st_size:
        raise OSError(f"Archive changed while it was being hashed: {path}")
    return {
        "fileMD5": md5.hexdigest(),
        "sha256": sha256.hexdigest(),
        "sizeBytes": size,
        "fileTime": int(after.st_mtime * 1000),
    }


def _find_mo2_download_archive(
    downloads_directory: Path | None, archive_record: dict[str, Any],
) -> tuple[Path | None, str]:
    """Find one exact MO2 archive in the configured downloads directory."""
    raw_name = archive_record.get("fileName") or archive_record.get("filename")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None, "archive_filename_missing"
    filename = Path(raw_name.replace("\\", "/")).name
    if not filename or filename in {".", ".."}:
        return None, "archive_filename_invalid"
    if downloads_directory is None or not downloads_directory.is_dir():
        return None, "mo2_download_directory_missing"
    exact = downloads_directory / filename
    try:
        if exact.is_file():
            return exact, "exact_filename"
    except OSError:
        pass
    # Windows download folders are case-insensitive in normal use. This fallback
    # also handles archives whose meta.ini spelling differs only by case.
    try:
        matches = [item for item in downloads_directory.iterdir()
                   if item.is_file() and item.name.casefold() == filename.casefold()]
    except OSError:
        matches = []
    if len(matches) == 1:
        return matches[0], "case_insensitive_filename"
    if len(matches) > 1:
        return None, "ambiguous_case_insensitive_archive_filename"
    return None, "source_archive_file_not_found"


def _find_vortex_download_archive(
    downloads_directory: Path | None,
    archive_record: dict[str, Any],
    download_metadata: dict[str, Any],
    game_id: str,
) -> tuple[Path | None, str]:
    """Find one Vortex source archive in its configured download directory.

    Vortex normally stores archives in ``<downloads>/<gameId>/`` but custom
    configurations can point directly at the per-game directory.  The source
    exporter intentionally stores only a basename in ``localPath``; therefore
    this lookup is constrained to those two explicit directory levels and never
    searches an arbitrary tree.
    """
    raw_name = (
        archive_record.get("fileName") or archive_record.get("filename")
        or download_metadata.get("localPath")
    )
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None, "archive_filename_missing"
    filename = Path(raw_name.replace("\\", "/")).name
    if not filename or filename in {".", ".."}:
        return None, "archive_filename_invalid"
    if downloads_directory is None:
        return None, "vortex_source_download_directory_unavailable"
    try:
        root = downloads_directory.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        root = downloads_directory.expanduser()
    if not root.is_dir():
        return None, "vortex_source_download_directory_missing"

    folders: list[Path] = []
    game_folder = root / str(game_id)
    if game_folder.is_dir():
        folders.append(game_folder)
    if root not in folders:
        folders.append(root)
    # A user may select the actual per-game directory rather than the parent.
    if root.name.casefold() == str(game_id).casefold():
        folders = [root]

    for folder in folders:
        exact = folder / filename
        try:
            if exact.is_file() and not exact.is_symlink():
                return exact, "exact_filename"
        except OSError:
            pass
        try:
            matches = [
                item for item in folder.iterdir()
                if item.is_file() and not item.is_symlink()
                and item.name.casefold() == filename.casefold()
            ]
        except OSError:
            matches = []
        if len(matches) == 1:
            return matches[0], "case_insensitive_filename"
        if len(matches) > 1:
            return None, "ambiguous_case_insensitive_archive_filename"
    return None, "source_archive_file_not_found"


def _materialize_source_archive_for_vortex(
    source_root: Path, target_download_root: Path | None, game_id: str,
    archive_record: dict[str, Any], logger: logging.Logger,
    source_path: Path | None = None,
) -> dict[str, Any]:
    """Copy one matched source archive into Vortex' per-game download folder and hash it.

    This function is called only after the central Mod Matching table assigned
    the source record to a unique destination Vortex storage key. The archive
    lookup enriches that mapping; it never creates or changes a mod match.
    """
    filename = Path(str(archive_record.get("fileName") or "").replace("\\", "/")).name
    result: dict[str, Any] = {
        "status": "not_started",
        "sourceFileName": filename or None,
        "sourcePath": None,
        "targetDownloadDirectory": str(target_download_root / str(game_id)) if target_download_root else None,
        "targetPath": None,
        "localFileName": None,
        "fileMD5": None,
        "sha256": None,
        "sizeBytes": None,
        "fileTime": None,
    }
    if not filename:
        result["status"] = "archive_filename_missing"
        return result
    if source_path is None:
        try:
            source_downloads = _resolve_mo2_download_directory(source_root, logger)
        except Exception as exc:
            result["status"] = "source_download_directory_unresolved"
            result["error"] = str(exc)
            logger.warning("Could not resolve source downloads directory for archive %s: %s", filename, exc)
            return result
        source_path, find_status = _find_mo2_download_archive(source_downloads, archive_record)
        result["sourceDownloadDirectory"] = str(source_downloads)
        result["sourceLookup"] = find_status
        if source_path is None:
            result["status"] = find_status
            logger.warning("Source archive is not available in its configured downloads directory: filename=%s directory=%s status=%s", filename, source_downloads, find_status)
            return result
    else:
        result["sourceLookup"] = "pre_resolved_archive_path"
        result["sourceDownloadDirectory"] = str(source_path.parent)
    result["sourcePath"] = str(source_path.resolve())
    if target_download_root is None:
        result["status"] = "vortex_download_directory_unresolved"
        return result

    target_directory = target_download_root / str(game_id)
    try:
        target_directory.mkdir(parents=True, exist_ok=True)
        source_stat_before = source_path.stat()
        if not source_path.is_file():
            raise OSError(f"Not a regular source archive file: {source_path}")

        target_path = target_directory / filename
        source_digest: dict[str, Any] | None = None
        if target_path.is_file():
            # Hash the source up front only for a filename collision. For the
            # common new-file case, the copy pass computes both hashes, avoiding
            # an unnecessary extra read of potentially multi-gigabyte archives.
            source_digest = _hash_archive_file(source_path)
            existing_digest = _hash_archive_file(target_path)
            if (existing_digest["fileMD5"] == source_digest["fileMD5"]
                    and existing_digest["sizeBytes"] == source_digest["sizeBytes"]):
                result.update(existing_digest)
                result.update({
                    "status": "reused_identical_vortex_archive",
                    "targetPath": str(target_path.resolve()),
                    "localFileName": target_path.name,
                    "targetFileReused": True,
                })
                return result
            # Never overwrite another Vortex archive merely because its name is
            # identical. Use a deterministic digest suffix for the incoming one.
            suffix = source_digest["fileMD5"][:10]
            stem, extension = target_path.stem, target_path.suffix
            target_path = target_directory / f"{stem}.mvtb-{suffix}{extension}"
            counter = 2
            while target_path.exists():
                existing_digest = _hash_archive_file(target_path) if target_path.is_file() else None
                if (existing_digest
                        and existing_digest["fileMD5"] == source_digest["fileMD5"]
                        and existing_digest["sizeBytes"] == source_digest["sizeBytes"]):
                    result.update(existing_digest)
                    result.update({
                        "status": "reused_identical_vortex_archive_renamed",
                        "targetPath": str(target_path.resolve()),
                        "localFileName": target_path.name,
                        "targetFileReused": True,
                    })
                    return result
                target_path = target_directory / f"{stem}.mvtb-{suffix}-{counter}{extension}"
                counter += 1

        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=".mvtb-archive-", suffix=".part", dir=target_directory, delete=False,
            ) as output:
                temp_path = Path(output.name)
                try:
                    md5 = hashlib.md5(usedforsecurity=False)
                except TypeError:
                    md5 = hashlib.md5()
                sha256 = hashlib.sha256()
                copied_size = 0
                with source_path.open("rb") as source_handle:
                    for chunk in iter(lambda: source_handle.read(4 * 1024 * 1024), b""):
                        output.write(chunk)
                        md5.update(chunk)
                        sha256.update(chunk)
                        copied_size += len(chunk)
                output.flush()
                os.fsync(output.fileno())
            after_source = source_path.stat()
            if ((source_stat_before.st_size, source_stat_before.st_mtime_ns)
                    != (after_source.st_size, after_source.st_mtime_ns)
                    or copied_size != after_source.st_size):
                raise OSError("Source archive changed while it was being copied")
            copied_md5 = md5.hexdigest()
            copied_sha256 = sha256.hexdigest()
            if source_digest is not None and (
                    copied_md5 != source_digest["fileMD5"]
                    or copied_sha256 != source_digest["sha256"]
                    or copied_size != source_digest["sizeBytes"]):
                raise OSError("Source archive content changed between collision inspection and copy")
            shutil.copystat(source_path, temp_path)
            os.replace(temp_path, target_path)
            temp_path = None
            copied_digest = _hash_archive_file(target_path)
            if (copied_digest["fileMD5"] != copied_md5
                    or copied_digest["sha256"] != copied_sha256
                    or copied_digest["sizeBytes"] != copied_size):
                raise OSError("Copied Vortex archive failed its post-copy MD5/SHA-256/size verification")
            result.update(copied_digest)
            result.update({
                "status": "copied_and_verified_to_vortex_downloads",
                "targetPath": str(target_path.resolve()),
                "localFileName": target_path.name,
                "targetFileReused": False,
            })
            logger.info(
                "Source archive copied and verified in Vortex downloads: source=%s target=%s size=%d md5=%s",
                source_path, target_path, copied_digest["sizeBytes"], copied_digest["fileMD5"],
            )
            return result
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    except (OSError, PermissionError, ValueError) as exc:
        result["status"] = "archive_copy_or_hash_failed"
        result["error"] = str(exc)
        logger.warning("Could not materialize source archive for Vortex: source=%s target_directory=%s error=%s", source_path, target_directory, exc)
        return result


def _resolve_existing_vortex_download_file(
    download: dict[str, Any], download_root: Path | None, game_id: str,
) -> Path | None:
    """Resolve a persisted Vortex download row to its existing archive file."""
    raw = download.get("localPath")
    if not isinstance(raw, str) or not raw.strip():
        return None
    local = Path(os.path.expandvars(raw)).expanduser()
    candidates: list[Path] = []
    if local.is_absolute():
        candidates.append(local)
    elif download_root is not None:
        if ".." not in local.parts:
            candidates.extend((download_root / str(game_id) / local, download_root / local))
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _finalize_existing_vortex_download_row(
    download: dict[str, Any], archive_file: Path, file_info: dict[str, Any],
) -> dict[str, Any]:
    """Repair hash/size/status fields only after the linked archive was read successfully."""
    updated = deepcopy(download)
    updated["fileMD5"] = str(file_info["fileMD5"])
    updated["size"] = int(file_info["sizeBytes"])
    updated["received"] = int(file_info["sizeBytes"])
    updated["state"] = "finished"
    mod_info = updated.get("modInfo") if isinstance(updated.get("modInfo"), dict) else {}
    updated["modInfo"] = mod_info
    meta = mod_info.get("meta") if isinstance(mod_info.get("meta"), dict) else {}
    mod_info["meta"] = meta
    meta["fileMD5"] = str(file_info["fileMD5"])
    meta["fileSizeBytes"] = int(file_info["sizeBytes"])
    if not updated.get("fileTime"):
        updated["fileTime"] = int(file_info.get("fileTime") or archive_file.stat().st_mtime * 1000)
    return updated


def _vortex_download_integrity_metadata_problem(
    download: dict[str, Any], file_info: dict[str, Any],
) -> dict[str, Any] | None:
    """Describe stale/missing Vortex integrity metadata against verified archive bytes."""
    mod_info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    meta = mod_info.get("meta") if isinstance(mod_info.get("meta"), dict) else {}
    actual_md5 = str(file_info.get("fileMD5") or "").casefold()
    try:
        actual_size = int(file_info.get("sizeBytes"))
    except (TypeError, ValueError):
        return None

    def as_int(value: Any) -> int | None:
        try:
            if value in (None, ""):
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    stored = {
        "fileMD5": download.get("fileMD5"),
        "metaFileMD5": meta.get("fileMD5"),
        "size": download.get("size"),
        "received": download.get("received"),
        "metaFileSizeBytes": meta.get("fileSizeBytes"),
    }
    mismatches: list[str] = []
    if str(stored["fileMD5"] or "").casefold() != actual_md5:
        mismatches.append("fileMD5")
    if str(stored["metaFileMD5"] or "").casefold() != actual_md5:
        mismatches.append("modInfo.meta.fileMD5")
    for key in ("size", "received", "metaFileSizeBytes"):
        if as_int(stored[key]) != actual_size:
            mismatches.append(key)
    if str(download.get("state") or "").casefold() != "finished":
        mismatches.append("state")
    if not mismatches:
        return None
    return {
        "reason": "archive_integrity_metadata_missing_or_stale",
        "state": download.get("state"),
        "localPath": download.get("localPath"),
        "mismatchedFields": mismatches,
        "storedValues": stored,
        "verifiedFileMD5": actual_md5,
        "verifiedSizeBytes": actual_size,
        "rowPreserved": True,
    }


def _associate_preselected_vortex_download_row(
    download: dict[str, Any], mod_key: str, game_id: str,
    *, archive_file: Path | None = None, file_info: dict[str, Any] | None = None,
    filename_fallback: str | None = None,
) -> dict[str, Any]:
    """Link the archiveId already selected by ModMatchingContext; perform no search."""
    if archive_file is not None and file_info is not None:
        updated = _finalize_existing_vortex_download_row(download, archive_file, file_info)
    else:
        updated = deepcopy(download)
    if not str(updated.get("localPath") or "").strip() and filename_fallback:
        updated["localPath"] = Path(str(filename_fallback).replace("\\", "/")).name
    installed = updated.get("installed") if isinstance(updated.get("installed"), dict) else {}
    installed.update({"gameId": game_id, "modId": mod_key})
    updated["installed"] = installed
    games = updated.get("game") if isinstance(updated.get("game"), list) else []
    if game_id not in games:
        games.append(game_id)
    updated["game"] = games
    return updated


def _build_vortex_download_record(record: dict[str, Any], mod_key: str, game_id: str,
                                  timestamp_ms: int, archive_id: str,
                                  transfer_selection: dict[str, Any] | None = None,
                                  archive_materialization: dict[str, Any] | None = None,
                                  archive_placeholder: bool = False) -> dict[str, Any]:
    """Build a Vortex persistent.downloads.files row linked to one mod record."""
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    attributes, preserved_download = _vortex_source_metadata(record)
    raw_local_path = preserved_download.get("localPath")
    raw_name = archive.get("fileName") or attributes.get("fileName") or raw_local_path
    filename = Path(str(raw_name or mod_key).replace("\\", "/")).name
    metadata = preserved_download.get("modInfo", {}).get("meta", {}) if isinstance(preserved_download.get("modInfo"), dict) else {}
    metadata = metadata if isinstance(metadata, dict) else {}
    selection = normalize_selection(transfer_selection)
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    mod_id = identifiers.get("nexusModId") or attributes.get("modId")
    file_id = identifiers.get("nexusFileId") or attributes.get("fileId")
    if not selection.get("identifiers", True):
        mod_id = None
        file_id = None
    domain = _vortex_game_domain(game_id, metadata)
    materialized = archive_materialization if isinstance(archive_materialization, dict) else {}
    if archive_placeholder:
        # A queued placeholder records identity/provenance only. Metadata from
        # an old source download is not proof that the archive bytes exist.
        file_md5 = None
        file_size = None
    elif archive_materialization is not None:
        file_md5 = materialized.get("fileMD5")
        file_size = materialized.get("sizeBytes")
    else:
        file_md5 = (attributes.get("fileMD5") or archive.get("fileMD5") or preserved_download.get("fileMD5"))
        file_size = (attributes.get("fileSize") or archive.get("sizeBytes")
                     or metadata.get("fileSizeBytes") or preserved_download.get("size"))
    version = (record.get("version") or attributes.get("version") or metadata.get("fileVersion")) if selection.get("version", True) else None
    logical_name = attributes.get("logicalFileName") or metadata.get("logicalFileName") or Path(filename).stem
    source_record = record.get("source") if isinstance(record.get("source"), dict) else {}
    source_url = source_record.get("url") or attributes.get("url") or attributes.get("homepage")
    preserved_info = preserved_download.get("modInfo") if isinstance(preserved_download.get("modInfo"), dict) else {}
    source = normalize_source_kind(
        source_record.get("kind") or source_record.get("name") or attributes.get("source") or preserved_info.get("source"),
        source_url, mod_id,
    )
    if not selection.get("source", True):
        source = "other"
    elif source == "website" and not has_positive_nexus_id(identifiers.get("nexusModId")):
        # Stale companion Nexus identifiers must not create a phantom NXM row
        # for a website-sourced mod. The canonical record identifiers still win.
        mod_id = None
        file_id = None
    details: dict[str, Any] = {}
    detail_keys = ["author", "description"]
    if selection.get("source", True):
        detail_keys.extend(("homepage", "url"))
    if selection.get("categories", True):
        detail_keys.append("category")
    source_page = source_url
    for key in detail_keys:
        value = attributes.get(key)
        if key in {"homepage", "url"} and value in (None, ""):
            value = source_page
        if value not in (None, ""):
            safe_value = sanitize_collection_value(value, key=key) if key in {"homepage", "url"} else value
            if safe_value not in (None, ""):
                details[key] = safe_value
    if file_id not in (None, ""):
        details["fileId"] = str(file_id)
    if mod_id not in (None, ""):
        details["modId"] = str(mod_id)
    source_uri = None
    if (selection.get("source", True) and source.casefold() == "nexus"
            and mod_id not in (None, "") and file_id not in (None, "")):
        source_uri = f"nxm://{domain}/mods/{mod_id}/files/{file_id}"
    meta: dict[str, Any] = {
        "archived": bool(metadata.get("archived", False)),
        "details": details,
        "domainName": domain,
        "fileName": filename,
        "gameId": game_id,
        "logicalFileName": str(logical_name),
        "source": source,
        "status": str(metadata.get("status") or "published"),
    }
    if file_md5:
        meta["fileMD5"] = str(file_md5)
    if file_size not in (None, ""):
        try:
            meta["fileSizeBytes"] = int(file_size)
        except (TypeError, ValueError):
            pass
    if version not in (None, ""):
        meta["fileVersion"] = str(version)
    if source_uri:
        meta["sourceURI"] = source_uri
    nexus_ids: dict[str, Any] = {}
    if source.casefold() == "nexus":
        if file_id not in (None, ""):
            try:
                nexus_ids["fileId"] = int(file_id)
            except (TypeError, ValueError):
                nexus_ids["fileId"] = file_id
        nexus_ids["gameId"] = domain
        if mod_id not in (None, ""):
            try:
                nexus_ids["modId"] = int(mod_id)
            except (TypeError, ValueError):
                nexus_ids["modId"] = mod_id
    preserved_games = preserved_download.get("game")
    game_values = [str(value) for value in preserved_games if isinstance(value, str)] if isinstance(preserved_games, list) else []
    if game_id not in game_values:
        game_values.append(game_id)
    def nonnegative_size(value: Any, fallback: Any) -> int:
        try:
            parsed = int(value if value not in (None, "") else fallback or 0)
            return max(0, parsed)
        except (TypeError, ValueError):
            return max(0, int(fallback or 0))
    download: dict[str, Any] = {
        "fileTime": int(
            timestamp_ms if archive_placeholder else
            (materialized.get("fileTime") or preserved_download.get("fileTime") or archive.get("fileTime") or timestamp_ms)
        ),
        "game": game_values,
        "installed": {"gameId": game_id, "modId": mod_key},
        "localPath": str(materialized.get("localFileName") or filename),
        "modInfo": {"meta": meta, "source": source},
        "received": 0 if archive_placeholder else nonnegative_size(
            file_size if materialized else preserved_download.get("received"), file_size,
        ),
        "size": 0 if archive_placeholder else nonnegative_size(
            file_size if materialized else preserved_download.get("size"), file_size,
        ),
        # A placeholder is deliberately Pending/queued, never Finished. It
        # contains no fabricated MD5, size, or received-byte information.
        "state": (
            "queued" if archive_placeholder else
            "finished" if materialized and file_md5 and file_size is not None else
            str(preserved_download.get("state") or "finished")
        ),
        "urls": [],
    }
    if file_md5:
        download["fileMD5"] = str(file_md5)
    if nexus_ids:
        download["modInfo"]["nexus"] = {"ids": nexus_ids}
    return download



def _selected_source_version(record: dict[str, Any]) -> str | None:
    """Return the source mod version without confusing it with the archive's name."""
    version = record.get("version")
    if version in (None, ""):
        attributes, preserved_download = _vortex_source_metadata(record)
        version = attributes.get("version")
        if version in (None, ""):
            info = preserved_download.get("modInfo") if isinstance(preserved_download.get("modInfo"), dict) else {}
            meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
            version = meta.get("fileVersion")
    if version in (None, ""):
        return None
    value = str(version).strip()
    return value or None


def _updated_existing_download_version(
    existing_download: dict[str, Any], source_record: dict[str, Any],
    transfer_selection: dict[str, Any] | None, logger: logging.Logger,
    mod_key: str,
) -> dict[str, Any] | None:
    """Copy an existing Vortex download row and update only its selected version."""
    selection = normalize_selection(transfer_selection)
    if not selection.get("version", True):
        return None
    incoming_version = _selected_source_version(source_record)
    if incoming_version is None:
        return None
    updated = deepcopy(existing_download)
    mod_info = updated.get("modInfo") if isinstance(updated.get("modInfo"), dict) else {}
    updated["modInfo"] = mod_info
    meta = mod_info.get("meta") if isinstance(mod_info.get("meta"), dict) else {}
    mod_info["meta"] = meta
    old_version = meta.get("fileVersion")
    if str(old_version or "") == incoming_version:
        return None
    meta["fileVersion"] = incoming_version
    logger.info(
        "Updated existing Vortex download version from MO2 metadata: mod=%s old_version=%r new_version=%r",
        mod_key, old_version, incoming_version,
    )
    return updated


def _attach_download_metadata(record: dict[str, Any], mod_key: str, game_id: str,
                              timestamp_ms: int, existing_downloads: dict[str, Any],
                              new_downloads: dict[str, Any], used_ids: set[str],
                              logger: logging.Logger,
                              transfer_selection: dict[str, Any] | None = None,
                              updated_downloads: dict[str, Any] | None = None,
                              archive_materialization: dict[str, Any] | None = None,
                              archive_placeholder: bool = False) -> str | None:
    """Attach archiveId/download rows without overwriting an existing download."""
    selection = normalize_selection(transfer_selection)
    if not selection.get("archive", True):
        logger.info(
            "Archive/download metadata skipped by Profile Transfer > Data > Mod metadata > Archive: mod=%s",
            record.get("name") or mod_key,
        )
        return None
    transfer_ext = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex_ext = transfer_ext.get("vortex") if isinstance(transfer_ext.get("vortex"), dict) else {}
    metadata, preserved_download = _vortex_source_metadata(record)
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    filename = archive.get("fileName") or metadata.get("fileName") or preserved_download.get("localPath")
    if not filename:
        return None
    if archive_materialization is not None:
        materialized = archive_materialization if isinstance(archive_materialization, dict) else {}
        materialized_status = str(materialized.get("status") or "")
        materialized_md5 = str(materialized.get("fileMD5") or "")
        try:
            materialized_size = int(materialized.get("sizeBytes"))
        except (TypeError, ValueError):
            materialized_size = -1
        if (materialized_status not in {
                "copied_and_verified_to_vortex_downloads",
                "reused_identical_vortex_archive",
                "reused_identical_vortex_archive_renamed",
            }
                or re.fullmatch(r"[0-9a-fA-F]{32}", materialized_md5) is None
                or materialized_size < 0
                or not materialized.get("localFileName")
                or not materialized.get("targetPath")):
            logger.warning(
                "Refusing to create a Vortex download row without a verified archive file: mod=%s status=%s md5_present=%s size=%s",
                mod_key, materialized_status, bool(materialized_md5), materialized.get("sizeBytes"),
            )
            return None
    existing_id = record.get("archiveId") or vortex_ext.get("archiveId")
    archive_id = str(existing_id) if existing_id else ""
    if archive_id and archive_id in existing_downloads:
        current = existing_downloads.get(archive_id) if isinstance(existing_downloads.get(archive_id), dict) else {}
        current_installed = current.get("installed") if isinstance(current.get("installed"), dict) else {}
        current_info = current.get("modInfo") if isinstance(current.get("modInfo"), dict) else {}
        current_meta = current_info.get("meta") if isinstance(current_info.get("meta"), dict) else {}
        expected_name = Path(str(filename).replace("\\", "/")).name.casefold()
        actual_name = str(current_meta.get("fileName") or current.get("localPath") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
        materialized = archive_materialization if isinstance(archive_materialization, dict) else {}
        expected_md5 = str(materialized.get("fileMD5") or metadata.get("fileMD5") or archive.get("fileMD5") or "").casefold()
        actual_md5 = str(current.get("fileMD5") or current_meta.get("fileMD5") or "").casefold()
        same_archive = bool(expected_name and actual_name == expected_name
                            and (bool(expected_md5 and actual_md5 and expected_md5 == actual_md5)
                                 if materialized else (not expected_md5 or not actual_md5 or expected_md5 == actual_md5)))
        same_download = str(current_installed.get("modId") or "") == mod_key and same_archive
        if same_download:
            if updated_downloads is not None:
                updated = _updated_existing_download_version(
                    current, record, transfer_selection, logger, mod_key,
                )
                if updated is not None:
                    updated_downloads[archive_id] = updated
            return archive_id
        logger.warning("Source archiveId %s already belongs to a different Vortex download record; allocating a new ID for mod %s", archive_id, mod_key)
        archive_id = ""
    if archive_id and archive_id in new_downloads:
        pending = new_downloads.get(archive_id) if isinstance(new_downloads.get(archive_id), dict) else {}
        pending_installed = pending.get("installed") if isinstance(pending.get("installed"), dict) else {}
        if str(pending_installed.get("modId") or "") == mod_key:
            return archive_id
        logger.warning(
            "Source archiveId %s was already assigned to another mod in this transfer; allocating a separate download record for %s",
            archive_id, mod_key,
        )
        archive_id = ""
    if not archive_id or archive_id in used_ids:
        archive_id = _vortex_archive_id(used_ids)
    else:
        used_ids.add(archive_id)
    new_downloads[archive_id] = _build_vortex_download_record(
        record, mod_key, game_id, timestamp_ms, archive_id, transfer_selection,
        archive_materialization=archive_materialization,
        archive_placeholder=archive_placeholder,
    )
    return archive_id


def _preserved_rule_vortex_key(record: dict[str, Any]) -> str | None:
    """Return the original Vortex mod key carried by one MO2 source record.

    This is provenance identity only. Do not substitute a display name,
    archive name, Nexus ID, or the MO2 manifest ID when the key is absent.
    """
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    value = (vortex.get("vortexModKey") or provenance.get("vortexModKey")
             or other.get("vortexModKey") or identifiers.get("vortexModKey")
             or metadata.get("vortexModKey"))
    text = str(value or "").strip()
    return text or None


def _vortex_source_file_conflict_pairs(
    file_conflict_analysis: dict[str, Any] | None,
    records_by_ref: dict[str, dict[str, Any]],
    mapped_source_refs: set[str],
    mod_id_by_ref: dict[str, str],
    logger: logging.Logger,
) -> set[tuple[str, str]]:
    """Return only unambiguous Vortex source file-winner pairs.

    ``fileConflictAnalysis`` is calculated from active staged-file inventories.
    When a current deployment manifest is available for the selected active
    profile, its per-file source owner is preferred. Otherwise only complete,
    consistent explicit ``fileOverrides`` can establish a global order. Never
    infer a direction from alphabetical order or mere file overlap.

    Each returned tuple is ``(winner_source_ref, loser_source_ref)``. Source
    Vortex keys are used only to resolve the source records in this bundle;
    rule writing later uses the central source-ref -> destination-id mapping.
    """
    if not isinstance(file_conflict_analysis, dict):
        logger.info("Vortex source file-winner analysis is unavailable; no inferred global conflict rules will be created")
        return set()

    active_mapped = {
        str(ref).strip() for ref in mapped_source_refs
        if str(ref).strip() and str(ref).strip() in mod_id_by_ref
    }
    refs_by_vortex_key: dict[str, list[str]] = {}
    for source_ref in active_mapped:
        record = records_by_ref.get(source_ref)
        if not isinstance(record, dict):
            continue
        source_key = _preserved_rule_vortex_key(record)
        if source_key:
            refs_by_vortex_key.setdefault(source_key, []).append(source_ref)

    pairs: set[tuple[str, str]] = set()
    skipped_incomplete = 0
    skipped_mixed = 0
    skipped_unmapped = 0
    skipped_ambiguous = 0
    skipped_same_target = 0
    deployment_winner_pairs = 0
    override_winner_pairs = 0
    raw_pairs = file_conflict_analysis.get("pairs")
    for item in raw_pairs if isinstance(raw_pairs, list) else []:
        if not isinstance(item, dict):
            continue
        if item.get("inventoryComplete") is not True:
            skipped_incomplete += 1
            continue
        try:
            shared = int(item.get("sharedFileCount", 0) or 0)
            left_wins = int(item.get("leftWinsCount", 0) or 0)
            right_wins = int(item.get("rightWinsCount", 0) or 0)
            both = int(item.get("bothOverrideCount", 0) or 0)
            unresolved = int(item.get("unresolvedCount", 0) or 0)
            left_deployed = int(item.get("leftDeploymentWinsCount", 0) or 0)
            right_deployed = int(item.get("rightDeploymentWinsCount", 0) or 0)
            deployment_unresolved = int(item.get("deploymentUnresolvedCount", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            skipped_mixed += 1
            continue
        if shared <= 0:
            continue

        # When the selected source profile is the currently deployed profile,
        # vortex.deployment.json is stronger evidence than fileOverrides: it
        # records which source actually supplied every deployed relative path.
        # Use it only when every shared path belongs to exactly one endpoint.
        # A mixed/third-party/merged winner must never be flattened to a global
        # order, even if the remaining explicit overrides happen to look tidy.
        if file_conflict_analysis.get("deploymentEvidenceAvailable") is True:
            if left_deployed == shared and right_deployed == 0 and deployment_unresolved == 0:
                winner_key = str(item.get("leftVortexModId") or "").strip()
                loser_key = str(item.get("rightVortexModId") or "").strip()
                deployment_winner_pairs += 1
            elif right_deployed == shared and left_deployed == 0 and deployment_unresolved == 0:
                winner_key = str(item.get("rightVortexModId") or "").strip()
                loser_key = str(item.get("leftVortexModId") or "").strip()
                deployment_winner_pairs += 1
            elif left_deployed or right_deployed or deployment_unresolved:
                skipped_mixed += 1
                continue
            elif left_wins == shared and right_wins == 0 and both == 0 and unresolved == 0:
                # Manifest has no owner data for this pair; explicit and
                # complete per-file user overrides remain valid evidence.
                winner_key = str(item.get("leftVortexModId") or "").strip()
                loser_key = str(item.get("rightVortexModId") or "").strip()
                override_winner_pairs += 1
            elif right_wins == shared and left_wins == 0 and both == 0 and unresolved == 0:
                winner_key = str(item.get("rightVortexModId") or "").strip()
                loser_key = str(item.get("leftVortexModId") or "").strip()
                override_winner_pairs += 1
            else:
                skipped_mixed += 1
                continue
        elif left_wins == shared and right_wins == 0 and both == 0 and unresolved == 0:
            winner_key = str(item.get("leftVortexModId") or "").strip()
            loser_key = str(item.get("rightVortexModId") or "").strip()
            override_winner_pairs += 1
        elif right_wins == shared and left_wins == 0 and both == 0 and unresolved == 0:
            winner_key = str(item.get("rightVortexModId") or "").strip()
            loser_key = str(item.get("leftVortexModId") or "").strip()
            override_winner_pairs += 1
        else:
            # Mixed winners, ties and unresolved files cannot be compressed
            # into one global before/after relationship.
            skipped_mixed += 1
            continue
        winner_refs = refs_by_vortex_key.get(winner_key, [])
        loser_refs = refs_by_vortex_key.get(loser_key, [])
        if len(winner_refs) != 1 or len(loser_refs) != 1:
            if not winner_refs or not loser_refs:
                skipped_unmapped += 1
            else:
                skipped_ambiguous += 1
            continue
        winner_ref, loser_ref = winner_refs[0], loser_refs[0]
        if winner_ref == loser_ref or mod_id_by_ref.get(winner_ref) == mod_id_by_ref.get(loser_ref):
            skipped_same_target += 1
            continue
        pairs.add((winner_ref, loser_ref))

    logger.info(
        "Vortex source file-winner analysis: source_pairs=%d mapped_winner_pairs=%d deployment_winner_pairs=%d explicit_override_winner_pairs=%d skipped_mixed_or_unresolved=%d skipped_incomplete_inventory=%d skipped_unmapped=%d skipped_ambiguous=%d skipped_same_target=%d; no arbitrary folder-order priorities were inferred",
        len(raw_pairs) if isinstance(raw_pairs, list) else 0, len(pairs), deployment_winner_pairs,
        override_winner_pairs, skipped_mixed, skipped_incomplete, skipped_unmapped,
        skipped_ambiguous, skipped_same_target,
    )
    return pairs


def _target_profile_mod_records(
    target_profile_mod_ids: set[str],
    new_mods: dict[str, Any],
    existing_mods: dict[str, Any],
    logger: logging.Logger,
) -> dict[str, Any]:
    """Return only mod records already selected for the prepared target profile.

    The caller supplies the target IDs from the profile's existing ``mod_state``
    membership map. This deliberately reuses the result of the source active-only
    scan and the single matching pass; it does not rescan Vortex or rematch mods.
    ``new_mods`` takes precedence because it contains the selected, merged target
    record which will be written by this transfer.
    """
    profile_records: dict[str, Any] = {}
    missing: list[str] = []
    for raw_key in sorted({str(value).strip() for value in target_profile_mod_ids if str(value).strip()}, key=str.casefold):
        record = new_mods.get(raw_key)
        if not isinstance(record, dict):
            record = existing_mods.get(raw_key)
        if isinstance(record, dict):
            profile_records[raw_key] = record
        else:
            missing.append(raw_key)
    if missing:
        logger.warning(
            "Target-profile dependency validation could not load %d already-selected profile mod record(s); no global inactive-mod scan was used: %s",
            len(missing), ", ".join(missing[:20]),
        )
    logger.debug(
        "Target-profile dependency graph reused prepared membership: members=%d records=%d missing_records=%d",
        len(target_profile_mod_ids), len(profile_records), len(missing),
    )
    return profile_records


def _mo2_profile_priority_sort_key(entry: dict[str, Any]) -> tuple[int, int, str]:
    """Sort valid MO2 priorities numerically and keep malformed entries last.

    A malformed/missing value must remain visible to the overwrite diagnostic
    as ambiguous; it must not abort the transfer before that diagnostic can
    explain why no winner was inferred.
    """
    raw_priority = entry.get("priority")
    source_ref = str(entry.get("modRef") or "").strip()
    try:
        if isinstance(raw_priority, bool) or raw_priority is None or str(raw_priority).strip() == "":
            raise ValueError("missing MO2 priority")
        return (0, int(raw_priority), source_ref.casefold())
    except (TypeError, ValueError, OverflowError):
        return (1, 0, source_ref.casefold())


def _build_mo2_overwrite_analysis(
    ordered_entries: list[dict[str, Any]],
    path_owners: dict[str, list[str]],
    path_display_by_key: dict[str, str],
    records_by_ref: dict[str, dict[str, Any]],
    mod_id_by_ref: dict[str, str],
    ref_priority: dict[str, int],
    invalid_priority_refs: set[str],
    *,
    scan_stats: dict[str, Any] | None = None,
    target_file_materialization_by_ref: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], set[tuple[str, str]], dict[tuple[str, str], set[str]]]:
    """Describe every overlapping MO2 file and derive only priority-proven edges.

    MO2's left-pane priority is the ordering authority: a larger number is
    later and therefore overwrites a lower-priority mod for the same deployed
    relative path. The returned conflict pairs are (lower_ref, higher_ref),
    while Vortex graph edges use (winner_target_key, loser_target_key).
    """
    pair_rows: dict[tuple[str, str], dict[str, Any]] = {}
    conflicting_files: list[dict[str, Any]] = []
    ambiguous_files: list[dict[str, Any]] = []
    conflict_pairs: set[tuple[str, str]] = set()
    target_edges: dict[tuple[str, str], set[str]] = {}
    total_conflicting_paths = 0

    entry_by_ref = {
        str(item.get("modRef") or "").strip(): item
        for item in ordered_entries if isinstance(item, dict) and str(item.get("modRef") or "").strip()
    }

    def owner_payload(source_ref: str) -> dict[str, Any]:
        entry = entry_by_ref.get(source_ref, {})
        record = records_by_ref.get(source_ref, {})
        return {
            "sourceRef": source_ref,
            "name": str(record.get("name") or entry.get("targetName") or source_ref),
            "priority": ref_priority.get(source_ref),
            "targetModKey": mod_id_by_ref.get(source_ref),
            "targetFileMaterialization": deepcopy(
                (target_file_materialization_by_ref or {}).get(source_ref)
                or {"mode": "not_mapped_to_vortex", "sourceFilesStaged": False}
            ),
        }

    for path_key, raw_owners in sorted(path_owners.items(), key=lambda item: item[0].casefold()):
        owners = sorted({str(value).strip() for value in raw_owners if str(value).strip()}, key=str.casefold)
        if len(owners) < 2:
            continue
        total_conflicting_paths += 1
        owner_details = [owner_payload(ref) for ref in owners]
        missing_priority = [owner for owner in owner_details if owner["priority"] is None]
        priorities = [owner["priority"] for owner in owner_details if owner["priority"] is not None]
        duplicate_priority_values = sorted({value for value in priorities if priorities.count(value) > 1})
        path_text = str(path_display_by_key.get(path_key) or path_key).replace("\\", "/")
        if missing_priority or duplicate_priority_values:
            reason = "missing_mo2_priority" if missing_priority else "duplicate_mo2_priority"
            ambiguous_files.append({
                "path": path_text,
                "reason": reason,
                "owners": owner_details,
                "duplicatePriorityValues": duplicate_priority_values,
            })
            conflicting_files.append({
                "path": path_text,
                "status": "ambiguous_priority",
                "winner": None,
                "overwrittenMods": [],
                "owners": owner_details,
                "reason": reason,
            })
            continue

        ordered_owners = sorted(owner_details, key=lambda item: (int(item["priority"]), str(item["sourceRef"]).casefold()))
        winner = ordered_owners[-1]
        overwritten = list(reversed(ordered_owners[:-1]))
        conflicting_files.append({
            "path": path_text,
            "status": "resolved",
            "winner": deepcopy(winner),
            "overwrittenMods": [deepcopy(item) for item in overwritten],
            "owners": owner_details,
        })
        for left_index, lower in enumerate(ordered_owners):
            for higher in ordered_owners[left_index + 1:]:
                lower_ref = str(lower["sourceRef"])
                higher_ref = str(higher["sourceRef"])
                pair_key = (lower_ref, higher_ref)
                pair = pair_rows.get(pair_key)
                if pair is None:
                    lower_target = mod_id_by_ref.get(lower_ref)
                    higher_target = mod_id_by_ref.get(higher_ref)
                    if not lower_target or not higher_target:
                        mapping_status = "missing_target_mapping"
                    elif str(lower_target) == str(higher_target):
                        mapping_status = "both_sources_map_to_same_target"
                    else:
                        mapping_status = "mapped"
                        target_edges.setdefault((str(higher_target), str(lower_target)), set()).add(path_text)
                    pair = {
                        "loserSourceRef": lower_ref,
                        "loserMod": str(lower.get("name") or lower_ref),
                        "loserPriority": int(lower["priority"]),
                        "loserTargetModKey": str(lower_target) if lower_target else None,
                        "winnerSourceRef": higher_ref,
                        "winnerMod": str(higher.get("name") or higher_ref),
                        "winnerPriority": int(higher["priority"]),
                        "winnerTargetModKey": str(higher_target) if higher_target else None,
                        "loserTargetFileMaterialization": deepcopy(lower.get("targetFileMaterialization") or {}),
                        "winnerTargetFileMaterialization": deepcopy(higher.get("targetFileMaterialization") or {}),
                        "sharedFileCount": 0,
                        "sharedFiles": [],
                        "targetMappingStatus": mapping_status,
                        "relationship": "winner_overwrites_loser",
                        "vortexRuleStatus": (
                            "pending" if mapping_status == "mapped" else
                            "same_target_mapping" if mapping_status == "both_sources_map_to_same_target" else
                            "unresolved_target_mapping"
                        ),
                    }
                    pair_rows[pair_key] = pair
                pair["sharedFiles"].append(path_text)
                pair["sharedFileCount"] += 1
                if pair.get("targetMappingStatus") == "mapped":
                    conflict_pairs.add(pair_key)
                winner_target = pair.get("winnerTargetModKey")
                loser_target = pair.get("loserTargetModKey")
                if (pair.get("targetMappingStatus") == "mapped" and winner_target and loser_target):
                    target_edges.setdefault((str(winner_target), str(loser_target)), set()).add(path_text)

    pairs = sorted(pair_rows.values(), key=lambda item: (
        str(item.get("loserMod") or "").casefold(),
        str(item.get("winnerMod") or "").casefold(),
    ))
    for pair in pairs:
        pair["sharedFiles"] = sorted(set(pair.get("sharedFiles") or []), key=str.casefold)

    # A per-mod index makes the overwrite report directly actionable: it shows
    # what each mod overwrites and which other mods overwrite it, not just a
    # flat list of pairwise file collisions.
    mod_summary_by_ref: dict[str, dict[str, Any]] = {}
    for entry in ordered_entries:
        if not isinstance(entry, dict):
            continue
        source_ref = str(entry.get("modRef") or "").strip()
        if not source_ref:
            continue
        payload = owner_payload(source_ref)
        mod_summary_by_ref[source_ref] = {
            **payload,
            "overwrites": [],
            "overwrittenBy": [],
            "overwritesModCount": 0,
            "overwrittenByModCount": 0,
            "overwritesFileCount": 0,
            "overwrittenByFileCount": 0,
        }
    for pair in pairs:
        winner_ref = str(pair.get("winnerSourceRef") or "")
        loser_ref = str(pair.get("loserSourceRef") or "")
        winner_summary = mod_summary_by_ref.get(winner_ref)
        loser_summary = mod_summary_by_ref.get(loser_ref)
        if winner_summary is not None:
            winner_summary["overwrites"].append({
                "modRef": loser_ref,
                "mod": pair.get("loserMod"),
                "priority": pair.get("loserPriority"),
                "targetModKey": pair.get("loserTargetModKey"),
                "sharedFileCount": pair.get("sharedFileCount", 0),
                "sharedFiles": list(pair.get("sharedFiles") or []),
                "targetMappingStatus": pair.get("targetMappingStatus"),
                "vortexRuleStatus": pair.get("vortexRuleStatus"),
            })
            winner_summary["overwritesModCount"] += 1
            winner_summary["overwritesFileCount"] += int(pair.get("sharedFileCount") or 0)
        if loser_summary is not None:
            loser_summary["overwrittenBy"].append({
                "modRef": winner_ref,
                "mod": pair.get("winnerMod"),
                "priority": pair.get("winnerPriority"),
                "targetModKey": pair.get("winnerTargetModKey"),
                "sharedFileCount": pair.get("sharedFileCount", 0),
                "sharedFiles": list(pair.get("sharedFiles") or []),
                "targetMappingStatus": pair.get("targetMappingStatus"),
                "vortexRuleStatus": pair.get("vortexRuleStatus"),
            })
            loser_summary["overwrittenByModCount"] += 1
            loser_summary["overwrittenByFileCount"] += int(pair.get("sharedFileCount") or 0)
    mod_summaries = sorted(mod_summary_by_ref.values(), key=lambda item: (
        int(item.get("priority") if item.get("priority") is not None else -1),
        str(item.get("name") or "").casefold(),
    ))
    for summary in mod_summaries:
        summary["overwrites"].sort(key=lambda item: str(item.get("mod") or "").casefold())
        summary["overwrittenBy"].sort(key=lambda item: str(item.get("mod") or "").casefold())
        # Distinguish unique paths from pairwise file relationships. With three
        # mods sharing one path, the winner has two overwrite relationships but
        # only one unique overwritten path.
        summary["overwritesFileRelationshipCount"] = summary["overwritesFileCount"]
        summary["overwrittenByFileRelationshipCount"] = summary["overwrittenByFileCount"]
        summary["overwritesFileCount"] = len({
            str(path) for relation in summary["overwrites"]
            for path in relation.get("sharedFiles", [])
        })
        summary["overwrittenByFileCount"] = len({
            str(path) for relation in summary["overwrittenBy"]
            for path in relation.get("sharedFiles", [])
        })

    stats = scan_stats if isinstance(scan_stats, dict) else {}
    total_scanned = sum(len({str(value).strip() for value in owners if str(value).strip()}) for owners in path_owners.values())
    scan_status = str(stats.get("status") or "complete")
    analysis = {
        "schemaVersion": 1,
        "status": scan_status,
        "priorityStatus": "ambiguous" if ambiguous_files else "complete",
        "orderingAuthority": "MO2 numeric left-pane priority",
        "interpretation": (
            "For every same-path collision, the mod with the larger numeric MO2 priority is the winner. "
            "The report records the full shared relative path, all source mods and whether each matched Vortex staging folder was reused unchanged or staged from MO2 in this run. "
            "Pairs with missing or duplicate priorities are reported but do not create Vortex ordering rules. "
            "Where an existing Vortex folder was reused unchanged, overwrite evidence describes MO2 source content and is not a byte-for-byte verification of that existing Vortex folder."
        ),
        "scannedMods": int(stats.get("scannedMods", len(ordered_entries))),
        "modsWithoutSourceFolder": list(stats.get("modsWithoutSourceFolder") or []),
        "fileEntries": int(stats.get("fileEntries", total_scanned)),
        "skippedReparsePoints": int(stats.get("skippedReparsePoints", 0)),
        "hiddenFilesExcluded": int(stats.get("hiddenFilesExcluded", 0)),
        "conflictingFilePaths": total_conflicting_paths,
        "resolvedPairCount": sum(1 for pair in pairs if pair.get("targetMappingStatus") == "mapped"),
        "unmappedPairCount": sum(1 for pair in pairs if pair.get("targetMappingStatus") == "missing_target_mapping"),
        "sameTargetMappingPairCount": sum(1 for pair in pairs if pair.get("targetMappingStatus") == "both_sources_map_to_same_target"),
        "modsWithOverwrites": sum(1 for item in mod_summaries if item.get("overwritesModCount", 0) > 0),
        "modsOverwritten": sum(1 for item in mod_summaries if item.get("overwrittenByModCount", 0) > 0),
        "ambiguousConflictPaths": len(ambiguous_files),
        "mods": mod_summaries,
        "modsMissingPriority": sorted(invalid_priority_refs, key=str.casefold),
        "pairs": pairs,
        "conflictingFiles": conflicting_files,
        "ambiguousFiles": ambiguous_files,
    }
    return analysis, conflict_pairs, target_edges


def _refresh_mo2_overwrite_analysis_statuses(analysis: dict[str, Any]) -> None:
    """Propagate final Vortex rule outcomes into every overwrite report view."""
    pairs = [item for item in analysis.get("pairs", []) if isinstance(item, dict)]
    pair_by_refs = {
        (str(item.get("loserSourceRef") or ""), str(item.get("winnerSourceRef") or "")): item
        for item in pairs
    }
    for mod_summary in analysis.get("mods", []):
        if not isinstance(mod_summary, dict):
            continue
        source_ref = str(mod_summary.get("sourceRef") or "")
        for relation in mod_summary.get("overwrites", []):
            if not isinstance(relation, dict):
                continue
            pair = pair_by_refs.get((str(relation.get("modRef") or ""), source_ref))
            if pair is not None:
                relation["vortexRuleStatus"] = pair.get("vortexRuleStatus")
                relation["targetMappingStatus"] = pair.get("targetMappingStatus")
        for relation in mod_summary.get("overwrittenBy", []):
            if not isinstance(relation, dict):
                continue
            pair = pair_by_refs.get((source_ref, str(relation.get("modRef") or "")))
            if pair is not None:
                relation["vortexRuleStatus"] = pair.get("vortexRuleStatus")
                relation["targetMappingStatus"] = pair.get("targetMappingStatus")
    for file_row in analysis.get("conflictingFiles", []):
        if not isinstance(file_row, dict) or file_row.get("status") != "resolved":
            continue
        winner = file_row.get("winner") if isinstance(file_row.get("winner"), dict) else {}
        winner_ref = str(winner.get("sourceRef") or "")
        for overwritten in file_row.get("overwrittenMods", []):
            if not isinstance(overwritten, dict):
                continue
            pair = pair_by_refs.get((str(overwritten.get("sourceRef") or ""), winner_ref))
            if pair is not None:
                overwritten["vortexRuleStatus"] = pair.get("vortexRuleStatus")
                overwritten["targetMappingStatus"] = pair.get("targetMappingStatus")


def _write_mo2_overwrite_analysis_files(
    output_dir: Path, timestamp: str, analysis: dict[str, Any], logger: logging.Logger,
) -> dict[str, str]:
    """Write portable JSON and row-per-file CSV evidence outside the MO2 instance."""
    safe_analysis = sanitize_diagnostic_value(analysis)
    json_path = output_dir / f"mo2_overwrite_analysis_{timestamp}.json"
    csv_path = output_dir / f"mo2_overwrite_analysis_{timestamp}.csv"
    json_path.write_text(json.dumps(safe_analysis, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    fields = [
        "status", "file_path", "winner_mod", "winner_priority", "winner_target_mod_key",
        "loser_mod", "loser_priority", "loser_target_mod_key", "winner_target_file_mode",
        "loser_target_file_mode", "winner_source_files_staged", "loser_source_files_staged",
        "shared_file_count", "target_mapping_status", "vortex_rule_status", "reason",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for pair in analysis.get("pairs", []):
            if not isinstance(pair, dict):
                continue
            for shared_file in pair.get("sharedFiles", []):
                mapping_status = str(pair.get("targetMappingStatus") or "unknown")
                writer.writerow(sanitize_diagnostic_value({
                    "status": "priority_resolved" if mapping_status == "mapped" else f"priority_resolved_{mapping_status}",
                    "file_path": shared_file,
                    "winner_mod": pair.get("winnerMod"),
                    "winner_priority": pair.get("winnerPriority"),
                    "winner_target_mod_key": pair.get("winnerTargetModKey"),
                    "loser_mod": pair.get("loserMod"),
                    "loser_priority": pair.get("loserPriority"),
                    "loser_target_mod_key": pair.get("loserTargetModKey"),
                    "winner_target_file_mode": (pair.get("winnerTargetFileMaterialization") or {}).get("mode"),
                    "loser_target_file_mode": (pair.get("loserTargetFileMaterialization") or {}).get("mode"),
                    "winner_source_files_staged": (pair.get("winnerTargetFileMaterialization") or {}).get("sourceFilesStaged"),
                    "loser_source_files_staged": (pair.get("loserTargetFileMaterialization") or {}).get("sourceFilesStaged"),
                    "shared_file_count": pair.get("sharedFileCount"),
                    "target_mapping_status": pair.get("targetMappingStatus"),
                    "vortex_rule_status": pair.get("vortexRuleStatus"),
                }))
        for item in analysis.get("ambiguousFiles", []):
            if not isinstance(item, dict):
                continue
            owners = item.get("owners") if isinstance(item.get("owners"), list) else []
            writer.writerow(sanitize_diagnostic_value({
                "status": "ambiguous_priority",
                "file_path": item.get("path"),
                "winner_mod": "",
                "loser_mod": "; ".join(str(owner.get("name") or owner.get("sourceRef") or "") for owner in owners if isinstance(owner, dict)),
                "target_mapping_status": "not_inferred",
                "reason": item.get("reason"),
            }))
    logger.info(
        "MO2 overwrite evidence exported: pairs=%d conflicting_paths=%d json=%s csv=%s",
        len(analysis.get("pairs", [])), int(analysis.get("conflictingFilePaths", 0)), json_path, csv_path,
    )
    return {"json": str(json_path), "csv": str(csv_path)}


def _normalize_deployed_relative_path(value: Any) -> str:
    """Normalize a deployed relative path without stripping dot-file names."""
    normalized = str(value or "").replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.strip("/").casefold()


def _find_directed_graph_path(
    graph: dict[str, set[str]], start: str, target: str,
) -> list[str] | None:
    """Return one deterministic directed path, without recursion."""
    start, target = str(start), str(target)
    if start == target:
        return [start]
    pending = [start]
    parent: dict[str, str | None] = {start: None}
    cursor = 0
    while cursor < len(pending):
        node = pending[cursor]
        cursor += 1
        for neighbor in sorted(graph.get(node, set()), key=str.casefold):
            neighbor = str(neighbor)
            if neighbor in parent:
                continue
            parent[neighbor] = node
            if neighbor == target:
                path = [target]
                current: str | None = target
                while current is not None:
                    current = parent[current]
                    if current is not None:
                        path.append(current)
                path.reverse()
                return path
            pending.append(neighbor)
    return None


def _apply_mo2_priority_conflict_rule(
    lower_priority_key: str,
    higher_priority_key: str,
    new_mods: dict[str, Any],
    rule_graph: dict[str, set[str]],
) -> str:
    """Encode one MO2 file conflict using MO2's numeric priority semantics.

    A larger MO2 left-pane priority is later in the overwrite order. Therefore
    the higher-priority Vortex mod must be ``after`` the lower-priority mod.
    The graph passed here contains accepted global ordering rules for the active
    target profile, including preserved destination rules and rules already
    added from this transfer. Pre-existing destination rules are never rewritten.
    """
    lower_key = str(lower_priority_key)
    higher_key = str(higher_priority_key)
    if not lower_key or not higher_key or lower_key == higher_key:
        return "same-target"

    # Vortex graph edges point from the winning/later mod to the losing/earlier
    # mod. Vortex' mod-dependency-manager checks each detected file-conflict
    # pair for a DIRECT before/after/conflicts rule between those two mod IDs;
    # it does not treat a transitive path through a third mod as resolving that
    # pair. Therefore an existing path in the correct direction is not enough:
    # preserve an existing direct edge, but create a direct edge for every
    # MO2 file-conflict pair even when that edge is already transitively implied.
    if lower_key in rule_graph.get(higher_key, set()):
        return "already-represented"
    # A path in the opposite direction would make the required direct edge
    # cyclic, so retain that conflict rather than silently reversing MO2 priority.
    if graph_has_path(rule_graph, lower_key, higher_key):
        return "opposite-priority-edge"

    if higher_key in new_mods:
        owner_key = higher_key
        rule = {"type": "after", "reference": {"id": lower_key}}
    elif lower_key in new_mods:
        # The later mod is already installed but not part of the patch; express
        # the same relation from the lower mod's record using ``before``.
        owner_key = lower_key
        rule = {"type": "before", "reference": {"id": higher_key}}
    else:
        return "unrepresented"

    owner_record = new_mods.get(owner_key)
    if not isinstance(owner_record, dict):
        return "unrepresented"
    owner_rules = owner_record.setdefault("rules", [])
    if not isinstance(owner_rules, list):
        owner_rules = []
        owner_record["rules"] = owner_rules

    already_stored = rule in owner_rules
    if not already_stored:
        owner_rules.append(rule)
    rule_graph.setdefault(higher_key, set()).add(lower_key)
    rule_graph.setdefault(lower_key, set())
    return "already-stored" if already_stored else "added"


def _initial_conflict_rule_graph(
    source_manager: str,
    target_mod_records: dict[str, Any],
    active_target_mod_ids: set[str],
) -> dict[str, set[str]]:
    """Build the graph used for new conflict rules for this transfer source.

    MO2 -> Vortex builds its graph explicitly from the selected target profile
    after preserved-rule conflict checks. Other source paths use the Vortex graph.
    """
    if str(source_manager or "").casefold() == "mo2":
        return {}
    return build_vortex_rule_graph(
        target_mod_records, active_mod_ids=active_target_mod_ids,
    )


def _vortex_cycle_record_identity(record_key: str, record: Any) -> tuple[str, str]:
    """Return the active Vortex display name and version for cycle diagnostics."""
    if not isinstance(record, dict):
        return record_key, "<no version in active record>"
    attributes = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
    nested_attributes = record.get("modAttributes") if isinstance(record.get("modAttributes"), dict) else {}
    name = (attributes.get("customFileName") or attributes.get("modName")
            or attributes.get("name") or nested_attributes.get("customFileName")
            or nested_attributes.get("modName") or record.get("name") or record_key)
    version = (attributes.get("version") or nested_attributes.get("version")
               or record.get("version") or record.get("modVersion"))
    return str(name), str(version).strip() if version not in (None, "") else "<no version in active record>"


def _log_vortex_rule_cycle_details(
    logger: logging.Logger, cycle_report: dict[str, Any],
    mod_records: dict[str, Any], active_mod_ids: set[str] | None, *, phase: str,
) -> None:
    """Log exact active-profile rules which form each reported cycle."""
    record_by_key = {str(key).strip(): value for key, value in mod_records.items()}
    cycle_groups: list[tuple[str, list[str]]] = []
    cycle_groups.extend(("global", cycle) for cycle in cycle_report.get("global", []))
    for scope, cycles in (cycle_report.get("files", {}) or {}).items():
        cycle_groups.extend((f"file:{scope}", cycle) for cycle in cycles)

    # A cycle found in the pre-import snapshot is not a newly introduced
    # transfer error. The caller classifies it as replaceable (all endpoints
    # mapped) or retained (contains unmapped endpoints) and rebuilds the graph.
    # Keep its verbose edge list at DEBUG so it does not flood the Problems pane.
    detail_log = logger.debug if phase == "existing-target-before-imported-rules" else logger.error

    for scope, cycle in cycle_groups:
        cycle_nodes = {str(value).strip() for value in cycle}
        detail_log(
            "Vortex rule-cycle detail begin: phase=%s scope=%s cycle_members=%d active_profile_membership=%s members=%s",
            phase, scope, len(cycle_nodes),
            "exact-key-filtered" if active_mod_ids is not None else "unscoped",
            ", ".join(sorted(cycle_nodes, key=str.casefold)),
        )
        for member_key in sorted(cycle_nodes, key=str.casefold):
            member_record = record_by_key.get(member_key)
            member_name, member_version = _vortex_cycle_record_identity(member_key, member_record)
            detail_log(
                "Vortex rule-cycle active member: phase=%s scope=%s key=%s name=%r active_version=%s active_profile_member=%s record_found=%s",
                phase, scope, member_key, member_name, member_version,
                active_mod_ids is None or member_key in active_mod_ids,
                isinstance(member_record, dict),
            )

        edge_count = 0
        for owner_key, owner_record in sorted(record_by_key.items(), key=lambda item: item[0].casefold()):
            if owner_key not in cycle_nodes or not isinstance(owner_record, dict):
                continue
            rules = owner_record.get("rules") if isinstance(owner_record.get("rules"), list) else []
            owner_name, owner_version = _vortex_cycle_record_identity(owner_key, owner_record)
            for rule_index, rule in enumerate(rules):
                if not isinstance(rule, dict):
                    continue
                reference_id = vortex_rule_reference_id(rule)
                if not reference_id or reference_id not in cycle_nodes:
                    continue
                if vortex_rule_file_scope(rule) != (None if scope == "global" else scope.removeprefix("file:")):
                    continue
                graph_edge = vortex_rule_graph_edge(owner_key, rule)
                if graph_edge is None or graph_edge[0] not in cycle_nodes or graph_edge[1] not in cycle_nodes:
                    continue
                payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
                reference = payload.get("reference") if isinstance(payload.get("reference"), dict) else {}
                descriptor = reference.get("mvtbTargetDescriptor") if isinstance(reference.get("mvtbTargetDescriptor"), dict) else {}
                target_record = record_by_key.get(reference_id)
                target_name, target_version = _vortex_cycle_record_identity(reference_id, target_record)
                reference_name = (reference.get("customFileName") or reference.get("modName")
                                  or reference.get("name") or descriptor.get("customFileName")
                                  or descriptor.get("modName"))
                reference_version = reference.get("version") or descriptor.get("version")
                rule_type = str(payload.get("type") or rule.get("type") or "<missing>")
                edge_count += 1
                detail_log(
                    "Vortex rule-cycle edge detail: phase=%s scope=%s rule_index=%d owner_name=%r owner_key=%s owner_active_version=%s owner_active=%s rule_type=%s reference_id=%s reference_descriptor_name=%r reference_descriptor_version=%s target_name=%r target_active_version=%s target_active=%s relationship=%s %s %s graph_edge=%s->%s",
                    phase, scope, rule_index, owner_name, owner_key, owner_version,
                    active_mod_ids is None or owner_key in active_mod_ids, rule_type, reference_id,
                    reference_name or "<not stored>",
                    str(reference_version).strip() if reference_version not in (None, "") else "<not stored>",
                    target_name, target_version,
                    active_mod_ids is None or reference_id in active_mod_ids,
                    owner_name, rule_type, target_name, graph_edge[0], graph_edge[1],
                )
        detail_log(
            "Vortex rule-cycle detail end: phase=%s scope=%s reported_cycle_members=%d contributing_rule_edges=%d",
            phase, scope, len(cycle_nodes), edge_count,
        )


def _preserved_rule_reference_pointers(rule: dict[str, Any]) -> list[str]:
    """Return native Vortex pointer candidates in the forward path's exact order."""
    payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
    reference = payload.get("reference") if isinstance(payload, dict) else None
    if isinstance(reference, (str, int)):
        reference = {"id": reference}
    reference = reference if isinstance(reference, dict) else {}
    pointers: list[str] = []
    for container, fields in (
        (reference, ("idHint", "id", "modId", "modRef", "referenceId")),
        (payload, ("idHint", "referenceId", "modId", "modRef")),
        (rule, ("idHint", "referenceId", "modId", "modRef")),
    ):
        for field in fields:
            value = container.get(field)
            candidate = str(value).strip() if isinstance(value, (str, int)) else ""
            if candidate and candidate not in pointers:
                pointers.append(candidate)
    return pointers


def _preserved_rule_reference_pointer(rule: dict[str, Any]) -> str | None:
    pointers = _preserved_rule_reference_pointers(rule)
    return pointers[0] if pointers else None


def _manifest_record_rule_target_descriptor(record: dict[str, Any]) -> dict[str, Any]:
    """Build the same six-field source descriptor from a preserved MO2 mod record."""
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
    info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
    details = meta.get("details") if isinstance(meta.get("details"), dict) else {}
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    archive_name = (archive.get("fileName") or attrs.get("fileName")
                    or download.get("fileName") or meta.get("fileName"))
    archive_format = (archive.get("format") or attrs.get("fileFormat")
                      or (Path(str(archive_name)).suffix.lstrip(".") if archive_name else None))
    vortex_key = _preserved_rule_vortex_key(record)
    descriptor_identifiers: dict[str, Any] = {
        "nexusModId": (identifiers.get("nexusModId") or attrs.get("modId") or details.get("modId")),
        "nexusFileId": (identifiers.get("nexusFileId") or attrs.get("fileId") or details.get("fileId")),
    }
    if vortex_key:
        descriptor_identifiers["other"] = {"vortexModKey": vortex_key}
    return {
        "customFileName": str(attrs.get("customFileName") or "").strip(),
        "modName": str(attrs.get("modName") or record.get("name") or attrs.get("name") or "").strip(),
        "version": str(record.get("version") or attrs.get("version") or meta.get("fileVersion") or "").strip(),
        "archive": {
            "fileName": str(archive_name or "").strip(),
            "format": str(archive_format or "").strip().lstrip("."),
        },
        "identifiers": descriptor_identifiers,
        "metadataSource": "preserved_mo2_source_record_fallback",
        "metadataSources": {
            "name": "MO2 manifest extensions.vortex.modAttributes / manifest.name",
            "version": "MO2 manifest.version / extensions.vortex.modAttributes.version",
            "archive_filename": "MO2 manifest.archive.fileName / extensions.vortex.downloadMetadata",
            "nexus_mod_id": "MO2 manifest.identifiers.nexusModId / Vortex modAttributes.modId",
            "file_id": "MO2 manifest.identifiers.nexusFileId / Vortex modAttributes.fileId",
            "vortex_mod_id": "preserved Vortex provenance / identifiers.other.vortexModKey",
        },
    }


def _enrich_rule_with_source_record_fallback(
    rule: dict[str, Any], source_record: dict[str, Any] | None,
) -> None:
    """Rebuild the rule descriptor from the exact source MO2 record.

    Forward Vortex -> MO2 enrichment creates this same descriptor from the
    selected source record. On the reverse path, once the original native key
    resolves to that exact record, the record is authoritative and replaces any
    stale cached descriptor rather than merely filling empty fields.
    """
    if not isinstance(source_record, dict):
        return
    payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
    reference = payload.get("reference") if isinstance(payload, dict) else None
    if isinstance(reference, (str, int)):
        reference = {"id": str(reference)}
        payload["reference"] = reference
    if not isinstance(reference, dict):
        reference = {}
        payload["reference"] = reference
    reference["mvtbTargetDescriptor"] = _manifest_record_rule_target_descriptor(source_record)
    reference["mvtbTargetProfileMember"] = True


def _rewrite_preserved_rule_reference_id(rule: dict[str, Any], destination_id: str) -> None:
    """Write the new Vortex key and keep any legacy pointer aliases in sync."""
    payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
    reference = payload.get("reference") if isinstance(payload, dict) else None
    if isinstance(reference, (str, int)):
        reference = {"id": str(reference)}
        payload["reference"] = reference
    if not isinstance(reference, dict):
        reference = {}
        payload["reference"] = reference
    reference["id"] = str(destination_id)
    for field in ("idHint", "modId", "modRef", "referenceId"):
        if field in reference:
            reference[field] = str(destination_id)
    for container in (payload, rule):
        if isinstance(container, dict):
            for field in ("idHint", "modId", "modRef", "referenceId"):
                if field in container:
                    container[field] = str(destination_id)
    # Bridge-only fields must never leak into Vortex's native modRules records.
    reference.pop("mvtbTargetDescriptor", None)
    reference.pop("mvtbTargetProfileMember", None)


def _set_preserved_rule_type(rule: dict[str, Any], value: str) -> None:
    payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
    if isinstance(payload, dict):
        payload["type"] = value
    if payload is not rule and "type" in rule:
        rule["type"] = value


def _map_preserved_vortex_rules(
    records_by_ref: dict[str, dict[str, Any]], mod_id_by_ref: dict[str, str],
    new_mods: dict[str, Any], existing_mods: dict[str, Any],
    include_mod_rules: bool, logger: logging.Logger,
    active_source_refs: set[str],
    matching_context: ModMatchingContext,
    target_profile_mod_ids: set[str] | None = None,
    include_dependencies: bool = True,
    include_requires_recommends: bool | None = None,
    mo2_overwrite_edges: dict[tuple[str, str], set[str]] | None = None,
    mo2_overwrite_rule_conflicts: list[dict[str, Any]] | None = None,
    mod_mapping_by_ref: dict[str, dict[str, Any]] | None = None,
    rule_rebuild_diagnostics: dict[str, Any] | None = None,
    restore_source_rules: bool = True,
) -> tuple[int, int]:
    """Restore preserved Vortex relationships through the central target map.

    Every active MO2 source mod is matched once against the destination Vortex
    catalog. The resulting central mapping table is authoritative for both rule
    owners and endpoints. A preserved Vortex reference must resolve to an exact
    source-manifest record by its provenance pointer. If an old pointer is no
    longer present, its saved descriptor may locate exactly one active source
    record in the already prepared central mapping; the destination key is still
    read only from that mapping and is never rematched against Vortex.

    Original Vortex keys are never treated as destination keys and are never
    required to exist in the destination database.
    """
    if include_requires_recommends is None:
        # Compatibility for older helper callers. The production MO2 -> Vortex
        # The production MO2 -> Vortex path supplies the user-selected value explicitly.
        include_requires_recommends = bool(include_dependencies)
    if not include_mod_rules and not include_dependencies and not include_requires_recommends:
        return 0, 0

    added = skipped = 0
    rows = matching_context.rows
    active_refs = {str(value).strip() for value in active_source_refs if str(value).strip()}
    if mod_mapping_by_ref is not None:
        owner_mapping_items = []
        for source_ref, mapping_entry in mod_mapping_by_ref.items():
            target_value = mapping_entry.get("target") if isinstance(mapping_entry, dict) else None
            target_key = str(target_value.get("storageKey") or "").strip() if isinstance(target_value, dict) else ""
            if str(source_ref).strip() in active_refs and target_key:
                owner_mapping_items.append((str(source_ref).strip(), target_key))
    else:
        # Compatibility for older direct helper callers. Production profile
        # preparation always supplies the authoritative central mapping table.
        owner_mapping_items = [
            (str(ref).strip(), str(mod_id_by_ref.get(ref) or "").strip())
            for ref in mod_id_by_ref
            if str(ref).strip() in active_refs and str(mod_id_by_ref.get(ref) or "").strip()
        ]
    mapped_source_refs = {source_ref for source_ref, _target_key in owner_mapping_items}
    endpoint_resolution_counts = {
        "resolvedByOriginalSourcePointer": 0,
        "resolvedByDescriptorIntoCentralMap": 0,
        "descriptorMissing": 0,
        "descriptorUnmatched": 0,
        "descriptorAmbiguous": 0,
        "centralTargetUnavailable": 0,
        "inactiveOrAmbiguousPointer": 0,
    }

    # Build a reverse source catalog from the actual MO2 manifest records, not
    # from the destination Vortex database. This exactly mirrors the forward
    # Vortex -> MO2 Mod Matching pass and lets the destination DB be empty.
    source_matching_context: ModMatchingContext | None = None

    def get_source_matching_context() -> ModMatchingContext:
        nonlocal source_matching_context
        if source_matching_context is None:
            source_matching_context = ModMatchingContext(
                rows, logger, game_id=getattr(matching_context, "game_id", None),
            )
            source_matching_context.add_vortex_manifest_targets(records_by_ref)
        return source_matching_context

    all_vortex_key_refs: dict[str, set[str]] = {}
    active_vortex_key_refs: dict[str, set[str]] = {}
    all_source_refs = {str(value).strip() for value in records_by_ref}
    for raw_ref, source_record in records_by_ref.items():
        source_ref = str(raw_ref).strip()
        if not source_ref or not isinstance(source_record, dict):
            continue
        vortex_key = _preserved_rule_vortex_key(source_record)
        if vortex_key:
            all_vortex_key_refs.setdefault(vortex_key, set()).add(source_ref)
            if source_ref in active_refs:
                active_vortex_key_refs.setdefault(vortex_key, set()).add(source_ref)

    def resolve_source_pointer(rule_value: dict[str, Any]) -> tuple[str | None, set[str], set[str]]:
        # Use the same native-pointer precedence as Vortex -> MO2: idHint, then
        # id, then legacy aliases. This pointer is only an index into the saved
        # MO2 source manifest; it is not compared with destination Vortex keys.
        pointers = _preserved_rule_reference_pointers(rule_value)
        for pointer in pointers:
            active_matches = (
                {pointer} if pointer in active_refs
                else set(active_vortex_key_refs.get(pointer, set()))
            )
            all_matches = (
                {pointer} if pointer in all_source_refs
                else set(all_vortex_key_refs.get(pointer, set()))
            )
            # As in the forward path, a known-but-inactive identity is terminal;
            # only an unknown idHint may fall through to a later legacy alias.
            if active_matches or all_matches:
                return pointer, active_matches, all_matches
        return (pointers[0] if pointers else None), set(), set()

    if target_profile_mod_ids is None:
        active_target_ids = None
        complete_mod_map = dict(existing_mods)
        complete_mod_map.update(new_mods)
    else:
        active_target_ids = {str(value).strip() for value in target_profile_mod_ids if str(value).strip()}
        complete_mod_map = _target_profile_mod_records(
            active_target_ids, new_mods, existing_mods, logger,
        )
    if active_target_ids is not None:
        logger.info(
            "Vortex target rule prefilter: active_target_profile_mods=%d loaded_active_records=%d; reverse matching uses only active MO2 source endpoints that already have a prepared Vortex target key",
            len(active_target_ids), len(complete_mod_map),
        )
    mapped_target_keys = {target_key for _source_ref, target_key in owner_mapping_items}

    # Snapshot the destination's pre-import graph for diagnostics. Later in
    # this function, selected relationships between two mapped mods are removed
    # from the outgoing records and the graph is rebuilt before source rules are
    # restored. Edges involving unmapped mods remain untouched.
    global_rule_graph, file_rule_graphs = build_vortex_rule_graphs(
        complete_mod_map, active_mod_ids=active_target_ids,
    )
    for (winner_key, loser_key), shared_paths in sorted((mo2_overwrite_edges or {}).items()):
        winner_key, loser_key = str(winner_key), str(loser_key)
        if not winner_key or not loser_key or winner_key == loser_key:
            continue
        global_reverse_path = (
            _find_directed_graph_path(global_rule_graph, loser_key, winner_key)
            if graph_has_path(global_rule_graph, loser_key, winner_key) else None
        )
        file_reverse_paths: dict[str, list[str]] = {}
        for shared_path in sorted({str(value) for value in (shared_paths or set())}, key=str.casefold):
            normalized_path = _normalize_deployed_relative_path(shared_path)
            file_graph = file_rule_graphs.get(normalized_path, {})
            if graph_has_path(file_graph, loser_key, winner_key):
                path = _find_directed_graph_path(file_graph, loser_key, winner_key)
                if path:
                    file_reverse_paths[shared_path] = path
        if global_reverse_path or file_reverse_paths:
            conflict_paths: list[tuple[str, list[str]]] = []
            if global_reverse_path:
                conflict_paths.append(("global", global_reverse_path))
            conflict_paths.extend((f"file:{path}", path_nodes) for path, path_nodes in file_reverse_paths.items())
            retained_paths = [
                (scope, path_nodes) for scope, path_nodes in conflict_paths
                if not set(map(str, path_nodes)).issubset(mapped_target_keys)
            ]
            replaceable_paths = len(conflict_paths) - len(retained_paths)
            resolution = (
                "some_existing_conflict_paths_include_unmapped_mods_and_will_be_retained"
                if retained_paths else
                "all_existing_conflict_paths_are_inside_the_central_mapping_and_will_be_rebuilt"
            )
            conflict = {
                "winnerTargetModKey": winner_key,
                "loserTargetModKey": loser_key,
                "sharedFiles": sorted({str(value) for value in (shared_paths or set())}, key=str.casefold),
                "existingGlobalReversePath": global_reverse_path,
                "existingFileScopedReversePaths": file_reverse_paths,
                "replaceablePathCount": replaceable_paths,
                "retainedPathCount": len(retained_paths),
                "retainedPaths": deepcopy(retained_paths),
                "reason": "existing_destination_vortex_rules_conflict_with_mo2_overwrite_evidence",
                "resolution": resolution,
            }
            if mo2_overwrite_rule_conflicts is not None:
                mo2_overwrite_rule_conflicts.append(conflict)
            message = (
                "MO2 overwrite evidence disagrees with pre-import destination Vortex ordering rules; "
                "mapped-only paths will be replaced and paths crossing unmapped mods will remain: "
                "winner=%s loser=%s global_reverse=%s replaceable_paths=%d retained_paths=%d shared_files=%d"
            )
            log_method = logger.warning if retained_paths else logger.info
            log_method(
                message, winner_key, loser_key, bool(global_reverse_path),
                replaceable_paths, len(retained_paths), len(shared_paths or set()),
            )
    if mo2_overwrite_edges:
        if restore_source_rules:
            logger.info(
                "Preserved Vortex rules remain a separate round-trip source while MO2 overwrite evidence is retained as diagnostic ordering evidence: overwrite_edges=%d",
                len(mo2_overwrite_edges),
            )
        else:
            logger.info(
                "MO2 overwrite evidence is the ordering authority for this direction; historical source Vortex order rules are ignored and only retained external-target rules can constrain the rebuilt graph: overwrite_edges=%d",
                len(mo2_overwrite_edges),
            )

    requires_graph: dict[str, set[str]] = {}
    for owner_key, owner_record in complete_mod_map.items():
        owner_rules = owner_record.get("rules") if isinstance(owner_record, dict) and isinstance(owner_record.get("rules"), list) else []
        for owner_rule in owner_rules:
            if _vortex_rule_type(owner_rule) not in {"requires", "required"}:
                continue
            owner_payload = owner_rule.get("rule") if isinstance(owner_rule.get("rule"), dict) else owner_rule
            owner_reference = owner_payload.get("reference") if isinstance(owner_payload, dict) else None
            required_key = str(owner_reference.get("id") or "").strip() if isinstance(owner_reference, dict) else ""
            if required_key and (active_target_ids is None or required_key in active_target_ids) and (active_target_ids is None or str(owner_key) in active_target_ids):
                requires_graph.setdefault(required_key, set()).add(str(owner_key))
                requires_graph.setdefault(str(owner_key), set())

    existing_cycles = find_vortex_rule_cycles(
        complete_mod_map, active_mod_ids=active_target_ids,
    )
    pre_import_replaceable_cycles = 0
    pre_import_retained_cycles = 0
    for cycle in existing_cycles.get("global", []):
        fully_mapped = bool(cycle) and set(map(str, cycle)).issubset(mapped_target_keys)
        if fully_mapped:
            pre_import_replaceable_cycles += 1
            logger.info(
                "Pre-import Vortex target has a global cycle entirely inside mapped mods; its selected rules will be replaced before new order validation: affected mods=%s",
                ", ".join(cycle),
            )
        else:
            pre_import_retained_cycles += 1
            logger.warning(
                "Pre-import Vortex target has a global cycle involving unmapped mods; those external rules will be retained and may constrain the new order: affected mods=%s",
                ", ".join(cycle),
            )
    for scope, cycles in existing_cycles.get("files", {}).items():
        for cycle in cycles:
            fully_mapped = bool(cycle) and set(map(str, cycle)).issubset(mapped_target_keys)
            if fully_mapped:
                pre_import_replaceable_cycles += 1
                logger.info(
                    "Pre-import Vortex target has a file-scoped cycle entirely inside mapped mods; its selected rules will be replaced before new order validation: file=%s affected mods=%s",
                    scope, ", ".join(cycle),
                )
            else:
                pre_import_retained_cycles += 1
                logger.warning(
                    "Pre-import Vortex target has a file-scoped cycle involving unmapped mods; those external rules will be retained and may constrain the new order: file=%s affected mods=%s",
                    scope, ", ".join(cycle),
                )
    if existing_cycles.get("global") or existing_cycles.get("files"):
        _log_vortex_rule_cycle_details(
            logger, existing_cycles, complete_mod_map, active_target_ids,
            phase="existing-target-before-imported-rules",
        )

    if rule_rebuild_diagnostics is not None:
        rule_rebuild_diagnostics.update({
            "preImportGlobalCycles": len(existing_cycles.get("global", [])),
            "preImportFileCycleGroups": sum(len(items) for items in (existing_cycles.get("files", {}) or {}).values()),
            "preImportCyclesFullyMappedAndReplaceable": pre_import_replaceable_cycles,
            "preImportCyclesWithUnmappedEndpoints": pre_import_retained_cycles,
        })

    order_before_types = {"before", "load_before", "loadbefore"}
    order_after_types = {"after", "load_after", "loadafter"}
    # Vortex's Mod Dependency Manager stores these relationships on each
    # persistent mod record. They are distinct from before/after ordering rules:
    # requires is hard, recommends is optional, provides declares an equivalent
    # capability, and incompatible/conflicts describe mutually exclusive mods.
    # Keep every native dependency relation intact when round-tripping through
    # MO2; only historical ordering rules are superseded by MO2 priority.
    requires_recommends_types = {
        "requires", "required", "recommends", "recommend", "recommended",
    }
    other_native_dependency_types = {"provides", "incompatible", "conflicts", "conflict"}
    native_dependency_types = requires_recommends_types | other_native_dependency_types
    preserved_source_rule_cycle_skips = 0
    preserved_source_dependency_rules_added = 0
    preserved_source_order_rules_added = 0
    preserved_source_order_rules_added_despite_transitive_path = 0
    preserved_source_order_rules_already_direct = 0
    preserved_source_other_rules_added = 0

    # Vortex mod rules live on persistent mod records, not in profile.modState.
    # Replace only the selected rule families on the mapped mods in this
    # transfer. Keep unrelated rule types and every unmapped mod record intact.
    # The snapshot above remains available for diagnostics, but stale target
    # rules must not constrain the freshly reconstructed graph.
    #
    # Important: a rule in the destination DB can still point at an older
    # Vortex storage key carried by the MO2 manifest (vortexModKey), rather
    # than the current destination key from the central matching table. Such
    # a reference is not an external dependency when it resolves uniquely to
    # one of this transfer's active mapped source mods. Treat those aliases as
    # mapped endpoints too, otherwise an obsolete reverse rule survives next
    # to the new MO2-priority rule. Never resolve these aliases by display name.
    source_ref_to_target_key = {
        str(source_ref).strip(): str(target_key).strip()
        for source_ref, target_key in owner_mapping_items
        if str(source_ref).strip() and str(target_key).strip()
    }

    def mapped_target_for_existing_rule(rule_value: Any) -> str | None:
        if not isinstance(rule_value, dict):
            return None
        for pointer in _preserved_rule_reference_pointers(rule_value):
            if pointer in mapped_target_keys:
                return pointer
            if pointer in active_refs:
                source_matches = {pointer}
            elif pointer in active_vortex_key_refs:
                source_matches = set(active_vortex_key_refs.get(pointer, set()))
            elif pointer in all_source_refs or pointer in all_vortex_key_refs:
                # A known but inactive/ambiguous historical identity is
                # terminal, matching the same safe precedence used by the
                # preserved-rule endpoint resolver. Do not fall through to a
                # weaker legacy pointer and accidentally clear an external rule.
                return None
            else:
                continue
            if len(source_matches) != 1:
                return None
            target_matches = {
                source_ref_to_target_key[source_ref]
                for source_ref in source_matches
                if source_ref in source_ref_to_target_key
                and source_ref_to_target_key[source_ref] in mapped_target_keys
            }
            return next(iter(target_matches)) if len(target_matches) == 1 else None
        return None

    cleared_order_rules = 0
    cleared_dependency_rules = 0
    cleared_legacy_identity_rules = 0
    for target_key in mapped_target_keys:
        target_record = new_mods.get(target_key)
        if not isinstance(target_record, dict):
            continue
        existing_rules = target_record.get("rules") if isinstance(target_record.get("rules"), list) else []
        kept_rules = []
        for existing_rule in existing_rules:
            existing_type = _vortex_rule_type(existing_rule)
            mapped_reference_target = mapped_target_for_existing_rule(existing_rule)
            # Replace only relationships whose two endpoints are in this run's
            # central mapping, including uniquely resolved historical Vortex
            # keys. Rules to non-mapped mods may serve other profiles or external
            # requirements and are deliberately retained.
            if mapped_reference_target is None:
                kept_rules.append(existing_rule)
                continue
            is_legacy_alias = mapped_reference_target not in _preserved_rule_reference_pointers(existing_rule)
            if include_mod_rules and existing_type in (order_before_types | order_after_types):
                cleared_order_rules += 1
                if is_legacy_alias:
                    cleared_legacy_identity_rules += 1
                continue
            if (existing_type in requires_recommends_types and include_requires_recommends) or (
                existing_type in other_native_dependency_types and include_dependencies
            ):
                cleared_dependency_rules += 1
                if is_legacy_alias:
                    cleared_legacy_identity_rules += 1
                continue
            kept_rules.append(existing_rule)
        target_record["rules"] = kept_rules
    if rule_rebuild_diagnostics is not None:
        rule_rebuild_diagnostics.update({
            "oldTargetOrderRulesReplaced": cleared_order_rules,
            "oldTargetDependencyRulesReplaced": cleared_dependency_rules,
            "oldTargetRulesResolvedThroughHistoricalVortexIdentity": cleared_legacy_identity_rules,
            "mappedTargetModsRebuilt": len(mapped_target_keys),
        })
    if cleared_order_rules or cleared_dependency_rules:
        logger.info(
            "Rebuilt selected Vortex rule families only for relationships whose owner and endpoint resolve into the central mapping table: removed_old_order_rules=%d removed_old_dependency_rules=%d resolved_via_historical_vortex_identity=%d mapped_target_mods=%d; external endpoints, unrelated rule types and unmapped mod records were retained",
            cleared_order_rules, cleared_dependency_rules, cleared_legacy_identity_rules, len(mapped_target_keys),
        )

    # Recreate the graph after targeted cleanup. Existing cycles logged above
    # describe the destination before import; this graph contains only retained
    # unrelated target rules plus rules reconstructed during this transfer.
    if target_profile_mod_ids is None:
        complete_mod_map = dict(existing_mods)
        complete_mod_map.update(new_mods)
    else:
        complete_mod_map = _target_profile_mod_records(active_target_ids, new_mods, existing_mods, logger)
    global_rule_graph, file_rule_graphs = build_vortex_rule_graphs(
        complete_mod_map, active_mod_ids=active_target_ids,
    )
    requires_graph = {}
    for owner_key, owner_record in complete_mod_map.items():
        owner_rules = owner_record.get("rules") if isinstance(owner_record, dict) and isinstance(owner_record.get("rules"), list) else []
        for owner_rule in owner_rules:
            if _vortex_rule_type(owner_rule) not in {"requires", "required"}:
                continue
            owner_payload = owner_rule.get("rule") if isinstance(owner_rule.get("rule"), dict) else owner_rule
            owner_reference = owner_payload.get("reference") if isinstance(owner_payload, dict) else None
            required_key = str(owner_reference.get("id") or "").strip() if isinstance(owner_reference, dict) else ""
            if required_key and (active_target_ids is None or required_key in active_target_ids) and (active_target_ids is None or str(owner_key) in active_target_ids):
                requires_graph.setdefault(required_key, set()).add(str(owner_key))
                requires_graph.setdefault(str(owner_key), set())

    # MO2 -> Vortex deliberately uses MO2's own priority/overwrite evidence as
    # the ordering authority, but that does NOT invalidate preserved native
    # dependency relations. The old policy accidentally discarded the entire
    # source modRules list when restore_source_rules=False, including exact
    # requires/incompatible/recommends/provides rules already preserved by the
    # Vortex -> MO2 companion. Restore dependency relations through the central
    # mapping table while continuing to ignore historical before/after rules.
    restore_source_dependencies = bool(include_dependencies or include_requires_recommends)
    source_rule_owner_items = (
        owner_mapping_items
        if (restore_source_rules or restore_source_dependencies)
        else []
    )
    source_rule_counts = {
        "all": 0,
        "dependency": 0,
        "requires_recommends": 0,
        "other_native_dependency": 0,
        "ordering": 0,
        "other": 0,
    }
    for source_ref in active_refs:
        source_record = records_by_ref.get(source_ref, {})
        source_ext = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
        source_vortex = source_ext.get("vortex") if isinstance(source_ext.get("vortex"), dict) else {}
        source_rules = source_vortex.get("modRules") if isinstance(source_vortex.get("modRules"), list) else []
        for source_rule in source_rules:
            if not isinstance(source_rule, dict):
                continue
            source_rule_counts["all"] += 1
            source_type = _vortex_rule_type(source_rule)
            if source_type in native_dependency_types:
                source_rule_counts["dependency"] += 1
                if source_type in requires_recommends_types:
                    source_rule_counts["requires_recommends"] += 1
                else:
                    source_rule_counts["other_native_dependency"] += 1
            elif source_type in (order_before_types | order_after_types):
                source_rule_counts["ordering"] += 1
            else:
                source_rule_counts["other"] += 1
    if not restore_source_rules:
        logger.info(
            "MO2 -> Vortex rule policy: historical source ordering rules ignored=%d; preserved native dependency rules selected=%d (enabled=%s); MO2 priority/file-overwrite evidence remains authoritative for before/after ordering",
            source_rule_counts["ordering"],
            source_rule_counts["dependency"],
            restore_source_dependencies,
        )
    if rule_rebuild_diagnostics is not None:
        # Keep the legacy keys for consumers that used them to mean historical
        # order-rule restoration; add explicit per-family fields so reports no
        # longer imply that all source dependencies were discarded.
        rule_rebuild_diagnostics["sourceVortexRulesRestored"] = bool(restore_source_rules)
        rule_rebuild_diagnostics["sourceVortexRulesIgnoredByDirection"] = not bool(restore_source_rules)
        rule_rebuild_diagnostics["sourceVortexOrderRulesRestored"] = bool(restore_source_rules)
        rule_rebuild_diagnostics["sourceVortexOrderRulesIgnoredByDirection"] = not bool(restore_source_rules)
        rule_rebuild_diagnostics["sourceVortexDependencyRulesSelected"] = bool(restore_source_dependencies)
        rule_rebuild_diagnostics["sourceVortexDependencyRulesFound"] = source_rule_counts["dependency"]
        rule_rebuild_diagnostics["sourceVortexRequiresRecommendsSelected"] = bool(include_requires_recommends)
        rule_rebuild_diagnostics["sourceVortexRequiresRecommendsRulesFound"] = source_rule_counts["requires_recommends"]
        rule_rebuild_diagnostics["sourceVortexOtherNativeDependencyRulesSelected"] = bool(include_dependencies)
        rule_rebuild_diagnostics["sourceVortexOtherNativeDependencyRulesFound"] = source_rule_counts["other_native_dependency"]
        rule_rebuild_diagnostics["sourceVortexRequiresRecommendsRulesAdded"] = 0
        rule_rebuild_diagnostics["sourceVortexOtherNativeDependencyRulesAdded"] = 0
        rule_rebuild_diagnostics["sourceVortexRequiresRecommendsRulesSkippedBySelection"] = 0
        rule_rebuild_diagnostics["sourceVortexOtherNativeDependencyRulesSkippedBySelection"] = 0
        rule_rebuild_diagnostics["sourceVortexOrderRulesFound"] = source_rule_counts["ordering"]
        rule_rebuild_diagnostics["sourceVortexOtherRulesFound"] = source_rule_counts["other"]
        rule_rebuild_diagnostics["sourceVortexDependencyRulesAdded"] = 0
        rule_rebuild_diagnostics["sourceVortexOrderRulesAdded"] = 0
        rule_rebuild_diagnostics["sourceVortexDependencyRulesSkippedBySelection"] = 0
        rule_rebuild_diagnostics["sourceVortexOrderRulesSkippedByDirection"] = 0
        rule_rebuild_diagnostics["sourceVortexOrderRulesAddedDespiteTransitivePath"] = 0
        rule_rebuild_diagnostics["sourceVortexOrderRulesAlreadyDirect"] = 0
        rule_rebuild_diagnostics["sourceVortexOrderRulesSkippedByCycle"] = 0

    for mod_ref, target_key in source_rule_owner_items:
        if not mod_ref or not target_key or (active_refs and mod_ref not in active_refs):
            continue
        if active_target_ids is not None and target_key not in active_target_ids:
            logger.info(
                "Skipped preserved Vortex rules because the owner is not an active member of the prepared target profile: source_ref=%s target_owner=%s",
                mod_ref, target_key,
            )
            continue
        record = records_by_ref.get(mod_ref, {})
        extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
        rules = vortex.get("modRules") if isinstance(vortex.get("modRules"), list) else []
        if not rules:
            continue

        for raw_rule in rules:
            if not isinstance(raw_rule, dict):
                skipped += 1
                continue
            rule = deepcopy(raw_rule)
            rule_type = _vortex_rule_type(rule)
            is_native_dependency = rule_type in native_dependency_types
            if rule_type in requires_recommends_types:
                if not include_requires_recommends:
                    skipped += 1
                    if rule_rebuild_diagnostics is not None:
                        rule_rebuild_diagnostics["sourceVortexDependencyRulesSkippedBySelection"] += 1
                        rule_rebuild_diagnostics["sourceVortexRequiresRecommendsRulesSkippedBySelection"] += 1
                    continue
            elif rule_type in other_native_dependency_types:
                if not include_dependencies:
                    skipped += 1
                    if rule_rebuild_diagnostics is not None:
                        rule_rebuild_diagnostics["sourceVortexDependencyRulesSkippedBySelection"] += 1
                        rule_rebuild_diagnostics["sourceVortexOtherNativeDependencyRulesSkippedBySelection"] += 1
                    continue
            elif not include_mod_rules or not restore_source_rules:
                # In MO2 -> Vortex, this intentionally filters historical
                # before/after rules (and custom non-dependency rules) while
                # still allowing dependency rules above to be restored.
                skipped += 1
                if rule_rebuild_diagnostics is not None and rule_type in (order_before_types | order_after_types):
                    rule_rebuild_diagnostics["sourceVortexOrderRulesSkippedByDirection"] += 1
                continue

            payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
            reference = payload.get("reference") if isinstance(payload, dict) else None
            if isinstance(reference, (str, int)):
                reference = {"id": str(reference)}
                payload["reference"] = reference
            if not isinstance(reference, dict):
                logger.warning(
                    "Skipped preserved Vortex rule because its reference has no structured target metadata: source_mod=%s",
                    target_key,
                )
                skipped += 1
                continue

            relationship_pointer, pointer_matches, all_pointer_matches = resolve_source_pointer(rule)
            pointer_source_ref: str | None = None
            if all_pointer_matches:
                if len(pointer_matches) != 1 or pointer_matches != all_pointer_matches:
                    descriptor_state = (
                        "rejected_by_current_mo2_profile_membership"
                        if not pointer_matches else
                        "rejected_ambiguous_current_mo2_profile_membership"
                    )
                    matching_context.log_dependency_rule_trace(
                        logger, direction="MO2 -> Vortex", owner=record.get("name") or mod_ref,
                        owner_target=target_key, rule_type=rule_type,
                        relationship_pointer=relationship_pointer,
                        descriptor_state=descriptor_state, evaluated=False,
                    )
                    logger.info(
                        "Skipped preserved Vortex rule because its native source pointer identifies an inactive or ambiguous MO2 source endpoint: owner=%s pointer=%s active_matches=%d all_matches=%d",
                        target_key, relationship_pointer or "<no-reference>",
                        len(pointer_matches), len(all_pointer_matches),
                    )
                    endpoint_resolution_counts["inactiveOrAmbiguousPointer"] += 1
                    skipped += 1
                    continue
                pointer_source_ref = next(iter(pointer_matches))

            matched_source_ref: str | None = None
            mapped_target_key = ""
            if pointer_source_ref is not None:
                # This is the normal path: resolve the original Vortex pointer
                # to its exact source record, then use the already-computed
                # MO2 -> Vortex mapping. No second Mod Matching pass is needed.
                matched_source_ref = pointer_source_ref
                endpoint_resolution_counts["resolvedByOriginalSourcePointer"] += 1
                mapping_entry = (mod_mapping_by_ref or {}).get(matched_source_ref)
                if mapping_entry is not None:
                    mapping_target = mapping_entry.get("target") if isinstance(mapping_entry.get("target"), dict) else {}
                    mapped_target_key = str(mapping_target.get("storageKey") or "").strip()
                else:
                    # Backward compatibility for callers/tests that still pass
                    # only the legacy projection and no central mapping table.
                    mapped_target_key = str(mod_id_by_ref.get(matched_source_ref) or "").strip()
                matching_context.log_dependency_rule_trace(
                        logger, direction="MO2 -> Vortex", owner=record.get("name") or mod_ref,
                        owner_target=target_key, rule_type=rule_type,
                        relationship_pointer=relationship_pointer,
                        descriptor_state="resolved_from_central_mapping_table",
                        evaluated=False,
                    )
                logger.debug(
                    "Resolved preserved Vortex rule endpoint from central MO2 -> Vortex mapping table: owner=%s source_ref=%s destination_key=%s mapping_status=%s",
                    target_key, matched_source_ref, mapped_target_key or "<unmapped>",
                    (mapping_entry or {}).get("status", "legacy_mapping_index"),
                )
            else:
                # A rule reference can point to an older Vortex key which is no
                # longer carried as provenance by the active MO2 manifest entry.
                # In that case, resolve the rule's saved descriptor ONLY against
                # the already prepared active MO2 source set. The destination ID
                # still comes exclusively from mod_mapping_by_ref; this is not a
                # second MO2 -> Vortex destination match.
                source_context = get_source_matching_context()
                source_context.last_rule_descriptor_diagnostics = {}
                match_record, descriptor_state = source_context.rule_descriptor(rule)
                if match_record is None:
                    endpoint_resolution_counts["descriptorMissing"] += 1
                    source_context.log_dependency_rule_trace(
                        logger, direction="MO2 -> Vortex", owner=record.get("name") or mod_ref,
                        owner_target=target_key, rule_type=rule_type,
                        relationship_pointer=relationship_pointer, descriptor_state=descriptor_state,
                        evaluated=False,
                    )
                    logger.debug(
                        "Preserved Vortex rule endpoint could not be resolved: no usable saved target descriptor; owner=%s pointer=%s reason=%s",
                        target_key, relationship_pointer or "<no-reference>", descriptor_state,
                    )
                    skipped += 1
                    continue

                candidates = source_context.find_candidates(
                    match_record, logger=logger,
                    target_label="preserved Vortex rule lookup in central MO2 mapping",
                    active_profile_keys=active_refs,
                    mapped_target_keys=mapped_source_refs,
                    native_reference=reference,
                    configured_rules_only=True,
                )
                source_context.log_dependency_rule_trace(
                    logger, direction="MO2 -> Vortex", owner=record.get("name") or mod_ref,
                    owner_target=target_key, rule_type=rule_type,
                    relationship_pointer=relationship_pointer,
                    descriptor_state=descriptor_state,
                    evaluated=True,
                )
                if len(candidates) != 1:
                    counter_key = "descriptorAmbiguous" if len(candidates) > 1 else "descriptorUnmatched"
                    endpoint_resolution_counts[counter_key] += 1
                    logger.debug(
                        "Preserved Vortex rule endpoint did not resolve uniquely in the central MO2 mapping table: owner=%s pointer=%s descriptor_name=%r descriptor_version=%r candidates=%d ambiguous=%s row=%s",
                        target_key, relationship_pointer or "<no-reference>",
                        match_record.get("name"), match_record.get("version"), len(candidates),
                        source_context.last_ambiguous, source_context.last_match_row,
                    )
                    skipped += 1
                    continue

                matched_source_ref = str(candidates[0][0])
                if mod_mapping_by_ref is not None:
                    mapping_entry = mod_mapping_by_ref.get(matched_source_ref)
                    mapping_target = mapping_entry.get("target") if isinstance(mapping_entry, dict) and isinstance(mapping_entry.get("target"), dict) else {}
                    mapped_target_key = str(mapping_target.get("storageKey") or "").strip()
                else:
                    # Compatibility for older helper callers without the central
                    # table; production never uses this legacy projection.
                    mapped_target_key = str(mod_id_by_ref.get(matched_source_ref) or "").strip()
                if mapped_target_key:
                    endpoint_resolution_counts["resolvedByDescriptorIntoCentralMap"] += 1
                else:
                    endpoint_resolution_counts["centralTargetUnavailable"] += 1

            if not mapped_target_key:
                logger.info(
                    "Skipped preserved Vortex rule because the matched MO2 source endpoint has no prepared destination Vortex key: owner=%s source_target=%s",
                    target_key, matched_source_ref,
                )
                skipped += 1
                continue
            if active_target_ids is not None and mapped_target_key not in active_target_ids:
                logger.info(
                    "Skipped preserved Vortex rule because its matched destination endpoint is not a member of the prepared target profile: owner=%s target=%s",
                    target_key, mapped_target_key,
                )
                skipped += 1
                continue

            if mapped_target_key == target_key:
                logger.info("Skipped preserved Vortex self-reference after reverse Mod Matching: owner=%s", target_key)
                skipped += 1
                continue

            # Native dependency semantics are not ordering directions and remain
            # unchanged. For ordering constraints, Vortex's before relation is
            # represented equivalently as the other endpoint after this owner.
            # This canonicalizes all ordering relations to 'after' without
            # reversing their effective order. Missing/unknown ordering direction
            # defaults to owner-after-target, as requested.
            if rule_type in native_dependency_types:
                output_owner_key = target_key
                output_reference_key = mapped_target_key
            else:
                normalized_type = rule_type.replace("-", "_").replace(" ", "_")
                if normalized_type in order_before_types:
                    output_owner_key = mapped_target_key
                    output_reference_key = target_key
                else:
                    output_owner_key = target_key
                    output_reference_key = mapped_target_key
                    if normalized_type not in order_after_types:
                        logger.warning(
                            "Preserved Vortex rule has no recognized before/after direction; defaulting to after: owner=%s source_type=%r target=%s",
                            target_key, rule_type or "<missing>", mapped_target_key,
                        )
                _set_preserved_rule_type(rule, "after")

            output_record = new_mods.get(output_owner_key)
            if not isinstance(output_record, dict):
                logger.warning(
                    "Skipped preserved Vortex rule because the canonical after-rule owner is not part of the prepared MO2-to-Vortex target records: owner=%s target=%s original_owner=%s",
                    output_owner_key, output_reference_key, target_key,
                )
                skipped += 1
                continue

            # Keep all native/legacy pointer fields consistent with the new
            # destination key so a later export cannot prefer an obsolete idHint.
            _rewrite_preserved_rule_reference_id(rule, output_reference_key)
            target_rules = output_record.setdefault("rules", [])

            if rule_type in {"requires", "required"}:
                if graph_has_path(requires_graph, target_key, mapped_target_key):
                    logger.error(
                        "Skipped preserved Vortex requires rule because it would create a dependency cycle: owner=%s required=%s",
                        target_key, mapped_target_key,
                    )
                    skipped += 1
                    continue
                requires_graph.setdefault(mapped_target_key, set()).add(target_key)
                requires_graph.setdefault(target_key, set())

            if rule in target_rules:
                if rule_type in (order_before_types | order_after_types):
                    preserved_source_order_rules_already_direct += 1
                    if rule_rebuild_diagnostics is not None:
                        rule_rebuild_diagnostics["sourceVortexOrderRulesAlreadyDirect"] += 1
                continue

            edge = vortex_rule_graph_edge(output_owner_key, rule)
            scope = vortex_rule_file_scope(rule)
            if edge is not None:
                winner, loser = edge
                if scope is None:
                    candidate_graph = global_rule_graph
                    scope_label = "global"
                elif scope == "<unknown-file-scope>":
                    candidate_graph = None
                    scope_label = "unknown-file-scope"
                else:
                    candidate_graph = file_rule_graphs.setdefault(scope, {})
                    scope_label = f"file:{scope}"
                if candidate_graph is not None:
                    if graph_has_path(candidate_graph, loser, winner):
                        logger.error(
                            "Skipped preserved source Vortex rule because it conflicts with the rebuilt target rule graph and would create a cycle: owner=%s target=%s type=after scope=%s edge=%s->%s",
                            output_owner_key, output_reference_key, scope_label, winner, loser,
                        )
                        skipped += 1
                        preserved_source_rule_cycle_skips += 1
                        if rule_rebuild_diagnostics is not None and rule_type in (order_before_types | order_after_types):
                            rule_rebuild_diagnostics["sourceVortexOrderRulesSkippedByCycle"] += 1
                        continue
                    direct_edge_present = loser in candidate_graph.get(winner, set())
                    if direct_edge_present:
                        if rule_type in (order_before_types | order_after_types):
                            preserved_source_order_rules_already_direct += 1
                            if rule_rebuild_diagnostics is not None:
                                rule_rebuild_diagnostics["sourceVortexOrderRulesAlreadyDirect"] += 1
                        logger.debug(
                            "Preserved Vortex ordering relation already exists as a direct target rule: owner=%s target=%s scope=%s edge=%s->%s",
                            output_owner_key, output_reference_key, scope_label, winner, loser,
                        )
                        continue
                    same_direction_transitive = graph_has_path(candidate_graph, winner, loser)
                    if same_direction_transitive:
                        preserved_source_order_rules_added_despite_transitive_path += 1
                        if rule_rebuild_diagnostics is not None:
                            rule_rebuild_diagnostics["sourceVortexOrderRulesAddedDespiteTransitivePath"] += 1
                        logger.info(
                            "Adding direct preserved Vortex ordering rule although the same direction is already transitively implied by the target graph: owner=%s target=%s scope=%s edge=%s->%s",
                            output_owner_key, output_reference_key, scope_label, winner, loser,
                        )
                    candidate_graph.setdefault(winner, set()).add(loser)
                    candidate_graph.setdefault(loser, set())
                else:
                    logger.warning(
                        "Preserved Vortex file-scoped rule without cycle validation because its file selector is incomplete: owner=%s target=%s",
                        output_owner_key, output_reference_key,
                    )

            target_rules.append(rule)
            added += 1
            if is_native_dependency:
                preserved_source_dependency_rules_added += 1
                if rule_rebuild_diagnostics is not None:
                    rule_rebuild_diagnostics["sourceVortexDependencyRulesAdded"] += 1
                    if rule_type in requires_recommends_types:
                        rule_rebuild_diagnostics["sourceVortexRequiresRecommendsRulesAdded"] += 1
                    else:
                        rule_rebuild_diagnostics["sourceVortexOtherNativeDependencyRulesAdded"] += 1
            elif rule_type in (order_before_types | order_after_types):
                preserved_source_order_rules_added += 1
                if rule_rebuild_diagnostics is not None:
                    rule_rebuild_diagnostics["sourceVortexOrderRulesAdded"] += 1
            else:
                preserved_source_other_rules_added += 1

    if rule_rebuild_diagnostics is not None:
        rule_rebuild_diagnostics["sourceVortexOrderRulesAddedDespiteTransitivePath"] = preserved_source_order_rules_added_despite_transitive_path
        rule_rebuild_diagnostics["sourceVortexOrderRulesAlreadyDirect"] = preserved_source_order_rules_already_direct
        rule_rebuild_diagnostics["sourceVortexOrderRulesSkippedByCycle"] = preserved_source_rule_cycle_skips
        rule_rebuild_diagnostics["preservedRuleEndpointResolution"] = deepcopy(endpoint_resolution_counts)
    if any(endpoint_resolution_counts.values()):
        logger.info(
            "Preserved Vortex rule endpoint resolution against the central MO2 mapping: original_source_pointer=%d descriptor_resolved_via_central_map=%d descriptor_missing=%d descriptor_unmatched=%d descriptor_ambiguous=%d central_target_unavailable=%d inactive_or_ambiguous_pointer=%d",
            endpoint_resolution_counts["resolvedByOriginalSourcePointer"],
            endpoint_resolution_counts["resolvedByDescriptorIntoCentralMap"],
            endpoint_resolution_counts["descriptorMissing"],
            endpoint_resolution_counts["descriptorUnmatched"],
            endpoint_resolution_counts["descriptorAmbiguous"],
            endpoint_resolution_counts["centralTargetUnavailable"],
            endpoint_resolution_counts["inactiveOrAmbiguousPointer"],
        )
    if added or skipped:
        logger.info(
            "Preserved Vortex rules restored through the central MO2 -> Vortex mapping table: total_added=%d dependency_rules_added=%d order_rules_added=%d other_rules_added=%d skipped=%d; exact source pointers are preferred, unresolved legacy pointers are resolved only against active mapped MO2 records, and destination IDs always come from the central table; MO2 direction excludes historical before/after rules while restoring selected native dependency rules; rows=%s",
            added, preserved_source_dependency_rules_added, preserved_source_order_rules_added,
            preserved_source_other_rules_added, skipped, rows,
        )

    if target_profile_mod_ids is None:
        final_mod_map = dict(existing_mods)
        final_mod_map.update(new_mods)
    else:
        final_mod_map = _target_profile_mod_records(
            active_target_ids, new_mods, existing_mods, logger,
        )
    final_cycles = find_vortex_rule_cycles(
        final_mod_map, active_mod_ids=active_target_ids,
    )
    final_global = final_cycles.get("global", [])
    final_file = final_cycles.get("files", {})
    if final_global or final_file:
        logger.error(
            "Vortex active-profile rule-cycle validation completed after targeted rule rebuild: active_target_profile_mods=%s global_cycles=%d file_scoped_cycle_groups=%d; pre-import target cycles were reported separately and only selected rule families on mapped target mods were replaced",
            len(active_target_ids) if active_target_ids is not None else "legacy-unscoped",
            len(final_global), len(final_file),
        )
        existing_global_signatures = {
            tuple(sorted((str(value) for value in cycle), key=str.casefold))
            for cycle in existing_cycles.get("global", [])
        }
        existing_file_signatures = {
            (str(scope), tuple(sorted((str(value) for value in cycle), key=str.casefold)))
            for scope, cycles in existing_cycles.get("files", {}).items()
            for cycle in cycles
        }
        newly_detected = {
            "global": [
                cycle for cycle in final_global
                if tuple(sorted((str(value) for value in cycle), key=str.casefold)) not in existing_global_signatures
            ],
            "files": {
                scope: [
                    cycle for cycle in cycles
                    if (str(scope), tuple(sorted((str(value) for value in cycle), key=str.casefold)))
                    not in existing_file_signatures
                ]
                for scope, cycles in final_file.items()
            },
        }
        newly_detected["files"] = {scope: cycles for scope, cycles in newly_detected["files"].items() if cycles}
        if newly_detected["global"] or newly_detected["files"]:
            _log_vortex_rule_cycle_details(
                logger, newly_detected, final_mod_map, active_target_ids,
                phase="new-cycle-detected-during-final-target-validation",
            )
    else:
        logger.info(
            "Vortex active-profile mod dependency rule-cycle validation completed: no global or file-scoped cycles among %s target profile mod(s)",
            len(active_target_ids) if active_target_ids is not None else "all available",
        )
    if rule_rebuild_diagnostics is not None:
        rule_rebuild_diagnostics.update({
            "preservedSourceRuleCycleConflicts": preserved_source_rule_cycle_skips,
            "finalGlobalCycles": len(final_global),
            "finalFileCycleGroups": sum(len(items) for items in (final_file or {}).values()),
        })
    return added, skipped

def _trace_record_identity(record: Any, *, record_key: str | None = None) -> dict[str, Any] | None:
    """Return comparable names and identifiers without exposing filesystem paths."""
    if not isinstance(record, dict):
        return None
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    attrs = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
    source_attrs = vortex.get("modAttributes") if isinstance(vortex.get("modAttributes"), dict) else {}
    archive = record.get("archive") if isinstance(record.get("archive"), dict) else {}
    identifiers = record.get("identifiers") if isinstance(record.get("identifiers"), dict) else {}
    other = identifiers.get("other") if isinstance(identifiers.get("other"), dict) else {}
    provenance = vortex.get("provenance") if isinstance(vortex.get("provenance"), dict) else {}
    download = vortex.get("downloadMetadata") if isinstance(vortex.get("downloadMetadata"), dict) else {}
    mod_info = download.get("modInfo") if isinstance(download.get("modInfo"), dict) else {}
    download_meta = mod_info.get("meta") if isinstance(mod_info.get("meta"), dict) else {}
    return {
        "recordId": record.get("id"),
        "recordKey": record_key,
        "name": record.get("name") or attrs.get("name") or source_attrs.get("modName"),
        "customFileName": attrs.get("customFileName") or source_attrs.get("customFileName"),
        "modName": attrs.get("modName") or source_attrs.get("modName"),
        "version": (record.get("version") or attrs.get("version")
                    or source_attrs.get("version") or download_meta.get("fileVersion")),
        "archiveFileName": (archive.get("fileName") or attrs.get("fileName")
                            or source_attrs.get("fileName") or download_meta.get("fileName")),
        "archiveFormat": (archive.get("format") or source_attrs.get("fileFormat")
                          or (Path(str(archive.get("fileName") or attrs.get("fileName") or "")).suffix.lstrip(".") or None)),
        "nexusModId": (identifiers.get("nexusModId") or attrs.get("modId") or source_attrs.get("modId")),
        "nexusFileId": (identifiers.get("nexusFileId") or attrs.get("fileId") or source_attrs.get("fileId")),
        # Keep the complete identity object as exported by the source manifest,
        # including extension/vendor IDs not known to this Bridge version.
        "allIdentifiers": deepcopy(identifiers),
        "vortexModKey": (vortex.get("vortexModKey") or provenance.get("vortexModKey")
                         or other.get("vortexModKey") or identifiers.get("vortexModKey")
                         or record_key),
        "vortexState": record.get("state"),
    }


def _mapping_json_cell(value: Any) -> str:
    """Serialize nested mapping values compactly for the companion CSV."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) if value is not None else ""


def _mapping_csv_row(entry: dict[str, Any]) -> dict[str, Any]:
    """Flatten the full source/matching/target identity into an Excel-friendly row."""
    source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
    source_ids = source.get("allIdentifiers") if isinstance(source.get("allIdentifiers"), dict) else {}
    source_other = source_ids.get("other") if isinstance(source_ids.get("other"), dict) else {}
    source_vortex_attributes = source.get("sourceVortexModAttributes") if isinstance(source.get("sourceVortexModAttributes"), dict) else {}
    source_identity = source
    source_vortex_ids = source.get("preservedVortexIds") if isinstance(source.get("preservedVortexIds"), dict) else {}
    matching = entry.get("matching") if isinstance(entry.get("matching"), dict) else {}
    target = entry.get("target") if isinstance(entry.get("target"), dict) else {}
    target_identity = target.get("identity") if isinstance(target.get("identity"), dict) else {}
    target_ids = target.get("allIdentifiers") if isinstance(target.get("allIdentifiers"), dict) else {}
    target_other = target_ids.get("other") if isinstance(target_ids.get("other"), dict) else {}
    target_attrs = target.get("allAttributes") if isinstance(target.get("allAttributes"), dict) else {}
    archive_mapping = entry.get("archiveMapping") if isinstance(entry.get("archiveMapping"), dict) else {}
    return {
        "source_mod_ref": entry.get("sourceRef"),
        "source_mo2_name": source.get("mo2SourceFolderName") or source.get("name"),
        "source_record_name": source.get("name"),
        "source_custom_file_name": source.get("customFileName"),
        "source_mod_name": source.get("modName"),
        "source_version": source.get("version"),
        "source_archive_file_name": (source.get("archive") or {}).get("fileName") if isinstance(source.get("archive"), dict) else source.get("archiveFileName"),
        "source_archive_format": (source.get("archive") or {}).get("format") if isinstance(source.get("archive"), dict) else source.get("archiveFormat"),
        "archive_mapping_status": archive_mapping.get("status"),
        "archive_source_download_directory": archive_mapping.get("sourceDownloadDirectory"),
        "archive_source_path": archive_mapping.get("sourcePath"),
        "archive_source_lookup": archive_mapping.get("sourceLookup"),
        "archive_target_download_directory": archive_mapping.get("targetDownloadDirectory"),
        "archive_target_path": archive_mapping.get("targetPath"),
        "archive_local_file_name": archive_mapping.get("localFileName"),
        "archive_target_archive_id": archive_mapping.get("targetArchiveId"),
        "archive_previous_target_archive_id": archive_mapping.get("previousTargetArchiveId"),
        "archive_placeholder_state": archive_mapping.get("placeholderState"),
        "archive_placeholder_reason": archive_mapping.get("placeholderReason"),
        "archive_existing_vortex_issue_json": _mapping_json_cell(archive_mapping.get("existingVortexDownloadProblem")),
        "archive_file_md5": archive_mapping.get("fileMD5"),
        "archive_size_bytes": archive_mapping.get("sizeBytes"),
        "source_game_id": source.get("gameId"),
        "source_nexus_mod_id": source_ids.get("nexusModId") or source_vortex_attributes.get("modId"),
        "source_nexus_file_id": source_ids.get("nexusFileId") or source_vortex_attributes.get("fileId"),
        "source_vortex_mod_key": source_identity.get("sourceVortexModKey") or source_vortex_ids.get("vortexModKey"),
        "source_other_ids_json": _mapping_json_cell(source_other),
        "source_all_identifiers_json": _mapping_json_cell(source_ids),
        "source_vortex_mod_attributes_json": _mapping_json_cell(source.get("sourceVortexModAttributes")),
        "source_vortex_provenance_json": _mapping_json_cell(source.get("sourceVortexProvenance")),
        "matching_status": matching.get("status"),
        "matching_outcome": matching.get("outcome"),
        "matching_rows_json": _mapping_json_cell(matching.get("rows")),
        "matching_source_fields_json": _mapping_json_cell(matching.get("sourceMatchingFields")),
        "matching_matched_row": matching.get("matchedRow"),
        "matching_matched_filters_json": _mapping_json_cell(matching.get("matchedFilters")),
        "matching_identity_resolution": matching.get("identityResolution"),
        "matching_identity_disambiguation_json": _mapping_json_cell(matching.get("identityDisambiguation")),
        "matching_row_diagnostics_json": _mapping_json_cell(matching.get("rowDiagnostics")),
        "matching_candidate_details_json": _mapping_json_cell(matching.get("candidateDetails")),
        "matching_ambiguous": matching.get("ambiguous"),
        "matching_source_collision_refs_json": _mapping_json_cell(matching.get("sourceCollisionRefs")),
        "matching_source_duplicate_refs_json": _mapping_json_cell(matching.get("sourceDuplicateRefs")),
        "target_vortex_storage_key": target.get("storageKey"),
        "target_name": target_identity.get("name") or target_attrs.get("customFileName") or target_attrs.get("modName"),
        "target_custom_file_name": target_identity.get("customFileName") or target_attrs.get("customFileName"),
        "target_mod_name": target_identity.get("modName") or target_attrs.get("modName"),
        "target_version": target_identity.get("version") or target_attrs.get("version"),
        "target_archive_file_name": target_identity.get("archiveFileName") or target_attrs.get("fileName"),
        "target_game_id": target.get("gameId") or target_identity.get("gameId"),
        "target_nexus_mod_id": target_identity.get("nexusModId") or target_attrs.get("modId"),
        "target_nexus_file_id": target_identity.get("nexusFileId") or target_attrs.get("fileId"),
        "target_vortex_mod_key": target.get("storageKey") or target_identity.get("vortexModKey"),
        "target_other_ids_json": _mapping_json_cell(target_other),
        "target_all_identifiers_json": _mapping_json_cell(target_ids),
        "target_all_attributes_json": _mapping_json_cell(target_attrs),
        "mapping_status": entry.get("status"),
    }


def _find_run_log_directory(logger: logging.Logger) -> Path | None:
    """Resolve the per-run log directory from the configured logger handlers."""
    explicit = getattr(logger, "_mvtb_run_dir", None)
    if explicit:
        try:
            candidate = Path(explicit)
            if candidate.is_dir():
                return candidate
        except (TypeError, ValueError, OSError):
            pass
    for handler in getattr(logger, "handlers", ()):
        if not isinstance(handler, logging.FileHandler):
            continue
        try:
            path = Path(handler.baseFilename)
            if path.name.casefold() in {"transfer.log", "application.log", "debug.log"} and path.parent.is_dir():
                return path.parent
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
    return None


def _write_mod_mapping_files(
    mapping_table: list[dict[str, Any]], mapping_summary: dict[str, Any],
    game_id: str, logger: logging.Logger,
) -> dict[str, str]:
    """Write full JSON and flattened CSV mapping artifacts into this run's log folder."""
    run_dir = _find_run_log_directory(logger)
    if run_dir is None:
        logger.debug("Mod Mapping export skipped because no per-run file logger is attached")
        return {}
    display_mapping_table = strip_mod_name_version_suffix_fields(deepcopy(mapping_table))
    document = {
        "schemaVersion": 2,
        "application": "MO2 Vortex Transfer Bridge",
        "applicationVersion": APP_VERSION,
        "direction": "MO2 -> Vortex",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "gameId": str(game_id or ""),
        "matchingRows": deepcopy(mapping_summary.get("matchingRows") or []),
        "summary": deepcopy(mapping_summary),
        "mappingTable": display_mapping_table,
        "fieldNotes": {
            "source.mo2SourceFolderName": "Exact MO2 mod-folder name after removing only the leading activation marker from modlist.txt; category/numbered prefixes are retained.",
            "matching.sourceMatchingFields": "Values and provenance for every source field considered by the configured Mod Matching rows.",
            "matching.rowDiagnostics": "Candidate counts, IDs, filter intersections and outcome for each configured AND/OR row.",
            "target.storageKey": "The actual Vortex persistent.mods storage key used by the transfer.",
            "allIdentifiers/allAttributes": "Complete source/target identifier and Vortex attribute payloads available at match time.",
            "archiveMapping": "Archive source and Vortex destination paths are attached only after the source mod has a unique target in the central Mod Matching table; MD5 and size come from the verified archive bytes.",
        },
    }
    document = sanitize_diagnostic_value(document)
    json_path = run_dir / "Mod Mapping.json"
    csv_path = run_dir / "Mod Mapping.csv"
    written: dict[str, str] = {}
    try:
        json_temp = json_path.with_suffix(json_path.suffix + ".tmp")
        json_temp.write_text(json.dumps(document, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(json_temp, json_path)
        written["json"] = str(json_path)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write Mod Mapping JSON artifact: %s", exc)
    try:
        csv_temp = csv_path.with_suffix(csv_path.suffix + ".tmp")
        rows = [sanitize_diagnostic_value(_mapping_csv_row(strip_mod_name_version_suffix_fields(deepcopy(item))))
                for item in mapping_table if isinstance(item, dict)]
        fieldnames = list(rows[0]) if rows else list(_mapping_csv_row({}).keys())
        with csv_temp.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(csv_temp, csv_path)
        written["csv"] = str(csv_path)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write Mod Mapping CSV artifact: %s", exc)
    if written:
        logger.info(
            "MO2 -> Vortex Mod Mapping artifacts saved: entries=%d JSON=%s CSV=%s",
            len(mapping_table), written.get("json", "not-written"), written.get("csv", "not-written"),
        )
    return written


def _build_dependency_source_audit(
    dependency_report: dict[str, Any],
    mo2_overwrite_analysis: dict[str, Any],
    *,
    dependencies_selected: bool,
    mo2_file_conflict_rules_enabled: bool,
    file_conflict_rule_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep the three MO2 -> Vortex rule-evidence families independently auditable."""
    report = dependency_report if isinstance(dependency_report, dict) else {}
    counts = report.get("counts") if isinstance(report.get("counts"), dict) else {}
    edges = report.get("resolvedEdges") if isinstance(report.get("resolvedEdges"), list) else []
    application = report.get("nativeRuleApplication") if isinstance(report.get("nativeRuleApplication"), dict) else {}
    by_source = application.get("bySource") if isinstance(application.get("bySource"), dict) else {}
    application_records = application.get("records") if isinstance(application.get("records"), list) else []

    def as_int(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    def native_source(source: str, display_name: str, evidence_prefix: str) -> dict[str, Any]:
        applied = by_source.get(source) if isinstance(by_source.get(source), dict) else {}
        source_edges = [item for item in edges if isinstance(item, dict) and item.get("source") == source]
        applied_rows = [item for item in application_records if isinstance(item, dict) and item.get("source") == source]
        resolved = as_int(counts.get(f"{evidence_prefix}.resolved"))
        if source == "nexus_mod_page":
            resolved += as_int(counts.get("nexus_mod_page.resolved_by_same_owner_dependency"))
            ignored = as_int(counts.get("nexus_mod_page.ignored")) + as_int(counts.get("nexus_mod_page_dlc.ignored"))
            unresolved = as_int(counts.get("nexus_mod_page.unresolved"))
        else:
            ignored = as_int(counts.get("plugin_master.ignored"))
            unresolved = 0
        return {
            "source": source,
            "name": display_name,
            "enabled": bool(dependencies_selected),
            "status": str(report.get("status") or ("resolved" if dependencies_selected else "not_selected")),
            "evidence": {"resolved": resolved, "unresolved": unresolved, "ignored": ignored},
            "resolvedEdges": len(source_edges),
            "rules": {
                "created": as_int(applied.get("created")),
                "alreadyPresent": as_int(applied.get("alreadyPresent")),
                "skipped": as_int(applied.get("skipped")),
            },
            "edges": deepcopy(source_edges),
            "applicationRecords": deepcopy(applied_rows),
        }

    overwrite = mo2_overwrite_analysis if isinstance(mo2_overwrite_analysis, dict) else {}
    stats = file_conflict_rule_stats if isinstance(file_conflict_rule_stats, dict) else {}
    pairs = overwrite.get("pairs") if isinstance(overwrite.get("pairs"), list) else []
    conflict_source = {
        "source": "mo2_file_conflict",
        "name": "MO2 same-file conflicts / left-pane priority",
        "enabled": bool(mo2_file_conflict_rules_enabled),
        "status": str(overwrite.get("status") or ("enabled" if mo2_file_conflict_rules_enabled else "not_selected")),
        "scan": {
            "modsScanned": as_int(overwrite.get("scannedMods")),
            "fileEntries": as_int(overwrite.get("fileEntries")),
            "conflictingFilePaths": as_int(overwrite.get("conflictingFilePaths")),
            "ambiguousConflictPaths": as_int(overwrite.get("ambiguousConflictPaths")),
        },
        "evidence": {
            "pairCandidates": len(pairs),
            "mappedPairs": as_int(overwrite.get("resolvedPairCount")),
            "unmappedPairs": as_int(overwrite.get("unmappedPairCount")),
            "sameTargetMappingPairs": as_int(overwrite.get("sameTargetMappingPairCount")),
        },
        "rules": {
            "created": as_int(stats.get("created")),
            "alreadyPresent": as_int(stats.get("alreadyPresent")),
            "blockedByOppositeRulePath": as_int(stats.get("blockedByOppositeRulePath")),
            "notInTargetProfile": as_int(stats.get("notInTargetProfile")),
            "unrepresented": as_int(stats.get("unrepresented")),
        },
        "pairs": deepcopy(pairs),
        "ambiguousFiles": deepcopy(overwrite.get("ambiguousFiles", [])) if isinstance(overwrite.get("ambiguousFiles"), list) else [],
    }
    return {
        "schemaVersion": 1,
        "application": "MO2 Vortex Transfer Bridge",
        "applicationVersion": APP_VERSION,
        "direction": "MO2 -> Vortex",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "sources": {
            "nexus_mod_page": native_source("nexus_mod_page", "Nexus mod-page requirements", "nexus_mod_page"),
            "plugin_master": native_source("plugin_master", "Plugin master dependencies", "plugin_master"),
            "mo2_file_conflict": conflict_source,
        },
    }


def _write_dependency_source_audit_files(
    source_audit: dict[str, Any], logger: logging.Logger,
) -> dict[str, str]:
    """Write a compact three-source CSV plus full per-edge JSON audit."""
    run_dir = _find_run_log_directory(logger)
    if run_dir is None:
        logger.debug("Dependency source audit export skipped: no per-run log directory")
        return {}
    source_audit = sanitize_diagnostic_value(source_audit)
    sources = source_audit.get("sources") if isinstance(source_audit.get("sources"), dict) else {}
    json_path = run_dir / "Dependency Sources.json"
    csv_path = run_dir / "Dependency Sources.csv"
    written: dict[str, str] = {}
    try:
        temp_path = json_path.with_suffix(json_path.suffix + ".tmp")
        temp_path.write_text(json.dumps(source_audit, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(temp_path, json_path)
        written["sourcesJson"] = str(json_path)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write Dependency Sources JSON artifact: %s", exc)
    def as_int(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    fields = [
        "source", "name", "enabled", "status",
        "evidence_resolved", "evidence_unresolved", "evidence_ignored",
        "resolved_edges", "rules_created", "rules_already_present", "rules_skipped",
        "rules_blocked_opposite_path", "rules_not_in_target_profile", "rules_unrepresented",
        "pair_candidates", "mapped_pairs", "same_target_mapping_pairs",
        "mods_scanned", "file_entries", "conflicting_file_paths", "notes",
    ]
    rows: list[dict[str, Any]] = []
    for key in ("nexus_mod_page", "plugin_master", "mo2_file_conflict"):
        item = sources.get(key) if isinstance(sources.get(key), dict) else {}
        evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        rules = item.get("rules") if isinstance(item.get("rules"), dict) else {}
        scan = item.get("scan") if isinstance(item.get("scan"), dict) else {}
        rows.append({
            "source": key,
            "name": item.get("name", ""),
            "enabled": bool(item.get("enabled", False)),
            "status": item.get("status", "not_available"),
            "evidence_resolved": evidence.get("resolved", evidence.get("mappedPairs", 0)),
            "evidence_unresolved": evidence.get("unresolved", evidence.get("unmappedPairs", 0)),
            "evidence_ignored": evidence.get("ignored", 0),
            "resolved_edges": item.get("resolvedEdges", evidence.get("pairCandidates", 0)),
            "rules_created": rules.get("created", 0),
            "rules_already_present": rules.get("alreadyPresent", 0),
            "rules_skipped": as_int(rules.get("skipped")),
            "rules_blocked_opposite_path": as_int(rules.get("blockedByOppositeRulePath")),
            "rules_not_in_target_profile": as_int(rules.get("notInTargetProfile")),
            "rules_unrepresented": as_int(rules.get("unrepresented")),
            "pair_candidates": evidence.get("pairCandidates", 0),
            "mapped_pairs": evidence.get("mappedPairs", 0),
            "same_target_mapping_pairs": evidence.get("sameTargetMappingPairs", 0),
            "mods_scanned": scan.get("modsScanned", 0),
            "file_entries": scan.get("fileEntries", 0),
            "conflicting_file_paths": scan.get("conflictingFilePaths", 0),
            "notes": item.get("name", ""),
        })
    rows = [sanitize_diagnostic_value(row) for row in rows]
    try:
        temp_path = csv_path.with_suffix(csv_path.suffix + ".tmp")
        with temp_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temp_path, csv_path)
        written["sourcesCsv"] = str(csv_path)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write Dependency Sources CSV artifact: %s", exc)
    if written:
        logger.info(
            "Dependency source audit artifacts saved: sources=3 JSON=%s CSV=%s",
            written.get("sourcesJson", "not-written"), written.get("sourcesCsv", "not-written"),
        )
    return written


def _write_dependency_reconciliation_artifact(
    records_by_ref: dict[str, dict[str, Any]], ordered_entries: list[dict[str, Any]],
    mod_id_by_ref: dict[str, str], dependency_report: dict[str, Any],
    manifest: dict[str, Any], game_id: str, logger: logging.Logger,
    source_audit: dict[str, Any] | None = None,
    archive_file_mappings: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Persist a per-mod deferred-dependency ledger for a later safe recheck.

    The ledger does not invent or write missing dependencies. It records the
    exact source identity, target Vortex storage key, current evidence/lookup
    state and destination rules path so later enrichment can patch only the
    intended owner record after all mods have been mapped.
    """
    run_dir = _find_run_log_directory(logger)
    if run_dir is None:
        logger.debug("Dependency reconciliation export skipped: no per-run log directory")
        return {}
    resolution_rows = [
        item for item in dependency_report.get("records", [])
        if isinstance(item, dict)
    ] if isinstance(dependency_report.get("records"), list) else []
    by_owner: dict[str, list[dict[str, Any]]] = {}
    for item in resolution_rows:
        owner = str(item.get("ownerModRef") or "").strip()
        if owner:
            by_owner.setdefault(owner, []).append(deepcopy(item))
    application = dependency_report.get("nativeRuleApplication")
    application = application if isinstance(application, dict) else {}
    application_rows = application.get("records") if isinstance(application.get("records"), list) else []
    applied_by_owner: dict[str, list[dict[str, Any]]] = {}
    for item in application_rows:
        if not isinstance(item, dict):
            continue
        owner = str(item.get("requiringModRef") or "").strip()
        if owner:
            applied_by_owner.setdefault(owner, []).append(deepcopy(item))
    extensions = manifest.get("extensions") if isinstance(manifest.get("extensions"), dict) else {}
    lookup_summary = extensions.get("nexusFileRequirementsLookup")
    if not isinstance(lookup_summary, dict):
        lookup_summary = {}
    records: list[dict[str, Any]] = []
    csv_rows: list[dict[str, Any]] = []
    archive_file_mappings = archive_file_mappings if isinstance(archive_file_mappings, dict) else {}
    deferred_items: list[dict[str, Any]] = []
    for entry in ordered_entries:
        if not isinstance(entry, dict):
            continue
        source_ref = str(entry.get("modRef") or "").strip()
        source_record = records_by_ref.get(source_ref)
        if not source_ref or not isinstance(source_record, dict):
            continue
        target_key = str(mod_id_by_ref.get(source_ref) or "").strip()
        source_extensions = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
        mo2_extension = source_extensions.get("mo2") if isinstance(source_extensions.get("mo2"), dict) else {}
        identifiers = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
        page = source_record.get("nexusModPageRequirements")
        page = page if isinstance(page, dict) else {}
        file_requirements = source_record.get("nexusFileRequirements")
        file_requirements = file_requirements if isinstance(file_requirements, dict) else {}
        source_archive = source_record.get("archive") if isinstance(source_record.get("archive"), dict) else {}
        source_archive_name = str(source_archive.get("fileName") or source_archive.get("filename") or "")
        requirements_mode = str(page.get("requirementsMode") or "legacy_or_unknown")
        file_lookup_status = str(file_requirements.get("status") or "not_fetched")
        file_id = str(identifiers.get("nexusFileId") or "")
        mod_id = str(identifiers.get("nexusModId") or "")
        owner_reports = by_owner.get(source_ref, [])
        owner_application = applied_by_owner.get(source_ref, [])
        resolved_source_reports = [item for item in owner_reports if item.get("status") == "resolved"]
        unresolved_reports = [item for item in owner_reports if item.get("status") == "unresolved"]
        ignored_reports = [item for item in owner_reports if item.get("status") == "ignored"]
        deferred_reasons: list[str] = []
        def _count_value(key: str) -> int:
            try:
                return max(0, int(lookup_summary.get(key) or 0))
            except (TypeError, ValueError, OverflowError):
                return 0
        if requirements_mode == "file_to_file" and file_lookup_status not in {"fetched", "partial"}:
            if not file_id:
                reason = "exact_file_requirements_missing_owner_file_id"
            elif _count_value("skippedWithoutApiKey") or _count_value("skipped_without_api_key"):
                reason = "exact_file_requirements_not_available"
            elif _count_value("skippedBySafetyCap") or _count_value("skipped_by_safety_cap"):
                reason = "exact_file_requirements_deferred_by_per_run_safety_cap"
            elif file_lookup_status in {"lookup_failed", "failed", "unavailable"}:
                reason = "exact_file_requirements_lookup_failed"
            else:
                reason = f"exact_file_requirements_not_available:{file_lookup_status}"
            deferred_reasons.append(reason)
        vortex_extension = (
            source_extensions.get("vortex")
            if isinstance(source_extensions.get("vortex"), dict) else {}
        )
        source_dependencies = source_record.get("dependencies")
        source_dependencies = source_dependencies if isinstance(source_dependencies, list) else []
        if unresolved_reports:
            deferred_reasons.extend(sorted({
                str(item.get("reason") or "unresolved_requirement")
                for item in unresolved_reports
            }))
        record = {
            "sourceModRef": source_ref,
            "sourceName": str(source_record.get("name") or ""),
            "sourceFolderName": str(mo2_extension.get("sourceFolderName") or source_record.get("name") or ""),
            "nexusModId": mod_id,
            "nexusFileId": file_id,
            "requirementsMode": requirements_mode,
            "fileRequirementsStatus": file_lookup_status,
            "companionDependenciesKnown": vortex_extension.get("dependenciesKnown") is True,
            "companionDependencySourceField": vortex_extension.get("dependenciesSourceField"),
            "companionDependencyEntries": len(source_dependencies),
            "targetVortexKey": target_key or None,
            "targetModRecordMapped": bool(target_key),
            "targetRulesPath": (
                f'persistent.mods[{json.dumps(str(game_id))}][{json.dumps(target_key)}].rules'
                if target_key else None
            ),
            "sourceArchiveFileName": source_archive_name or None,
            "archiveMapping": deepcopy(archive_file_mappings.get(source_ref, {})),
            "resolvedEvidenceCount": len(resolved_source_reports),
            "nativeRuleApplication": {
                "created": sum(1 for item in owner_application if item.get("status") == "created"),
                "alreadyPresent": sum(1 for item in owner_application if item.get("status") == "already_present"),
                "skipped": sum(1 for item in owner_application if item.get("status") == "skipped"),
                "requiresCreated": sum(1 for item in owner_application if item.get("status") == "created" and str(item.get("relationshipType") or "requires").casefold() != "recommends"),
                "recommendsCreated": sum(1 for item in owner_application if item.get("status") == "created" and str(item.get("relationshipType") or "requires").casefold() == "recommends"),
                "requiresAlreadyPresent": sum(1 for item in owner_application if item.get("status") == "already_present" and str(item.get("relationshipType") or "requires").casefold() != "recommends"),
                "recommendsAlreadyPresent": sum(1 for item in owner_application if item.get("status") == "already_present" and str(item.get("relationshipType") or "requires").casefold() == "recommends"),
            },
            "deferredReasons": sorted(set(deferred_reasons)),
            "unresolvedRequirements": [
                {
                    "source": item.get("source"), "identity": item.get("identity"),
                    "reason": item.get("reason"), "groupId": item.get("groupId"),
                    "candidateSourceRefs": item.get("candidateModRefs", []),
                    "candidateVortexKeys": [
                        str(mod_id_by_ref.get(str(candidate)) or "")
                        for candidate in item.get("candidateModRefs", [])
                        if str(mod_id_by_ref.get(str(candidate)) or "")
                    ],
                }
                for item in unresolved_reports
            ],
            "ignoredRequirements": [
                {
                    "source": item.get("source"), "identity": item.get("identity"),
                    "reason": item.get("reason"), "groupId": item.get("groupId"),
                    "candidateSourceRefs": item.get("candidateModRefs", []),
                }
                for item in ignored_reports
            ],
        }
        records.append(record)
        for reason in record["deferredReasons"]:
            deferred_items.append({
                "sourceModRef": source_ref,
                "sourceName": record["sourceName"],
                "nexusModId": mod_id, "nexusFileId": file_id,
                "targetVortexKey": target_key or None,
                "targetRulesPath": record["targetRulesPath"],
                "reason": reason,
            })
        csv_rows.append({
            "sourceModRef": source_ref, "sourceName": record["sourceName"],
            "sourceFolderName": record["sourceFolderName"],
            "nexusModId": mod_id, "nexusFileId": file_id,
            "requirementsMode": requirements_mode,
            "fileRequirementsStatus": file_lookup_status,
            "companionDependenciesKnown": vortex_extension.get("dependenciesKnown") is True,
            "companionDependencyEntries": len(source_dependencies),
            "targetVortexKey": target_key,
            "targetRulesPath": record["targetRulesPath"] or "",
            "archiveFileName": (record.get("sourceArchiveFileName") or record["archiveMapping"].get("sourceFileName") or ""),
            "archiveStatus": (record["archiveMapping"].get("status") or ""),
            "targetArchiveId": (record["archiveMapping"].get("targetArchiveId") or ""),
            "archiveLocalFileName": (record["archiveMapping"].get("localFileName") or ""),
            "resolvedEvidenceCount": len(resolved_source_reports),
            "requiresCreated": record["nativeRuleApplication"]["requiresCreated"],
            "recommendsCreated": record["nativeRuleApplication"]["recommendsCreated"],
            "requiresAlreadyPresent": record["nativeRuleApplication"]["requiresAlreadyPresent"],
            "recommendsAlreadyPresent": record["nativeRuleApplication"]["recommendsAlreadyPresent"],
            "nativeRulesCreated": record["nativeRuleApplication"]["created"],
            "nativeRulesAlreadyPresent": record["nativeRuleApplication"]["alreadyPresent"],
            "unresolvedCount": len(unresolved_reports),
            "ignoredCount": len(ignored_reports),
            "deferredReasons": "; ".join(record["deferredReasons"]),
        })
    document = {
        "schemaVersion": 1,
        "application": "MO2 Vortex Transfer Bridge",
        "applicationVersion": APP_VERSION,
        "direction": "MO2 -> Vortex",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "gameId": str(game_id or ""),
        "phase": "initial_transfer_with_deferred_dependency_reconciliation",
        "policy": {
            "orderOnlyEvidenceCreatesRequires": False,
            "ambiguousTargetsAreGuessed": False,
            "unresolvedRequirementsAreWrittenAsRules": False,
            "destination": "persistent.mods[gameId][ownerVortexKey].rules",
            "followUp": "Re-fetch or enrich only the pending source dependencies, resolve against the stored Vortex key map, then append verified rules to the recorded owner path.",
        },
        "nexusFileRequirementsLookup": deepcopy(lookup_summary),
        "dependencyEvidenceCounts": deepcopy(dependency_report.get("counts", {})) if isinstance(dependency_report.get("counts"), dict) else {},
        "summary": {
            "mods": len(records),
            "mappedMods": sum(1 for item in records if item["targetModRecordMapped"]),
            "modsWithDeferredData": sum(1 for item in records if item["deferredReasons"]),
            "deferredItems": len(deferred_items),
            "unresolvedRequirementEntries": sum(len(item["unresolvedRequirements"]) for item in records),
        },
        "mods": records,
        "deferredItems": deferred_items,
        "resolvedEdges": deepcopy(dependency_report.get("resolvedEdges", [])),
        "ruleApplication": deepcopy(application),
        "dependencySources": deepcopy(source_audit) if isinstance(source_audit, dict) else {},
    }
    document = sanitize_diagnostic_value(document)
    csv_rows = [sanitize_diagnostic_value(row) for row in csv_rows]
    written: dict[str, str] = {}
    json_path = run_dir / "Dependency Reconciliation.json"
    csv_path = run_dir / "Dependency Reconciliation.csv"
    try:
        temp_path = json_path.with_suffix(json_path.suffix + ".tmp")
        temp_path.write_text(json.dumps(document, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        os.replace(temp_path, json_path)
        written["json"] = str(json_path)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write Dependency Reconciliation JSON artifact: %s", exc)
    try:
        fieldnames = list(csv_rows[0]) if csv_rows else [
            "sourceModRef", "sourceName", "sourceFolderName", "nexusModId", "nexusFileId",
            "requirementsMode", "fileRequirementsStatus", "targetVortexKey", "targetRulesPath",
            "resolvedEvidenceCount", "requiresCreated", "recommendsCreated",
            "requiresAlreadyPresent", "recommendsAlreadyPresent",
            "nativeRulesCreated", "nativeRulesAlreadyPresent",
            "unresolvedCount", "deferredReasons",
        ]
        temp_path = csv_path.with_suffix(csv_path.suffix + ".tmp")
        with temp_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(csv_rows)
        os.replace(temp_path, csv_path)
        written["csv"] = str(csv_path)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write Dependency Reconciliation CSV artifact: %s", exc)
    if written:
        logger.info(
            "Dependency reconciliation artifacts saved: mods=%d deferred=%d JSON=%s CSV=%s",
            len(records), len(deferred_items), written.get("json", "not-written"),
            written.get("csv", "not-written"),
        )
    return written


def _first_alphabetical_active_sample(
    ordered_entries: list[dict[str, Any]], records_by_ref: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Pick the alphabetically first active member, preferring explicit True status.

    Active-only exports can intentionally omit status values. In that case the
    already filtered profile membership list is the authoritative active set.
    """
    explicit_active: list[tuple[str, str, int, dict[str, Any], dict[str, Any]]] = []
    active_membership_unknown: list[tuple[str, str, int, dict[str, Any], dict[str, Any]]] = []
    for index, entry in enumerate(ordered_entries):
        if not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        mod_ref = str(entry.get("modRef") or "")
        record = records_by_ref.get(mod_ref)
        if not isinstance(record, dict):
            continue
        identity = _trace_record_identity(record, record_key=mod_ref) or {}
        sort_name = str(identity.get("customFileName") or identity.get("name") or mod_ref)
        candidate = (sort_name.casefold(), mod_ref.casefold(), index, entry, identity)
        if entry.get("enabled") is True:
            explicit_active.append(candidate)
        else:
            active_membership_unknown.append(candidate)
    candidates = explicit_active or active_membership_unknown
    if not candidates:
        return None
    _sort_name, _sort_ref, index, entry, identity = min(candidates, key=lambda item: (item[0], item[1]))
    return {
        "profileEntryIndex": index,
        "modRef": str(entry.get("modRef") or ""),
        "sortName": str(identity.get("customFileName") or identity.get("name") or entry.get("modRef") or ""),
        "sourceIdentity": identity,
        "enabled": entry.get("enabled"),
        "activeStatusInferredFromProfileMembership": entry.get("enabled") is None,
        "priority": entry.get("priority"),
    }


def _log_transfer_sample_trace(
    logger: logging.Logger, sample: Any, target_record: Any, *,
    source_manager: str, target_manager: str, verification_phase: str,
) -> None:
    """Write one end-to-end before/intermediate/after identity trace to transfer.log."""
    if not isinstance(sample, dict):
        message = "Transfer sample trace unavailable: no active source-profile membership record exists"
        logger.info(message)
        setattr(logger, "_mvtb_transfer_sample_trace_message", message)
        return
    target_key = str(sample.get("targetKey") or "")
    payload = {
        "sample": "alphabetically_first_active_source_mod",
        "sortName": sample.get("sortName"),
        "sourceLauncher": source_manager.upper(),
        "sourceProfile": sample.get("sourceProfile"),
        "sourceBeforeTransfer": sample.get("sourceIdentity"),
        "sourceProfileMembership": {
            "enabledStatus": sample.get("enabled"),
            "statusInferredFromActiveProfileMembership": sample.get("activeStatusInferredFromProfileMembership", False),
            "profileEntryIndex": sample.get("profileEntryIndex"),
            "priority": sample.get("priority"),
        },
        "intermediateVariables": {
            "profileMembership": "ordered_entries[profileEntryIndex]",
            "sourceRecord": "records_by_ref[mod_ref]",
            "matchingInput": "record",
            "matchingCall": "matching_context.find_candidates(record)",
            "matchingContextVariable": "matching_context",
            "matchingTargetCatalogCount": (sample.get("matchingResult") or {}).get("matchingTargetCatalogCount"),
            "matchingRows": sample.get("matchingRows"),
            "matchingInputVariable": "record",
            "matchingInputValue": sample.get("sourceIdentity"),
            "matchingResultVariable": "candidates",
            "matchingResult": sample.get("matchingResult"),
            "sourceToTargetMappingVariable": "mod_mapping_by_ref[mod_ref].target.storageKey",
            "mappedTargetKey": target_key or None,
            "preparedTargetRecord": "new_mods[target_key]",
            "preparedTargetValue": sample.get("preparedTarget"),
        },
        "targetLauncher": target_manager.upper(),
        "targetAfterTransfer": _trace_record_identity(target_record, record_key=target_key) if target_record else None,
        "verificationPhase": verification_phase,
        "targetFoundAfterTransfer": isinstance(target_record, dict),
    }
    trace_message = (
        "Transfer sample trace (alphabetically first active source mod): "
        + json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )
    logger.info("%s", trace_message)
    setattr(logger, "_mvtb_transfer_sample_trace_message", trace_message)


def _new_vortex_profile_id(existing_ids: Any) -> str:
    """Generate a 9-character Vortex-style profile ID, avoiding existing IDs."""
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz-"
    existing = {str(value) for value in existing_ids} if isinstance(existing_ids, (dict, list, tuple, set)) else set()
    for _ in range(256):
        candidate = "".join(secrets.choice(alphabet) for _ in range(9))
        if candidate not in existing:
            return candidate
    raise DirectVortexMigrationError("Could not generate a unique 9-character Vortex profile ID.")


def _plugin_file_diagnostics(plugins_text: Any, plugin_order: Any) -> dict[str, Any]:
    """Summarize MO2's plugin activation list and load-order file without altering them."""
    plugin_extensions = (".esm", ".esp", ".esl")
    enabled_plugins: list[str] = []
    listed_plugins: list[str] = []
    if isinstance(plugins_text, str):
        for raw_line in plugins_text.lstrip("\ufeff").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            enabled = line.startswith("*")
            name = line[1:].strip() if line[:1] in {"*", "-"} else line
            if name.casefold().endswith(plugin_extensions):
                listed_plugins.append(name)
                if enabled:
                    enabled_plugins.append(name)
    ordered = [str(item).strip() for item in plugin_order
               if str(item).strip().casefold().endswith(plugin_extensions)] if isinstance(plugin_order, list) else []
    ordered_folded = {item.casefold() for item in ordered}
    missing_from_order = [name for name in enabled_plugins if name.casefold() not in ordered_folded]
    return {
        "pluginsTxtPresent": isinstance(plugins_text, str) and bool(plugins_text.strip()),
        "pluginsTxtPluginEntries": len(listed_plugins),
        "pluginsTxtEnabledPlugins": len(enabled_plugins),
        "loadOrderEntries": len(ordered),
        "enabledPluginsMissingFromLoadOrder": missing_from_order,
    }



def _apply_resolved_requirement_edges(
    edges: list[dict[str, Any]], mod_id_by_ref: dict[str, str],
    new_mods: dict[str, Any], existing_mods: dict[str, Any],
    logger: logging.Logger,
) -> dict[str, Any]:
    """Write resolved requirement/recommendation edges as native Vortex rules.

    Resolver orientation is related source ref -> requiring source ref. Vortex
    stores the rule on the requiring mod, with reference.id pointing at the
    related destination record. Only IDs already produced by Mod Matching in
    this transfer are eligible; no name or Nexus-ID destination fallback exists.
    """
    report: dict[str, Any] = {
        "edgesResolved": len(edges), "rulesCreated": 0, "rulesAlreadyPresent": 0,
        "requiresCreated": 0, "recommendsCreated": 0,
        "requiresAlreadyPresent": 0, "recommendsAlreadyPresent": 0,
        "rulesSkippedUnmapped": 0, "rulesSkippedMissingRecord": 0,
        "rulesSkippedCycle": 0, "bySource": {}, "records": [],
    }
    if not edges:
        return report
    target_ids = {str(value) for value in mod_id_by_ref.values() if str(value)}
    complete = _target_profile_mod_records(target_ids, new_mods, existing_mods, logger)
    graph: dict[str, set[str]] = {}
    for owner_key, owner_record in complete.items():
        rules = owner_record.get("rules") if isinstance(owner_record, dict) and isinstance(owner_record.get("rules"), list) else []
        for rule in rules:
            if _vortex_rule_type(rule) not in {"requires", "required"}:
                continue
            payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
            reference = payload.get("reference") if isinstance(payload, dict) else None
            required_key = str(reference.get("id") or "").strip() if isinstance(reference, dict) else ""
            if required_key in target_ids and str(owner_key) in target_ids:
                graph.setdefault(required_key, set()).add(str(owner_key))
                graph.setdefault(str(owner_key), set())

    for edge in edges:
        if not isinstance(edge, dict):
            continue
        required_ref = str(edge.get("requiredModRef") or "").strip()
        owner_ref = str(edge.get("requiringModRef") or "").strip()
        required_key = str(mod_id_by_ref.get(required_ref) or "").strip()
        owner_key = str(mod_id_by_ref.get(owner_ref) or "").strip()
        source = str(edge.get("source") or "unknown")
        relationship_type = str(edge.get("relationshipType") or edge.get("ruleType") or "requires").strip().casefold()
        relationship_type = "recommends" if relationship_type in {"recommend", "recommended", "recommendation", "recommends"} else "requires"
        counter_prefix = relationship_type
        source_stats = report["bySource"].setdefault(source, {"created": 0, "alreadyPresent": 0, "skipped": 0})
        if not required_key or not owner_key or required_key not in target_ids or owner_key not in target_ids:
            report["rulesSkippedUnmapped"] += 1
            source_stats["skipped"] += 1
            report["records"].append({**deepcopy(edge), "status": "skipped", "reason": "endpoint_not_mapped_to_target_profile"})
            continue
        owner_record = new_mods.get(owner_key)
        required_record = complete.get(required_key)
        if not isinstance(owner_record, dict) or not isinstance(required_record, dict):
            report["rulesSkippedMissingRecord"] += 1
            source_stats["skipped"] += 1
            report["records"].append({**deepcopy(edge), "status": "skipped", "reason": "target_record_unavailable"})
            continue
        owner_rules = owner_record.setdefault("rules", [])
        if not isinstance(owner_rules, list):
            owner_rules = []
            owner_record["rules"] = owner_rules
        existing = False
        for rule in owner_rules:
            if _vortex_rule_type(rule) != relationship_type and not (
                relationship_type == "requires" and _vortex_rule_type(rule) == "required"
            ):
                continue
            payload = rule.get("rule") if isinstance(rule.get("rule"), dict) else rule
            reference = payload.get("reference") if isinstance(payload, dict) else None
            if isinstance(reference, dict) and str(reference.get("id") or "") == required_key:
                existing = True
                break
        if existing:
            report["rulesAlreadyPresent"] += 1
            report[f"{counter_prefix}AlreadyPresent"] += 1
            source_stats["alreadyPresent"] += 1
            report["records"].append({**deepcopy(edge), "status": "already_present", "targetRequiredModKey": required_key, "targetRequiringModKey": owner_key})
            continue
        # Adding required -> owner creates a cycle only if owner can already
        # reach required. Never add a guessed or cyclic relationship.
        if relationship_type == "requires" and graph_has_path(graph, owner_key, required_key):
            report["rulesSkippedCycle"] += 1
            source_stats["skipped"] += 1
            report["records"].append({**deepcopy(edge), "status": "skipped", "reason": "would_create_requires_cycle", "targetRequiredModKey": required_key, "targetRequiringModKey": owner_key})
            logger.warning("Skipped resolved MO2 requires relationship because it would create a Vortex requires cycle: required=%s requiring=%s source=%s", required_key, owner_key, source)
            continue
        required_attrs = required_record.get("attributes") if isinstance(required_record.get("attributes"), dict) else {}
        reference: dict[str, Any] = {"id": required_key}
        custom_name = required_attrs.get("customFileName") or required_attrs.get("modName") or required_attrs.get("name")
        if custom_name not in (None, ""):
            reference["customFileName"] = str(custom_name)
        required_version = required_attrs.get("version")
        if required_version not in (None, ""):
            reference["version"] = str(required_version)
        rule = {"type": relationship_type, "reference": reference}
        owner_rules.append(rule)
        if relationship_type == "requires":
            graph.setdefault(required_key, set()).add(owner_key)
            graph.setdefault(owner_key, set())
        report["rulesCreated"] += 1
        report[f"{counter_prefix}Created"] += 1
        source_stats["created"] += 1
        report["records"].append({**deepcopy(edge), "status": "created", "targetRequiredModKey": required_key, "targetRequiringModKey": owner_key, "rule": deepcopy(rule)})
    logger.info(
        "MO2 -> Vortex native requires/recommends rules applied: resolved_edges=%d created=%d already_present=%d skipped_unmapped=%d skipped_missing=%d skipped_cycle=%d",
        report["edgesResolved"], report["rulesCreated"], report["rulesAlreadyPresent"],
        report["rulesSkippedUnmapped"], report["rulesSkippedMissingRecord"], report["rulesSkippedCycle"],
    )
    return report

def _vortex_mod_type_id(record: dict[str, Any]) -> str:
    """Return a real Vortex mod-type ID, using the empty ID for its default type.

    ``modTypeName`` is a user-facing label and must never be written as the
    ``persistent.mods[gameId][modId].type`` identifier. The namespaced
    ``extensions.vortex.modTypeId`` is authoritative. The only legacy
    top-level value accepted without that sidecar is Vortex's built-in
    ``dinput`` ID, which MO2 Root Injector deliberately assigns.
    """
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex_extension = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    explicit_type_id = vortex_extension.get("modTypeId")
    if isinstance(explicit_type_id, str) and explicit_type_id.strip():
        return explicit_type_id.strip()
    legacy_type = record.get("modType")
    if isinstance(legacy_type, str) and legacy_type.strip().casefold() == "dinput":
        return "dinput"
    return ""


def _vortex_file_overrides(record: dict[str, Any]) -> list[Any]:
    """Return a bounded, JSON-safe Vortex fileOverrides array."""
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex_extension = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    raw_overrides = vortex_extension.get("fileOverrides")
    if not isinstance(raw_overrides, list):
        raw_overrides = record.get("fileOverrides")
    return _safe_vortex_file_overrides(raw_overrides)


def _source_mod_version(record: dict[str, Any]) -> str | None:
    """Return the source version used to decide whether local MO2 files differ."""
    value = record.get("version")
    if value in (None, ""):
        attrs = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
        value = attrs.get("version") or attrs.get("modVersion")
    text = str(value or "").strip()
    return text or None


def _target_mod_version(record: dict[str, Any]) -> str | None:
    """Return Vortex's installed version without consulting online update metadata."""
    attrs = record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
    value = attrs.get("version") or attrs.get("modVersion")
    text = str(value or "").strip()
    return text or None


def _versions_differ_for_local_import(source_record: dict[str, Any], target_record: dict[str, Any]) -> bool:
    """Only report a mismatch when both managers provide comparable versions."""
    from .versioning import version_key
    source_version = _source_mod_version(source_record)
    target_version = _target_mod_version(target_record)
    source_key = version_key(source_version)
    target_key = version_key(target_version)
    return source_key is not None and target_key is not None and source_key != target_key


def _build_new_vortex_mod_record(
    record: dict[str, Any], mod_key: str, game_id: str, now_ms: int,
    mod_size_bytes: int, transfer_selection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a new installed-mod record with Vortex-native field shapes."""
    selection = normalize_selection(transfer_selection)
    selected_type_id = "dinput" if is_root_mod(record) else (
        _vortex_mod_type_id(record) if selection.get("mod_type", True) else ""
    )
    return {
        "id": mod_key,
        "state": "installed",
        # Vortex's default mod type is the empty string, not JSON null.
        "type": selected_type_id,
        "installationPath": mod_key,
        "attributes": _mod_attributes(
            record, game_id, now_ms, mod_size_bytes, storage_key=mod_key,
            transfer_selection=selection,
        ),
        "rules": [],
        "fileOverrides": (_vortex_file_overrides(record) if selection.get("mod_rules", True) else []),
    }


def plan_collection_vortex_mod_file_refs(
    manifest: dict[str, Any], collection_entries: list[dict[str, Any]],
    user_data: str | Path, game_id: str, logger: logging.Logger, *,
    matching_rows: list[list[str]] | None = None,
    db_factory: Callable[..., Any] | None = None,
    platform_name: str | None = None,
    selection: dict[str, Any] | None = None,
) -> set[str]:
    """Read-only preflight for the sidecar folders actually needed by Vortex.

    This mirrors the strict ModMatchingContext decision used by
    ``_prepare_mod_entries``. Existing, uniquely matched Vortex installations
    with valid staging folders are reused without extracting their payload.
    New/unmatched mods, missing staging folders and MO2->Vortex local-version
    replacements still receive their verified sidecar files. Ambiguous entries
    remain unextracted because the actual importer skips them before staging.
    """
    if (platform_name or os.name) != "nt":
        raise DirectVortexMigrationError(
            "Vortex Collection matching preflight requires Windows and the direct Vortex LevelDB path."
        )
    if not isinstance(manifest, dict) or not isinstance(collection_entries, list):
        raise DirectVortexMigrationError("The Collection manifest/member list is malformed for Vortex preflight.")
    if selection is not None:
        manifest = apply_manifest_selection(manifest, selection, logger)
        transfer_selection = normalize_selection(selection)
        if not transfer_selection.get("profile_membership", True):
            logger.info("Vortex Collection preflight: profile membership is disabled; no mod sidecar files are needed")
            return set()
        selected_profile = next((item for item in manifest.get("profiles", []) if isinstance(item, dict)), {})
        selected_members = selected_profile.get("mods") if isinstance(selected_profile.get("mods"), list) else []
        selected_refs = {
            str(item.get("modRef") or "").strip()
            for item in selected_members
            if isinstance(item, dict) and str(item.get("modRef") or "").strip()
        }
        collection_entries = [
            item for item in collection_entries
            if isinstance(item, dict) and str(item.get("modRef") or "").strip() in selected_refs
        ]
    root = resolve_vortex_user_data_folder(user_data)
    if not root.is_dir():
        raise FileNotFoundError(f"Vortex user-data folder does not exist: {root}")
    ensure_mod_managers_closed(manager_names=("Vortex",), platform_name=platform_name or os.name)
    clear_stale_vortex_leveldb_lock(root, logger, platform_name=platform_name or os.name)
    state = load_vortex_leveldb_state(root, logger, db_factory=db_factory)
    if not isinstance(state.get("persistent"), dict) or not isinstance(state.get("settings"), dict):
        raise DirectVortexMigrationError("The Vortex database did not return valid persistent/settings data.")

    source_game = str((manifest.get("game") or {}).get("domain") or "") if isinstance(manifest.get("game"), dict) else ""
    target_game = _resolve_vortex_game_id(state, game_id, source_game)
    staging_root = _resolve_staging_folder(state, root, target_game)
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    mods_root = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
    existing_mods = mods_root.get(target_game) if isinstance(mods_root.get(target_game), dict) else {}
    downloads_root = persistent.get("downloads") if isinstance(persistent.get("downloads"), dict) else {}
    existing_downloads = downloads_root.get("files") if isinstance(downloads_root.get("files"), dict) else {}
    context = ModMatchingContext(
        matching_rows or [["name", "version"], ["archive_filename"]], logger,
        game_id=target_game,
    )
    context.add_vortex_targets(existing_mods, existing_downloads, include_unlinked_downloads=True)

    records = manifest.get("mods") if isinstance(manifest.get("mods"), list) else []
    records_by_ref = {
        str(item.get("id")): item for item in records
        if isinstance(item, dict) and item.get("id") not in (None, "")
    }
    source_manager = str((manifest.get("source") or {}).get("manager") or "vortex").casefold()
    needed: set[str] = set()
    matched_reused = missing_or_new = version_replacements = ambiguous = download_only = 0
    staging_resolved = staging_root.resolve()
    for entry in collection_entries:
        if not isinstance(entry, dict):
            continue
        source_ref = str(entry.get("modRef") or "").strip()
        if not source_ref:
            continue
        source_record = records_by_ref.get(source_ref)
        if not isinstance(source_record, dict):
            needed.add(source_ref)
            missing_or_new += 1
            continue
        match_record = deepcopy(source_record)
        strip_mod_name_version_suffix_fields(match_record)
        candidates = context.find_candidates_across_rows(
            match_record, logger=logger, target_label="Vortex Collection destination",
            allow_automatic_identity=False,
        )
        if context.last_ambiguous:
            ambiguous += 1
            continue
        if len(candidates) != 1:
            needed.add(source_ref)
            missing_or_new += 1
            continue
        target_key, target_record = candidates[0]
        if not isinstance(target_record, dict) or target_record.get("mvtbTargetType") == "download_only":
            needed.add(source_ref)
            download_only += 1
            continue
        install_path = str(target_record.get("installationPath") or target_key)
        relative = Path(install_path)
        if relative.is_absolute() or ".." in relative.parts:
            raise DirectVortexMigrationError(
                f"Vortex has an unsafe installationPath during Collection preflight: {install_path!r}"
            )
        existing_folder = staging_root / relative
        try:
            resolved_existing = existing_folder.resolve() if existing_folder.exists() else existing_folder.parent.resolve() / existing_folder.name
            is_inside = resolved_existing != staging_resolved and staging_resolved in resolved_existing.parents
        except OSError:
            is_inside = False
        folder_ready = bool(
            existing_folder.is_dir() and not _is_reparse_or_symlink(existing_folder) and is_inside
        )
        version_mismatch = bool(
            source_manager == "mo2" and _versions_differ_for_local_import(source_record, target_record)
        )
        if version_mismatch:
            needed.add(source_ref)
            version_replacements += 1
        elif not folder_ready:
            needed.add(source_ref)
            missing_or_new += 1
        else:
            matched_reused += 1

    logger.info(
        "Collections -> Vortex pre-extraction Mod Matching completed: members=%d installed_targets=%d matched_reused=%d files_needed=%d version_replacements=%d download_only=%d ambiguous_skipped=%d rows=%s",
        len(collection_entries), sum(1 for item in existing_mods.values() if isinstance(item, dict)),
        matched_reused, len(needed), version_replacements, download_only, ambiguous, context.rows,
    )
    return needed


def _prepare_mod_entries(manifest: dict[str, Any], source_root: Path, target_state: dict[str, Any],
                         game_id: str, staging_root: Path, target_profile_name: str,
                         use_hardlinks: bool, logger: logging.Logger,
                         timestamp_ms: int | None = None,
                         include_mod_rules: bool = True,
                         include_mod_files: bool = False,
                         progress_callback: Callable[[int, int, str, str], None] | None = None,
                         defer_profile_activation: bool = False,
                         overwrite_existing_profile: bool = False,
                         source_mods_root_override: str | Path | None = None,
                         matching_rows: list[list[str]] | None = None,
                         loot_userlist_document: dict[str, Any] | None = None,
                         target_user_data_root: str | Path | None = None,
                         source_download_directory: str | Path | None = None,
                         include_mo2_file_conflict_rules: bool | None = None,
                         cancel_check: Callable[[], None] | None = None,
                         source_folder_overrides_by_ref: dict[str, str | Path] | None = None,
                         source_archives_omitted_from_package: bool = False) -> tuple[dict[str, Any], dict[str, Any], list[Path], dict[str, Any]]:
    """Prepare one exported MO2/Vortex profile for Vortex without overwriting staging folders.

    ``include_mod_files=False`` is metadata-only mode: only mods found through
    the configured Mod Matching rules are attached to the new profile. Unmatched
    mods and unregistered staging folders are never adopted by name. When enabled,
    unmatched mods are copied or hard-linked from the source bundle into a newly
    allocated, collision-free staging folder, depending on filesystem compatibility.
    """
    profiles = manifest.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        raise ValueError("The MO2 export does not contain a profile record.")
    source_profile = profiles[0]
    source_manager = str((manifest.get("source") or {}).get("manager") or "mo2").casefold()
    source_archive_download_directory: Path | None = None
    source_archives_omitted_from_package = source_archives_omitted_from_package is True
    source_archive_directory_explicit = source_download_directory not in (None, "")
    if source_archive_directory_explicit:
        try:
            configured_downloads = Path(source_download_directory).expanduser()
            if not configured_downloads.is_absolute():
                configured_downloads = source_root / configured_downloads
            source_archive_download_directory = Path(os.path.abspath(os.fspath(configured_downloads)))
            logger.info(
                "Using the selected source archive lookup directory for Vortex mapping: manager=%s path=%s",
                source_manager, source_archive_download_directory,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.warning(
                "Could not resolve the selected source archive folder; physical source copies are unavailable and queued placeholders will be used when archive filename metadata is present: %s",
                exc,
            )
    elif not source_archives_omitted_from_package and source_manager == "mo2":
        try:
            source_archive_download_directory = _resolve_mo2_download_directory(source_root, logger)
        except Exception as exc:
            logger.warning(
                "Could not resolve MO2 downloads folder; physical source archive copies are unavailable and queued placeholders will be used when archive filename metadata is present: %s",
                exc,
            )
    elif not source_archives_omitted_from_package and source_manager == "vortex":
        # Direct Vortex -> Vortex transfers pass the source user-data folder as
        # source_root. When the user has not selected a separate archive path,
        # read the source instance's own downloads setting instead of assuming
        # that its downloads use the destination instance's path. Collection
        # packages use a temporary source root without state.v2 and therefore
        # do not accidentally treat extracted mod folders as download archives.
        source_db = source_root / "state.v2"
        if source_db.exists():
            try:
                source_state = load_vortex_leveldb_state(
                    source_root, logger,
                )
                source_archive_download_directory = _resolve_vortex_download_root(
                    source_state, source_root, logger,
                )
                logger.info(
                    "Resolved Vortex source download directory from its own state.v2 settings: %s",
                    source_archive_download_directory,
                )
            except Exception as exc:
                logger.warning(
                    "Could not read the Vortex source download configuration; physical source archives are unavailable and queued placeholders may be created from preserved archive metadata: %s",
                    exc,
                )
    vortex_download_root = _resolve_vortex_download_root(target_state, target_user_data_root, logger)
    if source_manager not in {"mo2", "vortex"}:
        raise DirectVortexMigrationError(f"Unsupported source manager for Vortex profile import: {source_manager!r}")
    profile_entries = source_profile.get("mods") if isinstance(source_profile.get("mods"), list) else []
    raw_transfer_selection = manifest.get("extensions", {}).get("transferSelection", {})
    transfer_selection = normalize_selection(raw_transfer_selection if isinstance(raw_transfer_selection, dict) else {})
    if include_mo2_file_conflict_rules is None:
        include_mo2_file_conflict_rules = transfer_selection.get("mod_rules", True) is True
    else:
        include_mo2_file_conflict_rules = bool(include_mo2_file_conflict_rules)
    transfer_profile_membership = bool(transfer_selection.get("profile_membership", True))
    transfer_mod_status = mod_status_selected(transfer_selection)
    # Only explicitly enabled source-profile mods are transferred. A missing
    # activation flag is accepted only if the bundle itself proves that its
    # exporter already filtered the selected profile to active members (for
    # example, the user selected membership but deselected copying status).
    trusted_active_only = source_manifest_is_trusted_active_only(manifest, source_profile)
    membership_entries = profile_entries if transfer_profile_membership else []
    ordered_entries = sorted(
        (item for item in membership_entries if isinstance(item, dict) and (
            item.get("enabled") is True
            or (trusted_active_only and item.get("enabled") is None)
        )),
        key=_mo2_profile_priority_sort_key,
    )
    excluded_disabled_source = sum(
        1 for item in membership_entries if isinstance(item, dict) and not (
            item.get("enabled") is True
            or (trusted_active_only and item.get("enabled") is None)
        )
    )
    excluded_malformed_source = sum(1 for item in membership_entries if not isinstance(item, dict))
    source_active_ordered_entries = list(ordered_entries)
    records = manifest.get("mods") if isinstance(manifest.get("mods"), list) else []
    # A [v...] tag is a local MO2 side-by-side folder discriminator, not part
    # of the logical mod name that Vortex should receive. Clean only known mod
    # name fields; sourceFolderName (the exact folder reference), archive names
    # and every identifier remain unchanged.
    for source_record in records:
        if isinstance(source_record, dict):
            strip_mod_name_version_suffix_fields(source_record)
    records_by_ref = {str(item.get("id")): item for item in records if isinstance(item, dict) and item.get("id")}
    transfer_trace_sample = _first_alphabetical_active_sample(ordered_entries, records_by_ref)
    if transfer_trace_sample is not None:
        transfer_trace_sample["sourceProfile"] = str(source_profile.get("name") or "")
    logger.info(
        "Source active-only profile selection for Vortex target: membership_included=%s enabled_source_members=%d disabled_or_unverified_source_members_excluded=%d malformed_entries=%d activation_status_included=%s trusted_active_only_provenance=%s",
        transfer_profile_membership, len(ordered_entries), excluded_disabled_source,
        excluded_malformed_source, transfer_mod_status, trusted_active_only,
    )
    if not ordered_entries:
        logger.info("The selected data does not include profile membership entries; a blank Vortex profile will be created.")

    persistent = target_state.get("persistent") if isinstance(target_state.get("persistent"), dict) else {}
    mods_by_game = persistent.get("mods") if isinstance(persistent.get("mods"), dict) else {}
    existing_mods = mods_by_game.get(game_id)
    if not isinstance(existing_mods, dict):
        existing_mods = {}
    downloads_root = persistent.get("downloads") if isinstance(persistent.get("downloads"), dict) else {}
    existing_downloads = downloads_root.get("files") if isinstance(downloads_root.get("files"), dict) else {}
    profiles_map = _find_game_profiles(target_state, game_id)
    existing_profile = find_vortex_profile_by_name(target_state, game_id, target_profile_name)
    if existing_profile and not overwrite_existing_profile:
        raise FileExistsError(
            f"A Vortex profile named '{target_profile_name}' already exists for {game_id}. Confirm overwrite first."
        )
    if existing_profile and overwrite_existing_profile:
        logger.info(
            "Explicit overwrite confirmation received for existing Vortex profile; replacing its data in place: name=%s id=%s game=%s",
            target_profile_name, existing_profile[0], game_id,
        )
    existing_profile_id = existing_profile[0] if existing_profile else None
    matching_index_started = time.perf_counter()
    matching_context = ModMatchingContext(
        matching_rows or [["name", "version"], ["archive_filename"]], logger,
        game_id=game_id,
    )
    # Index installed Vortex mods and unlinked Vortex downloads in the SAME
    # ModMatchingContext. A download-only candidate is never treated as an
    # installed mod; it can only supply an existing archiveId after the
    # configured Mod Matching rows select it.
    matching_context.add_vortex_targets(existing_mods, existing_downloads, include_unlinked_downloads=True)
    logger.info(
        "MO2 -> Vortex Mod Matching destination catalog indexed: installed_mods=%d total_targets_including_unlinked_downloads=%d elapsed=%.3fs",
        sum(1 for value in existing_mods.values() if isinstance(value, dict)),
        matching_context.target_count, time.perf_counter() - matching_index_started,
    )
    logger.info(
        "Single Mod Matching catalog prepared once for MO2 -> Vortex using installed Vortex mods plus unlinked downloads: installed_target_mods=%d target_candidates=%d rows=%s; profile activation is handled separately",
        sum(1 for value in existing_mods.values() if isinstance(value, dict)),
        matching_context.target_count, matching_context.rows,
    )
    logger.info(
        "Mod Matching six-field destination coverage MO2 -> Vortex (all installed targets): %s",
        json.dumps(matching_context.target_catalog_field_coverage(), ensure_ascii=False, sort_keys=True),
    )
    new_downloads: dict[str, Any] = {}
    updated_downloads: dict[str, Any] = {}
    # No automatic record consolidation/deletion is performed. Vortex target
    # records remain distinct even when they share Nexus page IDs or versions.
    used_archive_ids = {str(value) for value in existing_downloads}

    now_ms = int(timestamp_ms or datetime.now(tz=timezone.utc).timestamp() * 1000)
    # The Profile Transfer checkbox controls Vortex's profile-local LOOT feature.
    # The optional userlist.yaml payload is separate: a selected option must remain
    # enabled even when the source has no custom userlist to import.
    local_loot_rules = bool(transfer_selection.get("loot_userlist", True))
    categories_root = persistent.get("categories") if isinstance(persistent.get("categories"), dict) else {}
    existing_categories = categories_root.get(game_id) if isinstance(categories_root.get(game_id), dict) else {}
    category_catalog = deepcopy(existing_categories)
    new_categories: dict[str, Any] = {}
    reused_categories: set[str] = set()
    if transfer_selection.get("categories", True):
        for entry in ordered_entries:
            mod_ref = str(entry.get("modRef") or "")
            source_record = records_by_ref.get(mod_ref)
            if not isinstance(source_record, dict):
                continue
            source_categories = source_record.get("categories") if isinstance(source_record.get("categories"), list) else []
            if not source_categories:
                source_extensions = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
                source_vortex = source_extensions.get("vortex") if isinstance(source_extensions.get("vortex"), dict) else {}
                unresolved = source_vortex.get("unresolvedCategoryIds") if isinstance(source_vortex.get("unresolvedCategoryIds"), list) else []
                if unresolved:
                    logger.info("Vortex category IDs could not be mapped because the source snapshot had no category names; category metadata omitted: mod=%s ids=%s", source_record.get("name"), unresolved)
                continue
            mapped_categories: list[dict[str, Any]] = []
            for source_category in source_categories:
                if not isinstance(source_category, dict):
                    continue
                target_category_id = _ensure_vortex_category_path(
                    source_category, category_catalog, new_categories, logger,
                    reused_categories=reused_categories,
                )
                if target_category_id is not None:
                    mapped_category = deepcopy(source_category)
                    mapped_category["id"] = target_category_id
                    mapped_categories.append(mapped_category)
            if mapped_categories:
                records_by_ref[mod_ref] = _record_with_target_categories(source_record, mapped_categories)
            source_extensions = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
            source_vortex = source_extensions.get("vortex") if isinstance(source_extensions.get("vortex"), dict) else {}
            unresolved = source_vortex.get("unresolvedCategoryIds") if isinstance(source_vortex.get("unresolvedCategoryIds"), list) else []
            if unresolved:
                logger.info("Some source Vortex category IDs had no resolvable names and were not converted to target categories; category metadata omitted: mod=%s ids=%s", source_record.get("name"), unresolved)
    else:
        logger.info("Category transfer excluded by the transfer selection; existing Vortex categories remain unchanged")
    new_mods: dict[str, Any] = {}
    # The central mapping table is the authoritative relationship between each
    # selected MO2 source mod and its actual Vortex destination record. The
    # legacy mod_id_by_ref dictionary is retained as a lightweight projection
    # for existing helper APIs; it is populated only from this table.
    mod_mapping_by_ref: dict[str, dict[str, Any]] = {}
    mod_id_by_ref: dict[str, str] = {}
    # Resolve every selected source against the frozen destination catalog before
    # staging files or preparing any destination record. This is also the single
    # source of truth used later by the write loop.
    preflight_matches_by_ref: dict[str, dict[str, Any]] = {}
    source_folder_by_ref: dict[str, Path] = {}
    target_file_materialization_by_ref: dict[str, dict[str, Any]] = {}
    # The same source tree can be needed for staging and later conflict/rule
    # analysis. Inventory it once per transfer and reuse the exact same file
    # list/metadata instead of walking hundreds of mod folders twice.
    file_inventory_cache: dict[str, tuple[list[tuple[Path, str, int]], int, int]] = {}
    file_inventory_scan_seconds = 0.0
    file_inventory_scans = 0
    file_inventory_cache_hits = 0
    staging_copy_seconds = 0.0

    def get_file_inventory(source_folder: Path) -> tuple[list[tuple[Path, str, int]], int, int]:
        nonlocal file_inventory_scan_seconds, file_inventory_scans, file_inventory_cache_hits
        cache_key = os.path.normcase(os.path.abspath(os.fspath(source_folder)))
        cache_file_inventories = include_mod_rules or (
            source_manager == "mo2" and include_mo2_file_conflict_rules
        )
        cached = file_inventory_cache.get(cache_key) if cache_file_inventories else None
        if cached is not None:
            file_inventory_cache_hits += 1
            return cached
        started = time.perf_counter()
        inventory = _iter_mod_files(source_folder, logger)
        file_inventory_scan_seconds += time.perf_counter() - started
        file_inventory_scans += 1
        # When rule analysis is not selected there is no second consumer, so
        # do not retain every file path in memory for the rest of the transfer.
        if cache_file_inventories:
            file_inventory_cache[cache_key] = inventory
        return inventory

    stage_folders: list[Path] = []
    stage_destinations: dict[str, str] = {}
    stage_replacements: dict[str, bool] = {}
    effective_entries: list[dict[str, Any]] = []
    copy_stats = {
        "modsCreated": 0, "modsReused": 0, "modsUpdated": 0,
        "modsSkippedNoFileTransfer": 0, "modsSkippedAmbiguousMatching": 0,
        "duplicateModsRemoved": 0, "modsDeduplicatedInTransfer": 0,
        "foldersReused": 0,
        "filesLinked": 0, "filesCopied": 0, "bytesStaged": 0,
        "skippedLinks": 0, "skippedMoHidden": 0,
    }
    source_mods_root = (
        Path(source_mods_root_override).expanduser().resolve()
        if source_mods_root_override is not None
        else (source_root / "mods").resolve()
    )
    # Collection .mods.zip indexes carry the exact exported source-reference to
    # folder mapping. Prefer that verified mapping over guessed MO2 folder names
    # or historical Vortex installation paths. Revalidate it here so callers
    # cannot redirect staging outside the extracted sidecar root.
    validated_source_folder_overrides: dict[str, Path] = {}
    if source_folder_overrides_by_ref:
        if not source_mods_root.is_dir() or _is_reparse_or_symlink(source_mods_root):
            raise DirectVortexMigrationError(
                f"The extracted source mod-files root is missing or unsafe: {source_mods_root}"
            )
        for raw_ref, raw_folder in source_folder_overrides_by_ref.items():
            source_ref = str(raw_ref or "").strip()
            if not source_ref or source_ref not in records_by_ref:
                raise DirectVortexMigrationError(
                    f"The sidecar mod-folder index references an unknown source mod: {source_ref!r}"
                )
            candidate = Path(raw_folder).expanduser()
            if not candidate.is_absolute():
                candidate = source_mods_root / candidate
            try:
                resolved_candidate = candidate.resolve(strict=True)
                resolved_candidate.relative_to(source_mods_root)
            except (OSError, RuntimeError, ValueError) as exc:
                raise DirectVortexMigrationError(
                    f"The sidecar folder for source mod {source_ref!r} escapes or is missing from the extracted mods root: {candidate}"
                ) from exc
            current = resolved_candidate
            while current != source_mods_root:
                if _is_reparse_or_symlink(current):
                    raise DirectVortexMigrationError(
                        f"The sidecar folder for source mod {source_ref!r} contains a reparse point or symbolic link: {current}"
                    )
                current = current.parent
            if not resolved_candidate.is_dir():
                raise DirectVortexMigrationError(
                    f"The sidecar folder for source mod {source_ref!r} is not a directory: {resolved_candidate}"
                )
            validated_source_folder_overrides[source_ref] = resolved_candidate

    def register_mod_mapping(
        source_ref: str, source_record: dict[str, Any], source_entry: dict[str, Any],
        *, status: str, target_key: str | None = None, target_record: dict[str, Any] | None = None,
        candidates: list[tuple[str, Any]] | None = None,
    ) -> None:
        """Store the one authoritative source -> target match and all useful IDs."""
        source_identity = _trace_record_identity(source_record, record_key=source_ref) or {}
        source_identifiers = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
        source_extensions = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
        source_mo2_extension = source_extensions.get("mo2") if isinstance(source_extensions.get("mo2"), dict) else {}
        source_vortex_extension = source_extensions.get("vortex") if isinstance(source_extensions.get("vortex"), dict) else {}
        source_archive = source_record.get("archive") if isinstance(source_record.get("archive"), dict) else {}
        source_other_ids = source_identifiers.get("other") if isinstance(source_identifiers.get("other"), dict) else {}
        source_vortex_provenance = source_vortex_extension.get("provenance") if isinstance(source_vortex_extension.get("provenance"), dict) else {}
        source_vortex_attributes = source_vortex_extension.get("modAttributes") if isinstance(source_vortex_extension.get("modAttributes"), dict) else {}
        source_vortex_mod_key = (
            source_vortex_extension.get("vortexModKey")
            or source_vortex_provenance.get("vortexModKey")
            or source_other_ids.get("vortexModKey")
            or source_identifiers.get("vortexModKey")
        )
        source_game_id = (
            source_record.get("gameId")
            or source_identifiers.get("gameId")
            or game_id
        )
        # Keep the original MO2 folder/display name separate from the record
        # name and any historical Vortex metadata. In particular, category
        # prefixes such as "(Body)" and numbered prefixes such as "01b)" are
        # part of the name and are intentionally retained byte-for-byte.
        source_identity.update({
            "mo2SourceFolderName": source_mo2_extension.get("sourceFolderName"),
            "sourceArchiveFileName": source_archive.get("fileName"),
            "sourceArchiveFormat": source_archive.get("format"),
            "sourceIdentifiers": deepcopy(source_identifiers),
            "sourceOtherIdentifiers": deepcopy(source_other_ids),
            "sourceVortexModKey": source_vortex_mod_key,
            # Override the generic trace helper's record-key fallback here:
            # an MO2 ref is not itself a Vortex key.
            "vortexModKey": source_vortex_mod_key,
        })
        source_archive_ids = {
            "archiveId": deepcopy(source_vortex_extension.get("archiveId")),
            **({"vortexModKey": str(source_vortex_mod_key)} if source_vortex_mod_key not in (None, "") else {}),
        }
        source_archive_ids = {key: value for key, value in source_archive_ids.items() if value not in (None, "")}
        if source_archive_ids:
            source_identity["preservedVortexIds"] = source_archive_ids
        if source_vortex_provenance:
            source_identity["preservedVortexProvenance"] = deepcopy(source_vortex_provenance)
        candidate_values = list(candidates or [])
        match_snapshot = preflight_matches_by_ref.get(str(source_ref), {})
        target_identity = _trace_record_identity(target_record, record_key=target_key) if isinstance(target_record, dict) else None
        target_attributes = target_record.get("attributes") if isinstance(target_record, dict) and isinstance(target_record.get("attributes"), dict) else {}
        target_identifiers = target_record.get("identifiers") if isinstance(target_record, dict) and isinstance(target_record.get("identifiers"), dict) else {}
        if target_identity is not None:
            target_identity.update({
                "gameId": target_record.get("gameId") or game_id,
                "storageKey": str(target_key or ""),
                "nexusModId": (target_identity.get("nexusModId") or target_attributes.get("modId")),
                "nexusFileId": (target_identity.get("nexusFileId") or target_attributes.get("fileId")),
                "allIdentifiers": deepcopy(target_identifiers),
                "allAttributes": deepcopy(target_attributes),
            })
        candidate_identities = []
        for candidate_key, candidate_record in candidate_values:
            candidate_identity = _trace_record_identity(candidate_record, record_key=str(candidate_key))
            candidate_ids = candidate_record.get("identifiers") if isinstance(candidate_record, dict) and isinstance(candidate_record.get("identifiers"), dict) else {}
            candidate_attrs = candidate_record.get("attributes") if isinstance(candidate_record, dict) and isinstance(candidate_record.get("attributes"), dict) else {}
            candidate_identities.append({
                "storageKey": str(candidate_key),
                "identity": candidate_identity,
                "allIdentifiers": deepcopy(candidate_ids),
                "allAttributes": deepcopy(candidate_attrs),
            })
        mapping_entry = {
            "sourceRef": str(source_ref),
            "source": {
                **deepcopy(source_identity),
                "gameId": source_game_id,
                "mo2SourceFolderName": source_mo2_extension.get("sourceFolderName"),
                "archive": deepcopy(source_archive),
                "allIdentifiers": deepcopy(source_identifiers),
                "sourceVortexModAttributes": {
                    key: deepcopy(source_vortex_attributes.get(key))
                    for key in ("name", "modName", "customFileName", "version", "fileName", "modId", "fileId")
                    if source_vortex_attributes.get(key) not in (None, "")
                },
                "sourceVortexProvenance": deepcopy(source_vortex_provenance),
                "profilePriority": source_entry.get("priority"),
                "profileEnabled": source_entry.get("enabled"),
            },
            "matching": {
                "method": "configured_mod_matching_once_per_mo2_source_mod",
                "identityStrategy": ["configured_mod_matching_rows_only"],
                "rows": deepcopy(matching_context.rows),
                "status": str(status),
                "outcome": str(match_snapshot.get("outcome") or matching_context.last_outcome),
                "matchedRow": match_snapshot.get("matchedRow", matching_context.last_match_row),
                "matchedFilters": deepcopy(match_snapshot.get("matchedFilters", matching_context.last_match_filters)),
                "ambiguous": bool(match_snapshot.get("ambiguous", matching_context.last_ambiguous)),
                "candidateCount": len(candidate_values),
                "candidateStorageKeys": [str(key) for key, _value in candidate_values],
                "candidateIdentities": candidate_identities,
                "identityResolution": match_snapshot.get("identityResolution") or matching_context.last_identity_resolution,
                "identityDisambiguation": deepcopy(match_snapshot.get("identityDisambiguation", matching_context.last_identity_disambiguation)),
                "rowDiagnostics": deepcopy(match_snapshot.get("rowDiagnostics", matching_context.last_row_diagnostics)),
                "sourceMatchingFields": deepcopy(match_snapshot.get("sourceMatchingFields", matching_context.last_source_matching_fields)),
                "candidateDetails": deepcopy(match_snapshot.get("candidateDetails", candidate_identities)),
                "matchedArchiveFilename": bool(match_snapshot.get("matchedArchiveFilename")),
                "matchedArchiveId": match_snapshot.get("matchedArchiveId"),
                "matchedDownloadArchiveId": match_snapshot.get("matchedDownloadArchiveId"),
                "matchedDownloadCandidateKey": match_snapshot.get("matchedDownloadCandidateKey"),
                "sourceCollisionRefs": list(match_snapshot.get("sourceCollisionRefs") or []),
                "sourceDuplicateRefs": list(match_snapshot.get("sourceDuplicateRefs") or []),
            },
            "target": ({
                "storageKey": str(target_key),
                "gameId": game_id,
                "identity": target_identity,
                "allIdentifiers": deepcopy(target_identifiers),
                "allAttributes": deepcopy(target_attributes),
            } if target_key and isinstance(target_record, dict) else None),
            "status": str(status),
        }
        mod_mapping_by_ref[str(source_ref)] = mapping_entry
        if target_key:
            mod_id_by_ref[str(source_ref)] = str(target_key)

    # Run the very same configured criteria against the selected MO2 source list
    # as well. This catches duplicate source identities (Name AND Version OR
    # Archive Filename) before either colliding entry can be staged or written.
    source_match_context = ModMatchingContext(matching_context.rows, logger, game_id=game_id)
    for source_entry in ordered_entries:
        source_ref = str(source_entry.get("modRef") or "")
        source_record = records_by_ref.get(source_ref)
        if not isinstance(source_record, dict):
            continue
        source_archive = source_record.get("archive") if isinstance(source_record.get("archive"), dict) else {}
        source_ids = source_record.get("identifiers") if isinstance(source_record.get("identifiers"), dict) else {}
        source_other_ids = source_ids.get("other") if isinstance(source_ids.get("other"), dict) else {}
        source_match_context.add_target(
            source_ref, source_record,
            name_aliases=[source_record.get("name")],
            version=source_record.get("version"),
            archive_file_name=source_archive.get("fileName"),
            archive_format=source_archive.get("format"),
            nexus_mod_id=source_ids.get("nexusModId"),
            file_id=source_ids.get("nexusFileId"),
            file_md5=source_archive.get("fileMD5"),
            vortex_mod_id=(source_ids.get("vortexModKey") or source_other_ids.get("vortexModKey")),
            game_id=source_record.get("gameId") or game_id,
        )
    source_duplicate_refs_by_ref: dict[str, set[str]] = {}
    for source_entry in ordered_entries:
        source_ref = str(source_entry.get("modRef") or "")
        source_record = records_by_ref.get(source_ref)
        if not isinstance(source_record, dict):
            continue
        duplicate_candidates = source_match_context.find_candidates_across_rows(
            source_record, logger=logger, target_label="MO2 source list",
        )
        # An ambiguous result is returned as an empty list by the matcher; the
        # complete candidate group remains available separately. Use that group
        # here because this is precisely the duplicate-check use case.
        if source_match_context.last_ambiguous:
            duplicate_candidates = list(source_match_context.last_ambiguous_candidates)
        other_refs = {str(key) for key, _payload in duplicate_candidates if str(key) != source_ref}
        if other_refs:
            source_duplicate_refs_by_ref.setdefault(source_ref, set()).update(other_refs)
            for other_ref in other_refs:
                source_duplicate_refs_by_ref.setdefault(other_ref, set()).add(source_ref)
    if source_duplicate_refs_by_ref:
        logger.error(
            "MO2 source duplicate check found %d source mod(s) colliding by configured Mod Matching criteria; all members will be skipped: %s",
            len(source_duplicate_refs_by_ref),
            json.dumps({key: sorted(value) for key, value in source_duplicate_refs_by_ref.items()}, ensure_ascii=False),
        )

    # Strict matching preflight: the user's configured Mod Matching rows are
    # the only authority for every target type, including download-only archive
    # candidates. There is no preserved-key, Nexus-ID, hash, or filename
    # fallback outside those rows. A row is AND, rows are OR. MO2 display names
    # are always compared as stored; category-looking text is part of the name.
    target_claims: dict[str, list[str]] = {}
    for source_entry in ordered_entries:
        source_ref = str(source_entry.get("modRef") or "")
        source_record = records_by_ref.get(source_ref)
        if not isinstance(source_record, dict):
            continue
        matched_targets = matching_context.find_candidates_across_rows(
            source_record, logger=logger, target_label="Vortex destination",
            allow_automatic_identity=False,
        )
        ambiguous = bool(matching_context.last_ambiguous)
        candidate_values = list(matching_context.last_ambiguous_candidates if ambiguous else matched_targets)
        candidate_details: list[dict[str, Any]] = []
        row_matches: dict[str, list[int]] = {}
        candidate_roles: dict[str, str] = {
            str(key): (
                "ambiguous_download_only_candidate"
                if ambiguous and isinstance(candidate_record, dict) and candidate_record.get("mvtbTargetType") == "download_only"
                else "ambiguous_eligible_candidate" if ambiguous
                else "matched_download_only_candidate"
                if isinstance(candidate_record, dict) and candidate_record.get("mvtbTargetType") == "download_only"
                else "matched_installed_mod"
            )
            for key, candidate_record in candidate_values
        }
        diagnostic_candidate_keys: list[str] = []
        for row_diag in matching_context.last_row_diagnostics:
            if not isinstance(row_diag, dict):
                continue
            for key in row_diag.get("candidateKeys", []):
                candidate_key = str(key)
                row_matches.setdefault(candidate_key, []).append(int(row_diag.get("row") or 0))
                if candidate_key not in diagnostic_candidate_keys:
                    diagnostic_candidate_keys.append(candidate_key)
            # Keep raw identity candidates in the audit file even when a
            # conflicting Nexus Mod ID correctly excludes them from matching.
            for key in (
                list(row_diag.get("rawCandidateKeys", []))
                + list(row_diag.get("nexusModIdConflictingCandidateKeys", []))
                + list(row_diag.get("fileIdentityConflictingCandidateKeys", []))
            ):
                candidate_key = str(key)
                if candidate_key not in diagnostic_candidate_keys:
                    diagnostic_candidate_keys.append(candidate_key)
                candidate_roles.setdefault(candidate_key, "excluded_or_noneligible_identity_candidate")
        candidate_records_by_key: dict[str, Any] = {
            str(key): record for key, record in candidate_values
        }
        for candidate_key in diagnostic_candidate_keys:
            if candidate_key not in candidate_records_by_key:
                target_entry = matching_context._targets.get(candidate_key, {})
                candidate_records_by_key[candidate_key] = target_entry.get("payload")
        for candidate_key, candidate_record in candidate_records_by_key.items():
            if not isinstance(candidate_record, dict):
                continue
            candidate_attributes = candidate_record.get("attributes") if isinstance(candidate_record.get("attributes"), dict) else {}
            is_download_only = candidate_record.get("mvtbTargetType") == "download_only"
            candidate_details.append({
                "storageKey": str(candidate_key),
                "candidateType": "download_only" if is_download_only else "installed_mod",
                "candidateAssessment": candidate_roles.get(str(candidate_key), "identity_candidate"),
                "archiveId": candidate_record.get("mvtbDownloadArchiveId") or candidate_record.get("archiveId"),
                "name": candidate_attributes.get("customFileName") or candidate_attributes.get("modName") or candidate_attributes.get("name") or candidate_key,
                "customFileName": candidate_attributes.get("customFileName"),
                "modName": candidate_attributes.get("modName"),
                "version": candidate_attributes.get("version") or candidate_attributes.get("modVersion"),
                "archiveFileName": candidate_attributes.get("fileName"),
                "nexusModId": candidate_attributes.get("modId"),
                "nexusFileId": candidate_attributes.get("fileId"),
                "vortexModKey": None if is_download_only else str(candidate_key),
                "gameId": candidate_record.get("gameId") or game_id,
                "allIdentifiers": deepcopy(candidate_record.get("identifiers") if isinstance(candidate_record.get("identifiers"), dict) else {}),
                "allAttributes": deepcopy(candidate_attributes),
                "matchedRows": row_matches.get(str(candidate_key), []),
                "installationPath": candidate_record.get("installationPath"),
                "state": candidate_record.get("state"),
            })
        # Identity-conflict results deliberately return no usable candidate,
        # but their conflicting destination records are still valuable audit
        # evidence and must be preserved in the mapping file.
        if not candidate_details and matching_context.last_candidate_diagnostics:
            candidate_details = deepcopy(matching_context.last_candidate_diagnostics)
        match_trace = {
            "matchingFunction": "ModMatchingContext.find_candidates_across_rows(record, allow_automatic_identity=False)",
            "matchingRows": deepcopy(matching_context.rows),
            "sourceFields": deepcopy(matching_context.last_source_matching_fields),
            "rowDiagnostics": deepcopy(matching_context.last_row_diagnostics),
            "outcome": matching_context.last_outcome,
            "matchedRow": matching_context.last_match_row,
            "matchedFilters": deepcopy(matching_context.last_match_filters),
            "identityResolution": matching_context.last_identity_resolution,
            "ambiguous": ambiguous,
        }
        source_duplicate_refs = sorted(source_duplicate_refs_by_ref.get(source_ref, set()))
        archive_filename_candidate_keys = {
            str(candidate_key)
            for row_diag in matching_context.last_row_diagnostics
            if isinstance(row_diag, dict)
            and "archive_filename" in (row_diag.get("filters") or [])
            for candidate_key in (row_diag.get("candidateKeys") or [])
        }
        unique_candidate_key = str(candidate_values[0][0]) if len(candidate_values) == 1 and not ambiguous else None
        unique_candidate_record = candidate_values[0][1] if len(candidate_values) == 1 and not ambiguous else None
        matched_archive_filename = bool(unique_candidate_key and unique_candidate_key in archive_filename_candidate_keys)
        matched_archive_id = None
        matched_download_archive_id = None
        if matched_archive_filename and isinstance(unique_candidate_record, dict):
            candidate_attrs = unique_candidate_record.get("attributes") if isinstance(unique_candidate_record.get("attributes"), dict) else {}
            matched_archive_id = str(
                unique_candidate_record.get("mvtbDownloadArchiveId")
                or unique_candidate_record.get("archiveId")
                or candidate_attrs.get("archiveId") or ""
            ).strip() or None
            if unique_candidate_record.get("mvtbTargetType") == "download_only":
                matched_download_archive_id = matched_archive_id
        preflight_matches_by_ref[source_ref] = {
            "candidates": candidate_values,
            "matchedArchiveFilename": matched_archive_filename,
            "matchedArchiveId": matched_archive_id,
            "matchedDownloadArchiveId": matched_download_archive_id,
            "matchedDownloadCandidateKey": (unique_candidate_key if matched_download_archive_id else None),
            "sourceDuplicateRefs": source_duplicate_refs,
            "candidateDetails": candidate_details,
            "rowDiagnostics": deepcopy(matching_context.last_row_diagnostics),
            "sourceMatchingFields": deepcopy(matching_context.last_source_matching_fields),
            "outcome": matching_context.last_outcome,
            "matchedRow": matching_context.last_match_row,
            "matchedFilters": deepcopy(matching_context.last_match_filters),
            "identityResolution": matching_context.last_identity_resolution,
            "identityDisambiguation": deepcopy(matching_context.last_identity_disambiguation),
            "ambiguous": ambiguous,
            "status": (
                "duplicate_mo2_sources_by_configured_matching_rows" if source_duplicate_refs
                else "ambiguous_multiple_vortex_targets" if ambiguous
                else "matched" if len(candidate_values) == 1 else "unmatched"
            ),
            "trace": match_trace,
        }
        if len(candidate_values) == 1 and not ambiguous:
            target_claims.setdefault(str(candidate_values[0][0]), []).append(source_ref)

    # Prevent two distinct MO2 source entries from overwriting the same one
    # Vortex target. Both are skipped, with the complete source collision group
    # included in each source's diagnostic.
    for target_key, source_refs in target_claims.items():
        if len(source_refs) < 2:
            continue
        for source_ref in source_refs:
            snapshot = preflight_matches_by_ref[source_ref]
            snapshot["sourceCollisionRefs"] = [ref for ref in source_refs if ref != source_ref]
            snapshot["status"] = "multiple_mo2_sources_match_same_vortex_target"
        logger.error(
            "Configured Mod Matching collision: target=%s is uniquely matched by multiple MO2 sources=%s; all colliding sources will be skipped",
            target_key, source_refs,
        )

    logger.info(
        "Completed strict MO2 -> Vortex matching preflight before staging: source_mods=%d matched=%d unmatched=%d ambiguous=%d source_collisions=%d; rows=%s",
        len(preflight_matches_by_ref),
        sum(1 for item in preflight_matches_by_ref.values() if item.get("status") == "matched"),
        sum(1 for item in preflight_matches_by_ref.values() if item.get("status") == "unmatched"),
        sum(1 for item in preflight_matches_by_ref.values() if item.get("ambiguous")),
        sum(1 for item in preflight_matches_by_ref.values() if item.get("sourceCollisionRefs")),
        matching_context.rows,
    )

    # Source folders are needed for copying, and for MO2 file-level conflict
    # analysis. Vortex-origin bundles use their verified relative staging path.
    from .root_injector import source_folder_for_record
    for entry in ordered_entries:
        mod_ref = str(entry.get("modRef") or "")
        record = records_by_ref.get(mod_ref)
        if not record:
            raise ValueError(f"The bundle profile references a missing mod record: {mod_ref}")
        explicit_source_folder = validated_source_folder_overrides.get(mod_ref)
        if explicit_source_folder is not None:
            source_folder_by_ref[mod_ref] = explicit_source_folder
            continue
        mo2_extension = ((record.get("extensions") or {}).get("mo2")
                         if isinstance(record.get("extensions"), dict) else None)
        if not isinstance(mo2_extension, dict):
            mo2_extension = {}
        # A few round-trip exports legitimately carry both manager extensions.
        # Prefer the explicit MO2 folder name when present; otherwise use the
        # Vortex provenance path for a native Vortex-origin package.
        record_source_manager = "mo2" if mo2_extension.get("sourceFolderName") else source_manager
        needs_mo2_conflict_source_folder = (
            include_mo2_file_conflict_rules if source_manager == "mo2" else include_mod_rules
        )
        needs_source_folder = include_mod_files or (
            record_source_manager == "mo2" and needs_mo2_conflict_source_folder
        )
        if not needs_source_folder:
            continue
        if record_source_manager == "vortex":
            source_folder = source_folder_for_record(record, "vortex", source_mods_root)
            if source_folder is None or _is_reparse_or_symlink(source_folder):
                logger.warning(
                    "Vortex source mod folder is unavailable; an existing target installation can still be reused: mod=%s",
                    record.get("name") or mod_ref,
                )
                continue
            source_folder_by_ref[mod_ref] = source_folder
            continue
        name_value = mo2_extension.get("sourceFolderName") or record.get("name")
        name = str(name_value) if name_value is not None else ""
        if not name.strip() or name in {".", ".."} or Path(name).name != name or "/" in name or "\\" in name:
            raise ValueError(f"Unsafe MO2 mod folder name in export: {name!r}")
        source_folder = source_mods_root / name
        if not source_folder.is_dir() or _is_reparse_or_symlink(source_folder):
            # A matching Vortex installation may still be reused; copying is
            # required only for a genuinely missing target mod.
            logger.warning(
                "Source MO2 mod folder is unavailable during pre-scan; an existing Vortex target can still be reused: %s",
                source_folder,
            )
            continue
        if source_folder.resolve().parent != source_mods_root:
            raise ValueError(f"MO2 mod folder escapes the source mods directory: {source_folder}")
        source_folder_by_ref[mod_ref] = source_folder

    staging_root.mkdir(parents=True, exist_ok=True)
    # Folder names are occupied storage keys too, even when Vortex has no
    # corresponding persistent.mods record. Never adopt an orphan folder based
    # on its name; allocate another free key instead.
    try:
        reserved_staging_keys = {child.name for child in staging_root.iterdir()}
    except OSError as exc:
        raise DirectVortexMigrationError(
            f"Could not inspect the Vortex staging directory before allocating mod keys: {staging_root}: {exc}"
        ) from exc

    def stage_source_folder(
        source_folder: Path, final_folder: Path, record: dict[str, Any], *, replace_existing: bool = False,
    ) -> dict[str, int]:
        if os.path.lexists(str(final_folder)):
            if not replace_existing:
                raise FileExistsError(f"Refusing to overwrite an existing Vortex staging folder: {final_folder}")
            if not final_folder.is_dir() or _is_reparse_or_symlink(final_folder):
                raise DirectVortexMigrationError(
                    f"The matched Vortex staging path is not a safe ordinary directory and cannot be replaced: {final_folder}"
                )
        elif replace_existing:
            raise FileNotFoundError(
                f"The existing Vortex staging folder disappeared before local version replacement: {final_folder}"
            )
        temporary = Path(tempfile.mkdtemp(prefix=".mvtb-stage-", dir=staging_root))
        stage_folders.append(temporary)
        stage_destinations[str(temporary)] = str(final_folder)
        stage_replacements[str(temporary)] = bool(replace_existing)
        mo2_extension = (record.get("extensions") or {}).get("mo2", {}) if isinstance(record.get("extensions"), dict) else {}
        has_root_folder = bool(mo2_extension.get("hasRootFolder")) if isinstance(mo2_extension, dict) else False
        record_extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
        record_mo2_extension = record_extensions.get("mo2") if isinstance(record_extensions.get("mo2"), dict) else {}
        root_injector = (source_manager == "mo2" or bool(record_mo2_extension.get("sourceFolderName"))) and is_root_mod(record)
        nonlocal staging_copy_seconds
        try:
            inventory = get_file_inventory(source_folder)
            copy_started = time.perf_counter()
            def report_staging_copy_progress(
                _current_bytes: int, _total_bytes: int, file_label: str, _unit: str = "mod_file_copy",
            ) -> None:
                if cancel_check is not None:
                    cancel_check()
                if progress_callback is not None:
                    progress_callback(
                        max(0, progress_index - 1), progress_total,
                        f"Staging {record.get('name') or 'mod'}: {file_label}", progress_kind,
                    )

            stats = _copy_or_link_mod(
                source_folder, temporary, use_hardlinks, logger,
                root_injector=root_injector, has_root_folder=has_root_folder,
                file_inventory=inventory,
                progress_callback=report_staging_copy_progress,
                cancel_check=cancel_check,
            )
            staging_copy_seconds += time.perf_counter() - copy_started
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            stage_folders.remove(temporary)
            stage_destinations.pop(str(temporary), None)
            raise
        for key in ("filesLinked", "filesCopied", "bytes", "skippedLinks", "skippedMoHidden"):
            target_key = "bytesStaged" if key == "bytes" else key
            copy_stats[target_key] += int(stats[key])
        logger.info(
            "Prepared missing Vortex mod files: %s -> %s (%d files; hardlinks=%d copies=%d; root_injector=%s)",
            record.get("name"), final_folder, stats["filesLinked"] + stats["filesCopied"],
            stats["filesLinked"], stats["filesCopied"], root_injector,
        )
        return stats

    progress_total = len(ordered_entries)
    progress_kind = "mods" if include_mod_files else "metadata"
    if progress_callback:
        try:
            progress_callback(0, progress_total, "Starting", progress_kind)
        except OperationCancelled:
            raise
        except Exception:
            logger.debug("Transfer progress callback rejected initial update", exc_info=True)

    try:
        for progress_index, entry in enumerate(ordered_entries, start=1):
            if cancel_check is not None:
                cancel_check()
            record = None
            mod_ref = str(entry.get("modRef") or "")
            try:
                record = records_by_ref[mod_ref]
                source_folder = source_folder_by_ref.get(mod_ref)
                preflight_match = preflight_matches_by_ref.get(mod_ref, {})
                candidates = list(preflight_match.get("candidates") or [])
                is_preflight_ambiguous = bool(preflight_match.get("ambiguous"))
                if transfer_trace_sample is not None and mod_ref == transfer_trace_sample.get("modRef"):
                    transfer_trace_sample["matchingRows"] = deepcopy(matching_context.rows)
                    transfer_trace_sample["matchingResult"] = deepcopy(preflight_match.get("trace") or {})
                    transfer_trace_sample["matchingResult"].update({
                        "function": "ModMatchingContext.find_candidates_across_rows(record, allow_automatic_identity=False)",
                        "returnVariable": "preflight_matches_by_ref[mod_ref]",
                        "matchingTargetCatalogCount": matching_context.target_count,
                        "candidateCount": len(candidates),
                        "candidateKeys": [str(candidate[0]) for candidate in candidates],
                        "ambiguous": is_preflight_ambiguous,
                    })

                if preflight_match.get("sourceDuplicateRefs"):
                    register_mod_mapping(
                        mod_ref, record, entry,
                        status="duplicate_mo2_sources_by_configured_matching_rows",
                        candidates=candidates,
                    )
                    # Extend the mapping with the conflicting source refs for
                    # the diagnostic report; no target record is assigned.
                    mod_mapping_by_ref[mod_ref]["matching"]["sourceDuplicateRefs"] = list(preflight_match["sourceDuplicateRefs"])
                    logger.error(
                        "MO2 source duplicate: mod=%s version=%s archive=%s matches other selected MO2 source(s)=%s under configured rows=%s (AND within row, OR across rows). This source mod is skipped before staging or target DB changes.",
                        record.get("name"), record.get("version"),
                        (record.get("archive") or {}).get("fileName") if isinstance(record.get("archive"), dict) else None,
                        preflight_match["sourceDuplicateRefs"], matching_context.rows,
                    )
                    copy_stats["modsSkippedNoFileTransfer"] += 1
                    copy_stats["modsSkippedAmbiguousMatching"] += 1
                    continue

                if is_preflight_ambiguous:
                    register_mod_mapping(
                        mod_ref, record, entry,
                        status=str(preflight_match.get("status") or "ambiguous_multiple_vortex_targets"),
                        candidates=candidates,
                    )
                    candidate_details = preflight_match.get("candidateDetails") or []
                    logger.error(
                        "MO2 -> Vortex Mod Matching ambiguity: source=%s version=%s archive=%s; configured_rows=%s; candidates=%s; row_diagnostics=%s. The mod was skipped before staging or database modification.",
                        record.get("name"), record.get("version"),
                        (record.get("archive") or {}).get("fileName") if isinstance(record.get("archive"), dict) else None,
                        matching_context.rows,
                        json.dumps(candidate_details, ensure_ascii=False, default=str, separators=(",", ":")),
                        json.dumps(preflight_match.get("rowDiagnostics") or [], ensure_ascii=False, default=str, separators=(",", ":")),
                    )
                    copy_stats["modsSkippedNoFileTransfer"] += 1
                    copy_stats["modsSkippedAmbiguousMatching"] += 1
                    continue

                if preflight_match.get("sourceCollisionRefs"):
                    register_mod_mapping(
                        mod_ref, record, entry,
                        status="multiple_mo2_sources_match_same_vortex_target",
                        candidates=candidates,
                    )
                    logger.error(
                        "MO2 -> Vortex mapping collision: source=%s version=%s and other MO2 sources=%s all match the same existing Vortex target=%s through configured rows=%s. Every colliding source was skipped before staging.",
                        record.get("name"), record.get("version"),
                        preflight_match.get("sourceCollisionRefs"),
                        candidates[0][0] if candidates else None,
                        matching_context.rows,
                    )
                    copy_stats["modsSkippedNoFileTransfer"] += 1
                    copy_stats["modsSkippedAmbiguousMatching"] += 1
                    continue

                # All configured matching rows were evaluated before any
                # destination writes. Ambiguity is handled from that cached
                # per-source result above; a missing match is not a duplicate.
                if len(candidates) > 1:
                    register_mod_mapping(
                        mod_ref, record, entry, status="ambiguous_multiple_vortex_targets",
                        candidates=candidates,
                    )
                    logger.warning("Skipping ambiguous Vortex target mapping for '%s': %d candidates; no target ID was assigned", record.get("name"), len(candidates))
                    copy_stats["modsSkippedNoFileTransfer"] += 1
                    continue


                if len(candidates) == 1 and not (
                    isinstance(candidates[0][1], dict)
                    and candidates[0][1].get("mvtbTargetType") == "download_only"
                ):
                    existing_id, existing_record = candidates[0]
                    install_path = str(existing_record.get("installationPath") or existing_id)
                    install_relative = Path(install_path)
                    if install_relative.is_absolute() or ".." in install_relative.parts:
                        raise DirectVortexMigrationError(
                            f"Vortex has an unsafe installationPath for '{record.get('name')}': {install_path!r}"
                        )
                    existing_folder = staging_root / install_relative
                    resolved_staging = staging_root.resolve()
                    resolved_existing = existing_folder.resolve() if existing_folder.exists() else existing_folder.parent.resolve() / existing_folder.name
                    is_inside_staging = resolved_existing != resolved_staging and resolved_staging in resolved_existing.parents
                    if existing_folder.is_dir() and not _is_reparse_or_symlink(existing_folder) and is_inside_staging:
                        source_version = _source_mod_version(record)
                        target_version = _target_mod_version(existing_record)
                        version_mismatch = (source_manager == "mo2" and _versions_differ_for_local_import(record, existing_record))
                        if version_mismatch and include_mod_files:
                            if source_folder is None:
                                raise DirectVortexMigrationError(
                                    f"MO2 version {source_version!r} differs from installed Vortex version {target_version!r} "
                                    f"for '{record.get('name')}', but its local MO2 files are unavailable. "
                                    "The existing Vortex installation was left untouched."
                                )
                            stats = stage_source_folder(
                                source_folder, existing_folder, record, replace_existing=True,
                            )
                            target_file_materialization_by_ref[mod_ref] = {
                                "mode": "replaced_existing_vortex_folder_from_mo2",
                                "sourceFilesStaged": True,
                                "sourceFolderAvailable": True,
                                "targetModFolder": str(existing_folder),
                                "sourceVersion": source_version,
                                "previousVortexVersion": target_version,
                                "versionMismatch": True,
                                "replacementDeferredUntilCommit": True,
                            }
                            updated_existing = _merge_selected_vortex_metadata(
                                existing_record, record, game_id, now_ms, existing_id, transfer_selection,
                            )
                            new_mods[existing_id] = updated_existing
                            register_mod_mapping(
                                mod_ref, record, entry, status="matched_existing_vortex_mod_replaced_from_mo2",
                                target_key=existing_id, target_record=updated_existing, candidates=candidates,
                            )
                            effective_entries.append(entry)
                            copy_stats["modsReused"] += 1
                            copy_stats["modsUpdated"] += 1
                            logger.info(
                                "MO2 local version replacement prepared for existing Vortex mod: name=%s id=%s "
                                "source_version=%s previous_vortex_version=%s files=%d",
                                record.get("name"), existing_id, source_version, target_version,
                                stats["filesLinked"] + stats["filesCopied"],
                            )
                            continue
                        if version_mismatch and not include_mod_files:
                            logger.warning(
                                "MO2/Vortex version mismatch detected but mod-file transfer is disabled; "
                                "the old Vortex files and version metadata are retained: mod=%s id=%s "
                                "mo2_version=%s vortex_version=%s",
                                record.get("name"), existing_id, source_version, target_version,
                            )
                            # Do not publish MO2 version/archive metadata when the corresponding files
                            # were not imported. Keep the existing record and still allow profile mapping.
                            new_mods[existing_id] = deepcopy(existing_record)
                            register_mod_mapping(
                                mod_ref, record, entry,
                                status="matched_existing_vortex_mod_version_mismatch_files_not_transferred",
                                target_key=existing_id, target_record=existing_record, candidates=candidates,
                            )
                            target_file_materialization_by_ref[mod_ref] = {
                                "mode": "existing_vortex_folder_retained_version_mismatch_not_transferred",
                                "sourceFilesStaged": False,
                                "sourceFolderAvailable": source_folder is not None,
                                "targetModFolder": str(existing_folder),
                                "sourceVersion": source_version,
                                "previousVortexVersion": target_version,
                                "versionMismatch": True,
                            }
                            effective_entries.append(entry)
                            copy_stats["modsReused"] += 1
                            continue
                        copy_stats["modsReused"] += 1
                        target_file_materialization_by_ref[mod_ref] = {
                            "mode": "existing_vortex_folder_reused",
                            "sourceFilesStaged": False,
                            "sourceFolderAvailable": source_folder is not None,
                            "targetModFolder": str(existing_folder),
                            "note": "The existing Vortex staging files were reused unchanged; overwrite evidence is based on the MO2 source folder.",
                        }
                        updated_existing = _merge_selected_vortex_metadata(
                            existing_record, record, game_id, now_ms, existing_id, transfer_selection,
                        )
                        if is_root_mod(record) and str(existing_record.get("type") or "").casefold() != "dinput":
                            logger.warning(
                                "Root Injector metadata will be applied to existing Vortex mod '%s', but its existing staging files are reused unchanged. Reinstall/restage the mod if its file layout was not already prepared for the game root.",
                                record.get("name"),
                            )
                        new_mods[existing_id] = updated_existing
                        register_mod_mapping(
                            mod_ref, record, entry, status="matched_existing_vortex_mod",
                            target_key=existing_id, target_record=updated_existing, candidates=candidates,
                        )
                        effective_entries.append(entry)
                        existing_attrs = existing_record.get("attributes") if isinstance(existing_record.get("attributes"), dict) else {}
                        if str(existing_attrs.get("modName") or "").casefold() != str(record.get("name") or "").casefold():
                            logger.info(
                                "Reused existing Vortex mod by configured Mod Matching rules: "
                                "source_name=%s target_name=%s archive=%s source_version=%s target_version=%s",
                                record.get("name"), existing_attrs.get("modName"),
                                (record.get("archive") or {}).get("fileName") if isinstance(record.get("archive"), dict) else None,
                                record.get("version") or "unknown", existing_attrs.get("version") or "unknown",
                            )
                        else:
                            logger.info("Reusing installed Vortex mod and applying selected metadata: name=%s id=%s", record.get("name"), existing_id)
                        continue
                    if not include_mod_files:
                        register_mod_mapping(
                            mod_ref, record, entry, status="matched_target_missing_staging_files_not_restaged",
                            candidates=candidates,
                        )
                        copy_stats["modsSkippedNoFileTransfer"] += 1
                        logger.warning(
                            "Skipping Vortex profile reference because its registered staging folder is missing and mod-file transfer is disabled: mod=%s path=%s",
                            record.get("name"), existing_folder,
                        )
                        continue
                    if source_folder is None:
                        raise DirectVortexMigrationError(f"Source mod folder is unavailable for '{record.get('name')}'.")
                    stats = stage_source_folder(source_folder, existing_folder, record)
                    target_file_materialization_by_ref[mod_ref] = {
                        "mode": "restaged_existing_vortex_record_from_mo2",
                        "sourceFilesStaged": True,
                        "sourceFolderAvailable": True,
                        "targetModFolder": str(existing_folder),
                    }
                    updated_existing = _merge_selected_vortex_metadata(
                        existing_record, record, game_id, now_ms, existing_id, transfer_selection,
                    )
                    new_mods[existing_id] = updated_existing
                    register_mod_mapping(
                        mod_ref, record, entry, status="matched_existing_vortex_mod_restaged",
                        target_key=existing_id, target_record=updated_existing, candidates=candidates,
                    )
                    matching_context.add_vortex_targets({existing_id: updated_existing}, existing_downloads)
                    effective_entries.append(entry)
                    copy_stats["modsReused"] += 1
                    copy_stats["modsUpdated"] += 1
                    logger.info("Restaging missing files for existing Vortex mod record: %s (%d files)", record.get("name"), stats["filesLinked"] + stats["filesCopied"])
                    continue

                base_mod_key = _vortex_mod_storage_key(record)
                # The staging directory was inventoried once before this loop,
                # and keys allocated by this run are added below. The final
                # lexists guard still catches an external race without rescanning
                # the entire staging directory for every source mod.
                mod_key, collision_fingerprint, _ = _allocate_vortex_mod_storage_key(
                    record, base_mod_key, existing_mods, new_mods,
                    reserved_keys=reserved_staging_keys,
                )
                if collision_fingerprint:
                    logger.warning(
                        "Vortex storage-key collision was resolved by allocating a new free key; "
                        "the fingerprint is used only as a deterministic key suffix, never for mod matching: "
                        "source_mod=%r original_key=%r allocated_key=%r fingerprint=%s",
                        record.get("name"), base_mod_key, mod_key, collision_fingerprint[:12],
                    )

                final_folder = staging_root / mod_key
                # The allocator reserves all visible folder names. This is a
                # last-moment race guard: never adopt or overwrite an unregistered
                # folder simply because its name happens to match the source mod.
                if os.path.lexists(str(final_folder)):
                    logger.warning(
                        "Skipping unmatched mod because its newly allocated Vortex staging path became occupied; "
                        "the existing folder was left untouched: mod=%r path=%s",
                        record.get("name"), final_folder,
                    )
                    register_mod_mapping(
                        mod_ref, record, entry, status="new_target_storage_path_became_occupied",
                        candidates=candidates,
                    )
                    copy_stats["modsSkippedNoFileTransfer"] += 1
                    continue

                if not include_mod_files:
                    register_mod_mapping(
                        mod_ref, record, entry, status="unmatched_mod_file_transfer_disabled",
                        candidates=candidates,
                    )
                    copy_stats["modsSkippedNoFileTransfer"] += 1
                    logger.warning(
                        "No matching installed Vortex mod was found using the configured Mod Matching rows; "
                        "mod-file transfer is disabled, so no mod record or folder was reused/created: "
                        "source=%r version=%r archive=%r rows=%s",
                        record.get("name"), record.get("version"),
                        (record.get("archive") or {}).get("fileName") if isinstance(record.get("archive"), dict) else None,
                        matching_context.rows,
                    )
                    continue
                if source_folder is None:
                    raise DirectVortexMigrationError(f"Source mod folder is unavailable for '{record.get('name')}'.")

                stats = stage_source_folder(source_folder, final_folder, record)
                target_file_materialization_by_ref[mod_ref] = {
                    "mode": "staged_new_vortex_mod_from_mo2",
                    "sourceFilesStaged": True,
                    "sourceFolderAvailable": True,
                    "targetModFolder": str(final_folder),
                }
                mod_record = _build_new_vortex_mod_record(
                    record, mod_key, game_id, now_ms, stats["bytes"],
                    transfer_selection=transfer_selection,
                )
                new_mods[mod_key] = mod_record
                # Matching was fully preflighted against the original Vortex
                # catalog before any staging started. Newly created records are
                # not reintroduced as dynamic candidates for later MO2 entries.
                reserved_staging_keys.add(mod_key)
                matched_download_only = bool(
                    len(candidates) == 1
                    and isinstance(candidates[0][1], dict)
                    and candidates[0][1].get("mvtbTargetType") == "download_only"
                )
                register_mod_mapping(
                    mod_ref, record, entry,
                    status=("created_new_vortex_target_reusing_matched_download"
                            if matched_download_only else "created_new_vortex_target"),
                    target_key=mod_key, target_record=mod_record, candidates=candidates,
                )
                if matched_download_only:
                    logger.info(
                        "MO2 source matched an existing Vortex download-only target through configured Mod Matching; a new installed mod record is being created while the selected archiveId is retained for archive linking: source_ref=%s mod=%s archiveId=%s matchedArchiveFilename=%s",
                        mod_ref, record.get("name"),
                        preflight_match.get("matchedDownloadArchiveId"),
                        preflight_match.get("matchedArchiveFilename"),
                    )
                effective_entries.append(entry)
                copy_stats["modsCreated"] += 1
            finally:
                if progress_callback:
                    progress_name = str(record.get("name") or mod_ref) if isinstance(record, dict) else mod_ref
                    try:
                        # Count each selected source entry examined, including
                        # unmatched/ambiguous records. The denominator is the
                        # full selected source list, so only a processed-entry
                        # counter keeps the bar synchronized with the scan.
                        progress_callback(progress_index, progress_total, progress_name, progress_kind)
                    except OperationCancelled:
                        raise
                    except Exception:
                        logger.debug("Transfer progress callback failed for %s", progress_name, exc_info=True)

    except Exception:
        for temporary_folder in stage_folders:
            shutil.rmtree(temporary_folder, ignore_errors=True)
        raise

    # All selected source mods have now been matched exactly once against the
    # configured destination catalog (installed mods + opted-in unlinked
    # downloads), or assigned a fresh target key. Every
    # later relationship, requirement and profile-state transfer uses this map.
    mapping_status_counts: dict[str, int] = {}
    for mapping_entry in mod_mapping_by_ref.values():
        status = str(mapping_entry.get("status") or "unknown")
        mapping_status_counts[status] = mapping_status_counts.get(status, 0) + 1
    mapped_source_count = sum(1 for entry in mod_mapping_by_ref.values() if isinstance(entry.get("target"), dict))
    logger.info(
        "Central MO2 -> Vortex mapping table ready: source_mods=%d mapped=%d unmapped=%d statuses=%s; configured Mod Matching was evaluated once per source mod and the resulting target IDs are now authoritative",
        len(mod_mapping_by_ref), mapped_source_count, len(mod_mapping_by_ref) - mapped_source_count,
        json.dumps(mapping_status_counts, ensure_ascii=False, sort_keys=True),
    )

    # The target profile only references mods which are already installed or
    # whose missing files are included in this run. Vortex uses short nanoid-like
    # identifiers; profile IDs are exactly nine case-sensitive URL-safe chars.
    ordered_entries = effective_entries
    profile_id = existing_profile_id or _new_vortex_profile_id(profiles_map)
    source_profile_extensions = source_profile.get("extensions") if isinstance(source_profile.get("extensions"), dict) else {}
    profile_data_meta = profile_data_metadata(source_profile)
    local_saves = bool(transfer_selection.get("save_games", True) and profile_data_meta.get("localSaves"))
    local_game_settings = bool(transfer_selection.get("game_settings", True) and profile_data_meta.get("localSettings"))
    mod_state: dict[str, Any] = {}
    for entry in ordered_entries:
        mod_ref = str(entry.get("modRef") or "")
        mod_id = mod_id_by_ref[mod_ref]
        source_record = records_by_ref.get(mod_ref, {})
        source_extensions = source_record.get("extensions") if isinstance(source_record.get("extensions"), dict) else {}
        source_vortex = source_extensions.get("vortex") if isinstance(source_extensions.get("vortex"), dict) else {}
        source_mod_state = source_vortex.get("profileModState") if isinstance(source_vortex.get("profileModState"), dict) else {}
        enabled_time = source_mod_state.get("enabledTime")
        if not isinstance(enabled_time, int) or isinstance(enabled_time, bool) or enabled_time < 0:
            enabled_time = now_ms
        source_is_active = (
            entry.get("enabled") is True
            or (trusted_active_only and entry.get("enabled") is None)
        )
        target_enabled = source_is_active if transfer_mod_status else False
        mod_state[mod_id] = {"enabled": target_enabled, "enabledTime": enabled_time}

    # Mod relationships belong to IMod.rules, not to IProfile. Do not copy
    # legacy/custom profile-level `rules` fields into a current Vortex profile.

    existing_profile_record = existing_profile[1] if existing_profile and isinstance(existing_profile[1], dict) else {}
    # Native Vortex setProfile shallow-merges the IProfile object. Preserve
    # extension-owned feature flags from the existing destination profile,
    # while refreshing the Bridge-managed feature values from the MO2 transfer.
    profile_feature_values = deepcopy(_profile_feature_values(existing_profile_record))
    profile_feature_values.update({
        "local_game_settings": local_game_settings,
        "local_loot_rules": local_loot_rules,
        "local_saves": local_saves,
    })
    profile_record = {
        "id": profile_id,
        "gameId": game_id,
        "name": target_profile_name,
        "features": deepcopy(profile_feature_values),
        "modState": mod_state,
        "lastActivated": now_ms,
    }
    # Recreate Vortex' three-way link: mod record -> archiveId -> download row.
    # The source -> destination mod identity must already be resolved by the
    # central ModMatchingContext table above. Archive lookup never creates or
    # changes a mod match; it only enriches that already-authoritative mapping.
    archive_links_created = 0
    archive_links_reused = 0
    archive_files_copied = 0
    archive_files_reused = 0
    archive_files_missing = 0
    archive_placeholders_created = 0
    invalid_existing_archive_rows = 0
    archive_file_mappings: dict[str, dict[str, Any]] = {}

    def create_queued_archive_placeholder(
        source_record: dict[str, Any], target_mod_key: str, target_record: dict[str, Any],
        archive_mapping: dict[str, Any], *, reason: str,
        previous_archive_id: str | None = None,
        existing_problem: dict[str, Any] | None = None,
    ) -> str | None:
        """Create a destination-local Pending row without claiming archive bytes exist."""
        nonlocal archive_links_created, archive_placeholders_created
        placeholder_record = deepcopy(source_record)
        placeholder_record.pop("archiveId", None)
        placeholder_extensions = placeholder_record.get("extensions") if isinstance(placeholder_record.get("extensions"), dict) else {}
        placeholder_vortex = placeholder_extensions.get("vortex") if isinstance(placeholder_extensions.get("vortex"), dict) else {}
        placeholder_vortex.pop("archiveId", None)
        placeholder_extensions["vortex"] = placeholder_vortex
        placeholder_record["extensions"] = placeholder_extensions
        placeholder_archive = placeholder_record.get("archive") if isinstance(placeholder_record.get("archive"), dict) else {}
        fallback_filename = archive_mapping.get("sourceFileName")
        if not placeholder_archive.get("fileName") and fallback_filename:
            placeholder_archive["fileName"] = fallback_filename
        placeholder_record["archive"] = placeholder_archive

        # The old link is deliberately detached from the mod. Its row in the
        # existing Vortex database is left untouched for audit/recovery.
        target_record.pop("archiveId", None)
        placeholder_id = _attach_download_metadata(
            placeholder_record, target_mod_key, game_id, now_ms,
            existing_downloads, new_downloads, used_archive_ids, logger,
            transfer_selection=transfer_selection,
            updated_downloads=updated_downloads,
            archive_placeholder=True,
        )
        if not placeholder_id:
            archive_mapping.update({
                "status": "queued_placeholder_not_created_archive_filename_missing",
                "placeholderState": None,
                "placeholderReason": reason,
                "previousTargetArchiveId": previous_archive_id,
            })
            if existing_problem:
                archive_mapping["existingVortexDownloadProblem"] = deepcopy(existing_problem)
            logger.warning(
                "Could not create a queued Vortex archive placeholder because no archive filename is available: source_ref=%s target=%s previous_archive_id=%s reason=%s",
                archive_mapping.get("sourceRef"), target_mod_key, previous_archive_id, reason,
            )
            return None

        target_record["archiveId"] = placeholder_id
        archive_links_created += int(placeholder_id in new_downloads)
        archive_placeholders_created += 1
        if existing_problem:
            archive_mapping["existingVortexDownloadProblem"] = deepcopy(existing_problem)
        archive_mapping.update({
            "status": "queued_placeholder_created",
            "placeholderState": "queued",
            "placeholderReason": reason,
            "targetArchiveId": placeholder_id,
            "previousTargetArchiveId": previous_archive_id,
            "targetPath": None,
            "localFileName": Path(str(placeholder_record.get("archive", {}).get("fileName") or "").replace("\\", "/")).name or None,
            "fileMD5": None,
            "sizeBytes": None,
            "archiveBytesAvailable": False,
        })
        logger.warning(
            "Created a queued Vortex download placeholder without an archive file: source_ref=%s target=%s archiveId=%s filename=%s reason=%s previous_archive_id=%s",
            archive_mapping.get("sourceRef"), target_mod_key, placeholder_id,
            archive_mapping.get("localFileName"), reason, previous_archive_id,
        )
        return placeholder_id

    if transfer_selection.get("archive", True):
        for mod_ref, target_mod_key in mod_id_by_ref.items():
            source_record = records_by_ref.get(mod_ref, {})
            target_record = new_mods.get(target_mod_key)
            if not isinstance(target_record, dict):
                target_record = existing_mods.get(target_mod_key)
            if not isinstance(target_record, dict):
                logger.warning("Archive mapping skipped because the central mod mapping has no destination record: source_ref=%s target=%s", mod_ref, target_mod_key)
                continue

            mapping_entry = mod_mapping_by_ref.get(str(mod_ref))
            archive_mapping: dict[str, Any] = {
                "status": "not_attempted",
                "sourceFileName": None,
                "sourcePath": None,
                "targetDownloadDirectory": None,
                "targetPath": None,
                "localFileName": None,
                "fileMD5": None,
                "sizeBytes": None,
            }
            existing_archive_id = target_record.get("archiveId")
            # Both source managers share the same verified archive reconciliation.
            # Existing download rows may be reused only when selected by the
            # configured Archive Filename match or already linked to this exact
            # destination mod. Every physical file used for a download row is
            # hashed and its byte size is written back into Vortex metadata.
            reusable_existing_row = False
            if source_manager in {"mo2", "vortex"}:
                source_archive = source_record.get("archive") if isinstance(source_record.get("archive"), dict) else {}
                source_attributes, preserved_source_download = _vortex_source_metadata(source_record)
                preserved_source_info = preserved_source_download.get("modInfo") if isinstance(preserved_source_download.get("modInfo"), dict) else {}
                preserved_source_meta = preserved_source_info.get("meta") if isinstance(preserved_source_info.get("meta"), dict) else {}
                source_archive_name = (
                    source_archive.get("fileName")
                    or preserved_source_download.get("localPath")
                    or source_attributes.get("fileName")
                    or preserved_source_meta.get("fileName")
                )
                expected_filename = Path(str(source_archive_name or "").replace("\\", "/")).name
                archive_mapping["sourceFileName"] = expected_filename or None
                if source_manager == "mo2":
                    source_archive_path, source_lookup_status = _find_mo2_download_archive(
                        source_archive_download_directory,
                        {**source_archive, "fileName": source_archive_name},
                    ) if source_archive_name else (None, "archive_filename_missing")
                else:
                    source_archive_path, source_lookup_status = _find_vortex_download_archive(
                        source_archive_download_directory,
                        {**source_archive, "fileName": source_archive_name},
                        preserved_source_download,
                        game_id,
                    ) if source_archive_name else (None, "archive_filename_missing")
                archive_mapping["sourceDownloadDirectory"] = (
                    str(source_archive_download_directory) if source_archive_download_directory else None
                )
                archive_mapping["sourceLookup"] = source_lookup_status
                if source_archive_path is not None:
                    archive_mapping["sourcePath"] = str(source_archive_path.resolve())

                # The only permission to reuse a historical/unlinked download
                # row comes from the earlier ModMatchingContext result. In
                # particular, Archive Filename must have been one of the
                # configured rows which actually matched this candidate.
                match_details = mapping_entry.get("matching") if isinstance(mapping_entry, dict) else {}
                match_details = match_details if isinstance(match_details, dict) else {}
                matched_archive_id = (
                    str(match_details.get("matchedArchiveId") or "").strip()
                    if match_details.get("matchedArchiveFilename") else ""
                )
                matched_download_row = existing_downloads.get(matched_archive_id) if matched_archive_id else None
                materialized_ok = False
                materialized: dict[str, Any] = {}

                existing_archive_problem: dict[str, Any] | None = None
                previous_bad_archive_id: str | None = None
                materialization_attempted = False

                if matched_archive_id:
                    matched_download_row = existing_downloads.get(matched_archive_id)
                    if not isinstance(matched_download_row, dict):
                        previous_bad_archive_id = matched_archive_id
                        existing_archive_problem = {
                            "archiveId": matched_archive_id,
                            "reason": "download_row_missing",
                            "state": None,
                            "localPath": None,
                            "rowPreserved": False,
                        }
                        archive_mapping["status"] = "mod_matching_archive_filename_target_row_missing"
                        logger.warning(
                            "The Vortex download row selected by Archive Filename no longer exists; a replacement will be registered instead of reusing the stale ID: source_ref=%s archiveId=%s filename=%s",
                            mod_ref, matched_archive_id, expected_filename,
                        )
                    else:
                        matched_download_meta = (
                            (matched_download_row.get("modInfo") or {}).get("meta", {})
                            if isinstance(matched_download_row.get("modInfo"), dict) else {}
                        )
                        existing_local_value = (
                            matched_download_row.get("localPath")
                            or (matched_download_meta.get("fileName") if isinstance(matched_download_meta, dict) else None)
                        )
                        existing_local_name = Path(
                            str(existing_local_value or "").replace("\\", "/")
                        ).name
                        installed_info = matched_download_row.get("installed") if isinstance(matched_download_row.get("installed"), dict) else {}
                        installed_owner = str(installed_info.get("modId") or "").strip()
                        filename_matches = bool(
                            expected_filename and existing_local_name
                            and expected_filename.casefold() == existing_local_name.casefold()
                        )
                        owner_is_safe = not installed_owner or installed_owner == str(target_mod_key)
                        if not filename_matches or not owner_is_safe:
                            previous_bad_archive_id = matched_archive_id
                            existing_archive_problem = {
                                "archiveId": matched_archive_id,
                                "reason": (
                                    "archive_filename_changed_after_matching"
                                    if not filename_matches else "download_row_owned_by_another_mod"
                                ),
                                "state": matched_download_row.get("state"),
                                "localPath": matched_download_row.get("localPath"),
                                "installedModId": installed_owner or None,
                                "rowPreserved": True,
                            }
                            archive_mapping["status"] = (
                                "mod_matching_archive_filename_row_name_changed"
                                if not filename_matches else "mod_matching_archive_row_already_owned_by_another_mod"
                            )
                            logger.warning(
                                "Refusing to attach a Mod Matching archive candidate because its exact filename/ownership changed after preflight; the row is recorded as an existing problem: source_ref=%s archiveId=%s expected_filename=%s actual_filename=%s installed_owner=%s target_mod=%s",
                                mod_ref, matched_archive_id, expected_filename, existing_local_name,
                                installed_owner, target_mod_key,
                            )
                        else:
                            existing_file = _resolve_existing_vortex_download_file(
                                matched_download_row, vortex_download_root, game_id,
                            )
                            if existing_file is None and not matched_download_row.get("localPath") and existing_local_name and vortex_download_root is not None:
                                fallback_path = vortex_download_root / str(game_id) / existing_local_name
                                try:
                                    if fallback_path.is_file():
                                        existing_file = fallback_path
                                except OSError:
                                    existing_file = None
                            linked_file_info = None
                            linked_file_copied = False
                            if existing_file is None:
                                previous_bad_archive_id = matched_archive_id
                                existing_archive_problem = {
                                    "archiveId": matched_archive_id,
                                    "reason": "archive_file_missing",
                                    "state": matched_download_row.get("state"),
                                    "localPath": matched_download_row.get("localPath") or existing_local_name,
                                    "rowPreserved": True,
                                }
                            if existing_file is None and source_archive_path is not None:
                                # Restore the selected download only under its exact matched filename.
                                materialization_attempted = True
                                materialized = _materialize_source_archive_for_vortex(
                                    source_root, vortex_download_root, game_id,
                                    {**source_archive, "fileName": source_archive_name}, logger,
                                    source_path=source_archive_path,
                                )
                                archive_mapping.update(materialized)
                                materialized_ok = bool(
                                    materialized.get("status") in {
                                        "copied_and_verified_to_vortex_downloads",
                                        "reused_identical_vortex_archive",
                                    }
                                    and materialized.get("targetPath")
                                    and Path(str(materialized.get("localFileName") or "")).name.casefold()
                                        == existing_local_name.casefold()
                                    and materialized.get("fileMD5")
                                    and materialized.get("sizeBytes") is not None
                                )
                                if materialized_ok:
                                    existing_file = Path(str(materialized["targetPath"]))
                                    linked_file_info = {
                                        "fileMD5": materialized.get("fileMD5"),
                                        "sizeBytes": materialized.get("sizeBytes"),
                                        "fileTime": materialized.get("fileTime"),
                                    }
                                    linked_file_copied = True
                            if existing_file is not None and linked_file_info is None:
                                try:
                                    linked_file_info = _hash_archive_file(existing_file)
                                except (OSError, PermissionError, ValueError) as exc:
                                    logger.warning(
                                        "Could not calculate Vortex archive MD5/size after Archive Filename matching: archiveId=%s path=%s error=%s",
                                        matched_archive_id, existing_file, exc,
                                    )
                                    existing_archive_problem = {
                                        "archiveId": matched_archive_id,
                                        "reason": "archive_file_hash_failed",
                                        "state": matched_download_row.get("state"),
                                        "localPath": matched_download_row.get("localPath"),
                                        "physicalPath": str(existing_file),
                                        "error": str(exc),
                                        "rowPreserved": True,
                                    }
                                    previous_bad_archive_id = matched_archive_id
                            if linked_file_info is not None:
                                if existing_archive_problem is None and existing_file is not None:
                                    integrity_problem = _vortex_download_integrity_metadata_problem(
                                        matched_download_row, linked_file_info,
                                    )
                                    if integrity_problem is not None:
                                        existing_archive_problem = {
                                            "archiveId": matched_archive_id,
                                            **integrity_problem,
                                        }
                                        previous_bad_archive_id = matched_archive_id
                                linked_row = _associate_preselected_vortex_download_row(
                                    matched_download_row, target_mod_key, game_id,
                                    archive_file=existing_file,
                                    file_info=linked_file_info,
                                    filename_fallback=existing_local_name,
                                )
                                updated_downloads[matched_archive_id] = linked_row
                                target_record["archiveId"] = matched_archive_id
                                archive_mapping.update({
                                    "status": (
                                        "existing_vortex_download_row_reused_and_file_restored_by_mod_matching"
                                        if linked_file_copied else
                                        "existing_vortex_download_row_reused_and_verified_by_mod_matching"
                                    ),
                                    "targetArchiveId": matched_archive_id,
                                    "targetPath": str(existing_file.resolve()) if existing_file is not None else None,
                                    "localFileName": str(linked_row.get("localPath") or existing_local_name),
                                    "targetFileReused": bool(existing_file is not None and not linked_file_copied),
                                    "matchingSource": "ModMatchingContext.archive_filename",
                                    "contentHashUsedForMatching": False,
                                    "fileMD5": linked_file_info.get("fileMD5"),
                                    "sizeBytes": linked_file_info.get("sizeBytes"),
                                    "fileTime": linked_file_info.get("fileTime"),
                                })
                                target_attributes = target_record.get("attributes") if isinstance(target_record.get("attributes"), dict) else {}
                                target_record["attributes"] = target_attributes
                                target_attributes["fileMD5"] = str(linked_file_info["fileMD5"])
                                target_attributes["fileSize"] = int(linked_file_info["sizeBytes"])
                                reusable_existing_row = True
                                archive_links_reused += 1
                                archive_files_copied += int(linked_file_copied)
                                archive_files_reused += int(not linked_file_copied)
                                logger.info(
                                    "Reused the Archive Filename-selected Vortex download only after the actual archive was verified: source_ref=%s target_mod=%s archiveId=%s restored=%s md5=%s size=%d",
                                    mod_ref, target_mod_key, matched_archive_id, linked_file_copied,
                                    linked_file_info["fileMD5"], linked_file_info["sizeBytes"],
                                )
                            elif existing_archive_problem is None:
                                previous_bad_archive_id = matched_archive_id
                                existing_archive_problem = {
                                    "archiveId": matched_archive_id,
                                    "reason": "archive_file_missing",
                                    "state": matched_download_row.get("state"),
                                    "localPath": matched_download_row.get("localPath") or existing_local_name,
                                    "rowPreserved": True,
                                }
                                logger.warning(
                                    "The Archive Filename-selected Vortex row has no verifiable physical archive and will not be reused: archiveId=%s filename=%s source_archive=%s",
                                    matched_archive_id, existing_local_name, source_archive_path,
                                )

                elif existing_archive_id:
                    # A row already linked to this exact mod may be reused only
                    # after locating and hashing its actual destination file.
                    existing_download = existing_downloads.get(str(existing_archive_id))
                    existing_installed = (
                        existing_download.get("installed")
                        if isinstance(existing_download, dict) and isinstance(existing_download.get("installed"), dict)
                        else {}
                    )
                    belongs_to_target = bool(
                        isinstance(existing_download, dict)
                        and str(existing_installed.get("modId") or "") == str(target_mod_key)
                        and str(existing_installed.get("gameId") or "") == str(game_id)
                    )
                    if not isinstance(existing_download, dict):
                        previous_bad_archive_id = str(existing_archive_id)
                        existing_archive_problem = {
                            "archiveId": str(existing_archive_id),
                            "reason": "download_row_missing",
                            "state": None,
                            "localPath": None,
                            "rowPreserved": False,
                        }
                    elif belongs_to_target:
                        existing_target_file = _resolve_existing_vortex_download_file(
                            existing_download, vortex_download_root, game_id,
                        )
                        existing_target_info = None
                        if existing_target_file is not None:
                            try:
                                existing_target_info = _hash_archive_file(existing_target_file)
                            except (OSError, PermissionError, ValueError) as exc:
                                logger.warning(
                                    "Could not calculate MD5/size for the Vortex download already linked to the destination mod: archiveId=%s path=%s error=%s",
                                    existing_archive_id, existing_target_file, exc,
                                )
                                existing_archive_problem = {
                                    "archiveId": str(existing_archive_id),
                                    "reason": "archive_file_hash_failed",
                                    "state": existing_download.get("state"),
                                    "localPath": existing_download.get("localPath"),
                                    "physicalPath": str(existing_target_file),
                                    "error": str(exc),
                                    "rowPreserved": True,
                                }
                                previous_bad_archive_id = str(existing_archive_id)
                        else:
                            existing_archive_problem = {
                                "archiveId": str(existing_archive_id),
                                "reason": "archive_file_missing",
                                "state": existing_download.get("state"),
                                "localPath": existing_download.get("localPath"),
                                "rowPreserved": True,
                            }
                            previous_bad_archive_id = str(existing_archive_id)
                        if existing_target_info is not None:
                            if existing_archive_problem is None:
                                integrity_problem = _vortex_download_integrity_metadata_problem(
                                    existing_download, existing_target_info,
                                )
                                if integrity_problem is not None:
                                    existing_archive_problem = {
                                        "archiveId": str(existing_archive_id),
                                        **integrity_problem,
                                    }
                                    previous_bad_archive_id = str(existing_archive_id)
                            repaired_existing = _associate_preselected_vortex_download_row(
                                existing_download, target_mod_key, game_id,
                                archive_file=existing_target_file, file_info=existing_target_info,
                            )
                            updated_downloads[str(existing_archive_id)] = repaired_existing
                            attributes = target_record.get("attributes") if isinstance(target_record.get("attributes"), dict) else {}
                            target_record["attributes"] = attributes
                            attributes["fileMD5"] = str(existing_target_info["fileMD5"])
                            attributes["fileSize"] = int(existing_target_info["sizeBytes"])
                            archive_mapping.update({
                                "status": "existing_vortex_archive_verified_and_metadata_repaired",
                                "targetArchiveId": str(existing_archive_id),
                                "targetPath": str(existing_target_file.resolve()),
                                "localFileName": str(repaired_existing.get("localPath") or existing_target_file.name),
                                "targetFileReused": True,
                                "fileMD5": existing_target_info["fileMD5"],
                                "sizeBytes": existing_target_info["sizeBytes"],
                                "fileTime": existing_target_info["fileTime"],
                            })
                            reusable_existing_row = True
                            archive_links_reused += 1
                            archive_files_reused += 1
                            logger.info(
                                "Verified the destination-local Vortex download already linked to the mod and repaired MD5/size metadata: archiveId=%s file=%s md5=%s size=%d",
                                existing_archive_id, existing_target_file.name,
                                existing_target_info["fileMD5"], existing_target_info["sizeBytes"],
                            )
                    else:
                        previous_bad_archive_id = str(existing_archive_id)
                        existing_archive_problem = {
                            "archiveId": str(existing_archive_id),
                            "reason": "download_row_owner_mismatch",
                            "state": existing_download.get("state"),
                            "localPath": existing_download.get("localPath"),
                            "installedModId": existing_installed.get("modId"),
                            "installedGameId": existing_installed.get("gameId"),
                            "rowPreserved": True,
                        }

                if not reusable_existing_row and source_archive_path is not None and not materialization_attempted:
                    # A bad/missing target row is never silently linked again.
                    # When source bytes exist, copy and verify them, then create
                    # a fresh destination-local download record.
                    materialization_attempted = True
                    materialized = _materialize_source_archive_for_vortex(
                        source_root, vortex_download_root, game_id,
                        {**source_archive, "fileName": source_archive_name}, logger,
                        source_path=source_archive_path,
                    )
                    archive_mapping.update(materialized)
                    archive_mapping["sourceLookup"] = source_lookup_status
                    materialized_ok = bool(
                        materialized.get("status") in {
                            "copied_and_verified_to_vortex_downloads",
                            "reused_identical_vortex_archive",
                            "reused_identical_vortex_archive_renamed",
                        }
                        and materialized.get("fileMD5")
                        and materialized.get("sizeBytes") is not None
                        and materialized.get("targetPath")
                    )

                if not reusable_existing_row and materialized_ok:
                    target_record.pop("archiveId", None)
                    # Historical/source archive IDs are never imported into the
                    # destination database. Allocate a destination-local ID.
                    download_record = deepcopy(source_record)
                    download_record.pop("archiveId", None)
                    download_extensions = download_record.get("extensions") if isinstance(download_record.get("extensions"), dict) else {}
                    download_vortex = download_extensions.get("vortex") if isinstance(download_extensions.get("vortex"), dict) else {}
                    download_vortex.pop("archiveId", None)
                    download_extensions["vortex"] = download_vortex
                    download_record["extensions"] = download_extensions
                    archive_id = _attach_download_metadata(
                        download_record, target_mod_key, game_id, now_ms,
                        existing_downloads, new_downloads, used_archive_ids, logger,
                        transfer_selection=transfer_selection, updated_downloads=updated_downloads,
                        archive_materialization=archive_mapping,
                    )
                    if archive_id:
                        target_record["archiveId"] = archive_id
                        archive_links_created += int(archive_id in new_downloads)
                        archive_files_copied += int(not archive_mapping.get("targetFileReused"))
                        archive_files_reused += int(bool(archive_mapping.get("targetFileReused")))
                        attributes = target_record.get("attributes") if isinstance(target_record.get("attributes"), dict) else {}
                        target_record["attributes"] = attributes
                        attributes["fileMD5"] = str(archive_mapping["fileMD5"])
                        attributes["fileSize"] = int(archive_mapping["sizeBytes"])
                        archive_mapping["status"] = "copied_and_verified_to_vortex_downloads" if not archive_mapping.get("targetFileReused") else "reused_identical_vortex_archive"
                        logger.info(
                            "Created a verified destination-local Vortex download row after copying/reusing the actual source archive: source_ref=%s target=%s archiveId=%s localPath=%s",
                            mod_ref, target_mod_key, archive_id, archive_mapping.get("localFileName"),
                        )
                    else:
                        materialized_ok = False

                if not reusable_existing_row and not materialized_ok:
                    archive_mapping["sourceArchiveStatus"] = source_lookup_status
                    archive_mapping["sourceRef"] = str(mod_ref)
                    if source_archive_path is not None:
                        # Source bytes exist but could not be copied/verified.
                        # This is a transfer failure, not a missing-archive
                        # placeholder case; never register a queued fake success.
                        target_record.pop("archiveId", None)
                        archive_files_missing += 1
                        archive_mapping["status"] = "source_archive_materialization_failed"
                        archive_mapping["archiveBytesAvailable"] = True
                        logger.error(
                            "The source archive exists but could not be copied and verified; no Vortex download row was registered: source_ref=%s target=%s source=%s materialization=%s",
                            mod_ref, target_mod_key, source_archive_path,
                            materialized.get("status") or materialized.get("error"),
                        )
                    else:
                        source_archive_directory_available = bool(
                            source_archive_download_directory is not None
                            and source_archive_download_directory.is_dir()
                        )
                        source_archives_not_included = source_archives_omitted_from_package
                        if source_archives_not_included:
                            placeholder_reason = "source_download_archives_not_included_in_package"
                        else:
                            placeholder_reason = "source_and_target_archive_files_missing"
                            archive_files_missing += 1
                        archive_mapping["sourceArchivesNotIncludedInPackage"] = bool(source_archives_not_included)
                        placeholder_id = create_queued_archive_placeholder(
                            source_record, target_mod_key, target_record, archive_mapping,
                            reason=placeholder_reason,
                            previous_archive_id=previous_bad_archive_id or (str(existing_archive_id) if existing_archive_id else None),
                            existing_problem=existing_archive_problem,
                        )
                        if placeholder_id and source_archives_not_included:
                            archive_mapping["status"] = "queued_placeholder_created_source_archive_not_included_in_package"
                        elif placeholder_id:
                            archive_mapping["status"] = "queued_placeholder_created_archive_missing"
                        elif source_archives_not_included:
                            archive_mapping["status"] = "source_download_archives_not_included_in_package"
                        else:
                            archive_mapping["status"] = "queued_placeholder_not_created_archive_filename_missing"
                        logger.warning(
                            "No verified archive bytes are available for this matched mod; Vortex receives a queued placeholder, never a fabricated finished row: source_ref=%s target=%s archive=%s source_lookup=%s reason=%s",
                            mod_ref, target_mod_key, archive_mapping.get("sourceFileName"), source_lookup_status,
                            placeholder_reason,
                        )
                if existing_archive_problem is not None:
                    existing_archive_problem = deepcopy(existing_archive_problem)
                    if reusable_existing_row:
                        existing_archive_problem["resolution"] = (
                            "metadata_repaired_from_verified_archive"
                            if existing_archive_problem.get("reason") == "archive_integrity_metadata_missing_or_stale"
                            else "restored_or_repaired_in_place"
                        )
                    elif materialized_ok:
                        existing_archive_problem["resolution"] = "replaced_with_verified_download_row"
                    elif archive_mapping.get("status") == "source_archive_materialization_failed":
                        existing_archive_problem["resolution"] = "link_removed_materialization_failed"
                    else:
                        existing_archive_problem["resolution"] = "replaced_with_queued_placeholder"
                    archive_mapping["existingVortexDownloadProblem"] = existing_archive_problem
                    invalid_existing_archive_rows += 1
            if target_record.get("archiveId"):
                archive_mapping["targetArchiveId"] = str(target_record.get("archiveId"))
            # Keep the exported mapping table as the single authoritative trace
            # for the complete mod + archive destination, not a second matcher.
            if isinstance(mapping_entry, dict):
                mapping_entry["archiveMapping"] = deepcopy(archive_mapping)
                target_mapping = mapping_entry.get("target") if isinstance(mapping_entry.get("target"), dict) else None
                if target_mapping is not None:
                    target_mapping["archiveId"] = target_record.get("archiveId")
                    target_mapping["allAttributes"] = deepcopy(target_record.get("attributes") or {})
                    target_mapping["archiveMapping"] = deepcopy(archive_mapping)
            archive_file_mappings[str(mod_ref)] = deepcopy(archive_mapping)

        # Keep source-archive provenance visible for source mods that did not
        # receive a unique target through the configured Mod Matching rows.
        # This is lookup-only: it does not create a Vortex identity, copy an
        # archive, or create a download row for an unmatched/ambiguous source.
        if source_manager == "mo2":
            for source_ref, mapping_entry in mod_mapping_by_ref.items():
                if not isinstance(mapping_entry, dict) or isinstance(mapping_entry.get("target"), dict):
                    continue
                source_record = records_by_ref.get(str(source_ref))
                if not isinstance(source_record, dict):
                    continue
                source_archive = source_record.get("archive") if isinstance(source_record.get("archive"), dict) else {}
                source_archive_name = source_archive.get("fileName") or _vortex_source_metadata(source_record)[0].get("fileName")
                source_filename = Path(str(source_archive_name or "").replace("\\", "/")).name or None
                source_archive_path, source_lookup_status = _find_mo2_download_archive(
                    source_archive_download_directory,
                    {**source_archive, "fileName": source_archive_name},
                ) if source_archive_name else (None, "archive_filename_missing")
                source_archive_mapping: dict[str, Any] = {
                    "status": "not_mapped_no_vortex_target",
                    "sourceFileName": source_filename,
                    "sourceDownloadDirectory": str(source_archive_download_directory) if source_archive_download_directory else None,
                    "sourceLookup": source_lookup_status,
                    "sourcePath": str(source_archive_path.resolve()) if source_archive_path is not None else None,
                    "targetDownloadDirectory": None,
                    "targetPath": None,
                    "localFileName": None,
                    "targetArchiveId": None,
                    "fileMD5": None,
                    "sizeBytes": None,
                }
                mapping_entry["archiveMapping"] = source_archive_mapping
                archive_file_mappings[str(source_ref)] = deepcopy(source_archive_mapping)
                logger.info(
                    "Recorded source archive provenance without bypassing Mod Matching: source_ref=%s matching_status=%s archive=%s source_path=%s lookup=%s; no Vortex target/download row created",
                    source_ref, mapping_entry.get("status"), source_filename,
                    source_archive_mapping.get("sourcePath"), source_lookup_status,
                )
    else:
        logger.info("Archive/download metadata excluded by the transfer selection")
        for mapping_entry in mod_mapping_by_ref.values():
            if isinstance(mapping_entry, dict) and isinstance(mapping_entry.get("target"), dict):
                mapping_entry["archiveMapping"] = {"status": "not_selected"}

    # Add transfer-created/reused target entries to the same in-memory catalog
    # so preserved Vortex rules use the exact matcher and candidate snapshot.
    matching_context.add_vortex_targets(
        new_mods, {**existing_downloads, **updated_downloads, **new_downloads},
        include_unlinked_downloads=False,
    )
    logger.info(
        "Mod Matching six-field destination coverage MO2 -> Vortex (existing + prepared targets): %s",
        json.dumps(matching_context.target_catalog_field_coverage(), ensure_ascii=False, sort_keys=True),
    )
    # Reuse the target-profile membership already produced from effective_entries
    # and mod_id_by_ref. Dependency relationships are profile membership data,
    # not activation flags: a mod remains a dependency endpoint even when the
    # user elected not to import its enabled state. Never scan/rematch the full
    # global persistent.mods catalog here.
    target_profile_mod_ids = _profile_member_mod_state_keys(mod_state)

    # Build MO2's complete same-file overwrite evidence BEFORE restoring old
    # Vortex rules. This lets actual MO2 winners arbitrate stale or contradictory
    # historical before/after rules instead of treating those rules as stronger
    # than the source profile's observed file contents.
    path_owners: dict[str, list[str]] = {}
    path_display_by_key: dict[str, str] = {}
    file_conflict_scan_enabled = (
        source_manager == "mo2" and include_mo2_file_conflict_rules
    )
    scan_stats: dict[str, Any] = {
        "status": (
            "complete" if file_conflict_scan_enabled
            else "not_applicable" if source_manager == "vortex"
            else "not_selected"
        ),
        "scannedMods": 0,
        "fileEntries": 0,
        "skippedReparsePoints": 0,
        "hiddenFilesExcluded": 0,
        "modsWithoutSourceFolder": [],
    }
    if source_manager == "mo2":
        logger.info(
            "MO2 overwrite priority semantics: source modlist.txt is bottom-to-top; "
            "profile entries use normalized left-pane priority (0=top, larger=lower/wins)"
        )
    ref_priority: dict[str, int] = {}
    invalid_mo2_priority_refs: set[str] = set()
    for entry in source_active_ordered_entries:
        source_ref = str(entry.get("modRef") or "").strip()
        raw_priority = entry.get("priority")
        try:
            if isinstance(raw_priority, bool) or raw_priority is None or str(raw_priority).strip() == "":
                raise ValueError("missing priority")
            ref_priority[source_ref] = int(raw_priority)
        except (TypeError, ValueError, OverflowError):
            invalid_mo2_priority_refs.add(source_ref)

    if file_conflict_scan_enabled:
        for entry in source_active_ordered_entries:
            mod_ref = str(entry.get("modRef") or "").strip()
            source_folder = source_folder_by_ref.get(mod_ref)
            if source_folder is None:
                scan_stats["modsWithoutSourceFolder"].append({
                    "sourceRef": mod_ref,
                    "name": str(records_by_ref.get(mod_ref, {}).get("name") or mod_ref),
                    "reason": "source_mod_folder_unavailable",
                })
                continue
            record = records_by_ref.get(mod_ref, {})
            files, skipped_links, skipped_hidden = get_file_inventory(source_folder)
            scan_stats["scannedMods"] += 1
            scan_stats["skippedReparsePoints"] += int(skipped_links)
            scan_stats["hiddenFilesExcluded"] += int(skipped_hidden)
            mo2_extension = ((record.get("extensions") or {}).get("mo2")
                             if isinstance(record.get("extensions"), dict) else None)
            if not isinstance(mo2_extension, dict):
                mo2_extension = {}
            root_injector = (source_manager == "mo2" or bool(mo2_extension.get("sourceFolderName"))) and is_root_mod(record)
            has_root_folder = bool(mo2_extension.get("hasRootFolder"))
            for _source_path, relative, _size in files:
                deployed_relative = relative
                if root_injector:
                    deployed_relative = mo2_relative_to_vortex(relative, has_root_folder)
                    if not deployed_relative:
                        continue
                deployed_relative = str(deployed_relative).replace("\\", "/").strip("/")
                if not deployed_relative:
                    continue
                path_key = deployed_relative.casefold()
                path_display_by_key.setdefault(path_key, deployed_relative)
                path_owners.setdefault(path_key, []).append(mod_ref)
                scan_stats["fileEntries"] += 1
        if scan_stats["modsWithoutSourceFolder"]:
            scan_stats["status"] = "partial"
        logger.info(
            "MO2 overwrite inventory scanned before Vortex rule reconstruction: status=%s scanned_mods=%d file_entries=%d conflicting_path_candidates=%d missing_source_folders=%d skipped_reparse_points=%d hidden_files_excluded=%d",
            scan_stats["status"], scan_stats["scannedMods"], scan_stats["fileEntries"],
            sum(1 for owners in path_owners.values() if len(set(owners)) > 1),
            len(scan_stats["modsWithoutSourceFolder"]), scan_stats["skippedReparsePoints"],
            scan_stats["hiddenFilesExcluded"],
        )
    elif source_manager == "mo2":
        logger.info(
            "MO2 file-conflict analysis disabled by its independent transfer option; "
            "no MO2 file inventory or derived before/after rules will be created"
        )

    if source_manager == "mo2" and include_mo2_file_conflict_rules:
        mo2_overwrite_analysis, conflict_pairs, mo2_overwrite_edges = _build_mo2_overwrite_analysis(
            source_active_ordered_entries, path_owners, path_display_by_key, records_by_ref, mod_id_by_ref,
            ref_priority, invalid_mo2_priority_refs, scan_stats=scan_stats,
            target_file_materialization_by_ref=target_file_materialization_by_ref,
        )
    elif source_manager == "mo2":
        mo2_overwrite_analysis = {
            "schemaVersion": 1, "status": "not_selected", "priorityStatus": "not_evaluated",
            "orderingAuthority": "MO2 numeric left-pane priority",
            "scannedMods": 0, "fileEntries": 0, "conflictingFilePaths": 0,
            "resolvedPairCount": 0, "unmappedPairCount": 0,
            "sameTargetMappingPairCount": 0, "ambiguousConflictPaths": 0,
            "mods": [], "modsMissingPriority": [], "pairs": [],
            "conflictingFiles": [], "ambiguousFiles": [],
            "interpretation": "MO2 same-file conflict analysis was disabled; no file-conflict ordering rules were generated.",
        }
        mo2_overwrite_edges = {}
        conflict_pairs = set()
    else:
        mo2_overwrite_analysis = {"status": "not_applicable", "pairs": [], "conflictingFiles": [], "ambiguousFiles": []}
        mo2_overwrite_edges = {}
        conflict_pairs = set()
    mo2_overwrite_rule_conflicts: list[dict[str, Any]] = []

    preserved_vortex_rules_added = 0
    preserved_vortex_rules_skipped = 0
    rule_rebuild_diagnostics: dict[str, Any] = {}
    preserved_vortex_rules_added, preserved_vortex_rules_skipped = _map_preserved_vortex_rules(
        records_by_ref, mod_id_by_ref, new_mods, existing_mods, include_mod_rules, logger,
        active_source_refs={
            str(entry.get("modRef") or "").strip()
            for entry in ordered_entries
            if isinstance(entry, dict) and str(entry.get("modRef") or "").strip()
        },
        matching_context=matching_context,
        target_profile_mod_ids=target_profile_mod_ids,
        include_dependencies=bool(transfer_selection.get("dependencies", True)),
        include_requires_recommends=bool(transfer_selection.get("requires_recommends", False)),
        mo2_overwrite_edges=mo2_overwrite_edges if source_manager == "mo2" else None,
        mo2_overwrite_rule_conflicts=mo2_overwrite_rule_conflicts,
        mod_mapping_by_ref=mod_mapping_by_ref,
        rule_rebuild_diagnostics=rule_rebuild_diagnostics,
        restore_source_rules=(source_manager != "mo2"),
    )
    if source_manager == "mo2":
        logger.info(
            "MO2 -> Vortex ordering policy: historical source Vortex before/after rules are ignored; MO2 priority/file-overwrite evidence is authoritative for ordering. Separately selected native Vortex dependency rules preserved in the MO2 companion manifest are remapped through the central mapping table, then supplemented by locally derived plugin-master/LOOT/companion dependencies."
        )

    dependency_resolution_report: dict[str, Any] = {"status": "not_selected", "edges": [], "records": []}
    if source_manager == "mo2" and transfer_selection.get("dependencies", True):
        active_source_refs = {
            str(entry.get("modRef") or "").strip()
            for entry in ordered_entries
            if isinstance(entry, dict) and str(entry.get("modRef") or "").strip()
        }
        plugin_settings = source_profile.get("settings") if isinstance(source_profile.get("settings"), dict) else {}
        plugins_payload = plugin_settings.get("pluginsTxt")
        enabled_plugin_names: set[str] | None = None
        if plugins_payload is not None:
            try:
                enabled_plugin_names = _parse_mo2_enabled_plugin_names(plugins_payload, game_id)
                logger.info(
                    "Parsed MO2 profile enabled-plugin list using the game's native MO2 format: game=%s enabled_plugins=%d",
                    game_id, len(enabled_plugin_names),
                )
            except (TypeError, ValueError) as exc:
                logger.warning("MO2 plugin activation could not be parsed for dependency resolution; plugin-master edges will remain unverified: %s", exc)
        else:
            logger.warning("MO2 plugins.txt is unavailable; plugin-master dependency edges will not be guessed")
        profile_data_info = profile_data_metadata(source_profile)
        implicit_plugins = profile_data_info.get("implicitPluginNames") if isinstance(profile_data_info.get("implicitPluginNames"), list) else []
        requirement_edges, dependency_resolution_report = resolve_profile_requirement_edges(
            records_by_ref, active_source_refs, set(mod_id_by_ref), game_id, logger,
            enabled_plugin_names=enabled_plugin_names,
            game_master_names={str(value) for value in implicit_plugins if str(value).strip()},
            loot_userlist=loot_userlist_document,
        )
        dependency_resolution_report["status"] = "resolved"
        dependency_resolution_report["resolvedEdges"] = deepcopy(requirement_edges)
        if bool(transfer_selection.get("requires_recommends", False)):
            dependency_resolution_report["nativeRuleApplication"] = _apply_resolved_requirement_edges(
                requirement_edges, mod_id_by_ref, new_mods, existing_mods, logger,
            )
        else:
            dependency_resolution_report["nativeRuleApplication"] = {
                "status": "not_selected", "edgesResolved": len(requirement_edges),
                "rulesCreated": 0, "rulesAlreadyPresent": 0,
                "requiresCreated": 0, "recommendsCreated": 0,
                "requiresAlreadyPresent": 0, "recommendsAlreadyPresent": 0,
                "rulesSkippedUnmapped": 0, "rulesSkippedMissingRecord": 0,
                "rulesSkippedCycle": 0, "bySource": {}, "records": [],
            }
            logger.info(
                "MO2 -> Vortex native requires/recommends rules were not written because their independent transfer option is OFF; resolved evidence remains available in the dependency audit (edges=%d)",
                len(requirement_edges),
            )
    elif not transfer_selection.get("dependencies", True):
        logger.info("MO2 -> Vortex dependency resolver skipped by dependency selection")
    # Vortex-origin imports must use the source export's explicit file-winner
    # analysis. Never infer a winner from alphabetical order or bundle order:
    # Vortex does not have MO2's numeric left-pane priority. Existing source
    # before/after rules are restored separately through the central mapping.
    if source_manager == "vortex":
        vortex_export_extension = (
            manifest.get("extensions", {}).get("vortexExport", {})
            if isinstance(manifest.get("extensions"), dict) else {}
        )
        vortex_file_conflict_analysis = (
            vortex_export_extension.get("fileConflictAnalysis")
            if isinstance(vortex_export_extension, dict) else None
        )
        if include_mod_rules:
            conflict_pairs = _vortex_source_file_conflict_pairs(
                vortex_file_conflict_analysis if isinstance(vortex_file_conflict_analysis, dict) else None,
                records_by_ref,
                {str(entry.get("modRef") or "").strip() for entry in ordered_entries if isinstance(entry, dict)},
                mod_id_by_ref,
                logger,
            )
        else:
            conflict_pairs = set()
            logger.info("Vortex source before/after rules and file-winner analysis were excluded by the Mod Rules selection")

    # The compact path_owners index now contains the conflict evidence needed
    # downstream; release per-file Path inventories before graph construction.
    file_inventory_cache.clear()

    rule_count = 0
    rules_already_represented = 0
    existing_rule_cycles = 0
    unrepresented_conflicts = 0
    if source_manager == "mo2":
        complete_mod_map = _target_profile_mod_records(
            target_profile_mod_ids, new_mods, existing_mods, logger,
        )
        rule_graph, _file_rule_graphs = build_vortex_rule_graphs(
            complete_mod_map, active_mod_ids=target_profile_mod_ids,
        )
        if invalid_mo2_priority_refs:
            logger.warning(
                "MO2 overwrite-derived dependency generation found profile mods without a valid numeric MO2 priority: count=%d refs=%s",
                len(invalid_mo2_priority_refs), ", ".join(sorted(invalid_mo2_priority_refs, key=str.casefold)[:20]),
            )
        logger.info(
            "MO2 overwrite reconstruction graph initialized from accepted target-profile rules: valid_priority_mods=%d file_conflict_pairs=%d authoritative_overwrite_edges=%d",
            len(ref_priority), len(conflict_pairs), len(mo2_overwrite_edges),
        )
    else:
        complete_mod_map = _target_profile_mod_records(
            target_profile_mod_ids, new_mods, existing_mods, logger,
        )
        rule_graph = _initial_conflict_rule_graph(
            source_manager, complete_mod_map, target_profile_mod_ids,
        )
    # The pre-import target-rule conflicts remain in the report as diagnostics,
    # but those selected rules have now been replaced on mapped mods. They must
    # not veto MO2 priority edges. Only rules reconstructed in this run (or
    # retained unrelated rules) can now impose an actual opposite path.
    inactive_profile_conflicts = 0
    if source_manager == "mo2":
        # Vortex reports a file-conflict pair unresolved unless the two involved
        # mod records have a direct before/after/conflicts reference. Keep every
        # MO2 file-conflict pair as a direct-rule candidate; do not compact a
        # three-mod (or larger) conflict into a merely transitive rule chain.
        # The priority-gap sort remains deterministic and processes adjacent
        # relationships first, while all wider pairwise relationships are also
        # written when they do not contradict an existing rule path.
        ordered_conflict_pairs = sorted(
            conflict_pairs,
            key=lambda pair: (
                ref_priority.get(pair[1], -1) - ref_priority.get(pair[0], -1),
                ref_priority.get(pair[0], -1),
                ref_priority.get(pair[1], -1),
                pair[0].casefold(), pair[1].casefold(),
            ),
        )
        pair_report_by_refs = {
            (str(item.get("loserSourceRef") or ""), str(item.get("winnerSourceRef") or "")): item
            for item in mo2_overwrite_analysis.get("pairs", [])
            if isinstance(item, dict)
        }
    else:
        # Preserve the non-MO2 source ordering behavior exactly as before.
        ordered_conflict_pairs = sorted(
            conflict_pairs,
            key=lambda pair: (
                ref_priority.get(pair[0], -1), ref_priority.get(pair[1], -1),
                pair[0].casefold(), pair[1].casefold(),
            ),
        )
        pair_report_by_refs = {}

    for earlier_ref, later_ref in ordered_conflict_pairs:
        earlier_id = mod_id_by_ref[earlier_ref]
        later_id = mod_id_by_ref[later_ref]
        pair_report = pair_report_by_refs.get((earlier_ref, later_ref)) if source_manager == "mo2" else None
        if earlier_id not in target_profile_mod_ids or later_id not in target_profile_mod_ids:
            inactive_profile_conflicts += 1
            if isinstance(pair_report, dict):
                pair_report["vortexRuleStatus"] = "not_in_target_profile"
            continue
        if earlier_id not in new_mods and later_id not in new_mods:
            unrepresented_conflicts += 1
            if isinstance(pair_report, dict):
                pair_report["vortexRuleStatus"] = "both_target_mods_preexisting_left_unchanged"
            continue
        if source_manager == "mo2":
            # Tuple order is low -> high MO2 priority: the larger priority must
            # load after and win over the lower-priority conflicting mod.
            outcome = _apply_mo2_priority_conflict_rule(
                earlier_id, later_id, new_mods, rule_graph,
            )
            if outcome == "added":
                rule_count += 1
                if isinstance(pair_report, dict):
                    pair_report["vortexRuleStatus"] = "created_from_mo2_overwrite_evidence"
            elif outcome in {"already-represented", "already-stored", "same-target"}:
                rules_already_represented += 1
                if isinstance(pair_report, dict):
                    pair_report["vortexRuleStatus"] = "already_represented_in_vortex"
            elif outcome == "opposite-priority-edge":
                existing_rule_cycles += 1
                if isinstance(pair_report, dict):
                    pair_report["vortexRuleStatus"] = "blocked_by_retained_external_vortex_rule"
                logger.warning(
                    "MO2 overwrite evidence conflicts with a retained external Vortex target rule; the conflicting relationship was not forced: lower_priority=%s higher_priority=%s shared_files=%s",
                    earlier_id, later_id,
                    len(pair_report.get("sharedFiles", [])) if isinstance(pair_report, dict) else 0,
                )
            else:
                unrepresented_conflicts += 1
                if isinstance(pair_report, dict):
                    pair_report["vortexRuleStatus"] = "unrepresented_target_pair"
            continue

        # Preserve the previous non-MO2-source behavior. This branch is not
        # used for the requested MO2 -> Vortex ordering transfer.
        if graph_has_path(rule_graph, earlier_id, later_id):
            rules_already_represented += 1
            continue
        if graph_has_path(rule_graph, later_id, earlier_id):
            existing_rule_cycles += 1
            logger.warning(
                "Conflict priority could not be added because existing Vortex rules impose the opposite/transitive order: winner=%s loser=%s; preserving existing Vortex rules",
                earlier_id, later_id,
            )
            continue
        if earlier_id in new_mods:
            target_record = new_mods[earlier_id]
            target_record.setdefault("rules", [])
            rule = {"type": "after", "reference": {"id": later_id}}
        elif later_id in new_mods:
            target_record = new_mods[later_id]
            target_record.setdefault("rules", [])
            rule = {"type": "before", "reference": {"id": earlier_id}}
        else:
            unrepresented_conflicts += 1
            continue
        if rule not in target_record["rules"]:
            target_record["rules"].append(rule)
            rule_count += 1
            rule_graph.setdefault(earlier_id, set()).add(later_id)
            rule_graph.setdefault(later_id, set())
    if source_manager == "mo2":
        logger.info(
            "MO2 file-conflict rule selection: enabled=%s; conflict_pairs=%d; direct_rules_created=%d. "
            "Native Nexus and plugin-master requires remain governed by the separate Dependencies selection.",
            bool(include_mo2_file_conflict_rules), len(conflict_pairs), rule_count,
        )
        outgoing_rule_counts = [
            len(value.get("rules", []))
            for value in new_mods.values()
            if isinstance(value, dict) and isinstance(value.get("rules"), list)
        ]
        total_outgoing_rules = sum(outgoing_rule_counts)
        max_outgoing_rules = max(outgoing_rule_counts, default=0)
        logger.info(
            "MO2 -> Vortex direct file-conflict rules: conflict_pair_candidates=%d direct_rules_created=%d already_represented_directly=%d blocked_by_opposite_rule_paths=%d total_rule_entries_in_written_mod_records=%d max_rules_on_one_mod=%d",
            len(conflict_pairs), rule_count, rules_already_represented, existing_rule_cycles,
            total_outgoing_rules, max_outgoing_rules,
        )
    if existing_rule_cycles:
        if source_manager == "mo2":
            logger.warning(
                "Skipped %d MO2 overwrite-derived ordering edge(s) because retained target Vortex rules impose the opposite/transitive order",
                existing_rule_cycles,
            )
        else:
            logger.warning(
                "Skipped %d Vortex file-winner inference(s) because preserved target Vortex before/after rule paths impose the opposite order",
                existing_rule_cycles,
            )
    if inactive_profile_conflicts:
        logger.info(
            "Skipped %d %s file-conflict pair(s) because at least one endpoint is not active in the prepared target profile",
            inactive_profile_conflicts, "MO2 overwrite-derived" if source_manager == "mo2" else "Vortex source file-winner",
        )
    if unrepresented_conflicts:
        logger.warning(
            "Could not encode %d %s conflict pair(s) because both destination mods already exist in Vortex; their global rules were left unchanged to avoid changing other profiles",
            unrepresented_conflicts, "MO2" if source_manager == "mo2" else "Vortex source",
        )
    for value in new_mods.values():
        if value.get("rules"):
            value["rules"] = sorted(value["rules"], key=lambda item: (item.get("type", ""), item.get("reference", {}).get("id", "")))
    if source_manager == "mo2":
        _refresh_mo2_overwrite_analysis_statuses(mo2_overwrite_analysis)

    persistent_patch: dict[str, Any] = {
        "mods": {game_id: new_mods},
        "profiles": {profile_id: profile_record},
    }
    download_rows_patch = {**updated_downloads, **new_downloads}
    if download_rows_patch:
        persistent_patch["downloads"] = {"files": download_rows_patch}
    if new_categories:
        persistent_patch["categories"] = {game_id: new_categories}
    patch = {"persistent": persistent_patch}
    if not defer_profile_activation:
        patch["settings"] = {
            "profiles": {
                "activeProfileId": profile_id,
                "lastActiveProfile": {game_id: profile_id},
            },
            "gameMode": {"current": game_id},
        }
    else:
        logger.info(
            "Deferring Vortex profile activation to the user: profile database records and profile files are prepared, "
            "but activeProfileId/lastActiveProfile/gameMode are left untouched. The user must select the imported "
            "profile in Vortex and run Deploy Mods."
        )
    dependency_expectations: dict[str, list[Any]] = {}
    dependency_known_mods = 0
    dependency_known_entries = 0
    dependency_unverified_mods = 0
    for source_ref, target_key in mod_id_by_ref.items():
        source_record = records_by_ref.get(str(source_ref))
        if not isinstance(source_record, dict):
            continue
        dependency_payload = _known_dependencies_for_transfer(source_record, transfer_selection)
        if dependency_payload is None:
            if transfer_selection.get("dependencies", True):
                dependency_unverified_mods += 1
            continue
        dependency_expectations[str(target_key)] = deepcopy(dependency_payload)
        dependency_known_mods += 1
        dependency_known_entries += len(dependency_payload)
    logger.info(
        "Companion dependency metadata prepared for Vortex attributes (not native requires rules): selected=%s known_mods=%d dependency_entries=%d unverified_source_mods=%d",
        bool(transfer_selection.get("dependencies", True)), dependency_known_mods,
        dependency_known_entries, dependency_unverified_mods,
    )
    native_dependency_application = (
        dependency_resolution_report.get("nativeRuleApplication")
        if isinstance(dependency_resolution_report.get("nativeRuleApplication"), dict) else {}
    )
    logger.info(
        "Native Vortex requires/recommends rule summary: selected=%s evidence_counts=%s resolved_edges=%d created=%d already_present=%d skipped_unmapped=%d skipped_missing=%d skipped_cycle=%d",
        bool(transfer_selection.get("requires_recommends", False)),
        dependency_resolution_report.get("counts", {}),
        native_dependency_application.get("edgesResolved", 0),
        native_dependency_application.get("rulesCreated", 0),
        native_dependency_application.get("rulesAlreadyPresent", 0),
        native_dependency_application.get("rulesSkippedUnmapped", 0),
        native_dependency_application.get("rulesSkippedMissingRecord", 0),
        native_dependency_application.get("rulesSkippedCycle", 0),
    )
    if source_manager == "mo2":
        source_plugin_settings = source_profile.get("settings") if isinstance(source_profile.get("settings"), dict) else {}
        plugin_state_diagnostics = _plugin_file_diagnostics(
            source_plugin_settings.get("pluginsTxt"), source_profile.get("pluginOrder"),
        )
        if not plugin_state_diagnostics["pluginsTxtPresent"]:
            logger.warning(
                "The MO2 export contains no plugins.txt activation list. Vortex plugin enablement cannot be reconstructed from loadorder.txt alone."
            )
        if plugin_state_diagnostics["pluginsTxtEnabledPlugins"] and not plugin_state_diagnostics["loadOrderEntries"]:
            logger.warning(
                "MO2 plugins.txt contains %d enabled plugins, but no plugin loadorder entries were exported.",
                plugin_state_diagnostics["pluginsTxtEnabledPlugins"],
            )
        if plugin_state_diagnostics["enabledPluginsMissingFromLoadOrder"]:
            logger.warning(
                "%d enabled plugins are missing from MO2 loadorder.txt: %s",
                len(plugin_state_diagnostics["enabledPluginsMissingFromLoadOrder"]),
                ", ".join(plugin_state_diagnostics["enabledPluginsMissingFromLoadOrder"][:10]),
            )
        logger.info(
            "MO2 plugin profile data prepared: pluginsTxt_present=%s listed=%d enabled=%d loadOrder_entries=%d",
            plugin_state_diagnostics["pluginsTxtPresent"],
            plugin_state_diagnostics["pluginsTxtPluginEntries"],
            plugin_state_diagnostics["pluginsTxtEnabledPlugins"],
            plugin_state_diagnostics["loadOrderEntries"],
        )
    else:
        # Vortex source plugin state is exported as its own profile payload;
        # MO2 plugins.txt diagnostics do not apply to a Vortex-origin transfer.
        plugin_state_diagnostics = {
            "status": "not_applicable_vortex_source",
            "pluginsTxtPresent": None,
            "pluginsTxtPluginEntries": 0,
            "pluginsTxtEnabledPlugins": 0,
            "loadOrderEntries": 0,
            "enabledPluginsMissingFromLoadOrder": [],
        }
        logger.info(
            "MO2 plugins.txt validation is not applicable: Vortex source plugin order is carried in the Vortex profile payload."
        )
    if transfer_trace_sample is not None:
        trace_mod_ref = str(transfer_trace_sample.get("modRef") or "")
        trace_target_key = str(mod_id_by_ref.get(trace_mod_ref) or "")
        transfer_trace_sample["targetKey"] = trace_target_key or None
        transfer_trace_sample["profileEntryVariable"] = f"ordered_entries[{transfer_trace_sample.get('profileEntryIndex')}]"
        transfer_trace_sample["sourceRecordVariable"] = f"records_by_ref[{trace_mod_ref!r}]"
        transfer_trace_sample["mappingVariable"] = f"mod_id_by_ref[{trace_mod_ref!r}]"
        prepared_target = new_mods.get(trace_target_key) if trace_target_key else None
        if prepared_target is None and trace_target_key:
            prepared_target = existing_mods.get(trace_target_key)
        transfer_trace_sample["preparedTarget"] = _trace_record_identity(
            prepared_target, record_key=trace_target_key or None,
        ) if isinstance(prepared_target, dict) else None
    mod_mapping_table = [deepcopy(mod_mapping_by_ref[key]) for key in sorted(mod_mapping_by_ref, key=str.casefold)]
    mod_mapping_summary = {
        "sourceMods": len(mod_mapping_by_ref),
        "mappedSourceMods": sum(1 for item in mod_mapping_by_ref.values() if isinstance(item.get("target"), dict)),
        "unmappedSourceMods": sum(1 for item in mod_mapping_by_ref.values() if not isinstance(item.get("target"), dict)),
        "statusCounts": deepcopy(mapping_status_counts),
        "matchingRows": deepcopy(matching_context.rows),
        "matchingEvaluations": len(mod_mapping_by_ref),
    }
    mod_mapping_files = (
        _write_mod_mapping_files(mod_mapping_table, mod_mapping_summary, game_id, logger)
        if source_manager == "mo2" else {}
    )
    mo2_file_conflict_rule_stats = {
        "created": rule_count,
        "alreadyPresent": rules_already_represented,
        "blockedByOppositeRulePath": existing_rule_cycles,
        "notInTargetProfile": inactive_profile_conflicts,
        "unrepresented": unrepresented_conflicts,
    }
    dependency_source_audit = (
        _build_dependency_source_audit(
            dependency_resolution_report, mo2_overwrite_analysis,
            dependencies_selected=bool(transfer_selection.get("dependencies", True)),
            mo2_file_conflict_rules_enabled=bool(include_mo2_file_conflict_rules),
            file_conflict_rule_stats=mo2_file_conflict_rule_stats,
        )
        if source_manager == "mo2" else {}
    )
    dependency_source_files = (
        _write_dependency_source_audit_files(dependency_source_audit, logger)
        if dependency_source_audit else {}
    )
    dependency_reconciliation_files = (
        _write_dependency_reconciliation_artifact(
            records_by_ref, ordered_entries, mod_id_by_ref, dependency_resolution_report,
            manifest, game_id, logger, source_audit=dependency_source_audit,
            archive_file_mappings=archive_file_mappings,
        )
        if source_manager == "mo2" and transfer_selection.get("dependencies", True) else {}
    )
    report = {
        **copy_stats,
        "transferTraceSample": deepcopy(transfer_trace_sample),
        "pluginState": plugin_state_diagnostics,
        "modFilesIncluded": bool(include_mod_files),
        "duplicateModCheck": {
            "criteria": deepcopy(matching_context.rows),
            "sourceDuplicatesSkipped": sum(1 for item in preflight_matches_by_ref.values() if item.get("sourceDuplicateRefs")),
            "targetAmbiguitiesSkipped": sum(1 for item in preflight_matches_by_ref.values() if item.get("ambiguous")),
            "sourceTargetCollisionsSkipped": sum(1 for item in preflight_matches_by_ref.values() if item.get("sourceCollisionRefs")),
            "policy": "configured Mod Matching only; no Nexus-ID-based deduplication or consolidation",
        },
        "duplicateModCleanup": {
            "removedModKeys": [],
            "deletePrefixes": [],
            "patch": {},
            "removedCount": 0,
            "stagingFoldersRetained": True,
            "policy": "disabled; configured Mod Matching is the only destination identity decision",
        },
        "profileId": profile_id,
        "profileName": target_profile_name,
        "overwroteExistingProfile": bool(existing_profile_id),
        "gameId": game_id,
        "modsInProfile": len(mod_state),
        "categoriesCreated": len(new_categories),
        "categoriesReused": len(reused_categories),
        "sourceActiveMods": sum(1 for entry in ordered_entries if entry.get("enabled") is True),
        "sourceDisabledMods": sum(1 for entry in ordered_entries if entry.get("enabled") is False),
        "sourceProfileMembers": len(ordered_entries),
        "modsSkipped": max(0, len(profile_entries) - len(ordered_entries)),
        "conflictRulesCreated": rule_count,
        "preservedVortexRulesAdded": preserved_vortex_rules_added,
        "preservedVortexRulesSkipped": preserved_vortex_rules_skipped,
        "vortexRuleRebuildDiagnostics": deepcopy(rule_rebuild_diagnostics),
        "mo2OverwriteRulesSkippedByRuleConflict": existing_rule_cycles,
        "preservedVortexRulesSkippedByMo2OverwriteEvidence": sum(
            1 for item in mo2_overwrite_rule_conflicts
            if item.get("resolution") in {
                "historical_rule_skipped_mo2_file_evidence_used",
                "historical_rule_skipped_mo2_overwrite_chain_used",
            }
        ),
        "mo2OverwriteAnalysis": deepcopy(mo2_overwrite_analysis),
        "mo2OverwriteRuleConflicts": deepcopy(mo2_overwrite_rule_conflicts),
        "mo2OverwriteRulePairCandidates": len(conflict_pairs) if source_manager == "mo2" else 0,
        "mo2OverwriteRuleGraphTotalEntries": sum(
            len(value.get("rules", []))
            for value in new_mods.values()
            if isinstance(value, dict) and isinstance(value.get("rules"), list)
        ) if source_manager == "mo2" else 0,
        "mo2OverwriteRuleGraphMaxEntriesPerMod": max((
            len(value.get("rules", []))
            for value in new_mods.values()
            if isinstance(value, dict) and isinstance(value.get("rules"), list)
        ), default=0) if source_manager == "mo2" else 0,
        "mo2FileConflictRulesEnabled": bool(include_mo2_file_conflict_rules) if source_manager == "mo2" else False,
        "mo2OverwriteRulesCreated": sum(
            1 for item in mo2_overwrite_analysis.get("pairs", [])
            if item.get("vortexRuleStatus") == "created_from_mo2_overwrite_evidence"
        ) if source_manager == "mo2" else 0,
        "mo2OverwriteRulesAlreadyRepresented": sum(
            1 for item in mo2_overwrite_analysis.get("pairs", [])
            if item.get("vortexRuleStatus") == "already_represented_in_vortex"
        ) if source_manager == "mo2" else 0,
        "dependencyResolution": deepcopy(dependency_resolution_report),
        "archiveDownloadRowsCreated": len(new_downloads),
        "archiveDownloadRowsQueued": archive_placeholders_created,
        "archiveDownloadRowsInvalid": invalid_existing_archive_rows,
        "archiveDownloadRowsUpdated": len(updated_downloads),
        "archiveLinksCreated": archive_links_created,
        "archiveLinksReused": archive_links_reused,
        "archiveFilesCopied": archive_files_copied,
        "archiveFilesReused": archive_files_reused,
        "archiveFilesMissingOrUnverified": archive_files_missing,
        "archiveFileMappings": deepcopy(archive_file_mappings),
        "vortexDownloadDirectory": str(vortex_download_root) if vortex_download_root else None,
        "conflictRulesAlreadyRepresented": rules_already_represented,
        "conflictRulesSkippedExistingCycle": existing_rule_cycles,
        "modRulesIncluded": bool(include_mod_rules),
        "unrepresentedConflictPairs": unrepresented_conflicts,
        "conflictingFilePaths": len(path_owners) - sum(1 for owners in path_owners.values() if len(set(owners)) <= 1),
        "modStorageKeyBySourceRef": mod_id_by_ref,
        "modIdBySourceRef": mod_id_by_ref,
        "modMappingTable": mod_mapping_table,
        "modMappingTableSummary": mod_mapping_summary,
        "modMappingTableFiles": mod_mapping_files,
        "dependencyReconciliationFiles": dependency_reconciliation_files,
        "dependencySourceAudit": deepcopy(dependency_source_audit),
        "dependencySourceAuditFiles": dependency_source_files,
        "profileModStateByModKey": {
            mod_id_by_ref[str(entry.get("modRef") or "")]: (entry.get("enabled") is True if transfer_mod_status else False)
            for entry in ordered_entries if str(entry.get("modRef") or "") in mod_id_by_ref
        },
        "profileEnabledTimeByModKey": {
            key: value.get("enabledTime") for key, value in mod_state.items()
            if isinstance(value, dict) and "enabledTime" in value
        },
        "profileRulesExpected": None,
        "fileOverridesByModKey": {
            str(key): deepcopy(value.get("fileOverrides", [])) for key, value in new_mods.items()
            if isinstance(value, dict)
        },
        "modRulesByModKey": {
            str(key): deepcopy(value.get("rules", [])) for key, value in new_mods.items()
            if isinstance(value, dict)
        },
        "dependenciesByModKey": deepcopy(dependency_expectations),
        "dependenciesSelected": bool(transfer_selection.get("dependencies", True)),
        "dependenciesKnownMods": dependency_known_mods,
        "dependenciesKnownEntries": dependency_known_entries,
        "dependenciesUnverifiedMods": dependency_unverified_mods,
        "downloadRowsToVerify": deepcopy(download_rows_patch),
        "archiveIdByModKey": {
            str(key): str(value.get("archiveId")) for key, value in new_mods.items()
            if isinstance(value, dict) and value.get("archiveId")
        },
        "modMetadataByModKey": {
            str(key): {field: deepcopy(value.get("attributes", {}).get(field))
                       for field in ("name", "modName", "customFileName", "logicalFileName",
                                     "fileName", "fileMD5", "fileSize", "modId", "fileId",
                                     "newestFileId", "version", "author", "description",
                                     "source", "homepage", "url", "category", "enableallplugins", "installerChoices",
                                     "dependencies", "requirements", "modDependencies", "modRequirements",
                                     "requiredMods", "required", "recommendedMods", "recommended",
                                     "suggestedMods", "suggestedDependencies", "optionalMods",
                                     "optionalDependencies", "optional", "incompatibleMods", "conflictingMods",
                                     "incompatible", "conflicts", "fileDependencies", "fileRequirements",
                                     "fileDependencyRequirements", "versionDependencies", "dlcDependencies",
                                     "dependencyDefinitions", "dlcDependencyDefinitions",
                                     "mvtbVortexDependencyMetadata", "mvtbNexusFileRequirements",
                                     "mvtbNexusModPageRequirements")
                       if isinstance(value.get("attributes"), dict)
                       and field in value.get("attributes", {})}
            for key, value in new_mods.items() if isinstance(value, dict)
        },
        "modDownloadPages": _build_mod_download_page_entries(
            ordered_entries, records_by_ref, mod_id_by_ref, manifest,
        ),
        "targetFileMaterializationBySourceRef": deepcopy(target_file_materialization_by_ref),
        "stageTemporaryFolders": [str(path) for path in stage_folders],
        "stageDestinationByTemporary": stage_destinations,
        "stageReplaceExistingByTemporary": stage_replacements,
        "bundleSourceProfile": str(source_profile.get("name") or ""),
        "pluginOrder": list(source_profile.get("pluginOrder") or []),
        "pluginSettings": dict(source_profile.get("settings") or {}) if isinstance(source_profile.get("settings"), dict) else {},
        "profileData": {
            "localSaves": local_saves,
            "localSettings": local_game_settings,
            "localLootRules": local_loot_rules,
            "saveFiles": list(profile_data_meta.get("saveFiles") or []),
            "gameSettingsFiles": list(profile_data_meta.get("gameSettingsFiles") or []),
        },
    }
    if not include_mod_files:
        logger.info(
            "Metadata-only Vortex transfer: reused=%d skipped_missing_target=%d; no mod files were copied or linked",
            copy_stats["modsReused"], copy_stats["modsSkippedNoFileTransfer"],
        )
    else:
        logger.info(
            "Vortex mod-file transfer: new=%d reused=%d files_linked=%d files_copied=%d bytes=%d",
            copy_stats["modsCreated"], copy_stats["modsReused"], copy_stats["filesLinked"],
            copy_stats["filesCopied"], copy_stats["bytesStaged"],
        )
    logger.info(
        "Vortex preparation performance: file_inventory_scans=%d cache_hits=%d scan_time=%.3fs staging_copy_or_link_time=%.3fs staged_files=%d copied=%d linked=%d",
        file_inventory_scans, file_inventory_cache_hits, file_inventory_scan_seconds,
        staging_copy_seconds, copy_stats["filesCopied"] + copy_stats["filesLinked"],
        copy_stats["filesCopied"], copy_stats["filesLinked"],
    )
    return patch, report, stage_folders, new_mods

def _commit_staged_mod_folders(
    temporary_folders: list[Path], report: dict[str, Any], staging_root: Path,
    backup_root: Path, logger: logging.Logger,
) -> tuple[list[Path], list[tuple[Path, Path]]]:
    """Commit staged folders, backing up matched Vortex versions before replacement.

    Existing Vortex mod identities are unchanged. Only the staging directory at
    the already-matched installationPath is atomically swapped with the prepared
    MO2 file tree. The old directory remains in the transfer backup until the
    whole transfer succeeds or is manually cleaned up.
    """
    destinations = report.get("stageDestinationByTemporary", {})
    replace_flags = report.get("stageReplaceExistingByTemporary", {})
    created: list[Path] = []
    replaced: list[tuple[Path, Path]] = []
    staging_resolved = staging_root.resolve()
    backup_folder = backup_root / "replaced_staging_folders"
    try:
        for index, temporary in enumerate(temporary_folders):
            destination_text = destinations.get(str(temporary)) if isinstance(destinations, dict) else None
            final_folder = Path(destination_text) if destination_text else staging_root / temporary.name.rsplit("__", 1)[-1]
            resolved_final = final_folder.resolve() if final_folder.exists() else final_folder.parent.resolve() / final_folder.name
            if resolved_final == staging_resolved or staging_resolved not in resolved_final.parents:
                raise DirectVortexMigrationError(f"Prepared Vortex staging destination escapes the game staging folder: {final_folder}")
            replacing = bool(replace_flags.get(str(temporary), False)) if isinstance(replace_flags, dict) else False
            final_folder.parent.mkdir(parents=True, exist_ok=True)
            if replacing:
                if not final_folder.is_dir() or _is_reparse_or_symlink(final_folder):
                    raise DirectVortexMigrationError(
                        f"Expected existing Vortex staging folder is missing or unsafe at commit time: {final_folder}"
                    )
                backup_folder.mkdir(parents=True, exist_ok=True)
                backup_path = backup_folder / f"{index:04d}_{final_folder.name}"
                if os.path.lexists(str(backup_path)):
                    raise FileExistsError(f"Replacement backup path already exists: {backup_path}")
                os.replace(final_folder, backup_path)
                replaced.append((backup_path, final_folder))
                logger.info("Backed up previous Vortex mod files before applying the MO2 version: %s -> %s", final_folder, backup_path)
            elif os.path.lexists(str(final_folder)):
                raise FileExistsError(f"Vortex staging folder appeared during migration; refusing to overwrite: {final_folder}")
            try:
                os.replace(temporary, final_folder)
                created.append(final_folder)
            except Exception:
                if replacing and replaced:
                    backup_path, original_path = replaced[-1]
                    if original_path == final_folder and backup_path.exists() and not os.path.lexists(str(original_path)):
                        os.replace(backup_path, original_path)
                        replaced.pop()
                raise
        return created, replaced
    except Exception:
        _rollback_staged_mod_folders(created, replaced, logger)
        raise


def _rollback_staged_mod_folders(
    created_folders: list[Path], replaced_folders: list[tuple[Path, Path]], logger: logging.Logger,
) -> None:
    """Remove newly committed folders and restore every previous Vortex folder."""
    for folder in reversed(created_folders):
        try:
            if folder.is_dir() and not _is_reparse_or_symlink(folder):
                shutil.rmtree(folder, ignore_errors=True)
            elif os.path.lexists(str(folder)):
                folder.unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not remove staged folder during rollback: %s", folder)
    for backup_path, original_path in reversed(replaced_folders):
        try:
            if backup_path.exists() and not os.path.lexists(str(original_path)):
                original_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(backup_path, original_path)
                logger.warning("Restored previous Vortex mod files after failed transfer: %s", original_path)
        except OSError:
            logger.exception("Could not restore replaced Vortex staging folder; backup remains at %s", backup_path)


def import_collection_mod_files_to_vortex(
    manifest: dict[str, Any], collection_entries: list[dict[str, Any]],
    user_data: str | Path, game_id: str, source_mods_root: str | Path,
    source_mods_index: list[dict[str, Any]], logger: logging.Logger, *,
    matching_rows: list[list[str]] | None = None,
    selection: dict[str, bool] | None = None,
    rollback_backup_path: str | Path | None = None,
    db_factory: Callable[..., Any] | None = None,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Install verified Collection sidecar folders as ordinary Vortex mods.

    This deliberately reuses Profile Transfer's ``_prepare_mod_entries``
    Mod Matching, metadata, staging, and LevelDB writer. The synthetic profile
    exists only during preparation; its profile record is discarded so this
    operation installs/updates mod records without creating another Vortex
    profile. The returned rollback descriptor lets the Collection worker undo
    staging changes if the subsequent native Collection write fails.
    """
    platform = platform_name or os.name
    if platform != "nt":
        raise DirectVortexMigrationError(
            "Installing Collection mod files into Vortex requires Windows and the direct Vortex LevelDB path."
        )
    if not isinstance(manifest, dict):
        raise DirectVortexMigrationError("The Collection manifest is missing or malformed.")
    if not isinstance(collection_entries, list) or not collection_entries:
        raise DirectVortexMigrationError("The Collection does not contain any selected mod entries to install.")
    if not isinstance(source_mods_index, list):
        raise DirectVortexMigrationError("The verified Collection mod-files index is missing or malformed.")

    root = resolve_vortex_user_data_folder(user_data)
    if not root.is_dir():
        raise FileNotFoundError(f"Vortex user-data folder does not exist: {root}")
    if "programdata" in str(root).casefold():
        raise DirectVortexMigrationError(
            "Vortex Shared mode is not supported by direct Collection mod import. Select a normal per-user Vortex data folder."
        )
    db_dir = root / "state.v2"
    if db_dir.is_file() or not db_dir.is_dir():
        raise DirectVortexMigrationError(
            f"The selected Vortex instance does not contain a compatible state.v2 LevelDB directory: {db_dir}"
        )

    ensure_mod_managers_closed(manager_names=("Vortex",), platform_name=platform)
    clear_stale_vortex_leveldb_lock(root, logger, platform_name=platform)
    state = load_vortex_leveldb_state(root, logger, db_factory=db_factory)
    if not isinstance(state.get("persistent"), dict) or not isinstance(state.get("settings"), dict):
        raise DirectVortexMigrationError("The Vortex database did not return valid persistent/settings data.")

    source_game = str((manifest.get("game") or {}).get("domain") or "") if isinstance(manifest.get("game"), dict) else ""
    target_game = _resolve_vortex_game_id(state, game_id, source_game)
    settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    game_mode = settings.get("gameMode") if isinstance(settings.get("gameMode"), dict) else {}
    discovered = game_mode.get("discovered") if isinstance(game_mode.get("discovered"), dict) else {}
    game_entry = discovered.get(target_game) if isinstance(discovered.get(target_game), dict) else {}
    staging_root = _resolve_staging_folder(state, root, target_game)
    executable = discover_vortex_executable()
    staging_root = _validate_staging_folder_outside_vortex_installation(
        staging_root, executable, logger, game_directory=game_entry.get("path"),
        vortex_user_data=root,
    )

    sidecar_root = Path(source_mods_root).expanduser().resolve()
    if not sidecar_root.is_dir() or _is_reparse_or_symlink(sidecar_root):
        raise DirectVortexMigrationError(f"The extracted Collection mod-files root is missing or unsafe: {sidecar_root}")
    try:
        sidecar_root.relative_to(staging_root.resolve())
    except ValueError:
        pass
    else:
        raise DirectVortexMigrationError("The extracted Collection source folders overlap the Vortex staging destination.")
    try:
        staging_root.resolve().relative_to(sidecar_root)
    except ValueError:
        pass
    else:
        raise DirectVortexMigrationError("The Vortex staging destination overlaps the extracted Collection source folders.")

    # The Collection payload is extracted beside the selected Vortex instance
    # (rather than in the OS temp directory) so it normally shares a volume
    # with Vortex staging. Use Profile Transfer's hard-link path when the
    # filesystem confirms that this is safe; _copy_or_link_mod transparently
    # copies on filesystems/permissions where an individual hard link fails.
    use_staging_hardlinks = _paths_share_filesystem(sidecar_root, staging_root)
    logger.info(
        "Collections -> Vortex staging materialization strategy: mode=%s same_filesystem=%s source_device=%s destination_device=%s",
        "hardlink_with_copy_fallback" if use_staging_hardlinks else "copy",
        use_staging_hardlinks,
        _filesystem_device_for_path(sidecar_root),
        _filesystem_device_for_path(staging_root),
    )

    records = manifest.get("mods") if isinstance(manifest.get("mods"), list) else []
    records_by_ref = {
        str(item.get("id")): item for item in records
        if isinstance(item, dict) and item.get("id") not in (None, "")
    }
    selected_entries: list[dict[str, Any]] = []
    selected_refs: set[str] = set()
    for raw_entry in collection_entries:
        if not isinstance(raw_entry, dict):
            continue
        source_ref = str(raw_entry.get("modRef") or "").strip()
        if not source_ref:
            raise DirectVortexMigrationError("A selected Collection member has no source mod reference.")
        if source_ref in selected_refs:
            raise DirectVortexMigrationError(f"The Collection contains a duplicate selected mod reference: {source_ref}")
        if source_ref not in records_by_ref:
            raise DirectVortexMigrationError(f"The Collection references a mod record that is missing from its manifest: {source_ref}")
        selected_refs.add(source_ref)
        entry = deepcopy(raw_entry)
        # Every Collection member is part of the native Collection payload,
        # including recommended/optional entries. Enabled here means selected
        # for import preparation only; no Vortex profile state is committed.
        entry["enabled"] = True
        selected_entries.append(entry)
    if not selected_entries:
        raise DirectVortexMigrationError("The Collection has no valid selected mod members to install.")

    source_folder_overrides: dict[str, Path] = {}
    seen_sidecar_refs: set[str] = set()
    seen_sidecar_folders: set[str] = set()
    from .bundle import _safe_member_name
    for item in source_mods_index:
        if not isinstance(item, dict):
            raise DirectVortexMigrationError("The verified Collection mod-files index contains a malformed entry.")
        source_ref = str(item.get("id") or "").strip()
        folder_name = str(item.get("folder") or "").replace("\\", "/").strip("/")
        if not source_ref or not folder_name:
            raise DirectVortexMigrationError("The verified Collection mod-files index contains an entry without an ID or folder.")
        if source_ref in seen_sidecar_refs:
            raise DirectVortexMigrationError(f"The verified Collection mod-files index repeats source mod {source_ref!r}.")
        if source_ref not in records_by_ref:
            raise DirectVortexMigrationError(f"The verified Collection mod-files index references an unknown mod: {source_ref!r}")
        safe_folder = _safe_member_name(folder_name)
        if safe_folder != folder_name:
            raise DirectVortexMigrationError(f"The verified Collection mod-files index contains an unsafe folder: {folder_name!r}")
        folder_key = safe_folder.casefold()
        if folder_key in seen_sidecar_folders:
            raise DirectVortexMigrationError(f"The verified Collection mod-files index assigns a folder more than once: {safe_folder!r}")
        seen_sidecar_refs.add(source_ref)
        seen_sidecar_folders.add(folder_key)
        source_folder_overrides[source_ref] = sidecar_root.joinpath(*safe_folder.split("/"))

    missing_sidecar = sorted(selected_refs - set(source_folder_overrides), key=str.casefold)
    if missing_sidecar:
        logger.info(
            "Collection members without extracted sidecar folders will be reused/skipped when the strict Mod Matching preflight shows that source files are not needed; any member that actually requires files will fail safely before staging: refs=%s",
            missing_sidecar[:20],
        )

    prepared_manifest = deepcopy(manifest)
    prepared_profiles = prepared_manifest.get("profiles")
    if not isinstance(prepared_profiles, list) or not prepared_profiles or not isinstance(prepared_profiles[0], dict):
        raise DirectVortexMigrationError("The Collection manifest does not contain a usable profile/member list.")
    prepared_profiles[0]["mods"] = selected_entries
    prepared_profiles[0]["name"] = f"__MVTB Collection Mod Import {uuid.uuid4().hex[:12]}"
    extension_root = prepared_manifest.get("extensions")
    if not isinstance(extension_root, dict):
        extension_root = {}
        prepared_manifest["extensions"] = extension_root
    transfer_selection = normalize_selection(selection if isinstance(selection, dict) else {})
    # The synthetic preparation profile must include every selected Collection
    # member so _prepare_mod_entries can resolve every member to a Vortex key.
    transfer_selection["profile_membership"] = True
    extension_root["transferSelection"] = transfer_selection

    backup_path = Path(rollback_backup_path).expanduser().resolve() if rollback_backup_path else None
    if backup_path is None or not backup_path.is_file():
        raise FileNotFoundError("A verified pre-import Vortex rollback backup is required before installing Collection mod files.")
    staging_backup_root = backup_path.parent / f"{backup_path.stem}_Collection_Mod_Staging"
    suffix = 1
    while os.path.lexists(str(staging_backup_root)):
        staging_backup_root = backup_path.parent / f"{backup_path.stem}_Collection_Mod_Staging_{suffix:02d}"
        suffix += 1
    staging_backup_root.mkdir(parents=True, exist_ok=False)

    temporary_folders: list[Path] = []
    created_folders: list[Path] = []
    replaced_folders: list[tuple[Path, Path]] = []
    database_write_attempted = False
    try:
        if cancel_check is not None:
            cancel_check()
        logger.info(
            "Collections -> Vortex mod-file import: selected_members=%d sidecar_mod_folders=%d; using Profile Transfer Mod Matching/staging and ordinary persistent.mods registration",
            len(selected_entries), len(source_folder_overrides),
        )
        patch, report, temporary_folders, _new_mods = _prepare_mod_entries(
            prepared_manifest, sidecar_root.parent, state, target_game, staging_root,
            str(prepared_profiles[0]["name"]), use_staging_hardlinks, logger,
            include_mod_rules=bool(transfer_selection.get("mod_rules", True)),
            include_mod_files=True,
            progress_callback=progress_callback,
            defer_profile_activation=True,
            source_mods_root_override=sidecar_root,
            matching_rows=matching_rows,
            target_user_data_root=root,
            # A Collection .mods.zip sidecar contains installed mod folders,
            # not the original download archives. Do not probe a manager path
            # belonging to the temporary extraction directory.
            source_archives_omitted_from_package=True,
            cancel_check=cancel_check,
            source_folder_overrides_by_ref=source_folder_overrides,
        )
        mappings = report.get("modIdBySourceRef") if isinstance(report.get("modIdBySourceRef"), dict) else {}
        unmapped = sorted(selected_refs - {str(key) for key in mappings}, key=str.casefold)
        if unmapped:
            table = report.get("modMappingTable") if isinstance(report.get("modMappingTable"), list) else []
            status_by_ref = {
                str(item.get("sourceRef")): str(item.get("status") or "unmapped")
                for item in table if isinstance(item, dict)
            }
            details = ", ".join(f"{ref} ({status_by_ref.get(ref, 'unmapped')})" for ref in unmapped[:12])
            raise DirectVortexMigrationError(
                "Profile Transfer Mod Matching could not resolve every selected Collection member to one installed Vortex mod. "
                "No native Collection was created. Unresolved members: " + details
            )
        if any(not str(mappings.get(ref) or "").strip() for ref in selected_refs):
            raise DirectVortexMigrationError("Profile Transfer returned an empty Vortex mod ID for a selected Collection member.")

        persistent_patch = patch.get("persistent") if isinstance(patch.get("persistent"), dict) else {}
        mods_patch = persistent_patch.get("mods") if isinstance(persistent_patch.get("mods"), dict) else {}
        target_mod_patch = mods_patch.get(target_game) if isinstance(mods_patch.get(target_game), dict) else {}
        missing_patch_keys = sorted({str(mappings[ref]) for ref in selected_refs} - set(target_mod_patch), key=str.casefold)
        if missing_patch_keys:
            raise DirectVortexMigrationError(
                "Profile Transfer resolved Collection members but did not prepare their Vortex mod records: "
                + ", ".join(missing_patch_keys[:12])
            )

        # Do not publish the synthetic profile: only normal Vortex mod records,
        # associated download rows, and selected categories are committed.
        filtered_persistent: dict[str, Any] = {"mods": {target_game: target_mod_patch}}
        for optional_key in ("downloads", "categories"):
            if optional_key in persistent_patch:
                filtered_persistent[optional_key] = persistent_patch[optional_key]
        filtered_patch = {"persistent": filtered_persistent}

        if cancel_check is not None:
            cancel_check()
        created_folders, replaced_folders = _commit_staged_mod_folders(
            temporary_folders, report, staging_root, staging_backup_root, logger,
        )
        temporary_folders = []
        if cancel_check is not None:
            cancel_check()
        ensure_mod_managers_closed(manager_names=("Vortex",), platform_name=platform)
        clear_stale_vortex_leveldb_lock(root, logger, platform_name=platform)
        # The LevelDB write may partially commit before an exception is raised.
        # From this point onward, every failure must restore the pre-import
        # metadata snapshot before any committed staging folders are removed.
        database_write_attempted = True
        row_count = write_vortex_leveldb_patch(root, filtered_patch, logger, db_factory=db_factory)
        verified_state = load_vortex_leveldb_state(root, logger, db_factory=db_factory)
        verified_persistent = verified_state.get("persistent", {}) if isinstance(verified_state.get("persistent"), dict) else {}
        installed_mods = (
            verified_persistent.get("mods", {}).get(target_game, {})
            if isinstance(verified_persistent.get("mods"), dict) else {}
        )
        expected_download_rows = report.get("downloadRowsToVerify", {}) if isinstance(report.get("downloadRowsToVerify"), dict) else {}
        actual_download_rows = (
            verified_persistent.get("downloads", {}).get("files", {})
            if isinstance(verified_persistent.get("downloads"), dict)
            and isinstance(verified_persistent.get("downloads", {}).get("files"), dict) else {}
        )
        download_row_mismatches: list[str] = []
        for archive_id, expected_row in expected_download_rows.items():
            actual_row = actual_download_rows.get(str(archive_id))
            if not isinstance(expected_row, dict) or not isinstance(actual_row, dict):
                download_row_mismatches.append(str(archive_id))
                continue
            for field, expected_value in expected_row.items():
                if not _vortex_expected_value_matches(expected_value, actual_row.get(field)):
                    download_row_mismatches.append(f"{archive_id}:{field}")
        if download_row_mismatches:
            raise DirectVortexMigrationError(
                "Vortex LevelDB read-back could not verify the imported Collection download metadata: "
                + ", ".join(download_row_mismatches[:20])
            )
        missing_verified = sorted(
            {str(mappings[ref]) for ref in selected_refs} - set(installed_mods if isinstance(installed_mods, dict) else {}),
            key=str.casefold,
        )
        if missing_verified:
            raise DirectVortexMigrationError(
                "Vortex LevelDB read-back could not verify the imported Collection mod records: "
                + ", ".join(missing_verified[:12])
            )
        # Verify the actual destination folder for every mapped member, not only
        # members whose files were copied in this run. Profile Transfer can
        # legitimately reuse a mod that was already installed; its registration
        # must still resolve to a safe, existing Vortex staging folder before the
        # Collection is allowed to reference it.
        for ref in sorted(selected_refs, key=str.casefold):
            mod_key = str(mappings[ref])
            mod_record = installed_mods.get(mod_key) if isinstance(installed_mods, dict) else None
            if not isinstance(mod_record, dict):
                raise DirectVortexMigrationError(
                    f"Vortex did not return a valid installed mod record for Collection member {ref!r}."
                )
            install_path = str(mod_record.get("installationPath") or mod_key).strip()
            relative_install = Path(install_path)
            if relative_install.is_absolute() or ".." in relative_install.parts or not relative_install.parts:
                raise DirectVortexMigrationError(
                    f"Vortex returned an unsafe installationPath for Collection member {ref!r}: {install_path!r}"
                )
            destination_folder = staging_root / relative_install
            current = destination_folder
            staging_resolved = staging_root.resolve()
            while current != staging_root and current != current.parent:
                if _is_reparse_or_symlink(current):
                    raise DirectVortexMigrationError(
                        f"The Vortex staging folder for Collection member {ref!r} contains a reparse point or symbolic link: {current}"
                    )
                current = current.parent
            try:
                resolved_destination = destination_folder.resolve(strict=True)
                resolved_destination.relative_to(staging_resolved)
                if resolved_destination == staging_resolved:
                    raise ValueError("a mod installation path cannot be the staging root itself")
            except (OSError, RuntimeError, ValueError) as exc:
                raise DirectVortexMigrationError(
                    f"The Vortex staging folder for Collection member {ref!r} is missing or escapes the configured staging root: {destination_folder}"
                ) from exc
            if not resolved_destination.is_dir():
                raise DirectVortexMigrationError(
                    f"The Vortex staging folder for Collection member {ref!r} is not a directory: {destination_folder}"
                )
        for ref, details in (report.get("targetFileMaterializationBySourceRef") or {}).items():
            if not isinstance(details, dict):
                continue
            folder_text = details.get("targetModFolder")
            if not folder_text:
                continue
            folder = Path(str(folder_text))
            try:
                folder.resolve().relative_to(staging_root.resolve())
            except (OSError, RuntimeError, ValueError) as exc:
                raise DirectVortexMigrationError(
                    f"The imported Vortex staging directory for {ref} escaped the configured staging root: {folder}"
                ) from exc
            if not folder.is_dir() or _is_reparse_or_symlink(folder):
                raise DirectVortexMigrationError(
                    f"The imported Vortex staging directory could not be verified after transfer: {folder}"
                )

        queued_archive_rows = int(report.get("archiveDownloadRowsQueued", 0) or 0)
        invalid_archive_rows = int(report.get("archiveDownloadRowsInvalid", 0) or 0)
        missing_archives = int(report.get("archiveFilesMissingOrUnverified", 0) or 0)
        if queued_archive_rows:
            logger.warning(
                "Collections -> Vortex created %d queued download placeholder(s) because original archive bytes were not included or were unavailable; Collection membership remains registered.",
                queued_archive_rows,
            )
        if invalid_archive_rows:
            logger.warning(
                "Collections -> Vortex found %d incomplete/invalid existing Vortex download row(s); each is detailed in the archive mapping report and was repaired or replaced without deleting the old row.",
                invalid_archive_rows,
            )
        logger.info(
            "Collections -> Vortex mod-file import verified using Profile Transfer: created=%d reused=%d updated=%d files_copied=%d files_linked=%d bytes=%d LevelDB_rows=%d mappings=%d queued_archive_rows=%d invalid_archive_rows=%d missing_archives=%d",
            int(report.get("modsCreated", 0) or 0), int(report.get("modsReused", 0) or 0),
            int(report.get("modsUpdated", 0) or 0), int(report.get("filesCopied", 0) or 0),
            int(report.get("filesLinked", 0) or 0), int(report.get("bytesStaged", 0) or 0),
            row_count, len(mappings), queued_archive_rows, invalid_archive_rows, missing_archives,
        )
        # No previous Vortex staging folders were replaced: remove the empty
        # sidecar backup directory to avoid leaving empty per-import artifacts.
        if not replaced_folders:
            staging_backup_root.rmdir()
            backup_root_text = None
        else:
            backup_root_text = str(staging_backup_root)
        return {
            "gameId": target_game,
            "modIdBySourceRef": {str(key): str(value) for key, value in mappings.items()},
            "selectedMembers": len(selected_refs),
            "modsCreated": int(report.get("modsCreated", 0) or 0),
            "modsReused": int(report.get("modsReused", 0) or 0),
            "modsUpdated": int(report.get("modsUpdated", 0) or 0),
            "filesCopied": int(report.get("filesCopied", 0) or 0),
            "filesLinked": int(report.get("filesLinked", 0) or 0),
            "bytesStaged": int(report.get("bytesStaged", 0) or 0),
            "modMatchingRows": deepcopy(report.get("modMappingTableSummary", {}).get("matchingRows", [])),
            "archiveDownloadRowsCreated": int(report.get("archiveDownloadRowsCreated", 0) or 0),
            "archiveDownloadRowsQueued": queued_archive_rows,
            "archiveDownloadRowsInvalid": invalid_archive_rows,
            "archiveDownloadRowsUpdated": int(report.get("archiveDownloadRowsUpdated", 0) or 0),
            "archiveLinksCreated": int(report.get("archiveLinksCreated", 0) or 0),
            "archiveLinksReused": int(report.get("archiveLinksReused", 0) or 0),
            "archiveFilesCopied": int(report.get("archiveFilesCopied", 0) or 0),
            "archiveFilesReused": int(report.get("archiveFilesReused", 0) or 0),
            "archiveFilesMissingOrUnverified": missing_archives,
            "archiveFileMappings": deepcopy(report.get("archiveFileMappings", {})),
            "modMappingTable": deepcopy(report.get("modMappingTable", [])),
            "modMappingTableFiles": deepcopy(report.get("modMappingTableFiles", {})),
            "createdStagingFolders": [str(path) for path in created_folders],
            "replacedStagingFolders": [[str(backup), str(original)] for backup, original in replaced_folders],
            "stagingBackupRoot": backup_root_text,
        }
    except Exception as operation_exc:
        if temporary_folders:
            for temporary in temporary_folders:
                shutil.rmtree(temporary, ignore_errors=True)
        database_restored = not database_write_attempted
        if database_write_attempted:
            try:
                if backup_path is None or not backup_path.is_file():
                    raise FileNotFoundError("The pre-import Vortex rollback backup is no longer available.")
                from .backup_manager import restore_manager_backup
                restore_manager_backup(
                    backup_path, logger, create_safety_backup=False,
                )
                database_restored = True
                if isinstance(operation_exc, OperationCancelled):
                    setattr(operation_exc, "rollback_restored", True)
                logger.warning(
                    "Restored the pre-import Vortex database snapshot after Collection mod registration failed."
                )
            except Exception:
                logger.exception(
                    "Could not restore the pre-import Vortex database snapshot. The rollback backup and committed staging data are being preserved: %s",
                    backup_path,
                )
        if database_restored:
            if created_folders or replaced_folders:
                _rollback_staged_mod_folders(created_folders, replaced_folders, logger)
            shutil.rmtree(staging_backup_root, ignore_errors=True)
        else:
            logger.error(
                "Preserved Collection staging rollback data because Vortex database rollback was not confirmed: %s",
                staging_backup_root,
            )
        raise


def rollback_collection_mod_files_from_vortex(
    result: dict[str, Any] | None, logger: logging.Logger,
) -> None:
    """Undo Collection mod staging changes when native Collection creation fails."""
    if not isinstance(result, dict):
        return
    created = [Path(str(value)) for value in result.get("createdStagingFolders", []) if str(value)]
    replaced: list[tuple[Path, Path]] = []
    for item in result.get("replacedStagingFolders", []):
        if isinstance(item, (list, tuple)) and len(item) == 2:
            replaced.append((Path(str(item[0])), Path(str(item[1]))))
    if created or replaced:
        _rollback_staged_mod_folders(created, replaced, logger)
    backup_root = result.get("stagingBackupRoot")
    if backup_root:
        shutil.rmtree(Path(str(backup_root)), ignore_errors=True)


def _replace_profile_in_profiles_map(
    profiles: Any, profile_id: str, replacement: dict[str, Any],
) -> Any:
    """Return a profiles container with one complete IProfile replaced.

    Supports Vortex's usual flat ID map and the older game-grouped map shape.
    The selected profile is replaced as a whole; unrelated profiles are retained.
    """
    wanted = str(profile_id).casefold()
    result = deepcopy(profiles) if isinstance(profiles, (dict, list)) else {}
    if isinstance(result, dict):
        # Current Vortex layout: persistent.profiles[profileId] = IProfile.
        for key, value in list(result.items()):
            value_id = str(value.get("id") or "").casefold() if isinstance(value, dict) else ""
            if str(key).casefold() == wanted or value_id == wanted:
                result[key] = deepcopy(replacement)
                return result
        # Compatibility with older game-grouped layouts:
        # persistent.profiles[gameId][profileId] = IProfile.
        for group in result.values():
            if not isinstance(group, dict) or "modState" in group:
                continue
            for key, value in list(group.items()):
                value_id = str(value.get("id") or "").casefold() if isinstance(value, dict) else ""
                if str(key).casefold() == wanted or value_id == wanted:
                    group[key] = deepcopy(replacement)
                    return result
        result[str(profile_id)] = deepcopy(replacement)
        return result
    if isinstance(result, list):
        for index, value in enumerate(result):
            if isinstance(value, dict) and str(value.get("id") or "").casefold() == wanted:
                result[index] = deepcopy(replacement)
                return result
        result.append(deepcopy(replacement))
        return result
    return {str(profile_id): deepcopy(replacement)}


def _profile_overwrite_patch(
    existing_state: dict[str, Any], incoming_patch: dict[str, Any], profile_id: str,
) -> dict[str, Any]:
    """Expand a confirmed profile overwrite into a complete profiles hive.

    Vortex --merge and the direct flattened-LevelDB writer can otherwise leave
    old modState children behind. Replacing the complete profiles hive after
    deleting its existing key range avoids stale memberships while preserving
    every other profile from the freshly-read destination state.
    """
    result = deepcopy(incoming_patch)
    incoming_persistent = result.get("persistent") if isinstance(result.get("persistent"), dict) else {}
    incoming_profiles = incoming_persistent.get("profiles") if isinstance(incoming_persistent.get("profiles"), dict) else None
    replacement = None
    if isinstance(incoming_profiles, dict):
        direct = incoming_profiles.get(profile_id)
        if isinstance(direct, dict):
            replacement = direct
        else:
            for value in incoming_profiles.values():
                if isinstance(value, dict) and str(value.get("id") or "").casefold() == str(profile_id).casefold():
                    replacement = value
                    break
    if not isinstance(replacement, dict):
        raise DirectVortexMigrationError(
            f"The new Vortex profile payload is missing the selected profile record: {profile_id}"
        )
    existing_persistent = existing_state.get("persistent") if isinstance(existing_state.get("persistent"), dict) else {}
    existing_profiles = existing_persistent.get("profiles", {})
    # Match the native profilesReducer.setProfile semantics: preserve unknown
    # top-level profile metadata while replacing fields explicitly supplied by
    # the transfer (especially the entire modState and features objects).
    existing_profile: dict[str, Any] = {}
    if isinstance(existing_profiles, dict):
        for key, value in existing_profiles.items():
            if isinstance(value, dict) and (
                str(key).casefold() == str(profile_id).casefold()
                or str(value.get("id") or "").casefold() == str(profile_id).casefold()
            ):
                existing_profile = value
                break
        if not existing_profile:
            for group in existing_profiles.values():
                if not isinstance(group, dict) or "modState" in group:
                    continue
                for key, value in group.items():
                    if isinstance(value, dict) and (
                        str(key).casefold() == str(profile_id).casefold()
                        or str(value.get("id") or "").casefold() == str(profile_id).casefold()
                    ):
                        existing_profile = value
                        break
                if existing_profile:
                    break
    elif isinstance(existing_profiles, list):
        existing_profile = next((value for value in existing_profiles if isinstance(value, dict)
                                 and str(value.get("id") or "").casefold() == str(profile_id).casefold()), {})
    merged_profile = deepcopy(existing_profile) if isinstance(existing_profile, dict) else {}
    merged_profile.update(deepcopy(replacement))
    # These are not fields of Vortex's current IProfile type. They were emitted
    # by older Bridge builds and must not survive a proper profile rewrite.
    for obsolete_key in ("game_id", "rules", "values"):
        merged_profile.pop(obsolete_key, None)
    result.setdefault("persistent", {})["profiles"] = _replace_profile_in_profiles_map(
        existing_profiles, profile_id, merged_profile,
    )
    return result


def _merge_vortex_transfer_state(
    target: dict[str, Any], incoming: dict[str, Any], *, replace_profiles: bool = False,
) -> dict[str, Any]:
    """Merge Vortex state while optionally replacing the complete profiles hive.

    Normal transfer patches retain the Bridge's established deep-merge behavior.
    A confirmed profile overwrite is special: its profiles map is complete and
    must replace the old map after the old LevelDB key range is cleared.
    """
    def merge_node(current: dict[str, Any], new: dict[str, Any], path: tuple[str, ...]) -> None:
        for key, value in new.items():
            child_path = path + (str(key),)
            if replace_profiles and child_path == ("persistent", "profiles"):
                current[key] = deepcopy(value)
                continue
            current_value = current.get(key)
            if isinstance(current_value, dict) and isinstance(value, dict):
                merge_node(current_value, value, child_path)
            else:
                current[key] = deepcopy(value)
    merge_node(target, incoming, ())
    return target


def _deep_merge_state(target: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge Vortex state dictionaries while preserving all unrelated state."""
    for key, value in incoming.items():
        current = target.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _deep_merge_state(current, value)
        else:
            target[key] = value
    return target


def _write_compact_merge_document(path: Path, document: dict[str, Any]) -> int:
    """Stream one compact Vortex --merge JSON payload to disk.

    ``json.dump`` avoids creating a second full-size serialized string in
    memory, while compact separators reduce disk I/O for large profiles.
    Whitespace is insignificant to Vortex' JSON parser.
    """
    with Path(path).open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(document, handle, ensure_ascii=False, separators=(",", ":"))
        handle.write("\n")
    return Path(path).stat().st_size


def _merge_backup_document(
    snapshot_path: Path, incoming_state: dict[str, Any], *, replace_profiles: bool = False,
) -> dict[str, Any]:
    """Preserve the backup envelope and merge changes into its actual state object."""
    with snapshot_path.open("r", encoding="utf-8-sig") as handle:
        document = json.load(handle)
    if not isinstance(document, dict):
        raise ValueError("The Vortex backup root must be a JSON object")
    for key in ("state", "applicationState", "reduxState"):
        nested = document.get(key)
        if isinstance(nested, dict) and isinstance(nested.get("persistent"), dict):
            _merge_vortex_transfer_state(nested, incoming_state, replace_profiles=replace_profiles)
            return document
    _merge_vortex_transfer_state(document, incoming_state, replace_profiles=replace_profiles)
    return document


def _decode_vortex_cli_scalar(raw: str) -> Any:
    """Parse one scalar emitted by Vortex's flattened ``--get`` output."""
    value = raw.strip()
    if not value:
        return ""
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        # Keep unquoted strings intact. Vortex normally JSON-quotes strings,
        # but older builds may print a primitive directly.
        return value


def _decode_vortex_cli_value(
    result: Any,
    requested_path: str | None = None,
    expected_child_keys: list[str] | None = None,
) -> tuple[Any, str, bool]:
    """Decode Vortex ``--get`` output (flattened key/value rows or JSON).

    Vortex commonly prints entries as ``path.to.value = <json scalar>``
    rather than returning a JSON object. Startup diagnostics may precede those
    rows, so matching flattened rows are preferred when a path is known.
    """
    stdout = str(getattr(result, "stdout", "") or "").strip()
    stdout = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", stdout)

    if requested_path:
        prefix = requested_path + "."
        expected_keys = tuple(str(item) for item in (expected_child_keys or []))
        nested: dict[str, Any] = {}
        found_rows = 0
        direct_value: Any = None
        direct_found = False

        def assign_path(parts: list[str], value: Any) -> None:
            target = nested
            for part in parts[:-1]:
                existing = target.get(part)
                if not isinstance(existing, dict):
                    existing = {}
                    target[part] = existing
                target = existing
            if parts:
                target[parts[-1]] = value

        for line in stdout.splitlines():
            if "=" not in line:
                continue
            raw_key, raw_value = line.split("=", 1)
            key = raw_key.strip()
            if key == requested_path:
                direct_value = _decode_vortex_cli_scalar(raw_value)
                direct_found = True
                found_rows += 1
                continue
            if not key.startswith(prefix):
                continue
            suffix = key[len(prefix):]
            if not suffix:
                continue

            # MO2-generated ids are dot-free. Preserve those known ids as a
            # single dictionary key for profile.modState and persistent.mods,
            # while still decoding profile metadata such as name and gameId.
            if requested_path.startswith("persistent.mods.") and expected_keys:
                matched_id = next((item for item in expected_keys
                                   if suffix == item or suffix.startswith(item + ".")), None)
                if matched_id is None:
                    continue
                tail = suffix[len(matched_id):].lstrip(".")
                parts = [matched_id] + (tail.split(".") if tail else [])
            elif (requested_path.startswith("persistent.profiles.")
                  and suffix.startswith("modState.") and expected_keys):
                mod_tail = suffix[len("modState."):]
                matched_id = next((item for item in expected_keys
                                   if mod_tail == item or mod_tail.startswith(item + ".")), None)
                if matched_id is None:
                    continue
                tail = mod_tail[len(matched_id):].lstrip(".")
                parts = ["modState", matched_id] + (tail.split(".") if tail else [])
            else:
                parts = suffix.split(".")

            assign_path(parts, _decode_vortex_cli_scalar(raw_value))
            found_rows += 1

        if nested:
            return nested, stdout, True
        if direct_found:
            return direct_value, stdout, True

    # JSON is also accepted for Vortex versions/builds that return an object
    # rather than the documented flattened ``path = value`` representation.
    candidates = [stdout]
    for opener, closer in (("{", "}"), ("[", "]")):
        first, last = stdout.find(opener), stdout.rfind(closer)
        if first >= 0 and last > first:
            candidates.append(stdout[first:last + 1])
    for candidate in candidates:
        if not candidate:
            continue
        try:
            value = json.loads(candidate)
            if isinstance(value, str):
                try:
                    nested_value = json.loads(value)
                    return nested_value, stdout, True
                except json.JSONDecodeError:
                    pass
            return value, stdout, True
        except json.JSONDecodeError:
            continue
    return None, stdout, False



def _vortex_get_command(executable: Path, target_root: Path, path: str) -> list[str]:
    """Build a Vortex --get command without a redundant default user-data flag."""
    command = [str(executable)]
    app_data = os.environ.get("APPDATA")
    default_user_data = (Path(app_data) / "Vortex") if app_data else None
    program_data = os.environ.get("PROGRAMDATA")
    shared_user_data = (Path(program_data) / "Vortex") if program_data else None
    try:
        is_shared_user_data = (
            shared_user_data is not None
            and target_root.resolve().samefile(shared_user_data.resolve())
        )
    except OSError:
        is_shared_user_data = (
            shared_user_data is not None
            and os.path.normcase(str(target_root.resolve()))
            == os.path.normcase(str(shared_user_data.resolve()))
        )
    if is_shared_user_data:
        # Vortex documents --shared as the selector for its machine-wide
        # %PROGRAMDATA% state. --user-data is reserved for custom isolated roots.
        command.append("--shared")
        command.extend(["--get", path])
        return command
    try:
        is_default_user_data = (
            default_user_data is not None
            and target_root.resolve().samefile(default_user_data.resolve())
        )
    except OSError:
        is_default_user_data = (
            default_user_data is not None
            and os.path.normcase(str(target_root.resolve()))
            == os.path.normcase(str(default_user_data.resolve()))
        )
    if not is_default_user_data:
        command.extend(["--user-data", str(target_root)])
    command.extend(["--get", path])
    return command


def inspect_vortex_deployment_manifest_structure(
    game_directory: str | Path | None,
    staging_directory: str | Path | None,
    logger: logging.Logger,
    *,
    progress_callback: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Quickly validate the deployment manifest structure without file-by-file I/O.

    This is the normal Profile Transfer check. It parses the manifest, validates
    entry/source/path shape, and checks each distinct staging source folder once.
    It deliberately does not stat up to hundreds of thousands of deployed and
    staged files. Delete & Clean continues to use the full inspector below.
    """
    started = time.monotonic()
    result: dict[str, Any] = {
        "status": "not_found", "verificationLevel": "structure_only", "path": None,
        "fileCount": 0, "sourceCount": 0, "sourceFoldersChecked": 0,
        "missingSourceFolders": [], "missingStagedFiles": None,
        "missingDeployedFiles": None, "malformedEntries": 0,
        "perFileChecks": "skipped",
    }
    if not game_directory:
        logger.info("Quick Vortex deployment manifest structure check skipped: no discovered game directory")
        if progress_callback:
            progress_callback(0, 0)
        return result

    game_root = Path(game_directory).expanduser()
    candidates = [game_root / "Data" / "vortex.deployment.json",
                  game_root / "vortex.deployment.json"]
    manifest_path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if manifest_path is None:
        logger.info("Quick Vortex deployment manifest structure check: not found; checked=%s", "; ".join(map(str, candidates)))
        if progress_callback:
            progress_callback(0, 0)
        return result
    result["path"] = str(manifest_path)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        result.update(status="invalid", error=str(exc))
        logger.warning("Quick Vortex deployment manifest structure check failed: path=%s error=%s", manifest_path, exc)
        if progress_callback:
            progress_callback(0, 0)
        return result

    if not isinstance(raw, dict):
        result.update(status="invalid", error="manifest root is not an object")
        logger.warning("Quick Vortex deployment manifest has unexpected root type: %s", type(raw).__name__)
        if progress_callback:
            progress_callback(0, 0)
        return result
    files = raw.get("files", [])
    if isinstance(files, dict):
        entries = files.values()
        file_count = len(files)
    elif isinstance(files, list):
        entries = files
        file_count = len(files)
    else:
        result.update(status="invalid", error="files field is neither an array nor an object")
        logger.warning("Quick Vortex deployment manifest has invalid files field: %s", type(files).__name__)
        if progress_callback:
            progress_callback(0, 0)
        return result

    sources: set[str] = set()
    malformed = 0
    for entry in entries:
        if not isinstance(entry, dict):
            malformed += 1
            continue
        source = entry.get("source")
        rel_path = entry.get("relPath")
        if not isinstance(source, str) or not source.strip():
            malformed += 1
            continue
        if not isinstance(rel_path, str) or not rel_path.strip():
            malformed += 1
            continue
        source_text = source.strip().replace("\\", "/")
        source_posix = PurePosixPath(source_text)
        source_windows = PureWindowsPath(source_text)
        if (source_posix.is_absolute() or source_windows.is_absolute()
                or source_windows.drive or ".." in source_posix.parts):
            malformed += 1
            continue
        relative_text = rel_path.strip().replace("\\", "/")
        relative_posix = PurePosixPath(relative_text)
        relative_windows = PureWindowsPath(relative_text)
        if (relative_posix.is_absolute() or relative_windows.is_absolute()
                or relative_windows.drive or ".." in relative_posix.parts):
            malformed += 1
            continue
        sources.add(source_text)

    missing: list[str] = []
    total_sources = len(sources)
    if progress_callback:
        try:
            progress_callback(0, total_sources)
        except OperationCancelled:
            raise
        except Exception:
            logger.debug("Quick manifest progress callback failed at start", exc_info=True)
    if staging_directory:
        staging_root = Path(staging_directory).expanduser().resolve()
        for index, source in enumerate(sorted(sources), start=1):
            source_parts = PurePosixPath(source).parts
            source_path = (staging_root.joinpath(*source_parts)).resolve()
            try:
                source_path.relative_to(staging_root)
            except (OSError, ValueError):
                missing.append(source)
            else:
                if not source_path.is_dir():
                    missing.append(source)
            if progress_callback:
                try:
                    progress_callback(index, total_sources)
                except OperationCancelled:
                    raise
                except Exception:
                    logger.debug("Quick manifest progress callback failed for source %s", source, exc_info=True)
    elif sources:
        missing.extend(sorted(sources))
        if progress_callback:
            try:
                progress_callback(total_sources, total_sources)
            except OperationCancelled:
                raise
            except Exception:
                logger.debug("Quick manifest progress callback failed at completion", exc_info=True)

    result.update(
        status="valid", fileCount=file_count, sourceCount=total_sources,
        sourceFoldersChecked=total_sources if staging_directory else 0,
        missingSourceFolders=missing, malformedEntries=malformed,
    )
    elapsed = time.monotonic() - started
    logger.info(
        "Quick Vortex deployment manifest structure check complete (read-only): path=%s "
        "file_entries=%d sources=%d source_folders_checked=%d missing_source_folders=%d "
        "malformed_entries=%d per_file_checks=skipped elapsed=%.3fs",
        manifest_path, file_count, total_sources, result["sourceFoldersChecked"],
        len(missing), malformed, elapsed,
    )
    if missing:
        logger.warning(
            "Vortex deployment manifest references missing staging source folders: %s",
            ", ".join(missing[:30]),
        )
    if malformed:
        logger.warning("Vortex deployment manifest contains %d structurally invalid file entries", malformed)
    return result


def inspect_vortex_deployment_manifest(
    game_directory: str | Path | None,
    staging_directory: str | Path | None,
    logger: logging.Logger,
) -> dict[str, Any]:
    """Read Vortex's deployment manifest without changing it.

    Vortex stores this file in the game's deployment target (for Skyrim this
    is normally Data/vortex.deployment.json). Its `files` entries identify
    the staging source that actually won each deployed file conflict.
    """
    result: dict[str, Any] = {
        "status": "not_found", "path": None, "fileCount": 0,
        "sourceCount": 0, "missingSourceFolders": [], "missingStagedFiles": 0,
        "missingStagedFileSamples": [], "missingDeployedFiles": 0,
        "missingDeployedFileSamples": [], "malformedEntries": 0,
    }
    if not game_directory:
        logger.info("Vortex deployment manifest check skipped: no discovered game directory")
        return result
    game_root = Path(game_directory).expanduser()
    candidates = [game_root / "Data" / "vortex.deployment.json",
                  game_root / "vortex.deployment.json"]
    manifest_path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if manifest_path is None:
        logger.info("Vortex deployment manifest not found: checked=%s", "; ".join(map(str, candidates)))
        return result
    result["path"] = str(manifest_path)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        result.update(status="invalid", error=str(exc))
        logger.warning("Vortex deployment manifest could not be parsed (read-only): path=%s error=%s", manifest_path, exc)
        return result
    if not isinstance(raw, dict):
        result.update(status="invalid", error="manifest root is not an object")
        logger.warning("Vortex deployment manifest has an unexpected root type: %s", type(raw).__name__)
        return result
    files = raw.get("files", [])
    if isinstance(files, dict):
        entries = list(files.values())
    elif isinstance(files, list):
        entries = files
    else:
        result.update(status="invalid", error="files field is neither an array nor an object")
        logger.warning("Vortex deployment manifest has invalid files field: %s", type(files).__name__)
        return result
    sources: set[str] = set()
    malformed = 0
    for entry in entries:
        if not isinstance(entry, dict):
            malformed += 1
            continue
        source = entry.get("source")
        if isinstance(source, str) and source.strip():
            sources.add(source.strip())
        else:
            malformed += 1
    missing: list[str] = []
    missing_staged_files: list[str] = []
    missing_deployed_files: list[str] = []
    deployment_target = game_root / "Data"
    if staging_directory:
        staging = Path(staging_directory).expanduser()
        safe_sources: dict[str, Path] = {}
        for source in sorted(sources):
            # Never resolve a manifest source outside the staging root.
            source_path = (staging / source).resolve()
            try:
                source_path.relative_to(staging.resolve())
            except (OSError, ValueError):
                missing.append(source)
                continue
            if not source_path.is_dir():
                missing.append(source)
            else:
                safe_sources[source] = source_path
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            source = entry.get("source")
            rel_path = entry.get("relPath")
            if not isinstance(rel_path, str):
                continue
            relative = Path(rel_path.replace("\\", "/"))
            if relative.is_absolute() or ".." in relative.parts:
                missing_staged_files.append(f"{source}:{rel_path} [unsafe relative path]")
                continue
            deployed_file = (deployment_target / relative).resolve()
            try:
                deployed_file.relative_to(deployment_target.resolve())
            except (OSError, ValueError):
                missing_deployed_files.append(f"{rel_path} [path escape]")
            else:
                if not deployed_file.is_file():
                    missing_deployed_files.append(rel_path)
            if isinstance(source, str) and source in safe_sources:
                staged_file = (safe_sources[source] / relative).resolve()
                try:
                    staged_file.relative_to(safe_sources[source])
                except (OSError, ValueError):
                    missing_staged_files.append(f"{source}:{rel_path} [path escape]")
                else:
                    if not staged_file.is_file():
                        missing_staged_files.append(f"{source}:{rel_path}")
    result.update(status="valid", fileCount=len(entries), sourceCount=len(sources),
                  missingSourceFolders=missing, missingStagedFiles=len(missing_staged_files),
                  missingStagedFileSamples=missing_staged_files[:50],
                  missingDeployedFiles=len(missing_deployed_files),
                  missingDeployedFileSamples=missing_deployed_files[:50], malformedEntries=malformed)
    logger.info(
        "Vortex deployment manifest inspected (read-only): path=%s files=%d sources=%d "
        "missing_source_folders=%d missing_staged_files=%d missing_deployed_files=%d malformed_entries=%d",
        manifest_path, len(entries), len(sources), len(missing), len(missing_staged_files),
        len(missing_deployed_files), malformed,
    )
    if missing:
        logger.warning("Vortex deployment manifest references missing staging folders: %s", ", ".join(missing[:30]))
    if missing_staged_files:
        logger.warning(
            "Vortex deployment manifest files are missing from the current staging sources: count=%d samples=%s",
            len(missing_staged_files), "; ".join(missing_staged_files[:20]),
        )
    if missing_deployed_files:
        logger.warning(
            "Vortex deployment manifest entries are missing from the game's deployment target: count=%d samples=%s",
            len(missing_deployed_files), "; ".join(missing_deployed_files[:20]),
        )
    if malformed:
        logger.warning("Vortex deployment manifest contains %d entries without a usable source", malformed)
    return result


def read_vortex_state_via_cli(
    target_user_data: str | Path,
    logger: logging.Logger,
    *,
    executable: str | Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Read Vortex persistent/settings state through Vortex' own CLI.

    This is required for current Vortex builds whose ``state.v2`` is a DuckDB
    file rather than the legacy LevelDB directory. The Bridge never opens that
    file with Plyvel or writes it directly; Vortex performs the actual merge.
    """
    target_root = resolve_vortex_user_data_folder(target_user_data)
    state_file = target_root / "state.v2"
    if not state_file.is_file():
        raise DirectVortexMigrationError(
            f"Vortex CLI state export was requested for a non-file database: {state_file}"
        )
    vortex_exe = discover_vortex_executable(executable)
    branches: dict[str, Any] = {}
    for branch in ("persistent", "settings", "session", "app"):
        command = _vortex_get_command(vortex_exe, target_root, branch)
        try:
            result = runner(
                command, capture_output=True, text=True, timeout=180, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            if branch in {"session", "app"}:
                logger.warning("Optional Vortex CLI branch read failed: branch=%s error=%s", branch, exc)
                continue
            raise DirectVortexMigrationError(
                f"Could not read Vortex {branch} through its CLI from {state_file}: {exc}"
            ) from exc
        return_code = int(getattr(result, "returncode", 1))
        output = "\n".join(
            part for part in (
                str(getattr(result, "stdout", "") or ""),
                str(getattr(result, "stderr", "") or ""),
            ) if part
        )
        parser_result = type("VortexCliOutput", (), {"stdout": output})()
        value, _parsed_output, parsed = _decode_vortex_cli_value(parser_result, branch)
        logger.info(
            "Vortex state.v2 CLI read: database=%s branch=%s exit=%d parsed=%s output_chars=%d",
            state_file, branch, return_code, parsed, len(output),
        )
        if return_code != 0 or not parsed:
            if branch in {"session", "app"}:
                logger.warning(
                    "Optional Vortex CLI state branch unavailable: branch=%s exit=%d parsed=%s; "
                    "continuing without runtime-only diagnostics",
                    branch, return_code, parsed,
                )
                continue
            raise DirectVortexMigrationError(
                f"Vortex could not export the {branch} state from {state_file} through --get "
                f"(exit={return_code}, parsed={parsed}). No database was changed."
            )
        if isinstance(value, dict) and isinstance(value.get(branch), dict):
            value = value[branch]
        if not isinstance(value, dict):
            if branch in {"session", "app"}:
                logger.warning("Optional Vortex CLI branch has an unexpected shape: branch=%s", branch)
                continue
            raise DirectVortexMigrationError(
                f"Vortex --get {branch} returned an unexpected value for {state_file}; expected a JSON object."
            )
        branches[branch] = value

    persistent = branches["persistent"]
    if "mods" not in persistent:
        persistent["mods"] = {}
    if "profiles" not in persistent:
        persistent["profiles"] = {}
    if not isinstance(persistent.get("mods"), dict) or not isinstance(persistent.get("profiles"), dict):
        raise DirectVortexMigrationError(
            f"Vortex --get persistent returned an invalid state structure from {state_file}."
        )
    state = {"persistent": persistent, "settings": branches["settings"]}
    for optional_branch in ("session", "app"):
        if optional_branch in branches:
            state[optional_branch] = branches[optional_branch]
    logger.info(
        "Vortex state.v2 selected for read/write: path=%s format=duckdb-file mode=Vortex CLI --get/--merge "
        "games=%d profiles=%d optional_branches=%s",
        state_file, len(persistent.get("mods", {})), len(persistent.get("profiles", {})),
        ",".join(name for name in ("session", "app") if name in branches) or "none",
    )
    return state


def _read_vortex_game_mod_records_from_leveldb(
    target_root: Path,
    game_id: str,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read one game's ``persistent.mods`` branch directly from state.v2.

    Some Vortex builds persist a complete hive/branch as one JSON LevelDB
    value. Read the mods hive root and then select the requested game so both
    flattened child rows and a single root value are handled consistently.
    """
    database_path = target_root / "state.v2"
    with VortexLevelDB(database_path, db_factory=db_factory, logger=logger) as database:
        state = database.read_prefix("persistent###mods")
        read_stats = dict(database.last_read_stats)

    persistent = state.get("persistent") if isinstance(state, dict) else None
    mods_root = persistent.get("mods") if isinstance(persistent, dict) else None
    if not isinstance(mods_root, dict):
        logger.warning(
            "Vortex state.v2 mods-hive fallback found no dictionary: requested_game=%s rows=%d",
            game_id, int(read_stats.get("row_count", 0) or 0),
        )
        return {}
    exact = mods_root.get(game_id)
    if isinstance(exact, dict):
        result = exact
    else:
        result = {}
        for key, value in mods_root.items():
            if str(key).casefold() == game_id.casefold() and isinstance(value, dict):
                result = value
                break
    logger.info(
        "Vortex state.v2 mods-hive fallback: requested_game=%s rows=%d games=%d matching_mod_records=%d",
        game_id, int(read_stats.get("row_count", 0) or 0), len(mods_root), len(result),
    )
    return result


def _read_vortex_profile_record_from_leveldb(
    target_root: Path,
    profile_id: str,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read one profile and its modState directly from state.v2 (read-only)."""
    database_path = target_root / "state.v2"
    with VortexLevelDB(database_path, db_factory=db_factory, logger=logger) as database:
        # Query the whole profiles hive rather than one profile prefix. Vortex
        # usually stores flattened child rows, but some builds may store the
        # complete profiles object as one JSON value at persistent###profiles.
        # That root row does not match persistent###profiles###{profile_id}.
        state = database.read_prefix("persistent###profiles")
        read_stats = dict(database.last_read_stats)
    persistent = state.get("persistent") if isinstance(state, dict) else None
    profiles = persistent.get("profiles") if isinstance(persistent, dict) else None
    profile: dict[str, Any] = {}
    if isinstance(profiles, dict):
        candidate = profiles.get(profile_id)
        if isinstance(candidate, dict):
            profile = candidate
        else:
            for key, value in profiles.items():
                if str(key).casefold() == profile_id.casefold() and isinstance(value, dict):
                    profile = value
                    break
    elif isinstance(profiles, list):
        for value in profiles:
            if isinstance(value, dict) and str(value.get("id") or "").casefold() == profile_id.casefold():
                profile = value
                break
    logger.info(
        "Vortex state.v2 profiles-hive fallback: requested_profile_found=%s rows=%d profile_records=%d",
        bool(profile), int(read_stats.get("row_count", 0) or 0),
        len(profiles) if isinstance(profiles, (dict, list)) else 0,
    )
    return profile


def _read_vortex_setting_value_from_leveldb(
    target_root: Path,
    setting_path: str,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> Any:
    """Read one setting path from the persistent ``settings`` hive (read-only)."""
    parts = [part for part in str(setting_path).split(".") if part]
    if not parts or parts[0] != "settings" or len(parts) < 2:
        raise ValueError(f"Unsupported Vortex setting path: {setting_path!r}")
    database_path = target_root / "state.v2"
    with VortexLevelDB(database_path, db_factory=db_factory, logger=logger) as database:
        state = database.read_prefix("settings")
        read_stats = dict(database.last_read_stats)
    current: Any = state.get("settings") if isinstance(state, dict) else None
    for part in parts[1:]:
        if not isinstance(current, dict) or part not in current:
            # A missing settings key is not intrinsically an error: some Vortex
            # installations have not initialized gameMode.current yet. The
            # caller compares this value with the pre-transfer value and will
            # fail verification if a previously present setting disappeared.
            logger.info(
                "Vortex state.v2 settings fallback did not find optional path=%s rows=%d",
                setting_path, int(read_stats.get("row_count", 0) or 0),
            )
            return None
        current = current[part]
    logger.info(
        "Vortex state.v2 settings fallback found path=%s rows=%d",
        setting_path, int(read_stats.get("row_count", 0) or 0),
    )
    return current


def _cli_merge_readback_patch_is_repairable(
    readback: dict[str, Any],
    patch: dict[str, Any],
    game_id: str,
    profile_id: str,
    expected_mod_keys: list[str],
) -> bool:
    """Return True only when the failed read-back can be repaired from this run's patch.

    A repair is safe only when the patch contains the complete profile record,
    every missing profile reference, every missing mod record, and any mod rows
    with dependency mismatches. We never synthesize or guess missing mod data.
    """
    persistent_patch = patch.get("persistent") if isinstance(patch.get("persistent"), dict) else {}
    profiles_patch = persistent_patch.get("profiles") if isinstance(persistent_patch.get("profiles"), dict) else {}
    profile_record = profiles_patch.get(profile_id)
    if not isinstance(profile_record, dict):
        return False
    profile_mod_state = profile_record.get("modState") if isinstance(profile_record.get("modState"), dict) else {}
    if not set(readback.get("missing_profile_keys") or []).issubset(profile_mod_state):
        return False

    mods_patch_root = persistent_patch.get("mods") if isinstance(persistent_patch.get("mods"), dict) else {}
    mods_patch = mods_patch_root.get(game_id)
    if not isinstance(mods_patch, dict):
        mods_patch = {}
    missing_records = set(readback.get("missing_record_keys") or [])
    if not missing_records.issubset(mods_patch):
        return False
    dependency_mismatches = set(readback.get("dependency_mismatches") or [])
    if not dependency_mismatches.issubset(mods_patch):
        return False
    rule_mismatches = set(readback.get("mod_rule_mismatches") or [])
    if not rule_mismatches.issubset(mods_patch):
        return False
    # A missing/unexpected normalized edge can be repaired only when the raw
    # Vortex rule record comparison also identifies complete target rows to
    # replace from this exact patch. Never claim an edge-only mismatch is safe
    # to repair without a patch-owned mod record.
    if (readback.get("order_rule_edge_mismatches") or readback.get("order_rule_edge_unexpected")) and not rule_mismatches:
        return False
    metadata_mismatches = {
        str(value).split(":", 1)[0]
        for value in (readback.get("mod_metadata_mismatches") or [])
    }
    if not metadata_mismatches.issubset(mods_patch):
        return False
    if expected_mod_keys and not readback.get("mod_records_verified"):
        return False
    return True


def _vortex_order_rule_readback_ok(readback: dict[str, Any] | None) -> bool:
    """Return whether the direct before/after edge read-back is complete.

    Older injected read-back fixtures may omit the edge summary entirely;
    production read-back always includes it. If mod records were readable,
    an unavailable edge comparison is not accepted as a successful verify.
    """
    if not isinstance(readback, dict):
        return False
    if not readback.get("mod_records_verified"):
        return True  # The caller already fails the transfer on unreadable records.
    verification = readback.get("order_rule_edge_verification")
    if not isinstance(verification, dict):
        return not readback.get("order_rule_edge_mismatches") and not readback.get("order_rule_edge_unexpected")
    if verification.get("available") is not True:
        return False
    return not (
        readback.get("order_rule_edge_mismatches")
        or readback.get("order_rule_edge_unexpected")
        or verification.get("missing")
        or verification.get("unexpected")
    )


def _vortex_order_rule_edge_verification(
    expected_mod_rules: dict[str, list[Any]] | None,
    actual_mod_records: dict[str, Any] | None,
    *,
    actual_available: bool,
) -> dict[str, Any]:
    """Compare direct before/after pair relations after state.v2 read-back.

    Compare normalized directed edges rather than raw JSON shapes. Vortex may
    represent the same pair as ``A after B`` or ``B before A``; both produce
    the same direct winner-to-loser edge. Only transferred target record owners
    are checked, so unrelated target rules are not reported as unexpected.
    """
    expected_mod_rules = expected_mod_rules if isinstance(expected_mod_rules, dict) else {}
    actual_mod_records = actual_mod_records if isinstance(actual_mod_records, dict) else {}
    expected_edges: set[tuple[str, str, str]] = set()
    actual_edges: set[tuple[str, str, str]] = set()

    def collect(owner_key: str, rules: Any, destination: set[tuple[str, str, str]]) -> None:
        if not isinstance(rules, list):
            return
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            edge = vortex_rule_graph_edge(owner_key, rule)
            if edge is None:
                continue
            scope = vortex_rule_file_scope(rule)
            destination.add((str(edge[0]), str(edge[1]), str(scope or "<global>")))

    for owner_key, rules in expected_mod_rules.items():
        collect(str(owner_key), rules, expected_edges)
    if actual_available:
        for owner_key in expected_mod_rules:
            actual_record = actual_mod_records.get(str(owner_key))
            if isinstance(actual_record, dict):
                collect(str(owner_key), actual_record.get("rules"), actual_edges)

    missing_edges = sorted(expected_edges - actual_edges) if actual_available else []
    unexpected_edges = sorted(actual_edges - expected_edges) if actual_available else []

    def render(edge: tuple[str, str, str]) -> str:
        winner, loser, scope = edge
        return f"{winner} -> {loser} [{scope}]"

    return {
        "available": bool(actual_available),
        "expected_count": len(expected_edges),
        "verified_count": len(expected_edges & actual_edges) if actual_available else 0,
        "missing": [render(edge) for edge in missing_edges],
        "unexpected": [render(edge) for edge in unexpected_edges],
    }


def _verify_vortex_profile_readback_from_leveldb(
    target_root: Path,
    profile_id: str,
    profile_name: str,
    game_id: str,
    expected_mod_keys: list[str],
    logger: logging.Logger,
    *,
    expected_profile_features: dict[str, bool] | None = None,
    expected_dependencies: dict[str, list[Any]] | None = None,
    expected_mod_rules: dict[str, list[Any]] | None = None,
    expected_mod_metadata: dict[str, dict[str, Any]] | None = None,
    db_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Verify the transferred Vortex state without starting another Electron process.

    Some Vortex builds emit Electron bootstrap messages for ``--get`` instead of
    the requested value. The native LevelDB reader is already available in the
    Bridge, so production CLI-merge verification reads state.v2 directly after
    the merge process has exited and the stale LOCK marker has been checked.
    """
    profile_error = ""
    mods_error = ""
    try:
        profile = _read_vortex_profile_record_from_leveldb(
            target_root, profile_id, logger, db_factory=db_factory,
        )
    except Exception as exc:
        profile = {}
        profile_error = str(exc)
        logger.warning("Vortex profile state.v2 verification failed: %s", exc)

    try:
        mod_records = _read_vortex_game_mod_records_from_leveldb(
            target_root, game_id, logger, db_factory=db_factory,
        )
        mod_records_verified = isinstance(mod_records, dict)
    except Exception as exc:
        mod_records = {}
        mod_records_verified = False
        mods_error = str(exc)
        logger.warning("Vortex mod-catalog state.v2 verification failed: %s", exc)

    expected = set(expected_mod_keys)
    profile_ok = isinstance(profile, dict) and bool(profile)
    profile_name_ok = profile_ok and str(profile.get("name") or "") == profile_name
    profile_game_ok = profile_ok and str(profile.get("gameId") or profile.get("game_id") or "") == game_id

    actual_features = _profile_feature_values(profile) if isinstance(profile, dict) else {}
    expected_features = expected_profile_features if isinstance(expected_profile_features, dict) else {}
    feature_mismatches = {
        key: {"expected": bool(value), "actual": actual_features.get(key)}
        for key, value in expected_features.items()
        if actual_features.get(key) is not bool(value)
    }

    mod_state = profile.get("modState") if isinstance(profile, dict) else None
    mod_state_verified = isinstance(mod_state, dict)
    profile_mod_keys = {str(key) for key in mod_state} if mod_state_verified else set()
    missing_profile_keys = sorted(expected - profile_mod_keys)
    unexpected_profile_keys = sorted(profile_mod_keys - expected)

    def record_keys(value: Any) -> set[str]:
        if not isinstance(value, dict):
            return set()
        keys = {str(key) for key in value}
        keys.update(
            str(item.get("id")) for item in value.values()
            if isinstance(item, dict) and item.get("id")
        )
        return keys

    verified_record_keys = record_keys(mod_records) if mod_records_verified else set()
    missing_record_keys = sorted(expected - verified_record_keys) if mod_records_verified else []

    expected_dependencies = expected_dependencies if isinstance(expected_dependencies, dict) else {}
    dependency_mismatches: list[str] = []
    if mod_records_verified:
        for mod_key, expected_value in expected_dependencies.items():
            actual_record = mod_records.get(str(mod_key)) if isinstance(mod_records, dict) else None
            actual_attrs = actual_record.get("attributes") if isinstance(actual_record, dict) else None
            actual_value = actual_attrs.get("dependencies") if isinstance(actual_attrs, dict) else None
            if not _dependencies_match(expected_value, actual_value):
                dependency_mismatches.append(str(mod_key))

    expected_mod_rules = expected_mod_rules if isinstance(expected_mod_rules, dict) else {}
    expected_mod_metadata = expected_mod_metadata if isinstance(expected_mod_metadata, dict) else {}
    mod_rule_mismatches: list[str] = []
    mod_metadata_mismatches: list[str] = []
    if mod_records_verified:
        for mod_key, expected_value in expected_mod_rules.items():
            actual_record = mod_records.get(str(mod_key)) if isinstance(mod_records, dict) else None
            actual_rules = actual_record.get("rules", []) if isinstance(actual_record, dict) else None
            if actual_rules != expected_value:
                mod_rule_mismatches.append(str(mod_key))
        order_rule_edge_verification = _vortex_order_rule_edge_verification(
            expected_mod_rules, mod_records, actual_available=True,
        )
        for mod_key, expected_fields in expected_mod_metadata.items():
            actual_record = mod_records.get(str(mod_key)) if isinstance(mod_records, dict) else None
            actual_attrs = actual_record.get("attributes") if isinstance(actual_record, dict) else None
            actual_attrs = actual_attrs if isinstance(actual_attrs, dict) else {}
            if isinstance(expected_fields, dict):
                for field, expected_value in expected_fields.items():
                    if not _vortex_expected_value_matches(expected_value, actual_attrs.get(field)):
                        mod_metadata_mismatches.append(f"{mod_key}:{field}")

    if not mod_records_verified:
        order_rule_edge_verification = _vortex_order_rule_edge_verification(
            expected_mod_rules, {}, actual_available=False,
        )
    logger.info(
        "Vortex direct before/after read-back: available=%s expected_edges=%d verified_edges=%d missing=%d unexpected=%d missing_samples=%s",
        order_rule_edge_verification["available"], order_rule_edge_verification["expected_count"],
        order_rule_edge_verification["verified_count"], len(order_rule_edge_verification["missing"]),
        len(order_rule_edge_verification["unexpected"]), order_rule_edge_verification["missing"][:10],
    )
    logger.info(
        "Vortex state.v2 read-back summary: profile_ok=%s name_ok=%s game_ok=%s features_ok=%s "
        "profile_mod_refs=%d/%d mod_records=%d/%d missing_profile_refs=%d missing_mod_records=%d "
        "mod_records_verified=%s",
        profile_ok, bool(profile_name_ok), bool(profile_game_ok), not feature_mismatches,
        len(profile_mod_keys & expected), len(expected), len(verified_record_keys & expected), len(expected),
        len(missing_profile_keys), len(missing_record_keys), mod_records_verified,
    )
    if profile_error or mods_error:
        logger.warning(
            "Vortex state.v2 read-back errors: profile=%s mods=%s",
            profile_error or "none", mods_error or "none",
        )

    return {
        "profile_ok": bool(profile_ok),
        "profile_verification_source": "state.v2 read-only verification",
        "profile_verification_error": profile_error,
        "profile_name_ok": bool(profile_name_ok),
        "profile_game_ok": bool(profile_game_ok),
        "profile_features_ok": not feature_mismatches,
        "profile_features_mismatches": feature_mismatches,
        "profile_mod_keys": profile_mod_keys,
        "mod_record_keys": verified_record_keys,
        "missing_profile_keys": missing_profile_keys,
        "unexpected_profile_keys": unexpected_profile_keys,
        "missing_record_keys": missing_record_keys,
        "mod_records_verified": bool(mod_records_verified),
        "mod_records_source": "state.v2 read-only verification" if mod_records_verified else "unavailable",
        "mod_records_verification_error": mods_error,
        "dependency_mismatches": dependency_mismatches,
        "dependencies_verified": len(expected_dependencies) - len(dependency_mismatches),
        "mod_rule_mismatches": mod_rule_mismatches,
        "order_rule_edge_verification": order_rule_edge_verification,
        "order_rule_edge_mismatches": list(order_rule_edge_verification["missing"]),
        "order_rule_edge_unexpected": list(order_rule_edge_verification["unexpected"]),
        "mod_metadata_mismatches": mod_metadata_mismatches,
        "mod_records": mod_records if isinstance(mod_records, dict) else {},
        "profile_returncode": 0 if profile_ok else 1,
        "mod_state_returncode": 0 if mod_state_verified else 1,
        "mod_records_returncode": 0 if mod_records_verified else 1,
        "used_persistent_fallback": True,
    }


def _verify_vortex_profile_readback(
    runner: Callable[..., Any],
    executable: Path,
    target_root: Path,
    profile_id: str,
    profile_name: str,
    game_id: str,
    expected_mod_keys: list[str],
    logger: logging.Logger,
    platform_name: str | None = None,
    expected_profile_features: dict[str, bool] | None = None,
    expected_dependencies: dict[str, list[Any]] | None = None,
    expected_mod_rules: dict[str, list[Any]] | None = None,
    expected_mod_metadata: dict[str, dict[str, Any]] | None = None,
    db_factory: Callable[..., Any] | None = None,
    prefer_leveldb: bool = False,
    manager_names: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Verify imported profile and mod records through Vortex's read-only CLI.

    Vortex's documented ``--get`` output is commonly a flattened list of
    ``path = value`` rows, not JSON. Query only the two game-specific branches
    required for verification; never dump the entire ``persistent`` state,
    which can be enormous and may hang the CLI on large installations.

    ``prefer_leveldb`` is used by the production Windows migration path. It
    avoids launching further Vortex/Electron instances for read-back when the
    installed build's ``--get`` command is known to return bootstrap logs.
    """
    if prefer_leveldb:
        return _verify_vortex_profile_readback_from_leveldb(
            target_root, profile_id, profile_name, game_id, expected_mod_keys, logger,
            expected_profile_features=expected_profile_features,
            expected_dependencies=expected_dependencies,
            expected_mod_rules=expected_mod_rules,
            expected_mod_metadata=expected_mod_metadata,
            db_factory=db_factory,
        )

    cache: dict[str, tuple[Any, str, bool, int]] = {}

    def query(path: str, expected_keys: list[str] | None = None) -> tuple[Any, str, bool, int]:
        if path in cache:
            return cache[path]
        # Never invoke Electron's CLI while either manager is already open.
        # Some Vortex builds respond with a second-instance startup error or
        # bootstrap log text instead of the requested --get value.
        if runner is subprocess.run and (platform_name or os.name) == "nt":
            ensure_mod_managers_closed(
                runner=runner, platform_name=platform_name or os.name,
                manager_names=manager_names or ("Vortex",),
            )
        # --get can leave the same stale LevelDB marker on some Vortex builds.
        # Clear it only after tasklist confirms that no Vortex process is alive.
        if runner is subprocess.run and (platform_name or os.name) == "nt":
            clear_stale_vortex_leveldb_lock(
                target_root, logger, runner=runner, platform_name=platform_name or os.name
            )
        # Omit --user-data for the standard %APPDATA%\Vortex folder; Vortex
        # already uses it by default. Custom/shared instances retain the explicit
        # flag, placed before the action so Electron does not swallow --get.
        command = _vortex_get_command(executable, target_root, path)
        try:
            result = runner(
                command, capture_output=True, text=True, timeout=45, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or "")
            stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else str(exc.stderr or "")
            combined = "\n".join(part for part in (stdout, stderr) if part)
            logger.error("Vortex --get %s timed out after 45 seconds; broad persistent dump is disabled", path)
            cache[path] = (None, combined, False, -1)
            return cache[path]
        stdout_raw = str(getattr(result, "stdout", "") or "")
        stderr_raw = str(getattr(result, "stderr", "") or "")
        if runner is subprocess.run and (platform_name or os.name) == "nt":
            # Vortex's CLI process has returned. Do not leave an orphaned
            # LevelDB marker that blocks the following --get invocation.
            clear_stale_vortex_leveldb_lock(
                target_root, logger, runner=runner, platform_name=platform_name or os.name
            )
        # Some Vortex/Electron builds send bootstrap diagnostics to stdout and
        # the actual --get value to stderr. Parse both streams together while
        # retaining their individual sizes in the log for diagnostics.
        combined_output = "\n".join(part for part in (stdout_raw, stderr_raw) if part)
        parser_result = type("VortexCliOutput", (), {"stdout": combined_output})()
        value, _parsed_output, parsed = _decode_vortex_cli_value(parser_result, path, expected_keys)
        code = int(getattr(result, "returncode", 1))
        logger.info(
            "Vortex --get %s: exit=%d stdout_chars=%d stderr_chars=%d combined_chars=%d parsed_value=%s",
            path, code, len(stdout_raw), len(stderr_raw), len(combined_output), parsed,
        )
        if not parsed and combined_output:
            logger.warning("Vortex --get %s returned no matching state rows; output preview: %s",
                           path, combined_output[:500].replace("\n", " "))
        cache[path] = (value, combined_output, parsed, code)
        return cache[path]

    expected = set(expected_mod_keys)
    profile_path = f"persistent.profiles.{profile_id}"
    profile, profile_text, profile_parsed, profile_rc = query(profile_path, expected_mod_keys)
    profile_verification_source = "vortex-cli"
    profile_verification_error = ""
    if (not profile_parsed or not isinstance(profile, dict) or not profile):
        if (runner is subprocess.run or db_factory is not None) and not (target_root / "state.v2").is_file():
            try:
                if runner is subprocess.run and (platform_name or os.name) == "nt":
                    clear_stale_vortex_leveldb_lock(
                        target_root, logger, runner=runner, platform_name=platform_name or os.name
                    )
                leveldb_profile = _read_vortex_profile_record_from_leveldb(
                    target_root, profile_id, logger, db_factory=db_factory,
                )
                if leveldb_profile:
                    profile = leveldb_profile
                    profile_parsed = True
                    profile_verification_source = "state.v2 read-only fallback"
                    logger.info(
                        "Vortex profile read-back used state.v2 fallback: profile_id=%s keys=%d",
                        profile_id, len(leveldb_profile),
                    )
            except Exception as exc:
                profile_verification_error = str(exc)
                logger.warning(
                    "Vortex profile CLI read-back was incomplete and state.v2 fallback failed: %s", exc
                )
    mod_state: Any = profile.get("modState") if isinstance(profile, dict) else None
    mod_state_parsed = isinstance(mod_state, dict)
    mod_state_text = ""
    mod_state_rc = profile_rc
    if not mod_state_parsed:
        mod_state, mod_state_text, mod_state_parsed, mod_state_rc = query(
            profile_path + ".modState", expected_mod_keys
        )
    if not mod_state_parsed and isinstance(profile, dict):
        candidate = profile.get("modState")
        if isinstance(candidate, dict):
            mod_state = candidate
            mod_state_parsed = True
            profile_verification_source = "state.v2 read-only fallback"

    mods_path = f"persistent.mods.{game_id}"
    mod_records, mod_records_text, mod_records_parsed, mod_records_rc = query(
        mods_path, expected_mod_keys
    )
    record_verification_source = "vortex-cli"
    record_verification_error = ""

    def _record_keys(value: Any) -> set[str]:
        if not isinstance(value, dict):
            return set()
        keys = {str(key) for key in value}
        keys.update(
            str(item.get("id")) for item in value.values()
            if isinstance(item, dict) and item.get("id")
        )
        return keys

    cli_record_keys = _record_keys(mod_records) if mod_records_parsed else set()
    # Retry incomplete CLI reads through the native state.v2 keyspace. A
    # missing/empty --get response is not evidence that every mod is absent.
    if (not mod_records_parsed or not isinstance(mod_records, dict)
            or (expected_mod_keys and not set(expected_mod_keys).issubset(cli_record_keys))):
        if (runner is subprocess.run or db_factory is not None) and not (target_root / "state.v2").is_file():
            try:
                if runner is subprocess.run and (platform_name or os.name) == "nt":
                    clear_stale_vortex_leveldb_lock(
                        target_root, logger, runner=runner, platform_name=platform_name or os.name
                    )
                leveldb_records = _read_vortex_game_mod_records_from_leveldb(
                    target_root, game_id, logger, db_factory=db_factory,
                )
                mod_records = leveldb_records
                mod_records_parsed = True
                record_verification_source = "state.v2 read-only fallback"
                logger.info(
                    "Vortex persistent.mods read-back used state.v2 fallback: game=%s records=%d "
                    "expected=%d matched=%d (CLI exit=%d, CLI output chars=%d)",
                    game_id, len(leveldb_records), len(expected_mod_keys),
                    len(set(expected_mod_keys) & _record_keys(leveldb_records)),
                    mod_records_rc, len(mod_records_text),
                )
            except Exception as exc:
                record_verification_error = str(exc)
                logger.warning(
                    "Vortex persistent.mods CLI read-back was incomplete and the state.v2 fallback "
                    "could not verify the mod catalog: %s", exc,
                )

    record_verification_complete = bool(mod_records_parsed and isinstance(mod_records, dict))
    if not record_verification_complete and not record_verification_error:
        record_verification_error = (
            f"Vortex --get {mods_path} returned no parseable mod catalog "
            f"(exit={mod_records_rc}, output_chars={len(mod_records_text)}) and no state.v2 fallback was available"
        )

    profile_ok = bool(
        isinstance(profile, dict) and profile
        and (profile_verification_source == "state.v2 read-only fallback" or profile_rc == 0)
    )
    profile_name_ok = profile_ok and str(profile.get("name") or "") == profile_name
    profile_game_ok = profile_ok and str(profile.get("gameId") or profile.get("game_id") or "") == game_id
    actual_profile_features = _profile_feature_values(profile) if isinstance(profile, dict) else {}
    expected_profile_features = expected_profile_features or {}
    profile_features_mismatches = {
        key: {"expected": bool(value), "actual": actual_profile_features.get(key)}
        for key, value in expected_profile_features.items()
        if actual_profile_features.get(key) is not bool(value)
    }
    profile_features_ok = not profile_features_mismatches
    if isinstance(mod_state, dict):
        profile_mod_keys = {str(key) for key in mod_state}
    elif mod_state_text:
        profile_mod_keys = {mod_id for mod_id in expected_mod_keys if mod_id in mod_state_text}
    else:
        profile_mod_keys = set()

    record_keys = _record_keys(mod_records) if record_verification_complete else set()

    missing_profile_keys = sorted(expected - profile_mod_keys)
    unexpected_profile_keys = sorted(profile_mod_keys - expected)
    # Only label records as missing after one of the read-back methods has
    # actually returned a parseable dictionary. Parser failure is an unknown
    # verification state, not 232 individual missing-mod findings.
    missing_record_keys = sorted(expected - record_keys) if record_verification_complete else []
    expected_dependencies = expected_dependencies if isinstance(expected_dependencies, dict) else {}
    dependency_mismatches: list[str] = []
    if record_verification_complete:
        for mod_key, expected_value in expected_dependencies.items():
            actual_record = mod_records.get(str(mod_key)) if isinstance(mod_records, dict) else None
            actual_attrs = actual_record.get("attributes") if isinstance(actual_record, dict) else None
            actual_value = actual_attrs.get("dependencies") if isinstance(actual_attrs, dict) else None
            if not _dependencies_match(expected_value, actual_value):
                dependency_mismatches.append(str(mod_key))
    expected_mod_rules = expected_mod_rules if isinstance(expected_mod_rules, dict) else {}
    expected_mod_metadata = expected_mod_metadata if isinstance(expected_mod_metadata, dict) else {}
    mod_rule_mismatches: list[str] = []
    mod_metadata_mismatches: list[str] = []
    if record_verification_complete:
        for mod_key, expected_value in expected_mod_rules.items():
            actual_record = mod_records.get(str(mod_key)) if isinstance(mod_records, dict) else None
            actual_rules = actual_record.get("rules", []) if isinstance(actual_record, dict) else None
            if actual_rules != expected_value:
                mod_rule_mismatches.append(str(mod_key))
        order_rule_edge_verification = _vortex_order_rule_edge_verification(
            expected_mod_rules, mod_records, actual_available=True,
        )
        for mod_key, expected_fields in expected_mod_metadata.items():
            actual_record = mod_records.get(str(mod_key)) if isinstance(mod_records, dict) else None
            actual_attrs = actual_record.get("attributes") if isinstance(actual_record, dict) else None
            actual_attrs = actual_attrs if isinstance(actual_attrs, dict) else {}
            if isinstance(expected_fields, dict):
                for field, expected_value in expected_fields.items():
                    if not _vortex_expected_value_matches(expected_value, actual_attrs.get(field)):
                        mod_metadata_mismatches.append(f"{mod_key}:{field}")
    if not record_verification_complete:
        order_rule_edge_verification = _vortex_order_rule_edge_verification(
            expected_mod_rules, {}, actual_available=False,
        )
    logger.info(
        "Vortex direct before/after read-back: available=%s expected_edges=%d verified_edges=%d missing=%d unexpected=%d missing_samples=%s",
        order_rule_edge_verification["available"], order_rule_edge_verification["expected_count"],
        order_rule_edge_verification["verified_count"], len(order_rule_edge_verification["missing"]),
        len(order_rule_edge_verification["unexpected"]), order_rule_edge_verification["missing"][:10],
    )
    logger.info(
        "Vortex readback dependency verification: known_mods=%d verified=%d mismatches=%d",
        len(expected_dependencies), len(expected_dependencies) - len(dependency_mismatches),
        len(dependency_mismatches),
    )
    logger.info(
        "Vortex readback summary: profile_ok=%s name_ok=%s game_ok=%s profile_values_features_ok=%s "
        "profile_values_feature_mismatches=%s profile_mod_refs=%d/%d "
        "mod_records=%d/%d missing_profile_refs=%d missing_mod_records=%d "
        "mod_records_verified=%s mod_records_source=%s",
        profile_ok, bool(profile_name_ok), bool(profile_game_ok), profile_features_ok,
        profile_features_mismatches, len(profile_mod_keys & expected),
        len(expected), len(record_keys & expected), len(expected),
        len(missing_profile_keys), len(missing_record_keys),
        record_verification_complete, record_verification_source,
    )
    if not profile_parsed or not mod_state_parsed or not mod_records_parsed:
        logger.warning(
            "Vortex readback parser diagnostics: profile_value=%s modState_value=%s mods_value=%s "
            "profile_output_chars=%d modState_output_chars=%d mods_output_chars=%d",
            profile_parsed, mod_state_parsed, mod_records_parsed,
            len(profile_text), len(mod_state_text), len(mod_records_text),
        )
    return {
        "profile_ok": profile_ok,
        "profile_verification_source": profile_verification_source,
        "profile_verification_error": profile_verification_error,
        "profile_name_ok": bool(profile_name_ok),
        "profile_game_ok": bool(profile_game_ok),
        "profile_features_ok": bool(profile_features_ok),
        "profile_features_mismatches": profile_features_mismatches,
        "profile_mod_keys": profile_mod_keys,
        "mod_record_keys": record_keys,
        "missing_profile_keys": missing_profile_keys,
        "unexpected_profile_keys": unexpected_profile_keys,
        "missing_record_keys": missing_record_keys,
        "mod_records_verified": record_verification_complete,
        "mod_records_source": record_verification_source if record_verification_complete else "unavailable",
        "mod_records_verification_error": record_verification_error,
        "dependency_mismatches": dependency_mismatches,
        "dependencies_verified": len(expected_dependencies) - len(dependency_mismatches),
        "mod_rule_mismatches": mod_rule_mismatches,
        "order_rule_edge_verification": order_rule_edge_verification,
        "order_rule_edge_mismatches": list(order_rule_edge_verification["missing"]),
        "order_rule_edge_unexpected": list(order_rule_edge_verification["unexpected"]),
        "mod_metadata_mismatches": mod_metadata_mismatches,
        "mod_records": mod_records if isinstance(mod_records, dict) else {},
        "profile_returncode": profile_rc,
        "mod_state_returncode": mod_state_rc,
        "mod_records_returncode": mod_records_rc,
        "used_persistent_fallback": False,
    }



class _VortexMergeProcessError(DirectVortexMigrationError):
    """A merge failure that records whether it is safe to touch the live database."""

    def __init__(self, message: str, *, process_stopped: bool) -> None:
        super().__init__(message)
        self.process_stopped = bool(process_stopped)


def _leveldb_file_fingerprint(
    db_dir: Path, *, include_numbered_wal: bool,
) -> tuple[tuple[str, int, int], ...]:
    """Return LevelDB file metadata, optionally including numbered write-ahead logs."""
    rows: list[tuple[str, int, int]] = []
    ignored = {"lock", "log", "log.old"}
    try:
        if db_dir.is_file():
            # Current Vortex builds persist state.v2 as DuckDB. Its WAL is
            # authoritative while present and must participate in stability
            # monitoring; a transient .tmp is activity-only.
            candidates = [db_dir, Path(str(db_dir) + ".wal")]
            if include_numbered_wal:
                candidates.append(Path(str(db_dir) + ".tmp"))
            for path in candidates:
                try:
                    if path.is_file():
                        stat_result = path.stat()
                        rows.append((path.name, stat_result.st_size, stat_result.st_mtime_ns))
                except OSError:
                    continue
            return tuple(sorted(rows))
        for path in db_dir.rglob("*"):
            try:
                if not path.is_file() or path.name.casefold() in ignored:
                    continue
                # Files such as 000123.log are append-only LevelDB WAL files.
                # They are useful as activity indicators, but their frequent
                # appends/rotation must not reset persistent-state stability.
                if not include_numbered_wal and re.fullmatch(r"\d+\.log", path.name, re.IGNORECASE):
                    continue
                stat_result = path.stat()
                rows.append((str(path.relative_to(db_dir)), stat_result.st_size, stat_result.st_mtime_ns))
            except OSError:
                continue
    except OSError:
        pass
    return tuple(sorted(rows))


def _leveldb_fingerprint(db_dir: Path) -> tuple[tuple[str, int, int], ...]:
    """Fingerprint durable LevelDB files, excluding LOCK, diagnostic logs and numbered WALs."""
    return _leveldb_file_fingerprint(db_dir, include_numbered_wal=False)


def _leveldb_activity_fingerprint(db_dir: Path) -> tuple[tuple[str, int, int], ...]:
    """Fingerprint WAL plus durable files for progress reporting only, never stability gating."""
    return _leveldb_file_fingerprint(db_dir, include_numbered_wal=True)


def _copy_vortex_state_database(source: Path, destination: Path) -> list[str]:
    """Make an exact rollback copy of either LevelDB-directory or file state.v2."""
    source = Path(source)
    destination = Path(destination)
    if source.is_dir():
        def ignore_leveldb_runtime_files(_directory: str, names: list[str]) -> set[str]:
            return {name for name in names if name.casefold() in {"lock", "log", "log.old"}}
        shutil.copytree(source, destination, ignore=ignore_leveldb_runtime_files)
        return ["directory"]
    if not source.is_file():
        raise FileNotFoundError(f"Vortex state database does not exist: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    copied = [destination.name]
    for suffix in (".wal", ".tmp"):
        sidecar = Path(str(source) + suffix)
        if sidecar.is_file():
            shutil.copy2(sidecar, Path(str(destination) + suffix))
            copied.append(sidecar.name)
    return copied


def _restore_vortex_state_database_backup(backup: Path, live: Path) -> None:
    """Restore a file- or directory-backed state.v2 only after Vortex is closed."""
    backup = Path(backup)
    live = Path(live)
    if live.is_dir():
        shutil.rmtree(live)
    elif live.exists():
        live.unlink()
    for suffix in (".wal", ".tmp"):
        sidecar = Path(str(live) + suffix)
        if sidecar.exists():
            if sidecar.is_file():
                sidecar.unlink()
            elif sidecar.is_dir():
                shutil.rmtree(sidecar)
    if backup.is_dir():
        shutil.copytree(backup, live)
    elif backup.is_file():
        live.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup, live)
        for suffix in (".wal", ".tmp"):
            source_sidecar = Path(str(backup) + suffix)
            if source_sidecar.is_file():
                shutil.copy2(source_sidecar, Path(str(live) + suffix))
    else:
        raise FileNotFoundError(f"Vortex state rollback backup is missing: {backup}")


def _post_windows_close(pid: int, logger: logging.Logger) -> int:
    """Ask all top-level windows owned by one Vortex process to close gracefully."""
    return _post_windows_close_to_pids({int(pid)}, logger)


def _request_vortex_process_close(
    process: Any,
    logger: logging.Logger,
    *,
    wait_timeout: float = 30.0,
) -> bool:
    """Close only the Vortex process spawned by this migration, never force-kill it."""
    try:
        if process.poll() is not None:
            return True
    except Exception:
        logger.exception("Could not query the Vortex merge process state")
        return False

    pid = int(getattr(process, "pid", 0) or 0)
    if os.name == "nt" and pid:
        posted_windows = _post_windows_close(pid, logger)
        if posted_windows <= 0:
            logger.warning(
                "No top-level Vortex window accepted WM_CLOSE for PID=%s. The app may already be hidden in "
                "the system tray; if it does not exit, choose the Vortex tray menu > Exit/Quit manually.",
                pid,
            )
    else:
        try:
            process.terminate()
        except Exception:
            logger.exception("Could not request Vortex process shutdown")
            return False

    try:
        process.wait(timeout=wait_timeout)
        return process.poll() is not None
    except Exception:
        logger.error(
            "Vortex PID=%s did not close within %.0f seconds. It will not be force-killed and the live database "
            "must not be rolled back while the process is using it. If its window disappeared, check the system "
            "tray and choose Vortex > Exit/Quit.",
            pid or "unknown", wait_timeout,
        )
        return False



def _run_vortex_merge_cli(
    command: list[str],
    db_dir: Path,
    executable: Path,
    logger: logging.Logger,
    *,
    process_factory: Callable[..., Any] = subprocess.Popen,
    close_requester: Callable[[Any, logging.Logger], bool] = _request_vortex_process_close,
    timeout: float = 600.0,
    stable_seconds: float = 8.0,
    minimum_after_change: float = 12.0,
    poll_interval: float = 1.0,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    start_minimized: bool = True,
    extension_result_path: Path | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Vortex --merge, wait for optional native Redux rule handoff, then close/read back.

    Numbered LevelDB WAL files are observed only to explain ongoing activity; they
    never reset the durable-file stability window. Only CURRENT, MANIFEST and table
    files determine when persistent state has settled. A live Vortex process is
    never force-killed.
    """
    before = _leveldb_fingerprint(db_dir)
    if not before:
        raise _VortexMergeProcessError(
            f"Vortex state database is empty or unreadable: {db_dir}", process_stopped=True
        )

    log_dir = Path(tempfile.mkdtemp(prefix="mvtb-vortex-merge-logs-"))
    stdout_path = log_dir / "vortex-merge.stdout.log"
    stderr_path = log_dir / "vortex-merge.stderr.log"
    process = None
    started = monotonic()
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        command_for_launch = list(command)
        if start_minimized and "--start-minimized" not in command_for_launch:
            command_for_launch.append("--start-minimized")
        with stdout_path.open("w+b") as stdout_handle, stderr_path.open("w+b") as stderr_handle:
            version_header = (
                f"{app_display_name()} | Version: {APP_VERSION}\n\n"
            ).encode("utf-8")
            stdout_handle.write(version_header)
            stdout_handle.flush()
            stderr_handle.write(version_header)
            stderr_handle.flush()
            try:
                process = process_factory(
                    command_for_launch,
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    cwd=str(executable.parent),
                    close_fds=True,
                    creationflags=creation_flags,
                )
            except Exception as exc:
                raise _VortexMergeProcessError(
                    f"Could not start Vortex --merge: {exc}", process_stopped=True
                ) from exc

            pid = getattr(process, "pid", "unknown")
            logger.info(
                "Phase 1/6: Started Vortex --merge minimized (PID=%s). Overall timeout=%.0fs.", pid, timeout,
            )
            logger.info(
                "Phase 2/6: Vortex is processing the profile payload. The Bridge monitors write-ahead activity "
                "for status only and persistent database files for completion."
            )
            previous = before
            previous_activity = _leveldb_activity_fingerprint(db_dir)
            stable_since: float | None = None
            changed = False
            first_activity_logged = False
            persistent_change_logged = False
            last_heartbeat = started
            extension_completed = extension_result_path is None
            extension_result: dict[str, Any] | None = None
            while True:
                now = monotonic()
                if cancel_check is not None:
                    try:
                        cancel_check()
                    except OperationCancelled as cancel_exc:
                        logger.warning(
                            "Cancellation requested while Vortex --merge was running; requesting a graceful shutdown.",
                        )
                        stopped = _request_close_safely(process, close_requester, logger)
                        if stopped and os.name == "nt":
                            # Vortex may leave an Electron/tray child behind after
                            # its merge window exits. Never restore LevelDB while
                            # any Vortex process still owns the selected user-data.
                            try:
                                remaining_vortex = "Vortex" in find_running_mod_managers(platform_name="nt")
                            except Exception:
                                logger.exception(
                                    "Could not confirm all Vortex processes exited after cancellation; rollback is blocked."
                                )
                                remaining_vortex = True
                            if remaining_vortex:
                                stopped = False
                        setattr(cancel_exc, "process_stopped", bool(stopped))
                        if not stopped:
                            detail = (
                                "Vortex did not close safely after cancellation. The live state.v2 database was not "
                                "restored while Vortex may still be using it. Close Vortex completely, then restore "
                                "the preserved pre-transfer backup."
                            )
                            setattr(cancel_exc, "rollback_blocked", True)
                            setattr(cancel_exc, "rollback_error", detail)
                            logger.critical("%s", detail)
                        raise
                try:
                    return_code = process.poll()
                except Exception as exc:
                    stopped = _request_close_safely(process, close_requester, logger)
                    raise _VortexMergeProcessError(
                        f"Could not inspect Vortex --merge process: {exc}", process_stopped=stopped
                    ) from exc

                current_activity = _leveldb_activity_fingerprint(db_dir)
                if current_activity != previous_activity:
                    previous_activity = current_activity
                    wal_files = sum(1 for name, _size, _mtime in current_activity
                                    if re.fullmatch(r"\d+\.log", Path(name).name, re.IGNORECASE))
                    if not first_activity_logged:
                        logger.info(
                            "Vortex has begun processing profile data; LevelDB write activity detected "
                            "(numbered WAL files=%d). WAL activity is informational and does not reset stability.",
                            wal_files,
                        )
                        first_activity_logged = True

                if not extension_completed and extension_result_path is not None:
                    try:
                        extension_completed, extension_result = _native_rule_result_status(extension_result_path)
                    except DirectVortexMigrationError as exc:
                        stopped = _request_close_safely(process, close_requester, logger)
                        raise _VortexMergeProcessError(
                            f"The Vortex Redux rule extension reported a failure: {exc}",
                            process_stopped=stopped,
                        ) from exc
                    if extension_completed:
                        logger.info(
                            "Native Vortex Redux rule extension acknowledged transaction: owners=%s added=%s removed=%s",
                            (extension_result or {}).get("ownersProcessed", "?"),
                            (extension_result or {}).get("rulesAdded", "?"),
                            (extension_result or {}).get("rulesRemoved", "?"),
                        )

                current = _leveldb_fingerprint(db_dir)
                if current != before:
                    changed = True
                    if current != previous:
                        previous = current
                        stable_since = now
                        if not persistent_change_logged:
                            logger.info(
                                "Phase 3/6: Persistent state.v2 files changed (durable_files=%d). "
                                "Waiting for these files to settle for %.0fs; numbered WAL files are excluded.",
                                len(current), stable_seconds,
                            )
                            persistent_change_logged = True

                if return_code is not None:
                    stdout_handle.flush()
                    stderr_handle.flush()
                    stdout_handle.seek(0)
                    stderr_handle.seek(0)
                    stdout_text = stdout_handle.read().decode("utf-8", errors="replace")
                    stderr_text = stderr_handle.read().decode("utf-8", errors="replace")
                    if return_code != 0:
                        raise _VortexMergeProcessError(
                            f"Vortex --merge exited with code {return_code}: "
                            f"{(stderr_text or stdout_text).strip()[:1200]}", process_stopped=True
                        )
                    if not changed:
                        raise _VortexMergeProcessError(
                            "Vortex --merge exited successfully but state.v2 did not change. "
                            "No migration success will be assumed.", process_stopped=True
                        )
                    if not extension_completed:
                        raise _VortexMergeProcessError(
                            "Vortex --merge exited before the local MO2 Bridge extension applied the pending rules. "
                            "Check that the extension is enabled and appears in Vortex > Extensions.",
                            process_stopped=True,
                        )
                    logger.info(
                        "Phase 3/6: Vortex --merge process exited after changing durable state.v2 files; "
                        "the merge process can no longer write to the database."
                    )
                    logger.info(
                        "Phase 4/6: Merge process exited normally (PID=%s). Checking for remaining Vortex "
                        "background/tray processes before read-back.", pid,
                    )
                    return subprocess.CompletedProcess(command_for_launch, return_code, stdout_text, stderr_text)

                if (changed and stable_since is not None and extension_completed
                        and now - started >= minimum_after_change
                        and now - stable_since >= stable_seconds):
                    logger.info(
                        "Phase 3/6: Durable state.v2 files have been unchanged for %.0fs (minimum elapsed %.0fs). "
                        "Database write phase is complete.", now - stable_since, minimum_after_change,
                    )
                    logger.info("Phase 4/6: Requesting graceful Vortex shutdown for merge PID=%s (WM_CLOSE; no force-kill).", pid)
                    stopped = _request_close_safely(process, close_requester, logger)
                    if not stopped:
                        raise _VortexMergeProcessError(
                            "Vortex applied data to state.v2 but the process started by the transfer could not be "
                            "closed safely. The database and staging folders were left untouched to prevent "
                            "corruption. If the Vortex window is hidden, open its system-tray menu and choose "
                            "Exit/Quit. The rollback backup is retained; do not restore it while Vortex is running.",
                            process_stopped=False,
                        )
                    stdout_handle.flush()
                    stderr_handle.flush()
                    stdout_handle.seek(0)
                    stderr_handle.seek(0)
                    stdout_text = stdout_handle.read().decode("utf-8", errors="replace")
                    stderr_text = stderr_handle.read().decode("utf-8", errors="replace")
                    after_close = _leveldb_fingerprint(db_dir)
                    if after_close == before:
                        raise _VortexMergeProcessError(
                            "Vortex closed, but no persistent LevelDB data change could be confirmed.",
                            process_stopped=True,
                        )
                    logger.info(
                        "Phase 4/6: Vortex merge process closed gracefully (PID=%s). Persistent files are ready "
                        "for independent read-back.", pid,
                    )
                    return subprocess.CompletedProcess(command_for_launch, 0, stdout_text, stderr_text)

                if now - started >= timeout:
                    stopped = _request_close_safely(process, close_requester, logger)
                    message = (
                        f"Vortex --merge did not reach a stable persistent state.v2 write within {timeout:.0f} seconds. "
                        "The migration is not considered successful."
                    )
                    if not extension_completed:
                        message += " The local Vortex Redux extension did not acknowledge the pending rule transaction."
                    if not stopped:
                        message += " Vortex could not be closed safely; live database rollback was skipped."
                    raise _VortexMergeProcessError(message, process_stopped=stopped)

                if now - last_heartbeat >= 20.0:
                    if changed and stable_since is not None:
                        logger.info(
                            "Merge status: waiting for durable LevelDB files to settle; last persistent change %.1fs ago, "
                            "stable target %.0fs, elapsed %.0fs.",
                            now - stable_since, stable_seconds, now - started,
                        )
                    elif first_activity_logged:
                        logger.info(
                            "Merge status: Vortex is still processing the profile payload; WAL activity is visible, "
                            "but no durable state-file change has been observed yet (elapsed %.0fs).",
                            now - started,
                        )
                    elif changed and not extension_completed:
                        logger.info(
                            "Merge status: waiting for the local Vortex Redux extension to acknowledge the pending rule transaction (elapsed %.0fs).",
                            now - started,
                        )
                    else:
                        logger.info(
                            "Merge status: waiting for Vortex to begin writing the profile payload (elapsed %.0fs).",
                            now - started,
                        )
                    last_heartbeat = now

                sleep(max(0.0, poll_interval))
        # The process should have been returned/raised from inside the managed handles.
        raise _VortexMergeProcessError("Vortex --merge monitoring ended unexpectedly.", process_stopped=True)
    except (_VortexMergeProcessError, OperationCancelled):
        raise
    except Exception as exc:
        stopped = True if process is None else _request_close_safely(process, close_requester, logger)
        raise _VortexMergeProcessError(
            f"Unexpected error while monitoring Vortex --merge: {exc}", process_stopped=stopped
        ) from exc
    finally:
        shutil.rmtree(log_dir, ignore_errors=True)


def _request_close_safely(
    process: Any,
    close_requester: Callable[[Any, logging.Logger], bool],
    logger: logging.Logger,
) -> bool:
    try:
        return bool(close_requester(process, logger))
    except Exception:
        logger.exception("Graceful close request for the Vortex merge process failed")
        try:
            return process.poll() is not None
        except Exception:
            return False

def _backup_existing_vortex_profile_directory(
    profile_dir: Path, backup_root: Path, overwrite_existing_profile: bool, logger: logging.Logger,
) -> Path | None:
    """Make a rollback copy of an existing profile folder before replacing it.

    The caller performs the destructive removal only after this function has
    returned successfully, so a failed backup never damages the live profile.
    """
    if not profile_dir.exists():
        return None
    if not overwrite_existing_profile:
        raise FileExistsError(
            f"Vortex profile files already exist; refusing to overwrite: {profile_dir}"
        )
    backup_dir = backup_root / "replaced_profile_files"
    try:
        shutil.copytree(profile_dir, backup_dir, symlinks=True)
    except Exception:
        # Do not let a partial backup be mistaken for a valid rollback copy.
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise
    logger.info("Backed up existing Vortex profile files before overwrite: %s", backup_dir)
    return backup_dir


def migrate_mo2_profile_to_vortex(
    bundle_path: str | Path,
    source_instance: str | Path,
    target_user_data: str | Path,
    target_profile_name: str,
    game_id: str,
    logger: logging.Logger,
    vortex_executable: str | Path | None = None,
    use_hardlinks: bool = True,
    launch_after: bool = False,
    *,
    runner: Callable[..., Any] = subprocess.run,
    launcher: Callable[..., Any] = subprocess.Popen,
    running_check: Callable[[Callable[..., Any]], bool] | None = None,
    platform_name: str | None = None,
    now_ms: int | None = None,
    max_snapshot_age_hours: float = 24.0,
    preflight: DirectVortexPreflight | None = None,
    include_mod_rules: bool = True,
    include_mod_files: bool = False,
    overwrite_existing_profile: bool = False,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    source_mods_root: str | Path | None = None,
    matching_rows: list[list[str]] | None = None,
    bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None = None,
    db_factory: Callable[..., Any] | None = None,
    source_download_directory: str | Path | None = None,
    include_mo2_file_conflict_rules: bool | None = None,
    required_managers: Iterable[str] | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Create an installed Vortex profile from a selected source profile.

    Vortex and MO2 must be closed. The CLI merge path receives a fully
    validated JSON merge base (preferably exported read-only from state.v2 by
    the Bridge, or from a recent Vortex full JSON backup) and creates a
    separate rollback copy of the current ``state.v2`` database. The Vortex
    CLI's documented ``--merge`` command applies the state patch; this code
    does not mutate LevelDB files directly.
    """
    if (platform_name or os.name) != "nt":
        raise DirectVortexMigrationError(
            "Direct MO2 → Vortex migration is only supported on Windows. Use the .mvtb handoff on this system."
        )
    game_id = str(game_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", game_id):
        raise ValueError(f"Invalid Vortex game ID: {game_id!r}")
    source_root = (
        Path(source_instance).expanduser().resolve()
        if source_mods_root is not None else resolve_mo2_instance(source_instance)
    )
    source_mods_root_path = (
        Path(source_mods_root).expanduser().resolve()
        if source_mods_root is not None else Path(mo2_instance_paths(source_root)["mods"]).resolve()
    )
    target_root = resolve_vortex_user_data_folder(target_user_data)
    if not target_root.is_dir():
        raise FileNotFoundError(f"Vortex user-data folder does not exist: {target_root}")
    if "programdata" in str(target_root).casefold():
        raise DirectVortexMigrationError(
            "Vortex Shared mode is not supported by direct migration. Select the normal per-user Vortex data folder."
        )
    db_dir = target_root / "state.v2"
    if not (db_dir.is_dir() or db_dir.is_file()):
        raise FileNotFoundError(f"Vortex state database was not found: {db_dir}")
    database_format = "leveldb-directory" if db_dir.is_dir() else "duckdb-file"
    logger.info(
        "Vortex state.v2 selected for read/write: path=%s format=%s write_method=Vortex CLI --merge",
        db_dir, database_format,
    )

    logger.info("Direct migration preflight: source=%s source_mods=%s VortexUserData=%s game=%s", source_root, source_mods_root_path, target_root, game_id)
    required_manager_set = {
        str(name).strip().casefold() for name in (required_managers or ("MO2", "Vortex"))
        if str(name).strip()
    }
    running_managers = [
        name for name in find_running_mod_managers(runner, platform_name=platform_name or os.name)
        if name.casefold() in required_manager_set
    ]
    if ("vortex" in required_manager_set and running_check is not None
            and running_check(runner) and "Vortex" not in running_managers):
        # Preserve the established injectable Vortex-only guard for API callers/tests.
        running_managers.append("Vortex")
    if len(running_managers) == 1:
        manager = running_managers[0]
        raise DirectVortexMigrationError(
            f"{manager} is still open. Close {manager} completely, including background processes, before direct migration."
        )
    if running_managers:
        raise DirectVortexMigrationError(
            ", ".join(running_managers) + " are still open. Close the listed mod managers completely before direct migration."
        )

    # Vortex documents that an orphaned state.v2/LOCK file can block startup
    # with "Vortex seems to be running already" even when no process is visible.
    # Remove it only after the manager-process check above confirms Vortex closed.
    if runner is subprocess.run:
        clear_stale_vortex_leveldb_lock(
            target_root, logger, runner=runner, platform_name=platform_name or os.name
        )

    if preflight is None:
        preflight = validate_manual_vortex_backup(
            target_root, logger, max_snapshot_age_hours=max_snapshot_age_hours,
            vortex_executable=vortex_executable, runner=runner,
        )
    elif preflight.target_root.resolve() != target_root.resolve():
        raise DirectVortexMigrationError(
            "The pre-checked Vortex backup belongs to a different Vortex user-data folder. "
            "Run the preflight again before transferring."
        )
    snapshot = preflight.snapshot
    if not snapshot.path.is_file():
        raise DirectVortexMigrationError(
            "The validated Vortex JSON merge base is no longer available. "
            "Create a new backup via Home > Settings > Workarounds > Create backup and retry."
        )
    if snapshot.path.stat().st_mtime_ns != preflight.backup_mtime_ns:
        raise DirectVortexMigrationError(
            "The validated Vortex JSON merge base changed after its safety check. "
            "Reopen the transfer workflow and run the preflight again before transferring."
        )
    # The 24-hour limit (for user snapshots) or fresh native state.v2 export
    # was checked before source export/staging. Do not rediscover/re-age the merge
    # base halfway through the worker; only guard against
    # the validated file being removed or replaced after that early check.
    state = preflight.state
    if not isinstance(state.get("persistent"), dict) or not isinstance(state.get("settings"), dict):
        raise DirectVortexMigrationError("The selected Vortex full backup is missing persistent/settings state sections.")

    executable = discover_vortex_executable(vortex_executable)
    logger.info("Using Vortex executable: %s", executable)
    help_result = runner([str(executable), "--help"], capture_output=True, text=True,
                         timeout=30, check=False,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if runner is subprocess.run:
        # A previous --help/launcher attempt can leave the LevelDB lock marker
        # behind even though the process has exited. Clean it before staging.
        clear_stale_vortex_leveldb_lock(
            target_root, logger, runner=runner, platform_name=platform_name or os.name
        )
    help_text = f"{getattr(help_result, 'stdout', '')}\n{getattr(help_result, 'stderr', '')}"
    if getattr(help_result, "returncode", 1) != 0 or "--merge" not in help_text or "--user-data" not in help_text:
        raise DirectVortexMigrationError(
            "The installed Vortex CLI did not confirm support for --merge and --user-data. "
            "No mod files or Vortex data were changed."
        )

    resolved_bundle_path = Path(bundle_path).expanduser().resolve()
    if bundle_data is None:
        manifest = _extract_manifest(resolved_bundle_path, logger)
        bundle_members = _extract_bundle_members(resolved_bundle_path)
    else:
        manifest, bundle_members = bundle_data
        if not isinstance(manifest, dict) or not isinstance(bundle_members, dict):
            raise ValueError("The prevalidated bundle data is malformed.")
    manifest_game = str((manifest.get("game") or {}).get("domain") or "")
    game_id = _resolve_vortex_game_id(state, game_id, manifest_game)
    persistent_state = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    settings_state = state.get("settings") if isinstance(state.get("settings"), dict) else {}
    previous_profile_settings = settings_state.get("profiles") if isinstance(settings_state.get("profiles"), dict) else {}
    previous_active_profile_id = previous_profile_settings.get("activeProfileId")
    previous_last_active_profiles = previous_profile_settings.get("lastActiveProfile", {})
    if not isinstance(previous_last_active_profiles, dict):
        previous_last_active_profiles = {}
    previous_last_active_profile_id = previous_last_active_profiles.get(game_id)
    game_mode_state = settings_state.get("gameMode") if isinstance(settings_state.get("gameMode"), dict) else {}
    previous_current_game = game_mode_state.get("current")
    discovered_games = game_mode_state.get("discovered") if isinstance(game_mode_state.get("discovered"), dict) else {}
    game_entry = discovered_games.get(game_id, {}) if isinstance(discovered_games.get(game_id), dict) else {}
    logger.info("Resolved Vortex internal game ID: %s (MO2 export domain=%s)", game_id, manifest_game)
    safe_name = _safe_profile_name(target_profile_name)
    staging_root = _resolve_staging_folder(state, target_root, game_id)
    staging_root = _validate_staging_folder_outside_vortex_installation(
        staging_root, executable, logger, game_directory=game_entry.get("path"),
        vortex_user_data=target_root,
    )
    source_manager = str((manifest.get("source") or {}).get("manager") or "mo2").casefold()
    loot_member = selected_loot_userlist_member(manifest, bundle_members)
    loot_userlist_document = load_selected_loot_userlist_document(manifest, bundle_members, logger)
    raw_transfer_selection = manifest.get("extensions", {}).get("transferSelection", {})
    transfer_selection = normalize_selection(raw_transfer_selection if isinstance(raw_transfer_selection, dict) else {})
    loot_rules_selected = transfer_selection["loot_userlist"]
    if loot_member is not None:
        logger.info(
            "LOOT Rules selected with a userlist payload; the file will be applied to the new profile and "
            "features.local_loot_rules will be enabled: %s", loot_member
        )
    elif loot_rules_selected:
        logger.info(
            "LOOT Rules selected but the bundle contains no userlist.yaml; "
            "features.local_loot_rules will still be enabled, with no custom userlist imported"
        )
    else:
        logger.info("LOOT Rules not selected; features.local_loot_rules will be disabled on the new profile")
    source_mods_root = source_mods_root_path
    if source_manager == "mo2":
        try:
            staging_resolved = staging_root.resolve()
            if (staging_resolved == source_mods_root
                    or source_mods_root in staging_resolved.parents
                    or staging_resolved in source_mods_root.parents):
                raise DirectVortexMigrationError(
                    "Vortex staging folder and the source MO2 mods directory must not overlap. "
                    "Choose a separate Vortex staging path before migrating."
                )
        except OSError as exc:
            raise DirectVortexMigrationError(f"Could not validate the source/destination staging paths: {exc}") from exc
    else:
        logger.info("Vortex -> Vortex source staging directory: %s", source_mods_root)
    staging_resolved = staging_root.resolve()
    db_resolved = db_dir.resolve()
    if (staging_resolved == target_root.resolve() or staging_resolved == db_resolved
            or db_resolved in staging_resolved.parents or staging_resolved in db_resolved.parents):
        raise DirectVortexMigrationError(
            "The Vortex staging folder overlaps the state.v2 database directory. "
            "Choose a separate staging folder; no transfer data has been changed."
        )
    if target_root.resolve() in staging_resolved.parents:
        logger.info(
            "Vortex staging folder is inside the Vortex user-data directory: %s "
            "(this can be a supported per-game staging layout; state.v2 remains separate)",
            staging_resolved,
        )

    requested_timestamp_ms = now_ms or int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    # The Bridge deliberately does not use Vortex's --profile switch.
    # It changes selection but does not guarantee deployment; users select
    # the imported profile themselves and explicitly run Deploy Mods.
    required_cli_options = ["--merge", "--user-data"]
    missing_cli_options = [item for item in required_cli_options if item not in help_text]
    if missing_cli_options:
        raise DirectVortexMigrationError(
            "The installed Vortex CLI does not advertise required options: " + ", ".join(missing_cli_options)
            + ". No mod files or Vortex data were changed."
        )

    patch, report, temporary_folders, _new_mods = _prepare_mod_entries(
        manifest, source_root, state, game_id, staging_root, safe_name, use_hardlinks, logger,
        timestamp_ms=requested_timestamp_ms, include_mod_rules=include_mod_rules,
        include_mod_files=include_mod_files, progress_callback=progress_callback,
        defer_profile_activation=True,
        overwrite_existing_profile=overwrite_existing_profile,
        source_mods_root_override=source_mods_root,
        matching_rows=matching_rows,
        loot_userlist_document=loot_userlist_document,
        target_user_data_root=target_root,
        source_download_directory=source_download_directory,
        include_mo2_file_conflict_rules=include_mo2_file_conflict_rules,
        cancel_check=cancel_check,
    )
    if report.get("overwroteExistingProfile"):
        if snapshot.kind not in {"bridge-generated-leveldb-json", "bridge-generated-vortex-cli-json"}:
            for temporary in temporary_folders:
                shutil.rmtree(temporary, ignore_errors=True)
            raise DirectVortexMigrationError(
                "Overwriting an existing Vortex profile requires a fresh state.v2 snapshot. "
                "The selected JSON backup may be stale, so the Bridge will not rebuild the complete profiles hive from it."
            )
        patch = _profile_overwrite_patch(state, patch, str(report["profileId"]))
    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    # Keep all Bridge-created backup artifacts together beside the portable app.
    # The rollback snapshot is a folder (state.v2 + validated JSON merge base),
    # while the user-facing manager backup is a .mvtbackup file in this same folder.
    from .backup_manager import default_backup_directory
    backup_root = default_backup_directory() / f"before_mo2_transfer_{now}"
    patch_file = target_root / "MO2_Vortex_Transfer_Temp" / f"mo2_profile_{now}.json"
    state_backup_copy = backup_root / "state.v2"
    snapshot_backup_copy = backup_root / snapshot.path.name
    created_folders: list[Path] = []
    replaced_staging_folders: list[tuple[Path, Path]] = []
    created_profile_dir: Path | None = None
    replaced_profile_dir_backup: Path | None = None
    backup_created = False
    readback_repair_rows = 0
    try:
        patch_file.parent.mkdir(parents=True, exist_ok=True)
        backup_root.mkdir(parents=True, exist_ok=False)
        backup_database_items = _copy_vortex_state_database(db_dir, state_backup_copy)
        shutil.copy2(snapshot.path, snapshot_backup_copy)
        backup_created = True
        logger.info(
            "Created Vortex rollback backup: %s (database_format=%s copied_items=%s)",
            backup_root, database_format, backup_database_items,
        )

        staging_root.mkdir(parents=True, exist_ok=True)
        created_folders, replaced_staging_folders = _commit_staged_mod_folders(
            temporary_folders, report, staging_root, backup_root, logger,
        )

        # Vortex keeps profile-scoped game files in <user-data>/<game>/profiles/<profile-id>.
        # Writing the MO2 plugin lists there preserves them with the newly-created profile;
        # Vortex remains responsible for syncing them to the game's active local AppData files.
        source_profile = (manifest.get("profiles") or [{}])[0]
        profile_settings = source_profile.get("settings") if isinstance(source_profile.get("settings"), dict) else {}
        profile_meta = profile_data_metadata(source_profile)
        has_profile_payload = bool(
            profile_meta.get("saveFiles") or profile_meta.get("gameSettingsFiles")
            or profile_meta.get("pluginOrderFiles")
            or source_profile.get("pluginOrder")
            or (isinstance(profile_settings.get("pluginsTxt"), str) and profile_settings.get("pluginsTxt").strip())
            or bool(loot_member)
        )
        plugin_order_written = 0
        plugins_txt_written = False
        profile_data_restore: dict[str, Any] = {"saveFilesWritten": 0, "gameSettingsWritten": 0}
        if has_profile_payload:
            profile_dir_candidate = target_root / game_id / "profiles" / report["profileId"]
            profile_dir_candidate.parent.mkdir(parents=True, exist_ok=True)
            replaced_profile_dir_backup = _backup_existing_vortex_profile_directory(
                profile_dir_candidate, backup_root, overwrite_existing_profile, logger,
            )
            if replaced_profile_dir_backup is not None:
                # Preserve all old profile-scoped files first, then replace the
                # folder contents with the selected MO2 payload. The saved path
                # is already registered for rollback if removal/creation fails.
                shutil.rmtree(profile_dir_candidate)
            profile_dir_candidate.mkdir(parents=False, exist_ok=False)
            created_profile_dir = profile_dir_candidate
            profile_data_restore = write_profile_payload_to_vortex(
                target_root, game_id, str(game_entry.get("name") or game_id), report["profileId"],
                created_profile_dir, source_profile, bundle_members,
                manifest.get("extensions", {}).get("transferSelection", {}), logger,
                loot_member=loot_member,
            )
            plugin_order_written = int(profile_data_restore.get("pluginOrderWritten", 0) or 0)
            plugins_txt_written = bool(profile_data_restore.get("pluginActivationImported"))
        logger.info(
            "Prepared Vortex profile-scoped plugin data: plugins.txt=%s loadorder_entries=%d files=%d",
            plugins_txt_written, plugin_order_written,
            int(profile_data_restore.get("pluginOrderFilesWritten", 0) or 0),
        )
        loot_import_result = (profile_data_restore.get("lootImport")
                              if isinstance(profile_data_restore.get("lootImport"), dict)
                              else {"status": "not_selected_or_not_in_bundle", "written": False})
        if loot_import_result.get("status") in {"target_not_found", "merge_failed", "cycle_detected"}:
            profile_record = patch.get("persistent", {}).get("profiles", {}).get(report["profileId"], {})
            _set_profile_feature(profile_record, "local_loot_rules", False)
            logger.warning(
                "LOOT Rules could not be applied; features.local_loot_rules was disabled on the target profile: %s",
                loot_import_issue_message(loot_import_result),
            )
        # --merge takes a Vortex backup document. Build a complete state
        # from the fresh snapshot, then add only the new profile and mod data.
        # Active profile/game settings are intentionally left untouched.
        duplicate_cleanup = report.get("duplicateModCleanup") if isinstance(report.get("duplicateModCleanup"), dict) else {}
        duplicate_delete_prefixes = [str(value) for value in duplicate_cleanup.get("deletePrefixes", []) if str(value)]
        if duplicate_delete_prefixes:
            if snapshot.kind != "bridge-generated-leveldb-json":
                raise DirectVortexMigrationError(
                    "Duplicate Vortex mod records were identified, but the selected merge base was not freshly "
                    "exported from state.v2. Refusing to delete records from a possibly stale snapshot."
                )
            ensure_mod_managers_closed(runner=runner, platform_name=platform_name or os.name, manager_names=required_manager_set)
            if runner is subprocess.run and (platform_name or os.name) == "nt":
                clear_stale_vortex_leveldb_lock(target_root, logger, runner=runner, platform_name="nt")
            cleanup_patch = duplicate_cleanup.get("patch") if isinstance(duplicate_cleanup.get("patch"), dict) else {}
            cleanup_rows = write_vortex_leveldb_cleanup(
                target_root, cleanup_patch, duplicate_delete_prefixes, logger, db_factory=db_factory,
            )
            logger.info(
                "Removed %d duplicate persistent.mods records in one atomic LevelDB cleanup batch before CLI merge: rows=%d; staging folders and archives were retained",
                len(duplicate_cleanup.get("removedModKeys", [])), cleanup_rows,
            )
            # The in-memory ``state`` was canonicalized by _prepare_mod_entries.
            # Merge the transfer patch over this cleaned full state so the CLI
            # cannot reintroduce deleted dictionary keys from an old snapshot.
            merge_document = deepcopy(state)
            _merge_vortex_transfer_state(merge_document, patch, replace_profiles=bool(report.get("overwroteExistingProfile")))
        else:
            merge_document = _merge_backup_document(
                snapshot.path, patch, replace_profiles=bool(report.get("overwroteExistingProfile")),
            )
        merge_payload_size = _write_compact_merge_document(patch_file, merge_document)
        persistent_patch = patch.get("persistent") if isinstance(patch.get("persistent"), dict) else {}
        profile_patch = persistent_patch.get("profiles") if isinstance(persistent_patch.get("profiles"), dict) else {}
        mods_patch_root = persistent_patch.get("mods") if isinstance(persistent_patch.get("mods"), dict) else {}
        mods_patch = mods_patch_root.get(game_id) if isinstance(mods_patch_root.get(game_id), dict) else {}
        download_patch = persistent_patch.get("downloads") if isinstance(persistent_patch.get("downloads"), dict) else {}
        logger.info(
            "Vortex CLI payload packaged as one complete --merge document: profiles=%d mod_records=%d download_branches=%d json_bytes=%d (stream-written, compact JSON); one Vortex merge launch is used for the entire transfer",
            len(profile_patch), len(mods_patch), len(download_patch), merge_payload_size,
        )

        if report.get("overwroteExistingProfile"):
            # Vortex's --merge operation merges dictionary leaves. Delete the old
            # profile branch first so stale modState members and old feature keys
            # cannot survive the overwrite. The complete state.v2 backup above
            # makes this operation rollback-safe.
            if not db_dir.is_dir():
                raise DirectVortexMigrationError(
                    "A confirmed existing-profile overwrite currently requires the LevelDB-directory backend. "
                    "The file-backed Vortex database cannot safely clear the profile hive through the LevelDB cleanup path."
                )
            profile_prefix = "persistent###profiles"
            try:
                deleted_rows = write_vortex_leveldb_cleanup(
                    target_root, {}, [profile_prefix], logger, db_factory=db_factory,
                )
            except VortexLevelDBError as exc:
                raise DirectVortexMigrationError(
                    "The existing Vortex profile could not be cleared safely before --merge; "
                    "the transfer was stopped and the original profile was left intact. " + str(exc)
                ) from exc
            logger.info(
                "Removed the previous profiles hive before Vortex CLI overwrite: selected_profile=%s deleted_rows=%d; full profiles map will be re-applied",
                report["profileId"], deleted_rows,
            )

        command = [str(executable), "--merge", str(patch_file), "--user-data", str(target_root)]
        if runner is subprocess.run and (platform_name or os.name) == "nt":
            # Staging may take a while. Re-check immediately before handing
            # control back to Vortex so a newly-started instance is not hidden
            # behind a stale lock warning or accidentally overwritten.
            clear_stale_vortex_leveldb_lock(
                target_root, logger, runner=runner, platform_name="nt"
            )
        logger.info(
            "Applying Vortex CLI --merge (mods=%d profile=%s, merge_document_size=%d bytes)",
            report["modsInProfile"], report["profileId"], patch_file.stat().st_size,
        )
        cli_merge_started = time.perf_counter()
        if runner is subprocess.run:
            merge_result = _run_vortex_merge_cli(
                command, db_dir, executable, logger, process_factory=launcher,
                start_minimized="--start-minimized" in help_text,
                cancel_check=cancel_check,
            )
            # Preflight guaranteed Vortex was closed. Any Vortex process still
            # present now belongs to the merge launch (or its Electron children).
            if (platform_name or os.name) == "nt":
                remaining_managers = find_running_mod_managers(platform_name="nt")
                if "Vortex" in remaining_managers:
                    raise _VortexMergeProcessError(
                        "The Vortex merge window closed, but a Vortex background process is still running. "
                        "It may be minimized in the system tray. Choose the Vortex tray icon > Exit/Quit, then retry. "
                        "Read-back and rollback are blocked until Vortex is fully closed.",
                        process_stopped=False,
                    )
                clear_stale_vortex_leveldb_lock(
                    target_root, logger, runner=runner, platform_name="nt"
                )
        else:
            # Injectable synchronous runner is retained for deterministic unit tests
            # and API integrations. Production uses the monitored Popen lifecycle above.
            merge_result = runner(
                command, capture_output=True, text=True, timeout=240, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        if getattr(merge_result, "returncode", 1) != 0:
            raise DirectVortexMigrationError(
                "Vortex --merge failed with exit code "
                f"{getattr(merge_result, 'returncode', 'unknown')}: "
                f"{str(getattr(merge_result, 'stderr', '') or getattr(merge_result, 'stdout', '')).strip()[:1200]}"
            )
        logger.info(
            "Vortex CLI --merge phase completed: elapsed=%.3fs payload_bytes=%d mods_in_profile=%d",
            time.perf_counter() - cli_merge_started, merge_payload_size, report["modsInProfile"],
        )

        # Verify profile metadata, per-profile enablement and the actual game mod
        # records independently. This avoids false failures from a long/partial
        # console dump of one large profile object.
        expected_mod_keys = sorted(set(report["modStorageKeyBySourceRef"].values()))
        logger.info(
            "Phase 5/6: Reading the imported Vortex profile back from state.v2 and checking its profile/mod references."
        )
        readback_started = time.perf_counter()
        readback = _verify_vortex_profile_readback(
            runner, executable, target_root, report["profileId"], safe_name,
            game_id, expected_mod_keys, logger, platform_name=platform_name or os.name,
            expected_profile_features=_profile_feature_values(
                patch.get("persistent", {}).get("profiles", {}).get(report["profileId"], {})
            ),
            expected_dependencies=report.get("dependenciesByModKey", {}),
            expected_mod_rules=report.get("modRulesByModKey", {}),
            expected_mod_metadata=report.get("modMetadataByModKey", {}),
            db_factory=db_factory,
            prefer_leveldb=(db_dir.is_dir() and runner is subprocess.run and (platform_name or os.name) == "nt"),
            manager_names=required_manager_set,
        )
        logger.info("Vortex destination records are not auto-consolidated or deleted; configured Mod Matching alone determines reuse.")

        logger.info(
            "Phase 6/6: Verifying the read-back against the intended transfer payload. "
            "Vortex post-merge readback phase completed: elapsed=%.3fs verified_mod_records=%d",
            time.perf_counter() - readback_started,
            len(readback.get("mod_records", {})) if isinstance(readback.get("mod_records"), dict) else 0,
        )

        def _readback_passes(value: dict[str, Any]) -> bool:
            return not (
                not value["profile_ok"] or not value["profile_name_ok"]
                or not value["profile_game_ok"] or not value["profile_features_ok"]
                or value["missing_profile_keys"]
                or (report.get("overwroteExistingProfile") and value.get("unexpected_profile_keys"))
                or not value["mod_records_verified"]
                or value["missing_record_keys"] or value["dependency_mismatches"]
                or value.get("mod_rule_mismatches") or value.get("mod_metadata_mismatches")
                or not _vortex_order_rule_readback_ok(value)
            )

        # Vortex --merge can return exit code 0 while a particular build only
        # persists part of a large profile/catalog merge. If the read-back is
        # incomplete but every missing item is explicitly present in this
        # transfer's already-validated patch, repair that exact patch with one
        # atomic LevelDB batch. The pre-transfer snapshot remains the rollback
        # source, and verification is repeated before the transfer can succeed.
        if (db_dir.is_dir() and not _readback_passes(readback)
                and _cli_merge_readback_patch_is_repairable(
                    readback, patch, game_id, report["profileId"], expected_mod_keys,
                )):
            if runner is subprocess.run and (platform_name or os.name) == "nt":
                ensure_mod_managers_closed(runner=runner, platform_name="nt", manager_names=required_manager_set)
                clear_stale_vortex_leveldb_lock(
                    target_root, logger, runner=runner, platform_name="nt"
                )
            readback_repair_rows = write_vortex_leveldb_patch(
                target_root, patch, logger, db_factory=db_factory,
            )
            if readback_repair_rows <= 0:
                raise DirectVortexMigrationError(
                    "Vortex --merge read-back was incomplete and the guarded LevelDB repair wrote no rows."
                )
            logger.info(
                "Vortex --merge read-back was partial; applied %d rows from the validated transfer patch "
                "through one atomic state.v2 write batch and will verify again",
                readback_repair_rows,
            )
            readback = _verify_vortex_profile_readback(
                runner, executable, target_root, report["profileId"], safe_name,
                game_id, expected_mod_keys, logger, platform_name=platform_name or os.name,
                expected_profile_features=_profile_feature_values(
                    patch.get("persistent", {}).get("profiles", {}).get(report["profileId"], {})
                ),
                expected_dependencies=report.get("dependenciesByModKey", {}),
                expected_mod_rules=report.get("modRulesByModKey", {}),
                expected_mod_metadata=report.get("modMetadataByModKey", {}),
                db_factory=db_factory,
                prefer_leveldb=(db_dir.is_dir() and runner is subprocess.run and (platform_name or os.name) == "nt"),
                manager_names=required_manager_set,
            )
            if _readback_passes(readback):
                logger.info(
                    "Vortex profile read-back passed after guarded atomic LevelDB repair: rows_written=%d",
                    readback_repair_rows,
                )

        if (not readback["profile_ok"] or not readback["profile_name_ok"]
                or not readback["profile_game_ok"] or not readback["profile_features_ok"]
                or readback["missing_profile_keys"]
                or not readback["mod_records_verified"]
                or readback["missing_record_keys"] or readback["dependency_mismatches"]
                or readback.get("mod_rule_mismatches") or readback.get("mod_metadata_mismatches")
                or not _vortex_order_rule_readback_ok(readback)):
            missing_profile = readback["missing_profile_keys"]
            missing_records = readback["missing_record_keys"]
            failures = []
            if not readback["profile_ok"]:
                failures.append("profile record is absent or unreadable")
            if not readback["profile_name_ok"]:
                failures.append("profile name does not match")
            if not readback["profile_game_ok"]:
                failures.append("profile gameId does not match")
            if not readback["profile_features_ok"]:
                failures.append(
                    "profile values.features do not match the selected profile-data flags: "
                    f"{readback['profile_features_mismatches']}"
                )
            if missing_profile:
                failures.append(f"{len(missing_profile)} Vortex mod keys missing from profile.modState: {', '.join(missing_profile[:10])}")
            if not readback["mod_records_verified"]:
                failures.append(
                    "persistent.mods read-back could not be verified; the missing-mod count is unknown: "
                    + str(readback.get("mod_records_verification_error") or "no parser/reader result")
                )
            elif missing_records:
                failures.append(f"{len(missing_records)} Vortex mod keys missing from persistent.mods[{game_id}]: {', '.join(missing_records[:10])}")
            if readback["dependency_mismatches"]:
                failures.append(
                    f"{len(readback['dependency_mismatches'])} mod dependency records differ or are missing: "
                    + ", ".join(readback["dependency_mismatches"][:10])
                )
            if readback.get("mod_rule_mismatches"):
                failures.append(
                    f"{len(readback['mod_rule_mismatches'])} Vortex mod rule records differ from the expected dependency/ordering rules: "
                    + ", ".join(readback["mod_rule_mismatches"][:10])
                )
            if readback.get("mod_metadata_mismatches"):
                failures.append(
                    f"{len(readback['mod_metadata_mismatches'])} Vortex dependency metadata fields differ from the expected source values: "
                    + ", ".join(readback["mod_metadata_mismatches"][:10])
                )
            edge_missing = readback.get("order_rule_edge_mismatches") or []
            edge_unexpected = readback.get("order_rule_edge_unexpected") or []
            if edge_missing or edge_unexpected:
                failures.append(
                    f"Vortex direct before/after rule read-back differs: missing={len(edge_missing)} "
                    f"{edge_missing[:10]}, unexpected={len(edge_unexpected)} {edge_unexpected[:10]}"
                )
            raise DirectVortexMigrationError(
                "Vortex --merge returned successfully, but read-back verification found inconsistencies: "
                + "; ".join(failures)
                + ". The database backup and created staging folders will be restored automatically."
            )

        if runner is subprocess.run and (platform_name or os.name) == "nt":
            clear_stale_vortex_leveldb_lock(
                target_root, logger, runner=runner, platform_name=platform_name or os.name
            )
        active_profile_path = "settings.profiles.activeProfileId"
        active_game_path = "settings.gameMode.current"
        last_active_profile_path = f"settings.profiles.lastActiveProfile.{game_id}"

        def _read_and_verify_preserved_setting(path: str, expected_value: Any) -> tuple[Any, str, bool]:
            # Do not start another Vortex/Electron process just to read settings.
            # The merge process was already checked as closed above; state.v2 is
            # the authoritative source for preserving the user's current choice.
            if runner is subprocess.run and (platform_name or os.name) == "nt":
                try:
                    ensure_mod_managers_closed(runner=runner, platform_name="nt", manager_names=required_manager_set)
                    clear_stale_vortex_leveldb_lock(
                        target_root, logger, runner=runner, platform_name="nt"
                    )
                    value = _read_vortex_setting_value_from_leveldb(
                        target_root, path, logger, db_factory=db_factory,
                    )
                    source = "state.v2 read-only verification"
                except Exception as exc:
                    logger.warning(
                        "Could not verify preserved Vortex setting %s directly from state.v2: %s",
                        path, exc,
                    )
                    return None, "state.v2 unavailable", False
                return value, source, value == expected_value

            check = runner(
                _vortex_get_command(executable, target_root, path),
                capture_output=True, text=True, timeout=60, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            value, _text, parsed = _decode_vortex_cli_value(check, path)
            source = "vortex-cli"
            if not parsed or value != expected_value:
                try:
                    value = _read_vortex_setting_value_from_leveldb(
                        target_root, path, logger, db_factory=db_factory,
                    )
                    source = "state.v2 read-only fallback"
                except Exception as exc:
                    logger.warning(
                        "Could not verify preserved Vortex setting %s via state.v2 fallback: %s",
                        path, exc,
                    )
                    return value, source, False
            return value, source, value == expected_value

        active_profile_value, active_profile_source, active_profile_ok = _read_and_verify_preserved_setting(
            active_profile_path, previous_active_profile_id,
        )
        active_game_value, active_game_source, active_game_ok = _read_and_verify_preserved_setting(
            active_game_path, previous_current_game,
        )
        last_active_value, last_active_source, last_active_ok = _read_and_verify_preserved_setting(
            last_active_profile_path, previous_last_active_profile_id,
        )
        if not active_profile_ok or not active_game_ok or not last_active_ok:
            raise DirectVortexMigrationError(
                "The profile and mods were merged, but the Bridge could not verify that Vortex's previous "
                "active profile/game selection remained unchanged. "
                f"active_profile_preserved={active_profile_ok} (source={active_profile_source}), "
                f"last_active_profile_preserved={last_active_ok} (source={last_active_source}), "
                f"active_game_preserved={active_game_ok} (source={active_game_source}). "
                "The database backup will be restored automatically."
            )
        logger.info(
            "Verified manual profile-selection policy: previous active profile, per-game last-active profile "
            "and active game were preserved (sources=%s/%s/%s)",
            active_profile_source, last_active_source, active_game_source,
        )
        logger.info(
            "Verified new Vortex profile and mod records while preserving the previous active selection; "
            "the imported profile must be selected manually and deployed from Vortex",
        )
        trace_sample = report.get("transferTraceSample")
        trace_target_key = str(trace_sample.get("targetKey") or "") if isinstance(trace_sample, dict) else ""
        trace_target_record = (readback.get("mod_records", {}).get(trace_target_key)
                               if trace_target_key and isinstance(readback.get("mod_records"), dict) else None)
        _log_transfer_sample_trace(
            logger, trace_sample, trace_target_record,
            source_manager=source_manager, target_manager="Vortex",
            verification_phase="Vortex CLI --get readback",
        )

        # Profile Transfer performs a separate quick structure-only manifest
        # check in its final progress phase. The exhaustive per-file inspector
        # remains reserved for Delete & Clean.
        final_patch_info = {
            "status": "created",
            "operation": "direct_mo2_to_vortex",
            "targetProfile": safe_name,
            "targetProfileId": report["profileId"],
            "targetUserData": str(target_root),
            "gameDirectory": str(game_entry.get("path") or ""),
            "stagingFolder": str(staging_root),
            "backupFolder": str(backup_root),
            "modsCreated": report["modsCreated"],
            "modsReused": report["modsReused"],
            "modsUpdated": report.get("modsUpdated", 0),
            "duplicateModsRemoved": report.get("duplicateModCleanup", {}).get("removedCount", 0),
            "modsDeduplicatedInTransfer": report.get("modsDeduplicatedInTransfer", 0),
            "duplicateModKeysRemoved": list(report.get("duplicateModCleanup", {}).get("removedModKeys", [])),
            "modsSkippedNoFileTransfer": report.get("modsSkippedNoFileTransfer", 0),
            "modFilesIncluded": report.get("modFilesIncluded", False),
            "modsInProfile": report["modsInProfile"],
            "categoriesCreated": report.get("categoriesCreated", 0),
            "categoriesReused": report.get("categoriesReused", 0),
            "sourceActiveMods": report.get("sourceActiveMods", report["modsInProfile"]),
            "sourceDisabledMods": report.get("sourceDisabledMods", 0),
            "sourceProfileMembers": report.get("sourceProfileMembers", report["modsInProfile"]),
            "modsSkipped": report.get("modsSkipped", 0),
            "filesLinked": report["filesLinked"],
            "filesCopied": report["filesCopied"],
            "bytesStaged": report["bytesStaged"],
            "conflictRulesCreated": report["conflictRulesCreated"],
            "preservedVortexRulesAdded": report.get("preservedVortexRulesAdded", 0),
            "preservedVortexRulesSkipped": report.get("preservedVortexRulesSkipped", 0),
            "vortexRuleRebuildDiagnostics": report.get("vortexRuleRebuildDiagnostics", {}),
            "mo2OverwriteRulesSkippedByRuleConflict": report.get("mo2OverwriteRulesSkippedByRuleConflict", 0),
            "archiveDownloadRowsCreated": report.get("archiveDownloadRowsCreated", 0),
            "archiveDownloadRowsQueued": report.get("archiveDownloadRowsQueued", 0),
            "archiveDownloadRowsInvalid": report.get("archiveDownloadRowsInvalid", 0),
            "archiveDownloadRowsUpdated": report.get("archiveDownloadRowsUpdated", 0),
            "archiveLinksCreated": report.get("archiveLinksCreated", 0),
            "archiveLinksReused": report.get("archiveLinksReused", 0),
            "archiveFilesCopied": report.get("archiveFilesCopied", 0),
            "archiveFilesReused": report.get("archiveFilesReused", 0),
            "archiveFilesMissingOrUnverified": report.get("archiveFilesMissingOrUnverified", 0),
            "archiveFileMappings": deepcopy(report.get("archiveFileMappings", {})),
            "vortexDownloadDirectory": report.get("vortexDownloadDirectory"),
            "dependenciesSelected": report.get("dependenciesSelected", False),
            "dependenciesKnownMods": report.get("dependenciesKnownMods", 0),
            "dependenciesKnownEntries": report.get("dependenciesKnownEntries", 0),
            "dependencyResolution": deepcopy(report.get("dependencyResolution", {})),
            "dependencyReconciliationFiles": deepcopy(report.get("dependencyReconciliationFiles", {})),
            "dependenciesVerified": readback.get("dependencies_verified", 0),
            "dependencyMismatches": list(readback.get("dependency_mismatches", [])),
            "dependenciesUnverifiedMods": report.get("dependenciesUnverifiedMods", 0),
            "conflictRulesAlreadyRepresented": report.get("conflictRulesAlreadyRepresented", 0),
            "conflictRulesSkippedExistingCycle": report.get("conflictRulesSkippedExistingCycle", 0),
            "conflictingFilePaths": report["conflictingFilePaths"],
            "mo2OverwriteAnalysisStatus": (report.get("mo2OverwriteAnalysis") or {}).get("status"),
            "mo2OverwriteAnalyzedPairs": len((report.get("mo2OverwriteAnalysis") or {}).get("pairs", [])),
            "mo2OverwriteConflictingFilePaths": (report.get("mo2OverwriteAnalysis") or {}).get("conflictingFilePaths", 0),
            "mo2OverwriteRulesCreated": report.get("mo2OverwriteRulesCreated", 0),
            "mo2OverwriteRulesAlreadyRepresented": report.get("mo2OverwriteRulesAlreadyRepresented", 0),
            "preservedVortexRulesSkippedByMo2OverwriteEvidence": report.get("preservedVortexRulesSkippedByMo2OverwriteEvidence", 0),
            "mo2OverwriteRuleConflicts": deepcopy(report.get("mo2OverwriteRuleConflicts", [])),
            "pluginOrderWritten": plugin_order_written,
            "pluginActivationImported": plugins_txt_written,
            "pluginActivationVerified": bool(profile_data_restore.get("pluginActivationVerified")),
            "pluginOrderVerified": bool(profile_data_restore.get("pluginOrderVerified")),
            "profileDataRestore": dict(profile_data_restore),
            "lootImport": loot_import_result,
            "lootRulesWritten": bool(loot_import_result.get("written")),
            "lootRulesTarget": loot_import_result.get("target"),
            "lootRulesEnabledForProfile": bool(
                _profile_feature_values(
                    patch.get("persistent", {}).get("profiles", {}).get(report["profileId"], {})
                ).get("local_loot_rules")
            ),
            "unrepresentedConflictPairs": report["unrepresentedConflictPairs"],
            "hiddenMO2FilesExcluded": report["skippedMoHidden"],
            "skippedReparsePoints": report["skippedLinks"],
            "vortexStateModified": True,
            "vortexMergeVerified": True,
            "cliMergeReadbackRepairRows": readback_repair_rows,
            "cliMergeReadbackRepairUsed": bool(readback_repair_rows),
            "activeProfileVerificationSource": active_profile_source,
            "activeGameVerificationSource": active_game_source,
            "manualVortexStepsRequired": True,
            "manualDeploymentRequired": True,
            "manualProfileSelectionRequired": True,
            "profileActivationDeferredToUser": True,
            "previousActiveProfileIdPreserved": previous_active_profile_id,
            "previousLastActiveProfileIdPreserved": previous_last_active_profile_id,
            "previousGameModePreserved": previous_current_game,
            "notes": [
                (
                    "A complete merged JSON state based on the fresh Vortex backup was applied by Vortex.exe --merge; "
                    "no direct LevelDB repair was needed."
                    if not readback_repair_rows else
                    f"Vortex.exe --merge was followed by a guarded atomic LevelDB repair of {readback_repair_rows} "
                    "rows from this transfer's validated patch; the final state.v2 read-back passed."
                ),
                "The Bridge preserves the previously active Vortex profile/game and never selects the imported profile automatically. Select the imported profile manually in Vortex, then run Deploy Mods and review unresolved conflicts.",
                "MO2 Overwrite content and MO2-only hidden files are not migrated as deployable files.",
                "MO2 overwrite analysis scans every available deployable file from active mods in the selected MO2 source profile, including mods that could not be mapped into the destination Vortex profile. It lists each shared relative path, the MO2-priority winner and the overwritten mod, and provides per-mod overwrite/overwritten-by summaries. Only pairs with two distinct, uniquely mapped Vortex targets can create ordering rules. These source-proven winner/loser edges are applied before preserved historical Vortex before/after rules; historical rules that oppose actual MO2 file evidence are skipped. Existing destination Vortex rules that already oppose MO2 evidence are not rewritten because mod rules are global and may affect other profiles; these conflicts are listed in mo2OverwriteRuleConflicts. Missing source folders, unmapped targets and ambiguous priorities are explicitly listed and are not guessed.",
                "Vortex mod conflict rules are global to the mod, not profile-specific. Pairs where both target mods already existed are left unchanged to avoid changing other Vortex profiles and are identified in the overwrite analysis.",
                "MO2 .mohidden files are excluded from Vortex staging; they are not renamed into ordinary deployable files.",
                "Selected LOOT custom rules/groups are applied to the new Vortex profile's own userlist.yaml and local_loot_rules feature; plugins.txt/loadorder.txt remain separate profile files.",
            ],
            "report": report,
        }
        if loot_import_result.get("status") in {"target_not_found", "merge_failed", "cycle_detected"}:
            final_patch_info.setdefault("warnings", []).append(
                "Selected LOOT rules could not be applied to the new Vortex profile's local userlist.yaml: "
                + loot_import_issue_message(loot_import_result)
            )
        if isinstance(report.get("mo2OverwriteAnalysis"), dict) and report.get("mo2OverwriteAnalysis", {}).get("status") != "not_applicable":
            try:
                final_patch_info["mo2OverwriteAnalysisFiles"] = _write_mo2_overwrite_analysis_files(
                    backup_root, now, report["mo2OverwriteAnalysis"], logger,
                )
            except OSError as exc:
                final_patch_info.setdefault("warnings", []).append(
                    f"MO2 overwrite analysis was calculated but its separate JSON/CSV files could not be written: {exc}"
                )
                logger.warning("Could not write separate MO2 overwrite analysis files: %s", exc)
        report_path = backup_root / f"mo2_to_vortex_{now}_report.json"
        report_path.write_text(json.dumps(final_patch_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if launch_after:
            launch_command = [str(executable), "--user-data", str(target_root)]
            try:
                launcher(launch_command, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                final_patch_info["vortexLaunched"] = True
                logger.info("Opened Vortex without changing the active profile; the user must select the imported profile manually")
            except OSError as exc:
                final_patch_info["vortexLaunched"] = False
                final_patch_info.setdefault("warnings", []).append(
                    f"Profile was created, but Vortex could not be launched automatically: {exc}"
                )
                logger.warning("Profile created but automatic Vortex launch failed: %s", exc)
        else:
            final_patch_info["vortexLaunched"] = False
        report_path.write_text(json.dumps(final_patch_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        logger.info("Direct MO2 -> Vortex migration completed: profile=%s mods=%d created=%d reused=%d",
                    safe_name, report["modsInProfile"], report["modsCreated"], report["modsReused"])
        return final_patch_info
    except Exception as exc:
        logger.exception("Direct MO2 -> Vortex migration failed; starting rollback")
        safe_to_rollback = bool(getattr(exc, "process_stopped", True))
        if safe_to_rollback and runner is subprocess.run and (platform_name or os.name) == "nt":
            try:
                still_running = find_running_mod_managers(platform_name="nt")
                if "Vortex" in still_running:
                    safe_to_rollback = False
                    logger.critical(
                        "Rollback skipped because Vortex is still running after the merge attempt. "
                        "Do not replace state.v2 while Vortex is open. Backup retained: %s", backup_root,
                    )
            except Exception:
                safe_to_rollback = False
                logger.exception(
                    "Rollback skipped because the tool could not confirm that Vortex has closed. "
                    "Backup retained: %s", backup_root,
                )
        if not safe_to_rollback:
            logger.critical(
                "SAFETY STOP: Vortex may still be using state.v2. The database, profile files, and staged mod folders "
                "were left in place. Close Vortex completely, then use Backup / Restore or the retained rollback "
                "folder: %s", backup_root,
            )
        else:
            if backup_created and (state_backup_copy.is_dir() or state_backup_copy.is_file()):
                try:
                    _restore_vortex_state_database_backup(state_backup_copy, db_dir)
                    logger.warning("Restored Vortex state.v2 from rollback backup: %s", state_backup_copy)
                except Exception:
                    logger.exception("CRITICAL: automatic Vortex database rollback failed. Backup remains at %s", backup_root)
            if created_profile_dir is not None:
                shutil.rmtree(created_profile_dir, ignore_errors=True)
            if replaced_profile_dir_backup is not None and replaced_profile_dir_backup.is_dir():
                try:
                    restore_profile_dir = target_root / game_id / "profiles" / report["profileId"]
                    if restore_profile_dir.exists():
                        shutil.rmtree(restore_profile_dir)
                    shutil.copytree(replaced_profile_dir_backup, restore_profile_dir, symlinks=True)
                    logger.warning("Restored previous Vortex profile files after failed overwrite: %s", restore_profile_dir)
                except Exception:
                    logger.exception("Could not restore the previous Vortex profile files; backup remains at %s", replaced_profile_dir_backup)
            _rollback_staged_mod_folders(created_folders, replaced_staging_folders, logger)
        raise
    finally:
        for temporary in temporary_folders:
            shutil.rmtree(temporary, ignore_errors=True)
        try:
            patch_file.unlink(missing_ok=True)
            if patch_file.parent.is_dir() and not any(patch_file.parent.iterdir()):
                patch_file.parent.rmdir()
        except OSError:
            logger.warning("Could not remove temporary Vortex merge patch: %s", patch_file)


def migrate_mo2_profile_to_vortex_direct_db(
    bundle_path: str | Path,
    source_instance: str | Path,
    target_user_data: str | Path,
    target_profile_name: str,
    game_id: str,
    logger: logging.Logger,
    vortex_executable: str | Path | None = None,
    use_hardlinks: bool = True,
    launch_after: bool = False,
    *,
    runner: Callable[..., Any] = subprocess.run,
    launcher: Callable[..., Any] = subprocess.Popen,
    platform_name: str | None = None,
    now_ms: int | None = None,
    include_mod_rules: bool = True,
    include_mod_files: bool = False,
    db_factory: Callable[..., Any] | None = None,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    overwrite_existing_profile: bool = False,
    selection: dict[str, bool] | None = None,
    source_mods_root: str | Path | None = None,
    matching_rows: list[list[str]] | None = None,
    bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None = None,
    source_download_directory: str | Path | None = None,
    include_mo2_file_conflict_rules: bool | None = None,
    required_managers: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Migrate a verified profile bundle using the direct Vortex LevelDB path.

    The complete profile/mod records, including final mod rule arrays, are
    written in one LevelDB batch while Vortex and MO2 are closed. The Bridge
    verifies the database directly after closing the writer. Existing active-profile
    and game settings are preserved; the imported profile is not auto-activated.
    """
    if (platform_name or os.name) != "nt":
        raise DirectVortexMigrationError(
            "Direct Vortex LevelDB migration is only supported on Windows. "
            "Select the Vortex CLI method or use the .mvtb handoff on this system."
        )
    game_id = str(game_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", game_id):
        raise ValueError(f"Invalid Vortex game ID: {game_id!r}")
    source_root = (
        Path(source_instance).expanduser().resolve()
        if source_mods_root is not None else resolve_mo2_instance(source_instance)
    )
    source_mods_root_path = (
        Path(source_mods_root).expanduser().resolve()
        if source_mods_root is not None else Path(mo2_instance_paths(source_root)["mods"]).resolve()
    )
    target_root = resolve_vortex_user_data_folder(target_user_data)
    if not target_root.is_dir():
        raise FileNotFoundError(f"Vortex user-data folder does not exist: {target_root}")
    if "programdata" in str(target_root).casefold():
        raise DirectVortexMigrationError(
            "Vortex Shared mode is not supported by direct migration. Select the normal per-user Vortex data folder."
        )
    db_dir = target_root / "state.v2"
    if db_dir.is_file():
        raise DirectVortexMigrationError(
            f"Vortex state.v2 is a file-backed database, not a LevelDB directory: {db_dir}. "
            "The direct LevelDB method is not compatible with this Vortex build; use Vortex CLI --merge instead."
        )
    if not db_dir.is_dir():
        raise FileNotFoundError(f"Vortex state database folder was not found: {db_dir}")

    platform = platform_name or os.name
    logger.info(
        "Direct Vortex LevelDB migration preflight: source=%s source_mods=%s VortexUserData=%s game=%s",
        source_root, source_mods_root_path, target_root, game_id,
    )
    required_manager_set = {
        str(name).strip().casefold() for name in (required_managers or ("MO2", "Vortex"))
        if str(name).strip()
    }
    ensure_mod_managers_closed(runner=runner, platform_name=platform, manager_names=required_manager_set)
    if runner is subprocess.run and platform == "nt":
        clear_stale_vortex_leveldb_lock(target_root, logger, runner=runner, platform_name=platform)

    # Read the live Vortex DB instead of requiring a manual JSON backup / CLI.
    try:
        state = load_vortex_leveldb_state(target_root, logger, db_factory=db_factory)
    except VortexLevelDBError as exc:
        raise DirectVortexMigrationError(str(exc)) from exc
    if not isinstance(state.get("persistent"), dict) or not isinstance(state.get("settings"), dict):
        raise DirectVortexMigrationError(
            "The direct Vortex database read did not return valid persistent/settings hives. "
            "No files or Vortex records were changed."
        )

    persistent = state.get("persistent", {})
    profiles = persistent.get("profiles", {}) if isinstance(persistent.get("profiles"), dict) else {}
    settings = state.get("settings", {})
    ensure_vortex_profile_management_enabled(state)
    previous_profile_settings = settings.get("profiles", {}) if isinstance(settings.get("profiles"), dict) else {}
    previous_active_profile_id = previous_profile_settings.get("activeProfileId")
    previous_last_active_profiles = previous_profile_settings.get("lastActiveProfile", {})
    if not isinstance(previous_last_active_profiles, dict):
        previous_last_active_profiles = {}
    previous_last_active_profile_id = previous_last_active_profiles.get(game_id)
    previous_game_mode = settings.get("gameMode", {}) if isinstance(settings.get("gameMode"), dict) else {}
    previous_current_game = previous_game_mode.get("current")

    game_mode = settings.get("gameMode", {}) if isinstance(settings.get("gameMode"), dict) else {}
    discovered = game_mode.get("discovered", {}) if isinstance(game_mode.get("discovered"), dict) else {}
    game_entry = discovered.get(game_id, {}) if isinstance(discovered.get(game_id), dict) else {}
    resolved_bundle_path = Path(bundle_path).expanduser().resolve()
    if bundle_data is None:
        manifest = _extract_manifest(resolved_bundle_path, logger)
        bundle_members = _extract_bundle_members(resolved_bundle_path)
    else:
        manifest, bundle_members = bundle_data
        if not isinstance(manifest, dict) or not isinstance(bundle_members, dict):
            raise ValueError("The prevalidated bundle data is malformed.")
    manifest_game = str((manifest.get("game") or {}).get("domain") or "")
    game_id = _resolve_vortex_game_id(state, game_id, manifest_game)
    previous_last_active_profile_id = previous_last_active_profiles.get(game_id)
    game_entry = discovered.get(game_id, {}) if isinstance(discovered.get(game_id), dict) else {}
    configured_game_path = str(game_entry.get("path") or "").strip()
    if not configured_game_path:
        raise DirectVortexMigrationError(
            f"Vortex has not registered a game installation path for {game_id}. "
            "Start Vortex once, let it detect the game, close Vortex, and retry."
        )
    if not Path(configured_game_path).expanduser().is_dir():
        raise DirectVortexMigrationError(
            f"Vortex has a game path for {game_id}, but it does not exist: {configured_game_path}"
        )
    logger.info("Resolved Vortex internal game ID from LevelDB: %s (MO2 domain=%s)", game_id, manifest_game)
    # Exclude explicitly disabled source-profile entries before applying the
    # optional activation-status selection, which may replace their state with
    # None. This keeps profile membership strictly active-only in both directions.
    source_profiles = manifest.get("profiles") if isinstance(manifest.get("profiles"), list) else []
    source_profile = next((item for item in source_profiles if isinstance(item, dict)), None)
    if source_profile is not None:
        raw_source_entries = source_profile.get("mods") if isinstance(source_profile.get("mods"), list) else []
        filtered_source_entries = [item for item in raw_source_entries
                                   if isinstance(item, dict) and item.get("enabled") is not False]
        removed_disabled = sum(1 for item in raw_source_entries
                               if isinstance(item, dict) and item.get("enabled") is False)
        removed_malformed = sum(1 for item in raw_source_entries if not isinstance(item, dict))
        source_profile["mods"] = filtered_source_entries
        logger.info("Source active-only prefilter before Vortex target selection: retained=%d disabled_excluded=%d malformed_excluded=%d",
                    len(filtered_source_entries), removed_disabled, removed_malformed)
    if selection is not None:
        from .selection import apply_manifest_selection
        manifest = apply_manifest_selection(
            manifest, selection, logger, preserve_matching_identity=True,
        )
    loot_member = selected_loot_userlist_member(manifest, bundle_members)
    loot_userlist_document = load_selected_loot_userlist_document(manifest, bundle_members, logger)
    raw_transfer_selection = manifest.get("extensions", {}).get("transferSelection", {})
    transfer_selection = normalize_selection(raw_transfer_selection if isinstance(raw_transfer_selection, dict) else {})
    loot_rules_selected = transfer_selection["loot_userlist"]
    if loot_member is not None:
        logger.info(
            "Profile Transfer > Profile and rules > Loot rules is selected and userlist.yaml is present; "
            "the file will be imported and features.local_loot_rules enabled: %s", loot_member
        )
    elif loot_rules_selected:
        logger.info(
            "Profile Transfer > Profile and rules > Loot rules is selected, but no userlist.yaml is present; "
            "features.local_loot_rules will still be enabled. No custom LOOT userlist will be copied."
        )
    else:
        logger.info(
            "Profile Transfer > Profile and rules > Loot rules is not selected; "
            "features.local_loot_rules will be disabled."
        )
    safe_name = _safe_profile_name(target_profile_name)
    executable_for_staging = discover_vortex_executable(vortex_executable)
    staging_root = _resolve_staging_folder(state, target_root, game_id)
    staging_root = _validate_staging_folder_outside_vortex_installation(
        staging_root, executable_for_staging, logger, game_directory=configured_game_path,
        vortex_user_data=target_root,
    )
    source_manager = str((manifest.get("source") or {}).get("manager") or "mo2").casefold()
    source_mods_root = source_mods_root_path
    if source_manager == "mo2":
        try:
            staging_resolved = staging_root.resolve()
            if (staging_resolved == source_mods_root
                    or source_mods_root in staging_resolved.parents
                    or staging_resolved in source_mods_root.parents):
                raise DirectVortexMigrationError(
                    "Vortex staging folder and the source MO2 mods directory must not overlap. "
                    "Choose a separate Vortex staging path before migrating."
                )
        except OSError as exc:
            raise DirectVortexMigrationError(f"Could not validate the source/destination staging paths: {exc}") from exc
    else:
        logger.info("Vortex -> Vortex source staging directory: %s", source_mods_root)

    timestamp_ms = now_ms or int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    patch, report, temporary_folders, _new_mods = _prepare_mod_entries(
        manifest, source_root, state, game_id, staging_root, safe_name,
        use_hardlinks, logger, timestamp_ms=timestamp_ms,
        include_mod_rules=include_mod_rules,
        include_mod_files=include_mod_files, progress_callback=progress_callback,
        defer_profile_activation=True,
        overwrite_existing_profile=overwrite_existing_profile,
        source_mods_root_override=source_mods_root,
        matching_rows=matching_rows,
        loot_userlist_document=loot_userlist_document,
        target_user_data_root=target_root,
        source_download_directory=source_download_directory,
        include_mo2_file_conflict_rules=include_mo2_file_conflict_rules,
        cancel_check=cancel_check,
    )
    if report.get("overwroteExistingProfile"):
        patch = _profile_overwrite_patch(state, patch, str(report["profileId"]))


    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    from .backup_manager import default_backup_directory
    backup_root = default_backup_directory() / f"before_mo2_transfer_direct_db_{now}"
    state_backup_copy = backup_root / "state.v2"
    created_folders: list[Path] = []
    replaced_staging_folders: list[tuple[Path, Path]] = []
    created_profile_dir: Path | None = None
    replaced_profile_dir_backup: Path | None = None
    backup_created = False
    database_write_attempted = False
    try:
        backup_root.mkdir(parents=True, exist_ok=False)

        def ignore_leveldb_runtime_files(_directory: str, names: list[str]) -> set[str]:
            return {name for name in names if name.casefold() in {"lock", "log", "log.old"}}

        shutil.copytree(db_dir, state_backup_copy, ignore=ignore_leveldb_runtime_files)
        backup_created = True
        logger.info("Created direct LevelDB rollback backup: %s", backup_root)

        staging_root.mkdir(parents=True, exist_ok=True)
        created_folders, replaced_staging_folders = _commit_staged_mod_folders(
            temporary_folders, report, staging_root, backup_root, logger,
        )

        # Replace the profile folder only when the selected transfer contains
        # profile-scoped payload. This matches the CLI path and avoids deleting
        # existing saves/settings/plugin files when those data categories were
        # not included in the MO2 export.
        profile_dir = target_root / game_id / "profiles" / report["profileId"]
        source_profile = (manifest.get("profiles") or [{}])[0]
        profile_settings = source_profile.get("settings") if isinstance(source_profile.get("settings"), dict) else {}
        profile_meta = profile_data_metadata(source_profile)
        has_profile_payload = bool(
            profile_meta.get("saveFiles") or profile_meta.get("gameSettingsFiles")
            or profile_meta.get("pluginOrderFiles") or source_profile.get("pluginOrder")
            or (isinstance(profile_settings.get("pluginsTxt"), str) and profile_settings.get("pluginsTxt").strip())
            or bool(loot_member)
        )
        profile_data_restore: dict[str, Any] = {"saveFilesWritten": 0, "gameSettingsWritten": 0}
        if has_profile_payload:
            profile_dir.parent.mkdir(parents=True, exist_ok=True)
            if profile_dir.exists():
                if not overwrite_existing_profile:
                    raise FileExistsError(f"Vortex profile files already exist; refusing to overwrite: {profile_dir}")
                replaced_profile_dir_backup = backup_root / "replaced_profile_files"
                shutil.copytree(profile_dir, replaced_profile_dir_backup, symlinks=True)
                shutil.rmtree(profile_dir)
                logger.info("Backed up existing Vortex profile files before overwrite: %s", replaced_profile_dir_backup)
            profile_dir.mkdir(parents=False, exist_ok=False)
            created_profile_dir = profile_dir
            profile_data_restore = write_profile_payload_to_vortex(
                target_root, game_id, str(game_entry.get("name") or game_id), report["profileId"],
                profile_dir, source_profile, bundle_members,
                manifest.get("extensions", {}).get("transferSelection", {}), logger,
                loot_member=loot_member,
            )
        else:
            logger.info(
                "No profile-scoped payload was selected or present; existing Vortex profile files were left untouched: profile=%s",
                report["profileId"],
            )
        plugin_order_written = int(profile_data_restore.get("pluginOrderWritten", 0) or 0)
        plugins_txt_written = bool(profile_data_restore.get("pluginActivationImported"))
        plugin_state_diagnostics = report.get("pluginState", {}) if isinstance(report.get("pluginState"), dict) else {}
        logger.info(
            "Prepared Vortex profile-scoped plugin files: plugins.txt=%s enabled_plugins=%d loadorder_entries=%d files=%d; "
            "Vortex native profile activation/sync is deferred until the target profile is selected",
            plugins_txt_written,
            int(plugin_state_diagnostics.get("pluginsTxtEnabledPlugins", 0) or 0),
            plugin_order_written,
            int(profile_data_restore.get("pluginOrderFilesWritten", 0) or 0),
        )

        loot_import_result = (profile_data_restore.get("lootImport")
                              if isinstance(profile_data_restore.get("lootImport"), dict)
                              else {"status": "not_selected_or_not_in_bundle", "written": False})
        if loot_import_result.get("status") in {"target_not_found", "merge_failed", "cycle_detected"}:
            profile_record = patch.get("persistent", {}).get("profiles", {}).get(profile_id, {})
            _set_profile_feature(profile_record, "local_loot_rules", False)
            logger.warning(
                "LOOT Rules could not be applied; features.local_loot_rules was disabled on the target profile: %s",
                loot_import_issue_message(loot_import_result),
            )

        # Do not write if another process started after the preflight check.
        ensure_mod_managers_closed(runner=runner, platform_name=platform, manager_names=required_manager_set)
        if runner is subprocess.run and platform == "nt":
            clear_stale_vortex_leveldb_lock(target_root, logger, runner=runner, platform_name=platform)
        database_write_attempted = True
        database_write_started = time.perf_counter()
        try:
            duplicate_cleanup = report.get("duplicateModCleanup") if isinstance(report.get("duplicateModCleanup"), dict) else {}
            delete_prefixes = [str(value) for value in duplicate_cleanup.get("deletePrefixes", []) if str(value)]
            if report.get("overwroteExistingProfile"):
                delete_prefixes.append("persistent###profiles")
            if duplicate_cleanup.get("patch"):
                combined_patch = deepcopy(duplicate_cleanup.get("patch"))
                _merge_vortex_transfer_state(combined_patch, patch, replace_profiles=bool(report.get("overwroteExistingProfile")))
            else:
                combined_patch = patch
            if delete_prefixes:
                row_count = write_vortex_leveldb_cleanup(
                    target_root, combined_patch, delete_prefixes, logger, db_factory=db_factory,
                )
                logger.info(
                    "Atomically replaced the full Vortex profiles hive (preserving unrelated profile records) and selected mod key ranges: "
                    "deleted_prefixes=%d duplicate_mod_records_removed=%d",
                    len(delete_prefixes), len(duplicate_cleanup.get("removedModKeys", [])),
                )
            else:
                row_count = write_vortex_leveldb_patch(
                    target_root, combined_patch, logger, db_factory=db_factory,
                )
        except VortexLevelDBError as exc:
            raise DirectVortexMigrationError(str(exc)) from exc
        logger.info(
            "Direct Vortex LevelDB write completed in one batch: profile=%s mods=%d database_rows=%d elapsed=%.3fs",
            report["profileId"], report["modsInProfile"], row_count,
            time.perf_counter() - database_write_started,
        )


        # Re-open the database after the write handle is closed. Verification is
        # local LevelDB read-back, not Vortex CLI --get or API calls.
        ensure_mod_managers_closed(runner=runner, platform_name=platform, manager_names=required_manager_set)
        database_readback_started = time.perf_counter()
        try:
            verified_state = load_vortex_leveldb_state(target_root, logger, db_factory=db_factory)
        except VortexLevelDBError as exc:
            raise DirectVortexMigrationError(
                f"The direct LevelDB write completed, but the database could not be reopened for verification: {exc}"
            ) from exc

        logger.info(
            "Direct Vortex LevelDB state read-back loaded: elapsed=%.3fs",
            time.perf_counter() - database_readback_started,
        )
        profile_id = report["profileId"]
        profile_data = verified_state.get("persistent", {}).get("profiles", {}).get(profile_id, {})
        installed_mods = verified_state.get("persistent", {}).get("mods", {}).get(game_id, {})
        duplicate_cleanup = report.get("duplicateModCleanup") if isinstance(report.get("duplicateModCleanup"), dict) else {}
        removed_duplicate_keys = [str(value) for value in duplicate_cleanup.get("removedModKeys", []) if str(value)]
        lingering_duplicates = [key for key in removed_duplicate_keys if key in installed_mods]
        if lingering_duplicates:
            raise DirectVortexMigrationError(
                "Direct LevelDB read-back found duplicate mod records which should have been removed: "
                + ", ".join(lingering_duplicates[:12])
            )
        logger.info("Duplicate Vortex mod cleanup read-back verified: removed=%d lingering=%d", len(removed_duplicate_keys), len(lingering_duplicates))
        expected_ids = set(report["modStorageKeyBySourceRef"].values())
        actual_profile_ids = set(profile_data.get("modState", {})) if isinstance(profile_data, dict) else set()
        missing_profile_ids = sorted(expected_ids - actual_profile_ids)
        unexpected_profile_ids = sorted(actual_profile_ids - expected_ids) if report.get("overwroteExistingProfile") else []
        missing_mod_ids = sorted(expected_ids - set(installed_mods if isinstance(installed_mods, dict) else {}))
        expected_profile_status = report.get("profileModStateByModKey", {}) if isinstance(report.get("profileModStateByModKey"), dict) else {}
        profile_status_mismatches: list[str] = []
        for mod_key, expected_enabled in expected_profile_status.items():
            actual_state = (profile_data.get("modState", {}).get(mod_key)
                            if isinstance(profile_data, dict) and isinstance(profile_data.get("modState"), dict) else None)
            actual_enabled = actual_state.get("enabled") if isinstance(actual_state, dict) else None
            if actual_enabled is not expected_enabled:
                profile_status_mismatches.append(str(mod_key))
        expected_enabled_times = report.get("profileEnabledTimeByModKey", {}) if isinstance(report.get("profileEnabledTimeByModKey"), dict) else {}
        profile_enabled_time_mismatches: list[str] = []
        for mod_key, expected_time in expected_enabled_times.items():
            actual_state = (profile_data.get("modState", {}).get(mod_key)
                            if isinstance(profile_data, dict) and isinstance(profile_data.get("modState"), dict) else None)
            if not isinstance(actual_state, dict) or actual_state.get("enabledTime") != expected_time:
                profile_enabled_time_mismatches.append(str(mod_key))
        expected_profile_rules = report.get("profileRulesExpected")
        profile_rules_ok = (expected_profile_rules is None or
                            (isinstance(profile_data, dict) and profile_data.get("rules") == expected_profile_rules))
        downloads_after = verified_state.get("persistent", {}).get("downloads", {}).get("files", {})
        downloads_after = downloads_after if isinstance(downloads_after, dict) else {}
        expected_archive_links = report.get("archiveIdByModKey", {}) if isinstance(report.get("archiveIdByModKey"), dict) else {}
        archive_link_mismatches: list[str] = []
        for mod_key, archive_id in expected_archive_links.items():
            mod_record = installed_mods.get(mod_key) if isinstance(installed_mods, dict) else None
            download_record = downloads_after.get(str(archive_id))
            if not isinstance(mod_record, dict) or str(mod_record.get("archiveId") or "") != str(archive_id) or not isinstance(download_record, dict):
                archive_link_mismatches.append(str(mod_key))
                continue
            installed_info = download_record.get("installed") if isinstance(download_record.get("installed"), dict) else {}
            if str(installed_info.get("modId") or "") != str(mod_key) or str(installed_info.get("gameId") or "") != game_id:
                archive_link_mismatches.append(str(mod_key))
        metadata_expectations = report.get("modMetadataByModKey", {}) if isinstance(report.get("modMetadataByModKey"), dict) else {}
        mod_metadata_mismatches: list[str] = []
        for mod_key, expected_fields in metadata_expectations.items():
            actual_mod = installed_mods.get(mod_key) if isinstance(installed_mods, dict) else None
            actual_attrs = actual_mod.get("attributes") if isinstance(actual_mod, dict) and isinstance(actual_mod.get("attributes"), dict) else {}
            for field, expected_value in (expected_fields.items() if isinstance(expected_fields, dict) else []):
                if not _vortex_expected_value_matches(expected_value, actual_attrs.get(field)):
                    mod_metadata_mismatches.append(f"{mod_key}:{field}")
        expected_overrides = report.get("fileOverridesByModKey", {}) if isinstance(report.get("fileOverridesByModKey"), dict) else {}
        file_override_mismatches: list[str] = []
        for mod_key, expected_value in expected_overrides.items():
            actual_mod = installed_mods.get(mod_key) if isinstance(installed_mods, dict) else None
            if not isinstance(actual_mod, dict) or actual_mod.get("fileOverrides", []) != expected_value:
                file_override_mismatches.append(str(mod_key))
        expected_mod_rules = report.get("modRulesByModKey", {}) if isinstance(report.get("modRulesByModKey"), dict) else {}
        mod_rule_mismatches: list[str] = []
        for mod_key, expected_value in expected_mod_rules.items():
            actual_mod = installed_mods.get(mod_key) if isinstance(installed_mods, dict) else None
            if not isinstance(actual_mod, dict) or actual_mod.get("rules", []) != expected_value:
                mod_rule_mismatches.append(str(mod_key))
        order_rule_edge_verification = _vortex_order_rule_edge_verification(
            expected_mod_rules, installed_mods, actual_available=isinstance(installed_mods, dict),
        )
        expected_dependencies = report.get("dependenciesByModKey", {}) if isinstance(report.get("dependenciesByModKey"), dict) else {}
        dependency_mismatches: list[str] = []
        for mod_key, expected_value in expected_dependencies.items():
            actual_mod = installed_mods.get(str(mod_key)) if isinstance(installed_mods, dict) else None
            actual_attrs = actual_mod.get("attributes") if isinstance(actual_mod, dict) and isinstance(actual_mod.get("attributes"), dict) else {}
            actual_value = actual_attrs.get("dependencies")
            if not _dependencies_match(expected_value, actual_value):
                dependency_mismatches.append(str(mod_key))
        expected_download_rows = report.get("downloadRowsToVerify", {}) if isinstance(report.get("downloadRowsToVerify"), dict) else {}
        download_metadata_mismatches: list[str] = []
        for archive_id, expected_row in expected_download_rows.items():
            actual_row = downloads_after.get(str(archive_id))
            if not isinstance(expected_row, dict) or not isinstance(actual_row, dict):
                download_metadata_mismatches.append(str(archive_id))
                continue
            for field, expected_value in expected_row.items():
                if not _vortex_expected_value_matches(expected_value, actual_row.get(field)):
                    download_metadata_mismatches.append(f"{archive_id}:{field}")
        settings_after = verified_state.get("settings", {})
        profile_settings_after = settings_after.get("profiles", {}) if isinstance(settings_after.get("profiles"), dict) else {}
        game_settings_after = settings_after.get("gameMode", {}) if isinstance(settings_after.get("gameMode"), dict) else {}
        last_active_after = profile_settings_after.get("lastActiveProfile", {}) if isinstance(profile_settings_after.get("lastActiveProfile"), dict) else {}
        profile_ok = isinstance(profile_data, dict) and profile_data.get("id") == profile_id
        name_ok = profile_data.get("name") == safe_name if profile_ok else False
        game_ok = str(profile_data.get("gameId") or "").casefold() == game_id.casefold() if profile_ok else False
        profile_features = _profile_feature_values(profile_data) if isinstance(profile_data, dict) else {}
        expected_profile_data = report.get("profileData", {}) if isinstance(report.get("profileData"), dict) else {}
        expected_local_saves = bool(expected_profile_data.get("localSaves"))
        expected_local_game_settings = bool(expected_profile_data.get("localSettings"))
        saves_feature_ok = profile_features.get("local_saves") is expected_local_saves
        game_settings_feature_ok = profile_features.get("local_game_settings") is expected_local_game_settings
        expected_target_profile = patch.get("persistent", {}).get("profiles", {}).get(profile_id, {})
        expected_local_loot_rules = bool(_profile_feature_values(expected_target_profile).get("local_loot_rules"))
        loot_feature_ok = profile_features.get("local_loot_rules") is expected_local_loot_rules
        # The local LOOT feature is verified separately from plugin activation/order files.
        active_profile_ok = profile_settings_after.get("activeProfileId") == previous_active_profile_id
        last_active_ok = last_active_after.get(game_id) == previous_last_active_profile_id
        active_game_value = game_settings_after.get("current")
        active_game_ok = active_game_value == previous_current_game
        logger.info(
            "Direct Vortex LevelDB readback: profile_ok=%s name_ok=%s game_ok=%s "
            "profile_mod_refs=%d/%d unexpected_profile_mod_refs=%d mod_records=%d/%d mod_status_mismatches=%d enabled_time_mismatches=%d "
            "archive_link_mismatches=%d download_metadata_mismatches=%d metadata_mismatches=%d "
            "file_override_mismatches=%d mod_rule_mismatches=%d order_rule_edges=%d/%d missing_order_edges=%d dependency_mismatches=%d profile_rules_ok=%s "
            "previous_active_profile_preserved=%s previous_last_active_preserved=%s previous_game_preserved=%s",
            profile_ok, name_ok, game_ok,
            len(expected_ids - set(missing_profile_ids)), len(expected_ids), len(unexpected_profile_ids),
            len(expected_ids - set(missing_mod_ids)), len(expected_ids),
            len(profile_status_mismatches), len(profile_enabled_time_mismatches),
            len(archive_link_mismatches), len(download_metadata_mismatches), len(mod_metadata_mismatches),
            len(file_override_mismatches), len(mod_rule_mismatches),
            order_rule_edge_verification["verified_count"], order_rule_edge_verification["expected_count"],
            len(order_rule_edge_verification["missing"]), len(dependency_mismatches), profile_rules_ok,
            active_profile_ok, last_active_ok, active_game_ok,
        )
        if (not profile_ok or not name_ok or not game_ok or missing_profile_ids or unexpected_profile_ids or missing_mod_ids
                or profile_status_mismatches or profile_enabled_time_mismatches or not profile_rules_ok
                or archive_link_mismatches or download_metadata_mismatches or mod_metadata_mismatches
                or file_override_mismatches or mod_rule_mismatches or dependency_mismatches
                or order_rule_edge_verification["missing"] or order_rule_edge_verification["unexpected"]
                or not saves_feature_ok or not game_settings_feature_ok or not loot_feature_ok
                or not active_profile_ok or not last_active_ok or not active_game_ok):
            raise DirectVortexMigrationError(
                "Direct Vortex LevelDB read-back verification found inconsistencies: "
                f"profile_ok={profile_ok}, name_ok={name_ok}, game_ok={game_ok}, "
                f"missing_profile_refs={len(missing_profile_ids)}, unexpected_profile_refs={len(unexpected_profile_ids)}, missing_mod_records={len(missing_mod_ids)}, "
                f"mod_status_mismatches={len(profile_status_mismatches)}, enabled_time_mismatches={len(profile_enabled_time_mismatches)}, "
                f"profile_rules_ok={profile_rules_ok}, archive_link_mismatches={len(archive_link_mismatches)}, "
                f"download_metadata_mismatches={len(download_metadata_mismatches)} {download_metadata_mismatches[:10]}, "
                f"metadata_mismatches={len(mod_metadata_mismatches)}, file_override_mismatches={len(file_override_mismatches)}, "
                f"mod_rule_mismatches={len(mod_rule_mismatches)}, "
                f"dependency_mismatches={len(dependency_mismatches)} {dependency_mismatches[:10]}, "
                f"saves_feature_ok={saves_feature_ok}, game_settings_feature_ok={game_settings_feature_ok}, "
                f"loot_feature_ok={loot_feature_ok}, expected_local_loot_rules={expected_local_loot_rules}, "
                f"previous_active_profile_preserved={active_profile_ok}, "
                f"previous_last_active_preserved={last_active_ok}, previous_game_preserved={active_game_ok}. "
                "The database backup and staged folders will be restored."
            )

        trace_sample = report.get("transferTraceSample")
        trace_target_key = str(trace_sample.get("targetKey") or "") if isinstance(trace_sample, dict) else ""
        trace_target_record = installed_mods.get(trace_target_key) if trace_target_key else None
        _log_transfer_sample_trace(
            logger, trace_sample, trace_target_record,
            source_manager=str((manifest.get("source") or {}).get("manager") or "MO2"),
            target_manager="Vortex",
            verification_phase="state.v2 LevelDB readback",
        )

        # Profile Transfer performs a separate quick structure-only manifest
        # check in its final progress phase. The exhaustive per-file inspector
        # remains reserved for Delete & Clean.
        final_info = {
            "status": "created",
            "operation": "direct_mo2_to_vortex_leveldb",
            "writeMethod": "direct_leveldb",
            "targetProfile": safe_name,
            "targetProfileId": profile_id,
            "overwroteExistingProfile": bool(report.get("overwroteExistingProfile", False)),
            "targetUserData": str(target_root),
            "gameDirectory": str(game_entry.get("path") or ""),
            "stagingFolder": str(staging_root),
            "backupFolder": str(backup_root),
            "modsCreated": report["modsCreated"],
            "modsReused": report["modsReused"],
            "modsUpdated": report.get("modsUpdated", 0),
            "duplicateModsRemoved": report.get("duplicateModCleanup", {}).get("removedCount", 0),
            "modsDeduplicatedInTransfer": report.get("modsDeduplicatedInTransfer", 0),
            "duplicateModKeysRemoved": list(report.get("duplicateModCleanup", {}).get("removedModKeys", [])),
            "modsSkippedNoFileTransfer": report.get("modsSkippedNoFileTransfer", 0),
            "modFilesIncluded": report.get("modFilesIncluded", False),
            "modsInProfile": report["modsInProfile"],
            "categoriesCreated": report.get("categoriesCreated", 0),
            "categoriesReused": report.get("categoriesReused", 0),
            "sourceActiveMods": report.get("sourceActiveMods", report["modsInProfile"]),
            "sourceDisabledMods": report.get("sourceDisabledMods", 0),
            "sourceProfileMembers": report.get("sourceProfileMembers", report["modsInProfile"]),
            "modsSkipped": report.get("modsSkipped", 0),
            "filesLinked": report["filesLinked"],
            "filesCopied": report["filesCopied"],
            "bytesStaged": report["bytesStaged"],
            "conflictRulesCreated": report["conflictRulesCreated"],
            "preservedVortexRulesAdded": report.get("preservedVortexRulesAdded", 0),
            "preservedVortexRulesSkipped": report.get("preservedVortexRulesSkipped", 0),
            "vortexRuleRebuildDiagnostics": report.get("vortexRuleRebuildDiagnostics", {}),
            "mo2OverwriteRulesSkippedByRuleConflict": report.get("mo2OverwriteRulesSkippedByRuleConflict", 0),
            "archiveDownloadRowsCreated": report.get("archiveDownloadRowsCreated", 0),
            "archiveDownloadRowsQueued": report.get("archiveDownloadRowsQueued", 0),
            "archiveDownloadRowsInvalid": report.get("archiveDownloadRowsInvalid", 0),
            "archiveDownloadRowsUpdated": report.get("archiveDownloadRowsUpdated", 0),
            "archiveLinksCreated": report.get("archiveLinksCreated", 0),
            "archiveLinksReused": report.get("archiveLinksReused", 0),
            "archiveFilesCopied": report.get("archiveFilesCopied", 0),
            "archiveFilesReused": report.get("archiveFilesReused", 0),
            "archiveFilesMissingOrUnverified": report.get("archiveFilesMissingOrUnverified", 0),
            "archiveFileMappings": deepcopy(report.get("archiveFileMappings", {})),
            "vortexDownloadDirectory": report.get("vortexDownloadDirectory"),
            "profileModStatesVerified": len(expected_profile_status) - len(profile_status_mismatches),
            "profileEnabledTimesVerified": len(expected_enabled_times) - len(profile_enabled_time_mismatches),
            "profileRulesVerified": int(expected_profile_rules is None or profile_rules_ok),
            "modMetadataFieldsVerified": sum(len(fields) for fields in metadata_expectations.values() if isinstance(fields, dict)) - len(mod_metadata_mismatches),
            "fileOverridesVerified": len(expected_overrides) - len(file_override_mismatches),
            "modRulesVerified": len(expected_mod_rules) - len(mod_rule_mismatches),
            "modOrderRuleEdgesExpected": order_rule_edge_verification["expected_count"],
            "modOrderRuleEdgesVerified": order_rule_edge_verification["verified_count"],
            "modOrderRuleEdgesMissing": list(order_rule_edge_verification["missing"]),
            "modOrderRuleEdgesUnexpected": list(order_rule_edge_verification["unexpected"]),
            "dependenciesSelected": report.get("dependenciesSelected", False),
            "dependenciesKnownMods": report.get("dependenciesKnownMods", 0),
            "dependenciesKnownEntries": report.get("dependenciesKnownEntries", 0),
            "dependencyResolution": deepcopy(report.get("dependencyResolution", {})),
            "dependencyReconciliationFiles": deepcopy(report.get("dependencyReconciliationFiles", {})),
            "dependenciesVerified": len(expected_dependencies) - len(dependency_mismatches),
            "dependencyMismatches": list(dependency_mismatches),
            "dependenciesUnverifiedMods": report.get("dependenciesUnverifiedMods", 0),
            "downloadMetadataRowsVerified": len(expected_download_rows) - len({item.split(":", 1)[0] for item in download_metadata_mismatches}),
            "archiveLinksVerified": len(expected_archive_links) - len(archive_link_mismatches),
            "conflictRulesAlreadyRepresented": report.get("conflictRulesAlreadyRepresented", 0),
            "conflictRulesSkippedExistingCycle": report.get("conflictRulesSkippedExistingCycle", 0),
            "unrepresentedConflictPairs": report.get("unrepresentedConflictPairs", 0),
            "conflictingFilePaths": report["conflictingFilePaths"],
            "mo2OverwriteAnalysisStatus": (report.get("mo2OverwriteAnalysis") or {}).get("status"),
            "mo2OverwriteAnalyzedPairs": len((report.get("mo2OverwriteAnalysis") or {}).get("pairs", [])),
            "mo2OverwriteConflictingFilePaths": (report.get("mo2OverwriteAnalysis") or {}).get("conflictingFilePaths", 0),
            "mo2OverwriteRulesCreated": report.get("mo2OverwriteRulesCreated", 0),
            "mo2OverwriteRulesAlreadyRepresented": report.get("mo2OverwriteRulesAlreadyRepresented", 0),
            "preservedVortexRulesSkippedByMo2OverwriteEvidence": report.get("preservedVortexRulesSkippedByMo2OverwriteEvidence", 0),
            "mo2OverwriteRuleConflicts": deepcopy(report.get("mo2OverwriteRuleConflicts", [])),
            "pluginOrderWritten": plugin_order_written,
            "pluginActivationImported": plugins_txt_written,
            "pluginActivationVerified": bool(profile_data_restore.get("pluginActivationVerified")),
            "pluginOrderVerified": bool(profile_data_restore.get("pluginOrderVerified")),
            "pluginState": dict(report.get("pluginState", {})),
            "profileDataRestore": dict(profile_data_restore),
            "lootImport": loot_import_result,
            "lootRulesWritten": bool(loot_import_result.get("written")),
            "lootRulesTarget": loot_import_result.get("target"),
            "lootRulesEnabledForProfile": bool(
                _profile_feature_values(
                    patch.get("persistent", {}).get("profiles", {}).get(profile_id, {})
                ).get("local_loot_rules")
            ),
            "saveGamesEnabledForProfile": bool(profile_features.get("local_saves") is True),
            "gameSettingsEnabledForProfile": bool(profile_features.get("local_game_settings") is True),
            "databaseRowsWritten": row_count,
            "vortexStateModified": True,
            "vortexMergeVerified": True,
            "manualVortexStepsRequired": True,
            "manualDeploymentRequired": True,
            "profileActivationDeferredToVortex": True,
            "manualProfileSelectionRequired": True,
            "profileActivationDeferredToUser": True,
            "previousActiveProfileIdPreserved": previous_active_profile_id,
            "previousLastActiveProfileIdPreserved": previous_last_active_profile_id,
            "previousGameModePreserved": previous_current_game,
            "vortexLaunched": False,
            "notes": [
                "Vortex state.v2 was read and updated directly using LevelDB key paths (###); no Vortex CLI/API was used.",
                "The state patch was committed as one LevelDB write batch and verified by reopening state.v2.",
                "The Bridge intentionally preserves the previously active profile/game and never uses --profile to select the imported profile. Select the new profile manually in Vortex so Vortex performs its native profile-switch synchronization for plugins.txt and loadorder.txt.",
                "After the target profile is activated, run Deploy Mods. Vortex only lists deployed plugin files and performs plugin sorting through its built-in LOOT integration.",
                "MO2 overwrite analysis scans every available deployable file from active mods in the selected MO2 source profile, including mods that could not be mapped into the destination Vortex profile. It lists each shared relative path, the MO2-priority winner and the overwritten mod, and provides per-mod overwrite/overwritten-by summaries. Only pairs with two distinct, uniquely mapped Vortex targets can create ordering rules. These source-proven winner/loser edges are applied before preserved historical Vortex before/after rules; historical rules that oppose actual MO2 file evidence are skipped. Existing destination Vortex rules that already oppose MO2 evidence are not rewritten because mod rules are global and may affect other profiles; these conflicts are listed in mo2OverwriteRuleConflicts. Missing source folders, unmapped targets and ambiguous priorities are explicitly listed and are not guessed.",
                "Vortex mod conflict rules are global to the mod, not profile-specific. Pairs where both target mods already existed are left unchanged to avoid changing other Vortex profiles and are identified in the overwrite analysis.",
                "Profile-specific plugins.txt/loadorder.txt carry plugin activation and order. Selected LOOT custom rules/groups are stored separately in the new Vortex profile's userlist.yaml and the profile's local_loot_rules feature is enabled.",
                "MO2 Overwrite, MO2-only hidden files and tool registrations are not migrated by this operation.",
            ],
            "report": report,
        }
        if isinstance(report.get("mo2OverwriteAnalysis"), dict) and report.get("mo2OverwriteAnalysis", {}).get("status") != "not_applicable":
            try:
                final_info["mo2OverwriteAnalysisFiles"] = _write_mo2_overwrite_analysis_files(
                    backup_root, now, report["mo2OverwriteAnalysis"], logger,
                )
            except OSError as exc:
                final_info.setdefault("warnings", []).append(
                    f"MO2 overwrite analysis was calculated but its separate JSON/CSV files could not be written: {exc}"
                )
                logger.warning("Could not write separate MO2 overwrite analysis files: %s", exc)
        report_path = backup_root / f"mo2_to_vortex_{now}_report.json"
        report_path.write_text(json.dumps(final_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if launch_after:
            try:
                executable = discover_vortex_executable(vortex_executable)
                launch_command = [str(executable), "--user-data", str(target_root)]
                launcher(launch_command, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                final_info["vortexLaunched"] = True
                logger.info("Opened Vortex with the new profile after direct LevelDB migration")
            except (OSError, FileNotFoundError) as exc:
                final_info.setdefault("warnings", []).append(
                    f"The profile was saved successfully, but Vortex could not be launched automatically: {exc}"
                )
                logger.warning("Profile saved directly, but Vortex could not be launched: %s", exc)
        report_path.write_text(json.dumps(final_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if loot_import_result.get("status") in {"target_not_found", "merge_failed", "cycle_detected"}:
            final_info.setdefault("warnings", []).append(
                "Selected LOOT rules could not be applied to the new Vortex profile's local userlist.yaml: "
                + loot_import_issue_message(loot_import_result)
            )
        report_path.write_text(json.dumps(final_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        logger.info(
            "Direct MO2 -> Vortex LevelDB migration completed: profile=%s mods=%d created=%d reused=%d",
            safe_name, report["modsInProfile"], report["modsCreated"], report["modsReused"],
        )
        return final_info
    except Exception as exc:
        logger.exception("Direct MO2 -> Vortex LevelDB migration failed; starting rollback")
        rollback_safe = True
        try:
            ensure_mod_managers_closed(runner=runner, platform_name=platform, manager_names=required_manager_set)
        except Exception:
            rollback_safe = False
            logger.exception("Rollback blocked because a mod manager may still be using state.v2")
        if rollback_safe:
            if backup_created and state_backup_copy.is_dir():
                try:
                    if db_dir.exists():
                        shutil.rmtree(db_dir)
                    shutil.copytree(state_backup_copy, db_dir)
                    logger.warning("Restored Vortex state.v2 from direct LevelDB rollback backup: %s", state_backup_copy)
                except Exception:
                    logger.exception("CRITICAL: direct Vortex LevelDB rollback failed; backup remains at %s", backup_root)
            if created_profile_dir is not None:
                shutil.rmtree(created_profile_dir, ignore_errors=True)
            if replaced_profile_dir_backup is not None and replaced_profile_dir_backup.is_dir():
                try:
                    restore_profile_dir = target_root / game_id / "profiles" / report["profileId"]
                    if restore_profile_dir.exists():
                        shutil.rmtree(restore_profile_dir)
                    shutil.copytree(replaced_profile_dir_backup, restore_profile_dir, symlinks=True)
                    logger.warning("Restored previous Vortex profile files after failed direct overwrite: %s", restore_profile_dir)
                except Exception:
                    logger.exception("Could not restore the previous Vortex profile files; backup remains at %s", replaced_profile_dir_backup)
            _rollback_staged_mod_folders(created_folders, replaced_staging_folders, logger)
        else:
            logger.critical(
                "SAFETY STOP: Vortex/MO2 may still be using its data. No database rollback was performed. "
                "Close both managers and restore from: %s", backup_root,
            )
        raise
    finally:
        for temporary in temporary_folders:
            shutil.rmtree(temporary, ignore_errors=True)