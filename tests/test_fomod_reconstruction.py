from __future__ import annotations

import configparser
import json
import logging
import zipfile
from pathlib import Path

import pytest

from mo2_vortex_bridge import fomod_assignment
from mo2_vortex_bridge.fomod_reconstruction import (
    fomod_plus_database_record,
    fomod_plus_meta_record,
    load_fomod_plus_database,
    read_fomod_module_config_identity,
    reconstruct_fomod_from_installed_files,
)


@pytest.fixture(autouse=True, params=["File Assignment", "Installation Simulation"])
def method(request, monkeypatch) -> str:
    """Run every test as usual and with the Installation Simulation alone."""
    if request.param == "Installation Simulation":
        assign = fomod_assignment.assign_files
        monkeypatch.setattr(fomod_assignment, "assign_files", lambda *args: fomod_assignment.Assignment(
            installer=assign(*args).installer))
    return request.param


def test_fomod_plus_meta_uses_native_plugins_and_deselected_keys() -> None:
    raw = {
        "steps": [{
            "name": "Main",
            "groups": [{
                "name": "Texture",
                "type": "SelectExactlyOne",
                "plugins": ["2K"],
                "deselected": ["4K"],
            }],
        }],
    }
    result = fomod_plus_meta_record(json.dumps(raw), mod_name="Example")
    assert result is not None
    assert result["selectionState"] == "known"
    assert result["selectionSource"] == "fomod_plus_meta_ini"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]
    assert result["selections"][0]["deselectedPlugins"] == ["4K"]


def test_fomod_plus_database_read_and_lookup(tmp_path: Path) -> None:
    db_path = tmp_path / "fomod.db"
    db_path.write_text(json.dumps([{
        "modId": 123,
        "displayName": "Example Mod",
        "options": [
            {"name": "2K", "step": "Main", "group": "Texture", "selectionState": "Selected"},
            {"name": "4K", "step": "Main", "group": "Texture", "selectionState": "Available"},
        ],
    }]), encoding="utf-8")
    database = load_fomod_plus_database(tmp_path)
    result = fomod_plus_database_record(database, "123", "Example Mod")
    assert result is not None
    assert result["selectionState"] == "partial"
    assert result["selectionSource"] == "fomod_plus_database_hint"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]


def _write_test_archive(path: Path, plugin_file: str, installed_bytes: bytes) -> None:
    xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<config>
  <installSteps>
    <installStep name="Main">
      <optionalFileGroups>
        <group name="Texture" type="SelectExactlyOne">
          <plugins>
            <plugin name="2K"><files><file source="choices/2k.dds" destination="textures/armor.dds" /></files></plugin>
            <plugin name="4K"><files><file source="choices/4k.dds" destination="textures/armor.dds" /></files></plugin>
          </plugins>
        </group>
      </optionalFileGroups>
    </installStep>
  </installSteps>
</config>'''.encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)
        archive.writestr("choices/2k.dds", b"2k-content")
        archive.writestr("choices/4k.dds", b"4k-content-is-longer")


def test_module_config_identity_hashes_exact_unique_xml_member(tmp_path: Path) -> None:
    import hashlib

    archive_path = tmp_path / "identity.zip"
    _write_test_archive(archive_path, "unused", b"")
    with zipfile.ZipFile(archive_path, "r") as archive:
        expected = hashlib.sha256(archive.read("fomod/ModuleConfig.xml")).hexdigest()

    identity = read_fomod_module_config_identity(archive_path)
    assert identity["moduleConfigIdentityState"] == "verified"
    assert identity["moduleConfigSha256"] == expected
    assert identity["moduleConfigPath"] == "fomod/ModuleConfig.xml"

    mod_dir = tmp_path / "Example Mod"
    (mod_dir / "textures").mkdir(parents=True)
    (mod_dir / "textures" / "armor.dds").write_bytes(b"2k-content")
    reconstructed = reconstruct_fomod_from_installed_files(mod_dir, archive_path)
    assert reconstructed["moduleConfigSha256"] == expected
    assert reconstructed["moduleConfigIdentityState"] == "verified"


def test_module_config_identity_fails_closed_for_missing_or_duplicate_members(tmp_path: Path) -> None:
    plain = tmp_path / "plain.zip"
    with zipfile.ZipFile(plain, "w") as archive:
        archive.writestr("readme.txt", "not a FOMOD")
    assert read_fomod_module_config_identity(plain)["moduleConfigIdentityState"] == "not_present"

    duplicate = tmp_path / "duplicate-config.zip"
    with zipfile.ZipFile(duplicate, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", "<config/>")
        archive.writestr("FOMOD/moduleconfig.XML", "<config/>")
    assert read_fomod_module_config_identity(duplicate)["moduleConfigIdentityState"] == "ambiguous"


def test_reconstruction_uses_size_scan_then_hash_for_ambiguous_size(tmp_path: Path) -> None:
    archive_path = tmp_path / "example.zip"
    _write_test_archive(archive_path, "unused", b"")
    mod_dir = tmp_path / "Example Mod"
    (mod_dir / "textures").mkdir(parents=True)
    # The source files have different actual sizes. The quick pass can select
    # one candidate by the uncompressed size without hashing the other.
    (mod_dir / "textures" / "armor.dds").write_bytes(b"2k-content")
    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path, logging.getLogger("test"))
    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]


def test_reconstruction_returns_not_applicable_without_module_config(tmp_path: Path) -> None:
    archive_path = tmp_path / "plain.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("Data/readme.txt", "not a fomod")
    mod_dir = tmp_path / "Plain"
    mod_dir.mkdir()
    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)
    assert result["selectionState"] == "not_applicable"
    assert result["installerType"] == "none"


def _write_equal_size_archive(path: Path) -> None:
    xml = '''<?xml version="1.0" encoding="UTF-8"?>
<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="2K"><files><file source="choices/2k.dds" destination="textures/armor.dds" /></files></plugin>
<plugin name="4K"><files><file source="choices/4k.dds" destination="textures/armor.dds" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''.encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)
        archive.writestr("choices/2k.dds", b"aaaaaaaaaa")
        archive.writestr("choices/4k.dds", b"bbbbbbbbbb")


def test_reconstruction_uses_exact_scan_when_quick_pass_has_multiple_matches(tmp_path: Path, method: str) -> None:
    archive_path = tmp_path / "same-size.zip"
    _write_equal_size_archive(archive_path)
    mod_dir = tmp_path / "Example Mod"
    (mod_dir / "textures").mkdir(parents=True)
    (mod_dir / "textures" / "armor.dds").write_bytes(b"bbbbbbbbbb")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["4K"]
    assert result["reconstruction"]["methodName"] == method
    assert result["reconstruction"]["unresolvedGroups"] == []


def test_reconstruction_records_unknown_option_availability_without_losing_proven_selection(tmp_path: Path) -> None:
    archive_path = tmp_path / "conditional.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="2K"><files><file source="2k.dds" destination="textures/armor.dds" /></files></plugin>
<plugin name="4K"><dependencies><dependencies operator="And"><fileDependency file="required.esp" state="Active" /></dependencies></dependencies>
<files><file source="4k.dds" destination="textures/armor.dds" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''.encode("utf-8")
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)
        archive.writestr("2k.dds", b"2k")
        archive.writestr("4k.dds", b"4k")
    mod_dir = tmp_path / "Conditional Mod"
    (mod_dir / "textures").mkdir(parents=True)
    (mod_dir / "textures" / "armor.dds").write_bytes(b"2k")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]
    assert "4K" in result["selections"][0]["availabilityUncertainPlugins"]


def test_companion_prefers_fomod_plus_meta_without_touching_archive(tmp_path: Path) -> None:
    import configparser
    from mo2_vortex_bridge.companion import _mo2_fomod_from_ini

    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str.lower
    ini.add_section("Plugins")
    ini.set("Plugins", "FOMOD Plus\\fomod", json.dumps({
        "steps": [{"name": "Main", "groups": [{
            "name": "Texture", "type": "SelectExactlyOne",
            "plugins": ["2K"], "deselected": ["4K"],
        }]}],
    }))
    ini.add_section("Bridge Metadata")
    ini.set("Bridge Metadata", "fomodSelectionsJson", json.dumps({
        "selectionState": "known",
        "selections": [{"stepName": "Main", "groupName": "Texture", "selectedPlugins": ["4K"]}],
    }))
    missing_mod = tmp_path / "this-folder-does-not-exist"
    result = _mo2_fomod_from_ini(
        ini, logging.getLogger("test"), "Example Mod",
        mod_dir=missing_mod, archive_path=tmp_path / "large-archive.7z",
    )
    assert result is not None
    assert result["selectionSource"] == "fomod_plus_meta_ini"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]


def test_companion_treats_global_fomod_plus_database_as_unverified_hint(tmp_path: Path) -> None:
    import configparser
    from mo2_vortex_bridge.companion import _mo2_fomod_from_ini

    database_path = tmp_path / "fomod.db"
    database_path.write_text(json.dumps([{
        "modId": 123, "displayName": "Example Mod", "options": [
            {"name": "2K", "step": "Main", "group": "Texture", "selectionState": "Selected"},
            {"name": "4K", "step": "Main", "group": "Texture", "selectionState": "Deselected"},
        ],
    }]), encoding="utf-8")
    database = load_fomod_plus_database(tmp_path)
    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str.lower
    missing_mod = tmp_path / "this-folder-does-not-exist"

    result = _mo2_fomod_from_ini(
        ini, logging.getLogger("test"), "Example Mod", mod_dir=missing_mod,
        archive_path=tmp_path / "not-opened.7z", nexus_mod_id="123",
        fomod_plus_database=database,
    )

    assert result is not None
    assert result["selectionSource"] == "fomod_plus_database_hint"
    assert result["selectionState"] == "partial"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]
    assert result["selections"][0]["deselectedPlugins"] == ["4K"]


def test_fomod_plus_missing_selection_fields_is_partial_not_explicit_empty():
    result = fomod_plus_meta_record(json.dumps({
        "steps": [{"name": "Main", "groups": [{
            "name": "Texture", "type": "SelectExactlyOne", "plugins": ["2K"],
        }]}],
    }), mod_name="Example")
    assert result is not None
    assert result["selectionState"] == "partial"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]
    assert "selectionFieldsComplete" in result["selections"][0]


def test_incomplete_fomod_plus_does_not_block_installed_file_reconstruction(tmp_path: Path):
    from mo2_vortex_bridge.companion import _mo2_fomod_from_ini

    archive_path = tmp_path / "example.zip"
    _write_test_archive(archive_path, "unused", b"")
    mod_dir = tmp_path / "Example Mod"
    (mod_dir / "textures").mkdir(parents=True)
    (mod_dir / "textures" / "armor.dds").write_bytes(b"2k-content")

    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str.lower
    ini.add_section("Plugins")
    ini.set("Plugins", "FOMOD Plus\\fomod", json.dumps({
        "steps": [{"name": "Main", "groups": [{
            "name": "Texture", "type": "SelectExactlyOne", "plugins": ["2K"],
        }]}],
    }))
    result = _mo2_fomod_from_ini(
        ini, logging.getLogger("test"), "Example Mod", mod_dir=mod_dir,
        archive_path=archive_path,
    )
    assert result is not None
    assert result["selectionState"] == "known"
    assert result["selectionSource"] == "reconstructed_from_installed_files"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]


def _write_custom_fomod_archive(path: Path, config_path: str, xml: str, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(config_path, xml.encode("utf-8"))
        for member, content in members.items():
            archive.writestr(member, content)


def test_reconstruction_resolves_nested_module_config_archive_prefix(tmp_path: Path) -> None:
    archive_path = tmp_path / "nested-fomod.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Core" type="SelectExactlyOne"><plugins>
<plugin name="Base"><files><file source="files/base.txt" destination="Data/base.txt" /></files></plugin>
<plugin name="Alt"><files><file source="files/alt.txt" destination="Data/alt.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(
        archive_path, "Package/Subfolder/fomod/ModuleConfig.xml", xml,
        {
            "Package/Subfolder/files/base.txt": b"base-content",
            "Package/Subfolder/files/alt.txt": b"alternative-content",
        },
    )
    mod_dir = tmp_path / "Nested Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "base.txt").write_bytes(b"base-content")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Base"]
    assert result["rawReference"] == "nested-fomod.zip!Package/Subfolder/fomod/ModuleConfig.xml"


def test_reconstruction_select_all_uses_declared_group_rule(tmp_path: Path) -> None:
    archive_path = tmp_path / "select-all.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Required" type="SelectAll"><plugins>
<plugin name="Core"><files><file source="files/core.txt" destination="Data/core.txt" /></files></plugin>
<plugin name="Patch"><files><file source="files/patch.txt" destination="Data/patch.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(
        archive_path, "fomod/ModuleConfig.xml", xml,
        {"files/core.txt": b"core", "files/patch.txt": b"patch"},
    )
    mod_dir = tmp_path / "Select All Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "core.txt").write_bytes(b"core")
    (mod_dir / "Data" / "patch.txt").write_bytes(b"patch")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Core", "Patch"]


def test_reconstruction_preserves_valid_zero_selection_for_select_at_most_one(tmp_path: Path) -> None:
    archive_path = tmp_path / "zero-selection.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Optional" type="SelectAtMostOne"><plugins>
<plugin name="Optional Patch"><files><file source="files/patch.txt" destination="Data/patch.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(
        archive_path, "fomod/ModuleConfig.xml", xml,
        {"files/patch.txt": b"optional-patch"},
    )
    mod_dir = tmp_path / "No Optional Patch"
    (mod_dir / "Data").mkdir(parents=True)

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == []


def test_reconstruction_resolves_select_any_writer_when_final_target_bytes_are_unique(tmp_path: Path) -> None:
    archive_path = tmp_path / "overlapping-target.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Optional Textures" type="SelectAny"><plugins>
<plugin name="A"><files><file source="files/a.txt" destination="Data/shared.txt" /></files></plugin>
<plugin name="B"><files><file source="files/b.txt" destination="Data/shared.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(
        archive_path, "fomod/ModuleConfig.xml", xml,
        {"files/a.txt": b"option-a", "files/b.txt": b"option-b"},
    )
    mod_dir = tmp_path / "Overlapping Options"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "shared.txt").write_bytes(b"option-a")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["A"]


def test_reconstruction_rejects_multiple_nested_module_config_files(tmp_path: Path) -> None:
    archive_path = tmp_path / "multiple-fomods.zip"
    xml = "<config><installSteps /></config>"
    _write_custom_fomod_archive(
        archive_path, "one/fomod/ModuleConfig.xml", xml,
        {"two/fomod/ModuleConfig.xml": xml.encode("utf-8")},
    )
    mod_dir = tmp_path / "Multiple Configs"
    mod_dir.mkdir()

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "unknown"
    assert result["reason"] == "multiple_module_config_files"


def test_vortex_to_mo2_target_matching_reconstructs_from_unique_installation_archive(tmp_path: Path) -> None:
    import configparser
    from mo2_vortex_bridge.transfer import _mo2_target_fomod_for_matching

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    archive_path = downloads / "example.zip"
    _write_test_archive(archive_path, "unused", b"")

    candidate_folder = tmp_path / "mods" / "Example Mod"
    (candidate_folder / "textures").mkdir(parents=True)
    (candidate_folder / "textures" / "armor.dds").write_bytes(b"2k-content")
    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str.lower
    ini.add_section("General")
    ini.set("General", "installationFile", "example.zip")

    result = _mo2_target_fomod_for_matching(
        candidate_folder, ini, downloads, logging.getLogger("test"),
    )

    assert result is not None
    assert result["selectionState"] == "known"
    assert result["selectionSource"] == "reconstructed_from_installed_files"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]


def test_vortex_to_mo2_target_matching_does_not_guess_duplicate_archive_names(tmp_path: Path) -> None:
    import configparser
    from mo2_vortex_bridge.transfer import _mo2_target_fomod_for_matching

    downloads = tmp_path / "downloads"
    (downloads / "one").mkdir(parents=True)
    (downloads / "two").mkdir(parents=True)
    _write_test_archive(downloads / "one" / "example.zip", "unused", b"")
    _write_test_archive(downloads / "two" / "example.zip", "unused", b"")

    candidate_folder = tmp_path / "mods" / "Example Mod"
    (candidate_folder / "textures").mkdir(parents=True)
    (candidate_folder / "textures" / "armor.dds").write_bytes(b"2k-content")
    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str.lower
    ini.add_section("General")
    ini.set("General", "installationFile", "example.zip")

    result = _mo2_target_fomod_for_matching(
        candidate_folder, ini, downloads, logging.getLogger("test"),
    )

    assert result is None


def test_reconstruction_rejects_duplicate_or_case_colliding_module_config_entries(tmp_path: Path) -> None:
    import warnings

    xml = b"<config><installSteps /></config>"
    cases = (
        ("fomod/ModuleConfig.xml", "ambiguous_module_config_member"),
        ("FOMOD/moduleconfig.XML", "multiple_module_config_files"),
    )
    for index, (second_name, expected_reason) in enumerate(cases):
        archive_path = tmp_path / f"duplicate-config-{index}.zip"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("fomod/ModuleConfig.xml", xml)
                archive.writestr(second_name, xml)

        mod_dir = tmp_path / f"Duplicate Config {index}"
        mod_dir.mkdir()
        result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

        assert result["selectionState"] == "unknown"
        assert result["reason"] == expected_reason


def test_reconstruction_does_not_guess_when_referenced_archive_member_is_ambiguous(tmp_path: Path) -> None:
    import warnings

    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="2K"><files><file source="files/choice.txt" destination="Data/output.txt" /></files></plugin>
<plugin name="4K"><files><file source="files/other.txt" destination="Data/output.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''.encode("utf-8")
    duplicate_variants = (
        ("files/choice.txt", "files/choice.txt"),
        ("files/choice.txt", "Files/Choice.txt"),
    )
    for index, (first_name, second_name) in enumerate(duplicate_variants):
        archive_path = tmp_path / f"ambiguous-source-{index}.zip"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("fomod/ModuleConfig.xml", xml)
                archive.writestr(first_name, b"choice-data")
                archive.writestr(second_name, b"second-data")
                archive.writestr("files/other.txt", b"other")

        mod_dir = tmp_path / f"Ambiguous Source {index}"
        (mod_dir / "Data").mkdir(parents=True)
        (mod_dir / "Data" / "output.txt").write_bytes(b"choice-data")
        result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

        assert result["selectionState"] == "unknown"
        assert result["selections"] == []
        assert any("ambiguous_archive_member" in warning
                   for warning in result["reconstruction"]["forwardSimulation"]["modelWarnings"])


def test_reconstruction_ignores_duplicate_archive_members_unrelated_to_fomod_sources(tmp_path: Path) -> None:
    import warnings

    archive_path = tmp_path / "unrelated-duplicate.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Core" type="SelectExactlyOne"><plugins>
<plugin name="Core"><files><file source="files/core.txt" destination="Data/core.txt" /></files></plugin>
<plugin name="Optional"><files><file source="files/optional.txt" destination="Data/optional.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''.encode("utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("fomod/ModuleConfig.xml", xml)
            archive.writestr("files/core.txt", b"core-data")
            archive.writestr("files/optional.txt", b"optional-data")
            archive.writestr("unused/duplicate.txt", b"first")
            archive.writestr("unused/duplicate.txt", b"second")

    mod_dir = tmp_path / "Unrelated Duplicate"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "core.txt").write_bytes(b"core-data")
    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Core"]


def test_reconstruction_does_not_guess_when_referenced_folder_contains_ambiguous_member(tmp_path: Path) -> None:
    import warnings

    archive_path = tmp_path / "ambiguous-folder-source.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Textures" type="SelectExactlyOne"><plugins>
<plugin name="Pack A"><files><folder source="files/pack-a" destination="Data/Textures" /></files></plugin>
<plugin name="Pack B"><files><file source="files/pack-b.txt" destination="Data/Textures/texture.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''.encode("utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("fomod/ModuleConfig.xml", xml)
            archive.writestr("files/pack-a/texture.txt", b"texture-a")
            archive.writestr("Files/Pack-A/Texture.TXT", b"texture-b")
            archive.writestr("files/pack-b.txt", b"pack-b")

    mod_dir = tmp_path / "Ambiguous Folder Source"
    (mod_dir / "Data" / "Textures").mkdir(parents=True)
    (mod_dir / "Data" / "Textures" / "texture.txt").write_bytes(b"texture-a")
    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "unknown"
    assert result["selections"] == []
    assert any("ambiguous_archive_member" in warning
               for warning in result["reconstruction"]["forwardSimulation"]["modelWarnings"])


def _write_revision033_fomod_archive(path: Path, xml: str, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml.encode("utf-8"))
        for name, content in members.items():
            archive.writestr(name, content)


def test_reconstruction_does_not_ignore_standard_visible_step_condition(tmp_path: Path) -> None:
    archive_path = tmp_path / "visible-step.zip"
    _write_revision033_fomod_archive(archive_path, '''<config><installSteps>
<installStep name="Conditional step"><visible operator="And">
<flagDependency flag="InstallPatch" value="Yes" /></visible>
<optionalFileGroups><group name="Patch" type="SelectExactlyOne"><plugins>
<plugin name="Patch"><files><file source="patch.esp" destination="patch.esp" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>''', {"patch.esp": b"patch"})
    mod_dir = tmp_path / "Visible Mod"
    mod_dir.mkdir()
    (mod_dir / "patch.esp").write_bytes(b"patch")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    # No earlier selected plugin sets InstallPatch, so the native FOMOD flag
    # state is known to be unset and this step is hidden (not an unknown step).
    assert result["selectionState"] == "known"
    assert len(result["selections"]) == 1
    hidden_step_group = result["selections"][0]
    assert hidden_step_group["visibility"] is False
    assert hidden_step_group["selectedPlugins"] == []
    assert hidden_step_group["selectionCompleteness"] == "not_applicable_hidden"
    assert hidden_step_group["resolutionState"] == "not_applicable_hidden"
    assert result["reconstruction"]["groupsChecked"] == 0
    assert result["reconstruction"]["hiddenGroups"] == [{
        "stepName": "Conditional step", "groupName": "Patch",
        "groupType": "SelectExactlyOne", "state": "hidden",
        "reason": "visibility_condition_false",
    }]
    assert result["reconstruction"]["unresolvedGroups"] == []
    assert result["reconstruction"]["forwardSimulation"]["reproductionState"] == "mismatch"


def test_reconstruction_does_not_ignore_conditional_option_type_descriptor(tmp_path: Path) -> None:
    archive_path = tmp_path / "conditional-option-type.zip"
    _write_revision033_fomod_archive(archive_path, '''<config><installSteps>
<installStep name="Main"><optionalFileGroups><group name="Patch" type="SelectExactlyOne"><plugins>
<plugin name="Patch"><typeDescriptor><dependencyType><defaultType><type name="Optional" /></defaultType>
<patterns><pattern><dependencies operator="And"><flagDependency flag="EnablePatch" value="Yes" /></dependencies>
<type name="NotUsable" /></pattern></patterns></dependencyType></typeDescriptor>
<files><file source="patch.esp" destination="patch.esp" /></files></plugin>
<plugin name="No patch"><files><file source="none.esp" destination="patch.esp" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>''', {
        "patch.esp": b"patch", "none.esp": b"none",
    })
    mod_dir = tmp_path / "Conditional Type Mod"
    mod_dir.mkdir()
    (mod_dir / "patch.esp").write_bytes(b"patch")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    # EnablePatch has not been set by an earlier selection, so the first
    # conditional type pattern is false and the declared Optional default applies.
    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Patch"]


def test_reconstruction_does_not_ignore_module_level_conditional_file_installs(tmp_path: Path) -> None:
    archive_path = tmp_path / "conditional-file-installs.zip"
    _write_revision033_fomod_archive(archive_path, '''<config><installSteps>
<installStep name="Main"><optionalFileGroups><group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="2K"><files><file source="2k.dds" destination="textures/armor.dds" /></files></plugin>
<plugin name="4K"><files><file source="4k.dds" destination="textures/armor.dds" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps>
<conditionalFileInstalls><patterns><pattern><dependencies operator="And">
<flagDependency flag="HighResolution" value="Yes" /></dependencies><files>
<file source="patch.dds" destination="textures/armor.dds" /></files></pattern></patterns></conditionalFileInstalls>
</config>''', {"2k.dds": b"2k", "4k.dds": b"4k-long", "patch.dds": b"patch"})
    mod_dir = tmp_path / "Conditional Files Mod"
    (mod_dir / "textures").mkdir(parents=True)
    # The installed bytes alone match one declared option, but a conditional
    # post-step file install can overwrite the same target.
    (mod_dir / "textures" / "armor.dds").write_bytes(b"2k")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]
    # HighResolution is never set by any selected option, so the conditional
    # overwrite does not run in the native flag state for this installation.
    assert result["reconstruction"]["forwardSimulation"]["modelWarnings"] == []


def test_non_overlapping_conditional_file_install_does_not_hide_group_selection(tmp_path: Path) -> None:
    archive_path = tmp_path / "conditional-file-no-overlap.zip"
    _write_revision033_fomod_archive(archive_path, '''<config><installSteps>
<installStep name="Main"><optionalFileGroups><group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="2K"><files><file source="2k.dds" destination="textures/armor.dds" /></files></plugin>
<plugin name="4K"><files><file source="4k.dds" destination="textures/armor.dds" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps>
<conditionalFileInstalls><patterns><pattern><dependencies operator="And">
<flagDependency flag="HighResolution" value="Yes" /></dependencies><files>
<file source="patch.esp" destination="patches/optional.esp" /></files></pattern></patterns></conditionalFileInstalls>
</config>''', {"2k.dds": b"2k", "4k.dds": b"4k-long", "patch.esp": b"patch"})
    mod_dir = tmp_path / "Conditional Files Non-Overlap Mod"
    (mod_dir / "textures").mkdir(parents=True)
    (mod_dir / "textures" / "armor.dds").write_bytes(b"2k")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]
    assert result["reconstruction"]["conditionalFileInstallTargetCollisionGroups"] is None


def test_reconstruction_does_not_select_static_not_usable_plugin(tmp_path: Path) -> None:
    archive_path = tmp_path / "not-usable-plugin.zip"
    _write_revision033_fomod_archive(archive_path, '''<config><installSteps>
<installStep name="Main"><optionalFileGroups><group name="Patch" type="SelectExactlyOne"><plugins>
<plugin name="Blocked"><typeDescriptor><type name="NotUsable" /></typeDescriptor>
<files><file source="blocked.esp" destination="patch.esp" /></files></plugin>
<plugin name="Allowed"><typeDescriptor><type name="Optional" /></typeDescriptor>
<files><file source="allowed.esp" destination="patch.esp" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>''', {
        "blocked.esp": b"blocked", "allowed.esp": b"allowed",
    })
    mod_dir = tmp_path / "Not Usable Mod"
    mod_dir.mkdir()
    (mod_dir / "patch.esp").write_bytes(b"allowed")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Allowed"]


@pytest.mark.parametrize("group_type", ["SelectExactlyOne", "SelectAtMostOne"])
def test_required_option_is_selected_and_occupies_single_slot(
    tmp_path: Path, group_type: str,
) -> None:
    archive_path = tmp_path / "required-plugin.zip"
    xml = f'''<config><installSteps>
<installStep name="Main"><optionalFileGroups><group name="Patch" type="{group_type}"><plugins>
<plugin name="Required"><typeDescriptor><type name="Required" /></typeDescriptor>
<files><file source="required.esp" destination="patch.esp" /></files></plugin>
<plugin name="Optional"><typeDescriptor><type name="Optional" /></typeDescriptor>
<files><file source="optional.esp" destination="patch.esp" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_revision033_fomod_archive(archive_path, xml, {
        "required.esp": b"required", "optional.esp": b"optional",
    })
    mod_dir = tmp_path / "Required Plugin Mod"
    mod_dir.mkdir()
    (mod_dir / "patch.esp").write_bytes(b"required")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Required"]


@pytest.mark.parametrize("group_type", ["SelectExactlyOne", "SelectAtMostOne"])
def test_multiple_required_options_leave_restrictive_group_unresolved(
    tmp_path: Path, group_type: str,
) -> None:
    archive_path = tmp_path / "multiple-required-plugin.zip"
    xml = f'''<config><installSteps>
<installStep name="Main"><optionalFileGroups><group name="Patch" type="{group_type}"><plugins>
<plugin name="Required A"><typeDescriptor><type name="Required" /></typeDescriptor>
<files><file source="required-a.esp" destination="patches/required-a.esp" /></files></plugin>
<plugin name="Required B"><typeDescriptor><type name="Required" /></typeDescriptor>
<files><file source="required-b.esp" destination="patches/required-b.esp" /></files></plugin>
<plugin name="Optional"><typeDescriptor><type name="Optional" /></typeDescriptor>
<files><file source="optional.esp" destination="patches/optional.esp" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_revision033_fomod_archive(archive_path, xml, {
        "required-a.esp": b"required-a", "required-b.esp": b"required-b", "optional.esp": b"optional",
    })
    mod_dir = tmp_path / "Multiple Required Mod"
    (mod_dir / "patches").mkdir(parents=True)
    (mod_dir / "patches" / "required-a.esp").write_bytes(b"required-a")
    (mod_dir / "patches" / "required-b.esp").write_bytes(b"required-b")
    (mod_dir / "patches" / "optional.esp").write_bytes(b"optional")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "unknown"
    assert result["selections"] == []
    assert result["reason"] == "no_valid_installation_solution"
    assert result["reconstruction"]["invalidGroupConstraints"]


def test_required_plugin_flags_feed_later_step_dependencies(tmp_path: Path) -> None:
    archive_path = tmp_path / "required-flags.zip"
    xml = '''<config><installSteps>
<installStep name="Base"><optionalFileGroups><group name="Base" type="SelectExactlyOne"><plugins>
<plugin name="Mandatory"><typeDescriptor><type name="Required" /></typeDescriptor>
<conditionFlags><flag name="mandatory-mode" value="enabled" /></conditionFlags></plugin>
<plugin name="Decoy"><typeDescriptor><type name="Optional" /></typeDescriptor>
<files><file source="decoy.txt" destination="Data/decoy.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Conditional"><optionalFileGroups><group name="Feature" type="SelectExactlyOne"><plugins>
<plugin name="Feature"><dependencies><flagDependency flag="mandatory-mode" value="enabled" /></dependencies>
<files><file source="feature.txt" destination="Data/feature.txt" /></files></plugin>
<plugin name="Fallback"><files><file source="fallback.txt" destination="Data/fallback.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
</installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "decoy.txt": b"decoy", "feature.txt": b"feature", "fallback.txt": b"fallback",
    })
    mod_dir = tmp_path / "Required Flags Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "feature.txt").write_bytes(b"feature")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert [item["selectedPlugins"] for item in result["selections"]] == [["Mandatory"], ["Feature"]]


def test_all_not_usable_options_do_not_forge_a_valid_exactly_one_selection(tmp_path: Path) -> None:
    archive_path = tmp_path / "all-not-usable.zip"
    _write_revision033_fomod_archive(archive_path, '''<config><installSteps>
<installStep name="Main"><optionalFileGroups><group name="Disabled" type="SelectExactlyOne"><plugins>
<plugin name="Blocked A"><typeDescriptor><type name="NotUsable" /></typeDescriptor></plugin>
<plugin name="Blocked B"><typeDescriptor><type name="NotUsable" /></typeDescriptor></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>''', {})
    mod_dir = tmp_path / "All Not Usable Mod"
    mod_dir.mkdir()

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "unknown"
    assert result["selections"] == []
    assert result["reason"] == "no_valid_installation_solution"
    assert result["reconstruction"]["invalidGroupConstraints"]


def test_reconstruction_does_not_use_required_file_output_as_option_evidence(tmp_path: Path) -> None:
    archive_path = tmp_path / "required-output-overlap.zip"
    xml = '''<config>
<requiredInstallFiles><file source="required.txt" destination="Data/shared.txt" /></requiredInstallFiles>
<installSteps><installStep name="Main"><optionalFileGroups><group name="Patch" type="SelectExactlyOne"><plugins>
<plugin name="Matching option"><files><file source="option.txt" destination="Data/shared.txt" /></files></plugin>
<plugin name="Other option"><files><file source="other.txt" destination="Data/other.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps>
</config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "required.txt": b"same-final-bytes", "option.txt": b"same-final-bytes",
        "other.txt": b"other-option",
    })
    mod_dir = tmp_path / "Required File Overlap"
    (mod_dir / "Data").mkdir(parents=True)
    # The shared target alone does not distinguish the required writer from
    # the matching option, but the absence of the Other option's unique output
    # target rules out that alternative in this SelectExactlyOne group.
    (mod_dir / "Data" / "shared.txt").write_bytes(b"same-final-bytes")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Matching option"]


def test_reconstruction_does_not_use_a_later_group_overwrite_as_earlier_group_evidence(tmp_path: Path) -> None:
    archive_path = tmp_path / "cross-step-output-overlap.zip"
    xml = '''<config><installSteps>
<installStep name="First step"><optionalFileGroups><group name="First group" type="SelectExactlyOne"><plugins>
<plugin name="First option"><files><file source="first.txt" destination="Data/shared.txt" /></files></plugin>
<plugin name="First alternative"><files><file source="first-alt.txt" destination="Data/shared.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Second step"><optionalFileGroups><group name="Second group" type="SelectExactlyOne"><plugins>
<plugin name="Second option"><files><file source="second.txt" destination="Data/shared.txt" /></files></plugin>
<plugin name="Second alternative"><files><file source="second-alt.txt" destination="Data/second-alt.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
</installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "first.txt": b"first-output", "first-alt.txt": b"first-other",
        "second.txt": b"second-output", "second-alt.txt": b"second-other",
    })
    mod_dir = tmp_path / "Cross Group Overlap"
    (mod_dir / "Data").mkdir(parents=True)
    # Only the final bytes remain after ordered installer steps. They cannot
    # establish the earlier group's selection state.
    (mod_dir / "Data" / "shared.txt").write_bytes(b"second-output")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    # The second step replaces the file in any case, so both choices give the same mod.
    assert result["selectionState"] == "known"
    first, second = result["selections"]
    assert second["selectedPlugins"] == ["Second option"]
    assert (first["selectedPlugins"], first["filteredNoEffectPlugins"]) == (["First alternative"], ["First option"])
    assert first["equivalentSelections"] == [["First alternative"], ["First option"]]


def test_reconstruction_rejects_file_descriptors_with_install_condition_flags(tmp_path: Path) -> None:
    descriptors = (
        'installIfUsable="true"',
        'alwaysInstall="true"',
        'priority="5"',
    )
    for index, attribute in enumerate(descriptors):
        archive_path = tmp_path / f"conditional-file-descriptor-{index}.zip"
        xml = f'''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Patch" type="SelectExactlyOne"><plugins>
<plugin name="Conditional option"><files>
<file source="patch.txt" destination="Data/patch.txt" {attribute} />
</files></plugin>
<plugin name="Other option"><files><file source="other.txt" destination="Data/patch.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
        _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
            "patch.txt": b"patch-content", "other.txt": b"other-content",
        })
        mod_dir = tmp_path / f"Conditional Descriptor {index}"
        (mod_dir / "Data").mkdir(parents=True)
        (mod_dir / "Data" / "patch.txt").write_bytes(b"patch-content")

        result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

        assert result["selectionState"] == "known"
        assert result["selections"][0]["selectedPlugins"] == ["Conditional option"]



def test_ambiguous_required_file_keeps_target_for_cross_group_collision_detection(tmp_path: Path) -> None:
    import warnings

    archive_path = tmp_path / "ambiguous-required-overlap.zip"
    xml = '''<config>
<requiredInstallFiles><file source="required.txt" destination="Data/shared.txt" /></requiredInstallFiles>
<installSteps><installStep name="Main"><optionalFileGroups><group name="Patch" type="SelectExactlyOne"><plugins>
<plugin name="Matching option"><files><file source="option.txt" destination="Data/shared.txt" /></files></plugin>
<plugin name="Other option"><files><file source="other.txt" destination="Data/other.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps>
</config>'''
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("fomod/ModuleConfig.xml", xml)
            archive.writestr("required.txt", b"required-one")
            archive.writestr("Required.txt", b"required-two")
            archive.writestr("option.txt", b"required-one")
            archive.writestr("other.txt", b"other-option")
    mod_dir = tmp_path / "Ambiguous Required Overlap"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "shared.txt").write_bytes(b"required-one")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Matching option"]
    assert any("ambiguous_archive_member" in warning
               for warning in result["reconstruction"]["forwardSimulation"]["modelWarnings"])


def test_reconstruction_rejects_multiple_descriptors_in_one_plugin_for_same_target(tmp_path: Path) -> None:
    archive_path = tmp_path / "same-plugin-target-overlap.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Patch" type="SelectExactlyOne"><plugins>
<plugin name="Combined option"><files>
<file source="first.txt" destination="Data/shared.txt" />
<file source="second.txt" destination="Data/shared.txt" />
</files></plugin>
<plugin name="Other option"><files><file source="other.txt" destination="Data/other.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "first.txt": b"first-output", "second.txt": b"second-output",
        "other.txt": b"other-output",
    })
    mod_dir = tmp_path / "Same Plugin Duplicate Targets"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "shared.txt").write_bytes(b"first-output")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Combined option"]
    assert result["reconstruction"]["forwardSimulation"]["reproductionState"] == "mismatch"


def test_reconstruction_evaluates_nested_flag_conditions_in_order(tmp_path: Path, method: str) -> None:
    archive_path = tmp_path / "flag-conditions.zip"
    xml = '''<config>
<installSteps>
  <installStep name="Base">
    <optionalFileGroups><group name="Base Choice" type="SelectExactlyOne"><plugins>
      <plugin name="Enable Patch"><conditionFlags><flag name="patch-mode" value="on" /></conditionFlags>
        <files><file source="base/enable.txt" destination="Data/base.txt" /></files></plugin>
      <plugin name="No Patch"><files><file source="base/disable.txt" destination="Data/base.txt" /></files></plugin>
    </plugins></group></optionalFileGroups>
  </installStep>
  <installStep name="Conditional Patch">
    <visible><dependencies operator="And">
      <flagDependency flag="patch-mode" value="on" />
      <dependencies operator="Or">
        <fileDependency file="external.esp" state="Active" />
        <flagDependency flag="patch-mode" value="on" />
      </dependencies>
    </dependencies></visible>
    <optionalFileGroups><group name="Patch" type="SelectExactlyOne"><plugins>
      <plugin name="Patch A"><files><file source="patch/a.txt" destination="Data/patch.txt" /></files></plugin>
      <plugin name="Patch B"><files><file source="patch/b.txt" destination="Data/patch.txt" /></files></plugin>
    </plugins></group></optionalFileGroups>
  </installStep>
</installSteps>
</config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "base/enable.txt": b"enabled", "base/disable.txt": b"disabled",
        "patch/a.txt": b"patch-a", "patch/b.txt": b"patch-b-longer",
    })
    mod_dir = tmp_path / "Flag Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "base.txt").write_bytes(b"enabled")
    (mod_dir / "Data" / "patch.txt").write_bytes(b"patch-a")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert [item["selectedPlugins"] for item in result["selections"]] == [["Enable Patch"], ["Patch A"]]
    assert result["reconstruction"]["conditionEvaluator"] == "tri_state_flag_dependencies_v1"
    if method == "Installation Simulation":
        assert result["reconstruction"]["conditionsEvaluated"] == 1


def test_reconstruction_marks_flag_hidden_group_not_applicable(tmp_path: Path) -> None:
    archive_path = tmp_path / "hidden-flag-group.zip"
    xml = '''<config><installSteps>
<installStep name="Base"><optionalFileGroups><group name="Base" type="SelectExactlyOne"><plugins>
<plugin name="Enable"><conditionFlags><flag name="feature" value="on" /></conditionFlags>
<files><file source="enable.txt" destination="Data/base.txt" /></files></plugin>
<plugin name="Disable"><files><file source="disable.txt" destination="Data/base.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Optional"><optionalFileGroups><group name="Hidden" type="SelectExactlyOne">
<visible><dependencies><flagDependency flag="feature" value="off" /></dependencies></visible>
<plugins><plugin name="Hidden Option"><files><file source="hidden.txt" destination="Data/hidden.txt" /></files></plugin></plugins>
</group></optionalFileGroups></installStep>
</installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "enable.txt": b"enabled", "disable.txt": b"disabled", "hidden.txt": b"hidden",
    })
    mod_dir = tmp_path / "Hidden Group Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "base.txt").write_bytes(b"enabled")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert [item["selectedPlugins"] for item in result["selections"]] == [["Enable"], []]
    hidden = result["selections"][1]
    assert hidden["visibility"] is False
    assert hidden["selectionCompleteness"] == "not_applicable_hidden"
    assert hidden["resolutionState"] == "not_applicable_hidden"
    assert result["reconstruction"]["groupsChecked"] == 1
    assert result["reconstruction"]["unresolvedGroups"] == []


def test_reconstruction_propagates_unknown_flags_from_ambiguous_group(tmp_path: Path) -> None:
    archive_path = tmp_path / "unknown-flag.zip"
    xml = '''<config><installSteps>
<installStep name="Base"><optionalFileGroups><group name="Ambiguous" type="SelectExactlyOne"><plugins>
<plugin name="Option A"><conditionFlags><flag name="feature" value="on" /></conditionFlags>
<files><file source="a.txt" destination="Data/shared.txt" /></files></plugin>
<plugin name="Option B"><files><file source="b.txt" destination="Data/shared.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Conditional"><visible><dependencies>
<flagDependency flag="feature" value="on" />
</dependencies></visible><optionalFileGroups><group name="Follow-up" type="SelectExactlyOne"><plugins>
<plugin name="Follow-up Option"><files><file source="follow.txt" destination="Data/follow.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
</installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "a.txt": b"same", "b.txt": b"same", "follow.txt": b"follow",
    })
    mod_dir = tmp_path / "Unknown Flag Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "shared.txt").write_bytes(b"same")
    (mod_dir / "Data" / "follow.txt").write_bytes(b"follow")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert [row["selectedPlugins"] for row in result["selections"]] == [["Option A"], ["Follow-up Option"]]


def test_reconstruction_uses_flag_dependencies_to_exclude_unusable_plugin(tmp_path: Path) -> None:
    archive_path = tmp_path / "plugin-flag-dependency.zip"
    xml = '''<config><installSteps>
<installStep name="Base"><optionalFileGroups><group name="Base" type="SelectExactlyOne"><plugins>
<plugin name="Set off"><conditionFlags><flag name="variant" value="off" /></conditionFlags>
<files><file source="base-off.txt" destination="Data/base.txt" /></files></plugin>
<plugin name="Set on"><conditionFlags><flag name="variant" value="on" /></conditionFlags>
<files><file source="base-on.txt" destination="Data/base.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Conditional"><optionalFileGroups><group name="Conditional" type="SelectExactlyOne"><plugins>
<plugin name="Unavailable"><dependencies><flagDependency flag="variant" value="on" /></dependencies>
<files><file source="unavailable.txt" destination="Data/unavailable.txt" /></files></plugin>
<plugin name="Available"><files><file source="available.txt" destination="Data/available.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
</installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "base-off.txt": b"off", "base-on.txt": b"on",
        "unavailable.txt": b"unavailable", "available.txt": b"available",
    })
    mod_dir = tmp_path / "Plugin Dependency Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "base.txt").write_bytes(b"off")
    (mod_dir / "Data" / "available.txt").write_bytes(b"available")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert [item["selectedPlugins"] for item in result["selections"]] == [["Set off"], ["Available"]]


def test_reconstruction_resolves_conditional_plugin_type_from_prior_flag(tmp_path: Path) -> None:
    archive_path = tmp_path / "conditional-type.zip"
    xml = '''<config><installSteps>
<installStep name="Base"><optionalFileGroups><group name="Base" type="SelectExactlyOne"><plugins>
<plugin name="Enable"><conditionFlags><flag name="type-switch" value="yes" /></conditionFlags>
<files><file source="enable.txt" destination="Data/base.txt" /></files></plugin>
<plugin name="Disable"><files><file source="disable.txt" destination="Data/base.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Conditional Type"><optionalFileGroups><group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="Conditional Option"><typeDescriptor><dependencyType>
<defaultType name="NotUsable" /><patterns><pattern><dependencies>
<flagDependency flag="type-switch" value="yes" />
</dependencies><type name="Optional" /></pattern></patterns>
</dependencyType></typeDescriptor><files><file source="option.txt" destination="Data/option.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
</installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "enable.txt": b"enabled", "disable.txt": b"disabled", "option.txt": b"option",
    })
    mod_dir = tmp_path / "Conditional Type Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "base.txt").write_bytes(b"enabled")
    (mod_dir / "Data" / "option.txt").write_bytes(b"option")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert [item["selectedPlugins"] for item in result["selections"]] == [["Enable"], ["Conditional Option"]]


def test_reconstruction_keeps_unavailable_file_dependency_unknown(tmp_path: Path) -> None:
    archive_path = tmp_path / "file-condition-stays-unknown.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="Plain"><files><file source="plain.txt" destination="Data/plain.txt" /></files></plugin>
<plugin name="Conditional"><dependencies><dependencies operator="And">
<fileDependency file="external.esp" state="Active" />
</dependencies></dependencies><files><file source="conditional.txt" destination="Data/conditional.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "plain.txt": b"plain", "conditional.txt": b"conditional",
    })
    mod_dir = tmp_path / "Unknown File Condition"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "plain.txt").write_bytes(b"plain")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Plain"]
    assert result["selections"][0]["availabilityUncertainPlugins"] == ["Conditional"]


def test_reconstruction_does_not_use_same_group_option_flags_to_resolve_peer_option(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "same-group-flag-dependency.zip"
    xml = '''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Mode" type="SelectExactlyOne"><plugins>
<plugin name="Enable feature"><conditionFlags><flag name="feature" value="on" /></conditionFlags>
<files><file source="enable.txt" destination="Data/mode.txt" /></files></plugin>
<plugin name="Dependent feature"><typeDescriptor><dependencyType>
<defaultType><type name="NotUsable" /></defaultType><patterns><pattern><dependencies>
<flagDependency flag="feature" value="on" />
</dependencies><type name="Optional" /></pattern></patterns>
</dependencyType></typeDescriptor>
<files><file source="dependent.txt" destination="Data/dependent.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "enable.txt": b"enabled", "dependent.txt": b"dependent",
    })
    mod_dir = tmp_path / "Same Group Flags"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "mode.txt").write_bytes(b"enabled")
    (mod_dir / "Data" / "dependent.txt").write_bytes(b"dependent")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["Enable feature"]
    assert result["selections"][0]["availabilityUncertainPlugins"] == []
    assert result["reconstruction"]["forwardSimulation"]["reproductionState"] == "mismatch"


def test_reconstruction_keeps_module_file_dependencies_unresolved(tmp_path: Path) -> None:
    archive_path = tmp_path / "module-file-dependency.zip"
    xml = '''<config><moduleDependencies><dependencies operator="And">
<fileDependency file="External.esm" state="Active" />
</dependencies></moduleDependencies><installSteps>
<installStep name="Main"><optionalFileGroups><group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="Option A"><files><file source="a.txt" destination="Data/texture.txt" /></files></plugin>
<plugin name="Option B"><files><file source="b.txt" destination="Data/texture.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "a.txt": b"a", "b.txt": b"b-longer",
    })
    mod_dir = tmp_path / "Module File Dependency"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "texture.txt").write_bytes(b"a")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "unknown"
    assert result["selections"] == []
    assert result["reason"] == "module_dependencies_unresolved"


def test_reconstruction_does_not_skip_unknown_earlier_dependency_type_pattern(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "ordered-conditional-type-patterns.zip"
    xml = '''<config><installSteps>
<installStep name="Base"><optionalFileGroups><group name="Base" type="SelectExactlyOne"><plugins>
<plugin name="Ambiguous flag"><conditionFlags><flag name="possible" value="yes" /></conditionFlags>
<files><file source="base-a.txt" destination="Data/base.txt" /></files></plugin>
<plugin name="Other flag"><files><file source="base-b.txt" destination="Data/base.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
<installStep name="Conditional type"><optionalFileGroups><group name="Texture" type="SelectExactlyOne"><plugins>
<plugin name="Candidate"><typeDescriptor><dependencyType>
<defaultType><type name="NotUsable" /></defaultType><patterns>
<pattern><dependencies><fileDependency file="External.esm" state="Active" /></dependencies>
<type name="NotUsable" /></pattern>
<pattern><dependencies><flagDependency flag="definitely-on" value="yes" /></dependencies>
<type name="Optional" /></pattern>
</patterns></dependencyType></typeDescriptor>
<files><file source="candidate.txt" destination="Data/candidate.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep>
</installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {
        "base-a.txt": b"same", "base-b.txt": b"same", "candidate.txt": b"candidate",
    })
    mod_dir = tmp_path / "Ordered Pattern Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "base.txt").write_bytes(b"same")
    (mod_dir / "Data" / "candidate.txt").write_bytes(b"candidate")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    # Both base options install the same file and nothing reads the flag.
    assert result["selectionState"] == "known"
    base, texture = result["selections"]
    assert base["equivalentSelections"] == [["Ambiguous flag"], ["Other flag"]]
    assert texture["selectedPlugins"] == ["Candidate"]


def test_mo2_saved_fomod_choices_are_enriched_with_unique_target_module_config_identity(tmp_path: Path) -> None:
    import configparser
    import hashlib
    import json
    from mo2_vortex_bridge.transfer import _mo2_target_fomod_for_matching

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    archive_path = downloads / "target.zip"
    xml = b"<config><installSteps /></config>"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)
    candidate_folder = tmp_path / "mods" / "Target Mod"
    candidate_folder.mkdir(parents=True)
    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str.lower
    ini.add_section("General")
    ini.set("General", "installationFile", "target.zip")
    ini.add_section("Bridge Metadata")
    ini.set("Bridge Metadata", "fomodSelectionsJson", json.dumps({
        "installerType": "fomod", "selectionState": "known",
        "selections": [{"stepName": "Main", "groupName": "Textures",
                        "groupType": "SelectAny", "selectedPlugins": ["2K"]}],
    }))

    without_identity = _mo2_target_fomod_for_matching(
        candidate_folder, ini, downloads, logging.getLogger("test"),
    )
    assert without_identity is not None
    assert "moduleConfigSha256" not in without_identity

    with_identity = _mo2_target_fomod_for_matching(
        candidate_folder, ini, downloads, logging.getLogger("test"),
        require_module_config_identity=True,
    )
    assert with_identity is not None
    assert with_identity["moduleConfigIdentityState"] == "verified"
    assert with_identity["moduleConfigSha256"] == hashlib.sha256(xml).hexdigest()


def test_module_config_identity_rejects_archive_symlink(tmp_path: Path) -> None:
    from mo2_vortex_bridge.fomod_reconstruction import read_fomod_module_config_identity

    archive_path = tmp_path / "real.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", b"<config />")
    link_path = tmp_path / "linked.zip"
    try:
        link_path.symlink_to(archive_path)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not available on this platform")

    result = read_fomod_module_config_identity(link_path)
    assert result["moduleConfigIdentityState"] == "unverified"
    assert result["moduleConfigIdentityReason"] == "archive_symlink"


def test_mo2_fomod_candidate_normalizes_mod_matching_nested_payload(tmp_path: Path):
    import configparser
    from mo2_vortex_bridge.transfer import _normalise_mo2_fomod_candidate

    folder = tmp_path / "Matched Mod"
    folder.mkdir()
    ini = configparser.ConfigParser(interpolation=None)
    ini.add_section("General")
    candidate = ("matched-mod-key", (folder, ini))

    normalized = _normalise_mo2_fomod_candidate(candidate)

    assert normalized is not None
    assert normalized[0] == folder
    assert normalized[1] is ini


def test_mo2_fomod_candidate_rejects_malformed_nested_payload():
    from mo2_vortex_bridge.transfer import _normalise_mo2_fomod_candidate

    assert _normalise_mo2_fomod_candidate(("matched-mod-key", ("not-a-folder", ()))) is None


def test_mo2_target_fomod_matching_accepts_real_mod_matching_context_candidate_shape(tmp_path: Path):
    import configparser
    from mo2_vortex_bridge.mod_matching import ModMatchingContext
    from mo2_vortex_bridge.transfer import (
        _mo2_target_fomod_for_matching,
        _normalise_mo2_fomod_candidate,
    )

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    archive_path = downloads / "mapped-target.zip"
    xml = '''<?xml version="1.0" encoding="UTF-8"?>
<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Textures" type="SelectAny"><plugins><plugin name="2K"><files><file source="files/texture.txt" destination="Data/texture.txt" /></files></plugin></plugins></group>
</optionalFileGroups></installStep></installSteps></config>'''
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml, {"files/texture.txt": b"2k"})

    candidate_folder = tmp_path / "mods" / "Mapped Target"
    (candidate_folder / "Data").mkdir(parents=True)
    (candidate_folder / "Data" / "texture.txt").write_bytes(b"2k")
    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str.lower
    ini.add_section("General")
    ini.set("General", "installationFile", archive_path.name)

    context = ModMatchingContext([["name"]], logging.getLogger("test.mo2-fomod-candidate"))
    context.add_target(
        "mapped-target-key", (candidate_folder, ini), name_aliases=["Mapped Target"],
        archive_file_metadata={"fileName": archive_path.name, "format": "zip", "sizeBytes": archive_path.stat().st_size},
    )
    context.find_candidates_across_rows({"name": "Mapped Target"}, logger=logging.getLogger("test.mo2-fomod-candidate"))
    candidate_entry = context.last_candidate_result[0]

    normalized = _normalise_mo2_fomod_candidate(candidate_entry)
    assert normalized is not None
    assert normalized[0] == candidate_folder
    assert normalized[1] is ini

    result = _mo2_target_fomod_for_matching(
        normalized[0], normalized[1], downloads, logging.getLogger("test.mo2-fomod-candidate"),
    )
    assert result is not None
    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["2K"]


def test_reconstruction_recovers_misdeclared_utf8_module_config(tmp_path: Path):
    archive_path = tmp_path / "misdeclared-config.zip"
    xml = '''<?xml version="1.0" encoding="UTF-16"?>
<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Body" type="SelectExactlyOne"><plugins>
<plugin name="A"><files><file source="files/a.txt" destination="Data/a.txt" /></files></plugin>
<plugin name="B"><files><file source="files/b.txt" destination="Data/b.txt" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''.encode("utf-8")
    _write_custom_fomod_archive(archive_path, "fomod/ModuleConfig.xml", xml.decode("utf-8"), {
        "files/a.txt": b"A", "files/b.txt": b"B",
    })
    mod_dir = tmp_path / "Misdeclared Config Mod"
    (mod_dir / "Data").mkdir(parents=True)
    (mod_dir / "Data" / "a.txt").write_bytes(b"A")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["A"]
    assert result["moduleConfigIdentityState"] == "verified"


_INFO_PAGE = '''<installStep name="Introduction"><optionalFileGroups><group name="Introduction" type="{kind}"><plugins>
<plugin name="Introduction"><conditionFlags><flag name="seen">On</flag></conditionFlags>
<typeDescriptor><type name="NotUsable" /></typeDescriptor></plugin>
</plugins></group></optionalFileGroups></installStep>'''


@pytest.mark.parametrize("kind", ["SelectAll", "SelectExactlyOne"])
def test_not_usable_information_page_does_not_block_reconstruction(tmp_path: Path, kind: str) -> None:
    """FSMP starts with such a page; the installers check it like any other."""
    archive_path = tmp_path / "information-page.zip"
    _write_revision033_fomod_archive(archive_path, f'''<config><installSteps order="Explicit">
{_INFO_PAGE.format(kind=kind)}
<installStep name="AVX"><optionalFileGroups><group name="AVX" type="SelectExactlyOne"><plugins>
<plugin name="No AVX"><files><file source="plain.dll" destination="SKSE/hdt.dll" /></files></plugin>
<plugin name="AVX2"><files><file source="avx2.dll" destination="SKSE/hdt.dll" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>''', {
        "plain.dll": b"plain", "avx2.dll": b"avx2-build",
    })
    mod_dir = tmp_path / "Information Page Mod"
    (mod_dir / "SKSE").mkdir(parents=True)
    (mod_dir / "SKSE" / "hdt.dll").write_bytes(b"avx2-build")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert {row["stepName"]: row["selectedPlugins"] for row in result["selections"]} == {
        "Introduction": ["Introduction"], "AVX": ["AVX2"]}


@pytest.mark.parametrize("blocked_installed", [True, False])
def test_not_usable_file_option_in_select_all_is_decided_by_installed_files(
    tmp_path: Path, blocked_installed: bool,
) -> None:
    archive_path = tmp_path / "select-all-blocked.zip"
    _write_revision033_fomod_archive(archive_path, '''<config><installSteps>
<installStep name="Main"><optionalFileGroups><group name="All" type="SelectAll"><plugins>
<plugin name="Core"><typeDescriptor><type name="Optional" /></typeDescriptor>
<files><file source="core.esp" destination="core.esp" /></files></plugin>
<plugin name="Blocked"><typeDescriptor><type name="NotUsable" /></typeDescriptor>
<files><file source="blocked.esp" destination="blocked.esp" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>''', {
        "core.esp": b"core", "blocked.esp": b"blocked",
    })
    mod_dir = tmp_path / "Select All Mod"
    mod_dir.mkdir()
    (mod_dir / "core.esp").write_bytes(b"core")
    if blocked_installed:
        (mod_dir / "blocked.esp").write_bytes(b"blocked")

    result = reconstruct_fomod_from_installed_files(mod_dir, archive_path)

    assert result["selectionState"] == "known"
    assert sorted(result["selections"][0]["selectedPlugins"]) == (
        ["Blocked", "Core"] if blocked_installed else ["Core"])


def test_module_config_from_seven_zip_is_read_again_only_after_the_archive_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mo2_vortex_bridge import fomod_reconstruction as module

    archive_path = tmp_path / "mod.7z"
    archive_path.write_bytes(b"first")
    member = "fomod/ModuleConfig.xml"
    key = (str(archive_path.resolve()), archive_path.stat().st_size, archive_path.stat().st_mtime_ns, member)
    monkeypatch.setattr(module, "_module_config_bytes", module.OrderedDict())
    module._remember_module_config(key, b"<config/>")
    reader = module._ArchiveReader(archive_path)
    monkeypatch.setattr(reader, "_reader_command", lambda _member: pytest.fail("archive read again"))
    assert reader.read_member(member) == b"<config/>"

    archive_path.write_bytes(b"changed content")
    fresh = module._ArchiveReader(archive_path)
    monkeypatch.setattr(fresh, "_reader_command", lambda _member: (_ for _ in ()).throw(RuntimeError("read")))
    with pytest.raises(RuntimeError, match="read"):
        fresh.read_member(member)
