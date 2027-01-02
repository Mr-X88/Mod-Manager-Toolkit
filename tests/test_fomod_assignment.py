"""File Assignment comes first, the Installation Simulation does the rest."""
from __future__ import annotations

import logging
import zipfile
from pathlib import Path

import pytest

from mo2_vortex_bridge import fomod_reconstruction as fomod
from mo2_vortex_bridge.fomod_reconstruction import reconstruct_fomod_from_installed_files

ASSIGNMENT, SIMULATION = "File Assignment", "Installation Simulation"


def _option(name: str, files: dict[str, str] | None = None, **flags: str) -> str:
    rows = "".join(f'<file source="{source}" destination="{target}" />' for source, target in (files or {}).items())
    values = "".join(f'<flag name="{flag}">{value}</flag>' for flag, value in flags.items())
    return f'<plugin name="{name}"><files>{rows}</files><conditionFlags>{values}</conditionFlags></plugin>'


def _group(name: str, kind: str, *options: str) -> str:
    return f'<group name="{name}" type="{kind}"><plugins>{"".join(options)}</plugins></group>'


def _step(name: str, *groups: str, visible: str = "") -> str:
    return f'<installStep name="{name}">{visible}<optionalFileGroups>{"".join(groups)}</optionalFileGroups></installStep>'


def _pattern(source: str, target: str, **flags: str) -> str:
    needed = "".join(f'<flagDependency flag="{flag}" value="{value}" />' for flag, value in flags.items())
    return (f'<pattern><dependencies operator="And">{needed}</dependencies>'
            f'<files><file source="{source}" destination="{target}" /></files></pattern>')


@pytest.fixture
def choices(tmp_path: Path, monkeypatch):
    """Return a function that installs files and reads the choices back."""
    simulated: list[dict | None] = []
    real = fomod._infer_fomod_by_forward_simulation

    def simulate(*args, **kwargs):
        simulated.append(kwargs.get("proven"))
        return real(*args, **kwargs)

    monkeypatch.setattr(fomod, "_infer_fomod_by_forward_simulation", simulate)

    def run(steps: str, archive: dict[str, bytes], installed: dict[str, bytes], *, required: str = "", patterns: str = "",
            logger: logging.Logger | None = None):
        xml = (f"<config><requiredInstallFiles>{required}</requiredInstallFiles><installSteps>{steps}</installSteps>"
               f"<conditionalFileInstalls><patterns>{patterns}</patterns></conditionalFileInstalls></config>")
        path, folder = tmp_path / "mod.zip", tmp_path / "Mod"
        with zipfile.ZipFile(path, "w") as package:
            package.writestr("fomod/ModuleConfig.xml", xml)
            for name, content in archive.items():
                package.writestr(name, content)
        folder.mkdir()
        for name, content in installed.items():
            (folder / name).write_bytes(content)
        result = reconstruct_fomod_from_installed_files(folder, path, logger)
        selected = {row["groupName"]: row["selectedPlugins"] for row in result["selections"]}
        return result["selectionState"], selected, result["reconstruction"]["methodName"], result, simulated

    return run


def test_equal_sizes_are_told_apart_by_content_without_a_simulation(choices) -> None:
    state, selected, method, result, simulated = choices(
        _step("Main", _group("Size", "SelectExactlyOne", _option("2K", {"2k": "a"}), _option("4K", {"4k": "a"})),
              _group("Extra", "SelectAny", _option("Patch", {"patch": "p"}), _option("Read me"))),
        {"2k": b"aaaa", "4k": b"bbbb", "patch": b"p"}, {"a": b"bbbb"})
    assert (state, method, simulated) == ("known", ASSIGNMENT, [])
    assert selected == {"Size": ["4K"], "Extra": []}
    assert result["reconstruction"]["forwardSimulation"]["exact"] is True


def test_conditional_file_proves_the_options_behind_its_flags(choices) -> None:
    levels = {"A": b"1", "B": b"2", "C": b"3"}
    archive = {high + low: levels[high] + levels[low] for high in levels for low in levels}
    state, selected, method, *_ = choices(
        _step("Physics", _group("High", "SelectExactlyOne", *(_option(name, High=name) for name in levels)),
              _group("Low", "SelectExactlyOne", *(_option(name, Low=name) for name in levels))),
        archive, {"config": archive["CB"]},
        patterns="".join(_pattern(name, "config", High=name[0], Low=name[1]) for name in archive))
    assert (state, method, selected) == ("known", ASSIGNMENT, {"High": ["C"], "Low": ["B"]})


def test_file_that_an_option_would_have_replaced_rules_it_out(choices) -> None:
    state, selected, method, *_ = choices(
        _step("Main", _group("Body", "SelectExactlyOne", _option("Default"), _option("3BA", {"new": "a", "same": "b"}))),
        {"base": b"old", "new": b"new", "same": b"same", "same2": b"same"}, {"a": b"old", "b": b"same"},
        required='<file source="base" destination="a" /><file source="same2" destination="b" />')
    assert (state, method, selected) == ("known", ASSIGNMENT, {"Body": ["Default"]})


def test_hidden_group_is_reported_as_hidden(choices) -> None:
    state, selected, method, result, _ = choices(
        _step("One", _group("Mode", "SelectExactlyOne", _option("Simple", {"s": "m"}, Expert="off"),
                            _option("Expert", {"e": "m"}, Expert="on")))
        + _step("Two", _group("Details", "SelectExactlyOne", _option("X", {"x": "x"}), _option("Y", {"y": "x"})),
                visible='<visible><flagDependency flag="Expert" value="on" /></visible>'),
        {"s": b"s", "e": b"e", "x": b"x", "y": b"y"}, {"m": b"s"})
    assert (state, method, selected) == ("known", ASSIGNMENT, {"Mode": ["Simple"], "Details": []})
    assert result["selections"][1]["selectionCompleteness"] == "not_applicable_hidden"


def test_open_group_goes_to_the_simulation_with_the_proven_options(choices) -> None:
    # Nothing reads the flag "Text", so no file can tell the languages apart.
    state, selected, method, result, simulated = choices(
        _step("Main", _group("Size", "SelectExactlyOne", _option("2K", {"2k": "a"}), _option("4K", {"4k": "a"})),
              _group("Text", "SelectExactlyOne", _option("English", Text="en"), _option("German", Text="de"))),
        {"2k": b"aaaa", "4k": b"bbbb"}, {"a": b"bbbb"})
    assert method == SIMULATION
    assert simulated == [{(0, 0, 1): True}]
    assert state == "known"
    assert selected == {"Size": ["4K"], "Text": ["English"]}
    assert result["selections"][1]["filteredNoEffectPlugins"] == ["German"]


def test_options_with_the_same_files_are_left_out_and_named(choices) -> None:
    state, selected, method, result, _ = choices(
        _step("Main", _group("Skin", "SelectAny", _option("Core", {"1": "a", "c": "c"}), _option("Extra", {"2": "a"}))),
        {"1": b"same", "2": b"same", "c": b"core"}, {"a": b"same", "c": b"core"})
    assert (state, method, selected) == ("known", SIMULATION, {"Skin": ["Core"]})
    assert result["selections"][0]["filteredNoEffectPlugins"] == ["Extra"]


def test_choice_stays_open_if_vortex_would_install_other_files(choices) -> None:
    # MO2 lets the later option win, Vortex the archive path that sorts last.
    state, selected, *_ = choices(
        _step("Main", _group("Skin", "SelectAny", _option("First", {"z": "a"}), _option("Second", {"y": "a"}))),
        {"z": b"zzz", "y": b"yyy"}, {"a": b"yyy"})
    assert (state, selected) == ("unknown", {})


def test_changed_file_does_not_make_different_options_equal(choices) -> None:
    state, *_ = choices(
        _step("Main", _group("Size", "SelectExactlyOne", _option("2K", {"2k": "a"}), _option("4K", {"4k": "a"}))),
        {"2k": b"aa", "4k": b"bbbb"}, {"a": b"changed later"})
    assert state != "known"


def test_absent_file_rules_out_an_option_of_a_multiple_choice(choices) -> None:
    names = [f"P{number}" for number in range(20)]
    state, selected, method, *_ = choices(
        _step("Main", _group("Edition", "SelectExactlyOne", _option("SE", {"se": "e"}, Edition="SE"),
                             _option("LE", {"le": "e"}, Edition="LE")),
              _group("Patches", "SelectAny", *(_option(name, **{name: "on"}) for name in names))),
        {"se": b"se", "le": b"le!", **{name: name.encode() for name in names}}, {"e": b"se", "P3": b"P3"},
        patterns="".join(_pattern(name, name, Edition="SE", **{name: "on"}) for name in names))
    assert (state, method, selected) == ("known", ASSIGNMENT, {"Edition": ["SE"], "Patches": ["P3"]})


def test_option_whose_only_file_is_missing_from_the_archive_has_no_effect(choices) -> None:
    state, selected, method, result, _ = choices(
        _step("Main", _group("Files", "SelectAny", _option("Main", {"m": "m"}), _option("Mod Organizer", MO="1"))),
        {"m": b"m"}, {"m": b"m"}, patterns=_pattern("not there", "meta.ini", MO="1"))
    assert (state, method, selected) == ("known", ASSIGNMENT, {"Files": ["Main"]})
    assert result["selections"][0]["filteredNoEffectPlugins"] == ["Mod Organizer"]


@pytest.mark.parametrize(("saved", "expected"), [("One", "match"), ("Two", "match"), ("Three", "mismatch")])
def test_version_matching_ignores_a_choice_without_effect(choices, saved: str, expected: str) -> None:
    from mo2_vortex_bridge.fomod_matching import compare_fomod_selections

    *_, result, _ = choices(
        _step("Main", _group("Skin", "SelectExactlyOne", _option("One", {"1": "a"}), _option("Two", {"2": "a"}),
                             _option("Three", {"3": "a"}))),
        {"1": b"same", "2": b"same", "3": b"else"}, {"a": b"same"})
    other = {key: result[key] for key in ("installerType", "selectionState", "moduleConfigSha256", "moduleConfigIdentityState")}
    other["selections"] = [{"stepName": "Main", "groupName": "Skin", "selectedPlugins": [saved]}]
    assert compare_fomod_selections(other, result) == expected
    assert compare_fomod_selections(result, other) == expected
    other["moduleConfigSha256"] = "0" * 64
    assert compare_fomod_selections(other, result) == "mismatch", "another installer version"


def test_changed_file_proves_nothing_but_does_not_stop_the_assignment(choices) -> None:
    state, selected, method, result, _ = choices(
        _step("Main", _group("Size", "SelectExactlyOne", _option("2K", {"2k": "a", "2i": "ini"}),
                             _option("4K", {"4k": "a", "4i": "ini"}))),
        {"2k": b"aa", "4k": b"bbbb", "2i": b"2", "4i": b"4"}, {"a": b"bbbb", "ini": b"changed later"})
    assert (state, method, selected) == ("known", ASSIGNMENT, {"Size": ["4K"]})
    assert result["reconstruction"]["forwardSimulation"]["exact"] is False


def test_contradicting_files_are_left_to_the_simulation(choices) -> None:
    *_, method, _result, simulated = choices(
        _step("Main", _group("Size", "SelectExactlyOne", _option("2K", {"2k": "a", "2i": "b"}), _option("4K", {"4k": "a"}))),
        {"2k": b"aa", "4k": b"bbbb", "2i": b"2"}, {"a": b"aa"})
    assert (method, simulated) == (SIMULATION, [None])


def test_search_that_hits_its_limit_reports_nothing_as_certain(tmp_path: Path, monkeypatch) -> None:
    real = fomod._infer_fomod_by_forward_simulation
    monkeypatch.setattr(fomod, "_infer_fomod_by_forward_simulation", lambda *a, **k: real(*a, **k, node_limit=6))
    steps = _step("Main", *(_group(f"G{number}", "SelectExactlyOne", *(_option(name, **{f"F{number}": name}) for name in "AB"))
                            for number in range(3)))
    with zipfile.ZipFile(tmp_path / "mod.zip", "w") as package:
        package.writestr("fomod/ModuleConfig.xml", f"<config><installSteps>{steps}</installSteps><conditionalFileInstalls>"
                         f"<patterns>{_pattern('x', 'x', F0='B', F1='B')}{_pattern('x', 'x', F0='B', F2='B')}"
                         "</patterns></conditionalFileInstalls></config>")
        package.writestr("x", b"x")
    (tmp_path / "Mod").mkdir()
    (tmp_path / "Mod" / "x").write_bytes(b"x")
    result = reconstruct_fomod_from_installed_files(tmp_path / "Mod", tmp_path / "mod.zip")
    assert result["selectionState"] != "known"
    assert not any(row["selectedPlugins"] for row in result["selections"])


def test_version_matching_ignores_a_required_page_without_effect(choices) -> None:
    from mo2_vortex_bridge.fomod_matching import compare_fomod_selections

    page = '<plugin name="Continue"><typeDescriptor><type name="Required" /></typeDescriptor></plugin>'
    *_, result, _ = choices(_step("Intro", _group("Intro", "SelectAny", page)) + _step(
        "Main", _group("Size", "SelectExactlyOne", _option("2K", {"2k": "a"}), _option("4K", {"4k": "a"}))),
        {"2k": b"2", "4k": b"44"}, {"a": b"44"})
    assert [row["selectedPlugins"] for row in result["selections"]] == [["Continue"], ["4K"]]
    other = {**result, "selections": [{"stepName": "Intro", "groupName": "Intro", "selectedPlugins": []},
                                      {"stepName": "Main", "groupName": "Size", "selectedPlugins": ["4K"]}]}
    assert compare_fomod_selections(other, result) == "match"


def test_log_and_summary_name_the_method(choices, tmp_path: Path) -> None:
    from mo2_vortex_bridge.logging_setup import finish_run, start_run
    from mo2_vortex_bridge.user_notifications import user_notifications_notice

    context = start_run(tmp_path / "logs", "test")
    try:
        choices(_step("Main", _group("Size", "SelectExactlyOne", _option("2K", {"2k": "a"}), _option("4K", {"4k": "a"})),
                      _group("Note", "SelectAny", _option("Read me"))),
                {"2k": b"2", "4k": b"44"}, {"a": b"44"}, logger=context.logger)
    finally:
        finish_run(context, "success")
    assert "FOMOD reconstruction (mods): File Assignment: 1" in (context.run_dir / "summary.log").read_text(encoding="utf-8")
    notice = user_notifications_notice(context.run_dir, "For you:").splitlines()
    assert notice[1].startswith("- FOMOD options without effect") and notice[2:] == ["    Mod => Note: Read me"]


def test_seven_zip_is_asked_for_utf8_names() -> None:
    source = Path(fomod.__file__).parent
    listings = [line for path in source.glob("*.py") for line in path.read_text(encoding="utf-8").splitlines() if '"-slt"' in line]
    assert len(listings) == 6
    assert all('"-sccUTF-8"' in line for line in listings)


def test_same_checksum_needs_no_unpacking(choices, monkeypatch) -> None:
    def unpack(*_args, **_kwargs):
        raise AssertionError("size and CRC32 already show the same content")

    monkeypatch.setattr(fomod, "_archive_member_matches_file", unpack)
    state, selected, *_ = choices(
        _step("Main", _group("Skin", "SelectExactlyOne", _option("One", {"1": "a"}), _option("Two", {"2": "a"}),
                             _option("Three", {"3": "a"}))),
        {"1": b"same", "2": b"same", "3": b"else"}, {"a": b"same"})
    assert (state, selected) == ("known", {"Skin": ["One"]})


@pytest.mark.parametrize("with_open_group", [False, True])
@pytest.mark.parametrize("installed, usable_when, expected", [
    (True, "Active", ["Patch"]), (False, "Active", []), (True, None, []),
])
def test_installed_files_prove_an_option_that_the_present_profile_blocks(
        tmp_path: Path, with_open_group: bool, installed: bool, usable_when: str | None, expected: list[str]) -> None:
    """Main.esp was active at the installation and is not active in the profile of today."""
    # A group that the files do not decide needs the Installation Simulation.
    both = {"One": {"same1.txt": "same.txt"}, "Two": {"same2.txt": "same.txt"}}
    other = _group("Same", "SelectExactlyOne", *(_option(name, files) for name, files in both.items())) if with_open_group else ""
    kind = """<typeDescriptor><type name="NotUsable" /></typeDescriptor>""" if usable_when is None else f"""
<typeDescriptor><dependencyType><defaultType name="NotUsable" /><patterns><pattern><dependencies>
<fileDependency file="Main.esp" state="{usable_when}" /></dependencies><type name="Recommended" /></pattern></patterns>
</dependencyType></typeDescriptor>"""
    patch = _option("Patch", {"patch.txt": "patch.txt"}).replace("</plugin>", kind + "</plugin>")
    archive = tmp_path / "patch.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("fomod/ModuleConfig.xml", "<config><installSteps>"
                         + _step("Main", _group("Patches", "SelectAny", patch), other) + "</installSteps></config>")
        for name in ("patch", "same1", "same2"):
            package.writestr(f"{name}.txt", name.rstrip("12"))
    mod = tmp_path / "Mod"
    mod.mkdir()
    for name in ["patch"] * installed + ["same"] * with_open_group:
        (mod / f"{name}.txt").write_text(name)

    result = reconstruct_fomod_from_installed_files(
        mod, archive, runtime_context={"plugins": {"main.esp": "Inactive"}, "files": {}})

    patches = next(item for item in result["selections"] if item["groupName"] == "Patches")
    assert patches["selectedPlugins"] == expected
