# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""FOMOD Plus saves the default options of pages it did not show, Vortex saves them empty."""
from __future__ import annotations

from copy import deepcopy
import json
import logging
from pathlib import Path
import zipfile

import pytest

from mo2_vortex_bridge import vortex_direct
from mo2_vortex_bridge.companion import _read_ini
from mo2_vortex_bridge.fomod_conversion import convert_vortex_choices_to_mo2_fomod_plus
from mo2_vortex_bridge.fomod_install_check import folder_has_choice
from mo2_vortex_bridge.fomod_matching import MATCH, MISMATCH, compare_fomod_selections
from mo2_vortex_bridge.fomod_reconstruction import fomod_plus_meta_record, read_fomod_module_config_identity
from mo2_vortex_bridge.transfer import _compare_planned_mo2_fomod
from mo2_vortex_bridge.vortex_archive_installer import build_vortex_native_fomod_choices
from mo2_vortex_bridge.vortex_files import _normalize_installer_choices
from test_fomod_equal_variants import FIRST, _to_vortex
from test_fomod_install_check import _choice

LOG = logging.getLogger("test.hidden-pages")


def _archive(folder: Path, first: str = "Main", second: str = "Extra", name: str = "mod.zip") -> Path:
    """The second page is shown only for option B; its option C would show the third."""
    path = folder / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", f'''<config><installSteps order="Explicit">
<installStep name="{first}"><optionalFileGroups><group name="G" type="SelectExactlyOne"><plugins order="Explicit">
<plugin name="A"><files><file source="a.txt" destination="a.txt"/></files></plugin>
<plugin name="B"><files><file source="b.txt" destination="b.txt"/></files>
<conditionFlags><flag name="b">On</flag></conditionFlags></plugin></plugins></group></optionalFileGroups></installStep>
<installStep name="{second}"><visible><flagDependency flag="b" value="On"/></visible>
<optionalFileGroups><group name="H" type="SelectExactlyOne"><plugins order="Explicit">
<plugin name="C"><files><file source="c.txt" destination="c.txt"/></files>
<conditionFlags><flag name="c">On</flag></conditionFlags></plugin>
<plugin name="D"><files><file source="d.txt" destination="d.txt"/></files></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Last"><visible><flagDependency flag="c" value="On"/></visible>
<optionalFileGroups><group name="I" type="SelectAny"><plugins><plugin name="E"/></plugins></group></optionalFileGroups>
</installStep></installSteps></config>''')
        for member in "abcd":
            archive.writestr(f"{member}.txt", member)
    return path


def _pages(first: str, second: list[str], third: list[str], names=("Main", "Extra")) -> list[tuple[str, str, list[str]]]:
    return [(names[0], "G", [first]), (names[1], "H", second), ("Last", "I", third)]


def _plus_payload(pages) -> dict:
    return {"steps": [{"name": step, "groups": [{"name": group, "plugins": chosen, "deselected": []}]}
                      for step, group, chosen in pages]}


def _plus(pages) -> dict:
    return fomod_plus_meta_record(json.dumps(_plus_payload(pages)))


def _vortex_choices(pages) -> dict:
    return {"type": "fomod", "options": [{"name": step, "groups": [{"name": group, "choices": [
        {"name": name, "idx": "AB".find(name) if name in "AB" else "CD".find(name) if name in "CD" else 0}
        for name in chosen]}]} for step, group, chosen in pages]}


def _vortex(pages) -> dict:
    return _normalize_installer_choices(_vortex_choices(pages), None)


@pytest.mark.parametrize("names", [("Main", "Extra"), ("", "")])
@pytest.mark.parametrize("identity", [False, True])
def test_default_options_of_a_hidden_page_are_no_difference(tmp_path: Path, names, identity: bool):
    archive = _archive(tmp_path, *names)
    # C is a default option, so it must not make the third page visible either.
    plus, vortex = _plus(_pages("A", ["C"], ["E"], names)), _vortex(_pages("A", [], [], names))
    if identity:
        plus.update(read_fomod_module_config_identity(archive))
        vortex.update(read_fomod_module_config_identity(archive))
    before = deepcopy((plus, vortex))
    assert compare_fomod_selections(plus, vortex) == MISMATCH
    assert compare_fomod_selections(plus, vortex, lambda: archive) == MATCH
    assert compare_fomod_selections(vortex, plus, lambda: archive) == MATCH
    assert (plus, vortex) == before


@pytest.mark.parametrize("other", [("B", [], []), ("B", ["D"], []), ("A", [], [])])
def test_visible_pages_still_decide(tmp_path: Path, other):
    archive = _archive(tmp_path)
    assert compare_fomod_selections(
        _plus(_pages("B", ["C"], ["E"])), _vortex(_pages(*other)), lambda: archive) == MISMATCH


def test_the_archive_is_asked_only_after_a_mismatch_of_the_same_installer(tmp_path: Path):
    def unexpected():
        raise AssertionError("the archive was opened")

    assert compare_fomod_selections(_plus(_pages("A", [], [])), _vortex(_pages("A", [], [])), unexpected) == MATCH
    old = {**_plus(_pages("A", ["C"], [])), "moduleConfigSha256": "0" * 64, "moduleConfigIdentityState": "verified"}
    new = {**_vortex(_pages("A", [], [])), "moduleConfigSha256": "1" * 64, "moduleConfigIdentityState": "verified"}
    assert compare_fomod_selections(old, new, unexpected) == MISMATCH


def test_a_missing_or_damaged_archive_keeps_the_result(tmp_path: Path):
    damaged = tmp_path / "damaged.zip"
    damaged.write_bytes(b"no archive")
    plus, vortex = _plus(_pages("A", ["C"], [])), _vortex(_pages("A", [], []))
    for archive in (None, damaged, tmp_path / "missing.zip"):
        assert compare_fomod_selections(plus, vortex, lambda: archive) == MISMATCH


def test_conversions_write_hidden_pages_empty(tmp_path: Path):
    archive = _archive(tmp_path)
    native, reason = build_vortex_native_fomod_choices(_plus(_pages("A", ["C"], ["E"])), archive)
    assert reason is None and native == _vortex_choices(_pages("A", [], []))
    payload, _report = convert_vortex_choices_to_mo2_fomod_plus(_vortex_choices(_pages("A", ["C"], ["E"])), archive)
    assert payload == _plus_payload(_pages("A", [], []))
    native, _reason = build_vortex_native_fomod_choices(_plus(_pages("B", ["C"], ["E"])), archive)
    assert native == _vortex_choices(_pages("B", ["C"], ["E"]))


def test_files_of_a_hidden_page_are_not_expected(tmp_path: Path):
    archive, folder = _archive(tmp_path), tmp_path / "Mod"
    folder.mkdir()
    (folder / "a.txt").write_text("a", encoding="utf-8")
    assert folder_has_choice(_plus_payload(_pages("A", ["C"], ["E"])), archive, folder)
    assert not folder_has_choice(_plus_payload(_pages("B", ["C"], ["E"])), archive, folder)


def test_mo2_target_with_fomod_plus_defaults_is_reused(tmp_path: Path):
    _archive(tmp_path)
    folder = tmp_path / "mods" / "Mod"
    folder.mkdir(parents=True)
    saved = json.dumps(_plus_payload(_pages("A", ["C"], []))).replace('"', '\\"')
    (folder / "meta.ini").write_text(
        f'[General]\ninstallationFile=mod.zip\n[Plugins]\nFOMOD%20Plus\\fomod="{saved}"\n', encoding="utf-8")
    ini = _read_ini(folder / "meta.ini")

    def compare(first: str):
        return _compare_planned_mo2_fomod(
            {"fomod": _vortex(_pages(first, [], []))}, [("Mod", (folder, ini))], tmp_path, LOG, None)

    assert compare("A") == (folder, True)
    assert compare("B") == (folder, False)


@pytest.mark.parametrize("hidden", [True, False])
def test_transfer_to_vortex_creates_no_second_variant(tmp_path: Path, monkeypatch, hidden: bool):
    archive = tmp_path / "mod.zip"
    condition = "never" if hidden else ""
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("fomod/ModuleConfig.xml", f'''<config><installSteps order="Explicit"><installStep name="Body">
<optionalFileGroups><group name="Type" type="SelectExactlyOne"><plugins><plugin name="3BA"/><plugin name="BHUNP"/></plugins>
</group></optionalFileGroups></installStep><installStep name="Extra">
<visible><flagDependency flag="x" value="{condition}"/></visible><optionalFileGroups>
<group name="H" type="SelectAny"><plugins><plugin name="C"/></plugins></group></optionalFileGroups>
</installStep></installSteps></config>''')
    monkeypatch.setattr(vortex_direct, "_vortex_target_archive", lambda *_args: (archive, {}))
    choice = _choice("3BA")
    choice["options"].append({"name": "Extra", "groups": [{"name": "H", "choices": []}]})
    _report, _folders, new_mods = _to_vortex(tmp_path, {FIRST: choice}, FIRST)
    assert (list(new_mods) == [FIRST]) is hidden


def test_conversion_to_vortex_reads_the_archive_once(tmp_path: Path, monkeypatch):
    from mo2_vortex_bridge import fomod_reconstruction

    archive, reads = _archive(tmp_path, name="once.zip"), []
    original = zipfile.ZipFile.open
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, name, *args, **kwargs: (
        reads.append(str(getattr(name, "filename", name))), original(self, name, *args, **kwargs))[1])
    target = {"attributes": {}}
    result = vortex_direct._apply_vortex_native_fomod_choices_for_verified_archive(
        {"name": "Mod", "fomod": _plus(_pages("A", ["C"], []))}, target, {"targetPath": str(archive)}, LOG)
    assert result["status"] == "written"
    assert target["attributes"]["installerChoices"] == _vortex_choices(_pages("A", [], []))
    assert reads == ["fomod/ModuleConfig.xml"]
    assert fomod_reconstruction.read_shared_module_config(archive) and len(reads) == 1


@pytest.mark.parametrize("kept, current, chosen, used", [
    (_pages("A", ["C"], []), _pages("A", [], []), ["A"], True),  # equal: the hidden page does not count
    (_pages("B", ["D"], []), _pages("B", ["D"], []), ["B"], True),
    (_pages("A", ["C"], []), _pages("B", ["C"], ["E"]), ["B"], False),  # reinstalled with another choice
])
def test_plus_data_kept_in_vortex_is_checked_by_its_content(tmp_path: Path, caplog, kept, current, chosen, used):
    """MO2 choices carry no fingerprint, so equal data was reported as changed."""
    from mo2_vortex_bridge.fomod_reconstruction import read_fomod_module_config_identity as identity
    from mo2_vortex_bridge.vortex_files import vortex_state_to_export

    (tmp_path / "downloads" / "skyrimse").mkdir(parents=True)
    archive = _archive(tmp_path / "downloads" / "skyrimse")
    state = {
        "settings": {"downloads": {"path": str(tmp_path / "downloads")}},
        "persistent": {
            "profiles": {"p": {"id": "p", "name": "P", "gameId": "skyrimse", "modState": {"mod": {"enabled": True}}}},
            "downloads": {"files": {"d": {"localPath": archive.name, "game": ["skyrimse"], "state": "finished"}}},
            "mods": {"skyrimse": {"mod": {"id": "mod", "state": "installed", "archiveId": "d", "attributes": {
                "name": "Mod", "installerChoices": _vortex_choices(current), "mvtbFomodPlusData": {
                    "payload": _plus_payload(kept), "source": "fomod_plus_meta_ini",
                    "moduleConfigSha256": identity(archive)["moduleConfigSha256"]}}}}}}}
    record = vortex_state_to_export(state, LOG, "skyrimse", "p", None, include_fomod=True,
                                    verify_fomod_archive=True)["mods"][0]
    assert record["fomod"]["selections"][0]["selectedPlugins"] == chosen
    assert (record["fomod"].get("rawMO2Selection") == _plus_payload(kept)) is used
    target = {"attributes": {}}
    caplog.clear()
    result = vortex_direct._apply_vortex_native_fomod_choices_for_verified_archive(
        record, target, {"targetPath": str(archive)}, LOG)
    assert result["status"] == "written" and "stale" not in caplog.text
    assert target["attributes"]["installerChoices"] == _vortex_choices(current)
    assert ("mvtbFomodPlusData" in target["attributes"]) is used


def test_plus_data_of_another_choice_is_still_dropped_when_writing(tmp_path: Path, caplog):
    archive = _archive(tmp_path)
    record = {"name": "Mod", "fomod": {**_vortex(_pages("B", ["D"], [])), "rawMO2Selection": _plus_payload(_pages("A", [], []))}}
    target = {"attributes": {}}
    vortex_direct._apply_vortex_native_fomod_choices_for_verified_archive(record, target, {"targetPath": str(archive)}, LOG)
    assert "stale" in caplog.text and "mvtbFomodPlusData" not in target["attributes"]
