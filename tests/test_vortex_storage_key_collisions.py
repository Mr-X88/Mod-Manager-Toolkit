# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
from io import StringIO
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge import vortex_direct


class VortexStorageKeyCollisionTests(unittest.TestCase):
    def _record(self, source_folder="Quick inventory - ESL", *, file_name="Quick inventory - ESL-47165-1.1.7z"):
        return {
            "id": f"record-{source_folder}",
            "name": "(UI Mods) Quick inventory - ESL",
            "version": "1.1",
            "archive": {"fileName": file_name, "fileMD5": "md5-quick-inventory", "sizeBytes": 1234},
            "identifiers": {"nexusModId": 47165, "nexusFileId": 193606},
            "extensions": {"mo2": {"sourceFolderName": source_folder}},
        }


    def test_nexus_mod_id_and_version_do_not_trigger_automatic_record_consolidation(self):
        # Two distinct Vortex packages may share Nexus mod/version metadata.
        # The Bridge must never merge or delete them outside configured matching.
        first_key = "package-one"
        second_key = "package-two"
        target_state = {"persistent": {"mods": {"skyrimse": {
            first_key: {"id": first_key, "attributes": {"modId": 46311, "version": "5.8"}},
            second_key: {"id": second_key, "attributes": {"modId": 46311, "version": "5.8"}},
        }}, "profiles": {}}, "settings": {}}
        before = __import__("copy").deepcopy(target_state)

        self.assertEqual(set(target_state["persistent"]["mods"]["skyrimse"]), {first_key, second_key})
        self.assertEqual(target_state, before)

    def test_storage_key_escapes_invalid_characters_using_vortex_style_codepoints(self):
        record = self._record()
        record["archive"]["fileName"] = "Quick: Inventory?.7z"
        storage_key = vortex_direct._vortex_mod_storage_key(record)
        self.assertIn("_58_", storage_key)
        self.assertIn("_63_", storage_key)
        self.assertNotIn(":", storage_key)
        self.assertNotIn("?", storage_key)

    def test_ambiguous_vortex_candidates_are_skipped_without_consolidation(self):
        canonical_key = "Quick inventory - ESL-47165-1-1-1616711733.1"
        duplicate_key = "(UI Mods) Quick inventory - ESL-47165-193606-1.1--mvtb-oldduplicate"
        record = self._record()
        record["id"] = "quick-inventory-source"
        record["identifiers"]["other"] = {"vortexModKey": canonical_key}
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "quick-inventory-source", "enabled": True, "priority": 0},
            ]}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        target_attributes = {
            "customFileName": "(UI Mods) Quick inventory - ESL",
            "modName": "Quick inventory - ESL",
            "modId": 47165, "fileId": 193606, "version": "1.1",
            "fileName": "Quick inventory - ESL-47165-1-1-1616711733.1.7z",
        }
        target_state = {
            "persistent": {
                "mods": {"skyrimse": {
                    canonical_key: {"id": canonical_key, "state": "installed",
                                   "installationPath": canonical_key, "attributes": dict(target_attributes)},
                    duplicate_key: {"id": duplicate_key, "state": "installed",
                                    "installationPath": duplicate_key, "attributes": dict(target_attributes)},
                }},
                "profiles": {"old-profile": {"gameId": "skyrimse", "modState": {
                    canonical_key: {"enabled": False}, duplicate_key: {"enabled": True},
                }}},
            },
            "settings": {},
        }

        with tempfile.TemporaryDirectory() as temporary:
            staging_root = Path(temporary) / "Vortex" / "mods" / "skyrimse"
            canonical_folder = staging_root / canonical_key
            canonical_folder.mkdir(parents=True)
            (canonical_folder / "existing.txt").write_text("keep", encoding="utf-8")

            _patch, report, temp_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest, source_root=Path(temporary) / "MO2",
                target_state=target_state, game_id="skyrimse", staging_root=staging_root,
                target_profile_name="Imported profile", use_hardlinks=False,
                logger=logging.getLogger("test.vortex-provenance-dedupe"),
                include_mod_rules=False, include_mod_files=False, defer_profile_activation=True,
                matching_rows=[["name", "version"]],
            )

        self.assertEqual(temp_folders, [])
        self.assertEqual(new_mods, {})
        self.assertEqual(set(target_state["persistent"]["mods"]["skyrimse"]), {canonical_key, duplicate_key})
        self.assertEqual(report["duplicateModCleanup"]["removedModKeys"], [])
        self.assertEqual(report["modsSkippedAmbiguousMatching"], 1)
        self.assertEqual(
            target_state["persistent"]["profiles"]["old-profile"]["modState"],
            {canonical_key: {"enabled": False}, duplicate_key: {"enabled": True}},
        )


    def test_nexus_ids_are_not_implicitly_added_to_configured_matching_rows(self):
        from mo2_vortex_bridge.mod_matching import ModMatchingContext

        context = ModMatchingContext([["name", "version"]], logging.getLogger("test.no-nexus-fallback"), game_id="skyrimse")
        source = {"name": "Common Display Name", "version": "1.0", "identifiers": {"nexusModId": "100"}}
        context.add_target(
            "different-nexus-id", {"attributes": {"modId": "200"}},
            name_aliases=["Other Name"], version="1.0", nexus_mod_id="200", game_id="skyrimse",
        )
        self.assertEqual(context.find_candidates_across_rows(source), [])
        self.assertFalse(context.last_ambiguous)
        self.assertEqual(context.last_outcome, "no_configured_matching_row")

    def test_all_or_rows_are_checked_and_union_ambiguity_is_preserved(self):
        from mo2_vortex_bridge.mod_matching import ModMatchingContext

        source = self._record()
        context = ModMatchingContext(
            [["name", "version"], ["archive_filename"]],
            logging.getLogger("test.all-matching-or-rows"), game_id="skyrimse",
        )
        context.add_target(
            "name-version-candidate", {"id": "name-version-candidate"},
            name_aliases=[source["name"]], version=source["version"],
            archive_file_name="not-the-source-archive.7z", game_id="skyrimse",
        )
        context.add_target(
            "archive-candidate", {"id": "archive-candidate"},
            name_aliases=["Different package"], version="9.9",
            archive_file_name=source["archive"]["fileName"], game_id="skyrimse",
        )

        self.assertEqual(context.find_candidates_across_rows(source), [])
        self.assertTrue(context.last_ambiguous)
        self.assertEqual(
            {key for key, _value in context.last_ambiguous_candidates},
            {"name-version-candidate", "archive-candidate"},
        )
        self.assertEqual([row["intersectionCandidateCount"] for row in context.last_row_diagnostics], [1, 1])

    def test_same_mod_version_ambiguous_group_is_reported_and_skipped(self):
        record = self._record()
        record["id"] = "ambiguous-source"
        record["identifiers"]["other"] = {"vortexModKey": "old-vortex-key-not-present"}
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "ambiguous-source", "enabled": True, "priority": 0},
            ]}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        existing = {}
        for key in ("candidate-a", "candidate-b"):
            existing[key] = {
                "id": key, "state": "installed", "installationPath": key,
                "attributes": {
                    "customFileName": record["name"], "modName": record["name"],
                    "modId": 47165, "fileId": 193606, "version": "1.1",
                    "fileName": "a-different-archive-name.7z",
                },
            }
        target_state = {"persistent": {"mods": {"skyrimse": existing}, "profiles": {}}, "settings": {}}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_folder = root / "MO2" / "mods" / "Quick inventory - ESL"
            source_folder.mkdir(parents=True)
            (source_folder / "QuickInventory.esp").write_text("plugin", encoding="utf-8")
            staging_root = root / "Vortex" / "mods" / "skyrimse"

            _patch, report, temp_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest, source_root=root / "MO2", target_state=target_state,
                game_id="skyrimse", staging_root=staging_root, target_profile_name="Imported profile",
                use_hardlinks=False, logger=logging.getLogger("test.vortex-ambiguous-no-duplicate"),
                include_mod_rules=False, include_mod_files=True, defer_profile_activation=True,
                source_mods_root_override=root / "MO2" / "mods", matching_rows=[["name", "version"]],
            )

        self.assertEqual(new_mods, {})
        self.assertEqual(temp_folders, [])
        self.assertEqual(set(target_state["persistent"]["mods"]["skyrimse"]), {"candidate-a", "candidate-b"})
        self.assertEqual(report["modsCreated"], 0)
        self.assertEqual(report["modsSkippedAmbiguousMatching"], 1)
        self.assertEqual(report["duplicateModCleanup"]["removedModKeys"], [])

    def test_preserved_key_with_identity_conflict_never_creates_a_new_target_record(self):
        record = self._record()
        record["id"] = "conflicting-preserved-key"
        record["version"] = "1.1"
        record["identifiers"]["other"] = {"vortexModKey": "candidate-wrong-version"}
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "conflicting-preserved-key", "enabled": True, "priority": 0},
            ]}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        existing = {
            "candidate-wrong-version": {
                "id": "candidate-wrong-version", "state": "installed",
                "attributes": {"customFileName": record["name"], "modName": record["name"],
                               "modId": 47165, "fileId": 193606, "version": "2.0",
                               "fileName": "wrong-version.7z"},
            },
            "candidate-correct-version": {
                "id": "candidate-correct-version", "state": "installed",
                "attributes": {"customFileName": record["name"], "modName": record["name"],
                               "modId": 47165, "fileId": 193606, "version": "1.1",
                               "fileName": "correct-version.7z"},
            },
        }
        target_state = {"persistent": {"mods": {"skyrimse": existing}, "profiles": {}}, "settings": {}}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_folder = root / "MO2" / "mods" / "Quick inventory - ESL"
            source_folder.mkdir(parents=True)
            (source_folder / "QuickInventory.esp").write_text("plugin", encoding="utf-8")
            _patch, report, temp_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest, source_root=root / "MO2", target_state=target_state,
                game_id="skyrimse", staging_root=root / "Vortex" / "mods" / "skyrimse",
                target_profile_name="Imported profile", use_hardlinks=False,
                logger=logging.getLogger("test.vortex-provenance-identity-conflict"),
                include_mod_rules=False, include_mod_files=True, defer_profile_activation=True,
                source_mods_root_override=root / "MO2" / "mods", matching_rows=[["name"]],
            )

        self.assertEqual(new_mods, {})
        self.assertEqual(temp_folders, [])
        self.assertEqual(set(target_state["persistent"]["mods"]["skyrimse"]), {
            "candidate-wrong-version", "candidate-correct-version",
        })
        self.assertEqual(report["modsCreated"], 0)
        self.assertEqual(report["modsSkippedNoFileTransfer"], 1)

    def test_same_game_file_identity_does_not_bypass_configured_mod_matching_rows(self):
        record = self._record()
        record["id"] = "nonmatching-source"
        record["name"] = "Source-side renamed Quick inventory"
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "nonmatching-source", "enabled": True, "priority": 0},
            ]}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        target_key = "already-installed-quick-inventory"
        target_state = {"persistent": {"mods": {"skyrimse": {
            target_key: {"id": target_key, "state": "installed", "installationPath": target_key,
                        "attributes": {"customFileName": "Different Vortex label", "modName": "Different Vortex label",
                                       "modId": 47165, "fileId": 193606, "version": "1.1",
                                       "fileName": "other-archive.7z"}},
        }}, "profiles": {}}, "settings": {}}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_folder = root / "MO2" / "mods" / "Quick inventory - ESL"
            source_folder.mkdir(parents=True)
            (source_folder / "QuickInventory.esp").write_text("plugin", encoding="utf-8")
            _patch, report, temp_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest, source_root=root / "MO2", target_state=target_state,
                game_id="skyrimse", staging_root=root / "Vortex" / "mods" / "skyrimse",
                target_profile_name="Imported profile", use_hardlinks=False,
                logger=logging.getLogger("test.vortex-identity-collision-veto"),
                include_mod_rules=False, include_mod_files=True, defer_profile_activation=True,
                source_mods_root_override=root / "MO2" / "mods", matching_rows=[["name", "version"]],
            )

        # Nexus IDs and preserved native keys do not override the user's rows.
        # The configured Name+Version row does not match this renamed source.
        self.assertEqual(set(new_mods), {"Quick inventory - ESL-47165-1.1"})
        self.assertTrue(temp_folders)
        self.assertIn(target_key, target_state["persistent"]["mods"]["skyrimse"])
        self.assertEqual(report["modsCreated"], 1)
        self.assertEqual(report["modsReused"], 0)

    def test_versionless_source_can_create_new_record_when_selected_version_filter_is_unavailable(self):
        record = self._record()
        record["id"] = "versionless-source"
        record.pop("version", None)
        record["archive"]["fileName"] = "unavailable-source-version.7z"
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "versionless-source", "enabled": True, "priority": 0},
            ]}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        existing_key = "installed-versioned-quick-inventory"
        target_state = {"persistent": {"mods": {"skyrimse": {
            existing_key: {"id": existing_key, "state": "installed", "installationPath": existing_key,
                          "attributes": {"customFileName": record["name"], "modName": record["name"],
                                         "modId": 47165, "version": "1.1",
                                         "fileName": "different-archive.7z"}},
        }}, "profiles": {}}, "settings": {}}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_folder = root / "MO2" / "mods" / "Quick inventory - ESL"
            source_folder.mkdir(parents=True)
            (source_folder / "QuickInventory.esp").write_text("plugin", encoding="utf-8")
            _patch, report, temp_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest, source_root=root / "MO2", target_state=target_state,
                game_id="skyrimse", staging_root=root / "Vortex" / "mods" / "skyrimse",
                target_profile_name="Imported profile", use_hardlinks=False,
                logger=logging.getLogger("test.vortex-versionless-identity-veto"),
                include_mod_rules=False, include_mod_files=True, defer_profile_activation=True,
                source_mods_root_override=root / "MO2" / "mods", matching_rows=[["name", "version"]],
            )

        self.assertEqual(len(new_mods), 1)
        self.assertTrue(temp_folders)
        self.assertIn(existing_key, target_state["persistent"]["mods"]["skyrimse"])
        self.assertEqual(report["modsCreated"], 1)

    def test_repeated_same_version_source_entries_are_both_skipped_before_staging(self):
        first = self._record("Quick inventory - ESL A")
        first["id"] = "quick-inventory-first"
        first["extensions"]["mo2"]["sourceFolderName"] = "Quick inventory - ESL A"
        second = self._record("Quick inventory - ESL B", file_name="Quick inventory - ESL-47165-alt-1.1.7z")
        second["id"] = "quick-inventory-second"
        second["extensions"]["mo2"]["sourceFolderName"] = "Quick inventory - ESL B"
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "quick-inventory-first", "enabled": True, "priority": 0},
                {"modRef": "quick-inventory-second", "enabled": True, "priority": 1},
            ]}],
            "mods": [first, second],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        target_state = {"persistent": {"mods": {"skyrimse": {}}, "profiles": {}}, "settings": {}}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            for folder_name, marker in (("Quick inventory - ESL A", "first"), ("Quick inventory - ESL B", "second")):
                folder = source_mods_root / folder_name
                folder.mkdir(parents=True)
                (folder / f"{marker}.txt").write_text(marker, encoding="utf-8")
            staging_root = root / "Vortex" / "mods" / "skyrimse"

            _patch, report, temp_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest, source_root=root / "MO2", target_state=target_state,
                game_id="skyrimse", staging_root=staging_root, target_profile_name="Imported profile",
                use_hardlinks=False, logger=logging.getLogger("test.vortex-same-transfer-dedupe"),
                include_mod_rules=False, include_mod_files=True, defer_profile_activation=True,
                source_mods_root_override=source_mods_root, matching_rows=[["name", "version"]],
            )

        self.assertEqual(temp_folders, [])
        self.assertEqual(report["stageDestinationByTemporary"], {})
        self.assertEqual(report["modsCreated"], 0)
        self.assertEqual(report["modsDeduplicatedInTransfer"], 0)
        self.assertEqual(new_mods, {})
        self.assertEqual(report["modsSkippedAmbiguousMatching"], 2)
        self.assertEqual(report["duplicateModCheck"]["sourceDuplicatesSkipped"], 2)
        self.assertEqual(report["modsInProfile"], 0)
        self.assertEqual(
            {row["status"] for row in report["modMappingTable"]},
            {"duplicate_mo2_sources_by_configured_matching_rows"},
        )

    def test_hash_suffix_resolves_collision_when_archive_and_friendly_keys_are_taken(self):
        record = self._record()
        base_key = vortex_direct._vortex_mod_storage_key(record)
        friendly_key = "(UI Mods) Quick inventory - ESL-47165-193606-1.1"
        existing = {base_key: {}, friendly_key: {}}

        key, fingerprint, owner = vortex_direct._allocate_vortex_mod_storage_key(
            record, base_key, existing, {},
        )

        self.assertIsNone(owner)
        self.assertIsNotNone(fingerprint)
        self.assertNotIn(key, existing)
        self.assertIn("--mvtb-", key)
        self.assertLessEqual(len(key), 200)
        self.assertEqual(
            key,
            vortex_direct._allocate_vortex_mod_storage_key(record, base_key, existing, {})[0],
        )

    def test_same_source_fingerprint_does_not_authorize_reuse_of_occupied_key(self):
        record = self._record()
        base_key = vortex_direct._vortex_mod_storage_key(record)
        fingerprint = vortex_direct._vortex_mod_storage_fingerprint(record)
        allocated_key = "(UI Mods) Quick inventory - ESL-47165-193606-1.1--mvtb-" + fingerprint[:12]
        friendly_key = "(UI Mods) Quick inventory - ESL-47165-193606-1.1"
        # Even a legacy record carrying the former Bridge fingerprint remains
        # occupied. Only configured Mod Matching may reuse it.
        new_mods = {allocated_key: {"attributes": {"mvtbStorageKeyFingerprint": fingerprint}}}
        existing = {base_key: {}, friendly_key: {}}

        key, actual_fingerprint, owner = vortex_direct._allocate_vortex_mod_storage_key(
            record, base_key, existing, new_mods,
        )

        self.assertNotEqual(key, allocated_key)
        self.assertEqual(actual_fingerprint, fingerprint)
        self.assertIsNone(owner)
        self.assertNotIn(key, existing)
        self.assertNotIn(key, new_mods)

    def test_different_mo2_source_folders_get_distinct_collision_keys(self):
        first = self._record("Quick inventory - ESL")
        second = self._record("Quick inventory - ESL - Alternate")
        base_key = vortex_direct._vortex_mod_storage_key(first)
        friendly_key = "(UI Mods) Quick inventory - ESL-47165-193606-1.1"
        existing = {base_key: {}, friendly_key: {}}

        first_key, first_fp, _ = vortex_direct._allocate_vortex_mod_storage_key(first, base_key, existing, {})
        first_record = {"attributes": {"mvtbStorageKeyFingerprint": first_fp}}
        second_key, second_fp, owner = vortex_direct._allocate_vortex_mod_storage_key(
            second, base_key, existing, {first_key: first_record},
        )

        self.assertNotEqual(first_fp, second_fp)
        self.assertNotEqual(first_key, second_key)
        self.assertNotIn(second_key, existing)
        self.assertIsNone(owner)

    def test_existing_unregistered_folder_is_reserved_not_adopted(self):
        record = self._record()
        base_key = vortex_direct._vortex_mod_storage_key(record)
        key, fingerprint, owner = vortex_direct._allocate_vortex_mod_storage_key(
            record, base_key, {}, {}, reserved_keys={base_key},
        )
        self.assertNotEqual(key, base_key)
        self.assertIsNotNone(fingerprint)
        self.assertIsNone(owner)

    def test_profile_preparation_handles_real_mod_storage_key_collision_without_overwrite(self):
        record = self._record()
        record["id"] = "quick-inventory"
        base_key = vortex_direct._vortex_mod_storage_key(record)
        friendly_key = "(UI Mods) Quick inventory - ESL-47165-193606-1.1"
        source_mods = [
            {"modRef": "quick-inventory", "enabled": True, "priority": 0},
        ]
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": source_mods}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        conflicting_record = {
            "id": base_key,
            "state": "installed",
            "installationPath": base_key,
            "attributes": {"modName": "Different mod", "fileName": "different-archive.7z", "modId": 999, "fileId": 888},
        }
        conflicting_fallback = {
            "id": friendly_key,
            "state": "installed",
            "installationPath": friendly_key,
            "attributes": {"modName": "Another mod", "fileName": "another-archive.7z", "modId": 998, "fileId": 887},
        }
        target_state = {
            "persistent": {
                "mods": {"skyrimse": {base_key: conflicting_record, friendly_key: conflicting_fallback}},
                "profiles": {},
            },
            "settings": {},
        }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            source_folder = source_mods_root / "Quick inventory - ESL"
            source_folder.mkdir(parents=True)
            (source_folder / "QuickInventory.esp").write_text("plugin", encoding="utf-8")
            staging_root = root / "Vortex" / "mods" / "skyrimse"

            patch_data, report, temporary_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state=target_state,
                game_id="skyrimse",
                staging_root=staging_root,
                target_profile_name="Imported profile",
                use_hardlinks=False,
                logger=logging.getLogger("test.vortex-storage-collision-integration"),
                include_mod_rules=False,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods_root,
            )

            self.assertEqual(len(new_mods), 1)
            new_key = next(iter(new_mods))
            self.assertNotIn(new_key, {base_key, friendly_key})
            self.assertNotIn("mvtbStorageKeyFingerprint", new_mods[new_key]["attributes"])
            self.assertIn(new_key, patch_data["persistent"]["mods"]["skyrimse"])
            self.assertTrue(temporary_folders)
            self.assertTrue(any((folder / "QuickInventory.esp").is_file() for folder in temporary_folders))
            self.assertIn(new_key, patch_data["persistent"]["profiles"][report["profileId"]]["modState"])

    def test_vortex_to_vortex_uses_source_instance_staging_and_target_local_identity(self):
        """A Vortex->Vortex transfer must not read or reuse source-instance paths/keys in the target."""
        record = {
            "id": "source-manifest-record",
            "name": "Cross-instance Example Mod",
            "version": "2.4.0",
            "archiveId": "source-instance-only-archive-id",
            "archive": {"fileName": "Cross-instance-Example-2.4.0.7z", "format": "7z"},
            "identifiers": {"nexusModId": 12345, "nexusFileId": 67890, "other": {}},
            "extensions": {"vortex": {
                "vortexModKey": "source-instance-only-key",
                "archiveId": "source-instance-only-archive-id",
                "provenance": {
                    "vortexModKey": "source-instance-only-key",
                    "sourceInstallationPath": "source-instance-only-key",
                },
                "modAttributes": {
                    "name": "source-instance-only-key",
                    "customFileName": "Cross-instance Example Mod",
                    "modName": "Cross-instance Example Mod",
                    "modId": 12345,
                    "fileId": 67890,
                    "version": "2.4.0",
                },
                "downloadMetadata": {
                    "localPath": "Cross-instance-Example-2.4.0.7z",
                    "state": "finished",
                    "modInfo": {"meta": {"fileName": "Cross-instance-Example-2.4.0.7z"}},
                },
            }},
        }
        manifest = {
            "source": {"manager": "vortex", "instance": "source-vortex-instance"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"id": "source-profile", "name": "Source Profile", "manager": "vortex", "mods": [
                {"modRef": "source-manifest-record", "enabled": True, "priority": 0},
            ], "settings": {}}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        target_state = {
            "persistent": {
                "mods": {"skyrimse": {}},
                "profiles": {},
                "downloads": {"files": {}},
            },
            "settings": {},
        }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_instance = root / "Source Vortex Instance"
            source_user_data = source_instance / "user-data"
            source_staging_root = source_instance / "staging" / "mods" / "skyrimse"
            source_folder = source_staging_root / "source-instance-only-key"
            source_folder.mkdir(parents=True)
            (source_folder / "source-payload.txt").write_text("from source instance", encoding="utf-8")
            source_downloads = source_user_data / "downloads"
            source_game_downloads = source_downloads / "skyrimse"
            source_game_downloads.mkdir(parents=True)
            (source_game_downloads / "Cross-instance-Example-2.4.0.7z").write_bytes(
                b"actual Vortex-origin archive bytes"
            )

            target_instance = root / "Target Vortex Instance"
            target_user_data = target_instance / "user-data"
            target_staging_root = target_instance / "staging" / "mods" / "skyrimse"
            target_state["settings"]["downloads"] = {"path": str(target_user_data / "downloads")}

            patch_data, report, temporary_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=source_user_data,
                target_state=target_state,
                game_id="skyrimse",
                staging_root=target_staging_root,
                target_profile_name="Imported Profile",
                use_hardlinks=False,
                logger=logging.getLogger("test.vortex-to-vortex-cross-instance"),
                include_mod_rules=False,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_staging_root,
                source_download_directory=source_downloads,
                target_user_data_root=target_user_data,
                matching_rows=[["name", "version"]],
            )

            self.assertEqual(report["modsCreated"], 1)
            self.assertEqual(report["modsReused"], 0)
            self.assertEqual(len(new_mods), 1)
            target_key = next(iter(new_mods))
            self.assertNotEqual(target_key, "source-instance-only-key")
            self.assertIn(target_key, patch_data["persistent"]["mods"]["skyrimse"])
            self.assertIn(target_key, patch_data["persistent"]["profiles"][report["profileId"]]["modState"])
            target_archive_id = patch_data["persistent"]["mods"]["skyrimse"][target_key].get("archiveId")
            self.assertTrue(target_archive_id)
            self.assertNotEqual(target_archive_id, "source-instance-only-archive-id")
            self.assertIn(target_archive_id, patch_data["persistent"]["downloads"]["files"])
            self.assertTrue(temporary_folders)
            self.assertTrue(any(
                (folder / "source-payload.txt").is_file()
                and (folder / "source-payload.txt").read_text(encoding="utf-8") == "from source instance"
                for folder in temporary_folders
            ))
            self.assertEqual(
                Path(report["stageDestinationByTemporary"][str(temporary_folders[0])]).parent,
                target_staging_root.resolve(),
            )


    def test_vortex_to_vortex_uses_source_file_winner_analysis_not_folder_order_and_skips_mo2_warning(self):
        records = []
        for source_ref, vortex_key, name, overrides in (
            ("source-left-ref", "source-left-key", "Source Left Winner", ["meshes/shared.nif"]),
            ("source-right-ref", "source-right-key", "Source Right Loser", []),
        ):
            records.append({
                "id": source_ref,
                "name": name,
                "version": "1.0",
                "archive": None,
                "identifiers": {"other": {"vortexModKey": vortex_key}},
                "extensions": {"vortex": {
                    "vortexModKey": vortex_key,
                    "provenance": {
                        "vortexModKey": vortex_key,
                        "sourceInstallationPath": vortex_key,
                    },
                    "modAttributes": {
                        "customFileName": name, "modName": name, "version": "1.0",
                    },
                    "modTypeId": "unmanaged",
                    "fileOverrides": overrides,
                    "modRules": [],
                }},
            })
        manifest = {
            "source": {"manager": "vortex", "instance": "source-instance"},
            "game": {"domain": "skyrimse"},
            "profiles": [{
                "id": "source-profile", "name": "Source Profile", "manager": "vortex",
                "mods": [
                    {"modRef": "source-left-ref", "enabled": True, "priority": None},
                    {"modRef": "source-right-ref", "enabled": True, "priority": None},
                ],
                "settings": {}, "pluginOrder": [],
            }],
            "mods": records,
            "extensions": {
                "transferSelection": {
                    "profile_membership": True, "mod_name": True, "version": True,
                    "identifiers": True, "archive": False, "mod_type": True,
                    "mod_rules": True, "dependencies": False,
                },
                "vortexExport": {
                    "fileConflictAnalysis": {
                        "status": "complete", "scannedMods": 2, "fileEntries": 4,
                        "pairs": [{
                            "leftVortexModId": "source-left-key",
                            "rightVortexModId": "source-right-key",
                            "leftName": "Source Left Winner", "rightName": "Source Right Loser",
                            "modTypeId": "unmanaged", "sharedFileCount": 2,
                            "leftWinsCount": 2, "rightWinsCount": 0,
                            "bothOverrideCount": 0, "unresolvedCount": 0,
                            "inventoryComplete": True, "sampleFiles": ["meshes/shared.nif", "textures/shared.dds"],
                        }],
                    },
                },
            },
        }
        target_state = {
            "persistent": {
                "mods": {"skyrimse": {}}, "profiles": {}, "downloads": {"files": {}},
            },
            "settings": {},
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_user_data = root / "Source Vortex" / "user-data"
            source_staging = root / "Source Vortex" / "staging" / "mods" / "skyrimse"
            for key in ("source-left-key", "source-right-key"):
                folder = source_staging / key
                (folder / "meshes").mkdir(parents=True)
                (folder / "meshes" / "shared.nif").write_bytes(key.encode("utf-8"))
            target_staging = root / "Target Vortex" / "staging" / "mods" / "skyrimse"
            captured = StringIO()
            logger = logging.getLogger("test.vortex-to-vortex-source-winner-integration")
            handler = logging.StreamHandler(captured)
            logger.addHandler(handler)
            old_level = logger.level
            logger.setLevel(logging.INFO)
            try:
                patch_data, report, temporary_folders, new_mods = vortex_direct._prepare_mod_entries(
                    manifest=manifest,
                    source_root=source_user_data,
                    target_state=target_state,
                    game_id="skyrimse",
                    staging_root=target_staging,
                    target_profile_name="Imported Source Profile",
                    use_hardlinks=False,
                    logger=logger,
                    include_mod_rules=True,
                    include_mod_files=True,
                    defer_profile_activation=True,
                    source_mods_root_override=source_staging,
                    matching_rows=[["name", "version"]],
                )
            finally:
                logger.removeHandler(handler)
                logger.setLevel(old_level)
                for temporary_folder in temporary_folders if "temporary_folders" in locals() else []:
                    __import__("shutil").rmtree(temporary_folder, ignore_errors=True)

        target_keys = report["modStorageKeyBySourceRef"]
        winner_key = target_keys["source-left-ref"]
        loser_key = target_keys["source-right-ref"]
        self.assertIn(winner_key, new_mods)
        self.assertIn(loser_key, new_mods)
        self.assertIn({"type": "after", "reference": {"id": loser_key}}, new_mods[winner_key]["rules"])
        self.assertEqual(report["conflictRulesCreated"], 1)
        self.assertEqual(report["pluginState"]["status"], "not_applicable_vortex_source")
        log_text = captured.getvalue()
        self.assertIn("Vortex source file-winner analysis", log_text)
        self.assertNotIn("The MO2 export contains no plugins.txt", log_text)
        self.assertNotIn("MO2 overwrite inventory scanned", log_text)
        self.assertEqual(len(temporary_folders), 2)

    def test_later_transfer_reuses_import_only_through_configured_mod_matching(self):
        import shutil

        record = self._record()
        record["id"] = "quick-inventory-repeat"
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "quick-inventory-repeat", "enabled": True, "priority": 0},
            ]}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        matching_rows = [["name", "version"]]

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            source_folder = source_mods_root / "Quick inventory - ESL"
            source_folder.mkdir(parents=True)
            (source_folder / "QuickInventory.esp").write_text("source-plugin", encoding="utf-8")
            staging_root = root / "Vortex" / "mods" / "skyrimse"
            empty_target_state = {
                "persistent": {"mods": {"skyrimse": {}}, "profiles": {}},
                "settings": {},
            }

            _, first_report, first_temporary_folders, first_new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state=empty_target_state,
                game_id="skyrimse",
                staging_root=staging_root,
                target_profile_name="Imported profile 1",
                use_hardlinks=False,
                logger=logging.getLogger("test.vortex-repeat-first"),
                include_mod_rules=False,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods_root,
                matching_rows=matching_rows,
            )
            self.assertEqual(first_report["modsCreated"], 1)
            self.assertEqual(first_report["modsReused"], 0)
            self.assertEqual(len(first_new_mods), 1)
            imported_key = next(iter(first_new_mods))

            # Simulate the caller's successful staging commit so the next run
            # sees both the persisted Vortex record and its actual mod folder.
            for temporary_folder in first_temporary_folders:
                destination = Path(first_report["stageDestinationByTemporary"][str(temporary_folder)])
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(temporary_folder), str(destination))

            second_target_state = {
                "persistent": {"mods": {"skyrimse": first_new_mods}, "profiles": {}},
                "settings": {},
            }
            _, second_report, second_temporary_folders, second_new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state=second_target_state,
                game_id="skyrimse",
                staging_root=staging_root,
                target_profile_name="Imported profile 2",
                use_hardlinks=False,
                logger=logging.getLogger("test.vortex-repeat-second"),
                include_mod_rules=False,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods_root,
                matching_rows=matching_rows,
            )

            self.assertEqual(second_report["modsCreated"], 0)
            self.assertEqual(second_report["modsReused"], 1)
            self.assertEqual(second_temporary_folders, [])
            self.assertEqual(set(second_new_mods), {imported_key})
            self.assertTrue((staging_root / imported_key / "QuickInventory.esp").is_file())

    def test_profile_preparation_never_adopts_an_unmatched_orphan_staging_folder(self):
        record = self._record()
        record["id"] = "quick-inventory-orphan"
        base_key = vortex_direct._vortex_mod_storage_key(record)
        manifest = {
            "source": {"manager": "mo2"},
            "game": {"domain": "skyrimse"},
            "profiles": [{"name": "MO2 Profile", "mods": [
                {"modRef": "quick-inventory-orphan", "enabled": True, "priority": 0},
            ]}],
            "mods": [record],
            "extensions": {"transferSelection": {"profile_membership": True}},
        }
        target_state = {
            "persistent": {"mods": {"skyrimse": {}}, "profiles": {}},
            "settings": {},
        }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_mods_root = root / "MO2" / "mods"
            source_folder = source_mods_root / "Quick inventory - ESL"
            source_folder.mkdir(parents=True)
            (source_folder / "QuickInventory.esp").write_text("source-plugin", encoding="utf-8")
            staging_root = root / "Vortex" / "mods" / "skyrimse"
            orphan = staging_root / base_key
            orphan.mkdir(parents=True)
            marker = orphan / "must-remain-untouched.txt"
            marker.write_text("existing-user-data", encoding="utf-8")

            _, report, temporary_folders, new_mods = vortex_direct._prepare_mod_entries(
                manifest=manifest,
                source_root=root / "MO2",
                target_state=target_state,
                game_id="skyrimse",
                staging_root=staging_root,
                target_profile_name="Imported profile",
                use_hardlinks=False,
                logger=logging.getLogger("test.vortex-orphan-folder"),
                include_mod_rules=False,
                include_mod_files=True,
                defer_profile_activation=True,
                source_mods_root_override=source_mods_root,
            )

            self.assertEqual(len(new_mods), 1)
            new_key = next(iter(new_mods))
            self.assertNotEqual(new_key, base_key)
            self.assertEqual(marker.read_text(encoding="utf-8"), "existing-user-data")
            self.assertTrue(temporary_folders)
            self.assertTrue(any((folder / "QuickInventory.esp").is_file() for folder in temporary_folders))
            destination = Path(report["stageDestinationByTemporary"][str(temporary_folders[0])])
            self.assertNotEqual(destination, orphan)
            self.assertEqual(new_mods[new_key]["installationPath"], new_key)


if __name__ == "__main__":
    unittest.main()
