"""Tests for the mutually exclusive Profile Transfer file-install choices."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from mo2_vortex_bridge.transfer_gui import _resolve_exclusive_mod_file_modes

ROOT = Path(__file__).resolve().parents[1]


class ProfileTransferModFileModeTests(unittest.TestCase):
    def test_both_mod_file_install_methods_can_be_disabled(self) -> None:
        self.assertEqual(
            _resolve_exclusive_mod_file_modes(False, False, activated="mod_files"),
            (False, False),
        )

    def test_enabling_archive_installer_disables_direct_file_transfer(self) -> None:
        self.assertEqual(
            _resolve_exclusive_mod_file_modes(True, True, activated="archive_file_installer"),
            (False, True),
        )
        self.assertEqual(
            _resolve_exclusive_mod_file_modes(False, True, activated="archive_file_installer"),
            (False, True),
        )

    def test_enabling_direct_file_transfer_disables_archive_installer(self) -> None:
        self.assertEqual(
            _resolve_exclusive_mod_file_modes(True, True, activated="mod_files"),
            (True, False),
        )
        self.assertEqual(
            _resolve_exclusive_mod_file_modes(True, False, activated="mod_files"),
            (True, False),
        )

    def test_combined_archive_installer_description_is_translated_in_all_catalogs(self) -> None:
        catalogs = sorted((ROOT / "languages").glob("*.json"))
        english = json.loads(
            (ROOT / "languages" / "en.json").read_text(encoding="utf-8")
        )["translations"]["archive_file_installer_description"]
        self.assertEqual(len(catalogs), 20)
        for path in catalogs:
            with self.subTest(language=path.stem):
                data = json.loads(path.read_text(encoding="utf-8"))
                value = data["translations"].get("archive_file_installer_description", "")
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip())
                if path.stem != "en":
                    self.assertNotEqual(value, english)


if __name__ == "__main__":
    unittest.main()
