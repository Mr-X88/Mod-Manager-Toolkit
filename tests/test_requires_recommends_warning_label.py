# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import unittest
from pathlib import Path


class RequiresRecommendsWarningLabelTests(unittest.TestCase):
    def test_english_label_explicitly_warns_about_lag(self):
        data = json.loads(Path("languages/en.json").read_text(encoding="utf-8"))
        self.assertEqual(
            data["translations"]["check_requires_recommends"],
            "Vortex requires list (Don't use it, it's super laggy.)",
        )

    def test_german_label_explicitly_warns_about_lag(self):
        data = json.loads(Path("languages/de.json").read_text(encoding="utf-8"))
        self.assertEqual(
            data["translations"]["check_requires_recommends"],
            "Vortex-requires-Liste (Nicht verwenden, verursacht starke Verzögerungen.)",
        )

    def test_native_dependency_option_stays_default_off(self):
        from mo2_vortex_bridge.selection import DEFAULT_SELECTION
        self.assertFalse(DEFAULT_SELECTION["requires_recommends"])


if __name__ == "__main__":
    unittest.main()
