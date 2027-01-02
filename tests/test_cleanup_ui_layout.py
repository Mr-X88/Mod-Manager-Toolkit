# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CleanupUiLayoutTests(unittest.TestCase):
    def test_cleanup_group_titles_exist_in_english_and_german(self):
        expected = {
            "en": ("Clean Modmanager", "Clean game folder", "⚠ Delete/Clear a game category"),
            "de": ("Mod-Manager bereinigen", "Spieleordner bereinigen", "⚠ Spielkategorie löschen/zurücksetzen"),
        }
        ui_worklist = json.loads((ROOT / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        archived = {entry["key"]: entry.get("previous_values", {}) for entry in ui_worklist["entries"]}
        for language, (manager_title, game_folder_title, game_category_text) in expected.items():
            with self.subTest(language=language):
                payload = json.loads((ROOT / "languages" / f"{language}.json").read_text(encoding="utf-8"))
                translations = payload["translations"]
                if language == "de":
                    original_values = {key: values.get(language) for key, values in archived.items()}
                    self.assertEqual(original_values["cleanup_modmanager_group"], manager_title)
                    self.assertEqual(original_values["cleanup_gamefolder_group"], game_folder_title)
                    self.assertEqual(original_values["cleanup_game_category_option"], game_category_text)
                    for key, expected_value in (
                        ("cleanup_modmanager_group", manager_title),
                        ("cleanup_gamefolder_group", game_folder_title),
                        ("cleanup_game_category_option", game_category_text),
                    ):
                        value = translations[key]
                        if isinstance(value, str) and value.startswith("[[UITEXT_"):
                            # This locale has a registered placeholder; the
                            # original German wording remains preserved in the
                            # localization worklist until restoration/translation.
                            self.assertIn(value, {
                                entry["placeholder"] for entry in ui_worklist["entries"]
                                if entry.get("key") == key
                            })
                        else:
                            self.assertEqual(value, expected_value)
                else:
                    self.assertEqual(translations["cleanup_modmanager_group"], manager_title)
                    self.assertEqual(translations["cleanup_gamefolder_group"], game_folder_title)
                    self.assertEqual(translations["cleanup_game_category_option"], game_category_text)
                self.assertIn("cleanup_mo2_game_category_confirm_message", translations)
                self.assertIn("cleanup_mo2_game_category_done_message", translations)


if __name__ == "__main__":
    unittest.main()
