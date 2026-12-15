# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.logging_setup import (
    finish_run,
    mod_issue_group_extra,
    start_run,
)


class ModIssueGroupingTests(unittest.TestCase):
    def test_summary_is_compact_and_detailed_mod_issues_are_in_separate_file(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="collection-export")
            context.logger.warning(
                "Three profile mods have no linked download record. First entries: Alpha Mod; Beta Mod; Gamma Mod",
                extra=mod_issue_group_extra(
                    "Missing linked download record",
                    ["Alpha Mod", "Beta Mod", "Gamma Mod"],
                    issue="The profile mod has no explicitly linked download/archive record.",
                    profile="Skyrim Test Profile",
                    details="Installed metadata is retained; source archive identity is unavailable.",
                ),
            )
            context.logger.error(
                "One mod has ambiguous destination matching.",
                extra=mod_issue_group_extra(
                    "Ambiguous mod matching",
                    [{
                        "name": "Delta Mod",
                        "profile": "Skyrim Test Profile",
                        "file": "delta-1.0.7z",
                        "details": "Two destination candidates matched the selected filters.",
                    }],
                    issue="More than one destination mod matched the selected filters.",
                ),
            )
            finish_run(context, "success")

            summary = (context.run_dir / "summary.log").read_text(encoding="utf-8")
            sidecar_path = context.run_dir / "Mod Issues.log"
            self.assertTrue(sidecar_path.is_file())
            sidecar = sidecar_path.read_text(encoding="utf-8")

            self.assertIn("Status: completed_with_warnings", summary)
            self.assertIn("Mod-specific issues: 2 issue group(s), 4 affected mod entry/entries.", summary)
            self.assertIn("Full grouped mod lists: Mod Issues.log", summary)
            self.assertNotIn("MOD ISSUES GROUPED BY ISSUE TYPE", summary)
            self.assertNotIn("| # | Severity | Mod |", summary)
            self.assertNotIn("First entries:", summary)
            self.assertNotIn("Alpha Mod", summary)

            self.assertIn("ERROR — Ambiguous mod matching", sidecar)
            self.assertIn("WARNING — Missing linked download record", sidecar)
            self.assertIn("Problem: The profile mod has no explicitly linked download/archive record.", sidecar)
            self.assertIn("Affected mods (3):", sidecar)
            self.assertIn("- Alpha Mod", sidecar)
            self.assertIn("- Beta Mod", sidecar)
            self.assertIn("- Gamma Mod", sidecar)
            self.assertIn("Note: Installed metadata is retained; source archive identity is unavailable.", sidecar)
            self.assertIn("- Delta Mod — Profile: Skyrim Test Profile; File: delta-1.0.7z", sidecar)
            self.assertNotIn("| # | Severity | Mod |", sidecar)
            self.assertLess(
                sidecar.index("ERROR — Ambiguous mod matching"),
                sidecar.index("WARNING — Missing linked download record"),
            )

    def test_same_mod_appears_in_separate_sections_for_warning_and_error_types(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="collection-export")
            context.logger.warning(
                "A mod has missing source metadata.",
                extra=mod_issue_group_extra(
                    "Missing download metadata", ["Shared Mod"],
                    issue="No linked download record exists.",
                ),
            )
            context.logger.error(
                "The same mod has an identity conflict.",
                extra=mod_issue_group_extra(
                    "Vortex identity conflict", ["Shared Mod"],
                    issue="The preserved Vortex identity conflicts with the installed record.",
                ),
            )
            finish_run(context, "completed_with_warnings")
            sidecar = (context.run_dir / "Mod Issues.log").read_text(encoding="utf-8")

            self.assertIn("WARNING — Missing download metadata", sidecar)
            self.assertIn("ERROR — Vortex identity conflict", sidecar)
            self.assertEqual(sidecar.count("- Shared Mod"), 2)

    def test_same_category_with_different_severity_is_split_into_separate_sections(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="collection-export")
            context.logger.warning(
                "One mod has a recoverable mapping warning.",
                extra=mod_issue_group_extra(
                    "Mod mapping", ["Warning Mod"], issue="A mapping candidate needs review."
                ),
            )
            context.logger.error(
                "Another mod has a blocking mapping error.",
                extra=mod_issue_group_extra(
                    "Mod mapping", ["Error Mod"], issue="No unique destination mapping exists."
                ),
            )
            finish_run(context, "completed_with_warnings")
            sidecar = (context.run_dir / "Mod Issues.log").read_text(encoding="utf-8")
            self.assertIn("ERROR — Mod mapping", sidecar)
            self.assertIn("WARNING — Mod mapping", sidecar)
            self.assertIn("- Error Mod", sidecar)
            self.assertIn("- Warning Mod", sidecar)

    def test_large_group_keeps_every_mod_instead_of_truncating_to_first_examples(self):
        mods = [f"Mod {index:03d}" for index in range(1, 233)]
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="collection-export")
            context.logger.warning(
                "A group of profile mods has missing download records.",
                extra=mod_issue_group_extra(
                    "Missing linked download record", mods,
                    details="No explicitly linked download record is attached.",
                ),
            )
            finish_run(context, "completed_with_warnings")
            summary = (context.run_dir / "summary.log").read_text(encoding="utf-8")
            sidecar = (context.run_dir / "Mod Issues.log").read_text(encoding="utf-8")
            self.assertIn("232 affected mod entry/entries", summary)
            self.assertIn("Affected mods (232):", sidecar)
            self.assertIn("- Mod 001", sidecar)
            self.assertIn("- Mod 232", sidecar)
            self.assertNotIn("Mod 001", summary)
            self.assertNotIn("only the first", sidecar.casefold())

    def test_names_and_per_mod_details_are_escaped_and_compact(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            context.logger.warning(
                "One mod needs attention.",
                extra=mod_issue_group_extra(
                    "Metadata issue",
                    [
                        {"name": "Mod | One", "details": "First line\nSecond line"},
                        {"name": "Mod Two", "details": "A different row-specific detail"},
                    ],
                ),
            )
            finish_run(context, "completed_with_warnings")
            sidecar = (context.run_dir / "Mod Issues.log").read_text(encoding="utf-8")
            self.assertIn("- Mod \\| One — Details: First line Second line", sidecar)
            self.assertIn("- Mod Two — Details: A different row-specific detail", sidecar)

    def test_no_mod_issue_file_is_created_when_there_are_no_structured_mod_issues(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            context.logger.warning("A general warning without a specific affected mod.")
            finish_run(context, "completed_with_warnings")
            self.assertFalse((context.run_dir / "Mod Issues.log").exists())
            summary = (context.run_dir / "summary.log").read_text(encoding="utf-8")
            self.assertNotIn("Mod-specific issues:", summary)


if __name__ == "__main__":
    unittest.main()
