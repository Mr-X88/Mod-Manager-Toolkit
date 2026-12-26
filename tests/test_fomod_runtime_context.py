from __future__ import annotations

import logging
from pathlib import Path

import pytest

from xml.etree import ElementTree as ET

from mo2_vortex_bridge.fomod_reconstruction import reconstruct_fomod_from_installed_files
from mo2_vortex_bridge.fomod_runtime_context import (
    _safe_relative,
    make_mo2_runtime_context_provider,
    make_vortex_runtime_context_provider,
)


def _config(*dependencies: str) -> ET.Element:
    body = "".join(dependencies)
    return ET.fromstring(f"<config><installSteps>{body}</installSteps></config>")


def test_runtime_context_is_skipped_when_module_config_uses_only_internal_flags(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "Default"
    profile.mkdir(parents=True)
    mods = tmp_path / "mods"
    mods.mkdir()
    provider = make_mo2_runtime_context_provider(profile, mods, logging.getLogger("test"))
    root = _config('<flagDependency flag="A" value="On"/>')
    assert provider(root) is None


def test_mo2_plugin_states_follow_profile_plugins_txt_and_do_not_guess_bare_mode(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "Default"
    profile.mkdir(parents=True)
    (profile / "modlist.txt").write_text("+Enabled Mod\n-Disabled Mod\n", encoding="utf-8")
    (profile / "plugins.txt").write_text("*Active.esp\nInactive.esp\nBareOnly.esp\n", encoding="utf-8")
    mods = tmp_path / "mods"
    (mods / "Enabled Mod").mkdir(parents=True)
    (mods / "Disabled Mod").mkdir(parents=True)
    (mods / "Enabled Mod" / "Active.esp").write_bytes(b"plugin")
    (mods / "Enabled Mod" / "Inactive.esp").write_bytes(b"plugin")
    (mods / "Enabled Mod" / "BareOnly.esp").write_bytes(b"plugin")
    (mods / "Disabled Mod" / "DisabledOnly.esp").write_bytes(b"plugin")
    provider = make_mo2_runtime_context_provider(profile, mods, logging.getLogger("test"))
    root = _config(
        '<fileDependency file="Active.esp" state="Active"/>',
        '<fileDependency file="Inactive.esp" state="Inactive"/>',
        '<fileDependency file="BareOnly.esp" state="Inactive"/>',
        '<fileDependency file="DisabledOnly.esp" state="Missing"/>',
    )
    context = provider(root)
    assert context is not None
    assert context["plugins"]["active.esp"] == "Active"
    assert context["plugins"]["inactive.esp"] == "Inactive"
    assert context["plugins"]["bareonly.esp"] == "Inactive"
    # The plugin only exists in a disabled mod and no effective game Data root
    # was supplied, so absence from the active profile remains Unknown.
    assert context["plugins"]["disabledonly.esp"] == "Unknown"


def test_mo2_regular_file_dependency_never_uses_inactive_state(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "Default"
    profile.mkdir(parents=True)
    (profile / "modlist.txt").write_text("-Disabled Mod\n", encoding="utf-8")
    mods = tmp_path / "mods"
    (mods / "Disabled Mod" / "meshes").mkdir(parents=True)
    (mods / "Disabled Mod" / "meshes" / "thing.nif").write_bytes(b"x")
    provider = make_mo2_runtime_context_provider(profile, mods, logging.getLogger("test"))
    context = provider(_config('<fileDependency file="meshes/thing.nif" state="Inactive"/>'))
    assert context is not None
    assert context["files"]["meshes/thing.nif"] == "Unknown"


def test_mo2_regular_file_in_enabled_mod_is_active(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "Default"
    profile.mkdir(parents=True)
    (profile / "modlist.txt").write_text("+Enabled Mod\n", encoding="utf-8")
    mods = tmp_path / "mods"
    (mods / "Enabled Mod" / "meshes").mkdir(parents=True)
    (mods / "Enabled Mod" / "meshes" / "thing.nif").write_bytes(b"x")
    provider = make_mo2_runtime_context_provider(profile, mods, logging.getLogger("test"))
    context = provider(_config('<fileDependency file="meshes/thing.nif" state="Active"/>'))
    assert context is not None
    assert context["files"]["meshes/thing.nif"] == "Active"


def test_vortex_adapter_uses_exact_profile_enabled_mods_and_profile_plugin_file(tmp_path: Path) -> None:
    user_data = tmp_path / "vortex"
    game_id = "skyrimse"
    profile_id = "profile-a"
    profile_dir = user_data / game_id / "profiles" / profile_id
    profile_dir.mkdir(parents=True)
    (profile_dir / "plugins.txt").write_text("*Active.esp\nInactive.esp\n", encoding="utf-8")
    staging = user_data / game_id / "mods" / "ExampleMod"
    (staging / "meshes").mkdir(parents=True)
    (staging / "meshes" / "thing.nif").write_bytes(b"x")
    state = {
        "appVersion": "1.14.2",
        "settings": {
            "profiles": {"activeProfileId": profile_id},
            "mods": {"installPath": {game_id: "{USERDATA}/{GAME}/mods"}},
            "gameMode": {"discovered": {game_id: {"path": str(tmp_path / "game")}}},
        },
        "persistent": {
            "profiles": {profile_id: {"id": profile_id, "gameId": game_id, "modState": {"mod-a": True}}},
            "mods": {game_id: {"mod-a": {"installationPath": "ExampleMod"}}},
        },
    }
    provider = make_vortex_runtime_context_provider(
        state, user_data, game_id, logging.getLogger("test"), profile_id=profile_id,
    )
    context = provider(_config(
        '<fileDependency file="Active.esp" state="Active"/>',
        '<fileDependency file="Inactive.esp" state="Inactive"/>',
        '<fileDependency file="meshes/thing.nif" state="Active"/>',
    ))
    assert context is not None
    assert context["plugins"]["active.esp"] == "Active"
    assert context["plugins"]["inactive.esp"] == "Inactive"
    assert context["files"]["meshes/thing.nif"] == "Active"
    assert context["runtimeContextProfileId"] == profile_id
    assert context["fommVersion"] == "1.14.2"
    assert context["runtimeContextCoverage"]["fommVersionAvailable"] is True


def test_vortex_inactive_profile_does_not_read_current_game_data_as_its_context(tmp_path: Path) -> None:
    user_data = tmp_path / "vortex"
    game_id = "skyrimse"
    profile_id = "profile-inactive"
    profile_dir = user_data / game_id / "profiles" / profile_id
    profile_dir.mkdir(parents=True)
    (profile_dir / "plugins.txt").write_text("*Active.esp\n", encoding="utf-8")
    game_data = tmp_path / "game" / "Data"
    (game_data / "meshes").mkdir(parents=True)
    (game_data / "meshes" / "only-current.nif").write_bytes(b"x")
    state = {
        "settings": {
            "profiles": {"activeProfileId": "profile-current"},
            "mods": {"installPath": {game_id: "{USERDATA}/{GAME}/mods"}},
            "gameMode": {"discovered": {game_id: {"path": str(tmp_path / "game")}}},
        },
        "persistent": {
            "profiles": {profile_id: {"id": profile_id, "gameId": game_id, "modState": {}}},
            "mods": {game_id: {}},
        },
    }
    provider = make_vortex_runtime_context_provider(
        state, user_data, game_id, logging.getLogger("test"), profile_id=profile_id,
    )
    context = provider(_config('<fileDependency file="meshes/only-current.nif" state="Missing"/>'))
    assert context is not None
    assert context["runtimeContextCoverage"]["gameDataRootAvailable"] is False
    assert context["files"]["meshes/only-current.nif"] == "Unknown"


def test_vortex_original_plugin_format_and_loadorder_only_entries_are_distinguished(tmp_path: Path) -> None:
    user_data = tmp_path / "vortex"
    game_id = "skyrim"
    profile_id = "profile-original"
    profile_dir = user_data / game_id / "profiles" / profile_id
    profile_dir.mkdir(parents=True)
    (profile_dir / "plugins.txt").write_text("ActiveOnly.esp\n", encoding="utf-8")
    (profile_dir / "loadorder.txt").write_text("ActiveOnly.esp\nInactiveOnly.esp\n", encoding="utf-8")
    staging = user_data / game_id / "mods" / "PluginFiles"
    staging.mkdir(parents=True)
    (staging / "ActiveOnly.esp").write_bytes(b"active")
    (staging / "InactiveOnly.esp").write_bytes(b"inactive")
    state = {
        "settings": {
            "profiles": {"activeProfileId": profile_id},
            "mods": {"installPath": {game_id: "{USERDATA}/{GAME}/mods"}},
            "gameMode": {"discovered": {game_id: {}}},
        },
        "persistent": {
            "profiles": {profile_id: {"id": profile_id, "gameId": game_id, "modState": {"mod-a": True}}},
            "mods": {game_id: {"mod-a": {"installationPath": "PluginFiles"}}},
        },
    }
    provider = make_vortex_runtime_context_provider(
        state, user_data, game_id, logging.getLogger("test"), profile_id=profile_id,
    )
    context = provider(_config(
        '<fileDependency file="ActiveOnly.esp" state="Active"/>',
        '<fileDependency file="InactiveOnly.esp" state="Inactive"/>',
    ))
    assert context is not None
    assert context["plugins"]["activeonly.esp"] == "Active"
    assert context["plugins"]["inactiveonly.esp"] == "Inactive"



def test_vortex_unknown_game_format_does_not_infer_loadorder_only_plugin_state(tmp_path: Path) -> None:
    from mo2_vortex_bridge.fomod_runtime_context import _read_plugin_states

    profile_dir = tmp_path / "unknown-game" / "profiles" / "profile-a"
    profile_dir.mkdir(parents=True)
    (profile_dir / "plugins.txt").write_text("", encoding="utf-8")
    (profile_dir / "loadorder.txt").write_text("Unclassified.esp\n", encoding="utf-8")

    states, read_ok, status = _read_plugin_states(
        profile_dir, manager="vortex", plugin_format=None,
    )
    assert read_ok is True
    assert status == "read_with_loadorder"
    assert states["unclassified.esp"] == "Unknown"

def test_runtime_context_rejects_absolute_and_parent_traversal_dependency_paths() -> None:
    assert _safe_relative("textures\\armor.nif") == "textures/armor.nif"
    assert _safe_relative("./textures/armor.nif") == "textures/armor.nif"
    assert _safe_relative("C:/Windows/win.ini") is None
    assert _safe_relative("/etc/passwd") is None
    assert _safe_relative("../../outside.txt") is None


def test_reconstruction_lazily_invokes_profile_runtime_context_provider(tmp_path: Path) -> None:
    import zipfile

    archive_path = tmp_path / "runtime-context-fomod.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Choice" type="SelectExactlyOne"><plugins>
<plugin name="Requires Active Master"><dependencies><dependencies operator="And">
<fileDependency file="Master.esp" state="Active" />
</dependencies></dependencies><files><file source="with-master.txt" destination="Data/result.txt" /></files></plugin>
<plugin name="Fallback"><files><file source="fallback.txt" destination="Data/result.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)
        archive.writestr("with-master.txt", b"conditional-choice")
        archive.writestr("fallback.txt", b"fallback-choice-longer")
    mod_dir = tmp_path / "Installed"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "result.txt").write_bytes(b"conditional-choice")

    calls: list[str] = []

    def provider(root: ET.Element) -> dict[str, object]:
        calls.append(root.tag)
        assert root.tag == "config"
        return {
            "plugins": {"master.esp": "Active"},
            "files": {},
            "runtimeContextSource": "test_profile",
            "runtimeContextCoverage": {"pluginReferenceCount": 1, "coveragePercent": 100.0},
        }

    result = reconstruct_fomod_from_installed_files(
        mod_dir, archive_path, logging.getLogger("test"), runtime_context_provider=provider,
    )
    assert calls == ["config"]
    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Requires Active Master"]


def test_mo2_runtime_context_uses_only_explicit_manager_executable_version(tmp_path: Path) -> None:
    profile = tmp_path / "profiles" / "Default"
    profile.mkdir(parents=True)
    (profile / "modlist.txt").write_text("+Enabled Mod\n", encoding="utf-8")
    mods = tmp_path / "mods"
    (mods / "Enabled Mod").mkdir(parents=True)
    provider = make_mo2_runtime_context_provider(
        profile, mods, logging.getLogger("test"), mod_manager_version="2.5.0",
    )
    context = provider(_config('<fommDependency version="2.0.0"/>'))
    assert context is not None
    assert context["fommVersion"] == "2.5.0"
    assert context["runtimeContextCoverage"]["fommVersionAvailable"] is True
    assert context["gameDependencyPolicy"] == "unknown"


def test_vortex_fallout4_plugin_format_marks_all_bare_entries_inactive_even_with_no_stars(tmp_path: Path) -> None:
    user_data = tmp_path / "vortex"
    game_id = "fallout4"
    profile_id = "profile-empty-active-set"
    profile_dir = user_data / game_id / "profiles" / profile_id
    profile_dir.mkdir(parents=True)
    (profile_dir / "plugins.txt").write_text("DisabledA.esp\nDisabledB.esp\n", encoding="utf-8")
    (profile_dir / "loadorder.txt").write_text("DisabledA.esp\nDisabledB.esp\n", encoding="utf-8")
    staging = user_data / game_id / "mods" / "Plugins"
    staging.mkdir(parents=True)
    (staging / "DisabledA.esp").write_bytes(b"a")
    (staging / "DisabledB.esp").write_bytes(b"b")
    state = {
        "settings": {
            "profiles": {"activeProfileId": profile_id},
            "mods": {"installPath": {game_id: "{USERDATA}/{GAME}/mods"}},
            "gameMode": {"discovered": {game_id: {}}},
        },
        "persistent": {
            "profiles": {profile_id: {"id": profile_id, "gameId": game_id, "modState": {"mod-a": True}}},
            "mods": {game_id: {"mod-a": {"installationPath": "Plugins"}}},
        },
    }
    provider = make_vortex_runtime_context_provider(
        state, user_data, game_id, logging.getLogger("test"), profile_id=profile_id,
    )
    context = provider(_config(
        '<fileDependency file="DisabledA.esp" state="Inactive"/>',
        '<fileDependency file="DisabledB.esp" state="Inactive"/>',
    ))
    assert context is not None
    assert context["plugins"]["disableda.esp"] == "Inactive"
    assert context["plugins"]["disabledb.esp"] == "Inactive"


def test_vortex_loadorder_only_game_files_are_active(tmp_path: Path) -> None:
    """Skyrim.esm is never in plugins.txt, yet MatchMaker requires it Active."""
    from mo2_vortex_bridge.fomod_runtime_context import _read_plugin_states

    (tmp_path / "plugins.txt").write_text("*Mod.esp\nOff.esp\n", encoding="utf-8")
    (tmp_path / "loadorder.txt").write_text(
        "Skyrim.esm\nDragonborn.esm\nccBGSSSE001-Fish.esm\n_ResourcePack.esl\nMod.esp\nOff.esp\nOld.esp\n",
        encoding="utf-8")

    states, _read, _status = _read_plugin_states(tmp_path, manager="vortex", plugin_format="fallout4")
    assert {name for name, state in states.items() if state == "Active"} == {
        "mod.esp", "skyrim.esm", "dragonborn.esm", "ccbgssse001-fish.esm", "_resourcepack.esl"}
    assert states["off.esp"] == states["old.esp"] == "Inactive"

    # Older games can disable their DLC, so only the main game file is certain.
    states, _read, _status = _read_plugin_states(tmp_path, manager="vortex", plugin_format="original")
    assert states["skyrim.esm"] == "Active"
    assert states["dragonborn.esm"] == "Inactive"


def test_mo2_provider_knows_the_game_folder_its_masters_and_overwrite(tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET

    root, game = tmp_path / "MO2", tmp_path / "Game"
    profile = root / "profiles" / "Main"
    for folder in (profile, root / "mods" / "Mod", root / "overwrite", game / "Data"):
        folder.mkdir(parents=True)
    (root / "ModOrganizer.ini").write_text(f"[General]\ngamePath=@ByteArray({str(game).replace(chr(92), chr(92) * 2)})\n",
                                           encoding="utf-8")
    (profile / "modlist.txt").write_text("+Mod\n", encoding="utf-8")
    (profile / "plugins.txt").write_text("*Mod.esp\nOff.esp\n", encoding="utf-8")
    for path in (game / "Data" / "Skyrim.esm", root / "mods" / "Mod" / "Mod.esp", root / "mods" / "Mod" / "Off.esp",
                 root / "overwrite" / "made.txt"):
        path.write_bytes(b"x")
    names = ("Skyrim.esm", "Mod.esp", "Off.esp", "Gone.esp", "made.txt", "gone.txt")
    config = ET.fromstring("<config><moduleDependencies>" + "".join(
        f'<fileDependency file="{name}" state="Active" />' for name in names) + "</moduleDependencies></config>")

    context = make_mo2_runtime_context_provider(profile, root / "mods", mo2_instance_root=root)(config)

    assert context["plugins"] == {"skyrim.esm": "Active", "mod.esp": "Active", "off.esp": "Inactive", "gone.esp": "Missing"}
    assert context["files"] == {"made.txt": "Active", "gone.txt": "Missing"}


def test_every_folder_of_the_profile_is_read_only_once(tmp_path: Path, monkeypatch) -> None:
    import os
    import xml.etree.ElementTree as ET
    from collections import Counter

    from mo2_vortex_bridge import fomod_runtime_context as module

    profile, mods = tmp_path / "profile", tmp_path / "mods"
    for folder in (profile, mods / "A" / "deep" / "er", mods / "B" / "Twice", tmp_path / "Data"):
        folder.mkdir(parents=True)
    (profile / "modlist.txt").write_text("+A\n+B\n", encoding="utf-8")
    (profile / "plugins.txt").write_text("*Deep.esp\n*Twice.esp\n", encoding="utf-8")
    for path in ("A/deep/er/Deep.esp", "A/deep/note.txt", "B/Twice/Twice.esp", "B/Twice.esp.txt"):
        (mods / path).write_bytes(b"x")
    (mods / "B" / "Twice" / "Other").mkdir()
    (mods / "B" / "Twice" / "Other" / "Twice.esp").write_bytes(b"x")
    reads: Counter[str] = Counter()
    scandir = os.scandir

    def counted(folder):
        reads[str(folder)] += 1
        return scandir(folder)

    provider = make_mo2_runtime_context_provider(profile, mods, game_data_dir=tmp_path / "Data")
    monkeypatch.setattr(module.os, "scandir", counted)
    names = ("Deep.esp", "Twice.esp", "Gone.esp", "Gone2.esp", "DEEP/Note.txt", "deep/gone.txt", "deep")
    config = ET.fromstring("<config><installSteps>" + "".join(
        f'<fileDependency file="{name}" state="Active" />' for name in names) + "</installSteps></config>")

    first, second = provider(config), provider(config)

    assert first == second
    assert first["plugins"] == {"deep.esp": "Active", "twice.esp": "Active", "gone.esp": "Missing", "gone2.esp": "Missing"}
    assert first["files"] == {"deep/note.txt": "Active", "deep/gone.txt": "Missing", "deep": "Missing"}
    # Once by name and once while looking for plugins, however many questions there are.
    assert max(reads.values()) <= 2


@pytest.mark.parametrize(("installed", "expected"), [(b"full", 0), (b"same", 1)])
def test_profile_is_read_only_if_the_files_do_not_decide(tmp_path: Path, installed: bytes, expected: int) -> None:
    import zipfile

    archive_path = tmp_path / "patches.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", """<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Patch" type="SelectExactlyOne"><plugins>
<plugin name="For Other"><files><file source="a" destination="a.txt" /></files><typeDescriptor><dependencyType>
<defaultType name="Optional" /><patterns><pattern><dependencies><fileDependency file="Other.esp" state="Active" />
</dependencies><type name="Recommended" /></pattern></patterns></dependencyType></typeDescriptor></plugin>
<plugin name="Plain"><files><file source="b" destination="a.txt" /></files></plugin>
<plugin name="Full"><files><file source="c" destination="a.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>""")
        archive.writestr("a", b"same")
        archive.writestr("b", b"same")
        archive.writestr("c", b"full")
    folder = tmp_path / "Mod"
    folder.mkdir()
    (folder / "a.txt").write_bytes(installed)
    calls = []

    def provider(root: ET.Element) -> dict[str, object]:
        calls.append(root)
        return {"plugins": {"other.esp": "Missing"}, "files": {}}

    result = reconstruct_fomod_from_installed_files(folder, archive_path, runtime_context_provider=provider)

    assert len(calls) == expected
    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == (["For Other"] if expected else ["Full"])
