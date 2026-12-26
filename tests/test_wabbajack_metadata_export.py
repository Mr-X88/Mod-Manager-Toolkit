from __future__ import annotations

import json
import logging
import zipfile

import pytest
from pathlib import Path

from mo2_vortex_bridge.bundle import create_bundle, inspect_bundle, read_bundle_contents
from mo2_vortex_bridge.collection_transfer import (
    CollectionTransferError,
    export_wabbajack_modlist_as_collection_bundle,
    inspect_wabbajack_profile_snapshots,
    _wabbajack_safe_meta_text,
    _wabbajack_safe_state,
    _wabbajack_safe_url,
    _wabbajack_archive_source,
    _wabbajack_hash_is_valid,
    inspect_wabbajack_local_fomod_inputs,
    load_wabbajack_fomod_sidecar,
    save_wabbajack_fomod_sidecar,
)
from mo2_vortex_bridge.wabbajack import xxhash64_base64
from mo2_vortex_bridge.collection_transfer import _wabbajack_parse_profile_snapshot
from mo2_vortex_bridge.companion import _manifest_base

LOGGER = logging.getLogger("test.wabbajack.metadata-export")
LOGGER.addHandler(logging.NullHandler())


def _write_wabbajack(
    path: Path,
    *,
    duplicate_archive_hash: bool = False,
    multi_archive_profile_folder: bool = False,
    duplicate_fomod_meta: bool = False,
    extra_profile_snapshot: bool = False,
    duplicate_profile_name_case: bool = False,
    duplicate_inline_zip_member_id: bool = False,
    omit_inline_size: bool = False,
    invalid_inline_hash: bool = False,
    malformed_archive_hash: bool = False,
    noncanonical_inline_hash: bool = False,
    missing_archive_hash_path: bool = False,
    omit_fomod_meta: bool = False,
) -> None:
    fomod_plus = json.dumps({
        "steps": [{"name": "Main", "groups": [{
            "name": "Core", "type": "SelectExactlyOne",
            "plugins": ["High Resolution"], "deselected": ["Low Resolution"],
        }]}],
    })
    inline_payloads = {
        "profile-plugins": b"Skyrim.esm\r\nExample.esp\r\n",
        "profile-loadorder": b"Skyrim.esm\r\nExample.esp\r\n",
        "profile-modlist": b"+Example Mod\r\n-Some Disabled Mod\r\n",
        "fomod-meta": (
            "[General]\nmodid=123\n"
            "[Plugins]\nFOMOD Plus\\fomod=" + fomod_plus + "\n"
        ).encode("utf-8"),
    }

    if extra_profile_snapshot:
        inline_payloads.update({
            "profile-extended-plugins": b"Skyrim.esm\r\nExtendedOnly.esp\r\n",
            "profile-extended-loadorder": b"Skyrim.esm\r\nExtendedOnly.esp\r\n",
            "profile-extended-modlist": b"+Extended Only Mod\r\n-Extended Disabled Mod\r\n",
        })
    if duplicate_profile_name_case:
        inline_payloads.update({
            "profile-case-plugins": b"Skyrim.esm\r\nCaseOnly.esp\r\n",
            "profile-case-loadorder": b"Skyrim.esm\r\nCaseOnly.esp\r\n",
            "profile-case-modlist": b"+Case Only Mod\r\n",
        })

    if duplicate_fomod_meta:
        inline_payloads["fomod-meta-duplicate"] = inline_payloads["fomod-meta"]

    def inline_directive(source_id: str, target: str, payload: bytes) -> dict:
        record = {
            "$type": "InlineFile", "Hash": xxhash64_base64(payload),
            "SourceDataID": source_id, "To": target,
        }
        if not omit_inline_size:
            record["Size"] = len(payload)
        return record

    modlist = {
        "Name": "Metadata Test Pack",
        "Author": "Example Author",
        "Description": "A metadata-only test list.",
        "Version": "1.2.3.4",
        "GameType": "SkyrimSpecialEdition",
        "WabbajackVersion": "4.3.0.2",
        "Readme": "https://example.invalid/readme",
        "Website": "https://example.invalid/home",
        "Community": "https://example.invalid/community",
        "IsNSFW": False,
        "OtherGames": ["Fallout4"],
        "Image": "modlist-image.png",
        "AdditionalMetadata": {"theme": "survival", "homepage": "https://example.invalid/?campaign=wj"},
        "Archives": [
            {
                "Name": "Example Mod-123-456-1-2-3.7z",
                "Hash": "AQIDBAUGBwg=",
                "Size": 123456,
                "Meta": "[General]\nmodID=123\nfileID=456\nversion=1.2.3\nmodName=Example Mod\nauthor=Example Author\napiToken=private-meta-token\n[CustomSection]\ncustomValue=preserved\nlocalPath=C:\\Users\\Player\\Downloads\\archive.7z\n",
                "State": {
                    "$type": "NexusDownloader, Wabbajack.Lib",
                    "GameName": "SkyrimSpecialEdition",
                    "ModID": 123,
                    "FileID": 456,
                    "Name": "Example Mod",
                    "Version": "1.2.3",
                    "Author": "Example Author",
                },
            },
            {
                "Name": "Direct Mod.zip",
                "Hash": "AQIDBAUGBwg=" if duplicate_archive_hash else "CQoLDA0ODxA=",
                "Size": 4096,
                "Meta": "[General]\nversion=0.9\n",
                "State": {
                    "$type": "HttpDownloader, Wabbajack.Lib",
                    "Url": "https://downloads.example.invalid/direct-mod.zip?source=wabbajack&access_token=private-token",
                    "Headers": ["Accept: application/octet-stream", "Authorization: Bearer private-token"],
                },
            },
            {
                "Name": "Official Game File.cab",
                "Hash": "ERITFBUWFxg=",
                "Size": 8192,
                "Meta": "",
                "State": {"$type": "GameFileSource, Wabbajack.Lib", "Name": "Skyrim Data"},
            },
        ] + ([{
            "Name": "Example Mod Patch-123-789-1-0.7z",
            "Hash": "ICEiIyQlJic=",
            "Size": 654321,
            "Meta": "[General]\nmodID=123\nfileID=789\nversion=1.0\nmodName=Example Mod Patch\n",
            "State": {
                "$type": "NexusDownloader, Wabbajack.Lib",
                "GameName": "SkyrimSpecialEdition", "ModID": 123, "FileID": 789,
                "Name": "Example Mod Patch", "Version": "1.0",
            },
        }] if multi_archive_profile_folder else []),
        "Directives": [
            {
                "$type": "FromArchive",
                "ArchiveHashPath": ["AQIDBAUGBwg=", "Data\\Example.esp"],
                "Hash": "aGFzaDE=", "Size": 2048, "To": "mods\\Example Mod\\Data\\Example.esp",
            },
            *([{
                "$type": "FromArchive",
                "ArchiveHashPath": ["ICEiIyQlJic=", "meshes\\ExamplePatch.nif"],
                "Hash": "bmV3cGF0Y2g=", "Size": 512, "To": "mods\\Example Mod\\meshes\\ExamplePatch.nif",
            }] if multi_archive_profile_folder else []),
            {
                "$type": "FromArchive",
                # Path-only legacy references do not contain Wabbajack's
                # required archive hash and must remain unresolved.
                "ArchiveHashPath": ["meshes\\example.nif"],
                "Hash": "aGFzaDI=", "Size": 2048, "To": "mods\\Direct Mod\\meshes\\example.nif",
            },
            inline_directive("profile-plugins", "profiles\\Default\\plugins.txt", inline_payloads["profile-plugins"]),
            inline_directive("profile-loadorder", "profiles\\Default\\loadorder.txt", inline_payloads["profile-loadorder"]),
            inline_directive("profile-modlist", "profiles\\Default\\modlist.txt", inline_payloads["profile-modlist"]),
            *([inline_directive(
                "profile-extended-plugins", "profiles\\Extended\\plugins.txt", inline_payloads["profile-extended-plugins"],
            ), inline_directive(
                "profile-extended-loadorder", "profiles\\Extended\\loadorder.txt", inline_payloads["profile-extended-loadorder"],
            ), inline_directive(
                "profile-extended-modlist", "profiles\\Extended\\modlist.txt", inline_payloads["profile-extended-modlist"],
            )] if extra_profile_snapshot else []),
            *([inline_directive(
                "profile-case-plugins", "profiles\\default\\plugins.txt", inline_payloads["profile-case-plugins"],
            ), inline_directive(
                "profile-case-loadorder", "profiles\\default\\loadorder.txt", inline_payloads["profile-case-loadorder"],
            ), inline_directive(
                "profile-case-modlist", "profiles\\default\\modlist.txt", inline_payloads["profile-case-modlist"],
            )] if duplicate_profile_name_case else []),
            *([] if omit_fomod_meta else [inline_directive(
                "fomod-meta", "mods\\Example Mod\\meta.ini", inline_payloads["fomod-meta"],
            )]),
            *([inline_directive(
                "fomod-meta-duplicate", "mods\\Example Mod\\meta.ini",
                inline_payloads["fomod-meta-duplicate"],
            )] if duplicate_fomod_meta else []),
        ],
    }
    if malformed_archive_hash:
        # Valid Base64 bytes followed by whitespace are not canonical values.
        modlist["Archives"][0]["Hash"] = "AQIDBAUGBwg= "
        modlist["Directives"][0]["ArchiveHashPath"][0] = "AQIDBAUGBwg= "
    if missing_archive_hash_path:
        modlist["Directives"][0].pop("ArchiveHashPath", None)
    if invalid_inline_hash:
        first_inline = next(item for item in modlist["Directives"] if item.get("$type") == "InlineFile")
        first_inline["Hash"] = "AAAAAAAAAAA="  # canonical 8-byte xxHash encoding, wrong payload hash
    if noncanonical_inline_hash:
        first_inline = next(item for item in modlist["Directives"] if item.get("$type") == "InlineFile")
        first_inline["Hash"] = first_inline["Hash"] + " "

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("modlist", json.dumps(modlist, ensure_ascii=False))
        for source_id, payload in inline_payloads.items():
            archive.writestr(source_id, payload)
        if duplicate_inline_zip_member_id:
            # ZIP permits duplicate member names; Wabbajack's SourceDataID must
            # not be resolved by silently accepting whichever entry zipfile picks.
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                archive.writestr("profile-plugins", b"Skyrim.esm\r\nInjected duplicate.esp\r\n")
        # Unrelated inline data must remain unread and must not be extracted.
        archive.writestr("unrelated-inline-payload", b"unrelated payload")


def test_wabbajack_analysis_exports_collection_profile_data_json_without_cli_or_mod_downloads(tmp_path, monkeypatch):
    original = tmp_path / "Metadata Test Pack.wabbajack"
    output = tmp_path / "Metadata_Test_Profile_Data.json"
    _write_wabbajack(original)

    def no_installer(*_args, **_kwargs):
        raise AssertionError("Wabbajack CLI must not run for metadata-only analysis")

    monkeypatch.setattr("mo2_vortex_bridge.wabbajack.run_official_installer", no_installer)

    result = export_wabbajack_modlist_as_collection_bundle(
        original, output, LOGGER,
        catalogue_record={"namespacedName": "ExampleRepo/metadata_test", "repositoryName": "ExampleRepo"},
    )

    assert result["mods"] == 2
    assert result["archives"] == 3
    assert result["directives"] == 6
    assert output.is_file()
    checked = inspect_bundle(output, LOGGER)
    assert checked["container"] == "json"
    manifest, extra = read_bundle_contents(output)
    assert extra == {}
    assert manifest["source"]["manager"] == "wabbajack"
    assert manifest["game"]["domain"] == "skyrimspecialedition"
    assert manifest["package"]["tags"] == ["metadata-companion", "wabbajack", "analysis-only"]
    # Archive records remain separate from the actual embedded MO2 profile list.
    assert len(manifest["mods"]) == 4
    assert len(manifest["profiles"][0]["mods"]) == 2
    assert manifest["profiles"][0]["manager"] == "mo2"
    profile_members = {
        item["id"]: item for item in manifest["mods"]
        if item.get("extensions", {}).get("wabbajack", {}).get("profileMember") is True
    }
    profile_entries = manifest["profiles"][0]["mods"]
    assert len(profile_members) == 2
    assert sorted(entry["enabled"] for entry in profile_entries) == [False, True]
    assert {profile_members[entry["modRef"]]["name"] for entry in profile_entries} == {
        "Example Mod", "Some Disabled Mod",
    }

    nexus = manifest["mods"][0]
    assert nexus["name"] == "Example Mod"
    assert nexus["version"] == "1.2.3"
    assert nexus["archive"]["fileName"] == "Example Mod-123-456-1-2-3.7z"
    # Wabbajack's archive hash and Size are canonical portable archive fields,
    # not only preserved in its extension metadata. They remain available to
    # the common Collections/Profile Transfer Mod Matching pipeline.
    assert nexus["archive"]["hash"] == "AQIDBAUGBwg="
    assert nexus["archive"]["hashAlgorithm"] == "xxHash64"
    assert nexus["archive"]["hashEncoding"] == "base64"
    assert nexus["archive"]["sizeBytes"] == 123456
    assert "wabbajackArchiveHash" not in nexus["identifiers"].get("other", {})
    assert "archiveHash" not in nexus["extensions"]["wabbajack"]
    assert nexus["identifiers"]["nexusModId"] == 123
    assert nexus["identifiers"]["nexusFileId"] == 456
    assert nexus["extensions"]["wabbajack"]["installDirectiveCount"] == 1
    assert nexus["extensions"]["wabbajack"]["downloadReference"]["kind"] == "nexus"
    assert nexus["fomod"]["selectionState"] == "known"
    assert nexus["fomod"]["selectionSource"] == "fomod_plus_meta_ini"
    assert nexus["fomod"]["selections"][0]["selectedPlugins"] == ["High Resolution"]
    assert nexus["extensions"]["wabbajack"]["fomodPlusMetadataState"] == "known"
    safe_meta = nexus["extensions"]["wabbajack"]["rawMeta"]
    assert "[CustomSection]" in safe_meta and "customValue=preserved" in safe_meta
    assert "apiToken=<redacted>" in safe_meta
    assert "C:\\Users" not in safe_meta and "<local path omitted>" in safe_meta

    direct = manifest["mods"][1]
    assert direct["name"] == "Direct Mod"
    assert direct["version"] == "0.9"
    assert direct["source"]["url"] == "https://downloads.example.invalid/direct-mod.zip?source=wabbajack"
    assert direct["extensions"]["wabbajack"]["downloadState"]["Headers"][1] == "Authorization: <redacted>"
    assert direct["extensions"]["wabbajack"]["downloadReference"]["url"] == "https://downloads.example.invalid/direct-mod.zip?source=wabbajack"

    wj = manifest["extensions"]["wabbajack"]
    assert wj["analysisOnly"] is True
    assert wj["modArchivesDownloaded"] is False
    assert wj["archiveCount"] == 3
    assert wj["gameFileArchiveCount"] == 1
    assert wj["archives"][2]["isGameFile"] is True
    assert wj["archives"][0]["originalArchiveName"] == "Example Mod-123-456-1-2-3.7z"
    assert wj["directiveTypeCounts"] == {"FromArchive": 2, "InlineFile": 4}
    assert wj["archiveHashResolution"]["exact"] == 1
    assert wj["archiveHashResolution"]["ambiguous"] == 0
    assert wj["archiveHashResolution"]["unresolved"] == 1
    assert "inferred" not in wj["archiveHashResolution"]
    unresolved = wj["archiveHashResolution"]["diagnostics"]
    assert len(unresolved) == 1
    assert unresolved[0]["status"] == "unresolved"
    assert unresolved[0]["originalArchiveHashPath"] == ["meshes\\example.nif"]
    assert result["profileMembers"] == 2
    assert result["profileActiveMods"] == 1
    assert result["profileDeactivatedMods"] == 1
    assert wj["originalList"]["fileName"] == original.name
    assert len(wj["originalList"]["sha256"]) == 64
    assert wj["catalogue"]["namespacedName"] == "ExampleRepo/metadata_test"
    assert wj["metadata"]["otherGames"] == ["Fallout4"]
    assert wj["metadata"]["image"] == "modlist-image.png"
    assert wj["metadata"]["sourceFields"]["AdditionalMetadata"]["theme"] == "survival"
    assert wj["profileMetadataSummary"]["profilesFound"] == 1
    assert wj["profiles"][0]["activePlugins"] == ["Skyrim.esm", "Example.esp"]
    assert wj["profiles"][0]["pluginOrder"] == ["Skyrim.esm", "Example.esp"]
    assert wj["profiles"][0]["activeMods"] == ["Example Mod"]
    assert wj["profiles"][0]["disabledMods"] == ["Some Disabled Mod"]
    assert wj["fomodPlus"]["available"] is True
    assert wj["fomodPlus"]["matchedArchiveCount"] == 1
    assert manifest["profiles"][0]["pluginOrder"] == ["Skyrim.esm", "Example.esp"]
    assert manifest["profiles"][0]["name"] == "Default"
    assert manifest["profiles"][0]["settings"]["pluginsTxt"].startswith("Skyrim.esm")
    assert not list(tmp_path.glob("*.7z"))
    assert not list(tmp_path.glob("*.zip"))



def _write_wabbajack_local_input_fixture(path: Path, archive_payload: bytes, *, embedded_fomod: bool = False) -> str:
    archive_hash = xxhash64_base64(archive_payload)
    directives = [{
        "$type": "FromArchive",
        "ArchiveHashPath": [archive_hash, "Data\\sample.txt"],
        "Hash": xxhash64_base64(b"installed output"),
        "Size": len(b"installed output"),
        "To": "mods\\Example Mod\\Data\\sample.txt",
    }]
    members = {"modlist": json.dumps({
        "Name": "Local Input Test", "GameType": "SkyrimSpecialEdition",
        "Archives": [{"Name": "Example Mod.7z", "Hash": archive_hash, "Size": len(archive_payload)}],
        "Directives": directives,
    }).encode("utf-8")}
    if embedded_fomod:
        selection = json.dumps({
            "steps": [{"name": "Main", "groups": [{
                "name": "Core", "plugins": ["High Resolution"], "deselected": ["Low Resolution"],
            }]}],
        })
        meta_payload = ("[Plugins]\\nFOMOD Plus\\fomod=" + selection + "\\n").replace("\\n", "\n").encode("utf-8")
        members["embedded-fomod-meta"] = meta_payload
        directives.append({
            "$type": "InlineFile", "SourceDataID": "embedded-fomod-meta",
            "Size": len(meta_payload), "Hash": xxhash64_base64(meta_payload),
            "To": "mods\\Example Mod\\meta.ini",
        })
        # Rewrite the JSON member after adding the InlineFile directive.
        members["modlist"] = json.dumps({
            "Name": "Local Input Test", "GameType": "SkyrimSpecialEdition",
            "Archives": [{"Name": "Example Mod.7z", "Hash": archive_hash, "Size": len(archive_payload)}],
            "Directives": directives,
        }).encode("utf-8")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    return archive_hash


def _prepare_wabbajack_local_install(tmp_path: Path, *, include_mod_files: bool, include_archive: bool,
                                      archive_payload: bytes) -> tuple[Path, Path, Path]:
    temp_root = tmp_path / "temporary-install"
    profile_dir = temp_root / "profiles" / "Default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "modlist.txt").write_text("+Example Mod\n", encoding="utf-8")
    if include_mod_files:
        mod_files = temp_root / "mods" / "Example Mod" / "Data"
        mod_files.mkdir(parents=True, exist_ok=True)
        (mod_files / "sample.txt").write_bytes(b"installed output")
    downloads_root = tmp_path / "downloads"
    if include_archive:
        archive_path = downloads_root / "Skyrim Special Edition" / "Example Mod.7z"
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        archive_path.write_bytes(archive_payload)
    else:
        downloads_root.mkdir(parents=True, exist_ok=True)
    return temp_root, downloads_root, profile_dir


def test_wabbajack_local_fomod_inputs_are_verified_against_installed_files_and_archive_hash(tmp_path):
    original = tmp_path / "Local Input Test.wabbajack"
    archive_payload = b"original wabbajack archive bytes"
    _write_wabbajack_local_input_fixture(original, archive_payload)
    temp_root, downloads_root, profile_dir = _prepare_wabbajack_local_install(
        tmp_path, include_mod_files=True, include_archive=True, archive_payload=archive_payload,
    )

    report = inspect_wabbajack_local_fomod_inputs(
        original, temp_root, downloads_root, profile_dir, LOGGER,
    )

    assert report["modsChecked"] == 1
    assert report["localInputGapCount"] == 0
    assert report["unrestorableCount"] == 0
    entry = report["entries"][0]
    assert entry["installedModFiles"]["state"] == "present"
    assert entry["originalArchives"][0]["state"] == "verified"
    assert entry["canReconstructFromLocalFiles"] is True
    assert entry["selectionRestorable"] is True


def test_wabbajack_local_fomod_inputs_report_both_missing_inputs_in_one_mod_row(tmp_path):
    original = tmp_path / "Local Input Test.wabbajack"
    archive_payload = b"original wabbajack archive bytes"
    _write_wabbajack_local_input_fixture(original, archive_payload)
    temp_root, downloads_root, profile_dir = _prepare_wabbajack_local_install(
        tmp_path, include_mod_files=False, include_archive=False, archive_payload=archive_payload,
    )

    report = inspect_wabbajack_local_fomod_inputs(
        original, temp_root, downloads_root, profile_dir, LOGGER,
    )

    assert report["localInputGapCount"] == 1
    assert report["unrestorableCount"] == 1
    entry = report["unrestorableMods"][0]
    assert "installed_mod_files" in entry["missingInputs"]
    assert any(value.startswith("original_archive:") for value in entry["missingInputs"])
    assert entry["selectionRestorable"] is False




def test_wabbajack_finalize_checks_local_fomod_inputs_before_export_and_cleanup(tmp_path, monkeypatch):
    from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
    import mo2_vortex_bridge.collection_gui as collection_gui_module
    import mo2_vortex_bridge.collection_transfer as collection_transfer_module
    import mo2_vortex_bridge.transfer as transfer_module
    import mo2_vortex_bridge.wabbajack as wabbajack_module

    archive_payload = b"original wabbajack archive bytes"
    original = tmp_path / "Local Input Test.wabbajack"
    _write_wabbajack_local_input_fixture(original, archive_payload)
    temp_root, downloads_root, profile_dir = _prepare_wabbajack_local_install(
        tmp_path, include_mod_files=True, include_archive=True, archive_payload=archive_payload,
    )
    bundle_path = tmp_path / "bridge.mvtb"
    events: list[str] = []
    real_inspector = collection_transfer_module.inspect_wabbajack_local_fomod_inputs
    real_rmtree = collection_gui_module.shutil.rmtree

    def inspect(*args, **kwargs):
        events.append("preflight")
        return real_inspector(*args, **kwargs)

    def export(*args, **kwargs):
        events.append("export")
        assert (temp_root / "mods" / "Example Mod" / "Data" / "sample.txt").is_file()
        return {"exported": True}

    def import_profile(*args, **kwargs):
        events.append("import")
        return {"destination": "MO2 Profile"}

    def cleanup(path, *args, **kwargs):
        events.append("cleanup")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(collection_transfer_module, "inspect_wabbajack_local_fomod_inputs", inspect)
    monkeypatch.setattr(wabbajack_module, "discover_mo2_profile_candidates", lambda *_args, **_kwargs: [
        {"name": "Default", "dir": str(profile_dir)},
    ])
    monkeypatch.setattr(transfer_module, "export_mo2_bundle", export)
    monkeypatch.setattr(CollectionTransferPanel, "_import_bundle_worker", import_profile)
    monkeypatch.setattr("mo2_vortex_bridge.mo2_instance.mo2_instance_paths", lambda *_args, **_kwargs: {
        "mods": str(temp_root / "mods"),
    })
    monkeypatch.setattr(collection_gui_module.shutil, "rmtree", cleanup)

    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel.matching_rows = []
    panel._t = lambda key, **_kwargs: key

    class Context:
        logger = LOGGER

        @staticmethod
        def progress(*_args, **_kwargs):
            return None

        @staticmethod
        def check_cancelled():
            return None

    prepared = {
        "record": {"title": "Local Input Test", "profileName": "Default"},
        "target": "mo2",
        "targetData": {"args": (str(tmp_path / "target-mo2"), "Target Profile"), "include_mod_files": True},
        "tempRoot": str(temp_root),
        "bundlePath": str(bundle_path),
        "downloadsRoot": str(downloads_root),
        "originalFile": str(original),
        "gameDomain": "skyrimspecialedition",
        "installResult": {},
    }

    result = panel._wabbajack_finalize_worker(Context(), prepared, "Default")

    assert events == ["preflight", "export", "import", "cleanup"]
    assert result["fomodAvailability"]["localInputGapCount"] == 0
    assert result["fomodAvailability"]["modsChecked"] == 1
    assert not temp_root.exists()
    assert original.is_file()

def test_wabbajack_complete_embedded_fomod_plus_record_survives_missing_local_inputs(tmp_path):
    original = tmp_path / "Local Input Test.wabbajack"
    archive_payload = b"original wabbajack archive bytes"
    _write_wabbajack_local_input_fixture(original, archive_payload, embedded_fomod=True)
    original_bytes = original.read_bytes()
    temp_root, downloads_root, profile_dir = _prepare_wabbajack_local_install(
        tmp_path, include_mod_files=False, include_archive=False, archive_payload=archive_payload,
    )

    report = inspect_wabbajack_local_fomod_inputs(
        original, temp_root, downloads_root, profile_dir, LOGGER,
    )

    assert report["localInputGapCount"] == 1
    assert report["unrestorableCount"] == 0
    entry = report["entries"][0]
    assert entry["fomodPlusEmbeddedState"] == "known"
    assert entry["fomodPlusEmbeddedRecordAvailable"] is True
    assert entry["selectionRestorable"] is True
    assert entry["selectionRestoreSource"] == "wabbajack_embedded_fomod_plus"
    assert original.read_bytes() == original_bytes

def _rewrite_wabbajack_modlist(path: Path, mutate) -> None:
    """Rewrite only the embedded ModList document while preserving ZIP payload members."""
    with zipfile.ZipFile(path, "r") as source:
        members = [(info.filename, source.read(info)) for info in source.infolist() if not info.is_dir()]
    rewritten = []
    found = False
    for name, payload in members:
        if name == "modlist":
            document = json.loads(payload.decode("utf-8-sig"))
            mutate(document)
            payload = json.dumps(document, ensure_ascii=False).encode("utf-8")
            found = True
        rewritten.append((name, payload))
    assert found
    replacement = path.with_name(path.name + ".rewritten")
    with zipfile.ZipFile(replacement, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, payload in rewritten:
            target.writestr(name, payload)
    replacement.replace(path)


def test_wabbajack_transformed_texture_uses_archive_hash_path_for_exact_archive_link(tmp_path):
    original = tmp_path / "Transformed Texture.wabbajack"
    output = tmp_path / "Transformed_Texture_Profile_Data.json"
    _write_wabbajack(original)

    def mutate(document):
        document["Directives"].append({
            "$type": "TransformedTexture, Wabbajack.Lib",
            "ArchiveHashPath": ["AQIDBAUGBwg=", "textures\\source.dds"],
            "Hash": "MTIzNDU2Nzg=", "Size": 1024,
            "To": "mods\\Example Mod\\textures\\transformed.dds",
            "ImageState": {"Format": "dds"},
        })
        # A current FromArchive-derived directive without its required source
        # identity must remain unresolved rather than being accepted as an output.
        document["Directives"].append({
            "$type": "TransformedTexture, Wabbajack.Lib",
            "Hash": "MTIzNDU2Nzg=", "Size": 1024,
            "To": "mods\\Example Mod\\textures\\missing-source.dds",
        })

    _rewrite_wabbajack_modlist(original, mutate)
    result = export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    example = manifest["mods"][0]
    resolution = manifest["extensions"]["wabbajack"]["archiveHashResolution"]

    assert result["directives"] == 8
    assert resolution["exact"] == 2
    assert resolution["unresolved"] == 2
    missing_source = next(item for item in resolution["diagnostics"]
                          if item["directiveType"].startswith("TransformedTexture")
                          and item["reason"] == "missing_archive_hash_path")
    assert missing_source["status"] == "unresolved"
    assert example["extensions"]["wabbajack"]["installDirectiveCount"] == 2
    assert manifest["extensions"]["wabbajack"]["directiveTypeCounts"]["TransformedTexture, Wabbajack.Lib"] == 2


def test_wabbajack_remapped_inline_files_are_not_used_as_final_profile_or_fomod_evidence(tmp_path):
    original = tmp_path / "Remapped Inline Data.wabbajack"
    output = tmp_path / "Remapped_Inline_Data_Profile_Data.json"
    _write_wabbajack(original)

    def mutate(document):
        for directive in document["Directives"]:
            target = str(directive.get("To") or "").casefold()
            if target.endswith("profiles\\default\\plugins.txt") or target.endswith("mods\\example mod\\meta.ini"):
                directive["$type"] = "RemappedInlineFile, Wabbajack.Lib"

    _rewrite_wabbajack_modlist(original, mutate)
    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)

    diagnostics = manifest["extensions"]["wabbajack"]["inlineFileDiagnostics"]
    remapped = [item for item in diagnostics if item.get("state") == "non_deterministic_remapped_inline_file"]
    assert {item["kind"] for item in remapped} == {"profile", "mod-meta-ini"}
    snapshot = manifest["extensions"]["wabbajack"]["profiles"][0]
    assert snapshot["pluginActivationState"] == "unknown"
    assert snapshot["pluginEntries"] == [] if "pluginEntries" in snapshot else snapshot["plugins"] == []
    example = manifest["mods"][0]
    assert example["fomod"] is None
    assert example["extensions"]["wabbajack"]["fomodPlusMetadataState"] != "known"


def test_wabbajack_analysis_uses_same_readable_json_envelope_as_collection_exports(tmp_path):
    original = tmp_path / "Empty List.wabbajack"
    output = tmp_path / "Empty_List_Profile_Data.json"
    _write_wabbajack(original)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)

    envelope = json.loads(output.read_text(encoding="utf-8"))
    assert envelope["containerFormat"] == "mvtb-json"
    assert envelope["containerVersion"] == 1
    assert "manifest" in envelope
    assert "integrity" in envelope
    assert envelope["manifest"]["extensions"]["vortexCollection"]["origin"] == "wabbajack-modlist"


def test_wabbajack_analysis_does_not_invent_fomod_choices_without_embedded_meta_ini(tmp_path):
    original_with_meta = tmp_path / "With FOMOD Plus.wabbajack"
    original = tmp_path / "Without FOMOD Plus.wabbajack"
    output = tmp_path / "Without_FOMOD_Profile_Data.json"
    _write_wabbajack(original_with_meta)

    with zipfile.ZipFile(original_with_meta, "r") as source:
        modlist = json.loads(source.read("modlist").decode("utf-8"))
        modlist["Directives"] = [
            item for item in modlist["Directives"]
            if str(item.get("To") or "").replace("/", "\\").casefold() != "mods\\example mod\\meta.ini"
        ]
        with zipfile.ZipFile(original, "w", compression=zipfile.ZIP_DEFLATED) as target:
            target.writestr("modlist", json.dumps(modlist))
            for entry in source.infolist():
                if entry.filename in {"modlist", "fomod-meta"}:
                    continue
                target.writestr(entry.filename, source.read(entry))

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)

    assert manifest["mods"][0]["fomod"] is None
    assert manifest["extensions"]["wabbajack"]["fomodPlus"]["available"] is False
    assert manifest["extensions"]["wabbajack"]["fomodPlus"]["entryCount"] == 0
    assert manifest["extensions"]["wabbajack"]["profiles"][0]["activePlugins"] == [
        "Skyrim.esm", "Example.esp",
    ]


def test_wabbajack_profile_snapshot_preserves_starfield_explicit_plugin_activation():
    files = {
        "plugins.txt": {"text": "*Starfield.esm\nOptionalPatch.esp\n"},
        "loadorder.txt": {"text": "Starfield.esm\nOptionalPatch.esp\n"},
    }

    snapshot = _wabbajack_parse_profile_snapshot("Starfield", files, "Starfield")

    assert snapshot["pluginActivationState"] == "known"
    assert snapshot["activePlugins"] == ["Starfield.esm"]
    assert snapshot["disabledPlugins"] == ["OptionalPatch.esp"]
    assert snapshot["pluginOrder"] == ["Starfield.esm", "OptionalPatch.esp"]


def test_wabbajack_missing_or_invalid_archive_size_is_not_fabricated_as_zero(tmp_path):
    original_with_size = tmp_path / "With Size.wabbajack"
    original_without_size = tmp_path / "Without Size.wabbajack"
    output = tmp_path / "Without_Size_Profile_Data.json"
    _write_wabbajack(original_with_size)

    with zipfile.ZipFile(original_with_size, "r") as source:
        modlist = json.loads(source.read("modlist").decode("utf-8"))
        del modlist["Archives"][0]["Size"]
        modlist["Archives"][1]["Size"] = "not-a-byte-count"
        with zipfile.ZipFile(original_without_size, "w", compression=zipfile.ZIP_DEFLATED) as target:
            target.writestr("modlist", json.dumps(modlist))
            for entry in source.infolist():
                if entry.filename == "modlist":
                    continue
                target.writestr(entry.filename, source.read(entry))

    export_wabbajack_modlist_as_collection_bundle(original_without_size, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)

    assert manifest["mods"][0]["archive"]["sizeBytes"] is None
    assert manifest["mods"][1]["archive"]["sizeBytes"] is None


def test_wabbajack_export_archive_size_and_hash_flow_into_common_mod_matching_and_profile_transfer(tmp_path):
    from mo2_vortex_bridge.mod_matching import ModMatchingContext
    from mo2_vortex_bridge.selection import apply_manifest_selection

    original = tmp_path / "Matching Test.wabbajack"
    output = tmp_path / "Matching_Test_Profile_Data.json"
    _write_wabbajack(original)
    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    source = manifest["mods"][0]

    size_context = ModMatchingContext([["archive_filename", "archive_file_size"]], LOGGER)
    size_context.add_target(
        "same-size-archive", {"kind": "target"}, name_aliases=["Different display name"],
        archive_file_metadata={
            "fileName": source["archive"]["fileName"],
            "format": source["archive"]["format"],
            "sizeBytes": source["archive"]["sizeBytes"],
        },
    )
    size_matches = size_context.find_candidates_across_rows(source)
    assert [key for key, _payload in size_matches] == ["same-size-archive"]

    hash_context = ModMatchingContext([["archive_hash"]], LOGGER)
    hash_context.add_target('same-hash-archive', {'kind': 'target'}, name_aliases=['Different display name'], archive_hash=source['archive']['hash'], archive_file_metadata={'fileName': None, 'format': None, 'sizeBytes': None})
    hash_matches = hash_context.find_candidates_across_rows(source)
    assert [key for key, _payload in hash_matches] == ["same-hash-archive"]

    selected = apply_manifest_selection(
        manifest, None, LOGGER, preserve_matching_identity=True,
    )
    profile_transfer_source = selected["mods"][0]
    assert hash_context._source_matching_values(profile_transfer_source)["archive_hash"] == source["archive"]["hash"]
    assert hash_context._source_matching_values(profile_transfer_source)["archive_file_size"] == source["archive"]["sizeBytes"]


def test_wabbajack_duplicate_archive_hash_is_reported_as_ambiguous_not_overwritten(tmp_path):
    original = tmp_path / "Duplicate Hash.wabbajack"
    output = tmp_path / "Duplicate_Hash_Profile_Data.json"
    _write_wabbajack(original, duplicate_archive_hash=True)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    resolution = manifest["extensions"]["wabbajack"]["archiveHashResolution"]
    assert resolution["ambiguous"] == 1
    assert resolution["exact"] == 0
    ambiguous = [item for item in resolution["diagnostics"] if item["status"] == "ambiguous"]
    assert len(ambiguous) == 1
    assert ambiguous[0]["reason"] == "duplicate_archive_hash_in_archive_index"
    assert ambiguous[0]["matchingArchiveIndexes"] == [0, 1]


def test_wabbajack_safe_metadata_redacts_invalid_urls_and_extended_secret_keys():
    meta = "\n".join([
        "[General]",
        "apiToken=private-token",
        "downloadUrl=ftp://user:password@downloads.invalid/file.zip?access_token=secret",
        "homepageUrl=https://user:password@example.invalid/mod?X-API-Key=secret&campaign=test#fragment",
    ])
    safe = _wabbajack_safe_meta_text(meta)
    assert "apiToken=<redacted>" in safe
    assert "downloadUrl=<unsafe URL omitted>" in safe
    assert "user:password" not in safe
    assert "X-API-Key" not in safe
    assert "access_token" not in safe
    assert "campaign=test" in safe
    assert "fragment" not in safe


def test_wabbajack_safe_state_redacts_header_variants_and_omits_unsafe_schemes():
    safe = _wabbajack_safe_state({
        "Url": "javascript:alert(1)",
        "Headers": [
            "Accept: application/octet-stream",
            "X-API-Key: private-key",
            "X-Auth-Token: private-token",
            "Proxy-Authorization: Basic private-value",
        ],
        "Nested": {"accessKeyId": "private-access-key", "safeValue": "keep"},
    })
    assert safe["Url"] == "<unsafe URL omitted>"
    assert safe["Headers"] == [
        "Accept: application/octet-stream",
        "X-API-Key: <redacted>",
        "X-Auth-Token: <redacted>",
        "Proxy-Authorization: <redacted>",
    ]
    assert safe["Nested"]["accessKeyId"] == "<redacted>"
    assert safe["Nested"]["safeValue"] == "keep"


def test_wabbajack_safe_url_removes_userinfo_secrets_and_fragments():
    safe = _wabbajack_safe_url(
        "https://player:password@example.invalid/archive.7z?api_key=secret&campaign=modlist#private-fragment"
    )
    assert safe == "https://example.invalid/archive.7z?campaign=modlist"


def test_wabbajack_fomod_plus_is_preserved_on_profile_member_with_multiple_archives(tmp_path):
    original = tmp_path / "Multi Archive FOMOD.wabbajack"
    output = tmp_path / "Multi_Archive_FOMOD_Profile_Data.json"
    _write_wabbajack(original, multi_archive_profile_folder=True)

    result = export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    profile_members = {
        item["id"]: item for item in manifest["mods"]
        if item.get("extensions", {}).get("wabbajack", {}).get("profileMember") is True
    }
    profile_entries = manifest["profiles"][0]["mods"]
    example_entry = next(item for item in profile_entries if profile_members[item["modRef"]]["name"] == "Example Mod")
    example_member = profile_members[example_entry["modRef"]]
    assert len(example_member["extensions"]["wabbajack"]["archiveRefs"]) == 2
    assert example_member["fomod"]["selectionState"] == "known"
    assert example_member["fomod"]["selectionSource"] == "fomod_plus_meta_ini"
    assert example_entry["fomod"]["selections"][0]["selectedPlugins"] == ["High Resolution"]
    metadata = manifest["extensions"]["wabbajack"]["fomodPlus"]
    assert metadata["entryCount"] == 1
    assert metadata["matchedArchiveCount"] == 0
    assert metadata["entries"][0]["matchState"] == "ambiguous_archive_match"
    assert result["profileMembers"] == 2

def test_wabbajack_fomod_plus_duplicate_inline_meta_records_are_not_guessed(tmp_path):
    original = tmp_path / "Duplicate FOMOD Meta.wabbajack"
    output = tmp_path / "Duplicate_FOMOD_Meta_Profile_Data.json"
    _write_wabbajack(original, duplicate_fomod_meta=True)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    profile_members = [
        item for item in manifest["mods"]
        if item.get("extensions", {}).get("wabbajack", {}).get("profileMember") is True
    ]
    example_member = next(item for item in profile_members if item["name"] == "Example Mod")
    extension = example_member["extensions"]["wabbajack"]
    assert example_member["fomod"] is None
    assert extension["fomodPlusMetadataRef"] is None
    assert extension["fomodPlusMetadataState"] == "ambiguous_duplicate_target"
    assert extension["fomodPlusMetadataMatchState"] == "ambiguous_duplicate_target"
    fomod_summary = manifest["extensions"]["wabbajack"]["fomodPlus"]
    assert fomod_summary["entryCount"] == 1
    assert fomod_summary["matchedArchiveCount"] == 0
    assert any(
        item.get("kind") == "mod-meta-ini" and item.get("state") == "ambiguous_duplicate_target"
        for item in manifest["extensions"]["wabbajack"]["inlineFileDiagnostics"]
    )




def test_wabbajack_multiple_profile_snapshots_require_explicit_selection_and_keep_all(tmp_path):
    original = tmp_path / "Multiple Profile Snapshots.wabbajack"
    output = tmp_path / "Multiple_Profile_Snapshots_Profile_Data.json"
    _write_wabbajack(original, extra_profile_snapshot=True)

    candidates = inspect_wabbajack_profile_snapshots(original, LOGGER)
    assert [item["name"] for item in candidates] == ["Default", "Extended"]
    extended = next(item for item in candidates if item["name"] == "Extended")
    assert extended["activeMods"] == 1
    assert extended["disabledMods"] == 1
    assert extended["pluginEntries"] == 2
    assert extended["pluginOrderEntries"] == 2

    with pytest.raises(CollectionTransferError, match="multiple embedded MO2 profile snapshots"):
        export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    assert not output.exists()

    result = export_wabbajack_modlist_as_collection_bundle(
        original, output, LOGGER, selected_profile_name="Extended",
    )
    manifest, _extra = read_bundle_contents(output)
    assert result["selectedProfileSnapshot"] == "Extended"
    assert manifest["profiles"][0]["name"] == "Extended"
    assert manifest["profiles"][0]["pluginOrder"] == ["Skyrim.esm", "ExtendedOnly.esp"]
    assert manifest["profiles"][0]["settings"]["sourceProfileName"] == "Extended"
    assert manifest["profiles"][0]["settings"]["pluginsTxt"] == "Skyrim.esm\r\nExtendedOnly.esp\r\n"
    assert len(manifest["extensions"]["wabbajack"]["profiles"]) == 2
    assert manifest["extensions"]["wabbajack"]["selectedProfileSnapshotName"] == "Extended"
    selected_mod_names = {
        item["name"] for item in manifest["mods"]
        if item.get("extensions", {}).get("wabbajack", {}).get("profileMember") is True
    }
    assert "Extended Only Mod" in selected_mod_names
    assert "Some Disabled Mod" not in selected_mod_names


def test_wabbajack_profile_snapshot_selection_rejects_unknown_and_casefold_ambiguous_names(tmp_path):
    original = tmp_path / "Multiple Profile Snapshots.wabbajack"
    output = tmp_path / "Invalid_Selection_Profile_Data.json"
    _write_wabbajack(original, extra_profile_snapshot=True)

    with pytest.raises(CollectionTransferError, match="missing or ambiguous"):
        export_wabbajack_modlist_as_collection_bundle(
            original, output, LOGGER, selected_profile_name="Not a real profile",
        )
    assert not output.exists()


def test_wabbajack_single_profile_snapshot_remains_automatic_and_is_recorded(tmp_path):
    original = tmp_path / "Single Profile Snapshot.wabbajack"
    output = tmp_path / "Single_Profile_Snapshot_Profile_Data.json"
    _write_wabbajack(original)

    result = export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    assert result["selectedProfileSnapshot"] == "Default"
    assert manifest["extensions"]["wabbajack"]["selectedProfileSnapshotName"] == "Default"



def test_wabbajack_profile_snapshot_preflight_rejects_casefold_duplicate_names(tmp_path):
    original = tmp_path / "Casefold Duplicate Profiles.wabbajack"
    _write_wabbajack(original, duplicate_profile_name_case=True)

    with pytest.raises(CollectionTransferError, match="case-insensitive duplicate embedded profile targets"):
        inspect_wabbajack_profile_snapshots(original, LOGGER)


@pytest.mark.parametrize(
    "state,meta,expected_kind,expected_mod_id,expected_file_id",
    [
        (
            {"$type": "NexusDownloader, Wabbajack.Lib", "ModID": 123, "FileID": 456},
            {"modid": "123", "fileid": "456"}, "nexus", 123, 456,
        ),
        (
            {"$type": "HttpDownloader, Wabbajack.Lib", "Url": "https://example.invalid/file.zip"},
            {"modid": "123", "fileid": "456"}, "direct", None, None,
        ),
        (
            {"$type": "GoogleDriveDownloader, Wabbajack.Lib", "Id": "drive-file-id"},
            {"modid": "123", "fileid": "456"}, "google-drive", None, None,
        ),
        (
            {"$type": "GameFileSourceDownloader, Wabbajack.Lib", "Name": "Skyrim Data"},
            {}, "game-file", None, None,
        ),
        (
            {"$type": "MegaDownloader, Wabbajack.Lib", "Url": "https://mega.nz/file/example"},
            {"modid": "123", "fileid": "456"}, "browse", None, None,
        ),
        (
            {"$type": "ManualDownloader, Wabbajack.Lib"},
            {"modid": "123", "fileid": "456"}, "manual", None, None,
        ),
    ],
)
def test_wabbajack_non_nexus_downloaders_do_not_leak_nexus_identifiers(
    state, meta, expected_kind, expected_mod_id, expected_file_id,
):
    source = _wabbajack_archive_source(state, meta)
    assert source["kind"] == expected_kind
    assert source["modId"] == expected_mod_id
    assert source["fileId"] == expected_file_id
    assert source["reference"]["nexusModId"] == expected_mod_id
    assert source["reference"]["nexusFileId"] == expected_file_id


@pytest.mark.parametrize("value", [
    "AAAAAAAAAAA=",
    "AAAAAAAAAAA= ",
    " AAAAAAAAAAA=",
    "AAAAAAAAAAA=\n",
    "AAAAAAAAAAA",
    "not-base64",
    123,
    None,
])
def test_wabbajack_hash_validation_requires_canonical_base64(value):
    assert _wabbajack_hash_is_valid(value) is (value == "AAAAAAAAAAA=")


def test_wabbajack_malformed_archive_hash_is_not_accepted_as_exact(tmp_path):
    original = tmp_path / "Malformed Archive Hash.wabbajack"
    output = tmp_path / "Malformed_Archive_Hash_Profile_Data.json"
    _write_wabbajack(original, malformed_archive_hash=True)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    resolution = manifest["extensions"]["wabbajack"]["archiveHashResolution"]
    assert resolution["exact"] == 0
    assert resolution["unresolved"] == 2
    assert resolution["invalidArchiveHashEntryCount"] == 1
    malformed = next(item for item in resolution["diagnostics"]
                     if item["reason"] == "malformed_archive_hash_in_archive_index")
    assert malformed["matchingInvalidArchiveIndexes"] == [0]


def test_wabbajack_from_archive_without_hash_path_is_reported_unresolved(tmp_path):
    original = tmp_path / "Missing Archive Path.wabbajack"
    output = tmp_path / "Missing_Archive_Path_Profile_Data.json"
    _write_wabbajack(original, missing_archive_hash_path=True)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    resolution = manifest["extensions"]["wabbajack"]["archiveHashResolution"]
    assert resolution["exact"] == 0
    assert resolution["unresolved"] == 2
    missing = next(item for item in resolution["diagnostics"]
                   if item["reason"] == "missing_archive_hash_path")
    assert missing["directiveType"] == "FromArchive"


def test_wabbajack_duplicate_inline_zip_member_id_is_not_guessed(tmp_path):
    original = tmp_path / "Duplicate Inline Member.wabbajack"
    output = tmp_path / "Duplicate_Inline_Member_Profile_Data.json"
    _write_wabbajack(original, duplicate_inline_zip_member_id=True)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    diagnostics = manifest["extensions"]["wabbajack"]["inlineFileDiagnostics"]
    duplicate = next(item for item in diagnostics
                     if item.get("state") == "ambiguous_duplicate_source_data_id")
    assert duplicate["sourceDataId"] == "profile-plugins"
    snapshot = manifest["extensions"]["wabbajack"]["profiles"][0]
    assert snapshot["pluginActivationState"] == "unknown"


def test_wabbajack_inline_file_missing_declared_size_is_not_inferred(tmp_path):
    original = tmp_path / "Missing Inline Size.wabbajack"
    output = tmp_path / "Missing_Inline_Size_Profile_Data.json"
    _write_wabbajack(original, omit_inline_size=True)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    diagnostics = manifest["extensions"]["wabbajack"]["inlineFileDiagnostics"]
    missing = [item for item in diagnostics if item.get("state") == "missing_declared_size"]
    assert len(missing) == 4
    assert manifest["extensions"]["wabbajack"]["profiles"] == []


def test_wabbajack_inline_file_noncanonical_hash_is_rejected(tmp_path):
    original = tmp_path / "Noncanonical Inline Hash.wabbajack"
    output = tmp_path / "Noncanonical_Inline_Hash_Profile_Data.json"
    _write_wabbajack(original, noncanonical_inline_hash=True)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    diagnostics = manifest["extensions"]["wabbajack"]["inlineFileDiagnostics"]
    rejected = next(item for item in diagnostics if item.get("state") == "invalid_declared_hash")
    assert rejected["target"] == "profiles/Default/plugins.txt"
    snapshot = manifest["extensions"]["wabbajack"]["profiles"][0]
    assert snapshot["pluginActivationState"] == "unknown"


def test_wabbajack_inline_file_hash_mismatch_does_not_create_profile_state(tmp_path):
    original = tmp_path / "Corrupt Inline Hash.wabbajack"
    output = tmp_path / "Corrupt_Inline_Hash_Profile_Data.json"
    _write_wabbajack(original, invalid_inline_hash=True)

    export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    manifest, _extra = read_bundle_contents(output)
    diagnostics = manifest["extensions"]["wabbajack"]["inlineFileDiagnostics"]
    assert any(item.get("state") == "hash_mismatch" for item in diagnostics)
    snapshot = manifest["extensions"]["wabbajack"]["profiles"][0]
    assert snapshot["pluginActivationState"] == "unknown"



def test_wabbajack_fomod_sidecar_roundtrip_stores_only_approved_reconstruction(tmp_path, monkeypatch):
    import mo2_vortex_bridge.collection_transfer as collection_transfer_module

    original = tmp_path / "Sidecar Source.wabbajack"
    original_bytes = b"original wabbajack list bytes must remain immutable"
    original.write_bytes(original_bytes)
    sidecar_root = tmp_path / "mmt-sidecars"
    monkeypatch.setattr(collection_transfer_module, "_wabbajack_fomod_sidecar_root", lambda: sidecar_root)

    archive_payload = b"verified original archive payload"
    archive_hash = xxhash64_base64(archive_payload)
    module_sha = "a" * 64
    manifest = _manifest_base("skyrimse", "Skyrim Special Edition", "mo2", "WJ Temp Profile", "test")
    manifest["mods"] = [{
        "id": "example-mod",
        "name": "Example Mod",
        "archive": {"fileName": "example-1.0.7z", "sizeBytes": len(archive_payload)},
        "fomod": {
            "installerType": "fomod",
            "selectionState": "known",
            "selectionSource": "reconstructed_from_installed_files",
            "moduleConfigSha256": module_sha,
            "selections": [{"stepName": "Main", "groupName": "Core", "selectedPlugins": ["High Resolution"]}],
        },
        "extensions": {"mo2": {"sourceFolderName": "Example Mod"}},
    }]
    bundle_path = tmp_path / "reconstructed-profile.json"
    create_bundle(bundle_path, manifest, logger=LOGGER, text_format=True)

    availability = {
        "entries": [{
            "modFolder": "Example Mod",
            "modName": "Example Mod",
            "installedModFiles": {"state": "present"},
            "originalArchives": [{
                "state": "verified",
                "archiveName": "example-1.0.7z",
                "expectedWabbajackHash": archive_hash,
                "expectedSizeBytes": len(archive_payload),
            }],
        }],
    }
    saved = save_wabbajack_fomod_sidecar(original, bundle_path, availability, LOGGER)
    loaded = load_wabbajack_fomod_sidecar(original, LOGGER)

    assert saved["status"] == "saved"
    assert saved["recordsWritten"] == 1
    assert loaded["status"] == "loaded"
    assert len(loaded["mods"]) == 1
    assert loaded["mods"][0]["modFolder"] == "Example Mod"
    assert loaded["mods"][0]["archiveHash"] == archive_hash
    assert loaded["mods"][0]["moduleConfigSha256"] == module_sha
    assert original.read_bytes() == original_bytes


def test_wabbajack_fomod_sidecar_does_not_store_embedded_fomod_plus_or_partial_records(tmp_path, monkeypatch):
    import mo2_vortex_bridge.collection_transfer as collection_transfer_module

    original = tmp_path / "Embedded Source.wabbajack"
    original.write_bytes(b"unchanged original")
    monkeypatch.setattr(collection_transfer_module, "_wabbajack_fomod_sidecar_root", lambda: tmp_path / "sidecars")
    manifest = _manifest_base("skyrimse", "Skyrim Special Edition", "mo2", "WJ Temp Profile", "test")
    manifest["mods"] = [{
        "id": "example-mod", "name": "Example Mod",
        "archive": {"fileName": "example-1.0.7z", "sizeBytes": 10},
        "fomod": {
            "installerType": "fomod", "selectionState": "known",
            "selectionSource": "fomod_plus_meta_ini", "moduleConfigSha256": "b" * 64,
            "selections": [],
        },
        "extensions": {"mo2": {"sourceFolderName": "Example Mod"}},
    }]
    bundle_path = tmp_path / "embedded-profile.json"
    create_bundle(bundle_path, manifest, logger=LOGGER, text_format=True)
    report = {"entries": [{
        "modFolder": "Example Mod", "installedModFiles": {"state": "present"},
        "originalArchives": [{"state": "verified", "archiveName": "example-1.0.7z",
                              "expectedWabbajackHash": xxhash64_base64(b"0123456789"), "expectedSizeBytes": 10}],
    }]}

    saved = save_wabbajack_fomod_sidecar(original, bundle_path, report, LOGGER)
    loaded = load_wabbajack_fomod_sidecar(original, LOGGER)
    assert saved["status"] == "no_eligible_records"
    assert saved["recordsWritten"] == 0
    assert loaded["mods"] == []



def test_wabbajack_metadata_export_restores_approved_fomod_sidecar_when_inline_data_is_absent(tmp_path, monkeypatch):
    import mo2_vortex_bridge.collection_transfer as collection_transfer_module

    original = tmp_path / "Sidecar Export.wabbajack"
    output = tmp_path / "Sidecar_Export_Profile_Data.json"
    _write_wabbajack(original, omit_fomod_meta=True)
    sidecar_root = tmp_path / "mmt-sidecars"
    monkeypatch.setattr(collection_transfer_module, "_wabbajack_fomod_sidecar_root", lambda: sidecar_root)

    module_sha = "c" * 64
    manifest = _manifest_base("skyrimspecialedition", "Skyrim Special Edition", "mo2", "WJ Temp Profile", "test")
    manifest["mods"] = [{
        "id": "example-mod", "name": "Example Mod",
        "archive": {"fileName": "Example Mod-123-456-1-2-3.7z", "sizeBytes": 123456},
        "fomod": {
            "installerType": "fomod", "selectionState": "known",
            "selectionSource": "reconstructed_from_installed_files",
            "moduleConfigSha256": module_sha,
            "selections": [{"stepName": "Main", "groupName": "Core", "selectedPlugins": ["High Resolution"]}],
        },
        "extensions": {"mo2": {"sourceFolderName": "Example Mod"}},
    }]
    reconstructed_bundle = tmp_path / "reconstructed.json"
    create_bundle(reconstructed_bundle, manifest, logger=LOGGER, text_format=True)
    availability = {"entries": [{
        "modFolder": "Example Mod", "installedModFiles": {"state": "present"},
        "originalArchives": [{"state": "verified", "archiveName": "Example Mod-123-456-1-2-3.7z",
                              "expectedWabbajackHash": "AQIDBAUGBwg=", "expectedSizeBytes": 123456}],
    }]}
    saved = save_wabbajack_fomod_sidecar(original, reconstructed_bundle, availability, LOGGER)
    assert saved["recordsWritten"] == 1

    exported = export_wabbajack_modlist_as_collection_bundle(original, output, LOGGER)
    exported_manifest, _extra = read_bundle_contents(output)
    example_mod = next(item for item in exported_manifest["mods"] if item.get("name") == "Example Mod")
    fomod_summary = exported_manifest["extensions"]["wabbajack"]["fomodPlus"]

    assert example_mod["fomod"]["selectionState"] == "known"
    assert example_mod["extensions"]["wabbajack"]["fomodPlusMetadataState"] == "known"
    assert example_mod["extensions"]["wabbajack"]["fomodPlusMetadataRef"] == "mmt-wabbajack-fomod-sidecar-0000"
    assert example_mod["fomod"]["selections"][0]["selectedPlugins"] == ["High Resolution"]
    assert fomod_summary["mmtSidecarAppliedCount"] == 1
    assert exported["fomodPlusSidecarApplied"] == 1
    assert original.is_file()
