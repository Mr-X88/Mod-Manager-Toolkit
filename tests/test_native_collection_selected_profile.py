# SPDX-License-Identifier: GPL-3.0-or-later
"""The native Collection import uses the selected profile without another question."""
import logging
import queue
from types import SimpleNamespace

import pytest

from mo2_vortex_bridge import archive_installer, collection_gui
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel


def _mapping_row(source, target):
    return {"sourceRef": source, "target": {"storageKey": target} if target else None}


@pytest.mark.parametrize("pending", [False, True])
def test_archive_installer_keeps_the_selected_profile_and_the_first_decision(tmp_path, monkeypatch, pending):
    state = {"persistent": {"profiles": {
        "id1": {"name": "Default", "gameId": "skyrimse"}, "id2": {"name": "TT2", "gameId": "skyrimse"}}}}
    profile_calls, collection_calls = [], []

    def import_profile(_bundle, _user_data, _game, name, _logger, **options):
        profile_calls.append((name, options))
        table = [_mapping_row("equal-variants", "variant-1"), _mapping_row("queued", None)]
        if not options.get("planning_only"):
            scope = options["post_install_matching_scope_by_ref"]
            table = [_mapping_row(ref, (scope[ref] or [None])[0]) for ref in scope]
        return {"operation": "vortex_archive_installation_pending" if pending and options.get("planning_only") else "done",
                "report": {"profileId": "id2", "modMappingTable": table}}

    def create_collection(_bundle, _user_data, _game, profile_id, *_args, **options):
        collection_calls.append((profile_id, options))
        return {"status": "created"}

    monkeypatch.setattr(collection_gui, "inspect_bundle", lambda *_args: {})
    monkeypatch.setattr(collection_gui, "load_collection_state", lambda *_args: (state, tmp_path, "direct_db"))
    monkeypatch.setattr(collection_gui, "_vortex_work_folders", lambda *_args: (tmp_path, []))
    monkeypatch.setattr(collection_gui, "import_bundle_to_vortex_profile", import_profile)
    monkeypatch.setattr(collection_gui, "create_vortex_collection_from_bundle", create_collection)
    installed = {"finished": True, "jobs": [
        {"sourceModRef": "queued", "status": "completed", "installedModId": "new-mod"}]}
    monkeypatch.setattr(archive_installer, "VortexTarget", lambda *_args, **_options: None)
    monkeypatch.setattr(archive_installer, "install_archives", lambda *_args, **_options: installed)
    monkeypatch.setattr("mo2_vortex_bridge.download_watch.with_downloaded_archives", lambda pending, _logger: pending)
    monkeypatch.setattr("mo2_vortex_bridge.bundle.read_bundle_contents", lambda _bundle: ({}, {}))
    monkeypatch.setattr("mo2_vortex_bridge.backup_manager.create_manager_backup",
                        lambda *_args, **_options: {"path": str(tmp_path / "backup")})
    monkeypatch.setattr("mo2_vortex_bridge.backup_manager.new_pre_transfer_backup_path", lambda _name: tmp_path / "backup")
    monkeypatch.setattr(collection_gui, "prepare_collection_bundle_for_root_injector", lambda *_args, **_options: None)

    bundle = tmp_path / "collection.json"
    bundle.write_text("{}", encoding="utf-8")
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel._t = lambda key, **_values: key
    panel.messages = queue.Queue()
    context = SimpleNamespace(
        logger=logging.getLogger("test.native-collection"), check_cancelled=lambda: None, progress=lambda *_args: None,
        confirm=lambda *_args: pytest.fail("no question"), rollback_backup_path="backup", mutation_started=False,
        created_mod_folders=[])
    result = panel._import_bundle_worker_impl(
        context, str(bundle), "vortex_collection", str(tmp_path), "skyrimse", "id2", "My Collection", "", "", False,
        [["name", "version"]], True, {"mvtb_archive_file_installer": True}, False)

    assert panel.messages.empty()
    assert {name for name, _options in profile_calls} == {"TT2"}
    assert {profile_id for profile_id, _options in collection_calls} == {"id2"}
    assert profile_calls[-1][1]["post_install_matching_scope_by_ref"] == {
        "equal-variants": ["variant-1"], "queued": ["new-mod"] if pending else []}
    linked = collection_calls[-1][1]["pre_resolved_mod_ids"]
    assert linked == {"equal-variants": "variant-1", **({"queued": "new-mod"} if pending else {})}
    assert result["postInstallProfilePass"]["profileName"] == "TT2"
