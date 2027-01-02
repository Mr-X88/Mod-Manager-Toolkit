"""The Toolkit installs archives itself, with the result MO2 and Vortex would give."""
from __future__ import annotations

import gc
import contextlib
import hashlib
import json
import logging
import subprocess
import zipfile

import pytest

from mo2_vortex_bridge import archive_installer, transfer_gui, vortex_database
from mo2_vortex_bridge.archive_installer import (
    SKIP_ALL, Mo2Target, VortexTarget, install_archives, remove_installed_folders, retire_manager_queue,
)
from mo2_vortex_bridge.archive_layout import (
    CannotInstall, plan_fomod_archive, plan_plain_archive, plugin_context, read_installer,
)
from mo2_vortex_bridge.fomod_wizard import FomodWizard, vortex_choices
from mo2_vortex_bridge.selection import DEFAULT_SELECTION
from mo2_vortex_bridge.worker_runtime import OperationCancelled
from test_transfer_options_take_effect import DOMAIN, GAME, LOG, _mo2, _Vortex

ROWS = [["archive_filename"], ["name"]]


@pytest.fixture(autouse=True)
def _free_windows_of_earlier_tests():
    """Tk aborts Python if a worker thread is the one that frees a closed window."""
    gc.collect()


@pytest.fixture(autouse=True)
def _no_program_is_started(monkeypatch):
    start = subprocess.Popen.__init__

    def refuse(self, args, *rest, **options):
        if "7z" not in str(args[0]).casefold():
            raise AssertionError(f"a program was started: {args}")
        start(self, args, *rest, **options)
    monkeypatch.setattr(subprocess.Popen, "__init__", refuse)


def _zip(path, files):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data if isinstance(data, (bytes, str)) else b"x")
    return path


def _plain(tmp_path, names, manager, game=GAME, **options):
    archive, config, _root = read_installer(_zip(tmp_path / "a.zip", dict.fromkeys(names, b"x")))
    assert config is None
    return set(plan_plain_archive(archive, manager, game, **options).files)


# -- archives without installer --------------------------------------------------

@pytest.mark.parametrize("names, vortex, mo2", [
    (["a.esp", "textures/t.dds"], {"a.esp", "textures/t.dds"}, {"a.esp", "textures/t.dds"}),
    (["Mod 1.0/a.esp", "Mod 1.0/meshes/m.nif"], {"a.esp", "meshes/m.nif"}, {"a.esp", "meshes/m.nif"}),
    (["Data/a.esp", "Data/scripts/s.pex"], {"a.esp", "scripts/s.pex"}, {"a.esp", "scripts/s.pex"}),
    # The text beside the Data folder stays with Vortex and with MO2.
    (["Data/a.esp", "Readme.txt"], {"a.esp", "Readme.txt"}, {"a.esp", "Readme.txt"}),
    (["Mod/Sub/SKSE/Plugins/x.dll"], {"SKSE/Plugins/x.dll"}, {"SKSE/Plugins/x.dll"}),
])
def test_plain_archive(tmp_path, names, vortex, mo2):
    assert _plain(tmp_path, names, "Vortex") == vortex
    assert _plain(tmp_path, names, "MO2") == mo2


def test_plain_archive_with_two_variants_is_not_guessed_for_mo2(tmp_path):
    with pytest.raises(CannotInstall, match="several variants"):
        _plain(tmp_path, ["1K/textures/t.dds", "2K/textures/t.dds"], "MO2")


def test_variants_from_vortex_get_the_files_they_have_there(tmp_path):
    names = ["Bear/With/Data/bear.esp", "Bear/Without/Data/bear.esp", "Readme.txt"]
    expected = {"bear.esp", "Bear/Without/Data/bear.esp", "Readme.txt"}
    assert _plain(tmp_path, names, "Vortex") == expected
    assert _plain(tmp_path, names, "MO2", source_manager="vortex") == expected
    with pytest.raises(CannotInstall, match="several variants"):
        _plain(tmp_path, names, "MO2", source_manager="mo2")


def test_pictures_beside_one_data_folder_are_no_second_variant(tmp_path):
    names = ["Mod/Data/Meshes/m.nif", "Mod/Data/a.esp", "Mod/Screenshots/a.jpg"]
    assert _plain(tmp_path, names, "MO2") == {"Meshes/m.nif", "a.esp", "Mod/Screenshots/a.jpg"}


def test_variant_archive_from_vortex_is_installed_into_mo2(tmp_path):
    root = _mo2(tmp_path / "MO2", filled=False)
    archive = _zip(tmp_path / "v.zip", {"1K/textures/t.dds": b"one", "2K/textures/t.dds": b"two"})
    manifest = {"game": {"domain": DOMAIN}, "source": {"manager": "Vortex"}}
    plan = archive_installer._plan({"archivePath": str(archive)}, {}, Mo2Target(root, manifest, LOG), {}, None, LOG)
    assert plan.files == {"textures/t.dds": "1K/textures/t.dds", "2K/textures/t.dds": "2K/textures/t.dds"}


def test_root_mod_keeps_its_data_folder(tmp_path):
    names = ["skse64_2_0/skse64_loader.exe", "skse64_2_0/Data/scripts/s.pex"]
    assert _plain(tmp_path, names, "Vortex", root_mod=True) == {"skse64_loader.exe", "Data/scripts/s.pex"}


def test_morrowind_data_files_folder(tmp_path):
    assert _plain(tmp_path, ["Data Files/a.esp"], "Vortex", "morrowind") == {"a.esp"}


@pytest.mark.parametrize("files, message", [
    ({"fomod/script.cs": b"x", "a.esp": b"x"}, "C# installer script"),
    ({"a/fomod/ModuleConfig.xml": "<config/>", "b/fomod/ModuleConfig.xml": "<config/>"}, "more than one FOMOD"),
])
def test_installer_that_cannot_be_used(tmp_path, files, message):
    with pytest.raises(CannotInstall, match=message):
        read_installer(_zip(tmp_path / "a.zip", files))


# -- FOMOD -----------------------------------------------------------------------

def _config(steps="", required="", conditional=""):
    return (f"<config><moduleName>M</moduleName><requiredInstallFiles>{required}</requiredInstallFiles>"
            f'<installSteps order="Explicit">{steps}</installSteps>'
            f"<conditionalFileInstalls><patterns>{conditional}</patterns></conditionalFileInstalls></config>")


def _step(name, *groups, visible=""):
    return (f'<installStep name="{name}">{visible}<optionalFileGroups order="Explicit">{"".join(groups)}'
            "</optionalFileGroups></installStep>")


def _group(name, kind, *plugins):
    return f'<group name="{name}" type="{kind}"><plugins order="Explicit">{"".join(plugins)}</plugins></group>'


def _option(name, files="", kind="Optional", flag=""):
    flags = f'<conditionFlags><flag name="{flag}">On</flag></conditionFlags>' if flag else ""
    return (f'<plugin name="{name}"><description>About {name}</description><files>{files}</files>{flags}'
            f'<typeDescriptor><type name="{kind}"/></typeDescriptor></plugin>')


def _file(source, target, priority=0, **extra):
    more = "".join(f' {key}="{value}"' for key, value in extra.items())
    return f'<file source="{source}" destination="{target}" priority="{priority}"{more}/>'


def _fomod(tmp_path, xml, files, answers, manager, context=None):
    archive, config, root = read_installer(
        _zip(tmp_path / f"{manager}.zip", {"Wrap/fomod/ModuleConfig.xml": xml, **{f"Wrap/{name}": b"x" for name in files}}))
    wizard = FomodWizard(root, context)
    for index, page in enumerate(wizard.pages):
        wizard.prepare(index)
        for group in page.groups:
            for number, option in enumerate(group.options):
                wizard.choose(index, group, number, option.name in answers)
    plan = plan_fomod_archive(archive, config, root, wizard.answers(), manager, GAME, context)
    return {target: member.removeprefix("Wrap/") for target, member in plan.files.items()}


def test_fomod_priorities_differ_like_in_the_managers(tmp_path):
    xml = _config(
        _step("S", _group("G", "SelectAny", _option("A", _file("z.txt", "same.txt") + _file("p.txt", "prio.txt", 5)),
                          _option("B", _file("a.txt", "same.txt") + _file("q.txt", "prio.txt", 1)))),
        required=_file("r.txt", "prio.txt", 9))
    files = ("z.txt", "a.txt", "p.txt", "q.txt", "r.txt")
    # Equal priority: the last one in the XML for MO2, the greater path for Vortex.
    assert _fomod(tmp_path, xml, files, {"A", "B"}, "MO2") == {"same.txt": "a.txt", "prio.txt": "r.txt"}
    # Vortex installs required files first, so every option overwrites them.
    assert _fomod(tmp_path, xml, files, {"A", "B"}, "Vortex") == {"same.txt": "z.txt", "prio.txt": "p.txt"}


def test_fomod_data_folder_is_only_removed_by_vortex(tmp_path):
    xml = _config(required=_file("a.esp", r"Data\a.esp"))
    assert set(_fomod(tmp_path, xml, ("a.esp",), set(), "Vortex")) == {"a.esp"}
    assert set(_fomod(tmp_path, xml, ("a.esp",), set(), "MO2")) == {"Data/a.esp"}


def test_fomod_conditional_files_and_always_install(tmp_path):
    condition = '<pattern><dependencies><flagDependency flag="F" value="On"/></dependencies><files>{}</files></pattern>'
    xml = _config(
        _step("S", _group("G", "SelectExactlyOne", _option("A", _file("a.txt", "a.txt"), flag="F"),
                          _option("B", _file("b.txt", "b.txt") + _file("k.txt", "k.txt", alwaysInstall="true")))),
        conditional=condition.format(_file("c.txt", "c.txt")))
    files = ("a.txt", "b.txt", "c.txt", "k.txt")
    for manager in ("MO2", "Vortex"):
        assert set(_fomod(tmp_path, xml, files, {"A"}, manager)) == {"a.txt", "c.txt", "k.txt"}
        assert set(_fomod(tmp_path, xml, files, {"B"}, manager)) == {"b.txt", "k.txt"}


def test_plugin_condition_uses_the_transferred_profile(tmp_path):
    condition = ('<pattern><dependencies><fileDependency file="{}" state="Active"/></dependencies>'
                 "<files>{}</files></pattern>")
    xml = _config(required=_file("r.txt", "r.txt"), conditional=condition.format("On.esp", _file("a.txt", "a.txt"))
                  + condition.format("Off.esp", _file("b.txt", "b.txt"))
                  + condition.format("Gone.esp", _file("c.txt", "c.txt")))
    files = ("r.txt", "a.txt", "b.txt", "c.txt")
    listed = plugin_context({"settings": {"pluginsTxt": "*On.esp\nOff.esp\n"}}, "Vortex")
    assert set(_fomod(tmp_path, xml, files, set(), "Vortex", listed)) == {"r.txt", "a.txt"}
    with pytest.raises(CannotInstall, match="could not be checked"):
        _fomod(tmp_path, xml, files, set(), "Vortex", plugin_context({}, "Vortex"))


def test_game_plugins_are_known_without_a_plugin_list():
    """Vortex leaves plugins.txt empty for a profile that was never deployed."""
    profile = {"settings": {"pluginsTxt": "# Automatically generated by Vortex\n"},
               "pluginOrder": ["Skyrim.esm", "Dawnguard.esm", "ccBGSSSE041-NetchLeather.esl", "Mod.esp"]}
    plugins = plugin_context(profile, "Vortex", None, DOMAIN)["plugins"]
    assert {name: plugins.get(name) for name in (
        "dawnguard.esm", "ccbgssse041-netchleather.esl", "ccbgssse001-fish.esm", "gone.esp", "mod.esp")} == {
        "dawnguard.esm": "Active", "ccbgssse041-netchleather.esl": "Active", "ccbgssse001-fish.esm": "Missing",
        "gone.esp": "Missing", "mod.esp": None}


def test_plugin_lists_of_a_vortex_package_reach_the_installer(tmp_path):
    """A Vortex profile keeps its plugin lists as files in the package, not in the profile record."""
    order = "profile-data/plugin-order/"
    files = {order + "plugins.txt": b"# Vortex\r\n", order + "loadorder.txt": b"# Vortex\r\nSkyrim.esm\r\n"}
    profile = {"pluginOrder": [], "settings": {}, "extensions": {
        "transferBridge": {"profileData": {"pluginOrderFiles": sorted(files)}}}}
    xml = _config(required='<file source="a.esp" destination="a.esp"/>', conditional=(
        '<pattern><dependencies><fileDependency file="Other.esp" state="Active"/></dependencies>'
        '<files><file source="patch.esp" destination="patch.esp"/></files></pattern>'))
    archive = _zip(tmp_path / "m.zip", {"fomod/ModuleConfig.xml": xml, "a.esp": b"a", "patch.esp": b"p"})
    for name, package_files, status in (("Known", files, "completed"), ("Unknown", {}, "failed")):
        target = Mo2Target(_mo2(tmp_path / name, filled=False), {}, LOG)
        done = install_archives([_job("M", archive)], target, {"profiles": [profile]}, LOG, package_files=package_files)
        assert done["jobs"][0]["status"] == status, done["jobs"][0].get("error")
    assert sorted(path.name for path in (tmp_path / "Known" / "mods" / "M").glob("*.esp")) == ["a.esp"]


def _wizard_config():
    visible = '<visible><flagDependency flag="F" value="On"/></visible>'
    return _config(
        _step("One", _group("Body", "SelectExactlyOne", _option("Low", _file("low.txt", "x.txt")),
                            _option("High", _file("high.txt", "x.txt"), flag="F")))
        + _step("Two", _group("Extra", "SelectAtLeastOne", _option("P", _file("p.txt", "p.txt"), "NotUsable"),
                              _option("Q", _file("q.txt", "q.txt")), _option("R", _file("r.txt", "r.txt"), "Recommended"))
                , visible=visible))


def _root(tmp_path, xml=None):
    return read_installer(_zip(tmp_path / "w.zip", {"fomod/ModuleConfig.xml": xml or _wizard_config()}))[2]


def test_wizard_follows_the_rules_of_the_installer(tmp_path):
    root = _root(tmp_path)
    wizard = FomodWizard(root)
    assert wizard.needs_answers and wizard.neighbour(-1, 1) == 0
    wizard.prepare(0)
    (body,), (extra,) = wizard.pages[0].groups, wizard.pages[1].groups
    assert body.chosen == {0} and wizard.neighbour(0, 1) is None, "the second page depends on High"
    wizard.choose(0, body, 1)
    assert body.chosen == {1} and wizard.neighbour(0, 1) == 1
    wizard.prepare(1)
    assert extra.chosen == {2} and wizard.kinds(1, extra) == ["notusable", "optional", "recommended"]
    wizard.choose(1, extra, 0)
    assert extra.chosen == {2}
    wizard.choose(1, extra, 2, False)
    assert wizard.problem(1) is extra
    wizard.choose(1, extra, 1)
    assert wizard.problem(1) is None
    answers = wizard.answers()
    assert [group["plugins"] for step in answers["steps"] for group in step["groups"]] == [["High"], ["Q"]]
    assert vortex_choices(root, answers) == {"type": "fomod", "options": [
        {"name": "One", "groups": [{"name": "Body", "choices": [{"name": "High", "idx": 1}]}]},
        {"name": "Two", "groups": [{"name": "Extra", "choices": [{"name": "Q", "idx": 1}]}]}]}
    wizard.choose(0, body, 0)
    assert wizard.answers()["steps"][1]["groups"][0]["plugins"] == [], "a hidden page installs nothing"


def test_vortex_gets_the_exact_names_and_its_group_order(tmp_path):
    from mo2_vortex_bridge.vortex_archive_installer import build_vortex_native_fomod_choices

    xml = _config(_step("Page ", _group("B ", "SelectAny", _option("Two ")), _group("A", "SelectAny", _option("One")))
                  ).replace('<optionalFileGroups order="Explicit">', "<optionalFileGroups>")
    expected = {"type": "fomod", "options": [{"name": "Page ", "groups": [
        {"name": "A", "choices": []}, {"name": "B ", "choices": [{"name": "Two ", "idx": 0}]}]}]}
    root = _root(tmp_path, xml)
    wizard = FomodWizard(root)
    wizard.prepare(0)
    wizard.choose(0, wizard.pages[0].groups[0], 0)
    assert vortex_choices(root, wizard.answers()) == expected
    saved = {"selectionState": "known", "selections": [
        {"stepName": "Page", "groupName": "B", "selectedPlugins": ["Two"]},
        {"stepName": "Page", "groupName": "A", "selectedPlugins": []}]}
    assert build_vortex_native_fomod_choices(saved, tmp_path / "w.zip") == (expected, None)


def test_wizard_starts_with_the_saved_part_of_a_choice(tmp_path):
    saved = {"selections": [{"stepName": "One", "groupName": "Body", "selectedPlugins": ["High"]}]}
    wizard = FomodWizard(_root(tmp_path), None, saved)
    wizard.prepare(0)
    assert wizard.pages[0].groups[0].chosen == {1}


def test_wizard_window(tmp_path, monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    from mo2_vortex_bridge.fomod_wizard_ui import show_fomod_wizard

    try:
        parent = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    parent.withdraw()
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda self: None)

    def press(window, text):
        def every(widget):
            for child in widget.winfo_children():
                yield child
                yield from every(child)
        window.update()
        next(item for item in every(window) if isinstance(item, (ttk.Button, ttk.Radiobutton, ttk.Checkbutton))
             and str(item["text"]).startswith(text)).invoke()

    def run(*presses):
        monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self, _window=None: [press(self, item) for item in presses])
        return show_fomod_wizard(parent, {"modName": "M"}, FomodWizard(_root(tmp_path)), lambda key: key)
    try:
        answers = run("High", "fomod_wizard_next", "R", "fomod_wizard_install", "Q", "fomod_wizard_back",
                      "fomod_wizard_next", "fomod_wizard_install")
        assert [group["plugins"] for step in answers["steps"] for group in step["groups"]] == [["High"], ["Q"]]
        assert run("fomod_wizard_skip") is None
        assert run("fomod_wizard_skip_all") == SKIP_ALL
    finally:
        parent.destroy()


# -- installation ----------------------------------------------------------------

def _mo2_target(tmp_path):
    root = _mo2(tmp_path / "target", filled=False)
    return root, Mo2Target(root, {"game": {"domain": DOMAIN}}, LOG)


def _fomod_plus(folder):
    from mo2_vortex_bridge.companion import _read_ini
    saved = json.loads(_read_ini(folder / "meta.ini")["Plugins"]["fomod%20plus\\fomod"])
    return [group["plugins"] for step in saved["steps"] for group in step["groups"]]


def _job(name, path, **extra):
    return {"jobId": name, "sourceModRef": name, "sourceModName": name, "modName": name,
            "archivePath": str(path) if path else None, "fomodArchiveInstallerMode": True, **extra}


def test_mods_are_installed_into_mo2(tmp_path):
    root, target = _mo2_target(tmp_path)
    good = _zip(tmp_path / "Good.zip", {"Good/a.esp": b"plugin", "Good/meta.ini": b"foreign"})
    broken = tmp_path / "Broken.zip"
    broken.write_bytes(b"no archive")
    fomod = _zip(tmp_path / "Fomod.zip", {"fomod/ModuleConfig.xml": _wizard_config(), "low.txt": b"low",
                                          "high.txt": b"high", "p.txt": b"p", "q.txt": b"q", "r.txt": b"r"})
    saved = {"installerType": "fomod", "selectionState": "known", "selections": [
        {"stepName": "One", "groupName": "Body", "groupType": "SelectExactlyOne", "selectedPlugins": ["High"]},
        {"stepName": "Two", "groupName": "Extra", "groupType": "SelectAtLeastOne", "selectedPlugins": ["Q"]}]}
    created = []
    result = install_archives(
        [_job("Good", good, nexusModId=7, nexusFileId=8), _job("Broken", broken), _job("Absent", None),
         _job("Fomod", fomod)],
        target, {"mods": [{"id": "Good", "version": "1.2"}, {"id": "Fomod", "fomod": saved}]}, LOG,
        ask_fomod=lambda *_a: pytest.fail("the saved choice is complete"), created_folders=created)
    assert {job["modName"]: job["status"] for job in result["jobs"]} == {
        "Good": "completed", "Broken": "failed", "Absent": "download_required", "Fomod": "completed"}
    mods = root / "mods"
    assert sorted(path.name for path in mods.iterdir()) == ["Fomod", "Good"]
    assert sorted(created) == [str(mods / "Fomod"), str(mods / "Good")]
    assert (mods / "Good" / "a.esp").read_bytes() == b"plugin"
    meta = (mods / "Good" / "meta.ini").read_text(encoding="utf-8")
    assert "foreign" not in meta and "modid=7" in meta and f"installationFile={good.resolve().as_posix()}" in meta
    assert (mods / "Fomod" / "x.txt").read_bytes() == b"high"
    assert (mods / "Fomod" / "q.txt").is_file() and not (mods / "Fomod" / "r.txt").exists()
    text = (mods / "Fomod" / "meta.ini").read_text(encoding="utf-8")
    assert r'FOMOD%20Plus\fomod="{\"steps\":[' in text, "the form in which MO2 can read it"
    assert _fomod_plus(mods / "Fomod") == [["High"], ["Q"]]
    remove_installed_folders(created, LOG)
    assert not list(mods.iterdir())


@pytest.mark.parametrize("answer", [None, SKIP_ALL, "answers"])
def test_missing_choice_is_asked_for(tmp_path, answer):
    root, target = _mo2_target(tmp_path)
    archive = _zip(tmp_path / "F.zip", {"fomod/ModuleConfig.xml": _wizard_config(), "low.txt": b"low"})
    asked = []

    def ask(job, wizard):
        asked.append(job["modName"])
        if answer != "answers":
            return answer
        wizard.prepare(0)
        return wizard.answers()
    result = install_archives([_job("A", archive), _job("B", archive)], target, {}, LOG, ask_fomod=ask)
    assert asked == (["A"] if answer == SKIP_ALL else ["A", "B"])
    assert {job["status"] for job in result["jobs"]} == {"completed" if answer == "answers" else "failed"}
    assert len(list((root / "mods").iterdir())) == (2 if answer == "answers" else 0)


def _source(tmp_path, files):
    for name, data in files.items():
        path = tmp_path / "source" / "Mod" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return tmp_path / "source", {"source": {"manager": "MO2"}, "mods": [
        {"id": "Mod", "name": "Mod", "extensions": {"mo2": {"sourceFolderName": "Mod"}}}]}


@pytest.mark.parametrize("archive", [
    {"1K/textures/t.dds": b"small", "2K/textures/t.dds": b"large!"},
    {"fomod/script.cs": b"code", "1K/textures/t.dds": b"small", "2K/textures/t.dds": b"large!"},
    {"a/fomod/ModuleConfig.xml": b"<config/>", "b/fomod/ModuleConfig.xml": b"<config/>", "opt/textures/t.dds": b"large!"},
])
def test_installed_files_of_the_source_decide_what_the_archive_leaves_open(tmp_path, archive):
    """The user is not told about a problem that the data of the source already solves."""
    source, manifest = _source(tmp_path, {"textures/t.dds": b"large!", "meta.ini": b"x", "added later.txt": b"mine"})
    root, target = _mo2_target(tmp_path)
    jobs = [_job("Mod", _zip(tmp_path / "v.zip", archive))]
    result = install_archives(jobs, target, manifest, LOG, source_mods_root=source)
    assert result["jobs"][0]["status"] == "completed", result
    mod = root / "mods" / "Mod"
    assert (mod / "textures" / "t.dds").read_bytes() == b"large!"
    assert sorted(path.name for path in mod.rglob("*") if path.is_file()) == ["meta.ini", "t.dds"]


@pytest.mark.parametrize("installed", [
    {"textures/t.dds": b"edited by the user"},  # both variants are possible
    {"other.txt": b"nothing of this archive"}, {}])
def test_variant_stays_open_without_proof_in_the_source(tmp_path, installed):
    source, manifest = _source(tmp_path, installed)
    _root, target = _mo2_target(tmp_path)
    archive = _zip(tmp_path / "v.zip", {"1K/textures/t.dds": b"small", "2K/textures/t.dds": b"large!"})
    job = install_archives([_job("Mod", archive)], target, manifest, LOG, source_mods_root=source)["jobs"][0]
    assert (job["status"], job["error"]) == ("failed", "the archive contains several variants without an installer")


@pytest.mark.parametrize("answer", [None, SKIP_ALL])
def test_skipped_mod_is_not_installed_from_the_source(tmp_path, answer):
    source, manifest = _source(tmp_path, {"x.txt": b"low"})
    root, target = _mo2_target(tmp_path)
    archive = _zip(tmp_path / "F.zip", {"fomod/ModuleConfig.xml": _wizard_config(), "low.txt": b"low"})
    jobs = [_job("First", archive), _job("Mod", archive)]
    result = install_archives(jobs, target, manifest, LOG, ask_fomod=lambda *_a: answer, source_mods_root=source)
    assert {job["status"] for job in result["jobs"]} == {"failed"}
    assert not list((root / "mods").iterdir())


@pytest.mark.parametrize("name, options", [
    ("Umlaut ä.7z", []), ("Deflate64.zip", ["-tzip", "-mm=Deflate64"])])
def test_archives_for_seven_zip(tmp_path, name, options):
    from mo2_vortex_bridge.vortex_files import _find_seven_zip_executable

    program = _find_seven_zip_executable()
    if not program:
        pytest.skip("7-Zip is not installed")
    content = {"textures/t ö.dds": b"abc" * 9000, "a.esp": b"plugin", "scripts/@s.pex": b"s"}
    folder = tmp_path / "in"
    for file, data in content.items():
        (folder / file).parent.mkdir(parents=True, exist_ok=True)
        (folder / file).write_bytes(data)
    subprocess.run([str(program), "a", *options, str(tmp_path / name), "."], cwd=folder, check=True, capture_output=True)
    root, target = _mo2_target(tmp_path)
    result = install_archives([_job("M", tmp_path / name)], target, {}, LOG)
    assert result["jobs"][0]["status"] == "completed", result
    for file, data in content.items():
        assert (root / "mods" / "M" / file).read_bytes() == data


def test_existing_folder_is_never_changed(tmp_path):
    root, target = _mo2_target(tmp_path)
    (root / "mods" / "Mine").mkdir()
    (root / "mods" / "Mine" / "own.txt").write_text("own", encoding="utf-8")
    result = install_archives([_job("Mine", _zip(tmp_path / "m.zip", {"a.esp": b"x"}))], target, {}, LOG)
    assert result["jobs"][0]["status"] == "failed"
    assert [path.name for path in (root / "mods" / "Mine").iterdir()] == ["own.txt"]
    assert [path.name for path in (root / "mods").iterdir()] == ["Mine"]


def test_cancelling_removes_everything_that_was_installed(tmp_path, monkeypatch):
    root, target = _mo2_target(tmp_path)
    monkeypatch.setattr(archive_installer, "_WORKERS", 1)
    jobs = [_job(name, _zip(tmp_path / f"{name}.zip", {"a.esp": b"x"})) for name in "ABC"]
    created = ["earlier"]

    def check():
        if len(created) > 1:
            raise OperationCancelled("cancelled")
    with pytest.raises(OperationCancelled):
        install_archives(jobs, target, {}, LOG, created_folders=created, cancel_check=check)
    assert created == ["earlier"] and not list((root / "mods").iterdir())


@pytest.mark.parametrize("finished", [True, False])
def test_old_job_list_is_ended(tmp_path, finished):
    path = tmp_path / "queue.json"
    before = {"createdBy": "Mod Manager Toolkit", "finished": finished, "autoStart": True,
              "jobs": [{"status": "completed"}, {"status": "queued"}]}
    path.write_text(json.dumps(before), encoding="utf-8")
    retire_manager_queue(path, LOG)
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after == before if finished else (
        after["finished"] and not after["autoStart"]
        and [job["status"] for job in after["jobs"]] == ["completed", "cancelled"])


def _enter_website(root, name):
    """Enter a website for a mod, as MO2 saves it, and return its address."""
    page = "https://www.loverslab.com/files/file/1-example/"
    meta = root / "mods" / name / "meta.ini"
    text = meta.read_text(encoding="utf-8")
    assert "[General]" in text
    meta.write_text(text.replace("[General]", f"[General]\nurl={page}\nhasCustomURL=true", 1), encoding="utf-8")
    return page


def _page_links(plan):
    preflight = plan["archivePreflightPlan"]
    return {item["name"]: item["modPageUrl"]
            for items in (*preflight["categories"].values(), preflight["blockedManual"]) for item in items}


def test_vortex_profile_transfer_installs_the_archives(tmp_path):
    """Plan, installation and second pass, as the Profile Transfer runs them."""
    source, vortex = _mo2(tmp_path / "source"), _Vortex(tmp_path / "vortex")
    _zip(source / "downloads" / "Alpha-100.zip", {"Alpha/Data/alpha.esp": b"TES4", "Alpha/Data/textures/t.dds": b"t"})
    # The choice is not saved in the source; its installed files show that it was High.
    _zip(source / "downloads" / "Beta-101.zip", {
        "fomod/ModuleConfig.xml": _wizard_config(), "low.txt": b"low", "high.txt": b"high", "q.txt": b"qq", "r.txt": b"r"})
    (source / "mods" / "Beta" / "x.txt").write_bytes(b"high")
    (source / "mods" / "Beta" / "q.txt").write_bytes(b"qq")
    page = _enter_website(source, "Beta")
    selection = {**DEFAULT_SELECTION, "mod_files": False}
    package = tmp_path / "p.mvtb"
    transfer_gui.export_mo2_bundle(source, "P", DOMAIN, package, LOG, source / "downloads", selection=selection,
                                   preserve_matching_identity=True)
    from mo2_vortex_bridge.bundle import read_bundle_contents
    from mo2_vortex_bridge.vortex_direct import build_post_install_mod_matching_scope

    def transfer(**options):
        return vortex_database.migrate_mo2_profile_to_vortex_direct_db(
            package, source, vortex.user, "N", GAME, LOG, selection=selection, include_mod_files=False,
            matching_rows=ROWS, source_download_directory=source / "downloads",
            db_factory=vortex.db, platform_name="nt", runner=lambda *_a, **_k: None, **options)

    with vortex.on():
        plan = transfer(archive_file_installer=True, fomod_archive_file_installer_mode=True)
        assert plan["operation"] == "vortex_archive_installation_pending"
        links = _page_links(plan)
        assert links["Beta"] == page and "nexusmods.com" in links["Alpha"]
        assert "mods" not in vortex.state()["persistent"], "nothing is written before the installation"
        created = []
        done = install_archives(
            plan["archiveInstallQueueJobs"], VortexTarget(vortex.user, GAME, LOG, selection, db_factory=vortex.db),
            read_bundle_contents(package)[0], LOG, created_folders=created)
        keys = {job["sourceModName"]: job.get("installedModId") for job in done["jobs"]}
        assert {name for name, key in keys.items() if key} == {"Alpha", "Beta"}, [job.get("error") for job in done["jobs"]]
        assert (vortex.staging / keys["Alpha"] / "alpha.esp").read_bytes() == b"TES4"
        assert (vortex.staging / keys["Alpha"] / "textures" / "t.dds").is_file()
        assert (vortex.staging / keys["Beta"] / "x.txt").read_bytes() == b"high"
        assert len(created) == 2 and len(list(vortex.staging.iterdir())) == 2
        transfer(preserve_native_fomod_refs=[job["sourceModRef"] for job in done["jobs"] if job.get("installedModId")],
                 fomod_version_matching=False,
                 post_install_matching_scope_by_ref=build_post_install_mod_matching_scope(plan, done))
    mods = vortex.state()["persistent"]["mods"][GAME]
    assert set(mods) == {keys["Alpha"], keys["Beta"]}
    assert mods[keys["Beta"]]["attributes"]["installerChoices"]["options"][0]["groups"][0]["choices"] == [
        {"name": "High", "idx": 1}]
    assert {mod["state"] for mod in mods.values()} == {"installed"}
    states = vortex.profile()[1]["modState"]
    assert {key for key, value in states.items() if value["enabled"]} == set(mods)


def test_mo2_profile_transfer_keeps_the_fomod_choice(tmp_path):
    from mo2_vortex_bridge import transfer

    source, target = _mo2(tmp_path / "source"), _mo2(tmp_path / "target", filled=False)
    _zip(source / "downloads" / "Beta-101.zip", {
        "fomod/ModuleConfig.xml": _wizard_config(), "low.txt": b"low", "high.txt": b"high", "q.txt": b"qq", "r.txt": b"r"})
    (source / "mods" / "Beta" / "x.txt").write_bytes(b"high")
    (source / "mods" / "Beta" / "q.txt").write_bytes(b"qq")
    page = _enter_website(source, "Beta")
    package = tmp_path / "p.mvtb"
    selection = {**DEFAULT_SELECTION, "mod_files": False}
    transfer_gui.export_mo2_bundle(source, "P", DOMAIN, package, LOG, source / "downloads", selection=selection,
                                   preserve_matching_identity=True)
    from mo2_vortex_bridge.bundle import read_bundle_contents
    data = read_bundle_contents(package)
    plan = transfer.import_bundle_to_mo2_profile(
        package, target, "N", LOG, matching_rows=ROWS, bundle_data=data, archive_file_installer=True,
        source_download_directory=source / "downloads")
    assert _page_links(plan)["Beta"] == page
    done = install_archives(plan["archiveInstallQueueJobs"], Mo2Target(target, data[0], LOG), data[0], LOG)
    transfer.finalize_mo2_archive_install_metadata(plan, done, package, LOG, bundle_data=data, matching_rows=ROWS)
    assert _fomod_plus(target / "mods" / "Beta") == [["High"], ["Q"]]


def _vortex_source(names, *, disabled=(), rules=()):
    """A Vortex profile; ``rules`` has (owner, type, other mod)."""
    from mo2_vortex_bridge.companion import _manifest_base

    manifest = _manifest_base(DOMAIN, "Skyrim Special Edition", "vortex", "V", "t")
    manifest["mods"] = [{
        "id": f"ref-{name}", "name": name, "version": "1.0",
        "archive": {"fileName": f"{name}.zip", "format": "zip"}, "identifiers": {"other": {"vortexModKey": name}},
        "extensions": {"vortex": {"vortexModKey": name, "modAttributes": {"modName": name}, "modRules": [
            {"type": kind, "reference": {"id": other, "idHint": other, "mvtbTargetDescriptor": {
                "id": f"ref-{other}", "name": other, "version": "1.0", "archive": {"fileName": f"{other}.zip"}}}}
            for owner, kind, other in rules if owner == name]}},
    } for name in names]
    manifest["profiles"] = [{"id": "v", "name": "V", "manager": "vortex", "settings": {}, "mods": [
        {"modRef": f"ref-{name}", "enabled": name not in disabled, "priority": None} for name in names]}]
    return manifest


def _mo2_from_vortex(root, manifest, *, present=(), broken=(), separators=False, installer=True):
    """Transfer to MO2 and return the rows of its mod list; ``present`` mods are installed already."""
    from mo2_vortex_bridge import transfer
    from mo2_vortex_bridge.bundle import create_bundle, read_bundle_contents

    target, package, archives = _mo2(root / "MO2", filled=False), root / "p.mvtb", {}
    (target / "profiles" / "P" / "modlist.txt").write_text("*DLC: Dawnguard\n", encoding="utf-8")
    for name in present:
        (target / "mods" / name).mkdir()
        (target / "mods" / name / "meta.ini").write_text(f"[General]\ninstallationFile={name}.zip\n", encoding="utf-8")
    for record in manifest["mods"]:
        name = record["name"]
        archives[f"{name}.zip"] = _zip(root / "downloads" / f"{name}.zip", {f"{name}.esp": b"TES4"})
        if name in broken:
            archives[f"{name}.zip"].write_bytes(b"no archive")
    create_bundle(package, manifest, logger=LOG)
    data = read_bundle_contents(package)
    plan = transfer.import_bundle_to_mo2_profile(
        package, target, "N", LOG, matching_rows=ROWS, bundle_data=data, archive_file_installer=installer,
        include_mod_files=False, source_archive_paths=archives,
        selection={**DEFAULT_SELECTION, "mod_files": False, "requires_separators": separators,
                   "transfer_deactivated_mods": True})
    modlist = target / "profiles" / "N" / "modlist.txt"
    if installer:
        assert not [row for row in modlist.read_text(encoding="utf-8").splitlines()
                    if row[1:] in {job["modName"] for job in plan["archiveInstallQueueJobs"]}]
        done = install_archives(plan["archiveInstallQueueJobs"], Mo2Target(target, data[0], LOG), data[0], LOG)
        result = transfer.finalize_mo2_archive_install_metadata(
            plan, done, package, LOG, bundle_data=data, matching_rows=ROWS)
        installed = len([job for job in done["jobs"] if job["status"] == "completed"])
        assert result["report"]["archiveInstallation"]["placedInSourceOrder"] == installed
    return target, [row for row in modlist.read_text(encoding="utf-8").splitlines() if not row.startswith("#")]


@pytest.mark.parametrize("separators", [False, True])
@pytest.mark.parametrize("present", [(), ("Beta", "Delta"), ("Alpha",)])
def test_mods_from_vortex_get_the_same_mod_list_as_installed_ones(tmp_path, separators, present):
    """Without a row in modlist.txt the new profile has no mods at all."""
    names = ["Alpha", "Beta", "Gamma", "Delta"]
    manifest = _vortex_source(names, disabled=("Gamma",), rules=[
        ("Alpha", "after", "Delta"), ("Beta", "requires", "Gamma")])
    _target, expected = _mo2_from_vortex(
        tmp_path / "installed", manifest, present=names, separators=separators, installer=False)
    _target, rows = _mo2_from_vortex(tmp_path / "archives", manifest, present=present, separators=separators)
    assert rows == expected
    assert {"+Alpha", "+Beta", "-Gamma", "+Delta", "*DLC: Dawnguard"} <= set(rows)
    assert rows.index("+Alpha") < rows.index("+Delta"), "the first row of the file wins"
    assert any(row.endswith("_separator") for row in rows) is separators


def test_only_installed_mods_are_in_the_mod_list_and_the_collection_export(tmp_path):
    from mo2_vortex_bridge import collection_transfer as ct

    target, rows = _mo2_from_vortex(tmp_path, _vortex_source(["Alpha", "Beta", "Gamma"]), broken=("Beta",))
    assert sorted(rows) == ["*DLC: Dawnguard", "+Alpha", "+Gamma"] and rows[-1].startswith("*")
    package = tmp_path / "c.json"
    ct.export_mo2_profile_as_collection_bundle(
        target, "N", DOMAIN, package, LOG, downloads_dir=target / "downloads", selection=DEFAULT_SELECTION)
    assert ct.attach_collection_mod_files_archive(package, "mo2_profile", target, None, DOMAIN, LOG)["modsIncluded"] == 2


def test_export_of_an_empty_profile_names_the_reason(tmp_path):
    from mo2_vortex_bridge import collection_transfer as ct

    target, package = _mo2(tmp_path / "MO2", filled=False), tmp_path / "c.json"
    ct.export_mo2_profile_as_collection_bundle(
        target, "P", DOMAIN, package, LOG, downloads_dir=target / "downloads", selection=DEFAULT_SELECTION)
    with pytest.raises(ct.CollectionTransferError, match="no mod is enabled"):
        ct.attach_collection_mod_files_archive(package, "mo2_profile", target, None, DOMAIN, LOG)


def _found_in_browser_folder(plan, folder):
    """Do what the open list does while the user downloads the archive."""
    from mo2_vortex_bridge.archive_preflight import take_downloaded_archive, watched_items
    from mo2_vortex_bridge.download_watch import DownloadWatcher, with_downloaded_archives

    preflight = plan["archivePreflightPlan"]
    watcher = DownloadWatcher(watched_items(preflight), folder)
    for found in watcher.scan() + watcher.scan():
        assert take_downloaded_archive(preflight, found)
    return with_downloaded_archives(plan, LOG)


@pytest.mark.parametrize("target_name", ["MO2", "Vortex"])
def test_mod_without_nexus_id_is_installed_from_the_browser_download(tmp_path, target_name):
    from mo2_vortex_bridge import transfer
    from mo2_vortex_bridge.bundle import read_bundle_contents

    source, browser = _mo2(tmp_path / "source"), tmp_path / "browser"
    page = _enter_website(source, "Beta")
    meta = source / "mods" / "Beta" / "meta.ini"
    meta.write_text("\n".join(
        "modid=-1" if line.startswith("modid=") else line for line in meta.read_text(encoding="utf-8").splitlines()
        if "fileid" not in line), encoding="utf-8")
    browser.mkdir()
    # The browser added a number because the name was in use.
    archive = _zip(browser / "Beta-101 (1).zip", {"textures/beta.dds": b"beta"}) or browser / "Beta-101 (1).zip"
    selection, package = {**DEFAULT_SELECTION, "mod_files": False}, tmp_path / "p.mvtb"
    transfer_gui.export_mo2_bundle(source, "P", DOMAIN, package, LOG, source / "downloads", selection=selection,
                                   preserve_matching_identity=True)
    data = read_bundle_contents(package)
    if target_name == "MO2":
        folder = _mo2(tmp_path / "target", filled=False)
        plan = transfer.import_bundle_to_mo2_profile(
            package, folder, "N", LOG, matching_rows=ROWS, bundle_data=data, archive_file_installer=True,
            source_download_directory=source / "downloads")
        target, mods = Mo2Target(folder, data[0], LOG), folder / "mods"
        context = contextlib.nullcontext()
    else:
        vortex = _Vortex(tmp_path / "vortex")
        context, mods = vortex.on(), vortex.staging
    with context:
        def transfer_to_vortex(**options):
            return vortex_database.migrate_mo2_profile_to_vortex_direct_db(
                package, source, vortex.user, "N", GAME, LOG, selection=selection, include_mod_files=False,
                matching_rows=ROWS, source_download_directory=source / "downloads",
                db_factory=vortex.db, platform_name="nt", runner=lambda *_a, **_k: None, **options)

        if target_name == "Vortex":
            plan = transfer_to_vortex(archive_file_installer=True)
            target = VortexTarget(vortex.user, GAME, LOG, selection, db_factory=vortex.db)
        row = next(item for item in plan["archivePreflightPlan"]["categories"]["downloadRequired"]
                   if item["name"] == "Beta")
        assert row["modPageUrl"] == page
        done = install_archives(_found_in_browser_folder(plan, browser), target, data[0], LOG)
        if target_name == "Vortex":
            from mo2_vortex_bridge.vortex_direct import build_post_install_mod_matching_scope

            transfer_to_vortex(fomod_version_matching=False,
                               post_install_matching_scope_by_ref=build_post_install_mod_matching_scope(plan, done))
    job = next(job for job in done["jobs"] if job["sourceModName"] == "Beta")
    assert job["status"] == "completed", job.get("error")
    assert (mods / job[target.result_key] / "textures" / "beta.dds").read_bytes() == b"beta"
    assert archive.is_file()
    if target_name == "Vortex":
        # Vortex drops every download whose file is not in its own folder.
        persistent = vortex.state()["persistent"]
        mod = persistent["mods"][GAME][job["installedModId"]]
        row = persistent["downloads"]["files"][mod["archiveId"]]
        copies = [path for path in tmp_path.rglob("Beta-101.zip") if path.parent != source / "downloads"]
        assert [path.read_bytes() for path in copies] == [archive.read_bytes()] and copies[0].parent.name == GAME
        assert (row["state"], row["localPath"], row["size"]) == ("finished", "Beta-101.zip", archive.stat().st_size)
        assert row["fileMD5"] == mod["attributes"]["fileMD5"] == hashlib.md5(archive.read_bytes()).hexdigest()
        assert row["installed"]["modId"] == job["installedModId"]
    else:
        transfer.finalize_mo2_archive_install_metadata(plan, done, package, LOG, bundle_data=data, matching_rows=ROWS)
        copy = folder / "downloads" / "Beta-101.zip"
        assert copy.read_bytes() == archive.read_bytes()
        assert "installationFile=Beta-101.zip" in (mods / job["installedMod"] / "meta.ini").read_text(encoding="utf-8")
        assert "installed=true" in copy.with_name("Beta-101.zip.meta").read_text(encoding="utf-8")


def test_mods_that_share_a_download_share_its_copy(tmp_path):
    instance = _mo2(tmp_path / "target", filled=False)
    archive = _zip(tmp_path / "Shared.zip", {"a.esp": b"x"})
    before = {path.name for path in (instance / "downloads").glob("*")}
    jobs = [_job(name, archive, foundInDownloadsFolder=True) for name in "ABC"]
    done = install_archives(jobs, Mo2Target(instance, {}, LOG), {}, LOG)
    assert [job["status"] for job in done["jobs"]] == ["completed"] * 3
    assert {path.name for path in (instance / "downloads").glob("*")} - before == {"Shared.zip", "Shared.zip.meta"}


def test_failed_database_write_removes_the_copied_archive(tmp_path):
    vortex, archive = _Vortex(tmp_path / "vortex"), _zip(tmp_path / "A.zip", {"a.esp": b"x"})

    def fail():
        assert len(list(tmp_path.rglob("A.zip"))) == 2, "the copy exists before the entry is written"
        raise OSError("disk full")

    with vortex.on():
        target = VortexTarget(vortex.user, GAME, LOG, db_factory=vortex.db)
        target.finish = fail
        with pytest.raises(OSError):
            install_archives([_job("A", archive, foundInDownloadsFolder=True)], target, {}, LOG)
    assert [path for path in tmp_path.rglob("A.zip")] == [tmp_path / "A.zip"]


def test_json_of_an_earlier_version_is_repaired(tmp_path):
    from mo2_vortex_bridge.companion import _patch_ini_sections, _read_ini

    old = '[General]\nmodid=1\n[Plugins]\nfomod%20plus\\fomod={"steps":[{"name":"a, \\"b\\"","groups":[]}]}\n[Bridge Metadata]\nxJson=[1,2]\nemptyJson={}\n'
    new = _patch_ini_sections(old, {"General": {"version": "2"}})
    assert _patch_ini_sections(new, {}) == new
    assert r'FOMOD%20Plus\fomod="{\"steps\":[{\"name\":\"a, \\\"b\\\"\",\"groups\":[]}]}"' in new
    assert 'xJson="[1,2]"' in new and "emptyJson={}" in new and "modid=1" in new
    (tmp_path / "meta.ini").write_text(new, encoding="utf-8")
    saved = _read_ini(tmp_path / "meta.ini")
    assert json.loads(saved["Plugins"]["fomod%20plus\\fomod"]) == {"steps": [{"name": 'a, "b"', "groups": []}]}


def test_failed_database_write_leaves_no_folder(tmp_path, monkeypatch):
    vortex = _Vortex(tmp_path / "vortex")
    with vortex.on():
        target = VortexTarget(vortex.user, GAME, LOG, db_factory=vortex.db)
        monkeypatch.setattr(target._vortex, "write_vortex_leveldb_patch",
                            lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            install_archives([_job("A", _zip(tmp_path / "A.zip", {"a.esp": b"x"}))], target, {}, LOG)
    assert not list(vortex.staging.iterdir())


def test_missing_archives_are_reported_with_their_reason(tmp_path, caplog):
    _root_folder, target = _mo2_target(tmp_path)
    with caplog.at_level(logging.INFO, LOG.name):
        install_archives([_job("Absent", None)], target, {}, LOG)
    assert "Archives must be downloaded first" in caplog.text and "Absent" in caplog.text
    assert ("user_note_download_first", {}, ["Absent"]) in [getattr(item, "mvtb_user_note", None) for item in caplog.records]
