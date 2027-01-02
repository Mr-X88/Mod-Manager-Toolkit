"""Installed FOMOD files which do not belong to the saved Vortex choice."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from mo2_vortex_bridge import fomod_install_check
from mo2_vortex_bridge.fomod_conversion import convert_vortex_choices_to_mo2_fomod_plus

CONFIG = """<config><requiredInstallFiles><folder source="textures" destination="textures" />
<folder source="fomod/base" destination="textures" /></requiredInstallFiles>
<installSteps order="Explicit"><installStep name="Body"><optionalFileGroups><group name="Type" type="SelectExactlyOne"><plugins order="Explicit">
<plugin name="BHUNP"><typeDescriptor><type name="Optional" /></typeDescriptor></plugin>
<plugin name="3BA"><files><folder source="fomod/3ba" destination="" priority="0" /></files>
<typeDescriptor><type name="Optional" /></typeDescriptor></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps>{extra}</config>"""


def _choice(name: str) -> dict:
    return {"type": "fomod", "options": [{"name": "Body", "groups": [
        {"name": "Type", "choices": [{"name": name, "idx": 0}]}]}]}


def find_wrong_fomod_files(choices: dict, archive: Path, folder: Path, provider=None) -> list[dict[str, str]]:
    payload, _report = convert_vortex_choices_to_mo2_fomod_plus(choices, archive)
    return fomod_install_check.find_wrong_fomod_files(payload, archive, folder, provider)


def _archive(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "mod.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", CONFIG.replace("{extra}", extra))
        archive.writestr("textures/Body.dds", b"standard")
        archive.writestr("fomod/base/Body.dds", b"base")
        archive.writestr("textures/head.dds", b"same")
        archive.writestr("fomod/3ba/textures/Body.dds", b"3ba body")
        archive.writestr("fomod/3ba/textures/head.dds", b"same")
        archive.writestr("late/Body.dds", b"late")
    return path


def _installed(tmp_path: Path, body: bytes) -> Path:
    folder = tmp_path / "staging" / "mod"
    (folder / "textures").mkdir(parents=True)
    (folder / "textures" / "Body.dds").write_bytes(body)
    (folder / "textures" / "head.dds").write_bytes(b"same")
    return folder


def test_file_which_neither_manager_would_install_is_reported(tmp_path: Path):
    folder = _installed(tmp_path, b"base")
    assert find_wrong_fomod_files(_choice("3BA"), _archive(tmp_path), folder) == [
        {"path": "textures/Body.dds", "expected": "3BA", "installed": ""}]
    assert (folder / "textures" / "Body.dds").read_bytes() == b"base"  # only reported


@pytest.mark.parametrize("choice,body", [
    ("3BA", b"3ba body"),    # MO2: the last source wins
    ("3BA", b"standard"),    # Vortex: "textures" is greater than "fomod/3ba"
    ("BHUNP", b"standard"),  # correct, the other option was not chosen
    ("3BA", b"my own edit"),  # edited by the user, not an installation error
])
def test_correct_or_edited_files_are_not_reported(tmp_path: Path, choice: str, body: bytes):
    assert find_wrong_fomod_files(_choice(choice), _archive(tmp_path), _installed(tmp_path, body)) == []


@pytest.mark.parametrize("plugin_state", ["Active", "Missing"])
def test_unknown_conditions_are_not_guessed(tmp_path: Path, plugin_state: str):
    extra = f"""<conditionalFileInstalls><patterns><pattern><dependencies>
<fileDependency file="Other.esp" state="{plugin_state}" /></dependencies>
<files><file source="late/Body.dds" destination="textures/Body.dds" /></files></pattern></patterns></conditionalFileInstalls>"""
    assert find_wrong_fomod_files(_choice("3BA"), _archive(tmp_path, extra), _installed(tmp_path, b"base")) == []


def test_plugin_state_is_read_only_when_a_file_depends_on_it(tmp_path: Path):
    calls: list[int] = []

    def provider(_root):
        calls.append(1)
        return {"plugin_states": {"other.esp": "Missing"}}

    pattern = """<conditionalFileInstalls><patterns><pattern><dependencies>
<fileDependency file="Other.esp" state="Active" /></dependencies>
<files><file source="late/Body.dds" destination="{target}" /></files></pattern></patterns></conditionalFileInstalls>"""
    folder = _installed(tmp_path, b"base")
    alone = _archive(tmp_path, pattern.replace("{target}", "textures/other.dds"))
    assert len(find_wrong_fomod_files(_choice("3BA"), alone, folder, provider)) == 1
    assert not calls
    shared = _archive(tmp_path, pattern.replace("{target}", "textures/Body.dds"))
    find_wrong_fomod_files(_choice("3BA"), shared, folder, provider)
    assert calls == [1]


def _transfer(tmp_path: Path, monkeypatch, target_body: bytes = b"3ba body", source_body: bytes = b"base",
              prepare=None, expected=("+wrong", "+correct"), **selection):
    """Run the real worker function for Vortex -> MO2 with a wrong and a correct mod."""
    import json
    import queue
    import shutil
    from mo2_vortex_bridge import transfer_gui
    from mo2_vortex_bridge.selection import DEFAULT_SELECTION
    from test_mcp_server import make_mo2

    downloads = tmp_path / "downloads" / "skyrimse"
    downloads.mkdir(parents=True)
    _archive(tmp_path).rename(downloads / "wrong.zip")
    shutil.copy(downloads / "wrong.zip", downloads / "correct.zip")
    _installed(tmp_path, source_body).rename(tmp_path / "staging" / "wrong")
    _installed(tmp_path, b"3ba body").rename(tmp_path / "staging" / "correct")
    names = {"wrong": 101, "correct": 102}
    state = {
        "settings": {"mods": {"installPath": {"skyrimse": str(tmp_path / "staging")}},
                     "downloads": {"path": str(downloads.parent)}},
        "persistent": {
            "mods": {"skyrimse": {name: {
                "id": name, "installationPath": name, "archiveId": name, "state": "installed", "attributes": {
                    "name": name, "modId": number, "fileId": number, "fileName": f"{name}.zip", "source": "nexus",
                    "installerChoices": _choice("3BA")}} for name, number in names.items()}},
            "downloads": {"files": {name: {"localPath": f"{name}.zip", "game": ["skyrimse"], "state": "finished"}
                                    for name in names}},
            "profiles": {"p1": {"id": "p1", "name": "Main", "gameId": "skyrimse",
                                "modState": {name: {"enabled": True} for name in names}}},
        },
    }
    source = tmp_path / "vortex"
    (source / "temp" / "state_backups_full").mkdir(parents=True)
    (source / "temp" / "state_backups_full" / "startup.json").write_text(json.dumps(state), encoding="utf-8")
    target = make_mo2(tmp_path / "target", "Dst", ())
    for name, number in names.items():
        # By default MO2 has its own, correct installation of both mods.
        shutil.copytree(tmp_path / "staging" / "correct", target / "mods" / name)
        if name == "wrong":
            (target / "mods" / name / "textures" / "Body.dds").write_bytes(target_body)
        shutil.copy(downloads / f"{name}.zip", target / "downloads")
        (target / "mods" / name / "meta.ini").write_text(
            f"[General]\nmodid={number}\nversion=1.0\ninstallationFile={name}.zip\n"
            f"[installedFiles]\nsize=1\n1\\modid={number}\n1\\fileid={number}\n", encoding="utf-8")
    if prepare:
        prepare(target)
    messages: list[tuple] = []

    class Messages(queue.Queue):
        def put(self, item, *_args, **_kwargs):
            messages.append(item)

    dialog = SimpleNamespace(messages=Messages(), project_root=tmp_path, _t=lambda key, **_values: key,
                             parent_app=SimpleNamespace(_take_deferred_scan_logs=lambda: []))
    monkeypatch.setattr(transfer_gui, "ensure_mod_managers_closed", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(transfer_gui, "user_root_mod_list_root", lambda *_args, **_kwargs: tmp_path)
    transfer_gui.ProfileTransferDialog._transfer_worker(dialog, {
        "source_manager": "Vortex", "target_manager": "MO2", "source_path": source, "target_path": target,
        "source_profile": "p1", "target_profile": "Imported", "source_game": "skyrimse", "game_domain": "skyrimse",
        "vortex_game_id": "skyrimse", "downloads_dir": target / "downloads",
        "transfer_selection": {**DEFAULT_SELECTION, "mod_files": False, **selection},
        "auto_root_injector": False, "backup_before_transfer": False,
    })
    assert "transfer_complete" in {item[0] for item in messages}, messages[-4:]
    mod_list = (target / "profiles" / "Imported" / "modlist.txt").read_text(encoding="utf-8")
    assert all(row in mod_list for row in expected)  # only the FOMOD step is skipped
    has_choice = {name: "FOMOD%20Plus" in (target / "mods" / name / "meta.ini").read_text(encoding="utf-8")
                  for name in names}
    return has_choice, next((tmp_path / "logs").rglob("summary.log")).read_text(encoding="utf-8")


def test_wrong_mod_is_reported_and_skipped_and_the_others_continue(tmp_path: Path, monkeypatch):
    has_choice, summary = _transfer(tmp_path, monkeypatch)
    assert has_choice == {"wrong": False, "correct": True}
    assert "Reinstall them in Vortex: wrong\n" in summary
    fomod_log = next((tmp_path / "logs").rglob("FOMOD.log")).read_text(encoding="utf-8")
    assert "textures/Body.dds" in fomod_log and "Reinstall it in Vortex: mod=wrong" in fomod_log


def test_wrong_mod_uses_the_installed_mo2_mod_instead_of_a_second_variant(tmp_path: Path, monkeypatch):
    # MO2 has the same wrong files, for example from an earlier transfer.
    _transfer(tmp_path, monkeypatch, target_body=b"base", mod_files=True)
    assert not [folder.name for folder in (tmp_path / "target" / "mods").iterdir() if "FOMOD-" in folder.name]


def test_transfer_comment_keeps_a_new_meta_ini_readable(tmp_path: Path):
    from mo2_vortex_bridge.companion import _read_ini
    from mo2_vortex_bridge.transfer import _append_mo2_transfer_comment

    new = tmp_path / "new.ini"
    _append_mo2_transfer_comment(new, "Main")
    assert _read_ini(new)["General"]["comments"] == "{transfer:Main}"
    # Written by an older version: the comment stands before the first section.
    old = tmp_path / "old.ini"
    old.write_text("comments=mine {transfer:Old}\n\n[Plugins]\na=1\n\n[General]\nmodid=5\n", encoding="utf-8")
    assert _read_ini(old)["General"]["modid"] == "5"
    _append_mo2_transfer_comment(old, "Main")
    _append_mo2_transfer_comment(old, "Main")
    ini = _read_ini(old)
    assert dict(ini["General"]) == {"comments": "mine {transfer:Old} {transfer:Main}", "modid": "5"}
    assert ini["Plugins"]["a"] == "1"


def test_nothing_is_checked_without_the_reconstruct_option(tmp_path: Path, monkeypatch):
    def unexpected(*_args):
        raise AssertionError("the option is off")

    monkeypatch.setattr(fomod_install_check, "find_wrong_fomod_files", unexpected)
    has_choice, summary = _transfer(tmp_path, monkeypatch, reconstruct_fomod=False)
    assert has_choice == {"wrong": True, "correct": True}
    assert "textures/Body.dds" not in summary and "the option is off" not in summary


def test_a_failed_check_does_not_stop_the_transfer(tmp_path: Path, monkeypatch):
    def broken(*_args):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(fomod_install_check, "find_wrong_fomod_files", broken)
    has_choice, _summary = _transfer(tmp_path, monkeypatch)
    assert has_choice == {"wrong": True, "correct": True}


def test_vortex_overwrite_order_is_transferred_like_any_other_mod(tmp_path: Path, monkeypatch):
    # Both managers hold the files which Vortex installs for 3BA. MO2 saved no choice.
    has_choice, summary = _transfer(
        tmp_path, monkeypatch, source_body=b"standard", target_body=b"standard", mod_files=True)
    assert has_choice == {"wrong": True, "correct": True}
    assert "Reinstall it in Vortex" not in summary
    assert not [folder.name for folder in (tmp_path / "target" / "mods").iterdir() if "FOMOD-" in folder.name]


def test_folder_has_choice_tells_variants_apart(tmp_path: Path):
    archive = _archive(tmp_path)
    folder = _installed(tmp_path, b"3ba body")
    chosen, other = (convert_vortex_choices_to_mo2_fomod_plus(_choice(name), archive)[0] for name in ("3BA", "BHUNP"))
    assert fomod_install_check.folder_has_choice(chosen, archive, folder)
    assert not fomod_install_check.folder_has_choice(other, archive, folder)
    (folder / "textures" / "head.dds").unlink()
    assert not fomod_install_check.folder_has_choice(chosen, archive, folder)
