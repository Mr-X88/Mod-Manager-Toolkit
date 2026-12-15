# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.transfer import _copy_missing_mod_folder_to_mo2, _copy_file_cancellable
from mo2_vortex_bridge.root_injector import copy_vortex_mod_to_mo2_root_builder, create_vortex_engine_injector_archive
from mo2_vortex_bridge.worker_runtime import OperationCancelled


class ModFolderCancelCopyTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test.mod_folder_cancel_copy")
        self.logger.addHandler(logging.NullHandler())

    def _cancel_after_first_megabyte(self, seen):
        def progress(current, total, label, unit):
            seen.append((current, total, label, unit))
            if current >= 1024 * 1024:
                raise OperationCancelled("cancel inside large mod file")
        return progress

    def test_mo2_mod_folder_copy_is_cancellable_and_cleans_temporary_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            (source / "large.bin").write_bytes(b"m" * (4 * 1024 * 1024))
            seen = []

            with self.assertRaises(OperationCancelled):
                _copy_missing_mod_folder_to_mo2(
                    source, target, self.logger, progress_callback=self._cancel_after_first_megabyte(seen),
                )

            self.assertTrue(seen)
            self.assertFalse(target.exists())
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
            (source / "Data" / "large.bin").write_bytes(b"r" * (4 * 1024 * 1024))
            seen = []

            with self.assertRaises(OperationCancelled):
                copy_vortex_mod_to_mo2_root_builder(
                    source, target, self.logger, progress_callback=self._cancel_after_first_megabyte(seen),
                )

            self.assertTrue(seen)
            self.assertFalse(target.exists())
            self.assertFalse(list(root.glob(".mvtb-rootbuilder-*")))


if __name__ == "__main__":
    unittest.main()
