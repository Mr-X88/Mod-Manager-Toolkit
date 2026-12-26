# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import unittest

from mo2_vortex_bridge.collection_gui import (
    _collection_progress_event,
    _collection_progress_percent,
)


class CollectionProgressTests(unittest.TestCase):
    def test_export_phases_fill_six_segments_without_early_100_percent(self):
        self.assertEqual(_collection_progress_percent(0, 10, 0, 6), 0)
        self.assertEqual(_collection_progress_percent(5, 10, 0, 6), 8)
        self.assertEqual(_collection_progress_percent(10, 10, 0, 6, completed=True), 17)
        self.assertEqual(_collection_progress_percent(0, 10, 1, 6), 17)
        self.assertEqual(_collection_progress_percent(10, 10, 5, 6, completed=True), 99)

    def test_six_phase_boundaries_are_equal_sixths(self):
        expected = [17, 33, 50, 67, 83, 99]
        actual = [
            _collection_progress_percent(1, 1, index, 6, completed=True)
            for index in range(6)
        ]
        self.assertEqual(actual, expected)
        # Phase 4 occupies 50%-66.666...%; phase 5 starts at the same
        # shared boundary and occupies 66.666...%-83.333...%.
        self.assertEqual(_collection_progress_percent(0, 100, 3, 6), 50)
        self.assertEqual(_collection_progress_percent(100, 100, 3, 6, completed=True), 67)
        self.assertEqual(_collection_progress_percent(0, 100, 4, 6), 67)
        self.assertEqual(_collection_progress_percent(100, 100, 4, 6, completed=True), 83)

    def test_import_phases_fill_six_segments(self):
        state = {"phase_index": 0, "last_percent": 0}
        expected = [0, 17, 33, 50, 67, 83, 99]
        for completed_phases, expected_percent in enumerate(expected):
            percent, counter = _collection_progress_event(
                "collection-import", state, completed_phases, 6,
                "Import phase", "phase",
            )
            self.assertEqual(percent, expected_percent)
            self.assertTrue(counter.startswith(f"{min(completed_phases + 1, 6)}/"), counter)
        self.assertTrue(counter.startswith("6/6 "), counter)
        self.assertLess(state["last_percent"], 100)

    def test_export_inventory_creation_and_verification_have_separate_segments(self):
        state = {"phase_index": 2, "last_percent": 33}
        inventory_start, inventory_counter = _collection_progress_event(
            "collection-export", state, 0, 100,
            "Preparing installed mod-file inventory", "mod_files",
        )
        inventory_end, _ = _collection_progress_event(
            "collection-export", state, 100, 100,
            "Installed mod files inventoried", "mod_files",
        )
        zip_start, zip_counter = _collection_progress_event(
            "collection-export", state, 0, 100,
            "Creating installed mod-files ZIP archive", "archive_create",
        )
        zip_middle, _ = _collection_progress_event(
            "collection-export", state, 50, 100,
            "Creating installed mod-files ZIP archive", "archive_create",
        )
        zip_end, _ = _collection_progress_event(
            "collection-export", state, 100, 100,
            "Creating installed mod-files ZIP archive", "archive_create",
        )
        verify_start, verify_counter = _collection_progress_event(
            "collection-export", state, 0, 100,
            "Verifying installed mod-files ZIP archive", "archive_verify",
        )
        verify_middle, _ = _collection_progress_event(
            "collection-export", state, 50, 100,
            "Verifying installed mod-files ZIP archive", "archive_verify",
        )
        verify_end, verify_end_counter = _collection_progress_event(
            "collection-export", state, 100, 100,
            "Verifying installed mod-files ZIP archive", "archive_verify",
        )

        self.assertEqual(inventory_start, 33)
        self.assertEqual(inventory_end, 50)
        self.assertEqual(zip_start, 50)
        self.assertEqual(zip_middle, 58)
        self.assertEqual(zip_end, 67)
        self.assertEqual(verify_start, 67)
        self.assertEqual(verify_middle, 75)
        self.assertEqual(verify_end, 83)
        self.assertEqual(inventory_counter.split()[0], "1/6")
        self.assertIn("mod files", inventory_counter)
        self.assertEqual(zip_counter.split()[0], "2/6")
        self.assertIn("ZIP archive creation", zip_counter)
        self.assertEqual(verify_counter.split()[0], "3/6")
        self.assertIn("ZIP archive verification", verify_counter)
        self.assertIn("100/100", verify_end_counter)

    def test_import_zip_verification_and_extraction_have_separate_segments(self):
        state = {"phase_index": 1, "last_percent": 17}
        verify_start, verify_counter = _collection_progress_event(
            "collection-import", state, 0, 100,
            "Verifying installed mod-files ZIP archive", "archive_verify",
        )
        verify_end, _ = _collection_progress_event(
            "collection-import", state, 100, 100,
            "Verifying installed mod-files ZIP archive", "archive_verify",
        )
        extract_start, extract_counter = _collection_progress_event(
            "collection-import", state, 0, 100,
            "Extracting installed mod-files ZIP archive", "archive_extract",
        )
        extract_middle, _ = _collection_progress_event(
            "collection-import", state, 50, 100,
            "Extracting installed mod-files ZIP archive", "archive_extract",
        )

        self.assertEqual(verify_start, 33)
        self.assertEqual(verify_end, 50)
        self.assertEqual(extract_start, 50)
        self.assertEqual(extract_middle, 58)
        self.assertEqual(verify_counter.split()[0], "1/16")
        self.assertIn("ZIP archive verification", verify_counter)
        self.assertEqual(extract_counter.split()[0], "2/16")
        self.assertIn("ZIP archive extraction", extract_counter)

    def test_nested_progress_cannot_move_bar_backwards(self):
        state = {"phase_index": 4, "last_percent": 67}
        percent, counter = _collection_progress_event(
            "collection-import", state, 0, 10,
            "Matching existing Vortex downloads", "downloads",
        )
        self.assertEqual(percent, 67)
        self.assertEqual(counter.split()[0], "1/20")
        percent, _counter = _collection_progress_event(
            "collection-import", state, 10, 10,
            "Downloads matched", "downloads",
        )
        self.assertEqual(percent, 83)

    def test_final_progress_is_reserved_for_worker_done_event(self):
        state = {"phase_index": 4, "last_percent": 0}
        percent, _counter = _collection_progress_event(
            "collection-export", state, 6, 6,
            "Collection export complete", "phase",
        )
        self.assertEqual(percent, 99)
        self.assertLess(percent, 100)
        self.assertEqual(_collection_progress_percent(1, 1, 5, 6, completed=True), 99)


if __name__ == "__main__":
    unittest.main()
