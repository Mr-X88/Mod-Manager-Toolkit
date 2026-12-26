# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Run one transfer or Collection import without a window, for automated tests.

This is the child process of ``mcp_server``. It drives the same worker functions
as the GUI, so logs, read-back checks and rollback are identical. Every folder a
run can write to must be inside the test root; otherwise the run is refused.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .worker_runtime import OperationCancelled

LOGGER = logging.getLogger("mmt.headless")

# These write to the real game or Documents folder and stay off in test runs.
FORCED_OFF = ("save_games", "game_settings")


class HeadlessRunError(ValueError):
    """The requested run is invalid or would leave the test root."""


def require_inside(path: Any, root: Path, label: str) -> Path:
    """Return the resolved path, or refuse it when it is outside the test root."""
    resolved = Path(str(path)).expanduser().resolve()
    if resolved != root and root not in resolved.parents:
        raise HeadlessRunError(f"Refused: {label} is outside the test root: {resolved}")
    return resolved


def isolate(root: Path) -> None:
    """Keep backups and Documents lookups inside the test root.

    APPDATA, LOCALAPPDATA and USERPROFILE are already redirected by the parent.
    The Documents folder needs a patch because Windows reports the real one.
    """
    from . import backup_manager, profile_data

    backup_manager.default_backup_directory = lambda: root / "backups"
    profile_data._documents_candidates = lambda: [root / "home" / "Documents"]


def vortex_state(path: Path, root: Path, executable: str | None) -> tuple[dict[str, Any], str]:
    """Load a Vortex state and return it with the matching access method."""
    from .vortex_cli import create_bridge_vortex_cli_merge_preflight
    from .vortex_leveldb import load_vortex_leveldb_state

    if (path / "state.v2").is_dir():
        # The database module would otherwise download the package during a test run.
        if importlib.util.find_spec("plyvel_next") is None:
            raise HeadlessRunError(
                "The LevelDB package plyvel-next is missing. Start MMT once normally so that it can install it.")
        return load_vortex_leveldb_state(path, LOGGER), "direct_db"
    preflight = create_bridge_vortex_cli_merge_preflight(
        path, root / "backups" / "headless", LOGGER, vortex_executable=executable)
    if preflight is None:
        raise HeadlessRunError(
            f"The Vortex state in {path} could not be read. A file-backed state.v2 needs 'vortex_exe'.")
    return preflight.state, "cli_merge"


def check_vortex(path: Path, state: dict[str, Any], game_id: str, root: Path) -> None:
    """A copied database can still point to the real staging or download folder."""
    from .vortex_direct import _resolve_staging_folder, _resolve_vortex_download_root

    require_inside(_resolve_staging_folder(state, path, game_id), root, "the Vortex staging folder")
    downloads = _resolve_vortex_download_root(state, path, LOGGER)
    if downloads is not None:
        require_inside(downloads, root, "the Vortex download folder")


def check_mo2(path: Path, root: Path) -> Path:
    """Resolve an MO2 instance whose configured folders are all inside the test root."""
    from .mo2_instance import mo2_instance_paths, resolve_mo2_instance

    instance = require_inside(resolve_mo2_instance(path), root, "the MO2 instance")
    paths = mo2_instance_paths(instance)
    for key in ("mods", "profiles", "downloads", "overwrite"):
        if paths.get(key):
            require_inside(paths[key], root, f"the MO2 {key} folder")
    return instance


def is_vortex(path: Path) -> bool:
    return (path / "state.v2").exists()


def pick(wanted: str, available: dict[str, str], what: str) -> str:
    """Return the key whose id or name matches; list the choices otherwise."""
    matches = [key for key, name in available.items()
               if wanted and wanted.casefold() in {key.casefold(), name.casefold()}]
    if not wanted and len(available) == 1:
        return next(iter(available))
    if len(matches) == 1:
        return matches[0]
    choices = ", ".join(name if name == key else f"{name} [{key}]" for key, name in list(available.items())[:30])
    raise HeadlessRunError(f"{what} {wanted or '(not given)'!r} is not unique or missing. Available: {choices or 'none'}")


def vortex_profiles(state: dict[str, Any], game_id: str) -> dict[str, str]:
    from .vortex_direct import _find_game_profiles

    return {key: str(value.get("name") or key) for key, value in _find_game_profiles(state, game_id).items()}


def vortex_game(state: dict[str, Any], wanted: str) -> str:
    persistent = state.get("persistent") if isinstance(state.get("persistent"), dict) else {}
    games = set((persistent.get("mods") or {}))
    games.update(str(profile["gameId"]) for profile in (persistent.get("profiles") or {}).values()
                 if isinstance(profile, dict) and profile.get("gameId"))
    return pick(wanted, {str(game): str(game) for game in sorted(games)}, "Vortex game")


def refuse_existing(existing: bool, job: dict[str, Any], what: str) -> bool:
    if existing and not job.get("overwrite"):
        raise HeadlessRunError(f"{what} already exists. Use 'overwrite': true or another name.")
    return existing


def build_selection(job: dict[str, Any]) -> dict[str, bool]:
    from .selection import DEFAULT_SELECTION

    selection = dict(DEFAULT_SELECTION)
    overrides = job.get("selection") or {}
    unknown = sorted(set(overrides) - set(selection))
    if unknown:
        raise HeadlessRunError(f"Unknown selection keys: {', '.join(unknown)}. Known: {', '.join(selection)}")
    blocked = [key for key in FORCED_OFF if overrides.get(key)]
    if blocked:
        raise HeadlessRunError(f"Not available in test runs (would use real game folders): {', '.join(blocked)}")
    selection.update({key: bool(value) for key, value in overrides.items()})
    selection.update(dict.fromkeys(FORCED_OFF, False))
    selection["mod_files"] = bool(job.get("include_mod_files", False))
    return selection


class Answers:
    """Queue stand-in: answers worker questions, drops progress, keeps the outcome."""

    OUTCOMES = {
        "transfer_complete": "completed", "done": "completed",
        "transfer_cancelled": "cancelled", "cancelled": "cancelled",
        "transfer_error": "failed", "error": "failed",
    }

    def __init__(self, overwrite: bool) -> None:
        self.overwrite = overwrite
        self.status = "failed"
        self.result: Any = None
        self.message = ""

    def put(self, item: tuple[Any, ...], *_args: Any, **_kwargs: Any) -> None:
        kind = str(item[0]).replace("_", "-")
        if item[0] in self.OUTCOMES:
            self.status = self.OUTCOMES[item[0]]
            if item[0] == "transfer_complete":
                self.result = item[1]
            elif item[0] == "done":
                self.result = item[2]
            elif self.status == "failed":
                self.message = str(item[1])
        elif kind == "confirmation-request":
            # Titles are translation keys here; enabling profiles in a test copy is safe.
            item[4]["accepted"] = self.overwrite or "profile_management" in item[1]
            item[3].set()
        elif kind == "archive-preflight-request":
            item[3]["accepted"] = True
            item[2].set()
        elif kind == "profile-destination-request":
            item[3].set()  # the preset answer keeps the selected profile
        else:
            # Notices and optional questions: an empty answer means "skip".
            for part in item[1:]:
                if isinstance(part, threading.Event):
                    part.set()

    put_nowait = put


def run_transfer(job: dict[str, Any], root: Path, cancel: threading.Event) -> Answers:
    from . import transfer_gui
    from .game_identity import identity_from_mo2, identity_from_vortex
    from .mo2_instance import mo2_instance_paths
    from .transfer import inspect_mo2_instance
    from .vortex_direct import enable_vortex_profile_management, vortex_profile_management_enabled

    source = require_inside(job["source"], root, "the source")
    target = require_inside(job["target"], root, "the target")
    executable = job.get("vortex_exe") or None
    game = str(job.get("game") or "")
    source_name = str(job.get("source_profile") or "")
    source_manager, target_manager = ("Vortex" if is_vortex(path) else "MO2" for path in (source, target))

    if source_manager == "Vortex":
        state, _method = vortex_state(source, root, executable)
        game = vortex_game(state, game)
        check_vortex(source, state, game, root)
        profiles = vortex_profiles(state, game)
        source_profile = pick(source_name, profiles, "Source profile")
        label = profiles[source_profile]
        identity = identity_from_vortex(game, {})
    else:
        source = check_mo2(source, root)
        info = inspect_mo2_instance(source)
        source_profile = pick(source_name, {item["name"]: item["name"] for item in info["profiles"]}, "Source profile")
        label = source_profile
        identity = identity_from_mo2(game or info.get("gameDomain"))

    target_name = str(job.get("target_profile") or "MCP Test")
    write_method = "direct_db"
    if target_manager == "Vortex":
        state, write_method = vortex_state(target, root, executable)
        check_vortex(target, state, identity.vortex_id, root)
        existing = target_name.casefold() in {
            name.casefold() for name in vortex_profiles(state, identity.vortex_id).values()}
        overwrite = refuse_existing(existing, job, f"Target profile '{target_name}'")
        if write_method == "direct_db" and not vortex_profile_management_enabled(state):
            enable_vortex_profile_management(target, LOGGER)
    else:
        target = check_mo2(target, root)
        profiles_dir = Path(str(mo2_instance_paths(target)["profiles"]))
        profile_dir = require_inside(profiles_dir / target_name, root, "the target profile")
        overwrite = refuse_existing(profile_dir.exists(), job, f"Target profile '{target_name}'")

    selection = transfer_gui._selection_for_transfer_target(build_selection(job), target_manager)
    selection["vortex_fomod_to_mo2_plus"] = bool(
        selection.get("vortex_fomod_to_mo2_plus") and source_manager == "Vortex" and target_manager == "MO2")
    answers = Answers(bool(job.get("overwrite")))
    dialog = SimpleNamespace(
        messages=answers, project_root=root, _t=lambda key: key,
        parent_app=SimpleNamespace(_take_deferred_scan_logs=list),
    )
    transfer_gui.ProfileTransferDialog._transfer_worker(dialog, {
        "cancel_event": cancel,
        "source_manager": source_manager, "target_manager": target_manager,
        "source_path": source, "target_path": target,
        "source_profile": source_profile, "source_profile_label": label,
        "source_game": game if source_manager == "Vortex" else None,
        "target_profile": target_name, "overwrite_existing_profile": overwrite,
        "game_domain": identity.domain, "vortex_game_id": identity.vortex_id,
        "vortex_executable": executable, "direct_vortex": True,
        "vortex_write_method": write_method,
        "downloads_dir": Path(job["downloads"]).expanduser() if job.get("downloads") else None,
        "transfer_selection": selection,
        "order_rule_storage": "global",
        "backup_before_transfer": False, "auto_root_injector": False,
    })
    return answers


def run_collection_import(job: dict[str, Any], root: Path, cancel: threading.Event) -> Answers:
    from . import collection_gui
    from .collection_transfer import collection_mod_archive_for_bundle
    from .transfer_gui import DEFAULT_MOD_MATCHING_ROWS

    bundle = Path(job["source"]).expanduser().resolve()
    if not bundle.is_file():
        raise HeadlessRunError(f"The Collection file does not exist: {bundle}")
    target = require_inside(job["target"], root, "the target")
    executable = job.get("vortex_exe") or None
    include_files = bool(job.get("include_mod_files", False))
    sidecar = str(collection_mod_archive_for_bundle(bundle)) if include_files else ""
    if include_files and not Path(sidecar).is_file():
        raise HeadlessRunError(f"The mod files archive does not exist: {sidecar}")
    selection: dict[str, Any] = build_selection(job)
    selection.update({
        "mvtb_order_rule_storage": "global", "mvtb_archive_file_installer": False, "auto_root_injector": False,
    })
    rows = [list(row) for row in DEFAULT_MOD_MATCHING_ROWS]
    name = str(job.get("target_profile") or "")
    args: tuple[Any, ...]
    if is_vortex(target):
        state, method = vortex_state(target, root, executable)
        if method != "direct_db":
            raise HeadlessRunError("Collection import needs a Vortex state.v2 folder (LevelDB).")
        game = vortex_game(state, str(job.get("game") or ""))
        check_vortex(target, state, game, root)
        profiles = vortex_profiles(state, game)
        downloads = str(job.get("downloads") or "")
        if job.get("as_collection", True):
            collection = str(job.get("collection_name") or bundle.stem.replace("_", " "))
            args = (str(bundle), "vortex_collection", str(target), game, pick(name, profiles, "Target profile"),
                    collection, downloads, sidecar, include_files, rows, False, selection, False)
        else:
            name = name or "MCP Test"
            refuse_existing(name.casefold() in {item.casefold() for item in profiles.values()}, job,
                            f"Target profile '{name}'")
            args = (str(bundle), "vortex_profile", str(target), game, name, sidecar, include_files,
                    downloads, rows, False, selection)
        manager = "Vortex"
    else:
        from .mo2_instance import mo2_instance_paths

        target = check_mo2(target, root)
        name = name or "MCP Test"
        profile_dir = require_inside(
            Path(str(mo2_instance_paths(target)["profiles"])) / name, root, "the target profile")
        refuse_existing(profile_dir.exists(), job, f"Target profile '{name}'")
        selection["vortex_fomod_to_mo2_plus"] = False
        args = (str(bundle), "mo2", str(target), name, sidecar, include_files, rows, False, selection)
        manager = "MO2"
    from .vortex_direct import ensure_mod_managers_closed

    ensure_mod_managers_closed(manager_names=(manager,))
    answers = Answers(bool(job.get("overwrite")))
    panel = object.__new__(collection_gui.CollectionTransferPanel)
    vars(panel).update(
        app=SimpleNamespace(project_root=root, _take_deferred_scan_logs=list),
        messages=answers, _cancel_event=cancel, _t=lambda key: key,
        _progress_tracking_state={"operation": "collection-import", "phase_index": 0, "last_percent": 0,
                                  "phase_total": 6, "last_emit_time": 0.0},
    )
    panel._worker("collection-import", panel._import_bundle_worker, args)
    return answers


def watch_stdin(cancel: threading.Event) -> None:
    """Cancel cooperatively, with rollback, when the parent closes our stdin."""
    pipe = os.dup(0)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)  # tools started by the worker must not inherit the pipe
    os.close(null)

    def wait() -> None:
        while os.read(pipe, 64):
            pass
        cancel.set()

    threading.Thread(target=wait, daemon=True).start()


def main(job_file: str) -> int:
    path = Path(job_file)
    job = json.loads(path.read_text(encoding="utf-8"))
    root = Path(job["test_root"]).resolve()
    if job.get("dependencies"):
        sys.path.insert(0, job["dependencies"])
    cancel = threading.Event()
    watch_stdin(cancel)
    logs = root / "logs"
    before = {item.name for item in logs.iterdir()} if logs.is_dir() else set()
    outcome: dict[str, Any]
    try:
        isolate(root)
        operations = {"transfer": run_transfer, "collection_import": run_collection_import}
        answers = operations[job["operation"]](job, root, cancel)
        outcome = {"status": answers.status, "message": answers.message}
    except OperationCancelled:  # only raised here before a worker has changed anything
        answers = None
        outcome = {"status": "cancelled", "message": "Cancelled before the run started. Nothing was changed."}
    except Exception as exc:  # reported to the client; the traceback goes to worker.log
        LOGGER.exception("The run could not start or finish")
        answers = None
        outcome = {"status": "failed", "message": f"{type(exc).__name__}: {exc}"}
    created = [item for item in logs.iterdir() if item.name not in before] if logs.is_dir() else []
    # Without answers the worker never finished, so its summary would still say 'running'.
    if created and answers is not None:
        run = max(created, key=lambda item: item.stat().st_mtime)
        outcome["run"] = run.name
        if answers.result:
            from .privacy import redact_sensitive_text

            text = json.dumps(answers.result, ensure_ascii=False, indent=1, default=str)
            (run / "result.json").write_text(redact_sensitive_text(text), encoding="utf-8")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(outcome), encoding="utf-8")
    os.replace(temporary, path.with_suffix(".outcome"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
