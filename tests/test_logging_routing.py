# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import queue
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.gui import QueueLogHandler, VortexTransferApp
from mo2_vortex_bridge.logging_setup import (
    attach_mod_matching_log_handler, create_deferred_scan_logger,
    finish_deferred_scan_logger, finish_run, start_run, write_summary,
)


class LogRoutingTests(unittest.TestCase):
    def test_persisted_logs_redact_paths_accounts_secrets_and_exception_tracebacks(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            try:
                context.logger.warning(
                    "Could not inspect destination=%s username=%s api_key=%s",
                    r"D:\Private User Data\MO2\profiles\Default",
                    "PrivateWindowsUser",
                    "API-KEY-DO-NOT-LEAK",
                )
                try:
                    raise RuntimeError(r"Vortex failed at D:\Private User Data\Vortex Data\state.v2")
                except RuntimeError:
                    context.logger.exception("Transfer raised a diagnostic exception")
            finally:
                finish_run(context, "completed_with_warnings")

            run_dir = next(Path(temp).glob("*_*/"))
            log_contents = "\n".join(
                path.read_text(encoding="utf-8", errors="replace")
                for path in run_dir.glob("*.log")
            )
            self.assertNotIn("Private User Data", log_contents)
            self.assertNotIn("PrivateWindowsUser", log_contents)
            self.assertNotIn("API-KEY-DO-NOT-LEAK", log_contents)
            self.assertIn("<local-path>", log_contents)
            self.assertIn("<redacted>", log_contents)

    def test_cleanup_context_routes_each_log_record_to_gui_only_once(self):
        with tempfile.TemporaryDirectory() as temp:
            app = object.__new__(VortexTransferApp)
            app.messages = queue.Queue()
            app._take_deferred_scan_logs = lambda: []
            context = VortexTransferApp._new_context(app, "manager-cleanup", Path(temp))
            try:
                handlers = [handler for handler in context.logger.handlers if isinstance(handler, QueueLogHandler)]
                self.assertEqual(len(handlers), 1)
                # _new_context emits a logdir event; consume it before checking
                # that one logging call results in exactly one GUI event.
                self.assertEqual(app.messages.get_nowait()[0], "logdir")
                context.logger.info("Cleanup log de-duplication probe")
                event = app.messages.get_nowait()
                self.assertEqual(event[0], "log")
                self.assertIn("Cleanup log de-duplication probe", event[1])
                self.assertTrue(app.messages.empty())
            finally:
                finish_run(context, "success")

    def test_each_event_has_one_primary_log_and_summary_collects_issues(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            attach_mod_matching_log_handler(context)
            context.logger.info("Application lifecycle detail")
            context.logger.info("Transfer result: source=MO2 target=Vortex completed")
            context.logger.info("Mod Matching FOUND for Vortex: source='Alpha' target='alpha-key' row=1 filters=name AND version")
            context.logger.info("Vortex rule diagnostic: status=source_descriptor_enriched owner=owner name='Target' version='1.0'")
            context.logger.info("Vortex rule diagnostic: status=name_version_mismatch owner=owner name='Target' version='1.0'")
            context.logger.info("Vortex category reference is missing; continuing: id=1704")
            context.logger.info("FOMOD archive check: no ModuleConfig.xml in original archive")
            context.logger.warning("FOMOD archive check warning: original archive contains ModuleConfig.xml but saved selections are missing")
            context.logger.debug("DEPENDENCY-RULE SIX-FIELD MATCH TRACE: {\"rule\":\"before\"}")
            context.logger.error("Existing Vortex target mod-rule cycle (left unchanged); affected mods=A, B")
            context.logger.error("LOOT dependency plugin-rule cycle detected; affected plugins=A.esp, B.esp")
            context.logger.warning("Dependency metadata could not be parsed for one mod")
            context.logger.warning("Mod Matching AMBIGUOUS for preserved Vortex rule: source='Beta' row=1 filters=name candidates=['b1', 'b2']")
            context.logger.debug("Debug-only internal detail")
            context.logger.warning("Important transfer warning: target reference skipped")
            context.logger.error("Transfer error: verification failed")
            finish_run(context, "completed_with_warnings")

            run_dirs = list(Path(temp).glob("*_*/"))
            self.assertEqual(len(run_dirs), 1)
            run_dir = run_dirs[0]
            contents = {name: (run_dir / name).read_text(encoding="utf-8")
                        for name in ("application.log", "transfer.log", "Mod Matching.log",
                                     "debug.log", "Dependencies.log", "FOMOD.log", "summary.log")}

            self.assertIn("Application lifecycle detail", contents["application.log"])
            self.assertIn("id=1704", contents["application.log"])
            self.assertNotIn("Application lifecycle detail", contents["transfer.log"])
            self.assertIn("DEPENDENCY-RULE SIX-FIELD MATCH TRACE", contents["Dependencies.log"])
            self.assertNotIn("DEPENDENCY-RULE SIX-FIELD MATCH TRACE", contents["debug.log"])
            self.assertNotIn("DEPENDENCY-RULE SIX-FIELD MATCH TRACE", contents["Mod Matching.log"])
            self.assertIn("Dependency metadata could not be parsed", contents["Dependencies.log"])
            self.assertIn("Existing Vortex target mod-rule cycle", contents["Dependencies.log"])
            self.assertIn("LOOT dependency plugin-rule cycle", contents["Dependencies.log"])
            self.assertNotIn("Existing Vortex target mod-rule cycle", contents["application.log"])
            self.assertNotIn("LOOT dependency plugin-rule cycle", contents["debug.log"])
            self.assertNotIn("Dependency metadata could not be parsed", contents["application.log"])
            self.assertNotIn("Dependency metadata could not be parsed", contents["transfer.log"])
            self.assertIn("Dependency metadata could not be parsed", contents["summary.log"])
            self.assertIn("ModuleConfig.xml", contents["FOMOD.log"])
            self.assertIn("FOMOD archive check warning", contents["FOMOD.log"])
            self.assertIn("FOMOD archive check warning", contents["summary.log"])
            self.assertNotIn("ModuleConfig.xml", contents["transfer.log"])
            self.assertNotIn("FOMOD archive check", contents["application.log"])
            self.assertNotIn("FOMOD archive check", contents["debug.log"])
            self.assertNotIn("FOMOD archive check", contents["Mod Matching.log"])
            self.assertIn("Transfer result:", contents["transfer.log"])
            self.assertNotIn("Transfer result:", contents["application.log"])
            self.assertIn("Mod Matching FOUND", contents["Mod Matching.log"])
            self.assertIn("status=source_descriptor_enriched", contents["Mod Matching.log"])
            self.assertIn("status=name_version_mismatch", contents["Mod Matching.log"])
            self.assertNotIn("Vortex rule diagnostic", contents["transfer.log"])
            self.assertNotIn("Vortex rule diagnostic", contents["application.log"])
            self.assertNotIn("status=source_descriptor_enriched", contents["summary.log"])
            self.assertNotIn("status=name_version_mismatch", contents["summary.log"])
            self.assertNotIn("id=1704", contents["summary.log"])
            self.assertNotIn("no ModuleConfig.xml in original archive", contents["summary.log"])
            self.assertNotIn("Mod Matching FOUND", contents["application.log"])
            self.assertNotIn("Mod Matching FOUND", contents["transfer.log"])
            self.assertIn("Mod Matching AMBIGUOUS", contents["Mod Matching.log"])
            self.assertNotIn("Mod Matching AMBIGUOUS", contents["application.log"])
            self.assertNotIn("Mod Matching AMBIGUOUS", contents["transfer.log"])
            self.assertIn("Mod Matching AMBIGUOUS", contents["summary.log"])
            self.assertIn("Debug-only internal detail", contents["debug.log"])
            self.assertNotIn("Debug-only internal detail", contents["application.log"])
            self.assertNotIn("Important transfer warning", contents["application.log"])
            self.assertNotIn("Important transfer warning", contents["transfer.log"])
            self.assertIn("Important transfer warning", contents["summary.log"])
            self.assertFalse((run_dir / "errors.log").exists())
            self.assertIn("Transfer error", contents["summary.log"])
            self.assertNotIn("INFO", contents["summary.log"])

    def test_success_with_logged_warning_is_finalized_as_completed_with_warnings(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            context.logger.warning("Nexus GraphQL lookup failed for one mod")
            finish_run(context, "success")
            run_dir = next(Path(temp).glob("*_*/"))
            summary = (run_dir / "summary.log").read_text(encoding="utf-8")
            application = (run_dir / "application.log").read_text(encoding="utf-8")
            self.assertIn("Status: completed_with_warnings", summary)
            self.assertIn("Run finished: status=completed_with_warnings", application)
            self.assertIn("Nexus GraphQL lookup failed for one mod", summary)

    def test_transfer_sample_trace_is_appended_once_at_the_very_end_of_debug_log(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            context.logger.debug("Earlier diagnostic detail")
            trace = (
                'Transfer sample trace (alphabetically first active source mod): '
                '{"sourceBeforeTransfer":{"name":"Alpha"},'
                '"intermediateVariables":{"matchingResultVariable":"candidates"},'
                '"targetAfterTransfer":{"name":"Alpha"}}'
            )
            setattr(context.logger, "_mvtb_transfer_sample_trace_message", trace)

            finish_run(context, "success")
            debug_path = next(Path(temp).glob("*_*/debug.log"))
            debug = debug_path.read_text(encoding="utf-8")

            self.assertIn("Earlier diagnostic detail", debug)
            self.assertIn("END-OF-RUN TRANSFER SAMPLE TRACE", debug)
            self.assertEqual(debug.count(trace), 1)
            self.assertLess(debug.index("Earlier diagnostic detail"), debug.index(trace))
            self.assertTrue(debug.rstrip().endswith(trace))

    def test_summary_deduplicates_identical_issues_from_multiple_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            context.logger.warning("Same issue")
            write_summary(context, status="completed_with_warnings", failed=["Same issue"])
            finish_run(context, "completed_with_warnings")
            summary = next(Path(temp).glob("*_*/summary.log")).read_text(encoding="utf-8")
            self.assertEqual(summary.count("Same issue"), 1)

    def test_summary_never_promotes_info_or_structured_failure_rows_to_problems(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            context.logger.info("Expected exclusion: target_not_in_active_profile")
            write_summary(
                context,
                status="completed_with_warnings",
                failed=[{"name": "Unmatched Example", "status": "target_not_transferred"}],
                details=["Failure stage: this informational detail is kept out of summary.log"],
            )
            context.logger.warning("Warning remains")
            context.logger.error("Error remains")
            context.logger.critical("Critical remains")
            finish_run(context, "completed_with_warnings")

            summary = next(Path(temp).glob("*_*/summary.log")).read_text(encoding="utf-8")
            self.assertIn("Warning remains", summary)
            self.assertIn("Error remains", summary)
            self.assertIn("Critical remains", summary)
            self.assertNotIn("Expected exclusion", summary)
            self.assertNotIn("Unmatched Example", summary)
            self.assertNotIn("Failure stage", summary)

    def test_summary_keeps_exception_message_without_full_traceback(self):
        with tempfile.TemporaryDirectory() as temp:
            context = start_run(Path(temp), operation="profile-transfer")
            try:
                try:
                    raise RuntimeError("native extension acknowledgement missing")
                except RuntimeError:
                    context.logger.exception("Profile transfer failed during native rule handoff")
                finish_run(context, "failed")
                summary = (context.run_dir / "summary.log").read_text(encoding="utf-8")
                debug = (context.run_dir / "debug.log").read_text(encoding="utf-8")
                self.assertIn("native extension acknowledgement missing", summary)
                self.assertIn("RuntimeError", summary)
                self.assertNotIn("Traceback (most recent call last)", summary)
                self.assertIn("Traceback (most recent call last)", debug)
            finally:
                # finish_run closes the handlers; this branch is a no-op after
                # the normal path but protects the test if an assertion fails.
                for handler in list(context.logger.handlers):
                    context.logger.removeHandler(handler)
                    handler.close()


class DeferredScanLogTests(unittest.TestCase):
    def test_scan_logger_buffers_without_creating_any_log_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "logs"
            logger, collector = create_deferred_scan_logger("scan-mo2-source")
            try:
                logger.info("Scanned selected source profile")
                logger.warning("Source scan warning")
                self.assertFalse(root.exists())
                self.assertEqual(len(collector.entries), 3)  # start, info, warning
                self.assertEqual(collector.entries[1]["message"], "Scanned selected source profile")
            finally:
                finish_deferred_scan_logger(logger)
            self.assertFalse(root.exists())

    def test_buffered_scan_records_are_written_before_the_actual_run_starts(self):
        with tempfile.TemporaryDirectory() as temp:
            entries = [
                {"operation": "scan-vortex-source", "timestamp": "2026-11-26T02:30:00+01:00",
                 "level": logging.INFO, "message": "Vortex source ready"},
                {"operation": "scan-vortex-source", "timestamp": "2026-11-26T02:30:01+01:00",
                 "level": logging.DEBUG, "message": "dependency-rule source membership trace"},
            ]
            context = start_run(Path(temp), operation="profile-transfer", deferred_scan_logs=entries)
            try:
                run_dir = context.run_dir
                application = (run_dir / "application.log").read_text(encoding="utf-8")
                dependencies = (run_dir / "Dependencies.log").read_text(encoding="utf-8")
                self.assertLess(application.index("Vortex source ready"), application.index("Run started:"))
                self.assertIn("scan-vortex-source", application)
                self.assertIn("dependency-rule source membership trace", dependencies)
            finally:
                finish_run(context, "success")


if __name__ == "__main__":
    unittest.main()
