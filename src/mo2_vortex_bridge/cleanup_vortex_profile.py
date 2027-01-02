"""Keep a game usable in Vortex after all its mods and profiles were deleted.

Vortex lists a game as managed only while it has a profile. Without one the
user would have to add the game again in Vortex before anything can be
transferred to it. Like MO2, it therefore gets an empty profile ``Default``.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable

from . import cleanup

PROFILE_NAME = "Default"


def prepare_empty_vortex_profile(
    root: str | Path, game_id: str, log: logging.Logger, *, db_factory: Callable[..., Any] | None = None,
) -> bool:
    """Create the profile if the game has none. It is not activated: Vortex does that itself.

    The removal is already complete here, so a failure is only reported.
    """
    from .vortex_direct import _new_vortex_profile_id
    from .vortex_leveldb import load_vortex_leveldb_prefix, write_vortex_leveldb_patch
    try:
        state = load_vortex_leveldb_prefix(root, "persistent###profiles###", log, db_factory=db_factory)
        if cleanup._vortex_game_profile_entries(state, game_id):
            return False
        profile_id = _new_vortex_profile_id(state.get("persistent", {}).get("profiles", {}))
        write_vortex_leveldb_patch(root, {
            "persistent": {"profiles": {profile_id: {
                "id": profile_id, "gameId": game_id, "name": PROFILE_NAME, "lastActivated": int(time.time() * 1000),
            }}},
            "settings": {"profiles": {"lastActiveProfile": {game_id: profile_id}}},
        }, log, db_factory=db_factory)
    except (OSError, RuntimeError, ValueError) as exc:
        log.warning("The Vortex data was removed, but the empty profile %s could not be created: %s", PROFILE_NAME, exc)
        return False
    log.info("The game %s stays in Vortex with the new empty profile %s (%s).", game_id, PROFILE_NAME, profile_id)
    return True


def hide_untouched_profile(plan: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Offer nothing if the untouched empty profile is all that the game has left."""
    game_id = str(plan["game_id"])
    entries = cleanup._vortex_game_profile_entries(state, game_id)
    if len(entries) != 1:
        return plan
    profile = entries[0]["profile"]
    if (profile.get("name") != PROFILE_NAME or profile.get("modState")
            or set(profile) - {"id", "gameId", "name", "lastActivated", "modState"}):
        return plan
    own = {value.casefold() for value in (
        entries[0]["prefix"], f"persistent###mods###{game_id}", f"settings###profiles###lastActiveProfile###{game_id}",
        "settings###profiles###activeProfileId", "settings###profiles###nextProfileId")}
    prefixes = {value.casefold() for key in ("vortex_forget_game_delete_prefixes", "vortex_full_reset_prefixes")
                for value in plan.get(key, [])}
    if prefixes - own or any(plan.get(key) for key in (
            "delete", "game_data_delete", "paths_to_trash", "vortex_patch", "vortex_full_reset_patch",
            "vortex_forget_game_patch", "vortex_game_category_manifest_path")):
        return plan
    for key in ("profiles", "warnings", "vortex_forget_game_delete_prefixes", "vortex_forget_game_profile_ids",
                "vortex_full_reset_prefixes", "vortex_full_reset_profile_prefixes",
                "vortex_full_reset_settings_prefixes", "vortex_full_reset_profile_ids"):
        if key in plan:
            plan[key] = []
    if "vortex_game_category_profile_count" in plan:
        plan["vortex_game_category_profile_count"] = 0
    plan["vortex_full_game_reset"] = False
    plan["vortex_only_empty_profile"] = True
    return plan
