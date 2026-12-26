# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import queue
import unittest

from mo2_vortex_bridge.gui import QueueLogHandler
from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog


class GuiLogQueueTests(unittest.TestCase):
    def setUp(self):
        self.messages = queue.Queue()
        self.handler = QueueLogHandler(self.messages)
        self.logger = logging.getLogger(f"gui-queue-test-{id(self)}")
        self.logger.handlers = []
        self.logger.propagate = False
        self.logger.setLevel(logging.DEBUG)
        self.logger.addHandler(self.handler)

    def tearDown(self):
        self.logger.removeHandler(self.handler)
        self.handler.close()

    def emit(self, level, message):
        self.logger.log(level, message)

    def queued(self):
        rows = []
        while not self.messages.empty():
            rows.append(self.messages.get_nowait())
        return rows

    def test_verbose_trace_diagnostics_are_hidden_from_gui_queue(self):
        hidden = (
            "Transfer sample trace (alphabetically first active source mod): {large trace}",
            "END-OF-RUN TRANSFER SAMPLE TRACE (copy of transfer.log): {large trace}",
            "DEPENDENCY-RULE PORTABLE-FIVE-FIELD MATCH TRACE: {candidate details}",
            "Vortex rule diagnostic: status=source_descriptor_enriched",
            "Vortex rule diagnostic summary: analyzed=200",
            "Applied Vortex->MO2 rule using shared Mod Matching: owner_source=Alpha",
        )
        for message in hidden:
            with self.subTest(message=message):
                self.emit(logging.DEBUG, message)
        self.assertEqual(self.queued(), [])

    def test_normal_messages_and_all_warnings_and_errors_remain_visible(self):
        self.emit(logging.DEBUG, "Ordinary debug detail")
        self.emit(logging.INFO, "Transfer started")
        self.emit(logging.WARNING, "Vortex rule diagnostic: important warning")
        self.emit(logging.ERROR, "Transfer sample trace (alphabetically first active source mod): error context")
        rows = self.queued()
        self.assertEqual([row[2] for row in rows], [logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR])
        self.assertIn("Ordinary debug detail", rows[0][1])
        self.assertIn("Transfer started", rows[1][1])
        self.assertIn("important warning", rows[2][1])
        self.assertIn("error context", rows[3][1])

    def test_filtering_is_local_to_gui_handler_and_does_not_stop_other_handlers(self):
        received = []

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                received.append(record.getMessage())

        capture = CaptureHandler()
        self.logger.addHandler(capture)
        try:
            self.emit(logging.DEBUG, "DEPENDENCY-RULE PORTABLE-FIVE-FIELD MATCH TRACE: disk diagnostic")
        finally:
            self.logger.removeHandler(capture)
            capture.close()
        self.assertEqual(received, ["DEPENDENCY-RULE PORTABLE-FIVE-FIELD MATCH TRACE: disk diagnostic"])
        self.assertEqual(self.queued(), [])


class GuiLogBatchingTests(unittest.TestCase):
    def test_drain_processes_queue_in_bounded_slices_without_dropping_lines(self):
        messages = queue.Queue()
        for index in range(150):
            messages.put(("log", f"line {index}", logging.INFO))
        appended = []
        scheduled = []
        holder = type("Holder", (), {})()
        holder.messages = messages
        holder._append_logs = lambda entries: appended.extend(entries)
        holder._drain = lambda: ProfileTransferDialog._drain(holder)
        holder.after = lambda delay, callback: scheduled.append((delay, callback))

        ProfileTransferDialog._drain(holder)
        first_count = len(appended)
        self.assertGreater(first_count, 0)
        self.assertLessEqual(first_count, 60)
        self.assertEqual(messages.qsize(), 150 - first_count)
        self.assertEqual(scheduled[-1][0], 10)

        ProfileTransferDialog._drain(holder)
        self.assertEqual(len(appended), 120)
        ProfileTransferDialog._drain(holder)
        self.assertEqual(len(appended), 150)
        self.assertEqual([entry[0] for entry in appended], [f"line {index}" for index in range(150)])
        self.assertEqual(messages.qsize(), 0)
        self.assertEqual(scheduled[-1][0], 120)

    def test_append_logs_batches_adjacent_lines_by_severity_and_restores_widget_state(self):
        class FakeText:
            def __init__(self):
                self.calls = []

            def configure(self, **kwargs):
                self.calls.append(("configure", kwargs))

            def insert(self, where, text, tag):
                self.calls.append(("insert", where, text, tag))

            def see(self, where):
                self.calls.append(("see", where))

        fake = FakeText()
        holder = type("Holder", (), {"log_text": fake})()
        ProfileTransferDialog._append_logs(holder, [
            ("debug one", logging.DEBUG),
            ("info two", logging.INFO),
            ("warning one", logging.WARNING),
            ("warning two", logging.WARNING),
            ("error one", logging.ERROR),
            ("string error", "ERROR"),
        ])
        inserts = [call for call in fake.calls if call[0] == "insert"]
        self.assertEqual(len(inserts), 3)
        self.assertEqual(inserts[0][2], "debug one\ninfo two\n")
        self.assertEqual(inserts[0][3], ())
        self.assertEqual(inserts[1][2], "warning one\nwarning two\n")
        self.assertEqual(inserts[1][3], "WARNING")
        self.assertEqual(inserts[2][2], "error one\nstring error\n")
        self.assertEqual(inserts[2][3], "ERROR")
        self.assertEqual(fake.calls[0], ("configure", {"state": "normal"}))
        self.assertEqual(fake.calls[-1], ("configure", {"state": "disabled"}))
        self.assertEqual(sum(call[0] == "see" for call in fake.calls), 1)


if __name__ == "__main__":
    unittest.main()
