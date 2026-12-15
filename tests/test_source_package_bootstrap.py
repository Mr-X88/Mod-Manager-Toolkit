"""Tests for the source-only package bootstrap and allowlist."""

from pathlib import Path
import runpy
import unittest

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = runpy.run_path(
    str(ROOT / "Mod_Manager_Toolkit.pyw"),
    run_name="source_package_test",
)
select_path = BOOTSTRAP["_source_package_relative_path"]

class SourcePackageSelectionTests(unittest.TestCase):
    root = "Mod-Manager-Toolkit-main"

    def test_includes_application_resources_and_tests(self):
        for path in (
            "Mod_Manager_Toolkit.pyw",
            "src/mo2_vortex_bridge/gui.py",
            "languages/en.json",
            "languages/de.json",
            "cleanup_rules/gamefolder_protection.txt",
            "docs/FEATURES.md",
            "tests/test_localization.py",
            "tests/verify_github_source_archive.py",
            ".github/workflows/build-windows.yml",
            ".github/workflows/release.yml",
            "tools/build_release_packages.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(select_path(f"{self.root}/{path}", self.root), path)

    def test_excludes_duplicate_german_documentation(self):
        for path in ("README.de.md", "BUILDING_SIMPLE_DE.md",
                     "docs/POLICY_COMPLIANCE.de.md", "docs/other.de.md"):
            with self.subTest(path=path):
                self.assertIsNone(select_path(f"{self.root}/{path}", self.root))

    def test_excludes_removed_redundant_project_files(self):
        for path in ("build_latest.ps1", "source/README.md"):
            with self.subTest(path=path):
                self.assertIsNone(select_path(f"{self.root}/{path}", self.root))

    def test_excludes_build_outputs_and_unrelated_files(self):
        for path in ("dist/Toolkit.exe", ".build-venv/Lib/python.py",
                     "src/pkg/__pycache__/module.pyc", "random.txt"):
            with self.subTest(path=path):
                self.assertIsNone(select_path(f"{self.root}/{path}", self.root))

    def test_rejects_traversal_and_other_archive_roots(self):
        self.assertIsNone(select_path(f"{self.root}/../outside.py", self.root))
        self.assertIsNone(select_path("Other/src/pkg/module.py", self.root))
        self.assertIsNone(select_path(f"{self.root}/src//pkg/module.py", self.root))



if __name__ == "__main__":
    unittest.main()
