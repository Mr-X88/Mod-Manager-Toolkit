# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import tempfile
import tomllib
import unittest
from pathlib import Path

from mo2_vortex_bridge import APP_VERSION, __version__
from mo2_vortex_bridge.import_notices import build_transfer_result_notices
from mo2_vortex_bridge.logging_setup import (
    attach_mod_matching_log_handler,
    finish_run,
    start_run,
)
from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog, _collect_transfer_warning_messages


class AppVersionAndTransferReportTests(unittest.TestCase):
    def test_single_version_value_drives_package_and_project_metadata(self):
        self.assertEqual(__version__, APP_VERSION)
        pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["dynamic"], ["version"])
        self.assertEqual(
            pyproject["tool"]["setuptools"]["dynamic"]["version"]["attr"],
            "mo2_vortex_bridge.version.APP_VERSION",
        )

    def test_every_run_log_starts_with_the_shared_version_header(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            attach_mod_matching_log_handler(context)
            context.logger.info("Transfer result: test run")
            context.logger.debug("debug test")
            finish_run(context, "success")

            run_dir = next(Path(temp).glob("*_*/"))
            for name in (
                "application.log", "transfer.log", "debug.log", "Dependencies.log",
                "FOMOD.log", "summary.log", "Mod Matching.log",
            ):
                with self.subTest(log=name):
                    first_line = (run_dir / name).read_text(encoding="utf-8").splitlines()[0]
                    self.assertEqual(
                        first_line,
                        f"Mod Manager Toolkit | Version: {APP_VERSION}",
                    )
            self.assertFalse((run_dir / "errors.log").exists())


    def test_handled_rows_and_missing_archives_are_no_warnings(self):
        warnings = _collect_transfer_warning_messages({
            "archiveDownloadRowsQueued": 2,
            "archiveFilesMissingOrUnverified": 2,
            "archiveDownloadRowsInvalid": 1,
        })
        self.assertEqual(warnings, [])

    def test_profile_order_storage_warning_is_included_in_transfer_completion_details(self):
        warning = "Profile-scoped deployment rules are stored but NOT enforced by native Vortex deployment."
        warnings = _collect_transfer_warning_messages({"profileOrderEnforcementWarning": warning})
        self.assertEqual(warnings, [warning])

    def test_global_rule_storage_is_shown_as_information_not_as_warning(self):
        notice = "Before/After rules apply globally."
        result = {"profileOrderEnforcementNotice": notice}
        self.assertEqual(_collect_transfer_warning_messages(result), [])
        notices = build_transfer_result_notices(result)
        self.assertEqual([item["severity"] for item in notices if notice in str(item)], ["info"])

    def test_completion_facts_are_short_and_have_no_path(self):
        panel = ProfileTransferDialog.__new__(ProfileTransferDialog)
        panel._t = lambda key: "{matched}/{unmatched}" if key == "import_mo2_complete_details" else key
        self.assertEqual(panel._completion_facts({
            "targetProfile": r"D:\ExampleData\MO2\profiles\Example", "matchedMods": 232, "unmatchedMods": [{"name": "A"}],
            "progressBreakdown": [{"key": "mods", "completed": 232, "total": 233},
                                  {"key": "plugin_order", "completed": 1, "total": 1},
                                  {"key": "save_games", "completed": 0, "total": 1}],
        }, "MO2 → Vortex"), [
            "transfer_direction MO2 → Vortex", "collection_target Example", "232/1",
            "transfer_warning_breakdown_plugin_order: transfer_warning_breakdown_successful",
            "transfer_warning_breakdown_saves: transfer_warning_breakdown_not_transferred"])


if __name__ == "__main__":
    unittest.main()
