"""Write method "Direct Vortex database": read and write ``state.v2`` with plyvel-next.

This method never starts the Vortex CLI and never switches to it. If it cannot
continue, it stops and restores the backup.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import subprocess
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterable

from . import vortex_direct as shared
from .vortex_direct import DirectVortexMigrationError
from .vortex_leveldb import VortexLevelDBError, write_vortex_leveldb_cleanup, write_vortex_leveldb_patch
from .vortex_transfer_steps import VortexTransfer
from .worker_runtime import OperationCancelled


def _queue_archive_installs(transfer: VortexTransfer, target_profile_name: str) -> dict[str, Any]:
    """Hand the archives to Vortex's own installer; the profile follows in a second pass."""
    from .vortex_archive_installer import install_vortex_archive_extension, write_vortex_archive_queue

    report, jobs = transfer.report, transfer.report["archiveInstallQueueJobs"]
    install_vortex_archive_extension(transfer.target_root, transfer.logger)
    queue_path = write_vortex_archive_queue(
        transfer.target_root, transfer.game_id, jobs, transfer.logger,
        target_profile_id=transfer.profile_id or None,
        target_download_directory=report.get("vortexDownloadDirectory"),
    )
    transfer.logger.info(
        "Deferring Vortex profile/mod metadata until native archive installations have finished: queued=%d; "
        "no state.v2 or profile files were modified in this pass", len(jobs),
    )
    return {
        "operation": "vortex_archive_installation_pending",
        "status": "archive_installation_pending",
        "targetProfileName": target_profile_name,
        "targetUserData": str(transfer.target_root),
        "gameId": transfer.game_id,
        "archiveInstallQueuePath": str(queue_path),
        "archiveInstallQueue": len(jobs),
        "archiveInstallQueueJobs": deepcopy(jobs),
        "archivePreflightPlan": deepcopy(report.get("archivePreflightPlan")),
        "archiveFileInstaller": deepcopy(report.get("archiveFileInstaller") or {}),
        "report": report,
        "vortexLaunched": False,
        "metadataDeferred": True,
    }


def _planning_result(transfer: VortexTransfer, target_profile_name: str) -> dict[str, Any]:
    transfer.logger.info(
        "Vortex profile import planning completed without modifying profile/mod records: profile=%s",
        transfer.profile_id,
    )
    return {
        "operation": "vortex_profile_import_planned",
        "status": "planned",
        "targetProfileName": target_profile_name,
        "targetUserData": str(transfer.target_root),
        "gameId": transfer.game_id,
        "report": transfer.report,
        "archivePreflightPlan": deepcopy(transfer.report.get("archivePreflightPlan")),
        "archiveFileInstaller": deepcopy(transfer.report.get("archiveFileInstaller") or {}),
        "vortexLaunched": False,
        "metadataDeferred": True,
        "planningOnly": True,
    }


def _write_records(transfer: VortexTransfer, db_factory: Callable[..., Any] | None) -> int:
    """Write the complete transfer in one LevelDB batch and return the number of rows."""
    cleanup = transfer.report.get("duplicateModCleanup")
    cleanup = cleanup if isinstance(cleanup, dict) else {}
    delete_prefixes = [str(value) for value in cleanup.get("deletePrefixes", []) if str(value)]
    if transfer.overwrites:
        # The patch holds every profile here, so the whole hive is replaced at once.
        delete_prefixes.append("persistent###profiles")
    patch = transfer.patch
    if cleanup.get("patch"):
        patch = shared._merge_vortex_transfer_state(
            deepcopy(cleanup["patch"]), patch, replace_profiles=transfer.overwrites)
    if delete_prefixes:
        return write_vortex_leveldb_cleanup(
            transfer.target_root, patch, delete_prefixes, transfer.logger, db_factory=db_factory)
    return write_vortex_leveldb_patch(transfer.target_root, patch, transfer.logger, db_factory=db_factory)


def migrate_mo2_profile_to_vortex_direct_db(
    bundle_path: str | Path,
    source_instance: str | Path,
    target_user_data: str | Path,
    target_profile_name: str,
    game_id: str,
    logger: logging.Logger,
    vortex_executable: str | Path | None = None,
    use_hardlinks: bool = False,
    launch_after: bool = False,
    *,
    runner: Callable[..., Any] = subprocess.run,
    launcher: Callable[..., Any] = subprocess.Popen,
    platform_name: str | None = None,
    now_ms: int | None = None,
    include_mod_rules: bool = True,
    include_mod_files: bool = False,
    fomod_version_matching: bool = True,
    archive_file_installer: bool = False,
    fomod_archive_file_installer_mode: bool = True,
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
    preserve_native_fomod_refs: Iterable[str] | None = None,
    post_install_matching_scope_by_ref: dict[str, Iterable[str]] | None = None,
    target_choices: dict[str, str | None] | None = None,
    planning_only: bool = False,
    cancel_check: Callable[[], None] | None = None,
    order_rule_storage: str | None = None,
) -> dict[str, Any]:
    """Transfer one profile by writing Vortex's LevelDB while Vortex is closed.

    All records go into one write batch. The database is then reopened and
    checked. The active profile and game are preserved.
    """
    transfer = VortexTransfer(
        source_instance, target_user_data, game_id, logger,
        source_mods_root=source_mods_root, required_managers=required_managers, platform_name=platform_name,
    )
    if transfer.database.is_file():
        raise DirectVortexMigrationError(
            f"Vortex state.v2 is a file-backed database, not a LevelDB directory: {transfer.database}. "
            "The direct LevelDB method is not compatible with this Vortex build; use Vortex CLI --merge instead."
        )

    def guard() -> None:
        transfer.require_managers_closed()
        if runner is subprocess.run:
            shared.clear_stale_vortex_leveldb_lock(transfer.target_root, logger, platform_name=transfer.platform)

    def read_state() -> dict[str, Any]:
        try:
            return shared.load_vortex_leveldb_state(transfer.target_root, logger, db_factory=db_factory)
        except VortexLevelDBError as exc:
            raise DirectVortexMigrationError(f"The Vortex database could not be read: {exc}") from exc

    guard()
    state = read_state()
    if not isinstance(state.get("persistent"), dict) or not isinstance(state.get("settings"), dict):
        raise DirectVortexMigrationError(
            "The direct Vortex database read did not return valid persistent/settings hives. "
            "No files or Vortex records were changed."
        )
    if archive_file_installer:
        extensions = state["persistent"].get("extensions")
        extension = extensions.get("mvtb-archive-installer") if isinstance(extensions, dict) else None
        if isinstance(extension, dict) and extension.get("enabled") is False:
            raise DirectVortexMigrationError(
                "The Mod Manager Toolkit native archive installer extension is disabled in this Vortex instance. "
                "Enable 'Mod Manager Toolkit Archive Installer' under Vortex Extensions, restart Vortex, and retry."
            )
    shared.ensure_vortex_profile_management_enabled(state)
    executable = shared.discover_vortex_executable(vortex_executable)
    transfer.load(
        state, bundle_path, bundle_data, target_profile_name, executable,
        selection=selection, require_game_path=True,
    )
    try:
        transfer.prepare(
            use_hardlinks=use_hardlinks, now_ms=now_ms,
            include_mod_rules=include_mod_rules,
            include_mod_files=include_mod_files,
            progress_callback=progress_callback,
            overwrite_existing_profile=overwrite_existing_profile,
            matching_rows=matching_rows,
            source_download_directory=source_download_directory,
            include_mo2_file_conflict_rules=include_mo2_file_conflict_rules,
            cancel_check=cancel_check,
            fomod_version_matching=fomod_version_matching,
            archive_file_installer=archive_file_installer,
            fomod_archive_file_installer_mode=(
                bool(fomod_archive_file_installer_mode) and bool((selection or {}).get("fomod", True))
            ),
            preserve_native_fomod_refs={
                str(ref) for ref in (preserve_native_fomod_refs or []) if str(ref).strip()
            },
            post_install_matching_scope_by_ref=post_install_matching_scope_by_ref,
            target_choices=target_choices,
        )
        if archive_file_installer and transfer.report.get("archiveInstallQueueJobs"):
            return _queue_archive_installs(transfer, target_profile_name)
        if planning_only:
            return _planning_result(transfer, target_profile_name)
        if transfer.overwrites:
            transfer.patch = shared._profile_overwrite_patch(state, transfer.patch, transfer.profile_id)
        try:
            transfer.back_up_database("before_mo2_transfer_direct_db")
            transfer.write_files(
                overwrite_existing_profile=overwrite_existing_profile, order_rule_storage=order_rule_storage)
            guard()  # another program may have started since the first check
            started = time.perf_counter()
            try:
                row_count = _write_records(transfer, db_factory)
            except VortexLevelDBError as exc:
                raise DirectVortexMigrationError(str(exc)) from exc
            logger.info(
                "Direct Vortex LevelDB write completed in one batch: profile=%s mods=%d database_rows=%d elapsed=%.3fs",
                transfer.profile_id, transfer.report["modsInProfile"], row_count, time.perf_counter() - started,
            )
            transfer.require_managers_closed()
            verification = transfer.verify(read_state(), "state.v2")
            if not verification.ok:
                raise DirectVortexMigrationError(
                    "Direct Vortex LevelDB read-back verification found inconsistencies: "
                    f"{verification.describe()}. The database backup and staged folders will be restored."
                )
            return transfer.finish(
                verification,
                {
                    "operation": "direct_mo2_to_vortex_leveldb",
                    "writeMethod": "direct_leveldb",
                    "verificationSource": "state.v2",
                    "databaseRowsWritten": row_count,
                },
                ("Vortex state.v2 was read and updated directly in one LevelDB write batch and verified by reopening it; "
                 "no Vortex CLI/API was used.",),
                launch_after=launch_after, launcher=launcher, executable=executable,
            )
        except Exception as exc:
            if isinstance(exc, OperationCancelled):
                logger.info("Direct Vortex LevelDB migration cancelled; starting rollback")
            else:
                logger.exception("Direct Vortex LevelDB migration failed; starting rollback")
            safe = True
            try:
                transfer.require_managers_closed()
            except Exception:
                safe = False
                logger.exception("Rollback blocked because a mod manager may still be using state.v2")
            transfer.roll_back(safe=safe)
            raise
    finally:
        transfer.discard_temporary_files()
