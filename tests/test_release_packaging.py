"""Regression tests for the clean, deterministic source release package."""
from __future__ import annotations

import hashlib
import tempfile
import unittest
import zipfile
from pathlib import Path

from tools.build_release_packages import build_source_release_asset

ROOT = Path(__file__).resolve().parents[1]


class ReleasePackagingTests(unittest.TestCase):
    def test_source_package_contains_required_project_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as output:
            archive, checksum, version = build_source_release_asset(ROOT, Path(output))
            self.assertEqual(version, "0.152")
            self.assertEqual(archive.name, "Mod_Manager_Toolkit_v0.152_source.zip")
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual(checksum.read_text(encoding="ascii"), f"{digest}  {archive.name}\n")
            with zipfile.ZipFile(archive) as package:
                entries = set(package.namelist())
                for required in (
                    "README.md",
                    "build_windows.ps1",
                    "src/mo2_vortex_bridge/gui.py",
                    "languages/de.json",
                    "localization/worklists/LOCALIZATION_UI_TEXT_WORKLIST.json",
                    "localization/worklists/LOCALIZATION_LONG_TEXT_WORKLIST.json",
                    "tests/test_localization_quality.py",
                    "tools/build_release_packages.py",
                ):
                    self.assertIn(f"Mod-Manager-Toolkit/{required}", entries)
                self.assertFalse(any("/reports/" in entry for entry in entries))
                self.assertFalse(any(entry.endswith(".de.md") for entry in entries))
                self.assertFalse(any("/.git/" in entry for entry in entries))
                self.assertFalse(any("__pycache__" in entry for entry in entries))

    def test_source_package_is_reproducible(self) -> None:
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first, _, _ = build_source_release_asset(ROOT, Path(first_dir))
            second, _, _ = build_source_release_asset(ROOT, Path(second_dir))
            self.assertEqual(
                hashlib.sha256(first.read_bytes()).hexdigest(),
                hashlib.sha256(second.read_bytes()).hexdigest(),
            )


if __name__ == "__main__":
    unittest.main()
