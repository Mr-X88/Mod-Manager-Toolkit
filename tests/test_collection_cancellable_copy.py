# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.collection_transfer import _copytree_cancellable
from mo2_vortex_bridge.worker_runtime import OperationCancelled


class CancellableCollectionCopyTests(unittest.TestCase):
    def test_copy_reports_chunk_progress_and_preserves_file_contents(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            (source / "nested").mkdir(parents=True)
            payload = bytes(range(256)) * 9000
            (source / "nested" / "payload.bin").write_bytes(payload)
            updates = []

            _copytree_cancellable(
                source, destination,
                progress_callback=lambda current, total, label, unit: updates.append((current, total, label, unit)),
            )

            self.assertEqual((destination / "nested" / "payload.bin").read_bytes(), payload)
            self.assertTrue(updates)
            self.assertTrue(all(item[3] == "bundle_copy" for item in updates))
            self.assertEqual(updates[-1][0], updates[-1][1])
            self.assertGreaterEqual(len(updates), 2)

    def test_copy_stops_inside_large_file_when_cancelled(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            (source / "large.bin").write_bytes(b"x" * (4 * 1024 * 1024))
            seen = []

            def progress(current, total, label, unit):
                seen.append(current)
                if current >= 1024 * 1024:
                    raise OperationCancelled("user requested cancellation")

            with self.assertRaises(OperationCancelled):
                _copytree_cancellable(source, destination, progress_callback=progress)

            self.assertGreaterEqual(max(seen), 1024 * 1024)
            self.assertLess((destination / "large.bin").stat().st_size, 4 * 1024 * 1024)

    def test_copy_checks_cancel_before_walking_and_copying(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            destination = root / "destination"
            checks = 0

            def cancel_check():
                nonlocal checks
                checks += 1
                if checks == 1:
                    raise OperationCancelled("cancel before copy")

            with self.assertRaises(OperationCancelled):
                _copytree_cancellable(source, destination, cancel_check=cancel_check)
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
