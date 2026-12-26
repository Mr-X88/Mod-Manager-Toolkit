"""Tests for the explicit native Vortex profile-rule enforcement boundary."""
# SPDX-License-Identifier: GPL-3.0-or-later.
from __future__ import annotations

import unittest

from mo2_vortex_bridge.profile_rule_support import (
    PROFILE_RELATIONSHIP_FEATURE_PATH,
    VORTEX_PROFILE_RULES_UPSTREAM_ISSUE,
    build_profile_rule_enforcement_status,
)


class ProfileRuleSupportTests(unittest.TestCase):
    def test_order_rules_are_reported_as_stored_but_not_enforced(self):
        result = build_profile_rule_enforcement_status(3, 5)
        self.assertEqual(result["profileScopedOrderRulesStored"], 3)
        self.assertEqual(result["profileScopedRelationshipCount"], 5)
        self.assertEqual(result["profileRelationshipFeaturePath"], PROFILE_RELATIONSHIP_FEATURE_PATH)
        self.assertEqual(result["profileOrderEnforcementStatus"], "stored_only_stock_sorter_unsupported")
        self.assertFalse(result["nativeProfileSorterSupported"])
        self.assertFalse(result["nativeProfileSorterEnforced"])
        self.assertIn("NOT enforced", result["profileOrderEnforcementWarning"])
        self.assertIn(VORTEX_PROFILE_RULES_UPSTREAM_ISSUE, result["profileOrderEnforcementWarning"])

    def test_non_order_relationships_are_reported_as_metadata_only(self):
        result = build_profile_rule_enforcement_status(0, 2)
        self.assertEqual(result["profileOrderEnforcementStatus"], "metadata_only_stock_sorter_unsupported")
        self.assertIn("not enforced", result["profileOrderEnforcementWarning"])

    def test_empty_relationship_set_has_no_warning(self):
        result = build_profile_rule_enforcement_status(0, 0)
        self.assertEqual(result["profileOrderEnforcementStatus"], "no_profile_relationships")
        self.assertEqual(result["profileOrderEnforcementWarning"], "")

    def test_invalid_and_boolean_counts_fail_closed(self):
        result = build_profile_rule_enforcement_status(True, "unknown")
        self.assertEqual(result["profileScopedOrderRulesStored"], 0)
        self.assertEqual(result["profileScopedRelationshipCount"], 0)
        self.assertEqual(result["profileOrderEnforcementStatus"], "no_profile_relationships")


if __name__ == "__main__":
    unittest.main()
