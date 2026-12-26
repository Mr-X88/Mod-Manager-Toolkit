from __future__ import annotations

import io
import logging
import unittest

from mo2_vortex_bridge.order_evidence import (
    build_priority_overlap_evidence,
    classify_explicit_file_winner_evidence,
    normalize_relative_order_path,
    log_order_pair_decision, log_order_scan_summary,
)


class PriorityOverlapEvidenceContractTests(unittest.TestCase):
    def test_normalizes_case_and_separators_but_rejects_traversal(self):
        self.assertEqual(normalize_relative_order_path(r"Meshes\\Shared.NIF"), "meshes/shared.nif")
        self.assertEqual(normalize_relative_order_path("./Textures//Wood.DDS"), "textures/wood.dds")
        self.assertEqual(normalize_relative_order_path("../outside/file.nif"), "")
        self.assertEqual(normalize_relative_order_path("/absolute/file.nif"), "")
        self.assertEqual(normalize_relative_order_path("C:/absolute/file.nif"), "")

    def test_equivalent_source_evidence_produces_identical_pairwise_results(self):
        # Profile Transfer and Collections adapters may use different IDs, but
        # the same normalized inventories and priorities must yield the same
        # winner/loser/path result once expressed in the shared contract.
        common = [
            {"ref": "low", "ownerRef": "low", "enabled": True, "priority": 2,
             "complete": True, "files": {"Meshes/Shared.NIF", "textures/a.dds"}},
            {"ref": "high", "ownerRef": "high", "enabled": True, "priority": 9,
             "complete": True, "files": {"meshes/shared.nif", "textures/b.dds"}},
        ]
        profile_transfer = build_priority_overlap_evidence(common)
        collection = build_priority_overlap_evidence([
            {**common[0], "ref": "archive-low", "ownerRef": "member-low", "aliases": ["archive-low", "member-low"]},
            {**common[1], "ref": "archive-high", "ownerRef": "member-high", "aliases": ["archive-high", "member-high"]},
        ])
        self.assertEqual(len(profile_transfer["pairs"]), 1)
        self.assertEqual(len(collection["pairs"]), 1)
        left = profile_transfer["pairs"][0]
        right = collection["pairs"][0]
        self.assertEqual((left["winnerPriority"], left["loserPriority"], left["sharedPaths"]),
                         (right["winnerPriority"], right["loserPriority"], right["sharedPaths"]))
        self.assertEqual(left["sharedPaths"], ("meshes/shared.nif",))

    def test_three_mod_overlap_produces_all_pairs_not_a_blanket_chain(self):
        result = build_priority_overlap_evidence([
            {"ref": "a", "enabled": True, "priority": 1, "complete": True, "files": {"shared.nif"}},
            {"ref": "b", "enabled": True, "priority": 5, "complete": True, "files": {"shared.nif"}},
            {"ref": "c", "enabled": True, "priority": 9, "complete": True, "files": {"shared.nif"}},
        ])
        actual = {(item["winnerRef"], item["loserRef"]) for item in result["pairs"]}
        self.assertEqual(actual, {("b", "a"), ("c", "a"), ("c", "b")})

    def test_same_owner_does_not_create_an_edge_between_multiple_archives(self):
        result = build_priority_overlap_evidence([
            {"ref": "archive-a1", "ownerRef": "member-a", "enabled": True, "priority": 1,
             "complete": True, "files": {"shared.nif"}},
            {"ref": "archive-a2", "ownerRef": "member-a", "enabled": True, "priority": 2,
             "complete": True, "files": {"shared.nif"}},
        ])
        self.assertEqual(result["pairs"], [])
        self.assertEqual(result["overlapPairCount"], 0)

    def test_deactivated_is_opt_in_and_unknown_activation_never_qualifies(self):
        records = [
            {"ref": "active", "enabled": True, "priority": 1, "complete": True, "files": {"same.nif"}},
            {"ref": "inactive", "enabled": False, "priority": 2, "complete": True, "files": {"same.nif"}},
            {"ref": "unknown", "priority": 3, "complete": True, "files": {"same.nif"}},
        ]
        self.assertEqual(build_priority_overlap_evidence(records)["pairs"], [])
        opted_in = build_priority_overlap_evidence(records, include_deactivated=True)
        self.assertEqual([(item["winnerRef"], item["loserRef"]) for item in opted_in["pairs"]],
                         [("inactive", "active")])

    def test_conflict_alias_does_not_suppress_but_explicit_order_alias_does(self):
        records = [
            {"ref": "archive-a", "ownerRef": "member-a", "aliases": ["archive-a", "member-a"],
             "enabled": True, "priority": 1, "complete": True, "files": {"same.nif"}},
            {"ref": "archive-b", "ownerRef": "member-b", "aliases": ["archive-b", "member-b"],
             "enabled": True, "priority": 2, "complete": True, "files": {"same.nif"}},
        ]
        # Conflict records are not included in the suppression set by adapters.
        conflict_only = build_priority_overlap_evidence(records)
        self.assertEqual(len(conflict_only["pairs"]), 1)
        explicit = build_priority_overlap_evidence(records, suppressed_pairs=[("member-a", "member-b")])
        self.assertEqual(explicit["pairs"], [])
        self.assertEqual(explicit["suppressedPairs"][0]["winnerRef"], "archive-b")

    def test_invalid_priorities_and_incomplete_inventories_fail_closed(self):
        result = build_priority_overlap_evidence([
            {"ref": "a", "enabled": True, "priority": True, "complete": True, "files": {"same.nif"}},
            {"ref": "b", "enabled": True, "priority": 2, "complete": False, "files": {"same.nif"}},
            {"ref": "c", "enabled": True, "priority": 3, "complete": True, "files": {"same.nif"}},
        ])
        self.assertEqual(result["pairs"], [])
        self.assertEqual(result["missingPriorityRecords"], 1)
        self.assertEqual(result["incompleteRecords"], 1)

    def test_explicit_file_winner_contract_accepts_one_consistent_side(self):
        evidence = classify_explicit_file_winner_evidence({
            "inventoryComplete": True, "sharedFileCount": 3,
            "leftWinsCount": 3, "rightWinsCount": 0,
            "bothOverrideCount": 0, "unresolvedCount": 0,
        })
        self.assertEqual(evidence["status"], "resolved")
        self.assertEqual(evidence["winnerSide"], "left")
        self.assertEqual(evidence["sharedFileCount"], 3)

    def test_explicit_file_winner_contract_preserves_partial_direction_for_graph_confirmation(self):
        evidence = classify_explicit_file_winner_evidence({
            "inventoryComplete": True, "sharedFileCount": 3,
            "leftWinsCount": 2, "rightWinsCount": 0,
            "bothOverrideCount": 0, "unresolvedCount": 1,
        })
        self.assertEqual(evidence["status"], "partial")
        self.assertEqual(evidence["winnerSide"], "left")
        self.assertEqual(evidence["unresolvedCount"], 1)

    def test_explicit_file_winner_contract_rejects_mixed_and_double_winners(self):
        mixed = classify_explicit_file_winner_evidence({
            "inventoryComplete": True, "sharedFileCount": 3,
            "leftWinsCount": 1, "rightWinsCount": 1,
            "bothOverrideCount": 0, "unresolvedCount": 1,
        })
        double = classify_explicit_file_winner_evidence({
            "inventoryComplete": True, "sharedFileCount": 2,
            "leftWinsCount": 0, "rightWinsCount": 0,
            "bothOverrideCount": 2, "unresolvedCount": 0,
        })
        self.assertEqual(mixed["status"], "mixed")
        self.assertEqual(double["status"], "mixed")

    def test_explicit_file_winner_contract_fails_closed_for_partial_or_malformed_counts(self):
        incomplete = classify_explicit_file_winner_evidence({
            "inventoryComplete": False, "sharedFileCount": 1,
            "leftWinsCount": 1, "rightWinsCount": 0,
            "bothOverrideCount": 0, "unresolvedCount": 0,
        })
        malformed = classify_explicit_file_winner_evidence({
            "inventoryComplete": True, "sharedFileCount": 2,
            "leftWinsCount": True, "rightWinsCount": 0,
            "bothOverrideCount": 0, "unresolvedCount": 1,
        })
        inconsistent = classify_explicit_file_winner_evidence({
            "inventoryComplete": True, "sharedFileCount": 2,
            "leftWinsCount": 1, "rightWinsCount": 0,
            "bothOverrideCount": 0, "unresolvedCount": 0,
        })
        self.assertEqual(incomplete["status"], "incomplete")
        self.assertEqual(malformed["status"], "invalid")
        self.assertEqual(inconsistent["reason"], "counts_do_not_cover_shared_files")

    def test_duplicate_reference_is_never_resolved_by_input_order_or_validity(self):
        result = build_priority_overlap_evidence([
            {"ref": "duplicate", "enabled": True, "priority": None, "complete": True, "files": {"same.nif"}},
            {"ref": "DUPLICATE", "enabled": True, "priority": 2, "complete": True, "files": {"same.nif"}},
            {"ref": "other", "enabled": True, "priority": 3, "complete": True, "files": {"same.nif"}},
        ])
        self.assertEqual(result["pairs"], [])
        self.assertEqual(result["duplicateReferences"], ("duplicate",))


class OrderEvidenceLoggingTests(unittest.TestCase):
    def test_pair_paths_are_debug_only_and_info_contains_compact_result(self):
        info_stream = io.StringIO()
        debug_stream = io.StringIO()
        logger = logging.Logger("test.order-evidence-logging", level=logging.DEBUG)
        info_handler = logging.StreamHandler(info_stream)
        info_handler.setLevel(logging.INFO)
        debug_handler = logging.StreamHandler(debug_stream)
        debug_handler.setLevel(logging.DEBUG)
        logger.addHandler(info_handler)
        logger.addHandler(debug_handler)
        try:
            log_order_pair_decision(
                logger, source="profile-transfer", left="Low Mod", right="High Mod",
                winner="High Mod", loser="Low Mod", winner_priority=20, loser_priority=10,
                shared_paths=["meshes/shared.nif", "textures/shared.dds"],
                result="applied_profile_scoped_variant2",
                evidence={"inventoryStage": "post_install_vortex_staging"},
            )
            log_order_scan_summary(
                logger, source="profile-transfer", status="completed",
                inventories_scanned=2, pairs_considered=1, pairs_applied=1,
            )
        finally:
            logger.removeHandler(info_handler)
            logger.removeHandler(debug_handler)
            info_handler.close()
            debug_handler.close()

        info_text = info_stream.getvalue()
        debug_text = debug_stream.getvalue()
        self.assertIn("winner=High Mod", info_text)
        self.assertIn("winner_priority=20", info_text)
        self.assertIn("shared_paths=2", info_text)
        self.assertIn("result=applied_profile_scoped_variant2", info_text)
        self.assertNotIn("meshes/shared.nif", info_text)
        self.assertNotIn("textures/shared.dds", info_text)
        self.assertIn("meshes/shared.nif", debug_text)
        self.assertIn("textures/shared.dds", debug_text)
        self.assertIn("inventories=2", info_text)
        self.assertIn("applied=1", info_text)


if __name__ == "__main__":
    unittest.main()
