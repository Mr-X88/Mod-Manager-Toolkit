"""Read-only, profile-aware runtime context adapters for FOMOD reconstruction.

Only dependencies declared by the exact ModuleConfig.xml being reconstructed
are inspected. Unknown state is deliberately retained whenever the selected
manager profile or its effective file view cannot be established.
"""
from __future__ import annotations

import logging
import os
import re
from functools import cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable

_PLUGIN_EXTENSIONS = {".esp", ".esm", ".esl"}
_MAX_DIRECTORY_ENTRIES = 750_000

# Mirrors Vortex gamebryo_plugin_management/util/gameSupport.ts. The format is
# chosen by the game integration, not inferred from whether a file happens to
# contain at least one active marker (a Fallout-4-format profile can have zero).
_VORTEX_FALLOUT4_PLUGIN_FORMAT_GAMES = {
    "skyrimse", "skyrimvr", "fallout4", "fallout4vr",
    "starfield", "enderalspecialedition",
}
_VORTEX_ORIGINAL_PLUGIN_FORMAT_GAMES = {
    "skyrim", "enderal", "fallout3", "falloutnv", "oblivion",
    "oblivionremastered",
}

# The engine loads these files itself. Managers therefore leave them out of
# plugins.txt and list them only in loadorder.txt; they are not disabled there.
_MAIN_GAME_MASTERS = {
    "skyrim.esm", "update.esm", "fallout3.esm", "falloutnv.esm", "fallout4.esm",
    "fallout4_vr.esm", "oblivion.esm", "starfield.esm",
}
_IMPLICIT_GAME_PLUGINS = {
    "dawnguard.esm", "hearthfires.esm", "dragonborn.esm", "skyrimvr.esm", "_resourcepack.esl",
    "dlcrobot.esm", "dlcworkshop01.esm", "dlcworkshop02.esm", "dlcworkshop03.esm",
    "dlccoast.esm", "dlcnukaworld.esm",
}
_CREATION_CLUB_PLUGIN = re.compile(r"cc[a-z0-9]{3}(?:sse|fo4)\d{3}", re.IGNORECASE)


def _loaded_by_game(plugin: str, *, marker_format: bool) -> bool:
    """Whether a plugin that is missing from plugins.txt is loaded anyway.

    Only the starred (Skyrim SE/Fallout 4) format loads DLC and Creation Club
    files implicitly. Older games list their DLC like any other plugin.
    """
    name = plugin.casefold()
    return name in _MAIN_GAME_MASTERS or (marker_format and (
        name in _IMPLICIT_GAME_PLUGINS or _CREATION_CLUB_PLUGIN.match(name) is not None))


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _safe_relative(value: Any) -> str | None:
    raw = str(value or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or raw.startswith("//"):
        return None
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw:
        return None
    raw_parts = raw.split("/")
    posix = PurePosixPath(raw)
    windows = PureWindowsPath(raw)
    if (posix.is_absolute() or windows.is_absolute() or windows.drive
            or any(part in {"", ".", ".."} or ":" in part for part in raw_parts)):
        return None
    return "/".join(raw_parts)


def _dependency_inventory(root: Any) -> dict[str, Any]:
    """Collect only runtime dependencies from condition elements in ModuleConfig."""
    refs: list[str] = []
    game_versions: list[str] = []
    fomm_versions: list[str] = []
    script_extender_versions: list[str] = []
    for node in root.iter():
        tag = str(node.tag).split("}")[-1].casefold()
        attrs = getattr(node, "attrib", {})
        if tag == "filedependency":
            value = _safe_relative(attrs.get("file"))
            if value and value.casefold() not in {item.casefold() for item in refs}:
                refs.append(value)
        elif tag == "gamedependency":
            value = str(attrs.get("version") or "").strip()
            if value:
                game_versions.append(value)
        elif tag == "fommdependency":
            value = str(attrs.get("version") or "").strip()
            if value:
                fomm_versions.append(value)
        elif tag in {"fosedependency", "script extenderdependency"}:
            value = str(attrs.get("version") or "").strip()
            if value:
                script_extender_versions.append(value)
    return {
        "fileDependencies": refs,
        "gameDependencies": game_versions,
        "fommDependencies": fomm_versions,
        "scriptExtenderDependencies": script_extender_versions,
        "requiresExternalContext": bool(refs or game_versions or fomm_versions or script_extender_versions),
    }


def _safe_root(path: str | Path | None) -> Path | None:
    if path is None:
        return None
    try:
        raw = Path(path).expanduser()
        if raw.is_symlink():
            return None
        resolved = raw.resolve(strict=True)
        return resolved if resolved.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


class _FileView:
    """Files of the enabled mods and the game folder; every folder is read once.

    None as an answer means that the evidence is uncertain. Links are not followed.
    """

    def __init__(self) -> None:
        self.entries_read = 0
        self._folders: dict[str, dict[str, list[os.DirEntry[str]]] | None] = {}
        self._plugins: dict[str, tuple[dict[str, int], bool] | None] = {}

    @property
    def complete(self) -> bool:
        return self.entries_read <= _MAX_DIRECTORY_ENTRIES

    def _folder(self, folder: str) -> dict[str, list[os.DirEntry[str]]] | None:
        if folder not in self._folders:
            found: dict[str, list[os.DirEntry[str]]] | None = {}
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        self.entries_read += 1
                        found.setdefault(entry.name.casefold(), []).append(entry)
            except OSError:
                found = None
            self._folders[folder] = found if self.complete else None
        return self._folders[folder]

    def has_file(self, root: Path, relative: str) -> bool | None:
        """Look a path up without regard to upper and lower case."""
        safe = _safe_relative(relative)
        if not safe:
            return None
        folder = str(root)
        *parents, name = safe.casefold().split("/")
        try:
            for part in [*parents, name]:
                entries = self._folder(folder)
                if entries is None:
                    return None
                matches = entries.get(part, [])
                if len(matches) != 1:
                    return None if matches else False
                if matches[0].is_symlink():
                    return None
                folder = matches[0].path
                if part is not name and not matches[0].is_dir(follow_symlinks=False):
                    return False
            return matches[0].is_file(follow_symlinks=False)
        except OSError:
            return None

    def has_plugin(self, root: Path, basename: str) -> bool | None:
        """Find a plugin anywhere below the root, like the plugin lists of MO2 and Vortex."""
        key = str(root)
        if key not in self._plugins:
            self._plugins[key] = self._read_plugins(key)
        index = self._plugins[key]
        if index is None:
            return None
        names, uncertain = index
        count = names.get(basename.casefold(), 0)
        return True if count == 1 else None if count or uncertain else False

    def _read_plugins(self, root: str) -> tuple[dict[str, int], bool] | None:
        names: dict[str, int] = {}
        uncertain = False
        stack = [root]
        try:
            while stack:
                with os.scandir(stack.pop()) as entries:
                    for entry in entries:
                        self.entries_read += 1
                        try:
                            if entry.is_symlink():
                                uncertain = True
                            elif entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif os.path.splitext(entry.name)[1].casefold() in _PLUGIN_EXTENSIONS:
                                name = entry.name.casefold()
                                names[name] = names.get(name, 0) + 1
                        except OSError:
                            uncertain = True
                if not self.complete:
                    return None
        except OSError:
            return None
        return names, uncertain


def _read_plugin_states(profile_dir: Path | None, *, manager: str = "mo2",
                        plugin_format: str | None = None) -> tuple[dict[str, str], bool, str]:
    """Read profile plugin activation markers using each manager's native format.

    MO2 uses starred active entries and bare inactive entries when marker mode
    is present. Vortex writes all active Skyrim/original-format plugins without
    stars, while Fallout-4-format files mark active entries with a leading '*'.
    Vortex's loadorder.txt also retains disabled plugin entries.
    """
    if profile_dir is None:
        return {}, False, "profile_directory_unavailable"
    source = profile_dir / "plugins.txt"
    try:
        if source.is_symlink() or not source.is_file():
            return {}, False, "plugins_txt_missing"
        lines = source.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return {}, False, "plugins_txt_unreadable"

    parsed: dict[str, str | None] = {}
    starred = 0
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        active = line.startswith("*")
        name = line[1:].strip() if active else line
        if Path(name).suffix.casefold() not in _PLUGIN_EXTENSIONS:
            continue
        parsed[name.casefold()] = "Active" if active else None
        starred += int(active)

    if str(manager).casefold() == "vortex":
        # Vortex's gameSupport pluginTXTFormat is authoritative. Original
        # format lists active plugins only; Fallout4 format lists both states
        # and prefixes active entries. Unknown game formats remain Unknown.
        format_name = str(plugin_format or "").casefold()
        for key, value in list(parsed.items()):
            if value is not None:
                continue
            if format_name == "original":
                parsed[key] = "Active"
            elif format_name == "fallout4":
                parsed[key] = "Inactive"
            else:
                parsed[key] = "Unknown"
        load_order_path = profile_dir / "loadorder.txt"
        load_order_read = False
        try:
            if not load_order_path.is_symlink() and load_order_path.is_file():
                load_lines = load_order_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                load_order_read = True
                # A known Vortex game format lets us interpret entries in
                # loadorder.txt that are absent from plugins.txt as inactive.
                # For an unknown game format, do not infer activation state.
                load_order_only_state = (
                    "Inactive" if format_name in {"original", "fallout4"} else "Unknown"
                )
                for raw in load_lines:
                    name = raw.strip().lstrip("*").strip()
                    if Path(name).suffix.casefold() not in _PLUGIN_EXTENSIONS:
                        continue
                    if format_name in {"original", "fallout4"} and _loaded_by_game(
                            name, marker_format=format_name == "fallout4"):
                        parsed.setdefault(name.casefold(), "Active")
                    else:
                        parsed.setdefault(name.casefold(), load_order_only_state)
        except OSError:
            pass
        status = "read_with_loadorder" if load_order_read else "read"
    else:
        # If at least one star is present, MO2 uses explicit marker mode and
        # bare entries are inactive. With no star we retain Unknown, as does
        # the Test Tool, instead of guessing the game's file format.
        for key, value in list(parsed.items()):
            if value is None:
                parsed[key] = "Inactive" if starred else "Unknown"
        status = "read"

    return {key: value for key, value in parsed.items() if value is not None}, True, status


def _resolve_refs(view: _FileView, roots: list[Path], data_root: Path | None, refs: list[str], *,
                  plugin_states: dict[str, str], manager: str,
                  data_is_profile_effective: bool) -> tuple[dict[str, str], dict[str, str]]:
    files: dict[str, str] = {}
    plugins: dict[str, str] = {}
    for ref in refs:
        normalized = ref.replace("\\", "/").strip("/").casefold()
        suffix = PurePosixPath(normalized).suffix.casefold()
        is_plugin = suffix in _PLUGIN_EXTENSIONS
        present: bool | None = False
        for root in roots:
            found = view.has_file(root, normalized)
            if found is False and is_plugin:
                found = view.has_plugin(root, normalized.rsplit("/", 1)[-1])
            if found is True:
                present = True
                break
            if found is None:
                present = None
                break
        if present is not True and present is not None and data_root is not None:
            found = view.has_file(data_root, normalized)
            if found is False and is_plugin:
                found = view.has_plugin(data_root, normalized.rsplit("/", 1)[-1])
            present = found
        if is_plugin:
            basename = normalized.rsplit("/", 1)[-1]
            saved_state = plugin_states.get(basename)
            if saved_state is None and present is True and manager == "MO2" and _loaded_by_game(
                    basename, marker_format="Active" in plugin_states.values()):
                saved_state = "Active"  # MO2 leaves the files of the game out of plugins.txt
            if present is False and data_is_profile_effective and view.complete:
                # A profile-active entry whose plugin file cannot be found in
                # its complete effective file view is Missing, not Active.
                plugins[normalized] = "Missing"
            elif saved_state in {"Active", "Inactive"}:
                plugins[normalized] = saved_state
            elif manager == "Vortex" and present is True:
                # In the selected Vortex profile, a physically present plugin
                # not listed as active is inactive (the native active-only list
                # for original format, or the profile's loadorder list).
                plugins[normalized] = "Inactive"
            else:
                plugins[normalized] = "Unknown"
        else:
            # Nexus FOMOD installer and MO2 FOMOD Plus resolve ordinary files
            # through the effective virtual filesystem: present or missing,
            # never Inactive merely because a disabled mod contains a copy.
            if present is True:
                files[normalized] = "Active"
            elif present is False and data_is_profile_effective and view.complete:
                files[normalized] = "Missing"
            else:
                files[normalized] = "Unknown"
    return plugins, files


def enabled_mo2_mod_folders(profile: Path, mods: Path | None, overwrite: Path | None = None,
                            logger: logging.Logger | None = None) -> list[Path]:
    """Return the folders of the mods that are enabled in modlist.txt."""
    enabled_roots: list[Path] = [overwrite] if overwrite is not None else []
    modlist = profile / "modlist.txt"
    if mods is not None:
        try:
            if modlist.is_symlink() or not modlist.is_file():
                raise OSError("modlist.txt missing")
            states: dict[str, str] = {}
            for raw in modlist.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                line = raw.strip()
                if len(line) < 2 or line.startswith(("#", ";")) or line[0] not in {"+", "-"}:
                    continue
                name = line[1:].strip()
                if name:
                    states[name.casefold()] = "Active" if line[0] == "+" else "Inactive"
            dirs: dict[str, list[Path]] = {}
            for child in mods.iterdir():
                try:
                    if child.is_symlink() or not child.is_dir():
                        continue
                    dirs.setdefault(child.name.casefold(), []).append(child)
                except OSError:
                    continue
            for name, state in states.items():
                matches = dirs.get(name, [])
                if state == "Active" and len(matches) == 1:
                    enabled_roots.append(matches[0])
                elif state == "Active" and len(matches) > 1 and logger:
                    logger.warning("MO2 Runtime Context skipped ambiguous case-insensitive mod folder: %s", name)
        except OSError as exc:
            if logger:
                logger.warning("MO2 Runtime Context could not read selected profile modlist: %s", exc)
    return enabled_roots


def enabled_vortex_mod_folders(state: dict[str, Any], root: Path | None, game_id: str, profile: dict[str, Any],
                               logger: logging.Logger | None = None) -> list[Path]:
    """Return the staging folders of the mods that are enabled in this profile."""
    enabled_roots: list[Path] = []
    mods_by_game = _mapping(_mapping(state.get("persistent")).get("mods"))
    game_mods = _mapping(mods_by_game.get(str(game_id)))
    if profile:
        try:
            from .vortex_files import _profile_mod_status
            from .plugin_dependencies import resolve_vortex_mod_staging_folder
            for mod_id, raw_mod in game_mods.items():
                status, _evidence = _profile_mod_status(profile, str(mod_id), raw_mod)
                if status != "enabled":
                    continue
                mod = _mapping(raw_mod)
                attrs = _mapping(mod.get("attributes"))
                install_path = (attrs.get("installationPath") or mod.get("installationPath")
                                or mod.get("id") or mod_id)
                staging = resolve_vortex_mod_staging_folder(
                    state, root, str(game_id), str(install_path),
                ) if root is not None else None
                safe_staging = _safe_root(staging)
                if safe_staging is not None:
                    enabled_roots.append(safe_staging)
        except Exception as exc:
            if logger:
                logger.warning("Vortex Runtime Context could not enumerate enabled profile staging folders: %s", exc)
    return enabled_roots


def make_mo2_runtime_context_provider(profile_dir: str | Path | None,
                                      mods_dir: str | Path | None,
                                      logger: logging.Logger | None = None,
                                      *, game_data_dir: str | Path | None = None,
                                      mo2_instance_root: str | Path | None = None,
                                      mod_manager_version: str | None = None) -> Callable[[Any], dict[str, Any] | None]:
    """Create a lazy provider bound to one exact MO2 profile and configured mods path.

    The provider reads the profile and its files once; make a new one for each run.
    """
    profile = _safe_root(profile_dir)
    mods = _safe_root(mods_dir)
    overwrite = None
    if mo2_instance_root is not None:
        from .mo2_instance import mo2_game_folder, mo2_instance_paths
        try:
            overwrite = _safe_root(mo2_instance_paths(mo2_instance_root)["overwrite"])
            game = mo2_game_folder(mo2_instance_root) if game_data_dir is None else None
            game_data_dir = game / "Data" if game else game_data_dir
        except OSError as exc:
            if logger:
                logger.debug("MO2 game folder was unavailable for the FOMOD Runtime Context: %s", exc)
    data = _safe_root(game_data_dir)
    view = _FileView()

    @cache
    def read_profile() -> tuple[list[Path], tuple[dict[str, str], bool, str]]:
        return (enabled_mo2_mod_folders(profile, mods, overwrite, logger),
                _read_plugin_states(profile, manager="mo2"))

    def provider(module_config_root: Any) -> dict[str, Any] | None:
        inventory = _dependency_inventory(module_config_root)
        if not inventory["requiresExternalContext"]:
            if logger:
                logger.debug("FOMOD Runtime Context skipped: ModuleConfig uses no external runtime dependencies")
            return None
        if profile is None:
            if logger:
                logger.warning("MO2 FOMOD Runtime Context unavailable: selected profile directory could not be resolved")
            return {"plugins": {}, "files": {}, "gameDependencyPolicy": "unknown"}
        enabled_roots, (plugin_states, plugin_file_read, plugin_status) = read_profile()
        # Without the game folder of the instance, missing files remain Unknown
        # rather than being inferred from disabled mods.
        plugins, files = _resolve_refs(
            view, enabled_roots, data, inventory["fileDependencies"],
            plugin_states=plugin_states, manager="MO2",
            data_is_profile_effective=data is not None,
        )
        resolved_manager_version = mod_manager_version
        if resolved_manager_version is None and inventory["fommDependencies"] and mo2_instance_root is not None:
            # Read the selected MO2 executable's native Windows version resource.
            # This mirrors the mod-manager version exposed to FOMOD's
            # GetAppVersion delegate; no guess is made on non-Windows systems.
            try:
                from .mo2_instance import mo2_instance_paths
                from .skyrim_patch_sources import read_windows_file_version
                executable = mo2_instance_paths(mo2_instance_root).get("executable")
                if isinstance(executable, Path):
                    resolved_manager_version = read_windows_file_version(executable)
            except Exception as exc:
                if logger:
                    logger.debug("MO2 executable version was unavailable for FOMM dependency evaluation: %s", exc)
        context = {
            "plugins": plugins,
            "files": files,
            "gameDependencyPolicy": "unknown",
            "fommVersion": str(resolved_manager_version) if resolved_manager_version else None,
            "runtimeContextSource": "mo2_selected_profile_read_only",
            "runtimeContextCoverage": {
                "fileDependencyCount": len(inventory["fileDependencies"]),
                "gameDependencyCount": len(inventory["gameDependencies"]),
                "fommDependencyCount": len(inventory["fommDependencies"]),
                "scriptExtenderDependencyCount": len(inventory["scriptExtenderDependencies"]),
                "pluginStateFile": plugin_status,
                "pluginsTxtRead": plugin_file_read,
                "enabledModRootCount": len(enabled_roots),
                "gameDataRootAvailable": data is not None,
                "gameVersionAvailable": False,
                "fommVersionAvailable": bool(resolved_manager_version),
                "fommVersion": str(resolved_manager_version) if resolved_manager_version else None,
                "scriptExtenderVersionAvailable": False,
            },
        }
        if logger:
            logger.info("MO2 FOMOD Runtime Context prepared: profile=%s dependencies=%d plugin_dependencies=%d enabled_mod_roots=%d data_root=%s plugin_state=%s mod_manager_version=%s",
                        profile.name, len(inventory["fileDependencies"]), len(plugins),
                        len(enabled_roots), data is not None, plugin_status,
                        resolved_manager_version or "unknown")
        return context

    return provider


def make_vortex_runtime_context_provider(state: dict[str, Any], user_data_root: str | Path | None,
                                         game_id: str, logger: logging.Logger | None = None,
                                         *, profile_id: str | None = None) -> Callable[[Any], dict[str, Any] | None]:
    """Create a lazy provider tied to one exact Vortex profile and its enabled mods.

    The provider reads the profile and its files once; make a new one for each run.
    """
    root = _safe_root(user_data_root)
    settings = _mapping(state.get("settings"))
    profile_settings = _mapping(settings.get("profiles"))
    selected_profile_id = str(profile_id or profile_settings.get("activeProfileId") or "").strip()
    profiles = _mapping(_mapping(state.get("persistent")).get("profiles"))
    profile = _mapping(profiles.get(selected_profile_id))
    if str(profile.get("gameId") or "") != str(game_id):
        profile = {}
    profile_dir = (root / str(game_id) / "profiles" / selected_profile_id
                   if root is not None and selected_profile_id and profile else None)
    profile_dir = _safe_root(profile_dir)
    is_active_profile = bool(selected_profile_id and selected_profile_id == str(profile_settings.get("activeProfileId") or ""))
    view = _FileView()

    @cache
    def plugin_folder() -> Path | None:
        from .vortex_plugin_lists import current_plugin_folder

        return profile_dir if root is None or profile_dir is None else current_plugin_folder(root, profile_dir, logger)

    @cache
    def read_enabled_mods() -> list[Path]:
        return enabled_vortex_mod_folders(state, root, game_id, profile, logger)

    def provider(module_config_root: Any) -> dict[str, Any] | None:
        inventory = _dependency_inventory(module_config_root)
        if not inventory["requiresExternalContext"]:
            if logger:
                logger.debug("FOMOD Runtime Context skipped: ModuleConfig uses no external runtime dependencies")
            return None
        enabled_roots = read_enabled_mods()
        game_key = str(game_id).casefold()
        vortex_plugin_format = (
            "fallout4" if game_key in _VORTEX_FALLOUT4_PLUGIN_FORMAT_GAMES
            else "original" if game_key in _VORTEX_ORIGINAL_PLUGIN_FORMAT_GAMES
            else None
        )
        plugin_states, plugin_file_read, plugin_status = _read_plugin_states(
            plugin_folder(), manager="vortex", plugin_format=vortex_plugin_format,
        )
        # Deployed game Data reflects only Vortex's active profile. It is not
        # valid evidence for an inactive profile, even when its plugin files exist.
        data_root = None
        if root is not None and is_active_profile:
            discovered = _mapping(_mapping(settings.get("gameMode")).get("discovered"))
            game_record = _mapping(discovered.get(str(game_id)))
            game_path = next((game_record.get(field) for field in ("path", "gamePath", "installPath")
                              if isinstance(game_record.get(field), str) and game_record.get(field).strip()), None)
            if isinstance(game_path, str) and game_path.strip():
                data_root = _safe_root(Path(os.path.expandvars(game_path)).expanduser() / "Data")
        plugins, files = _resolve_refs(
            view, enabled_roots, data_root, inventory["fileDependencies"],
            plugin_states=plugin_states, manager="Vortex",
            data_is_profile_effective=data_root is not None,
        )
        # Vortex's persisted application state exposes the application version
        # used by its own FOMOD CoreDelegates.getAppVersion(). This is the
        # authoritative value for FOMM/mod-manager version conditions. Do not
        # use the game version as a substitute for script-extender versions.
        app_state = _mapping(state.get("app"))
        vortex_version = (state.get("appVersion") or state.get("version")
                          or app_state.get("appVersion") or app_state.get("version"))
        context = {
            "plugins": plugins,
            "files": files,
            "gameDependencyPolicy": "unknown",
            "fommVersion": str(vortex_version) if vortex_version else None,
            "runtimeContextSource": "vortex_selected_profile_read_only",
            "runtimeContextProfileId": selected_profile_id or None,
            "runtimeContextCoverage": {
                "fileDependencyCount": len(inventory["fileDependencies"]),
                "gameDependencyCount": len(inventory["gameDependencies"]),
                "fommDependencyCount": len(inventory["fommDependencies"]),
                "scriptExtenderDependencyCount": len(inventory["scriptExtenderDependencies"]),
                "pluginStateFile": plugin_status,
                "pluginsTxtRead": plugin_file_read,
                "enabledModRootCount": len(enabled_roots),
                "gameDataRootAvailable": data_root is not None,
                "profileIsActive": is_active_profile,
                "gameVersionAvailable": False,
                "fommVersionAvailable": bool(vortex_version),
                "fommVersion": str(vortex_version) if vortex_version else None,
                "scriptExtenderVersionAvailable": False,
            },
        }
        if logger:
            logger.info("Vortex FOMOD Runtime Context prepared: profile=%s active=%s dependencies=%d plugin_dependencies=%d enabled_mod_roots=%d data_root=%s plugin_state=%s fomm_version=%s",
                        selected_profile_id or "<unresolved>", is_active_profile,
                        len(inventory["fileDependencies"]), len(plugins), len(enabled_roots),
                        data_root is not None, plugin_status, vortex_version or "unknown")
        return context

    return provider
