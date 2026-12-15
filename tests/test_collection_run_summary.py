# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.collection_gui import _collection_export_operation_details
from mo2_vortex_bridge.logging_setup import finish_run, start_run


class CollectionRunSummaryTests(unittest.TestCase):
    def test_collection_export_summary_lists_actual_source_and_format(self):
        details = _collection_export_operation_details("vortex_profile", "collection")
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="collection-export")
            context.operation_details.update(details)
            context.logger.info("Collection export settings: source_type=vortex_profile export_data_as=collection")
            finish_run(context, "completed_with_warnings")

            summary = (context.run_dir / "summary.log").read_text(encoding="utf-8")
            self.assertIn("Operation: collection-export", summary)
            self.assertIn("Source type: Vortex profile", summary)
            self.assertIn("Export data as: Collection package (.mvtb)", summary)
            self.assertLess(summary.index("Operation: collection-export"), summary.index("Source type:"))
            self.assertLess(summary.index("Source type:"), summary.index("Export data as:"))
            self.assertLess(summary.index("Export data as:"), summary.index("Run ID:"))

    def test_all_supported_collection_export_choices_have_readable_labels(self):
        self.assertEqual(
            _collection_export_operation_details("mo2_profile", "profile_data"),
            {
                "Source type": "MO2 profile",
                "Export data as": "Profile Data (readable JSON)",
            },
        )
        self.assertEqual(
            _collection_export_operation_details("vortex_collection", "collection"),
            {
                "Source type": "Vortex Collection",
                "Export data as": "Collection package (.mvtb)",
            },
        )
        self.assertEqual(
            _collection_export_operation_details("vortex_profile", "profile_data"),
            {
                "Source type": "Vortex profile",
                "Export data as": "Profile Data (readable JSON)",
            },
        )

    def test_other_operation_summaries_do_not_get_collection_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            finish_run(context, "success")
            summary = (context.run_dir / "summary.log").read_text(encoding="utf-8")
            self.assertNotIn("Source type:", summary)
            self.assertNotIn("Export data as:", summary)


if __name__ == "__main__":
    unittest.main()
