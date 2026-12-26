# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.mo2_categories import Mo2CategoryStore


class Mo2CategorySchemaTests(unittest.TestCase):
    def test_current_three_column_and_supported_four_column_rows_are_loaded(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            mods = root / "mods"
            mods.mkdir()
            (root / "categories.dat").write_text(
                "1|Current Category|0\n"
                "2|Existing Four Column Category|123,456|0\n",
                encoding="utf-8",
            )

            store = Mo2CategoryStore.open(root, mods, logging.getLogger("test.mo2-category-schema"))

            self.assertIn(1, store.categories)
            self.assertEqual(store.categories[1].name, "Current Category")
            self.assertIn(2, store.categories)
            self.assertEqual(store.categories[2].name, "Existing Four Column Category")
            self.assertEqual(store.categories[2].nexus_ids, [123, 456])
            self.assertEqual({row[2] for row in store.nexus_mappings}, {123, 456})

    def test_dedicated_nexus_map_overrides_embedded_four_column_mapping(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            mods = root / "mods"
            mods.mkdir()
            (root / "categories.dat").write_text("2|Existing Category|123|0\n", encoding="utf-8")
            (root / "nexuscatmap.dat").write_text("3|Explicit Nexus Name|123\n", encoding="utf-8")

            store = Mo2CategoryStore.open(root, mods, logging.getLogger("test.mo2-category-schema"))

            self.assertEqual(store.nexus_mappings, [(3, "Explicit Nexus Name", 123)])


if __name__ == "__main__":
    unittest.main()
