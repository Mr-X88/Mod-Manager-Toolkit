# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.collection_transfer import _apply_collection_fomod_archive_check


def _fixture(root: Path):
    (root / "state.v2").mkdir(parents=True, exist_ok=True)
    saved_choices = {"type": "fomod", "options": [{"name": "Main", "groups": [{
        "name": "Options", "choices": ["High Resolution"],
    }]}]}
    download = {
        "localPath": "Example-Mod-1.0.7z",
        "modInfo": {"meta": {"fileName": "Example-Mod-1.0.7z", "fileMD5": "a" * 32}},
    }
    state = {
        "persistent": {
            "mods": {"skyrimse": {"example-key": {
                "archiveId": "archive-1",
                "attributes": {"fileName": "Example-Mod-1.0.7z", "installerChoices": saved_choices},
            }}},
            "downloads": {"files": {"archive-1": download}},
        },
    }
    manifest = {"mods": [{
        "id": "example-mod", "name": "Example Mod",
        "extensions": {"vortex": {
            "vortexModKey": "example-key", "archiveId": "archive-1",
            "installSpec": {},
        }},
    }]}
    return state, manifest, download


def test_collection_fomod_check_uses_profile_transfer_verifier_and_scrubs_local_paths(tmp_path):
    state, manifest, download = _fixture(tmp_path)
    manifest["profiles"] = [{"id": "selected-non-active-profile", "name": "Exported Profile"}]
    logger = logging.getLogger("test.collection.fomod")
    captured = {}

    def fake_countercheck(state_arg, game_id, snapshot, candidates, logger_arg, progress_callback=None,
                          fomod_enrichment_callback=None, selected_profile_id=None,
                          reconstruct_automatically=False, convert_to_mo2_plus=False):
        captured["state"] = state_arg
        captured["game_id"] = game_id
        captured["snapshot_root"] = snapshot.root
        captured["selected_profile_id"] = selected_profile_id
        captured["candidates"] = candidates
        candidates[0]["record"]["fomod"] = {
            "installerType": "fomod", "selectionState": "known",
            "rawReference": str(tmp_path / "private-install-path"),
            "detection": {
                "status": "present_module_config",
                "moduleConfigPath": str(tmp_path / "archive" / "fomod" / "ModuleConfig.xml"),
                "fomodFolderPath": str(tmp_path / "archive" / "fomod"),
                "candidateLocationsTried": [str(tmp_path / "downloads")],
                "archiveName": "Example-Mod-1.0.7z",
            },
        }
        return {
            "enabled": True, "checkedModCount": 1,
            "archiveConfigFoundCount": 1, "archiveConfigMissingCount": 0,
            "archiveUnverifiedCount": 0,
            "archivesWithFomodConfig": [{
                "modName": "Example Mod",
                "moduleConfigPath": str(tmp_path / "archive" / "fomod" / "ModuleConfig.xml"),
                "fomodFolderPath": str(tmp_path / "archive" / "fomod"),
                "candidateLocationsTried": [str(tmp_path / "downloads")],
            }],
        }

    with patch("mo2_vortex_bridge.vortex_files._run_fomod_archive_countercheck", side_effect=fake_countercheck) as check:
        summary = _apply_collection_fomod_archive_check(
            state, "skyrimse", tmp_path, manifest, logger,
            verify_fomod_archive=True,
        )

    check.assert_called_once()
    assert captured["game_id"] == "skyrimse"
    assert captured["snapshot_root"] == tmp_path.resolve()
    assert captured["selected_profile_id"] == "selected-non-active-profile"
    assert captured["candidates"][0]["download"] is download
    assert captured["candidates"][0]["rawFomod"]["type"] == "fomod"
    assert summary["checkedModCount"] == 1
    assert manifest["mods"][0]["fomod"]["selectionState"] == "known"
    assert "rawReference" not in manifest["mods"][0]["fomod"]
    detection = manifest["mods"][0]["fomod"]["detection"]
    assert "moduleConfigPath" not in detection
    assert "fomodFolderPath" not in detection
    assert "candidateLocationsTried" not in detection
    serialized = str(manifest["extensions"])
    assert str(tmp_path) not in serialized
    portable_entry = manifest["extensions"]["desktopGui"]["fomodArchiveCheck"]["archivesWithFomodConfig"][0]
    assert "moduleConfigPath" not in portable_entry
    assert "fomodFolderPath" not in portable_entry
    assert "candidateLocationsTried" not in portable_entry


def test_collection_fomod_check_without_vortex_user_data_root_keeps_raw_choices_and_skips_enrichment():
    summary = _apply_collection_fomod_archive_check(
        {"persistent": {}}, "skyrimse", None, {"mods": []},
        logging.getLogger("test.collection.fomod.no-root"),
    )
    assert summary["checkedModCount"] == 0
    assert summary["skippedReason"] == "vortex_user_data_folder_unavailable"


def test_collection_fomod_check_includes_download_only_member_when_archive_is_known(tmp_path):
    (tmp_path / "state.v2").mkdir(parents=True, exist_ok=True)
    download = {"localPath": "Download-Only.7z", "modInfo": {"meta": {"fileName": "Download-Only.7z"}}}
    state = {"persistent": {"mods": {"skyrimse": {}}, "downloads": {"files": {"archive-only": download}}}}
    manifest = {"mods": [{
        "id": "download-only", "name": "Download Only",
        "extensions": {"vortex": {"archiveId": "archive-only"}},
    }]}
    captured = {}

    def fake_countercheck(_state, _game, _snapshot, candidates, _logger, progress_callback=None,
                          fomod_enrichment_callback=None, selected_profile_id=None,
                          reconstruct_automatically=False, convert_to_mo2_plus=False):
        captured["candidates"] = candidates
        captured["selected_profile_id"] = selected_profile_id
        return {"enabled": True, "checkedModCount": len(candidates), "archiveConfigFoundCount": 0}

    with patch("mo2_vortex_bridge.vortex_files._run_fomod_archive_countercheck", side_effect=fake_countercheck):
        summary = _apply_collection_fomod_archive_check(
            state, "skyrimse", tmp_path, manifest,
            logging.getLogger("test.collection.fomod.download-only"),
        )

    assert len(captured["candidates"]) == 1
    assert captured["candidates"][0]["mod"]["attributes"]["fileName"] == "Download-Only.7z"
    assert summary["checkedModCount"] == 1
