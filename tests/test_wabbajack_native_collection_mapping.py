"""Target-specific member mapping for Wabbajack and profile-derived Collection imports."""
from __future__ import annotations

from copy import deepcopy
import logging
import os
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge import collection_transfer


class NativeCollectionMemberMappingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mods = {
            "archive-a": {
                "id": "archive-a", "name": "Archive A", "version": "1.0",
                "archive": {"fileName": "Archive-A.7z", "sizeBytes": 100},
                "identifiers": {"nexusModId": 10, "nexusFileId": 100, "other": {}},
                "extensions": {"wabbajack": {"archiveIndex": 0}},
            },
            "archive-b": {
                "id": "archive-b", "name": "Archive B", "version": "2.0",
                "archive": {"fileName": "Archive-B.7z", "sizeBytes": 200},
                "identifiers": {"nexusModId": 20, "nexusFileId": 200, "other": {}},
                "extensions": {"wabbajack": {"archiveIndex": 1}},
            },
            "profile-member-a": {
                "id": "profile-member-a", "name": "Profile Folder A", "version": "1.0",
                "archive": {"fileName": "Archive-A.7z", "sizeBytes": 100},
                "identifiers": {"nexusModId": 10, "nexusFileId": 100,
                               "other": {"wabbajackArchiveRefs": ["archive-a"]}},
                "extensions": {"wabbajack": {
                    "profileMember": True, "archiveRefs": ["archive-a"],
                    "archiveIdentityAmbiguous": False,
                }},
            },
        }
        self.native_mods = [
            {"name": "Archive A", "version": "1.0", "optional": False,
             "source": {"type": "nexus", "modId": 10, "fileId": 100, "fileExpression": "Archive-A"}},
            {"name": "Archive B", "version": "2.0", "optional": False,
             "source": {"type": "nexus", "modId": 20, "fileId": 200, "fileExpression": "Archive-B"}},
        ]
        self.collection_info = {
            "origin": "wabbajack-modlist",
            "rules": [
                {"type": "requires", "reference": {"id": "hash-a"}, "phase": 0},
                {"type": "requires", "reference": {"id": "hash-b"}, "phase": 1},
            ],
            "ruleMap": [
                {"ruleIndex": 0, "modRef": "archive-a"},
                {"ruleIndex": 1, "modRef": "archive-b"},
            ],
            "nativeCollection": {"info": {"name": "Wabbajack Example"}, "mods": deepcopy(self.native_mods)},
            "nativeModMap": [
                {"nativeIndex": 0, "modRef": "archive-a"},
                {"nativeIndex": 1, "modRef": "archive-b"},
            ],
            "nativeModRules": [],
        }
        self.profile_entries = [
            {"modRef": "profile-member-a", "enabled": True, "priority": 0},
        ]

    def test_wabbajack_native_collection_uses_archive_catalog_not_profile_rows(self):
        entries, archive_to_profile = collection_transfer._native_collection_member_entries(
            self.collection_info, self.profile_entries, self.mods,
            {"archive-a": self.native_mods[0], "archive-b": self.native_mods[1]},
        )

        self.assertEqual([item["modRef"] for item in entries], ["archive-a", "archive-b"])
        self.assertEqual([item["collectionRuleType"] for item in entries], ["requires", "requires"])
        self.assertEqual([item["collectionRulePhase"] for item in entries], [0, 1])
        self.assertEqual(archive_to_profile, {"archive-a": "profile-member-a"})

    def test_profile_import_membership_remains_separate_from_wabbajack_collection_members(self):
        manifest = {
            "mods": list(self.mods.values()),
            "profiles": [{"id": "profile", "mods": deepcopy(self.profile_entries)}],
        }
        selected_profile_entries, indexed_mods = collection_transfer._extract_profile_members(manifest)
        collection_entries, _mapping = collection_transfer._native_collection_member_entries(
            self.collection_info, selected_profile_entries, indexed_mods,
            {"archive-a": self.native_mods[0], "archive-b": self.native_mods[1]},
        )

        self.assertEqual([item["modRef"] for item in selected_profile_entries], ["profile-member-a"])
        self.assertEqual([item["modRef"] for item in collection_entries], ["archive-a", "archive-b"])


    def test_wabbajack_profile_priority_is_only_a_planned_overlap_candidate(self):
        profile_member_b = {
            "id": "profile-member-b", "name": "Profile Folder B", "version": "2.0",
            "archive": {"fileName": "Archive-B.7z", "sizeBytes": 200},
            "identifiers": {"nexusModId": 20, "nexusFileId": 200,
                           "other": {"wabbajackArchiveRefs": ["archive-b"]}},
            "extensions": {"wabbajack": {
                "profileMember": True, "archiveRefs": ["archive-b"],
                "archiveIndexes": [1], "sourceFolderName": "Profile Folder B",
                "archiveIdentityAmbiguous": False,
            }},
        }
        profile_records = [self.mods["profile-member-a"], profile_member_b]
        profile_entries = [
            {"modRef": "profile-member-a", "enabled": True, "priority": 4},
            {"modRef": "profile-member-b", "enabled": True, "priority": 9},
        ]
        native_mods = deepcopy(self.native_mods)
        native_map = [
            {"nativeIndex": 0, "modRef": "archive-a"},
            {"nativeIndex": 1, "modRef": "archive-b"},
        ]

        directives = [
            {"$type": "FromArchive", "To": "mods/Profile Folder A/meshes/shared.nif"},
            {"$type": "FromArchive", "To": "mods/Profile Folder B/meshes/SHARED.NIF"},
        ]
        archive_rows = [
            {"archiveIndex": 0, "archiveHash": "hash-a", "fileName": "Archive-A.7z"},
            {"archiveIndex": 1, "archiveHash": "hash-b", "fileName": "Archive-B.7z"},
        ]
        rules, diagnostics = collection_transfer._wabbajack_native_mod_order_rules(
            profile_entries, profile_records, native_mods, native_map,
            game_id="skyrimse", directives=directives, archive_rows=archive_rows,
        )

        # These are planned Wabbajack destinations, not proof of actual Vortex
        # staging contents. They may only produce a candidate diagnostic.
        self.assertEqual(rules, [])
        self.assertEqual(diagnostics["orderMappedMembers"], 2)
        self.assertEqual(diagnostics["nativeModRulesGenerated"], 0)
        self.assertEqual(diagnostics["fileOverlapPairCount"], 1)
        self.assertEqual(diagnostics["mappingStrategy"], "planned-shared-mod-relative-file-paths-only")
        self.assertFalse(diagnostics["rulesReadyForApplication"])
        self.assertEqual(diagnostics["fileEvidenceStage"], "planned_wabbajack_directive_targets_only")
        self.assertEqual(diagnostics["candidateNativeMemberPairCount"], 1)
        self.assertEqual(diagnostics["fileOverlapPairs"][0]["sharedPathCount"], 1)


    def test_current_wabbajack_output_directives_are_included_in_planned_path_inventory(self):
        profile_member_b = deepcopy(self.mods["profile-member-a"])
        profile_member_b.update({"id": "profile-member-b", "name": "Profile Folder B"})
        profile_member_b["extensions"]["wabbajack"].update({
            "archiveRefs": ["archive-b"], "archiveIndexes": [1], "sourceFolderName": "Profile Folder B",
        })
        rules, diagnostics = collection_transfer._wabbajack_native_mod_order_rules(
            [
                {"modRef": "profile-member-a", "enabled": True, "priority": 0},
                {"modRef": "profile-member-b", "enabled": True, "priority": 1},
            ],
            [self.mods["profile-member-a"], profile_member_b],
            deepcopy(self.native_mods),
            [{"nativeIndex": 0, "modRef": "archive-a"}, {"nativeIndex": 1, "modRef": "archive-b"}],
            game_id="skyrimse",
            directives=[
                {"$type": "TransformedTexture, Wabbajack.Lib", "To": "mods/Profile Folder A/textures/shared.dds"},
                {"$type": "MergedPatch, Wabbajack.Lib", "To": "mods/Profile Folder B/textures/SHARED.DDS"},
                {"$type": "PropertyFile, Wabbajack.Lib", "To": "mods/Profile Folder A/textures/property-output.dds"},
            ],
        )

        self.assertEqual(rules, [])
        self.assertEqual(diagnostics["fileProducingDirectives"], 3)
        self.assertEqual(diagnostics["ignoredDirectiveTypes"], 0)
        self.assertEqual(diagnostics["fileOverlapPairCount"], 1)
        self.assertEqual(diagnostics["candidateNativeMemberPairCount"], 1)

    def test_unknown_mod_output_directive_makes_that_folder_inventory_incomplete(self):
        profile_member_b = deepcopy(self.mods["profile-member-a"])
        profile_member_b.update({"id": "profile-member-b", "name": "Profile Folder B"})
        profile_member_b["extensions"]["wabbajack"].update({
            "archiveRefs": ["archive-b"], "archiveIndexes": [1], "sourceFolderName": "Profile Folder B",
        })
        rules, diagnostics = collection_transfer._wabbajack_native_mod_order_rules(
            [
                {"modRef": "profile-member-a", "enabled": True, "priority": 0},
                {"modRef": "profile-member-b", "enabled": True, "priority": 1},
            ],
            [self.mods["profile-member-a"], profile_member_b],
            deepcopy(self.native_mods),
            [{"nativeIndex": 0, "modRef": "archive-a"}, {"nativeIndex": 1, "modRef": "archive-b"}],
            game_id="skyrimse",
            directives=[
                {"$type": "FromArchive", "To": "mods/Profile Folder A/meshes/shared.nif"},
                {"$type": "FromArchive", "To": "mods/Profile Folder B/meshes/shared.nif"},
                {"$type": "FutureDirective, Wabbajack.Lib", "To": "mods/Profile Folder B/meshes/generated.nif"},
            ],
        )

        self.assertEqual(rules, [])
        self.assertEqual(diagnostics["unknownOutputDirectiveCount"], 1)
        self.assertEqual(diagnostics["unknownOutputDirectiveTypes"], ["FutureDirective"])
        self.assertEqual(diagnostics["foldersWithUnknownOutputDirectives"], ["profile folder b"])
        self.assertEqual(diagnostics["fileOverlapPairCount"], 0)
        self.assertEqual(diagnostics["candidateNativeMemberPairCount"], 0)
        self.assertFalse(diagnostics["fileEvidenceCompleteForKnownFolders"])


    def test_wabbajack_priority_without_shared_files_does_not_create_rules(self):
        profile_member_b = deepcopy(self.mods["profile-member-a"])
        profile_member_b.update({"id": "profile-member-b", "name": "Profile Folder B"})
        profile_member_b["extensions"]["wabbajack"].update({
            "archiveRefs": ["archive-b"], "archiveIndexes": [1], "sourceFolderName": "Profile Folder B",
        })
        profile_records = [self.mods["profile-member-a"], profile_member_b]
        profile_entries = [
            {"modRef": "profile-member-a", "enabled": True, "priority": 0},
            {"modRef": "profile-member-b", "enabled": True, "priority": 1},
        ]
        rules, diagnostics = collection_transfer._wabbajack_native_mod_order_rules(
            profile_entries, profile_records, deepcopy(self.native_mods),
            [{"nativeIndex": 0, "modRef": "archive-a"}, {"nativeIndex": 1, "modRef": "archive-b"}],
            game_id="skyrimse",
            directives=[
                {"$type": "FromArchive", "To": "mods/Profile Folder A/meshes/only-a.nif"},
                {"$type": "FromArchive", "To": "mods/Profile Folder B/meshes/only-b.nif"},
            ],
        )
        self.assertEqual(rules, [])
        self.assertEqual(diagnostics["fileOverlapPairCount"], 0)
        self.assertEqual(diagnostics["nativeModRulesGenerated"], 0)

    def test_wabbajack_many_shared_files_collapse_to_one_planned_member_pair_candidate(self):
        profile_member_b = deepcopy(self.mods["profile-member-a"])
        profile_member_b.update({"id": "profile-member-b", "name": "Profile Folder B"})
        profile_member_b["extensions"]["wabbajack"].update({
            "archiveRefs": ["archive-b"], "archiveIndexes": [1], "sourceFolderName": "Profile Folder B",
        })
        directives = []
        for index in range(50):
            rel = f"meshes/shared-{index}.nif"
            directives.append({"$type": "FromArchive", "To": f"mods/Profile Folder A/{rel}"})
            directives.append({"$type": "PatchedFromArchive", "To": f"mods/Profile Folder B/{rel}"})
        rules, diagnostics = collection_transfer._wabbajack_native_mod_order_rules(
            [
                {"modRef": "profile-member-a", "enabled": True, "priority": 0},
                {"modRef": "profile-member-b", "enabled": False, "priority": 1},
            ],
            [self.mods["profile-member-a"], profile_member_b],
            deepcopy(self.native_mods),
            [{"nativeIndex": 0, "modRef": "archive-a"}, {"nativeIndex": 1, "modRef": "archive-b"}],
            game_id="skyrimse", directives=directives,
        )
        self.assertEqual(rules, [])
        self.assertEqual(diagnostics["fileOverlapPairs"][0]["sharedPathCount"], 50)
        self.assertEqual(diagnostics["candidateNativeMemberPairCount"], 1)
        self.assertEqual(diagnostics["nativeModRulesGenerated"], 0)
        self.assertFalse(diagnostics["rulesReadyForApplication"])
        self.assertFalse(any("only" in path for path in diagnostics["fileOverlapPairs"][0]["sharedPathExamples"]))

    def test_wabbajack_metadata_directives_do_not_create_file_overlap_rules(self):
        profile_member_b = deepcopy(self.mods["profile-member-a"])
        profile_member_b.update({"id": "profile-member-b", "name": "Profile Folder B"})
        profile_member_b["extensions"]["wabbajack"].update({
            "archiveRefs": ["archive-b"], "archiveIndexes": [1], "sourceFolderName": "Profile Folder B",
        })
        rules, diagnostics = collection_transfer._wabbajack_native_mod_order_rules(
            [
                {"modRef": "profile-member-a", "enabled": True, "priority": 0},
                {"modRef": "profile-member-b", "enabled": True, "priority": 1},
            ],
            [self.mods["profile-member-a"], profile_member_b],
            deepcopy(self.native_mods),
            [{"nativeIndex": 0, "modRef": "archive-a"}, {"nativeIndex": 1, "modRef": "archive-b"}],
            game_id="skyrimse",
            directives=[
                {"$type": "InlineFile", "To": "mods/Profile Folder A/meta.ini"},
                {"$type": "InlineFile", "To": "mods/Profile Folder B/meta.ini"},
            ],
        )
        self.assertEqual(rules, [])
        self.assertEqual(diagnostics["metadataDirectivesExcluded"], 2)

    def test_wabbajack_order_does_not_guess_shared_archive_profile_associations(self):
        second_profile = deepcopy(self.mods["profile-member-a"])
        second_profile["id"] = "profile-member-a-duplicate"
        profile_records = [self.mods["profile-member-a"], second_profile]
        profile_entries = [
            {"modRef": "profile-member-a", "enabled": True, "priority": 0},
            {"modRef": "profile-member-a-duplicate", "enabled": True, "priority": 1},
        ]
        rules, diagnostics = collection_transfer._wabbajack_native_mod_order_rules(
            profile_entries, profile_records, [self.native_mods[0]],
            [{"nativeIndex": 0, "modRef": "archive-a"}], game_id="skyrimse",
            directives=[
                {"$type": "FromArchive", "To": "mods/Profile Folder A/meshes/same.nif"},
            ],
        )
        self.assertEqual(rules, [])
        self.assertEqual(diagnostics["ambiguousArchiveMembers"], 1)
        self.assertEqual(diagnostics["orderMappedMembers"], 0)


    def test_post_install_staging_overlap_creates_one_profile_scoped_variant2_edge(self):
        profile_records = [
            {"id": "profile-a", "name": "MO2 A", "extensions": {"wabbajack": {
                "sourceFolderName": "MO2 A", "archiveRefs": ["archive-a"],
            }}},
            {"id": "profile-b", "name": "MO2 B", "extensions": {"wabbajack": {
                "sourceFolderName": "MO2 B", "archiveRefs": ["archive-b"],
            }}},
        ]
        profile_entries = [
            {"modRef": "profile-a", "enabled": True, "priority": 0},
            {"modRef": "profile-b", "enabled": True, "priority": 10},
        ]
        inventories = {
            "archive-a": {"complete": True, "files": {"Meshes/Shared.NIF", "textures/a.dds"}},
            "archive-b": {"complete": True, "files": {"meshes/shared.nif", "textures/b.dds"}},
        }
        relationships, diagnostics = collection_transfer._build_wabbajack_staging_variant2_relationships(
            profile_entries, profile_records,
            staging_inventory_by_archive_ref=inventories,
            target_mod_key_by_archive_ref={"archive-a": "target-a", "archive-b": "target-b"},
            portable_reference_by_archive_ref={
                "archive-a": {"fileExpression": "Archive-A"},
                "archive-b": {"fileExpression": "Archive-B"},
            },
        )
        self.assertEqual(len(relationships), 1)
        self.assertEqual(relationships[0]["type"], "after")
        self.assertEqual(relationships[0]["sourceModRef"], "archive-b")
        self.assertEqual(relationships[0]["targetModRef"], "archive-a")
        self.assertEqual(relationships[0]["variant"], 2)
        self.assertEqual(relationships[0]["sourcePriority"], 10)
        self.assertEqual(relationships[0]["targetPriority"], 0)
        self.assertEqual(relationships[0]["evidence"]["sharedPathCount"], 1)
        self.assertEqual(diagnostics["status"], "completed")
        self.assertEqual(diagnostics["variant2RelationshipsGenerated"], 1)

    def test_post_install_staging_overlap_suppresses_variant2_for_variant1_pair_only(self):
        profile_records = [
            {"id": "profile-a", "name": "MO2 A", "extensions": {"wabbajack": {
                "sourceFolderName": "MO2 A", "archiveRefs": ["archive-a"],
            }}},
            {"id": "profile-b", "name": "MO2 B", "extensions": {"wabbajack": {
                "sourceFolderName": "MO2 B", "archiveRefs": ["archive-b"],
            }}},
        ]
        entries = [
            {"modRef": "profile-a", "enabled": True, "priority": 0},
            {"modRef": "profile-b", "enabled": True, "priority": 1},
        ]
        inventories = {
            "archive-a": {"complete": True, "files": {"meshes/shared.nif"}},
            "archive-b": {"complete": True, "files": {"meshes/shared.nif"}},
        }
        base_kwargs = {
            "staging_inventory_by_archive_ref": inventories,
            "target_mod_key_by_archive_ref": {"archive-a": "target-a", "archive-b": "target-b"},
            "portable_reference_by_archive_ref": {
                "archive-a": {"fileExpression": "Archive-A"},
                "archive-b": {"fileExpression": "Archive-B"},
            },
        }
        rules, diag = collection_transfer._build_wabbajack_staging_variant2_relationships(
            entries, profile_records, **base_kwargs,
            existing_relationships=[{"type": "conflicts", "sourceModRef": "profile-b", "targetModRef": "profile-a"}],
        )
        self.assertEqual(len(rules), 1, "Conflict-only metadata must not suppress a real file overlap edge")
        rules, diag = collection_transfer._build_wabbajack_staging_variant2_relationships(
            entries, profile_records, **base_kwargs,
            existing_relationships=[{"type": "after", "sourceModRef": "profile-b", "targetModRef": "profile-a", "variant": 1}],
        )
        self.assertEqual(rules, [])
        self.assertEqual(diag["variant1PairsSuppressed"], 1)

    def test_post_install_staging_overlap_refuses_incomplete_or_ambiguous_evidence(self):
        records = [
            {"id": "profile-a", "name": "A", "extensions": {"wabbajack": {"sourceFolderName": "A", "archiveRefs": ["archive-a"]}}},
            {"id": "profile-b", "name": "B", "extensions": {"wabbajack": {"sourceFolderName": "B", "archiveRefs": ["archive-b"]}}},
        ]
        entries = [
            {"modRef": "profile-a", "enabled": True, "priority": 0},
            {"modRef": "profile-b", "enabled": True, "priority": 1},
        ]
        kwargs = {
            "target_mod_key_by_archive_ref": {"archive-a": "target-a", "archive-b": "target-b"},
            "portable_reference_by_archive_ref": {
                "archive-a": {"fileExpression": "A"}, "archive-b": {"fileExpression": "B"},
            },
        }
        rules, diag = collection_transfer._build_wabbajack_staging_variant2_relationships(
            entries, records,
            staging_inventory_by_archive_ref={
                "archive-a": {"complete": True, "files": {"meshes/shared.nif"}},
                "archive-b": {"complete": False, "files": {"meshes/shared.nif"}},
            }, **kwargs,
        )
        self.assertEqual(rules, [])
        self.assertEqual(diag["status"], "completed_with_gaps")
        # An archive reference claimed by two distinct MO2 profile members is
        # ambiguous even if a target inventory happens to exist for it.
        duplicate_records = records + [{
            "id": "profile-c", "name": "C", "extensions": {"wabbajack": {
                "sourceFolderName": "C", "archiveRefs": ["archive-a"],
            }},
        }]
        duplicate_entries = entries + [{"modRef": "profile-c", "enabled": True, "priority": 2}]
        rules, diag = collection_transfer._build_wabbajack_staging_variant2_relationships(
            duplicate_entries, duplicate_records,
            staging_inventory_by_archive_ref={
                "archive-a": {"complete": True, "files": {"meshes/shared.nif"}},
                "archive-b": {"complete": True, "files": {"meshes/shared.nif"}},
            }, **kwargs,
        )
        self.assertEqual(rules, [])
        self.assertEqual(diag["ambiguousArchiveRefs"], ["archive-a"])
        self.assertGreater(diag["ambiguousArchiveRefCount"], 0)

    def test_post_install_staging_overlap_respects_deactivated_selection_and_equal_priority(self):
        records = [
            {"id": "profile-a", "name": "A", "extensions": {"wabbajack": {"sourceFolderName": "A", "archiveRefs": ["archive-a"]}}},
            {"id": "profile-b", "name": "B", "extensions": {"wabbajack": {"sourceFolderName": "B", "archiveRefs": ["archive-b"]}}},
        ]
        inventories = {
            "archive-a": {"complete": True, "files": {"meshes/shared.nif"}},
            "archive-b": {"complete": True, "files": {"meshes/shared.nif"}},
        }
        kwargs = {
            "staging_inventory_by_archive_ref": inventories,
            "target_mod_key_by_archive_ref": {"archive-a": "target-a", "archive-b": "target-b"},
            "portable_reference_by_archive_ref": {
                "archive-a": {"fileExpression": "A"}, "archive-b": {"fileExpression": "B"},
            },
        }
        inactive_entries = [
            {"modRef": "profile-a", "enabled": True, "priority": 0},
            {"modRef": "profile-b", "enabled": False, "priority": 1},
        ]
        rules, diag = collection_transfer._build_wabbajack_staging_variant2_relationships(
            inactive_entries, records, **kwargs, include_deactivated=False,
        )
        self.assertEqual(rules, [])
        self.assertEqual(diag["profileMembersConsidered"], 1)
        rules, diag = collection_transfer._build_wabbajack_staging_variant2_relationships(
            inactive_entries, records, **kwargs, include_deactivated=True,
        )
        self.assertEqual(len(rules), 1)
        equal_entries = [dict(inactive_entries[0], priority=5), dict(inactive_entries[1], enabled=True, priority=5)]
        rules, diag = collection_transfer._build_wabbajack_staging_variant2_relationships(
            equal_entries, records, **kwargs, include_deactivated=True,
        )
        self.assertEqual(rules, [])
        self.assertEqual(diag["samePriorityPairsSkipped"], 1)


    def test_post_install_staging_overlap_skips_archives_with_same_source_folder_owner(self):
        records = [
            {"id": "profile-a", "name": "MO2 A", "extensions": {"wabbajack": {
                "sourceFolderName": "Same MO2 Folder", "archiveRefs": ["archive-a"],
            }}},
            {"id": "profile-b", "name": "MO2 A duplicate member", "extensions": {"wabbajack": {
                "sourceFolderName": "same mo2 folder", "archiveRefs": ["archive-b"],
            }}},
        ]
        entries = [
            {"modRef": "profile-a", "enabled": True, "priority": 0},
            {"modRef": "profile-b", "enabled": True, "priority": 1},
        ]
        rules, diagnostics = collection_transfer._build_wabbajack_staging_variant2_relationships(
            entries, records,
            staging_inventory_by_archive_ref={
                "archive-a": {"complete": True, "files": {"meshes/shared.nif"}},
                "archive-b": {"complete": True, "files": {"meshes/shared.nif"}},
            },
            target_mod_key_by_archive_ref={"archive-a": "target-a", "archive-b": "target-b"},
            portable_reference_by_archive_ref={
                "archive-a": {"fileExpression": "Archive-A"},
                "archive-b": {"fileExpression": "Archive-B"},
            },
        )
        self.assertEqual(rules, [])
        self.assertEqual(diagnostics["actualOverlapPairCount"], 0)

    def test_staging_inventory_refuses_symlink_root_and_marks_nested_links_incomplete(self):
        with tempfile.TemporaryDirectory(prefix="mmt-wj-staging-") as temp_dir:
            base = Path(temp_dir)
            actual = base / "actual"
            actual.mkdir()
            (actual / "meshes").mkdir()
            (actual / "meshes" / "shared.nif").write_bytes(b"data")
            (actual / "meta.ini").write_text("ignored", encoding="utf-8")
            inventory = collection_transfer._scan_vortex_staging_mod_files(actual)
            self.assertTrue(inventory["complete"])
            self.assertEqual(inventory["files"], {"meshes/shared.nif"})

            root_link = base / "root-link"
            nested_link = actual / "external-link"
            outside = base / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("not scanned", encoding="utf-8")
            try:
                root_link.symlink_to(actual, target_is_directory=True)
                nested_link.symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("Symlink creation is not supported on this platform")
            root_result = collection_transfer._scan_vortex_staging_mod_files(root_link)
            self.assertFalse(root_result["complete"])
            self.assertIn("staging_path_contains_reparse_point", root_result["scanErrors"])
            nested_result = collection_transfer._scan_vortex_staging_mod_files(actual)
            self.assertFalse(nested_result["complete"])
            self.assertGreater(nested_result["skippedReparsePoints"], 0)
            self.assertNotIn("external-link/secret.txt", nested_result["files"])

    def test_wabbajack_membership_rows_get_unique_hints_without_changing_portable_identity(self):
        entries = [
            {"modRef": "archive-a"},
            {"modRef": "archive-b"},
        ]
        rules = [
            {"type": "requires", "reference": {
                "idHint": "same-old-hint", "repo": {"repository": "nexus", "modId": "10", "fileId": "100"},
            }},
            {"type": "requires", "reference": {
                "idHint": "same-old-hint", "repo": {"repository": "nexus", "modId": "20", "fileId": "200"},
            }},
        ]
        keys = collection_transfer._ensure_unique_wabbajack_membership_row_keys(rules, entries)
        self.assertEqual(len(keys), 2)
        self.assertEqual(len(set(keys)), 2)
        self.assertNotEqual(keys[0], "same-old-hint")
        self.assertNotEqual(keys[0], keys[1])
        self.assertEqual(rules[0]["reference"]["repo"]["modId"], "10")
        self.assertEqual(rules[1]["reference"]["repo"]["modId"], "20")

    def test_wabbajack_membership_rows_reject_duplicate_installed_mod_ids(self):
        entries = [{"modRef": "archive-a"}, {"modRef": "archive-b"}]
        rules = [
            {"type": "requires", "reference": {"id": "same-installed-mod", "idHint": "same-installed-mod"}},
            {"type": "requires", "reference": {"id": "same-installed-mod", "idHint": "same-installed-mod"}},
        ]
        with self.assertRaisesRegex(collection_transfer.CollectionTransferError, "same installed Vortex mod record"):
            collection_transfer._ensure_unique_wabbajack_membership_row_keys(rules, entries)

    def test_wabbajack_membership_row_hint_avoids_existing_vortex_mod_id_collision(self):
        entries = [{"modRef": "archive-a"}]
        expected_hint = collection_transfer._vortex_collection_member_id_hint("archive-a")
        rules = [{
            "type": "requires",
            "reference": {
                "idHint": "stale-hint",
                "repo": {"repository": "nexus", "modId": "10", "fileId": "100"},
            },
        }]

        keys = collection_transfer._ensure_unique_wabbajack_membership_row_keys(
            rules, entries, reserved_local_ids={expected_hint},
        )

        self.assertEqual(len(keys), 1)
        self.assertNotEqual(keys[0], expected_hint)
        self.assertEqual(keys[0], expected_hint + "-2")
        self.assertEqual(rules[0]["reference"]["idHint"], keys[0])
        self.assertEqual(rules[0]["reference"]["repo"], {
            "repository": "nexus", "modId": "10", "fileId": "100",
        })

    def test_vortex_profile_collection_uses_profile_entries_and_preserves_no_archive_aliases(self):
        info = deepcopy(self.collection_info)
        info["origin"] = "vortex-profile"
        entries, archive_to_profile = collection_transfer._native_collection_member_entries(
            info, self.profile_entries, self.mods,
            {"archive-a": self.native_mods[0], "archive-b": self.native_mods[1]},
        )
        self.assertEqual([item["modRef"] for item in entries], ["profile-member-a"])
        self.assertEqual(archive_to_profile, {})

    def test_incomplete_wabbajack_rule_map_is_rejected_instead_of_dropping_members(self):
        info = deepcopy(self.collection_info)
        info["ruleMap"] = info["ruleMap"][:1]
        with self.assertRaisesRegex(collection_transfer.CollectionTransferError, "does not cover every"):
            collection_transfer._native_collection_member_entries(
                info, self.profile_entries, self.mods,
                {"archive-a": self.native_mods[0], "archive-b": self.native_mods[1]},
            )


if __name__ == "__main__":
    unittest.main()
