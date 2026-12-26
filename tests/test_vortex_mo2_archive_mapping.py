# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import hashlib
import logging
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from mo2_vortex_bridge import vortex_direct
from mo2_vortex_bridge.mod_matching import ModMatchingContext


LOGGER = logging.getLogger("test.vortex-mo2-archive-mapping")


class VortexMo2ArchiveMappingTests(unittest.TestCase):
    def _fixture(self, root: Path, *, matching_name: str = "Test Mod"):
        mo2_root = root / "MO2"
        source_mods = mo2_root / "mods"
        source_mod_folder = source_mods / "Test Mod"
        source_mod_folder.mkdir(parents=True)
        (source_mod_folder / "payload.txt").write_text("mod payload", encoding="utf-8")

        source_downloads = root / "MO2 Downloads"
        source_downloads.mkdir()
        archive_bytes = b"verified MO2 archive bytes\x00\x01"
        archive_path = source_downloads / "TestMod-1.0.7z"
        archive_path.write_bytes(archive_bytes)
        fallback_downloads = root / "MO2 Configured Downloads"
        fallback_downloads.mkdir()
        (mo2_root / "ModOrganizer.ini").write_text(
            f"[Settings]\ndownload_directory={fallback_downloads}\n", encoding="utf-8",
        )

        vortex_user_data = root / "Vortex Data"
        vortex_download_root = vortex_user_data / "downloads"
        staging_root = vortex_user_data / "mods" / "skyrimse"
        existing_folder = staging_root / "existing-vortex-key"
        existing_folder.mkdir(parents=True)
        (existing_folder / "existing.txt").write_text("already installed", encoding="utf-8")

        target_mod = {
            "id": "existing-vortex-key",
            "state": "installed",
            "type": "",
            "installationPath": "existing-vortex-key",
            "attributes": {
                "name": matching_name,
                "modName": matching_name,
                "customFileName": matching_name,
                "fileName": "TestMod-1.0.7z",
                "version": "1.0",
            },
        }
        source_record = {
            "id": "mo2-source-ref",
            "name": "Test Mod",
            "version": "1.0",
            "archive": {"fileName": "TestMod-1.0.7z", "format": "7z"},
            "extensions": {"mo2": {"sourceFolderName": "Test Mod"}},
        }
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "mo2-source-ref", "enabled": True, "priority": 0},
            ]}],
            "mods": [source_record],
            "extensions": {"transferSelection": {
                "profile_membership": True,
                "archive": True,
                "version": True,
            }},
        }
        target_state = {
            "persistent": {
                "mods": {"skyrimse": {"existing-vortex-key": target_mod}},
                "profiles": {},
                "downloads": {"files": {}},
            },
            "settings": {"downloads": {"path": str(vortex_download_root)}},
        }
        return {
            "mo2_root": mo2_root,
            "source_mods": source_mods,
            "archive_path": archive_path,
            "archive_bytes": archive_bytes,
            "vortex_user_data": vortex_user_data,
            "vortex_download_root": vortex_download_root,
            "staging_root": staging_root,
            "manifest": manifest,
            "target_state": target_state,
        }

    def _prepare(
        self, fixture, *, matching_rows=None, include_mod_files=False,
        source_manager=None, source_download_directory=None,
        source_archives_omitted_from_package=False,
    ):
        if source_manager is not None:
            fixture["manifest"].setdefault("source", {})["manager"] = source_manager
        return vortex_direct._prepare_mod_entries(
            manifest=fixture["manifest"],
            source_root=fixture["mo2_root"],
            target_state=fixture["target_state"],
            game_id="skyrimse",
            staging_root=fixture["staging_root"],
            target_profile_name="Imported Profile",
            use_hardlinks=False,
            logger=LOGGER,
            include_mod_rules=False,
            include_mod_files=include_mod_files,
            defer_profile_activation=True,
            source_mods_root_override=fixture["source_mods"],
            matching_rows=matching_rows if matching_rows is not None else [["name", "version"]],
            target_user_data_root=fixture["vortex_user_data"],
            # This explicit path is the same one used when exporting the bundle;
            # it must override a different path in the MO2 configuration file.
            source_download_directory=(
                source_download_directory if source_download_directory is not None
                else fixture["archive_path"].parent
            ),
            source_archives_omitted_from_package=source_archives_omitted_from_package,
        )

    def test_fomod_matching_uses_explicit_target_user_data_root_not_undefined_local(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["manifest"]["mods"][0]["fomod"] = {
                "selectionState": "known",
                "selections": [{"stepName": "Main", "groupName": "Body", "selectedPlugins": ["Curvy"]}],
            }
            target_roots = []

            def capture_target_root(state, target_user_data_root, game_id, mod_id, mod_record, downloads, logger, **kwargs):
                target_roots.append(Path(target_user_data_root))
                return {"selectionState": "known", "selections": []}

            with mock.patch.object(
                vortex_direct, "_vortex_target_fomod_for_matching", side_effect=capture_target_root,
            ), mock.patch.object(
                vortex_direct, "compare_fomod_selections", return_value=vortex_direct.FOMOD_MATCH,
            ):
                patch_data, report, temporary_folders, new_mods = self._prepare(fixture)

            self.assertEqual(target_roots, [fixture["vortex_user_data"]])
            self.assertEqual(report["modsReused"], 1)
            self.assertEqual(report["modsCreated"], 0)
            self.assertEqual(temporary_folders, [])
            self.assertIn("existing-vortex-key", new_mods)
            self.assertIn("persistent", patch_data)

    def test_download_only_catalog_is_opt_in_and_requires_archive_filename_row(self):
        rows = {
            "download-a": {
                "game": ["skyrimse"], "localPath": "Exact-Archive-Name.7z",
                "modInfo": {"meta": {"fileName": "Exact-Archive-Name.7z", "gameId": "skyrimse",
                                       "modName": "Different Display Name", "fileVersion": "9.9",
                                       "details": {"modId": "99999", "fileId": "999999"}}},
                "state": "finished",
            },
        }
        source = {
            # Match the download metadata so the test proves that Name/Version
            # candidates are explicitly excluded unless Archive Filename is
            # part of that same configured AND row.
            "name": "Different Display Name", "version": "9.9", "gameId": "skyrimse",
            "archive": {"fileName": "Exact-Archive-Name.7z"},
            "identifiers": {"nexusModId": "12345", "nexusFileId": "123456"},
        }
        context = ModMatchingContext([["archive_filename"]], LOGGER, game_id="skyrimse")
        context.add_vortex_targets({}, rows)
        self.assertEqual(context.target_count, 0)

        context.add_vortex_targets({}, rows, include_unlinked_downloads=True)
        self.assertEqual(context.target_count, 1)
        matches = context.find_candidates_across_rows(source)
        self.assertEqual([key for key, _record in matches], ["mvtb-download:download-a"])
        candidate = matches[0][1]
        self.assertEqual(candidate["archiveId"], "download-a")
        self.assertIsNone(candidate["installationPath"])
        self.assertEqual(context.last_match_filters, ["archive_filename"])

        # Name/Version metadata is available to the same context, but a
        # download-only record cannot match a row that omits Archive Filename.
        name_context = ModMatchingContext([["name", "version"]], LOGGER, game_id="skyrimse")
        name_context.add_vortex_targets({}, rows, include_unlinked_downloads=True)
        self.assertEqual(name_context.find_candidates_across_rows(source), [])
        self.assertEqual(name_context.last_row_diagnostics[0]["downloadOnlyExcludedCandidateCount"], 1)

        all_fields_context = ModMatchingContext(
            [["name", "version", "archive_filename"]], LOGGER, game_id="skyrimse",
        )
        all_fields_context.add_vortex_targets({}, rows, include_unlinked_downloads=True)
        all_field_matches = all_fields_context.find_candidates_across_rows(
            source,
        )
        self.assertEqual([key for key, _record in all_field_matches], ["mvtb-download:download-a"])
        self.assertEqual(all_fields_context.last_match_filters, ["name", "version", "archive_filename"])

        # If any selected AND field differs, the archive filename alone is not
        # sufficient to bypass the configured row.
        mismatched_source = dict(source)
        mismatched_source["version"] = "1.0"
        self.assertEqual(
            all_fields_context.find_candidates_across_rows(
                mismatched_source,
            ),
            [],
        )

    def test_duplicate_unlinked_download_is_collapsed_to_the_same_installed_nexus_file(self):
        archive = "Open Animations 3P Plus-116829-1-12-1-Nex-1734273549.7z"
        installed = {
            "id": "Open Animations 3P Plus-116829-1-12-1-Nex-1734273549.1",
            "gameId": "skyrimse",
            "state": "installed",
            "archiveId": "linked-vortex-archive",
            "installationPath": "Open Animations 3P Plus-116829-1-12-1-Nex-1734273549.1",
            "attributes": {
                "customFileName": "(Ostim Animations) Open Animations 3P Plus Ostim",
                "modName": "(Ostim Animations) Open Animations 3P Plus Ostim",
                "version": "1.12.1-Nex",
                # Vortex's installed copy can have a local suffix that differs
                # from the unlinked download's exact source filename.
                "fileName": "Open Animations 3P Plus-116829-1-12-1-Nex-1734273549.1.7z",
                "fileFormat": "7z",
                "modId": 116829,
                "fileId": 572663,
                "fileMD5": "2d7599eb1313f325acec7e65b5f1a12f",
            },
        }
        unlinked_download = {
            "game": ["skyrimse"],
            "localPath": archive,
            "fileMD5": "2d7599eb1313f325acec7e65b5f1a12f",
            "modInfo": {"meta": {
                "gameId": "skyrimse",
                "modName": "Open Animations 3P Plus",
                "fileVersion": "1.12.1-Nex",
                "fileName": archive,
                # LevelDB snapshots can expose numeric IDs as strings or ints.
                "details": {"modId": "116829", "fileId": "572663"},
            }},
            "state": "finished",
        }
        source = {
            "name": "(Ostim Animations) Open Animations 3P Plus Ostim",
            "version": "1.12.1-Nex",
            "gameId": "skyrimse",
            "archive": {"fileName": archive, "format": "7z"},
            "identifiers": {"gameId": "skyrimse", "nexusModId": 116829, "nexusFileId": 572663},
        }
        context = ModMatchingContext(
            [["name", "version"], ["archive_filename"]], LOGGER, game_id="skyrimse",
        )
        context.add_vortex_targets(
            {"Open Animations 3P Plus-116829-1-12-1-Nex-1734273549.1": installed},
            {"unlinked-copy": unlinked_download},
            include_unlinked_downloads=True,
        )

        matches = context.find_candidates_across_rows(source)

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0][0], "Open Animations 3P Plus-116829-1-12-1-Nex-1734273549.1")
        self.assertFalse(context.last_ambiguous)
        self.assertEqual(context.last_outcome, "matched")
        self.assertEqual(
            context.last_identity_resolution,
            "duplicate_unlinked_download_collapsed_to_installed_mod",
        )
        archive_row = context.last_row_diagnostics[1]
        self.assertEqual(archive_row["downloadOnlyDuplicateExcludedCount"], 1)
        self.assertEqual(
            archive_row["downloadOnlyDuplicateInstalledKeys"],
            {"mvtb-download:unlinked-copy": "Open Animations 3P Plus-116829-1-12-1-Nex-1734273549.1"},
        )

    def test_duplicate_download_is_not_collapsed_when_nexus_mod_identity_conflicts(self):
        archive = "Quick inventory - ESL-47165-1-1-1616711733.7z"
        installed = {
            "id": "Quick inventory - ESL-47165-1-1-1616711733.1",
            "gameId": "skyrimse",
            "archiveId": "linked-installed-archive",
            "attributes": {
                "customFileName": "(UI Mods) Quick inventory - ESL",
                "modName": "(UI Mods) Quick inventory - ESL",
                "version": "1.1",
                "fileName": "Quick inventory - ESL-47165-1-1-1616711733.1.7z",
                "fileFormat": "7z",
                "modId": 47165,
                "fileId": 193606,
            },
        }
        unlinked_download = {
            "game": ["skyrimse"],
            "localPath": archive,
            "modInfo": {"meta": {
                "gameId": "skyrimse", "modName": "Quick inventory - ESL",
                "fileVersion": "1.1", "fileName": archive,
                # Deliberately conflicting Nexus page ID: same File ID alone
                # must never collapse two different mods.
                "details": {"modId": 99999, "fileId": 193606},
            }},
        }
        source = {
            "name": "(UI Mods) Quick inventory - ESL", "version": "1.1",
            "gameId": "skyrimse", "archive": {"fileName": archive, "format": "7z"},
            "identifiers": {"gameId": "skyrimse", "nexusModId": 47165, "nexusFileId": 193606},
        }
        context = ModMatchingContext(
            [["name", "version"], ["archive_filename"]], LOGGER, game_id="skyrimse",
        )
        context.add_vortex_targets(
            {"Quick inventory - ESL-47165-1-1-1616711733.1": installed},
            {"unlinked-conflict": unlinked_download},
            include_unlinked_downloads=True,
        )

        self.assertEqual(context.find_candidates_across_rows(source), [])
        self.assertTrue(context.last_ambiguous)
        self.assertEqual(context.last_outcome, "ambiguous_matching_result_across_configured_rows")

    def test_mo2_to_vortex_transfer_matches_tagged_folder_by_clean_name_and_keeps_source_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            original_folder = fixture["source_mods"] / "Test Mod"
            tagged_folder = fixture["source_mods"] / "Test Mod [v2.0]"
            original_folder.rename(tagged_folder)
            source_archive = fixture["archive_path"]
            renamed_archive = source_archive.with_name("TestMod-2.0.7z")
            source_archive.rename(renamed_archive)
            fixture["archive_path"] = renamed_archive
            source_record = fixture["manifest"]["mods"][0]
            source_record["name"] = "Test Mod [v2.0]"
            source_record["version"] = "2.0"
            source_record["archive"]["fileName"] = "TestMod-2.0.7z"
            source_record["extensions"]["mo2"]["sourceFolderName"] = "Test Mod [v2.0]"

            _patch, report, temporary_folders, _new_mods = self._prepare(
                fixture, matching_rows=[["name", "version"]], include_mod_files=True,
            )

            mapping = report["modMappingTable"][0]
            self.assertEqual(mapping["matching"]["outcome"], "no_configured_matching_row")
            self.assertEqual(mapping["matching"]["sourceMatchingFields"]["name"]["value"], "Test Mod")
            self.assertEqual(mapping["source"]["name"], "Test Mod")
            self.assertEqual(mapping["source"]["mo2SourceFolderName"], "Test Mod [v2.0]")
            self.assertEqual(mapping["source"]["sourceArchiveFileName"], "TestMod-2.0.7z")
            self.assertEqual(len(temporary_folders), 1)
            self.assertEqual(
                (temporary_folders[0] / "payload.txt").read_text(encoding="utf-8"),
                "mod payload",
            )
            # The bundle record itself is normalized for subsequent transfer
            # logic, but the physical MO2 path remains exact and resolvable.
            self.assertEqual(source_record["name"], "Test Mod")
            self.assertEqual(source_record["extensions"]["mo2"]["sourceFolderName"], "Test Mod [v2.0]")

    def test_matched_mod_archive_is_copied_hashed_and_written_to_mapping(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            patch, report, temporary_folders, _new_mods = self._prepare(fixture)

            self.assertEqual(temporary_folders, [])
            self.assertEqual(report["modMappingTableSummary"]["matchingEvaluations"], 1)
            self.assertEqual(report["modMappingTableSummary"]["mappedSourceMods"], 1)
            mapping = report["modMappingTable"][0]
            self.assertEqual(mapping["matching"]["outcome"], "matched")
            self.assertEqual(mapping["matching"]["rows"], [["name", "version"]])
            self.assertEqual(mapping["target"]["storageKey"], "existing-vortex-key")

            archive_mapping = mapping["archiveMapping"]
            target_archive = Path(archive_mapping["targetPath"])
            expected_md5 = hashlib.md5(fixture["archive_bytes"]).hexdigest()
            self.assertEqual(archive_mapping["status"], "copied_and_verified_to_vortex_downloads")
            self.assertEqual(Path(archive_mapping["sourcePath"]), fixture["archive_path"])
            self.assertEqual(target_archive.parent, fixture["vortex_download_root"] / "skyrimse")
            self.assertTrue(target_archive.is_file())
            self.assertEqual(target_archive.read_bytes(), fixture["archive_bytes"])
            self.assertEqual(archive_mapping["fileMD5"], expected_md5)
            self.assertEqual(archive_mapping["sizeBytes"], len(fixture["archive_bytes"]))
            self.assertEqual(archive_mapping["sourceLookup"], "exact_filename")
            self.assertEqual(mapping["target"]["archiveId"], archive_mapping["targetArchiveId"])

            download_rows = patch["persistent"]["downloads"]["files"]
            self.assertEqual(len(download_rows), 1)
            archive_id, download = next(iter(download_rows.items()))
            self.assertEqual(archive_id, mapping["target"]["archiveId"])
            self.assertEqual(download["state"], "finished")
            self.assertEqual(download["fileMD5"], expected_md5)
            self.assertEqual(download["modInfo"]["meta"]["fileMD5"], expected_md5)
            self.assertEqual(download["size"], len(fixture["archive_bytes"]))
            self.assertEqual(download["received"], len(fixture["archive_bytes"]))
            self.assertEqual(download["localPath"], target_archive.name)

            target_mod = patch["persistent"]["mods"]["skyrimse"]["existing-vortex-key"]
            self.assertEqual(target_mod["archiveId"], archive_id)
            self.assertEqual(target_mod["attributes"]["fileMD5"], expected_md5)
            self.assertEqual(target_mod["attributes"]["fileSize"], len(fixture["archive_bytes"]))

            csv_row = vortex_direct._mapping_csv_row(mapping)
            self.assertEqual(csv_row["archive_source_path"], str(fixture["archive_path"]))
            self.assertEqual(csv_row["archive_target_path"], str(target_archive))
            self.assertEqual(csv_row["archive_file_md5"], expected_md5)
            self.assertEqual(csv_row["archive_target_archive_id"], archive_id)

    def test_existing_linked_vortex_archive_is_reused_by_configured_archive_filename(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            target_archive = fixture["vortex_download_root"] / "skyrimse" / "TestMod-1.0.7z"
            target_archive.parent.mkdir(parents=True)
            target_archive.write_bytes(fixture["archive_bytes"])
            target_mods = fixture["target_state"]["persistent"]["mods"]["skyrimse"]
            target_mods["existing-vortex-key"]["archiveId"] = "existing-download-id"
            fixture["target_state"]["persistent"]["downloads"]["files"] = {
                "existing-download-id": {
                    "fileTime": 1,
                    "game": ["skyrimse"],
                    "installed": {"gameId": "skyrimse", "modId": "existing-vortex-key"},
                    "localPath": "TestMod-1.0.7z",
                    "modInfo": {"meta": {"fileName": "TestMod-1.0.7z", "gameId": "skyrimse"}},
                    "received": len(fixture["archive_bytes"]),
                    "size": len(fixture["archive_bytes"]),
                    "state": "finished",
                    "urls": [],
                },
            }

            patch, report, _temporary_folders, _new_mods = self._prepare(
                fixture, matching_rows=[["archive_filename"]],
            )

            self.assertEqual(report["archiveDownloadRowsCreated"], 0)
            self.assertEqual(report["archiveDownloadRowsUpdated"], 1)
            self.assertEqual(report["archiveLinksReused"], 1)
            self.assertEqual(patch["persistent"]["mods"]["skyrimse"]["existing-vortex-key"]["archiveId"], "existing-download-id")
            rows = patch["persistent"]["downloads"]["files"]
            self.assertEqual(set(rows), {"existing-download-id"})
            repaired = rows["existing-download-id"]
            # Archive Filename remains the matching criterion. Only after the
            # row is selected does the bridge hash the actual target bytes and
            # repair the Vortex download metadata.
            self.assertEqual(repaired["localPath"], "TestMod-1.0.7z")
            self.assertEqual(repaired["state"], "finished")
            self.assertEqual(repaired["fileMD5"], hashlib.md5(fixture["archive_bytes"]).hexdigest())
            self.assertEqual(repaired["size"], len(fixture["archive_bytes"]))
            self.assertEqual(repaired["received"], len(fixture["archive_bytes"]))
            self.assertEqual(repaired["modInfo"]["meta"]["fileMD5"], repaired["fileMD5"])
            self.assertEqual(repaired["modInfo"]["meta"]["fileSizeBytes"], len(fixture["archive_bytes"]))

    def test_download_only_candidate_is_selected_by_configured_archive_filename_and_reused(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            # There is no installed Vortex mod record. The unlinked download row
            # is exposed as a download-only target in the same ModMatchingContext.
            fixture["target_state"]["persistent"]["mods"]["skyrimse"] = {}
            target_archive = fixture["vortex_download_root"] / "skyrimse" / "TestMod-1.0.7z"
            target_archive.parent.mkdir(parents=True)
            target_archive.write_bytes(fixture["archive_bytes"])
            fixture["target_state"]["persistent"]["downloads"]["files"] = {
                "preexisting-unlinked-id": {
                    "fileTime": 1, "game": ["skyrimse"], "localPath": "TestMod-1.0.7z",
                    "modInfo": {"meta": {"fileName": "TestMod-1.0.7z", "gameId": "skyrimse"}},
                    "received": len(fixture["archive_bytes"]), "size": len(fixture["archive_bytes"]),
                    "state": "finished", "urls": [],
                },
            }

            patch, report, _temporary_folders, new_mods = self._prepare(
                fixture, matching_rows=[["archive_filename"]], include_mod_files=True,
            )

            mapping = report["modMappingTable"][0]
            self.assertEqual(mapping["matching"]["method"], "configured_mod_matching_once_per_mo2_source_mod")
            self.assertEqual(mapping["matching"]["matchedFilters"], ["archive_filename"])
            self.assertTrue(mapping["matching"]["matchedArchiveFilename"])
            self.assertEqual(mapping["matching"]["matchedDownloadArchiveId"], "preexisting-unlinked-id")
            self.assertEqual(mapping["status"], "created_new_vortex_target_reusing_matched_download")
            self.assertEqual(mapping["archiveMapping"]["targetArchiveId"], "preexisting-unlinked-id")
            self.assertEqual(report["archiveDownloadRowsCreated"], 0)
            self.assertEqual(report["archiveLinksReused"], 1)
            rows = patch["persistent"]["downloads"]["files"]
            self.assertEqual(set(rows), {"preexisting-unlinked-id"})
            target_key = mapping["target"]["storageKey"]
            self.assertIn(target_key, new_mods)
            self.assertEqual(new_mods[target_key]["archiveId"], "preexisting-unlinked-id")
            self.assertEqual(rows["preexisting-unlinked-id"]["installed"], {
                "gameId": "skyrimse", "modId": target_key,
            })

    def test_matching_download_row_with_missing_archive_is_reported_and_replaced_by_queued_placeholder(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["target_state"]["persistent"]["mods"]["skyrimse"] = {}
            # Neither the Vortex download directory nor the MO2 download folder
            # contains the archive, but a stale Vortex DB row is selected by
            # the configured Archive Filename criterion.
            fixture["archive_path"].unlink()
            stale_row = {
                "game": ["skyrimse"], "localPath": "TestMod-1.0.7z",
                "modInfo": {"meta": {"fileName": "TestMod-1.0.7z", "gameId": "skyrimse"}},
                "state": "finished",
            }
            fixture["target_state"]["persistent"]["downloads"]["files"] = {
                "row-with-missing-file": stale_row,
            }

            patch, report, _temporary_folders, new_mods = self._prepare(
                fixture, matching_rows=[["archive_filename"]], include_mod_files=True,
            )

            mapping = report["modMappingTable"][0]
            archive_mapping = mapping["archiveMapping"]
            self.assertEqual(mapping["matching"]["matchedDownloadArchiveId"], "row-with-missing-file")
            self.assertEqual(archive_mapping["status"], "queued_placeholder_created_archive_missing")
            self.assertEqual(archive_mapping["placeholderState"], "queued")
            self.assertEqual(archive_mapping["existingVortexDownloadProblem"]["archiveId"], "row-with-missing-file")
            self.assertEqual(archive_mapping["existingVortexDownloadProblem"]["reason"], "archive_file_missing")
            self.assertEqual(archive_mapping["existingVortexDownloadProblem"]["resolution"], "replaced_with_queued_placeholder")
            target_key = mapping["target"]["storageKey"]
            new_archive_id = new_mods[target_key]["archiveId"]
            self.assertNotEqual(new_archive_id, "row-with-missing-file")
            placeholder = patch["persistent"]["downloads"]["files"][new_archive_id]
            self.assertEqual(placeholder["state"], "queued")
            self.assertEqual(placeholder["localPath"], "TestMod-1.0.7z")
            self.assertEqual(placeholder["size"], 0)
            self.assertEqual(placeholder["received"], 0)
            self.assertNotIn("fileMD5", placeholder)
            self.assertNotIn("fileMD5", placeholder["modInfo"]["meta"])
            self.assertNotIn("fileSizeBytes", placeholder["modInfo"]["meta"])
            # The invalid old DB row is left untouched; the report explains it.
            self.assertEqual(fixture["target_state"]["persistent"]["downloads"]["files"]["row-with-missing-file"], stale_row)
            self.assertNotIn("row-with-missing-file", patch["persistent"]["downloads"]["files"])
            self.assertEqual(report["archiveDownloadRowsQueued"], 1)
            self.assertEqual(report["archiveDownloadRowsInvalid"], 1)
            self.assertEqual(report["archiveFilesMissingOrUnverified"], 1)

    def test_archive_filename_matching_ignores_nexus_ids_and_hash_when_reusing_download(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["target_state"]["persistent"]["mods"]["skyrimse"] = {}
            target_archive = fixture["vortex_download_root"] / "skyrimse" / "TestMod-1.0.7z"
            target_archive.parent.mkdir(parents=True)
            target_archive.write_bytes(b"different Vortex archive bytes")
            fixture["target_state"]["persistent"]["downloads"]["files"] = {
                "filename-match-only": {
                    "game": ["skyrimse"], "localPath": "TestMod-1.0.7z",
                    "fileMD5": "00000000000000000000000000000000", "size": 1,
                    "modInfo": {"meta": {"fileName": "TestMod-1.0.7z", "gameId": "skyrimse",
                                                   "details": {"modId": "99999", "fileId": "111111"}}},
                    "state": "finished",
                },
            }

            patch, report, _temporary_folders, new_mods = self._prepare(
                fixture, matching_rows=[["archive_filename"]], include_mod_files=True,
            )

            mapping = report["modMappingTable"][0]
            self.assertEqual(mapping["matching"]["matchedDownloadArchiveId"], "filename-match-only")
            self.assertEqual(mapping["archiveMapping"]["targetArchiveId"], "filename-match-only")
            self.assertEqual(
                mapping["archiveMapping"]["existingVortexDownloadProblem"]["reason"],
                "archive_integrity_metadata_missing_or_stale",
            )
            self.assertEqual(
                mapping["archiveMapping"]["existingVortexDownloadProblem"]["resolution"],
                "metadata_repaired_from_verified_archive",
            )
            self.assertEqual(report["archiveDownloadRowsInvalid"], 1)
            self.assertEqual(report["archiveDownloadRowsCreated"], 0)
            self.assertEqual(set(patch["persistent"]["downloads"]["files"]), {"filename-match-only"})
            repaired = patch["persistent"]["downloads"]["files"]["filename-match-only"]
            self.assertEqual(repaired["fileMD5"], hashlib.md5(b"different Vortex archive bytes").hexdigest())
            self.assertEqual(repaired["size"], len(b"different Vortex archive bytes"))
            target_key = mapping["target"]["storageKey"]
            self.assertEqual(new_mods[target_key]["archiveId"], "filename-match-only")

    def test_unlinked_download_selects_no_mod_but_its_row_is_shared_by_the_same_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["target_state"]["persistent"]["mods"]["skyrimse"] = {}
            target_archive = fixture["vortex_download_root"] / "skyrimse" / "TestMod-1.0.7z"
            target_archive.parent.mkdir(parents=True)
            target_archive.write_bytes(fixture["archive_bytes"])
            fixture["target_state"]["persistent"]["downloads"]["files"] = {
                "not-selected-by-current-row": {
                    "game": ["skyrimse"], "localPath": "TestMod-1.0.7z",
                    "modInfo": {"meta": {"fileName": "TestMod-1.0.7z", "gameId": "skyrimse",
                                                   "fileVersion": "1.0", "modName": "Test Mod"}},
                    "state": "finished",
                },
            }

            patch, report, _temporary_folders, _new_mods = self._prepare(
                fixture, matching_rows=[["name", "version"]], include_mod_files=True,
            )

            mapping = report["modMappingTable"][0]
            self.assertFalse(mapping["matching"]["matchedArchiveFilename"])
            self.assertIsNone(mapping["matching"]["matchedDownloadArchiveId"])
            self.assertEqual(mapping["matching"]["outcome"], "no_configured_matching_row")
            # The row cannot match Name or Version because a download-only candidate
            # exposes only the Archive Filename field to ModMatchingContext. The
            # new mod still uses it, because it describes the same verified file.
            self.assertEqual(mapping["archiveMapping"].get("targetArchiveId"), "not-selected-by-current-row")
            self.assertIn("not-selected-by-current-row", fixture["target_state"]["persistent"]["downloads"]["files"])
            self.assertIsNone(fixture["target_state"]["persistent"]["downloads"]["files"]["not-selected-by-current-row"].get("installed"))
            rows = patch["persistent"]["downloads"]["files"]
            self.assertEqual(set(rows), {"not-selected-by-current-row"})

    def test_duplicate_unlinked_download_names_are_reported_ambiguous_by_mod_matching(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["target_state"]["persistent"]["mods"]["skyrimse"] = {}
            fixture["target_state"]["persistent"]["downloads"]["files"] = {
                archive_id: {
                    "game": ["skyrimse"], "localPath": "TestMod-1.0.7z",
                    "modInfo": {"meta": {"fileName": "TestMod-1.0.7z", "gameId": "skyrimse"}},
                    "state": "finished",
                }
                for archive_id in ("duplicate-a", "duplicate-b")
            }

            patch, report, _temporary_folders, _new_mods = self._prepare(
                fixture, matching_rows=[["archive_filename"]], include_mod_files=True,
            )

            mapping = report["modMappingTable"][0]
            self.assertEqual(mapping["matching"]["outcome"], "ambiguous_matching_result_across_configured_rows")
            self.assertTrue(mapping["matching"]["ambiguous"])
            self.assertIsNone(mapping["target"])
            self.assertEqual(set(patch.get("persistent", {}).get("downloads", {}).get("files", {})), set())

    def test_dependency_reconciliation_exports_exact_mo2_archive_name_and_archive_link(self):
        import json

        with tempfile.TemporaryDirectory() as temporary:
            run_dir = Path(temporary)
            logger = logging.getLogger(f"test.dependency-reconciliation-{id(self)}")
            logger._mvtb_run_dir = str(run_dir)
            archive_name = "03) HIMBO V5 - CC Refits-46311-5-7-1771529814.7z"
            source_record = {
                "id": "himbo-ref", "name": "HIMBO V5 - CC Refits",
                "archive": {"fileName": archive_name},
                "identifiers": {"nexusModId": "46311", "nexusFileId": "723288"},
                "extensions": {"mo2": {"sourceFolderName": "03) HIMBO V5 - CC Refits"}},
            }
            result = vortex_direct._write_dependency_reconciliation_artifact(
                records_by_ref={"himbo-ref": source_record},
                ordered_entries=[{"modRef": "himbo-ref", "enabled": True}],
                mod_id_by_ref={"himbo-ref": "vortex-himbo-key"},
                dependency_report={}, manifest={}, game_id="skyrimse", logger=logger,
                archive_file_mappings={"himbo-ref": {
                    "status": "existing_unlinked_vortex_download_reused",
                    "sourceFileName": archive_name, "targetArchiveId": "existing-himbo-archive",
                    "localFileName": archive_name,
                }},
            )
            self.assertIn("json", result)
            document = json.loads((run_dir / "Dependency Reconciliation.json").read_text(encoding="utf-8"))
            self.assertEqual(document["mods"][0]["sourceArchiveFileName"], archive_name)
            self.assertEqual(document["mods"][0]["archiveMapping"]["targetArchiveId"], "existing-himbo-archive")
            self.assertEqual(document["mods"][0]["targetVortexKey"], "vortex-himbo-key")

    def test_missing_target_archive_is_restored_from_source_and_bad_row_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["target_state"]["persistent"]["mods"]["skyrimse"] = {}
            fixture["target_state"]["persistent"]["downloads"]["files"] = {
                "row-missing-physical-archive": {
                    "game": ["skyrimse"], "localPath": "TestMod-1.0.7z",
                    "modInfo": {"meta": {"fileName": "TestMod-1.0.7z", "gameId": "skyrimse"}},
                    "state": "finished",
                },
            }
            expected_md5 = hashlib.md5(fixture["archive_bytes"]).hexdigest()

            patch, report, _temporary_folders, new_mods = self._prepare(
                fixture, matching_rows=[["archive_filename"]], include_mod_files=True,
            )

            mapping = report["modMappingTable"][0]
            archive_mapping = mapping["archiveMapping"]
            target_key = mapping["target"]["storageKey"]
            self.assertEqual(new_mods[target_key]["archiveId"], "row-missing-physical-archive")
            row = patch["persistent"]["downloads"]["files"]["row-missing-physical-archive"]
            target_file = fixture["vortex_download_root"] / "skyrimse" / "TestMod-1.0.7z"
            self.assertTrue(target_file.is_file())
            self.assertEqual(target_file.read_bytes(), fixture["archive_bytes"])
            self.assertEqual(row["state"], "finished")
            self.assertEqual(row["fileMD5"], expected_md5)
            self.assertEqual(row["size"], len(fixture["archive_bytes"]))
            self.assertEqual(row["received"], len(fixture["archive_bytes"]))
            self.assertEqual(archive_mapping["status"], "existing_vortex_download_row_reused_and_file_restored_by_mod_matching")
            self.assertEqual(archive_mapping["existingVortexDownloadProblem"]["reason"], "archive_file_missing")
            self.assertEqual(archive_mapping["existingVortexDownloadProblem"]["resolution"], "restored_or_repaired_in_place")
            self.assertEqual(report["archiveDownloadRowsInvalid"], 1)
            self.assertEqual(report["archiveDownloadRowsQueued"], 0)
            self.assertEqual(report["archiveFilesCopied"], 1)

    def test_missing_source_and_target_archive_creates_queued_placeholder_not_finished_row(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["manifest"]["mods"][0]["source"] = {"kind": "nexus"}
            fixture["manifest"]["mods"][0]["identifiers"] = {
                "nexusModId": 12345, "nexusFileId": 67890,
            }
            fixture["archive_path"].unlink()

            patch, report, _temporary_folders, _new_mods = self._prepare(fixture)

            self.assertEqual(report["archiveFilesMissingOrUnverified"], 1)
            rows = patch["persistent"]["downloads"]["files"]
            self.assertEqual(len(rows), 1)
            archive_id, placeholder = next(iter(rows.items()))
            self.assertEqual(placeholder["state"], "queued")
            self.assertEqual(placeholder["localPath"], "TestMod-1.0.7z")
            self.assertEqual(placeholder["modInfo"]["meta"]["source"], "nexus")
            self.assertEqual(placeholder["modInfo"]["nexus"]["ids"]["modId"], 12345)
            self.assertEqual(placeholder["modInfo"]["nexus"]["ids"]["fileId"], 67890)
            self.assertEqual(placeholder["modInfo"]["meta"]["details"]["modId"], "12345")
            self.assertEqual(placeholder["modInfo"]["meta"]["details"]["fileId"], "67890")
            self.assertEqual(placeholder["size"], 0)
            self.assertEqual(placeholder["received"], 0)
            self.assertNotIn("fileMD5", placeholder)
            self.assertNotIn("fileMD5", placeholder["modInfo"]["meta"])
            self.assertNotIn("fileSizeBytes", placeholder["modInfo"]["meta"])
            target_mod = patch["persistent"]["mods"]["skyrimse"]["existing-vortex-key"]
            self.assertEqual(target_mod["archiveId"], archive_id)
            self.assertFalse((fixture["vortex_download_root"] / "skyrimse" / "TestMod-1.0.7z").exists())
            mapping = report["modMappingTable"][0]["archiveMapping"]
            self.assertEqual(mapping["status"], "queued_placeholder_created_archive_missing")
            self.assertEqual(mapping["placeholderState"], "queued")
            self.assertIsNone(mapping["targetPath"])
            self.assertEqual(report["archiveDownloadRowsQueued"], 1)

    def test_vortex_source_archive_is_copied_and_missing_md5_size_are_recomputed(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["manifest"]["mods"][0]["extensions"] = {
                "vortex": {"downloadMetadata": {
                    "localPath": fixture["archive_path"].name,
                    "state": "finished",
                    "size": 0,
                    "received": 0,
                    "modInfo": {"meta": {"fileName": fixture["archive_path"].name}},
                }}
            }
            expected_md5 = hashlib.md5(fixture["archive_bytes"]).hexdigest()

            patch, report, _temporary_folders, _new_mods = self._prepare(
                fixture, source_manager="vortex",
            )

            mapping = report["modMappingTable"][0]["archiveMapping"]
            self.assertEqual(mapping["status"], "copied_and_verified_to_vortex_downloads")
            self.assertEqual(mapping["fileMD5"], expected_md5)
            self.assertEqual(mapping["sizeBytes"], len(fixture["archive_bytes"]))
            rows = patch["persistent"]["downloads"]["files"]
            self.assertEqual(len(rows), 1)
            download = next(iter(rows.values()))
            self.assertEqual(download["state"], "finished")
            self.assertEqual(download["fileMD5"], expected_md5)
            self.assertEqual(download["size"], len(fixture["archive_bytes"]))
            self.assertEqual(download["received"], len(fixture["archive_bytes"]))
            self.assertEqual(download["modInfo"]["meta"]["fileMD5"], expected_md5)
            self.assertEqual(download["modInfo"]["meta"]["fileSizeBytes"], len(fixture["archive_bytes"]))

    def test_vortex_source_existing_destination_archive_repairs_missing_integrity_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["manifest"]["mods"][0]["extensions"] = {
                "vortex": {"downloadMetadata": {
                    "localPath": fixture["archive_path"].name,
                    "state": "finalizing",
                    "modInfo": {"meta": {"fileName": fixture["archive_path"].name}},
                }}
            }
            fixture["archive_path"].unlink()
            target_mod = fixture["target_state"]["persistent"]["mods"]["skyrimse"]["existing-vortex-key"]
            target_mod["archiveId"] = "linked-existing-vortex-archive"
            target_archive = fixture["vortex_download_root"] / "skyrimse" / "TestMod-1.0.7z"
            target_archive.parent.mkdir(parents=True)
            target_archive.write_bytes(b"existing target download bytes")
            fixture["target_state"]["persistent"]["downloads"]["files"] = {
                "linked-existing-vortex-archive": {
                    "game": ["skyrimse"],
                    "installed": {"gameId": "skyrimse", "modId": "existing-vortex-key"},
                    "localPath": target_archive.name,
                    "state": "finalizing",
                    "size": 0,
                    "received": 0,
                    "modInfo": {"meta": {"fileName": target_archive.name}},
                }
            }
            expected_bytes = target_archive.read_bytes()
            expected_md5 = hashlib.md5(expected_bytes).hexdigest()

            patch, report, _temporary_folders, _new_mods = self._prepare(
                fixture, source_manager="vortex",
            )

            repaired = patch["persistent"]["downloads"]["files"]["linked-existing-vortex-archive"]
            self.assertEqual(repaired["state"], "finished")
            self.assertEqual(repaired["fileMD5"], expected_md5)
            self.assertEqual(repaired["size"], len(expected_bytes))
            self.assertEqual(repaired["received"], len(expected_bytes))
            self.assertEqual(repaired["modInfo"]["meta"]["fileMD5"], expected_md5)
            self.assertEqual(repaired["modInfo"]["meta"]["fileSizeBytes"], len(expected_bytes))
            mapping = report["modMappingTable"][0]["archiveMapping"]
            self.assertEqual(mapping["status"], "existing_vortex_archive_verified_and_metadata_repaired")
            self.assertEqual(
                mapping["existingVortexDownloadProblem"]["reason"],
                "archive_integrity_metadata_missing_or_stale",
            )
            self.assertEqual(
                mapping["existingVortexDownloadProblem"]["resolution"],
                "metadata_repaired_from_verified_archive",
            )
            self.assertEqual(report["archiveDownloadRowsInvalid"], 1)

    def test_vortex_source_without_physical_archive_creates_queued_placeholder(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["manifest"]["mods"][0]["extensions"] = {
                "vortex": {"downloadMetadata": {
                    "localPath": fixture["archive_path"].name,
                    "state": "finished",
                    "size": 987654,
                    "fileMD5": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "modInfo": {"meta": {
                        "fileName": fixture["archive_path"].name,
                        "fileSizeBytes": 987654,
                        "fileMD5": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "fileVersion": "1.0-source",
                    }},
                }}
            }
            fixture["archive_path"].unlink()

            patch, report, _temporary_folders, _new_mods = self._prepare(
                fixture, source_manager="vortex",
            )

            rows = patch["persistent"]["downloads"]["files"]
            self.assertEqual(len(rows), 1)
            archive_id, placeholder = next(iter(rows.items()))
            self.assertEqual(placeholder["state"], "queued")
            self.assertEqual(placeholder["size"], 0)
            self.assertEqual(placeholder["received"], 0)
            self.assertNotIn("fileMD5", placeholder)
            self.assertNotIn("fileMD5", placeholder["modInfo"]["meta"])
            self.assertNotIn("fileSizeBytes", placeholder["modInfo"]["meta"])
            self.assertEqual(placeholder["modInfo"]["meta"]["fileVersion"], "1.0")
            target_mod = patch["persistent"]["mods"]["skyrimse"]["existing-vortex-key"]
            self.assertEqual(target_mod["archiveId"], archive_id)
            self.assertEqual(report["archiveFilesMissingOrUnverified"], 1)
            self.assertEqual(report["archiveDownloadRowsQueued"], 1)
            self.assertEqual(
                report["modMappingTable"][0]["archiveMapping"]["status"],
                "queued_placeholder_created_archive_missing",
            )

    def test_collection_sidecar_without_original_download_archive_creates_placeholder_without_missing_warning(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary))
            fixture["manifest"]["mods"][0]["extensions"] = {
                "vortex": {"downloadMetadata": {
                    "localPath": fixture["archive_path"].name,
                    "state": "finished",
                    "modInfo": {"meta": {"fileName": fixture["archive_path"].name}},
                }}
            }
            fixture["archive_path"].unlink()

            patch, report, _temporary_folders, _new_mods = self._prepare(
                fixture, source_manager="vortex", source_archives_omitted_from_package=True,
            )

            rows = patch["persistent"]["downloads"]["files"]
            self.assertEqual(len(rows), 1)
            archive_id, placeholder = next(iter(rows.items()))
            self.assertEqual(placeholder["state"], "queued")
            self.assertEqual(placeholder["localPath"], "TestMod-1.0.7z")
            self.assertNotIn("fileMD5", placeholder)
            target_mod = patch["persistent"]["mods"]["skyrimse"]["existing-vortex-key"]
            self.assertEqual(target_mod["archiveId"], archive_id)
            self.assertEqual(report["archiveFilesMissingOrUnverified"], 0)
            self.assertEqual(report["archiveDownloadRowsQueued"], 1)
            archive_mapping = report["modMappingTable"][0]["archiveMapping"]
            self.assertEqual(
                archive_mapping["status"],
                "queued_placeholder_created_source_archive_not_included_in_package",
            )
            self.assertTrue(archive_mapping["sourceArchivesNotIncludedInPackage"])

    def test_unmatched_mod_does_not_get_archive_row_or_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            fixture = self._fixture(Path(temporary), matching_name="A Different Installed Mod")
            patch, report, _temporary_folders, _new_mods = self._prepare(fixture)

            self.assertEqual(report["modMappingTableSummary"]["mappedSourceMods"], 0)
            self.assertEqual(report["modMappingTableSummary"]["unmappedSourceMods"], 1)
            self.assertEqual(patch.get("persistent", {}).get("downloads", {}).get("files", {}), {})
            self.assertFalse((fixture["vortex_download_root"] / "skyrimse" / "TestMod-1.0.7z").exists())
            unmatched_mapping = report["modMappingTable"][0]
            self.assertEqual(unmatched_mapping["archiveMapping"]["status"], "not_mapped_no_vortex_target")
            self.assertEqual(unmatched_mapping["archiveMapping"]["sourcePath"], str(fixture["archive_path"].resolve()))
            self.assertEqual(unmatched_mapping["archiveMapping"]["sourceLookup"], "exact_filename")
            self.assertIsNone(unmatched_mapping["archiveMapping"]["targetPath"])

    def test_incomplete_materialization_cannot_create_a_finished_download_row(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            record = {"archive": {"fileName": "fake.7z"}}
            result = vortex_direct._attach_download_metadata(
                record,
                "vortex-mod-key",
                "skyrimse",
                123,
                {},
                {},
                set(),
                LOGGER,
                archive_materialization={
                    "status": "source_archive_file_not_found",
                    "fileMD5": None,
                    "sizeBytes": None,
                    "localFileName": None,
                    "targetPath": None,
                },
            )
            self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
