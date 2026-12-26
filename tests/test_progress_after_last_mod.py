# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The operations after the last mod are shown, numbered and can be cancelled."""
from __future__ import annotations

import json
import queue
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_mcp_server import GAME, STAND_IN, make_mo2

from mo2_vortex_bridge import collection_gui, transfer_gui, vortex_database, vortex_direct
from mo2_vortex_bridge.localization import configure_localization
from mo2_vortex_bridge.progress_steps import FINISH_STEPS
from mo2_vortex_bridge.selection import DEFAULT_SELECTION

LANGUAGES = Path(__file__).resolve().parents[1] / "languages"


def _run(tmp_path: Path, monkeypatch, cancel_at: str | None = None, **selection):
    """Run the worker of the window from MO2 into Vortex; return its messages and both databases."""
    leveldb = types.ModuleType("plyvel_next")
    exec(STAND_IN, vars(leveldb))
    monkeypatch.setitem(sys.modules, "plyvel_next", leveldb)
    source = make_mo2(tmp_path / "source", "Src")
    vortex, game = tmp_path / "vortex", tmp_path / "game"
    vortex.mkdir()
    game.mkdir()
    database = leveldb.DB(str(vortex / "state.v2"), create_if_missing=True)
    for key, value in {
        f"settings###gameMode###discovered###{GAME}###path": str(game),
        "settings###interface###profilesVisible": True,
        "persistent###profiles###first###id": "first",
        "persistent###profiles###first###gameId": GAME,
        "persistent###profiles###first###name": "First",
    }.items():
        database.put(key.encode(), json.dumps(value).encode())
    before = dict(database.rows)
    for module in (transfer_gui, vortex_direct):
        monkeypatch.setattr(module, "ensure_mod_managers_closed", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(vortex_direct, "discover_vortex_executable", lambda *_args: tmp_path / "app" / "Vortex.exe")
    monkeypatch.setattr("mo2_vortex_bridge.backup_manager.default_backup_directory", lambda: tmp_path / "backups")
    monkeypatch.setattr(transfer_gui, "user_root_mod_list_root", lambda *_args, **_kwargs: tmp_path)
    cancel, messages = threading.Event(), []

    class Messages(queue.Queue):
        def put(self, item, *_args, **_kwargs):
            messages.append(item)
            if item[0] == "transfer_progress" and item[5].get("phase") == cancel_at:
                cancel.set()
            for part in item[1:]:  # nobody can close a notice here
                if isinstance(part, threading.Event):
                    part.set()

    dialog = SimpleNamespace(messages=Messages(), project_root=tmp_path, _t=lambda key, **_values: key,
                             parent_app=SimpleNamespace(_take_deferred_scan_logs=lambda: []))
    transfer_gui.ProfileTransferDialog._transfer_worker(dialog, {
        "cancel_event": cancel, "source_manager": "MO2", "target_manager": "Vortex", "source_path": source,
        "target_path": vortex, "source_profile": "Src", "target_profile": "Imported", "game_domain": GAME,
        "vortex_game_id": GAME, "vortex_executable": tmp_path / "app" / "Vortex.exe", "direct_vortex": True,
        "vortex_write_method": "direct_db", "downloads_dir": source / "downloads",
        "transfer_selection": {**DEFAULT_SELECTION, "mod_files": True, "mod_rules": True, "fomod": True,
                               "archive": True, **selection},
        "order_rule_storage": "global", "auto_root_injector": False, "backup_before_transfer": False,
    })
    return messages, before, leveldb.DB(str(vortex / "state.v2")).rows


def _shown(messages) -> list[tuple]:
    return [(item[5]["phase"], item[5]["position"], item[1]) for item in messages
            if item[0] == "transfer_progress" and item[5]["phase"] != "rollback"]


def test_every_operation_after_the_last_mod_is_shown_with_its_own_number(tmp_path: Path, monkeypatch):
    messages, before, after = _run(tmp_path, monkeypatch)
    assert "transfer_complete" in {item[0] for item in messages}, [item for item in messages if item[0] == "transfer_error"]
    assert len(after) > len(before)
    shown = _shown(messages)
    steps = list(dict.fromkeys(phase for phase, _position, _percent in shown if phase != "complete"))
    start = steps.index("transfer")
    assert tuple(steps[start + 1:start + 1 + len(FINISH_STEPS)]) == FINISH_STEPS
    assert steps[start + 1 + len(FINISH_STEPS):] == ["profile_data", "manifest"]
    for number, step in enumerate(steps, start=1):
        assert {position[0] for phase, position, _percent in shown if phase == step} == {number}
    percents = [percent for _phase, _position, percent in shown]
    assert percents == sorted(percents)


def test_unselected_operations_are_not_shown(tmp_path: Path, monkeypatch):
    messages, _before, _after = _run(
        tmp_path, monkeypatch, archive=False, fomod=False, mod_rules=False)
    assert "transfer_complete" in {item[0] for item in messages}, [item for item in messages if item[0] == "transfer_error"]
    phases = {phase for phase, _position, _percent in _shown(messages)}
    assert phases & set(FINISH_STEPS) == {"mod_rules", "file_commit", "database"}


@pytest.mark.parametrize("step", FINISH_STEPS)
def test_cancelling_there_leaves_vortex_as_it_was(tmp_path: Path, monkeypatch, step: str):
    messages, before, after = _run(tmp_path, monkeypatch, cancel_at=step)
    assert "transfer_cancelled" in {item[0] for item in messages}, [item for item in messages if item[0] == "transfer_error"]
    assert after == before
    vortex = tmp_path / "vortex"
    assert [path for path in vortex.rglob("*") if path.name == "shared.txt" or ".mvtb-stage" in path.name] == []


def test_plan_puts_them_after_an_archive_installation_and_only_into_vortex():
    steps = transfer_gui._profile_transfer_steps(
        source_manager="MO2", target_manager="Vortex", selection={"mod_files": True},
        archive_file_installer=True, manifest_enabled=True)
    assert steps.index("metadata_apply") < steps.index("archive_check")
    to_mo2 = transfer_gui._profile_transfer_steps(
        source_manager="Vortex", target_manager="MO2", selection={}, archive_file_installer=False,
        manifest_enabled=False)
    assert not set(to_mo2) & set(FINISH_STEPS)


@pytest.mark.parametrize("language", sorted(path.stem for path in LANGUAGES.glob("*.json")))
def test_captions_exist_in_every_language(language: str):
    texts = json.loads((LANGUAGES / f"{language}.json").read_text(encoding="utf-8"))
    configure_localization({language: texts}, language)
    try:
        for step in FINISH_STEPS:
            info = {"phase": step, "current": 3, "total": 9, "position": (5, 12)}
            caption = transfer_gui._format_profile_transfer_progress_counter(info, texts["translations"].get)
            assert caption.startswith("5/12 ") and ("3/9" in caption) == (step not in {"mod_rules", "database"})
            _percent, collection = collection_gui._collection_progress_event(
                "collection-import", {"phase_index": 4, "last_percent": 0}, 0, 0, "", step)
            assert collection.startswith("1/") and len(collection.split(" ", 1)[1]) > 3
    finally:
        configure_localization()
