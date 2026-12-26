# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Value comparison of the read-back. Complete CLI transfers: test_vortex_write_methods.py."""
import unittest

from mo2_vortex_bridge.vortex_direct import _vortex_expected_value_matches


class VortexCliReadbackTests(unittest.TestCase):
    def test_metadata_comparison_reconstructs_nested_cli_array_paths(self):
        expected = {
            "status": "fetched",
            "nexusRequirements": [
                {"modId": "46311", "modName": "HIMBO Core"},
                {"modId": "46311", "modName": "HIMBO Refits"},
            ],
            "primaryFileIds": ["731729", "723288"],
            "pagination": {"totalCount": 2, "fetchedCount": 2},
        }
        cli_flattened = {
            "status": "fetched",
            "nexusRequirements": {
                "0": {"modId": "46311", "modName": "HIMBO Core"},
                "1": {"modId": "46311", "modName": "HIMBO Refits"},
            },
            "primaryFileIds": {"0": "731729", "1": "723288"},
            "pagination": {"totalCount": 2, "fetchedCount": 2},
        }
        self.assertTrue(_vortex_expected_value_matches(expected, cli_flattened))

    def test_metadata_comparison_accepts_omitted_empty_arrays_from_vortex_flattening(self):
        # Empty lists and dictionaries do not generate state.v2/--get leaf
        # rows, so the decoded read-back may omit these keys entirely.
        expected = {
            "status": "lookup_failed",
            "nexusRequirements": [],
            "dlcRequirements": [],
            "nexusModFiles": [],
            "primaryFileIds": [],
            "pagination": {"fetchedCount": 0},
            "mod": {},
        }
        actual = {
            "status": "lookup_failed",
            "pagination": {"fetchedCount": 0},
        }
        self.assertTrue(_vortex_expected_value_matches(expected, actual))
        self.assertTrue(_vortex_expected_value_matches([], None))

    def test_metadata_comparison_still_rejects_nonempty_or_unexpected_arrays(self):
        expected_empty = {"nexusRequirements": []}
        self.assertFalse(_vortex_expected_value_matches(
            expected_empty, {"nexusRequirements": [{"modId": "46311"}]}
        ))
        expected_nonempty = {"nexusRequirements": [{"modId": "46311"}]}
        self.assertFalse(_vortex_expected_value_matches(expected_nonempty, {}))

    def test_metadata_comparison_does_not_hide_missing_or_reordered_array_entries(self):
        expected = {"requirements": [{"modId": "10"}, {"modId": "20"}]}
        missing = {"requirements": {"0": {"modId": "10"}}}
        reordered = {"requirements": {"0": {"modId": "20"}, "1": {"modId": "10"}}}
        sparse = {"requirements": {"0": {"modId": "10"}, "2": {"modId": "20"}}}
        self.assertFalse(_vortex_expected_value_matches(expected, missing))
        self.assertFalse(_vortex_expected_value_matches(expected, reordered))
        self.assertFalse(_vortex_expected_value_matches(expected, sparse))


if __name__ == "__main__":
    unittest.main()
