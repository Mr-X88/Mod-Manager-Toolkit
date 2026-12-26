# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.mod_file_copy import copy_mod_file_inventory
from mo2_vortex_bridge.worker_runtime import OperationCancelled


class _ImmediateRobocopyProcess:
    def __init__(self, _command, **_kwargs):
        self.return_code = 1
        self.terminated = False

    def wait(self, timeout=None):
        return self.return_code

    def poll(self):
        return self.return_code

    def terminate(self):
        self.terminated = True
        self.return_code = -15

    def kill(self):
        self.terminated = True
        self.return_code = -9


class _CancelableRobocopyProcess(_ImmediateRobocopyProcess):
    def __init__(self, command, **kwargs):
        super().__init__(command, **kwargs)
        self.wait_calls = 0
        self.return_code = None

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.wait_calls == 1:
            raise __import__("subprocess").TimeoutExpired("robocopy", timeout)
        return self.return_code

    def poll(self):
        return self.return_code


class ModFileCopyTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test.mod_file_copy")
        self.logger.addHandler(logging.NullHandler())

    def test_windows_robocopy_uses_bounded_mt_and_excludes_manager_sidecars(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            (source / "mod.bin").write_bytes(b"mod-data")
            target.mkdir()
            inventory = [(source / "mod.bin", "mod.bin", 8)]
            seen = []

            def fake_popen(command, **kwargs):
                seen.append((command, kwargs))
                return _ImmediateRobocopyProcess(command, **kwargs)

            with patch("mo2_vortex_bridge.mod_file_copy.shutil.which", return_value="robocopy.exe"), \
                    patch("mo2_vortex_bridge.mod_file_copy.subprocess.Popen", side_effect=fake_popen):
                result = copy_mod_file_inventory(
                    source, target, inventory, self.logger,
                    platform_name="nt", progress_callback=lambda *args: seen.append(args),
                )

            command = seen[0][0]
            self.assertIn("/MT:8", command)
            self.assertIn("/R:0", command)
            self.assertIn("/W:0", command)
            self.assertIn("/COPY:DAT", command)
            self.assertIn("meta.ini", command)
            self.assertIn("*.mohidden", command)
            self.assertEqual(result["copyMethod"], "robocopy_mt")
            self.assertEqual(result["filesCopied"], 1)
            self.assertEqual(result["filesLinked"], 0)
            self.assertEqual(result["bytesCopied"], 8)
            self.assertEqual(len(seen), 2, "Only one progress callback is expected for a mod.")

    def test_reparse_inventory_forces_safe_explicit_file_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            original = source / "nested.txt"
            original.write_text("independent", encoding="utf-8")
            inventory = [(original, "nested.txt", original.stat().st_size)]
            with patch("mo2_vortex_bridge.mod_file_copy.shutil.which", return_value="robocopy.exe"), \
                    patch("mo2_vortex_bridge.mod_file_copy.subprocess.Popen") as popen:
                result = copy_mod_file_inventory(
                    source, target, inventory, self.logger,
                    allow_robocopy=True, skipped_reparse_points=1, platform_name="nt",
                )
            popen.assert_not_called()
            self.assertEqual(result["copyMethod"], "threadpool")
            self.assertEqual((target / "nested.txt").read_text(encoding="utf-8"), "independent")
            original.write_text("source changed", encoding="utf-8")
            self.assertEqual((target / "nested.txt").read_text(encoding="utf-8"), "independent")

    def test_same_volume_mod_transfer_uses_independent_files_not_hardlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            original = source / "shared-name.bin"
            original.write_bytes(b"initial source data")
            inventory = [(original, original.name, original.stat().st_size)]

            with patch("mo2_vortex_bridge.mod_file_copy.os.link") as hardlink:
                result = copy_mod_file_inventory(
                    source, target, inventory, self.logger,
                    platform_name="posix",
                )

            hardlink.assert_not_called()
            destination = target / original.name
            self.assertNotEqual(original.stat().st_ino, destination.stat().st_ino)
            original.write_bytes(b"changed source")
            self.assertEqual(destination.read_bytes(), b"initial source data")
            destination.write_bytes(b"changed destination")
            self.assertEqual(original.read_bytes(), b"changed source")
            self.assertEqual(result["filesLinked"], 0)

    def test_robocopy_process_is_terminated_when_cancelled(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            original = source / "file.bin"
            original.write_bytes(b"data")
            inventory = [(original, "file.bin", 4)]
            process = _CancelableRobocopyProcess(["robocopy"])

            def fake_popen(_command, **_kwargs):
                return process

            checks = 0

            def cancel_after_process_start():
                nonlocal checks
                checks += 1
                if checks >= 2:
                    raise OperationCancelled("cancel transfer")

            with patch("mo2_vortex_bridge.mod_file_copy.shutil.which", return_value="robocopy.exe"), \
                    patch("mo2_vortex_bridge.mod_file_copy.subprocess.Popen", side_effect=fake_popen):
                with self.assertRaises(OperationCancelled):
                    copy_mod_file_inventory(
                        source, target, inventory, self.logger,
                        platform_name="nt", cancel_check=cancel_after_process_start,
                    )
            self.assertGreaterEqual(checks, 2)
            self.assertTrue(process.terminated)

    def test_relative_path_transform_uses_explicit_parallel_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            original = source / "Data" / "file.txt"
            original.parent.mkdir()
            original.write_text("root payload", encoding="utf-8")
            inventory = [(original, "Data/file.txt", original.stat().st_size)]
            with patch("mo2_vortex_bridge.mod_file_copy.subprocess.Popen") as popen:
                result = copy_mod_file_inventory(
                    source, target, inventory, self.logger,
                    relative_transform=lambda _path: "file.txt",
                    platform_name="nt",
                )
            popen.assert_not_called()
            self.assertEqual(result["copyMethod"], "threadpool")
            self.assertEqual((target / "file.txt").read_text(encoding="utf-8"), "root payload")

    def test_transformed_path_collisions_use_serial_ordered_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            first = source / "first.bin"
            second = source / "second.bin"
            first.write_text("first", encoding="utf-8")
            second.write_text("second", encoding="utf-8")
            inventory = [
                (first, "first.bin", first.stat().st_size),
                (second, "second.bin", second.stat().st_size),
            ]
            result = copy_mod_file_inventory(
                source, target, inventory, self.logger,
                relative_transform=lambda _path: "same.bin",
                platform_name="nt",
            )
            self.assertEqual(result["copyMethod"], "threadpool_serial_collision")
            self.assertEqual(result["copyThreads"], 1)
            self.assertEqual((target / "same.bin").read_text(encoding="utf-8"), "second")

    def test_cancel_is_checked_and_progress_is_reported_once_after_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            original = source / "file.bin"
            original.write_bytes(b"x" * (2 * 1024 * 1024))
            inventory = [(original, "file.bin", original.stat().st_size)]
            calls = []
            result = copy_mod_file_inventory(
                source, target, inventory, self.logger,
                platform_name="posix",
                progress_callback=lambda *args: calls.append(args),
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], 2 * 1024 * 1024)
            self.assertEqual((target / "file.bin").stat().st_size, 2 * 1024 * 1024)
            self.assertEqual(result["filesLinked"], 0)


if __name__ == "__main__":
    unittest.main()
