"""Orchestrate a selected Vortex snapshot export into a verified MVTB package."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

from .bundle import create_bundle, inspect_bundle
from .companion import vortex_export_to_manifest
from .selection import apply_export_selection
from .vortex_files import VortexStateFile, vortex_state_to_export
from .profile_data import (
    capture_vortex_profile_payload,
    validate_profile_payload_members,
)


def export_vortex_profile(
    state: dict[str, Any],
    snapshot: VortexStateFile,
    game_id: str,
    profile_id: str,
    output: Path,
    selection: dict[str, bool],
    logger: logging.Logger,
    readable_json: bool = True,
    progress_callback: Any | None = None,
    archive_paths_out: dict[str, Path] | None = None,
    archive_path_conflicts_out: set[str] | None = None,
    vortex_cli_active: bool = False,
    include_nexus_mod_page_requirements: bool = False,
    preserve_matching_identity: bool = False,
    fomod_enrichment_callback: Any | None = None,
) -> dict[str, Any]:
    """Export one selected Vortex game/profile and only the requested data fields."""
    logger.info("Selected game=%s profile=%s", game_id, profile_id)
    include_fomod = bool(selection.get("fomod", True))
    verify_fomod_archive = include_fomod and bool(selection.get("fomod_archive_check", False))
    reconstruct_incomplete_fomod = include_fomod and bool(selection.get("reconstruct_fomod", True))
    convert_vortex_fomod_to_mo2_plus = (
        include_fomod and bool(selection.get("vortex_fomod_to_mo2_plus", True))
    )
    state_export_started = time.perf_counter()
    export_data = vortex_state_to_export(
        state, logger, game_id, profile_id, snapshot,
        include_fomod=include_fomod,
        include_dependencies=bool(selection.get("dependencies", True)),
        include_mod_rules=bool(selection.get("mod_rules", True)),
        include_deactivated_mods=bool(selection.get("transfer_deactivated_mods", False)),
        calculate_archive_file_hash=bool(selection.get("archive", True) and selection.get("calculate_archive_file_hash", False)),
        calculate_archive_file_size=bool(selection.get("archive", True) and selection.get("calculate_archive_file_size", True)),
        verify_fomod_archive=verify_fomod_archive,
        reconstruct_incomplete_fomod=reconstruct_incomplete_fomod,
        convert_vortex_fomod_to_mo2_plus=convert_vortex_fomod_to_mo2_plus,
        progress_callback=progress_callback,
        archive_paths_out=archive_paths_out,
        archive_path_conflicts_out=archive_path_conflicts_out,
        vortex_cli_active=vortex_cli_active,
        include_nexus_mod_page_requirements=include_nexus_mod_page_requirements,
        fomod_enrichment_callback=fomod_enrichment_callback,
    )
    logger.info(
        "Vortex source-state export completed: mods=%d elapsed=%.3fs",
        len(export_data.get("mods", [])) if isinstance(export_data.get("mods"), list) else 0,
        time.perf_counter() - state_export_started,
    )
    export_data = apply_export_selection(
        export_data, selection, logger,
        preserve_matching_identity=preserve_matching_identity,
    )

    manifest, extra_files = vortex_export_to_manifest(export_data, logger)
    source_profile = export_data.get("profile") if isinstance(export_data.get("profile"), dict) else {}
    features = source_profile.get("features") if isinstance(source_profile.get("features"), dict) else {}
    profile_meta, profile_files = capture_vortex_profile_payload(
        snapshot.root, game_id, str(export_data.get("game", {}).get("name") or game_id),
        profile_id, features, selection, logger, state=state,
    )
    profile = manifest.get("profiles", [{}])[0]
    profile.setdefault("extensions", {}).setdefault("transferBridge", {})["profileData"] = profile_meta
    extra_files.update(profile_files)
    if not selection.get("profile_membership", True):
        manifest["profiles"][0]["mods"] = []
        logger.info("Profile mod membership intentionally omitted")

    fomod_known = sum(1 for mod in manifest["mods"]
                      if isinstance(mod.get("fomod"), dict) and mod["fomod"].get("selectionState") == "known")
    fomod_partial = sum(1 for mod in manifest["mods"]
                        if isinstance(mod.get("fomod"), dict) and mod["fomod"].get("selectionState") == "partial")
    fomod_not_applicable = sum(1 for mod in manifest["mods"]
                               if isinstance(mod.get("fomod"), dict) and mod["fomod"].get("selectionState") == "not_applicable")
    fomod_unknown = len(manifest["mods"]) - fomod_known - fomod_partial - fomod_not_applicable
    active_stats = export_data.get("activeOnlyStats") if isinstance(export_data.get("activeOnlyStats"), dict) else {}
    membership_stats = export_data.get("profileMembershipStats") if isinstance(export_data.get("profileMembershipStats"), dict) else {}
    manifest["extensions"]["desktopGui"] = {
        "application": "Mod Manager Toolkit",
        "activeOnly": bool(export_data.get("activeOnly", True)),
        "profileMembershipOnly": False,
        "activeOnlyStats": active_stats,
        "profileMembershipStats": membership_stats,
        "selection": dict(selection),
        "fomodPlusConversion": {
            "requested": bool(convert_vortex_fomod_to_mo2_plus),
            "convertedModCount": int((export_data.get("fomodArchiveCheckSummary") or {}).get("mo2FomodPlusConversionCount", 0))
                if isinstance(export_data.get("fomodArchiveCheckSummary"), dict) else 0,
        },
        "fomodReconstruction": {
            "requested": bool(reconstruct_incomplete_fomod),
            "reconstructedModCount": int((export_data.get("fomodArchiveCheckSummary") or {}).get("reconstructedCount", 0))
                if isinstance(export_data.get("fomodArchiveCheckSummary"), dict) else 0,
        },
        "fomodSelections": {
            "requested": bool(selection.get("fomod", True)),
            "knownModCount": fomod_known if selection.get("fomod", True) else 0,
            "partialModCount": fomod_partial if selection.get("fomod", True) else 0,
            "notApplicableModCount": fomod_not_applicable if selection.get("fomod", True) else 0,
            "unknownModCount": fomod_unknown if selection.get("fomod", True) else len(manifest["mods"]),
        },
    }
    fomod_archive_check_summary = export_data.get("fomodArchiveCheckSummary")
    if isinstance(fomod_archive_check_summary, dict) and fomod_archive_check_summary.get("enabled") is True:
        manifest["extensions"]["desktopGui"]["fomodArchiveCheck"] = fomod_archive_check_summary
    manifest["package"]["description"] = (
        "Vortex file snapshot exported by the desktop UI. "
        "Selected metadata and profile fields are recorded in extensions.desktopGui.selection."
    )

    selected_profile_for_validation = manifest.get("profiles", [{}])[0]
    validate_profile_payload_members(selected_profile_for_validation, extra_files, selection)
    bundle_started = time.perf_counter()
    create_bundle(output, manifest, extra_files=extra_files, logger=logger)
    bundle_create_elapsed = time.perf_counter() - bundle_started
    inspect_started = time.perf_counter()
    result = inspect_bundle(output, logger=logger)
    logger.info(
        "Vortex -> MO2 bundle packaging performance: members=%d create=%.3fs inspect_and_verify=%.3fs bytes=%d",
        len(extra_files), bundle_create_elapsed, time.perf_counter() - inspect_started,
        output.stat().st_size if output.exists() else 0,
    )
    if readable_json:
        json_output = output.with_suffix(".json")
        try:
            with zipfile.ZipFile(output, "r") as archive:
                manifest_data = json.loads(archive.read("manifest.json").decode("utf-8-sig"))
            payload = (json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            fd, temporary_name = tempfile.mkstemp(prefix=f".{json_output.name}.", suffix=".tmp", dir=json_output.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                Path(temporary_name).replace(json_output)
            except Exception:
                Path(temporary_name).unlink(missing_ok=True)
                raise
            result["readableJsonPath"] = str(json_output)
            logger.info("Readable JSON manifest exported: %s", json_output)
        except Exception:
            logger.exception("Could not write readable JSON sidecar for %s", output)
            raise
    fomod_known = sum(1 for mod in manifest["mods"]
                      if isinstance(mod.get("fomod"), dict) and mod["fomod"].get("selectionState") == "known")
    fomod_partial = sum(1 for mod in manifest["mods"]
                        if isinstance(mod.get("fomod"), dict) and mod["fomod"].get("selectionState") == "partial")
    fomod_not_applicable = sum(1 for mod in manifest["mods"]
                               if isinstance(mod.get("fomod"), dict) and mod["fomod"].get("selectionState") == "not_applicable")
    fomod_unknown = len(manifest["mods"]) - fomod_known - fomod_partial - fomod_not_applicable
    logger.info("FOMOD transfer summary: known=%d partial=%d not_applicable=%d unknown=%d",
                fomod_known, fomod_partial, fomod_not_applicable, fomod_unknown)
    result["activeOnlyStats"] = active_stats
    result["profileMembershipStats"] = membership_stats
    profile_members = manifest.get("profiles", [{}])[0].get("mods", [])
    result["profileMemberCount"] = len(profile_members)
    result["activeModCount"] = sum(1 for entry in profile_members if isinstance(entry, dict) and entry.get("enabled") is True)
    result["disabledInProfileCount"] = sum(1 for entry in profile_members if isinstance(entry, dict) and entry.get("enabled") is False)
    result["enabledInProfileCount"] = int(active_stats.get("enabledInProfile", result["activeModCount"]))
    result["collectionCount"] = int(active_stats.get("enabledCollections", 0))
    result["enabledProfileEntryCount"] = int(
        active_stats.get("enabledProfileEntries", result["enabledInProfileCount"] + result["collectionCount"])
    )
    result["fomodCounts"] = {"known": fomod_known, "partial": fomod_partial,
                             "notApplicable": fomod_not_applicable, "unknown": fomod_unknown}
    if isinstance(fomod_archive_check_summary, dict) and fomod_archive_check_summary.get("enabled") is True:
        result["fomodArchiveCheckSummary"] = fomod_archive_check_summary
        logger.info(
            "FOMOD archive check final report: checked=%d; config found=%d; config missing=%d; missing without saved selections=%d; unverified=%d; config without saved selections (warnings)=%d; saved selections without config (informational)=%d",
            fomod_archive_check_summary.get("checkedModCount", 0),
            fomod_archive_check_summary.get("archiveConfigFoundCount", 0),
            fomod_archive_check_summary.get("archiveConfigMissingCount", 0),
            fomod_archive_check_summary.get("archivesWithoutConfigAndWithoutSavedSelectionsCount", 0),
            fomod_archive_check_summary.get("archiveUnverifiedCount", 0),
            len(fomod_archive_check_summary.get("archivesWithConfigButNoSavedSelections", [])),
            fomod_archive_check_summary.get("savedSelectionsWithoutConfigCount", 0),
        )
    logger.info("Export complete: output=%s profile_members=%d enabled=%d disabled=%d integrity=%s", output,
                result["profileMemberCount"], result["activeModCount"],
                result["disabledInProfileCount"], result["integrity"])
    return result
