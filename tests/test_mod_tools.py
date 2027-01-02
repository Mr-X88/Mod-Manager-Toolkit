# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The MMTools list registers the programs of transferred mods in MO2 and Vortex."""
from __future__ import annotations

import logging

import pytest

from mo2_vortex_bridge import mod_tools, transfer, transfer_gui, vortex_database
from mo2_vortex_bridge.logging_setup import finish_run, start_run
from mo2_vortex_bridge.user_notifications import user_notifications_notice
from test_transfer_options_take_effect import DOMAIN, GAME, SELECTION, _mo2, _Vortex

LOG = logging.getLogger("test-mod-tools")
SKSE = "(A01) (Code) Skyrim Script Extender (SKSE64) Steam"


def _instance(tmp_path, executables="", mods=((SKSE, 30379, "Root/skse64_loader.exe"),), rows=None):
    root = _mo2(tmp_path / "mo2", filled=False)
    game = tmp_path / "game"
    game.mkdir(exist_ok=True)
    (root / "ModOrganizer.ini").write_bytes((
        "[General]\ngameName=Skyrim Special Edition\n"
        f"gamePath=@ByteArray({str(game).replace(chr(92), chr(92) * 2)})\n\n{executables}"
        "[Settings]\nlanguage=de\n").replace("\n", "\r\n").encode())
    for name, nexus_id, exe in mods:
        path = root / "mods" / name / exe
        path.parent.mkdir(parents=True)
        path.write_bytes(b"MZ")
        (root / "mods" / name / "meta.ini").write_text(f"[General]\nmodid={nexus_id}\n", "utf-8")
    (root / "profiles/P/modlist.txt").write_text(
        rows if rows is not None else "".join(f"+{name}\n" for name, *_ in mods), "utf-8")
    return root


def _executables(*entries):
    lines = [f"size={len(entries)}"]
    for number, entry in enumerate(entries, 1):
        lines += [f"{number}\\{name}={value}" for name, value in entry.items()]
    return "[customExecutables]\n" + "\n".join(lines) + "\n\n"


def _run(root, **options):
    return [(item["exe"], item["action"]) for item in mod_tools.register_mo2_tools(
        root, root / "profiles/P", LOG, **options)]


def _ini(root):
    return (root / "ModOrganizer.ini").read_bytes().decode()


def test_the_list_has_the_requested_tools_and_can_be_edited(_own_mmtools_list, caplog):
    tools = mod_tools.load_tool_list(LOG)
    assert [(tool.nexus_id, tool.exe) for tool in tools] == [
        ("30379", "skse64_loader.exe"), ("133232", "Pandora Behaviour Engine+.exe"),
        ("60033", "Nemesis Unlimited Behavior Engine.exe"), ("3038", "GenerateFNISforUsers.exe"),
        ("164", "SSEEdit.exe"), ("52313", "EasyNPC.exe")]
    path = mod_tools.ensure_tool_list()
    assert path.is_relative_to(_own_mmtools_list)
    path.write_text("# mine\n7 | Tool.exe | T | TRUE\n7|tool.EXE|again\n133232 | Pandora Behaviour Engine+.exe | P\n"
                    "8 | sub/evil.exe | x\nabc | A.exe\n9 | B.exe | B | maybe\n", "utf-8")
    assert mod_tools.load_tool_list(LOG) == [
        mod_tools.ModTool("7", "Tool.exe", "T", True),
        mod_tools.ModTool("133232", "Pandora Behaviour Engine+.exe", "P", True)]
    assert caplog.text.count("invalid line") == 3


def test_a_list_of_the_first_version_gets_the_start_location():
    path = mod_tools.ensure_tool_list()
    new = path.read_text("utf-8")
    assert [tool.name for tool in mod_tools.load_tool_list(LOG) if tool.from_mod_folder] == [
        "Pandora Behaviour Engine Plus"]
    old = new.replace(mod_tools._COLUMNS, mod_tools._OLD_COLUMNS).replace(" | false", "").replace(" | true", "")
    path.write_text(old + "# mine\n7 | Own.exe | Own\n", "utf-8")
    assert mod_tools.ensure_tool_list().read_text("utf-8") == new + "# mine\n7 | Own.exe | Own | false\n"


def test_a_dead_mo2_path_is_corrected_and_everything_else_stays(tmp_path):
    """The reported case: the mod folder was renamed, so SKSE started in the wrong folder."""
    before = _executables(
        {"title": "Explorer", "binary": "D:/x/Explorer++.exe", "arguments": r'\"D:\\Data\"'},
        {"title": "SKSE", "binary": "D:/MO2/mods/Skyrim Script Extender (SKSE64)/Root/skse64_loader.exe",
         "arguments": "-forcesteamloader", "workingDirectory": "D:/MO2/gone"})
    root = _instance(tmp_path, before)
    old = _ini(root)
    assert _run(root) == [("skse64_loader.exe", "path corrected")]
    expected = (root / "mods" / SKSE / "Root/skse64_loader.exe").as_posix()
    assert _ini(root) == old.replace(
        "D:/MO2/mods/Skyrim Script Extender (SKSE64)/Root/skse64_loader.exe", expected).replace("D:/MO2/gone", "")
    done = _ini(root)
    assert _run(root) == [("skse64_loader.exe", "unchanged")]
    assert _ini(root) == done
    assert not list(root.glob("*.mmt-tmp"))


def test_a_new_tool_is_added_from_a_subfolder_with_a_free_title(tmp_path):
    name = "Édit, 工具"
    root = _instance(tmp_path, _executables({"title": "SSEEdit", "binary": "D:/x/other.exe"}),
                     ((name, 164, "SSEEdit 4.1/sub/sseedit.EXE"),))
    assert _run(root) == [("SSEEdit.exe", "added")]
    text = _ini(root)
    assert "size=2\r\n" in text and r"2\title=SSEEdit (2)" in text and text.endswith("[Settings]\r\nlanguage=de\r\n")
    raw = next(line for line in text.splitlines() if line.startswith("2\\binary="))
    assert raw.isascii() and raw.endswith('"')
    assert mod_tools._ini_decode(raw.split("=", 1)[1]) == (
        root / "mods" / name / "SSEEdit 4.1/sub/sseedit.EXE").as_posix()
    assert _run(root) == [("SSEEdit.exe", "unchanged")]


def test_tools_are_added_when_mo2_has_no_list_yet(tmp_path):
    root = _instance(tmp_path)
    assert _run(root) == [("skse64_loader.exe", "added")]
    assert "[customExecutables]\r\nsize=1\r\n1\\arguments=\r\n1\\binary=" in _ini(root)


@pytest.mark.parametrize("rows", ["-Pandora\n", "", "+Pandora_separator\n"])
def test_only_enabled_mods_with_the_program_count(tmp_path, rows):
    root = _instance(tmp_path, mods=(("Pandora", 133232, "Pandora Behaviour Engine+.exe"),), rows=rows)
    before = _ini(root)
    assert _run(root) == [] and _ini(root) == before


def test_a_patch_with_the_same_nexus_id_but_without_the_program_is_no_tool(tmp_path):
    root = _instance(tmp_path, mods=(("Pandora XPMSE Patch", 133232, "readme.txt"),))
    assert _run(root) == []


def _root_builder(root):
    (root / "plugins/rootbuilder").mkdir(parents=True)
    (root / "plugins/rootbuilder/__init__.py").write_text("", "utf-8")


def test_every_tool_starts_from_the_location_of_the_list(tmp_path):
    own = tmp_path / "own/Pandora Behaviour Engine+.exe"
    own.parent.mkdir()
    own.write_bytes(b"MZ")
    root = _instance(tmp_path, _executables(
        {"title": "Pandora", "binary": own.as_posix(), "arguments": "--tesv"}, {"title": "SKSE", "binary": "x/skse64_loader.exe"},
    ), (("Pandora", 133232, "Pandora Behaviour Engine+.exe"), (SKSE, 30379, "Root/skse64_loader.exe"),
        ("Edit", 164, "Edit 4/SSEEdit.exe")))
    _root_builder(root)
    assert _run(root) == [("skse64_loader.exe", "path corrected"), ("Pandora Behaviour Engine+.exe", "path corrected"),
                          ("SSEEdit.exe", "added")]
    text = _ini(root)
    # Root Builder copies SKSE there before the start; MO2 redirects the other two itself.
    assert f"2\\binary={(tmp_path / 'game/skse64_loader.exe').as_posix()}\r\n" in text
    assert f"1\\binary={(root / 'mods/Pandora/Pandora Behaviour Engine+.exe').as_posix()}\r\n" in text
    assert f"3\\binary={(root / 'mods/Edit/Edit 4/SSEEdit.exe').as_posix()}\r\n" in text
    assert "1\\arguments=--tesv\r\n" in text
    assert {action for _exe, action in _run(root)} == {"unchanged"} and _ini(root) == text


def test_a_root_program_can_be_started_from_the_mod_folder(tmp_path):
    root = _instance(tmp_path)
    _root_builder(root)
    path = mod_tools.ensure_tool_list()
    path.write_text("30379 | skse64_loader.exe | SKSE | true\n", "utf-8")
    assert _run(root) == [("skse64_loader.exe", "added")]
    assert (root / "mods" / SKSE / "Root/skse64_loader.exe").as_posix() in _ini(root)


def test_skse_placed_directly_in_the_game_folder_is_used(tmp_path):
    root = _instance(tmp_path, mods=())
    (tmp_path / "game/skse64_loader.exe").write_bytes(b"MZ")
    assert _run(root) == []
    assert _run(root, transferred_ids={"30379"}) == [("skse64_loader.exe", "added")]
    assert (tmp_path / "game/skse64_loader.exe").as_posix() in _ini(root)


# -- complete transfers --------------------------------------------------------

def _source(tmp_path):
    return _instance(tmp_path / "source", mods=(
        (SKSE, 30379, "Root/skse64_loader.exe"), ("EasyNPC", 52313, "EasyNPC-0.9.6/EasyNPC.exe")))


def _package(tmp_path, source):
    transfer_gui.export_mo2_bundle(source, "P", DOMAIN, tmp_path / "p.mvtb", LOG, source / "downloads",
                                   selection=SELECTION, preserve_matching_identity=True)
    from mo2_vortex_bridge.bundle import read_bundle_contents
    from mo2_vortex_bridge.root_injector import annotate_manifest_for_root_mods
    manifest, members = read_bundle_contents(tmp_path / "p.mvtb")
    annotate_manifest_for_root_mods(manifest, {"30379"})
    return manifest, members


def _to_vortex(tmp_path, tools=None):
    source, vortex = _source(tmp_path), _Vortex(tmp_path / "vortex")
    (vortex.root / "game/Data").mkdir()
    for key, tool in (tools or {}).items():
        for name, value in tool.items():
            vortex.put(f"settings###gameMode###discovered###{GAME}###tools###{key}###{name}", value)
    data = _package(tmp_path, source)
    with vortex.on():
        result = vortex_database.migrate_mo2_profile_to_vortex_direct_db(
            tmp_path / "p.mvtb", source, vortex.user, "N", GAME, LOG, selection=SELECTION, include_mod_files=True,
            bundle_data=data, db_factory=vortex.db, platform_name="nt", runner=lambda *_a, **_k: None)
    return vortex, vortex.state()["settings"]["gameMode"]["discovered"][GAME], result


def test_new_vortex_tools_start_from_the_game_folder(tmp_path):
    vortex, game, result = _to_vortex(tmp_path)
    assert game["path"] == str(vortex.root / "game")
    assert game["tools"]["skse64"]["path"] == str(vortex.root / "game/skse64_loader.exe")
    easy = game["tools"]["mmt-52313-easynpc"]
    assert easy["path"] == str(vortex.root / "game/Data/EasyNPC-0.9.6/EasyNPC.exe")
    assert (easy["name"], easy["custom"], easy["parameters"], easy["id"]) == ("EasyNPC", True, [], "mmt-52313-easynpc")
    assert {item["action"] for item in result["modTools"]} == {"added"} and result["modToolsVerified"] == 2


def test_vortex_tools_are_corrected_not_added_twice(tmp_path):
    other = tmp_path / "old game"
    other.mkdir()
    (other / "skse64_loader.exe").write_bytes(b"MZ")
    own = tmp_path / "EasyNPC.exe"
    own.write_bytes(b"MZ")
    vortex, game, result = _to_vortex(tmp_path, {
        "skse64": {"id": "skse64", "path": str(other / "skse64_loader.exe"), "name": "SKSE", "custom": False},
        "abc": {"id": "abc", "path": str(own), "name": "Mine", "parameters": ["-x"]},
        "gone": {"id": "gone", "path": str(tmp_path / "gone/easynpc.exe"), "name": "Gone"},
    })
    tools = game["tools"]
    assert set(tools) == {"skse64", "abc", "gone"}
    assert tools["skse64"] == {"id": "skse64", "path": str(vortex.root / "game/skse64_loader.exe"),
                               "name": "SKSE", "custom": False}
    deployed = str(vortex.root / "game/Data/EasyNPC-0.9.6/EasyNPC.exe")
    # Works for the profile deployed so far, and the new file is not deployed yet.
    assert tools["abc"] == {"id": "abc", "path": str(own), "name": "Mine", "parameters": ["-x"]}
    assert tools["gone"]["path"] == deployed
    assert [item["action"] for item in result["modTools"]] == ["path corrected", "unchanged", "path corrected"]


def test_vortex_moves_a_working_tool_once_the_new_file_is_deployed(tmp_path):
    staging, game, own = tmp_path / "staging", tmp_path / "game", tmp_path / "own/EasyNPC.exe"
    deployed = game / "Data/EasyNPC.exe"
    for path in (staging / "Easy/EasyNPC.exe", own, deployed):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"MZ")
    entry = {"path": str(game), "tools": {"abc": {"path": str(own)}}}
    mods = {"Easy": {"type": "", "attributes": {"modId": 52313}, "installationPath": "Easy"}}
    patch, _results = mod_tools.vortex_tools_patch(GAME, entry, staging, mods, ["Easy"], LOG)
    assert patch == {"abc": {"path": str(deployed)}}


def test_an_entry_of_another_mo2_profile_stays_when_it_starts_the_same_file(tmp_path):
    root = _instance(tmp_path, "", (("New", 52313, "bin/EasyNPC.exe"), ("Old", 52313, "bin/EasyNPC.exe"),
                                    ("Older", 52313, "x/EasyNPC.exe")), "+New\n-Old\n-Older\n")
    text = _ini(root).replace("[Settings]", _executables(
        {"title": "A", "binary": (root / "mods/Old/bin/EasyNPC.exe").as_posix()},
        {"title": "B", "binary": (root / "mods/Older/x/EasyNPC.exe").as_posix()},
    ).replace("\n", "\r\n") + "[Settings]")
    (root / "ModOrganizer.ini").write_bytes(text.encode())
    assert _run(root) == [("EasyNPC.exe", "unchanged"), ("EasyNPC.exe", "path corrected")]


def test_vortex_starts_a_tool_from_the_staging_folder_if_the_list_says_so(tmp_path):
    mod_tools.ensure_tool_list().write_text("52313 | EasyNPC.exe | EasyNPC | true\n", "utf-8")
    vortex, game, _result = _to_vortex(tmp_path)
    (exe,) = vortex.staging.rglob("EasyNPC.exe")
    assert {key: tool["path"] for key, tool in game["tools"].items()} == {"mmt-52313-easynpc": str(exe)}


def _to_mo2(tmp_path):
    source, target = _source(tmp_path), _instance(tmp_path / "target", mods=())
    return target, transfer.import_bundle_to_mo2_profile(
        tmp_path / "p.mvtb", target, "New", LOG, include_mod_files=True, source_mods_root=source / "mods",
        bundle_data=_package(tmp_path, source))


def test_an_import_into_mo2_adds_the_tools(tmp_path):
    target, result = _to_mo2(tmp_path)
    assert {(item["exe"], item["action"]) for item in result["modTools"]} == {
        ("skse64_loader.exe", "added"), ("EasyNPC.exe", "added")}
    assert _ini(target).count("\\binary=") == 2


def test_a_problem_with_the_tools_does_not_break_the_transfer(tmp_path, monkeypatch, caplog):
    def fail(*_args, **_kwargs):
        raise PermissionError("ModOrganizer.ini is locked")
    monkeypatch.setattr(mod_tools, "register_mo2_tools", fail)
    _target, result = _to_mo2(tmp_path)
    assert result["targetProfile"] and "modTools" not in result
    assert "could not be added to MO2" in caplog.text


def test_summary_and_completion_window_name_the_changed_tools(tmp_path):
    context = start_run(tmp_path / "logs", "profile-transfer")
    root = _instance(tmp_path)
    for _ in range(2):  # the second run changes nothing and must not hide the first
        mod_tools.register_mo2_tools(root, root / "profiles/P", context.logger)
    finish_run(context, "success")
    notice = user_notifications_notice(context.run_dir, "For you:")
    assert notice.startswith("For you:\n- Tools added or corrected:\n    MO2: Skyrim Script Extender (SKSE64) (skse64_loader.exe) => added: ")
    assert "MO2: Skyrim Script Extender" in (context.run_dir / "summary.log").read_text(encoding="utf-8")
