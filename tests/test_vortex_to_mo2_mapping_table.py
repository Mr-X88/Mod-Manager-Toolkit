# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import csv
import json
import logging
from pathlib import Path
import tempfile
import unittest

from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.logging_setup import start_run
from mo2_vortex_bridge.transfer import import_bundle_to_mo2_profile


class VortexToMo2MappingTableTests(unittest.TestCase):
    def test_import_uses_one_strict_mapping_and_exports_full_json_csv_and_readback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instance = root / "MO2"
            mods_dir = instance / "mods"
            mods_dir.mkdir(parents=True)
            (instance / "profiles").mkdir()
            (mods_dir / "Matched Mod").mkdir()
            (mods_dir / "Matched Mod" / "meta.ini").write_text(
                "[General]\nversion=1.0\ninstallationFile=Matched-1.0.7z\n",
                encoding="utf-8",
            )

            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex",
                "Vortex Source", "Central mapping table test",
            )
            manifest["mods"] = [
                {
                    "id": "matched-ref",
                    "name": "Matched Mod",
                    "version": "1.0",
                    "archive": {"fileName": "Matched-1.0.7z", "format": "7z"},
                    "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {"vendor": "v-1"}},
                    "source": {"kind": "nexus", "name": "Nexus"},
                    "categories": ["Armor"],
                    "nexusModPageRequirements": [{"modId": 777, "type": "requires"}],
                    "pluginMasterDependencies": [{"plugin": "A.esp", "master": "B.esm"}],
                    "extensions": {"vortex": {
                        "modAttributes": {"customFileName": "Matched Mod", "modName": "Matched Mod", "modId": 123, "fileId": 456},
                        "provenance": {"vortexModKey": "native-vortex-key", "sourceInstallationPath": "Matched staged"},
                        "rules": [{"type": "after", "reference": "other-mod"}],
                        "customFieldForAudit": {"preserve": True},
                    }},
                },
                {
                    "id": "identity-only-ref",
                    "name": "Different source name",
                    "version": "1.0",
                    "archive": {"fileName": "Matched-1.0.7z", "format": "7z"},
                    # Intentionally same game/Nexus IDs as the existing target.
                    # With name-only matching, this must not use an implicit ID shortcut.
                    "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {}},
                    "extensions": {"vortex": {"provenance": {"vortexModKey": "another-key"}}},
                },
            ]
            manifest["profiles"] = [{
                "id": "vortex-profile",
                "name": "Vortex Source",
                "manager": "vortex",
                "mods": [
                    {"modRef": "matched-ref", "enabled": True, "priority": 0},
                    {"modRef": "identity-only-ref", "enabled": True, "priority": 1},
                ],
                "settings": {},
            }]
            bundle = root / "source.mvtb"
            create_bundle(bundle, manifest, logger=logging.getLogger("test.v2m.mapping.bundle"))

            run_context = start_run(root / "logs", operation="profile-transfer")
            try:
                result = import_bundle_to_mo2_profile(
                    bundle,
                    instance,
                    "Imported Profile",
                    run_context.logger,
                    include_mod_files=False,
                    auto_root_injector=False,
                    matching_rows=[["name"]],
                )
                self.assertEqual(result["matchedMods"], 1)
                self.assertEqual(len(result["unmatchedMods"]), 1)
                self.assertEqual(result["modMappingTableEntryCount"], 2)
                self.assertIn("json", result["modMappingTableFiles"])
                self.assertIn("csv", result["modMappingTableFiles"])

                json_path = Path(result["modMappingTableFiles"]["json"])
                csv_path = Path(result["modMappingTableFiles"]["csv"])
                self.assertEqual(json_path.parent, run_context.run_dir)
                self.assertEqual(csv_path.parent, run_context.run_dir)
                document = json.loads(json_path.read_text(encoding="utf-8"))
                self.assertEqual(document["direction"], "Vortex -> MO2")
                self.assertEqual(document["summary"]["sourceMods"], 2)
                self.assertEqual(document["summary"]["mappedSourceMods"], 1)
                self.assertFalse(document["summary"]["automaticIdentityShortcut"])
                self.assertEqual(len(document["targetCatalog"]), 1)
                self.assertEqual(document["targetCatalog"][0]["folderName"], "Matched Mod")
                rows = {item["sourceRef"]: item for item in document["mappingTable"]}

                matched = rows["matched-ref"]
                self.assertEqual(matched["matching"]["status"], "matched")
                self.assertEqual(matched["matching"]["rowLogic"], "OR across all configured rows")
                self.assertEqual(matched["matching"]["sourceInput"], "mappingTable[sourceRef].source.sourceRecordSnapshot")
                self.assertEqual(matched["matching"]["targetInput"], "targetCatalog snapshot captured before matching")
                self.assertEqual(matched["target"]["folderName"], "Matched Mod")
                self.assertEqual(matched["target"]["identity"]["version"], "1.0")
                self.assertEqual(matched["transfer"]["matchedEntry"]["targetName"], "Matched Mod")
                self.assertIsNotNone(matched["transfer"]["metadataApplication"])
                self.assertIsNotNone(matched["transfer"]["targetProfileMembership"])
                self.assertIn("archiveState", matched["transfer"])
                self.assertEqual(matched["source"]["allVortexExtensionData"]["customFieldForAudit"]["preserve"], True)
                self.assertEqual(matched["source"]["sourceRecordSnapshot"]["id"], "matched-ref")
                self.assertEqual(matched["source"]["sourceNexusModPageRequirements"][0]["modId"], 777)
                self.assertEqual(matched["source"]["sourcePluginMasterDependencies"][0]["plugin"], "A.esp")

                identity_only = rows["identity-only-ref"]
                self.assertEqual(identity_only["matching"]["status"], "unmatched")
                self.assertEqual(identity_only["matching"]["candidateCount"], 0)
                self.assertIsNone(identity_only["target"])

                with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
                    csv_rows = {row["source_mod_ref"]: row for row in csv.DictReader(handle)}
                self.assertEqual(csv_rows["matched-ref"]["target_mo2_folder_name"], "Matched Mod")
                self.assertIn("transfer_matched_entry_json", csv_rows["matched-ref"])
                self.assertIn("transfer_metadata_application_json", csv_rows["matched-ref"])
                self.assertEqual(csv_rows["identity-only-ref"]["matching_status"], "unmatched")

                report_path = Path(result["targetProfile"]) / "transfer_report.json"
                report = json.loads(report_path.read_text(encoding="utf-8"))
                self.assertEqual(report["matchingOptions"]["rowLogic"], "OR across all configured rows")
                self.assertFalse(report["matchingOptions"]["automaticIdentityShortcut"])
                self.assertEqual(report["modMappingTableEntryCount"], 2)
                self.assertEqual(report["modMappingTableFiles"]["json"], str(json_path))
            finally:
                for handler in list(run_context.logger.handlers):
                    run_context.logger.removeHandler(handler)
                    handler.close()

    def test_unknown_fomod_selection_keeps_the_matched_mo2_folder(self):
        """An existing MO2 mod without saved FOMOD choices aborted the complete import."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instance = root / "MO2"
            folder = instance / "mods" / "(A01) (Code) Script Extender"
            folder.mkdir(parents=True)
            (instance / "profiles").mkdir()
            (folder / "meta.ini").write_text("[General]\nversion=1.0\n", encoding="utf-8")
            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex", "Vortex Source", "FOMOD unknown")
            manifest["mods"] = [{
                "id": "ref", "name": folder.name, "version": "1.0",
                "archive": {"fileName": "Script-1.0.7z", "format": "7z"},
                "identifiers": {"nexusModId": 1, "nexusFileId": 2, "other": {}},
                "fomod": {"installerType": "fomod", "selectionState": "unknown", "selections": []},
            }]
            manifest["profiles"] = [{
                "id": "p", "name": "Vortex Source", "manager": "vortex", "settings": {},
                "mods": [{"modRef": "ref", "enabled": True, "priority": 0}],
            }]
            bundle = root / "source.mvtb"
            logger = logging.getLogger("test.v2m.fomod_unknown")
            create_bundle(bundle, manifest, logger=logger)
            result = import_bundle_to_mo2_profile(
                bundle, instance, "Imported", logger, auto_root_injector=False,
                matching_rows=[["name", "version"]], fomod_version_matching=True,
            )
            self.assertEqual(result["matchedMods"], 1)
            self.assertEqual(result["unmatchedMods"], [])
            modlist = (Path(result["targetProfile"]) / "modlist.txt").read_text(encoding="utf-8")
            self.assertIn("+" + folder.name, modlist)

    def test_mapping_artifact_is_written_before_unmatched_preflight_can_abort(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            instance = root / "MO2"
            (instance / "mods").mkdir(parents=True)
            (instance / "profiles").mkdir()
            manifest = _manifest_base(
                "skyrimspecialedition", "Skyrim Special Edition", "vortex",
                "Vortex Source", "Preflight mapping artifact test",
            )
            manifest["mods"] = [{
                "id": "unmatched-ref",
                "name": "No Existing MO2 Match",
                "version": "1.0",
                "archive": {"fileName": "NoMatch-1.0.7z", "format": "7z"},
                "identifiers": {"nexusModId": 222, "nexusFileId": 333, "other": {}},
                "extensions": {"vortex": {"provenance": {"sourceInstallationPath": "Unmatched"}}},
            }]
            manifest["profiles"] = [{
                "id": "source-profile", "name": "Vortex Source", "manager": "vortex",
                "mods": [{"modRef": "unmatched-ref", "enabled": True, "priority": 0}],
                "settings": {},
            }]
            bundle = root / "unmatched.mvtb"
            create_bundle(bundle, manifest, logger=logging.getLogger("test.v2m.mapping.preflight.bundle"))

            run_context = start_run(root / "logs", operation="profile-transfer")
            try:
                with self.assertRaisesRegex(RuntimeError, "MO2 transfer preflight blocked"):
                    import_bundle_to_mo2_profile(
                        bundle, instance, "Imported Profile", run_context.logger,
                        include_mod_files=True, source_mods_root=root / "Missing Vortex Staging",
                        auto_root_injector=False, matching_rows=[["name", "version"]],
                    )
                json_path = run_context.run_dir / "Mod Mapping.json"
                csv_path = run_context.run_dir / "Mod Mapping.csv"
                self.assertTrue(json_path.is_file())
                self.assertTrue(csv_path.is_file())
                document = json.loads(json_path.read_text(encoding="utf-8"))
                self.assertEqual(document["summary"]["sourceMods"], 1)
                self.assertEqual(document["summary"]["mappedSourceMods"], 0)
                self.assertEqual(document["mappingTable"][0]["matching"]["status"], "unmatched")
            finally:
                for handler in list(run_context.logger.handlers):
                    run_context.logger.removeHandler(handler)
                    handler.close()


if __name__ == "__main__":
    unittest.main()
