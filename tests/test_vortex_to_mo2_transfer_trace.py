# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import configparser
import logging
from io import StringIO
from pathlib import Path
import tempfile
import unittest

from mo2_vortex_bridge.mod_matching import ModMatchingContext
from mo2_vortex_bridge.transfer import (
    _capture_vortex_to_mo2_match_attempt,
    _first_alphabetical_active_vortex_sample,
    _log_vortex_to_mo2_transfer_sample,
    _mo2_transfer_trace_identity,
)


LOGGER = logging.getLogger("test.vortex-to-mo2-trace")
LOGGER.addHandler(logging.NullHandler())


class VortexToMo2TransferTraceTests(unittest.TestCase):
    def test_selects_alphabetically_first_active_custom_file_name_and_preserves_ids(self):
        entries = [
            {"modRef": "z-ref", "enabled": True, "priority": 0},
            {"modRef": "disabled-ref", "enabled": False, "priority": 1},
            {"modRef": "a-ref", "enabled": True, "priority": 2},
        ]
        records = {
            "z-ref": {
                "id": "z-ref", "name": "Z Internal Name", "version": "1.0",
                "identifiers": {"nexusModId": 10, "nexusFileId": 11,
                               "other": {"vortexModKey": "z-vortex-key", "vendorId": "Z-1"}},
                "extensions": {"vortex": {"modAttributes": {"customFileName": "(Z) Zulu", "modName": "Zulu"}}},
            },
            "disabled-ref": {"id": "disabled-ref", "name": "A Disabled"},
            "a-ref": {
                "id": "a-ref", "name": "Internal Alpha", "version": "2.0",
                "archive": {"fileName": "Alpha.7z", "format": "7z"},
                "identifiers": {"nexusModId": 20, "nexusFileId": 21,
                               "other": {"vortexModKey": "a-vortex-key", "vendorId": "A-1"}},
                "extensions": {"vortex": {"modAttributes": {
                    "customFileName": "(A) Alpha", "modName": "Alpha", "modId": 20, "fileId": 21,
                }}},
            },
        }
        sample = _first_alphabetical_active_vortex_sample(entries, records)
        self.assertIsNotNone(sample)
        self.assertEqual(sample["modRef"], "a-ref")
        self.assertEqual(sample["sortName"], "(A) Alpha")
        self.assertEqual(sample["sourceIdentity"]["nexusModId"], 20)
        self.assertEqual(sample["sourceIdentity"]["nexusFileId"], 21)
        self.assertEqual(sample["sourceIdentity"]["vortexModKey"], "a-vortex-key")
        self.assertEqual(sample["sourceIdentity"]["allIdentifiers"]["other"]["vendorId"], "A-1")

    def test_match_trace_contains_actual_find_candidates_return_and_last_state(self):
        context = ModMatchingContext([["name", "version"]], LOGGER)
        ini = configparser.ConfigParser()
        ini.add_section("General")
        ini["General"]["version"] = "2.0"
        context.add_target('(A) Alpha', (Path('/unused/(A) Alpha'), ini), name_aliases=['(A) Alpha'], version='2.0', archive_file_metadata={'fileName': None, 'format': None, 'sizeBytes': None})
        candidates = context.find_candidates({"name": "(A) Alpha", "version": "2.0"})
        self.assertEqual(len(candidates), 1)
        sample = {"modRef": "a-ref", "matchingAttempts": []}
        _capture_vortex_to_mo2_match_attempt(
            sample, "a-ref", context, Path("/unused/(A) Alpha"), "matching_row_1_name+version",
            stage="initial_target_lookup",
        )
        attempt = sample["matchingAttempts"][0]
        self.assertEqual(attempt["matchingReturnValue"][0]["targetKey"], "(A) Alpha")
        self.assertEqual(attempt["matchingReturnValue"][0]["targetFolderName"], "(A) Alpha")
        self.assertEqual(attempt["matchingReturnValue"][0]["targetIdentity"]["modFolderName"], "(A) Alpha")
        self.assertEqual(attempt["matchingTargetCatalogCount"], 1)
        self.assertEqual(attempt["functionState"]["last_outcome"], "matched")
        self.assertEqual(attempt["functionState"]["last_match_row"], 1)
        self.assertEqual(attempt["functionState"]["last_match_filters"], ["name", "version"])

    def test_mo2_readback_contains_name_version_archive_and_all_relevant_ids(self):
        ini = configparser.ConfigParser()
        ini.add_section("General")
        ini["General"].update({"modid": "123", "fileid": "456", "version": "2.0", "installationfile": "Alpha.7z"})
        ini.add_section("Bridge Metadata")
        ini["Bridge Metadata"].update({"customfilename": "(A) Alpha", "vortexmodkey": "alpha-vortex-key"})
        identity = _mo2_transfer_trace_identity(Path("(A) Alpha"), ini)
        self.assertEqual(identity["name"], "(A) Alpha")
        self.assertEqual(identity["nexusModId"], "123")
        self.assertEqual(identity["nexusFileId"], "456")
        self.assertEqual(identity["vortexModKey"], "alpha-vortex-key")
        self.assertEqual(identity["archiveFileName"], "Alpha.7z")

    def test_trace_is_emitted_after_readback_with_launcher_values_and_variables(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods" / "(A) Alpha"
            profiles = root / "profiles" / "Imported"
            mods.mkdir(parents=True)
            profiles.mkdir(parents=True)
            (mods / "meta.ini").write_text(
                "[General]\nmodid=123\nfileid=456\nversion=2.0\ninstallationfile=Alpha.7z\n"
                "[Bridge Metadata]\ncustomfilename=(A) Alpha\nvortexmodkey=alpha-vortex-key\n",
                encoding="utf-8",
            )
            (profiles / "modlist.txt").write_text("+(A) Alpha\n", encoding="utf-8")
            sample = {
                "modRef": "a-ref", "sortName": "(A) Alpha", "sourceProfile": "Source",
                "sourceIdentity": {"name": "(A) Alpha", "nexusModId": 123, "allIdentifiers": {"nexusModId": 123}},
                "profileEntryIndex": 0, "enabled": True, "priority": 2,
                "matchingAttempts": [], "targetFolderName": "(A) Alpha",
                "matchingStrategy": "matching_row_1_name+version",
            }
            stream = StringIO()
            logger = logging.getLogger("test.vortex-to-mo2-trace-output")
            logger.handlers.clear()
            logger.setLevel(logging.INFO)
            handler = logging.StreamHandler(stream)
            logger.addHandler(handler)
            try:
                _log_vortex_to_mo2_transfer_sample(
                    logger, sample, target_root=root, target_profile_dir=profiles,
                    target_profile_name="Imported",
                )
            finally:
                logger.removeHandler(handler)
            value = stream.getvalue()
            self.assertIn("Transfer sample trace (alphabetically first active source mod)", value)
            self.assertIn('"sourceLauncher":"VORTEX"', value)
            self.assertIn('"targetLauncher":"MOD ORGANIZER 2"', value)
            self.assertIn('"targetFoundAfterTransfer":true', value)
            self.assertIn('"variable":"matching_context"', value)
            self.assertIn('"nexusFileId":"456"', value)
            self.assertIn(
                "Transfer sample trace (alphabetically first active source mod)",
                getattr(logger, "_mvtb_transfer_sample_trace_message", ""),
            )


if __name__ == "__main__":
    unittest.main()
