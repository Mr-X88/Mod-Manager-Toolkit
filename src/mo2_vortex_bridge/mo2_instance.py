"""MO2 instance discovery and configuration-aware path resolution.

MO2 portable instances keep ModOrganizer.ini beside the executable. Global
instances keep their INI below %LOCALAPPDATA%\\ModOrganizer while the actual
mods/profiles/downloads directories are configured independently in that INI.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Iterable

_EXECUTABLE_HINTS: dict[str, Path] = {}


def _casefold_child(directory: Path, name: str) -> Path | None:
    try:
        for item in directory.iterdir():
            if item.name.casefold() == name.casefold():
                return item
    except OSError:
        return None
    return None


def _ini_path(root: Path) -> Path | None:
    candidate = _casefold_child(root, "ModOrganizer.ini")
    return candidate if candidate is not None and candidate.is_file() else None


def _read_config(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str.lower
    with path.open("r", encoding="utf-8-sig") as handle:
        parser.read_file(handle)
    return parser


def _config_values(parser: configparser.ConfigParser) -> dict[str, str]:
    values: dict[str, str] = {}
    ordered_sections = sorted(
        parser.sections(),
        key=lambda item: (0 if item.casefold() == "settings" else
                          1 if item.casefold() == "general" else 2, item.casefold()),
    )
    for section_name in ordered_sections:
        for key, value in parser.items(section_name):
            cleaned = str(value).strip().strip('"')
            if cleaned and key.casefold() not in values:
                values[key.casefold()] = cleaned
    return values


def _expand_mo2_value(raw: str, *, root: Path, base: Path) -> str:
    value = os.path.expandvars(str(raw).strip().strip('"'))
    # Windows environment expansion is case-insensitive; os.path.expandvars
    # handles it on Windows, while this also keeps tests/platform edge cases
    # deterministic when a %TOKEN% survives expansion.
    env = {key.casefold(): val for key, val in os.environ.items()}
    for match in re.findall(r"%([^%]+)%", value):
        replacement = env.get(match.casefold())
        if replacement is not None:
            value = re.sub(rf"%{re.escape(match)}%", lambda _m: replacement, value, flags=re.IGNORECASE)
    replacements = {
        "%BASE_DIR%": str(base), "%INSTDIR%": str(root),
        "{MO2}": str(root), "{BASE}": str(base),
    }
    for token, replacement in replacements.items():
        value = value.replace(token, replacement).replace(token.lower(), replacement)
    return value


def _path_from_setting(raw: str | None, *, root: Path, base: Path, default_name: str) -> Path:
    if not raw:
        return base / default_name
    expanded = _expand_mo2_value(raw, root=root, base=base)
    candidate = Path(expanded).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    return Path(os.path.abspath(os.fspath(candidate)))


def mo2_instance_paths(instance_root: str | Path) -> dict[str, Path | None]:
    """Return the configured MO2 data folders for a resolved instance root."""
    root = Path(instance_root).expanduser().resolve()
    ini = _ini_path(root)
    if ini is None:
        # Portable/test instances can be identified by their native MO2 folder
        # layout before the application has written ModOrganizer.ini.
        return {
            "root": root, "ini": None, "base": root,
            "mods": root / "mods", "profiles": root / "profiles",
            "downloads": root / "downloads", "overwrite": root / "overwrite",
            "caches": root / "webcache", "executable": _casefold_child(root, "ModOrganizer.exe"),
            "configured": {"mods": False, "profiles": False, "downloads": False, "overwrite": False, "caches": False},
        }

    try:
        parser = _read_config(ini)
    except (OSError, UnicodeError, configparser.Error) as exc:
        raise OSError(f"Could not read MO2 instance configuration: {ini}: {exc}") from exc
    values = _config_values(parser)
    configured_keys = {
        "mods": ("mod_directory", "mods_directory", "moddirectory", "modsdirectory"),
        "profiles": ("profiles_directory", "profile_directory", "profilesdirectory"),
        "downloads": ("downloads_directory", "download_directory", "downloadsdirectory", "downloaddirectory"),
        "overwrite": ("overwrite_directory", "overwritedirectory"),
        "caches": ("cache_directory", "caches_directory", "cachedirectory"),
    }
    configured_flags = {kind: any(bool(values.get(key)) for key in keys) for kind, keys in configured_keys.items()}
    base_raw = next((values[key] for key in ("base_directory", "basedirectory", "base_dir") if values.get(key)), "")
    if base_raw:
        expanded_base = _expand_mo2_value(base_raw, root=root, base=root)
        base = Path(expanded_base).expanduser()
        if not base.is_absolute():
            base = root / base
        base = Path(os.path.abspath(os.fspath(base)))
    else:
        base = root

    def setting(*keys: str, default: str) -> Path:
        raw = next((values[key] for key in keys if values.get(key)), None)
        return _path_from_setting(raw, root=root, base=base, default_name=default)

    executable = _casefold_child(root, "ModOrganizer.exe")
    if executable is None:
        executable = _casefold_child(base, "ModOrganizer.exe")
    return {
        "root": root, "ini": ini, "base": base,
        "mods": setting("mod_directory", "mods_directory", "moddirectory", "modsdirectory", default="mods"),
        "profiles": setting("profiles_directory", "profile_directory", "profilesdirectory", default="profiles"),
        "downloads": setting("downloads_directory", "download_directory", "downloadsdirectory", "downloaddirectory", default="downloads"),
        "overwrite": setting("overwrite_directory", "overwritedirectory", default="overwrite"),
        "caches": setting("cache_directory", "caches_directory", "cachedirectory", default="webcache"),
        "executable": executable,
        "configured": configured_flags,
    }



def mo2_game_folder(instance_root: str | Path) -> Path | None:
    """Return the game folder that is set in an MO2 instance."""
    ini = _ini_path(Path(instance_root).expanduser().resolve())
    if ini is None:
        return None
    raw = _config_values(_read_config(ini)).get("gamepath", "")
    match = re.fullmatch(r"@ByteArray\((.*)\)", raw)
    # Qt writes backslashes twice and other characters as UTF-8 bytes (\\xc3).
    data = re.sub(
        rb"\\(?:x([0-9a-fA-F]{1,2})|(.))",
        lambda item: bytes([int(item[1], 16)]) if item[1] else item[2],
        (match[1] if match else raw).encode("utf-8"))
    for folder in (Path(data.decode("utf-8", errors="replace")), Path(raw)):  # raw: edited by hand
        if folder.is_absolute() and folder.is_dir():
            return folder
    return None


def detect_mo2_fomod_plus_plugins(instance_root: str | Path) -> dict[str, Any]:
    """Check only the selected MO2 instance's direct plugins folder.

    This is an existence check, not a plugin load or a recursive disk search.
    The DLL names are reported so the caller can distinguish installer,
    scanner and patch-finder components.
    """
    root = Path(instance_root).expanduser().resolve()
    paths = mo2_instance_paths(root)
    # MO2's configured basePath can be on a separate data drive. Plugins are
    # installed beside the selected MO2 executable, not beside mods/downloads.
    executable = paths.get("executable")
    if not isinstance(executable, Path) or not executable.is_file():
        executable = _EXECUTABLE_HINTS.get(os.path.normcase(str(root)))
    if not isinstance(executable, Path) or not executable.is_file():
        portable_executable = root / "ModOrganizer.exe"
        executable = portable_executable if portable_executable.is_file() else None
    plugin_dir = (executable.parent / "plugins") if isinstance(executable, Path) else (root / "plugins")
    found: list[str] = []
    if plugin_dir.is_dir() and not plugin_dir.is_symlink():
        try:
            for entry in plugin_dir.iterdir():
                if (entry.is_file() and not entry.is_symlink()
                        and entry.name.casefold().startswith("fomod_plus")
                        and entry.suffix.casefold() == ".dll"):
                    found.append(entry.name)
        except OSError:
            return {
                "detected": False, "state": "unreadable", "pluginDirectoryName": plugin_dir.name,
                "files": [],
            }
    found.sort(key=str.casefold)
    return {
        "detected": bool(found),
        "state": "detected" if found else ("directory_missing" if not plugin_dir.is_dir() else "not_found"),
        "pluginDirectoryName": plugin_dir.name,
        "files": found,
    }

def _instance_hints_path() -> Path | None:
    """Return a small per-user cache for explicitly selected MO2 locations."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata).expanduser() / "MO2VortexTransferBridge" / "mo2_instance_hints.json"


def _read_instance_hints() -> list[dict[str, str]]:
    path = _instance_hints_path()
    if path is None or not path.is_file():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    entries = value.get("instances") if isinstance(value, dict) else None
    if not isinstance(entries, list):
        return []
    return [
        {key: str(entry.get(key, "")).strip() for key in ("root", "executable") if str(entry.get(key, "")).strip()}
        for entry in entries if isinstance(entry, dict) and str(entry.get("root", "")).strip()
    ]


def remember_mo2_instance(instance_root: str | Path, executable: str | Path | None = None) -> Path:
    """Remember an instance after the user explicitly selects or successfully scans it.

    This allows a portable MO2 installation outside standard folders to be
    found on the next Bridge start even when MO2 is not currently running.
    Only the most recent 12 validated instance locations are kept locally.
    """
    root = resolve_mo2_instance(instance_root)
    paths = mo2_instance_paths(root)
    root_key = os.path.normcase(str(root.resolve()))
    actual_executable = (Path(executable).expanduser() if executable else
                         paths.get("executable") or _EXECUTABLE_HINTS.get(root_key))
    if isinstance(actual_executable, Path) and actual_executable.is_file():
        _remember_executable(root, actual_executable)
    path = _instance_hints_path()
    if path is not None:
        root_text = str(root.resolve())
        executable_text = (str(actual_executable.resolve())
                           if isinstance(actual_executable, Path) and actual_executable.is_file() else "")
        entries = [item for item in _read_instance_hints()
                   if os.path.normcase(os.path.abspath(item.get("root", ""))) != os.path.normcase(root_text)]
        entries.insert(0, {"root": root_text, "executable": executable_text})
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps({"instances": entries[:12]}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            pass
    return root


def _global_instance_roots() -> list[Path]:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return []
    global_root = Path(local).expanduser() / "ModOrganizer"
    try:
        children = [item for item in global_root.iterdir() if item.is_dir() and _ini_path(item)]
    except OSError:
        return []
    return sorted(children, key=lambda item: item.name.casefold())



def _portable_install_candidates() -> list[Path]:
    """Find portable MO2 installs in standard program/user roots, shallowly."""
    bases: list[Path] = []
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        value = os.environ.get(env_name)
        if value:
            base = Path(value).expanduser()
            bases.extend((base, base / "Programs"))
    home = Path.home()
    bases.extend((home / "Games", home / "Documents" / "Games", home / "Modding"))
    result: list[Path] = []
    seen: set[str] = set()
    for base in bases:
        candidates = [base / "Mod Organizer 2", base / "ModOrganizer 2", base]
        try:
            candidates.extend(item for item in base.iterdir() if item.is_dir())
        except OSError:
            pass
        for folder in candidates:
            marker = os.path.normcase(os.path.abspath(os.fspath(folder)))
            if marker in seen:
                continue
            seen.add(marker)
            executable = _casefold_child(folder, "ModOrganizer.exe") if folder.is_dir() else None
            if executable is not None and executable.is_file():
                result.append(folder)
    return result

def _registry_strings() -> list[str]:
    if os.name != "nt":
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    key_path = r"Software\Mod Organizer Team\Mod Organizer"
    values: list[str] = []
    for hive in (winreg.HKEY_CURRENT_USER,):
        try:
            with winreg.OpenKey(hive, key_path) as key:
                index = 0
                while True:
                    try:
                        name, value, value_type = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    if value_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str) and value.strip():
                        values.extend((name, value))
        except OSError:
            continue
    return values



def _uninstall_registry_executables() -> list[Path]:
    """Find registered MO2 installs through Windows Add/Remove Programs data."""
    if os.name != "nt":
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    registry_roots = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    found: list[Path] = []
    for hive, key_path in registry_roots:
        try:
            with winreg.OpenKey(hive, key_path) as root_key:
                subkey_count = winreg.QueryInfoKey(root_key)[0]
                subkeys = [winreg.EnumKey(root_key, index) for index in range(subkey_count)]
        except OSError:
            continue
        for subkey_name in subkeys:
            try:
                with winreg.OpenKey(hive, key_path + "\\" + subkey_name) as subkey:
                    values: dict[str, str] = {}
                    value_count = winreg.QueryInfoKey(subkey)[1]
                    for index in range(value_count):
                        try:
                            name, value, value_type = winreg.EnumValue(subkey, index)
                        except OSError:
                            continue
                        if value_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str):
                            values[str(name).casefold()] = os.path.expandvars(value.strip().strip('"'))
            except OSError:
                continue
            display = values.get("displayname", "").casefold()
            if "mod organizer" not in display and "modorganizer" not in display:
                continue
            locations: list[Path] = []
            for key in ("installlocation", "installdir", "install_path"):
                raw = values.get(key, "").strip()
                if raw:
                    locations.append(Path(raw))
            for key in ("displayicon", "uninstallstring", "quietuninstallstring", "modify_path"):
                raw = values.get(key, "").strip()
                if raw:
                    # DisplayIcon may append ,0; uninstall commands may be
                    # quoted and followed by command-line switches.
                    match = re.search(r'(?i)["\']?([^"\']+?\.exe)(?:["\']|,\s*\d+|\s|$)', raw)
                    if match:
                        locations.append(Path(match.group(1)))
            for location in locations:
                candidates = [location]
                if location.suffix.casefold() == ".exe":
                    candidates.append(location.parent / "ModOrganizer.exe")
                else:
                    candidates.append(location / "ModOrganizer.exe")
                    candidates.append(location / "Mod Organizer 2" / "ModOrganizer.exe")
                for candidate in candidates:
                    try:
                        if candidate.is_file() and candidate.name.casefold() == "modorganizer.exe":
                            found.append(candidate.resolve())
                            break
                    except OSError:
                        continue
    deduped: dict[str, Path] = {}
    for item in found:
        deduped.setdefault(os.path.normcase(str(item)), item)
    return list(deduped.values())

def _app_path_executables() -> list[Path]:
    if os.name != "nt":
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    result: list[Path] = []
    subkey = r"Software\Microsoft\Windows\CurrentVersion\App Paths\ModOrganizer.exe"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, _kind = winreg.QueryValueEx(key, None)
            if value:
                executable = Path(os.path.expandvars(str(value).strip().strip('"')))
                if executable.is_file():
                    result.append(executable)
        except OSError:
            continue
    return result


def _running_mo2_executables() -> list[Path]:
    """Return full paths of currently running ModOrganizer.exe processes.

    This is important for portable instances installed in arbitrary folders:
    MO2 does not register a portable instance in the global-instance list, so
    a process-path lookup is the only reliable automatic discovery source when
    its folder is outside conventional install locations.
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        enum_processes = psapi.EnumProcesses
        enum_processes.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD)]
        enum_processes.restype = wintypes.BOOL
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        query_image = kernel32.QueryFullProcessImageNameW
        query_image.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        query_image.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        process_ids = (wintypes.DWORD * 8192)()
        bytes_needed = wintypes.DWORD()
        if not enum_processes(process_ids, ctypes.sizeof(process_ids), ctypes.byref(bytes_needed)):
            return []
        count = min(int(bytes_needed.value // ctypes.sizeof(wintypes.DWORD)), len(process_ids))
        found: dict[str, Path] = {}
        process_query_limited_information = 0x1000
        for process_id in process_ids[:count]:
            handle = open_process(process_query_limited_information, False, int(process_id))
            if not handle:
                continue
            try:
                buffer = ctypes.create_unicode_buffer(32768)
                length = wintypes.DWORD(len(buffer))
                if not query_image(handle, 0, buffer, ctypes.byref(length)):
                    continue
                executable = Path(buffer.value)
                if executable.name.casefold() == "modorganizer.exe":
                    try:
                        resolved = executable.resolve()
                        found.setdefault(os.path.normcase(str(resolved)), resolved)
                    except OSError:
                        continue
            finally:
                close_handle(handle)
        return list(found.values())
    except (AttributeError, OSError, TypeError, ValueError):
        return []


def _remember_executable(root: Path, executable: Path | None) -> None:
    if executable is None:
        return
    try:
        if executable.is_file():
            _EXECUTABLE_HINTS[os.path.normcase(str(root.resolve()))] = executable.resolve()
    except OSError:
        return


def _resolve_exe_directory(selected_dir: Path, global_roots: list[Path]) -> Path | None:
    # A portable install normally keeps its own INI next to ModOrganizer.exe.
    if _ini_path(selected_dir) is not None:
        _remember_executable(selected_dir, _casefold_child(selected_dir, "ModOrganizer.exe"))
        return selected_dir.resolve()

    matches: list[Path] = []
    selected_norm = os.path.normcase(os.path.abspath(os.fspath(selected_dir)))
    for root in global_roots:
        try:
            paths = mo2_instance_paths(root)
        except OSError:
            continue
        candidate_values = [paths.get("base"), paths.get("mods"), paths.get("profiles"), paths.get("downloads")]
        for value in candidate_values:
            if not isinstance(value, Path):
                continue
            value_norm = os.path.normcase(os.path.abspath(os.fspath(value)))
            if value_norm == selected_norm or value_norm.startswith(selected_norm + os.sep) or selected_norm.startswith(value_norm + os.sep):
                matches.append(root)
                break
    matches = list(dict.fromkeys(matches))

    # MO2 records its last-used global instance under this registry key. Read
    # string values generically because key/value names differ between builds.
    name_matches = [root for root in global_roots if root.name.casefold() == selected_dir.name.casefold()]
    registry_names = {Path(value.strip().strip('"')).name.casefold() for value in _registry_strings() if value.strip()}
    registry_matches = [root for root in global_roots if root.name.casefold() in registry_names]
    if len(matches) == 1:
        chosen = matches[0]
    elif len(name_matches) == 1:
        chosen = name_matches[0]
    elif len(registry_matches) == 1:
        chosen = registry_matches[0]
    elif len(global_roots) == 1:
        chosen = global_roots[0]
    else:
        return None
    _remember_executable(chosen, _casefold_child(selected_dir, "ModOrganizer.exe"))
    return chosen.resolve()


def resolve_mo2_instance(path: str | Path) -> Path:
    """Resolve a portable or global MO2 instance from either its data or app folder."""
    raw = str(path).strip().strip('"')
    if not raw:
        raise FileNotFoundError("Select an MO2 instance folder or a folder containing ModOrganizer.exe.")
    candidate = Path(raw).expanduser()
    if candidate.is_file():
        if candidate.name.casefold() == "modorganizer.exe":
            candidate = candidate.parent
        else:
            candidate = candidate.parent
    candidate = candidate.resolve()
    if candidate.name.casefold() in {"mods", "profiles", "downloads"}:
        candidate = candidate.parent

    ini = _ini_path(candidate)
    if ini is not None:
        # The INI is MO2's instance marker. Do not reject an otherwise valid
        # instance just because its configured Mods/Profiles folders are on a
        # disconnected or temporarily unavailable drive. The operation that
        # needs those payloads (inspect, transfer, cleanup, backup) validates
        # the configured data directories and reports the precise missing path.
        paths = mo2_instance_paths(candidate)
        _remember_executable(
            candidate, paths.get("executable") if isinstance(paths.get("executable"), Path) else None
        )
        return candidate

    # Portable instances can be recognized by their conventional native folders
    # even before an INI has been generated by MO2.
    if (candidate / "mods").is_dir() and (candidate / "profiles").is_dir():
        _remember_executable(candidate, _casefold_child(candidate, "ModOrganizer.exe"))
        return candidate

    executable = _casefold_child(candidate, "ModOrganizer.exe")
    if executable is not None and executable.is_file():
        resolved = _resolve_exe_directory(candidate, _global_instance_roots())
        if resolved is not None:
            return resolved
        # The selected executable directory is still a valid application
        # endpoint even when the data INI lives in a global-instance root that
        # cannot be resolved yet (or the instance is not fully initialized).
        _remember_executable(candidate, executable)
        return candidate

    raise FileNotFoundError(
        f"Not an MO2 instance or application folder: {candidate}. Select a folder containing "
        f"ModOrganizer.exe, a ModOrganizer.ini, or a portable 'mods' and 'profiles' layout."
    )


def discover_mo2_instances(extra_candidates: Iterable[str | Path] = ()) -> list[Path]:
    """Find configured MO2 instances without assuming a user-specific path."""
    candidates: list[Path] = []
    for hint in _read_instance_hints():
        try:
            root = resolve_mo2_instance(hint["root"])
            executable_text = hint.get("executable", "")
            if executable_text:
                _remember_executable(root, Path(executable_text))
            candidates.append(root)
        except (OSError, ValueError, RuntimeError):
            continue
    for raw in extra_candidates:
        if raw is None or not str(raw).strip():
            continue
        try:
            candidates.append(resolve_mo2_instance(raw))
        except (OSError, ValueError, RuntimeError):
            continue
    for env_name in ("MO2_INSTANCE", "MODORGANIZER2_INSTANCE", "MOD_ORGANIZER_2_PATH"):
        raw = os.environ.get(env_name)
        if raw:
            try:
                candidates.append(resolve_mo2_instance(raw))
            except (OSError, ValueError, RuntimeError):
                continue
    # Running portable instances can live anywhere, including nonstandard
    # drives/folders. Their real process image path is more reliable than
    # guessing an installation directory.
    for executable in _running_mo2_executables():
        try:
            candidates.append(resolve_mo2_instance(executable))
        except (OSError, ValueError, RuntimeError):
            pass
    for executable in (*_app_path_executables(), *_uninstall_registry_executables()):
        try:
            candidates.append(resolve_mo2_instance(executable))
        except (OSError, ValueError, RuntimeError):
            pass
    for folder in _portable_install_candidates():
        try:
            candidates.append(resolve_mo2_instance(folder))
        except (OSError, ValueError, RuntimeError):
            pass
    for folder in _global_instance_roots():
        try:
            candidates.append(resolve_mo2_instance(folder))
        except (OSError, ValueError, RuntimeError):
            continue

    deduped: dict[str, Path] = {}
    for item in candidates:
        try:
            resolved = item.resolve()
            deduped.setdefault(os.path.normcase(str(resolved)), resolved)
        except OSError:
            continue
    return sorted(deduped.values(), key=lambda item: item.name.casefold())


def detect_mo2_instance(extra_candidates: Iterable[str | Path] = ()) -> Path | None:
    """Choose the active MO2 instance for automatic UI defaults.

    Resolution priority mirrors MO2: a running portable executable identifies
    its own instance, while a global instance is selected by the last-used
    instance name stored in the MO2 registry key.
    """
    instances = discover_mo2_instances(extra_candidates)
    if not instances:
        return None
    running_instances: list[Path] = []
    for executable in _running_mo2_executables():
        try:
            running_instances.append(resolve_mo2_instance(executable))
        except (OSError, ValueError, RuntimeError):
            continue
    running_unique = {os.path.normcase(str(item.resolve())): item.resolve() for item in running_instances}
    if len(running_unique) == 1:
        return remember_mo2_instance(next(iter(running_unique.values())))
    # MO2's exact last-used key value is represented among the registry strings.
    # The generic values are also checked for compatibility with older builds.
    registry_names = {Path(value.strip().strip('"')).name.casefold() for value in _registry_strings() if value.strip()}
    registry_matches = [item for item in instances if item.name.casefold() in registry_names]
    if len(registry_matches) == 1:
        return remember_mo2_instance(registry_matches[0])
    # For portable installs the global last-instance value is intentionally
    # empty in MO2. A prior explicit Bridge selection is therefore the stable
    # discovery hint when the portable executable is currently closed.
    for hint in _read_instance_hints():
        try:
            saved = resolve_mo2_instance(hint["root"])
        except (OSError, ValueError, RuntimeError):
            continue
        if any(os.path.normcase(str(saved.resolve())) == os.path.normcase(str(item.resolve())) for item in instances):
            executable_text = hint.get("executable", "")
            if executable_text:
                _remember_executable(saved, Path(executable_text))
            return saved
    if len(instances) == 1:
        return remember_mo2_instance(instances[0])
    # MO2 updates the active instance INI when it is selected. Prefer the most
    # recently modified configuration, but leave every endpoint independently editable.
    selected = max(instances, key=lambda item: (_ini_path(item).stat().st_mtime if _ini_path(item) else 0, item.name.casefold()))
    return remember_mo2_instance(selected)


def discover_mo2_executable(instance_root: str | Path) -> Path:
    """Locate ModOrganizer.exe for an instance, including global instances."""
    root = Path(instance_root).expanduser().resolve()
    hint = _EXECUTABLE_HINTS.get(os.path.normcase(str(root)))
    if hint is not None and hint.is_file():
        return hint
    try:
        paths = mo2_instance_paths(root)
    except OSError:
        paths = {}
    for candidate in (paths.get("executable"), root / "ModOrganizer.exe", paths.get("base", None)):
        if isinstance(candidate, Path):
            executable = candidate if candidate.name.casefold() == "modorganizer.exe" else _casefold_child(candidate, "ModOrganizer.exe")
            if executable is not None and executable.is_file():
                _remember_executable(root, executable)
                return executable.resolve()
    for executable in (*_app_path_executables(), *_uninstall_registry_executables()):
        _remember_executable(root, executable)
        return executable.resolve()
    which = shutil.which("ModOrganizer.exe") or shutil.which("ModOrganizer")
    if which:
        executable = Path(which)
        if executable.is_file():
            _remember_executable(root, executable)
            return executable.resolve()
    # Search common installation roots only; never scan whole drives or use a
    # machine-specific/user-specific hard-coded location.
    candidates: list[Path] = []
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        value = os.environ.get(env_name)
        if value:
            base = Path(value)
            candidates.extend((
                base / "Mod Organizer 2" / "ModOrganizer.exe",
                base / "ModOrganizer 2" / "ModOrganizer.exe",
                base / "Programs" / "Mod Organizer 2" / "ModOrganizer.exe",
            ))
    home = Path.home()
    candidates.extend((
        home / "Games" / "Mod Organizer 2" / "ModOrganizer.exe",
        home / "Mod Organizer 2" / "ModOrganizer.exe",
    ))
    for folder in _portable_install_candidates():
        executable = _casefold_child(folder, "ModOrganizer.exe")
        if executable is not None and executable.is_file():
            candidates.append(executable)
    for candidate in candidates:
        if candidate.is_file():
            _remember_executable(root, candidate)
            return candidate.resolve()
    raise FileNotFoundError(
        f"ModOrganizer.exe could not be located for the selected MO2 instance: {root}. "
        f"Browse to the MO2 application folder once or register ModOrganizer.exe in Windows App Paths."
    )
