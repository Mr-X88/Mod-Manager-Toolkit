# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import unittest
from pathlib import Path


class RequiresRecommendsWarningLabelTests(unittest.TestCase):
    def test_english_label_includes_the_performance_and_usage_warning(self):
        data = json.loads(Path("languages/en.json").read_text(encoding="utf-8"))
        self.assertEqual(
            data["translations"]["check_requires_recommends"],
            "Include native Vortex Requires/Recommends relationships (may cause severe lag; avoid using)",
        )

    def test_all_twenty_languages_include_a_localized_warning(self):
        language_dir = Path(__file__).resolve().parents[1] / "languages"
        expected = {
            "ar", "arz", "bn", "de", "en", "es", "fr", "ha", "hi", "id",
            "ja", "mr", "pcm", "pt", "ru", "sw", "te", "ur", "vi", "zh",
        }
        files = {path.stem: path for path in language_dir.glob("*.json")}
        self.assertEqual(set(files), expected)
        for locale, path in files.items():
            with self.subTest(locale=locale):
                data = json.loads(path.read_text(encoding="utf-8"))
                label = data["translations"]["check_requires_recommends"]
                self.assertIsInstance(label, str)
                self.assertGreater(len(label), 50)
                self.assertIn("Requires", label)
                self.assertIn("Recommends", label)

    def test_previous_german_performance_warning_is_restored_and_updated(self):
        data = json.loads(Path("languages/de.json").read_text(encoding="utf-8"))
        label = data["translations"]["check_requires_recommends"]
        self.assertIn("stark bremsen", label)
        self.assertIn("möglichst nicht verwenden", label)

        worklist_path = Path(__file__).resolve().parents[1] / "localization" / "worklists" / "LOCALIZATION_UI_TEXT_WORKLIST.json"
        worklist = json.loads(worklist_path.read_text(encoding="utf-8"))
        entry = next(item for item in worklist["entries"] if item["key"] == "check_requires_recommends")
        self.assertEqual(
            entry["previous_values"]["de"],
            "Vortex-requires-Liste (Nicht verwenden, verursacht starke Verzögerungen.)",
        )
        self.assertEqual(entry["source_en"], json.loads(Path("languages/en.json").read_text(encoding="utf-8"))["translations"]["check_requires_recommends"])

    def test_native_dependency_option_stays_default_off(self):
        from mo2_vortex_bridge.selection import DEFAULT_SELECTION
        self.assertFalse(DEFAULT_SELECTION["requires_recommends"])


if __name__ == "__main__":
    unittest.main()
