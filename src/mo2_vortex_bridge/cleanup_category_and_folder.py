"""Delete a game category and clean the game folder that the manager has registered."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable

from . import cleanup
from .mo2_instance import mo2_game_folder

FOLDER_PLAN = "game_folder_plan"
_VORTEX_MARKER = "__folder_managed_by_vortex"


def _registered_game_folder(plan: dict[str, Any]) -> Path | None:
    """Return the game folder that is set in the MO2 or Vortex instance."""
    if plan["manager"] == "MO2":
        return mo2_game_folder(plan["root"])
    return Path(plan["game_location"]) if plan.get("game_location") else None


def _build_folder_plan(folder: str | Path, rules_file: str | Path) -> dict[str, Any]:
    return cleanup.build_cleanup_plan("GameFolder", folder, game_folder=folder, rules_file=rules_file)


def build_category_and_folder_plan(
    manager: str, root: str | Path, game_id: str, rules_file: str | Path,
) -> dict[str, Any]:
    """Return the game category plan with the plan of its game folder in ``FOLDER_PLAN``. Read-only."""
    plan = cleanup.build_cleanup_plan(
        manager, root, game_id=game_id, mode="game_category", forget_game=manager.casefold() == "vortex",
    )
    folder = _registered_game_folder(plan)
    if folder is None or not folder.is_dir():
        raise ValueError(
            f"No existing game folder is registered for {plan.get('game_name') or game_id} in {plan['manager']}. "
            "Set it there first, or clean the game folder separately. Nothing was deleted."
        )
    folder = folder.resolve(strict=True)
    downloads = plan.get("download_root") or plan.get("mo2_download_root")
    for label, value in (("instance", plan["root"]), ("downloads", downloads)):
        if value and cleanup._path_is_same_or_inside(Path(value).resolve(strict=False), folder):
            raise ValueError(
                f"The {label} folder of {plan['manager']} ({value}) is inside the game folder ({folder}). "
                "Cleaning the game folder would delete it. Nothing was deleted."
            )
    for value in plan.get("paths_to_trash", []):
        if cleanup._path_is_same_or_inside(folder, Path(value).resolve(strict=False)):
            raise ValueError(f"The game folder ({folder}) is inside a folder of the game category ({value}). Nothing was deleted.")
    folder_plan = _build_folder_plan(folder, rules_file)
    if str(folder_plan["game_id"]).casefold() != str(game_id).casefold():
        raise ValueError(
            f"The registered game folder {folder} belongs to {folder_plan['game_name']}, "
            f"not to {plan.get('game_name') or game_id}. Nothing was deleted."
        )
    plan[FOLDER_PLAN] = folder_plan
    summary, extra = plan["summary"], folder_plan["summary"]
    for key in ("keep_count", "delete_count", "path_count"):
        summary[key] += extra[key]
    return plan


def _is_approved(path: Path, approved: list[Path]) -> bool:
    """Tell whether everything at ``path`` was in the preview.

    Vortex' own files are gone by now, so a folder can be left with approved
    entries only and is then removed as a whole. Its marker was kept in the
    preview if a mod had put a protected file next to it.
    """
    if path.name.casefold() == _VORTEX_MARKER and cleanup._safe_regular_file(path):
        return True
    if any(cleanup._path_is_same_or_inside(path, item) for item in approved):
        return True
    if cleanup._is_reparse(path) or not path.is_dir():
        return False
    return all(_is_approved(child, approved) for child in path.iterdir())


def execute_category_and_folder_plan(
    plan: dict[str, Any], *, progress_callback: Callable[[str, int, int], Any] | None = None, **options: Any,
) -> dict[str, Any]:
    """Delete the category, then clean the folder. Vortex' links need the staged files, hence the order."""
    log = options.get("logger") or logging.getLogger("mvtb.cleanup")
    preview = plan[FOLDER_PLAN]
    folder, rules_file = preview["root"], preview["gamefolder"]["rules_file"]
    if _build_folder_plan(folder, rules_file)["fingerprint"] != preview["fingerprint"]:
        raise RuntimeError("The game folder changed after the preview. Nothing was deleted; create a new preview.")

    def report_without(*hidden: str) -> Callable[[str, int, int], Any]:
        def report(phase: str, completed: int, total: int) -> None:
            if progress_callback is not None and phase not in hidden:
                progress_callback(phase, completed, total)
        return report

    result = cleanup.execute_cleanup_plan(plan, progress_callback=report_without("complete"), **options)
    try:
        current = _build_folder_plan(folder, rules_file)
        approved = [Path(value) for value in preview["paths_to_trash"]]
        unexpected = [value for value in current["paths_to_trash"] if not _is_approved(Path(value), approved)]
        if unexpected or current["gamefolder"]["rules_fingerprint"] != preview["gamefolder"]["rules_fingerprint"]:
            raise RuntimeError(
                "The game folder contains entries that were not in the preview: " + ", ".join(unexpected[:8])
                if unexpected else "The protection list changed after the preview."
            )
        log.info("Game folder cleanup follows: folder=%s paths=%d", folder, len(current["paths_to_trash"]))
        folder_result: dict[str, Any] = {}
        if current["paths_to_trash"]:
            folder_result = cleanup.execute_cleanup_plan(
                current, progress_callback=report_without("revalidating", "validating", "metadata", "complete"), **options,
            )
    except Exception as exc:
        exc.category_removed = True  # type: ignore[attr-defined]
        raise
    cleanup._emit_cleanup_progress(progress_callback, "complete", 1, 1)
    return {**result, "game_folder": os.fspath(folder), "game_folder_trashed_paths": folder_result.get("trashed_paths", [])}
