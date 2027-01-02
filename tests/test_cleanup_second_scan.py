# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""A second scan must not offer what the first removal has already deleted."""
from __future__ import annotations

import json
import logging
import queue
import shutil
import sys
import types
from pathlib import Path

import pytest

from mo2_vortex_bridge import cleanup, cleanup_not_installed, gui, vortex_direct, vortex_leveldb
from mo2_vortex_bridge.cleanup_category_and_folder import (
    FOLDER_PLAN, build_category_and_folder_plan, execute_category_and_folder_plan,
)
from mo2_vortex_bridge.gui import VortexTransferApp
from test_mcp_server import STAND_IN

GAME = "skyrimse"


@pytest.fixture(autouse=True)
def removed(monkeypatch):
    """Delete for real, but without the Recycle Bin; ``stop_after`` cancels like the user would."""
    state = types.SimpleNamespace(stop_after=None, last_first=False)

    def recycle(selected, **_kwargs):
        selected = sorted((Path(value) for value in selected), reverse=state.last_first)
        done = selected if state.stop_after is None else selected[:state.stop_after]
        for path in done:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        names = [str(path) for path in done]
        if len(done) < len(selected):
            raise cleanup.CleanupOperationAborted(
                "cancelled", succeeded_paths=names, failed_paths=[str(path) for path in selected[len(done):]])
        return cleanup.CleanupRecycleOutcome(names)

    monkeypatch.setattr(vortex_direct, "ensure_mod_managers_closed", lambda **_kwargs: None)
    monkeypatch.setattr(cleanup, "_send_to_recycle_bin", recycle)
    monkeypatch.setattr(cleanup_not_installed, "discover_mo2_instances", lambda *_args: [])
    monkeypatch.setattr(cleanup_not_installed, "discover_vortex_instances", lambda *_args: [])
    leveldb = types.ModuleType("plyvel_next")
    exec(STAND_IN, vars(leveldb))
    monkeypatch.setitem(sys.modules, "plyvel_next", leveldb)
    return state


def _file(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _mo2(tmp_path: Path) -> Path:
    root = tmp_path / "MO2"
    for name in ("On", "Off"):
        _file(root / "mods" / name / "a.esp")
        _file(root / "mods" / name / "meta.ini", f"[General]\ninstallationFile={name}.7z\n".encode())
        _file(root / "downloads" / f"{name}.7z")
    _file(root / "downloads/Unused.7z")
    _file(root / "overwrite/log.txt")
    _file(root / "profiles/P/modlist.txt", b"+On\r\n-Off\r\n-Gone\r\n")
    _file(root / "ModOrganizer.ini", b"[General]\r\ngameName=Skyrim Special Edition\r\nselected_profile=P\r\n")
    return root


def _vortex(tmp_path: Path) -> tuple[Path, types.SimpleNamespace]:
    root = tmp_path / "Vortex"
    downloads, game = tmp_path / "Downloads", tmp_path / "Game"
    game.mkdir()
    rows = {
        "settings###downloads###path": str(downloads),
        f"settings###gameMode###discovered###{GAME}###path": str(game),
        "settings###gameMode###discovered###fallout4###path": str(tmp_path / "F4"),
        f"settings###mods###installPath###{GAME}": "{USERDATA}\\{game}\\mods",
        f"settings###profiles###lastActiveProfile###{GAME}": "P",
        "settings###profiles###activeProfileId": "P",
        "persistent###profiles###F###id": "F", "persistent###profiles###F###gameId": "fallout4",
        "persistent###profiles###P###id": "P", "persistent###profiles###P###gameId": GAME,
        "persistent###profiles###P###name": "Main",
        "persistent###profiles###P###modState###On###enabled": True,
    }
    for index, name in enumerate(("On", "Off", "Off2", "Gone", "Unused")):
        rows[f"persistent###downloads###files###d{index}###localPath"] = f"{name}.7z"
        rows[f"persistent###downloads###files###d{index}###game"] = [GAME]
        _file(downloads / GAME / f"{name}.7z")
        if name != "Unused":
            rows[f"persistent###mods###{GAME}###{name}###id"] = name
            rows[f"persistent###mods###{GAME}###{name}###archiveId"] = f"d{index}"
        if name not in ("Unused", "Gone"):
            _file(root / GAME / "mods" / name / "a.esp")
    _file(root / GAME / "profiles/P/plugins.txt")
    _file(root / GAME / "mods/__vortex_staging_folder", b"{}")
    database = sys.modules["plyvel_next"].DB(str(root / "state.v2"), create_if_missing=True)
    for key, value in rows.items():
        database.rows[key.encode()] = json.dumps(value).encode()
    database._save()
    return root, types.SimpleNamespace(
        keys=lambda: set(json.loads((root / "state.v2/MANIFEST-000001").read_text("utf-8"))))


def _plan(manager: str, root: Path, mode: str) -> dict:
    return cleanup.build_cleanup_plan(manager, root, game_id=GAME, mode=mode,
                                      forget_game=manager == "Vortex" and mode == "game_category")


def _offered(plan: dict) -> list[str]:
    return [str(item.get("name")) for item in [*plan["delete"], *plan.get("game_data_delete", [])]]


MODES = ("disabled", "all", "not_installed", "game_category")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("manager", ["MO2", "Vortex"])
def test_a_second_scan_offers_nothing(tmp_path, manager, mode):
    root = _mo2(tmp_path) if manager == "MO2" else _vortex(tmp_path)[0]
    first = _plan(manager, root, mode)
    assert _offered(first)
    cleanup.execute_cleanup_plan(first)
    second = _plan(manager, root, mode)
    assert (_offered(second), second["paths_to_trash"]) == ([], [])
    assert not gui._cleanup_has_work(second)
    if mode == "game_category":
        assert second["warnings"] == [] and second["summary"]["profile_count"] == 0


@pytest.mark.parametrize("mode", ["all", "game_category"])
def test_the_game_stays_in_vortex_with_an_empty_profile(tmp_path, mode):
    """Without a profile the game would have to be added in Vortex again."""
    root, database = _vortex(tmp_path)
    log = logging.getLogger("test")
    before = database.keys()
    cleanup.execute_cleanup_plan(_plan("Vortex", root, mode))
    state = vortex_leveldb.load_vortex_leveldb_state(root, log)
    profiles, settings = state["persistent"]["profiles"], state["settings"]
    [(key, profile)] = [item for item in profiles.items() if item[1].get("gameId") == GAME]
    assert (profile["id"], profile["name"]) == (key, "Default") and key != "P" and "F" in profiles
    assert settings["profiles"] == {"lastActiveProfile": {GAME: key}}, "Vortex activates the profile itself"
    assert settings["gameMode"]["discovered"][GAME]
    downloads = {row for row in before if "###downloads###" in row}
    assert downloads and downloads <= database.keys()
    assert [game["id"] for game in cleanup.list_cleanup_games("Vortex", root)] == ["fallout4", GAME]
    # A run on the cleaned game changes nothing and does not add a second profile.
    rows = database.keys()
    cleanup.execute_cleanup_plan(_plan("Vortex", root, mode))
    assert database.keys() == rows


def test_a_used_default_profile_is_offered(tmp_path):
    root, _database = _vortex(tmp_path)
    cleanup.execute_cleanup_plan(_plan("Vortex", root, "game_category"))
    _file(root / GAME / "profiles/x/plugins.txt")
    plan = _plan("Vortex", root, "game_category")
    assert gui._cleanup_has_work(plan) and plan["summary"]["profile_count"] == 1
    cleanup.execute_cleanup_plan(plan)
    assert not (root / GAME).exists() and not gui._cleanup_has_work(_plan("Vortex", root, "game_category"))


def test_an_instance_without_mods_and_profiles_can_be_scanned(tmp_path):
    root, _database = _vortex(tmp_path)
    log = logging.getLogger("test")
    vortex_leveldb.write_vortex_leveldb_cleanup(root, {}, ["persistent###mods", "persistent###profiles"], log)
    state = vortex_leveldb.load_vortex_leveldb_discovery_state(root, log, use_cache=False)
    assert state["persistent"] == {"mods": {}, "profiles": {}} and state["settings"]["downloads"]["path"]
    vortex_leveldb.write_vortex_leveldb_cleanup(root, {}, ["settings"], log)
    with pytest.raises(vortex_leveldb.VortexLevelDBError, match="no readable persistent"):
        vortex_leveldb.load_vortex_leveldb_discovery_state(root, log, use_cache=False)


def test_new_files_after_the_removal_are_offered_again(tmp_path):
    root = _mo2(tmp_path)
    cleanup.execute_cleanup_plan(_plan("MO2", root, "game_category"))
    empty = _plan("MO2", root, "game_category")
    _file(root / "mods/New/a.esp")
    with pytest.raises(RuntimeError, match="changed after the preview"):
        cleanup.execute_cleanup_plan(empty)
    plan = _plan("MO2", root, "game_category")
    assert [Path(path).name for path in plan["paths_to_trash"]] == ["mods"]
    cleanup.execute_cleanup_plan(plan)
    assert not list((root / "mods").iterdir())


@pytest.mark.parametrize("change", ["entry", "file", "profile", "setting"])
def test_only_the_untouched_empty_profile_is_skipped(tmp_path, change):
    root = _mo2(tmp_path)
    cleanup.execute_cleanup_plan(_plan("MO2", root, "game_category"))
    if change == "entry":
        _file(root / "profiles/Default/modlist.txt", b"+Mod\r\n")
    elif change == "file":
        _file(root / "profiles/Default/saves/a.ess")
    elif change == "profile":
        _file(root / "profiles/Other/modlist.txt", b"")
    else:
        _file(root / "ModOrganizer.ini", b"[General]\r\ngameName=Skyrim Special Edition\r\nselected_profile=P\r\n")
    assert [Path(path).name for path in _plan("MO2", root, "game_category")["paths_to_trash"]] == ["profiles"]


def test_game_folder_and_combined_removal_offer_nothing_the_second_time(tmp_path):
    game = tmp_path / "Game"
    for name in ("SkyrimSE.exe", "Data/Skyrim.esm", "Data/mod.esp", "Data/SKSE/Plugins/a.dll", "enb/a.fx"):
        _file(game / name)
    rules = tmp_path / "protect.txt"
    rules.write_text("[skyrimse|steam]\nrequire=SkyrimSE.exe\nkeep=SkyrimSE.exe\nkeep=Data/Skyrim.esm\n", encoding="utf-8")
    root = _mo2(tmp_path)
    with (root / "ModOrganizer.ini").open("ab") as stream:
        stream.write(b"gamePath=@ByteArray(" + str(game).replace("\\", "\\\\").encode() + b")\r\n")
    execute_category_and_folder_plan(build_category_and_folder_plan("MO2", root, GAME, rules))
    plan = build_category_and_folder_plan("MO2", root, GAME, rules)
    assert _offered(plan) == [] and plan[FOLDER_PLAN]["paths_to_trash"] == [] and not gui._cleanup_has_work(plan)

    _file(game / "late.dll")
    plan = build_category_and_folder_plan("MO2", root, GAME, rules)
    assert gui._cleanup_has_work(plan), "the game folder alone can still be cleaned"
    execute_category_and_folder_plan(plan)
    alone = cleanup.build_cleanup_plan("GameFolder", game, game_folder=game, rules_file=rules)
    assert alone["paths_to_trash"] == [] and not (game / "late.dll").exists()
    assert (root / "profiles/Default/modlist.txt").is_file()


@pytest.mark.parametrize("last_first", [False, True])
@pytest.mark.parametrize("stop_after", [0, 1])
@pytest.mark.parametrize("mode", ["disabled", "not_installed"])
def test_a_cancelled_vortex_removal_keeps_the_profiles_and_other_mods(tmp_path, removed, mode, stop_after, last_first):
    root, database = _vortex(tmp_path)
    before, plan = database.keys(), _plan("Vortex", root, mode)
    assert stop_after < len(plan["paths_to_trash"])
    removed.stop_after, removed.last_first = stop_after, last_first
    with pytest.raises(cleanup.CleanupOperationAborted):
        cleanup.execute_cleanup_plan(plan)
    lost = before - database.keys()
    assert not [key for key in lost if "profiles###" in key]
    assert not [key for key in lost if key.startswith(f"persistent###mods###{GAME}###On")]
    # What is left is offered again and can be finished; nothing else is.
    removed.stop_after = None
    rest = _plan("Vortex", root, mode)
    assert all(Path(path).exists() for path in rest["paths_to_trash"])
    cleanup.execute_cleanup_plan(rest)
    assert _offered(_plan("Vortex", root, mode)) == []
    assert any(key.startswith("persistent###profiles###P###") for key in database.keys())


def _app(*messages) -> types.SimpleNamespace:
    calls: list[str] = []

    class Variable:
        value = ""

        def set(self, value):
            self.value = value

    app = types.SimpleNamespace(
        messages=queue.Queue(), calls=calls, cleanup_status_var=Variable(), cleanup_log_text=None,
        cleanup_plan={"old": True}, _t=lambda key, **_values: key, after=lambda *_args: None, _drain_messages=None,
        _set_cleanup_progress=lambda phase, *_args, **_kwargs: calls.append(phase),
        _append_category_log=lambda *_args: None, _clear_cleanup_preview=lambda: calls.append("clear"))
    for message in messages:
        app.messages.put(message)
    return app


@pytest.mark.parametrize("message, cleared", [
    (("cleanup_cancelled", "text", True), True), (("cleanup_cancelled", "text", False), False),
    (("cleanup_error", "text", True), True), (("cleanup_error", "text"), False)])
def test_an_outdated_preview_is_cleared_after_a_stopped_run(monkeypatch, message, cleared):
    monkeypatch.setattr(gui, "messagebox", types.SimpleNamespace(
        showwarning=lambda *_args: None, showerror=lambda *_args: None))
    monkeypatch.setattr(gui, "close_manager_from_guard_error", lambda *_args, **_kwargs: (False, False))
    app = _app(message)
    VortexTransferApp._drain_messages(app)
    assert app.calls == (["clear", "failed"] if cleared else ["failed"])


def test_the_deleted_entries_are_gone_before_the_final_message(monkeypatch):
    app = _app(("cleanup_done", {"mo2_mod_folders_removed": 1}, {"manager": "MO2", "mo2_game_category": True}))
    monkeypatch.setattr(gui, "messagebox", types.SimpleNamespace(showinfo=lambda *_args: app.calls.append("message")))
    VortexTransferApp._drain_messages(app)
    assert app.calls[:3] == ["clear", "complete", "message"]


@pytest.mark.parametrize("plan, expected", [
    (None, False), ({"manager": "MO2", "mo2_game_category": True, "summary": {"delete_count": 0, "path_count": 0}}, False),
    ({"manager": "Vortex", "vortex_forget_game": True}, False),
    ({"manager": "Vortex", "vortex_forget_game": True, "vortex_forget_game_delete_prefixes": ["a"]}, True),
    ({"manager": "Vortex", "mode": "all", "vortex_full_reset_profile_prefixes": ["a"]}, True),
    ({"manager": "Vortex", "mode": "disabled", "vortex_full_reset_profile_prefixes": ["a"]}, False),
    ({"manager": "MO2", "summary": {"path_count": 1}}, True)])
def test_delete_is_only_enabled_when_something_is_left(plan, expected):
    assert gui._cleanup_has_work(plan) is expected
