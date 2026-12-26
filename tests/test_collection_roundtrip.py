# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import tempfile
import unittest
import json
from pathlib import Path
from copy import deepcopy

from mo2_vortex_bridge.bundle import is_mvtb_json_container, read_bundle_contents
from mo2_vortex_bridge.transfer import import_bundle_to_mo2_profile
from mo2_vortex_bridge.collection_transfer import (
    CollectionTransferError,
    _extract_profile_members,
    _manifest_for_collection,
    _find_target_download_id,
    _vortex_reference_for_download,
    export_vortex_profile_as_collection_bundle,
)


class CollectionRuleRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test.collection.roundtrip")
        self.state = {
            "persistent": {
                "mods": {
                    "skyrimse": {
                        "collection-1": {
                            "id": "collection-1",
                            "type": "collection",
                            "state": "installed",
                            "rules": [
                                {
                                    "type": "requires",
                                    "phase": 2,
                                    "reference": {
                                        "id": "vortex-mod-required",
                                        "archiveId": "archive-required",
                                        "idHint": "Required Mod",
                                        "versionMatch": "*",
                                    },
                                },
                                {
                                    "type": "recommends",
                                    "ignored": True,
                                    "reference": {
                                        "id": "vortex-mod-recommended",
                                        "archiveId": "archive-recommended",
                                        "idHint": "Recommended Mod",
                                        "versionMatch": "*",
                                    },
                                },
                            ],
                            "attributes": {
                                "name": "Test Collection",
                                "version": "1.2.3",
                                "author": "private creator",
                                "uploader": "private uploader",
                                "collection": {"installMode": {}},
                            },
                        },
                        "vortex-mod-required": {
                            "id": "vortex-mod-required",
                            "archiveId": "archive-required",
                            "attributes": {
                                "modId": 100,
                                "fileId": 101,
                                "customFileName": "Required Mod",
                                "fileName": "required-mod.zip",
                                "version": "1.0",
                            },
                        },
                        "vortex-mod-recommended": {
                            "id": "vortex-mod-recommended",
                            "archiveId": "archive-recommended",
                            "attributes": {
                                "modId": 200,
                                "fileId": 201,
                                "customFileName": "Recommended Mod",
                                "fileName": "recommended-mod.zip",
                                "version": "2.0",
                            },
                        },
                    }
                },
                "downloads": {
                    "files": {
                        "archive-required": {
                            "localPath": "C:/Vortex/downloads/required-mod.zip",
                            "fileMD5": "md5-required",
                            "game": ["skyrimse"],
                            "modInfo": {
                                "source": "nexus",
                                "meta": {
                                    "fileName": "required-mod.zip",
                                    "logicalFileName": "required-mod.zip",
                                    "details": {"modId": 100, "fileId": 101},
                                },
                            },
                        },
                        "archive-recommended": {
                            "localPath": "C:/Vortex/downloads/recommended-mod.zip",
                            "fileMD5": "md5-recommended",
                            "game": ["skyrimse"],
                            "modInfo": {
                                "source": {"repository": "nexus", "modId": 200, "fileId": 201},
                                "meta": {
                                    "fileName": "recommended-mod.zip",
                                    "logicalFileName": "recommended-mod.zip",
                                    "details": {"modId": 200, "fileId": 201},
                                },
                            },
                        },
                    }
                },
            }
        }
        self.collection = {
            "id": "collection-1",
            "key": "collection-1",
            "gameId": "skyrimse",
            "name": "Test Collection",
            "attributes": self.state["persistent"]["mods"]["skyrimse"]["collection-1"]["attributes"],
            "rules": self.state["persistent"]["mods"]["skyrimse"]["collection-1"]["rules"],
        }

    def test_native_export_preserves_required_and_recommended_rules(self):
        manifest = _manifest_for_collection(self.state, self.collection, None, self.logger)
        profile_entries = manifest["profiles"][0]["mods"]
        self.assertEqual(len(manifest["mods"]), 2)
        self.assertEqual(len(profile_entries), 2)

        required = next(item for item in manifest["mods"] if item["extensions"]["vortex"]["collectionRuleType"] == "requires")
        recommended = next(item for item in manifest["mods"] if item["extensions"]["vortex"]["collectionRuleType"] == "recommends")
        self.assertEqual(required["extensions"]["vortex"]["collectionRulePhase"], 2)
        self.assertTrue(recommended["extensions"]["vortex"]["collectionRuleIgnored"])

        required_entry = next(item for item in profile_entries if item["modRef"] == required["id"])
        recommended_entry = next(item for item in profile_entries if item["modRef"] == recommended["id"])
        self.assertTrue(required_entry["enabled"])
        self.assertEqual(required_entry["installPhase"], 2)
        self.assertFalse(recommended_entry["enabled"])
        self.assertEqual(recommended_entry["collectionRuleType"], "recommends")
        self.assertEqual(
            manifest["extensions"]["vortexCollection"]["ruleMap"],
            [
                {"ruleIndex": 0, "modRef": required["id"]},
                {"ruleIndex": 1, "modRef": recommended["id"]},
            ],
        )


    def test_collection_export_filters_native_requires_recommends_independently(self):
        rules = [
            {"type": "requires", "source": {"fileExpression": "required-mod", "versionMatch": "*"},
             "reference": {"fileExpression": "Recommended Mod"}},
            {"type": "recommends", "source": {"fileExpression": "required-mod", "versionMatch": "*"},
             "reference": {"fileExpression": "Recommended Mod"}},
            {"type": "before", "source": {"fileExpression": "required-mod", "versionMatch": "*"},
             "reference": {"fileExpression": "Recommended Mod"}},
            {"type": "conflicts", "source": {"fileExpression": "required-mod", "versionMatch": "*"},
             "reference": {"fileExpression": "Recommended Mod"}},
        ]
        self.collection["attributes"]["collection"]["modRules"] = deepcopy(rules)
        self.state["persistent"]["mods"]["skyrimse"]["vortex-mod-required"]["rules"] = deepcopy(rules)
        manifest = _manifest_for_collection(
            self.state, self.collection, {"requires_recommends": False}, self.logger,
        )
        collection_rules = manifest["extensions"]["vortexCollection"]["nativeModRules"]
        self.assertEqual([item["type"] for item in collection_rules], ["before", "conflicts"])
        required = next(item for item in manifest["mods"] if item["name"] == "Required Mod")
        self.assertEqual(
            [item["type"] for item in required["extensions"]["vortex"]["modRules"]],
            ["before", "conflicts"],
        )

    def test_collection_json_preserves_existing_wabbajack_archive_hash(self):
        from mo2_vortex_bridge.wabbajack import xxhash64_base64

        expected = xxhash64_base64(b"archive bytes already hashed")
        self.state["persistent"]["mods"]["skyrimse"]["vortex-mod-required"]["attributes"]["archiveHash"] = expected

        manifest = _manifest_for_collection(self.state, self.collection, None, self.logger)
        required = next(item for item in manifest["mods"] if item["name"] == "Required Mod")

        self.assertEqual(required["archive"]["hash"], expected)
        self.assertEqual(required["archive"]["hashAlgorithm"], "xxHash64")
        self.assertEqual(required["archive"]["hashEncoding"], "base64")


    def test_collection_json_saves_exact_archive_file_size_when_calculation_enabled(self):
        from mo2_vortex_bridge import vortex_files

        with tempfile.TemporaryDirectory() as temporary:
            # Vortex metadata retains an old filename, while the actual
            # resolved localPath points to a renamed download. The exported
            # JSON must store the physical name and size as one paired identity.
            archive_path = Path(temporary) / "required-mod-physical-name.zip"
            archive_payload = b"physical required mod archive with exact size" * 41
            archive_path.write_bytes(archive_payload)
            original_resolver = vortex_files._resolve_vortex_download_archive
            original_root_resolver = vortex_files.resolve_vortex_user_data_folder
            try:
                vortex_files.resolve_vortex_user_data_folder = lambda _path: Path(temporary)
                vortex_files._resolve_vortex_download_archive = lambda *_args: (archive_path, {"reason": None})
                manifest = _manifest_for_collection(
                    self.state, self.collection, {"calculate_archive_file_size": True}, self.logger,
                    source_root=temporary,
                )
            finally:
                vortex_files._resolve_vortex_download_archive = original_resolver
                vortex_files.resolve_vortex_user_data_folder = original_root_resolver

            required = next(item for item in manifest["mods"] if item["name"] == "Required Mod")
            self.assertEqual(required["archive"]["fileName"], archive_path.name)
            self.assertEqual(required["archive"]["sizeBytes"], len(archive_payload))

    def test_collection_json_calculates_archive_hash_only_when_selected(self):
        from mo2_vortex_bridge import vortex_files
        from mo2_vortex_bridge.wabbajack import xxhash64_base64

        with tempfile.TemporaryDirectory() as temporary:
            archive_path = Path(temporary) / "required-mod.zip"
            archive_payload = b"physical required mod archive" * 100
            archive_path.write_bytes(archive_payload)
            original_resolver = vortex_files._resolve_vortex_download_archive
            original_root_resolver = vortex_files.resolve_vortex_user_data_folder
            try:
                vortex_files.resolve_vortex_user_data_folder = lambda _path: Path(temporary)
                vortex_files._resolve_vortex_download_archive = lambda *_args: (archive_path, {"reason": None})
                manifest = _manifest_for_collection(
                    self.state, self.collection,
                    {"calculate_archive_file_hash": True}, self.logger,
                    source_root=temporary,
                )
            finally:
                vortex_files._resolve_vortex_download_archive = original_resolver
                vortex_files.resolve_vortex_user_data_folder = original_root_resolver

            required = next(item for item in manifest["mods"] if item["name"] == "Required Mod")
            self.assertEqual(required["archive"]["hash"], xxhash64_base64(archive_payload))
            self.assertEqual(required["archive"]["hashAlgorithm"], "xxHash64")

    def test_collection_export_preserves_per_mod_before_after_rules(self):
        mod_records = self.state["persistent"]["mods"]["skyrimse"]
        expected = [
            {"type": "before", "reference": {"id": "vortex-mod-recommended", "idHint": "vortex-mod-recommended", "archiveId": "archive-recommended"}},
            {"type": "after", "file": "meshes\\	est.nif", "reference": {"id": "vortex-mod-recommended", "archiveId": "archive-recommended"}},
        ]
        mod_records["vortex-mod-required"]["rules"] = deepcopy(expected)
        mod_records["vortex-mod-recommended"]["rules"] = [
            {"type": "after", "reference": {"id": "vortex-mod-required", "archiveId": "archive-required"}}
        ]
        manifest = _manifest_for_collection(self.state, self.collection, None, self.logger)
        exported = next(item for item in manifest["mods"] if item["name"] == "Required Mod")
        exported_reverse = next(item for item in manifest["mods"] if item["name"] == "Recommended Mod")
        exported_rules = exported["extensions"]["vortex"]["modRules"]
        self.assertEqual(len(exported_rules), len(expected))
        self.assertEqual([rule["type"] for rule in exported_rules], ["before", "after"])
        for exported_rule in exported_rules:
            reference = exported_rule["reference"]
            self.assertTrue(reference["mvtbTargetProfileMember"])
            descriptor = reference["mvtbTargetDescriptor"]
            self.assertEqual(descriptor["identifiers"]["nexusModId"], 200)
            self.assertEqual(descriptor["identifiers"]["nexusFileId"], 201)
            self.assertEqual(reference["id"], exported_reverse["id"])
            self.assertNotIn("vortexModKey", json.dumps(reference))
        reverse_rule = exported_reverse["extensions"]["vortex"]["modRules"][0]
        self.assertTrue(reverse_rule["reference"]["mvtbTargetProfileMember"])
        self.assertEqual(reverse_rule["reference"]["mvtbTargetDescriptor"]["identifiers"]["nexusModId"], 100)

    def test_collection_export_preserves_collection_level_native_mod_rules(self):
        native_rules = [
            {"type": "before", "source": {"modId": "100", "fileId": "101"},
             "reference": {"modId": "200", "fileId": "201"}, "file": "meshes\\body.nif"}
        ]
        self.collection["attributes"]["collection"]["modRules"] = deepcopy(native_rules)
        manifest = _manifest_for_collection(self.state, self.collection, None, self.logger)
        exported = manifest["extensions"]["vortexCollection"]["nativeModRules"]
        self.assertEqual(exported, native_rules)

    def test_fomod_selection_strips_rule_level_install_specs_when_disabled(self):
        collection = deepcopy(self.collection)
        collection["rules"][0].update({
            "installerChoices": {"ModuleA": "OptionB"},
            "fileList": [{"pattern": "meshes\\*", "action": "include"}],
            "patches": {"patch-a": True},
            "extra": {"phase": 3, "patches": {"legacy-patch": True}},
        })
        manifest = _manifest_for_collection(
            self.state, collection, {"fomod": False}, self.logger,
        )
        rule = manifest["extensions"]["vortexCollection"]["rules"][0]
        for field in ("installerChoices", "fileList", "patches"):
            self.assertNotIn(field, rule)
        self.assertEqual(rule["extra"], {"phase": 3})

    def test_collection_member_extraction_includes_disabled_recommendations(self):
        manifest = _manifest_for_collection(self.state, self.collection, None, self.logger)
        entries, mods = _extract_profile_members(manifest)
        self.assertEqual(len(entries), 2)
        self.assertEqual(len(mods), 2)
        self.assertEqual({entry["collectionRuleType"] for entry in entries}, {"requires", "recommends"})

    def test_synthesized_vortex_reference_uses_canonical_download_identity(self):
        download = self.state["persistent"]["downloads"]["files"]["archive-required"]
        reference = _vortex_reference_for_download(
            download, "target-archive-id", "skyrimse", "Required Mod",
        )
        self.assertNotIn("id", reference)
        self.assertEqual(reference["archiveId"], "target-archive-id")
        self.assertEqual(reference["repo"], {"repository": "nexus", "modId": "100", "fileId": "101"})
        self.assertEqual(reference["fileMD5"], "md5-required")
        self.assertEqual(reference["gameId"], "skyrimse")
        self.assertEqual(reference["logicalFileName"], "required-mod.zip")
        self.assertEqual(reference["idHint"], "Required Mod")

    def test_original_reference_metadata_is_retained_when_remapping(self):
        download = self.state["persistent"]["downloads"]["files"]["archive-required"]
        reference = _vortex_reference_for_download(
            download, "target-archive-id", "skyrimse", "Required Mod",
            {"id": "vortex-record-id", "versionMatch": "^1.0", "customRuleField": "keep"},
        )
        # A local Vortex mod-record ID is not portable across instances. The
        # target download identity must replace it; portable rule hints remain.
        self.assertNotIn("id", reference)
        self.assertEqual(reference["versionMatch"], "^1.0")
        self.assertEqual(reference["customRuleField"], "keep")
        self.assertEqual(reference["archiveId"], "target-archive-id")

    def test_reference_remap_drops_stale_source_identity_fields(self):
        download = self.state["persistent"]["downloads"]["files"]["archive-required"]
        reference = _vortex_reference_for_download(
            download, "target-archive-id", "skyrimse", "Required Mod",
            {
                "id": "source-local-mod-id",
                "repo": {"repository": "other-repo", "modId": "999", "fileId": "998"},
                "fileMD5": "old-md5",
                "gameId": "other-game",
                "logicalFileName": "old-name.zip",
                "versionMatch": "^1.0",
                "tag": "shared-rule-tag",
            },
        )
        self.assertNotIn("id", reference)
        self.assertEqual(reference["repo"], {"repository": "nexus", "modId": "100", "fileId": "101"})
        self.assertEqual(reference["fileMD5"], "md5-required")
        self.assertEqual(reference["gameId"], "skyrimse")
        self.assertEqual(reference["logicalFileName"], "required-mod.zip")
        self.assertEqual(reference["versionMatch"], "^1.0")
        self.assertEqual(reference["tag"], "shared-rule-tag")

    def test_target_download_matching_uses_reference_repo_when_identifiers_selected(self):
        target_downloads = {
            "target-required": self.state["persistent"]["downloads"]["files"]["archive-required"],
            "other": {
                "localPath": "C:/Vortex/downloads/other.zip",
                "modInfo": {"source": "nexus", "meta": {"fileName": "other.zip", "details": {"modId": 999, "fileId": 998}}},
            },
        }
        record = {
            "id": "member",
            "name": "Required Mod",
            "archive": None,
            "identifiers": {"nexusModId": None, "nexusFileId": None},
            "extensions": {"vortex": {"collectionReference": {
                "repo": {"repository": "nexus", "modId": "100", "fileId": "101"},
            }}},
        }
        archive_id, _download = _find_target_download_id(
            record, {}, target_downloads, use_reference_identifiers=True,
        )
        self.assertEqual(archive_id, "target-required")

    def test_target_download_matching_supports_vortex_multi_reference_tags(self):
        target_downloads = {
            "failed-copy": {
                "state": "failed",
                "modInfo": {"referenceTag": "shared-member-tag"},
            },
            "healthy-copy": {
                "state": "downloaded",
                "modInfo": {"referenceTags": ["other-tag", "shared-member-tag"]},
            },
        }
        record = {
            "archive": None,
            "identifiers": {"nexusModId": None, "nexusFileId": None},
            "extensions": {"vortex": {"collectionReference": {"tag": "shared-member-tag"}}},
        }
        archive_id, _download = _find_target_download_id(record, {}, target_downloads)
        self.assertEqual(archive_id, "healthy-copy")

    def test_wildcard_version_reference_can_match_another_file_of_same_repo_mod(self):
        target_downloads = {
            "updated-version": {
                "localPath": "C:/Vortex/downloads/updated-version.zip",
                "game": ["skyrimse"],
                "modInfo": {
                    "source": "nexus",
                    "meta": {"fileName": "updated-version.zip", "details": {"modId": 100, "fileId": 999}},
                },
            },
        }
        record = {
            "archive": {"fileName": "original-version.zip"},
            "identifiers": {"nexusModId": None, "nexusFileId": None},
            "extensions": {"vortex": {"collectionReference": {
                "repo": {"repository": "nexus", "modId": "100", "fileId": "101"},
                "versionMatch": "*",
            }}},
        }
        archive_id, _download = _find_target_download_id(
            record, {}, target_downloads, use_reference_identifiers=True,
        )
        self.assertEqual(archive_id, "updated-version")

    def test_exact_repository_reference_does_not_accept_a_different_file(self):
        target_downloads = {
            "updated-version": {
                "localPath": "C:/Vortex/downloads/updated-version.zip",
                "game": ["skyrimse"],
                "modInfo": {
                    "source": "nexus",
                    "meta": {"fileName": "updated-version.zip", "details": {"modId": 100, "fileId": 999}},
                },
            },
        }
        record = {
            "archive": None,
            "identifiers": {"nexusModId": None, "nexusFileId": None},
            "extensions": {"vortex": {"collectionReference": {
                "repo": {"repository": "nexus", "modId": "100", "fileId": "101"},
                "versionMatch": "1.0",
            }}},
        }
        archive_id, _download = _find_target_download_id(
            record, {}, target_downloads, use_reference_identifiers=True,
        )
        self.assertIsNone(archive_id)

    def test_collection_local_id_is_never_used_as_archive_filename(self):
        target_downloads = {
            "target-required": self.state["persistent"]["downloads"]["files"]["archive-required"],
        }
        record = {
            "archive": None,
            "identifiers": {"nexusModId": None, "nexusFileId": None},
            "extensions": {"vortex": {"collectionReference": {"id": "vortex-local-mod-key"}}},
        }
        archive_id, _download = _find_target_download_id(record, {}, target_downloads)
        self.assertIsNone(archive_id)

    def test_profile_export_uses_portable_reference_and_preserves_install_spec(self):
        mod = self.state["persistent"]["mods"]["skyrimse"]["vortex-mod-required"]
        mod.update({"archiveId": "archive-required"})
        mod["attributes"].update({
            "installerChoices": {"ModuleA": {"type": "SelectExactlyOne", "choice": "OptionB"}},
            "fileList": [{"pattern": "meshes\\*", "action": "include"}],
            "patches": {"patch-a": {"enabled": True}},
        })
        self.state["persistent"]["profiles"] = {
            "profile-1": {
                "id": "profile-1",
                "gameId": "skyrimse",
                "name": "Source Profile",
                "modState": {"vortex-mod-required": {"enabled": True}},
            }
        }
        with tempfile.TemporaryDirectory(prefix="mvtb-collection-test-") as temporary:
            output = Path(temporary) / "profile-collection.json"
            export_vortex_profile_as_collection_bundle(
                self.state, "skyrimse", "profile-1", output, self.logger,
            )
            manifest, _members = read_bundle_contents(output)
            self.assertTrue(output.read_text(encoding="utf-8").lstrip().startswith("{"))
        exported_mod = manifest["mods"][0]
        vortex_ext = exported_mod["extensions"]["vortex"]
        self.assertNotIn("id", vortex_ext["collectionReference"])
        self.assertNotIn("archiveId", vortex_ext)
        self.assertNotIn("archiveId", vortex_ext["collectionReference"])
        self.assertNotIn("collectionId", manifest["extensions"]["vortexCollection"])
        self.assertNotIn("gameId", manifest["extensions"]["vortexCollection"])
        self.assertEqual(manifest["profiles"][0]["id"], "profile-1")
        self.assertNotIn("vortexCollection", manifest["profiles"][0].get("extensions", {}))
        self.assertIn("installerChoices", vortex_ext["installSpec"])
        self.assertIn("fileList", vortex_ext["installSpec"])
        self.assertIn("patches", vortex_ext["installSpec"])


    def test_vortex_collection_profile_import_preserves_exact_source_plugin_activation(self):
        """The Collection route must activate only plugins marked active in the exported Vortex profile."""
        self.state["persistent"]["profiles"] = {
            "profile-1": {
                "id": "profile-1",
                "gameId": "skyrimse",
                "name": "Source Profile",
                "modState": {"vortex-mod-required": {"enabled": True}},
            }
        }
        with tempfile.TemporaryDirectory(prefix="mvtb-collection-plugin-activation-") as temporary:
            root = Path(temporary)
            vortex_root = root / "Vortex Data"
            source_profile = vortex_root / "skyrimse" / "profiles" / "profile-1"
            source_profile.mkdir(parents=True)
            (source_profile / "plugins.txt").write_text(
                "# Vortex profile activation\n*ActiveMod.esp\nInactiveMod.esp\n",
                encoding="utf-8",
            )
            (source_profile / "loadorder.txt").write_text(
                "ActiveMod.esp\nInactiveMod.esp\n", encoding="utf-8",
            )

            bundle = root / "source-collection.json"
            export_vortex_profile_as_collection_bundle(
                self.state, "skyrimse", "profile-1", bundle, self.logger,
                {"plugin_order": True, "save_games": False, "game_settings": False},
                source_root=vortex_root,
            )
            manifest, members = read_bundle_contents(bundle)
            profile = manifest["profiles"][0]
            profile_data = profile["extensions"]["transferBridge"]["profileData"]
            for local_field in (
                "sourceManager", "sourceProfile", "gameId", "gameName", "implicitPluginSource",
            ):
                self.assertNotIn(local_field, profile_data)
            self.assertEqual(
                set(profile_data["pluginOrderFiles"]),
                {"profile-data/plugin-order/plugins.txt", "profile-data/plugin-order/loadorder.txt"},
            )
            self.assertIn(b"*ActiveMod.esp", members["profile-data/plugin-order/plugins.txt"])
            self.assertIn(b"InactiveMod.esp", members["profile-data/plugin-order/plugins.txt"])

            mo2 = root / "MO2"
            (mo2 / "profiles" / "Default").mkdir(parents=True)
            (mo2 / "ModOrganizer.ini").write_text(
                "[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8",
            )
            # Include game-owned entries from the existing MO2 instance. They
            # must survive import even when the optional visual separator is off.
            (mo2 / "profiles" / "Default" / "modlist.txt").write_text(
                "*Creation Club: cc-resource\n*DLC: Dawnguard\n", encoding="utf-8",
            )
            result = import_bundle_to_mo2_profile(
                bundle, mo2, "Imported Collection", self.logger,
                include_mod_files=False,
                auto_root_injector=False,
                matching_rows=[["name", "version"]],
                selection={
                    "profile_membership": True,
                    "mod_status": True,
                    "plugin_order": True,
                    "requires_separators": False,
                    "save_games": False,
                    "game_settings": False,
                },
            )

            imported_profile = mo2 / "profiles" / "Imported Collection"
            plugin_lines = (imported_profile / "plugins.txt").read_text(encoding="utf-8").splitlines()
            self.assertIn("*ActiveMod.esp", plugin_lines)
            self.assertIn("InactiveMod.esp", plugin_lines)
            self.assertNotIn("*InactiveMod.esp", plugin_lines)
            self.assertEqual(
                (imported_profile / "loadorder.txt").read_text(encoding="utf-8").splitlines(),
                ["ActiveMod.esp", "InactiveMod.esp"],
            )
            modlist = (imported_profile / "modlist.txt").read_text(encoding="utf-8")
            self.assertIn("*Creation Club: cc-resource", modlist)
            self.assertIn("*DLC: Dawnguard", modlist)
            self.assertNotIn("+DLCs and CC_separator", modlist)
            self.assertTrue((mo2 / "mods").is_dir())
            self.assertFalse((mo2 / "mods" / "DLCs and CC_separator").exists())
            self.assertTrue(result["status"].startswith("created"))

    def test_vortex_profile_can_export_to_profile_data_json_for_any_import_target(self):
        self.state["persistent"]["profiles"] = {
            "profile-1": {
                "id": "profile-1", "gameId": "skyrimse", "name": "Source Profile",
                "modState": {"vortex-mod-required": {"enabled": True}},
            }
        }
        with tempfile.TemporaryDirectory(prefix="mvtb-profile-data-json-") as temporary:
            output = Path(temporary) / "Source_Profile.json"
            result = export_vortex_profile_as_collection_bundle(
                self.state, "skyrimse", "profile-1", output, self.logger,
            )
            self.assertTrue(is_mvtb_json_container(output))
            manifest, _members = read_bundle_contents(output)
        self.assertEqual(result["mods"], 1)
        self.assertEqual(manifest["profiles"][0]["manager"], "vortex")
        self.assertEqual(manifest["profiles"][0]["mods"][0]["enabled"], True)
        self.assertIn("vortexCollection", manifest["extensions"])

    def test_profile_data_json_uses_profile_data_warning_for_missing_download_records(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "vortex-manual-mod": {
                        "id": "vortex-manual-mod",
                        "attributes": {"modName": "Installed Manual Mod", "version": "1.0"},
                    },
                }},
                "profiles": {
                    "profile-no-downloads": {
                        "id": "profile-no-downloads",
                        "gameId": "skyrimse",
                        "name": "Profile Data without downloads",
                        "modState": {"vortex-manual-mod": {"enabled": True}},
                    },
                },
                "downloads": {"files": {}},
            },
        }
        with tempfile.TemporaryDirectory(prefix="mvtb-profile-data-no-downloads-") as temporary:
            output = Path(temporary) / "profile-data.json"
            with self.assertLogs(self.logger.name, level="INFO") as captured:
                result = export_vortex_profile_as_collection_bundle(
                    state, "skyrimse", "profile-no-downloads", output, self.logger,
                )
            manifest, _members = read_bundle_contents(output)

        warning_text = "\n".join(captured.output)
        self.assertIn("without a linked local downloads.files record", warning_text)
        self.assertNotIn("no linked download record is available", warning_text)
        self.assertNotIn("native manual/browse Collection entries", warning_text)
        self.assertEqual(result["mods"], 1)
        self.assertEqual(len(manifest["profiles"][0]["mods"]), 1)
        self.assertTrue(manifest["profiles"][0]["mods"][0]["enabled"])

    def test_profile_export_keeps_all_enabled_mods_without_download_records(self):
        game_mods = {}
        mod_state = {}
        for index in range(232):
            key = f"vortex-installed-mod-{index:03d}"
            attrs = {
                "modName": f"Installed Mod {index:03d}",
                "version": f"{index + 1}.0",
            }
            if index == 0:
                # A web page without a complete Nexus file identity becomes a
                # browse source, not a guessed Nexus source.
                attrs.update({
                    "homepage": "https://example.invalid/mods/installed-mod-000",
                    "source": "nexus",
                })
            elif index == 1:
                # Complete numeric IDs preserved by the installed Vortex mod
                # record remain usable even if downloads.files has no row.
                attrs.update({"source": "nexus", "modId": 12345, "fileId": 67890})
            game_mods[key] = {"id": key, "attributes": attrs}
            mod_state[key] = {"enabled": True}

        state = {
            "persistent": {
                "mods": {"skyrimse": game_mods},
                "profiles": {
                    "profile-no-downloads": {
                        "id": "profile-no-downloads",
                        "gameId": "skyrimse",
                        "name": "Profile without download records",
                        "modState": mod_state,
                    }
                },
                "downloads": {"files": {}},
            }
        }
        with tempfile.TemporaryDirectory(prefix="mvtb-collection-no-downloads-") as temporary:
            output = Path(temporary) / "profile-collection.json"
            with self.assertLogs(self.logger.name, level="INFO") as captured:
                result = export_vortex_profile_as_collection_bundle(
                    state, "skyrimse", "profile-no-downloads", output, self.logger,
                )
            manifest, _members = read_bundle_contents(output)

        self.assertEqual(result["mods"], 232)
        self.assertEqual(len(manifest["mods"]), 232)
        self.assertEqual(len(manifest["profiles"][0]["mods"]), 232)
        self.assertTrue(all(item["enabled"] for item in manifest["profiles"][0]["mods"]))
        native = manifest["extensions"]["vortexCollection"]["nativeCollection"]
        self.assertEqual(len(native["mods"]), 232)
        self.assertEqual({item["source"]["type"] for item in native["mods"]}, {"manual", "browse", "nexus"})
        self.assertEqual(native["mods"][0]["source"]["type"], "browse")
        self.assertEqual(native["mods"][0]["source"]["url"], "https://example.invalid/mods/installed-mod-000")
        self.assertEqual(native["mods"][1]["source"]["type"], "nexus")
        self.assertEqual(native["mods"][1]["source"]["modId"], 12345)
        self.assertEqual(native["mods"][1]["source"]["fileId"], 67890)
        self.assertEqual(native["mods"][2]["source"]["type"], "manual")
        self.assertEqual(manifest["mods"][2]["source"]["kind"], "manual")
        self.assertIsNone(manifest["mods"][2]["archive"])
        self.assertNotIn("vortexModKey", json.dumps(manifest))
        self.assertNotIn("vortex-installed-mod-002", json.dumps(manifest))
        collection_warning_text = "\n".join(captured.output)
        self.assertIn("232 enabled mod(s)", collection_warning_text)
        self.assertNotIn("no linked download record is available", collection_warning_text)

    def test_profile_export_still_fails_for_missing_vortex_mod_records(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {}},
                "profiles": {
                    "profile-stale": {
                        "id": "profile-stale", "gameId": "skyrimse", "name": "Stale profile",
                        "modState": {"missing-vortex-mod": {"enabled": True}},
                    }
                },
                "downloads": {"files": {}},
            }
        }
        with tempfile.TemporaryDirectory(prefix="mvtb-collection-missing-record-") as temporary:
            output = Path(temporary) / "profile-collection.json"
            with self.assertRaisesRegex(CollectionTransferError, "Vortex mod records are missing"):
                export_vortex_profile_as_collection_bundle(
                    state, "skyrimse", "profile-stale", output, self.logger,
                )
            self.assertFalse(output.exists())

    def test_profile_derived_collection_carries_install_spec(self):
        state = self.state
        mod = state["persistent"]["mods"]["skyrimse"]["vortex-mod-required"]
        mod["attributes"].update({
            "installerChoices": {"ModuleA": {"type": "SelectExactlyOne", "choice": "OptionB"}},
            "fileList": [{"pattern": "meshes\\*", "action": "include"}],
            "patches": {"patch-a": {"enabled": True}},
        })
        single_rule_collection = {
            "id": "profile-derived",
            "gameId": "skyrimse",
            "attributes": {"name": "Derived", "collection": {"installMode": {}}},
            "rules": [{"type": "requires", "reference": {"archiveId": "archive-required", "idHint": "Required Mod"}}],
        }
        manifest = _manifest_for_collection(
            state, single_rule_collection, None, self.logger,
            profile_override={"id": "profile-1", "name": "Derived"},
        )
        exported_mod = manifest["mods"][0]
        spec = exported_mod["extensions"]["vortex"]["installSpec"]
        self.assertIn("installerChoices", spec)
        self.assertIn("fileList", spec)
        self.assertIn("patches", spec)


if __name__ == "__main__":
    unittest.main()
