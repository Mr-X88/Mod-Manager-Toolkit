# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import unittest

from mo2_vortex_bridge.transfer_gui import (
    _selection_for_transfer_target,
    _separator_option_states,
)


class TransferSeparatorControlTests(unittest.TestCase):
    def test_create_and_cleanup_controls_are_disabled_for_vortex_targets(self):
        for target in ("Vortex", "vortex"):
            with self.subTest(target=target):
                self.assertEqual(_separator_option_states(target, False), (False, False))
                self.assertEqual(_separator_option_states(target, True), (False, False))

    def test_create_separator_control_is_enabled_for_mo2_target(self):
        self.assertEqual(_separator_option_states("MO2", False), (True, True))

    def test_cleanup_is_disabled_when_requirement_separators_are_enabled(self):
        self.assertEqual(_separator_option_states("MO2", True), (True, False))

    def test_vortex_target_forces_both_mo2_only_options_off_in_transfer_selection(self):
        selected = {
            "requires_separators": True,
            "clean_all_separators": True,
            "mod_files": True,
        }
        result = _selection_for_transfer_target(selected, "Vortex")
        self.assertFalse(result["requires_separators"])
        self.assertFalse(result["clean_all_separators"])
        self.assertTrue(result["mod_files"])
        self.assertTrue(selected["requires_separators"])
        self.assertTrue(selected["clean_all_separators"])

    def test_mo2_target_preserves_requirement_option_and_enforces_mutual_exclusion(self):
        selected = {"requires_separators": True, "clean_all_separators": True}
        result = _selection_for_transfer_target(selected, "MO2")
        self.assertTrue(result["requires_separators"])
        self.assertFalse(result["clean_all_separators"])


if __name__ == "__main__":
    unittest.main()
