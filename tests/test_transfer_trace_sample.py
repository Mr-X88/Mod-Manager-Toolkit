# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import unittest

from mo2_vortex_bridge.vortex_direct import (
    _first_alphabetical_active_sample, _log_transfer_sample_trace, _trace_record_identity,
)


class TransferTraceSampleTests(unittest.TestCase):
    def test_uses_alphabetically_first_explicitly_active_mod_not_priority_order(self):
        entries = [
            {"modRef": "zeta-ref", "enabled": True, "priority": 0},
            {"modRef": "disabled-ref", "enabled": False, "priority": 1},
            {"modRef": "alpha-ref", "enabled": True, "priority": 2},
            {"modRef": "unknown-ref", "enabled": None, "priority": 3},
        ]
        records = {
            "zeta-ref": {
                "id": "zeta-ref", "name": "Zeta Mod", "version": "1.0",
                "archive": {"fileName": "Zeta.7z", "format": "7z"},
                "identifiers": {"nexusModId": 10, "nexusFileId": 11,
                                "other": {"vortexModKey": "zeta-vortex-key"}},
                "extensions": {"vortex": {"modAttributes": {"customFileName": "Zeta Mod"}}},
            },
            "disabled-ref": {"id": "disabled-ref", "name": "A Disabled"},
            "alpha-ref": {
                "id": "alpha-ref", "name": "Alpha Folder", "version": "2.0",
                "archive": {"fileName": "Alpha.7z", "format": "7z"},
                "identifiers": {"nexusModId": 20, "nexusFileId": 21,
                                "other": {"vortexModKey": "alpha-vortex-key"}},
                "extensions": {"vortex": {"modAttributes": {"customFileName": "(A) Alpha Mod"}}},
            },
            "unknown-ref": {"id": "unknown-ref", "name": "A Unknown"},
        }
        sample = _first_alphabetical_active_sample(entries, records)
        self.assertIsNotNone(sample)
        self.assertEqual(sample["modRef"], "alpha-ref")
        self.assertEqual(sample["sortName"], "(A) Alpha Mod")
        self.assertEqual(sample["profileEntryIndex"], 2)
        self.assertEqual(sample["sourceIdentity"]["nexusModId"], 20)
        self.assertEqual(sample["sourceIdentity"]["nexusFileId"], 21)
        self.assertEqual(sample["sourceIdentity"]["vortexModKey"], "alpha-vortex-key")
        self.assertEqual(sample["sourceIdentity"]["allIdentifiers"]["nexusModId"], 20)
        self.assertEqual(sample["sourceIdentity"]["allIdentifiers"]["nexusFileId"], 21)

    def test_uses_active_profile_membership_when_export_omits_activation_status(self):
        entries = [
            {"modRef": "z-ref", "enabled": None, "priority": 0},
            {"modRef": "a-ref", "enabled": None, "priority": 1},
        ]
        records = {
            "z-ref": {"id": "z-ref", "name": "Z Mod"},
            "a-ref": {"id": "a-ref", "name": "A Mod"},
        }
        sample = _first_alphabetical_active_sample(entries, records)
        self.assertEqual(sample["modRef"], "a-ref")
        self.assertTrue(sample["activeStatusInferredFromProfileMembership"])

    def test_mo2_to_vortex_trace_is_saved_for_end_of_run_debug_append(self):
        logger = logging.getLogger("test.mo2-to-vortex-final-trace")
        logger.handlers.clear()
        logger.setLevel(logging.INFO)
        sample = {
            "targetKey": "alpha-target",
            "sortName": "(A) Alpha",
            "sourceProfile": "Source",
            "sourceIdentity": {"name": "(A) Alpha", "nexusModId": 123},
            "enabled": True,
            "profileEntryIndex": 0,
            "matchingRows": [["name", "version"]],
            "matchingResult": {"candidateCount": 1, "candidateKeys": ["alpha-target"]},
            "preparedTarget": {"name": "Alpha"},
        }
        _log_transfer_sample_trace(
            logger, sample, {"name": "Alpha", "id": "alpha-target"},
            source_manager="MO2", target_manager="Vortex",
            verification_phase="test readback",
        )
        stored = getattr(logger, "_mvtb_transfer_sample_trace_message", "")
        self.assertIn("Transfer sample trace (alphabetically first active source mod)", stored)
        self.assertIn('"sourceLauncher":"MO2"', stored)
        self.assertIn('"targetLauncher":"VORTEX"', stored)
        logger.handlers.clear()

    def test_returns_none_when_selected_profile_has_no_explicit_active_mod(self):
        self.assertIsNone(_first_alphabetical_active_sample(
            [{"modRef": "disabled", "enabled": False}],
            {"disabled": {"id": "disabled", "name": "Disabled"}},
        ))


if __name__ == "__main__":
    unittest.main()
