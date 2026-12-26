import json
from mo2_vortex_bridge.export_sanitization import strip_local_vortex_mod_keys


def test_local_vortex_ids_are_removed_and_relationship_pointers_become_portable_refs():
    source = {
        "mods": [{
            "id": "portable-mod-0001",
            "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {"vortexModKey": "vortex-local-A", "gameId": "skyrimse"}},
            "extensions": {"vortex": {"vortexModKey": "vortex-local-A", "provenance": {"vortexModKey": "vortex-local-A", "sourceInstallationPath": "Vortex Folder A"}}},
        }, {
            "id": "portable-mod-0002",
            "extensions": {"vortex": {"provenance": {"vortexModKey": "vortex-local-B"}}},
        }],
        "profiles": [{"extensions": {"vortex": {"rules": [
            {"type": "before", "reference": {"id": "vortex-local-B", "idHint": "vortex-local-B"}}
        ]}}}],
    }
    strip_local_vortex_mod_keys(source, {
        "vortex-local-A": "portable-mod-0001",
        "vortex-local-B": "portable-mod-0002",
    })
    encoded = json.dumps(source)
    for local_key in ("vortex-local-A", "vortex-local-B"):
        assert local_key not in encoded
    assert source["mods"][0]["identifiers"]["nexusModId"] == 123
    assert source["mods"][0]["identifiers"]["nexusFileId"] == 456
    assert source["mods"][0]["identifiers"]["other"]["gameId"] == "skyrimse"
    ref = source["profiles"][0]["extensions"]["vortex"]["rules"][0]["reference"]
    assert ref["id"] == "portable-mod-0002"
    assert ref["idHint"] == "portable-mod-0002"
    assert "vortexModKey" not in source["mods"][0]["extensions"]["vortex"]
    assert source["mods"][0]["extensions"]["vortex"]["provenance"]["sourceInstallationPath"] == "Vortex Folder A"


def test_unknown_local_key_field_is_removed_without_inventing_a_reference():
    source = {"extensions": {"vortex": {"vortexModKey": "not-in-map"}}, "name": "Test"}
    strip_local_vortex_mod_keys(source, {})
    assert source == {"extensions": {"vortex": {}}, "name": "Test"}


def test_download_metadata_installed_mod_id_is_removed_but_game_id_and_nexus_ids_remain():
    source = {
        "mods": [{
            "id": "portable-mod-0001",
            "identifiers": {
                "nexusModId": 46311,
                "nexusFileId": 728971,
                "other": {"gameId": "skyrimse"},
            },
            "extensions": {"vortex": {
                "downloadMetadata": {
                    "installed": {"gameId": "skyrimse", "modId": "vortex-local-HIMBO"},
                    "modInfo": {"meta": {"details": {"modId": 46311, "fileId": 728971}}},
                },
            }},
        }],
    }

    strip_local_vortex_mod_keys(source, {})

    encoded = json.dumps(source)
    assert "vortex-local-HIMBO" not in encoded
    installed = source["mods"][0]["extensions"]["vortex"]["downloadMetadata"]["installed"]
    assert installed == {"gameId": "skyrimse"}
    details = source["mods"][0]["extensions"]["vortex"]["downloadMetadata"]["modInfo"]["meta"]["details"]
    assert details == {"modId": 46311, "fileId": 728971}


def test_local_archive_and_profile_ids_are_removed_but_nexus_file_identity_remains():
    source = {
        "mods": [{
            "id": "portable-mod-1",
            "archive": {"fileName": "Example-123-456.7z"},
            "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {}},
            "extensions": {"vortex": {
                "archiveId": "source-download-key",
                "collectionReference": {
                    "id": "source-mod-key", "archiveId": "source-download-key",
                    "repo": {"repository": "nexus", "modId": "123", "fileId": "456"},
                },
                "provenance": {
                    "sourceProfileId": "source-profile-guid",
                    "sourceCollectionId": "source-collection-key",
                },
            }},
        }],
        "profiles": [{
            "id": "profile-1", "name": "Profile", "manager": "vortex", "gameDomain": "skyrimse",
            "extensions": {"vortex": {"profileId": "source-profile-guid"}},
        }],
        "extensions": {"vortexCollection": {
            "collectionId": "source-collection-key", "gameId": "skyrimse",
            "source": "user-generated", "editable": True, "privacy": {"localPathsRemoved": True},
            "nativeModRules": [{
                "type": "before",
                "source": {"id": "source-mod-key", "archiveId": "source-download-key"},
                "reference": {"id": "other-mod-key", "archiveId": "other-source-download"},
            }],
            "nativeCollection": {"info": {}, "mods": []},
        }},
    }
    strip_local_vortex_mod_keys(source, {
        "source-mod-key": "portable-mod-1",
        "other-mod-key": "portable-mod-2",
    })

    encoded = json.dumps(source)
    for local_value in (
        "source-download-key", "source-profile-guid", "source-collection-key",
    ):
        assert local_value not in encoded
    assert source["mods"][0]["identifiers"]["nexusModId"] == 123
    assert source["mods"][0]["identifiers"]["nexusFileId"] == 456
    assert source["mods"][0]["archive"]["fileName"] == "Example-123-456.7z"
    native_rule = source["extensions"]["vortexCollection"]["nativeModRules"][0]
    assert native_rule["source"]["id"] == "portable-mod-1"
    assert native_rule["reference"]["id"] == "portable-mod-2"
    assert "modRules" not in source["extensions"]["vortexCollection"]["nativeCollection"]
    assert "vortexCollection" not in source["profiles"][0]["extensions"]
    assert "profileId" not in source["profiles"][0]["extensions"]["vortex"]


def test_collection_export_removes_legacy_root_local_collection_ids_but_keeps_per_mod_nexus_ids():
    source = {
        "source": {
            "manager": "vortex",
            "externalId": "source-local-collection-key",
            "revision": "source-local-revision",
        },
        "extensions": {"vortexCollection": {"name": "Example Collection", "version": "2.4"}},
        "mods": [{"id": "portable-mod-1", "source": {"externalId": 12345}}],
    }

    strip_local_vortex_mod_keys(source)

    assert source["source"] == {"manager": "vortex"}
    assert source["mods"][0]["source"]["externalId"] == 12345


def test_safe_vortex_download_metadata_never_exports_installed_local_mod_key():
    from mo2_vortex_bridge.vortex_files import _safe_vortex_download_metadata

    result = _safe_vortex_download_metadata({
        "installed": {"gameId": "skyrimse", "modId": "vortex-local-HIMBO"},
        "localPath": "C:/Vortex/downloads/HIMBO-728971.7z",
        "modInfo": {"meta": {"details": {"modId": 46311, "fileId": 728971}}},
    })

    assert result["installed"] == {"gameId": "skyrimse"}
    assert result["localPath"] == "HIMBO-728971.7z"
    assert result["modInfo"]["meta"]["details"] == {"modId": 46311, "fileId": 728971}
    assert "vortex-local-HIMBO" not in json.dumps(result)


def test_profile_transfer_vortex_export_replaces_local_keys_with_portable_manifest_refs():
    import logging
    from mo2_vortex_bridge.companion import EXPORT_FORMAT, vortex_export_to_manifest

    exported, _extra_files = vortex_export_to_manifest({
        "format": EXPORT_FORMAT,
        "game": {"id": "skyrimspecialedition", "name": "Skyrim Special Edition"},
        "profile": {"id": "source-vortex-profile-guid", "name": "Profile Transfer"},
        "activeOnly": True,
        "mods": [{
            "id": "vortex-local-owner",
            "name": "Owner Mod",
            "enabled": True,
            "version": "1.0",
            "archiveName": "Owner-1.0.7z",
            "archiveFormat": "7z",
            "modRules": [{"type": "after", "reference": {"id": "vortex-local-target"}}],
        }, {
            "id": "vortex-local-target",
            "name": "Target Mod",
            "enabled": True,
            "version": "2.0",
            "archiveName": "Target-2.0.7z",
            "archiveFormat": "7z",
        }],
    }, logging.getLogger("test.local-vortex-export"))

    encoded = json.dumps(exported)
    assert "vortex-local-owner" not in encoded
    assert "vortex-local-target" not in encoded
    assert "vortexModKey" not in encoded
    assert "source-vortex-profile-guid" not in encoded
    assert exported["profiles"][0]["id"] == "profile-1"
    rule_ref = exported["mods"][0]["extensions"]["vortex"]["modRules"][0]["reference"]
    assert rule_ref["id"] == exported["mods"][1]["id"]
    assert rule_ref["modRef"] == exported["mods"][1]["id"]


def test_obsolete_local_vortex_ids_are_removed_from_existing_mo2_bridge_metadata():
    from mo2_vortex_bridge.companion import _patch_ini_sections

    original = (
        "[General]\nname=Example Mod\n\n"
        "[Bridge Metadata]\nsourceManager=vortex\n"
        "vortexArchiveId=source-download-id\n"
        "vortexProfileId=source-profile-id\n"
        "nexusFileId=456\n\n[Other]\nkeep=yes\n"
    )
    patched = _patch_ini_sections(
        original,
        {"Bridge Metadata": {"nexusFileId": "456", "sourceManager": "vortex"}},
        remove_keys={"Bridge Metadata": {"vortexArchiveId", "vortexProfileId"}},
    )
    assert "vortexArchiveId" not in patched
    assert "vortexProfileId" not in patched
    assert "nexusFileId=456" in patched
    assert "keep=yes" in patched
