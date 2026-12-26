# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import inspect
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
from mo2_vortex_bridge.transfer_gui import (
    ProfileTransferDialog, _collect_transfer_warning_messages,
    _format_profile_transfer_report, _read_logged_transfer_issues,
)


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


    def test_transfer_warning_messages_expose_queued_placeholders_and_bad_existing_rows(self):
        warnings = _collect_transfer_warning_messages({
            "archiveDownloadRowsQueued": 2,
            "archiveDownloadRowsInvalid": 1,
        })
        self.assertIn("Queued Vortex archive placeholders created (archive bytes unavailable): 2", warnings)
        self.assertIn("Existing Vortex download rows found incomplete/invalid and handled: 1", warnings)

    def test_profile_order_storage_warning_is_included_in_transfer_completion_details(self):
        warning = "Profile-scoped deployment rules are stored but NOT enforced by native Vortex deployment."
        warnings = _collect_transfer_warning_messages({"profileOrderEnforcementWarning": warning})
        self.assertEqual(warnings, [warning])

    def test_global_rule_storage_is_shown_as_information_not_as_warning(self):
        notice = "Before/After rules apply globally."
        result = {"profileOrderEnforcementNotice": notice}
        self.assertEqual(_collect_transfer_warning_messages(result), [])
        with tempfile.TemporaryDirectory() as temp:
            report = _format_profile_transfer_report(result, temp, "created")
        self.assertIn(f"Information:\n- {notice}\n\nWarnings:\nnone", report)
        notices = build_transfer_result_notices(result)
        self.assertEqual([item["severity"] for item in notices if notice in str(item)], ["info"])

    def test_fomod_options_without_effect_are_shown_as_information(self):
        with tempfile.TemporaryDirectory() as temp:
            report = _format_profile_transfer_report({}, temp, "created", information="No effect:\n- Mod => Group: Option")
        self.assertIn("Information:\nNo effect:\n- Mod => Group: Option\n\nWarnings:\nnone", report)

    def test_missing_archives_use_missing_import_data_warning_label(self):
        warnings = _collect_transfer_warning_messages({
            "archiveFilesMissingOrUnverified": 2,
        })
        self.assertIn("Missing-import-data: 2", warnings)
        self.assertNotIn("Matched mods without a verified archive in Vortex downloads: 2", warnings)

    def test_profile_transfer_report_reads_errors_from_summary_log(self):
        with tempfile.TemporaryDirectory() as temp:
            summary = Path(temp) / "summary.log"
            summary.write_text(
                "MO2 ↔ Vortex Transfer Bridge | Version: 0.6.35\n\n"
                "Problems:\n"
                "2026-11-25T20:00:00+0100 WARNING [mvtb.test] [part=gui.py::run:L1] A warning\n"
                "2026-11-25T20:00:01+0100 ERROR [mvtb.test] [part=transfer.py::run:L2] An error\n"
                "2026-11-25T20:00:02+0100 CRITICAL [mvtb.test] [part=transfer.py::run:L3] A critical failure\n",
                encoding="utf-8",
            )
            report = _format_profile_transfer_report(
                {"matchedMods": 1, "errors": []}, temp, "Profile created",
            )
            self.assertIn("A warning", report)
            self.assertIn("An error", report)
            self.assertIn("A critical failure", report)
            self.assertNotIn("WARNING [mvtb.test]", report)
            self.assertNotIn("ERROR [mvtb.test]", report)
            self.assertNotIn("CRITICAL [mvtb.test]", report)
            warnings, errors = _read_logged_transfer_issues(temp)
            self.assertEqual(warnings, ["A warning"])
            self.assertEqual(errors, ["An error", "A critical failure"])

    def test_report_reads_vortex_cli_warnings_even_when_result_object_has_none(self):
        with tempfile.TemporaryDirectory() as temp:
            Path(temp, "summary.log").write_text(
                "Problems:\n"
                "2026-11-26T07:47:41+0100 WARNING [mvtb.run] [part=nexus_mod_requirements.py::fetch:L242] GraphQL lookup failed for mod_id=198\n"
                "2026-11-26T07:47:42+0100 WARNING [mvtb.run] [part=nexus_mod_requirements.py::fetch:L242] GraphQL lookup failed for mod_id=201\n",
                encoding="utf-8",
            )
            report = _format_profile_transfer_report(
                {"status": "success", "matchedMods": 232, "warnings": [], "errors": []},
                temp, "Completed",
            )
            self.assertIn("GraphQL lookup failed for mod_id=198", report)
            self.assertIn("GraphQL lookup failed for mod_id=201", report)
            self.assertIn("Errors:\nnone", report)

    def test_profile_transfer_report_contains_requested_fields_and_ok_is_native_button(self):
        report = _format_profile_transfer_report(
            {
                "status": "created",
                "targetProfile": r"D:\ExampleData\MO2\profiles\Example",
                "matchedMods": 232,
                "unmatchedMods": [],
                "transferWarningMessages": [],
                "errors": [],
            },
            r"C:\Users\ExampleUser\logs\2_run",
            "Profile created",
        )
        self.assertTrue(report.startswith("Profile transfer prepared\n\nOperation: Profile created"))
        self.assertIn("Destination: <local-path>", report)
        self.assertNotIn("ExampleData", report)
        self.assertNotIn("ExampleUser", report)
        self.assertIn("Matched mods: 232", report)
        self.assertIn("Unmatched mods: 0", report)
        self.assertIn("Warnings:\nnone", report)
        self.assertIn("Errors:\nnone", report)
        self.assertIn("Logs:\n", report)

    def test_warning_details_dialog_pins_ok_button_outside_scrollable_content(self):
        source = inspect.getsource(ProfileTransferDialog._show_transfer_warning_details)
        self.assertIn('footer.pack(side="bottom", fill="x")', source)
        self.assertIn('ok_button = ttk.Button(', source)
        self.assertIn('footer, text=self._t("transfer_warning_close")', source)
        self.assertIn('content_canvas = tk.Canvas(content_host', source)
        self.assertIn('dialog.bind("<Return>", close_dialog)', source)

    def test_profile_transfer_report_states_direction_explicitly_when_available(self):
        report = _format_profile_transfer_report(
            {"targetProfile": "Imported", "matchedMods": 203, "unmatchedMods": []},
            "logs/run",
            "Completed with warnings",
            direction="Vortex → MO2",
        )
        self.assertIn("Direction: Vortex → MO2", report)

    def test_profile_transfer_report_shows_mo2_download_status_and_link_verification(self):
        report = _format_profile_transfer_report(
            {
                "targetProfile": "TP_100",
                "matchedMods": 2,
                "unmatchedMods": [],
                "mo2DownloadArchiveVerification": {
                    "enabled": True,
                    "status": "completed_with_warnings",
                    "downloadDirectory": r"D:\ExampleData\Downloads\skyrimse",
                    "checkedMods": 2,
                    "linkedModsVerified": 1,
                    "linksRepaired": 1,
                    "archivesCopied": 1,
                    "downloadSidecarsCreated": 1,
                    "downloadSidecarsRepaired": 0,
                    "alreadyInstalled": 0,
                    "unresolved": [{"sourceMod": "Unlinked Mod", "status": "archive_not_found", "expectedArchive": "missing.7z"}],
                },
            },
            "logs/run",
            "Profile created",
        )
        self.assertIn("MO2 download status / archive links:", report)
        self.assertIn("Verified Installed + linked: 1", report)
        self.assertIn("Vortex archives copied: 1", report)
        self.assertIn("Unlinked Mod: archive_not_found (missing.7z)", report)

    def test_profile_transfer_report_lists_warnings_and_errors(self):
        report = _format_profile_transfer_report(
            {
                "targetProfile": "Example",
                "matchedMods": 230,
                "unmatchedMods": [{"name": "Missing Mod"}],
                "transferWarningMessages": ["Archive unavailable"],
                "errors": ["Metadata write failed"],
            },
            "logs/run",
            "Profile created with warnings",
        )
        self.assertIn("Warnings:\n- Archive unavailable", report)
        self.assertIn("Errors:\n- Metadata write failed", report)
        self.assertIn("Unmatched mods: 1", report)


if __name__ == "__main__":
    unittest.main()
