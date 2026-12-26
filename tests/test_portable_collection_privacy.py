from __future__ import annotations

from copy import deepcopy
import logging

from mo2_vortex_bridge.export_sanitization import sanitize_portable_collection_export


def test_portable_collection_scrub_removes_local_identity_but_preserves_portable_fomod_data():
    module_sha = "a" * 64
    source_choices_sha = "b" * 64
    original = {
        "schemaVersion": 2,
        "source": {
            "manager": "vortex",
            "profileId": "vortex-profile-private-123",
            "machineId": "MACHINE-SECRET",
            "username": "alice",
            "author": "Alice Example",
        },
        "game": {"domain": "skyrimspecialedition"},
        "mods": [{
            "id": "mod-1",
            "name": "Example Mod",
            "archive": {"fileName": "example.7z", "sizeBytes": 1234, "sha256": "c" * 64},
            "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {}},
            "fomod": {
                "moduleConfigSha256": module_sha,
                "rawVortexChoices": {
                    "type": "fomod",
                    "options": [{"name": "Main", "groups": [{"name": "Textures", "choices": []}]}],
                },
                "rawMO2Selection": {"steps": [{"name": "Main", "groups": []}]},
                "fomodPlusConversion": {
                    "status": "converted",
                    "moduleConfigSha256": module_sha,
                    "sourceInstallerChoicesSha256": source_choices_sha,
                    "archiveFileName": "example.7z",
                    "archiveSizeBytes": 1234,
                },
                "reconstructionEvidence": {
                    "installedModFolder": "C:/Users/alice/AppData/Roaming/Vortex/skyrimse/mods/Private Folder",
                },
            },
            "extensions": {
                "vortex": {
                    "vortexModKey": "local-vortex-mod-key",
                    "archiveId": "local-download-id",
                    "provenance": {"sourceInstallationPath": "C:/Users/alice/Vortex/mods/Private Folder"},
                    "installSpec": {
                        "mvtbFomodPlusData": {
                            "format": "mo2-fomod-plus",
                            "moduleConfigSha256": module_sha,
                            "sourceInstallerChoicesSha256": source_choices_sha,
                            "payload": {"steps": []},
                        }
                    },
                }
            },
            "metadata": {
                "author": "Public Mod Creator",
                "email": "alice@example.invalid",
                "description": "Installed from C:/Users/alice/Downloads/secret.7z; contact alice@example.invalid",
                "homepage": "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=files&token=private",
                "publicUrl": "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=files",
            },
        }],
        "profiles": [{
            "id": "vortex-profile-private-123",
            "name": "My Skyrim Setup",
            "mods": [{"modRef": "mod-1", "enabled": True, "priority": 0}],
        }],
        "extensions": {
            "vortexCollection": {
                "collectionId": "local-collection-id",
                "author": "Alice Example",
                "uploader": "alice",
            }
        },
    }
    original_before = deepcopy(original)

    safe, _files, stats = sanitize_portable_collection_export(original)

    assert safe["profiles"][0]["id"] == "profile-1"
    assert safe["source"]["manager"] == "vortex"
    assert "profileId" not in safe["source"]
    assert "machineId" not in safe["source"]
    assert safe["mods"][0]["identifiers"] == {
        "nexusModId": 123, "nexusFileId": 456, "other": {},
    }
    fomod = safe["mods"][0]["fomod"]
    assert fomod["moduleConfigSha256"] == module_sha
    assert fomod["fomodPlusConversion"]["moduleConfigSha256"] == module_sha
    assert "sourceInstallerChoicesSha256" not in fomod["fomodPlusConversion"]
    assert "sourceInstallerChoicesSha256" not in safe["mods"][0]["extensions"]["vortex"]["installSpec"]["mvtbFomodPlusData"]
    assert fomod["rawVortexChoices"]["options"][0]["groups"][0]["choices"] == []
    assert "vortexModKey" not in safe["mods"][0]["extensions"]["vortex"]
    assert "archiveId" not in safe["mods"][0]["extensions"]["vortex"]
    assert "sourceInstallationPath" not in safe["mods"][0]["extensions"]["vortex"]["provenance"]
    assert "installedModFolder" not in fomod["reconstructionEvidence"]
    assert safe["mods"][0]["metadata"]["author"] == "Public Mod Creator"
    assert "email" not in safe["mods"][0]["metadata"]
    assert safe["extensions"]["vortexCollection"]["author"] == "Anonymous"
    assert "alice@example.invalid" not in safe["mods"][0]["metadata"]["description"]
    assert "C:/Users/alice" not in safe["mods"][0]["metadata"]["description"]
    assert "homepage" not in safe["mods"][0]["metadata"]
    assert safe["mods"][0]["metadata"]["publicUrl"] == "https://www.nexusmods.com/skyrimspecialedition/mods/123"
    # The source record remains untouched so the caller can retain its local freshness fingerprint.
    assert original == original_before
    assert original["mods"][0]["fomod"]["fomodPlusConversion"]["sourceInstallerChoicesSha256"] == source_choices_sha
    assert stats["sourceChoiceFingerprintsRemoved"] == 2
    assert stats["localIdentifiersRemoved"] >= 3
    assert stats["personalFieldsRemoved"] >= 3


def test_portable_collection_scrub_sanitizes_text_members_and_preserves_binary_members():
    manifest = {
        "mods": [],
        "profiles": [{"id": "private-profile-id", "name": "My Profile", "mods": []}],
        "extensions": {},
    }
    extras = {
        "profile/settings.ini": (
            "UserName=alice\n"
            "ApiKey=super-secret\n"
            "InstallPath=C:\\Users\\alice\\Games\\Skyrim\n"
            "PublicUrl=https://example.com/mod?id=1\n"
        ).encode("utf-8"),
        "saves/game.ess": b"\x00\x01\xffbinary-save",
    }
    _safe, safe_files, stats = sanitize_portable_collection_export(manifest, extras)
    text = safe_files["profile/settings.ini"].decode("utf-8")
    assert "alice" not in text
    assert "super-secret" not in text
    assert "C:\\Users\\alice" not in text
    assert "https://example.com/mod" in text
    assert safe_files["saves/game.ess"] == extras["saves/game.ess"]
    assert stats["textMembersScrubbed"] == 1
    assert stats["binaryMembersPreserved"] == 1


def test_private_or_signed_urls_are_removed_and_clean_public_urls_keep_their_origin_path():
    manifest = {
        "mods": [{
            "id": "mod-1", "name": "Example",
            "source": {
                "type": "direct",
                "url": "https://cdn.example.com/download/archive.7z?sig=secret&expires=123",
                "signed": "https://cdn.example.com/download/archive.7z?sig=secret&expires=123",
                "private": "https://nas.local/mods/archive.7z",
                "public": "https://www.nexusmods.com/skyrimspecialedition/mods/123?tab=files#files",
            },
        }],
        "profiles": [],
    }
    safe, _files, stats = sanitize_portable_collection_export(manifest)
    source = safe["mods"][0]["source"]
    assert "url" not in source
    assert "signed" not in source
    assert "private" not in source
    assert source["type"] == "manual"
    assert "manually" in source["instructions"]
    assert source["public"] == "https://www.nexusmods.com/skyrimspecialedition/mods/123"
    assert stats["urlsRemoved"] == 3


def test_shareable_collection_json_writer_removes_local_fingerprint_but_keeps_moduleconfig_sha(tmp_path):
    import json
    import logging

    from mo2_vortex_bridge.bundle import read_bundle_contents
    from mo2_vortex_bridge.collection_transfer import create_portable_collection_json
    from mo2_vortex_bridge.companion import _manifest_base

    module_sha = "d" * 64
    source_choices_sha = "e" * 64
    manifest = _manifest_base(
        "skyrimspecialedition", "Skyrim Special Edition", "vortex",
        "Shared Collection", "Portable JSON privacy test",
    )
    manifest["mods"] = [{
        "id": "mod-1", "name": "FOMOD Mod", "archive": {
            "fileName": "fomod-mod.7z", "sizeBytes": 2345, "sha256": None,
            "includedInBundle": False, "relativePath": None,
        },
        "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {}},
        "fomod": {
            "moduleConfigSha256": module_sha,
            "rawVortexChoices": {
                "type": "fomod", "options": [{"name": "Main", "groups": []}],
            },
            "rawMO2Selection": {"steps": [{"name": "Main", "groups": []}]},
            "fomodPlusConversion": {
                "status": "converted", "moduleConfigSha256": module_sha,
                "sourceInstallerChoicesSha256": source_choices_sha,
            },
        },
    }]
    manifest["profiles"] = [{
        "id": "vortex-profile-private", "name": "Shared Collection", "manager": "vortex",
        "gameDomain": "skyrimspecialedition", "mods": [{"modRef": "mod-1", "enabled": True}],
    }]
    output = tmp_path / "shareable-profile-data.json"

    create_portable_collection_json(output, manifest, logging.getLogger("test.portable-json"))

    raw = json.loads(output.read_text(encoding="utf-8"))
    raw_text = output.read_text(encoding="utf-8")
    assert "sourceInstallerChoicesSha256" not in raw_text
    exported, _extra = read_bundle_contents(output)
    assert exported["profiles"][0]["id"] == "profile-1"
    assert exported["mods"][0]["fomod"]["moduleConfigSha256"] == module_sha
    assert exported["mods"][0]["fomod"]["fomodPlusConversion"]["moduleConfigSha256"] == module_sha
    # The writer sanitizes a detached copy; the local conversion metadata stays available.
    assert manifest["mods"][0]["fomod"]["fomodPlusConversion"]["sourceInstallerChoicesSha256"] == source_choices_sha
    assert exported["mods"][0]["identifiers"]["nexusModId"] == 123


def test_shareable_export_preserves_mmt_mod_refs_and_remaps_only_local_vortex_reference_ids():
    """The package-local profile ID is not a mod identity or a target Vortex ID."""
    import json

    from mo2_vortex_bridge.export_sanitization import strip_local_vortex_mod_keys

    manifest = {
        "schemaVersion": 2,
        "source": {"manager": "vortex", "profileId": "source-profile-guid-SECRET"},
        "mods": [
            {
                "id": "mmt-mod-ref-owner",
                "name": "Owner Mod",
                "identifiers": {"nexusModId": 111, "nexusFileId": 222, "other": {}},
                "extensions": {"vortex": {"vortexModKey": "local-vortex-owner-SECRET"}},
            },
            {
                "id": "mmt-mod-ref-target",
                "name": "Target Mod",
                "identifiers": {"nexusModId": 333, "nexusFileId": 444, "other": {}},
                "extensions": {"vortex": {"vortexModKey": "local-vortex-target-SECRET"}},
            },
        ],
        "profiles": [{
            "id": "source-profile-guid-SECRET",
            "name": "Private Local Profile",
            "manager": "vortex",
            "gameDomain": "skyrimspecialedition",
            "mods": [
                {"modRef": "mmt-mod-ref-owner", "enabled": True, "priority": 0},
                {"modRef": "mmt-mod-ref-target", "enabled": True, "priority": 1},
            ],
            "extensions": {"vortex": {"rules": [{
                "type": "after",
                "reference": {
                    "id": "local-vortex-target-SECRET",
                    "idHint": "local-vortex-target-SECRET",
                    "archiveId": "local-archive-row-SECRET",
                },
            }]}},
        }],
        "extensions": {"vortexCollection": {
            "collectionId": "local-collection-guid-SECRET",
            "nativeModRules": [{
                "type": "before",
                "source": {"id": "local-vortex-owner-SECRET", "archiveId": "local-archive-owner-SECRET"},
                "reference": {"id": "local-vortex-target-SECRET", "archiveId": "local-archive-target-SECRET"},
            }],
        }},
    }

    strip_local_vortex_mod_keys(manifest, {
        "local-vortex-owner-SECRET": "mmt-mod-ref-owner",
        "local-vortex-target-SECRET": "mmt-mod-ref-target",
    })
    safe, _files, _stats = sanitize_portable_collection_export(manifest)

    encoded = json.dumps(safe, sort_keys=True)
    for private_id in (
        "source-profile-guid-SECRET", "local-vortex-owner-SECRET",
        "local-vortex-target-SECRET", "local-archive-row-SECRET",
        "local-archive-owner-SECRET", "local-archive-target-SECRET",
        "local-collection-guid-SECRET",
    ):
        assert private_id not in encoded

    # Profile IDs are package-local structural keys; they do not replace modRefs.
    assert safe["profiles"][0]["id"] == "profile-1"
    assert [item["modRef"] for item in safe["profiles"][0]["mods"]] == [
        "mmt-mod-ref-owner", "mmt-mod-ref-target",
    ]
    assert safe["mods"][0]["id"] == "mmt-mod-ref-owner"
    assert safe["mods"][1]["id"] == "mmt-mod-ref-target"

    profile_rule_ref = safe["profiles"][0]["extensions"]["vortex"]["rules"][0]["reference"]
    assert profile_rule_ref["id"] == "mmt-mod-ref-target"
    assert profile_rule_ref["idHint"] == "mmt-mod-ref-target"

    native_rule = safe["extensions"]["vortexCollection"]["nativeModRules"][0]
    assert native_rule["source"]["id"] == "mmt-mod-ref-owner"
    assert native_rule["reference"]["id"] == "mmt-mod-ref-target"

    # Mod-matching identities stay available for the receiver's target lookup.
    assert safe["mods"][0]["identifiers"] == {
        "nexusModId": 111, "nexusFileId": 222, "other": {},
    }
    assert safe["mods"][1]["identifiers"] == {
        "nexusModId": 333, "nexusFileId": 444, "other": {},
    }
