from __future__ import annotations

from pathlib import Path

from mo2_vortex_bridge import vortex_archive_installer as installer


def test_mo2_saved_fomod_choices_are_converted_to_vortex_native_indices(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "sample-fomod.zip"
    module_config = b'''<?xml version="1.0" encoding="UTF-8"?>
    <config><moduleName>Example</moduleName><installSteps>
      <installStep name="Core"><optionalFileGroups>
        <group name="Body" type="SelectExactlyOne"><plugins>
          <plugin name="A - Default" type="Required" />
          <plugin name="B - Alternate" type="Optional" />
        </plugins></group>
        <group name="Textures" type="SelectAny"><plugins>
          <plugin name="HD" type="Optional" />
          <plugin name="2K" type="Optional" />
          <plugin name="4K" type="Optional" />
        </plugins></group>
      </optionalFileGroups></installStep>
    </installSteps></config>'''
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("wrapper/fomod/ModuleConfig.xml", module_config)

    choices, reason = installer.build_vortex_native_fomod_choices({
        "installerType": "fomod",
        "selectionState": "known",
        "selections": [
            {"stepName": "Core", "groupName": "Body", "groupType": "SelectExactlyOne",
             "selectedPlugins": ["B - Alternate"]},
            {"stepName": "Core", "groupName": "Textures", "groupType": "SelectAny",
             "selectedPlugins": ["HD", "4K"]},
        ],
    }, archive)

    assert reason is None
    assert choices == {
        "type": "fomod",
        "options": [{
            "name": "Core",
            "groups": [
                {"name": "Body", "choices": [{"name": "B - Alternate", "idx": 1}]},
                {"name": "Textures", "choices": [
                    {"name": "HD", "idx": 0}, {"name": "4K", "idx": 2},
                ]},
            ],
        }],
    }


def test_vortex_saved_fomod_choices_are_revalidated_against_selected_archive(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "vortex-source-fomod.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "fomod/ModuleConfig.xml",
            '<config><installSteps><installStep name="Step"><optionalFileGroups>'
            '<group name="Group" type="SelectExactlyOne"><plugins>'
            '<plugin name="Other" type="Optional" /><plugin name="Option" type="Optional" />'
            '</plugins></group></optionalFileGroups></installStep></installSteps></config>',
        )
    raw_choices = {
        "type": "fomod",
        "options": [{"name": "Step", "groups": [{
            "name": "Group", "choices": [{"name": "Option", "idx": 1}],
        }]}],
    }
    result, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "known", "rawVortexChoices": raw_choices, "selections": [],
    }, archive)
    assert result == raw_choices
    assert reason is None

    # Same names, but a stale saved index is rederived from the selected archive.
    raw_choices["options"][0]["groups"][0]["choices"][0]["idx"] = 0
    result, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "known", "rawVortexChoices": raw_choices, "selections": [],
    }, archive)
    assert result == {
        "type": "fomod",
        "options": [{"name": "Step", "groups": [{
            "name": "Group", "choices": [{"name": "Option", "idx": 1}],
        }]}],
    }
    assert reason is None



def test_complete_fomod_selection_state_is_accepted_for_compatibility(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "complete-state.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "fomod/ModuleConfig.xml",
            '<config><installSteps><installStep name="Step"><optionalFileGroups>'
            '<group name="Group" type="SelectAtMostOne"><plugins>'
            '<plugin name="Default" type="Optional" /></plugins></group>'
            '</optionalFileGroups></installStep></installSteps></config>',
        )
    choices, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "complete",
        "selections": [{"stepName": "Step", "groupName": "Group", "selectedPlugins": []}],
    }, archive)

    assert reason is None
    assert choices == {
        "type": "fomod",
        "options": [{"name": "Step", "groups": [{"name": "Group", "choices": []}]}],
    }

def test_unknown_or_partial_fomod_selections_are_not_used(tmp_path: Path) -> None:
    archive = tmp_path / "mod.zip"
    archive.write_bytes(b"not a zip")
    result, reason = installer.build_vortex_native_fomod_choices({
        "installerType": "fomod", "selectionState": "partial", "selections": [],
    }, archive)
    assert result is None
    assert reason == "source_fomod_selection_not_complete"


def test_fomod_mapping_fails_closed_when_plugin_name_does_not_match_archive(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "fomod/ModuleConfig.xml",
            '<config><installSteps><installStep name="Step"><optionalFileGroups>'
            '<group name="Group" type="SelectExactlyOne"><plugins>'
            '<plugin name="Option A" type="Optional" /></plugins></group>'
            '</optionalFileGroups></installStep></installSteps></config>',
        )
    result, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "known",
        "selections": [{"stepName": "Step", "groupName": "Group", "selectedPlugins": ["Wrong Option"]}],
    }, archive)
    assert result is None
    assert reason == "saved_fomod_plugin_cannot_be_resolved_uniquely"


def test_fomod_mapping_rejects_doctype_and_entity_declarations(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "unsafe.zip"
    xml = b'<!DOCTYPE config [<!ENTITY x SYSTEM "file:///etc/passwd">]><config>&x;</config>'
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("fomod/ModuleConfig.xml", xml)
    result, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "known",
        "selections": [{"stepName": "Step", "groupName": "Group", "selectedPlugins": []}],
    }, archive)
    assert result is None
    assert reason == "fomod_module_config_contains_forbidden_xml_declaration"
