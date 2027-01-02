# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
from pathlib import Path
import unittest

from mo2_vortex_bridge import gui


ROOT = Path(__file__).resolve().parents[1]


class OverviewGameCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.translations = json.loads((ROOT / "languages" / "en.json").read_text(encoding="utf-8"))["translations"]

    def test_table_has_one_row_for_each_of_the_25_known_game_identities(self):
        rows = gui.INFO_GAME_COVERAGE
        unique_games = {row[0] for row in rows}
        self.assertEqual(len(unique_games), 25)
        self.assertEqual(len(rows), 25)
        self.assertEqual(len({row[0] for row in rows}), len(rows))
        for game, dlc_key, storefronts, manager_key in rows:
            with self.subTest(game=game):
                self.assertTrue(game.strip())
                self.assertTrue(storefronts.strip())
                self.assertIn(dlc_key, self.translations)
                self.assertIn(manager_key, self.translations)
                self.assertNotIn(" (PC)", storefronts)

    def test_skyrim_special_edition_matches_requested_compact_row_format(self):
        row = next(row for row in gui.INFO_GAME_COVERAGE if row[0] == "The Elder Scrolls V: Skyrim Special Edition")
        self.assertEqual(row[1], "info_dlc_skyrim")
        self.assertEqual(row[2], "Steam, GOG, Epic, Xbox")
        self.assertEqual(row[3], "info_manager_xbox_limited")
        skyrim_dlc = self.translations[row[1]]
        for expected in ("Anniversary Edition", "Dawnguard", "Hearthfire", "Dragonborn"):
            self.assertIn(expected, skyrim_dlc)


class WabbajackPageControlTests(unittest.TestCase):
    def test_wabbajack_license_notice_reflects_the_official_license_header(self):
        translations = json.loads((ROOT / "languages" / "en.json").read_text(encoding="utf-8"))["translations"]
        note = translations["wj_license_note"]
        self.assertIn("CC BY-NC-SA 4.0", note)
        self.assertIn("non-commercial", note)
        self.assertIn("share-alike", note)
        self.assertIn("paywall", note)
        self.assertIn("Voluntary donations", note)
        self.assertIn("Terran Armada", translations["info_dlc_starfield"])
        self.assertIn("War Sails", translations["info_dlc_bannerlord"])
        intro = translations["wj_intro"]
        empty_state = translations["wj_catalogue_not_loaded"]
        self.assertNotIn("download/export the original", intro.casefold())
        self.assertNotIn("local .wabbajack", intro.casefold())
        self.assertNotIn("refresh only its repository", empty_state.casefold())


if __name__ == "__main__":
    unittest.main()
