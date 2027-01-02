# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The Delete & Clean options keep what other mods and other instances still need."""
from __future__ import annotations

import json
import os
import shutil
import sys
import types
from pathlib import Path

import pytest

from mo2_vortex_bridge import cleanup, cleanup_not_installed as module, mo2_instance, vortex_direct
from test_mcp_server import STAND_IN

GAME = "skyrimse"


@pytest.fixture(autouse=True)
def found(tmp_path, monkeypatch):
    """Delete for real without the Recycle Bin and only find the instances of the test."""
    state = types.SimpleNamespace(mo2=[], vortex=[], closed=[])

    def recycle(selected, **_kwargs):
        for path in map(Path, selected):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        return cleanup.CleanupRecycleOutcome([str(path) for path in selected])

    for name in ("APPDATA", "LOCALAPPDATA", "PROGRAMDATA"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name))
    monkeypatch.setattr(cleanup, "_send_to_recycle_bin", recycle)
    monkeypatch.setattr(vortex_direct, "ensure_mod_managers_closed", lambda **values: state.closed.append(values))
    monkeypatch.setattr(module, "discover_mo2_instances", lambda *_args: state.mo2)
    monkeypatch.setattr(module, "_vortex_containers", lambda: [])
    state.real_discovery = module.discover_vortex_instances
    monkeypatch.setattr(module, "discover_vortex_instances", lambda *_args: state.vortex)
    leveldb = types.ModuleType("plyvel_next")
    exec(STAND_IN, vars(leveldb))
    monkeypatch.setitem(sys.modules, "plyvel_next", leveldb)
    return state


def _file(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _mo2(root: Path, downloads: Path, mods: dict[str, str], modlist: str = "") -> Path:
    for name, meta in mods.items():
        _file(root / "mods" / name / "meta.ini", meta.encode())
    (root / "mods").mkdir(parents=True, exist_ok=True)
    downloads.mkdir(parents=True, exist_ok=True)
    _file(root / "profiles/P/modlist.txt", modlist.encode())
    _file(root / "ModOrganizer.ini", (
        "[General]\r\ngameName=Skyrim Special Edition\r\nselected_profile=P\r\n[Settings]\r\n"
        f"download_directory={downloads.as_posix()}\r\n").encode())
    return root


def _vortex(root: Path, downloads: Path, mods: dict[str, dict], rows: dict[str, dict], game: str = GAME) -> Path:
    data = {"settings###downloads###path": str(downloads),
            f"settings###mods###installPath###{game}": "{USERDATA}\\{game}\\mods"}
    for name, row in rows.items():
        for key, value in {"game": [game], "state": "finished", **row}.items():
            data[f"persistent###downloads###files###{name}###{key}"] = value
    for name, record in mods.items():
        record = dict(record)
        if record.pop("installed", True):
            _file(root / game / "mods" / name / "a.esp")
        for key, value in {"id": name, **record}.items():
            data[f"persistent###mods###{game}###{name}###{key}"] = value
    database = sys.modules["plyvel_next"].DB(str(root / "state.v2"), create_if_missing=True)
    for key, value in data.items():
        database.rows[key.encode()] = json.dumps(value).encode()
    database._save()
    return root


def _rows(root: Path) -> set[str]:
    return set(json.loads((root / "state.v2/MANIFEST-000001").read_text("utf-8")))


def _plan(manager: str, root: Path, mode: str = "not_installed") -> dict:
    return cleanup.build_cleanup_plan(manager, root, game_id=GAME, mode=mode)


def _names(plan: dict) -> set[str]:
    return {Path(path).name for path in plan["paths_to_trash"]}


def _archives(folder: Path, *names: str) -> None:
    for name in names:
        _file(folder / name)


@pytest.mark.parametrize("selected", ["MO2", "Vortex"])
def test_an_archive_stays_while_any_instance_with_this_folder_has_its_mod(tmp_path, found, selected):
    downloads = tmp_path / "Downloads"
    folder = downloads / GAME
    _archives(folder, "InMo2.7z", "Disabled.7z", "InOne.zip", "InTwo.rar", "Free.7z", "Gone.7z")
    _file(folder / "Free.7z.meta")
    _file(folder / "notes.txt")
    _file(folder / "nested/Other.7z")
    mo2 = _mo2(tmp_path / "MO2", folder, {"A": "[General]\ninstallationFile=InMo2.7z\n",
                                          "B": "[General]\ninstallationFile=Disabled.7z\n"}, "+A\n-B\n-Stale\n")
    one = _vortex(tmp_path / "Instance1", downloads, {"m1": {"archiveId": "d1"}, "Gone": {"archiveId": "g", "installed": False}},
                  {"d1": {"localPath": "InOne.zip"}, "g": {"localPath": "Gone.7z"}, "f": {"localPath": "Free.7z"}})
    two = _vortex(tmp_path / "Instance2", downloads, {"m2": {"archiveId": "d2"}},
                  {"d2": {"localPath": "InTwo.rar"}, "f": {"localPath": "Free.7z"}})
    found.mo2, found.vortex = [mo2], [one, two]
    root = mo2 if selected == "MO2" else one
    untouched = {path: _rows(path) for path in (one, two) if path != root}
    files = {path: sorted((item.name, item.stat().st_mtime_ns) for item in (path / "state.v2").iterdir()) for path in untouched}

    plan = _plan(selected, root)
    assert _names(plan) == {"Free.7z", "Free.7z.meta", "Gone.7z"}
    assert len(plan["checked_instances"]) == 3 and plan["other_instances"] == []
    result = cleanup.execute_cleanup_plan(plan)
    assert (result["archives_removed"], result["mod_records"]) == (2, 1)
    assert found.closed[-1]["manager_names"] == ("MO2", "Vortex")
    assert sorted(path.name for path in folder.iterdir()) == [
        "Disabled.7z", "InMo2.7z", "InOne.zip", "InTwo.rar", "nested", "notes.txt"]
    assert {path: _rows(path) for path in untouched} == untouched
    assert {path: sorted((item.name, item.stat().st_mtime_ns) for item in (path / "state.v2").iterdir())
            for path in untouched} == files, "other instances are only read"
    if selected == "MO2":
        assert (mo2 / "profiles/P/modlist.txt").read_text().split() == ["+A", "-B"]
    else:
        assert {key.split("###")[3] for key in _rows(one) if "###downloads###files###" in key} == {"d1"}
        assert not [key for key in _rows(one) if "###Gone###" in key]
    assert _names(_plan(selected, root)) == set()


def test_an_instance_with_another_download_folder_protects_nothing(tmp_path, found):
    folder = tmp_path / "Downloads" / GAME
    _archives(folder, "Mod.7z")
    mo2 = _mo2(tmp_path / "MO2", folder, {})
    other = _vortex(tmp_path / "Instance2", tmp_path / "Elsewhere", {"m": {"archiveId": "d"}}, {"d": {"localPath": "Mod.7z"}})
    found.vortex = [other]
    plan = _plan("MO2", mo2)
    assert _names(plan) == {"Mod.7z"}
    assert plan["checked_instances"] == [f"MO2: {mo2.resolve()}"] and plan["other_instances"] == [f"Vortex: {other}"]


def test_an_unreadable_instance_stops_the_preview(tmp_path, found, monkeypatch):
    folder = tmp_path / "Downloads" / GAME
    _archives(folder, "Mod.7z")
    mo2 = _mo2(tmp_path / "MO2", folder, {})
    found.vortex = [_vortex(tmp_path / "Instance2", folder.parent, {}, {})]
    monkeypatch.setattr(module, "_read_other_vortex", lambda *_args: (_ for _ in ()).throw(OSError("locked")))
    with pytest.raises(RuntimeError, match="Instance2 could not be read.*Nothing was deleted"):
        _plan("MO2", mo2)


@pytest.mark.parametrize("meta, kept", [
    ("modid=5\n[installedFiles]\n1\\modid=5\n1\\fileid=50\n", {"Renamed.7z"}),  # both IDs are known
    ("modid=5\n", {"Renamed.7z", "Other file.7z"}),  # which file of the page is unknown
    ("modid=0\n", set())])
def test_a_mod_without_archive_name_is_found_by_its_nexus_ids(tmp_path, meta, kept):
    folder = tmp_path / "Downloads"
    for name, mod, file in (("Renamed.7z", 5, 50), ("Other file.7z", 5, 51), ("Foreign.7z", 6, 60)):
        _file(folder / name)
        _file(folder / f"{name}.meta", f"[General]\nmodID={mod}\nfileID={file}\n".encode())
    mo2 = _mo2(tmp_path / "MO2", folder, {"A": "[General]\n" + meta}, "+A\n")
    plan = _plan("MO2", mo2)
    assert {item["name"] for item in plan["game_data_keep"]} == kept
    assert {item["name"] for item in plan["game_data_delete"]} == {"Renamed.7z", "Other file.7z", "Foreign.7z"} - kept


def test_a_vortex_mod_without_download_row_keeps_its_archive(tmp_path):
    downloads = tmp_path / "Downloads"
    _archives(downloads / GAME, "SkyUI-12604-5-2-1573500000.7z", "Md5.7z", "Page-77-1-0-1573500001.7z", "Free-78-1-0-1573500002.7z",
              "Old-79-1-0-1573500003.7z")
    root = _vortex(tmp_path / "Vortex", downloads, {
        "SkyUI-12604-5-2-1573500000": {"archiveId": "missing"},
        "renamed": {"attributes###fileMD5": "ABC"}, "page": {"attributes###modId": 77},
        "Old mod-79-5000-1.0": {},
    }, {"x": {"localPath": "Md5.7z", "fileMD5": "abc"}})
    assert _names(_plan("Vortex", root)) == {"Free-78-1-0-1573500002.7z"}


def test_a_copy_of_an_archive_linked_in_another_game_folder_stays(tmp_path):
    downloads = tmp_path / "Downloads"
    _archives(downloads / GAME, "Shared 5.2.7z", "Page-77-1-0-1573500001.7z")
    _archives(downloads / "skyrimvr", "Shared 5.2.7z")
    root = _vortex(tmp_path / "Vortex", downloads, {"Shared 5.2": {"archiveId": "v", "attributes###modId": 77}},
                   {"v": {"localPath": "Shared 5.2.7z", "game": ["skyrimvr", GAME]}})
    assert _names(_plan("Vortex", root)) == {"Page-77-1-0-1573500001.7z"}


def test_running_downloads_and_archives_of_other_games_stay(tmp_path):
    downloads = tmp_path / "Downloads"
    _archives(downloads / GAME, "Part.7z", "Site.7z", "Free.7z")
    root = _vortex(tmp_path / "Vortex", downloads, {}, {
        "p": {"localPath": "Part.7z", "state": "paused"}, "s": {"localPath": "Site.7z", "game": ["fallout4"]},
        "n": {"localPath": "Lost.7z"}, "q": {"localPath": "Lost2.7z", "state": "started"}})
    _file(downloads / "fallout4/Other.7z")
    plan = _plan("Vortex", root)
    assert _names(plan) <= {"Free.7z", "Site.7z"} and "Free.7z" in _names(plan)
    assert plan["vortex_deleted_download_ids"] == ["n"], "only the finished entry without a file is removed"


def test_a_missing_staging_folder_never_counts_as_not_installed(tmp_path, found):
    downloads = tmp_path / "Downloads"
    _archives(downloads / GAME, "A.7z", "B.7z")
    lost = _vortex(tmp_path / "Instance2", downloads, {"A": {"archiveId": "a", "installed": False}}, {"a": {"localPath": "A.7z"}})
    with pytest.raises(ValueError, match="staging folder.*Nothing was deleted"):
        _plan("Vortex", lost)
    found.vortex = [lost]
    assert _names(_plan("MO2", _mo2(tmp_path / "MO2", downloads / GAME, {}))) == {"B.7z"}


def test_disabled_mods_keep_archives_and_links(tmp_path):
    folder = tmp_path / "Downloads"
    _archives(folder, "On.7z", "Off.7z")
    _file(folder / "Off.7z.meta")
    mo2 = _mo2(tmp_path / "MO2", folder, {"On": "", "Off": "[General]\ninstallationFile=Off.7z\n"}, "+On\n-Off\n")
    plan = _plan("MO2", mo2, "disabled")
    assert _names(plan) == {"Off"}
    cleanup.execute_cleanup_plan(plan)
    assert sorted(path.name for path in folder.iterdir()) == ["Off.7z", "Off.7z.meta", "On.7z"]
    assert [path.name for path in (mo2 / "mods").iterdir()] == ["On"]


def test_without_a_mod_list_no_mod_counts_as_disabled(tmp_path):
    mo2 = _mo2(tmp_path / "MO2", tmp_path / "Downloads", {"On": ""}, "+On\n")
    (mo2 / "profiles/P/modlist.txt").unlink()
    with pytest.raises(ValueError, match="No MO2 profile with a mod list"):
        _plan("MO2", mo2, "disabled")


def test_all_mods_and_profiles_are_removed_but_archives_and_overwrite_stay(tmp_path):
    folder = tmp_path / "Downloads"
    _archives(folder, "A.7z")
    mo2 = _mo2(tmp_path / "MO2", folder, {"A": "[General]\ninstallationFile=A.7z\n", "Tools_separator": ""}, "+A\n")
    _file(mo2 / "profiles/Second/saves/a.ess")
    _file(mo2 / "overwrite/log.txt")
    result = cleanup.execute_cleanup_plan(_plan("MO2", mo2, "all"))
    assert (result["mod_records"], result["profile_entries_removed"]) == (1, 2)
    assert list((mo2 / "mods").iterdir()) == [] and (folder / "A.7z").is_file() and (mo2 / "overwrite/log.txt").is_file()
    assert [path.name for path in (mo2 / "profiles").iterdir()] == ["Default"]
    assert "selected_profile" in (mo2 / "ModOrganizer.ini").read_text() and "Default" in (mo2 / "ModOrganizer.ini").read_text()


def test_only_real_changes_inside_a_folder_reject_the_preview(tmp_path):
    mo2 = _mo2(tmp_path / "MO2", tmp_path / "Downloads", {"A": ""}, "+A\n")
    nested = _file(mo2 / "mods/A/textures/a.dds").parent
    plan = _plan("MO2", mo2, "all")
    os.utime(nested, (1, 1))  # Windows reports the date of a folder late
    assert _plan("MO2", mo2, "all")["fingerprint"] == plan["fingerprint"]
    _file(nested / "b.dds")
    with pytest.raises(RuntimeError, match="changed after the preview"):
        cleanup.execute_cleanup_plan(plan)


def test_all_mode_refuses_a_download_folder_inside_a_mod(tmp_path):
    mo2 = _mo2(tmp_path / "MO2", tmp_path / "MO2/mods/A/downloads", {"A": ""}, "+A\n")
    with pytest.raises(ValueError, match="Nothing was deleted"):
        _plan("MO2", mo2, "all")


def test_an_instance_added_by_hand_is_checked_from_then_on(tmp_path, found, monkeypatch):
    hand = _vortex(tmp_path / "Somewhere/Vortex2", tmp_path / "Downloads", {}, {})
    assert module.remember_instance(hand) == ("Vortex", hand.resolve())
    module.remember_instance(hand)
    assert found.real_discovery() == [hand.resolve()]
    mo2 = _mo2(tmp_path / "MO2", tmp_path / "Downloads", {})
    assert module.remember_instance(mo2)[0] == "MO2"
    assert mo2.resolve() in [path.resolve() for path in mo2_instance.discover_mo2_instances()]
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="No MO2 or Vortex instance"):
        module.remember_instance(tmp_path / "empty")


def test_all_instances_of_a_vortex_data_folder_are_found(tmp_path, found, monkeypatch):
    for name in ("Instance2", "Instance3"):
        _vortex(tmp_path / "Vortex Data" / name, tmp_path / "Downloads", {}, {})
    (tmp_path / "Vortex Data/Empty").mkdir()
    _vortex(tmp_path / "Vortex Data/Instance2.pre_restore_20270101_120000", tmp_path / "Downloads", {}, {})
    monkeypatch.setattr(module, "_vortex_containers", lambda: [tmp_path / "Vortex Data"])
    assert [path.name for path in found.real_discovery()] == ["Instance2", "Instance3"]
