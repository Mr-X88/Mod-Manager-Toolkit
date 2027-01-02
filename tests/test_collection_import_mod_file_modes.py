"""Regression tests for Collections > Import > Mod files options."""

import json
from pathlib import Path

from mo2_vortex_bridge.collection_gui import _resolve_collection_exclusive_mod_file_modes


ROOT = Path(__file__).resolve().parents[1]


def test_collection_direct_files_and_archive_installer_are_mutually_exclusive():
    assert _resolve_collection_exclusive_mod_file_modes(
        False, False, activated="mod_files",
    ) == (False, False)
    assert _resolve_collection_exclusive_mod_file_modes(
        False, False, activated="archive_file_installer",
    ) == (False, False)
    assert _resolve_collection_exclusive_mod_file_modes(
        True, True, activated="mod_files",
    ) == (True, False)
    assert _resolve_collection_exclusive_mod_file_modes(
        True, True, activated="archive_file_installer",
    ) == (False, True)
    assert _resolve_collection_exclusive_mod_file_modes(
        True, False, activated="mod_files",
    ) == (True, False)
    assert _resolve_collection_exclusive_mod_file_modes(
        False, True, activated="archive_file_installer",
    ) == (False, True)


def test_archive_installer_description_is_present_in_every_language():
    language_files = sorted((ROOT / "languages").glob("*.json"))
    assert len(language_files) == 20
    for path in language_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        translations = data.get("translations", data)
        assert str(translations.get("archive_file_installer_description", "")).strip(), path.name


def test_vortex_profile_adapter_preserves_pending_archive_queue_and_options(tmp_path, monkeypatch):
    import logging
    from unittest.mock import patch

    from mo2_vortex_bridge import collection_transfer, vortex_database, vortex_direct

    bundle = tmp_path / "sample.mvtb"
    bundle.write_bytes(b"placeholder")
    pending_result = {
        "operation": "vortex_archive_installation_pending",
        "status": "archive_installation_pending",
        "archiveInstallQueue": 1,
    }
    target_root = tmp_path / "Vortex Data"
    target_root.mkdir()

    with patch.object(collection_transfer, "inspect_bundle", return_value={"integrity": "ok"}), \
         patch.object(collection_transfer, "resolve_vortex_user_data_folder", return_value=target_root), \
         patch.object(vortex_database, "migrate_mo2_profile_to_vortex_direct_db", return_value=dict(pending_result)) as migrate:
        result = collection_transfer.import_bundle_to_vortex_profile(
            bundle,
            target_root,
            "skyrimse",
            "Imported_Profile",
            logging.getLogger("test.collection.import.archive"),
            include_mod_files=False,
            archive_file_installer=True,
            fomod_archive_file_installer_mode=True,
            source_download_directory=tmp_path / "Downloads",
        )

    assert result["operation"] == "vortex_archive_installation_pending"
    assert result["collectionOperation"] == "collection_bundle_to_vortex_profile"
    kwargs = migrate.call_args.kwargs
    assert kwargs["include_mod_files"] is False
    assert kwargs["archive_file_installer"] is True
    assert kwargs["fomod_archive_file_installer_mode"] is True
    assert kwargs["source_download_directory"] == tmp_path / "Downloads"


def test_post_install_vortex_mod_matching_scope_merges_existing_and_new_installs_only():
    from mo2_vortex_bridge.vortex_direct import build_post_install_mod_matching_scope

    initial = {
        "report": {
            "modMappingTable": [
                {"sourceRef": "already-matched", "target": {"storageKey": "existing-vortex-key"}},
                {"sourceRef": "queued-source", "target": None},
                {"sourceRef": "failed-source", "target": {"storageKey": "old-fomod-variant"}},
            ],
        },
    }
    queue = {
        "jobs": [
            {"sourceModRef": "queued-source", "status": "completed", "installedModId": "new-vortex-key"},
            {"sourceModRef": "failed-source", "status": "failed", "installedModId": None},
        ],
    }

    assert build_post_install_mod_matching_scope(initial, queue) == {
        "already-matched": ["existing-vortex-key"],
        "queued-source": ["new-vortex-key"],
        "failed-source": [],
    }


def test_post_install_vortex_matching_scope_prevents_old_fomod_variant_from_causing_ambiguity():
    from mo2_vortex_bridge.mod_matching import ModMatchingContext
    from mo2_vortex_bridge.vortex_direct import build_post_install_vortex_matching_context

    mods = {
        "old-fomod-variant": {"gameId": "skyrimse", "attributes": {"modName": "Example Mod", "version": "1.0"}},
        "newly-installed-variant": {"gameId": "skyrimse", "attributes": {"modName": "Example Mod", "version": "1.1"}},
    }
    source = {"name": "Example Mod", "version": "1.1", "gameId": "skyrimse"}
    rows = [["name"]]

    full_context = ModMatchingContext(rows, game_id="skyrimse")
    full_context.add_vortex_targets(mods, {}, include_unlinked_downloads=False)
    assert full_context.find_candidates_across_rows(source) == []
    assert full_context.last_ambiguous is True

    scoped_context = build_post_install_vortex_matching_context(
        rows, None, "skyrimse", mods, {}, ["newly-installed-variant"],
    )
    matches = scoped_context.find_candidates_across_rows(source)
    assert [key for key, _value in matches] == ["newly-installed-variant"]
    assert scoped_context.last_ambiguous is False


def test_post_install_vortex_empty_scope_never_falls_back_to_unrelated_mods():
    from mo2_vortex_bridge.vortex_direct import build_post_install_vortex_matching_context

    mods = {
        "same-name-but-not-approved": {"gameId": "skyrimse", "attributes": {"modName": "Example Mod"}},
    }
    context = build_post_install_vortex_matching_context(
        [["name"]], None, "skyrimse", mods, {}, [],
    )
    assert context.target_count == 0
    assert context.find_candidates_across_rows({"name": "Example Mod", "gameId": "skyrimse"}) == []
