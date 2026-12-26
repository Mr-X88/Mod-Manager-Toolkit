# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""A mod installed several times with the same FOMOD choice: reuse one, copy no files."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from mo2_vortex_bridge import vortex_direct
from mo2_vortex_bridge.fomod_matching import choose_equal_variant
from test_fomod_install_check import _choice, _transfer

FIRST, SECOND = "Mod-1", "Mod-1+variant.1"


def test_variant_order():
    profiles = {"target": {"b"}, "other": {"a"}, "third": {"a"}}
    assert choose_equal_variant(["a", "b", "c"], profiles, "target") == "b"
    assert choose_equal_variant(["a", "b", "c"], profiles, None) == "a"
    assert choose_equal_variant(["long name", "name"], {}, None) == "name"


def _to_vortex(tmp_path: Path, choices: dict[str, dict], active: str, **options):
    record = {
        "id": "ref", "name": "Mod", "version": "1.0", "archive": {"fileName": "mod.zip"},
        "identifiers": {"nexusModId": 1, "nexusFileId": 2},
        "extensions": {"mo2": {"sourceFolderName": "Mod"}},
        "fomod": {"installerType": "fomod", "selectionState": "known", "selections": [
            {"stepName": "Body", "groupName": "Type", "selectedPlugins": ["3BA"]}]},
    }
    source = tmp_path / "MO2" / "mods" / "Mod"
    source.mkdir(parents=True)
    (source / "file.txt").write_text("from MO2", encoding="utf-8")
    staging = tmp_path / "staging"
    for key in choices:
        (staging / key).mkdir(parents=True)
        (staging / key / "file.txt").write_text("from Vortex", encoding="utf-8")
    state = {"settings": {}, "persistent": {
        "mods": {"skyrimse": {key: {
            "id": key, "state": "installed", "installationPath": key, "attributes": {
                "name": key, "customFileName": "Mod", "version": "1.0", "modId": 1, "fileId": 2,
                "installerChoices": choice}} for key, choice in choices.items()}},
        "profiles": {"old": {"id": "old", "name": "Old", "gameId": "skyrimse",
                             "modState": {key: {"enabled": key == active} for key in choices}}}}}
    _patch, report, folders, new_mods = vortex_direct._prepare_mod_entries(
        manifest={
            "source": {"manager": "mo2"}, "game": {"domain": "skyrimse"}, "mods": [record],
            "profiles": [{"name": "Main", "mods": [{"modRef": "ref", "enabled": True, "priority": 0}]}],
            "extensions": {"transferSelection": {"profile_membership": True}}},
        source_root=tmp_path / "MO2", target_state=state, game_id="skyrimse", staging_root=staging,
        target_profile_name="Imported", use_hardlinks=False, logger=logging.getLogger("test.equal-variants"),
        include_mod_rules=False, include_mod_files=True, defer_profile_activation=True,
        target_user_data_root=tmp_path, matching_rows=[["name", "version"]], **options)
    assert all((staging / key / "file.txt").read_text(encoding="utf-8") == "from Vortex" for key in choices)
    return report, folders, new_mods


@pytest.mark.parametrize("active", [FIRST, SECOND])
def test_to_vortex_reuses_the_active_variant_without_copying_files(tmp_path: Path, active: str):
    report, folders, new_mods = _to_vortex(tmp_path, {FIRST: _choice("3BA"), SECOND: _choice("3BA")}, active)
    assert list(new_mods) == [active] and folders == []
    assert report["modsInProfile"] == 1 and report["modsReused"] == 1
    assert report["filesCopied"] == report["modsSkippedAmbiguousMatching"] == 0


def test_to_vortex_prefers_the_right_choice_over_the_active_variant(tmp_path: Path):
    _report, folders, new_mods = _to_vortex(tmp_path, {FIRST: _choice("BHUNP"), SECOND: _choice("3BA")}, FIRST)
    assert list(new_mods) == [SECOND] and folders == []


def test_to_vortex_stays_ambiguous_without_fomod_matching(tmp_path: Path):
    report, _folders, new_mods = _to_vortex(
        tmp_path, {FIRST: _choice("3BA"), SECOND: _choice("3BA")}, FIRST, fomod_version_matching=False)
    assert not new_mods and report["modsSkippedAmbiguousMatching"] == 1


def test_to_mo2_reuses_the_active_mod_without_copying_files(tmp_path: Path, monkeypatch):
    import shutil
    import test_mcp_server

    original = test_mcp_server.make_mo2

    def make_mo2(root: Path, profile: str, mods: tuple[str, ...]):
        original(root, profile, mods)
        (root / "profiles" / profile / "modlist.txt").write_text("+correct (second)\n-correct\n", encoding="utf-8")
        return root

    monkeypatch.setattr(test_mcp_server, "make_mo2", make_mo2)

    def add_second(target: Path) -> None:
        shutil.copytree(target / "mods" / "correct", target / "mods" / "correct (second)")

    _transfer(tmp_path, monkeypatch, prepare=add_second, expected=("+wrong", "+correct (second)"), mod_files=True)
    mods = tmp_path / "target" / "mods"
    assert sorted(folder.name for folder in mods.iterdir() if folder.name.startswith("correct")) == [
        "correct", "correct (second)"]
    mod_list = (tmp_path / "target" / "profiles" / "Imported" / "modlist.txt").read_text(encoding="utf-8")
    assert "+correct\n" not in mod_list.replace("\r", "")
