# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.transfer import _copy_missing_mod_folder_to_mo2, _copy_file_cancellable
from mo2_vortex_bridge.root_injector import copy_vortex_mod_to_mo2_root_builder, create_vortex_engine_injector_archive
from mo2_vortex_bridge.worker_runtime import OperationCancelled


class ModFolderCancelCopyTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test.mod_folder_cancel_copy")
        self.logger.addHandler(logging.NullHandler())

    def test_mo2_mod_folder_copy_is_cancellable_inside_a_file_and_cleans_temporary_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            (source / "large.bin").write_bytes(b"m" * (12 * 1024 * 1024))
            progress_calls = []
            checks = 0

            def cancel_during_file_copy():
                nonlocal checks
                checks += 1
                # The check is also executed inside the worker between 4-MiB
                # chunks, independently of the once-per-mod progress callback.
                if checks >= 5:
                    raise OperationCancelled("cancel inside large mod file")

            # Test the chunked Python copy; Robocopy has its own test below.
            with patch("mo2_vortex_bridge.mod_file_copy.shutil.which", return_value=None), \
                    self.assertRaises(OperationCancelled):
                _copy_missing_mod_folder_to_mo2(
                    source, target, self.logger,
                    progress_callback=lambda *args: progress_calls.append(args),
                    cancel_check=cancel_during_file_copy,
                )

            self.assertGreaterEqual(checks, 5)
            self.assertFalse(progress_calls, "A cancelled mod must not emit a completed-mod progress event.")
            self.assertFalse(target.exists())
            self.assertFalse(list(root.glob(".mvtb-mod-transfer-*")))

    @unittest.skipUnless(os.name == "nt", "Robocopy is a Windows program")
    def test_cancel_stops_a_running_robocopy_and_cleans_temporary_payload(self):
        real_popen = subprocess.Popen
        started = []

        def slow_copy(_command, **kwargs):
            started.append(real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs))
            return started[-1]

        def cancel_while_copying():
            if started:
                raise OperationCancelled("cancel while Robocopy runs")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "source").mkdir()
            (root / "source" / "file.bin").write_bytes(b"m")
            with patch("mo2_vortex_bridge.mod_file_copy.subprocess.Popen", side_effect=slow_copy), \
                    self.assertRaises(OperationCancelled):
                _copy_missing_mod_folder_to_mo2(
                    root / "source", root / "target", self.logger, cancel_check=cancel_while_copying,
                )
            self.assertEqual(len(started), 1)
            self.assertIsNotNone(started[0].poll(), "the copy process must not keep running")
            self.assertFalse((root / "target").exists())
            self.assertFalse(list(root.glob(".mvtb-mod-transfer-*")))

    def test_large_archive_copy_is_cancellable_and_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.7z"
            destination = root / "out" / "source.7z"
            source.write_bytes(b"a" * (4 * 1024 * 1024))
            checks = 0

            def cancel_after_first_chunk():
                nonlocal checks
                checks += 1
                if checks >= 3:
                    raise OperationCancelled("cancel during archive copy")

            with self.assertRaises(OperationCancelled):
                _copy_file_cancellable(source, destination, cancel_check=cancel_after_first_chunk)

            self.assertFalse(destination.exists())
            self.assertFalse(list(destination.parent.glob(".*.mvtb-*.tmp")))

    def test_root_engine_injector_archive_is_cancellable_during_large_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            (source / "Data").mkdir(parents=True)
            (source / "Data" / "large.bin").write_bytes(b"z" * (4 * 1024 * 1024))
            destination = root / "engine-injector.zip"
            checks = 0

            def cancel_after_first_chunk():
                nonlocal checks
                checks += 1
                if checks >= 3:
                    raise OperationCancelled("cancel during root archive build")

            with self.assertRaises(OperationCancelled):
                create_vortex_engine_injector_archive(
                    source, destination, False, self.logger, cancel_check=cancel_after_first_chunk,
                )

            self.assertFalse(destination.exists())
            self.assertFalse(destination.with_name(destination.name + ".tmp").exists())

    def test_root_builder_copy_is_cancellable_and_cleans_temporary_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            target = root / "target"
            (source / "Data").mkdir(parents=True)
            (source / "Data" / "large.bin").write_bytes(b"r" * (12 * 1024 * 1024))
            checks = 0

            def cancel_inside_copy():
                nonlocal checks
                checks += 1
                if checks >= 5:
                    raise OperationCancelled("cancel during root builder file copy")

            with self.assertRaises(OperationCancelled):
                copy_vortex_mod_to_mo2_root_builder(
                    source, target, self.logger, cancel_check=cancel_inside_copy,
                )

            self.assertGreaterEqual(checks, 5)
            self.assertFalse(target.exists())
            self.assertFalse(list(root.glob(".mvtb-rootbuilder-*")))

    def test_root_builder_progress_is_reported_once_after_the_mod_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            target = root / "target"
            (source / "Data").mkdir(parents=True)
            (source / "Data" / "a.bin").write_bytes(b"a" * 1024)
            (source / "Data" / "b.bin").write_bytes(b"b" * 2048)
            seen = []
            stats = copy_vortex_mod_to_mo2_root_builder(
                source, target, self.logger,
                progress_callback=lambda *args: seen.append(args),
            )
            self.assertEqual(stats["filesCopied"], 2)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][0], 3072)
            self.assertTrue(target.is_dir())


if __name__ == "__main__":
    unittest.main()
