# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from mo2_vortex_bridge.mod_order import vortex_rules_to_mo2_order
from mo2_vortex_bridge.companion import EXPORT_FORMAT, vortex_export_to_manifest
from mo2_vortex_bridge.vortex_files import (
    VortexStateFile, discover_vortex_state_file, vortex_state_to_export,
)
from mo2_vortex_bridge.vortex_direct import (
    _vortex_source_file_conflict_pairs, _vortex_order_rule_edge_verification,
)

LOGGER = logging.getLogger("test.vortex-file-conflict-priority")
LOGGER.addHandler(logging.NullHandler())
MATCHING_ROWS = [["name", "version"], ["archive_filename"]]


def _mod(key: str, name: str, *, rules=None):
    return {
        "id": key,
        "name": name,
        "version": "1.0",
        "archive": {"fileName": f"{name}.zip", "format": "zip"},
        "identifiers": {"other": {"vortexModKey": key}},
        "extensions": {"vortex": {
            "modAttributes": {"customFileName": name, "modName": name, "fileName": f"{name}.zip"},
            "modRules": rules or [],
        }},
    }


def _pair(left="vortex-a", right="vortex-b", **overrides):
    value = {
        "leftVortexModId": left,
        "rightVortexModId": right,
        "leftName": "Mod A",
        "rightName": "Mod B",
        "modTypeId": "unmanaged",
        "sharedFileCount": 2,
        "leftWinsCount": 2,
        "rightWinsCount": 0,
        "bothOverrideCount": 0,
        "unresolvedCount": 0,
        "inventoryComplete": True,
        "sampleFiles": ["meshes/shared.nif", "textures/shared.dds"],
    }
    value.update(overrides)
    return value


class VortexFileConflictPriorityTests(unittest.TestCase):
    def _source_record(self, source_ref, vortex_key):
        return {
            "id": source_ref,
            "name": source_ref,
            "identifiers": {"other": {"vortexModKey": vortex_key}},
            "extensions": {"vortex": {"vortexModKey": vortex_key}},
        }

    def _source_pairs(self, pair, *, mapped=None, duplicate_key=False):
        left_key = str(pair.get("leftVortexModId") or "vortex-a")
        right_key = str(pair.get("rightVortexModId") or "vortex-b")
        records = {
            "left-ref": self._source_record("left-ref", left_key),
            "right-ref": self._source_record("right-ref", right_key),
        }
        if duplicate_key:
            records["duplicate-ref"] = self._source_record("duplicate-ref", left_key)
            mapped = {"left-ref", "right-ref", "duplicate-ref"}
        return _vortex_source_file_conflict_pairs(
            {"status": "complete", "pairs": [pair]}, records,
            mapped if mapped is not None else {"left-ref", "right-ref"},
            {"left-ref": "target-left", "right-ref": "target-right",
             **({"duplicate-ref": "target-duplicate"} if duplicate_key else {})},
            LOGGER,
        )

    def test_vortex_source_file_analysis_maps_left_side_winner_to_target_pair(self):
        self.assertEqual(self._source_pairs(_pair()), {("left-ref", "right-ref")})

    def test_vortex_source_file_analysis_maps_right_side_winner_to_target_pair(self):
        pair = _pair(leftWinsCount=0, rightWinsCount=2)
        self.assertEqual(self._source_pairs(pair), {("right-ref", "left-ref")})

    def test_vortex_source_mixed_tied_and_unresolved_file_pairs_are_not_global_edges(self):
        pair = _pair(leftWinsCount=1, rightWinsCount=1, unresolvedCount=0)
        self.assertEqual(self._source_pairs(pair), set())
        pair = _pair(leftWinsCount=1, bothOverrideCount=1)
        self.assertEqual(self._source_pairs(pair), set())
        pair = _pair(leftWinsCount=1, unresolvedCount=1)
        self.assertEqual(self._source_pairs(pair), set())

    def test_vortex_source_incomplete_inventory_is_not_used_for_global_edge(self):
        self.assertEqual(self._source_pairs(_pair(inventoryComplete=False)), set())

    def test_vortex_source_pair_requires_unique_source_keys_and_both_mapped_endpoints(self):
        self.assertEqual(self._source_pairs(_pair(), duplicate_key=True), set())
        self.assertEqual(self._source_pairs(_pair(), mapped={"left-ref"}), set())

    def test_vortex_source_pair_is_skipped_when_both_mods_match_same_target(self):
        records = {
            "left-ref": self._source_record("left-ref", "source-left"),
            "right-ref": self._source_record("right-ref", "source-right"),
        }
        pairs = _vortex_source_file_conflict_pairs(
            {"status": "complete", "pairs": [_pair()]}, records,
            {"left-ref", "right-ref"},
            {"left-ref": "same-target", "right-ref": "same-target"}, LOGGER,
        )
        self.assertEqual(pairs, set())

    def test_order_rule_readback_accepts_equivalent_before_representation(self):
        expected = {
            "target-a": [{"type": "after", "reference": {"id": "target-b"}}],
            "target-b": [],
        }
        actual = {
            "target-a": {"rules": []},
            "target-b": {"rules": [{"type": "before", "reference": {"id": "target-a"}}]},
        }
        verification = _vortex_order_rule_edge_verification(
            expected, actual, actual_available=True,
        )
        self.assertEqual(verification["expected_count"], 1)
        self.assertEqual(verification["verified_count"], 1)
        self.assertEqual(verification["missing"], [])
        self.assertEqual(verification["unexpected"], [])

    def test_order_rule_readback_reports_missing_direct_pair_edge(self):
        expected = {
            "target-a": [{"type": "after", "reference": {"id": "target-b"}}],
            "target-b": [],
        }
        actual = {"target-a": {"rules": []}, "target-b": {"rules": []}}
        verification = _vortex_order_rule_edge_verification(
            expected, actual, actual_available=True,
        )
        self.assertEqual(verification["expected_count"], 1)
        self.assertEqual(verification["verified_count"], 0)
        self.assertEqual(verification["missing"], ["target-a -> target-b [<global>]"])

    def _sort(self, a, b, pair, *, a_rules=None, b_rules=None):
        mods = {
            "a-ref": _mod("vortex-a", "Mod A", rules=a_rules),
            "b-ref": _mod("vortex-b", "Mod B", rules=b_rules),
        }
        matched = [
            {"modRef": "a-ref", "targetName": "MO2 Mod A"},
            {"modRef": "b-ref", "targetName": "MO2 Mod B"},
        ]
        return vortex_rules_to_mo2_order(
            matched, mods, LOGGER, matching_rows=MATCHING_ROWS,
            active_profile_refs={"a-ref", "b-ref"},
            file_conflict_analysis={"status": "complete", "pairs": [pair]},
        )

    def test_consistent_actual_file_winner_becomes_higher_mo2_priority(self):
        ordered, stats = self._sort("a-ref", "b-ref", _pair())
        self.assertEqual([item["modRef"] for item in ordered], ["b-ref", "a-ref"])
        self.assertEqual(stats["fileConflictEdgesApplied"], 1)
        self.assertEqual(stats["fileConflictPairsApplied"], 1)

    def test_mixed_file_winners_are_not_flattened_to_one_global_priority(self):
        pair = _pair(leftWinsCount=1, rightWinsCount=1, unresolvedCount=0)
        ordered, stats = self._sort("a-ref", "b-ref", pair)
        self.assertEqual([item["modRef"] for item in ordered], ["a-ref", "b-ref"])
        self.assertEqual(stats["fileConflictPairsMixedWinners"], 1)
        self.assertEqual(stats["fileConflictEdgesApplied"], 0)

    def test_unresolved_shared_files_need_a_matching_global_direction(self):
        pair = _pair(leftWinsCount=1, unresolvedCount=1)
        ordered, stats = self._sort("a-ref", "b-ref", pair)
        self.assertEqual([item["modRef"] for item in ordered], ["a-ref", "b-ref"])
        self.assertEqual(stats["fileConflictPairsUnresolved"], 1)
        self.assertEqual(stats["fileConflictEdgesApplied"], 0)

    def test_explicit_global_rule_can_confirm_file_winner_but_not_contradict_it(self):
        # Vortex A after B means A has the higher MO2 priority. A is also the
        # explicit file winner, so the file analysis confirms rather than adds
        # a duplicate edge.
        a_after_b = [{"type": "after", "reference": {
            "id": "vortex-b", "customFileName": "Mod B", "version": "1.0",
        }}]
        ordered, stats = self._sort(
            "a-ref", "b-ref", _pair(leftWinsCount=1, unresolvedCount=1), a_rules=a_after_b,
        )
        self.assertEqual([item["modRef"] for item in ordered], ["b-ref", "a-ref"])
        self.assertEqual(stats["fileConflictPairsConfirmedByGlobalRules"], 1)
        self.assertEqual(stats["fileConflictEdgesApplied"], 0)

    def test_file_winner_conflicting_with_global_rule_is_not_flattened(self):
        # A after B makes A the global winner, while a per-file override says
        # B wins. MO2 has only one global priority, so the pair is not flattened.
        a_after_b = [{"type": "after", "reference": {
            "id": "vortex-b", "customFileName": "Mod B", "version": "1.0",
        }}]
        pair = _pair(leftWinsCount=0, rightWinsCount=1, unresolvedCount=1)
        ordered, stats = self._sort(
            "a-ref", "b-ref", pair, a_rules=a_after_b,
        )
        self.assertEqual([item["modRef"] for item in ordered], ["b-ref", "a-ref"])
        self.assertEqual(stats["fileConflictPairsMixedWinners"], 1)
        self.assertEqual(stats["fileConflictEdgesApplied"], 0)

    def test_file_scoped_rule_prevents_pair_from_being_flattened_globally(self):
        a_file_rule = [{"type": "after", "reference": {
            "id": "vortex-b", "customFileName": "Mod B", "version": "1.0",
            "file": "meshes/shared.nif",
        }}]
        pair = _pair(leftWinsCount=2, rightWinsCount=0, unresolvedCount=0)
        ordered, stats = self._sort(
            "a-ref", "b-ref", pair, a_rules=a_file_rule,
        )
        self.assertEqual([item["modRef"] for item in ordered], ["a-ref", "b-ref"])
        self.assertEqual(stats["rulesSkippedFileScoped"], 1)
        self.assertEqual(stats["fileConflictEdgesApplied"], 0)
        self.assertEqual(stats["fileConflictPairsMixedWinners"], 1)

    def test_file_winner_edge_overrides_conflicting_weak_requirement(self):
        b_requires_a = [{"type": "requires", "reference": {
            "id": "vortex-a", "customFileName": "Mod A", "version": "1.0",
        }}]
        pair = _pair(leftWinsCount=2, rightWinsCount=0, unresolvedCount=0)
        ordered, stats = self._sort("a-ref", "b-ref", pair, b_rules=b_requires_a)
        self.assertEqual([item["modRef"] for item in ordered], ["b-ref", "a-ref"])
        self.assertEqual(stats["requirementsOverriddenByStrongerConstraints"], 1)
        self.assertEqual(stats["fileConflictEdgesApplied"], 1)

    def test_nexus_mod_page_requirement_creates_common_graph_edge_without_version_metadata(self):
        required = _mod("vortex-a", "Required Mod")
        required["identifiers"]["nexusModId"] = "100"
        required["version"] = None
        dependent = _mod("vortex-b", "Dependent Mod")
        dependent["identifiers"]["nexusModId"] = "200"
        dependent["nexusModPageRequirements"] = {
            "status": "fetched", "gameId": "1",
            "nexusRequirements": [{
                "gameId": "1", "modId": "100", "modName": "Required Mod",
                "externalRequirement": False,
            }],
            "dlcRequirements": [],
        }
        matched = [
            {"modRef": "b-ref", "targetName": "MO2 Dependent Mod"},
            {"modRef": "a-ref", "targetName": "MO2 Required Mod"},
        ]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, {"a-ref": required, "b-ref": dependent}, LOGGER,
            matching_rows=[["nexus_mod_id"]], active_profile_refs={"a-ref", "b-ref"},
            file_conflict_analysis={"status": "not_requested", "pairs": []},
        )
        self.assertEqual([item["modRef"] for item in ordered], ["a-ref", "b-ref"])
        self.assertEqual(stats["nexusModPageRequirementsAnalyzed"], 1)
        self.assertEqual(stats["nexusModPageRequirementEdges"], 1)
        self.assertEqual(stats["requirementEdgesApplied"], 1)

    def test_nexus_file_requirement_creates_edge_only_for_exact_current_file_id(self):
        required = _mod("vortex-a", "Required Mod")
        required["identifiers"].update({"nexusModId": "100", "nexusFileId": "1001"})
        required["version"] = None
        required["nexusFileRequirements"] = {
            "status": "fetched", "gameDomain": "skyrimspecialedition",
            "nexusFileId": "1001", "fileVersionId": "91001",
            "materializedStatus": "fetched", "materializedRanges": {"dependencies": []},
            "rangesStatus": "fetched", "ranges": {"dependency_definitions": []},
        }
        dependent = _mod("vortex-b", "Dependent Mod")
        dependent["identifiers"].update({"nexusModId": "200", "nexusFileId": "2001"})
        dependent["nexusFileRequirements"] = {
            "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "2001",
            "fileVersionId": "92001",
            "materializedRanges": {"dependencies": [{
                "definition_id": "definition-1", "mod_id": "100", "version_id": "91001", "mod_file_id": "501",
            }]},
        }
        matched = [
            {"modRef": "b-ref", "targetName": "MO2 Dependent Mod"},
            {"modRef": "a-ref", "targetName": "MO2 Required Mod"},
        ]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, {"a-ref": required, "b-ref": dependent}, LOGGER,
            matching_rows=[["nexus_mod_id"]], active_profile_refs={"a-ref", "b-ref"},
            file_conflict_analysis={"status": "not_requested", "pairs": []},
            game_id="skyrimse",
        )
        self.assertEqual([item["modRef"] for item in ordered], ["a-ref", "b-ref"])
        self.assertEqual(stats["nexusFileRequirementsAnalyzed"], 1)
        self.assertEqual(stats["nexusFileRequirementEdges"], 1)
        self.assertEqual(stats["requirementEdgesApplied"], 1)

    def test_multiple_active_nexus_file_or_alternatives_do_not_create_false_global_edge(self):
        required_a = _mod("vortex-a", "Required A")
        required_a["identifiers"].update({"nexusModId": "100", "nexusFileId": "1001"})
        required_a["nexusFileRequirements"] = {
            "status": "fetched", "nexusFileId": "1001", "fileVersionId": "91001",
            "gameDomain": "skyrimspecialedition", "materializedStatus": "fetched",
            "materializedRanges": {"dependencies": []}, "rangesStatus": "fetched",
            "ranges": {"dependency_definitions": []},
        }
        required_c = _mod("vortex-c", "Required C")
        required_c["identifiers"].update({"nexusModId": "300", "nexusFileId": "3001"})
        required_c["nexusFileRequirements"] = {
            "status": "fetched", "nexusFileId": "3001", "fileVersionId": "93001",
            "gameDomain": "skyrimspecialedition", "materializedStatus": "fetched",
            "materializedRanges": {"dependencies": []}, "rangesStatus": "fetched",
            "ranges": {"dependency_definitions": []},
        }
        dependent = _mod("vortex-b", "Dependent Mod")
        dependent["identifiers"].update({"nexusModId": "200", "nexusFileId": "2001"})
        dependent["nexusFileRequirements"] = {
            "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "2001",
            "fileVersionId": "92001",
            "materializedRanges": {"dependencies": [
                {"definition_id": "definition-1", "mod_id": "100", "version_id": "91001", "mod_file_id": "501"},
                {"definition_id": "definition-1", "mod_id": "300", "version_id": "93001", "mod_file_id": "502"},
            ]},
        }
        matched = [
            {"modRef": "c-ref", "targetName": "MO2 Required C"},
            {"modRef": "b-ref", "targetName": "MO2 Dependent Mod"},
            {"modRef": "a-ref", "targetName": "MO2 Required A"},
        ]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, {"a-ref": required_a, "b-ref": dependent, "c-ref": required_c}, LOGGER,
            matching_rows=[["nexus_mod_id"]], active_profile_refs={"a-ref", "b-ref", "c-ref"},
            file_conflict_analysis={"status": "not_requested", "pairs": []},
            game_id="skyrimse",
        )
        self.assertEqual([item["modRef"] for item in ordered], ["c-ref", "b-ref", "a-ref"])
        self.assertEqual(stats["nexusFileRequirementEdges"], 0)
        self.assertEqual(stats["requirementEdgesApplied"], 0)
        self.assertEqual(stats["nexusFileRequirementsAnalyzed"], 1)
        self.assertEqual(stats["requirementsSkippedForCycle"], 0)

    def test_incomplete_file_inventory_never_creates_global_priority(self):
        pair = _pair(inventoryComplete=False)
        ordered, stats = self._sort("a-ref", "b-ref", pair)
        self.assertEqual([item["modRef"] for item in ordered], ["a-ref", "b-ref"])
        self.assertEqual(stats["fileConflictPairsIncompleteInventory"], 1)

    def test_explicit_full_state_backup_keeps_vortex_user_data_root_for_staging_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp) / "VortexProfile"
            backup_dir = user_data / "temp" / "state_backups_full"
            backup_dir.mkdir(parents=True)
            state_file = backup_dir / "state.json"
            state_file.write_text(
                '{"persistent":{"mods":{"skyrimse":{}}}}', encoding="utf-8",
            )
            snapshot = discover_vortex_state_file(explicit_file=state_file)
            self.assertEqual(snapshot.root, user_data.resolve())

    def test_actual_staging_scan_builds_pairwise_shared_file_override_index(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "userdata"
            staging = root / "staging"
            user_data.mkdir()
            folder_a = staging / "a"
            folder_b = staging / "b"
            (folder_a / "meshes").mkdir(parents=True)
            (folder_b / "meshes").mkdir(parents=True)
            (folder_a / "meshes" / "shared.nif").write_bytes(b"A")
            (folder_b / "meshes" / "shared.nif").write_bytes(b"B")
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "vortex-a": {
                            "id": "vortex-a", "installationPath": "a", "type": "unmanaged",
                            "fileOverrides": ["meshes/shared.nif"],
                            "attributes": {"customFileName": "Mod A"},
                        },
                        "vortex-b": {
                            "id": "vortex-b", "installationPath": "b", "type": "unmanaged",
                            "attributes": {"customFileName": "Mod B"},
                        },
                    }},
                    "profiles": {"profile-id": {
                        "name": "Active", "gameId": "skyrimse",
                        "modState": {"vortex-a": {"enabled": True}, "vortex-b": {"enabled": True}},
                    }},
                },
                "settings": {
                    "gameMode": {"current": "skyrimse"},
                    "profiles": {"activeProfileId": "profile-id"},
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                },
            }
            snapshot = VortexStateFile(
                path=user_data / "snapshot.json", root=user_data, kind="test",
                modified_at=datetime.now(timezone.utc), age_seconds=0,
            )
            exported = vortex_state_to_export(
                state, LOGGER, "skyrimse", "profile-id", snapshot,
                include_fomod=False, include_dependencies=False, include_mod_rules=True,
            )
            analysis = exported["fileConflictAnalysis"]
            self.assertEqual(analysis["status"], "complete")
            self.assertEqual(len(analysis["pairs"]), 1)
            pair = analysis["pairs"][0]
            self.assertEqual(pair["sharedFileCount"], 1)
            self.assertEqual(pair["leftWinsCount"], 1)
            self.assertEqual(pair["unresolvedCount"], 0)

    def test_mod_rules_inventory_scans_without_file_overrides_and_uses_active_deployment_winners(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "userdata"
            staging = root / "staging"
            game_root = root / "game"
            user_data.mkdir()
            folder_a = staging / "a"
            folder_b = staging / "b"
            (folder_a / "meshes").mkdir(parents=True)
            (folder_b / "meshes").mkdir(parents=True)
            (folder_a / "meshes" / "shared.nif").write_bytes(b"A")
            (folder_b / "meshes" / "shared.nif").write_bytes(b"B")
            data_dir = game_root / "Data"
            data_dir.mkdir(parents=True)
            (data_dir / "vortex.deployment.json").write_text(
                '{"files":[{"relPath":"meshes/shared.nif","source":"a"}]}',
                encoding="utf-8",
            )
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "vortex-a": {
                            "id": "vortex-a", "installationPath": "a", "type": "unmanaged",
                            "attributes": {"customFileName": "Mod A"},
                        },
                        "vortex-b": {
                            "id": "vortex-b", "installationPath": "b", "type": "unmanaged",
                            "attributes": {"customFileName": "Mod B"},
                        },
                    }},
                    "profiles": {"profile-id": {
                        "name": "Active", "gameId": "skyrimse",
                        "modState": {"vortex-a": {"enabled": True}, "vortex-b": {"enabled": True}},
                    }},
                },
                "settings": {
                    "gameMode": {
                        "current": "skyrimse",
                        "discovered": {"skyrimse": {"path": str(game_root)}},
                    },
                    "profiles": {"activeProfileId": "profile-id"},
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                },
            }
            snapshot = VortexStateFile(
                path=user_data / "snapshot.json", root=user_data, kind="test",
                modified_at=datetime.now(timezone.utc), age_seconds=0,
            )
            exported = vortex_state_to_export(
                state, LOGGER, "skyrimse", "profile-id", snapshot,
                include_fomod=False, include_dependencies=False, include_mod_rules=True,
            )
            analysis = exported["fileConflictAnalysis"]
            self.assertEqual(analysis["status"], "complete")
            self.assertFalse(analysis["explicitFileOverridesDeclared"])
            self.assertTrue(analysis["deploymentEvidenceAvailable"])
            self.assertEqual(analysis["deployment"]["status"], "valid")
            self.assertEqual(len(analysis["pairs"]), 1)
            pair = analysis["pairs"][0]
            self.assertEqual(pair["sharedFileCount"], 1)
            self.assertEqual(pair["leftWinsCount"], 0)
            self.assertEqual(pair["unresolvedCount"], 1)
            self.assertEqual(pair["leftDeploymentWinsCount"], 1)
            self.assertEqual(pair["rightDeploymentWinsCount"], 0)
            self.assertEqual(pair["deploymentUnresolvedCount"], 0)
            self.assertEqual(
                _vortex_source_file_conflict_pairs(
                    analysis,
                    {"a-ref": self._source_record("a-ref", "vortex-a"),
                     "b-ref": self._source_record("b-ref", "vortex-b")},
                    {"a-ref", "b-ref"},
                    {"a-ref": "target-a", "b-ref": "target-b"},
                    LOGGER,
                ),
                {("a-ref", "b-ref")},
            )

    def test_deployment_manifest_from_non_active_profile_is_not_used_as_winner_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "userdata"
            staging = root / "staging"
            game_root = root / "game"
            user_data.mkdir()
            for name in ("a", "b"):
                folder = staging / name / "meshes"
                folder.mkdir(parents=True)
                (folder / "shared.nif").write_bytes(name.encode())
            data_dir = game_root / "Data"
            data_dir.mkdir(parents=True)
            (data_dir / "vortex.deployment.json").write_text(
                '{"files":[{"relPath":"meshes/shared.nif","source":"a"}]}',
                encoding="utf-8",
            )
            state = {
                "persistent": {
                    "mods": {"skyrimse": {
                        "vortex-a": {"id": "vortex-a", "installationPath": "a", "type": "unmanaged"},
                        "vortex-b": {"id": "vortex-b", "installationPath": "b", "type": "unmanaged"},
                    }},
                    "profiles": {"profile-id": {"gameId": "skyrimse", "modState": {
                        "vortex-a": {"enabled": True}, "vortex-b": {"enabled": True},
                    }}},
                },
                "settings": {
                    "gameMode": {"current": "skyrimse", "discovered": {"skyrimse": {"path": str(game_root)}}},
                    "profiles": {"activeProfileId": "other-profile"},
                    "mods": {"installPath": {"skyrimse": str(staging)}},
                },
            }
            snapshot = VortexStateFile(
                path=user_data / "snapshot.json", root=user_data, kind="test",
                modified_at=datetime.now(timezone.utc), age_seconds=0,
            )
            analysis = vortex_state_to_export(
                state, LOGGER, "skyrimse", "profile-id", snapshot,
                include_fomod=False, include_dependencies=False, include_mod_rules=True,
            )["fileConflictAnalysis"]
            self.assertEqual(analysis["status"], "complete")
            self.assertFalse(analysis["deploymentEvidenceAvailable"])
            self.assertEqual(analysis["deployment"]["status"], "selected_profile_is_not_active")
            self.assertEqual(analysis["pairs"][0]["unresolvedCount"], 1)
            self.assertEqual(
                self._source_pairs(analysis["pairs"][0]), set(),
                "A stale/non-active deployment must not decide global order",
            )

    def test_file_conflict_analysis_survives_vortex_companion_conversion(self):
        analysis = {"status": "complete", "scannedMods": 2, "fileEntries": 3,
                    "pairs": [_pair()]}
        manifest, _members = vortex_export_to_manifest({
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "profile", "name": "Active"},
            "activeOnly": True,
            "mods": [{"id": "vortex-a", "name": "Mod A", "enabled": True,
                      "archiveName": "Mod A.zip", "version": "1.0", "modTypeId": "unmanaged"}],
            "fileConflictAnalysis": analysis,
        }, None, LOGGER)
        self.assertEqual(
            manifest["extensions"]["vortexExport"]["fileConflictAnalysis"], analysis,
        )


if __name__ == "__main__":
    unittest.main()
