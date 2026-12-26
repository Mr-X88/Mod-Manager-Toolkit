# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.vortex_cli import _write_compact_merge_document
from mo2_vortex_bridge.vortex_direct import (
    _copy_mod_files,
    _directory_file_stats,
    _iter_mod_files,
)
from mo2_vortex_bridge.worker_runtime import OperationCancelled


class VortexFileInventoryPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test.vortex_file_inventory")
        self.logger.addHandler(logging.NullHandler())

    def test_scandir_inventory_keeps_regular_files_and_excludes_manager_hidden_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "source"
            (root / "meshes" / "nested").mkdir(parents=True)
            (root / "meshes" / "nested" / "armor.nif").write_bytes(b"abcde")
            (root / "readme.txt").write_bytes(b"12")
            (root / "meta.ini").write_text("[General]\n", encoding="utf-8")
            (root / "hidden.dds.mohidden").write_bytes(b"hidden")

            files, skipped_links, skipped_hidden = _iter_mod_files(root, self.logger)

            self.assertEqual(
                [(relative, size) for _path, relative, size in files],
                [("meshes/nested/armor.nif", 5), ("readme.txt", 2)],
            )
            self.assertEqual(skipped_links, 0)
            self.assertEqual(skipped_hidden, 1)

    def test_scandir_inventory_skips_symlink_files_and_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "source"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            (outside / "external.txt").write_text("outside", encoding="utf-8")
            (root / "normal.txt").write_text("normal", encoding="utf-8")
            try:
                (root / "linked-file.txt").symlink_to(outside / "external.txt")
                (root / "linked-dir").symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("Symlink creation is not available in this environment")

            files, skipped_links, _hidden = _iter_mod_files(root, self.logger)

            self.assertEqual([relative for _path, relative, _size in files], ["normal.txt"])
            self.assertEqual(skipped_links, 2)

    def test_copy_uses_cached_file_sizes_and_preserves_relative_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "source"
            target = base / "target"
            (root / "textures").mkdir(parents=True)
            (root / "textures" / "coat.dds").write_bytes(b"texture-data")
            inventory = _iter_mod_files(root, self.logger)

            result = _copy_mod_files(
                root, target, self.logger, file_inventory=inventory,
            )

            self.assertEqual((target / "textures" / "coat.dds").read_bytes(), b"texture-data")
            self.assertEqual(result["filesCopied"], 1)
            self.assertEqual(result["filesLinked"], 0)
            self.assertEqual(result["bytes"], len(b"texture-data"))
            (root / "textures" / "coat.dds").write_bytes(b"new-source-data")
            self.assertEqual((target / "textures" / "coat.dds").read_bytes(), b"texture-data")

    def test_chunked_copy_checks_cancellation_inside_a_large_file(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "source"
            target = base / "target"
            root.mkdir()
            (root / "large.bin").write_bytes(b"x" * (4 * 1024 * 1024))
            inventory = _iter_mod_files(root, self.logger)
            seen = []

            def progress(current, total, label, unit):
                seen.append((current, total, label, unit))
                raise OperationCancelled("cancel after mod copy progress notification")

            with self.assertRaises(OperationCancelled):
                _copy_mod_files(
                    root, target, self.logger, file_inventory=inventory,
                    progress_callback=progress,
                )

            self.assertEqual(len(seen), 1, "Progress should be reported once for the mod, not per chunk/file.")
            self.assertEqual(seen[0][0], 4 * 1024 * 1024)
            self.assertEqual((target / "large.bin").stat().st_size, 4 * 1024 * 1024)

    def test_directory_file_stats_scans_regular_files_and_skips_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "staging"
            (root / "one" / "two").mkdir(parents=True)
            (root / "one" / "two" / "a.bin").write_bytes(b"1234")
            (root / "b.bin").write_bytes(b"12")
            outside = base / "outside"
            outside.mkdir()
            (outside / "ignored.bin").write_bytes(b"ignore")
            try:
                (root / "linked").symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                pass

            self.assertEqual(_directory_file_stats(root, self.logger), (2, 6))

    def test_compact_merge_writer_streams_valid_json_and_reduces_size(self):
        with tempfile.TemporaryDirectory() as temp:
            payload = {
                "persistent": {
                    "profiles": {f"profile-{index}": {"name": f"Test {index}"} for index in range(50)},
                    "mods": {"skyrimse": {f"mod-{index}": {"state": "installed"} for index in range(100)}},
                },
                "settings": {"preserve": True},
            }
            path = Path(temp) / "merge.json"

            written_size = _write_compact_merge_document(path, payload)
            decoded = json.loads(path.read_text(encoding="utf-8"))
            pretty_size = len((json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

            self.assertEqual(decoded, payload)
            self.assertEqual(written_size, path.stat().st_size)
            self.assertLess(written_size, pretty_size)
            self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
