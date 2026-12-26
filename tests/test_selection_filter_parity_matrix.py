# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Cross-workflow regression matrix for Profile Transfer and Collections selection."""
from __future__ import annotations

from copy import deepcopy
import logging
from types import SimpleNamespace
import unittest

from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.selection import (
    DEFAULT_SELECTION,
    apply_export_selection,
    apply_manifest_selection,
)
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel


LOGGER = logging.getLogger("test.selection-filter-parity")
LOGGER.addHandler(logging.NullHandler())


def _rules():
    return [
        {"type": "requires", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "B"}},
        {"type": "recommends", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "C"}},
        {"type": "before", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "D"}},
        {"type": "conflicts", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "E"}},
        {"type": "provides", "source": {"fileExpression": "A"}, "reference": {"fileExpression": "F"}},
    ]


def _export_fixture():
    return {
        "format": "mvtb-vortex-export-v1",
        "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
        "profile": {"id": "source-profile", "name": "Source"},
        "activeOnly": False,
        "mods": [{
            "id": "vortex-a", "name": "Alpha", "enabled": True,
            "version": "1.2.3", "archiveName": "Alpha-10-20-1.2.3.7z",
            "archiveFormat": "7z", "archiveHash": "hash-a",
            "archiveHashAlgorithm": "xxHash64", "archiveSizeBytes": 1234,
            "nexusModId": "10", "nexusFileId": "20",
            "categoryId": "cat-1", "categoryIds": ["cat-1"],
            "categoryRecords": [{"id": "cat-1", "name": "Graphics"}],
            "unresolvedCategoryIds": ["cat-x"], "categoryName": "Graphics",
            "modTypeId": "utility", "modTypeName": "Utility",
            "source": {"kind": "nexus", "name": "Nexus", "url": "https://example.invalid/mods/10"},
            "sourceUrl": "https://example.invalid/mods/10",
            "dependencies": [{"name": "Dependency A"}], "dependenciesKnown": True,
            "dependenciesSourceField": "modInfo.dependencies",
            "fomod": {"selectionState": "known", "choices": {"Main": "High"}},
            "profileRawState": {"enabled": True},
            "modRules": deepcopy(_rules()),
            "vortexRuleDependencies": [
                {"type": "required", "target": "B"},
                {"type": "recommended", "target": "C"},
                {"type": "provides", "target": "F"},
            ],
            "vortexFileOverrides": [{"fileName": "meshes\\a.nif", "winner": True}],
            "modAttributes": {
                "modName": "Alpha", "customFileName": "Alpha",
                "fileName": "Alpha-10-20-1.2.3.7z", "fileMD5": "md5-a", "fileSize": 1234,
                "archiveSizeBytes": 1234, "sizeBytes": 1234,
                "modId": 10, "fileId": 20, "newestFileId": 20,
                "version": "1.2.3", "source": "nexus", "homepage": "https://example.invalid",
                "category": "cat-1", "installerChoices": {"Main": "High"},
                "dependencies": [{"id": 5}],
            },
            "downloadMetadata": {"modInfo": {"meta": {
                "fileVersion": "1.2.3", "sourceURI": "nxm://skyrimse/mods/10/files/20",
                "fileSize": 1234, "archiveSizeBytes": 1234, "sizeBytes": 1234,
                "details": {"modId": 10, "fileId": 20, "category": "cat-1", "homepage": "https://example.invalid", "fileSize": 1234},
                "dependencies": [{"id": 5}],
            }}},
        }, {
            "id": "vortex-b", "name": "Disabled Mod", "enabled": False,
            "version": "0.1", "archiveName": "Disabled.7z", "nexusModId": "30", "nexusFileId": "40",
        }],
        "profileRules": [{"type": "before", "source": "Alpha", "target": "Beta"}],
        "pluginOrder": ["Alpha.esp", "Beta.esp"],
        "settings": {
            "conflictRules": [{"source": "Alpha", "target": "Beta"}],
            "loadOrderRules": [{"before": "Alpha", "after": "Beta"}],
            "iniTweaks": ["Skyrim.ini"], "loadorderTxt": "Alpha.esp\nBeta.esp\n",
        },
    }


def _manifest_fixture():
    manifest = _manifest_base("skyrimse", "Skyrim Special Edition", "vortex", "Source", "selection-test")
    manifest["mods"] = [{
        "id": "mod-a", "name": "Alpha", "version": "1.2.3",
        "archive": {"fileName": "Alpha.7z", "format": "7z", "hash": "hash-a", "sizeBytes": 1234},
        "identifiers": {"nexusModId": "10", "nexusFileId": "20", "other": {}},
        "categories": [{"id": "cat-1", "name": "Graphics", "path": [{"name": "Graphics"}]}],
        "modType": "utility", "source": {"kind": "nexus", "name": "Nexus", "url": "https://example.invalid/mods/10"},
        "dependencies": [{"name": "Dependency A"}], "pluginMasterDependencies": [{"plugin": "Master.esm"}],
        "nexusFileRequirements": {"files": [20]},
        "nexusModPageRequirements": {"mods": [10]},
        "fomod": {"selectionState": "known", "choices": {"Main": "High"}},
        "fileOverrides": [{"fileName": "meshes\\a.nif", "winner": True}],
        "extensions": {"vortex": {
            "modRules": deepcopy(_rules()),
            "vortexRuleDependencies": [
                {"type": "required", "target": "B"},
                {"type": "recommended", "target": "C"},
                {"type": "provides", "target": "F"},
            ],
            "fileOverrides": [{"fileName": "meshes\\a.nif", "winner": True}],
            "modAttributes": {
                "modName": "Alpha", "customFileName": "Alpha", "fileName": "Alpha.7z",
                "fileMD5": "md5-a", "fileSize": 1234, "archiveSizeBytes": 1234, "sizeBytes": 1234,
                "modId": 10, "fileId": 20,
                "newestFileId": 20, "version": "1.2.3", "source": "nexus",
                "homepage": "https://example.invalid", "category": "cat-1",
                "installerChoices": {"Main": "High"}, "dependencies": [{"id": 5}],
            },
            "downloadMetadata": {"modInfo": {"meta": {
                "fileVersion": "1.2.3", "sourceURI": "nxm://skyrimse/mods/10/files/20",
                "fileSize": 1234, "archiveSizeBytes": 1234, "sizeBytes": 1234,
                "details": {"modId": 10, "fileId": 20, "category": "cat-1", "homepage": "https://example.invalid", "fileSize": 1234},
                "dependencies": [{"id": 5}],
            }}},
            "installerChoices": {"Main": "High"},
            "profileModState": {"enabled": True},
            "dependencyMetadata": {"dependencies": [{"id": 5}]},
        }},
    }]
    manifest["profiles"] = [{
        "id": "profile-a", "name": "Source", "mods": [
            {"modRef": "mod-a", "enabled": True},
            {"modRef": "mod-b", "enabled": False},
            {"modRef": "optional-c", "enabled": False, "collectionRuleType": "recommends"},
        ],
        "pluginOrder": ["Alpha.esp", "Beta.esp"],
        "settings": {
            "conflictRules": [{"source": "Alpha", "target": "Beta"}],
            "loadOrderRules": [{"before": "Alpha", "after": "Beta"}],
            "iniTweaks": ["Skyrim.ini"], "loadorderTxt": "Alpha.esp\nBeta.esp\n",
        },
        "extensions": {
            "vortex": {"rules": [{"type": "before", "source": "Alpha", "target": "Beta"}]},
            "transferBridge": {"profileData": {
                "localSaves": True, "saveFiles": ["saves\\save1.ess"],
                "localSettings": True, "gameSettingsFiles": ["Skyrim.ini"],
                "pluginOrderFiles": ["plugins.txt", "loadorder.txt"],
                "mo2PriorityFiles": ["modlist.txt"], "mo2PrioritySnapshotId": "snapshot-a",
            }},
        },
    }]
    manifest["extensions"]["vortexCollection"] = {
        "rules": [{"type": "requires", "reference": {"fileExpression": "Alpha"}}],
        "nativeModRules": deepcopy(_rules()),
        "nativeCollection": {"info": {}, "mods": [], "modRules": deepcopy(_rules())},
    }
    return manifest


class SelectionFilterParityMatrixTests(unittest.TestCase):
    def test_collection_export_exposes_independent_requires_recommends_checkbox(self):
        import inspect
        source = inspect.getsource(CollectionTransferPanel._build_selection_group)
        self.assertIn('"check_requires_recommends"', source)
        self.assertIn('self.selection_vars["requires_recommends"]', source)
        self.assertIn('self.selection_checkboxes["requires_recommends"]', source)

    def test_collection_export_and_import_selection_state_are_independent(self):
        class Var:
            def __init__(self, value):
                self.value = value
            def get(self):
                return self.value

        panel = object.__new__(CollectionTransferPanel)
        panel.selection_vars = {key: Var(value) for key, value in DEFAULT_SELECTION.items() if key != "mod_files"}
        panel.import_selection_vars = {key: Var(value) for key, value in DEFAULT_SELECTION.items() if key != "mod_files"}
        panel.include_mod_files_var = Var(False)
        panel.source_type_var = Var("vortex_profile")
        panel.import_target_var = Var("vortex_profile")
        panel.selection_vars["requires_recommends"] = Var(True)
        panel.import_selection_vars["requires_recommends"] = Var(False)
        export_selection = CollectionTransferPanel._selection(panel)
        import_selection = CollectionTransferPanel._import_selection(panel)
        self.assertTrue(export_selection["requires_recommends"])
        self.assertFalse(import_selection["requires_recommends"])

    def test_each_metadata_switch_is_independent_in_vortex_export(self):
        expected = {
            "mod_name": lambda m: self.assertEqual(m["name"], "Vortex Mod 1"),
            "archive": lambda m: self.assertIsNone(m["archiveName"]),
            "identifiers": lambda m: self.assertIsNone(m["nexusModId"]),
            "version": lambda m: self.assertIsNone(m["version"]),
            "categories": lambda m: self.assertEqual(m["categoryIds"], []),
            "mod_type": lambda m: self.assertIsNone(m["modTypeId"]),
            "source": lambda m: self.assertIsNone(m["source"]),
            "fomod": lambda m: self.assertIsNone(m["fomod"]),
        }
        for key, check in expected.items():
            with self.subTest(key=key):
                selection = dict(DEFAULT_SELECTION)
                selection[key] = False
                filtered = apply_export_selection(_export_fixture(), selection, LOGGER)
                mod = filtered["mods"][0]
                check(mod)
                # The unrelated source categories must survive each one-switch test.
                self.assertEqual(mod["enabled"], True)
                self.assertEqual(mod["modRules"][0]["type"], "before")
                self.assertEqual(filtered["pluginOrder"], ["Alpha.esp", "Beta.esp"])

    def test_each_metadata_switch_is_independent_in_schema2_manifest(self):
        expected = {
            "mod_name": lambda m: self.assertEqual(m["name"], "VORTEX Mod mod-a"),
            "archive": lambda m: self.assertIsNone(m["archive"]),
            "identifiers": lambda m: self.assertIsNone(m["identifiers"]["nexusModId"]),
            "version": lambda m: self.assertIsNone(m["version"]),
            "categories": lambda m: self.assertEqual(m["categories"], []),
            "mod_type": lambda m: self.assertIsNone(m["modType"]),
            "source": lambda m: self.assertIsNone(m["source"]),
            "fomod": lambda m: self.assertIsNone(m["fomod"]),
        }
        for key, check in expected.items():
            with self.subTest(key=key):
                selection = dict(DEFAULT_SELECTION)
                selection[key] = False
                filtered = apply_manifest_selection(_manifest_fixture(), selection, LOGGER)
                mod = filtered["mods"][0]
                check(mod)
                self.assertEqual(mod["id"], "mod-a")
                self.assertEqual(filtered["profiles"][0]["pluginOrder"], ["Alpha.esp", "Beta.esp"])

    def test_profile_selection_switches_filter_only_their_own_payload(self):
        # Profile-level payloads are deliberately all populated so a missing
        # filter cannot hide behind an empty fixture.
        cases = {
            "profile_membership": lambda p, _m: self.assertEqual(p["mods"], []),
            "plugin_order": lambda p, _m: (self.assertEqual(p["pluginOrder"], []), self.assertNotIn("loadorderTxt", p["settings"]), self.assertEqual(p["extensions"]["transferBridge"]["profileData"]["pluginOrderFiles"], [])),
            "save_games": lambda p, _m: (self.assertFalse(p["extensions"]["transferBridge"]["profileData"]["localSaves"]), self.assertEqual(p["extensions"]["transferBridge"]["profileData"]["saveFiles"], [])),
            "game_settings": lambda p, _m: (self.assertEqual(p["settings"]["iniTweaks"], []), self.assertFalse(p["extensions"]["transferBridge"]["profileData"]["localSettings"]), self.assertEqual(p["extensions"]["transferBridge"]["profileData"]["gameSettingsFiles"], [])),
            "mod_rules": lambda p, m: (self.assertEqual(p["settings"]["conflictRules"], []), self.assertEqual(p["settings"]["loadOrderRules"], []), self.assertEqual(p["extensions"]["vortex"]["rules"], []), self.assertEqual(m["extensions"]["vortex"]["fileOverrides"], [])),
        }
        for key, check in cases.items():
            with self.subTest(key=key):
                selection = dict(DEFAULT_SELECTION)
                selection[key] = False
                selection["requires_recommends"] = True
                filtered = apply_manifest_selection(_manifest_fixture(), selection, LOGGER)
                check(filtered["profiles"][0], filtered["mods"][0])
                # Independent profile fields remain present unless their own switch is off.
                if key != "plugin_order":
                    self.assertEqual(filtered["profiles"][0]["pluginOrder"], ["Alpha.esp", "Beta.esp"])
                if key != "save_games":
                    self.assertTrue(filtered["profiles"][0]["extensions"]["transferBridge"]["profileData"]["localSaves"])
                if key != "game_settings":
                    self.assertEqual(filtered["profiles"][0]["settings"]["iniTweaks"], ["Skyrim.ini"])

    def test_deactivated_membership_and_activation_status_are_independent(self):
        manifest = _manifest_fixture()
        selected = dict(DEFAULT_SELECTION)
        selected["transfer_deactivated_mods"] = False
        filtered = apply_manifest_selection(manifest, selected, LOGGER)
        members = filtered["profiles"][0]["mods"]
        self.assertEqual([row["modRef"] for row in members], ["mod-a", "optional-c"])

        selected["transfer_deactivated_mods"] = True
        selected["mod_status"] = False
        filtered = apply_manifest_selection(manifest, selected, LOGGER)
        members = filtered["profiles"][0]["mods"]
        self.assertEqual([row["modRef"] for row in members], ["mod-a", "mod-b", "optional-c"])
        self.assertTrue(all(row["enabled"] is None for row in members))
        self.assertEqual([row["sourceEnabled"] for row in members], [True, False, False])

    def test_archive_file_size_switch_strips_all_vortex_payload_copies_but_keeps_filename_and_existing_hash(self):
        selection = dict(DEFAULT_SELECTION)
        selection["calculate_archive_file_size"] = False
        export = apply_export_selection(_export_fixture(), selection, LOGGER)
        exported_mod = export["mods"][0]
        self.assertEqual(exported_mod["archiveName"], "Alpha-10-20-1.2.3.7z")
        self.assertEqual(exported_mod["archiveHash"], "hash-a")  # Existing hash is not a calculation request.
        self.assertNotIn("archiveSizeBytes", exported_mod)
        self.assertNotIn("fileSize", exported_mod["modAttributes"])
        self.assertNotIn("sizeBytes", exported_mod["modAttributes"])
        nested_download = exported_mod["downloadMetadata"]["modInfo"]["meta"]
        self.assertNotIn("fileSize", nested_download)
        self.assertNotIn("sizeBytes", nested_download)
        self.assertNotIn("archiveSizeBytes", nested_download)
        self.assertNotIn("fileSize", nested_download["details"])

        manifest = apply_manifest_selection(_manifest_fixture(), selection, LOGGER)
        record = manifest["mods"][0]
        self.assertNotIn("sizeBytes", record["archive"])
        vortex = record["extensions"]["vortex"]
        self.assertNotIn("fileSize", vortex["modAttributes"])
        self.assertNotIn("sizeBytes", vortex["modAttributes"])
        manifest_download = vortex["downloadMetadata"]["modInfo"]["meta"]
        self.assertNotIn("fileSize", manifest_download)
        self.assertNotIn("sizeBytes", manifest_download)
        self.assertNotIn("fileSize", manifest_download["details"])
        self.assertEqual(record["archive"]["fileName"], "Alpha.7z")
        self.assertEqual(record["archive"]["hash"], "hash-a")

    def test_calculated_archive_size_is_not_written_to_new_or_existing_vortex_mod_records_when_disabled(self):
        from mo2_vortex_bridge.vortex_direct import (
            _build_new_vortex_mod_record,
            _merge_selected_vortex_metadata,
        )

        selection = dict(DEFAULT_SELECTION)
        selection["calculate_archive_file_size"] = False
        selection["mod_rules"] = True
        source = _manifest_fixture()["mods"][0]
        new_record = _build_new_vortex_mod_record(
            source, "new-storage-key", "skyrimse", 1_700_000_000_000, 900, selection,
        )
        self.assertNotIn("fileSize", new_record["attributes"])

        existing = {
            "type": "", "rules": [], "fileOverrides": [],
            "attributes": {"name": "existing-key", "fileSize": 777, "fileMD5": "old-md5"},
        }
        merged = _merge_selected_vortex_metadata(
            existing, source, "skyrimse", 1_700_000_000_001, "existing-key", selection,
        )
        # An unchecked source size must neither overwrite nor clear the target's existing value.
        self.assertEqual(merged["attributes"]["fileSize"], 777)
        self.assertEqual(merged["attributes"]["fileMD5"], "md5-a")

    def test_mo2_target_writer_does_not_reintroduce_archive_size_when_size_transfer_is_disabled(self):
        import configparser
        import tempfile
        from pathlib import Path
        from mo2_vortex_bridge.companion import apply_to_mo2

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            mods_dir = root / "mods"
            target = mods_dir / "Alpha"
            target.mkdir(parents=True)
            (target / "meta.ini").write_text("[General]\nname=Alpha\n", encoding="utf-8")
            selection = dict(DEFAULT_SELECTION)
            selection["calculate_archive_file_size"] = False
            filtered = apply_manifest_selection(_manifest_fixture(), selection, LOGGER)
            apply_to_mo2(
                root / "unused.mvtb", mods_dir, True, True, LOGGER,
                bundle_data=(filtered, {}),
                precomputed_target_by_mod_ref={"mod-a": target},
            )
            ini = configparser.ConfigParser(interpolation=None)
            ini.optionxform = str.lower
            ini.read(target / "meta.ini", encoding="utf-8")
            custom = ini["Bridge Metadata"]
            self.assertEqual(custom.get("archivename"), "Alpha.7z")
            attributes = custom.get("vortexmodattributesjson", "")
            download = custom.get("vortexdownloadmetadatajson", "")
            self.assertNotIn("fileSize", attributes)
            self.assertNotIn("sizeBytes", attributes)
            self.assertNotIn("fileSize", download)
            self.assertNotIn("sizeBytes", download)

    def test_requires_recommends_switch_is_independent_from_order_rules_everywhere(self):
        selection = dict(DEFAULT_SELECTION)
        selection["mod_rules"] = True
        selection["requires_recommends"] = False
        export = apply_export_selection(_export_fixture(), selection, LOGGER)
        self.assertEqual([r["type"] for r in export["mods"][0]["modRules"]], ["before", "conflicts", "provides"])
        manifest = apply_manifest_selection(_manifest_fixture(), selection, LOGGER)
        self.assertEqual([r["type"] for r in manifest["mods"][0]["extensions"]["vortex"]["modRules"]], ["before", "conflicts", "provides"])
        self.assertEqual([r["type"] for r in manifest["extensions"]["vortexCollection"]["nativeModRules"]], ["before", "conflicts", "provides"])
        self.assertEqual([r["type"] for r in manifest["extensions"]["vortexCollection"]["nativeCollection"]["modRules"]], ["before", "conflicts", "provides"])
        # Collection membership rules are not native mod relationships.
        self.assertEqual(len(manifest["extensions"]["vortexCollection"]["rules"]), 1)

    def test_order_switch_keeps_native_relationships_when_recommends_is_selected(self):
        selection = dict(DEFAULT_SELECTION)
        selection["mod_rules"] = False
        selection["requires_recommends"] = True
        export = apply_export_selection(_export_fixture(), selection, LOGGER)
        self.assertEqual([r["type"] for r in export["mods"][0]["modRules"]], ["requires", "recommends", "conflicts", "provides"])
        manifest = apply_manifest_selection(_manifest_fixture(), selection, LOGGER)
        self.assertEqual(
            [r["type"] for r in manifest["mods"][0]["extensions"]["vortex"]["modRules"]],
            ["requires", "recommends", "conflicts", "provides"],
        )
        self.assertEqual(manifest["profiles"][0]["pluginOrder"], ["Alpha.esp", "Beta.esp"])
        self.assertEqual(manifest["profiles"][0]["extensions"]["vortex"]["rules"], [])

    def test_fomod_archive_verification_is_a_scan_option_not_a_metadata_filter(self):
        selection = dict(DEFAULT_SELECTION)
        selection["fomod_archive_check"] = False
        manifest = apply_manifest_selection(_manifest_fixture(), selection, LOGGER)
        self.assertEqual(manifest["mods"][0]["fomod"]["selectionState"], "known")
        selection["fomod_archive_check"] = True
        scanned = apply_manifest_selection(_manifest_fixture(), selection, LOGGER)
        self.assertEqual(scanned["mods"][0]["fomod"]["selectionState"], "known")


if __name__ == "__main__":
    unittest.main()
