# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Delete a game category: no dangling profile references, safe retry, honest texts."""
from __future__ import annotations

import logging
import os
import shutil
import stat
from pathlib import Path

import pytest

from mo2_vortex_bridge import cleanup, vortex_direct
from mo2_vortex_bridge.localization_quality import load_language_json

LANGUAGES = sorted((Path(__file__).resolve().parents[1] / "languages").glob("*.json"))


@pytest.fixture(autouse=True)
def _managers_closed(monkeypatch):
    monkeypatch.setattr(vortex_direct, "ensure_mod_managers_closed", lambda **_kwargs: None)


def _instance(tmp_path: Path, ini: bytes = b"[General]\r\ngameName=Skyrim Special Edition\r\n"
              b"selected_profile=@ByteArray(TP_2)\r\n[Settings]\r\nlanguage=de\r\n") -> Path:
    root = tmp_path / "MO2"
    for folder in ("mods/A", "mods/B", "profiles/Default/saves", "profiles/TP_2", "overwrite", "downloads"):
        (root / folder).mkdir(parents=True)
    (root / "ModOrganizer.ini").write_bytes(ini)
    (root / "mods/A/a.esp").write_bytes(b"a")
    (root / "mods/B/b.esp").write_bytes(b"b")
    (root / "profiles/Default/modlist.txt").write_bytes(b"+A\r\n+B\r\n")
    (root / "profiles/Default/saves/old.ess").write_bytes(b"save")
    (root / "overwrite/generated.txt").write_bytes(b"generated")
    (root / "downloads/a.7z").write_bytes(b"archive")
    return root


def _delete(root: Path, **options) -> dict:
    plan = cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")
    return cleanup.execute_cleanup_plan(plan, **options)


def _assert_fresh(root: Path) -> None:
    assert list((root / "mods").iterdir()) == [] and list((root / "overwrite").iterdir()) == []
    assert [item.name for item in (root / "profiles").iterdir()] == ["Default"]
    assert sorted(item.name for item in (root / "profiles/Default").iterdir()) == ["archives.txt", "modlist.txt"]
    assert b"+" not in (root / "profiles/Default/modlist.txt").read_bytes()
    assert (root / "downloads/a.7z").read_bytes() == b"archive"


def test_mo2_selects_an_existing_empty_profile_afterwards(tmp_path: Path):
    root = _instance(tmp_path)
    before = (root / "ModOrganizer.ini").read_bytes()
    result = _delete(root)
    assert result["mo2_default_profile_prepared"] is True
    _assert_fresh(root)
    assert (root / "ModOrganizer.ini").read_bytes() == before.replace(b"TP_2", b"Default")
    assert not list(root.glob("*.tmp"))


def test_mo2_profile_is_added_when_the_ini_names_none(tmp_path: Path):
    root = _instance(tmp_path, b"[General]\r\ngameName=Skyrim Special Edition\r\n")
    _delete(root)
    assert (root / "ModOrganizer.ini").read_bytes().splitlines() == [
        b"[General]", b"selected_profile=@ByteArray(Default)", b"gameName=Skyrim Special Edition"]


def test_mo2_failure_to_prepare_the_profile_is_only_a_warning(tmp_path: Path, monkeypatch, caplog):
    root = _instance(tmp_path)

    def refuse(*_args):
        raise PermissionError("locked")
    monkeypatch.setattr(cleanup.os, "replace", refuse)
    result = _delete(root)
    assert result["verified"] and result["mo2_default_profile_prepared"] is False
    assert any(record.levelno == logging.WARNING and "Default profile" in record.getMessage() for record in caplog.records)


def test_mo2_default_overwrite_beside_mods_is_removed(tmp_path: Path):
    root = _instance(tmp_path)
    plan = cleanup.build_cleanup_plan("MO2", root, game_id="skyrimse", mode="game_category")
    assert {Path(path).name for path in plan["paths_to_trash"]} == {"mods", "profiles", "overwrite"}


@pytest.mark.parametrize("missing", ["mods", "profiles", "overwrite"])
def test_mo2_removal_can_be_repeated_after_it_stopped_halfway(tmp_path: Path, missing: str):
    root = _instance(tmp_path)
    shutil.rmtree(root / missing)
    _delete(root)
    _assert_fresh(root)
    _delete(root)  # and once more on the empty instance
    _assert_fresh(root)


def test_mo2_removal_without_any_data_folder_is_still_refused(tmp_path: Path):
    root = _instance(tmp_path)
    for name in ("mods", "profiles", "overwrite"):
        shutil.rmtree(root / name)
    with pytest.raises(ValueError, match="No MO2 mods or profiles"):
        _delete(root)


def test_read_only_files_and_folders_do_not_stop_the_removal(tmp_path: Path):
    root = _instance(tmp_path)
    os.chmod(root / "mods/B/b.esp", stat.S_IREAD)
    if os.name == "nt":
        os.chmod(root / "mods/B", stat.S_IREAD)
    _delete(root)
    _assert_fresh(root)


def test_a_file_locked_for_another_reason_still_stops(tmp_path: Path):
    path = tmp_path / "locked.txt"
    path.write_bytes(b"x")
    calls = []

    def refuse(target: Path) -> None:
        calls.append(target)
        raise PermissionError("in use")
    with pytest.raises(PermissionError):
        cleanup._remove_even_if_read_only(path, refuse)
    assert calls == [path, path] and path.exists()


def test_the_log_names_the_instance_before_anything_is_deleted(tmp_path: Path, caplog):
    root = _instance(tmp_path)
    caplog.set_level(logging.INFO)
    _delete(root)
    lines = [record.getMessage() for record in caplog.records]
    started = next(i for i, line in enumerate(lines) if line.startswith("Cleanup started: manager=MO2"))
    removed = next(i for i, line in enumerate(lines) if "filesystem removal confirmed" in line)
    assert started < removed and f"instance={root}" in lines[started]
    assert any(line.startswith("Cleanup finished:") and f"instance={root}" in line for line in lines)


@pytest.mark.parametrize("next_profile, removed", [("P1", True), ("F4", False)])
def test_vortex_removes_a_pending_change_only_to_a_deleted_profile(next_profile: str, removed: bool):
    state = {"persistent": {"mods": {"skyrimse": {}}, "profiles": {
        "P1": {"id": "P1", "gameId": "skyrimse"}, "F4": {"id": "F4", "gameId": "fallout4"}}},
        "settings": {"profiles": {"activeProfileId": "P1", "nextProfileId": next_profile}}}
    prefixes, _patch, _ids = cleanup._vortex_forget_game_database_ops(state, "skyrimse")
    assert ("settings###profiles###nextProfileId" in prefixes) is removed
    cleanup._scrub_vortex_state_snapshot(state, "skyrimse")
    assert ("nextProfileId" not in state["settings"]["profiles"]) is removed
    assert "activeProfileId" not in state["settings"]["profiles"]


@pytest.mark.parametrize("path", LANGUAGES, ids=lambda path: path.stem)
def test_messages_have_real_line_breaks_and_do_not_promise_the_recycle_bin(path: Path):
    texts = load_language_json(path)["translations"]
    english = load_language_json(path.with_name("en.json"))["translations"]
    assert not [key for key, value in texts.items() if key.startswith("cleanup_") and "\\n" in value]
    done = texts["cleanup_game_category_done_message"].split("\n")
    assert len(done) == 3 and "{paths}" in done[1]
    bins = ("Recycle Bin", "Papierkorb", "Papelera", "Corbeille", "Lixeira", "рзин", "回收站", "ごみ箱",
            "Thùng rác", "रीसायकल", "المحذوفات", "Kwandon Shara")
    assert not any(name in done[1] for name in bins)
    # The confirmation says instead that nothing can be restored from there.
    question = texts["cleanup_game_category_confirm_message"].split("\n\n")[-1]
    assert any(name in question for name in bins)
    if path.stem != "en":
        assert question != english["cleanup_game_category_confirm_message"].split("\n\n")[-1]
