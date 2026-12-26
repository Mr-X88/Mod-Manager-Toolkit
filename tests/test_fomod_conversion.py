from __future__ import annotations

import logging
import zipfile
from pathlib import Path

import pytest

from mo2_vortex_bridge.fomod_conversion import convert_vortex_choices_to_mo2_fomod_plus
from mo2_vortex_bridge.selection import DEFAULT_SELECTION, normalize_selection
from mo2_vortex_bridge.vortex_files import _normalize_installer_choices


def _write_archive(path: Path, group_type: str = "SelectAtMostOne") -> None:
    xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<config>
  <installSteps>
    <installStep name="Main">
      <optionalFileGroups>
        <group name="Optional Patch" type="{group_type}">
          <plugins><plugin name="Patch A" /><plugin name="Patch B" /></plugins>
        </group>
        <group name="Texture" type="SelectAny">
          <plugins><plugin name="2K" /><plugin name="4K" /></plugins>
        </group>
      </optionalFileGroups>
    </installStep>
  </installSteps>
</config>'''
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)


def test_vortex_empty_group_is_retained_and_module_config_supplies_group_type(tmp_path: Path):
    archive_path = tmp_path / "vortex-empty-group.zip"
    _write_archive(archive_path)
    raw_choices = {
        "type": "fomod",
        "options": [{
            "name": "Main",
            "groups": [
                {"name": "Optional Patch", "choices": []},
                {"name": "Texture", "choices": [{"name": "2K", "idx": 0, "selected": True}]},
            ],
        }],
    }

    normalized = _normalize_installer_choices(
        raw_choices, "test-vortex", {"status": "not_checked", "source": "test"},
    )
    assert normalized is not None
    assert normalized["selectionState"] == "known"
    assert normalized["selections"][0]["groupName"] == "Optional Patch"
    assert normalized["selections"][0]["selectedPlugins"] == []

    payload, report = convert_vortex_choices_to_mo2_fomod_plus(
        raw_choices, archive_path, logging.getLogger("test.fomod-conversion.empty-group"),
    )
    assert report["status"] == "converted"
    assert payload is not None
    groups = payload["steps"][0]["groups"]
    assert groups[0] == {"name": "Optional Patch", "plugins": [], "deselected": []}
    assert groups[1]["plugins"] == ["2K"]
    assert report["emptyGroupCount"] == 1
    assert report["moduleConfigSha256"]


def test_vortex_empty_select_exactly_one_group_is_not_converted(tmp_path: Path):
    archive_path = tmp_path / "vortex-invalid-empty-group.zip"
    _write_archive(archive_path, "SelectExactlyOne")
    raw_choices = {
        "type": "fomod",
        "options": [{
            "name": "Main",
            "groups": [
                {"name": "Optional Patch", "choices": []},
                {"name": "Texture", "choices": [{"name": "2K", "idx": 0, "selected": True}]},
            ],
        }],
    }

    payload, report = convert_vortex_choices_to_mo2_fomod_plus(
        raw_choices, archive_path, logging.getLogger("test.fomod-conversion.invalid-empty"),
    )
    assert payload is None
    assert report["status"] == "skipped"
    assert report["reason"] == "empty_or_invalid_select_exactly_one_group"


def test_fomod_options_default_enabled_and_normalized():
    selected = normalize_selection({})
    assert selected["vortex_fomod_to_mo2_plus"] is True
    assert selected["reconstruct_fomod"] is True
    assert DEFAULT_SELECTION["vortex_fomod_to_mo2_plus"] is True
    assert DEFAULT_SELECTION["reconstruct_fomod"] is True


def test_conversion_report_fingerprints_the_exact_vortex_choices(tmp_path: Path):
    from mo2_vortex_bridge.fomod_conversion import vortex_choices_fingerprint

    archive_path = tmp_path / "vortex-choice-fingerprint.zip"
    _write_archive(archive_path)
    raw_choices = {
        "type": "fomod",
        "options": [{
            "name": "Main",
            "groups": [
                {"name": "Optional Patch", "choices": []},
                {"name": "Texture", "choices": [{"name": "2K", "idx": 0, "selected": True}]},
            ],
        }],
    }
    _payload, report = convert_vortex_choices_to_mo2_fomod_plus(
        raw_choices, archive_path, logging.getLogger("test.fomod-conversion.fingerprint"),
    )
    assert report["sourceInstallerChoicesSha256"] == vortex_choices_fingerprint(raw_choices)
    changed = {
        **raw_choices,
        "options": [{
            "name": "Main",
            "groups": [
                {"name": "Optional Patch", "choices": []},
                {"name": "Texture", "choices": [{"name": "4K", "idx": 1, "selected": True}]},
            ],
        }],
    }
    assert vortex_choices_fingerprint(changed) != report["sourceInstallerChoicesSha256"]


def test_native_fomod_plus_payload_requires_verified_vortex_conversion():
    from mo2_vortex_bridge.companion import _native_fomod_plus_payload

    raw_vortex = {
        "type": "fomod",
        "options": [{"name": "Main", "groups": [{"name": "Group", "choices": [{"name": "Option", "idx": 0}]}]}],
    }
    plus = {"steps": [{"name": "Main", "groups": [{"name": "Group", "plugins": ["Option"], "deselected": []}]}]}
    record = {
        "selectionState": "known",
        "selections": [{"stepName": "Main", "groupName": "Group", "selectedPlugins": ["Option"]}],
        "rawVortexChoices": raw_vortex,
    }
    assert _native_fomod_plus_payload(record) is None
    record["rawMO2Selection"] = plus
    record["selectionSource"] = "vortex_fomod_plus_conversion"
    record["fomodPlusConversion"] = {"status": "converted"}
    assert _native_fomod_plus_payload(record) == plus
    record["fomodPlusConversion"] = {"status": "skipped"}
    assert _native_fomod_plus_payload(record) is None


def test_new_fomod_labels_are_present_in_every_language_catalog():
    import json
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    required = {
        "check_vortex_fomod_to_mo2_plus",
        "desc_vortex_fomod_to_mo2_plus",
        "check_reconstruct_fomod",
        "desc_reconstruct_fomod",
    }
    catalogs = sorted((repo_root / "languages").glob("*.json"))
    assert len(catalogs) == 20
    for catalog in catalogs:
        data = json.loads(catalog.read_text(encoding="utf-8"))
        translations = data.get("translations", {})
        assert required.issubset(translations.keys()), catalog.name
        assert all(translations[key] and "[[UITEXT_" not in translations[key] for key in required), catalog.name


def test_fomod_ui_strings_are_registered_in_localization_worklist_and_import_destination_precedes_selection():
    import json
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    worklist = json.loads(
        (repo_root / "localization/worklists/LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8")
    )
    worklist_keys = {entry.get("key") for entry in worklist.get("entries", []) if isinstance(entry, dict)}
    assert {
        "check_vortex_fomod_to_mo2_plus",
        "desc_vortex_fomod_to_mo2_plus",
        "check_reconstruct_fomod",
        "desc_reconstruct_fomod",
    }.issubset(worklist_keys)

    gui_source = (repo_root / "src/mo2_vortex_bridge/collection_gui.py").read_text(encoding="utf-8")
    import_page = gui_source.split("def _build_import_page", 1)[1].split("def ", 1)[0]
    assert import_page.index("target_group = ttk.LabelFrame") < import_page.index("self._build_import_selection_group(self.import_options)")


def test_conversion_recovers_utf8_module_config_with_mismatched_utf16_declaration(tmp_path: Path):
    archive_path = tmp_path / "misdeclared-utf16.zip"
    xml = '''<?xml version="1.0" encoding="UTF-16"?>
<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Textures" type="SelectAny"><plugins><plugin name="2K" /><plugin name="4K" /></plugins></group>
</optionalFileGroups></installStep></installSteps></config>'''.encode("utf-8")
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)
    raw_choices = {
        "type": "fomod",
        "options": [{"name": "Main", "groups": [
            {"name": "Textures", "choices": [{"name": "2K", "idx": 0, "selected": True}]},
        ]}],
    }

    payload, report = convert_vortex_choices_to_mo2_fomod_plus(
        raw_choices, archive_path, logging.getLogger("test.fomod-conversion.encoding-fallback"),
    )

    assert report["status"] == "converted"
    assert payload is not None
    assert payload["steps"][0]["groups"][0]["plugins"] == ["2K"]


def _write_unnamed_archive(path: Path) -> None:
    """Like FSMP and MatchMaker: unnamed headings and a page without groups."""
    xml = '''<config><installSteps order="Explicit">
<installStep name="Info" />
<installStep name="Main"><optionalFileGroups order="Ascending">
<group name="Texture" type="SelectAny"><plugins><plugin name="2K" /><plugin name="4K" /></plugins></group>
<group name="" type="SelectExactlyOne"><plugins><plugin name="Core" /><plugin name="Lite" /></plugins></group>
</optionalFileGroups></installStep>
<installStep name=""><optionalFileGroups><group type="SelectAll"><plugins><plugin name="Thanks" /></plugins></group>
</optionalFileGroups></installStep></installSteps></config>'''
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)


_UNNAMED_CHOICES = {"type": "fomod", "options": [
    {"name": "Info", "groups": []},
    {"name": "Main", "groups": [
        {"name": "Texture", "choices": [{"name": "4K", "idx": 1}]},
        {"name": "", "choices": [{"name": "Lite", "idx": 1}]}]},
    {"name": "", "groups": [{"name": "", "choices": [{"name": "Thanks", "idx": 0}]}]},
]}


def test_saved_vortex_choices_with_empty_headings_are_converted_in_fomod_plus_positions(tmp_path: Path):
    archive_path = tmp_path / "unnamed.zip"
    _write_unnamed_archive(archive_path)

    payload, report = convert_vortex_choices_to_mo2_fomod_plus(_UNNAMED_CHOICES, archive_path)

    assert report["status"] == "converted", report
    # FOMOD Plus finds steps and groups by position, so none may be left out.
    assert payload == {"steps": [
        {"name": "Info", "groups": []},
        {"name": "Main", "groups": [
            {"name": "", "plugins": ["Lite"], "deselected": []},
            {"name": "Texture", "plugins": ["4K"], "deselected": []}]},
        {"name": "", "groups": [{"name": "", "plugins": ["Thanks"], "deselected": []}]},
    ]}


def test_empty_headings_survive_the_way_back_to_vortex(tmp_path: Path):
    from mo2_vortex_bridge.fomod_reconstruction import fomod_plus_meta_record
    from mo2_vortex_bridge.vortex_archive_installer import build_vortex_native_fomod_choices

    archive_path = tmp_path / "unnamed.zip"
    _write_unnamed_archive(archive_path)
    payload, _report = convert_vortex_choices_to_mo2_fomod_plus(_UNNAMED_CHOICES, archive_path)
    from_mo2 = fomod_plus_meta_record(payload)

    for record in ({"selectionState": "known", "rawVortexChoices": _UNNAMED_CHOICES}, from_mo2):
        assert build_vortex_native_fomod_choices(record, archive_path) == (_UNNAMED_CHOICES, None)


def test_equal_groups_on_one_page_are_told_apart_by_order_and_options(tmp_path: Path):
    archive_path = tmp_path / "two-unnamed.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="" type="SelectAny"><plugins><plugin name="A" /></plugins></group>
<group name="" type="SelectAny"><plugins><plugin name="B" /></plugins></group>
</optionalFileGroups></installStep></installSteps></config>''')

    def convert(first: str, second: str):
        return convert_vortex_choices_to_mo2_fomod_plus({"type": "fomod", "options": [{"name": "Main", "groups": [
            {"name": "", "choices": [{"name": first, "idx": 0}]},
            {"name": "", "choices": [{"name": second, "idx": 0}]}]}]}, archive_path)

    payload, _report = convert("A", "B")
    assert [group["plugins"] for group in payload["steps"][0]["groups"]] == [["A"], ["B"]]
    # An option which does not exist on that page proves a wrong assignment.
    payload, report = convert("B", "A")
    assert payload is None and report["reason"] == "saved_option_name_not_unique_in_archive"


@pytest.mark.parametrize("patch_chosen", [False, True])
def test_unanswered_page_is_valid_only_when_it_was_hidden(tmp_path: Path, patch_chosen: bool):
    """CBBE saves its hidden underwear page with empty SelectExactlyOne groups."""
    from mo2_vortex_bridge.vortex_archive_installer import build_vortex_native_fomod_choices

    archive_path = tmp_path / "hidden-page.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", '''<config><installSteps order="Explicit">
<installStep name="Main"><optionalFileGroups><group name="Body" type="SelectAny"><plugins order="Explicit">
<plugin name="Nude" /><plugin name="Underwear"><conditionFlags><flag name="bUnderwear">On</flag></conditionFlags></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Underwear Options"><visible><flagDependency flag="bUnderwear" value="On" /></visible>
<optionalFileGroups><group name="Color" type="SelectExactlyOne"><plugins><plugin name="Black" /></plugins></group>
</optionalFileGroups></installStep></installSteps></config>''')
    chosen = {"name": "Underwear", "idx": 1} if patch_chosen else {"name": "Nude", "idx": 0}
    choices = {"type": "fomod", "options": [
        {"name": "Main", "groups": [{"name": "Body", "choices": [chosen]}]},
        {"name": "Underwear Options", "groups": [{"name": "Color", "choices": []}]}]}

    payload, report = convert_vortex_choices_to_mo2_fomod_plus(choices, archive_path)
    native, reason = build_vortex_native_fomod_choices(
        {"selectionState": "known", "rawVortexChoices": choices}, archive_path)

    if patch_chosen:  # the page was shown, so the missing answer is an error
        assert payload is None and report["reason"] == "empty_or_invalid_select_exactly_one_group"
        assert native is None and reason == "saved_fomod_choice_violates_select_exactly_one"
    else:
        assert payload["steps"][1] == {
            "name": "Underwear Options", "groups": [{"name": "Color", "plugins": [], "deselected": []}]}
        assert native == choices


def _reconstruct(tmp_path: Path, steps: str, installed: dict[str, bytes]) -> dict:
    from mo2_vortex_bridge.fomod_reconstruction import reconstruct_fomod_from_installed_files

    archive_path = tmp_path / "layout.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", f'<config><installSteps order="Explicit">{steps}</installSteps></config>')
        for name in ("a.esp", "bb.esp"):
            archive.writestr(name, name)
    mod_dir = tmp_path / "Mod"
    mod_dir.mkdir()
    for name, data in installed.items():
        (mod_dir / name).write_bytes(data)
    return reconstruct_fomod_from_installed_files(mod_dir, archive_path)


def _one_group_step(step: str, group: str, option: str, source: str, extra: str = "") -> str:
    return (f'<installStep name="{step}">{extra}<optionalFileGroups><group name="{group}" type="SelectAny"><plugins>'
            f'<plugin name="{option}"><files><file source="{source}" destination="{source}" /></files></plugin>'
            '</plugins></group></optionalFileGroups></installStep>')


def test_reconstructed_choices_keep_the_positions_fomod_plus_counts(tmp_path: Path):
    """Pages were sorted by name and hidden ones left out, like in Bijin NPCs."""
    from mo2_vortex_bridge.companion import _native_fomod_plus_payload

    hidden = '<visible><flagDependency flag="never" value="On" /></visible>'
    record = _reconstruct(
        tmp_path,
        _one_group_step("Welcome", "Core", "A", "a.esp")
        + _one_group_step("REST", "First", "Never", "a.esp", hidden)
        + _one_group_step("REST", "", "B", "bb.esp"),
        {"a.esp": b"a.esp", "bb.esp": b"bb.esp"})
    assert record["selectionState"] == "known", record

    payload = _native_fomod_plus_payload({**record, "selectionSource": "reconstructed_fomod_plus"})

    assert payload == {"steps": [
        {"name": "Welcome", "groups": [{"name": "Core", "plugins": ["A"], "deselected": []}]},
        {"name": "REST", "groups": [{"name": "First", "plugins": [], "deselected": []}]},
        {"name": "REST", "groups": [{"name": "", "plugins": ["B"], "deselected": []}]},
    ]}


def test_equal_headings_need_the_installer_layout_to_be_placed():
    from mo2_vortex_bridge.companion import _native_fomod_plus_payload

    page = {"name": "Page", "stepName": "Page", "groups": [{"name": "Group", "groupName": "Group"}]}
    rows = [{"stepName": "Page", "groupName": "Group", "selectedPlugins": [name]} for name in ("A", "B")]
    record = {"selectionState": "known", "selections": rows}
    assert _native_fomod_plus_payload(record) is None
    payload = _native_fomod_plus_payload({**record, "fomodPlusLayout": [page, page]})
    assert [step["groups"][0]["plugins"] for step in payload["steps"]] == [["A"], ["B"]]
    assert _native_fomod_plus_payload({**record, "fomodPlusLayout": [page]}) is None


_EQUAL_PAGES = (
    _one_group_step("Options", "Kind", "All", "a.esp").replace(
        "<files>", '<conditionFlags><flag name="all">On</flag></conditionFlags><files>')
    + _one_group_step("REST", "Hair", "Babe", "bb.esp", '<visible><flagDependency flag="all" value="On" /></visible>')
    + _one_group_step("REST", "Hair", "Babe", "bb.esp", '<visible><flagDependency flag="all" value="Off" /></visible>'))


def test_equal_page_headings_are_converted_by_their_order(tmp_path: Path):
    archive_path = tmp_path / "equal.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", f'<config><installSteps order="Explicit">{_EQUAL_PAGES}</installSteps></config>')
    page = {"name": "REST", "groups": [{"name": "Hair", "choices": [{"name": "Babe", "idx": 0}]}]}
    options = [{"name": "Options", "groups": [{"name": "Kind", "choices": [{"name": "All", "idx": 0}]}]},
               page, {"name": "REST", "groups": [{"name": "Hair", "choices": []}]}]

    payload, report = convert_vortex_choices_to_mo2_fomod_plus({"type": "fomod", "options": options}, archive_path)

    assert report["status"] == "converted", report
    assert [step["groups"][0]["plugins"] for step in payload["steps"]] == [["All"], ["Babe"], []]
    # A page more or less than the archive has is not guessed.
    for wrong in (options[:2], options + [page]):
        assert convert_vortex_choices_to_mo2_fomod_plus({"type": "fomod", "options": wrong}, archive_path)[0] is None


def test_hidden_page_with_equal_heading_does_not_erase_the_visible_choice(tmp_path: Path):
    record = _reconstruct(tmp_path, _EQUAL_PAGES, {"a.esp": b"a.esp", "bb.esp": b"bb.esp"})
    assert record["selectionState"] == "known"
    assert [(row["groupName"], row.get("occurrence", 1), row["selectedPlugins"], row["visibility"])
            for row in record["selections"]] == [
        ("Kind", 1, ["All"], True), ("Hair", 1, ["Babe"], True), ("Hair", 2, [], False)]


@pytest.mark.parametrize("installed,expected", [
    ({"a.esp": b"a.esp"}, [["A"], []]),
    ({"bb.esp": b"bb.esp"}, [[], ["B"]]),
    ({"a.esp": b"a.esp", "bb.esp": b"bb.esp"}, [["A"], ["B"]]),
])
def test_two_visible_pages_with_equal_headings_keep_their_own_choice(tmp_path: Path, installed, expected):
    """All the way: installed files -> record -> MO2 -> record -> Vortex."""
    from mo2_vortex_bridge.companion import _native_fomod_plus_payload
    from mo2_vortex_bridge.fomod_matching import MATCH, MISMATCH, compare_fomod_selections
    from mo2_vortex_bridge.fomod_reconstruction import fomod_plus_meta_record
    from mo2_vortex_bridge.vortex_archive_installer import build_vortex_native_fomod_choices

    steps = _one_group_step("REST", "Hair", "A", "a.esp") + _one_group_step("REST", "Hair", "B", "bb.esp")
    record = _reconstruct(tmp_path, steps, installed)
    assert record["selectionState"] == "known"
    assert [row["selectedPlugins"] for row in record["selections"]] == expected

    payload = _native_fomod_plus_payload({**record, "selectionSource": "reconstructed_fomod_plus"})
    assert [step["groups"][0]["plugins"] for step in payload["steps"]] == expected
    from_mo2 = fomod_plus_meta_record(payload)
    assert from_mo2["selectionState"] == "known"
    native, reason = build_vortex_native_fomod_choices(from_mo2, tmp_path / "layout.zip")
    assert reason is None
    assert [[choice["name"] for choice in step["groups"][0]["choices"]] for step in native["options"]] == expected

    saved = _normalize_installer_choices(native, "test", {"status": "not_checked"})
    assert compare_fomod_selections(saved, from_mo2) == MATCH
    swapped = {**saved, "selections": saved["selections"][::-1]}
    assert compare_fomod_selections(swapped, from_mo2) == MISMATCH
