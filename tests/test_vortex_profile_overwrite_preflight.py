# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.game_identity import GameIdentity
from mo2_vortex_bridge.vortex_leveldb import VortexLevelDBError
from mo2_vortex_bridge import transfer_gui


class VortexProfileOverwritePreflightTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test.vortex-profile-overwrite")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.target = Path(temporary.name).resolve()
        (self.target / "state.v2").mkdir()
        self.identity = GameIdentity(
            domain="skyrimspecialedition",
            vortex_id="skyrimse",
            display_name="Skyrim Special Edition",
        )
        self.state = {
            "persistent": {
                "profiles": {
                    "profile-tp-2": {
                        "id": "profile-tp-2",
                        "name": "TP_2",
                        "gameId": "skyrimse",
                    },
                },
                "mods": {"skyrimse": {}},
            },
            "settings": {"gameMode": {"current": "skyrimse"}},
        }

    def test_cli_merge_finds_existing_profile_from_live_leveldb_state(self):
        with patch.object(transfer_gui, "clear_stale_vortex_leveldb_lock"), \
             patch.object(transfer_gui, "load_vortex_leveldb_state", return_value=self.state), \
             patch.object(transfer_gui, "read_vortex_state_via_cli") as cli:
            state, existing = transfer_gui._inspect_vortex_target_profile_for_overwrite(
                self.target, self.identity, "tp_2", "cli_merge", self.logger,
            )

        self.assertIs(state, self.state)
        self.assertIsNotNone(existing)
        self.assertEqual(existing[0], "profile-tp-2")
        self.assertEqual(existing[1]["name"], "TP_2")
        cli.assert_not_called()

    def test_cli_merge_asks_vortex_itself_if_leveldb_reader_is_unavailable(self):
        with patch.object(transfer_gui, "clear_stale_vortex_leveldb_lock"), \
             patch.object(transfer_gui, "load_vortex_leveldb_state", side_effect=VortexLevelDBError("reader unavailable")), \
             patch.object(transfer_gui, "read_vortex_state_via_cli", return_value=self.state) as cli:
            state = transfer_gui._load_vortex_target_state_for_profile_preflight(
                self.target, "cli_merge", self.logger,
            )

        self.assertIs(state, self.state)
        cli.assert_called_once_with(self.target, self.logger, executable=None)

    def test_direct_db_never_falls_back_to_the_cli(self):
        with patch.object(transfer_gui, "clear_stale_vortex_leveldb_lock"), \
             patch.object(transfer_gui, "load_vortex_leveldb_state", side_effect=VortexLevelDBError("reader unavailable")), \
             patch.object(transfer_gui, "read_vortex_state_via_cli") as cli:
            with self.assertRaises(VortexLevelDBError):
                transfer_gui._load_vortex_target_state_for_profile_preflight(
                    self.target, "direct_db", self.logger,
                )
        cli.assert_not_called()

    def test_existing_profile_lookup_is_scoped_to_the_selected_game(self):
        other_game_state = {
            "persistent": {
                "profiles": {
                    "profile-tp-2": {
                        "id": "profile-tp-2",
                        "name": "TP_2",
                        "gameId": "fallout4",
                    },
                },
                "mods": {"skyrimse": {}, "fallout4": {}},
            },
            "settings": {"gameMode": {"current": "skyrimse"}},
        }
        with patch.object(transfer_gui, "clear_stale_vortex_leveldb_lock"), \
             patch.object(transfer_gui, "load_vortex_leveldb_state", return_value=other_game_state):
            _state, existing = transfer_gui._inspect_vortex_target_profile_for_overwrite(
                self.target, self.identity, "TP_2", "cli_merge", self.logger,
            )
        self.assertIsNone(existing)


if __name__ == "__main__":
    unittest.main()
