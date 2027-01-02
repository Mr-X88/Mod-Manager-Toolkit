"""Regression tests for Vortex Collection before/after rule round-trips."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import logging
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge import backup_manager, collection_transfer, vortex_direct
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
from mo2_vortex_bridge.worker_runtime import OperationCancelled


class VortexNativeReferenceTests(unittest.TestCase):
    def test_make_mod_reference_matches_vortex_portable_shape(self):
        reference = collection_transfer._vortex_make_mod_reference({
            "name": "Ignored fallback name",
            "fileName": "Open Animations-116829-1-12-1.7z",
            "fileMD5": "a" * 32,
            "logicalFileName": "Open Animations.7z",
            "version": "1.12.1-Nex",
            "modId": 116829,
            "gameId": "skyrimse",
            "description": "must not be copied",
        })
        self.assertEqual(reference, {
            "fileExpression": "Open Animations-116829-1-12-1",
            "fileMD5": "a" * 32,
            "versionMatch": "1.12.1-Nex",
            "logicalFileName": "Open Animations.7z",
        })

    def test_make_mod_reference_uses_vortex_semver_coercion_and_name_fallback(self):
        self.assertEqual(collection_transfer._vortex_coerce_to_semver("1.5"), "1.5.0")
        self.assertEqual(collection_transfer._vortex_coerce_to_semver("v2.3"), "2.3.0")
        self.assertEqual(
            collection_transfer._vortex_make_mod_reference({"name": "External Tool"}),
            {"fileExpression": "External Tool"},
        )


class CollectionOrderRuleImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("test.collection.order-rules")
        self.temp = tempfile.TemporaryDirectory(prefix="mvtb-collection-order-test-")
        self.addCleanup(self.temp.cleanup)
        self.root_dir = Path(self.temp.name)
        self.user_data = self.root_dir / "Vortex Data" / "Instance2"
        (self.user_data / "state.v2").mkdir(parents=True)
        self.staging = self.root_dir / "staging"
        self.bundle_path = self.root_dir / "rules.mvtb"

        self.manifest = _manifest_base("skyrimse", "skyrimse", "mo2", "Test Profile", "test")
        self.manifest["mods"] = [
            {
                "id": "manifest-a", "name": "Mod A",
                "archive": {"fileName": "A.7z", "format": "7z"},
                "identifiers": {"nexusModId": 1, "nexusFileId": 11, "other": {}},
                "version": "1.0",
                "extensions": {"vortex": {
                    "vortexModKey": "source-a",
                    "modRules": [{"type": "before", "reference": {
                        "id": "source-b", "idHint": "source-b", "archiveId": "old-b",
                    }}],
                }},
            },
            {
                "id": "manifest-b", "name": "Mod B",
                "archive": {"fileName": "B.7z", "format": "7z"},
                "identifiers": {"nexusModId": 2, "nexusFileId": 22, "other": {}},
                "version": "2.0",
                "extensions": {"vortex": {"vortexModKey": "source-b", "modRules": []}},
            },
        ]
        self.manifest["profiles"] = [{
            "id": "test-profile", "name": "Test Profile", "manager": "mo2",
            "gameDomain": "skyrimse",
            "mods": [
                {"modRef": "manifest-a", "enabled": True, "priority": 10},
                {"modRef": "manifest-b", "enabled": True, "priority": 20},
            ],
            "extensions": {"vortexCollection": {"origin": "vortex-profile", "rules": []}},
        }]
        self.manifest["extensions"] = {"vortexCollection": {"origin": "vortex-profile", "rules": []}}
        create_bundle(self.bundle_path, self.manifest, text_format=True)

        self.state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "target-a": {
                        "id": "target-a", "archiveId": "arc-a", "attributes": {"archiveId": "arc-a"}, "rules": [],
                    },
                    "target-b": {
                        "id": "target-b", "archiveId": "arc-b", "attributes": {"archiveId": "arc-b"},
                        "rules": [{"type": "after", "reference": {
                            "id": "target-a", "idHint": "target-a", "archiveId": "arc-a",
                        }}],
                    },
                }},
                "downloads": {"files": {
                    "arc-a": {"localPath": "C:/Downloads/A.7z", "fileMD5": "a" * 32,
                              "game": ["skyrimse"], "modInfo": {"source": "nexus", "meta": {
                                  "fileName": "A.7z", "logicalFileName": "A.7z", "details": {"modId": 1, "fileId": 11},
                              }}},
                    "arc-b": {"localPath": "C:/Downloads/B.7z", "fileMD5": "b" * 32,
                              "game": ["skyrimse"], "modInfo": {"source": "nexus", "meta": {
                                  "fileName": "B.7z", "logicalFileName": "B.7z", "details": {"modId": 2, "fileId": 22},
                              }}},
                }},
                "profiles": {"profile-1": {"id": "profile-1", "modState": {}}},
            },
            "settings": {},
        }
        self.current_state = deepcopy(self.state)

    def _run_import(self, matching_rows=None, selection=None, **extra_kwargs):
        def load_state(*_args, **_kwargs):
            return deepcopy(self.current_state)

        def merge_patch(target, source):
            for key, value in source.items():
                if isinstance(value, dict) and isinstance(target.get(key), dict):
                    merge_patch(target[key], value)
                else:
                    target[key] = deepcopy(value)

        def write_patch(_root, patch, *_args, **_kwargs):
            merge_patch(self.current_state, patch)
            return 2

        def write_cleanup(_root, patch, delete_prefixes, *_args, **_kwargs):
            for prefix in delete_prefixes:
                parts = str(prefix).split("###")
                parent = self.current_state
                for part in parts[:-1]:
                    if not isinstance(parent, dict) or part not in parent:
                        parent = None
                        break
                    parent = parent[part]
                if isinstance(parent, dict):
                    parent.pop(parts[-1], None)
            merge_patch(self.current_state, patch)
            return len(delete_prefixes) + 2

        with (
            patch.object(collection_transfer, "resolve_vortex_user_data_folder", lambda _path: self.user_data),
            patch.object(collection_transfer, "load_vortex_leveldb_state", load_state),
            patch.object(collection_transfer, "write_vortex_leveldb_patch", write_patch),
            patch.object(collection_transfer, "write_vortex_leveldb_cleanup", write_cleanup),
            patch.object(vortex_direct, "ensure_mod_managers_closed", lambda **_kwargs: None),
            patch.object(vortex_direct, "_find_game_profiles", lambda _state, _game: {"profile-1": {}}),
            patch.object(vortex_direct, "_resolve_vortex_game_id", lambda _state, game, _domain: game),
            patch.object(vortex_direct, "_resolve_staging_folder", lambda _state, _root, _game: self.staging),
            patch.object(backup_manager, "create_manager_backup", lambda *_args, **_kwargs: None),
        ):
            return collection_transfer.create_vortex_collection_from_bundle(
                self.bundle_path, self.user_data, "skyrimse", "profile-1", "Imported Test Collection",
                self.logger, create_backup=False, matching_rows=matching_rows, selection=selection,
                **extra_kwargs,
            )


    def test_profile_scoped_collection_rules_do_not_change_global_mod_rules(self):
        before_a = deepcopy(self.current_state["persistent"]["mods"]["skyrimse"]["target-a"].get("rules", []))
        before_b = deepcopy(self.current_state["persistent"]["mods"]["skyrimse"]["target-b"].get("rules", []))

        result = self._run_import(profile_scoped_rule_storage=True)

        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_id = result["collectionId"]
        collection = mods[collection_id]
        profile_feature = self.current_state["persistent"]["profiles"]["profile-1"]["features"]["mmtProfileRelationships"]
        assert mods["target-a"].get("rules", []) == before_a
        assert mods["target-b"].get("rules", []) == before_b
        assert collection["attributes"]["collection"].get("modRules", []) == []
        assert profile_feature["collections"][collection_id]["rules"]
        assert result["globalModRulesModified"] == 0
        assert result["profileScopedOrderRulesStored"] >= 1
        assert result["loadOrderRulesDeferredToProfile"] >= 1
        assert result["profileOrderEnforcementStatus"] == "stored_only_stock_sorter_unsupported"
        assert result["nativeProfileSorterSupported"] is False
        assert result["nativeProfileSorterEnforced"] is False
        assert "NOT enforced" in result["profileOrderEnforcementWarning"]
        assert result["profileOrderEnforcementUpstreamIssue"].endswith("/issues/25208")
        completion = CollectionTransferPanel._format_result(result)
        assert "stored_only_stock_sorter_unsupported" in completion
        assert "NOT enforced" in completion
        assert "/issues/25208" in completion

    def test_missing_hash_of_a_download_is_calculated(self):
        """Vortex leaves it empty if it is closed while it still reads a large file."""
        folder = self.user_data / "downloads" / "skyrimse"
        folder.mkdir(parents=True)
        (folder / "A.7z").write_bytes(b"large archive")
        md5 = hashlib.md5(b"large archive").hexdigest()
        persistent = self.current_state["persistent"]
        persistent["mods"]["skyrimse"] = {}
        files = persistent["downloads"]["files"]
        files["arc-a"] = {"localPath": "A.7z", "game": ["skyrimse"], "state": "finished", "size": 13}
        files["arc-b"].update(state="finished", localPath="B.7z")
        self.manifest["mods"][0].update(identifiers={"other": {}})
        create_bundle(self.bundle_path, self.manifest, text_format=True)

        result = self._run_import(matching_rows=[["archive_filename"]])

        rules = persistent["mods"]["skyrimse"][result["collectionId"]]["rules"]
        reference = next(rule["reference"] for rule in rules if rule["reference"].get("archiveId") == "arc-a")
        self.assertEqual(reference["fileMD5"], md5)
        self.assertNotIn("repo", reference)
        self.assertEqual(files["arc-a"]["fileMD5"], md5)
        self.assertEqual(files["arc-a"]["size"], 13)
        self.assertEqual(files["arc-b"]["fileMD5"], "b" * 32)

    def test_profile_scoped_uninstalled_endpoints_keep_portable_refs_for_all_native_rule_types(self):
        rule_types = ("before", "after", "conflicts", "requires", "recommends", "provides")
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [
            {
                "type": rule_type,
                "reference": {
                    "id": "source-b", "idHint": "source-b", "archiveId": "old-b",
                },
            }
            for rule_type in rule_types
        ]
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        # Neither the source owner nor its target exists in the destination
        # installation or download catalog. Both remain portable Collection rows.
        self.current_state["persistent"]["mods"]["skyrimse"] = {}
        self.current_state["persistent"]["downloads"]["files"] = {}

        result = self._run_import(
            profile_scoped_rule_storage=True,
            selection={"requires_recommends": True},
        )

        collection_id = result["collectionId"]
        profile_feature = self.current_state["persistent"]["profiles"]["profile-1"]["features"]["mmtProfileRelationships"]
        collection_feature = profile_feature["collections"][collection_id]
        relationships = collection_feature["rules"]
        self.assertEqual(collection_feature["schemaVersion"], 2)
        self.assertEqual(profile_feature["schemaVersion"], 2)
        self.assertEqual({item["type"] for item in relationships}, set(rule_types))
        self.assertTrue(all(item["sourceModRef"] == "manifest-a" for item in relationships))
        self.assertTrue(all(item["targetModRef"] == "manifest-b" for item in relationships))
        self.assertTrue(all(item["portableSourceReference"]["fileExpression"] == "A" for item in relationships))
        self.assertTrue(all(item["portableTargetReference"]["fileExpression"] == "B" for item in relationships))
        self.assertTrue(all("id" not in item["portableTargetReference"] for item in relationships))
        self.assertEqual(result["globalModRulesModified"], 0)
        self.assertEqual(result["profileScopedRulesStored"], len(rule_types))
        self.assertEqual(result["nativeModRulesUnresolved"], [])

        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_record = mods[collection_id]
        self.assertEqual(collection_record["attributes"]["collection"].get("modRules", []), [])
        self.assertEqual(
            {key: value.get("rules", []) for key, value in mods.items() if key != collection_id},
            {},
        )

    def test_native_collection_rules_for_uninstalled_members_use_profile_scoped_portable_endpoints(self):
        rule_types = ("before", "after", "conflicts", "requires", "recommends", "provides")
        native_mods = [
            {
                "name": "Mod A", "version": "1.0", "optional": False, "domainName": "skyrimse",
                "source": {"type": "nexus", "updatePolicy": "exact", "modId": 1, "fileId": 11,
                           "fileExpression": "A", "fileSize": 100},
                "details": {"type": "mod"},
            },
            {
                "name": "Mod B", "version": "2.0", "optional": False, "domainName": "skyrimse",
                "source": {"type": "nexus", "updatePolicy": "exact", "modId": 2, "fileId": 22,
                           "fileExpression": "B", "fileSize": 200},
                "details": {"type": "mod"},
            },
        ]
        self.manifest["extensions"]["vortexCollection"] = {
            "origin": "vortex-native-collection",
            "rules": [],
            "nativeCollection": {"info": {"name": "Portable rules"}, "mods": native_mods},
            "nativeModMap": [
                {"nativeIndex": 0, "modRef": "manifest-a"},
                {"nativeIndex": 1, "modRef": "manifest-b"},
            ],
            "nativeModRules": [
                {
                    "type": rule_type,
                    "source": {"modId": str(native_mods[0]["source"]["modId"]),
                               "fileId": str(native_mods[0]["source"]["fileId"])},
                    "reference": {"modId": str(native_mods[1]["source"]["modId"]),
                                  "fileId": str(native_mods[1]["source"]["fileId"])},
                }
                for rule_type in rule_types
            ],
        }
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self.current_state["persistent"]["mods"]["skyrimse"] = {}
        self.current_state["persistent"]["downloads"]["files"] = {}

        result = self._run_import(
            profile_scoped_rule_storage=True,
            selection={"requires_recommends": True},
        )

        collection_id = result["collectionId"]
        feature = self.current_state["persistent"]["profiles"]["profile-1"]["features"]["mmtProfileRelationships"]
        relationships = feature["collections"][collection_id]["rules"]
        self.assertEqual({item["type"] for item in relationships}, set(rule_types))
        self.assertTrue(all(item["sourceModRef"] == "manifest-a" for item in relationships))
        self.assertTrue(all(item["targetModRef"] == "manifest-b" for item in relationships))
        self.assertTrue(all(item["portableSourceReference"]["fileExpression"] == "A" for item in relationships))
        self.assertTrue(all(item["portableTargetReference"]["fileExpression"] == "B" for item in relationships))
        self.assertEqual(result["profileScopedRulesStored"], len(rule_types))
        self.assertEqual(result["globalModRulesModified"], 0)
        collection_record = self.current_state["persistent"]["mods"]["skyrimse"][collection_id]
        self.assertEqual(collection_record["attributes"]["collection"].get("modRules", []), [])

    def test_native_collection_ambiguous_uninstalled_target_is_not_externalized(self):
        native_mods = [
            {"name": "Mod A", "version": "1.0", "domainName": "skyrimse",
             "source": {"type": "nexus", "modId": 1, "fileId": 11, "fileExpression": "A"},
             "details": {"type": "mod"}},
            {"name": "Mod B", "version": "2.0", "domainName": "skyrimse",
             "source": {"type": "nexus", "modId": 2, "fileId": 22, "fileExpression": "B"},
             "details": {"type": "mod"}},
            {"name": "Mod C", "version": "3.0", "domainName": "skyrimse",
             "source": {"type": "nexus", "modId": 2, "fileId": 22, "fileExpression": "B"},
             "details": {"type": "mod"}},
        ]
        third_mod = deepcopy(self.manifest["mods"][1])
        third_mod.update({"id": "manifest-c", "name": "Mod C", "version": "3.0"})
        third_mod["identifiers"] = {"nexusModId": 2, "nexusFileId": 22, "other": {}}
        third_mod["archive"] = {"fileName": "B.7z", "format": "7z"}
        self.manifest["mods"].append(third_mod)
        self.manifest["profiles"][0]["mods"].append({
            "modRef": "manifest-c", "enabled": True, "priority": 30,
        })
        self.manifest["extensions"]["vortexCollection"] = {
            "origin": "vortex-native-collection",
            "rules": [],
            "nativeCollection": {"info": {"name": "Ambiguous portable rules"}, "mods": native_mods},
            "nativeModMap": [
                {"nativeIndex": 0, "modRef": "manifest-a"},
                {"nativeIndex": 1, "modRef": "manifest-b"},
                {"nativeIndex": 2, "modRef": "manifest-c"},
            ],
            "nativeModRules": [{
                "type": "before",
                "source": {"modId": "1", "fileId": "11"},
                "reference": {"modId": "2", "fileId": "22", "fileExpression": "B"},
            }],
        }
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self.current_state["persistent"]["mods"]["skyrimse"] = {}
        self.current_state["persistent"]["downloads"]["files"] = {}

        result = self._run_import(profile_scoped_rule_storage=True)

        self.assertEqual(result["profileScopedRulesStored"], 0)
        self.assertEqual(result["nativeModRulesExternalEndpointSkipped"], 0)
        self.assertTrue(any("ambiguous Collection target endpoint" in item
                            for item in result["nativeModRulesUnresolved"]))
        feature = self.current_state["persistent"]["profiles"]["profile-1"]["features"]["mmtProfileRelationships"]
        self.assertEqual(feature["collections"][result["collectionId"]]["rules"], [])
        self.assertEqual(result["globalModRulesModified"], 0)

    def test_profile_scoped_external_uninstalled_endpoint_keeps_portable_descriptor(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "after",
            "reference": {
                "id": "stale-external-key",
                "mvtbTargetProfileMember": False,
                "mvtbTargetDescriptor": {
                    "name": "External Tool",
                    "version": "1.5",
                    "archive": {"fileName": "External-Tool-999-1-5.7z"},
                    "identifiers": {"nexusModId": 999, "nexusFileId": 555},
                },
            },
        }]
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self.current_state["persistent"]["mods"]["skyrimse"] = {}
        self.current_state["persistent"]["downloads"]["files"] = {}

        result = self._run_import(profile_scoped_rule_storage=True)

        collection_id = result["collectionId"]
        feature = self.current_state["persistent"]["profiles"]["profile-1"]["features"]["mmtProfileRelationships"]
        rule = feature["collections"][collection_id]["rules"][0]
        self.assertEqual(rule["sourceModRef"], "manifest-a")
        self.assertIsNone(rule.get("targetModRef"))
        self.assertEqual(rule["portableTargetReference"]["fileExpression"], "External-Tool-999-1-5")
        self.assertEqual(rule["portableTargetReference"]["versionMatch"], "1.5.0")
        self.assertEqual(result["profileScopedRulesStored"], 1)
        self.assertEqual(result["nativeModRulesUnresolved"], [])
        self.assertEqual(result["globalModRulesModified"], 0)

    def test_ambiguous_profile_rule_endpoint_is_not_downgraded_to_external(self):
        third_mod = deepcopy(self.manifest["mods"][1])
        third_mod.update({
            "id": "manifest-c", "name": "Mod C", "version": "3.0",
            "archive": {"fileName": "C.7z", "format": "7z"},
            "identifiers": {"nexusModId": 3, "nexusFileId": 33, "other": {}},
        })
        third_mod["extensions"]["vortex"]["vortexModKey"] = "source-b"
        self.manifest["mods"].append(third_mod)
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "before",
            "reference": {
                "id": "source-b", "idHint": "source-b",
                "fileExpression": "B", "versionMatch": "2.0.0",
            },
        }]
        self.manifest["profiles"][0]["mods"].append({
            "modRef": "manifest-c", "enabled": True, "priority": 30,
        })
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self.current_state["persistent"]["mods"]["skyrimse"] = {}
        self.current_state["persistent"]["downloads"]["files"] = {}

        result = self._run_import(profile_scoped_rule_storage=True)

        self.assertEqual(result["profileScopedRulesStored"], 0)
        self.assertEqual(result["nativeModRulesExternalEndpointSkipped"], 0)
        self.assertTrue(any("ambiguous endpoint mapping" in item for item in result["nativeModRulesUnresolved"]))
        feature = self.current_state["persistent"]["profiles"]["profile-1"]["features"]["mmtProfileRelationships"]
        self.assertEqual(feature["collections"][result["collectionId"]]["rules"], [])
        self.assertEqual(result["globalModRulesModified"], 0)

    def test_same_name_collection_is_refused_without_explicit_overwrite(self):
        old_id = "vortex_collection_existing"
        self.current_state["persistent"]["mods"]["skyrimse"][old_id] = {
            "id": old_id, "type": "collection", "attributes": {"name": "Imported Test Collection"},
            "rules": [],
        }
        with self.assertRaisesRegex(FileExistsError, "Confirm overwrite"):
            self._run_import()
        self.assertIn(old_id, self.current_state["persistent"]["mods"]["skyrimse"])
        self.assertFalse(self.staging.exists())

    def test_confirmed_overwrite_reuses_collection_id_and_preserves_profile_memberships_disabled(self):
        old_id = "vortex_collection_existing"
        self.current_state["persistent"]["mods"]["skyrimse"][old_id] = {
            "id": old_id, "type": "collection", "attributes": {"name": "Imported Test Collection"},
            "rules": [],
        }
        self.current_state["persistent"]["profiles"]["profile-1"]["modState"][old_id] = {
            "enabled": True,
        }
        self.current_state["persistent"]["profiles"]["profile-2"] = {
            "id": "profile-2", "modState": {old_id: {"enabled": True}},
        }
        old_staging = self.staging / old_id
        old_payload = old_staging / "bundled" / "old-mod"
        old_payload.mkdir(parents=True)
        (old_payload / "old.txt").write_text("old collection", encoding="utf-8")

        result = self._run_import(overwrite_existing_collection=True)

        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        self.assertIn(old_id, mods)
        self.assertTrue(result["overwritten"])
        self.assertEqual(result["overwrittenCollectionId"], old_id)
        self.assertEqual(result["collectionId"], old_id)
        self.assertEqual(mods[old_id]["attributes"]["associatedProfile"], "profile-1")
        self.assertTrue((old_staging / "collection.json").is_file())
        self.assertFalse((old_staging / "bundled" / "old-mod" / "old.txt").exists())
        for profile_id in ("profile-1", "profile-2"):
            profile_state = self.current_state["persistent"]["profiles"][profile_id]["modState"]
            self.assertIn(old_id, profile_state)
            self.assertIs(profile_state[old_id]["enabled"], False)

    def test_find_vortex_collection_by_name_is_case_insensitive_and_rejects_ambiguous_duplicates(self):
        first_id = "vortex_collection_one"
        second_id = "vortex_collection_two"
        state = {"persistent": {"mods": {"skyrimse": {
            first_id: {"id": first_id, "type": "collection", "attributes": {"name": "9 SE 1.7.104"}},
        }}}}
        match = collection_transfer.find_vortex_collection_by_name(state, "skyrimse", "9 se 1.7.104")
        self.assertEqual(match[0], first_id)
        state["persistent"]["mods"]["skyrimse"][second_id] = {
            "id": second_id, "type": "collection", "attributes": {"name": "9 SE 1.7.104"},
        }
        with self.assertRaisesRegex(collection_transfer.CollectionTransferError, "ambiguous"):
            collection_transfer.find_vortex_collection_by_name(state, "skyrimse", "9 SE 1.7.104")

    def test_imported_collection_starts_disabled_and_links_installed_external_mod_without_archive_id(self):
        # LoversLab/manual Vortex records may have no Nexus identifiers and no
        # persistent.downloads row, but they are installed when the target
        # persistent.mods entry exists. The collection must reference that key.
        source = self.manifest["mods"][0]
        source["name"] = "LoversLab Animations"
        source["version"] = "1.4.2"
        source["archive"] = None
        source["identifiers"] = {"nexusModId": None, "nexusFileId": None, "other": {}}
        source["extensions"]["vortex"].pop("vortexModKey", None)
        target_mods = self.state["persistent"]["mods"]["skyrimse"]
        target_mods["target-a"] = {
            "id": "target-a", "type": "mod", "state": "installed",
            "installationPath": "LoversLab Animations",
            "attributes": {"modName": "LoversLab Animations", "customFileName": "LoversLab Animations", "version": "1.4.2"},
            "rules": [],
        }
        self.current_state = deepcopy(self.state)
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import(matching_rows=[["name", "version"]])
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        rule = next(rule for rule in collection_record["rules"] if rule.get("reference", {}).get("id") == "target-a")
        self.assertEqual(rule["type"], "requires")
        self.assertEqual(rule["reference"]["id"], "target-a")
        self.assertNotIn("archiveId", rule["reference"])
        profile = self.current_state["persistent"]["profiles"]["profile-1"]
        self.assertIs(profile["modState"][collection_record["id"]]["enabled"], False)
        self.assertEqual(collection_record["attributes"]["associatedProfile"], "profile-1")
        self.assertEqual(result["linkedInstalledMods"], 1)
        collection_json = Path(result["stagingPlaceholder"]) / "collection.json"
        self.assertTrue(collection_json.is_file())

    def test_sidecar_external_mod_is_staged_as_native_vortex_bundle_source(self):
        # Without a target Vortex installed record, an attached .mods.zip sidecar
        # becomes Vortex's native bundled/<name> source instead of an unresolved
        # manual source that Vortex later reports as not installed.
        self.current_state["persistent"]["mods"]["skyrimse"].pop("target-b")
        self.current_state["persistent"]["downloads"]["files"].pop("arc-b")
        folder_root = self.root_dir / "verified-sidecar" / "mods"
        source_folder = folder_root / "external-b"
        source_folder.mkdir(parents=True)
        (source_folder / "meshes.bin").write_bytes(b"mod payload")
        self.manifest["mods"][1]["source"] = {"kind": "external", "url": "https://www.loverslab.com/files/file/123-test-mod/"}
        self.manifest["mods"][1]["identifiers"] = {"nexusModId": None, "nexusFileId": None, "other": {}}
        self.manifest["mods"][1]["archive"] = {"fileName": "Test Mod.7z", "format": "7z"}
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import(
            matching_rows=[["name", "version"]],
            mod_files_root=folder_root,
            mod_files_index=[{"id": "manifest-b", "name": "Mod B", "folder": "external-b", "fileCount": 1, "sizeBytes": 11}],
        )
        staging = Path(result["stagingPlaceholder"])
        self.assertTrue((staging / "collection.json").is_file())
        collection_json = json.loads((staging / "collection.json").read_text(encoding="utf-8"))
        bundled_mod = next(mod for mod in collection_json["mods"] if mod["name"] == "Mod B")
        self.assertEqual(bundled_mod["source"]["type"], "bundle")
        expression = bundled_mod["source"]["fileExpression"]
        self.assertTrue((staging / "bundled" / expression / "meshes.bin").is_file())
        collection_record = next(item for item in self.current_state["persistent"]["mods"]["skyrimse"].values()
                                 if item.get("type") == "collection")
        mod_b_rule = next(rule for rule in collection_record["rules"]
                          if rule.get("reference", {}).get("fileExpression") == expression)
        self.assertNotIn("downloadHint", mod_b_rule)
        self.assertEqual(result["bundledMembers"], 1)

    def test_wabbajack_native_collection_uses_archive_members_not_mo2_profile_members(self):
        # Wabbajack keeps the MO2 profile folder records separate from its
        # archive-backed native Collection catalogue. Native Collection
        # creation must emit the latter (2 here), while reusing an exact
        # profile-transfer key only for the uniquely associated archive A.
        archive_records = [
            {
                "id": "wabbajack-archive-0000", "name": "Archive A", "version": "1.0",
                "archive": {"fileName": "A.7z", "format": "7z", "sizeBytes": 100,
                            "hash": "archive-hash-a", "hashAlgorithm": "xxHash64"},
                "identifiers": {"nexusModId": 1, "nexusFileId": 11, "other": {}},
                "source": {"kind": "nexus"},
                "extensions": {"wabbajack": {"archiveIndex": 0}},
            },
            {
                "id": "wabbajack-archive-0001", "name": "Archive B", "version": "2.0",
                "archive": {"fileName": "B.7z", "format": "7z", "sizeBytes": 200,
                            "hash": "archive-hash-b", "hashAlgorithm": "xxHash64"},
                "identifiers": {"nexusModId": 2, "nexusFileId": 22, "other": {}},
                "source": {"kind": "nexus"},
                "extensions": {"wabbajack": {"archiveIndex": 1}},
            },
            {
                "id": "wabbajack-profile-member-0000", "name": "Combined Profile Folder",
                "version": "1.0", "archive": {"fileName": "A.7z", "format": "7z", "sizeBytes": 100},
                "identifiers": {"nexusModId": 1, "nexusFileId": 11,
                               "other": {"wabbajackArchiveRefs": ["wabbajack-archive-0000"]}},
                "extensions": {"wabbajack": {
                    "profileMember": True, "archiveRefs": ["wabbajack-archive-0000"],
                    "archiveIdentityAmbiguous": False,
                }},
            },
        ]
        native_mods = [
            {"name": "Archive A", "version": "1.0", "optional": False,
             "domainName": "skyrimse", "source": {"type": "nexus", "updatePolicy": "exact",
             "modId": 1, "fileId": 11, "fileExpression": "A", "fileSize": 100, "tag": "tag-a"},
             "details": {"type": "mod"}, "phase": 0},
            {"name": "Archive B", "version": "2.0", "optional": False,
             "domainName": "skyrimse", "source": {"type": "nexus", "updatePolicy": "exact",
             "modId": 2, "fileId": 22, "fileExpression": "B", "fileSize": 200, "tag": "tag-b"},
             "details": {"type": "mod"}, "phase": 0},
        ]
        self.manifest["mods"] = archive_records
        self.manifest["profiles"] = [{
            "id": "wabbajack-profile", "name": "Wabbajack source", "manager": "mo2",
            "gameDomain": "skyrimse",
            "mods": [{"modRef": "wabbajack-profile-member-0000", "enabled": True, "priority": 0}],
        }]
        self.manifest["extensions"] = {"vortexCollection": {
            "origin": "wabbajack-modlist",
            "rules": [
                {"type": "requires", "reference": {"id": "archive-hash-a", "idHint": "Archive A"}, "phase": 0},
                {"type": "requires", "reference": {"id": "archive-hash-b", "idHint": "Archive B"}, "phase": 1},
            ],
            "ruleMap": [
                {"ruleIndex": 0, "modRef": "wabbajack-archive-0000"},
                {"ruleIndex": 1, "modRef": "wabbajack-archive-0001"},
            ],
            "nativeCollection": {"info": {"name": "Wabbajack source"}, "mods": native_mods},
            "nativeModMap": [
                {"nativeIndex": 0, "modRef": "wabbajack-archive-0000"},
                {"nativeIndex": 1, "modRef": "wabbajack-archive-0001"},
            ],
            "nativeModRules": [],
        }}
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self.current_state = deepcopy(self.state)

        result = self._run_import(
            pre_resolved_mod_ids={"wabbajack-profile-member-0000": "target-a"},
            matching_rows=[["nexus_mod_id", "file_id"]],
        )

        collection_record = next(
            item for item in self.current_state["persistent"]["mods"]["skyrimse"].values()
            if item.get("type") == "collection"
        )
        self.assertEqual(len(collection_record["rules"]), 2)
        self.assertEqual(
            {str(item.get("reference", {}).get("id")) for item in collection_record["rules"]},
            {"target-a", "target-b"},
        )
        collection_json = json.loads(
            (self.staging / collection_record["id"] / "collection.json").read_text(encoding="utf-8")
        )
        self.assertEqual([item["name"] for item in collection_json["mods"]], ["Archive A", "Archive B"])
        self.assertEqual([item["source"]["fileId"] for item in collection_json["mods"]], [11, 22])
        self.assertEqual(result["nativeCollectionMembersWritten"], 2)
        self.assertEqual(result["nativeCollectionMemberSource"], "wabbajack-archive-map")
        self.assertEqual(result["profileMembersInSource"], 1)
        self.assertEqual(result["requiredRules"], 1)  # no mod of the profile uses archive B
        self.assertEqual(result["recommendedRules"], 1)
        self.assertEqual(result["linkedInstalledMods"], 2)

    def _collection(self):
        return next(item for item in self.current_state["persistent"]["mods"]["skyrimse"].values()
                    if item.get("type") == "collection")

    def _without_mod_b(self, keep_download=False):
        self.current_state["persistent"]["mods"]["skyrimse"].pop("target-b")
        if not keep_download:
            self.current_state["persistent"]["downloads"]["files"].pop("arc-b")
        self.current_state["settings"] = {"downloads": {"path": str(self.root_dir / "downloads")}}
        self.manifest["mods"][1]["source"] = {"kind": "nexus"}
        create_bundle(self.bundle_path, self.manifest, text_format=True)

    def test_vortex_can_download_missing_members(self):
        self._without_mod_b()
        result = self._run_import(matching_rows=[["name", "version"]])

        record = self._collection()
        archive_id = record["archiveId"]
        row = self.current_state["persistent"]["downloads"]["files"][archive_id]
        archive = self.root_dir / "downloads" / "skyrimse" / row["localPath"]
        self.assertIs(record["attributes"]["editable"], False)
        self.assertEqual(result["vortexDownloadableMembers"], 1)
        self.assertEqual((row["game"], row["state"], row["size"]), (["skyrimse"], "finished", archive.stat().st_size))
        self.assertEqual(row["modInfo"]["name"], "Imported Test Collection")
        with zipfile.ZipFile(archive) as package:
            self.assertEqual([item["name"] for item in json.loads(package.read("collection.json"))["mods"]], ["Mod A", "Mod B"])
        rule = next(item for item in record["rules"] if item["reference"].get("description") == "Mod B")
        self.assertEqual(rule["reference"]["gameId"], "skyrimse")
        self.assertEqual(rule["reference"]["repo"]["fileId"], "22")
        self.assertNotIn("type", rule["extra"])  # Vortex does not know a mod type "mod"

        # Importing again replaces the archive.
        self._run_import(matching_rows=[["name", "version"]], overwrite_existing_collection=True)
        second = self._collection()["archiveId"]
        files = self.current_state["persistent"]["downloads"]["files"]
        self.assertNotIn(archive_id, files)
        self.assertEqual([item.name for item in archive.parent.iterdir()], [files[second]["localPath"]])
        self.current_state["persistent"]["mods"]["skyrimse"]["target-b"] = {
            "id": "target-b", "attributes": {"name": "Mod B", "version": "2.0"}, "rules": []}
        self.current_state["persistent"]["mods"]["skyrimse"]["target-a"]["attributes"].update(name="Mod A", version="1.0")
        # A complete Collection is created in the same way, not as an own one in the Workshop.
        result = self._run_import(matching_rows=[["name", "version"]], overwrite_existing_collection=True)
        complete = self._collection()
        files = self.current_state["persistent"]["downloads"]["files"]
        self.assertIs(complete["attributes"]["editable"], False)
        self.assertEqual(set(files), {"arc-a", complete["archiveId"]})
        self.assertEqual(files[complete["archiveId"]]["installed"], {"gameId": "skyrimse", "modId": complete["id"]})
        self.assertEqual([item.name for item in archive.parent.iterdir()], [files[complete["archiveId"]]["localPath"]])
        self.assertEqual(result["vortexDownloadableMembers"], 0)

    def test_cancelled_import_leaves_no_collection_archive(self):
        self._without_mod_b()
        downloads = self.root_dir / "downloads" / "skyrimse"
        created = []

        def cancel_before_the_database(_current, _total, label, _unit):
            if label == "Writing native Vortex Collection metadata":
                created.extend(downloads.iterdir())
                raise OperationCancelled("cancelled")

        with self.assertRaises(OperationCancelled):
            self._run_import(matching_rows=[["name", "version"]], progress_callback=cancel_before_the_database)
        self.assertEqual(len(created), 1)
        self.assertEqual(list(downloads.iterdir()), [])

    def test_collection_with_a_member_without_a_source_is_not_in_the_workshop(self):
        self._without_mod_b()
        self.manifest["mods"][1].update(source={"kind": "manual"}, identifiers={"other": {}})
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self._run_import(matching_rows=[["name", "version"]])
        self.assertIn(self._collection()["archiveId"], self.current_state["persistent"]["downloads"]["files"])
        self.assertIs(self._collection()["attributes"]["editable"], False)

    def test_wabbajack_post_install_staging_overlap_is_profile_scoped_not_global(self):
        # Real target Vortex staging files plus MO2 source priorities establish
        # a Variant-2 edge. It must remain profile-scoped, never ICollection or
        # persistent.mods[].rules data.
        archive_records = [deepcopy(self.manifest["mods"][0]), deepcopy(self.manifest["mods"][1])]
        archive_records[0]["id"] = "wabbajack-archive-a"
        archive_records[1]["id"] = "wabbajack-archive-b"
        archive_records[0]["extensions"]["wabbajack"] = {"archiveIndex": 0}
        archive_records[1]["extensions"]["wabbajack"] = {"archiveIndex": 1}
        profile_records = [
            {
                "id": "wabbajack-profile-member-a", "name": "MO2 Folder A", "version": "1.0",
                "archive": deepcopy(archive_records[0]["archive"]),
                "identifiers": deepcopy(archive_records[0]["identifiers"]),
                "extensions": {"wabbajack": {
                    "profileMember": True, "archiveRefs": ["wabbajack-archive-a"],
                    "archiveIdentityAmbiguous": False,
                }},
            },
            {
                "id": "wabbajack-profile-member-b", "name": "MO2 Folder B", "version": "2.0",
                "archive": deepcopy(archive_records[1]["archive"]),
                "identifiers": deepcopy(archive_records[1]["identifiers"]),
                "extensions": {"wabbajack": {
                    "profileMember": True, "archiveRefs": ["wabbajack-archive-b"],
                    "archiveIdentityAmbiguous": False,
                }},
            },
        ]
        self.manifest["mods"] = archive_records + profile_records
        self.manifest["profiles"] = [{
            "id": "wabbajack-profile", "name": "Wabbajack priority test", "manager": "mo2",
            "gameDomain": "skyrimse",
            "mods": [
                {"modRef": "wabbajack-profile-member-a", "enabled": True, "priority": 0},
                {"modRef": "wabbajack-profile-member-b", "enabled": True, "priority": 1},
            ],
        }]
        native_mods = [
            {"name": "Mod A", "version": "1.0", "optional": False, "domainName": "skyrimse",
             "source": {"type": "nexus", "updatePolicy": "exact", "modId": 1, "fileId": 11,
                        "fileExpression": "A", "fileSize": 100}, "details": {"type": "mod"}},
            {"name": "Mod B", "version": "2.0", "optional": False, "domainName": "skyrimse",
             "source": {"type": "nexus", "updatePolicy": "exact", "modId": 2, "fileId": 22,
                        "fileExpression": "B", "fileSize": 200}, "details": {"type": "mod"}},
        ]
        self.manifest["extensions"] = {"vortexCollection": {
            "origin": "wabbajack-modlist",
            "rules": [
                {"type": "requires", "reference": {"id": "archive-a"}, "phase": 0},
                {"type": "requires", "reference": {"id": "archive-b"}, "phase": 0},
            ],
            "ruleMap": [
                {"ruleIndex": 0, "modRef": "wabbajack-archive-a"},
                {"ruleIndex": 1, "modRef": "wabbajack-archive-b"},
            ],
            "nativeCollection": {"info": {"name": "Wabbajack priority test"}, "mods": native_mods},
            "nativeModMap": [
                {"nativeIndex": 0, "modRef": "wabbajack-archive-a"},
                {"nativeIndex": 1, "modRef": "wabbajack-archive-b"},
            ],
            "nativeModRules": [],
        }}
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self.current_state = deepcopy(self.state)

        original_target_a_rules = deepcopy(self.current_state["persistent"]["mods"]["skyrimse"]["target-a"]["rules"])
        original_target_b_rules = deepcopy(self.current_state["persistent"]["mods"]["skyrimse"]["target-b"]["rules"])
        self.current_state["settings"]["mods"] = {"installPath": {"skyrimse": str(self.staging)}}
        for mod_folder in ("target-a", "target-b"):
            (self.staging / mod_folder / "meshes").mkdir(parents=True, exist_ok=True)
            (self.staging / mod_folder / "meshes" / "shared.nif").write_bytes(b"same relative path")
        self.current_state["persistent"]["mods"]["skyrimse"]["target-a"]["installationPath"] = "target-a"
        self.current_state["persistent"]["mods"]["skyrimse"]["target-b"]["installationPath"] = "target-b"
        result = self._run_import(
            pre_resolved_mod_ids={
                "wabbajack-archive-a": "target-a",
                "wabbajack-archive-b": "target-b",
            },
            matching_rows=[["nexus_mod_id", "file_id"]],
            profile_scoped_rule_storage=True,
        )

        collection_record = next(
            item for item in self.current_state["persistent"]["mods"]["skyrimse"].values()
            if item.get("type") == "collection"
        )
        stored_collection_rules = collection_record["attributes"]["collection"].get("modRules", [])
        self.assertEqual(len(collection_record["rules"]), 2)
        self.assertEqual(stored_collection_rules, [])
        target_a_rules = self.current_state["persistent"]["mods"]["skyrimse"]["target-a"]["rules"]
        target_b_rules = self.current_state["persistent"]["mods"]["skyrimse"]["target-b"]["rules"]
        self.assertEqual(target_a_rules, original_target_a_rules)
        self.assertEqual(target_b_rules, original_target_b_rules)
        self.assertEqual(result["loadOrderRulesSeen"], 1)
        self.assertEqual(result["loadOrderRulesApplied"], 0)
        self.assertEqual(result["loadOrderRulesPreservedInCollection"], 0)
        self.assertEqual(result["profileScopedRulesStored"], 1)
        self.assertEqual(result["profileScopedOrderRulesStored"], 1)
        self.assertEqual(result["wabbajackStagingVariant2"]["status"], "completed")
        self.assertEqual(result["wabbajackStagingVariant2"]["variant2RelationshipsGenerated"], 1)
        profile_feature = self.current_state["persistent"]["profiles"]["profile-1"]["features"]["mmtProfileRelationships"]
        stored_edges = profile_feature["collections"][result["collectionId"]]["rules"]
        self.assertEqual(len(stored_edges), 1)
        self.assertEqual(stored_edges[0]["type"], "after")
        self.assertEqual(stored_edges[0]["sourceModRef"], "wabbajack-archive-b")
        self.assertEqual(stored_edges[0]["targetModRef"], "wabbajack-archive-a")
        self.assertEqual(stored_edges[0]["variant"], 2)
        self.assertEqual(stored_edges[0]["evidence"]["sharedPathCount"], 1)

        collection_json = json.loads(
            (self.staging / result["stagingPlaceholder"] / "collection.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(collection_json["mods"]), 2)
        self.assertEqual(collection_json.get("modRules", []), [])
        self.assertEqual(len({mod["source"]["tag"] for mod in collection_json["mods"]}), 2)

    def test_wabbajack_uninstalled_members_remain_visible_with_unique_vortex_row_keys(self):
        # Portable members must remain visible in Vortex's Collection editor even
        # when neither an installed mod nor a local archive exists on the target.
        archive_records = [deepcopy(self.manifest["mods"][0]), deepcopy(self.manifest["mods"][1])]
        archive_records[0]["id"] = "wabbajack-archive-a"
        archive_records[1]["id"] = "wabbajack-archive-b"
        archive_records[0]["extensions"]["wabbajack"] = {"archiveIndex": 0}
        archive_records[1]["extensions"]["wabbajack"] = {"archiveIndex": 1}
        profile_records = [
            {
                "id": "wabbajack-profile-member-a", "name": "MO2 Folder A", "version": "1.0",
                "archive": deepcopy(archive_records[0]["archive"]),
                "identifiers": deepcopy(archive_records[0]["identifiers"]),
                "extensions": {"wabbajack": {
                    "profileMember": True, "archiveRefs": ["wabbajack-archive-a"],
                    "archiveIdentityAmbiguous": False,
                }},
            },
            {
                "id": "wabbajack-profile-member-b", "name": "MO2 Folder B", "version": "2.0",
                "archive": deepcopy(archive_records[1]["archive"]),
                "identifiers": deepcopy(archive_records[1]["identifiers"]),
                "extensions": {"wabbajack": {
                    "profileMember": True, "archiveRefs": ["wabbajack-archive-b"],
                    "archiveIdentityAmbiguous": False,
                }},
            },
        ]
        self.manifest["mods"] = archive_records + profile_records
        self.manifest["profiles"] = [{
            "id": "wabbajack-profile", "name": "Wabbajack priority test", "manager": "mo2",
            "gameDomain": "skyrimse",
            "mods": [
                {"modRef": "wabbajack-profile-member-a", "enabled": True, "priority": 0},
                {"modRef": "wabbajack-profile-member-b", "enabled": True, "priority": 1},
            ],
        }]
        native_mods = [
            {"name": "Mod A", "version": "1.0", "optional": False, "domainName": "skyrimse",
             "source": {"type": "nexus", "updatePolicy": "exact", "modId": 1, "fileId": 11,
                        "fileExpression": "A", "fileSize": 100}, "details": {"type": "mod"}},
            {"name": "Mod B", "version": "2.0", "optional": False, "domainName": "skyrimse",
             "source": {"type": "nexus", "updatePolicy": "exact", "modId": 2, "fileId": 22,
                        "fileExpression": "B", "fileSize": 200}, "details": {"type": "mod"}},
        ]
        self.manifest["extensions"] = {"vortexCollection": {
            "origin": "wabbajack-modlist",
            "rules": [
                {"type": "requires", "reference": {"id": "archive-a"}, "phase": 0},
                {"type": "requires", "reference": {"id": "archive-b"}, "phase": 0},
            ],
            "ruleMap": [
                {"ruleIndex": 0, "modRef": "wabbajack-archive-a"},
                {"ruleIndex": 1, "modRef": "wabbajack-archive-b"},
            ],
            "nativeCollection": {"info": {"name": "Wabbajack priority test"}, "mods": native_mods},
            "nativeModMap": [
                {"nativeIndex": 0, "modRef": "wabbajack-archive-a"},
                {"nativeIndex": 1, "modRef": "wabbajack-archive-b"},
            ],
            "nativeModRules": [],
        }}
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        # None of the collection members is installed and neither archive has
        # been downloaded. They must nevertheless remain visible as portable rows.
        self.current_state["persistent"]["mods"]["skyrimse"] = {}
        self.current_state["persistent"]["downloads"]["files"] = {}

        result = self._run_import(matching_rows=[["nexus_mod_id", "file_id"]])

        collection_record = next(
            item for item in self.current_state["persistent"]["mods"]["skyrimse"].values()
            if item.get("type") == "collection"
        )
        membership_rules = collection_record["rules"]
        row_keys = [
            str(rule.get("reference", {}).get("id") or rule.get("reference", {}).get("idHint") or "")
            for rule in membership_rules
        ]
        self.assertEqual(len(membership_rules), 2)
        self.assertEqual(len(set(row_keys)), 2)
        self.assertTrue(all(rule["reference"].get("idHint") for rule in membership_rules))
        self.assertEqual(
            {rule["reference"]["repo"]["modId"] for rule in membership_rules},
            {"1", "2"},
        )
        self.assertEqual(result["wabbajackMembershipRowsVerified"], 2)
        self.assertEqual(result["loadOrderRulesPreservedInCollection"], 0)
        self.assertEqual(result["wabbajackOrderMapping"]["nativeModRulesGenerated"], 0)

    def test_collection_import_uses_profile_transfer_mod_matching_rows(self):
        # The source has a MO2 category prefix and an archive filename that
        # differs from the target-local filename. Exact filename-only matching
        # must not block a verified Mod ID + File ID match from Profile Transfer.
        self.manifest["mods"][0]["name"] = "(Body) Source display name for Mod A"
        self.manifest["mods"][0]["archive"]["fileName"] = "Source-A-archive.7z"
        self.manifest["mods"][1]["name"] = "(Code) Source display name for Mod B"
        self.manifest["mods"][1]["archive"]["fileName"] = "Source-B-archive.7z"
        create_bundle(self.bundle_path, self.manifest, text_format=True)

        target_mods = self.state["persistent"]["mods"]["skyrimse"]
        target_mods["target-a"]["attributes"] = {"modName": "Actual target A", "modId": 1, "fileId": 11}
        target_mods["target-b"]["attributes"] = {"modName": "Actual target B", "modId": 2, "fileId": 22}
        self.current_state = deepcopy(self.state)
        result = self._run_import(matching_rows=[["nexus_mod_id", "file_id"]])

        self.assertEqual(result["matchedDownloads"], 2)
        self.assertEqual(result["modMatchingResolved"], 2)
        self.assertEqual(result["modMatchingRows"], [["nexus_mod_id", "file_id"]])
        self.assertEqual(
            {item["resolvedArchiveId"] for item in result["modMatchingDiagnostics"]},
            {"arc-a", "arc-b"},
        )

    def test_collection_links_exact_profile_transfer_mod_ids_for_new_and_existing_mods(self):
        # The .mods.zip import phase registers/reuses each mod first. Native
        # Collection creation must use those exact installed keys and must not
        # run a second, potentially different matching pass.
        result = self._run_import(
            pre_resolved_mod_ids={"manifest-a": "target-a", "manifest-b": "target-b"},
            matching_rows=[["name", "version"]],
        )
        collection_record = next(
            item for item in self.current_state["persistent"]["mods"]["skyrimse"].values()
            if item.get("type") == "collection"
        )
        linked_ids = {
            str(item.get("reference", {}).get("id"))
            for item in collection_record.get("rules", [])
            if isinstance(item, dict)
        }
        self.assertEqual(linked_ids, {"target-a", "target-b"})
        self.assertEqual(result["linkedInstalledMods"], 2)
        self.assertEqual(
            {item.get("resolution") for item in result["modMatchingDiagnostics"]},
            {"profile_transfer_imported_or_reused_mod_mapping"},
        )
        self.assertEqual(result["bundledMembers"], 0)

    def test_installed_member_without_a_page_gets_no_manual_install_instruction(self):
        for installed in (True, False):
            with self.subTest(installed=installed):
                self.current_state = deepcopy(self.state)
                for mod in self.manifest["mods"]:
                    mod["identifiers"] = {"nexusModId": None, "nexusFileId": None, "other": {}}
                    mod["source"] = {"kind": "unknown"}
                create_bundle(self.bundle_path, self.manifest, text_format=True)
                if not installed:
                    self.current_state["persistent"]["mods"]["skyrimse"] = {}
                    self.current_state["persistent"]["downloads"]["files"] = {}
                result = self._run_import(**({
                    "pre_resolved_mod_ids": {"manifest-a": "target-a", "manifest-b": "target-b"},
                } if installed else {}))
                record = self.current_state["persistent"]["mods"]["skyrimse"][result["collectionId"]]
                document = json.loads((self.staging / result["collectionId"] / "collection.json").read_text(encoding="utf-8"))
                shown = [bool((rule.get("extra") or {}).get("instructions")) for rule in record["rules"]]
                written = [bool(mod["source"].get("instructions")) for mod in document["mods"]]
                self.assertEqual({mod["source"]["type"] for mod in document["mods"]}, {"manual"})
                self.assertEqual((shown, written), ([not installed] * 2, [not installed] * 2))

    def test_collection_refuses_to_create_when_profile_transfer_mod_mapping_is_incomplete(self):
        with self.assertRaisesRegex(collection_transfer.CollectionTransferError, "Profile Transfer did not produce a verified installed Vortex mod ID"):
            self._run_import(
                pre_resolved_mod_ids={"manifest-a": "target-a"},
                matching_rows=[["name", "version"]],
            )
        self.assertFalse(any(
            item.get("type") == "collection"
            for item in self.current_state["persistent"]["mods"]["skyrimse"].values()
        ))

    def test_collection_import_keeps_download_only_candidate_from_shared_matcher(self):
        # A registered download without a persistent.mods row is a valid
        # Collection member, exactly as in Profile Transfer's matcher catalog.
        self.current_state["persistent"]["mods"]["skyrimse"].pop("target-b")
        self.manifest["mods"][1]["extensions"]["vortex"]["vortexModKey"] = None
        self.current_state["persistent"]["downloads"]["files"]["arc-b"].pop("installed", None)
        result = self._run_import(matching_rows=[["archive_filename"]])
        self.assertEqual(result["matchedDownloads"], 2)
        self.assertTrue(any(
            item.get("resolvedTargetType") == "download_only"
            for item in result["modMatchingDiagnostics"]
        ))


    def test_collection_matching_does_not_use_preserved_vortex_key_when_identifiers_are_unselected(self):
        self.manifest["mods"][0]["archive"] = None
        self.manifest["mods"][0]["identifiers"] = {"nexusModId": None, "nexusFileId": None, "other": {}}
        self.manifest["mods"][0]["extensions"]["vortex"]["vortexModKey"] = "target-a"
        self.manifest["mods"][1]["archive"] = None
        self.manifest["mods"][1]["identifiers"] = {"nexusModId": None, "nexusFileId": None, "other": {}}
        self.manifest["mods"][1]["extensions"]["vortex"]["vortexModKey"] = "target-b"
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        selection = {"archive": True, "identifiers": False}
        result = self._run_import(matching_rows=[["vortex_mod_id"]], selection=selection)
        self.assertEqual(result["modMatchingResolved"], 0)
        self.assertEqual(result["matchedDownloads"], 0)
        self.assertEqual(result["portableOnlyMembers"], 2)
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        self.assertEqual(len(collection_record["rules"]), 2)
        self.assertTrue(all(item.get("downloadHint", {}).get("mode") == "manual"
                            for item in collection_record["rules"]))
        self.assertTrue(all("archiveId" not in item.get("reference", {})
                            for item in collection_record["rules"]))

    def test_collection_import_does_not_require_ids_or_a_registered_target_download(self):
        for record in self.manifest["mods"]:
            record["archive"] = None
            record["identifiers"] = {"nexusModId": None, "nexusFileId": None, "other": {}}
        self.current_state["persistent"]["mods"]["skyrimse"] = {}
        self.current_state["persistent"]["downloads"]["files"] = {}
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import(matching_rows=[["archive_filename"]])
        self.assertEqual(result["matchedDownloads"], 0)
        self.assertEqual(result["portableOnlyMembers"], 2)
        collection_record = next(item for item in self.current_state["persistent"]["mods"]["skyrimse"].values()
                                 if item.get("type") == "collection")
        self.assertEqual(len(collection_record["rules"]), 2)
        for rule in collection_record["rules"]:
            self.assertEqual(rule["type"], "requires")
            self.assertTrue(rule.get("reference", {}).get("fileExpression"))
            self.assertEqual(rule.get("downloadHint", {}).get("mode"), "manual")

    def test_collection_rule_descriptor_fallback_uses_profile_transfer_matching_rows(self):
        # The source Vortex pointer is stale, and the descriptor contains only
        # the configured Name + Version fields. Profile Transfer resolves this
        # through its shared source matcher before following the central map.
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "before", "reference": {
                "id": "stale-source-b", "idHint": "stale-source-b",
                "mvtbTargetProfileMember": True,
                "mvtbTargetDescriptor": {
                    "modName": "Mod B", "customFileName": "Mod B", "version": "2.0",
                    "archive": {"fileName": "B.7z", "format": "7z"},
                    "identifiers": {},
                },
            },
        }]
        target_mods = self.state["persistent"]["mods"]["skyrimse"]
        target_mods["target-a"]["attributes"] = {"modName": "Mod A", "version": "1.0"}
        target_mods["target-b"]["attributes"] = {"modName": "Mod B", "version": "2.0"}
        self.current_state = deepcopy(self.state)
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import(matching_rows=[["name", "version"]])
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        self.assertEqual(result["loadOrderRulesApplied"], 1)
        self.assertEqual(mods["target-a"]["rules"][0]["reference"]["id"], "target-b")

    def test_collection_rules_outside_collection_membership_are_not_reported_unresolved(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "before", "reference": {
                "id": "external-source-mod", "mvtbTargetProfileMember": False,
            },
        }]
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import()
        self.assertEqual(result["loadOrderRulesApplied"], 0)
        self.assertEqual(result["nativeModRulesUnresolved"], [])
        self.assertEqual(result["nativeModRulesExternalEndpointSkipped"], 1)


    def test_external_saved_descriptor_becomes_vortex_portable_collection_rule(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "before",
            "reference": {
                "id": "stale-local-external-key",
                "idHint": "stale-local-external-key",
                "archiveId": "old-external-download",
                "mvtbTargetProfileMember": False,
                "mvtbTargetDescriptor": {
                    "customFileName": "External Mod",
                    "modName": "External Mod",
                    "version": "1.5",
                    "archive": {"fileName": "External-Mod-999-1-5.7z", "format": "7z"},
                    "identifiers": {"nexusModId": 999, "nexusFileId": 555, "other": {}},
                },
            },
        }]
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import(matching_rows=[["nexus_mod_id", "file_id"]])
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        stored_rules = collection_record["attributes"]["collection"]["modRules"]
        self.assertEqual(result["loadOrderRulesSeen"], 1)
        self.assertEqual(result["loadOrderRulesPreservedInCollection"], 1)
        self.assertEqual(result["nativeModRulesUnresolved"], [])
        self.assertEqual(len(stored_rules), 1)
        self.assertEqual(stored_rules[0]["type"], "before")
        self.assertNotIn("id", stored_rules[0]["reference"])
        self.assertNotIn("archiveId", stored_rules[0]["reference"])
        self.assertEqual(stored_rules[0]["reference"]["fileExpression"], "External-Mod-999-1-5")
        self.assertEqual(stored_rules[0]["reference"]["versionMatch"], "1.5.0")
        self.assertNotIn("gameId", stored_rules[0]["reference"])
        self.assertNotIn("repo", stored_rules[0]["reference"])
        self.assertNotIn("description", stored_rules[0]["reference"])
        self.assertEqual(set(stored_rules[0]), {"type", "source", "reference"})
        self.assertEqual(len(mods["target-a"]["rules"]), 1)
        self.assertEqual(mods["target-a"]["rules"][0]["reference"]["fileExpression"], "External-Mod-999-1-5")

    def test_native_requires_recommends_obey_their_independent_collection_import_option(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = []
        self.manifest["extensions"]["vortexCollection"] = {
            "origin": "vortex-native-collection",
            "rules": [],
            "nativeModRules": [
                {"type": "requires", "source": {"modId": "1", "fileId": "11"},
                 "reference": {"modId": "2", "fileId": "22"}},
                {"type": "recommends", "source": {"modId": "1", "fileId": "11"},
                 "reference": {"modId": "2", "fileId": "22"}},
                {"type": "before", "source": {"modId": "1", "fileId": "11"},
                 "reference": {"modId": "2", "fileId": "22"}},
            ],
        }
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import(selection={"requires_recommends": False})
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        stored_rules = collection_record["attributes"]["collection"]["modRules"]
        self.assertEqual([item["type"] for item in stored_rules], ["before"])
        self.assertEqual([item["type"] for item in mods["target-a"]["rules"]], ["before"])
        self.assertEqual(result["loadOrderRulesApplied"], 1)

    def test_native_collection_rule_keeps_portable_external_target_like_vortex(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = []
        self.manifest["extensions"]["vortexCollection"] = {
            "origin": "vortex-native-collection",
            "rules": [],
            "nativeModRules": [{
                "type": "after",
                "source": {"modId": "1", "fileId": "11"},
                "reference": {
                    "fileMD5": "c" * 32,
                    "logicalFileName": "External Mod.7z",
                    "gameId": "skyrimse",
                },
            }],
        }
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import()
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        stored_rules = collection_record["attributes"]["collection"]["modRules"]
        self.assertEqual(result["nativeModRulesUnresolved"], [])
        self.assertEqual(len(stored_rules), 1)
        self.assertEqual(stored_rules[0]["reference"]["fileMD5"], "c" * 32)
        self.assertEqual(mods["target-a"]["rules"][0]["reference"]["fileMD5"], "c" * 32)

    def test_before_rule_replaces_destination_backlink_and_verifies_readback(self):
        result = self._run_import()
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        self.assertEqual(result["loadOrderRulesSeen"], 1)
        self.assertEqual(result["loadOrderRulesApplied"], 1)
        self.assertEqual(result["loadOrderRulesReplaced"], 1)
        self.assertEqual(mods["target-a"]["rules"], [{
            "type": "before",
            "source": {"fileExpression": "A", "fileMD5": "a" * 32, "versionMatch": "*", "logicalFileName": "A.7z"},
            "reference": {"id": "target-b", "idHint": "target-b", "archiveId": "arc-b"},
        }])
        self.assertEqual(mods["target-b"]["rules"], [])
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        stored_rules = collection_record["attributes"]["collection"]["modRules"]
        self.assertEqual(len(stored_rules), 1)
        self.assertEqual(stored_rules[0]["type"], "before")
        self.assertEqual(stored_rules[0]["source"]["fileExpression"], "A")
        self.assertEqual(stored_rules[0]["reference"]["fileExpression"], "B")
        self.assertEqual(stored_rules[0]["source"]["versionMatch"], "*")
        self.assertEqual(stored_rules[0]["reference"]["versionMatch"], "*")
        self.assertEqual(set(stored_rules[0]), {"type", "source", "reference"})

    def test_after_rule_keeps_direction_and_removes_reverse_before_link(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "after", "file": "meshes\\body.nif",
            "reference": {"id": "source-b", "idHint": "source-b", "archiveId": "old-b"},
            "extra": {"origin": "profile-transfer"},
        }]
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        mods_before = self.state["persistent"]["mods"]["skyrimse"]
        mods_before["target-b"]["rules"] = [{
            "type": "before", "reference": {"id": "target-a", "idHint": "target-a", "archiveId": "arc-a"},
        }]
        self.current_state = deepcopy(self.state)
        result = self._run_import()
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        self.assertEqual(result["loadOrderRulesSeen"], 1)
        self.assertEqual(result["loadOrderRulesPreservedInCollection"], 1)
        self.assertEqual(result["loadOrderRulesApplied"], 1)
        self.assertEqual(mods["target-a"]["rules"], [{
            "type": "after",
            "source": {"fileExpression": "A", "fileMD5": "a" * 32, "versionMatch": "*", "logicalFileName": "A.7z"},
            "reference": {"id": "target-b", "idHint": "target-b", "archiveId": "arc-b"},
        }])
        self.assertEqual(mods["target-b"]["rules"], [])

    def test_order_rule_is_preserved_in_native_collection_when_member_is_not_installed(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "after", "reference": {"id": "source-b", "archiveId": "old-b"},
        }]
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        # B remains an available Vortex download but has no persistent.mods
        # record in this target installation yet.
        self.current_state["persistent"]["mods"]["skyrimse"].pop("target-b")
        result = self._run_import()
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        stored_rules = collection_record["attributes"]["collection"]["modRules"]
        # Vortex applyCollectionRules stores the portable rule on the source
        # mod even when util.findModByRef cannot currently resolve the target.
        self.assertEqual(result["loadOrderRulesPreservedInCollection"], 1)
        self.assertEqual(result["loadOrderRulesApplied"], 1)
        self.assertEqual(result["loadOrderRulesDeferredUntilInstall"], 1)
        self.assertEqual(len(stored_rules), 1)
        self.assertEqual(stored_rules[0]["type"], "after")
        self.assertEqual(stored_rules[0]["source"]["fileExpression"], "A")
        self.assertEqual(stored_rules[0]["reference"]["fileExpression"], "B")
        self.assertEqual(stored_rules[0]["source"]["versionMatch"], "*")
        self.assertEqual(stored_rules[0]["reference"]["versionMatch"], "*")
        self.assertEqual(len(mods["target-a"]["rules"]), 1)
        self.assertEqual(mods["target-a"]["rules"][0]["reference"]["fileMD5"], "b" * 32)

    def test_exact_member_policy_keeps_make_mod_reference_version(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["collectionReference"] = {
            "versionMatch": "1.0.0",
        }
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "before", "reference": {"id": "source-b", "archiveId": "old-b"},
        }]
        self.current_state["persistent"]["downloads"]["files"]["arc-a"]["modInfo"]["meta"]["fileVersion"] = "1.0"
        self.current_state["persistent"]["downloads"]["files"]["arc-b"]["modInfo"]["meta"]["fileVersion"] = "2.0"
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import()
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        rule = collection_record["attributes"]["collection"]["modRules"][0]
        self.assertEqual(result["loadOrderRulesPreservedInCollection"], 1)
        self.assertEqual(rule["source"]["versionMatch"], "1.0.0")
        # Mod B still uses the default/latest membership policy, so Vortex
        # replaces its makeModReference version with the wildcard.
        self.assertEqual(rule["reference"]["versionMatch"], "*")

    def test_native_collection_modrules_resolve_without_original_local_mod_keys(self):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = []
        self.manifest["extensions"]["vortexCollection"] = {
            "origin": "vortex-native-collection",
            "rules": [],
            "nativeModRules": [{
                "type": "before",
                "source": {"modId": "1", "fileId": "11"},
                "reference": {"modId": "2", "fileId": "22"},
            }],
        }
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._run_import()
        mods = self.current_state["persistent"]["mods"]["skyrimse"]
        self.assertEqual(result["loadOrderRulesApplied"], 1)
        self.assertEqual(mods["target-a"]["rules"][0]["type"], "before")
        self.assertEqual(mods["target-a"]["rules"][0]["reference"]["id"], "target-b")
        collection_record = next(item for item in mods.values() if item.get("type") == "collection")
        source_ref = collection_record["attributes"]["collection"]["modRules"][0]["source"]
        self.assertEqual(source_ref["fileExpression"], "A")
        self.assertNotIn("repo", source_ref)

    def test_vortex_native_export_skips_membership_rules_and_automatic_rules(self):
        # Vortex extractModRules() exports per-mod load-order/conflict rules,
        # but deliberately excludes requires/recommends and rules marked
        # extra.automatic because these are regenerated on the destination.
        from mo2_vortex_bridge.collection_transfer import _build_native_collection_mod_rules

        source_record = deepcopy(self.state["persistent"]["mods"]["skyrimse"]["target-a"])
        target_record = deepcopy(self.state["persistent"]["mods"]["skyrimse"]["target-b"])
        source_record["rules"] = [
            {"type": "before", "reference": {"id": "target-b", "archiveId": "arc-b"},
             "fileList": ["meshes\\body.nif"], "comment": "ignored by Vortex Collection extractor"},
            {"type": "requires", "reference": {"id": "target-b", "archiveId": "arc-b"}},
            {"type": "recommends", "reference": {"id": "target-b", "archiveId": "arc-b"}},
            {"type": "after", "reference": {"id": "target-b", "archiveId": "arc-b"},
             "extra": {"automatic": True}},
        ]
        source_record["attributes"] = {
            "modId": 1, "fileId": 11, "fileMD5": "a" * 32,
            "fileSize": 100, "logicalFileName": "A.7z", "downloadGame": "skyrimse",
            "source": "nexus", "customFileName": "Mod A",
        }
        target_record["attributes"] = {
            "modId": 2, "fileId": 22, "fileMD5": "b" * 32,
            "fileSize": 200, "logicalFileName": "B.7z", "downloadGame": "skyrimse",
            "source": "nexus", "customFileName": "Mod B",
        }
        state = deepcopy(self.state)
        state["persistent"]["mods"]["skyrimse"] = {
            "target-a": source_record, "target-b": target_record,
        }
        state["persistent"]["downloads"]["files"]["arc-a"]["modInfo"]["meta"].update({
            "logicalFileName": "A.7z", "fileSizeBytes": 100,
        })
        state["persistent"]["downloads"]["files"]["arc-b"]["modInfo"]["meta"].update({
            "logicalFileName": "B.7z", "fileSizeBytes": 200,
        })
        state["persistent"]["downloads"]["files"]["arc-a"]["modInfo"]["meta"]["details"] = {
            "modId": 1, "fileId": 11,
        }
        state["persistent"]["downloads"]["files"]["arc-b"]["modInfo"]["meta"]["details"] = {
            "modId": 2, "fileId": 22,
        }
        collection = {"rules": [{"type": "requires", "reference": {"id": "target-a"}},
                                 {"type": "requires", "reference": {"id": "target-b"}}]}
        member_rows = [
            {"sourceModKey": "target-a", "sourceModRecord": source_record},
            {"sourceModKey": "target-b", "sourceModRecord": target_record},
        ]
        native_rules, _native_mods = _build_native_collection_mod_rules(
            state, "skyrimse", member_rows, collection, {}, self.logger,
        )
        self.assertEqual([rule["type"] for rule in native_rules], ["before", "after"])
        self.assertTrue(all("source" in rule and "reference" in rule for rule in native_rules))
        self.assertTrue(all(set(rule) == {"type", "source", "reference"} for rule in native_rules))
        self.assertNotIn("fileList", native_rules[0])
        self.assertNotIn("comment", native_rules[0])
        self.assertNotIn("archiveId", native_rules[0]["source"])
        self.assertNotIn("id", native_rules[0]["source"])

    def test_before_rule_that_would_create_cycle_is_reported_and_not_applied(self):
        mods = self.state["persistent"]["mods"]["skyrimse"]
        mods["target-a"]["rules"] = [{"type": "after", "reference": {"id": "target-c"}}]
        mods["target-c"] = {"id": "target-c", "archiveId": "arc-c", "rules": [
            {"type": "after", "reference": {"id": "target-b"}},
        ]}
        self.current_state = deepcopy(self.state)
        result = self._run_import()
        final_mods = self.current_state["persistent"]["mods"]["skyrimse"]
        self.assertEqual(result["loadOrderRulesCycleSkipped"], 1)
        self.assertEqual(final_mods["target-a"]["rules"], [{"type": "after", "reference": {"id": "target-c"}}])
        self.assertTrue(any("cycle" in item.casefold() for item in result["nativeModRulesUnresolved"]))
        collection_record = next(item for item in final_mods.values() if item.get("type") == "collection")
        self.assertNotIn("modRules", collection_record["attributes"]["collection"])


if __name__ == "__main__":
    unittest.main()
