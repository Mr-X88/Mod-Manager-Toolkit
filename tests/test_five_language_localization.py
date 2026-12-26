# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import unittest
from pathlib import Path

from mo2_vortex_bridge.localization_quality import (
    format_fields, load_language_json,
)


class WorkbookLocaleLocalizationTests(unittest.TestCase):
    # All non-English locales represented in the complete translation workbook.
    SOURCE_LOCALES = (
        "ar", "arz", "bn", "de", "es", "fr", "ha", "hi", "id",
        "ja", "mr", "pcm", "pt", "ru", "sw", "te", "ur", "vi", "zh",
    )
    INSTANCE_KEYS = (
        "transfer_vortex_instance_first_launch_required",
        "transfer_vortex_instance_first_launch_title",
        "transfer_vortex_instance_first_launch_prompt",
        "transfer_vortex_instance_link_missing_title",
        "transfer_vortex_instance_link_missing_prompt",
    )

    def test_vortex_instance_prompts_are_translated_in_all_workbook_locales(self) -> None:
        import json

        root = Path(__file__).resolve().parents[1]
        english = load_language_json(root / "languages" / "en.json")["translations"]
        ui_worklist = json.loads((root / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        long_worklist = json.loads((root / "localization" / "worklists" / "LOCALIZATION_LONG_TEXT_WORKLIST.json").read_text(encoding="utf-8"))
        entries = {entry["key"]: entry for entry in [*ui_worklist["entries"], *long_worklist["entries"]]}

        for key in self.INSTANCE_KEYS:
            self.assertIn(key, entries)
            self.assertEqual(format_fields(entries[key]["source_en"]), format_fields(english[key]), key)

        for locale in self.SOURCE_LOCALES:
            translations = load_language_json(root / "languages" / f"{locale}.json")["translations"]
            with self.subTest(locale=locale):
                for key in self.INSTANCE_KEYS:
                    value = translations[key]
                    self.assertIsInstance(value, str, key)
                    self.assertTrue(value.strip(), key)
                    self.assertFalse(value.startswith("[["), key)
                    self.assertNotEqual(value, english[key], key)
                    self.assertEqual(format_fields(value), format_fields(english[key]), key)



if __name__ == "__main__":
    unittest.main()
