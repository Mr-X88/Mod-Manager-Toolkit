"""Tests for deterministic GitHub release source assets."""

import hashlib
import runpy
import tempfile
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VERSION_STATE = runpy.run_path(str(ROOT / "src" / "mo2_vortex_bridge" / "version.py"))
EXPECTED_APP_VERSION = VERSION_STATE["APP_VERSION"]
TOOLS = runpy.run_path(
    str(ROOT / "tools" / "build_release_packages.py"),
    run_name="mmt_release_package_tests",
)
build_source_release_asset = TOOLS["build_source_release_asset"]


class ReleaseSourcePackageTests(unittest.TestCase):
    def test_builds_source_zip_with_stable_asset_name_and_checksum(self):
        with tempfile.TemporaryDirectory() as output:
            archive, checksum, version = build_source_release_asset(ROOT, Path(output))
            self.assertEqual(archive.name, "Mod_Manager_Toolkit_source.zip")
            self.assertEqual(version, EXPECTED_APP_VERSION)
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual(checksum.read_text(encoding="ascii"), f"{digest}  {archive.name}\n")
            with zipfile.ZipFile(archive) as package:
                entries = set(package.namelist())
                self.assertIn("Mod-Manager-Toolkit/README.md", entries)
                self.assertIn("Mod-Manager-Toolkit/tools/build_release_packages.py", entries)
                self.assertIn("Mod-Manager-Toolkit/.github/workflows/release.yml", entries)
                self.assertNotIn("Mod-Manager-Toolkit/build_latest.ps1", entries)
                self.assertNotIn("Mod-Manager-Toolkit/source/README.md", entries)
                self.assertFalse(any("/.git/" in name for name in entries))

    def test_source_package_builder_works_without_git_metadata(self):
        import subprocess
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as output:
            with patch("subprocess.run", side_effect=subprocess.CalledProcessError(128, ["git"])):
                archive, checksum, version = build_source_release_asset(ROOT, Path(output))
            self.assertEqual(version, EXPECTED_APP_VERSION)
            self.assertTrue(archive.is_file())
            self.assertTrue(checksum.is_file())
            with zipfile.ZipFile(archive) as package:
                entries = set(package.namelist())
                self.assertIn("Mod-Manager-Toolkit/README.md", entries)
                self.assertIn("Mod-Manager-Toolkit/tools/build_release_packages.py", entries)

    def test_source_package_is_reproducible_for_same_checkout(self):
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first, _first_checksum, _version = build_source_release_asset(ROOT, Path(first_dir))
            second, _second_checksum, _version = build_source_release_asset(ROOT, Path(second_dir))
            self.assertEqual(hashlib.sha256(first.read_bytes()).hexdigest(),
                             hashlib.sha256(second.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
