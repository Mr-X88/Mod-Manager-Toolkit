"""Find plugins of the enabled mods that the source profile does not activate."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Iterable

from .fomod_runtime_context import (
    _PLUGIN_EXTENSIONS, _VORTEX_FALLOUT4_PLUGIN_FORMAT_GAMES, _VORTEX_ORIGINAL_PLUGIN_FORMAT_GAMES, _loaded_by_game,
    _mapping, _read_plugin_states, _safe_root, enabled_mo2_mod_folders, enabled_vortex_mod_folders,
)
from .user_notifications import user_note


def _plugins_of(folders: Iterable[Path]) -> dict[str, str]:
    """Return the plugins which the mods put into the Data folder, by lower-case name."""
    found: dict[str, str] = {}
    for folder in folders:
        for place in (folder, folder / "Data"):
            try:
                with os.scandir(place) as entries:
                    for entry in entries:
                        if os.path.splitext(entry.name)[1].casefold() in _PLUGIN_EXTENSIONS and entry.is_file():
                            found.setdefault(entry.name.casefold(), entry.name)
            except OSError:
                continue  # most mods have no Data folder of their own
    return found


def _report(folders: Iterable[Path], profile_dir: Path | None, manager: str, game: str,
            logger: logging.Logger) -> dict[str, Any] | None:
    if game in _VORTEX_FALLOUT4_PLUGIN_FORMAT_GAMES:
        plugin_format = "fallout4"
    elif game in _VORTEX_ORIGINAL_PLUGIN_FORMAT_GAMES:
        plugin_format = "original"
    else:
        return None  # this game has no plugins.txt
    marker_format = plugin_format == "fallout4"
    states, _read, status = _read_plugin_states(profile_dir, manager=manager, plugin_format=plugin_format)
    if status in {"profile_directory_unavailable", "plugins_txt_unreadable"}:
        return None
    # "Unknown" is an entry of an MO2 list without any star, which the transfer reads as active.
    active = {"Active", "Unknown"}
    plugins = {key: name for key, name in _plugins_of(folders).items()
               if not _loaded_by_game(key, marker_format=marker_format)}
    inactive = sorted((name for key, name in plugins.items() if states.get(key) not in active), key=str.casefold)
    if not inactive:
        logger.info("Source profile: all %d plugins of the enabled mods are active.", len(plugins))
        return None
    logger.info("Plugins which are not active in the source profile (%d of %d): %s", len(inactive), len(plugins), ", ".join(inactive),
                extra=user_note("user_note_plugins_inactive", inactive, count=len(inactive), total=len(plugins)))
    return {"inactive": inactive, "total": len(plugins)}


def inactive_mo2_plugins(profile_dir: str | Path, mods_dir: str | Path, game_id: Any,
                         logger: logging.Logger) -> dict[str, Any] | None:
    """Return ``{"inactive": names, "total": count}``, or None if every plugin is active."""
    from .archive_layout import game_key

    profile = _safe_root(profile_dir)
    if profile is None:
        return None
    return _report(enabled_mo2_mod_folders(profile, _safe_root(mods_dir), None, logger), profile, "mo2",
                   game_key(game_id), logger)


def inactive_vortex_plugins(state: dict[str, Any], user_data: str | Path | None, game_id: Any, profile_id: Any,
                            logger: logging.Logger) -> dict[str, Any] | None:
    """Return ``{"inactive": names, "total": count}``, or None if every plugin is active."""
    from .archive_layout import game_key
    from .vortex_plugin_lists import current_plugin_folder

    root = _safe_root(user_data)
    profile = _mapping(_mapping(_mapping(state.get("persistent")).get("profiles")).get(str(profile_id)))
    if root is None or not profile:
        return None
    folder = current_plugin_folder(root, root / str(game_id) / "profiles" / str(profile_id), logger)
    return _report(enabled_vortex_mod_folders(state, root, str(game_id), profile, logger),
                   folder, "vortex", game_key(game_id), logger)
