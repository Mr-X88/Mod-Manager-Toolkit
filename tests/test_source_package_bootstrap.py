"""Tests for the source-only package bootstrap and allowlist."""

from io import BytesIO
from pathlib import Path
import runpy
import urllib.error
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = runpy.run_path(
    str(ROOT / "Mod_Manager_Toolkit.pyw"),
    run_name="source_package_test",
)
select_path = BOOTSTRAP["_source_package_relative_path"]
extract_sha = BOOTSTRAP["_extract_github_commit_sha"]
resolve_commit = BOOTSTRAP["_resolve_github_main_commit"]

VALID_SHA = "5ca885ab72af65c4d0752f7bdbd14d95c009ad6fba9f9e3b0b91dbd345103765"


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
            "tests/verify_pinned_source_archive.py",
            ".github/workflows/build-windows.yml",
        ):
            with self.subTest(path=path):
                self.assertEqual(select_path(f"{self.root}/{path}", self.root), path)

    def test_excludes_duplicate_german_documentation(self):
        for path in ("README.de.md", "BUILDING_SIMPLE_DE.md",
                     "docs/POLICY_COMPLIANCE.de.md", "docs/other.de.md"):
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


class GitHubCommitResolutionTests(unittest.TestCase):
    def test_extracts_64_character_sha_from_commit_response(self):
        self.assertEqual(extract_sha({"sha": VALID_SHA}), VALID_SHA)

    def test_accepts_classic_40_character_sha(self):
        classic_sha = "0123456789abcdef0123456789abcdef01234567"
        self.assertEqual(extract_sha({"sha": classic_sha}), classic_sha)

    def test_extracts_sha_from_git_ref_response(self):
        self.assertEqual(
            extract_sha({"object": {"sha": VALID_SHA, "type": "commit"}}),
            VALID_SHA,
        )

    def test_extracts_sha_from_branch_response(self):
        self.assertEqual(
            extract_sha({"commit": {"sha": VALID_SHA}}),
            VALID_SHA,
        )

    def test_rejects_invalid_or_missing_sha(self):
        self.assertIsNone(extract_sha({"sha": "main"}))
        self.assertIsNone(extract_sha({"message": "API rate limit exceeded"}))
        self.assertIsNone(extract_sha(["not", "an", "object"]))

    def test_falls_back_when_git_ref_endpoint_is_unavailable(self):
        error_body = BytesIO(b'{"message":"temporary API failure"}')
        first_error = urllib.error.HTTPError(
            "https://api.github.com/ref",
            503,
            "Service Unavailable",
            hdrs=None,
            fp=error_body,
        )
        with patch(
            "urllib.request.urlopen",
            side_effect=[first_error, BytesIO(
                ('{"sha":"' + VALID_SHA + '"}').encode("ascii")
            )],
        ) as open_url:
            self.assertEqual(
                resolve_commit("Mr-X88/Mod-Manager-Toolkit"),
                VALID_SHA,
            )
        self.assertEqual(open_url.call_count, 2)

    def test_reports_api_rate_limit_instead_of_generic_invalid_sha(self):
        body = BytesIO(b'{"message":"API rate limit exceeded"}')
        error = urllib.error.HTTPError(
            "https://api.github.com/ref",
            403,
            "Forbidden",
            hdrs=None,
            fp=body,
        )
        with patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                resolve_commit("Mr-X88/Mod-Manager-Toolkit")


if __name__ == "__main__":
    unittest.main()
