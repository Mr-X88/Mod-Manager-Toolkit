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

    def test_mod_files_ui_order_and_indentation(self) -> None:
        source = (ROOT / "src" / "mo2_vortex_bridge" / "transfer_gui.py").read_text(encoding="utf-8")
        start = source.index('self.transfer_mod_files_check =')
        end = source.index("\n\n        mod_matching =", start)
        block = source[start:end]
        positions = [
            block.index('self.transfer_mod_files_check ='),
            block.index('self.auto_root_injector_check ='),
            block.index('"local_mod_files_legal_notice"'),
            block.index('self.archive_file_installer_check ='),
            block.index('self.fomod_archive_file_installer_mode_check ='),
            block.index('"archive_file_installer_description"'),
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('self.auto_root_injector_check.pack(anchor="w", padx=(22, 0)', block)
        # The local-use notice belongs immediately below Auto Root Injector,
        # before the FOMOD sub-options. Its text is explanatory and grey.
        root_pos = block.index('self.auto_root_injector_check.pack(')
        notice_pos = block.index('"local_mod_files_legal_notice"')
        verify_pos = block.index('self.fomod_archive_check =')
        fomod_pos = block.index('self.vortex_fomod_to_mo2_plus_check =')
        self.assertLess(root_pos, notice_pos)
        self.assertLess(notice_pos, verify_pos)
        self.assertLess(verify_pos, fomod_pos)
        # The Verify checkbox is directly adjacent to Supplement in creation order.
        verify_pack_end = block.index('self.fomod_archive_check.pack(', verify_pos)
        supplement_create = block.index('self.vortex_fomod_to_mo2_plus_check =', verify_pack_end)
        self.assertLess(verify_pack_end, supplement_create)
        self.assertIn('foreground="#555555"', block[notice_pos - 280:notice_pos + 180])
        self.assertIn('foreground="#555555"', block[block.index('desc_vortex_fomod_to_mo2_plus') - 160:block.index('desc_vortex_fomod_to_mo2_plus') + 120])
        self.assertIn('foreground="#555555"', block[block.index('desc_reconstruct_fomod') - 160:block.index('desc_reconstruct_fomod') + 120])
        self.assertIn('self.archive_file_installer_check.pack(anchor="w", padx=(10, 0)', block)

    def test_verify_checkbox_is_not_dependent_on_archive_file_installer(self) -> None:
        source = (ROOT / "src" / "mo2_vortex_bridge" / "transfer_gui.py").read_text(encoding="utf-8")
        start = source.index("def _on_fomod_transfer_toggle")
        end = source.index("\n    def ", start + 5)
        block = source[start:end]
        self.assertIn("self._sync_fomod_option_states()", block)
        self.assertNotIn("archive_file_installer_var", block)
        sync_start = source.index("def _sync_fomod_option_states")
        sync_end = source.index("\n    def ", sync_start + 5)
        sync_block = source[sync_start:sync_end]
        self.assertIn('verify.configure(state="normal" if fomod_enabled else "disabled")', sync_block)

    def test_fomod_archive_installer_mode_is_available_for_vortex_direct_target(self) -> None:
        source = (ROOT / "src" / "mo2_vortex_bridge" / "transfer_gui.py").read_text(encoding="utf-8")
        start = source.index("def _sync_archive_installer_options")
        end = source.index("\n    def ", start + 5)
        block = source[start:end]
        self.assertIn('self.transfer_selection_vars["fomod"]', block)
        self.assertNotIn('enabled and target_manager == "MO2"', block)
        self.assertIn('enabled and fomod_selected', block)

    def test_profile_transfer_passes_fomod_archive_mode_to_vortex_worker(self) -> None:
        source = (ROOT / "src" / "mo2_vortex_bridge" / "transfer_gui.py").read_text(encoding="utf-8")
        self.assertIn("fomod_archive_file_installer_mode=(", source)
        self.assertIn('bool(options.get("fomod_archive_file_installer_mode", True))', source)


if __name__ == "__main__":
    unittest.main()
