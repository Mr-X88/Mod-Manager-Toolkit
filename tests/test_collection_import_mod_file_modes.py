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


def test_collection_import_ui_matches_profile_transfer_option_order_and_help_text():
    source = (ROOT / "src" / "mo2_vortex_bridge" / "collection_gui.py").read_text(encoding="utf-8")
    direct = source.index('"check_mod_files", self.include_mod_files_var')
    root_injector = source.index('"check_auto_root_injector", self.auto_root_injector_var', direct)
    legal_notice = source.index('"local_mod_files_legal_notice"', root_injector)
    archive = source.index('"check_archive_file_installer", self.archive_file_installer_var', legal_notice)
    fomod = source.index('"check_fomod_archive_file_installer_mode", self.fomod_archive_file_installer_mode_var', archive)
    description = source.index('"archive_file_installer_description"', fomod)
    fomod_option = source.index('"check_vortex_fomod_to_mo2_plus"', root_injector)
    assert direct < root_injector < legal_notice < fomod_option < archive < fomod < description
    assert 'padx=(10, 0)' in source[archive:archive + 300]
    assert 'padx=(22, 0)' in source[root_injector:root_injector + 300]
    assert 'foreground="#555555"' in source[legal_notice - 180:legal_notice + 100]


def test_collection_vortex_profile_path_runs_native_archive_queue_and_post_install_pass():
    gui_source = (ROOT / "src" / "mo2_vortex_bridge" / "collection_gui.py").read_text(encoding="utf-8")
    transfer_source = (ROOT / "src" / "mo2_vortex_bridge" / "collection_transfer.py").read_text(encoding="utf-8")
    assert 'archive_file_installer=archive_file_installer' in gui_source
    assert 'wait_for_vortex_archive_queue(' in gui_source
    assert 'wait_for_vortex_to_close(' in gui_source
    assert 'preserve_native_fomod_refs=preserve_native_fomod_refs' in transfer_source
    assert 'if result.get("operation") != "vortex_archive_installation_pending"' in transfer_source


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
        "archiveInstallQueuePath": str(tmp_path / "queue.json"),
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


def test_collection_vortex_profile_fomod_mode_is_enabled_and_forwarded():
    gui_source = (ROOT / "src" / "mo2_vortex_bridge" / "collection_gui.py").read_text(encoding="utf-8")
    transfer_source = (ROOT / "src" / "mo2_vortex_bridge" / "collection_transfer.py").read_text(encoding="utf-8")
    start = gui_source.index("def _sync_archive_installer_options")
    end = gui_source.index("\n    def ", start + 5)
    block = gui_source[start:end]
    assert 'self.import_selection_vars["fomod"]' in block
    assert "enabled and target_is_mo2" not in block
    assert "enabled and fomod_selected" in block
    assert "fomod_archive_file_installer_mode=fomod_archive_file_installer_mode" in gui_source
    assert "fomod_archive_file_installer_mode=(" in transfer_source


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


def test_profile_transfer_and_collections_second_pass_disable_fomod_version_matching():
    transfer_gui = (ROOT / "src" / "mo2_vortex_bridge" / "transfer_gui.py").read_text(encoding="utf-8")
    collection_gui = (ROOT / "src" / "mo2_vortex_bridge" / "collection_gui.py").read_text(encoding="utf-8")
    for source in (transfer_gui, collection_gui):
        # Only a Wabbajack import with mod files repeats the full matching.
        assert ("post_install_matching_scope_by_ref=post_install_matching_scope" in source
                or "post_install_matching_scope_by_ref=None if mixed else post_install_matching_scope" in source)
        assert "fomod_version_matching=False" in source
        assert "fomodVersionMatchingRerun\": False" in source


def test_collection_export_legal_notice_is_below_mod_file_export_option_and_grey():
    source = (ROOT / "src" / "mo2_vortex_bridge" / "collection_gui.py").read_text(encoding="utf-8")
    start = source.index("def _build_selection_group")
    end = source.index("def _build_import_selection_group", start)
    block = source[start:end]
    include_mod_files = block.index('"collection_export_include_mod_files"')
    legal_notice = block.index('"local_mod_files_legal_notice"')
    fomod_option = block.index('"check_vortex_fomod_to_mo2_plus"')
    assert include_mod_files < legal_notice < fomod_option
    assert 'foreground="#555555"' in block[legal_notice - 180:legal_notice + 100]
    for key in ("desc_vortex_fomod_to_mo2_plus", "desc_reconstruct_fomod"):
        description = block.index(f'"{key}"')
        assert 'foreground="#555555"' in block[description - 140:description + 100]
    for key in ("desc_vortex_fomod_to_mo2_plus", "desc_reconstruct_fomod"):
        description = block.index(f'"{key}"')
        assert 'foreground="#555555"' in block[description - 140:description + 100]
