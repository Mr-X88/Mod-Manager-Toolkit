"""Mark a Vortex staging folder the way Vortex does it.

Vortex keeps a small file in its staging folder that names the Vortex instance
and the game. When the folder exists without this file, Vortex reports "Mod
Staging Folder invalid" at its next start. That happens when the folder was
deleted together with the game category and a transfer creates it again.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

STAGING_MARKER = "__vortex_staging_folder"


def mark_staging_folder(state: dict[str, Any], mods: dict[str, Any], staging_root: Path, game_id: str,
                        logger: logging.Logger) -> bool:
    """Write a missing marker. An existing one is never changed.

    ``mods`` are the game's mods in Vortex after the transfer. If the folder of
    an installed mod is missing, this may be the wrong folder; then the message
    of Vortex is useful and no marker is written.
    """
    marker = staging_root / STAGING_MARKER
    app = state.get("app")
    instance = str(app.get("instanceId") or "") if isinstance(app, dict) else ""
    try:
        if os.path.lexists(marker) or not staging_root.is_dir():
            return False
        if not instance:
            logger.info("The staging folder of Vortex was not marked, because the ID of the Vortex instance is unknown.")
            return False
        missing = [
            key for key, mod in mods.items()
            if isinstance(mod, dict) and mod.get("state") == "installed"
            and not (staging_root / str(mod.get("installationPath") or key)).is_dir()
        ]
        if missing:
            logger.warning("The staging folder of Vortex was not marked, because %d installed mod(s) have no folder in it: %s",
                           len(missing), ", ".join(missing[:5]))
            return False
        with marker.open("x", encoding="utf-8", newline="") as stream:
            json.dump({"instance": instance, "game": game_id}, stream, separators=(",", ":"))
    except OSError as exc:
        # The transfer itself is complete. Vortex only asks once and then writes the marker.
        logger.warning("The staging folder of Vortex could not be marked: %s", exc)
        return False
    logger.info("Marked the new staging folder for this Vortex instance: %s", staging_root)
    return True


def remove_new_empty_staging_folder(staging_root: Path, existed_before: bool, logger: logging.Logger) -> None:
    """Remove the staging folder again if a stopped transfer created it and it is empty."""
    if existed_before or not staging_root.is_dir():
        return
    try:
        if not any(staging_root.iterdir()):
            staging_root.rmdir()  # never removes a folder with contents
            logger.info("Removed the empty new staging folder: %s", staging_root)
    except OSError as exc:
        logger.info("The empty new staging folder was kept: %s", exc)
