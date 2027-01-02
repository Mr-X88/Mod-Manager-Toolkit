"""A script extender always ends up beside the game's exe, whoever installs it."""
from __future__ import annotations

import pytest

from mo2_vortex_bridge.archive_installer import Mo2Target, VortexTarget, _plan
from mo2_vortex_bridge.root_injector import (
    convert_existing_mo2_folder_to_root_builder, copy_vortex_mod_to_mo2_root_builder, mo2_root_layout,
)
from test_archive_installer import _zip
from test_transfer_options_take_effect import DOMAIN, GAME, LOG, _mo2, _Vortex

ARCHIVE = ["skse64_2_03_01/skse64_loader.exe", "skse64_2_03_01/skse64_1_7_104.dll", "skse64_2_03_01/src/s.tar.gz",
           "skse64_2_03_01/Data/Scripts/Actor.pex"]
IN_MO2 = {"Root/skse64_loader.exe", "Root/skse64_1_7_104.dll", "Root/src/s.tar.gz", "Scripts/Actor.pex"}
IN_VORTEX = {"skse64_loader.exe", "skse64_1_7_104.dll", "src/s.tar.gz", "Data/Scripts/Actor.pex"}


def _tree(folder, names):
    for name in names:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(name.encode())
    return folder


def _names(folder):
    return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()}


def _installed(target, archive, record):
    return set(target.arrange(_plan({"archivePath": str(archive)}, record, target, {}, None, LOG), record).files)


@pytest.mark.parametrize("record", [
    {"extensions": {"vortex": {"modTypeId": "dinput"}}},  # as Vortex installs it
    {"identifiers": {"nexusModId": "30379"}},
    {"extensions": {"mo2": {"hasRootFolder": True}}},
])
def test_archive_installer_recognises_root_mods_without_the_auto_root_injector(tmp_path, record):
    archive, manifest = _zip(tmp_path / "skse.zip", dict.fromkeys(ARCHIVE)), {"game": {"domain": DOMAIN}}
    assert _installed(Mo2Target(_mo2(tmp_path / "MO2", filled=False), manifest, LOG), archive, record) == IN_MO2
    vortex = _Vortex(tmp_path / "Vortex")
    with vortex.on():
        target = VortexTarget(vortex.user, GAME, LOG, db_factory=vortex.db)
        assert _installed(target, archive, record) == IN_VORTEX
        target.register(tmp_path, "SKSE", {"archivePath": str(archive)}, {"name": "SKSE", **record}, None, 1)
        assert target._new["SKSE"]["type"] == "dinput", "otherwise Vortex deploys it into Data"


def test_archive_that_has_a_root_folder_itself(tmp_path):
    archive = _zip(tmp_path / "a.zip", dict.fromkeys(["Mod/Root/d3dx9_42.dll", "Mod/SKSE/Plugins/x.dll"]))
    record = {"extensions": {"mo2": {"hasRootFolder": True}}}
    target = Mo2Target(_mo2(tmp_path / "MO2", filled=False), {"game": {"domain": DOMAIN}}, LOG)
    assert _installed(target, archive, record) == {"Root/d3dx9_42.dll", "SKSE/Plugins/x.dll"}
    vortex = _Vortex(tmp_path / "Vortex")
    with vortex.on():
        target = VortexTarget(vortex.user, GAME, LOG, db_factory=vortex.db)
        assert _installed(target, archive, record) == {"d3dx9_42.dll", "Data/SKSE/Plugins/x.dll"}


@pytest.mark.parametrize("prefix", ["", "Root/"])
def test_wrongly_installed_script_extender_is_repaired(tmp_path, prefix):
    """Without prefix: an earlier installation. With it: the same mod after an earlier transfer."""
    broken = [prefix + name.replace("skse64_2_03_01/Data/", "") for name in ARCHIVE]
    mod = _tree(tmp_path / "SKSE", [*broken, prefix + "Scripts/Old.pex.mohidden", "meta.ini"])
    assert convert_existing_mo2_folder_to_root_builder(mod, LOG)
    assert _names(mod) == IN_MO2 | {"Scripts/Old.pex.mohidden", "meta.ini"}
    assert (mod / "Root/skse64_loader.exe").read_bytes() == (prefix + "skse64_2_03_01/skse64_loader.exe").encode()
    assert not convert_existing_mo2_folder_to_root_builder(mod, LOG), "a correct mod is not touched again"
    assert [path.name for path in tmp_path.iterdir()] == ["SKSE"]


def test_other_root_mods_keep_their_folders(tmp_path):
    vortex = ["d3d11.dll", "enbseries/a.fx", "Data/Scripts/s.pex", "shaders/b.fx"]
    copy_vortex_mod_to_mo2_root_builder(_tree(tmp_path / "staging", vortex), tmp_path / "mod", LOG)
    assert _names(tmp_path / "mod") == {"Root/d3d11.dll", "Root/enbseries/a.fx", "Scripts/s.pex", "Root/shaders/b.fx"}
    assert mo2_root_layout(["d3d11.dll", "Scripts/s.pex", "a.esp", "enb.ini"], from_mo2=True) == {
        "d3d11.dll": "Root/d3d11.dll", "Scripts/s.pex": "Scripts/s.pex", "a.esp": "a.esp", "enb.ini": "Root/enb.ini"}


@pytest.mark.parametrize("auto_root_injector", [True, False])
def test_transfer_with_archive_installer_repairs_the_installed_mod(tmp_path, auto_root_injector):
    from mo2_vortex_bridge import transfer
    from mo2_vortex_bridge.bundle import create_bundle
    from mo2_vortex_bridge.selection import DEFAULT_SELECTION
    from test_archive_installer import ROWS, _vortex_source

    target, package, manifest = _mo2(tmp_path / "MO2", filled=False), tmp_path / "p.mvtb", _vortex_source(["SKSE"])
    manifest["mods"][0]["extensions"]["vortex"]["modTypeId"] = "dinput"
    create_bundle(package, manifest, logger=LOG)
    mod = _tree(target / "mods/SKSE", ["Root/" + name.replace("skse64_2_03_01/Data/", "") for name in ARCHIVE])
    (mod / "meta.ini").write_text("[General]\ninstallationFile=SKSE.zip\n", encoding="utf-8")
    transfer.import_bundle_to_mo2_profile(
        package, target, "N", LOG, matching_rows=ROWS, archive_file_installer=True, include_mod_files=False,
        auto_root_injector=auto_root_injector, root_builder_available=True,
        selection={**DEFAULT_SELECTION, "mod_files": False})
    assert {name for name in _names(mod) if not name.startswith("meta.ini")} == IN_MO2
    assert "+SKSE" in (target / "profiles/N/modlist.txt").read_text(encoding="utf-8")


def _skse_to_vortex(tmp_path, monkeypatch, *, staged=(), mod_type="", mod_files=True, folder_known=True):
    """Transfer MO2's SKSE without Auto Root Injector. ``staged`` are the files that Vortex already has."""
    from mo2_vortex_bridge import vortex_direct

    _tree(tmp_path / "MO2/mods/SKSE", sorted(IN_MO2))
    staging = tmp_path / "staging"
    staging.mkdir()
    mods = {}
    if staged:
        _tree(staging / "SKSE-1", sorted(staged))
        mods["SKSE-1"] = {"id": "SKSE-1", "state": "installed", "type": mod_type, "installationPath": "SKSE-1",
                          "attributes": {"name": "SKSE-1", "customFileName": "SKSE", "version": "1.0"}}
    record = {"id": "ref", "name": "SKSE", "version": "1.0", "identifiers": {"nexusModId": "30379"}, "extensions": {
        "mo2": {"sourceFolderName": "SKSE", "hasRootFolder": folder_known}}}
    notes = []
    monkeypatch.setattr(vortex_direct, "user_note", lambda key, *_args, **_options: notes.append(key) or {})
    _patch, report, folders, new_mods = vortex_direct._prepare_mod_entries(
        manifest={
            "source": {"manager": "mo2"}, "game": {"domain": GAME}, "mods": [record],
            "profiles": [{"name": "Main", "mods": [{"modRef": "ref", "enabled": True, "priority": 0}]}],
            "extensions": {"transferSelection": {"profile_membership": True}}},
        source_root=tmp_path / "MO2", target_state={"settings": {}, "persistent": {
            "mods": {GAME: mods}, "profiles": {}}},
        game_id=GAME, staging_root=staging, target_profile_name="N", use_hardlinks=False, logger=LOG,
        include_mod_rules=False, include_mod_files=mod_files, defer_profile_activation=True,
        target_user_data_root=tmp_path, matching_rows=[["name", "version"]])
    before = _names(staging / "SKSE-1") if staged else set()
    assert before == set(staged), "nothing is changed before the commit"
    created, replaced = vortex_direct._commit_staged_mod_folders(folders, report, staging, tmp_path / "backup", LOG)
    (key, mod), = new_mods.items()
    return _names(staging / key), mod["type"], notes, created, replaced


@pytest.mark.parametrize("folder_known", [True, False])
def test_root_folder_of_mo2_is_never_copied_to_vortex_as_it_is(tmp_path, monkeypatch, folder_known):
    files, mod_type, _notes, _created, replaced = _skse_to_vortex(tmp_path, monkeypatch, folder_known=folder_known)
    assert (files, mod_type, replaced) == (IN_VORTEX, "dinput", [])


@pytest.mark.parametrize("mod_files", [True, False])
@pytest.mark.parametrize("mod_type", ["", "dinput"])
def test_root_folder_left_by_an_earlier_import_is_repaired_in_vortex(tmp_path, monkeypatch, mod_files, mod_type):
    files, new_type, notes, _created, replaced = _skse_to_vortex(
        tmp_path, monkeypatch, staged=IN_MO2, mod_type=mod_type, mod_files=mod_files)
    assert (files, new_type) == (IN_VORTEX, "dinput")
    assert "user_note_root_reinstall" not in notes
    assert [_names(backup) for backup, _folder in replaced] == [IN_MO2], "the old folder is kept for a rollback"


def test_correct_script_extender_in_vortex_stays_untouched(tmp_path, monkeypatch):
    files, mod_type, notes, created, replaced = _skse_to_vortex(
        tmp_path, monkeypatch, staged=IN_VORTEX, mod_type="dinput")
    assert (files, mod_type, created, replaced) == (IN_VORTEX, "dinput", [], [])
    assert "user_note_root_reinstall" not in notes


def test_repair_through_a_complete_transfer_corrects_the_tool_as_well(tmp_path, monkeypatch):
    """The second transfer finds the folder as the import into a native Collection left it."""
    import test_mod_tools
    from mo2_vortex_bridge import vortex_database

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    vortex, _game, _result = test_mod_tools._to_vortex(tmp_path)
    key, mod = next((key, mod) for key, mod in vortex.state()["persistent"]["mods"][GAME].items()
                    if str(mod["attributes"].get("modId")) == "30379")
    folder = next(path.parent for path in vortex.root.rglob("skse64_loader.exe"))
    (folder / "Root").mkdir()
    (folder / "skse64_loader.exe").rename(folder / "Root/skse64_loader.exe")
    vortex.put(f"settings###gameMode###discovered###{GAME}###tools###skse64###path",
               str(vortex.root / "game/Root/skse64_loader.exe"))
    source = next((tmp_path / "source").rglob("mods")).parent
    data = test_mod_tools._package(tmp_path, source)
    (vortex.root / "backup").rename(vortex.root / "first backup")  # both transfers run within one second
    with vortex.on():
        vortex_database.migrate_mo2_profile_to_vortex_direct_db(
            tmp_path / "p.mvtb", source, vortex.user, "N2", GAME, LOG, selection=test_mod_tools.SELECTION,
            include_mod_files=False, bundle_data=data, matching_rows=[["name"]],
            db_factory=vortex.db, platform_name="nt", runner=lambda *_a, **_k: None)
    assert (folder / "skse64_loader.exe").is_file() and not (folder / "Root").exists()
    assert vortex.state()["persistent"]["mods"][GAME][key]["type"] == "dinput"
    tools = vortex.state()["settings"]["gameMode"]["discovered"][GAME]["tools"]
    assert tools["skse64"]["path"] == str(vortex.root / "game/skse64_loader.exe")
