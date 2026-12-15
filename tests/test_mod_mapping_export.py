# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import csv
import json
from pathlib import Path
import tempfile
import unittest

from mo2_vortex_bridge.logging_setup import start_run
from mo2_vortex_bridge.vortex_direct import _write_mod_mapping_files
from mo2_vortex_bridge.transfer import _write_vortex_to_mo2_mod_mapping_files


class ModMappingExportTests(unittest.TestCase):
    def test_version_tag_is_removed_from_mapping_names_but_kept_in_archive_and_ids(self):
        with tempfile.TemporaryDirectory() as temp:
            run_context = start_run(Path(temp) / "logs", operation="profile-transfer")
            logger = run_context.logger
            archive_name = "SkyUI Archive [v6.12].7z"
            mapping_table = [{
                "sourceRef": "mo2-skyui-ref",
                "source": {
                    "name": "SkyUI [v6.12]",
                    "mo2SourceFolderName": "SkyUI [v6.12]",
                    "customFileName": "SkyUI [v6.12]",
                    "modName": "SkyUI [v6.12]",
                    "version": "6.12",
                    "archiveFileName": archive_name,
                    "archive": {"fileName": archive_name, "format": "7z"},
                    "sourceRecordSnapshot": {
                        "name": "SkyUI [v6.12]",
                        "extensions": {"mo2": {"sourceFolderName": "SkyUI [v6.12]"}},
                        "archive": {"fileName": archive_name, "format": "7z"},
                    },
                    "allIdentifiers": {"nexusFileId": "file-[v6.12]-123"},
                },
                "matching": {
                    "sourceMatchingFields": {
                        "name": {"value": "SkyUI [v6.12]"},
                        "archive_filename": {"value": archive_name},
                    },
                },
                "target": {
                    "storageKey": "vortex-skyui-key",
                    "identity": {
                        "name": "SkyUI [v6.12]",
                        "customFileName": "SkyUI [v6.12]",
                        "archiveFileName": archive_name,
                    },
                    "allAttributes": {"fileName": archive_name, "customFileName": "SkyUI [v6.12]"},
                },
                "status": "matched_existing_vortex_mod",
            }]
            summary = {"sourceMods": 1, "mappedSourceMods": 1, "unmappedSourceMods": 0}
            written = _write_mod_mapping_files(mapping_table, summary, "skyrimse", logger)
            document = json.loads(Path(written["json"]).read_text(encoding="utf-8"))
            item = document["mappingTable"][0]
            self.assertEqual(item["source"]["name"], "SkyUI")
            self.assertEqual(item["source"]["mo2SourceFolderName"], "SkyUI")
            self.assertEqual(item["source"]["customFileName"], "SkyUI")
            self.assertEqual(item["source"]["modName"], "SkyUI")
            self.assertEqual(item["source"]["sourceRecordSnapshot"]["name"], "SkyUI")
            # This is the exact physical MO2 folder reference, not a logical name.
            self.assertEqual(
                item["source"]["sourceRecordSnapshot"]["extensions"]["mo2"]["sourceFolderName"],
                "SkyUI [v6.12]",
            )
            self.assertEqual(item["source"]["archiveFileName"], archive_name)
            self.assertEqual(item["source"]["archive"]["fileName"], archive_name)
            self.assertEqual(item["source"]["allIdentifiers"]["nexusFileId"], "file-[v6.12]-123")
            self.assertEqual(item["matching"]["sourceMatchingFields"]["name"]["value"], "SkyUI")
            self.assertEqual(item["matching"]["sourceMatchingFields"]["archive_filename"]["value"], archive_name)
            self.assertEqual(item["target"]["identity"]["name"], "SkyUI")
            self.assertEqual(item["target"]["identity"]["archiveFileName"], archive_name)
            with Path(written["csv"]).open("r", encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))
            self.assertEqual(row["source_mo2_name"], "SkyUI")
            self.assertEqual(row["source_archive_file_name"], archive_name)
            self.assertEqual(row["source_nexus_file_id"], "file-[v6.12]-123")
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


    def test_vortex_to_mo2_mapping_list_cleans_only_names(self):
        with tempfile.TemporaryDirectory() as temp:
            run_context = start_run(Path(temp) / "logs", operation="profile-transfer")
            logger = run_context.logger
            archive_name = "SkyUI Archive [v6.12].7z"
            mapping_table = [{
                "sourceRef": "vortex-skyui-ref",
                "source": {
                    "name": "SkyUI [v6.12]",
                    "sourceRecordSnapshot": {
                        "name": "SkyUI [v6.12]",
                        "archive": {"fileName": archive_name},
                        "extensions": {"mo2": {"sourceFolderName": "SkyUI [v6.12]"}},
                    },
                    "allIdentifiers": {"vortexModKey": "vortex-[v6.12]-id"},
                    "archiveFileName": archive_name,
                },
                "matching": {
                    "sourceMatchingFields": {
                        "name": {"value": "SkyUI [v6.12]"},
                        "archive_filename": {"value": archive_name},
                    },
                },
                "target": {"folderName": "SkyUI [v6.12]", "folderPath": "C:/MO2/mods/SkyUI [v6.12]"},
                "status": "created_in_mo2",
            }]
            target_catalog = [{
                "name": "SkyUI [v6.11]",
                "archiveFileName": "SkyUI Archive [v6.11].7z",
                "storageKey": "mo2-target-[v6.11]-id",
            }]
            written = _write_vortex_to_mo2_mod_mapping_files(
                mapping_table, {"sourceMods": 1, "matchingRows": [["name", "version"]]},
                "skyrimse", logger, target_catalog=target_catalog,
            )
            document = json.loads(Path(written["json"]).read_text(encoding="utf-8"))
            item = document["mappingTable"][0]
            self.assertEqual(item["source"]["name"], "SkyUI")
            self.assertEqual(item["source"]["sourceRecordSnapshot"]["name"], "SkyUI")
            self.assertEqual(
                item["source"]["sourceRecordSnapshot"]["extensions"]["mo2"]["sourceFolderName"],
                "SkyUI [v6.12]",
            )
            self.assertEqual(item["source"]["sourceRecordSnapshot"]["archive"]["fileName"], archive_name)
            self.assertEqual(item["source"]["archiveFileName"], archive_name)
            self.assertEqual(item["source"]["allIdentifiers"]["vortexModKey"], "vortex-[v6.12]-id")
            self.assertEqual(item["matching"]["sourceMatchingFields"]["name"]["value"], "SkyUI")
            self.assertEqual(item["matching"]["sourceMatchingFields"]["archive_filename"]["value"], archive_name)
            self.assertEqual(document["targetCatalog"][0]["name"], "SkyUI")
            self.assertEqual(document["targetCatalog"][0]["archiveFileName"], "SkyUI Archive [v6.11].7z")
            with Path(written["csv"]).open("r", encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))
            self.assertIn("SkyUI", row["source_name"])
            self.assertNotIn("[v6.12]", row["source_name"])
            self.assertIn(archive_name, row["source_archive_file_name"])
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

    def test_writes_complete_json_and_flat_csv_into_current_run_log_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            run_context = start_run(Path(temp) / "logs", operation="profile-transfer")
            run_dir = run_context.run_dir
            logger = run_context.logger

            mapping_table = [{
                "sourceRef": "mo2-body-example-1",
                "source": {
                    "name": "(Body) 01b) Example Mod",
                    "mo2SourceFolderName": "(Body) 01b) Example Mod",
                    "version": "1.2",
                    "gameId": "skyrimse",
                    "archive": {"fileName": "Example-1.2.7z", "format": "7z"},
                    "allIdentifiers": {
                        "nexusModId": "123", "nexusFileId": "456",
                        "other": {"vendorModId": "vendor-789", "vortexModKey": "old-vortex-key"},
                    },
                    "sourceVortexModKey": "old-vortex-key",
                    "sourceVortexModAttributes": {"modId": 123, "fileId": 456},
                    "sourceVortexProvenance": {"vortexModKey": "old-vortex-key"},
                },
                "matching": {
                    "method": "configured_mod_matching_once_per_mo2_source_mod",
                    "rows": [["name", "version"], ["archive_filename"]],
                    "status": "matched_existing_vortex_mod",
                    "outcome": "matched",
                    "matchedRow": 1,
                    "matchedFilters": ["name", "version"],
                    "identityResolution": "configured_name_and_version",
                    "ambiguous": False,
                    "sourceMatchingFields": {
                        "name": {"value": "(Body) 01b) Example Mod", "usedForMatching": True},
                        "version": {"value": "1.2", "usedForMatching": True},
                    },
                    "rowDiagnostics": [{"row": 1, "candidateCount": 1, "candidateKeys": ["new-vortex-key"]}],
                    "candidateDetails": [{
                        "storageKey": "new-vortex-key", "name": "(Body) Example Mod",
                        "nexusModId": 123, "nexusFileId": 456,
                    }],
                    "candidateCount": 1,
                },
                "target": {
                    "storageKey": "new-vortex-key", "gameId": "skyrimse",
                    "identity": {
                        "name": "(Body) Example Mod", "customFileName": "(Body) Example Mod",
                        "version": "1.2", "nexusModId": 123, "nexusFileId": 456,
                        "vortexModKey": "new-vortex-key",
                    },
                    "allIdentifiers": {"other": {"vortexModKey": "new-vortex-key"}},
                    "allAttributes": {
                        "customFileName": "(Body) Example Mod", "modName": "Example Mod",
                        "version": "1.2", "modId": 123, "fileId": 456,
                    },
                },
                "status": "matched_existing_vortex_mod",
            }]
            summary = {
                "sourceMods": 1, "mappedSourceMods": 1, "unmappedSourceMods": 0,
                "statusCounts": {"matched_existing_vortex_mod": 1},
                "matchingRows": [["name", "version"], ["archive_filename"]],
                "matchingEvaluations": 1,
            }

            written = _write_mod_mapping_files(mapping_table, summary, "skyrimse", logger)

            self.assertIn("json", written)
            self.assertIn("csv", written)
            json_path = Path(written["json"])
            csv_path = Path(written["csv"])
            self.assertEqual(json_path.parent, run_dir)
            self.assertEqual(csv_path.parent, run_dir)
            document = json.loads(json_path.read_text(encoding="utf-8"))
            item = document["mappingTable"][0]
            self.assertEqual(item["source"]["mo2SourceFolderName"], "(Body) 01b) Example Mod")
            self.assertEqual(item["source"]["allIdentifiers"]["nexusFileId"], "456")
            self.assertEqual(item["matching"]["sourceMatchingFields"]["name"]["value"], "(Body) 01b) Example Mod")
            self.assertEqual(item["target"]["storageKey"], "new-vortex-key")
            with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))
            self.assertEqual(row["source_mo2_name"], "(Body) 01b) Example Mod")
            self.assertEqual(row["source_nexus_mod_id"], "123")
            self.assertEqual(row["source_nexus_file_id"], "456")
            self.assertEqual(row["target_vortex_storage_key"], "new-vortex-key")
            self.assertIn("matching_source_fields_json", row)
            self.assertIn("matching_row_diagnostics_json", row)
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


if __name__ == "__main__":
    unittest.main()
