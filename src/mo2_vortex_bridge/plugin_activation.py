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
            logger: logging.Logger, note: str = "user_note_plugins_inactive") -> dict[str, Any] | None:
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
                extra=user_note(note, inactive, count=len(inactive), total=len(plugins)))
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
                            logger: logging.Logger, *, only_mods: set[str] | None = None) -> dict[str, Any] | None:
    """Return ``{"inactive": names, "total": count}``, or None if every plugin is active.

    ``only_mods`` limits the check to these mods of a Collection.
    """
    from .archive_layout import game_key
    from .vortex_plugin_lists import current_plugin_folder

    root = _safe_root(user_data)
    profile = _mapping(_mapping(_mapping(state.get("persistent")).get("profiles")).get(str(profile_id)))
    if root is None or not profile:
        return None
    folder = current_plugin_folder(root, root / str(game_id) / "profiles" / str(profile_id), logger)
    note = "user_note_plugins_inactive"
    if only_mods is not None:
        note = "user_note_plugins_inactive_collection"
        profile = {**profile, "modState": {
            key: value for key, value in _mapping(profile.get("modState")).items() if str(key) in only_mods}}
    return _report(enabled_vortex_mod_folders(state, root, str(game_id), profile, logger),
                   folder, "vortex", game_key(game_id), logger, note)


def _profile_of_collection(state: dict[str, Any], collection: dict[str, Any]) -> str | None:
    """Return the profile that uses the Collection, the current one first."""
    game = str(collection["gameId"])
    settings = _mapping(_mapping(state.get("settings")).get("profiles"))
    current = [str(settings.get("activeProfileId") or ""), str(_mapping(settings.get("lastActiveProfile")).get(game) or "")]
    found = {str(key): _mapping(value) for key, value in _mapping(_mapping(state.get("persistent")).get("profiles")).items()
             if str(_mapping(value).get("gameId") or "") == game}

    def last_use(key: str) -> float:
        value = found[key].get("lastActivated")
        return float(value) if isinstance(value, (int, float)) else 0.0

    ordered = [key for key in current if key in found] + sorted(found, key=last_use, reverse=True)
    using = {key for key, value in found.items()
             if _mapping(_mapping(value.get("modState")).get(str(collection["key"]))).get("enabled") is True}
    # A Collection that was made in Vortex itself need not be enabled in any profile.
    return next((key for key in ordered if key in using), ordered[0] if ordered else None)


def inactive_collection_plugins(state: dict[str, Any], user_data: str | Path | None, collection_id: str,
                                logger: logging.Logger) -> dict[str, Any] | None:
    """Check the plugins of the mods that belong to a Vortex Collection."""
    from .collection_transfer import _collection_dependency_kind, _find_related_mod_record, list_vortex_collections

    collection = next((item for item in list_vortex_collections(state) if collection_id in (item["id"], item["key"])), None)
    profile_id = _profile_of_collection(state, collection) if collection else None
    if collection is None or profile_id is None:
        return None
    members = {
        _find_related_mod_record(state, collection["gameId"], _mapping(rule.get("reference")))[0]
        for rule in collection["rules"] if isinstance(rule, dict) and _collection_dependency_kind(rule) is not None}
    report = inactive_vortex_plugins(state, user_data, collection["gameId"], profile_id, logger,
                                     only_mods={key for key in members if key})
    return {**report, "collection": True} if report else None
