# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""A native Vortex Collection import stores its Before/After rules globally."""
from __future__ import annotations

import ast
import json
import unittest
from copy import deepcopy
from pathlib import Path

from mo2_vortex_bridge import collection_gui
from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.mod_order import find_vortex_rule_cycles

import test_collection_order_rules as order_rules

GAME = "skyrimse"


class CollectionGlobalOrderRuleTests(unittest.TestCase):
    # Reuse the fixture without inheriting (and repeating) its tests.
    setUp = order_rules.CollectionOrderRuleImportTests.setUp
    _run_import = order_rules.CollectionOrderRuleImportTests._run_import

    def _mods(self):
        return self.current_state["persistent"]["mods"][GAME]

    def _import(self, **extra):
        return self._run_import(
            profile_scoped_rule_storage=True, order_rule_storage="global", **extra)

    def _set_source_rule(self, kind, **extra):
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [
            {"type": kind, "reference": {"id": "source-b", "idHint": "source-b"}, **extra}]
        create_bundle(self.bundle_path, self.manifest, text_format=True)

    def _collection_json(self, result):
        return json.loads(
            (self.staging / result["collectionId"] / "collection.json").read_text(encoding="utf-8"))

    def _clear_target_rules(self):
        for key in ("target-a", "target-b"):
            self._mods()[key]["rules"] = []

    def _uninstall(self, key):
        self._mods().pop(key)

    def test_installed_members_get_one_marked_global_rule(self):
        self._clear_target_rules()
        result = self._import()
        self.assertEqual(self._mods()["target-a"]["rules"], [{
            "type": "before", "reference": {"id": "target-b"},
            "extra": {"mmtOrigin": "collection-import", "mmtCollectionId": result["collectionId"]},
        }])
        self.assertEqual(self._mods()["target-b"]["rules"], [])
        self.assertEqual(result["orderRuleStorageMode"], "global_native")
        self.assertEqual(result["loadOrderRulesApplied"], 1)
        self.assertEqual(result["loadOrderRulesSeen"], 1)
        self.assertEqual(result["profileScopedOrderRulesStored"], 0)
        self.assertIn("apply globally", result["profileOrderEnforcementNotice"])
        self.assertEqual(result["profileOrderEnforcementWarning"], "")
        self.assertEqual(self._collection_json(result)["modRules"], [])

    def test_repeated_import_replaces_its_own_rule_without_a_cycle(self):
        self._clear_target_rules()
        first = self._import()
        self._set_source_rule("after")
        second = self._import(overwrite_existing_collection=True)
        self.assertEqual(second["collectionId"], first["collectionId"])
        self.assertEqual([rule["type"] for rule in self._mods()["target-a"]["rules"]], ["after"])
        self.assertEqual(second["loadOrderRulesReplaced"], 1)
        self.assertEqual(find_vortex_rule_cycles(self._mods())["global"], [])

    def test_repeated_import_removes_a_rule_missing_from_the_new_version(self):
        self._clear_target_rules()
        self._import()
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = []
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self._import(overwrite_existing_collection=True)
        self.assertEqual(self._mods()["target-a"]["rules"], [])

    def test_opposite_user_rule_is_kept_and_reported(self):
        # target-b "after" target-a already exists without an MMT marker.
        own_rules = deepcopy(self._mods()["target-b"]["rules"])
        self._set_source_rule("after")
        result = self._import()
        self.assertEqual(self._mods()["target-b"]["rules"], own_rules)
        self.assertEqual(self._mods()["target-a"]["rules"], [])
        self.assertEqual(result["loadOrderRulesCycleSkipped"], 1)
        self.assertIn("were not written", result["profileOrderEnforcementWarning"])

    def test_rule_waits_in_collection_until_its_target_is_installed(self):
        self._clear_target_rules()
        installed = deepcopy(self._mods()["target-b"])
        self._uninstall("target-b")
        first = self._import()
        waiting = self._collection_json(first)["modRules"]
        self.assertEqual([rule["type"] for rule in waiting], ["before"])
        self.assertNotIn("id", waiting[0]["reference"])
        self.assertEqual(self._mods()["target-a"]["rules"], [])
        self.assertEqual(first["nativeCollectionModRulesWritten"], 1)
        self.assertFalse(first["profileOrderEnforcementWarning"])  # the user gets a notification instead

        self._mods()["target-b"] = installed
        second = self._import(overwrite_existing_collection=True)
        self.assertEqual(self._collection_json(second)["modRules"], [])
        record = self._mods()[second["collectionId"]]["attributes"]["collection"]
        self.assertNotIn("modRules", record)
        self.assertEqual(
            [rule["reference"] for rule in self._mods()["target-a"]["rules"]], [{"id": "target-b"}])

    def test_rule_for_a_mod_outside_the_collection_is_left_out(self):
        # The source profile still has a rule for a mod (or an old version) that is not a member.
        self._clear_target_rules()
        self.manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [{
            "type": "after", "reference": {"fileMD5": "c" * 32, "logicalFileName": "Old version.7z", "versionMatch": "1.0.0"}}]
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        result = self._import()
        self.assertEqual(self._collection_json(result)["modRules"], [])
        self.assertEqual(self._mods()["target-a"]["rules"], [])
        self.assertEqual(result["loadOrderRulesDeferredUntilInstall"], 0)
        self.assertEqual(result["nativeModRulesUnresolved"], [])
        self.assertEqual(result["nativeModRulesExternalEndpointSkipped"], 1)

    def _missing_data_note(self, **options):
        with self.assertLogs(level="INFO") as logs:
            self._import(**options)
        notes = [note for item in logs.records if (note := getattr(item, "mvtb_user_note", None))]
        self.assertNotIn("order rule(s) refer", "\n".join(logs.output))
        return next((note[2] for note in notes if note[0] == "user_note_collection_data_missing"), [])

    def test_only_a_member_without_files_archive_and_source_is_reported(self):
        self._clear_target_rules()
        self._uninstall("target-b")
        self.assertEqual(self._missing_data_note(), [])  # the Nexus file is known
        member = self.manifest["mods"][1]
        member["identifiers"].update(nexusModId=None, nexusFileId=None)
        member["source"] = {"kind": "manual", "url": None}
        self.current_state["persistent"]["downloads"]["files"].pop("arc-b")
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self.assertEqual(self._missing_data_note(overwrite_existing_collection=True), [member["name"]])
        member["source"] = {"kind": "browse", "url": "https://example.test/mod"}
        create_bundle(self.bundle_path, self.manifest, text_format=True)
        self.assertEqual(self._missing_data_note(overwrite_existing_collection=True), [])

    def test_rule_for_a_single_file_does_not_order_the_whole_mod(self):
        self._clear_target_rules()
        self._set_source_rule("before", file="textures/a.dds")
        result = self._import()
        self.assertEqual(self._mods()["target-a"]["rules"], [])
        self.assertEqual(result["profileScopedOrderRulesStored"], 1)

    def test_other_relationships_stay_in_the_profile(self):
        self._clear_target_rules()
        self._set_source_rule("conflicts")
        result = self._import()
        self.assertEqual(self._mods()["target-a"]["rules"], [])
        self.assertEqual(result["profileScopedRulesStored"], 1)
        self.assertEqual(result["globalModRulesModified"], 0)


class CollectionGuiStorageChoiceTests(unittest.TestCase):
    def test_every_native_collection_writer_receives_the_choice(self):
        tree = ast.parse(Path(collection_gui.__file__).read_text(encoding="utf-8"))
        calls = [
            node for node in ast.walk(tree) if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "create_vortex_collection_from_bundle"
        ]
        self.assertEqual(len(calls), 5)
        for call in calls:
            self.assertIn("order_rule_storage", {keyword.arg for keyword in call.keywords})


if __name__ == "__main__":
    unittest.main()
