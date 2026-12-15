# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import io
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge import vortex_direct
from mo2_vortex_bridge.vortex_direct import (
    _run_vortex_merge_cli, close_running_mod_managers, find_running_mod_manager_processes,
)
from mo2_vortex_bridge.worker_runtime import OperationCancelled


class VortexCliLifecycleTests(unittest.TestCase):
    def test_running_manager_processes_include_process_ids(self):
        def runner(_command, **_kwargs):
            return SimpleNamespace(
                stdout='"Vortex.exe","23308","Console","1","10,000 K"\n'
                       '"ModOrganizer.exe","1776","Console","1","20,000 K"\n',
                stderr="", returncode=0,
            )

        self.assertEqual(
            find_running_mod_manager_processes(runner=runner, platform_name="nt"),
            [("Vortex", 23308), ("MO2", 1776)],
        )

    def test_close_running_managers_sends_graceful_close_and_waits_for_exit(self):
        initial = [("Vortex", 23308), ("MO2", 1776)]
        with patch.object(vortex_direct, "find_running_mod_manager_processes", side_effect=[initial, []]), \
             patch.object(vortex_direct, "_post_windows_close_to_pids") as close_windows:
            remaining = close_running_mod_managers(platform_name="nt", timeout=1.0)
        self.assertEqual(remaining, [])
        close_windows.assert_called_once_with({23308, 1776})

    def test_tray_resident_manager_is_reported_without_force_kill(self):
        initial = [("Vortex", 23308)]
        with patch.object(vortex_direct, "find_running_mod_manager_processes", return_value=initial), \
             patch.object(vortex_direct, "_post_windows_close_to_pids") as close_windows:
            remaining = close_running_mod_managers(platform_name="nt", timeout=0.0)
        self.assertEqual(remaining, ["Vortex"])
        close_windows.assert_called_once_with({23308})

    def test_cancel_requests_graceful_vortex_close_before_propagating(self):
        with tempfile.TemporaryDirectory() as temp:
            db_dir = Path(temp) / "state.v2"
            db_dir.mkdir()
            (db_dir / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
            (db_dir / "MANIFEST-000001").write_text("version=0\n", encoding="utf-8")
            state = {"return_code": None, "close_requests": 0}

            class FakeProcess:
                pid = 123
                def poll(self):
                    return state["return_code"]

            def close_requester(_process, _logger):
                state["close_requests"] += 1
                state["return_code"] = 0
                return True

            def cancel_check():
                raise OperationCancelled("requested by user")

            logger = logging.getLogger("test.vortex.merge.cancel")
            with self.assertRaises(OperationCancelled) as caught:
                _run_vortex_merge_cli(
                    ["Vortex.exe", "--merge", "payload.json"], db_dir,
                    Path(temp) / "Vortex.exe", logger,
                    process_factory=lambda _command, **_kwargs: FakeProcess(),
                    close_requester=close_requester, cancel_check=cancel_check,
                )

            self.assertEqual(state["close_requests"], 1)
            self.assertTrue(getattr(caught.exception, "process_stopped", False))
            self.assertFalse(getattr(caught.exception, "rollback_blocked", False))

    def test_cancel_never_allows_rollback_while_vortex_process_is_still_running(self):
        with tempfile.TemporaryDirectory() as temp:
            db_dir = Path(temp) / "state.v2"
            db_dir.mkdir()
            (db_dir / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
            (db_dir / "MANIFEST-000001").write_text("version=0\n", encoding="utf-8")

            class FakeProcess:
                pid = 123
                def poll(self):
                    return None

            def cancel_check():
                raise OperationCancelled("requested by user")

            logger = logging.getLogger("test.vortex.merge.cancel.blocked")
            with self.assertRaises(OperationCancelled) as caught:
                _run_vortex_merge_cli(
                    ["Vortex.exe", "--merge", "payload.json"], db_dir,
                    Path(temp) / "Vortex.exe", logger,
                    process_factory=lambda _command, **_kwargs: FakeProcess(),
                    close_requester=lambda _process, _logger: False,
                    cancel_check=cancel_check,
                )

            self.assertFalse(getattr(caught.exception, "process_stopped", True))
            self.assertTrue(getattr(caught.exception, "rollback_blocked", False))
            self.assertIn("Close Vortex completely", str(getattr(caught.exception, "rollback_error", "")))

    def test_numbered_wal_churn_does_not_reset_durable_stability_window(self):
        with tempfile.TemporaryDirectory() as temp:
            db_dir = Path(temp) / "state.v2"
            db_dir.mkdir()
            (db_dir / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
            manifest = db_dir / "MANIFEST-000001"
            manifest.write_text("version=0\n", encoding="utf-8")
            wal = db_dir / "000002.log"
            wal.write_text("wal-start\n", encoding="utf-8")

            clock = {"now": 0.0, "slept": 0}
            class FakeProcess:
                pid = 12345
                def poll(self):
                    return None

            def process_factory(_command, **_kwargs):
                return FakeProcess()

            def sleep(seconds):
                clock["now"] += seconds
                clock["slept"] += 1
                with wal.open("a", encoding="utf-8") as handle:
                    handle.write(f"wal-write-{clock['slept']}\n")
                if clock["slept"] == 1:
                    manifest.write_text("version=1\n", encoding="utf-8")

            stream = io.StringIO()
            logger = logging.getLogger("test.vortex.merge.lifecycle")
            logger.handlers[:] = []
            logger.setLevel(logging.INFO)
            logger.propagate = False
            logger.addHandler(logging.StreamHandler(stream))
            closed = []
            result = _run_vortex_merge_cli(
                ["Vortex.exe", "--merge", "payload.json"], db_dir, Path(temp) / "Vortex.exe", logger,
                process_factory=process_factory, close_requester=lambda _proc, _log: closed.append(True) or True,
                timeout=20.0, stable_seconds=3.0, minimum_after_change=4.0, poll_interval=1.0,
                monotonic=lambda: clock["now"], sleep=sleep,
            )

            self.assertEqual(result.returncode, 0)
            self.assertTrue(closed)
            self.assertGreaterEqual(clock["slept"], 4)
            log_text = stream.getvalue()
            self.assertIn("Phase 2/6", log_text)
            self.assertIn("Phase 3/6", log_text)
            self.assertIn("Phase 4/6", log_text)
            self.assertIn("numbered WAL files are excluded", log_text)


if __name__ == "__main__":
    unittest.main()
