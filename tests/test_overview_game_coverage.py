# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import inspect
import json
from pathlib import Path
import unittest

from mo2_vortex_bridge import gui
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel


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

    def test_overview_links_are_present_and_point_to_the_requested_destinations(self):
        self.assertEqual(
            dict(gui.INFO_FEATURE_LINKS),
            {
                "info_feature_link_nexus": "https://www.nexusmods.com/skyrimspecialedition/mods/203264?tab=description",
                "info_feature_link_github": "https://github.com/Mr-X88/Mod-Manager-Toolkit",
            },
        )
        self.assertEqual(
            dict(gui.INFO_RECOMMENDED_LINKS),
            {
                "info_recommended_root_builder": "https://www.nexusmods.com/skyrimspecialedition/mods/31720?tab=files",
                "info_recommended_fomod_plus": "https://www.nexusmods.com/site/mods/2088?tab=files",
            },
        )
        helper = inspect.getsource(gui.VortexTransferApp._add_info_hyperlink)
        self.assertIn("webbrowser.open_new_tab", helper)
        self.assertIn("<Button-1>", helper)

    def test_overview_has_filter_nested_scroll_list_and_outer_scroll_routing(self):
        source = inspect.getsource(gui.VortexTransferApp._build_information_tab)
        wheel = inspect.getsource(gui.VortexTransferApp._on_info_mousewheel)
        self.assertIn("self.info_game_filter_var", source)
        self.assertIn("ttk.Treeview", source)
        self.assertIn("ttk.Scrollbar", source)
        self.assertIn("self.info_canvas", source)
        self.assertIn('columns = ("game", "dlc", "store", "manager")', source)
        self.assertIn("INFO_RECOMMENDED_LINKS", source)
        self.assertIn("INFO_FEATURE_LINKS", source)
        resize = inspect.getsource(gui.VortexTransferApp._on_info_canvas_resize)
        self.assertIn("wraplength=wrap", resize)
        self.assertIn("self.info_canvas.itemconfigure", resize)
        self.assertIn("inner_list_widgets", wheel)
        self.assertIn("self.info_games_tree if inside_tree else self.info_canvas", wheel)


class WabbajackPageControlTests(unittest.TestCase):
    def test_removed_wabbajack_actions_have_no_remaining_ui_or_handler_references(self):
        source = (ROOT / "src" / "mo2_vortex_bridge" / "collection_gui.py").read_text(encoding="utf-8")
        forbidden = (
            "wabbajack_refresh_selected_button",
            "wabbajack_download_button",
            "wabbajack_export_button",
            "wabbajack_local_record",
            "wabbajack_pending_install",
            "_browse_wabbajack_local_file",
            "_clear_wabbajack_local_file",
            "_resume_wabbajack_profile_selection",
            "_start_wabbajack_selected_refresh",
            "_start_wabbajack_download",
            "_start_wabbajack_export",
            "_wabbajack_download_worker",
        )
        for token in forbidden:
            with self.subTest(token=token):
                self.assertNotIn(token, source)

    def test_remaining_actions_and_license_note_are_in_the_wabbajack_page(self):
        source = inspect.getsource(CollectionTransferPanel._build_wabbajack_page)
        self.assertIn("wj_refresh_lists", source)
        self.assertIn("wj_open_readme", source)
        self.assertIn("wj_open_status_report", source)
        self.assertIn("wj_analyze_export_json", source)
        self.assertIn("wj_install_import_button", source)
        self.assertIn("wj_license_note", source)
        self.assertIn("wj_license_link", source)
        self.assertLess(source.index("wj_install_import_button"), source.index("wj_license_note"))
        self.assertLess(source.index("wj_license_note"), source.index("wj_license_link"))
        self.assertIn(
            "https://github.com/wabbajack-tools/wabbajack/blob/main/LICENSE.txt",
            source,
        )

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
