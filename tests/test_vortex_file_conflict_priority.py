# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import io
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mo2_vortex_bridge.mod_order import vortex_rules_to_mo2_order
from mo2_vortex_bridge.companion import EXPORT_FORMAT, vortex_export_to_manifest
from mo2_vortex_bridge.vortex_files import (
    VortexStateFile, discover_vortex_state_file, vortex_state_to_export,
    _build_vortex_file_conflict_analysis,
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
    def test_file_inventory_logs_exact_shared_paths_only_at_debug(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            left = root / "left"
            right = root / "right"
            (left / "meshes").mkdir(parents=True)
            (right / "meshes").mkdir(parents=True)
            (left / "meshes" / "shared.nif").write_bytes(b"left")
            (right / "meshes" / "shared.nif").write_bytes(b"right")
            info_stream = io.StringIO()
            debug_stream = io.StringIO()
            logger = logging.Logger("test.vortex-file-inventory-logging", level=logging.DEBUG)
            info_handler = logging.StreamHandler(info_stream)
            info_handler.setLevel(logging.INFO)
            debug_handler = logging.StreamHandler(debug_stream)
            debug_handler.setLevel(logging.DEBUG)
            logger.addHandler(info_handler)
            logger.addHandler(debug_handler)
            try:
                result = _build_vortex_file_conflict_analysis({
                    "left": {"folder": left, "name": "Left Mod", "modTypeId": "game",
                             "fileOverrides": ["meshes/shared.nif"]},
                    "right": {"folder": right, "name": "Right Mod", "modTypeId": "game",
                              "fileOverrides": []},
                }, logger)
            finally:
                logger.removeHandler(info_handler)
                logger.removeHandler(debug_handler)
                info_handler.close()
                debug_handler.close()
            self.assertEqual(result["pairs"][0]["sharedFileCount"], 1)
            self.assertNotIn("meshes/shared.nif", info_stream.getvalue())
            self.assertIn("meshes/shared.nif", debug_stream.getvalue())
            self.assertNotIn("_sharedPaths", result["pairs"][0])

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

    def test_vortex_source_uses_shared_classifier_for_overrides_when_manifest_has_no_pair_owners(self):
        analysis = {
            "status": "complete", "deploymentEvidenceAvailable": True,
            "pairs": [_pair(
                leftDeploymentWinsCount=0, rightDeploymentWinsCount=0,
                deploymentUnresolvedCount=0,
            )],
        }
        records = {
            "left-ref": self._source_record("left-ref", "vortex-a"),
            "right-ref": self._source_record("right-ref", "vortex-b"),
        }
        pairs = _vortex_source_file_conflict_pairs(
            analysis, records, {"left-ref", "right-ref"},
            {"left-ref": "target-left", "right-ref": "target-right"}, LOGGER,
        )
        self.assertEqual(pairs, {("left-ref", "right-ref")})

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

    def _export_conflicts(self, root, mods, *, files=None, deployment=None, include_deactivated=False):
        """Export a Vortex profile; ``mods`` maps key -> (type, enabled, overrides)."""
        user_data, staging, game_root = root / "userdata", root / "staging", root / "game"
        user_data.mkdir()
        (game_root / "Data").mkdir(parents=True)
        for key in mods:
            for relative in (files or {}).get(key, ["meshes/shared.nif"]):
                target = staging / key / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(key.encode())
        if deployment is not None:
            (game_root / "Data" / "vortex.deployment.json").write_text(json.dumps({"files": [
                {"relPath": relative, "source": source} for relative, source in deployment.items()
            ]}), encoding="utf-8")
        records = {}
        for key, (mod_type, _enabled, overrides) in mods.items():
            records[key] = {"id": key, "installationPath": key, "state": "installed",
                            "fileOverrides": overrides, "attributes": {"customFileName": key}}
            if mod_type is not None:
                records[key]["type"] = mod_type
        state = {
            "persistent": {
                "mods": {"skyrimse": records},
                "profiles": {"profile-id": {"name": "Active", "gameId": "skyrimse", "modState": {
                    key: {"enabled": enabled} for key, (_type, enabled, _overrides) in mods.items()
                }}},
            },
            "settings": {
                "gameMode": {"current": "skyrimse", "discovered": {"skyrimse": {"path": str(game_root)}}},
                "profiles": {"activeProfileId": "profile-id"},
                "mods": {"installPath": {"skyrimse": str(staging)}},
            },
        }
        snapshot = VortexStateFile(
            path=user_data / "snapshot.json", root=user_data, kind="test",
            modified_at=datetime.now(timezone.utc), age_seconds=0,
        )
        return vortex_state_to_export(
            state, LOGGER, "skyrimse", "profile-id", snapshot, include_fomod=False,
            include_dependencies=False, include_mod_rules=True,
            include_deactivated_mods=include_deactivated,
        )["fileConflictAnalysis"]

    def _mo2_order(self, analysis, *keys):
        """Return the resulting MO2 order; the last mod wins file conflicts."""
        records = {f"{key}-ref": _mod(key, key) for key in keys}
        ordered, stats = vortex_rules_to_mo2_order(
            [{"modRef": f"{key}-ref", "targetName": key, "priority": index, "enabled": True}
             for index, key in enumerate(keys)],
            records, LOGGER, matching_rows=MATCHING_ROWS, active_profile_refs=set(records),
            source_to_target={f"{key}-ref": key for key in keys},
            file_conflict_analysis=analysis,
        )
        return [item["targetName"] for item in ordered], stats

    def test_mods_of_the_default_type_are_compared_and_ordered(self):
        # Vortex stores "" for every ordinary mod; that used to skip the check.
        for mod_type in ("", None):
            for winner in ("a", "b"):
                with self.subTest(mod_type=mod_type, winner=winner), tempfile.TemporaryDirectory() as temp:
                    analysis = self._export_conflicts(Path(temp), {
                        key: (mod_type, True, ["meshes/shared.nif"] if key == winner else [])
                        for key in ("a", "b")
                    })
                    self.assertEqual(analysis["status"], "complete")
                    self.assertEqual(len(analysis["pairs"]), 1)
                    order, stats = self._mo2_order(analysis, "a", "b")
                    self.assertEqual(order[-1], winner)
                    self.assertEqual(stats["fileConflictPairsApplied"], 1)

    def test_deployed_winner_decides_the_mo2_order(self):
        for winner in ("a", "b"):
            with self.subTest(winner=winner), tempfile.TemporaryDirectory() as temp:
                analysis = self._export_conflicts(
                    Path(temp), {"a": ("", True, []), "b": ("", True, [])},
                    deployment={"meshes/shared.nif": winner},
                )
                self.assertTrue(analysis["deploymentEvidenceAvailable"])
                order, stats = self._mo2_order(analysis, "a", "b")
                self.assertEqual(order[-1], winner)
                self.assertEqual(stats["fileConflictPairsAppliedFromDeployment"], 1)

    def test_contradictory_deployed_winners_never_become_a_global_order(self):
        with tempfile.TemporaryDirectory() as temp:
            shared = ["meshes/one.nif", "meshes/two.nif"]
            analysis = self._export_conflicts(
                Path(temp), {"a": ("", True, shared), "b": ("", True, [])},
                files={"a": shared, "b": shared},
                deployment={"meshes/one.nif": "a", "meshes/two.nif": "b"},
            )
        order, stats = self._mo2_order(analysis, "a", "b")
        self.assertEqual(order, ["a", "b"])
        self.assertEqual(stats["fileConflictPairsMixedWinners"], 1)
        self.assertEqual(stats["fileConflictPairsApplied"], 0)

    def test_one_special_mod_type_does_not_hide_default_type_conflicts(self):
        with tempfile.TemporaryDirectory() as temp:
            analysis = self._export_conflicts(
                Path(temp), {
                    "a": ("", True, []), "b": ("", True, []),
                    "x": ("dinput", True, []), "y": ("dinput", True, ["meshes/shared.nif"]),
                },
                deployment={"meshes/shared.nif": "a"},
            )
        # Different types go to different folders and are never compared.
        self.assertEqual({(pair["leftVortexModId"], pair["rightVortexModId"]) for pair in analysis["pairs"]},
                         {("a", "b"), ("x", "y")})
        self.assertEqual(analysis["deployment"]["status"], "valid")
        order, stats = self._mo2_order(analysis, "a", "b", "y", "x")
        self.assertGreater(order.index("a"), order.index("b"))
        # The default manifest says nothing about "dinput"; its override decides.
        self.assertGreater(order.index("y"), order.index("x"))
        self.assertEqual(stats["fileConflictPairsApplied"], 2)
        self.assertEqual(stats["fileConflictPairsAppliedFromDeployment"], 1)

    def test_disabled_mods_are_not_part_of_the_conflict_check(self):
        with tempfile.TemporaryDirectory() as temp:
            analysis = self._export_conflicts(
                Path(temp), {"a": ("", True, []), "b": ("", False, [])}, include_deactivated=True,
            )
        self.assertEqual(analysis["scannedMods"], 1)
        self.assertEqual(analysis["pairs"], [])

    def test_profile_without_enabled_mods_reports_no_comparison(self):
        with tempfile.TemporaryDirectory() as temp:
            analysis = self._export_conflicts(Path(temp), {"a": ("", False, [])})
        self.assertEqual(analysis["status"], "not_comparable_no_active_mods")

    def test_common_files_do_not_use_up_the_pair_limit(self):
        keys = [f"m{index}" for index in range(6)]
        files = {key: ["fomod/info.xml"] for key in keys}
        files["m4"] = files["m5"] = ["fomod/info.xml", "meshes/shared.nif"]
        with tempfile.TemporaryDirectory() as temp, \
                patch("mo2_vortex_bridge.vortex_files._MAX_VORTEX_FILE_CONFLICT_PAIRS", 3):
            analysis = self._export_conflicts(
                Path(temp), {key: ("", True, []) for key in keys}, files=files,
            )
        self.assertTrue(analysis["pairLimitReached"])
        self.assertIn(("m4", "m5"), {
            (pair["leftVortexModId"], pair["rightVortexModId"]) for pair in analysis["pairs"]
        })

    def test_file_conflict_analysis_survives_vortex_companion_conversion(self):
        analysis = {"status": "complete", "scannedMods": 2, "fileEntries": 3,
                    "pairs": [_pair()]}
        manifest, _members = vortex_export_to_manifest({
            "format": EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "profile", "name": "Active"},
            "activeOnly": True,
            "mods": [{"id": key, "name": name, "enabled": True, "archiveName": f"{name}.zip",
                      "version": "1.0", "modTypeId": ""}
                     for key, name in (("vortex-a", "Mod A"), ("vortex-b", "Mod B"))],
            "fileConflictAnalysis": analysis,
        }, LOGGER)
        converted = manifest["extensions"]["vortexExport"]["fileConflictAnalysis"]
        records = {record["id"]: record for record in manifest["mods"]}
        ref_a, ref_b = records
        # Local Vortex keys never enter the package; the pair names package refs.
        expected_pair = {**_pair(), "leftModRef": ref_a, "rightModRef": ref_b}
        del expected_pair["leftVortexModId"], expected_pair["rightVortexModId"]
        self.assertEqual(converted, {**analysis, "pairs": [expected_pair]})
        self.assertNotIn("vortex-a", json.dumps(manifest))

        # Both destinations must still find the two mods of the pair.
        _ordered, stats = vortex_rules_to_mo2_order(
            [{"modRef": ref, "targetName": record["name"], "priority": index, "enabled": True}
             for index, (ref, record) in enumerate(records.items())],
            records, LOGGER, matching_rows=MATCHING_ROWS, active_profile_refs=set(records),
            source_to_target={ref: record["name"] for ref, record in records.items()},
            file_conflict_analysis=converted,
        )
        self.assertEqual(stats["fileConflictPairsApplied"], 1)
        self.assertEqual([item["modRef"] for item in _ordered], [ref_b, ref_a])
        self.assertEqual(
            _vortex_source_file_conflict_pairs(
                converted, records, set(records), {ref_a: "target-a", ref_b: "target-b"}, LOGGER,
            ),
            {(ref_a, ref_b)},
        )


if __name__ == "__main__":
    unittest.main()
