"""Steps shared by both Vortex write methods: checks, files, verification, rollback.

``vortex_database`` and ``vortex_cli`` only decide how records get into and out
of Vortex. Everything else lives here once, so both methods apply the same
checks. This module knows neither of them, and they do not know each other.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import vortex_direct as shared
from .mo2_instance import mo2_instance_paths
from .mod_tools import vortex_tools_patch
from .profile_data import profile_data_metadata, write_profile_payload_to_vortex
from .selection import apply_manifest_selection
from .transfer import _safe_profile_name, resolve_mo2_instance
from .vortex_direct import DirectVortexMigrationError
from .vortex_plugin_lists import PLUGIN_LISTS, replace_plugin_lists, replaceable_plugin_folder, restore_plugin_lists
from .vortex_staging_marker import mark_staging_folder, remove_new_empty_staging_folder
from .worker_runtime import OperationCancelled
from .user_notifications import user_note

COMMON_NOTES = (
    "The Bridge preserves the previously active Vortex profile/game and never selects the imported profile automatically. Select the imported profile manually in Vortex so that Vortex synchronizes plugins.txt and loadorder.txt itself, then run Deploy Mods and review unresolved conflicts.",
    "MO2 overwrite analysis scans every available deployable file from active mods in the selected MO2 source profile, including mods that could not be mapped into the destination Vortex profile. It lists each shared relative path, the MO2-priority winner and the overwritten mod, and provides per-mod overwrite/overwritten-by summaries. Only pairs with two distinct, uniquely mapped Vortex targets can create ordering rules. These source-proven winner/loser edges are applied before preserved historical Vortex before/after rules; historical rules that oppose actual MO2 file evidence are skipped. Existing destination Vortex rules that already oppose MO2 evidence are not rewritten because mod rules are global and may affect other profiles; these conflicts are listed in mo2OverwriteRuleConflicts. Missing source folders, unmapped targets and ambiguous priorities are explicitly listed and are not guessed.",
    "Vortex mod order rules are global to the mod, not profile-specific. Order rules written by an earlier MMT transfer are replaced for mod pairs evaluated again; rules set by the user are kept, and MO2 rules that contradict them are reported and not written.",
    "MO2 Overwrite, MO2-only hidden files (.mohidden) and tool registrations that are not in the MMTools list are not migrated by this operation.",
)


def _branch(value: Any, *keys: str) -> dict[str, Any]:
    """Follow ``keys`` through nested dictionaries; anything else counts as empty."""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


@dataclass
class Verification:
    """Outcome of comparing a Vortex state with what the transfer intended."""

    problems: list[str] = field(default_factory=list)
    selection_problems: list[str] = field(default_factory=list)
    counts: dict[str, Any] = field(default_factory=dict)
    mods: dict[str, Any] = field(default_factory=dict)
    loadorder_mismatches: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems and not self.selection_problems

    def describe(self) -> str:
        return "; ".join(self.problems + self.selection_problems)


class VortexTransfer:
    """One profile transfer into Vortex, from the path checks to the report."""

    progress_callback: Callable[[int, int, str, str], None] | None = None

    def __init__(
        self,
        source_instance: str | Path,
        target_user_data: str | Path,
        game_id: str,
        logger: logging.Logger,
        *,
        source_mods_root: str | Path | None = None,
        required_managers: Iterable[str] | None = None,
        platform_name: str | None = None,
    ) -> None:
        self.logger = logger
        self.platform = platform_name or os.name
        if self.platform != "nt":
            raise DirectVortexMigrationError(
                "Direct migration into Vortex is only supported on Windows. Use the .mvtb handoff on this system."
            )
        self.game_id = str(game_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", self.game_id):
            raise ValueError(f"Invalid Vortex game ID: {self.game_id!r}")
        if source_mods_root is not None:
            self.source_root = Path(source_instance).expanduser().resolve()
            self.source_mods_root = Path(source_mods_root).expanduser().resolve()
        else:
            self.source_root = resolve_mo2_instance(source_instance)
            self.source_mods_root = Path(mo2_instance_paths(self.source_root)["mods"]).resolve()
        self.target_root = shared.resolve_vortex_user_data_folder(target_user_data)
        if not self.target_root.is_dir():
            raise FileNotFoundError(f"Vortex user-data folder does not exist: {self.target_root}")
        if "programdata" in str(self.target_root).casefold():
            raise DirectVortexMigrationError(
                "Vortex Shared mode is not supported by direct migration. Select the normal per-user Vortex data folder."
            )
        self.database = self.target_root / "state.v2"
        if not self.database.exists():
            raise FileNotFoundError(f"Vortex state database was not found: {self.database}")
        self.managers = {
            str(name).strip().casefold() for name in (required_managers or ("MO2", "Vortex")) if str(name).strip()
        }
        self.temporary_folders: list[Path] = []
        self.staging_existed: bool | None = None  # unknown until the transfer is planned
        self.backup_root: Path | None = None
        self.profile_dir: Path | None = None
        self.replaced_profile_backup: Path | None = None
        self.profile_dir_touched = False
        self.replaced_plugin_lists: dict[Path, tuple[bytes, int] | None] = {}
        self.created_folders: list[Path] = []
        self.replaced_staging_folders: list[tuple[Path, Path]] = []
        self.profile_data_restore: dict[str, Any] = {"saveFilesWritten": 0, "gameSettingsWritten": 0}
        self.expected_loadorder: list[dict[str, Any]] | None = None
        logger.info(
            "Vortex migration preflight: source=%s source_mods=%s VortexUserData=%s game=%s",
            self.source_root, self.source_mods_root, self.target_root, self.game_id,
        )

    # -- checks and planning -------------------------------------------------

    def require_managers_closed(self) -> None:
        shared.ensure_mod_managers_closed(platform_name=self.platform, manager_names=self.managers)

    def load(
        self,
        state: dict[str, Any],
        bundle_path: str | Path,
        bundle_data: tuple[dict[str, Any], dict[str, bytes]] | None,
        target_profile_name: str,
        executable: str | Path,
        *,
        selection: dict[str, bool] | None = None,
        require_game_path: bool = False,
    ) -> None:
        """Read the bundle and resolve game, staging folder and current selection."""
        logger = self.logger
        self.state = state
        if bundle_data is None:
            resolved_bundle = Path(bundle_path).expanduser().resolve()
            manifest = shared._extract_manifest(resolved_bundle, logger)
            self.bundle_members = shared._extract_bundle_members(resolved_bundle)
        else:
            manifest, self.bundle_members = bundle_data
            if not isinstance(manifest, dict) or not isinstance(self.bundle_members, dict):
                raise ValueError("The prevalidated bundle data is malformed.")
        manifest_game = str((manifest.get("game") or {}).get("domain") or "")
        self.game_id = shared._resolve_vortex_game_id(state, self.game_id, manifest_game)
        logger.info("Resolved Vortex internal game ID: %s (export domain=%s)", self.game_id, manifest_game)
        self.previous_selection = self._selection(state)
        self.game_entry = _branch(state, "settings", "gameMode", "discovered", self.game_id)
        game_path = str(self.game_entry.get("path") or "").strip()
        if require_game_path and not game_path:
            raise DirectVortexMigrationError(
                f"Vortex has not registered a game installation path for {self.game_id}. "
                "Start Vortex once, let it detect the game, close Vortex, and retry."
            )
        if require_game_path and not Path(game_path).expanduser().is_dir():
            raise DirectVortexMigrationError(
                f"Vortex has a game path for {self.game_id}, but it does not exist: {game_path}"
            )
        # Keep this prefilter aligned with the shared selection controls. It must
        # not discard explicitly deactivated members when the user opted in.
        shared._prefilter_source_profile_entries_for_direct_transfer(manifest, selection, logger)
        if selection is not None:
            manifest = apply_manifest_selection(manifest, selection, logger, preserve_matching_identity=True)
        self.manifest = manifest
        self.source_manager = str((manifest.get("source") or {}).get("manager") or "mo2").casefold()
        self.safe_name = _safe_profile_name(target_profile_name)
        self.staging_root = shared._validate_staging_folder_outside_vortex_installation(
            shared._resolve_staging_folder(state, self.target_root, self.game_id),
            executable, logger, game_directory=game_path or None, vortex_user_data=self.target_root,
        )
        self._check_staging_overlaps()

    def _selection(self, state: dict[str, Any]) -> dict[str, Any]:
        profiles = _branch(state, "settings", "profiles")
        return {
            "active_profile": profiles.get("activeProfileId"),
            "last_active_profile": _branch(profiles, "lastActiveProfile").get(self.game_id),
            "active_game": _branch(state, "settings", "gameMode").get("current"),
        }

    def _check_staging_overlaps(self) -> None:
        try:
            staging = self.staging_root.resolve()
            database = self.database.resolve()
        except OSError as exc:
            raise DirectVortexMigrationError(f"Could not validate the source/destination staging paths: {exc}") from exc

        def overlaps(left: Path, right: Path) -> bool:
            return left == right or left in right.parents or right in left.parents

        if self.source_manager != "mo2":
            self.logger.info("Vortex -> Vortex source staging directory: %s", self.source_mods_root)
        elif overlaps(staging, self.source_mods_root):
            raise DirectVortexMigrationError(
                "Vortex staging folder and the source MO2 mods directory must not overlap. "
                "Choose a separate Vortex staging path before migrating."
            )
        if staging == self.target_root.resolve() or overlaps(staging, database):
            raise DirectVortexMigrationError(
                "The Vortex staging folder overlaps the state.v2 database directory. "
                "Choose a separate staging folder; no transfer data has been changed."
            )

    def prepare(self, *, use_hardlinks: bool, now_ms: int | None, **options: Any) -> None:
        """Plan the transfer. This fills ``patch`` and ``report`` and stages files temporarily."""
        self.progress_callback = options.get("progress_callback")
        self.staging_existed = self.staging_root.exists()
        self.patch, self.report, self.temporary_folders, _new_mods = shared._prepare_mod_entries(
            self.manifest, self.source_root, self.state, self.game_id, self.staging_root, self.safe_name,
            use_hardlinks, self.logger,
            timestamp_ms=now_ms or int(datetime.now(tz=timezone.utc).timestamp() * 1000),
            defer_profile_activation=True,
            source_mods_root_override=self.source_mods_root,
            target_user_data_root=self.target_root,
            **options,
        )
        self.profile_id = str(self.report["profileId"])
        self.overwrites = bool(self.report.get("overwroteExistingProfile"))

    def report_step(self, step: str, current: int = 0, total: int = 0, label: str = "") -> None:
        """Show the running operation. The user can cancel here; the caller then rolls back."""
        if self.progress_callback is None:
            return
        try:
            self.progress_callback(current, total, label, step)
        except OperationCancelled:
            raise
        except Exception:
            self.logger.debug("Transfer progress callback failed for %s", step, exc_info=True)

    # -- files ---------------------------------------------------------------

    def back_up_database(self, folder_prefix: str) -> Path:
        """Copy ``state.v2`` for the rollback. Nothing is changed before this succeeds."""
        from .backup_manager import default_backup_directory

        self.stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        root = default_backup_directory() / f"{folder_prefix}_{self.stamp}"
        root.mkdir(parents=True, exist_ok=False)
        items = shared._copy_vortex_state_database(self.database, root / "state.v2")
        self.backup_root = root
        self.logger.info("Created Vortex rollback backup: %s (copied_items=%s)", root, items)
        return root

    def write_files(self, *, overwrite_existing_profile: bool, order_rule_storage: str | None) -> None:
        """Move staged mods into place and write the profile-scoped files."""
        logger, report = self.logger, self.report
        assert self.backup_root is not None
        self.staging_root.mkdir(parents=True, exist_ok=True)
        self.created_folders, self.replaced_staging_folders = shared._commit_staged_mod_folders(
            self.temporary_folders, report, self.staging_root, self.backup_root, logger,
            report_step=self.report_step,
        )
        shared._apply_mo2_profile_scoped_relationships(
            self.manifest, report, self.patch, self.state, self.staging_root, logger,
            order_rule_storage=order_rule_storage, report_step=self.report_step,
        )
        self._add_tools()
        self.report_step("database")
        # Vortex keeps profile-scoped game files in <user-data>/<game>/profiles/<profile-id>
        # and copies them to the active AppData files itself. The folder is replaced only
        # when the transfer contains such files; otherwise existing saves would be lost.
        source_profile = (self.manifest.get("profiles") or [{}])[0]
        plugins_txt = _branch(source_profile, "settings").get("pluginsTxt")
        metadata = profile_data_metadata(source_profile)
        self.profile_dir = self.target_root / self.game_id / "profiles" / self.profile_id
        if (metadata.get("saveFiles") or metadata.get("gameSettingsFiles") or metadata.get("pluginOrderFiles")
                or source_profile.get("pluginOrder") or (isinstance(plugins_txt, str) and plugins_txt.strip())):
            self.profile_dir.parent.mkdir(parents=True, exist_ok=True)
            in_use = self.previous_selection["active_profile"] == self.profile_id
            list_folder = replaceable_plugin_folder(self.target_root, self.profile_dir, logger) if in_use else None
            self.replaced_profile_backup = shared._backup_existing_vortex_profile_directory(
                self.profile_dir, self.backup_root, overwrite_existing_profile, logger,
            )
            self.profile_dir_touched = True
            if self.replaced_profile_backup is not None:
                shutil.rmtree(self.profile_dir)
            self.profile_dir.mkdir(parents=False, exist_ok=False)
            self.profile_data_restore = write_profile_payload_to_vortex(
                self.target_root, self.game_id, str(self.game_entry.get("name") or self.game_id), self.profile_id,
                self.profile_dir, source_profile, self.bundle_members,
                _branch(self.manifest, "extensions", "transferSelection"), logger,
            )
            if in_use and any((self.profile_dir / name).is_file() for name in PLUGIN_LISTS):
                self._update_plugin_lists_in_use(list_folder)
            self.expected_loadorder = shared._apply_vortex_profile_loadorder_restore(
                self.patch, self.profile_id, self.profile_data_restore, logger,
            )
        else:
            logger.info(
                "No profile-scoped payload was selected or present; existing Vortex profile files were left untouched: profile=%s",
                self.profile_id,
            )
        logger.info(
            "Prepared Vortex profile-scoped plugin files: plugins.txt=%s enabled_plugins=%d loadorder_entries=%d files=%d; "
            "Vortex synchronizes them when the target profile is selected",
            bool(self.profile_data_restore.get("pluginActivationImported")),
            int(_branch(report, "pluginState").get("pluginsTxtEnabledPlugins", 0) or 0),
            int(self.profile_data_restore.get("pluginOrderWritten", 0) or 0),
            int(self.profile_data_restore.get("pluginOrderFilesWritten", 0) or 0),
        )

    def _update_plugin_lists_in_use(self, folder: Path | None) -> None:
        """Vortex starts the profile in use with the lists in the game's folder, not with those in the profile."""
        assert self.backup_root is not None and self.profile_dir is not None
        reason: object = "they belong to another Vortex instance or program, or their folder is unknown"
        if folder is not None:
            try:
                self.replaced_plugin_lists = replace_plugin_lists(
                    folder, self.profile_dir, self.backup_root / "plugin_lists_in_use")
                self.logger.info("Vortex has this profile in use, so its plugin lists were also written to %s", folder)
                return
            except OSError as exc:
                reason = exc
        self.logger.info("The plugin lists in the game's folder were not updated: %s", reason,
                         extra=user_note("user_note_check_plugins", profile=self.safe_name))

    def _add_tools(self) -> None:
        """Add the programs of the MMTools list which are enabled in this profile."""
        mods = {**_branch(self.state, "persistent", "mods", self.game_id),
                **_branch(self.patch, "persistent", "mods", self.game_id)}
        enabled = [key for key, value in self.report.get("profileModStateByModKey", {}).items() if value is True]
        try:
            tools, self.report["modTools"] = vortex_tools_patch(
                self.game_id, self.game_entry, self.staging_root, mods, enabled, self.logger)
        except (OSError, ValueError) as exc:
            self.logger.warning("The tools of the transferred mods could not be added to Vortex: %s", exc)
            return
        if tools:
            shared._merge_vortex_transfer_state(self.patch, {
                "settings": {"gameMode": {"discovered": {self.game_id: {"tools": tools}}}}})

    # -- verification --------------------------------------------------------

    def verify(self, state: dict[str, Any], source: str) -> Verification:
        """Compare a freshly read Vortex state with the intended transfer.

        Both write methods use this one check, so neither can report success for
        something the other would reject.
        """
        report, game_id, profile_id = self.report, self.game_id, self.profile_id
        profile = _branch(state, "persistent", "profiles", profile_id)
        mod_state = _branch(profile, "modState")
        mods = _branch(state, "persistent", "mods", game_id)
        downloads = _branch(state, "persistent", "downloads", "files")
        matches = shared._vortex_expected_value_matches
        result = Verification(mods=mods)

        def compare(label: str, expected: Any, check: Callable[[str, Any], Iterable[str]]) -> int:
            """Record mismatches for every expected item; return the number of items which match."""
            wanted = expected if isinstance(expected, dict) else {}
            wrong = 0
            failures: list[str] = []
            for key, value in wanted.items():
                found = list(check(str(key), value))
                wrong += bool(found)
                failures.extend(found)
            if failures:
                result.problems.append(f"{label}: {len(failures)} differ ({', '.join(failures[:10])})")
            return len(wanted) - wrong

        def fields(actual: Any, key: str, expected: Any) -> list[str]:
            if not isinstance(actual, dict) or not isinstance(expected, dict):
                return [key]
            return [f"{key}:{name}" for name, value in expected.items() if not matches(value, actual.get(name))]

        def archive_link(key: str, archive_id: Any) -> list[str]:
            installed = _branch(downloads, str(archive_id), "installed")
            linked = (str(_branch(mods, key).get("archiveId") or "") == str(archive_id)
                      and str(installed.get("modId") or "") == key
                      and str(installed.get("gameId") or "") == game_id)
            return [] if linked else [key]

        if not profile or profile.get("id") != profile_id:
            result.problems.append("the profile record is absent or unreadable")
        else:
            if profile.get("name") != self.safe_name:
                result.problems.append("the profile name does not match")
            if str(profile.get("gameId") or "").casefold() != game_id.casefold():
                result.problems.append("the profile gameId does not match")
        features = shared._profile_feature_values(profile)
        intended = _branch(self.patch, "persistent", "profiles", profile_id)
        expected_features = dict(shared._profile_feature_values(intended))
        profile_data = _branch(report, "profileData")
        expected_features["local_saves"] = bool(profile_data.get("localSaves"))
        expected_features["local_game_settings"] = bool(profile_data.get("localSettings"))
        compare("profile features", expected_features,
                lambda key, value: [] if features.get(key) == value and features.get(key) is not None else [key])

        expected_mods = set(report["modStorageKeyBySourceRef"].values())
        compare("mods missing from the profile", dict.fromkeys(sorted(expected_mods)),
                lambda key, _value: [] if key in mod_state else [key])
        compare("mod records missing", dict.fromkeys(sorted(expected_mods)),
                lambda key, _value: [] if key in mods else [key])
        if self.overwrites:
            leftovers = sorted(set(mod_state) - expected_mods)
            if leftovers:
                result.problems.append(f"old profile members remain: {len(leftovers)} ({', '.join(leftovers[:10])})")
        removed = [str(key) for key in _branch(report, "duplicateModCleanup").get("removedModKeys", []) if str(key) in mods]
        if removed:
            result.problems.append(f"duplicate mod records remain: {', '.join(removed[:10])}")

        counts = result.counts
        counts["profileModStatesVerified"] = compare(
            "mod status", report.get("profileModStateByModKey"),
            lambda key, value: [] if _branch(mod_state, key).get("enabled") is value else [key])
        counts["profileEnabledTimesVerified"] = compare(
            "enabled time", report.get("profileEnabledTimeByModKey"),
            lambda key, value: [] if _branch(mod_state, key).get("enabledTime") == value else [key])
        expected_rules = report.get("profileRulesExpected")
        if expected_rules is not None and profile.get("rules") != expected_rules:
            result.problems.append("the profile rules differ")
        counts["profileRulesVerified"] = int(expected_rules is None or profile.get("rules") == expected_rules)
        metadata = _branch(report, "modMetadataByModKey")
        wrong_fields: list[str] = []

        def metadata_fields(key: str, expected: Any) -> list[str]:
            found = fields(_branch(mods, key, "attributes"), key, expected)
            wrong_fields.extend(found)
            return found

        compare("mod metadata", metadata, metadata_fields)
        counts["modMetadataFieldsVerified"] = sum(
            len(value) for value in metadata.values() if isinstance(value, dict)) - len(wrong_fields)
        counts["fileOverridesVerified"] = compare(
            "file overrides", report.get("fileOverridesByModKey"),
            lambda key, value: [] if key in mods and _branch(mods, key).get("fileOverrides", []) == value else [key])
        mod_rules = _branch(report, "modRulesByModKey")
        counts["modRulesVerified"] = compare(
            "mod rules", mod_rules,
            lambda key, value: [] if key in mods and _branch(mods, key).get("rules", []) == value else [key])
        edges = shared._vortex_order_rule_edge_verification(mod_rules, mods, actual_available=True)
        for name in ("missing", "unexpected"):
            if edges[name]:
                result.problems.append(f"{name} before/after rules: {len(edges[name])} ({', '.join(edges[name][:10])})")
        counts.update({
            "modOrderRuleEdgesExpected": edges["expected_count"], "modOrderRuleEdgesVerified": edges["verified_count"],
            "modOrderRuleEdgesMissing": list(edges["missing"]), "modOrderRuleEdgesUnexpected": list(edges["unexpected"]),
        })
        counts["dependenciesVerified"] = compare(
            "dependencies", report.get("dependenciesByModKey"),
            lambda key, value: [] if shared._dependencies_match(
                value, _branch(mods, key, "attributes").get("dependencies")) else [key])
        counts["dependencyMismatches"] = []
        counts["downloadMetadataRowsVerified"] = compare(
            "download records", report.get("downloadRowsToVerify"),
            lambda key, value: fields(downloads.get(key), key, value))
        counts["archiveLinksVerified"] = compare("archive links", report.get("archiveIdByModKey"), archive_link)
        tools_path = ("settings", "gameMode", "discovered", game_id, "tools")
        written_tools = _branch(state, *tools_path)
        counts["modToolsVerified"] = compare(
            "tools", _branch(self.patch, *tools_path),
            lambda key, value: [] if _branch(written_tools, key).get("path") == value["path"] else [key])
        counts["saveGamesEnabledForProfile"] = features.get("local_saves") is True
        counts["gameSettingsEnabledForProfile"] = features.get("local_game_settings") is True

        if self.expected_loadorder is not None:
            loadorder_ok, result.loadorder_mismatches = shared._verify_vortex_profile_loadorder(
                state, profile_id, self.expected_loadorder,
            )
            self.profile_data_restore.update({
                "pluginActivationVerified": bool(loadorder_ok), "pluginOrderVerified": bool(loadorder_ok),
                "pluginActivationDiagnostics": {
                    "backend": "morrowind_ini_filetime",
                    "managerStatePath": f"persistent.loadOrder.{profile_id}",
                    "readbackVerified": bool(loadorder_ok), "mismatches": result.loadorder_mismatches,
                },
            })
            if not loadorder_ok:
                result.problems.append("Morrowind load order: " + "; ".join(result.loadorder_mismatches[:10]))

        current = self._selection(state)
        for name, value in self.previous_selection.items():
            if current[name] != value:
                result.selection_problems.append(f"{name} changed from {value!r} to {current[name]!r}")
        self.logger.info(
            "Vortex read-back (%s): ok=%s mods_in_profile=%d mod_records=%d expected=%d order_rules=%d/%d problems=%s",
            source, result.ok, len(mod_state), len(mods), len(expected_mods),
            edges["verified_count"], edges["expected_count"], result.describe() or "none",
        )
        return result

    # -- result and rollback -------------------------------------------------

    def finish(
        self, verification: Verification, details: dict[str, Any], notes: Iterable[str], *,
        launch_after: bool, launcher: Callable[..., Any], executable: str | Path,
    ) -> dict[str, Any]:
        """Build the result, write the report beside the backup and optionally open Vortex."""
        logger, report = self.logger, self.report
        assert self.backup_root is not None
        mark_staging_folder(self.state, verification.mods, self.staging_root, self.game_id, logger)
        sample = report.get("transferTraceSample")
        sample_key = str(sample.get("targetKey") or "") if isinstance(sample, dict) else ""
        shared._log_transfer_sample_trace(
            logger, sample, verification.mods.get(sample_key) if sample_key else None,
            source_manager=self.source_manager, target_manager="Vortex",
            verification_phase=str(details.get("verificationSource") or "read-back"),
        )
        overwrite = _branch(report, "mo2OverwriteAnalysis")
        cleanup = _branch(report, "duplicateModCleanup")
        restore = self.profile_data_restore
        result: dict[str, Any] = {
            "status": "created",
            "targetProfile": self.safe_name,
            "targetProfileId": self.profile_id,
            "overwroteExistingProfile": self.overwrites,
            "targetUserData": str(self.target_root),
            "gameDirectory": str(self.game_entry.get("path") or ""),
            "stagingFolder": str(self.staging_root),
            "backupFolder": str(self.backup_root),
            "modFilesIncluded": report.get("modFilesIncluded", False),
            "sourceActiveMods": report.get("sourceActiveMods", report["modsInProfile"]),
            "sourceProfileMembers": report.get("sourceProfileMembers", report["modsInProfile"]),
            "duplicateModsRemoved": cleanup.get("removedCount", 0),
            "duplicateModKeysRemoved": list(cleanup.get("removedModKeys", [])),
            "profileOrderEnforcementWarning": report.get("profileOrderEnforcementWarning", ""),
            "profileOrderEnforcementNotice": report.get("profileOrderEnforcementNotice", ""),
            "vortexRuleRebuildDiagnostics": report.get("vortexRuleRebuildDiagnostics", {}),
            "archiveFileMappings": deepcopy(report.get("archiveFileMappings", {})),
            "vortexDownloadDirectory": report.get("vortexDownloadDirectory"),
            "dependenciesSelected": report.get("dependenciesSelected", False),
            "dependencyResolution": deepcopy(report.get("dependencyResolution", {})),
            "dependencyReconciliationFiles": deepcopy(report.get("dependencyReconciliationFiles", {})),
            "mo2OverwriteAnalysisStatus": overwrite.get("status"),
            "mo2OverwriteAnalyzedPairs": len(overwrite.get("pairs", [])),
            "mo2OverwriteConflictingFilePaths": overwrite.get("conflictingFilePaths", 0),
            "mo2OverwriteRuleConflicts": deepcopy(report.get("mo2OverwriteRuleConflicts", [])),
            "hiddenMO2FilesExcluded": report.get("skippedMoHidden", 0),
            "skippedReparsePoints": report.get("skippedLinks", 0),
            "pluginOrderWritten": int(restore.get("pluginOrderWritten", 0) or 0),
            "pluginActivationImported": bool(restore.get("pluginActivationImported")),
            "pluginActivationVerified": bool(restore.get("pluginActivationVerified")),
            "pluginOrderVerified": bool(restore.get("pluginOrderVerified")),
            "pluginState": dict(report.get("pluginState", {})),
            "profileDataRestore": dict(restore),
            "vortexStateModified": True,
            "vortexMergeVerified": True,
            "manualVortexStepsRequired": True,
            "manualDeploymentRequired": True,
            "manualProfileSelectionRequired": True,
            "profileActivationDeferredToVortex": True,
            "profileActivationDeferredToUser": True,
            "previousActiveProfileIdPreserved": self.previous_selection["active_profile"],
            "previousLastActiveProfileIdPreserved": self.previous_selection["last_active_profile"],
            "previousGameModePreserved": self.previous_selection["active_game"],
            "vortexLaunched": False,
            "notes": [*notes, *COMMON_NOTES],
        }
        result.update({key: report[key] for key in (
            "modsCreated", "modsReused", "modsInProfile", "filesLinked", "filesCopied", "bytesStaged",
            "conflictRulesCreated", "conflictingFilePaths",
        )})
        result.update({key: report.get(key, 0) for key in (
            "modsUpdated", "modsDeduplicatedInTransfer", "modsSkippedNoFileTransfer", "categoriesCreated",
            "categoriesReused", "sourceDisabledMods", "modsSkipped", "globalOrderRulesCreated",
            "preservedVortexRulesAdded", "preservedVortexRulesSkipped", "mo2OverwriteRulesSkippedByRuleConflict",
            "archiveDownloadRowsCreated", "archiveDownloadRowsQueued", "archiveDownloadRowsInvalid",
            "archiveDownloadRowsUpdated", "archiveLinksCreated", "archiveLinksReused", "archiveFilesCopied",
            "archiveFilesReused", "archiveFilesMissingOrUnverified", "dependenciesKnownMods",
            "dependenciesKnownEntries", "dependenciesUnverifiedMods", "conflictRulesAlreadyRepresented",
            "conflictRulesSkippedExistingCycle", "unrepresentedConflictPairs", "mo2OverwriteRulesCreated",
            "mo2OverwriteRulesAlreadyRepresented", "preservedVortexRulesSkippedByMo2OverwriteEvidence",
        )})
        result.update(verification.counts)
        result.update(details)
        result["report"] = report
        result["modTools"] = report.get("modTools", [])
        if overwrite and overwrite.get("status") != "not_applicable":
            try:
                result["mo2OverwriteAnalysisFiles"] = shared._write_mo2_overwrite_analysis_files(
                    self.backup_root, self.stamp, report["mo2OverwriteAnalysis"], logger,
                )
            except OSError as exc:
                result.setdefault("warnings", []).append(
                    f"MO2 overwrite analysis was calculated but its separate JSON/CSV files could not be written: {exc}"
                )
                logger.warning("Could not write separate MO2 overwrite analysis files: %s", exc)
        if launch_after:
            try:
                launcher([str(executable), "--user-data", str(self.target_root)], close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                result["vortexLaunched"] = True
                logger.info("Opened Vortex without changing the active profile; select the imported profile manually")
            except OSError as exc:
                logger.info("Profile saved, but Vortex could not be launched: %s", exc,
                            extra=user_note("user_note_start_vortex"))
        report_path = self.backup_root / f"mo2_to_vortex_{self.stamp}_report.json"
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        logger.info(
            "Migration into Vortex completed: method=%s profile=%s mods=%d created=%d reused=%d",
            details.get("writeMethod"), self.safe_name, report["modsInProfile"], report["modsCreated"], report["modsReused"],
        )
        return result

    def roll_back(self, *, safe: bool) -> None:
        """Restore database, profile files and staging folders, but never while a manager runs."""
        logger = self.logger
        if not safe:
            logger.critical(
                "SAFETY STOP: Vortex may still be using state.v2. The database, profile files and staged mod folders "
                "were left in place. Close Vortex completely, then use Backup / Restore or the retained rollback "
                "folder: %s", self.backup_root,
            )
            return
        if self.backup_root is not None:
            try:
                shared._restore_vortex_state_database_backup(self.backup_root / "state.v2", self.database)
                logger.info("Restored Vortex state.v2 from the rollback backup: %s", self.backup_root)
            except Exception:
                logger.exception("CRITICAL: automatic Vortex database rollback failed. Backup remains at %s", self.backup_root)
        try:
            restore_plugin_lists(self.replaced_plugin_lists)
        except OSError as exc:
            logger.error("Could not restore the previous plugin lists of the game: %s; backup: %s", exc,
                         self.backup_root)
        if self.profile_dir_touched and self.profile_dir is not None:
            shutil.rmtree(self.profile_dir, ignore_errors=True)
            if self.replaced_profile_backup is not None:
                try:
                    shutil.copytree(self.replaced_profile_backup, self.profile_dir, symlinks=True, dirs_exist_ok=True)
                    logger.info("Restored previous Vortex profile files: %s", self.profile_dir)
                except Exception:
                    logger.exception("Could not restore the previous Vortex profile files; backup remains at %s",
                                     self.replaced_profile_backup)
        shared._rollback_staged_mod_folders(self.created_folders, self.replaced_staging_folders, logger)

    def discard_temporary_files(self) -> None:
        for folder in self.temporary_folders:
            shutil.rmtree(folder, ignore_errors=True)
        if self.staging_existed is not None:
            remove_new_empty_staging_folder(self.staging_root, self.staging_existed, self.logger)
