# SPDX-License-Identifier: GPL-3.0-or-later
"""An existing profile is a question before the import and no error during it."""
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mo2_vortex_bridge import collection_gui
from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.worker_runtime import OperationCancelled

LOGGER = logging.getLogger("test.profile-overwrite")
ROWS = [["name", "version"]]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "MO2"
    for folder in ("mods", "downloads", "profiles/Taken"):
        (root / folder).mkdir(parents=True)
    (root / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8")
    (root / "profiles" / "Taken" / "old.txt").write_text("old", encoding="utf-8")
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel._t = lambda key, **_values: "{name}" if key == "profile_exists_overwrite_prompt" else key
    context = SimpleNamespace(logger=LOGGER, check_cancelled=lambda: None, progress=lambda *_args: None,
                              confirm=Mock(return_value=True), rollback_backup_path="backup")
    backups = Mock(side_effect=lambda *_args, **_options: {"path": str(tmp_path / "b")})
    monkeypatch.setattr("mo2_vortex_bridge.backup_manager.create_manager_backup", backups)
    monkeypatch.setattr("mo2_vortex_bridge.backup_manager.new_pre_transfer_backup_path", lambda _name: tmp_path / "b")
    monkeypatch.setattr("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed", lambda **_options: None)
    return SimpleNamespace(root=root, panel=panel, context=context, backups=backups, tmp=tmp_path)


def _import_to_mo2(setup, name, selection=None):
    manifest = _manifest_base("skyrimspecialedition", "Skyrim Special Edition", "vortex", "Source", "test")
    manifest["mods"] = []
    manifest["profiles"] = [{"id": "p", "name": "Source", "manager": "vortex", "mods": []}]
    bundle = setup.tmp / "bundle.mvtb"
    create_bundle(bundle, manifest, logger=LOGGER)
    return setup.panel._import_bundle_worker(
        setup.context, str(bundle), "mo2", str(setup.root), name, "", False, ROWS, True,
        {**collection_gui.DEFAULT_SELECTION, **(selection or {})})


def test_existing_mo2_profile_is_replaced_after_a_yes(setup):
    result = _import_to_mo2(setup, "Taken")
    setup.context.confirm.assert_called_once_with("transfer_confirm_title", "Taken")
    assert result["destination"] == "MO2 Profile"
    assert (setup.root / "profiles" / "Taken" / "modlist.txt").is_file()
    assert not (setup.root / "profiles" / "Taken" / "old.txt").exists()
    assert list((setup.root / "backups" / "overwritten_profiles").glob("Taken_*/old.txt")), "the old profile is kept"


def test_no_leaves_everything_as_it_is_and_makes_no_backup(setup):
    setup.context.confirm.return_value = False
    with pytest.raises(OperationCancelled):
        _import_to_mo2(setup, "Taken")
    assert (setup.root / "profiles" / "Taken" / "old.txt").read_text(encoding="utf-8") == "old"
    setup.backups.assert_not_called()


@pytest.mark.parametrize("name, selection", [("Free", None), ("Taken", {"mvtb_overwrite_profile": True})])
def test_no_question_for_a_free_name_or_after_the_answer(setup, name, selection):
    _import_to_mo2(setup, name, selection)
    setup.context.confirm.assert_not_called()


@pytest.mark.parametrize("name, answer", [("taken", True), ("Taken", False), ("Free", None)])
def test_existing_vortex_profile_is_asked_for_too(setup, monkeypatch, name, answer):
    state = {"persistent": {"profiles": {"id1": {"name": "Taken", "gameId": "skyrimse"}}}}
    monkeypatch.setattr(collection_gui, "clear_stale_vortex_leveldb_lock", lambda *_args: None)
    monkeypatch.setattr(collection_gui, "load_vortex_leveldb_state", lambda *_args: state)
    monkeypatch.setattr(collection_gui, "_resolve_vortex_game_id", lambda *_args: "skyrimse")
    setup.context.confirm.return_value = answer
    args = ("data", "skyrimse", name, "", False, "", ROWS, True, {})
    if answer is False:
        with pytest.raises(OperationCancelled):
            setup.panel._confirm_profile_overwrite(setup.context, "vortex_profile", args)
        return
    result = setup.panel._confirm_profile_overwrite(setup.context, "vortex_profile", args)
    assert setup.context.confirm.called == (answer is True)
    assert bool(result[-1].get("mvtb_overwrite_profile")) == (answer is True)
