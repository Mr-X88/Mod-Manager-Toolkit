# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Delete a game category and clean the registered game folder in one run."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from mo2_vortex_bridge import cleanup, vortex_direct, vortex_files, vortex_leveldb
from mo2_vortex_bridge.cleanup_category_and_folder import (
    FOLDER_PLAN, build_category_and_folder_plan, execute_category_and_folder_plan,
)
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
from mo2_vortex_bridge.gui import VortexTransferApp


@pytest.fixture(autouse=True)
def recycled(monkeypatch):
    """Do not use the real Recycle Bin; remember what would go there."""
    paths: list[Path] = []

    def recycle(selected, **_kwargs):
        paths.extend(selected)
        return cleanup.CleanupRecycleOutcome([str(path) for path in selected])

    monkeypatch.setattr(vortex_direct, "ensure_mod_managers_closed", lambda **_kwargs: None)
    monkeypatch.setattr(cleanup, "_send_to_recycle_bin", recycle)
    return paths


def _file(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _game(tmp_path: Path, name: str = "Game") -> tuple[Path, Path]:
    game = tmp_path / name
    for item in ("SkyrimSE.exe", "Data/Skyrim.esm", "Data/mod.esp", "enb/a.fx"):
        _file(game / item)
    rules = tmp_path / "protect.txt"
    rules.write_text("[skyrimse|steam]\nrequire=SkyrimSE.exe\nkeep=SkyrimSE.exe\nkeep=Data/Skyrim.esm\n"
                     "[fallout4|steam]\nrequire=Fallout4.exe\nkeep=Fallout4.exe\n", encoding="utf-8")
    return game, rules


def _mo2(root: Path, game: Path | None) -> Path:
    for item in ("mods/A/a.esp", "profiles/P/modlist.txt", "downloads/a.7z"):
        _file(root / item)
    line = "" if game is None else "gamePath=@ByteArray(" + str(game).replace("\\", "\\\\") + ")\n"
    (root / "ModOrganizer.ini").write_text(
        "[General]\ngameName=Skyrim Special Edition\nselected_profile=@ByteArray(P)\n" + line, encoding="utf-8")
    return root


def _names(paths, root: Path) -> set[str]:
    return {Path(path).relative_to(root).as_posix() for path in paths}


def test_mo2_category_and_its_game_folder_are_cleaned(tmp_path, recycled):
    game, rules = _game(tmp_path)
    root = _mo2(tmp_path / "MO2", game)
    plan = build_category_and_folder_plan("MO2", root, "skyrimse", rules)
    assert plan[FOLDER_PLAN]["root"] == str(game.resolve())
    assert (root / "mods/A/a.esp").is_file() and not recycled, "the preview changes nothing"
    phases: list[str] = []
    result = execute_category_and_folder_plan(plan, progress_callback=lambda phase, *_: phases.append(phase))
    assert _names(recycled, game) == {"Data/mod.esp", "enb"}
    assert not list((root / "mods").iterdir()) and (root / "downloads/a.7z").is_file()
    assert result["game_folder"] == str(game.resolve()) and len(result["game_folder_trashed_paths"]) == 2
    assert phases.count("complete") == phases.count("revalidating") == 1 and phases[-1] == "complete"


@pytest.mark.parametrize("case, message", [
    ("none", "No existing game folder"), ("other game", "belongs to"), ("instance inside", "inside the game folder")])
def test_unsuitable_game_folders_are_refused_before_anything_is_deleted(tmp_path, recycled, case, message):
    game, rules = _game(tmp_path)
    if case == "other game":
        (game / "SkyrimSE.exe").rename(game / "Fallout4.exe")
    root = _mo2(game / "MO2" if case == "instance inside" else tmp_path / "MO2", None if case == "none" else game)
    with pytest.raises(ValueError, match=message):
        build_category_and_folder_plan("MO2", root, "skyrimse", rules)
    assert (root / "mods/A/a.esp").is_file() and not recycled


def test_a_changed_game_folder_stops_the_run_before_the_category(tmp_path, recycled):
    game, rules = _game(tmp_path)
    root = _mo2(tmp_path / "MO2", game)
    plan = build_category_and_folder_plan("MO2", root, "skyrimse", rules)
    _file(game / "new.dll")
    with pytest.raises(RuntimeError, match="Nothing was deleted"):
        execute_category_and_folder_plan(plan)
    assert (root / "mods/A/a.esp").is_file() and not recycled


def test_new_files_during_the_run_are_kept_and_the_message_names_the_state(tmp_path, recycled, monkeypatch):
    game, rules = _game(tmp_path)
    root = _mo2(tmp_path / "MO2", game)
    plan = build_category_and_folder_plan("MO2", root, "skyrimse", rules)
    prepare = cleanup._prepare_empty_mo2_instance
    monkeypatch.setattr(cleanup, "_prepare_empty_mo2_instance",
                        lambda *args: (_file(game / "new.dll"), prepare(*args))[1])
    with pytest.raises(RuntimeError, match="new.dll") as caught:
        execute_category_and_folder_plan(plan)
    assert not recycled and not (root / "mods/A").exists()
    app = SimpleNamespace(_t=lambda key, **values: key)
    text = VortexTransferApp._cleanup_failure_text(app, caught.value)
    assert text.startswith("cleanup_category_and_folder_partial") and "new.dll" in text
    assert VortexTransferApp._cleanup_failure_text(app, ValueError("other")) == "other"


@pytest.mark.parametrize("manifest", [True, False])
def test_vortex_links_go_first_and_replaced_game_files_survive(tmp_path, recycled, monkeypatch, manifest):
    game, rules = _game(tmp_path)
    user_data = tmp_path / "Vortex"
    staging = user_data / "skyrimse" / "mods"
    (user_data / "state.v2").mkdir(parents=True)
    deployed = ["Skyrim.esm", "mod.esp", "SKSE/Plugins/a.dll"]
    (game / "Data/Skyrim.esm").rename(game / "Data/Skyrim.esm.vortex_backup")
    (game / "Data/Skyrim.esm.vortex_backup").write_bytes(b"original")
    (game / "Data/mod.esp").unlink()
    for name in deployed:
        _file(staging / "A" / name, b"mod")
        (game / "Data" / name).parent.mkdir(parents=True, exist_ok=True)
        os.link(staging / "A" / name, game / "Data" / name)
    if manifest:
        _file(game / "Data/vortex.deployment.json", json.dumps(
            {"files": [{"source": "A", "relPath": name} for name in deployed]}).encode())
    state = {"persistent": {"mods": {"skyrimse": {"A": {"id": "A"}}},
                            "profiles": {"P": {"id": "P", "gameId": "skyrimse"}}},
             "settings": {"gameMode": {"discovered": {"skyrimse": {"path": str(game)}}},
                          "downloads": {"path": str(tmp_path / "Downloads")}}}
    monkeypatch.setattr(vortex_files, "resolve_vortex_user_data_folder", lambda *_args: user_data)
    monkeypatch.setattr(vortex_leveldb, "load_vortex_cleanup_state", lambda *_args: state)
    monkeypatch.setattr(vortex_direct, "_resolve_staging_folder", lambda *_args: staging)
    monkeypatch.setattr(cleanup, "_apply_cleanup_metadata", lambda *_args, **_kwargs: (1, 1))

    plan = build_category_and_folder_plan("Vortex", user_data, "skyrimse", rules)
    execute_category_and_folder_plan(plan)

    assert not (user_data / "skyrimse").exists()
    if manifest:
        assert (game / "Data/Skyrim.esm").read_bytes() == b"original"
        assert not (game / "Data/mod.esp").exists()
        assert _names(recycled, game) == {"enb", "Data/SKSE"}, "only the empty folder is left of the deployed plugin"
    else:
        assert (game / "Data/Skyrim.esm.vortex_backup").read_bytes() == b"original"
        assert _names(recycled, game) == {"enb", "Data/SKSE", "Data/mod.esp"}


def _vortex(tmp_path: Path, monkeypatch, game: Path, deployed: list[str]) -> tuple[Path, Path]:
    user_data = tmp_path / "Vortex"
    staging = user_data / "skyrimse" / "mods"
    (user_data / "state.v2").mkdir(parents=True)
    for name in deployed:
        _file(staging / "A" / name, name.encode())
        (game / "Data" / name).parent.mkdir(parents=True, exist_ok=True)
        os.link(staging / "A" / name, game / "Data" / name)
    _file(game / "Data/vortex.deployment.json", json.dumps(
        {"files": [{"source": "A", "relPath": name} for name in deployed]}).encode())
    state = {"persistent": {"mods": {"skyrimse": {"A": {"id": "A"}}},
                            "profiles": {"P": {"id": "P", "gameId": "skyrimse"}}},
             "settings": {"gameMode": {"discovered": {"skyrimse": {"path": str(game)}}},
                          "downloads": {"path": str(tmp_path / "Downloads")}}}
    monkeypatch.setattr(vortex_files, "resolve_vortex_user_data_folder", lambda *_args: user_data)
    monkeypatch.setattr(vortex_leveldb, "load_vortex_cleanup_state", lambda *_args: state)
    monkeypatch.setattr(vortex_direct, "_resolve_staging_folder", lambda *_args: staging)
    monkeypatch.setattr(cleanup, "_apply_cleanup_metadata", lambda *_args, **_kwargs: (1, 1))
    return user_data, staging


def test_a_folder_kept_only_for_a_file_of_a_mod_does_not_stop_the_run(tmp_path, recycled, monkeypatch):
    """The mod's BGS_Logo.bik is on the protection list, so the preview kept the folder with its marker."""
    game, rules = _game(tmp_path)
    rules.write_text(rules.read_text(encoding="utf-8").replace(
        "keep=Data/Skyrim.esm\n", "keep=Data/Skyrim.esm\nkeep=Data/Video/BGS_Logo.bik\n"), encoding="utf-8")
    user_data, _staging = _vortex(tmp_path, monkeypatch, game, ["Video/BGS_Logo.bik"])
    for folder in ("Data", "Data/Video"):
        _file(game / folder / "__folder_managed_by_vortex")
    plan = build_category_and_folder_plan("Vortex", user_data, "skyrimse", rules)
    assert not [path for path in plan[FOLDER_PLAN]["paths_to_trash"] if "Video" in path]
    execute_category_and_folder_plan(plan)
    assert _names(recycled, game) == {"enb", "Data/mod.esp", "Data/Video"}


def test_many_links_are_looked_up_once_and_a_replaced_file_survives(tmp_path, monkeypatch):
    game, _rules = _game(tmp_path)
    names = [f"meshes/{index % 7}/{index}.nif" for index in range(600)]
    user_data, staging = _vortex(tmp_path, monkeypatch, game, names)
    def preview():
        return cleanup.build_cleanup_plan("Vortex", user_data, game_id="skyrimse", mode="game_category", forget_game=True)
    plan = preview()
    build, checked = cleanup._build_vortex_deployment_purge_plan, []

    def replace_one(*args, **kwargs):
        result = build(*args, **kwargs)
        checked.append(1)
        (game / "Data" / names[300]).unlink()
        _file(game / "Data" / names[300], b"other tool")
        return result
    with monkeypatch.context() as patched:
        patched.setattr(cleanup, "_build_vortex_deployment_purge_plan", replace_one)
        with pytest.raises(RuntimeError, match="changed after the preview and was preserved"):
            cleanup.execute_cleanup_plan(plan)
    assert len(checked) == 1
    assert (game / "Data" / names[300]).read_bytes() == b"other tool"
    assert all((staging / "A" / name).is_file() for name in names), "the staged mods are untouched after a stop"

    events: list[tuple[str, int, int]] = []
    result = cleanup.execute_cleanup_plan(preview(), progress_callback=lambda *event: events.append(event))
    assert result["permanently_deleted_files"] == 600 and not (user_data / "skyrimse").exists()
    assert [path.name for path in (game / "Data/meshes").rglob("*.nif")] == ["300.nif"]
    links = [event for event in events if event[0] == "vortex_deployment_purge"]
    assert links and links[-1][1] == links[-1][2] and links == sorted(links)


class _Variable:
    def __init__(self, value=False):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def test_the_new_option_excludes_the_others_and_uses_the_category_selection():
    calls: list[str] = []
    app = SimpleNamespace(
        cleanup_mode_vars={"all": _Variable(True)}, cleanup_game_category_var=_Variable(True),
        cleanup_gamefolder_var=_Variable(True), cleanup_category_and_folder_var=_Variable(True),
        _on_cleanup_manager_changed=lambda: calls.append("manager"),
        _update_cleanup_option_visibility=lambda: None, _clear_cleanup_preview=lambda: None,
    )
    VortexTransferApp._on_cleanup_category_and_folder_changed(app)
    assert calls == ["manager"] and not app.cleanup_mode_vars["all"].get()
    assert not app.cleanup_game_category_var.get() and not app.cleanup_gamefolder_var.get()
    assert VortexTransferApp._selected_cleanup_operation(app) == ("game_category", True)
    app.cleanup_mode_vars["all"].set(True)
    VortexTransferApp._on_cleanup_mode_changed(app, "all")
    assert not app.cleanup_category_and_folder_var.get()


@pytest.mark.parametrize("target, method, expected", [
    ("mo2", "", True), ("vortex_profile", "direct_db", True), ("vortex_collection", "direct_db", True),
    ("vortex_collection", "cli_merge", False)])
def test_archive_installer_is_offered_for_native_collections(target, method, expected):
    panel = SimpleNamespace(import_target_var=_Variable(target), target_vortex_read_method_var=_Variable(method))
    assert CollectionTransferPanel._archive_installer_available(panel) is expected
